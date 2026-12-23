# lc_service.py
import base64
import concurrent.futures
import csv
import os
import random
import threading
import time
import tomllib
import uuid
from datetime import datetime, timedelta

import jwt
import requests
from cryptography.hazmat.primitives.serialization import (
    load_der_private_key,
    load_pem_private_key,
)
from supabase import Client, create_client

from lc_config import (
    API_MAX_CONCURRENT_STORES,
    FIRST_MORNING_SYNC_TIME_HK,
    FULL_ORDER_SYNC_TIMES_HK,
    HK_TZ,
    HKTV_OAPI_BASE_URL,
    HKTV_UPDATE_STATUS_ENDPOINT,
    IN_HUB_FAST_INTERVAL_MINUTES,
    IN_HUB_FAST_TRACK_WINDOWS_HK,
    IN_HUB_LOOKBACK_DAYS,
    LOCAL_LOG_DIR,
    MMS_ACTIVE_START_HOUR,
    MMS_ACTIVE_START_MINUTE,
    MMS_ACTIVE_STOP_HOUR,
    MMS_AUTO_UPDATE_ENABLED,
    MMS_BATCH_MAX_PER_REQUEST,
    MMS_BATCH_SYNC_INTERVAL_SEC,
    MMS_TARGET_STATUS,
    NAS_LOG_DIR,
    PICKUP_DATE_FORWARD_DAYS,
    PICKUP_DATE_LOOKBACK_DAYS,
    PICKUP_DATE_SYNC_TIMES_HK,
)

# 判斷是否運行於 Streamlit Community Cloud 雲端環境
IS_CLOUD_ENV = os.path.exists("/mount/src") or os.environ.get("STREAMLIT_SHARING_MODE") == "true"

_CACHED_SUPABASE_CLIENT: Client | None = None
_DB_LOCK = threading.Lock()
_SYNC_LOCK = threading.Lock()
_CSV_LOG_LOCK = threading.Lock()

# warehouse_config 記憶體快取（避免每次看板刷新重複查詢）
_WH_FLOOR_CACHE: dict = {}
_WH_FLOOR_CACHE_TS: float = 0.0
_WH_FLOOR_CACHE_LOCK = threading.Lock()
_WH_FLOOR_CACHE_TTL_SEC = 1800  # 快取 30 分鐘

_SCHEDULER_STARTED = False
_SCHEDULER_INIT_LOCK = threading.Lock()
_SCHEDULER_STATE_LOCK = threading.Lock()
_SCHEDULER_STATUS = {
    "running": False,
    "last_run_hk": "尚未執行",
    "last_task_label": "待命中",
    "last_status": "IDLE",
    "last_total": 0,
    "last_cancel": 0,
    "last_duration": 0.0,
    "last_error": "",
    "next_run_hk": "-",
}

# 最近一次同步中缺少 warehouseId 的訂單通報清單
_LAST_MISSING_WH_ORDERS: list[dict] = []

# MMS 狀態更新專用快取與批次排程鎖
_STORE_CRED_CACHE = {}
_CRED_CACHE_LOCK = threading.Lock()
_MMS_WORKER_STARTED = False
_MMS_WORKER_LOCK = threading.Lock()
_MMS_RELAY_LOCK = threading.Lock()
_MMS_IN_FLIGHT_IDS: set = set()

# 已進倉或已終結狀態（一旦進入這些狀態即自動跳過，不再發送 API 查詢）
_TERMINAL_OR_IN_HUB_STATUSES = {
    "IN_HUB",
    "IN_ROUTE",
    "IN_ROUTE_FIXED",
    "ORDER_COMPLETE",
    "RECEIVED_BY_CUSTOMER",
    "CS_CANCEL",
    "CANCELLED",
}

# 有效完成最後防線刷碼上板的檢核狀態
_VALID_SCANNED_CHECK_RESULTS = ("PASS", "LATE_IN_HUB", "PRE_STOCK_OUT")

# 觸發來源對應英文任務標籤（供 CSV 明細檔使用）
_SOURCE_TASK_ENG_MAP = {
    "MORNING_0700_FULL_AND_DATE_SYNC": "0700_FULL_AND_DATE_SYNC",
    "CUTOFF_1305_SYNC": "1305_CUTOFF_FULL_SYNC",
    "CUTOFF_2202_SYNC": "2202_CUTOFF_FULL_SYNC",
    "SCHEDULED_FULL_ORDER_SYNC": "SCHEDULED_FULL_ORDER_SYNC",
    "AUTO_SYNC": "FULL_ORDER_SYNC",
    "MORNING_0700_DATE_CHECK": "0700_PICKUP_DATE_CHECK",
    "PICKUP_DATE_SYNC": "PICKUP_DATE_CHECK",
    "PICKUP_DATE_SYNC_1400": "1400_PICKUP_DATE_CHECK",
    "PICKUP_DATE_SYNC_1940": "1940_PICKUP_DATE_CHECK",
    "FAST_15MIN_IN_HUB_PATROL": "15MIN_IN_HUB_PATROL",
    "SCANNED_IN_HUB_TRACKER": "IN_HUB_TRACKER",
    "CLI_MANUAL_ONCE": "MANUAL_ONCE_SYNC",
}


def is_ignored_tracking_id(tracking_id: str) -> bool:
    """判斷是否為非本倉處理之英文字母開頭運單（如 SS、TA、TT 等）"""
    tid = str(tracking_id or "").strip()
    if not tid:
        return True
    first_ch = tid[0]
    return ("A" <= first_ch <= "Z") or ("a" <= first_ch <= "z")


def get_hk_now() -> datetime:
    return datetime.now(HK_TZ)


def is_mms_polling_active_window(now_hk: datetime | None = None) -> bool:
    """判斷目前是否處於 MMS 批次輪詢運作時段（09:30–23:00；23:00 至 09:30 自動休眠省流量）"""
    dt = now_hk or get_hk_now()
    if dt.hour < MMS_ACTIVE_START_HOUR or dt.hour >= MMS_ACTIVE_STOP_HOUR:
        return False
    if dt.hour == MMS_ACTIVE_START_HOUR and dt.minute < MMS_ACTIVE_START_MINUTE:
        return False
    return True


def get_last_missing_wh_orders() -> list[dict]:
    """取得最近一次同步時 HKTVmall API 未回傳 warehouseId 的訂單通報清單"""
    with _SCHEDULER_STATE_LOCK:
        return list(_LAST_MISSING_WH_ORDERS)


def _get_log_directory() -> str:
    """取得日誌存放資料夾（優先 NAS，若無連線則退回本機 logs）"""
    if IS_CLOUD_ENV:
        return ""
    target_dir = NAS_LOG_DIR if os.path.exists(r"Z:\Alfred Chu") else LOCAL_LOG_DIR
    try:
        os.makedirs(target_dir, exist_ok=True)
        return target_dir
    except Exception:
        try:
            os.makedirs(LOCAL_LOG_DIR, exist_ok=True)
            return LOCAL_LOG_DIR
        except Exception:
            return ""


def _append_english_csv_rows(file_prefix: str, fieldnames: list[str], rows: list[dict]):
    """以 UTF-8-SIG 附加寫入全英文 CSV 紀錄檔，確保 Excel 雙擊開啟無亂碼且不損毀檔案"""
    if not rows or IS_CLOUD_ENV:
        return
    target_dir = _get_log_directory()
    if not target_dir:
        return

    date_str = get_hk_now().strftime("%Y-%m-%d")
    csv_path = os.path.join(target_dir, f"{file_prefix}_{date_str}.csv")

    with _CSV_LOG_LOCK:
        try:
            file_exists = os.path.exists(csv_path) and os.path.getsize(csv_path) > 0
            with open(csv_path, mode="a", newline="", encoding="utf-8-sig") as f:
                writer = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
                if not file_exists:
                    writer.writeheader()
                writer.writerows(rows)
        except Exception as e:
            print(f"⚠️ 寫入 CSV 紀錄檔失敗 ({file_prefix}): {e}")


def write_update_detail_csv(detail_rows: list[dict]):
    """寫入單筆運單異動明細至 LC_Update_Detail_YYYY-MM-DD.csv（全英文欄位與內容）"""
    if not detail_rows:
        return
    fieldnames = [
        "Updated_Time_HKT",
        "Task_Type",
        "Tracking_ID",
        "Order_ID",
        "Store_Code",
        "Change_Type",
        "Old_Value",
        "New_Value",
        "Details",
    ]
    _append_english_csv_rows("LC_Update_Detail", fieldnames, detail_rows)


def _normalize_hktv_datetime(raw_val) -> str:
    """將 HKTVmall API 回傳之日期時間標準化為香港時間 YYYY-MM-DD HH:MM:SS"""
    if raw_val is None:
        return ""
    if isinstance(raw_val, (int, float)):
        ts = float(raw_val)
        if ts > 1e12:
            ts /= 1000.0
        if ts > 0:
            return datetime.fromtimestamp(ts, tz=HK_TZ).strftime("%Y-%m-%d %H:%M:%S")
        return ""
    s = str(raw_val).strip()
    if not s:
        return ""
    if s.isdigit():
        ts = float(s)
        if ts > 1e12:
            ts /= 1000.0
        if ts > 0:
            return datetime.fromtimestamp(ts, tz=HK_TZ).strftime("%Y-%m-%d %H:%M:%S")
        return ""
    try:
        iso_s = s.replace("Z", "+00:00")
        dt = datetime.fromisoformat(iso_s)
        if dt.tzinfo is not None:
            dt = dt.astimezone(HK_TZ)
        return dt.strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        pass
    if len(s) >= 19 and s[4] == "-" and s[10] in (" ", "T"):
        return f"{s[:10]} {s[11:19]}"
    if len(s) == 10 and s[4] == "-":
        return f"{s} 00:00:00"
    return s


