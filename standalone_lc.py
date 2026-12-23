# standalone_lc.py
import os
import streamlit as st

from last_checking import show_last_checking
from lc_config import (
    DEFAULT_ADMIN_PASSWORD,
    ROLE_ADMIN,
    ROLE_OPERATOR,
    STATION_OPTIONS,
)
from lc_service import get_scheduler_status, start_internal_hourly_scheduler

st.set_page_config(
    page_title="🛡️ 最後防線 (Last Checking)",
    page_icon="🛡️",
    layout="wide",
)

# 判斷是否運行於 Streamlit Community Cloud 雲端環境
IS_CLOUD_ENV = os.path.exists("/mount/src") or os.environ.get("STREAMLIT_SHARING_MODE") == "true"

# 初始化登入狀態（預設未登入，絕不自動觸發背景抓單排程）
st.session_state.setdefault("lc_logged_in", False)
st.session_state.setdefault("role", ROLE_OPERATOR)
st.session_state.setdefault("username", "ALFRED")
st.session_state.setdefault("lc_focus_mode", False)

# 低對比深海護眼主題 + 放大輸入框/下拉選單/分頁字體（修正垂直與水平裁切）
st.markdown(
    """
    <style>
    .stApp { background-color: #1E1E1E !important; color: #D0D0D0 !important; }

    /* 輸入框容器與文字：增加高度與行高，防止中文字上下被裁切 */
    .stTextInput div[data-baseweb="input"],
    .stDateInput div[data-baseweb="input"] {
        min-height: 54px !important;
        height: auto !important;
        background-color: #2D2D2D !important;
        border: 2px solid #555555 !important;
        border-radius: 8px !important;
    }
    .stTextInput > div > div > input,
    .stDateInput input {
        background-color: #2D2D2D !important;
        color: #FFFFFF !important;
        font-size: 21px !important;
        line-height: 1.5 !important;
        padding: 10px 14px !important;
        min-height: 52px !important;
        height: auto !important;
    }

    /* 下拉選單容器與文字：完整顯示選項文字不截斷、不裁切上下邊緣 */
    .stSelectbox div[data-baseweb="select"] > div {
        background-color: #2D2D2D !important;
        color: #FFFFFF !important;
        border: 2px solid #555555 !important;
        border-radius: 8px !important;
        min-height: 54px !important;
        height: auto !important;
        padding-top: 8px !important;
        padding-bottom: 8px !important;
        display: flex !important;
        align-items: center !important;
    }
    .stSelectbox div[data-baseweb="select"] span,
    .stSelectbox div[data-baseweb="select"] div {
        font-size: 19px !important;
        line-height: 1.45 !important;
        white-space: normal !important;
        overflow: visible !important;
        text-overflow: unset !important;
    }
    ul[data-baseweb="menu"] li {
        font-size: 18px !important;
        line-height: 1.45 !important;
        padding-top: 10px !important;
        padding-bottom: 10px !important;
    }

    /* 分頁標籤 (Tabs) 字體放大 30% (14px -> 19px) */
    button[data-baseweb="tab"],
    button[data-baseweb="tab"] p,
    button[data-baseweb="tab"] span,
    button[data-baseweb="tab"] div {
        font-size: 19px !important;
        font-weight: 700 !important;
        line-height: 1.4 !important;
    }
    button[data-baseweb="tab"] {
        padding-top: 10px !important;
        padding-bottom: 10px !important;
    }

    [data-testid="stSidebar"] { background-color: #252526 !important; }
    p, h1, h2, h3, h4, label { color: #D0D0D0 !important; }
    </style>
    """,
    unsafe_allow_html=True,
)


def _get_expected_admin_password() -> str:
    """優先讀取 secrets.toml 中的 [auth] admin_password，否則使用 lc_config 預設密碼"""
    try:
        if "auth" in st.secrets and "admin_password" in st.secrets["auth"]:
            return str(st.secrets["auth"]["admin_password"]).strip()
        if "ADMIN_PASSWORD" in st.secrets:
            return str(st.secrets["ADMIN_PASSWORD"]).strip()
    except Exception:
        pass
    return DEFAULT_ADMIN_PASSWORD


