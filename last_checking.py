# last_checking.py
import io
import json
import os
import re
import uuid
from datetime import timedelta

import openpyxl
import pandas as pd
import streamlit as st
import streamlit.components.v1 as components
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side

import auto_focus
from lc_config import (
    DEFAULT_ROUTE_STYLE,
    MMS_BATCH_SYNC_INTERVAL_SEC,
    PRE_STOCK_OUT_DAYS,
    ROLE_ADMIN,
    ROLE_OPERATOR,
    ROUTE_COLOR_MAP,
    SCAN_INPUT_LABEL,
)
from lc_dashboard import render_dashboard_tab
from lc_engine import (
    build_all_cancelled_waybills_df,
    build_hktv_status_summary,
    evaluate_waybill,
    format_pallet_no,
    get_logs_by_date,
    get_pallet_progress_summary,
    get_route_style,
    query_pallet_manifest_details,
)
from lc_reports import render_report_center_tab
from lc_service import (
    get_all_store_codes,
    get_hk_now,
    get_last_missing_wh_orders,
    get_operational_groups,
    get_store_codes_by_groups,
    get_store_label_map,
    retry_failed_mms_updates,
    start_internal_hourly_scheduler,
    sync_orders_to_last_checking_db,
    update_scheduler_error_from_manual,
)
from lc_split import render_split_waybill_tab
from lc_tracking import render_tracking_tab

IS_CLOUD_ENV = os.path.exists("/mount/src") or os.environ.get("STREAMLIT_SHARING_MODE") == "true"


def _is_admin_role() -> bool:
    """判斷目前登入角色是否為 Admin"""
    role = str(st.session_state.get("role", ROLE_OPERATOR)).strip().lower()
    return role == ROLE_ADMIN.lower()


# ==========================================
# 🔊 瀏覽器原生音效引擎 (Alarm / Warning / Pass)
# ==========================================
def _trigger_sound_effect(sound_mode: str):
    event_id = str(uuid.uuid4())
    safe_mode = json.dumps(sound_mode)
    html_code = (
        f"<!-- {event_id} -->"
        "<script>"
        "(function() {"
        "  try {"
        "    const AudioCtx = window.parent.AudioContext || window.parent.webkitAudioContext || window.AudioContext || window.webkitAudioContext;"
        "    if (!AudioCtx) return;"
        "    const ctx = new AudioCtx();"
        "    if (ctx.state === 'suspended') { ctx.resume(); }"
        f"   const mode = {safe_mode};"
        "    const now = ctx.currentTime;"
        "    if (mode === 'ALARM') {"
        "      for (let i = 0; i < 6; i++) {"
        "        const osc = ctx.createOscillator();"
        "        const gain = ctx.createGain();"
        "        osc.type = 'sawtooth';"
        "        osc.frequency.setValueAtTime(i % 2 === 0 ? 1050 : 750, now + i * 0.16);"
        "        gain.gain.setValueAtTime(0.95, now + i * 0.16);"
        "        gain.gain.exponentialRampToValueAtTime(0.01, now + (i + 1) * 0.16 - 0.01);"
        "        osc.connect(gain); gain.connect(ctx.destination);"
        "        osc.start(now + i * 0.16); osc.stop(now + (i + 1) * 0.16);"
        "      }"
        "    } else if (mode === 'WARNING') {"
        "      for (let i = 0; i < 3; i++) {"
        "        const osc = ctx.createOscillator();"
        "        const gain = ctx.createGain();"
        "        osc.type = 'square';"
        "        osc.frequency.setValueAtTime(620, now + i * 0.18);"
        "        gain.gain.setValueAtTime(0.65, now + i * 0.18);"
        "        gain.gain.exponentialRampToValueAtTime(0.01, now + i * 0.18 + 0.12);"
        "        osc.connect(gain); gain.connect(ctx.destination);"
        "        osc.start(now + i * 0.18); osc.stop(now + i * 0.18 + 0.13);"
        "      }"
        "    } else if (mode === 'SUCCESS') {"
        "      [880, 1175].forEach(function(f, idx) {"
        "        const osc = ctx.createOscillator();"
        "        const gain = ctx.createGain();"
        "        osc.type = 'sine';"
        "        osc.frequency.setValueAtTime(f, now + idx * 0.09);"
        "        gain.gain.setValueAtTime(0.45, now + idx * 0.09);"
        "        gain.gain.exponentialRampToValueAtTime(0.01, now + idx * 0.09 + 0.14);"
        "        osc.connect(gain); gain.connect(ctx.destination);"
        "        osc.start(now + idx * 0.09); osc.stop(now + idx * 0.09 + 0.15);"
        "      });"
        "    }"
        "  } catch (e) { console.error('Audio playback error:', e); }"
        "})();"
        "</script>"
    )
    components.html(html_code, height=0, width=0)


# ==========================================
# 🖥️ 瀏覽器原生全螢幕切換按鈕元件
# ==========================================
def _render_fullscreen_button():
    html_code = """
    <div style="display:flex; justify-content:center; align-items:center; height:42px; margin:0;">
      <button id="lc-fs-btn" onclick="(function(){
        var doc = window.parent.document;
        var el = doc.documentElement;
        if (!doc.fullscreenElement && !doc.webkitFullscreenElement) {
          if (el.requestFullscreen) { el.requestFullscreen(); }
          else if (el.webkitRequestFullscreen) { el.webkitRequestFullscreen(); }
        } else {
          if (doc.exitFullscreen) { doc.exitFullscreen(); }
          else if (doc.webkitExitFullscreen) { doc.webkitExitFullscreen(); }
        }
      })()" style="
        width: 100%;
        height: 40px;
        background-color: #1565C0;
        color: #FFFFFF;
        border: 2px solid #64B5F6;
        border-radius: 8px;
        font-size: 16px;
        font-weight: 800;
        cursor: pointer;
        letter-spacing: 0.5px;
      ">⛶ 全螢幕顯示</button>
    </div>
    <script>
      (function() {
        var doc = window.parent.document;
        var btn = document.getElementById('lc-fs-btn');
        function syncLabel() {
          if (!btn) return;
          if (doc.fullscreenElement || doc.webkitFullscreenElement) {
            btn.innerText = '🗗 退出全螢幕';
            btn.style.backgroundColor = '#2E7D32';
            btn.style.borderColor = '#A5D6A7';
          } else {
            btn.innerText = '⛶ 全螢幕顯示';
            btn.style.backgroundColor = '#1565C0';
            btn.style.borderColor = '#64B5F6';
          }
        }
        syncLabel();
        doc.addEventListener('fullscreenchange', syncLabel);
        doc.addEventListener('webkitfullscreenchange', syncLabel);
      })();
    </script>
    """
    components.html(html_code, height=46)


