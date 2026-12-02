# lc_tracking.py
import requests
import streamlit as st

from lc_config import (
    DEFAULT_ROUTE_STYLE,
    HKTV_OAPI_BASE_URL,
    ROLE_ADMIN,
    ROLE_OPERATOR,
)
from lc_engine import get_route_style, normalize_route
from lc_service import (
    _build_hktv_headers,
    _get_store_credentials,
    _normalize_hktv_datetime,
    fetch_all_rows,
    get_db,
    get_hk_now,
    record_waybill_status_change,
)

# 狀態中文名稱與五階段對應表
STATUS_DISPLAY_META = {
    "CONFIRMED": {
        "zh": "訂單已確認",
        "desc": "HKTVmall 系統已確認訂單，等待商戶理貨",
        "step": 1,
        "badge_bg": "#1565C0",
    },
    "ACKNOWLEDGED": {
        "zh": "商戶已接單",
        "desc": "倉庫已接收訂單，準備揀貨包裝",
        "step": 1,
        "badge_bg": "#0277BD",
    },
    "READY_TO_PICK": {
        "zh": "待揀貨",
        "desc": "貨品排入揀貨波次",
        "step": 1,
        "badge_bg": "#00838F",
    },
    "PACKED": {
        "zh": "倉庫已完成包裝",
        "desc": "已完成貨品包裝（包裝模組時間戳記）",
        "step": 2,
        "badge_bg": "#00695C",
    },
    "PICKED": {
        "zh": "倉庫上板完成 (PICKED)",
        "desc": "已完成最後防線掃描上板，等待交收出庫",
        "step": 3,
        "badge_bg": "#2E7D32",
    },
    "READY_TO_DELIVER": {
        "zh": "待交收送貨 (READY_TO_DELIVER)",
        "desc": "貨件已準備就緒，等待 HKTVmall 車隊交收",
        "step": 3,
        "badge_bg": "#388E3C",
    },
    "DISPATCHED": {
        "zh": "已從倉庫發出 (DISPATCHED)",
        "desc": "貨件已交收並離開倉庫前往集運中心",
        "step": 3,
        "badge_bg": "#EF6C00",
    },
    "IN_HUB": {
        "zh": "正式入倉 (IN_HUB)",
        "desc": "貨件已正式進入 HKTVmall 物流集運中心",
        "step": 4,
        "badge_bg": "#E65100",
    },
    "IN_ROUTE": {
        "zh": "派送中 (IN_ROUTE)",
        "desc": "貨件已入倉並進入派送流程",
        "step": 4,
        "badge_bg": "#6A1B9A",
    },
    "IN_ROUTE_FIXED": {
        "zh": "定點派送中 (IN_ROUTE_FIXED)",
        "desc": "貨件已入倉並正送往指定自提點 / O2O 門市",
        "step": 4,
        "badge_bg": "#6A1B9A",
    },
    "ORDER_COMPLETE": {
        "zh": "訂單完成 (ORDER_COMPLETE)",
        "desc": "客戶已收貨，全流程結案完成",
        "step": 5,
        "badge_bg": "#1B5E20",
    },
    "RECEIVED_BY_CUSTOMER": {
        "zh": "客戶已簽收 (RECEIVED_BY_CUSTOMER)",
        "desc": "客戶已確認收妥貨件，全流程結案完成",
        "step": 5,
        "badge_bg": "#1B5E20",
    },
    "CS_CANCEL": {
        "zh": "訂單已取消 (CS_CANCEL)",
        "desc": "客戶服務部已取消此訂單，切勿出貨",
        "step": -1,
        "badge_bg": "#C62828",
    },
}

# 依業務邏輯定義的五階段關鍵節點（第 2 階段「已包裝」預留待整合包裝模組）
STEPPER_STAGES = [
    (1, "1. 已下單/接單", "CONFIRMED / ACK"),
    (2, "2. 已包裝", "Pending（待整合包裝模組）"),
    (3, "3. 倉庫上板 (PICKED)", "LAST CHECKING / PICKED"),
    (4, "4. 正式入倉 (IN_HUB)", "IN_HUB"),
    (5, "5. 訂單完成", "ORDER_COMPLETE"),
]


