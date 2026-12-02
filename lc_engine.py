# lc_engine.py
from datetime import datetime, timedelta
from typing import Any, Dict, List, Tuple

import pandas as pd

from lc_config import (
    DEFAULT_ROUTE_STYLE,
    LATE_IN_HUB_CUTOFF,
    MMS_AUTO_UPDATE_ENABLED,
    MMS_SOURCE_STATUSES,
    MMS_TARGET_STATUS,
    MMS_TRIGGER_CHECK_RESULTS,
    PRE_STOCK_OUT_DAYS,
    PREFERRED_STATUS_ORDER,
    ROUTE_COLOR_MAP,
)
from lc_service import (
    enqueue_mms_status_update,
    fetch_all_rows,
    get_db,
    get_hk_now,
    is_ignored_tracking_id,
)


def normalize_route(raw_route: str) -> str:
    """標準化派送路線名稱，並將「屯門」與「屯門 (澳門)」合併為「屯門」"""
    r = str(raw_route or "").strip()
    if not r:
        return "未指定路線"
    if "屯門" in r:
        return "屯門"
    compact = r.replace(" ", "")
    if "青衣9/F" in compact:
        return "青衣 9/F"
    if "青衣8/F" in compact:
        return "青衣 8/F"
    return r


def get_route_style(normalized_route: str) -> dict:
    return ROUTE_COLOR_MAP.get(normalized_route, DEFAULT_ROUTE_STYLE)


def _evaluate_mms_trigger(
    check_result: str,
    hktv_status: str,
    order_id: str,
    store_code: str,
) -> Tuple[bool, str, str, str]:
    """
    判斷該次掃描是否符合觸發 MMS 狀態更新條件（支援 CONFIRMED 與 ACKNOWLEDGED）。
    回傳: (是否推送, init_mms_status, init_mms_target, init_mms_msg)
    """
    if not MMS_AUTO_UPDATE_ENABLED:
        return False, "SKIPPED", "", "系統設定已停用 MMS 自動更新"

    if check_result not in MMS_TRIGGER_CHECK_RESULTS:
        if check_result == "PRE_STOCK_OUT":
            return False, "SKIPPED", "", "Pre Stock Out (Today+2) 預先上板，暫不推送 MMS"
        return False, "SKIPPED", "", f"檢核結果為 {check_result}，不推送 MMS"

    if hktv_status not in MMS_SOURCE_STATUSES:
        allowed_txt = " / ".join(MMS_SOURCE_STATUSES)
        return False, "SKIPPED", "", f"運單狀態為 {hktv_status}（非 {allowed_txt}），無需更新"

    if not order_id or not store_code:
        return False, "SKIPPED", "", "缺少 order_id 或 store_code，無法推送 MMS"

    return (
        True,
        "PENDING",
        MMS_TARGET_STATUS,
        f"已排入背景佇列：{hktv_status} → {MMS_TARGET_STATUS}",
    )


def log_scan_to_db(
    tracking_id: str,
    check_result: str,
    remark: str,
    scanned_at_hk: str,
    operator: str = "STATION_1",
    order_id: str = "",
    store_code: str = "",
    warehouse_id: str = "",
    pickup_date: str = "",
    route: str = "",
    hktv_status: str = "",
    mms_sync_status: str = "SKIPPED",
    mms_target_status: str = "",
    mms_response_msg: str = "",
) -> Tuple[bool, str, Any]:
    """寫入掃描檢核日誌至 last_checking_logs（自動忽略英文字母開頭運單），回傳 (是否成功, 錯誤訊息, 寫入之 log_id)"""
    if is_ignored_tracking_id(tracking_id):
        return True, "", None
    try:
        client = get_db()
        clean_op = str(operator or "STATION_1").strip() or "STATION_1"
        payload = {
            "tracking_id": tracking_id,
            "order_id": order_id or None,
            "store_code": store_code or None,
            "warehouse_id": warehouse_id or None,
            "pickup_date": pickup_date or None,
            "route": route or None,
            "hktv_status": hktv_status or None,
            "check_result": check_result,
            "remark": remark,
            "operator": clean_op,
            "scanned_at_hk": scanned_at_hk,
            "mms_sync_status": mms_sync_status,
            "mms_target_status": mms_target_status or None,
            "mms_response_msg": mms_response_msg or None,
        }
        res = client.table("last_checking_logs").insert(payload).execute()
        inserted_id = res.data[0].get("id") if res.data else None
        return True, "", inserted_id
    except Exception as e:
        return False, str(e), None


