# lc_dashboard.py
import io
from datetime import date, datetime, timedelta

import pandas as pd
import streamlit as st
import streamlit.components.v1 as components

from lc_config import LATE_IN_HUB_CUTOFF, ROUTE_COLOR_MAP
from lc_engine import normalize_route
from lc_service import (
    fetch_all_rows,
    get_db,
    get_hk_now,
    get_scheduler_status,
    is_ignored_tracking_id,
)

# 有效完成掃描的檢核狀態（排除 CANCELLED / NOT_FOUND / DATE_MISMATCH 等錯誤攔截）
VALID_SCANNED_RESULTS = ("PASS", "LATE_IN_HUB", "PRE_STOCK_OUT", "DUPLICATE")


def _load_warehouse_floor_map() -> dict:
    """從 warehouse_config 讀取嚴格的 warehouse_id -> operational_group (5F / 3F) 對照表"""
    client = get_db()
    rows = fetch_all_rows(client.table("warehouse_config").select("warehouse_id, operational_group"))
    wh_to_floor = {}
    for r in rows:
        wh_id = str(r.get("warehouse_id") or "").strip().upper()
        grp = str(r.get("operational_group") or "").strip().upper()
        if wh_id and grp:
            wh_to_floor[wh_id] = grp
    return wh_to_floor


def _match_warehouse_range(warehouse_id: str, wh_range: str) -> bool:
    """檢查 warehouse_id 尾碼是否符合 01-50 或 91-96"""
    wh = str(warehouse_id or "").strip().upper()
    if len(wh) < 2 or not wh[-2:].isdigit():
        return False
    suffix = int(wh[-2:])
    if wh_range == "01-50":
        return 1 <= suffix <= 50
    if wh_range == "91-96":
        return 91 <= suffix <= 96
    return False


def _extract_order_timestamp_hk(row: dict) -> tuple[str, str]:
    """取得運單用於截單時間窗判定的時間戳記 (HKT)"""
    od = str(row.get("order_date") or "").strip()
    if len(od) >= 16:
        norm_od = f"{od[:10]} {od[11:19]}" if len(od) >= 19 else f"{od[:10]} {od[11:16]}:00"
        return norm_od, "ORDER_DATE"

    fs = str(row.get("first_synced_at_hk") or "").strip()
    if len(fs) >= 16:
        norm_fs = f"{fs[:10]} {fs[11:19]}" if len(fs) >= 19 else f"{fs[:10]} {fs[11:16]}:00"
        return norm_fs, "FIRST_SYNCED"

    return "", "NONE"


def _fetch_valid_scanned_tracking_map(client) -> dict:
    """
    讀取所有有效掃描通過之 tracking_id 及其首次有效掃描時間與操作員（自動排除英文字母開頭運單）。
    """
    q = (
        client.table("last_checking_logs")
        .select("tracking_id, scanned_at_hk, operator, check_result")
        .in_("check_result", list(VALID_SCANNED_RESULTS))
        .order("id", desc=False)
    )
    rows = fetch_all_rows(q)
    scanned_map = {}
    for r in rows:
        tid = str(r.get("tracking_id") or "").strip()
        if tid and not is_ignored_tracking_id(tid) and tid not in scanned_map:
            scanned_map[tid] = {
                "scanned_at_hk": str(r.get("scanned_at_hk") or ""),
                "operator": str(r.get("operator") or ""),
                "check_result": str(r.get("check_result") or ""),
            }
    return scanned_map


