# lc_reports.py
import io
from datetime import date, timedelta

import openpyxl
import pandas as pd
import streamlit as st
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side

from lc_config import ROLE_ADMIN, ROLE_OPERATOR
from lc_service import (
    fetch_all_rows,
    get_db,
    get_hk_now,
    is_ignored_tracking_id,
)

# ==========================================
# 📋 報表權限註冊表 (Report Registry & RBAC)
# ==========================================
REPORT_REGISTRY = {
    "POD_WAYBILL_LIST": {
        "title": "📄 HKTVmall 交收簽收單 (POD Waybill List — 17:00–17:45 蓋章交收專用)",
        "allowed_roles": [ROLE_ADMIN],
    },
}

# ==========================================
# 📋 POD 交收報表款式定義（一律以所選 Pick up date 為準）
# ==========================================
POD_REPORT_STYLES = {
    "STYLE_1_01_50_TODAY": {
        "label": "款式 1：01-50 倉 — 兩日集運",
        "short_tag": "01-50_Consolidation",
        "wh_range": "01-50",
        "mode": "STYLE_1",
    },
    "STYLE_2_91_96_TODAY": {
        "label": "款式 2：91-96 倉 — 即日單 (Pick up date 前一日 22:01 至 當日 13:01)",
        "short_tag": "91-96_SameDay",
        "wh_range": "91-96",
        "mode": "STYLE_2",
    },
    "STYLE_3_91_96_TOMORROW": {
        "label": "款式 3：91-96 倉 — 隔日／預約理貨 (截單至 Pick up date 前一日 22:00)",
        "short_tag": "91-96_NextDay",
        "wh_range": "91-96",
        "mode": "STYLE_3",
    },
}


def _get_current_role() -> str:
    return str(st.session_state.get("role", ROLE_OPERATOR)).strip()


def _is_admin_role() -> bool:
    return _get_current_role().lower() == ROLE_ADMIN.lower()


def _can_access_report(report_key: str) -> bool:
    cfg = REPORT_REGISTRY.get(report_key, {})
    allowed = [r.strip().lower() for r in cfg.get("allowed_roles", [ROLE_ADMIN])]
    return _get_current_role().lower() in allowed


def _load_warehouse_floor_map() -> dict:
    """
    從 warehouse_config 讀取嚴格的倉庫樓層對照表：
    回傳: {warehouse_id: operational_group}（例如 {'H079900191': '5F', 'B041300191': '3F'}）
    """
    client = get_db()
    rows = fetch_all_rows(client.table("warehouse_config").select("warehouse_id, operational_group"))
    wh_to_floor = {}
    for r in rows:
        grp = str(r.get("operational_group") or "").strip().upper()
        wh_id = str(r.get("warehouse_id") or "").strip().upper()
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


def _sanitize_excel_sheet_name(raw_name: str, existing_names: set) -> str:
    """轉換路線名稱為合法 Excel 工作表名稱（例如 青衣 9/F -> 青衣 9-F）"""
    cleaned = str(raw_name or "未指定路線").strip() or "未指定路線"
    for bad_ch in ["/", "\\", "?", "*", "[", "]", ":"]:
        cleaned = cleaned.replace(bad_ch, "-")
    cleaned = cleaned[:31]

    candidate = cleaned
    counter = 2
    while candidate in existing_names:
        suffix = f"_{counter}"
        candidate = f"{cleaned[: 31 - len(suffix)]}{suffix}"
        counter += 1
    existing_names.add(candidate)
    return candidate