# ==========================================
# 📦 專業 A4 每板裝箱清單 (修訂版 9 欄無簽收欄格式)
# ==========================================
def _build_pallet_packing_list_excel(
    date_prefix: str,
    summary_df: pd.DataFrame,
    items_df: pd.DataFrame,
) -> bytes:
    """建立修訂版每板裝箱清單 Excel"""
    wb = openpyxl.Workbook()

    font_title = Font(name="微軟正黑體", size=14, bold=True, color="FFFFFF")
    font_sub = Font(name="微軟正黑體", size=10, bold=True, color="1B263B")
    font_pallet_big = Font(name="Arial", size=16, bold=True, color="FFFFFF")
    font_th = Font(name="微軟正黑體", size=10, bold=True, color="FFFFFF")
    font_td = Font(name="微軟正黑體", size=10, bold=False, color="000000")
    font_td_bold = Font(name="微軟正黑體", size=10, bold=True, color="000000")

    fill_navy = PatternFill(fill_type="solid", start_color="1B365D", end_color="1B365D")
    fill_pallet_badge = PatternFill(fill_type="solid", start_color="5D4037", end_color="5D4037")
    fill_sub_bar = PatternFill(fill_type="solid", start_color="E8EEF5", end_color="E8EEF5")
    fill_zebra = PatternFill(fill_type="solid", start_color="F8FAFC", end_color="F8FAFC")
    fill_warn_row = PatternFill(fill_type="solid", start_color="FFF3E0", end_color="FFF3E0")
    fill_ok_row = PatternFill(fill_type="solid", start_color="E8F5E9", end_color="E8F5E9")

    thin = Side(style="thin", color="90A4AE")
    thick_dark = Side(style="medium", color="1B365D")
    cell_border = Border(top=thin, bottom=thin, left=thin, right=thin)
    header_border = Border(top=thick_dark, bottom=thick_dark, left=thin, right=thin)

    align_left = Alignment(horizontal="left", vertical="center", wrap_text=True)
    align_center = Alignment(horizontal="center", vertical="center", wrap_text=True)

    # Sheet 1: 當日卡板總表
    ws_sum = wb.active
    ws_sum.title = "Pallet_Summary"

    ws_sum.merge_cells("A1:J1")
    ws_sum["A1"] = f"SHOPTOPLUS LTD — HKTVmall Report 1 & Report 3 (18:30前) 屯門卡板總表 ｜ 日期：{date_prefix}"
    ws_sum["A1"].font = font_title
    ws_sum["A1"].fill = fill_navy
    ws_sum["A1"].alignment = align_left
    ws_sum.row_dimensions[1].height = 28

    total_pallets = len(summary_df)
    total_waybills = int(summary_df["總件數 (Total)"].sum()) if not summary_df.empty else 0
    total_in_hub = int(summary_df["已 IN_HUB 件數"].sum()) if not summary_df.empty else 0

    ws_sum.merge_cells("A2:J2")
    ws_sum["A2"] = (
        f"總板數：{total_pallets} 板 ｜ 總運單件數：{total_waybills} 件 ｜ "
        f"已確認 IN_HUB：{total_in_hub} 件 ｜ 尚欠 IN_HUB：{total_waybills - total_in_hub} 件"
    )
    ws_sum["A2"].font = font_sub
    ws_sum["A2"].fill = fill_sub_bar
    ws_sum["A2"].alignment = align_left
    ws_sum.row_dimensions[2].height = 22

    sum_cols = list(summary_df.columns)
    ws_sum.row_dimensions[4].height = 24
    for c_idx, col_name in enumerate(sum_cols, start=1):
        cell = ws_sum.cell(row=4, column=c_idx, value=col_name)
        cell.font = font_th
        cell.fill = fill_navy
        cell.alignment = align_center
        cell.border = header_border

    for r_idx, (_, s_row) in enumerate(summary_df.iterrows(), start=5):
        ws_sum.row_dimensions[r_idx].height = 24
        is_partial = (s_row["已 IN_HUB 件數"] > 0) and (s_row["未 IN_HUB 件數"] > 0)
        for c_idx, col_name in enumerate(sum_cols, start=1):
            val = s_row[col_name]
            cell = ws_sum.cell(row=r_idx, column=c_idx, value=val)
            cell.font = font_td_bold if col_name in ("板號 (Pallet No)", "總件數 (Total)") else font_td
            cell.alignment = align_left if col_name in ("同板入倉舉證狀態", "操作員") else align_center
            cell.border = cell_border
            if is_partial:
                cell.fill = fill_warn_row
            elif s_row["已 IN_HUB 件數"] == s_row["總件數 (Total)"] and s_row["總件數 (Total)"] > 0:
                cell.fill = fill_ok_row
            elif r_idx % 2 == 0:
                cell.fill = fill_zebra

    sum_widths = [14, 18, 16, 15, 16, 15, 21, 21, 22, 52]
    for i, w in enumerate(sum_widths, start=1):
        ws_sum.column_dimensions[openpyxl.utils.get_column_letter(i)].width = w

    ws_sum.page_setup.orientation = ws_sum.ORIENTATION_LANDSCAPE
    ws_sum.page_setup.paperSize = ws_sum.PAPERSIZE_A4
    ws_sum.sheet_properties.pageSetUpPr.fitToPage = True
    ws_sum.page_setup.fitToWidth = 1
    ws_sum.page_setup.fitToHeight = 0

    # Sheet 2+: 每板獨立裝箱清單 (9 欄精簡無簽收欄版)
    detail_headers = [
        "#",
        "運單號碼 (Tracking ID)",
        "訂單編號 (Order ID)",
        "店鋪代號",
        "理貨日期",
        "我方刷碼時間 (HKT)",
        "目前狀態",
        "集運中心 IN_HUB 時間",
        "操作員",
    ]
    detail_widths = [6, 20, 18, 13, 13, 21, 15, 25, 13]

    for (p_fl, p_no), grp in items_df.groupby(["樓層 (Floor)", "板號 (Pallet No)"], sort=True):
        sheet_title = f"{p_fl}_{p_no}"[:31]
        ws = wb.create_sheet(title=sheet_title)

        total_pcs = len(grp)
        in_hub_pcs = int(grp["_is_in_hub"].sum())
        ops = ", ".join(sorted(list(set(grp["操作員"].tolist()))))

        ws.merge_cells("A1:F1")
        ws["A1"] = "SHOPTOPLUS LTD — PALLET PACKING LIST (卡板裝箱及交收清單)"
        ws["A1"].font = font_title
        ws["A1"].fill = fill_navy
        ws["A1"].alignment = align_left

        ws.merge_cells("G1:I1")
        ws["G1"] = f"PALLET: {p_fl} · {p_no}"
        ws["G1"].font = font_pallet_big
        ws["G1"].fill = fill_pallet_badge
        ws["G1"].alignment = align_center
        ws.row_dimensions[1].height = 32

        ws.merge_cells("A2:I2")
        ws["A2"] = (
            f"作業日期：{date_prefix} ｜ 樓層：{p_fl} ｜ 目的地：屯門 (TUEN MUN · Report 1 & R3 18:30前) ｜ "
            f"本板總件數：{total_pcs} 件 ｜ 已確認 IN_HUB：{in_hub_pcs} / {total_pcs} 件 ｜ 操作員：{ops}"
        )
        ws["A2"].font = font_sub
        ws["A2"].fill = fill_sub_bar
        ws["A2"].alignment = align_left
        ws.row_dimensions[2].height = 24

        ws.row_dimensions[4].height = 24
        for c_idx, h_text in enumerate(detail_headers, start=1):
            c = ws.cell(row=4, column=c_idx, value=h_text)
            c.font = font_th
            c.fill = fill_navy
            c.alignment = align_center
            c.border = header_border

        cur_row = 5
        for _, item in grp.iterrows():
            ws.row_dimensions[cur_row].height = 21
            is_ih = bool(item["_is_in_hub"])
            row_vals = [
                int(item["板內序號 (#)"]),
                str(item["運單號碼 (Tracking ID)"]),
                str(item["訂單編號 (Order ID)"]),
                str(item["店鋪代號 (Store)"]),
                str(item["理貨日期"]),
                str(item["我方刷碼上板時間 (HKT)"]),
                str(item["目前 HKTV_STATUS"]),
                str(item["集運中心 IN_HUB 時間 (HKT)"]),
                str(item["操作員"]),
            ]
            for c_idx, val in enumerate(row_vals, start=1):
                c = ws.cell(row=cur_row, column=c_idx, value=val)
                if c_idx in (2, 3):
                    c.data_type = "s"
                c.font = (
                    font_td_bold
                    if (c_idx == 2 or (not is_ih and c_idx in (7, 8)))
                    else font_td
                )
                c.alignment = align_center
                c.border = cell_border
                if in_hub_pcs > 0 and not is_ih:
                    c.fill = fill_warn_row
                elif is_ih:
                    c.fill = fill_ok_row
                elif cur_row % 2 == 0:
                    c.fill = fill_zebra
            cur_row += 1

        cur_row += 1
        ws.row_dimensions[cur_row].height = 24
        ws.merge_cells(start_row=cur_row, start_column=1, end_row=cur_row, end_column=4)
        ws.cell(row=cur_row, column=1, value=f"板號 {p_fl} · {p_no} 合計：{total_pcs} 件").font = font_sub
        ws.cell(row=cur_row, column=1).alignment = align_left

        for i, w in enumerate(detail_widths, start=1):
            ws.column_dimensions[openpyxl.utils.get_column_letter(i)].width = w

        ws.page_setup.orientation = ws.ORIENTATION_PORTRAIT
        ws.page_setup.paperSize = ws.PAPERSIZE_A4
        ws.sheet_properties.pageSetUpPr.fitToPage = True
        ws.page_setup.fitToWidth = 1
        ws.page_setup.fitToHeight = 0
        ws.page_margins.left = 0.25
        ws.page_margins.right = 0.25
        ws.page_margins.top = 0.5
        ws.page_margins.bottom = 0.5

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