def _resolve_supabase_credentials() -> tuple[str, str]:
    """依序從環境變數或 .streamlit/secrets.toml 讀取金鑰"""
    url = os.environ.get("SUPABASE_URL", "").strip()
    key = os.environ.get("SUPABASE_KEY", "").strip()
    if url and key:
        return url, key

    base_dir = os.path.dirname(os.path.abspath(__file__))
    candidate_paths = [
        os.path.join(base_dir, ".streamlit", "secrets.toml"),
        os.path.join(os.getcwd(), ".streamlit", "secrets.toml"),
    ]
    for secrets_path in candidate_paths:
        if os.path.exists(secrets_path):
            with open(secrets_path, "rb") as f:
                data = tomllib.load(f)
            if "supabase" in data:
                return str(data["supabase"]["url"]).strip(), str(data["supabase"]["key"]).strip()
            if "SUPABASE_URL" in data and "SUPABASE_KEY" in data:
                return str(data["SUPABASE_URL"]).strip(), str(data["SUPABASE_KEY"]).strip()

    raise RuntimeError("找不到 Supabase 連線設定，請確認 .streamlit\\secrets.toml 是否存在。")


def get_db() -> Client:
    """執行緒安全地建立並快取 Supabase 連線"""
    global _CACHED_SUPABASE_CLIENT
    if _CACHED_SUPABASE_CLIENT is None:
        with _DB_LOCK:
            if _CACHED_SUPABASE_CLIENT is None:
                url, key = _resolve_supabase_credentials()
                _CACHED_SUPABASE_CLIENT = create_client(url, key)
    return _CACHED_SUPABASE_CLIENT


def fetch_all_rows(query_builder, page_size: int = 1000) -> list:
    """自動分頁讀取資料，突破 Supabase 單次 1,000 筆查詢上限"""
    all_rows = []
    start = 0
    while True:
        resp = query_builder.range(start, start + page_size - 1).execute()
        batch = resp.data or []
        all_rows.extend(batch)
        if len(batch) < page_size:
            break
        start += page_size
    return all_rows


def get_warehouse_floor_map_cached(force_refresh: bool = False) -> dict:
    """快取讀取 warehouse_config 樓層對照表（30 分鐘 TTL，大幅減少重複查詢）"""
    global _WH_FLOOR_CACHE, _WH_FLOOR_CACHE_TS
    now_ts = time.time()
    with _WH_FLOOR_CACHE_LOCK:
        if not force_refresh and _WH_FLOOR_CACHE and (now_ts - _WH_FLOOR_CACHE_TS) < _WH_FLOOR_CACHE_TTL_SEC:
            return dict(_WH_FLOOR_CACHE)

    client = get_db()
    rows = fetch_all_rows(client.table("warehouse_config").select("warehouse_id, operational_group"))
    wh_to_floor = {}
    for r in rows:
        wh_id = str(r.get("warehouse_id") or "").strip().upper()
        grp = str(r.get("operational_group") or "").strip().upper()
        if wh_id and grp:
            wh_to_floor[wh_id] = grp

    with _WH_FLOOR_CACHE_LOCK:
        _WH_FLOOR_CACHE = dict(wh_to_floor)
        _WH_FLOOR_CACHE_TS = time.time()

    return wh_to_floor


def get_all_store_codes() -> list:
    client = get_db()
    rows = fetch_all_rows(client.table("store_info").select("store_id"))
    return sorted(list(set(str(r["store_id"]).strip() for r in rows if r.get("store_id"))))


def get_store_label_map() -> dict:
    client = get_db()
    rows = fetch_all_rows(client.table("store_info").select("store_id, store_name"))
    label_map = {}
    for r in rows:
        sc = str(r.get("store_id") or "").strip()
        if not sc:
            continue
        sname = str(r.get("store_name") or "").strip()
        label_map[sc] = f"{sc} ｜ {sname}" if sname else sc
    return dict(sorted(label_map.items(), key=lambda x: x[0]))


def get_operational_groups() -> list:
    wh_map = get_warehouse_floor_map_cached()
    return sorted(list(set(v for v in wh_map.values() if v)))


def get_store_codes_by_groups(selected_groups: list) -> list:
    if not selected_groups:
        return []
    client = get_db()
    wc_resp = (
        client.table("warehouse_config")
        .select("store_code")
        .in_("operational_group", selected_groups)
        .execute()
    )
    return sorted(list(set(r["store_code"] for r in (wc_resp.data or []) if r.get("store_code"))))


# ==========================================
# 🔐 私鑰解析與 HKTVmall JWT 簽章
# ==========================================
def _parse_private_key(private_key_pem: str):
    clean_key = private_key_pem.replace("\\n", "\n").strip().encode("utf-8")
    try:
        return load_pem_private_key(clean_key, password=None)
    except ValueError:
        body = b"".join(line for line in clean_key.splitlines() if b"-----" not in line)
        return load_der_private_key(base64.b64decode(body), password=None)


def _build_hktv_headers(store_uuid: str, private_key_pem: str, store_code: str) -> dict:
    try:
        private_key_obj = _parse_private_key(private_key_pem)
        token = jwt.encode(
            {
                "sub": "shoalter",
                "name": "shoalter",
                "iat": int(time.time()),
                "x-api-key": store_uuid,
                "jti": str(uuid.uuid4()),
            },
            private_key_obj,
            algorithm="RS256",
            headers={"alg": "RS256", "typ": "JWT"},
        )
        if isinstance(token, bytes):
            token = token.decode("utf-8")
    except Exception as e:
        raise ValueError(f"RSA 私鑰格式錯誤或無法簽章：{str(e)}")

    return {
        "Content-Type": "application/json",
        "x-auth-token": token,
        "storeCode": store_code,
        "platformCode": "HKTV",
        "businessType": "eCommerce",
    }


def _get_store_credentials(store_code: str) -> tuple[str, str]:
    """讀取並快取單一店鋪的 API Key (UUID) 與私鑰"""
    sc = str(store_code or "").strip()
    if not sc:
        return "", ""
    with _CRED_CACHE_LOCK:
        if sc in _STORE_CRED_CACHE:
            return _STORE_CRED_CACHE[sc]

    client = get_db()
    resp = (
        client.table("store_info")
        .select("hktv_uuid, hktv_private_key")
        .eq("store_id", sc)
        .limit(1)
        .execute()
    )
    if resp.data:
        u_id = str(resp.data[0].get("hktv_uuid") or "").strip()
        p_key = str(resp.data[0].get("hktv_private_key") or "").strip()
        if u_id and p_key:
            with _CRED_CACHE_LOCK:
                _STORE_CRED_CACHE[sc] = (u_id, p_key)
            return u_id, p_key
    return "", ""


# ==========================================
# 📡 HKTVmall Open API 全狀態訂單同步引擎
# ==========================================
def _fetch_store_waybills_for_lc(
    store_code: str,
    store_uuid: str,
    private_key_pem: str,
    start_time: str,
    end_time: str,
    synced_at_hk: str,
) -> tuple[list, list, str]:
    if not store_uuid or not private_key_pem:
        return [], [], "Missing API Key or Private Key"

    time.sleep(random.uniform(0.15, 0.5))

    try:
        headers = _build_hktv_headers(store_uuid, private_key_pem, store_code)
    except Exception as e:
        return [], [], f"RSA Key Error: {str(e)}"

    orders_endpoint = f"{HKTV_OAPI_BASE_URL}/oapi/api/order/orders"
    all_order_ids = []
    page = 1
    page_size = 100

    while True:
        payload = {
            "pickupDateStart": start_time,
            "pickupDateEnd": end_time,
            "pageSize": str(page_size),
            "page": str(page),
        }
        try:
            resp = requests.get(orders_endpoint, headers=headers, json=payload, timeout=30)
        except Exception as e:
            return [], [], f"Network Timeout/Error: {str(e)}"

        if resp.status_code == 429:
            time.sleep(3)
            continue
        if resp.status_code in (401, 403):
            return [], [], f"Auth Failed (HTTP {resp.status_code})"
        if resp.status_code != 200:
            return [], [], f"API HTTP {resp.status_code}: {resp.text[:120]}"

        data = resp.json()
        if isinstance(data, dict) and "code" in data:
            code_str = str(data.get("code") or "").upper()
            if code_str not in ("0", "200", "SUCCESS", "OK", ""):
                err_msg = data.get("message") or data.get("msg") or str(data)
                return [], [], f"API Code {data.get('code')}: {err_msg}"

        sub_orders = (data.get("data") or {}).get("subOrderNumbers") if isinstance(data.get("data"), dict) else None
        if sub_orders is None:
            return [], [], f"Invalid Response Structure: {str(data)[:120]}"

        if not sub_orders:
            break

        all_order_ids.extend(sub_orders)
        if len(sub_orders) < page_size:
            break
        page += 1
        time.sleep(0.35)

    if not all_order_ids:
        return [], [], ""

    details_endpoint = f"{HKTV_OAPI_BASE_URL}/oapi/api/order/details"
    waybills = []
    missing_wh_list = []
    chunk_size = 300

    for i in range(0, len(all_order_ids), chunk_size):
        chunk = all_order_ids[i : i + chunk_size]
        try:
            d_resp = requests.get(details_endpoint, headers=headers, json={"subOrderNumbers": chunk}, timeout=30)
        except Exception as e:
            return waybills, missing_wh_list, f"Details Timeout/Error: {str(e)}"

        if d_resp.status_code in (401, 403):
            return waybills, missing_wh_list, f"Details Auth Failed (HTTP {d_resp.status_code})"
        if d_resp.status_code != 200:
            return waybills, missing_wh_list, f"Details HTTP {d_resp.status_code}: {d_resp.text[:120]}"

        d_json = d_resp.json()
        success_list = ((d_json.get("data") or {}).get("successList")) or []

        for order in success_list:
            tid = str(order.get("trackingId") or "").strip()
            if not tid or is_ignored_tracking_id(tid):
                continue

            order_id = str(order.get("orderId") or "").strip()
            raw_status = str(order.get("consignmentStatus") or "").upper().strip() or "UNKNOWN"
            raw_date = str(order.get("pickUpDate") or "").strip()
            clean_date = raw_date[:10] if len(raw_date) >= 10 else ""

            raw_order_dt = (
                order.get("orderDate")
                or order.get("creationTime")
                or order.get("createdDate")
                or order.get("orderTime")
            )
            order_date_hk = _normalize_hktv_datetime(raw_order_dt)

            wh_id = str(order.get("warehouseId") or "").strip().upper()
            if not wh_id and order.get("consignmentEntries"):
                for entry in order["consignmentEntries"]:
                    if entry.get("warehouseId"):
                        wh_id = str(entry.get("warehouseId")).strip().upper()
                        break

            if not wh_id:
                missing_wh_list.append(
                    {
                        "store_code": store_code,
                        "order_id": order_id or "-",
                        "tracking_id": tid,
                        "pickup_date": clean_date or "-",
                        "hktv_status": raw_status,
                    }
                )

            waybills.append(
                {
                    "tracking_id": tid,
                    "order_id": order_id,
                    "store_code": store_code,
                    "warehouse_id": wh_id if wh_id else None,
                    "pickup_date": clean_date,
                    "hktv_status": raw_status,
                    "route": str(order.get("deliverToWarehouse") or "").strip(),
                    "order_date": order_date_hk or None,
                    "first_synced_at_hk": synced_at_hk,
                    "synced_at_hk": synced_at_hk,
                }
            )

        if i + chunk_size < len(all_order_ids):
            time.sleep(0.6)

    return waybills, missing_wh_list, ""