def _is_admin_role() -> bool:
    role = str(st.session_state.get("role", ROLE_OPERATOR)).strip().lower()
    return role == ROLE_ADMIN.lower()


def _get_status_meta(status_code: str) -> dict:
    st_up = str(status_code or "UNKNOWN").strip().upper()
    if "CANCEL" in st_up:
        return STATUS_DISPLAY_META["CS_CANCEL"]
    return STATUS_DISPLAY_META.get(
        st_up,
        {
            "zh": st_up,
            "desc": f"HKTVmall 狀態：{st_up}",
            "step": 1,
            "badge_bg": "#455A64",
        },
    )


def _get_dispatch_schedule_note(warehouse_id: str) -> str:
    """根據倉庫尾碼取得對應發車時間提示文字"""
    wh = str(warehouse_id or "").strip().upper()
    if len(wh) >= 2 and wh[-2:].isdigit():
        suffix = int(wh[-2:])
        if 91 <= suffix <= 96:
            return "八小時計劃發車時間如下：1330 / 1500 - 1800 / 2230-2245"
        if 1 <= suffix <= 50:
            return "兩日集運發車時間如下：1500 - 1800"
    return ""


def refresh_single_waybill_from_hktv_api(tracking_id: str) -> tuple[bool, str]:
    """
    向 HKTVmall OpenAPI 即時查詢單張運單最新狀態，
    若有狀態變化則自動寫入 waybill_status_history 並更新 last_checking_waybills。
    """
    tid = str(tracking_id or "").strip()
    if not tid:
        return False, "運單號碼不可為空"

    client = get_db()
    wb_resp = (
        client.table("last_checking_waybills")
        .select("*")
        .eq("tracking_id", tid)
        .limit(1)
        .execute()
    )
    if not wb_resp.data:
        return False, f"資料庫找不到運單 {tid}，無法對應店鋪代號呼叫 API"

    row = wb_resp.data[0]
    store_code = str(row.get("store_code") or "").strip()
    order_id = str(row.get("order_id") or "").strip()
    old_status = str(row.get("hktv_status") or "").strip().upper()

    if not store_code or not order_id:
        return False, "資料庫缺少 store_code 或 order_id，無法即時查詢 API"

    u_id, p_key = _get_store_credentials(store_code)
    if not u_id or not p_key:
        return False, f"店鋪 {store_code} 缺少 API Key 或私鑰"

    try:
        headers = _build_hktv_headers(u_id, p_key, store_code)
        details_endpoint = f"{HKTV_OAPI_BASE_URL}/oapi/api/order/details"
        resp = requests.get(
            details_endpoint,
            headers=headers,
            json={"subOrderNumbers": [order_id]},
            timeout=20,
        )
        if resp.status_code != 200:
            return False, f"HKTVmall API 回應異常 (HTTP {resp.status_code})"

        d_json = resp.json()
        success_list = ((d_json.get("data") or {}).get("successList")) or []
        if not success_list:
            return False, f"HKTVmall API 未回傳訂單 {order_id} 明細"

        matched_order = None
        for item in success_list:
            if str(item.get("trackingId") or "").strip() == tid:
                matched_order = item
                break
        if matched_order is None:
            matched_order = success_list[0]

        new_status = str(matched_order.get("consignmentStatus") or "").strip().upper() or old_status
        now_hk = get_hk_now().strftime("%Y-%m-%d %H:%M:%S")

        raw_order_dt = (
            matched_order.get("orderDate")
            or matched_order.get("creationTime")
            or matched_order.get("createdDate")
            or matched_order.get("orderTime")
        )
        order_date_hk = _normalize_hktv_datetime(raw_order_dt) or row.get("order_date")

        update_payload = {
            "hktv_status": new_status,
            "synced_at_hk": now_hk,
        }
        if order_date_hk:
            update_payload["order_date"] = order_date_hk

        try:
            client.table("last_checking_waybills").update(update_payload).eq("tracking_id", tid).execute()
        except Exception:
            client.table("last_checking_waybills").update(
                {"hktv_status": new_status, "synced_at_hk": now_hk}
            ).eq("tracking_id", tid).execute()

        if new_status != old_status:
            record_waybill_status_change(
                tracking_id=tid,
                order_id=order_id,
                store_code=store_code,
                new_status=new_status,
                recorded_at_hk=now_hk,
                source="LIVE_TRACKING_API",
                remark=f"即時查詢偵測狀態變更：{old_status or 'N/A'} → {new_status}",
            )
            return True, f"已同步最新狀態：{old_status} → {new_status}（{now_hk} HKT）"

        return True, f"已向 HKTVmall 確認最新狀態：仍為 {new_status}（查詢時間：{now_hk} HKT）"

    except Exception as e:
        return False, f"即時查詢失敗：{str(e)}"