def _evaluate_category_stats(
    rows_for_date: list,
    pickup_date_obj: date,
    mode: str,
    wh_range: str,
    target_floor: str,
    wh_to_floor: dict,
    scanned_map: dict,
) -> dict:
    """
    依 Report 1 / 2 / 3 邏輯過濾出目標運單（自動排除英文字母開頭運單），並拆分 missing_waybills 與 scanned_waybills。
    """
    prev_date_str = (pickup_date_obj - timedelta(days=1)).strftime("%Y-%m-%d")
    pickup_date_str = pickup_date_obj.strftime("%Y-%m-%d")

    win_start_hk = f"{prev_date_str} 22:01:00"
    win_end_hk = f"{pickup_date_str} 13:01:59"
    style3_cutoff_hk = f"{prev_date_str} 22:00:59"

    target_waybills = []
    missing_waybills = []
    scanned_waybills = []
    confirmed_cnt = 0
    ack_cnt = 0
    picked_by_lc_cnt = 0

    for r in rows_for_date:
        tid = str(r.get("tracking_id") or "").strip()
        if not tid or is_ignored_tracking_id(tid):
            continue

        p_date = str(r.get("pickup_date") or "").strip()[:10]
        if p_date != pickup_date_str:
            continue

        raw_wh = str(r.get("warehouse_id") or "").strip().upper()
        if not raw_wh or wh_to_floor.get(raw_wh, "") != target_floor:
            continue

        if not _match_warehouse_range(raw_wh, wh_range):
            continue

        if mode == "REPORT_2":
            ts_val, ts_src = _extract_order_timestamp_hk(r)
            if ts_src in ("ORDER_DATE", "FIRST_SYNCED"):
                if not (win_start_hk <= ts_val <= win_end_hk):
                    continue
        elif mode == "REPORT_3":
            ts_val, ts_src = _extract_order_timestamp_hk(r)
            if ts_src in ("ORDER_DATE", "FIRST_SYNCED"):
                if ts_val > style3_cutoff_hk:
                    continue

        status = str(r.get("hktv_status") or "").strip().upper()
        is_scanned = tid in scanned_map

        if status == "CONFIRMED":
            confirmed_cnt += 1
        elif status == "ACKNOWLEDGED":
            ack_cnt += 1
        elif status == "PICKED" and is_scanned:
            picked_by_lc_cnt += 1
        else:
            continue

        norm_rt = normalize_route(str(r.get("route") or ""))
        ts_val, _ = _extract_order_timestamp_hk(r)
        item = {
            "tracking_id": tid,
            "order_id": str(r.get("order_id") or "").strip(),
            "store_code": str(r.get("store_code") or "").strip(),
            "warehouse_id": raw_wh,
            "pickup_date": p_date,
            "route": norm_rt,
            "hktv_status": status,
            "order_ts_hk": ts_val or "-",
            "is_scanned": is_scanned,
            "scanned_at_hk": scanned_map[tid]["scanned_at_hk"] if is_scanned else "",
            "operator": scanned_map[tid]["operator"] if is_scanned else "",
            "scan_check_result": scanned_map[tid]["check_result"] if is_scanned else "",
        }
        target_waybills.append(item)
        if is_scanned:
            scanned_waybills.append(item)
        else:
            missing_waybills.append(item)

    target_qty = len(target_waybills)
    missing_qty = len(missing_waybills)
    scanned_qty = len(scanned_waybills)
    pct = (scanned_qty / target_qty * 100.0) if target_qty > 0 else 100.0

    missing_waybills.sort(key=lambda x: (x["order_ts_hk"], x["store_code"], x["tracking_id"]))
    scanned_waybills.sort(key=lambda x: x["scanned_at_hk"], reverse=True)

    return {
        "target_qty": target_qty,
        "scanned_qty": scanned_qty,
        "missing_qty": missing_qty,
        "completion_pct": pct,
        "confirmed_cnt": confirmed_cnt,
        "ack_cnt": ack_cnt,
        "picked_by_lc_cnt": picked_by_lc_cnt,
        "target_waybills": target_waybills,
        "missing_waybills": missing_waybills,
        "scanned_waybills": scanned_waybills,
        "window_desc": (
            f"{win_start_hk} ~ {win_end_hk}"
            if mode == "REPORT_2"
            else (f"截單至 {style3_cutoff_hk}" if mode == "REPORT_3" else f"Pick up date: {pickup_date_str}")
        ),
    }


def _trigger_auto_refresh_timer(interval_sec: int = 30):
    """每 30 秒自動觸發 Streamlit 重新整理數據"""
    html_code = f"""
    <script>
      setTimeout(function() {{
        var doc = window.parent.document;
        var btns = doc.querySelectorAll('button');
        for (var i = 0; i < btns.length; i++) {{
          if (btns[i].innerText && btns[i].innerText.indexOf('立即更新看板數據') !== -1) {{
            btns[i].click();
            return;
          }}
        }}
        window.parent.location.reload();
      }}, {interval_sec * 1000});
    </script>
    """
    components.html(html_code, height=0, width=0)