# ==========================================
# 🎨 結果橫幅與同步面板渲染
# ==========================================
def _render_result_banner(result: dict, is_focus: bool = False):
    if result.get("log_error"):
        st.error(f"⚠️ 寫入掃描日誌失敗：{result['log_error']}")

    status = result["status"]
    route = result.get("route", "")
    hktv_status = result.get("hktv_status", "-")
    mms_action_txt = str(result.get("mms_action") or "").strip()
    mms_badge = f" ｜ <b>{mms_action_txt}</b>" if mms_action_txt else ""
    route_style = get_route_style(route) if route else DEFAULT_ROUTE_STYLE

    p_floor = str(result.get("pallet_floor") or "").strip()
    p_no = str(result.get("pallet_no") or "").strip()
    skip_reason = str(result.get("pallet_skip_reason") or "").strip()

    if p_no:
        pallet_badge_html = (
            f"<div style='display:inline-block; background-color:#3E2723; color:#FFE082 !important; "
            f"-webkit-text-fill-color:#FFE082 !important; border:3px solid #FFCA28; border-radius:12px; "
            f"padding:6px 22px; font-size:26px; font-weight:900; margin-top:10px; letter-spacing:1px;'>"
            f"🪵 屯門卡板號：{p_floor} · {p_no}"
            f"</div>"
        )
    elif skip_reason:
        pallet_badge_html = (
            f"<div style='display:inline-block; background-color:#37474F; color:#ECEFF1 !important; "
            f"-webkit-text-fill-color:#ECEFF1 !important; border:2px dashed #B0BEC5; border-radius:12px; "
            f"padding:5px 18px; font-size:19px; font-weight:800; margin-top:10px;'>"
            f"ℹ️ 未計入卡板（{skip_reason}）"
            f"</div>"
        )
    else:
        pallet_badge_html = ""

    route_font_px = "92px" if is_focus else "76px"
    warn_route_px = "76px" if is_focus else "64px"
    card_pad = "36px 24px" if is_focus else "28px 24px"

    if status == "ERROR":
        error_html = (
            "<style>"
            "@keyframes flashRedAlert {"
            "  0%   { background-color: #9B0000; border-color: #FF5252; }"
            "  50%  { background-color: #FF1744; border-color: #FFFFFF; }"
            "  100% { background-color: #9B0000; border-color: #FF5252; }"
            "}"
            ".last-check-danger {"
            "  animation: flashRedAlert 0.45s infinite;"
            f" padding: {card_pad};"
            "  border-radius: 16px;"
            "  border: 6px solid #FFFFFF;"
            "  text-align: center;"
            "  margin: 12px 0 20px 0;"
            "  box-shadow: 0 0 30px rgba(255, 23, 68, 0.8);"
            "}"
            ".last-check-danger * { color: #FFFFFF !important; -webkit-text-fill-color: #FFFFFF !important; margin: 8px 0 !important; }"
            "</style>"
            "<div class='last-check-danger'>"
            f"<h1 style='font-size: 48px !important; font-weight: 900 !important;'>{result['title']}</h1>"
            f"<h2 style='font-size: 26px !important; font-weight: bold !important;'>{result['message']}</h2>"
            "<p style='font-size: 21px !important; margin-top: 14px !important;'>"
            f"運單號碼：<b>{result.get('tracking_id', '-')}</b> ｜ "
            f"倉庫：<b>{result.get('warehouse_id', '-')}</b> ｜ "
            f"理貨日：<b>{result.get('pickup_date', '-')}</b> ｜ "
            f"香港時間：{result.get('scanned_at_hk', '-')}"
            "</p>"
            "</div>"
        )
        st.markdown(error_html, unsafe_allow_html=True)

    elif status == "WARNING":
        warn_html = (
            "<style>"
            "@keyframes flashWarnAlert {"
            "  0%   { background-color: #E65100; border-color: #FFD54F; }"
            "  50%  { background-color: #FF9800; border-color: #FFFFFF; }"
            "  100% { background-color: #E65100; border-color: #FFD54F; }"
            "}"
            ".last-check-warn {"
            "  animation: flashWarnAlert 0.6s infinite;"
            "  padding: 20px 20px;"
            "  border-radius: 16px;"
            "  border: 5px solid #FFFFFF;"
            "  text-align: center;"
            "  margin: 12px 0 14px 0;"
            "}"
            ".last-check-warn * { color: #FFFFFF !important; -webkit-text-fill-color: #FFFFFF !important; margin: 6px 0 !important; }"
            ".lc-route-card, .lc-route-card * { color: #000000 !important; -webkit-text-fill-color: #000000 !important; }"
            "</style>"
            "<div class='last-check-warn'>"
            f"<h1 style='font-size: 44px !important; font-weight: 900 !important;'>{result['title']}</h1>"
            f"<p style='font-size: 24px !important; font-weight: bold !important;'>{result['message']}</p>"
            "</div>"
        )
        st.markdown(warn_html, unsafe_allow_html=True)

        if route:
            warn_route_html = (
                f"<div class='lc-route-card' style='background-color: {route_style['bg']}; border: 5px solid {route_style['border']}; border-radius: 16px; padding: 20px; text-align: center; margin-bottom: 18px;'>"
                "<div style='font-size: 22px; font-weight: 900;'>目標派送路線 (ROUTE)</div>"
                f"<div style='font-size: {warn_route_px}; font-weight: 900; line-height: 1.15; text-shadow: 0 1px 0 rgba(255,255,255,0.65);'>{route}</div>"
                f"{pallet_badge_html}"
                "<div style='font-size: 21px; font-weight: 700; margin-top: 10px;'>"
                f"運單：<b>{result['tracking_id']}</b> ｜ 倉庫：<b>{result['warehouse_id']}</b> ｜ 理貨日：<b>{result['pickup_date']}</b> ｜ 狀態：<b>{hktv_status}</b>{mms_badge}"
                "</div>"
                "</div>"
            )
            st.markdown(warn_route_html, unsafe_allow_html=True)

    elif status == "PRE_STOCK_OUT":
        pre_so_html = (
            "<style>.lc-route-card, .lc-route-card * { color: #000000 !important; -webkit-text-fill-color: #000000 !important; }</style>"
            f"<div class='lc-route-card' style='background-color: {route_style['bg']}; border: 6px dashed #0D47A1; border-radius: 18px; padding: {card_pad}; text-align: center; margin: 12px 0 22px 0;'>"
            "<div style='display: inline-block; background-color: #0D47A1; color: #FFFFFF !important; -webkit-text-fill-color: #FFFFFF !important; padding: 6px 20px; border-radius: 999px; font-size: 22px; font-weight: 900; margin-bottom: 10px; letter-spacing: 1px;'>"
            "📦 PRE STOCK OUT (Today+2 預先上板) — 派送路線 (ROUTE)"
            "</div>"
            f"<div style='font-size: {route_font_px}; font-weight: 900; line-height: 1.12; letter-spacing: 2px; text-shadow: 0 1px 0 rgba(255,255,255,0.65);'>{route}</div>"
            "<div style='font-size: 22px; font-weight: 800; margin-top: 16px; padding-top: 12px; border-top: 2px solid #000000;'>"
            f"運單號碼：{result['tracking_id']} ｜ 倉庫 ID：{result['warehouse_id']} ｜ 理貨日期：<u>{result['pickup_date']}</u> ｜ 原狀態：{hktv_status}"
            "</div>"
            "<div style='font-size: 19px; font-weight: 700; margin-top: 6px;'>"
            f"訂單編號：{result.get('order_id', '-')} ｜ 掃描時間 (HK)：{result['scanned_at_hk']}{mms_badge}"
            "</div>"
            "</div>"
        )
        st.markdown(pre_so_html, unsafe_allow_html=True)

    else:
        pass_html = (
            "<style>.lc-route-card, .lc-route-card * { color: #000000 !important; -webkit-text-fill-color: #000000 !important; }</style>"
            f"<div class='lc-route-card' style='background-color: {route_style['bg']}; border: 6px solid {route_style['border']}; border-radius: 18px; padding: {card_pad}; text-align: center; margin: 12px 0 22px 0;'>"
            "<div style='font-size: 25px; font-weight: 900; margin-bottom: 6px; letter-spacing: 1px;'>✅ 檢核通過 — 派送路線 (ROUTE)</div>"
            f"<div style='font-size: {route_font_px}; font-weight: 900; line-height: 1.12; letter-spacing: 2px; text-shadow: 0 1px 0 rgba(255,255,255,0.65);'>{route}</div>"
            f"{pallet_badge_html}"
            "<div style='font-size: 22px; font-weight: 800; margin-top: 16px; padding-top: 12px; border-top: 2px solid #000000;'>"
            f"運單號碼：{result['tracking_id']} ｜ 倉庫 ID：{result['warehouse_id']} ｜ 理貨日期：{result['pickup_date']} ｜ 原狀態：{hktv_status}"
            "</div>"
            "<div style='font-size: 19px; font-weight: 700; margin-top: 6px;'>"
            f"訂單編號：{result.get('order_id', '-')} ｜ 掃描時間 (HK)：{result['scanned_at_hk']}{mms_badge}"
            "</div>"
            "</div>"
        )
        st.markdown(pass_html, unsafe_allow_html=True)


