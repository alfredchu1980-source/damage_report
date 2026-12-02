# lc_config.py
import os
from datetime import time as dt_time, timedelta, timezone

# ==========================================
# 🔐 登入角色與管理員預設密碼設定
# ==========================================
ROLE_OPERATOR = "Operator"
ROLE_ADMIN = "Admin"
DEFAULT_ADMIN_PASSWORD = "8888"  # 可直接在此修改，或於 .streamlit\secrets.toml 設定 [auth] admin_password

# ==========================================
# 🕒 時區與作業截單時間常數
# ==========================================
HK_TZ = timezone(timedelta(hours=8))
SCAN_INPUT_LABEL = "🔍 掃描運單號碼 (Tracking ID)"
HKTV_OAPI_BASE_URL = "https://merchant-oapi.shoalter.com"
LATE_IN_HUB_CUTOFF = dt_time(13, 30, 0)  # 91-96 倉當日件截止時間 13:30

# ==========================================
# 📦 Pre Stock Out (Today+2 預先上板) 設定
# ==========================================
PRE_STOCK_OUT_DAYS = 2           # 允許預先掃描未來第 2 日 (Today+2) 運單
PRE_STOCK_OUT_UPDATE_MMS = True  # True = 預先上板掃描時同步將 MMS 狀態更新為 PICKED

# ==========================================
# 🔄 HKTVmall MMS 狀態自動更新設定 (CONFIRMED / ACKNOWLEDGED -> PICKED)
# ==========================================
HKTV_UPDATE_STATUS_ENDPOINT = f"{HKTV_OAPI_BASE_URL}/oapi/api/order/updateOrderStatus"
MMS_AUTO_UPDATE_ENABLED = True
MMS_SOURCE_STATUSES = ("CONFIRMED", "ACKNOWLEDGED")  # 運單為 CONFIRMED 或 ACKNOWLEDGED 時皆觸發更新
MMS_TARGET_STATUS = "PICKED"                         # 掃描通過後更新為 PICKED
MMS_TRIGGER_CHECK_RESULTS = (
    ("PASS", "LATE_IN_HUB", "PRE_STOCK_OUT")
    if PRE_STOCK_OUT_UPDATE_MMS
    else ("PASS", "LATE_IN_HUB")
)

# ==========================================
# ⏰ 全量抓單排程與日誌路徑設定 (Getting Orders)
# ==========================================
# 僅限 Admin 角色登入後啟動：每日 07:00 至 22:30 每 30 分鐘 (:00, :30) 自動執行，另加 13:05 截單前補抓
# 23:00 (HKT) 起停止全量抓單，翌日 07:00 恢復啟動
INTERNAL_SYNC_START_HOUR = 7     # 07:00 LT 啟動首輪自動抓單（並緊接核對 Pick up date）
INTERNAL_SYNC_START_MINUTE = 0   # 07:00 LT 啟動首輪自動抓單
INTERNAL_SYNC_STOP_HOUR = 23     # 23:00 LT 停止全量抓單
INTERNAL_SYNC_MINUTES = ("00", "30")
INTERNAL_SYNC_EXTRA_TIMES_HK = ["13:05"]

# ==========================================
# 📅 未掃描運單 Pick up date 改期自動核對設定（低峰省流量模式）
# ==========================================
# 每日低峰時段自動執行（07:00 併入首輪抓單後執行，另於 15:15、21:15 獨立執行）
PICKUP_DATE_SYNC_TIMES_HK = ["15:15", "21:15"]
PICKUP_DATE_LOOKBACK_DAYS = 7    # 回溯核對過去 7 天內尚未掃描的舊運單
PICKUP_DATE_FORWARD_DAYS = 2     # 向前涵蓋 Today ~ Today+2 的未掃描運單

# ==========================================
# 🏭 已刷碼運單 IN_HUB 狀態高頻追蹤窗口設定 (每 5 分鐘巡邏一次)
# ==========================================
# 針對「已在最後防線有效刷碼上板、且尚未 IN_HUB」的運單：
# 1) 14:00 - 15:00 (15:00 截單)
# 2) 19:15 - 20:00 (20:00 截單，前 45 分鐘啟動)
# 3) 00:15 - 01:00 (翌日 01:00 截單，前 45 分鐘啟動)
IN_HUB_FAST_TRACK_WINDOWS_HK = [
    (dt_time(14, 0, 0), dt_time(15, 0, 59)),
    (dt_time(19, 15, 0), dt_time(20, 0, 59)),
    (dt_time(0, 15, 0), dt_time(1, 0, 59)),
]
IN_HUB_FAST_INTERVAL_MINUTES = 5   # 高頻窗口內每 5 分鐘巡邏一次
IN_HUB_LOOKBACK_DAYS = 7           # 追蹤近 7 日內已刷碼但尚未 IN_HUB 的運單

# 獨立 CLI 排程器 (lc_scheduler.py) 每日觸發時間點（23:00 前結束）
DEFAULT_SYNC_TIMES_HK = ["07:00", "08:30", "11:30", "13:05", "15:15", "18:00", "21:15"]

NAS_LOG_DIR = r"Z:\Alfred Chu\log record\Last_Checking_Sync"
LOCAL_LOG_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs")

# ==========================================
# 🎨 六大路線護眼柔和底色 + 純黑高對比文字（屯門與屯門 (澳門) 已合併）
# ==========================================
ROUTE_COLOR_MAP = {
    "青衣 9/F": {"bg": "#90CAF9", "text": "#000000", "border": "#0D47A1"},
    "青衣 8/F": {"bg": "#CE93D8", "text": "#000000", "border": "#4A148C"},
    "上水":     {"bg": "#A5D6A7", "text": "#000000", "border": "#1B5E20"},
    "將軍澳":   {"bg": "#FFF59D", "text": "#000000", "border": "#F57F17"},
    "觀塘":     {"bg": "#F48FB1", "text": "#000000", "border": "#880E4F"},
    "屯門":     {"bg": "#E6CCB2", "text": "#000000", "border": "#5D4037"},
}
DEFAULT_ROUTE_STYLE = {"bg": "#CFD8DC", "text": "#000000", "border": "#37474F"}

# ==========================================
# 📊 Tab 2 HKTV_STATUS 優先顯示順序
# ==========================================
PREFERRED_STATUS_ORDER = [
    "CONFIRMED",
    "ACKNOWLEDGED",
    "READY_TO_PICK",
    "PICKED",
    "READY_TO_DELIVER",
    "CS_CANCEL",
    "DISPATCHED",
    "IN_HUB",
    "IN_ROUTE",
    "IN_ROUTE_FIXED",
    "ORDER_COMPLETE",
    "RECEIVED_BY_CUSTOMER",
]

# ==========================================
# 👷 預設工作台 / 操作員名單
# ==========================================
STATION_OPTIONS = [
    "PACKING_1",
    "PACKING_2",
    "PACKING_3",
    "ALFRED",
    "EVA",
    "JENNIFER",
    "RUBY",
    "ELAINE",
    "CHING",
    "ADRIAN",
    "GIAN",
    "自訂輸入...",
]