def _render_late_in_hub_alert_banner(hk_now: datetime, r2_date: date, r2_stats: dict, target_floor: str):
    """頂部防 Late in Hub (13:30 截單) 倒數與警報橫幅"""
    today_hk = hk_now.date()
    missing_r2 = r2_stats["missing_qty"]
    target_r2 = r2_stats["target_qty"]

    if r2_date != today_hk:
        st.info(
            f"📅 目前檢視 **{target_floor}** 非今日之即日單（所選日期：{r2_date}）｜ "
            f"應掃 **{target_r2}** 件 ｜ 已掃 **{r2_stats['scanned_qty']}** 件 ｜ 未掃 **{missing_r2}** 件"
        )
        return

    cutoff_dt = datetime.combine(today_hk, LATE_IN_HUB_CUTOFF, tzinfo=hk_now.tzinfo)
    diff_sec = int((cutoff_dt - hk_now).total_seconds())

    if missing_r2 == 0:
        st.markdown(
            f"""
            <div style="background-color:#1B5E20; border:3px solid #81C784; border-radius:14px; padding:16px 20px; margin-bottom:16px; text-align:center;">
                <div style="font-size:24px; font-weight:900; color:#FFFFFF !important; -webkit-text-fill-color:#FFFFFF !important;">
                    ✅ {target_floor} 即日單 (Report 2) 已全數完成掃描！（{r2_stats['scanned_qty']} / {target_r2} 件，零漏掃風險）
                </div>
            </div>
            """,
            unsafe_allow_html=True,
        )
        return

    if diff_sec <= 0:
        over_mins = abs(diff_sec) // 60
        st.markdown(
            f"""
            <style>
            @keyframes pulseDanger {{
                0% {{ background-color: #8E0000; border-color: #FF5252; }}
                50% {{ background-color: #D50000; border-color: #FFFFFF; }}
                100% {{ background-color: #8E0000; border-color: #FF5252; }}
            }}
            .lc-late-banner {{
                animation: pulseDanger 0.8s infinite;
                border: 4px solid #FFFFFF;
                border-radius: 14px;
                padding: 18px 20px;
                margin-bottom: 16px;
                text-align: center;
            }}
            </style>
            <div class="lc-late-banner">
                <div style="font-size:26px; font-weight:900; color:#FFFFFF !important; -webkit-text-fill-color:#FFFFFF !important;">
                    🚨 LATE IN HUB 高危警報（已逾 13:30 截單 {over_mins} 分鐘）— {target_floor} 即日單尚欠【{missing_r2} 件】未掃描！
                </div>
                <div style="font-size:18px; font-weight:700; color:#FFEBEE !important; -webkit-text-fill-color:#FFEBEE !important; margin-top:6px;">
                    應掃總數：{target_r2} 件 ｜ 已掃上板：{r2_stats['scanned_qty']} 件 ｜ 請立即核對下方漏掃明細並補掃入倉！
                </div>
            </div>
            """,
            unsafe_allow_html=True,
        )
    else:
        rem_hours = diff_sec // 3600
        rem_mins = (diff_sec % 3600) // 60
        is_urgent = diff_sec <= 2700
        bg_col = "#E65100" if is_urgent else "#0D47A1"
        bd_col = "#FFD54F" if is_urgent else "#64B5F6"
        icon = "⚠️" if is_urgent else "⏱️"
        st.markdown(
            f"""
            <div style="background-color:{bg_col}; border:3px solid {bd_col}; border-radius:14px; padding:16px 20px; margin-bottom:16px; text-align:center;">
                <div style="font-size:24px; font-weight:900; color:#FFFFFF !important; -webkit-text-fill-color:#FFFFFF !important;">
                    {icon} 距離 13:30 Late in Hub 截單尚餘【{rem_hours} 小時 {rem_mins} 分鐘】— {target_floor} 即日單尚欠【{missing_r2} 件】未上板！
                </div>
                <div style="font-size:17px; font-weight:700; color:#FFFFFF !important; -webkit-text-fill-color:#FFFFFF !important; margin-top:6px;">
                    即日單進度：{r2_stats['scanned_qty']} / {target_r2} 件 ({r2_stats['completion_pct']:.1f}%) ｜ 時間窗：{r2_stats['window_desc']}
                </div>
            </div>
            """,
            unsafe_allow_html=True,
        )