def _render_login_page():
    """獨立登入畫面：Operator 專注掃描檢核；Admin 開放報表與運單追蹤"""
    st.markdown(
        """
        <style>
        [data-testid="stSidebar"] { display: none !important; }
        .lc-login-box {
            background-color: #252526;
            border: 2px solid #455A64;
            border-radius: 16px;
            padding: 28px 32px;
            margin-top: 24px;
        }
        </style>
        """,
        unsafe_allow_html=True,
    )

    _, center_col, _ = st.columns([1.2, 2.0, 1.2])
    with center_col:
        st.markdown("<div class='lc-login-box'>", unsafe_allow_html=True)
        st.title("🛡️ 最後防線 (Last Checking)")
        env_label = "☁️ 雲端線上版 (HKT UTC+8)" if IS_CLOUD_ENV else "🖥️ 本機高速作業版 (HKT UTC+8)"
        st.caption(f"請先選擇登入身份與工作台代號（{env_label}）")
        st.divider()

        login_role = st.radio(
            "🔑 選擇登入角色 (Login Role)",
            [
                "👷 Operator（倉庫操作員 — 專注掃描檢核，保留手動補抓）",
                "👑 Admin（管理員 — 開放 POD 交收報表、運單追蹤與系統管理）",
            ],
            index=0,
            key="lc_login_role_radio",
        )
        is_admin_choice = login_role.startswith("👑")

        if not is_admin_choice:
            selected_station = st.selectbox(
                "👷 選擇工作台 / 操作員",
                options=STATION_OPTIONS,
                index=0,
                key="lc_login_station_op",
            )
            if selected_station == "自訂輸入...":
                custom_op = st.text_input("輸入操作員代號", value="STATION_X", key="lc_login_custom_op").strip().upper()
                final_user = custom_op if custom_op else "STATION_X"
            else:
                final_user = selected_station

            st.info("ℹ️ **Operator 模式**：現場可隨時透過「📡 手動同步最新訂單」即時補抓。")
            if st.button("🚀 進入掃描作業 (Operator 登入)", type="primary", use_container_width=True, key="lc_btn_login_op"):
                st.session_state["lc_logged_in"] = True
                st.session_state["role"] = ROLE_OPERATOR
                st.session_state["username"] = final_user
                st.session_state["lc_focus_mode"] = False
                st.rerun()
        else:
            admin_options = [
                "ALFRED",
                "EVA",
                "JENNIFER",
                "FAI",
                "BUNIP",
                "FOON",
                "OPERATOR",
                "自訂輸入...",
            ]
            selected_admin = st.selectbox(
                "👑 選擇管理員代號",
                options=admin_options,
                index=0,
                key="lc_login_station_admin",
            )
            if selected_admin == "自訂輸入...":
                custom_adm = st.text_input("輸入管理員代號", value="ADMIN", key="lc_login_custom_adm").strip().upper()
                final_admin = custom_adm if custom_adm else "ADMIN"
            else:
                final_admin = selected_admin

            admin_pwd = st.text_input(
                "🔒 輸入管理員密碼 (Admin Password)",
                type="password",
                placeholder="請輸入管理員密碼...",
                key="lc_login_admin_pwd",
            )

            if IS_CLOUD_ENV:
                st.info("☁️ **雲端線上版**：背景定時抓單統一由辦公室主機 (`lc_scheduler.py`) 執行，本網頁不重複啟動背景排程。")
            else:
                st.warning("⚠️ **本機 Admin 模式**：登入後將啟動每 30 分鐘自動抓單排程，請確保全場僅有一台主機啟動排程。")

            if st.button("🔐 管理員登入 (Admin)", type="primary", use_container_width=True, key="lc_btn_login_admin"):
                if admin_pwd == _get_expected_admin_password():
                    st.session_state["lc_logged_in"] = True
                    st.session_state["role"] = ROLE_ADMIN
                    st.session_state["username"] = final_admin
                    st.session_state["lc_focus_mode"] = False
                    st.rerun()
                else:
                    st.error("❌ 管理員密碼錯誤，請重新輸入！")

        st.markdown("</div>", unsafe_allow_html=True)


