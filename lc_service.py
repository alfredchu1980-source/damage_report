# lc_service.py
import base64
import concurrent.futures
import os
import queue
import random
import threading
import time
import tomllib
import uuid
from datetime import datetime, timedelta

import jwt
import pandas as pd
import requests
from cryptography.hazmat.primitives.serialization import (
    load_der_private_key,
    load_pem_private_key,
)
from supabase import Client, create_client

from lc_config import (
    HK_TZ,
    HKTV_OAPI_BASE_URL,
    HKTV_UPDATE_STATUS_ENDPOINT,
    IN_HUB_FAST_INTERVAL_MINUTES,
    IN_HUB_FAST_TRACK_WINDOWS_HK,
    IN_HUB_LOOKBACK_DAYS,
    INTERNAL_SYNC_EXTRA_TIMES_HK,
    INTERNAL_SYNC_MINUTES,
    INTERNAL_SYNC_START_HOUR,
    INTERNAL_SYNC_START_MINUTE,
    INTERNAL_SYNC_STOP_HOUR,
    LOCAL_LOG_DIR,
    MMS_AUTO_UPDATE_ENABLED,
    MMS_TARGET_STATUS,
    NAS_LOG_DIR,
    PICKUP_DATE_FORWARD_DAYS,
    PICKUP_DATE_LOOKBACK_DAYS,
    PICKUP_DATE_SYNC_TIMES_HK,
)

_CACHED_SUPABASE_CLIENT: Client | None = None
_DB_LOCK = threading.Lock()
_SYNC_LOCK = threading.Lock()

_SCHEDULER_STARTED = False
_SCHEDULER_INIT_LOCK = threading.Lock()
_SCHEDULER_STATE_LOCK = threading.Lock()
_SCHEDULER_STATUS = {
    "running": False,
    "last_run_hk": "尚未執行",
    "last_status": "IDLE",
    "last_total": 0,
    "last_cancel": 0,
    "last_duration": 0.0,
    "last_error": "",
    "next_run_hk": "-",
}

# 最近一次同步中缺少 warehouseId 的訂單通報清單
_LAST_MISSING_WH_ORDERS: list[dict] = []

# MMS 狀態更新專用快取與背景佇列
_STORE_CRED_CACHE = {}
_CRED_CACHE_LOCK = threading.Lock()
_MMS_UPDATE_QUEUE = queue.Queue()
_MMS_WORKER_STARTED = False
_MMS_WORKER_LOCK = threading.Lock()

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


def is_ignored_tracking_id(tracking_id: str) -> bool:
    """判斷是否為非本倉處理之英文字母開頭運單（如 SS、TA、TT 等）"""
    tid = str(tracking_id or "").strip()
    if not tid:
        return True
    first_ch = tid[0]
    return ("A" <= first_ch <= "Z") or ("a" <= first_ch <= "z")


def get_hk_now() -> datetime:
    return datetime.now(HK_TZ)


def get_last_missing_wh_orders() -> list[dict]:
    """取得最近一次同步時 HKTVmall API 未回傳 warehouseId 的訂單通報清單"""
    with _SCHEDULER_STATE_LOCK:
        return list(_LAST_MISSING_WH_ORDERS)


def _normalize_hktv_datetime(raw_val) -> str:
    """將 HKTVmall API 回傳之日期時間（字串、ISO8601 或 Unix 毫秒）標準化為香港時間 YYYY-MM-DD HH:MM:SS"""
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
    """依序從環境變數或 .streamlit/secrets.toml 讀取金鑰（完全不依賴 Streamlit UI）"""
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


def get_all_store_codes() -> list:
    client = get_db()
    rows = fetch_all_rows(client.table("store_info").select("store_id"))
    return sorted(list(set(str(r["store_id"]).strip() for r in rows if r.get("store_id"))))