def get_waybill_tracking_timeline(tracking_id: str, packed_info: dict | None = None) -> dict | None:
    """
    核心運單時間軸彙整引擎（純資料層，供 Tab 5 與日後『星空搜索』共用）。
    packed_info 預留參數：日後整合包裝相片模組時可傳入 {'timestamp_hk': '...', 'operator': '...'}。
    """
    tid = str(tracking_id or "").strip()
    if not tid:
        return None

    client = get_db()
    wb_resp = (
        client.table("last_checking_waybills")
        .select("*")
        .eq("tracking_id", tid)
        .limit(1)
        .execute()
    )
    if not wb_resp.data:
        return None

    wb = wb_resp.data[0]
    order_id = str(wb.get("order_id") or "").strip()
    store_code = str(wb.get("store_code") or "").strip()
    warehouse_id = str(wb.get("warehouse_id") or "").strip()
    pickup_date = str(wb.get("pickup_date") or "").strip()[:10]
    current_status = str(wb.get("hktv_status") or "UNKNOWN").strip().upper()
    norm_route = normalize_route(str(wb.get("route") or ""))
    order_date_hk = str(wb.get("order_date") or "").strip()
    first_synced_hk = str(wb.get("first_synced_at_hk") or "").strip()
    last_synced_hk = str(wb.get("synced_at_hk") or "").strip()

    raw_events = []

    # 1) 客戶下單時間 (order_date)
    if order_date_hk and len(order_date_hk) >= 16:
        raw_events.append(
            {
                "timestamp_hk": order_date_hk[:19],
                "status": "CONFIRMED",
                "title": "訂單成立 (CONFIRMED)",
                "detail": f"客戶於 HKTVmall 下單（訂單編號：{order_id or '-'}）",
                "extra_note": "",
                "source": "HKTVmall 訂單系統",
                "operator": "-",
            }
        )

    # 2) 預留包裝模組時間點（日後由星空搜索傳入）
    has_packed_record = False
    if isinstance(packed_info, dict) and packed_info.get("timestamp_hk"):
        has_packed_record = True
        raw_events.append(
            {
                "timestamp_hk": str(packed_info["timestamp_hk"])[:19],
                "status": "PACKED",
                "title": "倉庫已完成包裝 (PACKED)",
                "detail": str(packed_info.get("detail") or "已完成貨品包裝並拍攝留底"),
                "extra_note": "",
                "source": "包裝影像系統",
                "operator": str(packed_info.get("operator") or "-"),
            }
        )

    # 3) 讀取 waybill_status_history
    history_statuses_seen = set()
    try:
        hist_rows = fetch_all_rows(
            client.table("waybill_status_history")
            .select("*")
            .eq("tracking_id", tid)
            .order("id", desc=False)
        )
        for h in hist_rows:
            st_code = str(h.get("hktv_status") or "").strip().upper()
            ts_str = str(h.get("recorded_at_hk") or "").strip()
            src = str(h.get("source") or "AUTO_SYNC").strip()
            op = str(h.get("operator") or "-").strip()
            rmk = str(h.get("remark") or "").strip()
            meta = _get_status_meta(st_code)
            history_statuses_seen.add(st_code)

            source_label_map = {
                "AUTO_SYNC": "系統定時同步偵測",
                "HALF_HOURLY_AUTO_SYNC": "每 30 分鐘自動同步偵測",
                "FAST_5MIN_IN_HUB_PATROL": "截單前 5 分鐘高頻巡邏偵測",
                "APP_BOOT_IN_HUB_PATROL": "系統啟動巡邏偵測",
                "CUTOFF_1305_SYNC": "13:05 截單同步偵測",
                "MANUAL_SYNC": "手動同步訂單偵測",
                "MMS_SCAN_UPDATE": "最後防線掃描回寫 MMS",
                "LIVE_TRACKING_API": "手動強制重抓 API",
            }
            raw_events.append(
                {
                    "timestamp_hk": ts_str,
                    "status": st_code,
                    "title": f"{meta['zh']} ({st_code})",
                    "detail": rmk if rmk else meta["desc"],
                    "extra_note": "",
                    "source": source_label_map.get(src, src),
                    "operator": op if op else "-",
                }
            )
    except Exception:
        pass

    # 4) 若無歷史表紀錄，補上系統首次抓單時間點
    if not history_statuses_seen and first_synced_hk and len(first_synced_hk) >= 16:
        raw_events.append(
            {
                "timestamp_hk": first_synced_hk[:19],
                "status": "SYNCED",
                "title": "系統首次接收運單資料",
                "detail": f"同步至最後防線資料庫（預計理貨日：{pickup_date or '-'}）",
                "extra_note": "",
                "source": "最後防線同步引擎",
                "operator": "-",
            }
        )

    # 5) 讀取倉庫現場掃描紀錄 (last_checking_logs)，並於此方框內附上對應發車時間提示
    dispatch_note = _get_dispatch_schedule_note(warehouse_id)
    try:
        log_rows = fetch_all_rows(
            client.table("last_checking_logs")
            .select("*")
            .eq("tracking_id", tid)
            .order("id", desc=False)
        )
        valid_scan_recorded = False
        for lg in log_rows:
            chk_res = str(lg.get("check_result") or "").strip().upper()
            scan_ts = str(lg.get("scanned_at_hk") or "").strip()
            op_name = str(lg.get("operator") or "STATION").strip()
            mms_st = str(lg.get("mms_sync_status") or "").strip().upper()
            mms_ts = str(lg.get("mms_synced_at_hk") or "").strip()

            if chk_res in ("PASS", "LATE_IN_HUB", "PRE_STOCK_OUT") and not valid_scan_recorded:
                valid_scan_recorded = True
                tag_txt = (
                    "（Pre Stock Out 預先上板）"
                    if chk_res == "PRE_STOCK_OUT"
                    else ("（遲入倉警示放行）" if chk_res == "LATE_IN_HUB" else "")
                )
                raw_events.append(
                    {
                        "timestamp_hk": scan_ts,
                        "status": "WAREHOUSE_SCANNED",
                        "title": f"倉庫最後防線刷碼上板{tag_txt}",
                        "detail": f"檢核通過，分發至【{norm_route}】路線板車",
                        "extra_note": dispatch_note,
                        "source": "倉庫現場掃描槍",
                        "operator": op_name,
                    }
                )

            if mms_st == "SUCCESS" and mms_ts and "PICKED" not in history_statuses_seen:
                raw_events.append(
                    {
                        "timestamp_hk": mms_ts,
                        "status": "PICKED",
                        "title": "倉庫上板完成 (PICKED)",
                        "detail": "系統已即時回寫 HKTVmall MMS 狀態為 PICKED",
                        "extra_note": "",
                        "source": "MMS API 自動回寫",
                        "operator": op_name,
                    }
                )
                history_statuses_seen.add("PICKED")
    except Exception:
        pass

    # 6) 確保目前最新狀態一定出現在時間軸最頂端
    if current_status and current_status not in history_statuses_seen:
        meta = _get_status_meta(current_status)
        fallback_ts = last_synced_hk or first_synced_hk or order_date_hk or get_hk_now().strftime("%Y-%m-%d %H:%M:%S")
        raw_events.append(
            {
                "timestamp_hk": fallback_ts[:19],
                "status": current_status,
                "title": f"{meta['zh']} ({current_status})",
                "detail": f"{meta['desc']}（最後確認時間）",
                "extra_note": "",
                "source": "HKTVmall 最新狀態",
                "operator": "-",
            }
        )

    indexed_events = list(enumerate(raw_events))
    indexed_events.sort(key=lambda pair: (pair[1]["timestamp_hk"], pair[0]), reverse=True)

    timeline = []
    seen_keys = set()
    for _, ev in indexed_events:
        dedup_k = (ev["timestamp_hk"], ev["status"], ev["title"])
        if dedup_k in seen_keys:
            continue
        seen_keys.add(dedup_k)
        timeline.append(ev)

    return {
        "tracking_id": tid,
        "order_id": order_id,
        "store_code": store_code,
        "warehouse_id": warehouse_id,
        "pickup_date": pickup_date,
        "route": norm_route,
        "current_status": current_status,
        "last_synced_hk": last_synced_hk,
        "has_packed_record": has_packed_record,
        "timeline": timeline,
    }