def _render_get_orders_panel():
    """手動同步最新訂單面板（僅限辦公室本機開放，雲端版自動隱藏以避免 IP 白名單 403 錯誤）"""
    if IS_CLOUD_ENV:
        return

    with st.expander("📡 手動同步最新訂單 (HKTVmall API 獲取全部狀態訂單)", expanded=False):
        st.caption("背景排程由辦公室主機於 07:00–22:30 每 30 分鐘自動同步「今日至明日 (Today ~ Today+1)」；如需即時補抓、指定單一店鋪或抓取 Today+2 請在此手動執行。")
        col1, col2, col3 = st.columns([2.3, 1.9, 1.0])

        with col1:
            sync_scope = st.radio(
                "同步範圍",
                [
                    "全部店鋪 (All Stores)",
                    "按營運群組 (Operational Group)",
                    "指定店鋪 (Selected Stores)",
                ],
                horizontal=True,
                key="lc_sync_scope",
            )
            selected_groups = []
            selected_stores = []

            if sync_scope == "按營運群組 (Operational Group)":
                try:
                    op_groups = get_operational_groups()
                except Exception:
                    op_groups = []
                selected_groups = st.multiselect(
                    "選擇營運群組",
                    options=op_groups,
                    placeholder="請選擇樓層群組 (例如 3F / 5F)...",
                    key="lc_op_groups",
                )

            elif sync_scope == "指定店鋪 (Selected Stores)":
                try:
                    store_label_map = get_store_label_map()
                except Exception:
                    store_label_map = {sc: sc for sc in get_all_store_codes()}
                all_store_ids = list(store_label_map.keys())
                selected_stores = st.multiselect(
                    "選擇或輸入店鋪代號 (Store ID)",
                    options=all_store_ids,
                    format_func=lambda sc: store_label_map.get(sc, sc),
                    placeholder="點擊下拉選單或直接輸入 Store ID / 店名（支援多選）...",
                    key="lc_selected_stores",
                )
                if selected_stores:
                    st.caption(f"📌 已選取 **{len(selected_stores)}** 間店鋪：{', '.join(selected_stores)}")

        with col2:
            hk_today = get_hk_now().date()
            d_c1, d_c2 = st.columns(2)
            with d_c1:
                manual_start_date = st.date_input("開始理貨日期", value=hk_today, key="lc_manual_start_date")
            with d_c2:
                manual_end_date = st.date_input(
                    "結束理貨日期 (預設 Today+2)",
                    value=hk_today + timedelta(days=2),
                    key="lc_manual_end_date",
                )
            api_start = f"{manual_start_date.strftime('%Y-%m-%d')} 00:00:00"
            api_end = f"{manual_end_date.strftime('%Y-%m-%d')} 23:59:59"

        with col3:
            st.markdown("<br>", unsafe_allow_html=True)
            sync_btn = st.button("🚀 立即獲取訂單", type="primary", use_container_width=True, key="lc_sync_btn")

        if sync_btn:
            if manual_end_date < manual_start_date:
                st.warning("⚠️ 結束理貨日期不可早於開始理貨日期。")
                return
            try:
                if sync_scope == "全部店鋪 (All Stores)":
                    target_stores = get_all_store_codes()
                elif sync_scope == "按營運群組 (Operational Group)":
                    target_stores = get_store_codes_by_groups(selected_groups)
                else:
                    target_stores = list(dict.fromkeys(selected_stores))

                if not target_stores:
                    st.warning("⚠️ 請先至少選擇一間目標店鋪或營運群組。")
                else:
                    with st.spinner(
                        f"正在連線 HKTVmall API 同步 {len(target_stores)} 間店鋪 ({manual_start_date} 至 {manual_end_date})..."
                    ):
                        total_cnt, cancel_cnt, store_errors, duration = sync_orders_to_last_checking_db(
                            target_store_codes=target_stores,
                            start_time=api_start,
                            end_time=api_end,
                        )
                        update_scheduler_error_from_manual(store_errors)

                        if store_errors:
                            st.error(
                                f"🚨 **API Key 異常警報**：共有 **{len(store_errors)} / {len(target_stores)}** 間店鋪 API 連線或金鑰失效！"
                            )
                            err_df = pd.DataFrame(
                                [{"店鋪代號 (Store Code)": sc, "異常原因 (API Error)": msg} for sc, msg in store_errors.items()]
                            )
                            st.dataframe(err_df, use_container_width=True, hide_index=True)

                        missing_wh_orders = get_last_missing_wh_orders()
                        if missing_wh_orders:
                            st.warning(
                                f"⚠️ **缺少 Warehouse ID 通報**：HKTVmall API 回傳中有 **{len(missing_wh_orders)}** 筆訂單未帶 `warehouseId`（系統已保留空值，請確認或於 `warehouse_config` 補建倉庫代號）："
                            )
                            miss_df = pd.DataFrame(missing_wh_orders).rename(
                                columns={
                                    "store_code": "店鋪代號",
                                    "order_id": "訂單編號",
                                    "tracking_id": "運單號碼",
                                    "pickup_date": "理貨日期",
                                    "hktv_status": "HKTV_STATUS",
                                }
                            )
                            st.dataframe(miss_df, use_container_width=True, hide_index=True)

                        if total_cnt > 0:
                            st.success(
                                f"✅ 同步完成！已寫入/更新 **{total_cnt}** 筆異動運單（含 **{cancel_cnt}** 筆已取消訂單，耗時 {duration:.2f} 秒）。"
                            )
                        elif not store_errors:
                            st.info(f"ℹ️ 選定店鋪 API 連線正常，此時間區間內無新增或狀態異動資料（耗時 {duration:.2f} 秒）。")
            except Exception as e:
                st.error(f"❌ 同步過程發生異常：{str(e)}")