def get_store_label_map() -> dict:
    """從 store_info 讀取所有 store_id 與 store_name 對照表，供指定店鋪下拉選單搜尋顯示"""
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
    client = get_db()
    wh_resp = client.table("warehouse_config").select("operational_group").execute()
    return sorted(
        list(
            set(
                r["operational_group"].strip()
                for r in (wh_resp.data or [])
                if r.get("operational_group") and str(r["operational_group"]).strip()
            )
        )
    )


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
# 🔐 私鑰解析與 HKTVmall JWT 簽章（兼容 PKCS#1 / PKCS#8）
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
# 📡 HKTVmall Open API 全狀態訂單同步引擎 (Getting Orders)
# ==========================================
def _fetch_store_waybills_for_lc(
    store_code: str,
    store_uuid: str,
    private_key_pem: str,
    start_time: str,
    end_time: str,
    synced_at_hk: str,
) -> tuple[list, list, str]:
    """
    抓取單一店鋪訂單。
    1. 凡英文字母開頭之 trackingId（如 SS、TA、TT 等）直接略過不處理。
    2. 嚴格保留 HKTVmall API 回傳的原始 warehouseId。
    """
    if not store_uuid or not private_key_pem:
        return [], [], "資料庫缺少 API Key (UUID) 或私鑰 (Private Key)"

    time.sleep(random.uniform(0.2, 0.8))

    try:
        headers = _build_hktv_headers(store_uuid, private_key_pem, store_code)
    except Exception as e:
        return [], [], str(e)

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
            return [], [], f"網路連線異常：{str(e)}"

        if resp.status_code == 429:
            time.sleep(3)
            continue
        if resp.status_code in (401, 403):
            return [], [], f"API Key 認證失敗 (HTTP {resp.status_code})，請檢查金鑰是否過期或無效"
        if resp.status_code != 200:
            return [], [], f"API 請求失敗 (HTTP {resp.status_code})：{resp.text[:150]}"

        data = resp.json()
        if isinstance(data, dict) and "code" in data:
            code_str = str(data.get("code") or "").upper()
            if code_str not in ("0", "200", "SUCCESS", "OK", ""):
                err_msg = data.get("message") or data.get("msg") or str(data)
                return [], [], f"API 拒絕存取 (Code: {data.get('code')})：{err_msg}"

        sub_orders = (data.get("data") or {}).get("subOrderNumbers") if isinstance(data.get("data"), dict) else None
        if sub_orders is None:
            return [], [], f"API 回傳結構異常（可能金鑰無權限）：{str(data)[:150]}"

        if not sub_orders:
            break

        all_order_ids.extend(sub_orders)
        if len(sub_orders) < page_size:
            break
        page += 1
        time.sleep(0.5)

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
            return waybills, missing_wh_list, f"拉取明細網路異常：{str(e)}"

        if d_resp.status_code in (401, 403):
            return waybills, missing_wh_list, f"拉取明細時 API Key 認證失敗 (HTTP {d_resp.status_code})"
        if d_resp.status_code != 200:
            return waybills, missing_wh_list, f"拉取明細失敗 (HTTP {d_resp.status_code})：{d_resp.text[:150]}"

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
            time.sleep(1.0)

    return waybills, missing_wh_list, ""


def _preserve_first_synced_timestamps(client: Client, rows: list):
    """查詢已存在之 tracking_id 的首次抓取時間，避免後續更新時覆蓋 first_synced_at_hk"""
    if not rows:
        return
    tids = [r["tracking_id"] for r in rows if r.get("tracking_id")]
    existing_first_map = {}
    existing_order_date_map = {}

    try:
        for i in range(0, len(tids), 300):
            batch_tids = tids[i : i + 300]
            resp = (
                client.table("last_checking_waybills")
                .select("tracking_id, first_synced_at_hk, order_date")
                .in_("tracking_id", batch_tids)
                .execute()
            )
            for item in (resp.data or []):
                t = item.get("tracking_id")
                if t:
                    if item.get("first_synced_at_hk"):
                        existing_first_map[t] = item["first_synced_at_hk"]
                    if item.get("order_date"):
                        existing_order_date_map[t] = item["order_date"]
    except Exception:
        return

    for r in rows:
        t = r.get("tracking_id")
        if t in existing_first_map:
            r["first_synced_at_hk"] = existing_first_map[t]
        if not r.get("order_date") and t in existing_order_date_map:
            r["order_date"] = existing_order_date_map[t]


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
    """寫入單筆狀態或日期變更時間點至 waybill_status_history（英文字母開頭運單自動略過）"""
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