def _render_progress_stepper(current_status: str, has_packed_record: bool = False):
    """
    五階段橫向進度條：
    已下單/接單 -> 已包裝 (Pending 待整合) -> 倉庫上板 (PICKED) -> 正式入倉 (IN_HUB) -> 訂單完成
    """
    meta = _get_status_meta(current_status)
    cur_step = meta["step"]

    if cur_step == -1:
        st.markdown(
            '<div style="background-color:#8E0000; border:3px solid #FF5252; border-radius:12px; padding:14px 18px; text-align:center; margin:12px 0 18px 0;">'
            '<span style="font-size:20px; font-weight:900; color:#FFFFFF !important; -webkit-text-fill-color:#FFFFFF !important;">'
            "🚨 此運單已取消 (CS_CANCEL) — 貨態流程已終止"
            "</span>"
            "</div>",
            unsafe_allow_html=True,
        )
        return

    cols = st.columns(len(STEPPER_STAGES))
    for idx, (step_num, step_title, step_sub) in enumerate(STEPPER_STAGES):
        if step_num == 2 and not has_packed_record:
            bg = "#2A2A2E"
            border = "#FFB300"
            icon = "⏳"
            txt_col = "#FFE082"
            sub_txt = "Pending（待整合包裝模組）"
        else:
            is_done = step_num <= cur_step
            is_current = step_num == cur_step
            bg = "#1B5E20" if is_done else "#252526"
            border = "#81C784" if is_current else ("#4CAF50" if is_done else "#455A64")
            icon = "🔵" if is_current else ("✅" if is_done else "⚪")
            txt_col = "#FFFFFF" if is_done else "#90A4AE"
            sub_txt = step_sub

        with cols[idx]:
            card_html = (
                f'<div style="background-color:{bg}; border:3px solid {border}; border-radius:12px; padding:12px 8px; text-align:center; margin-bottom:10px;">'
                f'<div style="font-size:15px; font-weight:900; color:{txt_col} !important; -webkit-text-fill-color:{txt_col} !important;">{icon} {step_title}</div>'
                f'<div style="font-size:12px; font-weight:700; color:#CFD8DC !important; -webkit-text-fill-color:#CFD8DC !important; margin-top:4px;">{sub_txt}</div>'
                "</div>"
            )
            st.markdown(card_html, unsafe_allow_html=True)