def _extract_401_failed_stores(last_error: str) -> list[str]:
    """從排程錯誤字串中僅篩選出 HTTP 401 (API 連線/驗證失敗) 的店鋪代號"""
    if not last_error:
        return []
    failed_stores = []
    for item in str(last_error).split(";"):
        part = item.strip()
        if "HTTP 401" in part and ":" in part:
            store_code = part.split(":", 1)[0].strip()
            if store_code and store_code not in failed_stores:
                failed_stores.append(store_code)
    return failed_stores


# ==========================================
# 🚦 主流程路由：未登入顯示登入頁，已登入依角色載入權限
# ==========================================
if not st.session_state["lc_logged_in"]:
    _render_login_page()
    st.stop()

is_admin_logged_in = str(st.session_state.get("role", ROLE_OPERATOR)).strip().lower() == ROLE_ADMIN.lower()

# 僅限本機 Admin 啟動內建背景排程；雲端線上版統一交由辦公室主機 lc_scheduler.py 執行
if is_admin_logged_in and not IS_CLOUD_ENV:
    start_internal_hourly_scheduler()

api_err_placeholder = None

with st.sidebar:
    st.title("🛡️ 最後防線")
    st.caption("☁️ 雲端線上作業版 (HKT)" if IS_CLOUD_ENV else "🖥️ 獨立本機高速作業版 (HKT)")
    st.divider()

    if is_admin_logged_in:
        st.success(f"👑 身份：**Admin**\n\n操作員：**{st.session_state['username']}**")
    else:
        st.info(f"👷 身份：**Operator**\n\n工作台：**{st.session_state['username']}**")

    if st.button("🚪 登出 / 切換帳號", use_container_width=True, key="lc_logout_btn"):
        st.session_state["lc_logged_in"] = False
        st.session_state["role"] = ROLE_OPERATOR
        st.session_state["lc_focus_mode"] = False
        st.session_state["lc_last_result"] = None
        st.rerun()

    st.divider()

    if IS_CLOUD_ENV:
        st.markdown("##### ☁️ 雲端同步架構")
        st.info("背景自動抓單與高頻巡邏由**辦公室主機 (`lc_scheduler.py`)** 定時執行；各工作台如需即時補抓可使用上方手動同步面板。")
    elif is_admin_logged_in:
        sched = get_scheduler_status()
        st.markdown("##### ⏱️ 內建自動抓單排程")
        if sched["last_status"] == "RUNNING":
            st.info("🔄 背景正在同步最新訂單中...")
        elif sched["last_status"] == "SUCCESS":
            st.success(
                f"✅ 上次同步：{sched['last_run_hk'][-8:]}\n\n"
                f"寫入 **{sched['last_total']}** 筆（取消 **{sched['last_cancel']}** 筆）｜下次：**{sched['next_run_hk']}**"
            )
        elif sched["last_status"] == "PARTIAL_WARN":
            st.warning(
                f"⚠️ 上次同步：{sched['last_run_hk'][-8:]}（部分店鋪異常）\n\n"
                f"寫入 **{sched['last_total']}** 筆｜下次：**{sched['next_run_hk']}**"
            )
        elif sched["last_status"] == "ERROR":
            st.error(f"❌ 同步失敗：{sched['last_error']}")
        else:
            st.caption(f"排程已待命｜下次同步：**{sched['next_run_hk']}**")

        # 預留動態位置，等右側手動同步完成後即時填入最新 HTTP 401 名單
        api_err_placeholder = st.empty()
    else:
        st.markdown("##### 🔒 自動排程狀態")
        st.caption("目前為 **Operator** 模式，已關閉背景自動抓單；如需即時補抓可使用上方手動同步面板。")

    st.divider()
    st.caption("💡 開工前請先點擊「🔊 測試音效」解鎖瀏覽器聲音。")

show_last_checking()

# 在右側畫面與手動同步執行完畢後，立刻讀取最新狀態並更新左側紅框
if not IS_CLOUD_ENV and is_admin_logged_in and api_err_placeholder is not None:
    latest_sched = get_scheduler_status()
    failed_401_stores = _extract_401_failed_stores(latest_sched.get("last_error", ""))
    if failed_401_stores:
        api_err_placeholder.error(
            f"🚨 **API 連線失敗 (HTTP 401)**：\n\n"
            f"{'、'.join(failed_401_stores)}"
        )
    else:
        api_err_placeholder.empty()
# standalone_lc.py