def record_waybill_status_change(
    tracking_id: str,
    order_id: str,
    store_code: str,
    new_status: str,
    recorded_at_hk: str,
    source: str = "AUTO_SYNC",
    operator: str = "",
    remark: str = "",
):
    tid = str(tracking_id or "").strip()
    st_up = str(new_status or "").strip().upper()
    if not tid or not st_up or is_ignored_tracking_id(tid):
        return
    try:
        client = get_db()
        client.table("waybill_status_history").insert(
            {
                "tracking_id": tid,
                "order_id": order_id or None,
                "store_code": store_code or None,
                "hktv_status": st_up,
                "recorded_at_hk": recorded_at_hk,
                "source": source,
                "operator": operator or None,
                "remark": remark or None,
            }
        ).execute()
    except Exception:
        pass


def _diff_and_record_transitions(
    client: Client,
    rows: list,
    synced_at_hk: str,
    source: str = "AUTO_SYNC",
) -> list:
    """
    合併比對既有資料與異動紀錄（單次查詢完成比對＋保留首次同步時間）：
    僅回傳「全新運單」或「狀態／理貨日期／路線／倉庫／下單時間有異動」的資料列，
    完全沒變動的舊運單直接跳過不寫入資料庫，大幅降低 Supabase 寫入流量與 Log Ingestion。
    """
    valid_rows = [r for r in rows if r.get("tracking_id") and not is_ignored_tracking_id(r["tracking_id"])]
    if not valid_rows:
        return []

    tids = [r["tracking_id"] for r in valid_rows]
    existing_map = {}

    try:
        for i in range(0, len(tids), 300):
            batch_tids = tids[i : i + 300]
            resp = (
                client.table("last_checking_waybills")
                .select("tracking_id, hktv_status, pickup_date, route, warehouse_id, first_synced_at_hk, order_date")
                .in_("tracking_id", batch_tids)
                .execute()
            )
            for item in (resp.data or []):
                t = item.get("tracking_id")
                if t:
                    existing_map[t] = {
                        "hktv_status": str(item.get("hktv_status") or "").strip().upper(),
                        "pickup_date": str(item.get("pickup_date") or "").strip()[:10],
                        "route": str(item.get("route") or "").strip(),
                        "warehouse_id": str(item.get("warehouse_id") or "").strip().upper(),
                        "first_synced_at_hk": item.get("first_synced_at_hk"),
                        "order_date": item.get("order_date"),
                    }
    except Exception:
        return valid_rows

    task_eng = _SOURCE_TASK_ENG_MAP.get(source, source)
    history_inserts = []
    csv_detail_rows = []
    changed_rows_to_upsert = []

    for r in valid_rows:
        tid = r.get("tracking_id")
        ord_id = str(r.get("order_id") or "").strip()
        sc = str(r.get("store_code") or "").strip()
        new_st = str(r.get("hktv_status") or "").strip().upper()
        new_pdate = str(r.get("pickup_date") or "").strip()[:10]
        new_route = str(r.get("route") or "").strip()
        new_wh = str(r.get("warehouse_id") or "").strip().upper()
        if not tid or not new_st:
            continue

        prev = existing_map.get(tid)
        if not prev:
            changed_rows_to_upsert.append(r)
            history_inserts.append(
                {
                    "tracking_id": tid,
                    "order_id": ord_id or None,
                    "store_code": sc or None,
                    "hktv_status": new_st,
                    "recorded_at_hk": synced_at_hk,
                    "source": source,
                    "remark": f"首次同步寫入狀態：{new_st}（理貨日：{new_pdate or '-'}）",
                }
            )
            csv_detail_rows.append(
                {
                    "Updated_Time_HKT": synced_at_hk,
                    "Task_Type": task_eng,
                    "Tracking_ID": tid,
                    "Order_ID": ord_id or "-",
                    "Store_Code": sc or "-",
                    "Change_Type": "NEW_ORDER",
                    "Old_Value": "-",
                    "New_Value": new_st,
                    "Details": f"New order synced (Pickup: {new_pdate or '-'})",
                }
            )
            continue

        # 保留既有首次同步時間與下單時間
        if prev.get("first_synced_at_hk"):
            r["first_synced_at_hk"] = prev["first_synced_at_hk"]
        if not r.get("order_date") and prev.get("order_date"):
            r["order_date"] = prev["order_date"]

        old_st = prev["hktv_status"]
        old_pdate = prev["pickup_date"]
        old_route = prev["route"]
        old_wh = prev["warehouse_id"]

        status_changed = old_st != new_st
        date_changed = bool(old_pdate and new_pdate and old_pdate != new_pdate)
        route_changed = bool(new_route and old_route != new_route)
        wh_changed = bool(new_wh and old_wh != new_wh)
        order_date_filled = bool(r.get("order_date") and not prev.get("order_date"))

        if status_changed or date_changed or route_changed or wh_changed or order_date_filled:
            changed_rows_to_upsert.append(r)

        if status_changed or date_changed:
            notes = []
            if status_changed:
                notes.append(f"狀態變更：{old_st} → {new_st}")
                csv_detail_rows.append(
                    {
                        "Updated_Time_HKT": synced_at_hk,
                        "Task_Type": task_eng,
                        "Tracking_ID": tid,
                        "Order_ID": ord_id or "-",
                        "Store_Code": sc or "-",
                        "Change_Type": "STATUS_CHANGE",
                        "Old_Value": old_st or "-",
                        "New_Value": new_st,
                        "Details": f"Status updated: {old_st} -> {new_st}",
                    }
                )
            if date_changed:
                notes.append(f"理貨日期改期：{old_pdate} → {new_pdate}")
                csv_detail_rows.append(
                    {
                        "Updated_Time_HKT": synced_at_hk,
                        "Task_Type": task_eng,
                        "Tracking_ID": tid,
                        "Order_ID": ord_id or "-",
                        "Store_Code": sc or "-",
                        "Change_Type": "PICKUP_DATE_CHANGE",
                        "Old_Value": old_pdate,
                        "New_Value": new_pdate,
                        "Details": f"Pickup date rescheduled: {old_pdate} -> {new_pdate}",
                    }
                )

            history_inserts.append(
                {
                    "tracking_id": tid,
                    "order_id": ord_id or None,
                    "store_code": sc or None,
                    "hktv_status": new_st,
                    "recorded_at_hk": synced_at_hk,
                    "source": source,
                    "remark": " ｜ ".join(notes),
                }
            )

    if csv_detail_rows:
        write_update_detail_csv(csv_detail_rows)

    if history_inserts:
        try:
            for i in range(0, len(history_inserts), 500):
                client.table("waybill_status_history").insert(history_inserts[i : i + 500]).execute()
        except Exception:
            pass

    return changed_rows_to_upsert


def _safe_upsert_waybills(client: Client, rows: list):
    clean_rows = [r for r in rows if r.get("tracking_id") and not is_ignored_tracking_id(r["tracking_id"])]
    if not clean_rows:
        return
    chunk_size = 500
    for i in range(0, len(clean_rows), chunk_size):
        batch = clean_rows[i : i + chunk_size]
        try:
            client.table("last_checking_waybills").upsert(batch).execute()
        except Exception as e:
            err_txt = str(e)
            if "order_date" in err_txt or "first_synced_at_hk" in err_txt or "PGRST204" in err_txt:
                fallback_batch = [
                    {k: v for k, v in row.items() if k not in ("order_date", "first_synced_at_hk")}
                    for row in batch
                ]
                client.table("last_checking_waybills").upsert(fallback_batch).execute()
            else:
                raise