def _record_batch_status_transitions(client: Client, rows: list, synced_at_hk: str, source: str = "AUTO_SYNC"):
    """比對資料庫既有狀態與理貨日期，凡屬新運單、狀態跳轉或理貨日期改期者，批次寫入 waybill_status_history"""
    valid_rows = [r for r in rows if r.get("tracking_id") and not is_ignored_tracking_id(r["tracking_id"])]
    if not valid_rows:
        return
    tids = [r["tracking_id"] for r in valid_rows]
    existing_map = {}

    try:
        for i in range(0, len(tids), 300):
            batch_tids = tids[i : i + 300]
            resp = (
                client.table("last_checking_waybills")
                .select("tracking_id, hktv_status, pickup_date")
                .in_("tracking_id", batch_tids)
                .execute()
            )
            for item in (resp.data or []):
                t = item.get("tracking_id")
                if t:
                    existing_map[t] = {
                        "hktv_status": str(item.get("hktv_status") or "").strip().upper(),
                        "pickup_date": str(item.get("pickup_date") or "").strip()[:10],
                    }
    except Exception:
        return

    history_inserts = []
    for r in valid_rows:
        tid = r.get("tracking_id")
        new_st = str(r.get("hktv_status") or "").strip().upper()
        new_pdate = str(r.get("pickup_date") or "").strip()[:10]
        if not tid or not new_st:
            continue

        prev = existing_map.get(tid)
        if not prev:
            history_inserts.append(
                {
                    "tracking_id": tid,
                    "order_id": r.get("order_id") or None,
                    "store_code": r.get("store_code") or None,
                    "hktv_status": new_st,
                    "recorded_at_hk": synced_at_hk,
                    "source": source,
                    "remark": f"首次同步寫入狀態：{new_st}（理貨日：{new_pdate or '-'}）",
                }
            )
            continue

        old_st = prev["hktv_status"]
        old_pdate = prev["pickup_date"]
        status_changed = old_st != new_st
        date_changed = bool(old_pdate and new_pdate and old_pdate != new_pdate)

        if status_changed or date_changed:
            notes = []
            if status_changed:
                notes.append(f"狀態變更：{old_st} → {new_st}")
            if date_changed:
                notes.append(f"理貨日期改期：{old_pdate} → {new_pdate}")
            history_inserts.append(
                {
                    "tracking_id": tid,
                    "order_id": r.get("order_id") or None,
                    "store_code": r.get("store_code") or None,
                    "hktv_status": new_st,
                    "recorded_at_hk": synced_at_hk,
                    "source": source,
                    "remark": " ｜ ".join(notes),
                }
            )

    if not history_inserts:
        return

    try:
        for i in range(0, len(history_inserts), 500):
            client.table("waybill_status_history").insert(history_inserts[i : i + 500]).execute()
    except Exception:
        pass