def _render_vertical_timeline(timeline: list):
    """垂直狀態變更時間軸（無前導空白縮排，避免被 Streamlit Markdown 誤判為程式碼區塊）"""
    if not timeline:
        st.info("ℹ️ 暫無狀態時間點紀錄。")
        return

    for idx, ev in enumerate(timeline):
        is_latest = idx == 0
        is_in_hub = ev.get("status") == "IN_HUB"

        if is_in_hub:
            card_bg = "#3E2723"
            border_col = "#FF9800"
            dot_icon = "🏭"
        elif is_latest:
            card_bg = "#1E3A5F"
            border_col = "#4FC3F7"
            dot_icon = "🟢"
        else:
            card_bg = "#252526"
            border_col = "#455A64"
            dot_icon = "⚪"

        badges = ""
        if is_in_hub:
            badges += (
                '<span style="background-color:#EF6C00; color:#FFFFFF !important; -webkit-text-fill-color:#FFFFFF !important; '
                'font-size:12px; font-weight:900; padding:2px 10px; border-radius:999px; margin-left:8px;">正式入倉憑證</span>'
            )
        if is_latest:
            badges += (
                '<span style="background-color:#0288D1; color:#FFFFFF !important; -webkit-text-fill-color:#FFFFFF !important; '
                'font-size:12px; font-weight:800; padding:2px 10px; border-radius:999px; margin-left:8px;">最新進度</span>'
            )

        extra_note = str(ev.get("extra_note") or "").strip()
        extra_note_html = (
            f'<div style="font-size:14px; font-weight:800; color:#FFD54F !important; -webkit-text-fill-color:#FFD54F !important; margin-top:4px;">🚚 {extra_note}</div>'
            if extra_note
            else ""
        )

        op_txt = f" ｜ 操作員：<b>{ev['operator']}</b>" if ev.get("operator") and ev["operator"] != "-" else ""

        row_html = (
            '<div style="display:flex; align-items:stretch; margin-bottom:10px;">'
            f'<div style="width:195px; min-width:195px; padding:12px 12px 12px 4px; text-align:right; border-right:3px solid {border_col};">'
            f'<div style="font-size:16px; font-weight:900; color:#FFFFFF !important; -webkit-text-fill-color:#FFFFFF !important;">{ev["timestamp_hk"]}</div>'
            '<div style="font-size:12px; color:#90A4AE !important; -webkit-text-fill-color:#90A4AE !important;">HKT (UTC+8)</div>'
            "</div>"
            f'<div style="flex:1; background-color:{card_bg}; border:2px solid {border_col}; border-radius:12px; padding:12px 16px; margin-left:14px;">'
            f'<div style="font-size:18px; font-weight:900; color:#FFFFFF !important; -webkit-text-fill-color:#FFFFFF !important;">{dot_icon} {ev["title"]} {badges}</div>'
            f'<div style="font-size:15px; color:#E0E0E0 !important; -webkit-text-fill-color:#E0E0E0 !important; margin-top:4px;">{ev["detail"]}</div>'
            f"{extra_note_html}"
            f'<div style="font-size:13px; color:#90A4AE !important; -webkit-text-fill-color:#90A4AE !important; margin-top:6px;">來源：<b>{ev["source"]}</b>{op_txt}</div>'
            "</div>"
            "</div>"
        )
        st.markdown(row_html, unsafe_allow_html=True)