# ==========================================
# 📅 低峰省流量「未掃描運單 Pick up date 改期核對」引擎 (Today-5 ~ Today+2)
# ==========================================
def _sync_unscanned_pickup_dates_internal(
    client: Client,
    target_store_codes: list | None = None,
    source_tag: str = "PICKUP_DATE_SYNC",
) -> tuple[int, int, float]:
    t0 = time.time()
    hk_now = get_hk_now()
    today_hk = hk_now.date()
    start_date_str = (today_hk - timedelta(days=PICKUP_DATE_LOOKBACK_DAYS)).strftime("%Y-%m-%d")
    end_date_str = (today_hk + timedelta(days=PICKUP_DATE_FORWARD_DAYS)).strftime("%Y-%m-%d")

    try:
        wb_q = (
            client.table("last_checking_waybills")
            .select("tracking_id, order_id, store_code, warehouse_id, pickup_date, hktv_status, route, order_date, first_synced_at_hk")
            .gte("pickup_date", start_date_str)
            .lte("pickup_date", end_date_str)
        )
        if target_store_codes:
            wb_q = wb_q.in_("store_code", target_store_codes)
        wb_rows = fetch_all_rows(wb_q)
    except Exception:
        return 0, 0, time.time() - t0

    candidate_rows = []
    candidate_tids = []
    for wb in wb_rows:
        st_up = str(wb.get("hktv_status") or "").strip().upper()
        if st_up in _TERMINAL_OR_IN_HUB_STATUSES or st_up == "PICKED":
            continue
        tid = str(wb.get("tracking_id") or "").strip()
        sc = str(wb.get("store_code") or "").strip()
        ord_id = str(wb.get("order_id") or "").strip()
        if tid and not is_ignored_tracking_id(tid) and sc and ord_id:
            candidate_rows.append(wb)
            candidate_tids.append(tid)

    if not candidate_rows:
        return 0, 0, time.time() - t0

    scanned_tids = set()
    try:
        for i in range(0, len(candidate_tids), 300):
            batch_tids = candidate_tids[i : i + 300]
            log_resp = (
                client.table("last_checking_logs")
                .select("tracking_id")
                .in_("tracking_id", batch_tids)
                .in_("check_result", list(_VALID_SCANNED_CHECK_RESULTS))
                .execute()
            )
            for lg in (log_resp.data or []):
                if lg.get("tracking_id"):
                    scanned_tids.add(str(lg["tracking_id"]).strip())
    except Exception:
        pass

    unscanned_by_store: dict[str, list[dict]] = {}
    checked_count = 0
    for wb in candidate_rows:
        tid = str(wb["tracking_id"]).strip()
        if tid in scanned_tids:
            continue
        unscanned_by_store.setdefault(str(wb["store_code"]).strip(), []).append(wb)
        checked_count += 1

    if not unscanned_by_store:
        return 0, 0, time.time() - t0

    synced_at_hk = get_hk_now().strftime("%Y-%m-%d %H:%M:%S")
    updated_rows = []
    details_endpoint = f"{HKTV_OAPI_BASE_URL}/oapi/api/order/details"

    def _check_store_unscanned(sc: str, items: list[dict]) -> list[dict]:
        u_id, p_key = _get_store_credentials(sc)
        if not u_id or not p_key:
            return []
        try:
            headers = _build_hktv_headers(u_id, p_key, sc)
        except Exception:
            return []

        order_ids = list(dict.fromkeys([str(x["order_id"]).strip() for x in items]))
        tid_to_row = {str(x["tracking_id"]).strip(): x for x in items}
        store_updates = []

        for idx in range(0, len(order_ids), 300):
            chunk = order_ids[idx : idx + 300]
            try:
                resp = requests.get(
                    details_endpoint,
                    headers=headers,
                    json={"subOrderNumbers": chunk},
                    timeout=25,
                )
                if resp.status_code != 200:
                    continue
                d_json = resp.json()
                success_list = ((d_json.get("data") or {}).get("successList")) or []
                for order in success_list:
                    tid = str(order.get("trackingId") or "").strip()
                    if not tid or is_ignored_tracking_id(tid) or tid not in tid_to_row:
                        continue
                    orig = tid_to_row[tid]
                    old_st = str(orig.get("hktv_status") or "").strip().upper()
                    old_pdate = str(orig.get("pickup_date") or "").strip()[:10]
                    old_route = str(orig.get("route") or "").strip()

                    new_st = str(order.get("consignmentStatus") or "").strip().upper() or old_st
                    raw_pdate = str(order.get("pickUpDate") or "").strip()
                    new_pdate = raw_pdate[:10] if len(raw_pdate) >= 10 else old_pdate
                    new_route = str(order.get("deliverToWarehouse") or "").strip() or old_route

                    if new_pdate != old_pdate or new_st != old_st or new_route != old_route:
                        store_updates.append(
                            {
                                "tracking_id": tid,
                                "order_id": orig.get("order_id") or "",
                                "store_code": sc,
                                "warehouse_id": orig.get("warehouse_id"),
                                "pickup_date": new_pdate,
                                "hktv_status": new_st,
                                "route": new_route,
                                "order_date": orig.get("order_date"),
                                "first_synced_at_hk": orig.get("first_synced_at_hk") or synced_at_hk,
                                "synced_at_hk": synced_at_hk,
                            }
                        )
            except Exception:
                continue
        return store_updates

    with concurrent.futures.ThreadPoolExecutor(max_workers=API_MAX_CONCURRENT_STORES) as executor:
        futures = [
            executor.submit(_check_store_unscanned, sc, items)
            for sc, items in unscanned_by_store.items()
        ]
        for fut in concurrent.futures.as_completed(futures):
            try:
                updated_rows.extend(fut.result())
            except Exception:
                pass

    if updated_rows:
        changed_rows = _diff_and_record_transitions(client, updated_rows, synced_at_hk, source=source_tag)
        _safe_upsert_waybills(client, changed_rows)

    return checked_count, len(updated_rows), time.time() - t0


def sync_unscanned_pickup_dates(
    target_store_codes: list | None = None,
    source_tag: str = "PICKUP_DATE_SYNC",
) -> tuple[int, int, float]:
    with _SYNC_LOCK:
        client = get_db()
        return _sync_unscanned_pickup_dates_internal(
            client=client,
            target_store_codes=target_store_codes,
            source_tag=source_tag,
        )


# ==========================================
# 🏭 輕量「已刷碼運單 IN_HUB」狀態追蹤引擎
# ==========================================
def _track_scanned_waybills_in_hub_internal(
    client: Client,
    lookback_days: int = IN_HUB_LOOKBACK_DAYS,
    source_tag: str = "SCANNED_IN_HUB_TRACKER",
) -> tuple[int, int, float]:
    t0 = time.time()
    hk_now = get_hk_now()
    start_past_str = (hk_now - timedelta(days=lookback_days)).strftime("%Y-%m-%d 00:00:00")

    try:
        log_q = (
            client.table("last_checking_logs")
            .select("tracking_id")
            .in_("check_result", list(_VALID_SCANNED_CHECK_RESULTS))
            .gte("scanned_at_hk", start_past_str)
        )
        log_rows = fetch_all_rows(log_q)
    except Exception:
        return 0, 0, time.time() - t0

    scanned_tids = sorted(
        list(
            {
                str(r.get("tracking_id") or "").strip()
                for r in log_rows
                if r.get("tracking_id") and not is_ignored_tracking_id(r.get("tracking_id"))
            }
        )
    )
    if not scanned_tids:
        return 0, 0, time.time() - t0

    pending_by_store: dict[str, list[dict]] = {}
    checked_pending_count = 0

    try:
        for i in range(0, len(scanned_tids), 300):
            batch_tids = scanned_tids[i : i + 300]
            wb_resp = (
                client.table("last_checking_waybills")
                .select("tracking_id, order_id, store_code, warehouse_id, pickup_date, hktv_status, route, order_date, first_synced_at_hk")
                .in_("tracking_id", batch_tids)
                .execute()
            )
            for wb in (wb_resp.data or []):
                st_up = str(wb.get("hktv_status") or "").strip().upper()
                if st_up in _TERMINAL_OR_IN_HUB_STATUSES:
                    continue
                sc = str(wb.get("store_code") or "").strip()
                ord_id = str(wb.get("order_id") or "").strip()
                tid = str(wb.get("tracking_id") or "").strip()
                if sc and ord_id and tid and not is_ignored_tracking_id(tid):
                    pending_by_store.setdefault(sc, []).append(wb)
                    checked_pending_count += 1
    except Exception:
        return 0, 0, time.time() - t0

    if not pending_by_store:
        return 0, 0, time.time() - t0

    synced_at_hk = get_hk_now().strftime("%Y-%m-%d %H:%M:%S")
    updated_rows = []
    details_endpoint = f"{HKTV_OAPI_BASE_URL}/oapi/api/order/details"

    def _query_store_pending(sc: str, items: list[dict]) -> list[dict]:
        u_id, p_key = _get_store_credentials(sc)
        if not u_id or not p_key:
            return []
        try:
            headers = _build_hktv_headers(u_id, p_key, sc)
        except Exception:
            return []

        order_ids = list(dict.fromkeys([x["order_id"] for x in items]))
        tid_to_row = {x["tracking_id"]: x for x in items}
        store_updates = []

        for idx in range(0, len(order_ids), 300):
            chunk = order_ids[idx : idx + 300]
            try:
                resp = requests.get(
                    details_endpoint,
                    headers=headers,
                    json={"subOrderNumbers": chunk},
                    timeout=20,
                )
                if resp.status_code != 200:
                    continue
                d_json = resp.json()
                success_list = ((d_json.get("data") or {}).get("successList")) or []
                for order in success_list:
                    tid = str(order.get("trackingId") or "").strip()
                    if not tid or is_ignored_tracking_id(tid) or tid not in tid_to_row:
                        continue
                    orig = tid_to_row[tid]
                    old_st = str(orig.get("hktv_status") or "").strip().upper()
                    new_st = str(order.get("consignmentStatus") or "").strip().upper() or old_st
                    if new_st != old_st:
                        store_updates.append(
                            {
                                "tracking_id": tid,
                                "order_id": orig.get("order_id") or "",
                                "store_code": sc,
                                "warehouse_id": orig.get("warehouse_id"),
                                "pickup_date": orig.get("pickup_date") or "",
                                "hktv_status": new_st,
                                "route": orig.get("route") or "",
                                "order_date": orig.get("order_date"),
                                "first_synced_at_hk": orig.get("first_synced_at_hk") or synced_at_hk,
                                "synced_at_hk": synced_at_hk,
                            }
                        )
            except Exception:
                continue
        return store_updates

    with concurrent.futures.ThreadPoolExecutor(max_workers=API_MAX_CONCURRENT_STORES) as executor:
        futures = [
            executor.submit(_query_store_pending, sc, items)
            for sc, items in pending_by_store.items()
        ]
        for fut in concurrent.futures.as_completed(futures):
            try:
                updated_rows.extend(fut.result())
            except Exception:
                pass

    if updated_rows:
        changed_rows = _diff_and_record_transitions(client, updated_rows, synced_at_hk, source=source_tag)
        _safe_upsert_waybills(client, changed_rows)

    return checked_pending_count, len(updated_rows), time.time() - t0