def _extract_order_timestamp_hk(row: dict) -> tuple[str, str]:
    """
    取得運單用於截單時間窗判定的時間戳記 (HKT)。
    回傳: (timestamp_str, source_type: 'ORDER_DATE' | 'FIRST_SYNCED' | 'NONE')
    """
    od = str(row.get("order_date") or "").strip()
    if len(od) >= 16:
        norm_od = f"{od[:10]} {od[11:19]}" if len(od) >= 19 else f"{od[:10]} {od[11:16]}:00"
        return norm_od, "ORDER_DATE"

    fs = str(row.get("first_synced_at_hk") or "").strip()
    if len(fs) >= 16:
        norm_fs = f"{fs[:10]} {fs[11:19]}" if len(fs) >= 19 else f"{fs[:10]} {fs[11:16]}:00"
        return norm_fs, "FIRST_SYNCED"

    return "", "NONE"


def query_pod_waybills(
    selected_pickup_date: date,
    style_key: str,
    floor_group: str,
) -> tuple[list, dict, str, pd.DataFrame]:
    """
    依所選 Pick up date、報表款式 (1/2/3) 與樓層 (3F/5F) 查詢有效運單（自動排除英文字母開頭運單）。
    """
    if not _is_admin_role():
        raise PermissionError("權限不足：此報表僅限 Admin 管理員執行。")

    style_cfg = POD_REPORT_STYLES[style_key]
    mode = style_cfg["mode"]
    prev_date_str = (selected_pickup_date - timedelta(days=1)).strftime("%Y-%m-%d")
    pickup_date_str = selected_pickup_date.strftime("%Y-%m-%d")
    target_floor = str(floor_group or "").strip().upper()

    win_start_hk = f"{prev_date_str} 22:01:00"
    win_end_hk = f"{pickup_date_str} 13:01:59"
    style3_cutoff_hk = f"{prev_date_str} 22:00:59"

    wh_to_floor = _load_warehouse_floor_map()
    client = get_db()

    q = (
        client.table("last_checking_waybills")
        .select("*")
        .eq("pickup_date", pickup_date_str)
    )
    rows = fetch_all_rows(q)

    matched = []
    stats = {
        "mode": mode,
        "excluded_count": 0,
        "by_order_date_cnt": 0,
        "by_first_sync_cnt": 0,
        "by_legacy_pickup_cnt": 0,
        "win_start_hk": win_start_hk,
        "win_end_hk": win_end_hk,
        "style3_cutoff_hk": style3_cutoff_hk,
    }
    unmapped_records = []

    for r in rows:
        tid = str(r.get("tracking_id") or "").strip()
        if not tid or is_ignored_tracking_id(tid):
            continue

        sc = str(r.get("store_code") or "").strip().upper()
        raw_wh = str(r.get("warehouse_id") or "").strip().upper()
        p_date = str(r.get("pickup_date") or "").strip()[:10]
        status = str(r.get("hktv_status") or "UNKNOWN").strip().upper() or "UNKNOWN"

        if p_date != pickup_date_str:
            continue

        if status == "CS_CANCEL" or "CS_CANCEL" in status:
            stats["excluded_count"] += 1
            continue

        mapped_floor = wh_to_floor.get(raw_wh, "")
        if not mapped_floor:
            unmapped_records.append(
                {
                    "store_code": sc or "-",
                    "warehouse_id": raw_wh or "(空值 — API 未回傳)",
                    "hktv_status": status,
                }
            )
            continue

        if not _match_warehouse_range(raw_wh, style_cfg["wh_range"]):
            continue

        if mapped_floor != target_floor:
            stats["excluded_count"] += 1
            continue

        if mode == "STYLE_2":
            ts_val, ts_src = _extract_order_timestamp_hk(r)
            if ts_src in ("ORDER_DATE", "FIRST_SYNCED"):
                if not (win_start_hk <= ts_val <= win_end_hk):
                    stats["excluded_count"] += 1
                    continue
                if ts_src == "ORDER_DATE":
                    stats["by_order_date_cnt"] += 1
                else:
                    stats["by_first_sync_cnt"] += 1
            else:
                stats["by_legacy_pickup_cnt"] += 1

        elif mode == "STYLE_3":
            ts_val, ts_src = _extract_order_timestamp_hk(r)
            if ts_src in ("ORDER_DATE", "FIRST_SYNCED"):
                if ts_val > style3_cutoff_hk:
                    stats["excluded_count"] += 1
                    continue
                if ts_src == "ORDER_DATE":
                    stats["by_order_date_cnt"] += 1
                else:
                    stats["by_first_sync_cnt"] += 1
            else:
                stats["by_legacy_pickup_cnt"] += 1

        raw_route = str(r.get("route") or "").strip() or "未指定路線"
        matched.append(
            {
                "tracking_id": tid,
                "order_id": str(r.get("order_id") or "").strip(),
                "store_code": sc,
                "warehouse_id": raw_wh,
                "pickup_date": p_date,
                "hktv_status": status,
                "route": raw_route,
                "floor": target_floor,
            }
        )

    matched.sort(key=lambda x: x["tracking_id"])

    if unmapped_records:
        unmapped_df = (
            pd.DataFrame(unmapped_records)
            .groupby(["store_code", "warehouse_id", "hktv_status"], as_index=False)
            .size()
            .rename(
                columns={
                    "store_code": "店鋪代號",
                    "warehouse_id": "倉庫 ID",
                    "hktv_status": "HKTV_STATUS",
                    "size": "未歸屬樓層件數",
                }
            )
            .sort_values(by="未歸屬樓層件數", ascending=False)
        )
    else:
        unmapped_df = pd.DataFrame()

    return matched, stats, pickup_date_str, unmapped_df