def _render_pallet_control_bar(hk_now):
    """
    Report 1（01-50 倉當日件）及 18:30 前之 Report 3（91-96 倉明日件）專用屯門卡板控制列
    """
    today_str = hk_now.strftime("%Y-%m-%d")
    yymmdd = hk_now.strftime("%y%m%d")

    st.session_state.setdefault("lc_pallet_floor", "5F")
    st.session_state.setdefault("lc_pallet_seq_3F", 1)
    st.session_state.setdefault("lc_pallet_seq_5F", 1)
    st.session_state.setdefault("lc_pallet_sync_date", "")
    st.session_state.setdefault("lc_pallet_paused", False)

    pallet_stats = get_pallet_progress_summary(today_str)
    counts_map = pallet_stats["counts"]
    max_seq_map = pallet_stats["max_seq"]

    if st.session_state["lc_pallet_sync_date"] != today_str:
        st.session_state["lc_pallet_seq_3F"] = max(1, max_seq_map.get("3F", 1))
        st.session_state["lc_pallet_seq_5F"] = max(1, max_seq_map.get("5F", 1))
        st.session_state["lc_pallet_sync_date"] = today_str

    p_c1, p_c2, p_c3, p_c4, p_c5 = st.columns([0.9, 1.35, 1.85, 0.95, 1.35])
    with p_c1:
        cur_floor = st.radio(
            "🏢 屯門裝板樓層",
            options=["5F", "3F"],
            horizontal=True,
            key="lc_pallet_floor",
        )

    seq_key = f"lc_pallet_seq_{cur_floor}"
    cur_seq = int(st.session_state.get(seq_key, 1))
    cur_pallet_no = format_pallet_no(yymmdd, cur_seq)
    cur_pallet_count = counts_map.get((cur_floor, cur_pallet_no), 0)

    max_options = max(15, cur_seq + 3, max_seq_map.get(cur_floor, 1) + 2)
    seq_options = list(range(1, max_options + 1))

    with p_c2:
        chosen_seq = st.selectbox(
            f"🪵 {cur_floor} 當前板號 (YYMMDD-XX)",
            options=seq_options,
            index=seq_options.index(cur_seq) if cur_seq in seq_options else 0,
            format_func=lambda s: f"{format_pallet_no(yymmdd, s)}（已裝 {counts_map.get((cur_floor, format_pallet_no(yymmdd, s)), 0)} 件）",
            key=f"lc_pallet_select_{cur_floor}",
        )
        if chosen_seq != cur_seq:
            st.session_state[seq_key] = chosen_seq
            cur_seq = chosen_seq
            cur_pallet_no = format_pallet_no(yymmdd, cur_seq)
            cur_pallet_count = counts_map.get((cur_floor, cur_pallet_no), 0)
            st.rerun()

    is_paused = bool(st.session_state.get("lc_pallet_paused", False))

    with p_c3:
        if is_paused:
            st.markdown(
                f"<div style='background-color:#263238; border:2px dashed #90A4AE; border-radius:10px; "
                f"padding:10px 12px; margin-top:24px; text-align:center;'>"
                f"<span style='font-size:17px; font-weight:900; color:#CFD8DC !important; -webkit-text-fill-color:#CFD8DC !important;'>"
                f"⏸️ 已暫停記板（不計入 {cur_floor} · {cur_pallet_no}）"
                f"</span></div>",
                unsafe_allow_html=True,
            )
        else:
            st.markdown(
                f"<div style='background-color:#3E2723; border:2px solid #FFCA28; border-radius:10px; "
                f"padding:10px 12px; margin-top:24px; text-align:center;'>"
                f"<span style='font-size:17px; font-weight:900; color:#FFE082 !important; -webkit-text-fill-color:#FFE082 !important;'>"
                f"🪵 R1 / R3(18:30前) 屯門裝板中：{cur_floor} · {cur_pallet_no} ｜ 已裝【{cur_pallet_count} 件】"
                f"</span></div>",
                unsafe_allow_html=True,
            )

    with p_c4:
        st.markdown("<div style='height:24px'></div>", unsafe_allow_html=True)
        pause_btn_label = "▶️ 恢復記板" if is_paused else "⏸️ 暫停記板"
        if st.button(
            pause_btn_label,
            type="primary" if is_paused else "secondary",
            use_container_width=True,
            key="lc_toggle_pallet_pause_btn",
        ):
            new_pause_state = not is_paused
            st.session_state["lc_pallet_paused"] = new_pause_state
            if new_pause_state:
                st.toast(f"⏸️ 已暫停卡板記錄（目前維持 {cur_floor} · {cur_pallet_no}）")
            else:
                st.toast(f"▶️ 已恢復卡板記錄（繼續寫入 {cur_floor} · {cur_pallet_no}）")
            st.rerun()

    with p_c5:
        next_pallet_no = format_pallet_no(yymmdd, cur_seq + 1)
        st.markdown("<div style='height:24px'></div>", unsafe_allow_html=True)
        if st.button(
            f"➡️ 完成此板 / 切換下一板 ({next_pallet_no})",
            type="primary",
            use_container_width=True,
            key="lc_next_pallet_btn",
        ):
            st.session_state[seq_key] = cur_seq + 1
            st.toast(f"✅ 已切換至新板號：{cur_floor} · {next_pallet_no}")
            st.rerun()

    return cur_floor, cur_pallet_no