def evaluate_waybill(
    tracking_id: str,
    operator: str = "STATION_1",
    pre_stock_out: bool = False,
) -> dict:
    """
    核心運單條碼檢核邏輯（純業務層，不依賴 Streamlit UI）：
    1. 查無運單 -> NOT_FOUND (ALARM)
    2. 訂單取消 -> CANCELLED (ALARM)
    3. 倉庫尾碼 -> 標準模式：91-96 允許今日/明日；01-50 僅限今日
                   Pre Stock Out 模式：額外開放 Today+2 預先掃描上板
    4. 理貨日期不符 -> DATE_MISMATCH (ALARM)
    5. 重複掃描 -> DUPLICATE (WARNING)
    6. 91-96 當日件過 13:30 -> LATE_IN_HUB (WARNING + CONFIRMED/ACKNOWLEDGED 背景更新 PICKED)
    7. 啟用 Pre Stock Out 且為預先上板日期 -> PRE_STOCK_OUT (SUCCESS)
    8. 全部符合 -> PASS (SUCCESS + CONFIRMED/ACKNOWLEDGED 背景更新 PICKED)
    """
    client = get_db()
    hk_now = get_hk_now()
    scanned_at_hk = hk_now.strftime("%Y-%m-%d %H:%M:%S")
    today_hk = hk_now.date()
    tomorrow_hk = today_hk + timedelta(days=1)
    pre_so_date_hk = today_hk + timedelta(days=PRE_STOCK_OUT_DAYS)

    if is_ignored_tracking_id(tracking_id):
        return {
            "status": "ERROR",
            "code": "NOT_FOUND",
            "title": "❌ 非 HKTVmall 運單（英文字母開頭已略過）！",
            "message": "本系統僅處理 HKTVmall 訂單，請確認是否誤掃其他快遞條碼。",
            "tracking_id": tracking_id,
            "scanned_at_hk": scanned_at_hk,
            "sound": "ALARM",
            "log_error": "",
        }

    wb_resp = (
        client.table("last_checking_waybills")
        .select("tracking_id, order_id, store_code, warehouse_id, pickup_date, hktv_status, route")
        .eq("tracking_id", tracking_id)
        .execute()
    )

    if not wb_resp.data:
        remark = "資料庫無此運單（可能 API 尚未同步或掃錯條碼）"
        ok, log_err, _ = log_scan_to_db(
            tracking_id=tracking_id,
            check_result="NOT_FOUND",
            remark=remark,
            scanned_at_hk=scanned_at_hk,
            operator=operator,
            mms_sync_status="SKIPPED",
            mms_response_msg="資料庫無此運單，不推送 MMS",
        )
        return {
            "status": "ERROR",
            "code": "NOT_FOUND",
            "title": "❌ 資料庫找不到此運單！",
            "message": "請點擊「立即獲取訂單」同步最新資料（含 Today+2），或確認是否誤掃其他快遞條碼。",
            "tracking_id": tracking_id,
            "scanned_at_hk": scanned_at_hk,
            "sound": "ALARM",
            "log_error": "" if ok else log_err,
        }

    row = wb_resp.data[0]
    order_id = str(row.get("order_id") or "").strip()
    store_code = str(row.get("store_code") or "").strip()
    warehouse_id = str(row.get("warehouse_id") or "").strip().upper()
    pickup_date_str = str(row.get("pickup_date") or "").strip()[:10]
    hktv_status = str(row.get("hktv_status") or "").strip().upper()
    norm_route = normalize_route(str(row.get("route") or ""))

    # 1. 檢查是否已取消
    if "CANCEL" in hktv_status:
        remark = f"訂單已取消 ({hktv_status})"
        ok, log_err, _ = log_scan_to_db(
            tracking_id=tracking_id,
            check_result="CANCELLED",
            remark=remark,
            scanned_at_hk=scanned_at_hk,
            operator=operator,
            order_id=order_id,
            store_code=store_code,
            warehouse_id=warehouse_id,
            pickup_date=pickup_date_str,
            route=norm_route,
            hktv_status=hktv_status,
            mms_sync_status="SKIPPED",
            mms_response_msg="訂單已取消，嚴禁推送 MMS",
        )
        return {
            "status": "ERROR",
            "code": "CANCELLED",
            "title": "🚨 此訂單已取消，請交去辦公室進一步檢實。",
            "message": f"系統狀態：{hktv_status} ｜ 訂單編號：{order_id}",
            "tracking_id": tracking_id,
            "order_id": order_id,
            "warehouse_id": warehouse_id,
            "pickup_date": pickup_date_str,
            "hktv_status": hktv_status,
            "route": norm_route,
            "scanned_at_hk": scanned_at_hk,
            "sound": "ALARM",
            "log_error": "" if ok else log_err,
        }

    # 2. 檢查倉庫尾碼格式
    if len(warehouse_id) < 2 or not warehouse_id[-2:].isdigit():
        remark = f"倉庫編號格式異常: {warehouse_id}"
        ok, log_err, _ = log_scan_to_db(
            tracking_id=tracking_id,
            check_result="WAREHOUSE_INVALID",
            remark=remark,
            scanned_at_hk=scanned_at_hk,
            operator=operator,
            order_id=order_id,
            store_code=store_code,
            warehouse_id=warehouse_id,
            pickup_date=pickup_date_str,
            route=norm_route,
            hktv_status=hktv_status,
            mms_sync_status="SKIPPED",
            mms_response_msg="倉庫編號格式異常，不推送 MMS",
        )
        return {
            "status": "ERROR",
            "code": "WAREHOUSE_INVALID",
            "title": "🚨 倉庫編號格式異常！",
            "message": f"無法辨識 Warehouse ID：{warehouse_id}",
            "tracking_id": tracking_id,
            "order_id": order_id,
            "warehouse_id": warehouse_id,
            "pickup_date": pickup_date_str,
            "hktv_status": hktv_status,
            "route": norm_route,
            "scanned_at_hk": scanned_at_hk,
            "sound": "ALARM",
            "log_error": "" if ok else log_err,
        }

    suffix_num = int(warehouse_id[-2:])
    is_91_to_96 = 91 <= suffix_num <= 96

    if is_91_to_96:
        normal_dates = [today_hk, tomorrow_hk]
        if pre_stock_out:
            allowed_dates = [today_hk, tomorrow_hk, pre_so_date_hk]
            rule_desc = (
                f"尾碼 {warehouse_id[-2:]} (91-96 / Pre Stock Out) 允許今日 ({today_hk})、明日 ({tomorrow_hk}) 或後天 ({pre_so_date_hk})"
            )
        else:
            allowed_dates = normal_dates
            rule_desc = f"尾碼 {warehouse_id[-2:]} (91-96) 允許今日 ({today_hk}) 或明日 ({tomorrow_hk})"
    elif 1 <= suffix_num <= 50:
        normal_dates = [today_hk]
        if pre_stock_out:
            allowed_dates = [today_hk, tomorrow_hk, pre_so_date_hk]
            rule_desc = (
                f"尾碼 {warehouse_id[-2:]} (01-50 / Pre Stock Out) 允許今日 ({today_hk}) 及預先出庫 ({tomorrow_hk} / {pre_so_date_hk})"
            )
        else:
            allowed_dates = normal_dates
            rule_desc = f"尾碼 {warehouse_id[-2:]} (01-50) 僅允許今日 ({today_hk})"
    else:
        remark = f"倉庫尾碼 {warehouse_id[-2:]} 不在 01-50 或 91-96 範圍"
        ok, log_err, _ = log_scan_to_db(
            tracking_id=tracking_id,
            check_result="WAREHOUSE_INVALID",
            remark=remark,
            scanned_at_hk=scanned_at_hk,
            operator=operator,
            order_id=order_id,
            store_code=store_code,
            warehouse_id=warehouse_id,
            pickup_date=pickup_date_str,
            route=norm_route,
            hktv_status=hktv_status,
            mms_sync_status="SKIPPED",
            mms_response_msg="倉庫尾碼超出允許範圍，不推送 MMS",
        )
        return {
            "status": "ERROR",
            "code": "WAREHOUSE_INVALID",
            "title": f"🚨 倉庫尾碼異常 ({warehouse_id[-2:]})！",
            "message": f"Warehouse ID [{warehouse_id}] 不在允許規則 (01-50 / 91-96) 內。",
            "tracking_id": tracking_id,
            "order_id": order_id,
            "warehouse_id": warehouse_id,
            "pickup_date": pickup_date_str,
            "hktv_status": hktv_status,
            "route": norm_route,
            "scanned_at_hk": scanned_at_hk,
            "sound": "ALARM",
            "log_error": "" if ok else log_err,
        }

    # 3. 檢查理貨日期是否符合
    try:
        pickup_date_obj = datetime.strptime(pickup_date_str, "%Y-%m-%d").date()
    except ValueError:
        pickup_date_obj = None

    if pickup_date_obj not in allowed_dates:
        extra_hint = (
            f"（如屬 {pre_so_date_hk} 預先出庫上板，請先開啟上方「📦 Pre Stock Out 模式」）"
            if (not pre_stock_out and pickup_date_obj == pre_so_date_hk)
            else ""
        )
        remark = f"日期不符！實際: {pickup_date_str} | {rule_desc}"
        ok, log_err, _ = log_scan_to_db(
            tracking_id=tracking_id,
            check_result="DATE_MISMATCH",
            remark=remark,
            scanned_at_hk=scanned_at_hk,
            operator=operator,
            order_id=order_id,
            store_code=store_code,
            warehouse_id=warehouse_id,
            pickup_date=pickup_date_str,
            route=norm_route,
            hktv_status=hktv_status,
            mms_sync_status="SKIPPED",
            mms_response_msg="理貨日期不符，嚴禁推送 MMS",
        )
        return {
            "status": "ERROR",
            "code": "DATE_MISMATCH",
            "title": f"🚨 理貨日期不符！運單日期為【{pickup_date_str}】",
            "message": f"倉庫 {warehouse_id}：{rule_desc}，切勿錯誤出貨！{extra_hint}",
            "tracking_id": tracking_id,
            "order_id": order_id,
            "warehouse_id": warehouse_id,
            "pickup_date": pickup_date_str,
            "hktv_status": hktv_status,
            "route": norm_route,
            "scanned_at_hk": scanned_at_hk,
            "sound": "ALARM",
            "log_error": "" if ok else log_err,
        }

    # 4. 檢查 91-96 倉庫當日件是否已過 13:30 (Late in Hub)
    is_late_in_hub = (
        is_91_to_96
        and (pickup_date_obj == today_hk)
        and (hk_now.time() > LATE_IN_HUB_CUTOFF)
    )

    # 5. 檢查是否重複掃描
    dup_resp = (
        client.table("last_checking_logs")
        .select("scanned_at_hk, operator, check_result")
        .eq("tracking_id", tracking_id)
        .in_("check_result", ["PASS", "DUPLICATE", "LATE_IN_HUB", "PRE_STOCK_OUT"])
        .order("id", desc=False)
        .limit(1)
        .execute()
    )

    if dup_resp.data:
        first_time = dup_resp.data[0].get("scanned_at_hk", "未知時間")
        first_op = dup_resp.data[0].get("operator", "未知")
        first_res = dup_resp.data[0].get("check_result", "")
        pre_tag = " [Pre Stock Out]" if first_res == "PRE_STOCK_OUT" else ""
        if is_late_in_hub:
            title_txt = "⚠️ 重複掃描 ｜ 已過了入倉時間，務必盡快安排入倉。"
            msg_txt = f"已過了入倉時間，務必盡快安排入倉。｜ 此運單已於【{first_time}】(操作員：{first_op}{pre_tag}) 掃描過！"
            remark = f"重複掃描＋遲入倉（首次掃描：{first_time} / {first_op}{pre_tag}）"
        else:
            title_txt = "⚠️ 重複掃描"
            msg_txt = f"此運單已於【{first_time}】(操作員：{first_op}{pre_tag}) 掃描通過！"
            remark = f"重複掃描（首次掃描：{first_time} / {first_op}{pre_tag}）"

        ok, log_err, _ = log_scan_to_db(
            tracking_id=tracking_id,
            check_result="DUPLICATE",
            remark=remark,
            scanned_at_hk=scanned_at_hk,
            operator=operator,
            order_id=order_id,
            store_code=store_code,
            warehouse_id=warehouse_id,
            pickup_date=pickup_date_str,
            route=norm_route,
            hktv_status=hktv_status,
            mms_sync_status="SKIPPED",
            mms_response_msg="重複掃描，不重複推送 MMS",
        )
        return {
            "status": "WARNING",
            "code": "DUPLICATE",
            "title": title_txt,
            "message": msg_txt,
            "tracking_id": tracking_id,
            "order_id": order_id,
            "warehouse_id": warehouse_id,
            "pickup_date": pickup_date_str,
            "hktv_status": hktv_status,
            "mms_action": f"ℹ️ 重複掃描不重推 ({hktv_status})",
            "route": norm_route,
            "scanned_at_hk": scanned_at_hk,
            "sound": "WARNING",
            "log_error": "" if ok else log_err,
        }

    # 6. 首次掃描但已過 13:30 (91-96 當日件) -> 觸發遲入倉警告
    if is_late_in_hub:
        should_push, init_mms_st, init_mms_target, init_mms_msg = _evaluate_mms_trigger(
            "LATE_IN_HUB", hktv_status, order_id, store_code
        )
        late_msg = f"91-96 倉今日件 ({today_hk}) 於 {hk_now.strftime('%H:%M:%S')} 掃描（已過 13:30 截單時間）"
        ok, log_err, log_id = log_scan_to_db(
            tracking_id=tracking_id,
            check_result="LATE_IN_HUB",
            remark=f"已過了入倉時間，務必盡快安排入倉。（{late_msg}）",
            scanned_at_hk=scanned_at_hk,
            operator=operator,
            order_id=order_id,
            store_code=store_code,
            warehouse_id=warehouse_id,
            pickup_date=pickup_date_str,
            route=norm_route,
            hktv_status=hktv_status,
            mms_sync_status=init_mms_st,
            mms_target_status=init_mms_target,
            mms_response_msg=init_mms_msg,
        )
        if should_push:
            enqueue_mms_status_update(
                log_id=log_id,
                store_code=store_code,
                order_number=order_id,
                tracking_id=tracking_id,
                current_status=hktv_status,
                target_status=MMS_TARGET_STATUS,
            )
            mms_action_label = f"🔄 背景推送 MMS ({hktv_status} → {MMS_TARGET_STATUS})"
        else:
            mms_action_label = f"ℹ️ 維持狀態 ({hktv_status})"

        return {
            "status": "WARNING",
            "code": "LATE_IN_HUB",
            "title": "⚠️ 已過了入倉時間，務必盡快安排入倉。",
            "message": late_msg,
            "tracking_id": tracking_id,
            "order_id": order_id,
            "warehouse_id": warehouse_id,
            "pickup_date": pickup_date_str,
            "hktv_status": hktv_status,
            "mms_action": mms_action_label,
            "route": norm_route,
            "scanned_at_hk": scanned_at_hk,
            "sound": "WARNING",
            "log_error": "" if ok else log_err,
        }

    # 7. Pre Stock Out 模式下的未來日期運單 (如 Today+2 預先上板)
    is_pre_stock_out_item = pre_stock_out and (pickup_date_obj not in normal_dates)
    if is_pre_stock_out_item:
        should_push, init_mms_st, init_mms_target, init_mms_msg = _evaluate_mms_trigger(
            "PRE_STOCK_OUT", hktv_status, order_id, store_code
        )
        ok, log_err, log_id = log_scan_to_db(
            tracking_id=tracking_id,
            check_result="PRE_STOCK_OUT",
            remark=f"Pre Stock Out 預先上板 ({pickup_date_str} / {rule_desc})",
            scanned_at_hk=scanned_at_hk,
            operator=operator,
            order_id=order_id,
            store_code=store_code,
            warehouse_id=warehouse_id,
            pickup_date=pickup_date_str,
            route=norm_route,
            hktv_status=hktv_status,
            mms_sync_status=init_mms_st,
            mms_target_status=init_mms_target,
            mms_response_msg=init_mms_msg,
        )
        if should_push:
            enqueue_mms_status_update(
                log_id=log_id,
                store_code=store_code,
                order_number=order_id,
                tracking_id=tracking_id,
                current_status=hktv_status,
                target_status=MMS_TARGET_STATUS,
            )
            mms_action_label = f"📦 Pre Stock Out ｜ 🔄 背景推送 MMS ({hktv_status} → {MMS_TARGET_STATUS})"
        else:
            mms_action_label = f"📦 Pre Stock Out (Today+2 預先上板) ｜ 狀態：{hktv_status}"

        return {
            "status": "PRE_STOCK_OUT",
            "code": "PRE_STOCK_OUT",
            "title": "📦 PRE STOCK OUT 通過 — 派送路線 (ROUTE)",
            "message": rule_desc,
            "tracking_id": tracking_id,
            "order_id": order_id,
            "warehouse_id": warehouse_id,
            "pickup_date": pickup_date_str,
            "hktv_status": hktv_status,
            "mms_action": mms_action_label,
            "route": norm_route,
            "scanned_at_hk": scanned_at_hk,
            "sound": "SUCCESS",
            "log_error": "" if ok else log_err,
        }

    # 8. 全部通過 -> 若原狀態為 CONFIRMED 或 ACKNOWLEDGED，背景更新為 PICKED
    should_push, init_mms_st, init_mms_target, init_mms_msg = _evaluate_mms_trigger(
        "PASS", hktv_status, order_id, store_code
    )
    ok, log_err, log_id = log_scan_to_db(
        tracking_id=tracking_id,
        check_result="PASS",
        remark=f"檢核通過 ({rule_desc})",
        scanned_at_hk=scanned_at_hk,
        operator=operator,
        order_id=order_id,
        store_code=store_code,
        warehouse_id=warehouse_id,
        pickup_date=pickup_date_str,
        route=norm_route,
        hktv_status=hktv_status,
        mms_sync_status=init_mms_st,
        mms_target_status=init_mms_target,
        mms_response_msg=init_mms_msg,
    )
    if should_push:
        enqueue_mms_status_update(
            log_id=log_id,
            store_code=store_code,
            order_number=order_id,
            tracking_id=tracking_id,
            current_status=hktv_status,
            target_status=MMS_TARGET_STATUS,
        )
        mms_action_label = f"🔄 背景推送 MMS ({hktv_status} → {MMS_TARGET_STATUS})"
    else:
        mms_action_label = f"ℹ️ 維持狀態 ({hktv_status})"

    return {
        "status": "PASS",
        "code": "PASS",
        "title": "✅ 檢核通過",
        "message": rule_desc,
        "tracking_id": tracking_id,
        "order_id": order_id,
        "warehouse_id": warehouse_id,
        "pickup_date": pickup_date_str,
        "hktv_status": hktv_status,
        "mms_action": mms_action_label,
        "route": norm_route,
        "scanned_at_hk": scanned_at_hk,
        "sound": "SUCCESS",
        "log_error": "" if ok else log_err,
    }