def _lookup_single_waybill_diagnostic(tracking_id: str) -> dict:
    """在資料庫查詢單一運單完整欄位，協助排查為何未出現在報表內"""
    tid = str(tracking_id or "").strip()
    if not tid:
        return {}
    if is_ignored_tracking_id(tid):
        return {"found": False, "tracking_id": f"{tid}（英文字母開頭運單，系統已自動忽略）"}
    wh_to_floor = _load_warehouse_floor_map()
    client = get_db()
    resp = (
        client.table("last_checking_waybills")
        .select("*")
        .eq("tracking_id", tid)
        .limit(1)
        .execute()
    )
    if not resp.data:
        return {"found": False, "tracking_id": tid}

    row = resp.data[0]
    sc = str(row.get("store_code") or "").strip().upper()
    raw_wh = str(row.get("warehouse_id") or "").strip().upper()
    mapped_floor = wh_to_floor.get(raw_wh, "")
    return {
        "found": True,
        "tracking_id": tid,
        "order_id": row.get("order_id", "-"),
        "store_code": sc or "-",
        "warehouse_id": raw_wh or "(空值 — API 未回傳)",
        "configured_floor": mapped_floor if mapped_floor else "UNMAPPED (warehouse_config 未設定此倉庫)",
        "pickup_date": row.get("pickup_date", "-"),
        "order_date": row.get("order_date") or "(尚未有此欄位或未同步)",
        "first_synced_at_hk": row.get("first_synced_at_hk") or "(尚未有此欄位或未同步)",
        "synced_at_hk": row.get("synced_at_hk", "-"),
        "hktv_status": row.get("hktv_status", "-"),
        "route": row.get("route", "-"),
    }