def _safe_upsert_waybills(client: Client, rows: list):
    """寫入 last_checking_waybills（自動排除英文字母開頭運單）"""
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
# 📅 低峰省流量「未掃描運單 Pick up date 改期核對」引擎
# ==========================================
def _sync_unscanned_pickup_dates_internal(
    client: Client,
    target_store_codes: list | None = None,
    source_tag: str = "PICKUP_DATE_SYNC",
) -> tuple[int, int, float]:
    """
    針對理貨日期落在 [Today - lookback_days, Today + forward_days] 且「尚未刷碼」的運單，
    直接依訂單號碼批次向 HKTVmall 核對最新 pickUpDate 與 consignmentStatus（忽略英文字母開頭單號）。
    """
    t0 = time.time()
    hk_now = get_hk_now()
    today_hk = hk_now.date()
    start_date_str = (today_hk - timedelta(days=PICKUP_DATE_LOOKBACK_DAYS)).strftime("%Y-%m-%d")
    end_date_str = (today_hk + timedelta(days=PICKUP_DATE_FORWARD_DAYS)).strftime("%Y-%m-%d")

    try:
        wb_q = (
            client.table("last_checking_waybills")
            .select("*")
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

    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as executor:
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
        _record_batch_status_transitions(client, updated_rows, synced_at_hk, source=source_tag)
        _safe_upsert_waybills(client, updated_rows)

    return checked_count, len(updated_rows), time.time() - t0


def sync_unscanned_pickup_dates(
    target_store_codes: list | None = None,
    source_tag: str = "PICKUP_DATE_SYNC",
) -> tuple[int, int, float]:
    """執行緒安全版：核對 Today ~ Today+2（及過去 7 天）未掃描運單之最新 Pick up date 與狀態"""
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
def track_scanned_waybills_in_hub(
    lookback_days: int = IN_HUB_LOOKBACK_DAYS,
    source_tag: str = "SCANNED_IN_HUB_TRACKER",
) -> tuple[int, int, float]:
    """
    輕量高速狀態巡邏（專抓已刷碼上板運單的 IN_HUB 時間，忽略英文字母開頭單號）
    """
    with _SYNC_LOCK:
        t0 = time.time()
        client = get_db()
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
                    .select("*")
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

        with concurrent.futures.ThreadPoolExecutor(max_workers=5) as executor:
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
            _record_batch_status_transitions(client, updated_rows, synced_at_hk, source=source_tag)
            _safe_upsert_waybills(client, updated_rows)

        return checked_pending_count, len(updated_rows), time.time() - t0


def sync_orders_to_last_checking_db(
    target_store_codes: list,
    start_time: str,
    end_time: str,
) -> tuple[int, int, dict, float]:
    """
    併發抓取選定店鋪之全部狀態訂單（自動忽略英文字母開頭運單），按 tracking_id 去重後寫入 last_checking_waybills，
    並順便核對 Today ~ Today+2 未掃描運單是否有改期 (Pick up date 變更)。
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

        with concurrent.futures.ThreadPoolExecutor(max_workers=5) as executor:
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

        _preserve_first_synced_timestamps(client, final_rows)
        _record_batch_status_transitions(client, final_rows, synced_at_hk, source="AUTO_SYNC")
        _safe_upsert_waybills(client, final_rows)

        # 順便核對選定店鋪內 Today ~ Today+2 未掃描運單是否被改期
        try:
            _, pdate_updated_cnt, _ = _sync_unscanned_pickup_dates_internal(
                client=client,
                target_store_codes=target_store_codes,
                source_tag="ORDER_SYNC_DATE_CHECK",
            )
        except Exception:
            pdate_updated_cnt = 0

        return len(final_rows) + pdate_updated_cnt, cancelled_count, store_errors, time.time() - t0


# ==========================================
# 🚀 HKTVmall MMS 運單狀態即時回寫引擎 (CONFIRMED / ACKNOWLEDGED -> PICKED)
# ==========================================
def _inspect_update_response(res_json, raw_body: str) -> tuple[bool, str]:
    """嚴格檢查 HKTVmall updateOrderStatus 回傳結構，避免 HTTP 200 內含業務失敗卻被誤判成功"""
    if isinstance(res_json, dict):
        code_val = str(res_json.get("code") or "").upper().strip()
        if code_val and code_val not in ("0", "200", "SUCCESS", "OK"):
            return False, f"API Code {code_val}: {raw_body}"

        top_status = str(res_json.get("status") or res_json.get("result") or "").upper().strip()
        if top_status in ("FAIL", "FAILED", "ERROR"):
            return False, f"API Status {top_status}: {raw_body}"

        data_obj = res_json.get("data")
        if isinstance(data_obj, dict):
            for err_key in ("failList", "failedList", "errorList", "errors"):
                err_items = data_obj.get(err_key)
                if err_items:
                    return False, f"{err_key}: {str(err_items)[:240]}"
            if "successList" in data_obj and isinstance(data_obj["successList"], list) and len(data_obj["successList"]) == 0:
                return False, f"successList 為空: {raw_body}"
        elif isinstance(data_obj, list):
            for item in data_obj:
                if isinstance(item, dict):
                    item_st = str(item.get("status") or item.get("result") or "").upper().strip()
                    if item_st in ("FAIL", "FAILED", "ERROR"):
                        return False, f"單筆更新失敗: {str(item)[:240]}"
                    if item.get("error") or item.get("failReason") or item.get("errorMessage"):
                        return False, f"單筆錯誤原因: {str(item)[:240]}"

    elif isinstance(res_json, list):
        for item in res_json:
            if isinstance(item, dict):
                item_st = str(item.get("status") or item.get("result") or "").upper().strip()
                if item_st in ("FAIL", "FAILED", "ERROR"):
                    return False, f"單筆更新失敗: {str(item)[:240]}"
                if item.get("error") or item.get("failReason") or item.get("errorMessage"):
                    return False, f"單筆錯誤原因: {str(item)[:240]}"

    return True, f"HTTP 200 OK ({raw_body[:140]})"


def call_hktv_update_order_status(
    store_code: str,
    order_number: str,
    tracking_id: str,
    target_status: str = MMS_TARGET_STATUS,
) -> tuple[bool, str]:
    """
    呼叫 POST /oapi/api/order/updateOrderStatus 更新單筆運單狀態。
    回傳: (是否成功, API 回應摘要)
    """
    if not store_code or not order_number or not tracking_id or is_ignored_tracking_id(tracking_id):
        return False, f"缺少必要參數或為非本倉運單 (store={store_code}, order={order_number}, tid={tracking_id})"

    u_id, p_key = _get_store_credentials(store_code)
    if not u_id or not p_key:
        return False, f"店鋪 {store_code} 缺少 API Key 或私鑰"

    try:
        headers = _build_hktv_headers(u_id, p_key, store_code)
    except Exception as e:
        return False, str(e)

    payload = [
        {
            "orderNumber": order_number,
            "trackingId": tracking_id,
            "status": target_status,
        }
    ]

    for attempt in range(2):
        try:
            resp = requests.post(
                HKTV_UPDATE_STATUS_ENDPOINT,
                headers=headers,
                json=payload,
                timeout=20,
            )
            if resp.status_code == 429 and attempt == 0:
                time.sleep(2.0)
                continue

            body_text = resp.text[:300]
            if resp.status_code != 200:
                return False, f"HTTP {resp.status_code}: {body_text}"

            try:
                res_json = resp.json()
                return _inspect_update_response(res_json, body_text)
            except Exception:
                return True, f"HTTP 200 OK ({body_text[:140]})"

        except Exception as e:
            if attempt == 0:
                time.sleep(1.0)
                continue
            return False, f"網路連線異常: {str(e)}"

    return False, "未知錯誤"


def _process_mms_update_task(task: dict) -> tuple[bool, str]:
    log_id = task.get("log_id")
    tracking_id = task["tracking_id"]
    order_number = task["order_number"]
    store_code = task["store_code"]
    current_status = str(task.get("current_status") or "").strip().upper()
    target_status = task.get("target_status", MMS_TARGET_STATUS)

    client = get_db()
    intermediate_status = ""

    ok, msg = call_hktv_update_order_status(
        store_code=store_code,
        order_number=order_number,
        tracking_id=tracking_id,
        target_status=target_status,
    )

    if not ok and current_status == "CONFIRMED" and target_status == "PICKED":
        ack_ok, ack_msg = call_hktv_update_order_status(
            store_code=store_code,
            order_number=order_number,
            tracking_id=tracking_id,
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
            ok, pick_msg = call_hktv_update_order_status(
                store_code=store_code,
                order_number=order_number,
                tracking_id=tracking_id,
                target_status="PICKED",
            )
            msg = (
                f"兩段式補轉完成 (CONFIRMED → ACKNOWLEDGED → PICKED): {pick_msg}"
                if ok
                else f"已轉 ACKNOWLEDGED 但轉 PICKED 失敗: {pick_msg}"
            )
        else:
            msg = f"直推 PICKED 失敗 ({msg})；補轉 ACKNOWLEDGED 亦失敗 ({ack_msg})"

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

    return ok, msg


def _mms_queue_worker():
    while True:
        task = _MMS_UPDATE_QUEUE.get()
        try:
            _process_mms_update_task(task)
        except Exception as e:
            print(f"⚠️ MMS 背景佇列執行異常: {e}")
        finally:
            _MMS_UPDATE_QUEUE.task_done()


def ensure_mms_worker_started():
    global _MMS_WORKER_STARTED
    if not _MMS_WORKER_STARTED:
        with _MMS_WORKER_LOCK:
            if not _MMS_WORKER_STARTED:
                t = threading.Thread(target=_mms_queue_worker, name="LC_MMS_Status_Updater", daemon=True)
                t.start()
                _MMS_WORKER_STARTED = True


def enqueue_mms_status_update(
    log_id,
    store_code: str,
    order_number: str,
    tracking_id: str,
    current_status: str = "",
    target_status: str = MMS_TARGET_STATUS,
):
    """將狀態更新任務放入背景佇列，確保現場掃描槍零延遲"""
    if not MMS_AUTO_UPDATE_ENABLED or is_ignored_tracking_id(tracking_id):
        return
    ensure_mms_worker_started()
    _MMS_UPDATE_QUEUE.put(
        {
            "log_id": log_id,
            "store_code": store_code,
            "order_number": order_number,
            "tracking_id": tracking_id,
            "current_status": current_status,
            "target_status": target_status,
        }
    )


def retry_failed_mms_updates(date_prefix: str) -> tuple[int, int]:
    """於 Tab 2 手動重試指定日期內所有 mms_sync_status == 'FAILED' 的紀錄"""
    client = get_db()
    resp = (
        client.table("last_checking_logs")
        .select("id, tracking_id, order_id, store_code, hktv_status, mms_target_status")
        .like("scanned_at_hk", f"{date_prefix}%")
        .eq("mms_sync_status", "FAILED")
        .execute()
    )
    rows = resp.data or []
    ok_cnt = 0
    fail_cnt = 0
    for r in rows:
        tid = str(r.get("tracking_id") or "").strip()
        if is_ignored_tracking_id(tid):
            continue
        ord_no = str(r.get("order_id") or "").strip()
        sc = str(r.get("store_code") or "").strip()
        cur_st = str(r.get("hktv_status") or "").strip().upper()

        wb = (
            client.table("last_checking_waybills")
            .select("order_id, store_code, hktv_status")
            .eq("tracking_id", tid)
            .limit(1)
            .execute()
        )
        if wb.data:
            ord_no = ord_no or str(wb.data[0].get("order_id") or "").strip()
            sc = sc or str(wb.data[0].get("store_code") or "").strip()
            latest_wb_st = str(wb.data[0].get("hktv_status") or "").strip().upper()
            if latest_wb_st:
                cur_st = latest_wb_st

        ok, _ = _process_mms_update_task(
            {
                "log_id": r["id"],
                "tracking_id": tid,
                "order_number": ord_no,
                "store_code": sc,
                "current_status": cur_st,
                "target_status": r.get("mms_target_status") or MMS_TARGET_STATUS,
            }
        )
        if ok:
            ok_cnt += 1
        else:
            fail_cnt += 1
    return ok_cnt, fail_cnt


# ==========================================
# 📝 Excel 同步日誌寫入（共用函式）
# ==========================================
def write_sync_log(
    status: str,
    total_waybills: int,
    cancelled_count: int,
    duration: float,
    error_details: str = "",
    trigger_source: str = "AUTO",
):
    hk_now = get_hk_now()
    date_str = hk_now.strftime("%Y-%m-%d")
    ts_str = hk_now.strftime("%Y-%m-%d %H:%M:%S")

    target_dir = NAS_LOG_DIR if os.path.exists(r"Z:\Alfred Chu") else LOCAL_LOG_DIR
    try:
        os.makedirs(target_dir, exist_ok=True)
    except Exception:
        target_dir = LOCAL_LOG_DIR
        os.makedirs(target_dir, exist_ok=True)

    log_file = os.path.join(target_dir, f"LC_Sync_Log_{date_str}.xlsx")
    row_df = pd.DataFrame(
        [
            {
                "同步時間 (HKT)": ts_str,
                "觸發來源": trigger_source,
                "執行狀態": status,
                "寫入/更新運單數": total_waybills,
                "含已取消單數": cancelled_count,
                "耗時 (秒)": round(duration, 2),
                "異常店鋪明細": error_details,
            }
        ]
    )

    try:
        if os.path.exists(log_file):
            existing_df = pd.read_excel(log_file)
            combined_df = pd.concat([existing_df, row_df], ignore_index=True)
            combined_df.to_excel(log_file, index=False)
        else:
            row_df.to_excel(log_file, index=False)
    except Exception as e:
        print(f"⚠️ 寫入 Excel 日誌失敗：{e}")


# ==========================================
# ⏱️ App 內建自動抓單 ＋ Pick up date 改期核對 ＋ 截單前 5 分鐘高頻 IN_HUB 巡邏引擎
# ==========================================
def _is_within_full_sync_window(now_hk: datetime) -> bool:
    """全量新訂單同步時段：07:00 至 22:59"""
    if now_hk.hour < INTERNAL_SYNC_START_HOUR or now_hk.hour >= INTERNAL_SYNC_STOP_HOUR:
        return False
    if now_hk.hour == INTERNAL_SYNC_START_HOUR and now_hk.minute < INTERNAL_SYNC_START_MINUTE:
        return False
    return True


def _is_within_fast_in_hub_window(now_hk: datetime) -> bool:
    """檢查目前是否位於三個截單高頻巡邏時段：14:00-15:00 / 19:15-20:00 / 00:15-01:00"""
    cur_t = now_hk.time()
    for start_t, end_t in IN_HUB_FAST_TRACK_WINDOWS_HK:
        if start_t <= cur_t <= end_t:
            return True
    return False


def _compute_next_sync_label(now_hk: datetime) -> str:
    """計算下一次自動同步、日期核對或高頻 IN_HUB 巡邏的時間標籤 (HH:MM)"""
    candidates = []

    base_5min = now_hk.replace(
        minute=(now_hk.minute // IN_HUB_FAST_INTERVAL_MINUTES) * IN_HUB_FAST_INTERVAL_MINUTES,
        second=0,
        microsecond=0,
    )
    for step in range(1, 432):
        dt_cand = base_5min + timedelta(minutes=step * IN_HUB_FAST_INTERVAL_MINUTES)
        mm_str = dt_cand.strftime("%M")
        hhmm_str = dt_cand.strftime("%H:%M")

        is_full_slot = _is_within_full_sync_window(dt_cand) and (
            mm_str in INTERNAL_SYNC_MINUTES or hhmm_str in INTERNAL_SYNC_EXTRA_TIMES_HK
        )
        is_pdate_slot = hhmm_str in PICKUP_DATE_SYNC_TIMES_HK
        is_fast_slot = _is_within_fast_in_hub_window(dt_cand)

        if is_full_slot or is_pdate_slot or is_fast_slot:
            candidates.append(dt_cand)
            break

    return min(candidates).strftime("%H:%M") if candidates else "07:00"


def _execute_scheduled_sync(trigger_source: str = "HALF_HOURLY_AUTO_SYNC"):
    """全量抓取今日與明日訂單，並順便更新已刷碼運單之 IN_HUB 狀態及核對未掃描運單 Pick up date"""
    with _SCHEDULER_STATE_LOCK:
        _SCHEDULER_STATUS["last_status"] = "RUNNING"

    hk_now = get_hk_now()
    try:
        target_stores = get_all_store_codes()
        if not target_stores:
            write_sync_log("SKIP", 0, 0, 0.0, "查無任何店鋪代號", trigger_source=trigger_source)
            with _SCHEDULER_STATE_LOCK:
                _SCHEDULER_STATUS.update(
                    {
                        "last_run_hk": hk_now.strftime("%Y-%m-%d %H:%M:%S"),
                        "last_status": "SKIP",
                        "last_total": 0,
                        "last_cancel": 0,
                        "last_duration": 0.0,
                        "last_error": "查無任何店鋪代號",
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
        )

        try:
            _, updated_in_hub_cnt, extra_dur = track_scanned_waybills_in_hub(
                lookback_days=IN_HUB_LOOKBACK_DAYS,
                source_tag=trigger_source,
            )
            total_cnt += updated_in_hub_cnt
            duration += extra_dur
        except Exception:
            pass

        err_summary = "; ".join([f"{sc}: {msg}" for sc, msg in store_errors.items()]) if store_errors else ""
        status_label = "PARTIAL_WARN" if store_errors else "SUCCESS"
        write_sync_log(status_label, total_cnt, cancel_cnt, duration, err_summary, trigger_source=trigger_source)

        finish_hk = get_hk_now()
        with _SCHEDULER_STATE_LOCK:
            _SCHEDULER_STATUS.update(
                {
                    "last_run_hk": finish_hk.strftime("%Y-%m-%d %H:%M:%S"),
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
                    "last_status": "ERROR",
                    "last_error": str(e),
                    "next_run_hk": _compute_next_sync_label(finish_hk),
                }
            )


def _execute_pickup_date_sync_job(trigger_source: str = "SCHEDULED_PICKUP_DATE_SYNC"):
    """執行低峰輕量核對：檢查 Today ~ Today+2（及過去 7 天）未掃描運單是否已修改 Pick up date 或取消"""
    with _SCHEDULER_STATE_LOCK:
        _SCHEDULER_STATUS["last_status"] = "RUNNING"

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
            error_details=f"未掃描運單日期核對 {checked_cnt} 筆，偵測異動 {updated_cnt} 筆",
            trigger_source=trigger_source,
        )
        finish_hk = get_hk_now()
        with _SCHEDULER_STATE_LOCK:
            _SCHEDULER_STATUS.update(
                {
                    "last_run_hk": finish_hk.strftime("%Y-%m-%d %H:%M:%S"),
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
                    "last_status": "ERROR",
                    "last_error": str(e),
                    "next_run_hk": _compute_next_sync_label(finish_hk),
                }
            )


def _execute_fast_in_hub_patrol(trigger_source: str = "FAST_5MIN_IN_HUB_PATROL"):
    """執行輕量高頻巡邏：僅檢查已刷碼上板但尚未 IN_HUB 的運單"""
    with _SCHEDULER_STATE_LOCK:
        _SCHEDULER_STATUS["last_status"] = "RUNNING"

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
            error_details=f"已刷碼未入倉檢查 {checked_cnt} 筆，狀態變更 {updated_cnt} 筆",
            trigger_source=trigger_source,
        )
        finish_hk = get_hk_now()
        with _SCHEDULER_STATE_LOCK:
            _SCHEDULER_STATUS.update(
                {
                    "last_run_hk": finish_hk.strftime("%Y-%m-%d %H:%M:%S"),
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
                    "last_status": "ERROR",
                    "last_error": str(e),
                    "next_run_hk": _compute_next_sync_label(finish_hk),
                }
            )


def _scheduler_worker_loop():
    now_hk = get_hk_now()
    executed_today = {
        "date": now_hk.strftime("%Y-%m-%d"),
        "slots": {now_hk.strftime("%H:%M")},
    }

    if _is_within_full_sync_window(now_hk):
        _execute_scheduled_sync(trigger_source="APP_BOOT_SYNC")
    elif _is_within_fast_in_hub_window(now_hk):
        _execute_fast_in_hub_patrol(trigger_source="APP_BOOT_IN_HUB_PATROL")
    else:
        with _SCHEDULER_STATE_LOCK:
            _SCHEDULER_STATUS["next_run_hk"] = _compute_next_sync_label(now_hk)

    while True:
        time.sleep(15)
        now_hk = get_hk_now()
        today_str = now_hk.strftime("%Y-%m-%d")
        current_hhmm = now_hk.strftime("%H:%M")
        current_mm = now_hk.strftime("%M")
        minute_int = now_hk.minute

        if executed_today["date"] != today_str:
            executed_today = {"date": today_str, "slots": set()}

        if current_hhmm in executed_today["slots"]:
            continue

        in_full_win = _is_within_full_sync_window(now_hk)
        in_fast_win = _is_within_fast_in_hub_window(now_hk)

        is_full_periodic = in_full_win and (current_mm in INTERNAL_SYNC_MINUTES)
        is_full_extra = in_full_win and (current_hhmm in INTERNAL_SYNC_EXTRA_TIMES_HK)
        is_pdate_sync = current_hhmm in PICKUP_DATE_SYNC_TIMES_HK
        is_fast_5min = in_fast_win and (minute_int % IN_HUB_FAST_INTERVAL_MINUTES == 0)

        if is_full_periodic or is_full_extra:
            executed_today["slots"].add(current_hhmm)
            if current_hhmm == "07:00":
                src = "MORNING_0700_FULL_AND_DATE_SYNC"
            elif current_hhmm == "13:05":
                src = "CUTOFF_1305_SYNC"
            else:
                src = "HALF_HOURLY_AUTO_SYNC"
            _execute_scheduled_sync(trigger_source=src)
        elif is_pdate_sync:
            executed_today["slots"].add(current_hhmm)
            _execute_pickup_date_sync_job(trigger_source=f"PICKUP_DATE_SYNC_{current_hhmm.replace(':', '')}")
        elif is_fast_5min:
            executed_today["slots"].add(current_hhmm)
            _execute_fast_in_hub_patrol(trigger_source="FAST_5MIN_IN_HUB_PATROL")
        else:
            with _SCHEDULER_STATE_LOCK:
                if _SCHEDULER_STATUS["last_status"] != "RUNNING":
                    _SCHEDULER_STATUS["next_run_hk"] = _compute_next_sync_label(now_hk)


def start_internal_hourly_scheduler() -> bool:
    """啟動單例背景排程執行緒（07:00-22:30 每 30 分鐘全量抓單 ＋ 07:00/15:15/21:15 日期核對 ＋ 截單前 5 分鐘高頻 IN_HUB 巡邏）"""
    global _SCHEDULER_STARTED
    with _SCHEDULER_INIT_LOCK:
        if _SCHEDULER_STARTED:
            return False
        t = threading.Thread(target=_scheduler_worker_loop, name="LC_HalfHourly_Sync_Worker", daemon=True)
        t.start()
        _SCHEDULER_STARTED = True
        with _SCHEDULER_STATE_LOCK:
            _SCHEDULER_STATUS["running"] = True
            _SCHEDULER_STATUS["next_run_hk"] = _compute_next_sync_label(get_hk_now())
        return True


def get_scheduler_status() -> dict:
    with _SCHEDULER_STATE_LOCK:
        return dict(_SCHEDULER_STATUS)