def _render_kpi_card(title: str, subtitle: str, stats: dict, accent_color: str):
    """渲染單一報表類別進度卡片（應掃 / 已掃 / 漏掃欠件）"""
    missing = stats["missing_qty"]
    target = stats["target_qty"]
    scanned = stats["scanned_qty"]
    pct = stats["completion_pct"]

    missing_badge_bg = "#C62828" if missing > 0 else "#2E7D32"
    missing_label = f"🚨 漏掃欠件：{missing} 件" if missing > 0 else "✅ 零漏掃 (0 件)"
    missing_num_col = "#FF5252" if missing > 0 else "#81C784"

    card_html = f"""
    <div style="background-color:#252526; border:2px solid {accent_color}; border-radius:14px; padding:16px 18px; margin-bottom:12px;">
        <div style="font-size:20px; font-weight:900; color:#FFFFFF !important; -webkit-text-fill-color:#FFFFFF !important;">{title}</div>
        <div style="font-size:13px; color:#B0BEC5 !important; -webkit-text-fill-color:#B0BEC5 !important; margin-bottom:10px;">{subtitle}</div>
        <div style="display:flex; justify-content:space-between; align-items:center; background-color:#1E1E1E; padding:10px 12px; border-radius:10px; margin-bottom:10px;">
            <div style="text-align:center;">
                <div style="font-size:12px; color:#90A4AE !important; -webkit-text-fill-color:#90A4AE !important;">應掃總數</div>
                <div style="font-size:26px; font-weight:900; color:#FFFFFF !important; -webkit-text-fill-color:#FFFFFF !important;">{target}</div>
            </div>
            <div style="text-align:center;">
                <div style="font-size:12px; color:#90A4AE !important; -webkit-text-fill-color:#90A4AE !important;">已掃上板</div>
                <div style="font-size:26px; font-weight:900; color:#81C784 !important; -webkit-text-fill-color:#81C784 !important;">{scanned}</div>
            </div>
            <div style="text-align:center;">
                <div style="font-size:12px; color:#90A4AE !important; -webkit-text-fill-color:#90A4AE !important;">尚未掃描</div>
                <div style="font-size:26px; font-weight:900; color:{missing_num_col} !important; -webkit-text-fill-color:{missing_num_col} !important;">{missing}</div>
            </div>
        </div>
        <div style="background-color:#37474F; border-radius:999px; height:12px; overflow:hidden; margin-bottom:10px;">
            <div style="background-color:{accent_color}; width:{min(pct, 100.0):.1f}%; height:100%;"></div>
        </div>
        <div style="display:flex; justify-content:space-between; align-items:center;">
            <span style="background-color:{missing_badge_bg}; color:#FFFFFF !important; -webkit-text-fill-color:#FFFFFF !important; font-weight:800; font-size:14px; padding:4px 12px; border-radius:999px;">
                {missing_label}
            </span>
            <span style="font-size:14px; font-weight:700; color:#CFD8DC !important; -webkit-text-fill-color:#CFD8DC !important;">完成率 {pct:.1f}%</span>
        </div>
        <div style="font-size:12px; color:#90A4AE !important; -webkit-text-fill-color:#90A4AE !important; margin-top:8px;">
            分母構成：CONFIRMED ({stats['confirmed_cnt']}) + ACK ({stats['ack_cnt']}) + 已掃 PICKED ({stats['picked_by_lc_cnt']})
        </div>
    </div>
    """
    st.markdown(card_html, unsafe_allow_html=True)