def track_scanned_waybills_in_hub(
    lookback_days: int = IN_HUB_LOOKBACK_DAYS,
    source_tag: str = "SCANNED_IN_HUB_TRACKER",
) -> tuple[int, int, float]:
    with _SYNC_LOCK:
        client = get_db()
        return _track_scanned_waybills_in_hub_internal(
            client=client,
            lookback_days=lookback_days,
            source_tag=source_tag,
        )


def sync_orders_to_last_checking_db(
    target_store_codes: list,
    start_time: str,
    end_time: str,
    source_tag: str = "AUTO_SYNC",
    include_extra_checks: bool = False,
) -> tuple[int, int, dict, float]:
    """
    核心全量訂單同步：
    - 預設 include_extra_checks=False：純粹抓取指定日期區間新訂單與狀態異動（無重疊查詢）
    - 僅於每日 07:00 首輪同步時傳入 include_extra_checks=True，順帶執行一次改期核對與 IN_HUB 檢查
    """
    global _LAST_MISSING_WH_ORDERS
    with _SYNC_LOCK:
        t0 = time.time()
        client = get_db()
        synced_at_hk = get_hk_now().strftime("%Y-%m-%d %H:%M:%S")

        cred_resp = (
            client.table("store_info")
            .select("store_id, hktv_uuid, hktv_private_key")
            .in_("store_id", target_store_codes)
            .execute()
        )
        cred_map = {
            row["store_id"]: (row.get("hktv_uuid"), row.get("hktv_private_key"))
            for row in (cred_resp.data or [])
        }
        with _CRED_CACHE_LOCK:
            for sc, pair in cred_map.items():
                if pair[0] and pair[1]:
                    _STORE_CRED_CACHE[sc] = (str(pair[0]).strip(), str(pair[1]).strip())

        collected_waybills = []
        collected_missing_wh = []
        store_errors = {}

        with concurrent.futures.ThreadPoolExecutor(max_workers=API_MAX_CONCURRENT_STORES) as executor:
            future_map = {}
            for sc in target_store_codes:
                u_id, p_key = cred_map.get(sc, (None, None))
                fut = executor.submit(
                    _fetch_store_waybills_for_lc,
                    sc,
                    u_id,
                    p_key,
                    start_time,
                    end_time,
                    synced_at_hk,
                )
                future_map[fut] = sc

            for fut in concurrent.futures.as_completed(future_map):
                sc = future_map[fut]
                try:
                    wb_list, missing_wh, err = fut.result()
                    collected_waybills.extend(wb_list)
                    collected_missing_wh.extend(missing_wh)
                    if err:
                        store_errors[sc] = err
                except Exception as exc:
                    store_errors[sc] = str(exc)

        dedup_map = {}
        for w in collected_waybills:
            tid = w["tracking_id"]
            if is_ignored_tracking_id(tid):
                continue
            if tid in dedup_map:
                old_st = dedup_map[tid].get("hktv_status", "")
                new_st = w.get("hktv_status", "")
                if "CANCEL" in old_st and "CANCEL" not in new_st:
                    continue
            dedup_map[tid] = w

        final_rows = list(dedup_map.values())
        cancelled_count = sum(1 for r in final_rows if "CANCEL" in r.get("hktv_status", ""))

        with _SCHEDULER_STATE_LOCK:
            _LAST_MISSING_WH_ORDERS = collected_missing_wh

        changed_rows = _diff_and_record_transitions(client, final_rows, synced_at_hk, source=source_tag)
        _safe_upsert_waybills(client, changed_rows)

        extra_updated_cnt = 0
        if include_extra_checks:
            try:
                _, pdate_updated_cnt, _ = _sync_unscanned_pickup_dates_internal(
                    client=client,
                    target_store_codes=target_store_codes,
                    source_tag="MORNING_0700_DATE_CHECK",
                )
                extra_updated_cnt += pdate_updated_cnt
            except Exception:
                pass

            try:
                _, in_hub_updated_cnt, _ = _track_scanned_waybills_in_hub_internal(
                    client=client,
                    lookback_days=IN_HUB_LOOKBACK_DAYS,
                    source_tag=source_tag,
                )
                extra_updated_cnt += in_hub_updated_cnt
            except Exception:
                pass

        return len(changed_rows) + extra_updated_cnt, cancelled_count, store_errors, time.time() - t0


# ==========================================
# 🚀 HKTVmall MMS 運單狀態整批回寫引擎 (09:30-23:00 每 5 分鐘按店鋪打包，上限 20 張/包)
# ==========================================
def _translate_mms_error_for_office(status_code: int, raw_body: str = "") -> str:
    if status_code == 404:
        return "HKTVmall 系統找不到對應接口，未開通自動轉狀態功能，請在 MMS 人手更新為 PICKED。"
    if status_code in (401, 403):
        return "店鋪連線金鑰無權限或已過期，請通知辦公室檢查，並先在 MMS 人手更新為 PICKED。"
    if status_code == 429:
        return "HKTVmall 系統目前繁忙，請稍等一分鐘後按「重試失敗的 MMS 更新」。"
    if status_code >= 500:
        return "HKTVmall 系統暫時異常，請稍後再按「重試失敗的 MMS 更新」，或先在 MMS 人手更新。"
    clean_txt = str(raw_body or "").strip()
    if "<html" in clean_txt.lower():
        return f"HKTVmall 系統回覆異常（代碼 {status_code}），請在 MMS 人手更新為 PICKED。"
    return f"更新未成功（代碼 {status_code}）：{clean_txt[:120]}"


def _inspect_update_response(res_json, raw_body: str) -> tuple[bool, str]:
    if isinstance(res_json, dict):
        code_val = str(res_json.get("code") or "").upper().strip()
        if code_val and code_val not in ("0", "200", "SUCCESS", "OK"):
            err_detail = res_json.get("message") or res_json.get("msg") or raw_body[:120]
            return False, f"HKTVmall 拒絕更新：{err_detail}"

        top_status = str(res_json.get("status") or res_json.get("result") or "").upper().strip()
        if top_status in ("FAIL", "FAILED", "ERROR"):
            return False, f"HKTVmall 更新失敗：{raw_body[:120]}"

        data_obj = res_json.get("data")
        if isinstance(data_obj, dict):
            for err_key in ("failList", "failedList", "errorList", "errors"):
                err_items = data_obj.get(err_key)
                if err_items:
                    return False, f"HKTVmall 回報無法更新：{str(err_items)[:180]}"
            if "successList" in data_obj and isinstance(data_obj["successList"], list) and len(data_obj["successList"]) == 0:
                return False, "HKTVmall 未確認更新（清單為空），請檢查 MMS 狀態。"
        elif isinstance(data_obj, list):
            for item in data_obj:
                if isinstance(item, dict):
                    item_st = str(item.get("status") or item.get("result") or "").upper().strip()
                    if item_st in ("FAIL", "FAILED", "ERROR"):
                        return False, f"單筆更新失敗：{str(item)[:180]}"
                    if item.get("error") or item.get("failReason") or item.get("errorMessage"):
                        reason = item.get("failReason") or item.get("errorMessage") or item.get("error")
                        return False, f"無法更新狀態：{str(reason)[:180]}"

    elif isinstance(res_json, list):
        for item in res_json:
            if isinstance(item, dict):
                item_st = str(item.get("status") or item.get("result") or "").upper().strip()
                if item_st in ("FAIL", "FAILED", "ERROR"):
                    return False, f"單筆更新失敗：{str(item)[:180]}"
                if item.get("error") or item.get("failReason") or item.get("errorMessage"):
                    reason = item.get("failReason") or item.get("errorMessage") or item.get("error")
                    return False, f"無法更新狀態：{str(reason)[:180]}"

    return True, "已更新為 PICKED"