def get_logs_by_date(date_prefix: str) -> pd.DataFrame:
    """讀取指定日期 (YYYY-MM-DD) 之香港時間掃描紀錄（自動過濾英文字母開頭運單）"""
    client = get_db()
    log_q = (
        client.table("last_checking_logs")
        .select("*")
        .like("scanned_at_hk", f"{date_prefix}%")
        .order("id", desc=True)
    )
    log_rows = [
        r for r in fetch_all_rows(log_q)
        if not is_ignored_tracking_id(str(r.get("tracking_id") or ""))
    ]
    return pd.DataFrame(log_rows) if log_rows else pd.DataFrame()


def build_hktv_status_summary(filter_date, wb_scope: str, logs_df: pd.DataFrame) -> Tuple[pd.DataFrame, int]:
    """
    建立 Tab 2 三欄 HKTV_STATUS 即時統計表（自動排除英文字母開頭運單）
    """
    client = get_db()
    date_str = filter_date.strftime("%Y-%m-%d")
    next_date_str = (filter_date + timedelta(days=1)).strftime("%Y-%m-%d")

    wb_counts: Dict[str, int] = {}
    q = client.table("last_checking_waybills").select("tracking_id, hktv_status")
    if wb_scope == "當日及次日理貨 (今日 + 明日)":
        q = q.in_("pickup_date", [date_str, next_date_str])
    elif wb_scope == "僅限篩選當日理貨 (Pickup Date)":
        q = q.eq("pickup_date", date_str)

    wb_rows = fetch_all_rows(q)
    for r in wb_rows:
        tid = str(r.get("tracking_id") or "").strip()
        if is_ignored_tracking_id(tid):
            continue
        st_name = str(r.get("hktv_status") or "UNKNOWN").strip().upper() or "UNKNOWN"
        wb_counts[st_name] = wb_counts.get(st_name, 0) + 1

    scanned_counts: Dict[str, int] = {}
    if not logs_df.empty:
        seen_tids = set()
        ordered_logs = logs_df.sort_values("id", ascending=True) if "id" in logs_df.columns else logs_df
        for _, row in ordered_logs.iterrows():
            tid = str(row.get("tracking_id") or "").strip()
            if not tid or is_ignored_tracking_id(tid) or tid in seen_tids:
                continue
            seen_tids.add(tid)

            raw_st = row.get("hktv_status")
            if pd.isna(raw_st) or not str(raw_st).strip():
                st_name = "NOT_FOUND (無此運單)"
            else:
                st_name = str(raw_st).strip().upper()
            scanned_counts[st_name] = scanned_counts.get(st_name, 0) + 1

    all_statuses = set(wb_counts.keys()) | set(scanned_counts.keys())
    ordered_statuses: List[str] = [s for s in PREFERRED_STATUS_ORDER if s in all_statuses]
    remaining_statuses = sorted(
        [s for s in all_statuses if s not in ordered_statuses and s != "NOT_FOUND (無此運單)"]
    )
    ordered_statuses.extend(remaining_statuses)
    if "NOT_FOUND (無此運單)" in all_statuses:
        ordered_statuses.append("NOT_FOUND (無此運單)")

    summary_rows = []
    for st_name in ordered_statuses:
        summary_rows.append(
            {
                "HKTV_STATUS": st_name,
                "資料庫運單總數 (DB Qty)": wb_counts.get(st_name, 0),
                "已掃描數量 (Scanned Qty)": scanned_counts.get(st_name, 0),
            }
        )

    total_scanned = sum(scanned_counts.values())
    summary_rows.append(
        {
            "HKTV_STATUS": "總計 (TOTAL)",
            "資料庫運單總數 (DB Qty)": sum(wb_counts.values()),
            "已掃描數量 (Scanned Qty)": total_scanned,
        }
    )

    return pd.DataFrame(summary_rows), total_scanned