def render_tracking_tab():
    """Tab 5：單筆運單狀態時間軸追蹤（預設讀取本地資料庫節省 API 流量，保留手動強制重抓按鈕）"""
    if not _is_admin_role():
        st.error("🔒 **權限不足**：運單追蹤 (Waybill Tracking) 僅限 **Admin** 管理員使用，請切換 Admin 帳號登入。")
        return

    st.subheader("📦 運單追蹤 (Waybill Tracking)")
    st.caption("預設直接讀取背景自動巡邏同步之資料庫紀錄（零額外 API 流量）；如需即時問 HKTVmall 可點擊右側「🔄 強制重抓 API」。")

    st.session_state.setdefault("trk_current_tid", "")

    q_c1, q_c2, q_c3 = st.columns([3.2, 1.2, 1.2])
    with q_c1:
        input_tid = st.text_input(
            "🔍 輸入運單號碼 (Waybill / Tracking ID)",
            value=st.session_state["trk_current_tid"],
            placeholder="例如：8327061538（支援直接刷碼或貼上）...",
            key="trk_tid_input_box",
        )
    with q_c2:
        st.markdown("<br>", unsafe_allow_html=True)
        search_btn = st.button("🔎 查詢軌跡", type="primary", use_container_width=True, key="trk_search_btn")
    with q_c3:
        st.markdown("<br>", unsafe_allow_html=True)
        force_api_btn = st.button("🔄 強制重抓 API", use_container_width=True, key="trk_force_api_btn")

    clean_tid = input_tid.strip()

    if search_btn and clean_tid:
        st.session_state["trk_current_tid"] = clean_tid

    if force_api_btn and clean_tid:
        st.session_state["trk_current_tid"] = clean_tid
        with st.spinner(f"正在向 HKTVmall API 查詢運單 {clean_tid} 最新狀態..."):
            ok, api_msg = refresh_single_waybill_from_hktv_api(clean_tid)
            if ok:
                st.toast(f"✅ {api_msg}")
            else:
                st.warning(f"⚠️ 即時連線提示：{api_msg}（以下顯示資料庫已記錄之歷程）")

    active_tid = st.session_state.get("trk_current_tid", "").strip()
    if not active_tid:
        st.info("👆 請在上方輸入運單號碼 (Tracking ID) 並點擊「🔎 查詢軌跡」。")
        return

    track_data = get_waybill_tracking_timeline(active_tid)
    if not track_data:
        st.error(f"❌ 資料庫 `last_checking_waybills` 找不到運單號碼 **{active_tid}**（請先確認運單號碼是否正確，或於 Tab 1 同步對應日期訂單）。")
        return

    cur_status = track_data["current_status"]
    st_meta = _get_status_meta(cur_status)
    route_name = track_data["route"]
    route_style = get_route_style(route_name) if route_name else DEFAULT_ROUTE_STYLE

    # 1. 簡潔運單基本資訊卡
    header_html = (
        '<div style="background-color:#252526; border:2px solid #546E7A; border-radius:16px; padding:18px 22px; margin:12px 0;">'
        '<div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:12px;">'
        "<div>"
        '<div style="font-size:13px; color:#90A4AE !important; -webkit-text-fill-color:#90A4AE !important;">運單號碼 (WAYBILL NUMBER)</div>'
        f'<div style="font-size:32px; font-weight:900; color:#FFFFFF !important; -webkit-text-fill-color:#FFFFFF !important; letter-spacing:1px;">{track_data["tracking_id"]}</div>'
        "</div>"
        '<div style="display:flex; align-items:center; gap:12px;">'
        f'<div style="background-color:{route_style["bg"]}; border:3px solid {route_style["border"]}; border-radius:10px; padding:8px 16px; text-align:center;">'
        '<div style="font-size:11px; font-weight:800; color:#000000 !important; -webkit-text-fill-color:#000000 !important;">派送路線</div>'
        f'<div style="font-size:20px; font-weight:900; color:#000000 !important; -webkit-text-fill-color:#000000 !important;">{route_name}</div>'
        "</div>"
        f'<div style="background-color:{st_meta["badge_bg"]}; border:2px solid #FFFFFF; border-radius:10px; padding:8px 18px; text-align:center;">'
        '<div style="font-size:11px; font-weight:800; color:#E0E0E0 !important; -webkit-text-fill-color:#E0E0E0 !important;">目前最新狀態</div>'
        f'<div style="font-size:20px; font-weight:900; color:#FFFFFF !important; -webkit-text-fill-color:#FFFFFF !important;">{st_meta["zh"]} ({cur_status})</div>'
        "</div>"
        "</div>"
        "</div>"
        '<div style="margin-top:14px; padding-top:12px; border-top:1px solid #455A64; font-size:15px; color:#CFD8DC !important; -webkit-text-fill-color:#CFD8DC !important;">'
        f'訂單編號：<b>{track_data["order_id"] or "-"}</b> ｜ '
        f'店鋪代號：<b>{track_data["store_code"] or "-"}</b> ｜ '
        f'倉庫 ID：<b>{track_data["warehouse_id"] or "-"}</b> ｜ '
        f'預計理貨日：<b>{track_data["pickup_date"] or "-"}</b> ｜ '
        f'最後同步 (HKT)：<b>{track_data["last_synced_hk"] or "-"}</b>'
        "</div>"
        "</div>"
    )
    st.markdown(header_html, unsafe_allow_html=True)

    # 2. 五階段進度條（含第 2 階段「已包裝 Pending」）
    _render_progress_stepper(cur_status, has_packed_record=track_data["has_packed_record"])

    # 3. 狀態變更時間軸
    st.markdown("##### 🕒 狀態變更時間軸 (Status Timeline · HKT UTC+8)")
    _render_vertical_timeline(track_data["timeline"])