def call_hktv_update_order_status_batch(
    store_code: str,
    items: list[dict],
    target_status: str = MMS_TARGET_STATUS,
) -> tuple[bool, str]:
    """
    對同一間店鋪的最多 20 筆運單，打包成一個 JSON Array 一次呼叫 HKTVmall updateOrderStatus API
    """
    if not store_code or not items:
        return False, "批次資料為空，無法更新。"

    u_id, p_key = _get_store_credentials(store_code)
    if not u_id or not p_key:
        return False, f"店鋪 {store_code} 尚未設定系統連線資料，請通知辦公室補設，並先在 MMS 人手更新。"

    try:
        headers = _build_hktv_headers(u_id, p_key, store_code)
    except Exception:
        return False, f"店鋪 {store_code} 連線金鑰格式異常，請通知辦公室檢查。"

    payload = [
        {
            "orderNumber": it["order_number"],
            "trackingId": it["tracking_id"],
            "status": target_status,
        }
        for it in items
    ]

    for attempt in range(2):
        try:
            resp = requests.post(
                HKTV_UPDATE_STATUS_ENDPOINT,
                headers=headers,
                json=payload,
                timeout=25,
            )
            if resp.status_code == 429 and attempt == 0:
                time.sleep(2.0)
                continue

            body_text = resp.text[:300]
            if resp.status_code != 200:
                return False, _translate_mms_error_for_office(resp.status_code, body_text)

            try:
                res_json = resp.json()
                ok_flag, parsed_msg = _inspect_update_response(res_json, body_text)
                if ok_flag:
                    return True, f"已整批更新為 {target_status}"
                return False, parsed_msg
            except Exception:
                return True, f"已整批更新為 {target_status}"

        except Exception:
            if attempt == 0:
                time.sleep(1.0)
                continue
            return False, "連線 HKTVmall 逾時（網絡不穩），請稍後按「重試失敗的 MMS 更新」。"

    return False, "連線異常，請稍後按「重試失敗的 MMS 更新」。"


def _finalize_mms_task_db(
    client: Client,
    task: dict,
    ok: bool,
    msg: str,
    intermediate_status: str = "",
):
    """將單筆任務的最終 MMS 回寫結果寫回資料庫與狀態歷史"""
    log_id = task.get("log_id")
    tracking_id = task["tracking_id"]
    order_number = task["order_number"]
    store_code = task["store_code"]
    target_status = task.get("target_status", MMS_TARGET_STATUS)
    now_hk_str = get_hk_now().strftime("%Y-%m-%d %H:%M:%S")

    try:
        if log_id:
            log_update_payload = {
                "mms_sync_status": "SUCCESS" if ok else "FAILED",
                "mms_target_status": target_status,
                "mms_response_msg": msg,
                "mms_synced_at_hk": now_hk_str if ok else None,
            }
            if intermediate_status:
                log_update_payload["hktv_status"] = intermediate_status
            client.table("last_checking_logs").update(log_update_payload).eq("id", log_id).execute()

        if ok:
            client.table("last_checking_waybills").update(
                {
                    "hktv_status": target_status,
                    "synced_at_hk": now_hk_str,
                }
            ).eq("tracking_id", tracking_id).execute()
            record_waybill_status_change(
                tracking_id=tracking_id,
                order_id=order_number,
                store_code=store_code,
                new_status=target_status,
                recorded_at_hk=now_hk_str,
                source="MMS_SCAN_UPDATE",
                remark=f"最後防線掃描完成，回寫狀態為 {target_status}",
            )
    except Exception as db_err:
        print(f"⚠️ 更新 MMS 同步狀態至資料庫失敗 ({tracking_id}): {db_err}")


def _process_mms_single_fallback(client: Client, task: dict) -> bool:
    """
    當整批打包失敗時，針對單筆任務執行獨立處理；
    若原狀態為 CONFIRMED，則自動執行兩段式補救（CONFIRMED -> ACKNOWLEDGED -> PICKED）
    """
    tracking_id = task["tracking_id"]
    order_number = task["order_number"]
    store_code = task["store_code"]
    current_status = str(task.get("current_status") or "").strip().upper()
    target_status = task.get("target_status", MMS_TARGET_STATUS)
    intermediate_status = ""

    ok, msg = call_hktv_update_order_status_batch(
        store_code=store_code,
        items=[task],
        target_status=target_status,
    )

    is_not_found_404 = "找不到對應接口" in msg

    if not ok and not is_not_found_404 and current_status == "CONFIRMED" and target_status == "PICKED":
        ack_ok, ack_msg = call_hktv_update_order_status_batch(
            store_code=store_code,
            items=[task],
            target_status="ACKNOWLEDGED",
        )
        if ack_ok:
            intermediate_status = "ACKNOWLEDGED"
            ack_hk_str = get_hk_now().strftime("%Y-%m-%d %H:%M:%S")
            try:
                client.table("last_checking_waybills").update(
                    {
                        "hktv_status": "ACKNOWLEDGED",
                        "synced_at_hk": ack_hk_str,
                    }
                ).eq("tracking_id", tracking_id).execute()
                record_waybill_status_change(
                    tracking_id=tracking_id,
                    order_id=order_number,
                    store_code=store_code,
                    new_status="ACKNOWLEDGED",
                    recorded_at_hk=ack_hk_str,
                    source="MMS_SCAN_UPDATE",
                    remark="兩段式回寫：先轉為 ACKNOWLEDGED",
                )
            except Exception:
                pass

            time.sleep(1.0)
            ok, pick_msg = call_hktv_update_order_status_batch(
                store_code=store_code,
                items=[task],
                target_status="PICKED",
            )
            msg = (
                "已更新為 PICKED（兩段式補救成功）"
                if ok
                else f"已轉為接單狀態，但轉 PICKED 失敗：{pick_msg}"
            )
        else:
            msg = ack_msg

    _finalize_mms_task_db(client, task, ok, msg, intermediate_status=intermediate_status)
    return ok


def _process_mms_batch_tasks(tasks: list[dict]) -> tuple[int, int]:
    """
    核心批次處理器：
    1. 按 (store_code, target_status) 自動分組
    2. 每組按 MMS_BATCH_MAX_PER_REQUEST (20 張) 切分打包發送
    3. 若整包成功則全包標記 SUCCESS；若整包失敗則自動逐筆拆出做兩段式補救（不影響其他單）
    """
    if not tasks:
        return 0, 0

    client = get_db()
    ok_cnt = 0
    fail_cnt = 0

    grouped: dict[tuple[str, str], list[dict]] = {}
    for t in tasks:
        sc = str(t.get("store_code") or "").strip()
        tgt = str(t.get("target_status") or MMS_TARGET_STATUS).strip().upper()
        if not sc or not t.get("order_number") or not t.get("tracking_id"):
            _finalize_mms_task_db(client, t, False, "運單資料不完整（缺少店鋪代號或訂單編號），無法更新。")
            fail_cnt += 1
            continue
        grouped.setdefault((sc, tgt), []).append(t)

    for (sc, tgt), store_tasks in grouped.items():
        for idx in range(0, len(store_tasks), MMS_BATCH_MAX_PER_REQUEST):
            chunk = store_tasks[idx : idx + MMS_BATCH_MAX_PER_REQUEST]
            batch_ok, batch_msg = call_hktv_update_order_status_batch(
                store_code=sc,
                items=chunk,
                target_status=tgt,
            )

            if batch_ok:
                for t in chunk:
                    _finalize_mms_task_db(
                        client,
                        t,
                        True,
                        f"已批次更新為 {tgt}（本包 {len(chunk)} 件）",
                    )
                    ok_cnt += 1
            else:
                if "找不到對應接口" in batch_msg or "無權限或已過期" in batch_msg or "尚未設定系統連線資料" in batch_msg:
                    for t in chunk:
                        _finalize_mms_task_db(client, t, False, batch_msg)
                        fail_cnt += 1
                else:
                    for t in chunk:
                        single_ok = _process_mms_single_fallback(client, t)
                        if single_ok:
                            ok_cnt += 1
                        else:
                            fail_cnt += 1

    return ok_cnt, fail_cnt


def enqueue_mms_status_update(
    log_id,
    store_code: str,
    order_number: str,
    tracking_id: str,
    current_status: str = "",
    target_status: str = MMS_TARGET_STATUS,
):
    """
    前端掃描通過後僅將狀態保持為 PENDING 排入資料庫批次佇列，
    不阻塞掃描槍連續作業，交由背景於 09:30-23:00 每 5 分鐘整批打包回寫 MMS。
    """
    if not MMS_AUTO_UPDATE_ENABLED or is_ignored_tracking_id(tracking_id):
        return

    ensure_mms_worker_started()