def _populate_pod_worksheet(
    ws,
    header_line_2: str,
    waybill_numbers: list,
):
    """
    依照 POD 交收範本格式寫入單一工作表：
    - Row 1: Waybill Number (新細明體 14pt Bold)
    - Row 2 (A2:B2): Pick up date / Pick up date - 路線 (新細明體 12pt Bold, #E9ECEF)
    - Row 3 (A3:B3): Shoptoplus Ltd: Pick ( N ) (新細明體 12pt Bold, #E9ECEF)
    - Row 4+: 每列 4 欄排列運單號碼，每列高度 24 (32px)，儲存格文字置中 (center/center)，四欄等寬 24.29 (175px)
    """
    font_title = Font(name="新細明體", size=14, bold=True)
    font_sub = Font(name="新細明體", size=12, bold=True)
    font_cell = Font(name="新細明體", size=12, bold=False)

    fill_sub = PatternFill(fill_type="solid", start_color="E9ECEF", end_color="E9ECEF")
    align_left = Alignment(horizontal="left", vertical="center")
    align_center = Alignment(horizontal="center", vertical="center")

    thin_side = Side(style="thin", color="000000")
    grid_border = Border(top=thin_side, bottom=thin_side, left=thin_side, right=thin_side)

    ws.row_dimensions[1].height = 19.5
    ws["A1"] = "Waybill Number"
    ws["A1"].font = font_title
    ws["A1"].alignment = align_left

    ws.row_dimensions[2].height = 16.5
    ws.merge_cells("A2:B2")
    ws["A2"] = header_line_2
    ws["A2"].font = font_sub
    ws["A2"].alignment = align_left
    ws["A2"].fill = fill_sub
    ws["B2"].fill = fill_sub

    ws.row_dimensions[3].height = 16.5
    ws.merge_cells("A3:B3")
    ws["A3"] = f"Shoptoplus Ltd: Pick ( {len(waybill_numbers)} )"
    ws["A3"].font = font_sub
    ws["A3"].alignment = align_left
    ws["A3"].fill = fill_sub
    ws["B3"].fill = fill_sub

    for idx, tid in enumerate(waybill_numbers):
        r = 4 + (idx // 4)
        c = 1 + (idx % 4)
        ws.row_dimensions[r].height = 24
        cell = ws.cell(row=r, column=c, value=str(tid))
        cell.data_type = "s"
        cell.font = font_cell
        cell.alignment = align_center
        cell.border = grid_border

    for col_letter in ("A", "B", "C", "D"):
        ws.column_dimensions[col_letter].width = 24.29

    ws.page_setup.orientation = ws.ORIENTATION_PORTRAIT
    ws.page_setup.paperSize = ws.PAPERSIZE_A4
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 0
    ws.page_margins.left = 0.25
    ws.page_margins.right = 0.25
    ws.page_margins.top = 0.75
    ws.page_margins.bottom = 0.75


def build_pod_excel_bytes(
    waybills: list,
    pickup_date_str: str,
) -> bytes:
    """建立完整多工作表 POD Excel 檔案（首頁 Waybill List + 各派送路線分頁）"""
    wb = openpyxl.Workbook()
    existing_sheets = set()

    ws_all = wb.active
    ws_all.title = "Waybill List"
    existing_sheets.add("Waybill List")

    all_tids = [w["tracking_id"] for w in waybills]
    _populate_pod_worksheet(
        ws=ws_all,
        header_line_2=pickup_date_str,
        waybill_numbers=all_tids,
    )

    route_groups = {}
    for w in waybills:
        rt = w["route"]
        route_groups.setdefault(rt, []).append(w["tracking_id"])

    sorted_routes = sorted(route_groups.items(), key=lambda item: (-len(item[1]), item[0]))

    for raw_route, tids in sorted_routes:
        sheet_title = _sanitize_excel_sheet_name(raw_route, existing_sheets)
        ws_rt = wb.create_sheet(title=sheet_title)
        _populate_pod_worksheet(
            ws=ws_rt,
            header_line_2=f"{pickup_date_str} - {raw_route}",
            waybill_numbers=tids,
        )

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _on_pod_style_change():
    """切換報表款式時自動帶出對應的預設 Pick up date（款式 3 自動帶出明日，其餘帶出今日）"""
    chosen = st.session_state.get("rc_pod_style", "")
    today_hk = get_hk_now().date()
    if chosen == "STYLE_3_91_96_TOMORROW":
        st.session_state["rc_pod_pickup_date"] = today_hk + timedelta(days=1)
    else:
        st.session_state["rc_pod_pickup_date"] = today_hk


def _render_pod_waybill_report():
    """POD 交收簽收單操作面板（僅限 Admin 角色存取）"""
    if not _can_access_report("POD_WAYBILL_LIST"):
        st.session_state.pop("rc_pod_latest", None)
        st.error("🔒 **權限不足**：此報表（HKTVmall 交收簽收單 POD）僅限 **Admin** 管理員存取，請切換 Admin 帳號登入。")
        return

    st.markdown("#### 📄 HKTVmall 交收簽收單 (POD Waybill List)")
    st.caption(
        "狀態規則：唯獨排除 CS_CANCEL（其餘狀態全數納入） ｜ 樓層規則：嚴格按 warehouse_config 之 warehouse_id 對應 3F / 5F ｜ 款式 2 即日單：Pick up date 前一日 22:01 至 當日 13:01 (HKT)。"
    )

    st.session_state.setdefault("rc_pod_pickup_date", get_hk_now().date())

    c1, c2, c3, c4 = st.columns([1.0, 3.1, 1.2, 1.2])
    with c1:
        selected_floor = st.radio(
            "🏢 選擇樓層 (Floor)",
            options=["3F", "5F"],
            horizontal=True,
            key="rc_pod_floor",
        )
    with c2:
        selected_style = st.selectbox(
            "📋 選擇報表款式 (Report Style)",
            options=list(POD_REPORT_STYLES.keys()),
            format_func=lambda k: POD_REPORT_STYLES[k]["label"],
            on_change=_on_pod_style_change,
            key="rc_pod_style",
        )
    with c3:
        selected_pickup_date = st.date_input(
            "📅 Pick up date",
            key="rc_pod_pickup_date",
        )
    with c4:
        st.markdown("<br>", unsafe_allow_html=True)
        gen_btn = st.button(
            "🚀 產生 POD 報表",
            type="primary",
            use_container_width=True,
            key="rc_pod_generate_btn",
        )

    if gen_btn:
        try:
            with st.spinner(f"正在查詢 {selected_floor} Pick up date {selected_pickup_date} 符合條件之運單並建立 POD Excel..."):
                waybills, stats, pickup_date_str, unmapped_df = query_pod_waybills(
                    selected_pickup_date=selected_pickup_date,
                    style_key=selected_style,
                    floor_group=selected_floor,
                )
                excel_bytes = build_pod_excel_bytes(
                    waybills=waybills,
                    pickup_date_str=pickup_date_str,
                )
                style_tag = POD_REPORT_STYLES[selected_style]["short_tag"]
                file_name = f"pickup_date_waybill_list_{selected_floor}_{style_tag}_{pickup_date_str}.xlsx"

                st.session_state["rc_pod_latest"] = {
                    "waybills": waybills,
                    "stats": stats,
                    "pickup_date_str": pickup_date_str,
                    "floor": selected_floor,
                    "style_label": POD_REPORT_STYLES[selected_style]["label"],
                    "excel_bytes": excel_bytes,
                    "unmapped_df": unmapped_df,
                    "file_name": file_name,
                }
        except Exception as e:
            st.error(f"❌ 產生 POD 報表失敗：{str(e)}")

    latest = st.session_state.get("rc_pod_latest")
    if isinstance(latest, dict) and "excel_bytes" in latest:
        wbs = latest.get("waybills", [])
        stats = latest.get("stats", {})
        mode = stats.get("mode", "")
        total_qty = len(wbs)
        floor_txt = latest.get("floor", "-")
        style_txt = latest.get("style_label", "-")
        pickup_dt_txt = latest.get("pickup_date_str", "-")
        file_name_txt = latest.get("file_name", "POD_Waybill_List.xlsx")
        unmapped_df = latest.get("unmapped_df", pd.DataFrame())

        if mode == "STYLE_2":
            win_info = f" ｜ 即日單時間窗：**{stats.get('win_start_hk')} ~ {stats.get('win_end_hk')}**"
        elif mode == "STYLE_3":
            win_info = f" ｜ 截單時間：**{stats.get('style3_cutoff_hk')} 前**"
        else:
            win_info = ""

        st.success(
            f"✅ 已產生 **{floor_txt}** ｜ **{style_txt}** ｜ "
            f"Pick up date：**{pickup_dt_txt}**{win_info} ｜ 列入運單：**{total_qty}** 件"
        )

        if mode in ("STYLE_2", "STYLE_3"):
            od_cnt = stats.get("by_order_date_cnt", 0)
            fs_cnt = stats.get("by_first_sync_cnt", 0)
            lg_cnt = stats.get("by_legacy_pickup_cnt", 0)
            st.info(
                f"⏱️ **截單時間判定來源**：按 HKTVmall 下單時間 (`order_date`) **{od_cnt}** 筆 ｜ "
                f"按首次抓取時間 (`first_synced_at_hk`) **{fs_cnt}** 筆 ｜ "
                f"舊資料相容退回 (`pickup_date`) **{lg_cnt}** 筆"
            )
            if lg_cnt > 0:
                st.warning(
                    "⚠️ 偵測到部分舊資料尚未記錄下單時間 (`order_date`)。請確認已在 Supabase 執行新增 `order_date` / `first_synced_at_hk` 欄位 SQL，並於 Tab 1 按一次「立即獲取訂單」補齊下單時間！"
                )

        m1, m2, m3 = st.columns(3)
        m1.metric("🏢 樓層", floor_txt)
        m2.metric("📅 Pick up date", pickup_dt_txt)
        m3.metric("📦 Pick 總件數", total_qty)

        st.download_button(
            label=f"📥 下載 POD Excel 報表 ({file_name_txt})",
            data=latest["excel_bytes"],
            file_name=file_name_txt,
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            type="primary",
            use_container_width=True,
            key="rc_pod_download_btn",
        )

        if isinstance(unmapped_df, pd.DataFrame) and not unmapped_df.empty:
            st.warning("⚠️ 發現以下倉庫 ID 在 `warehouse_config` 尚未設定樓層 (3F/5F) 或為空值，已嚴格隔離不混入報表（請確認是否需建立倉庫設定）：")
            st.dataframe(unmapped_df, use_container_width=True, hide_index=True)

    st.divider()
    with st.expander("🔎 單筆運單落差診斷（輸入任一張未出現在報表內的運單號碼，立即查看資料庫欄位）", expanded=False):
        lk_c1, lk_c2 = st.columns([3, 1])
        with lk_c1:
            probe_tid = st.text_input(
                "輸入運單號碼 (Tracking ID)",
                placeholder="例如：8317329827",
                key="rc_probe_tid_input",
            )
        with lk_c2:
            st.markdown("<br>", unsafe_allow_html=True)
            probe_btn = st.button("🔍 查詢此運單", use_container_width=True, key="rc_probe_tid_btn")

        if probe_btn and probe_tid.strip():
            info = _lookup_single_waybill_diagnostic(probe_tid.strip())
            if not info.get("found"):
                st.error(f"❌ 資料庫 `last_checking_waybills` 找不到運單 **{info.get('tracking_id')}**（尚未同步進資料庫）。")
            else:
                st.json(info)


def render_report_center_tab():
    """Tab 3：Report Center 報表中心主畫面（預留多報表與角色權限擴充架構）"""
    st.subheader("📊 Report Center（報表中心）")
    st.caption("集中管理每日倉務交收簽收單 (POD) 與營運對賬報表。")

    report_keys = list(REPORT_REGISTRY.keys())
    selected_report_key = st.selectbox(
        "📑 選擇報表類型 (Select Report)",
        options=report_keys,
        format_func=lambda k: (
            f"{REPORT_REGISTRY[k]['title']}  [👑 僅限 Admin]"
            if REPORT_REGISTRY[k]["allowed_roles"] == [ROLE_ADMIN]
            else REPORT_REGISTRY[k]["title"]
        ),
        key="rc_report_type_select",
    )

    st.divider()

    if selected_report_key == "POD_WAYBILL_LIST":
        _render_pod_waybill_report()