def _render_scan_tab():
    """Tab 1：專注掃描檢核作業畫面"""
    st.session_state.setdefault("lc_pre_stock_out", False)
    hk_now = get_hk_now()
    today_str = hk_now.strftime("%Y-%m-%d")
    tomorrow_str = (hk_now + timedelta(days=1)).strftime("%Y-%m-%d")
    pre_so_date_str = (hk_now + timedelta(days=PRE_STOCK_OUT_DAYS)).strftime("%Y-%m-%d")
    is_focus = st.session_state.get("lc_focus_mode", False)
    is_admin = _is_admin_role()

    if is_focus:
        st.markdown(
            """
            <style>
            [data-testid="stSidebar"], [data-testid="stHeader"], [data-testid="stToolbar"], footer {
                display: none !important;
            }
            .block-container {
                padding-top: 0.75rem !important;
                padding-bottom: 1rem !important;
                max-width: 98% !important;
            }
            .stTextInput div[data-baseweb="input"] {
                min-height: 76px !important;
                height: auto !important;
                border: 3px solid #4FC3F7 !important;
            }
            .stTextInput > div > div > input {
                font-size: 28px !important;
                line-height: 1.45 !important;
                min-height: 72px !important;
                height: auto !important;
                padding: 12px 16px !important;
            }
            </style>
            """,
            unsafe_allow_html=True,
        )

    bar_c1, bar_c2, bar_c3, bar_c4, bar_c5 = st.columns([2.6, 1.6, 1.0, 1.0, 0.9])
    with bar_c1:
        op_name = st.session_state.get("username", "STATION_1")
        role_tag = "👑 Admin" if is_admin else "👷 Operator"
        st.markdown(
            f"<div style='padding-top:6px; font-size:15px; font-weight:700;'>"
            f"{role_tag}：<b>{op_name}</b> ｜ 🕒 <b>{hk_now.strftime('%H:%M')}</b> ｜ "
            f"91-96：<b>{today_str} / {tomorrow_str}</b> (13:30) ｜ 01-50：<b>{today_str}</b>"
            f"</div>",
            unsafe_allow_html=True,
        )
    with bar_c2:
        is_pre_so_active = st.session_state.get("lc_pre_stock_out", False)
        pre_btn_label = f"📦 Pre Stock Out：開 ({pre_so_date_str})" if is_pre_so_active else "📦 Pre Stock Out：關"
        if st.button(
            pre_btn_label,
            type="primary" if is_pre_so_active else "secondary",
            use_container_width=True,
            key="lc_toggle_pre_stock_out_btn",
        ):
            st.session_state["lc_pre_stock_out"] = not is_pre_so_active
            st.rerun()
    with bar_c3:
        focus_label = "🔙 退出專注" if is_focus else "🎯 專注模式"
        if st.button(focus_label, use_container_width=True, key="lc_toggle_focus_btn"):
            st.session_state["lc_focus_mode"] = not is_focus
            st.rerun()
    with bar_c4:
        _render_fullscreen_button()
    with bar_c5:
        if st.button("🔊 測試音效", use_container_width=True, key="lc_test_audio_btn"):
            _trigger_sound_effect("ALARM")
            st.toast("🔊 已發送測試警報聲，請確認喇叭音量！")

    _render_pallet_control_bar(hk_now)

    if not is_focus:
        _render_get_orders_panel()

    is_pre_so_now = bool(st.session_state.get("lc_pre_stock_out", False))
    if is_pre_so_now:
        pre_hint = (
            "背景每 30 分鐘自動同步"
            if IS_CLOUD_ENV
            else "如查無運單請先按上方「手動同步最新訂單」"
        )
        st.markdown(
            f"""
            <div style="
                background-color: #0D47A1;
                border: 3px solid #64B5F6;
                border-radius: 12px;
                padding: 10px 16px;
                margin: 6px 0 10px 0;
                text-align: center;
                font-size: 18px;
                font-weight: 800;
                color: #FFFFFF !important;
                -webkit-text-fill-color: #FFFFFF !important;
            ">
                📦 PRE STOCK OUT 模式啟用中 — 允許掃描 Today+2（{pre_so_date_str}）運單預先上板（{pre_hint}）
            </div>
            """,
            unsafe_allow_html=True,
        )

    def _on_tracking_scan():
        raw_input = st.session_state.get("lc_tracking_input", "").strip()
        st.session_state["lc_tracking_input"] = ""
        if not raw_input:
            return

        tokens = [t.strip() for t in re.split(r"[\s,;]+", raw_input) if t.strip()]
        if not tokens:
            return

        operator = st.session_state.get("username", "STATION_1")
        pre_so_flag = bool(st.session_state.get("lc_pre_stock_out", False))
        cur_fl = st.session_state.get("lc_pallet_floor", "5F")
        cur_seq = int(st.session_state.get(f"lc_pallet_seq_{cur_fl}", 1))
        cur_pno = format_pallet_no(get_hk_now().strftime("%y%m%d"), cur_seq)
        paused_flag = bool(st.session_state.get("lc_pallet_paused", False))

        priority_sound = "SUCCESS"
        final_res = None
        for tid in tokens:
            res = evaluate_waybill(
                tid,
                operator=operator,
                pre_stock_out=pre_so_flag,
                active_pallet_floor=cur_fl,
                active_pallet_no=cur_pno,
                pallet_paused=paused_flag,
            )
            final_res = res
            if res["sound"] == "ALARM":
                priority_sound = "ALARM"
                break
            elif res["sound"] == "WARNING" and priority_sound != "ALARM":
                priority_sound = "WARNING"

        if final_res:
            final_res["sound"] = priority_sound
            st.session_state["lc_last_result"] = final_res
            st.session_state["lc_play_sound"] = True

    st.text_input(
        SCAN_INPUT_LABEL,
        key="lc_tracking_input",
        on_change=_on_tracking_scan,
        placeholder="請用掃描槍掃描運單條碼 (Tracking ID)...",
    )
    auto_focus.trigger_scanner_focus(SCAN_INPUT_LABEL)

    last_result = st.session_state.get("lc_last_result")
    if last_result:
        _render_result_banner(last_result, is_focus=is_focus)
        if st.session_state.get("lc_play_sound"):
            _trigger_sound_effect(last_result["sound"])
            st.session_state["lc_play_sound"] = False

    st.markdown(
        """
        <style>
        .lc-legend-card, .lc-legend-card span {
            color: #000000 !important;
            -webkit-text-fill-color: #000000 !important;
        }
        </style>
        """,
        unsafe_allow_html=True,
    )
    if not is_focus:
        st.markdown("##### 🎨 派送路線護眼色卡對照")
    legend_cols = st.columns(len(ROUTE_COLOR_MAP))
    for idx, (r_name, r_style) in enumerate(ROUTE_COLOR_MAP.items()):
        with legend_cols[idx]:
            pad_v = "8px 4px" if is_focus else "12px 6px"
            font_sz = "18px" if is_focus else "20px"
            legend_box = (
                f"<div class='lc-legend-card' style='background-color: {r_style['bg']}; "
                f"color: #000000 !important; -webkit-text-fill-color: #000000 !important; "
                f"border: 3px solid {r_style['border']}; padding: {pad_v}; border-radius: 10px; "
                f"text-align: center; font-weight: 900; font-size: {font_sz};'>"
                f"<span style='color: #000000 !important; -webkit-text-fill-color: #000000 !important;'>{r_name}</span>"
                f"</div>"
            )
            st.markdown(legend_box, unsafe_allow_html=True)