def process_pending_mms_queue_from_db(limit_batch: int = 200) -> tuple[int, int]:
    """從資料庫撈取所有 PENDING 運單，按店鋪每包最多 20 張整批回寫至 MMS"""
    if IS_CLOUD_ENV or not MMS_AUTO_UPDATE_ENABLED:
        return 0, 0

    with _MMS_RELAY_LOCK:
        client = get_db()
        yesterday_str = (get_hk_now() - timedelta(days=1)).strftime("%Y-%m-%d")

        try:
            resp = (
                client.table("last_checking_logs")
                .select("id, tracking_id, order_id, store_code, hktv_status, mms_target_status")
                .eq("mms_sync_status", "PENDING")
                .gte("scanned_at_hk", f"{yesterday_str} 00:00:00")
                .order("id", desc=False)
                .limit(limit_batch)
                .execute()
            )
        except Exception:
            return 0, 0

        rows = resp.data or []
        if not rows:
            return 0, 0

        tasks_to_run = []
        missing_info_tids = []

        for r in rows:
            log_id = r.get("id")
            if not log_id or log_id in _MMS_IN_FLIGHT_IDS:
                continue
            tid = str(r.get("tracking_id") or "").strip()
            if is_ignored_tracking_id(tid):
                continue

            _MMS_IN_FLIGHT_IDS.add(log_id)
            ord_no = str(r.get("order_id") or "").strip()
            sc = str(r.get("store_code") or "").strip()
            cur_st = str(r.get("hktv_status") or "").strip().upper()
            if not ord_no or not sc:
                missing_info_tids.append(tid)

            tasks_to_run.append(
                {
                    "log_id": log_id,
                    "tracking_id": tid,
                    "order_number": ord_no,
                    "store_code": sc,
                    "current_status": cur_st,
                    "target_status": r.get("mms_target_status") or MMS_TARGET_STATUS,
                }
            )

        if not tasks_to_run:
            return 0, 0

        try:
            if missing_info_tids:
                wb_lookup = {}
                for i in range(0, len(missing_info_tids), 300):
                    sub_tids = missing_info_tids[i : i + 300]
                    wb_resp = (
                        client.table("last_checking_waybills")
                        .select("tracking_id, order_id, store_code, hktv_status")
                        .in_("tracking_id", sub_tids)
                        .execute()
                    )
                    for w in (wb_resp.data or []):
                        wb_lookup[str(w.get("tracking_id") or "").strip()] = w

                for t in tasks_to_run:
                    wb_info = wb_lookup.get(t["tracking_id"])
                    if wb_info:
                        t["order_number"] = t["order_number"] or str(wb_info.get("order_id") or "").strip()
                        t["store_code"] = t["store_code"] or str(wb_info.get("store_code") or "").strip()
                        latest_st = str(wb_info.get("hktv_status") or "").strip().upper()
                        if latest_st:
                            t["current_status"] = latest_st

            return _process_mms_batch_tasks(tasks_to_run)
        finally:
            for t in tasks_to_run:
                _MMS_IN_FLIGHT_IDS.discard(t["log_id"])


def _mms_batch_worker_loop():
    """本機背景執行緒：僅於 09:30–23:00 每 5 分鐘整批推送一次 PENDING 運單至 MMS（23:00–09:30 自動休眠）"""
    while True:
        time.sleep(MMS_BATCH_SYNC_INTERVAL_SEC)
        now_hk = get_hk_now()
        if not is_mms_polling_active_window(now_hk):
            continue
        try:
            ok_cnt, fail_cnt = process_pending_mms_queue_from_db(limit_batch=200)
            if ok_cnt > 0 or fail_cnt > 0:
                now_str = get_hk_now().strftime("%Y-%m-%d %H:%M:%S")
                print(
                    f"[{now_str} HKT] 【5分鐘批次 MMS 回寫 PICKED】"
                    f"成功：{ok_cnt} 筆 ｜ 失敗：{fail_cnt} 筆"
                )
        except Exception as e:
            print(f"⚠️ 5分鐘批次 MMS 執行緒異常: {e}")


def ensure_mms_worker_started():
    global _MMS_WORKER_STARTED
    if IS_CLOUD_ENV:
        return
    if not _MMS_WORKER_STARTED:
        with _MMS_WORKER_LOCK:
            if not _MMS_WORKER_STARTED:
                t = threading.Thread(
                    target=_mms_batch_worker_loop,
                    name="LC_MMS_5min_Batch_Updater",
                    daemon=True,
                )
                t.start()
                _MMS_WORKER_STARTED = True


def retry_failed_mms_updates(date_prefix: str, include_pending: bool = True) -> tuple[int, int]:
    """
    手動一鍵重試當日 FAILED（及可選即時推送尚在排隊的 PENDING）運單，同樣採用按店鋪整批打包
    """
    client = get_db()
    target_states = ["FAILED", "PENDING"] if include_pending else ["FAILED"]
    resp = (
        client.table("last_checking_logs")
        .select("id, tracking_id, order_id, store_code, hktv_status, mms_target_status")
        .like("scanned_at_hk", f"{date_prefix}%")
        .in_("mms_sync_status", target_states)
        .execute()
    )
    rows = resp.data or []
    if not rows:
        return 0, 0

    if IS_CLOUD_ENV:
        requeued_cnt = 0
        for r in rows:
            tid = str(r.get("tracking_id") or "").strip()
            if is_ignored_tracking_id(tid):
                continue
            try:
                client.table("last_checking_logs").update(
                    {
                        "mms_sync_status": "PENDING",
                        "mms_response_msg": "已重新排隊，等待辦公室主機 5 分鐘批次自動回寫 PICKED",
                    }
                ).eq("id", r["id"]).execute()
                requeued_cnt += 1
            except Exception:
                pass
        return requeued_cnt, 0

    tasks_to_run = []
    for r in rows:
        tid = str(r.get("tracking_id") or "").strip()
        if is_ignored_tracking_id(tid):
            continue
        tasks_to_run.append(
            {
                "log_id": r["id"],
                "tracking_id": tid,
                "order_number": str(r.get("order_id") or "").strip(),
                "store_code": str(r.get("store_code") or "").strip(),
                "current_status": str(r.get("hktv_status") or "").strip().upper(),
                "target_status": r.get("mms_target_status") or MMS_TARGET_STATUS,
            }
        )

    return _process_mms_batch_tasks(tasks_to_run)


# ==========================================
# 📝 全英文 CSV 同步總結日誌寫入（防檔案損毀且 Excel 開啟無亂碼）
# ==========================================
def write_sync_log(
    status: str,
    total_waybills: int,
    cancelled_count: int,
    duration: float,
    error_details: str = "",
    trigger_source: str = "AUTO",
):
    ts_str = get_hk_now().strftime("%Y-%m-%d %H:%M:%S")
    task_eng = _SOURCE_TASK_ENG_MAP.get(trigger_source, trigger_source)

    fieldnames = [
        "Sync_Time_HKT",
        "Task_Type",
        "Status",
        "Updated_Waybills",
        "Cancelled_Count",
        "Duration_Sec",
        "Error_Details",
    ]
    row = {
        "Sync_Time_HKT": ts_str,
        "Task_Type": task_eng,
        "Status": status,
        "Updated_Waybills": total_waybills,
        "Cancelled_Count": cancelled_count,
        "Duration_Sec": round(duration, 2),
        "Error_Details": error_details,
    }
    _append_english_csv_rows("LC_Sync_Log", fieldnames, [row])


# ==========================================
# ⏱️ App 內建精準排程引擎（無開機重複抓單、無重疊巡邏）
# ==========================================
def _is_within_fast_in_hub_window(now_hk: datetime) -> bool:
    cur_t = now_hk.time()
    for start_t, end_t in IN_HUB_FAST_TRACK_WINDOWS_HK:
        if start_t <= cur_t <= end_t:
            return True
    return False


def _compute_next_sync_label(now_hk: datetime) -> str:
    base_min = now_hk.replace(second=0, microsecond=0)
    for step in range(1, 1441):
        dt_cand = base_min + timedelta(minutes=step)
        hhmm_str = dt_cand.strftime("%H:%M")

        is_morning_0700 = hhmm_str == FIRST_MORNING_SYNC_TIME_HK
        is_full_slot = hhmm_str in FULL_ORDER_SYNC_TIMES_HK
        is_pdate_slot = hhmm_str in PICKUP_DATE_SYNC_TIMES_HK
        is_in_hub_slot = _is_within_fast_in_hub_window(dt_cand) and (
            dt_cand.minute % IN_HUB_FAST_INTERVAL_MINUTES == 0
        )

        if is_morning_0700 or is_full_slot or is_pdate_slot or is_in_hub_slot:
            return hhmm_str
    return FIRST_MORNING_SYNC_TIME_HK


def _get_chinese_task_label(trigger_source: str) -> str:
    label_map = {
        "MORNING_0700_FULL_AND_DATE_SYNC": "07:00 首輪全量抓單＋改期核對＋IN_HUB",
        "CUTOFF_1305_SYNC": "13:05 截單前全量補抓",
        "CUTOFF_2202_SYNC": "22:02 截單後全量補抓",
        "SCHEDULED_FULL_ORDER_SYNC": "定時全量抓單 (Today ~ Today+1)",
        "PICKUP_DATE_SYNC_1400": "14:00 未掃描運單改期核對 (Today-5 ~ Today+2)",
        "PICKUP_DATE_SYNC_1940": "19:40 未掃描運單改期核對 (Today-5 ~ Today+2)",
        "FAST_15MIN_IN_HUB_PATROL": "每 15 分鐘 IN_HUB 入倉巡邏",
        "CLI_MANUAL_ONCE": "手動單次全量抓單",
    }
    return label_map.get(trigger_source, trigger_source)