def render_dashboard_tab():
    """Tab 4：5F 防 Late in Hub 與漏掃上板即時監控儀表板（Admin 與 Operator 共用）"""
    hk_now = get_hk_now()
    today_hk = hk_now.date()
    tomorrow_hk = today_hk + timedelta(days=1)

    st.session_state.setdefault("db_floor", "5F")
    st.session_state.setdefault("db_r2_date", today_hk)
    st.session_state.setdefault("db_r1_date", today_hk)
    st.session_state.setdefault("db_r3_date", tomorrow_hk)
    st.session_state.setdefault("db_auto_refresh", True)

    sched = get_scheduler_status()
    top_c1, top_c2, top_c3 = st.columns([2.6, 1.2, 1.2])
    with top_c1:
        st.subheader("📊 5F 出貨防漏掃與 Late in Hub 監控看板")
        st.caption(
            f"🕒 香港時間：**{hk_now.strftime('%Y-%m-%d %H:%M:%S')}** ｜ "
            f"背景排程最後抓單：**{sched.get('last_run_hk', '尚未執行')}**（每 30 分鐘自動同步並更新應掃基數）"
        )
    with top_c2:
        auto_ref = st.toggle("⏱️ 每 30 秒自動刷新", key="db_auto_refresh")
    with top_c3:
        st.markdown("<div style='height:8px'></div>", unsafe_allow_html=True)
        if st.button("🔄 立即更新看板數據", type="primary", use_container_width=True, key="db_manual_refresh_btn"):
            st.rerun()

    f_c1, f_c2, f_c3, f_c4 = st.columns([1.0, 1.3, 1.3, 1.3])
    with f_c1:
        selected_floor = st.radio(
            "🏢 監控樓層",
            options=["5F", "3F"],
            horizontal=True,
            key="db_floor",
        )
    with f_c2:
        r2_date = st.date_input("🚨 即日單 Pick up date", key="db_r2_date")
    with f_c3:
        r1_date = st.date_input("📦 兩日集運單 Pick up date", key="db_r1_date")
    with f_c4:
        r3_date = st.date_input("⏰ 八小時單 Pick up date", key="db_r3_date")

    try:
        client = get_db()
        wh_to_floor = _load_warehouse_floor_map()
        scanned_map = _fetch_valid_scanned_tracking_map(client)

        target_date_strs = sorted(
            list(
                {
                    r1_date.strftime("%Y-%m-%d"),
                    r2_date.strftime("%Y-%m-%d"),
                    r3_date.strftime("%Y-%m-%d"),
                }
            )
        )
        wb_rows = fetch_all_rows(
            client.table("last_checking_waybills")
            .select("*")
            .in_("pickup_date", target_date_strs)
        )

        r2_stats = _evaluate_category_stats(
            wb_rows, r2_date, "REPORT_2", "91-96", selected_floor, wh_to_floor, scanned_map
        )
        r1_stats = _evaluate_category_stats(
            wb_rows, r1_date, "REPORT_1", "01-50", selected_floor, wh_to_floor, scanned_map
        )
        r3_stats = _evaluate_category_stats(
            wb_rows, r3_date, "REPORT_3", "91-96", selected_floor, wh_to_floor, scanned_map
        )

        _render_late_in_hub_alert_banner(hk_now, r2_date, r2_stats, selected_floor)

        k1, k2, k3 = st.columns(3)
        with k1:
            _render_kpi_card(
                title="🚨 即日單 (Report 2 · 91-96 倉)",
                subtitle=f"Pick up: {r2_date} ｜ {r2_stats['window_desc']}",
                stats=r2_stats,
                accent_color="#FF7043",
            )
        with k2:
            _render_kpi_card(
                title="📦 兩日集運單 (Report 1 · 01-50 倉)",
                subtitle=f"Pick up: {r1_date} ｜ 屯門集運當日件",
                stats=r1_stats,
                accent_color="#42A5F5",
            )
        with k3:
            _render_kpi_card(
                title="⏰ 八小時單 (Report 3 · 91-96 倉)",
                subtitle=f"Pick up: {r3_date} ｜ {r3_stats['window_desc']}",
                stats=r3_stats,
                accent_color="#AB47BC",
            )

        st.divider()

        focus_cat = st.radio(
            "🔍 選擇要排查明細的訂單類型：",
            options=[
                f"🚨 即日單 (Report 2) — 已掃 {r2_stats['scanned_qty']} / 欠 {r2_stats['missing_qty']} 件",
                f"📦 兩日集運單 (Report 1) — 已掃 {r1_stats['scanned_qty']} / 欠 {r1_stats['missing_qty']} 件",
                f"⏰ 八小時單 (Report 3) — 已掃 {r3_stats['scanned_qty']} / 欠 {r3_stats['missing_qty']} 件",
                "📋 全部三類合併總表",
            ],
            horizontal=True,
            key="db_focus_category",
        )

        if focus_cat.startswith("🚨"):
            active_stats = r2_stats
            active_tag = f"{selected_floor}_即日單_{r2_date}"
        elif focus_cat.startswith("📦"):
            active_stats = r1_stats
            active_tag = f"{selected_floor}_兩日集運單_{r1_date}"
        elif focus_cat.startswith("⏰"):
            active_stats = r3_stats
            active_tag = f"{selected_floor}_八小時單_{r3_date}"
        else:
            combined_targets = (
                [{**x, "category": "即日單 (R2)"} for x in r2_stats["target_waybills"]]
                + [{**x, "category": "兩日集運單 (R1)"} for x in r1_stats["target_waybills"]]
                + [{**x, "category": "八小時單 (R3)"} for x in r3_stats["target_waybills"]]
            )
            combined_missing = [x for x in combined_targets if not x["is_scanned"]]
            combined_scanned = sorted(
                [x for x in combined_targets if x["is_scanned"]],
                key=lambda x: x["scanned_at_hk"],
                reverse=True,
            )
            active_stats = {
                "target_waybills": combined_targets,
                "missing_waybills": combined_missing,
                "scanned_waybills": combined_scanned,
                "missing_qty": len(combined_missing),
                "scanned_qty": len(combined_scanned),
            }
            active_tag = f"{selected_floor}_全部總表_{today_hk}"

        target_list = active_stats["target_waybills"]
        missing_list = active_stats["missing_waybills"]
        scanned_list = active_stats["scanned_waybills"]

        if not target_list:
            st.info(f"ℹ️ {selected_floor} 在所選條件下暫無 CONFIRMED / ACKNOWLEDGED 應掃運單。")
        else:
            st.markdown("##### 🚚 各派送路線「漏掃欠件」即時分布（出板車前必核對）")
            st.markdown(
                """
                <style>
                .db-route-card, .db-route-card div, .db-route-card span {
                    color: #000000 !important;
                    -webkit-text-fill-color: #000000 !important;
                }
                </style>
                """,
                unsafe_allow_html=True,
            )

            route_summary = {}
            for item in target_list:
                rt = item["route"]
                rec = route_summary.setdefault(rt, {"target": 0, "scanned": 0, "missing": 0})
                rec["target"] += 1
                if item["is_scanned"]:
                    rec["scanned"] += 1
                else:
                    rec["missing"] += 1

            sorted_rt = sorted(route_summary.items(), key=lambda kv: (-kv[1]["missing"], kv[0]))
            rt_cols = st.columns(min(len(sorted_rt), 6))
            for idx, (rt_name, r_cnt) in enumerate(sorted_rt):
                r_style = ROUTE_COLOR_MAP.get(rt_name, {"bg": "#CFD8DC", "border": "#37474F"})
                miss_n = r_cnt["missing"]
                status_line = f"🚨 欠 {miss_n} 件" if miss_n > 0 else "✅ 已齊"
                with rt_cols[idx % len(rt_cols)]:
                    st.markdown(
                        f"<div class='db-route-card' style='background-color:{r_style['bg']}; "
                        f"color:#000000 !important; -webkit-text-fill-color:#000000 !important; "
                        f"border:3px solid {r_style['border']}; border-radius:12px; padding:10px 8px; text-align:center; margin-bottom:8px;'>"
                        f"<div style='font-size:18px; font-weight:900; color:#000000 !important; -webkit-text-fill-color:#000000 !important;'>"
                        f"<span style='color:#000000 !important; -webkit-text-fill-color:#000000 !important;'>{rt_name}</span>"
                        f"</div>"
                        f"<div style='font-size:21px; font-weight:900; color:#000000 !important; -webkit-text-fill-color:#000000 !important; margin:3px 0;'>"
                        f"<span style='color:#000000 !important; -webkit-text-fill-color:#000000 !important;'>{status_line}</span>"
                        f"</div>"
                        f"<div style='font-size:14px; font-weight:800; color:#000000 !important; -webkit-text-fill-color:#000000 !important;'>"
                        f"<span style='color:#000000 !important; -webkit-text-fill-color:#000000 !important;'>已掃 {r_cnt['scanned']} / {r_cnt['target']}</span>"
                        f"</div>"
                        f"</div>",
                        unsafe_allow_html=True,
                    )

            col_store, col_detail = st.columns([1.3, 2.7])

            with col_store:
                st.markdown("##### 🏪 按店鋪欠件統計")
                store_rows = {}
                for item in target_list:
                    sc = item["store_code"] or "UNKNOWN"
                    s_rec = store_rows.setdefault(
                        sc, {"店鋪代號": sc, "應掃": 0, "已掃": 0, "漏掃欠件": 0}
                    )
                    s_rec["應掃"] += 1
                    if item["is_scanned"]:
                        s_rec["已掃"] += 1
                    else:
                        s_rec["漏掃欠件"] += 1

                store_df = pd.DataFrame(list(store_rows.values())).sort_values(
                    by=["漏掃欠件", "應掃", "店鋪代號"], ascending=[False, False, True]
                )
                st.dataframe(store_df, use_container_width=True, hide_index=True)

            with col_detail:
                view_mode = st.radio(
                    "📋 切換明細清單：",
                    options=[
                        f"🚨 尚未掃描上板明細 ({len(missing_list)} 件)",
                        f"✅ 已掃描上板明細 ({len(scanned_list)} 件 — 核對已刷碼運單)",
                    ],
                    horizontal=True,
                    key="db_detail_view_mode",
                )

                if view_mode.startswith("🚨"):
                    hdr_c1, hdr_c2 = st.columns([2.5, 1.3])
                    with hdr_c1:
                        st.markdown(f"##### 🚨 尚未掃描上板運單明細（共 {len(missing_list)} 件）")
                    with hdr_c2:
                        if missing_list:
                            export_df = pd.DataFrame(missing_list)
                            cols_order = [
                                c
                                for c in [
                                    "category",
                                    "store_code",
                                    "route",
                                    "tracking_id",
                                    "order_id",
                                    "warehouse_id",
                                    "pickup_date",
                                    "hktv_status",
                                    "order_ts_hk",
                                ]
                                if c in export_df.columns
                            ]
                            export_df = export_df[cols_order].rename(
                                columns={
                                    "category": "訂單分類",
                                    "store_code": "店鋪代號",
                                    "route": "派送路線",
                                    "tracking_id": "運單號碼 (Tracking ID)",
                                    "order_id": "訂單編號",
                                    "warehouse_id": "倉庫 ID",
                                    "pickup_date": "理貨日期",
                                    "hktv_status": "目前狀態",
                                    "order_ts_hk": "下單/抓取時間 (HKT)",
                                }
                            )
                            buf = io.BytesIO()
                            with pd.ExcelWriter(buf, engine="openpyxl") as writer:
                                export_df.to_excel(writer, index=False, sheet_name="Unscanned_Waybills")
                            st.download_button(
                                label="📥 匯出欠件清單",
                                data=buf.getvalue(),
                                file_name=f"Missing_Waybills_{active_tag}.xlsx",
                                mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                                use_container_width=True,
                                key="db_export_missing_btn",
                            )

                    if not missing_list:
                        st.success("🎉 太好了！此分類下所有應掃運單均已完成刷碼上板，可安心送出板車！")
                    else:
                        show_df = pd.DataFrame(missing_list)
                        show_cols = [
                            c
                            for c in [
                                "category",
                                "store_code",
                                "route",
                                "tracking_id",
                                "order_id",
                                "hktv_status",
                                "order_ts_hk",
                            ]
                            if c in show_df.columns
                        ]
                        show_df = show_df[show_cols].rename(
                            columns={
                                "category": "分類",
                                "store_code": "店鋪",
                                "route": "派送路線",
                                "tracking_id": "運單號碼 (Tracking ID)",
                                "order_id": "訂單編號",
                                "hktv_status": "狀態",
                                "order_ts_hk": "下單/抓取時間",
                            }
                        )
                        st.dataframe(show_df, use_container_width=True, hide_index=True)

                else:
                    st.markdown(f"##### ✅ 已掃描上板運單明細（共 {len(scanned_list)} 件，按最新掃描時間排序）")
                    if not scanned_list:
                        st.info("ℹ️ 此分類下暫無已掃描運單。")
                    else:
                        sc_df = pd.DataFrame(scanned_list)
                        sc_cols = [
                            c
                            for c in [
                                "category",
                                "scanned_at_hk",
                                "operator",
                                "scan_check_result",
                                "store_code",
                                "route",
                                "tracking_id",
                                "order_id",
                                "hktv_status",
                            ]
                            if c in sc_df.columns
                        ]
                        sc_df = sc_df[sc_cols].rename(
                            columns={
                                "category": "分類",
                                "scanned_at_hk": "首次掃描時間 (HKT)",
                                "operator": "操作員",
                                "scan_check_result": "掃描結果",
                                "store_code": "店鋪",
                                "route": "派送路線",
                                "tracking_id": "運單號碼 (Tracking ID)",
                                "order_id": "訂單編號",
                                "hktv_status": "目前狀態",
                            }
                        )
                        st.dataframe(sc_df, use_container_width=True, hide_index=True)

    except Exception as e:
        st.error(f"❌ 載入監控儀表板數據失敗：{str(e)}")

    if auto_ref:
        _trigger_auto_refresh_timer(30)