def _render_records_and_summary_tab():
    """Tab 2：第一區塊為掃描紀錄與香港時間匯出；第二區塊為 Report 1 & Report 3 (18:30前) 屯門每板裝箱清單"""
    col_f1, col_f2, col_f3 = st.columns([1.4, 1.8, 1.8])
    with col_f1:
        filter_date = st.date_input("篩選掃描日期 (香港時間)", value=get_hk_now().date(), key="lc_log_date")
    with col_f2:
        filter_status = st.selectbox(
            "明細檢核結果篩選",
            [
                "全部 (ALL)",
                "PASS (通過)",
                "PRE_STOCK_OUT (預先出庫 Today+2)",
                "LATE_IN_HUB (遲入倉警告)",
                "DUPLICATE (重複掃描)",
                "異常攔截 (ERRORS)",
                "MMS 回寫失敗 (MMS FAILED)",
            ],
            key="lc_log_status",
        )
    with col_f3:
        st.markdown("<br>", unsafe_allow_html=True)
        if st.button("🔄 重新整理最新統計與紀錄", use_container_width=True, key="lc_refresh_tab2_btn"):
            st.rerun()

    date_prefix = filter_date.strftime("%Y-%m-%d")

    try:
        logs_df = get_logs_by_date(date_prefix)
    except Exception as e:
        st.error(f"❌ 讀取掃描紀錄失敗：{str(e)}")
        logs_df = pd.DataFrame()

    # 1. 置頂區塊：掃描紀錄、MMS 狀態回寫監控與香港時間匯出
    st.subheader("📋 掃描紀錄、MMS 狀態回寫監控與香港時間匯出 (HKT UTC+8)")

    if logs_df.empty:
        st.info(f"📅 {date_prefix} 尚無任何掃描紀錄。")
    else:
        total_cnt = len(logs_df)
        pass_cnt = len(logs_df[logs_df["check_result"] == "PASS"])
        pre_so_cnt = len(logs_df[logs_df["check_result"] == "PRE_STOCK_OUT"])
        late_cnt = len(logs_df[logs_df["check_result"] == "LATE_IN_HUB"])
        dup_cnt = len(logs_df[logs_df["check_result"] == "DUPLICATE"])
        err_cnt = len(logs_df[~logs_df["check_result"].isin(["PASS", "PRE_STOCK_OUT", "DUPLICATE", "LATE_IN_HUB"])])

        m1, m2, m3, m4, m5, m6 = st.columns(6)
        m1.metric("📊 總刷碼次數", total_cnt)
        m2.metric("✅ 檢核通過", pass_cnt)
        m3.metric("📦 預先出庫", pre_so_cnt)
        m4.metric("⏰ 遲入倉警告", late_cnt)
        m5.metric("⚠️ 重複掃描", dup_cnt)
        m6.metric("🚨 異常攔截", err_cnt)

        mms_ok_cnt = 0
        mms_pending_cnt = 0
        mms_fail_cnt = 0
        failed_items_display = []
        if "mms_sync_status" in logs_df.columns:
            mms_series = logs_df["mms_sync_status"].fillna("SKIPPED").astype(str).str.upper()
            mms_ok_cnt = int((mms_series == "SUCCESS").sum())
            mms_pending_cnt = int((mms_series == "PENDING").sum())
            mms_fail_cnt = int((mms_series == "FAILED").sum())

            if mms_fail_cnt > 0:
                failed_rows = logs_df[mms_series == "FAILED"]
                seen_failed = set()
                for _, f_row in failed_rows.iterrows():
                    tid_txt = str(f_row.get("tracking_id") or "").strip()
                    sc_txt = str(f_row.get("store_code") or "").strip() or "UNKNOWN"
                    if tid_txt and (tid_txt, sc_txt) not in seen_failed:
                        seen_failed.add((tid_txt, sc_txt))
                        failed_items_display.append(f"{tid_txt} ({sc_txt})")

        mms_interval_mins = max(1, MMS_BATCH_SYNC_INTERVAL_SEC // 60)
        actionable_cnt = mms_fail_cnt + mms_pending_cnt
        mms_bar_c1, mms_bar_c2 = st.columns([3.2, 1.8])
        with mms_bar_c1:
            if mms_fail_cnt > 0:
                failed_list_str = " 、 ".join(failed_items_display) if failed_items_display else "-"
                st.warning(
                    f"⚠️ **MMS 批次狀態回寫 (09:00–23:00 每 {mms_interval_mins} 分鐘整批轉 PICKED)**：成功 **{mms_ok_cnt}** 筆 ｜ "
                    f"排隊中 **{mms_pending_cnt}** 筆 ｜ **失敗 {mms_fail_cnt} 筆**（請點擊右側按鈕立即整批推送）\n\n"
                    f"🚨 **回寫失敗運單清單**：`{failed_list_str}`"
                )
            else:
                st.info(
                    f"📡 **MMS 批次狀態回寫 (09:00–23:00 每 {mms_interval_mins} 分鐘整批轉 PICKED)**：成功 **{mms_ok_cnt}** 筆 ｜ "
                    f"排隊中 **{mms_pending_cnt}** 筆 ｜ 失敗 **0** 筆"
                )
        with mms_bar_c2:
            if mms_fail_cnt > 0:
                retry_label = f"🚀 立即整批推送／重試 ({actionable_cnt} 筆)"
            elif mms_pending_cnt > 0:
                retry_label = f"🚀 立即推送排隊運單 ({mms_pending_cnt} 筆)"
            else:
                retry_label = "🔄 重試／立即推送 MMS 更新"

            if st.button(
                retry_label,
                type="primary" if actionable_cnt > 0 else "secondary",
                disabled=(actionable_cnt == 0),
                use_container_width=True,
                key="lc_retry_mms_btn",
            ):
                with st.spinner(f"正在整批打包推送 {actionable_cnt} 筆運單至 HKTVmall MMS..."):
                    ok_retry, fail_retry = retry_failed_mms_updates(date_prefix, include_pending=True)
                if fail_retry == 0:
                    st.success(f"✅ 整批推送完成！已成功更新 **{ok_retry}** 筆至 PICKED。")
                else:
                    st.error(f"⚠️ 批次處理完成：成功 **{ok_retry}** 筆，仍有 **{fail_retry}** 筆失敗（請展開明細查看 API 回應）。")
                st.rerun()

        filtered_df = logs_df.copy()
        if filter_status == "PASS (通過)":
            filtered_df = filtered_df[filtered_df["check_result"] == "PASS"]
        elif filter_status == "PRE_STOCK_OUT (預先出庫 Today+2)":
            filtered_df = filtered_df[filtered_df["check_result"] == "PRE_STOCK_OUT"]
        elif filter_status == "LATE_IN_HUB (遲入倉警告)":
            filtered_df = filtered_df[filtered_df["check_result"] == "LATE_IN_HUB"]
        elif filter_status == "DUPLICATE (重複掃描)":
            filtered_df = filtered_df[filtered_df["check_result"] == "DUPLICATE"]
        elif filter_status == "異常攔截 (ERRORS)":
            filtered_df = filtered_df[~filtered_df["check_result"].isin(["PASS", "PRE_STOCK_OUT", "DUPLICATE", "LATE_IN_HUB"])]
        elif filter_status == "MMS 回寫失敗 (MMS FAILED)":
            if "mms_sync_status" in filtered_df.columns:
                filtered_df = filtered_df[filtered_df["mms_sync_status"].fillna("") == "FAILED"]

        display_cols = [
            "scanned_at_hk",
            "tracking_id",
            "pallet_floor",
            "pallet_no",
            "hktv_status",
            "check_result",
            "mms_sync_status",
            "mms_target_status",
            "mms_synced_at_hk",
            "mms_response_msg",
            "route",
            "pickup_date",
            "warehouse_id",
            "order_id",
            "operator",
            "remark",
        ]
        available_cols = [c for c in display_cols if c in filtered_df.columns]
        export_df = filtered_df[available_cols].copy()
        col_rename_map = {
            "scanned_at_hk": "掃描時間 (HKT)",
            "tracking_id": "運單號碼 (Tracking ID)",
            "pallet_floor": "裝板樓層",
            "pallet_no": "卡板號 (Pallet No)",
            "hktv_status": "掃描時 HKTV_STATUS",
            "check_result": "檢核結果",
            "mms_sync_status": "MMS 回寫狀態",
            "mms_target_status": "MMS 目標狀態",
            "mms_synced_at_hk": "MMS 回寫時間 (HKT)",
            "mms_response_msg": "MMS API 回應訊息",
            "route": "派送路線",
            "pickup_date": "理貨日期",
            "warehouse_id": "倉庫 ID",
            "order_id": "訂單編號",
            "operator": "操作員",
            "remark": "備註說明",
        }
        export_df.rename(columns=col_rename_map, inplace=True)

        dl_c1, dl_c2, _ = st.columns([1.2, 1.2, 2.6])
        with dl_c1:
            excel_buf = io.BytesIO()
            with pd.ExcelWriter(excel_buf, engine="openpyxl") as writer:
                export_df.to_excel(writer, index=False, sheet_name="Last_Checking_HKT")
            st.download_button(
                label="📥 匯出掃描紀錄 Excel",
                data=excel_buf.getvalue(),
                file_name=f"Last_Checking_{date_prefix}_HKT.xlsx",
                mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                use_container_width=True,
            )
        with dl_c2:
            csv_bytes = export_df.to_csv(index=False).encode("utf-8-sig")
            st.download_button(
                label="📥 匯出掃描紀錄 CSV",
                data=csv_bytes,
                file_name=f"Last_Checking_{date_prefix}_HKT.csv",
                mime="text/csv",
                use_container_width=True,
            )

        st.dataframe(export_df, use_container_width=True, hide_index=True)

    st.divider()

    # 2. 第二報表區塊：Report 1 & Report 3 (18:30前) 屯門每板裝箱清單 (Pallet Packing List)
    st.subheader("🪵 Report 1 & Report 3 (18:30前) 屯門每板裝箱清單 (Pallet Packing List)")
    st.caption("按樓層（3F / 5F）檢視各卡板裝載明細與集運中心 IN_HUB 時間，支援匯出 9 欄精簡 A4 每板裝箱清單 Excel。")

    pl_c1, pl_c2, pl_c3 = st.columns([1.4, 1.6, 2.0])
    with pl_c1:
        pallet_floor_sel = st.radio(
            "🏢 篩選裝板樓層",
            options=["全部 (3F + 5F)", "5F", "3F"],
            horizontal=True,
            key="lc_pl_floor_filter",
        )
    floor_arg = "ALL" if pallet_floor_sel.startswith("全部") else pallet_floor_sel

    summary_df, items_df = query_pallet_manifest_details(
        date_prefix=date_prefix,
        floor_filter=floor_arg,
    )

    if summary_df.empty or items_df.empty:
        st.info(f"ℹ️ {date_prefix}（{pallet_floor_sel}）暫無已登記卡板號之運單。")
    else:
        pallet_choices = ["全部卡板 (All Pallets)"] + sorted(
            list(set(items_df["板號 (Pallet No)"].tolist()))
        )
        with pl_c2:
            chosen_pno = st.selectbox(
                "🪵 選擇單一卡板檢視明細",
                options=pallet_choices,
                key="lc_pl_pno_select",
            )

        if chosen_pno != "全部卡板 (All Pallets)":
            filtered_sum_df = summary_df[summary_df["板號 (Pallet No)"] == chosen_pno].copy()
            filtered_items_df = items_df[items_df["板號 (Pallet No)"] == chosen_pno].copy()
            file_tag = f"{floor_arg}_{chosen_pno}"
        else:
            filtered_sum_df = summary_df
            filtered_items_df = items_df
            file_tag = f"{floor_arg}_{date_prefix}"

        with pl_c3:
            st.markdown("<br>", unsafe_allow_html=True)
            pl_excel_bytes = _build_pallet_packing_list_excel(
                date_prefix=date_prefix,
                summary_df=filtered_sum_df,
                items_df=filtered_items_df,
            )
            st.download_button(
                label=f"📥 匯出每板裝箱清單 Excel ({file_tag})",
                data=pl_excel_bytes,
                file_name=f"Pallet_Packing_List_{file_tag}.xlsx",
                mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                type="primary",
                use_container_width=True,
                key="lc_dl_pallet_packing_list_btn",
            )

        st.markdown("##### 📊 卡板總覽與同板 IN_HUB 舉證摘要")
        st.dataframe(filtered_sum_df, use_container_width=True, hide_index=True)

        st.markdown("##### 📦 卡板裝箱明細（9 欄精簡版：含我方刷碼時間與集運中心 IN_HUB 時間）")
        display_item_cols = [c for c in filtered_items_df.columns if c not in ("_is_in_hub", "倉庫 ID")]
        st.dataframe(filtered_items_df[display_item_cols], use_container_width=True, hide_index=True)

    st.divider()

    # 3. 置底可摺疊區塊：HKTV_STATUS 狀態數量即時統計（預設收合）
    with st.expander("📊 HKTV_STATUS 狀態數量即時統計（點擊展開）", expanded=False):
        scope_col, info_col = st.columns([2.2, 2.8])
        with scope_col:
            wb_scope = st.radio(
                "第 2 欄（資料庫運單總數）計算範圍",
                [
                    "當日及次日理貨 (今日 + 明日)",
                    "僅限篩選當日理貨 (Pickup Date)",
                    "資料庫全部運單 (All)",
                ],
                horizontal=True,
                key="lc_wb_status_scope",
            )

        try:
            status_sum_df, total_scanned = build_hktv_status_summary(filter_date, wb_scope, logs_df)
            with info_col:
                st.markdown("<br>", unsafe_allow_html=True)
                st.caption(
                    f"📌 統計基準：資料庫即時加總 ｜ 掃描日期：**{date_prefix}** ｜ "
                    f"已掃描不重複運單：**{total_scanned}** 件"
                )
            st.dataframe(status_sum_df, use_container_width=True, hide_index=True)
        except Exception as e:
            st.error(f"❌ 讀取運單狀態統計失敗：{str(e)}")

    # 4. 置底可摺疊區塊：所有 CS_CANCEL / 已取消訂單明細清單（預設收合，由最近 Pick up Date 排列）
    with st.expander("🚨 已取消訂單清單 (CS_CANCEL / CANCEL — 點擊展開)", expanded=False):
        st.caption("列出資料庫內所有已取消訂單（`CS_CANCEL` 及其他取消狀態），按最近的 Pick up Date 由近至遠排列；將滑鼠移至表格右上角點擊 🔍 即可輸入 Waybill Number 搜尋。")
        try:
            cancel_df = build_all_cancelled_waybills_df()
            if cancel_df.empty:
                st.success("✅ 資料庫目前沒有任何已取消訂單。")
            else:
                hk_today_str = get_hk_now().strftime("%Y-%m-%d")
                hk_tmr_str = (get_hk_now() + timedelta(days=1)).strftime("%Y-%m-%d")
                total_cancel = len(cancel_df)
                today_cancel = int((cancel_df["Pick up Date"] == hk_today_str).sum())
                tmr_cancel = int((cancel_df["Pick up Date"] == hk_tmr_str).sum())
                scanned_cancel = int(cancel_df["現場掃描狀態"].str.startswith("⚠️").sum())

                cm1, cm2, cm3, cm4 = st.columns(4)
                cm1.metric("🚨 取消運單總數", total_cancel)
                cm2.metric(f"📅 今日 ({hk_today_str})", today_cancel)
                cm3.metric(f"📅 明日 ({hk_tmr_str})", tmr_cancel)
                cm4.metric("⚠️ 已上板急需抽回", scanned_cancel)

                if scanned_cancel > 0:
                    st.warning(
                        f"⚠️ 注意：共有 **{scanned_cancel}** 張已取消運單早前已通過最後防線刷碼上板，請按 Waybill Number 抽回貨件！"
                    )

                st.dataframe(cancel_df, use_container_width=True, hide_index=True)
        except Exception as e:
            st.error(f"❌ 讀取已取消訂單清單失敗：{str(e)}")


def show_last_checking():
    """最後防線 (Last Checking) 主畫面"""
    if _is_admin_role() and not IS_CLOUD_ENV:
        start_internal_hourly_scheduler()

    st.session_state.setdefault("lc_focus_mode", False)

    if not st.session_state["lc_focus_mode"]:
        st.title("🛡️ 最後防線 (Last Checking)")

    tab1, tab2, tab3, tab4, tab5, tab6 = st.tabs(
        [
            "🔍 掃描檢核作業 (Last Checking)",
            "📋 掃描紀錄與裝箱清單 (HKT UTC+8)",
            "📊 Report Center",
            "🚨 5F 監控儀表板 (防 Late in Hub)",
            "📦 運單追蹤 (Waybill Tracking)",
            "✂️ 拆單-補印-取消訂單功能組",
        ]
    )

    with tab1:
        _render_scan_tab()

    with tab2:
        _render_records_and_summary_tab()

    with tab3:
        render_report_center_tab()

    with tab4:
        render_dashboard_tab()

    with tab5:
        render_tracking_tab()

    with tab6:
        render_split_waybill_tab()
# last_checking.py