def _execute_scheduled_sync(
    trigger_source: str = "SCHEDULED_FULL_ORDER_SYNC",
    include_extra_checks: bool = False,
):
    task_label = _get_chinese_task_label(trigger_source)
    with _SCHEDULER_STATE_LOCK:
        _SCHEDULER_STATUS["last_status"] = "RUNNING"
        _SCHEDULER_STATUS["last_task_label"] = task_label

    hk_now = get_hk_now()
    try:
        target_stores = get_all_store_codes()
        if not target_stores:
            write_sync_log("SKIP", 0, 0, 0.0, "No store codes found", trigger_source=trigger_source)
            with _SCHEDULER_STATE_LOCK:
                _SCHEDULER_STATUS.update(
                    {
                        "last_run_hk": hk_now.strftime("%Y-%m-%d %H:%M:%S"),
                        "last_task_label": task_label,
                        "last_status": "SKIP",
                        "last_total": 0,
                        "last_cancel": 0,
                        "last_duration": 0.0,
                        "last_error": "No store codes found",
                        "next_run_hk": _compute_next_sync_label(get_hk_now()),
                    }
                )
            return

        start_time = hk_now.strftime("%Y-%m-%d 00:00:00")
        end_time = (hk_now + timedelta(days=1)).strftime("%Y-%m-%d 23:59:59")

        total_cnt, cancel_cnt, store_errors, duration = sync_orders_to_last_checking_db(
            target_store_codes=target_stores,
            start_time=start_time,
            end_time=end_time,
            source_tag=trigger_source,
            include_extra_checks=include_extra_checks,
        )

        err_summary = "; ".join([f"{sc}: {msg}" for sc, msg in store_errors.items()]) if store_errors else ""
        status_label = "PARTIAL_WARN" if store_errors else "SUCCESS"
        write_sync_log(status_label, total_cnt, cancel_cnt, duration, err_summary, trigger_source=trigger_source)

        finish_hk = get_hk_now()
        with _SCHEDULER_STATE_LOCK:
            _SCHEDULER_STATUS.update(
                {
                    "last_run_hk": finish_hk.strftime("%Y-%m-%d %H:%M:%S"),
                    "last_task_label": task_label,
                    "last_status": status_label,
                    "last_total": total_cnt,
                    "last_cancel": cancel_cnt,
                    "last_duration": round(duration, 2),
                    "last_error": err_summary,
                    "next_run_hk": _compute_next_sync_label(finish_hk),
                }
            )
    except Exception as e:
        write_sync_log("ERROR", 0, 0, 0.0, str(e), trigger_source=trigger_source)
        finish_hk = get_hk_now()
        with _SCHEDULER_STATE_LOCK:
            _SCHEDULER_STATUS.update(
                {
                    "last_run_hk": finish_hk.strftime("%Y-%m-%d %H:%M:%S"),
                    "last_task_label": task_label,
                    "last_status": "ERROR",
                    "last_error": str(e),
                    "next_run_hk": _compute_next_sync_label(finish_hk),
                }
            )


def _execute_pickup_date_sync_job(trigger_source: str = "SCHEDULED_PICKUP_DATE_SYNC"):
    task_label = _get_chinese_task_label(trigger_source)
    with _SCHEDULER_STATE_LOCK:
        _SCHEDULER_STATUS["last_status"] = "RUNNING"
        _SCHEDULER_STATUS["last_task_label"] = task_label

    try:
        checked_cnt, updated_cnt, duration = sync_unscanned_pickup_dates(
            target_store_codes=None,
            source_tag=trigger_source,
        )
        write_sync_log(
            "SUCCESS",
            updated_cnt,
            0,
            duration,
            error_details=f"Checked {checked_cnt} unscanned waybills (Today-5~+2), updated {updated_cnt}",
            trigger_source=trigger_source,
        )
        finish_hk = get_hk_now()
        with _SCHEDULER_STATE_LOCK:
            _SCHEDULER_STATUS.update(
                {
                    "last_run_hk": finish_hk.strftime("%Y-%m-%d %H:%M:%S"),
                    "last_task_label": task_label,
                    "last_status": "SUCCESS",
                    "last_total": updated_cnt,
                    "last_cancel": 0,
                    "last_duration": round(duration, 2),
                    "last_error": "",
                    "next_run_hk": _compute_next_sync_label(finish_hk),
                }
            )
    except Exception as e:
        write_sync_log("ERROR", 0, 0, 0.0, str(e), trigger_source=trigger_source)
        finish_hk = get_hk_now()
        with _SCHEDULER_STATE_LOCK:
            _SCHEDULER_STATUS.update(
                {
                    "last_run_hk": finish_hk.strftime("%Y-%m-%d %H:%M:%S"),
                    "last_task_label": task_label,
                    "last_status": "ERROR",
                    "last_error": str(e),
                    "next_run_hk": _compute_next_sync_label(finish_hk),
                }
            )


def _execute_fast_in_hub_patrol(trigger_source: str = "FAST_15MIN_IN_HUB_PATROL"):
    task_label = _get_chinese_task_label(trigger_source)
    with _SCHEDULER_STATE_LOCK:
        _SCHEDULER_STATUS["last_status"] = "RUNNING"
        _SCHEDULER_STATUS["last_task_label"] = task_label

    try:
        checked_cnt, updated_cnt, duration = track_scanned_waybills_in_hub(
            lookback_days=IN_HUB_LOOKBACK_DAYS,
            source_tag=trigger_source,
        )
        write_sync_log(
            "SUCCESS",
            updated_cnt,
            0,
            duration,
            error_details=f"Checked {checked_cnt} pending IN_HUB waybills, status changed {updated_cnt}",
            trigger_source=trigger_source,
        )
        finish_hk = get_hk_now()
        with _SCHEDULER_STATE_LOCK:
            _SCHEDULER_STATUS.update(
                {
                    "last_run_hk": finish_hk.strftime("%Y-%m-%d %H:%M:%S"),
                    "last_task_label": task_label,
                    "last_status": "SUCCESS",
                    "last_total": updated_cnt,
                    "last_cancel": 0,
                    "last_duration": round(duration, 2),
                    "last_error": "",
                    "next_run_hk": _compute_next_sync_label(finish_hk),
                }
            )
    except Exception as e:
        write_sync_log("ERROR", 0, 0, 0.0, str(e), trigger_source=trigger_source)
        finish_hk = get_hk_now()
        with _SCHEDULER_STATE_LOCK:
            _SCHEDULER_STATUS.update(
                {
                    "last_run_hk": finish_hk.strftime("%Y-%m-%d %H:%M:%S"),
                    "last_task_label": task_label,
                    "last_status": "ERROR",
                    "last_error": str(e),
                    "next_run_hk": _compute_next_sync_label(finish_hk),
                }
            )


def _scheduler_worker_loop():
    """啟動後直接進入待命，按設定時間點精準觸發（取消開機立即同步，避免重啟流量尖峰）"""
    now_hk = get_hk_now()
    executed_today = {
        "date": now_hk.strftime("%Y-%m-%d"),
        "slots": set(),
    }
    with _SCHEDULER_STATE_LOCK:
        _SCHEDULER_STATUS["next_run_hk"] = _compute_next_sync_label(now_hk)

    while True:
        time.sleep(15)
        now_hk = get_hk_now()
        today_str = now_hk.strftime("%Y-%m-%d")
        current_hhmm = now_hk.strftime("%H:%M")
        minute_int = now_hk.minute

        if executed_today["date"] != today_str:
            executed_today = {"date": today_str, "slots": set()}

        if current_hhmm in executed_today["slots"]:
            continue

        is_morning_0700 = current_hhmm == FIRST_MORNING_SYNC_TIME_HK
        is_full_sync = current_hhmm in FULL_ORDER_SYNC_TIMES_HK
        is_pdate_sync = current_hhmm in PICKUP_DATE_SYNC_TIMES_HK
        is_in_hub_patrol = _is_within_fast_in_hub_window(now_hk) and (
            minute_int % IN_HUB_FAST_INTERVAL_MINUTES == 0
        )

        if is_morning_0700:
            executed_today["slots"].add(current_hhmm)
            _execute_scheduled_sync(
                trigger_source="MORNING_0700_FULL_AND_DATE_SYNC",
                include_extra_checks=True,
            )
        elif is_full_sync:
            executed_today["slots"].add(current_hhmm)
            if current_hhmm == "13:05":
                src = "CUTOFF_1305_SYNC"
            elif current_hhmm == "22:02":
                src = "CUTOFF_2202_SYNC"
            else:
                src = "SCHEDULED_FULL_ORDER_SYNC"
            _execute_scheduled_sync(trigger_source=src, include_extra_checks=False)
        elif is_pdate_sync:
            executed_today["slots"].add(current_hhmm)
            _execute_pickup_date_sync_job(
                trigger_source=f"PICKUP_DATE_SYNC_{current_hhmm.replace(':', '')}"
            )
        elif is_in_hub_patrol:
            executed_today["slots"].add(current_hhmm)
            _execute_fast_in_hub_patrol(trigger_source="FAST_15MIN_IN_HUB_PATROL")
        else:
            with _SCHEDULER_STATE_LOCK:
                if _SCHEDULER_STATUS["last_status"] != "RUNNING":
                    _SCHEDULER_STATUS["next_run_hk"] = _compute_next_sync_label(now_hk)


def start_internal_hourly_scheduler() -> bool:
    global _SCHEDULER_STARTED
    with _SCHEDULER_INIT_LOCK:
        if _SCHEDULER_STARTED:
            return False
        t = threading.Thread(target=_scheduler_worker_loop, name="LC_HalfHourly_Sync_Worker", daemon=True)
        t.start()
        _SCHEDULER_STARTED = True
        ensure_mms_worker_started()
        with _SCHEDULER_STATE_LOCK:
            _SCHEDULER_STATUS["running"] = True
            _SCHEDULER_STATUS["next_run_hk"] = _compute_next_sync_label(get_hk_now())
        return True


def get_scheduler_status() -> dict:
    with _SCHEDULER_STATE_LOCK:
        return dict(_SCHEDULER_STATUS)

def update_scheduler_error_from_manual(store_errors: dict):
    """手動同步後，立即更新排程狀態中的錯誤訊息，讓左側邊欄同步顯示最新 HTTP 401 名單"""
    err_summary = "; ".join([f"{sc}: {msg}" for sc, msg in store_errors.items()]) if store_errors else ""
    with _SCHEDULER_STATE_LOCK:
        _SCHEDULER_STATUS["last_error"] = err_summary


# lc_service.py
