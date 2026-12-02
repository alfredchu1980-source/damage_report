# auto_focus.py
import json
import streamlit.components.v1 as components


def trigger_scanner_focus(target_label: str = "🔍 掃描運單號碼 (Tracking ID)"):
    """
    獨立解耦的自動對焦引擎 (Auto-Focus Engine)
    強制將游標鎖定在掃描輸入框，確保連續刷碼無需滑鼠點擊。
    """
    safe_label_js = json.dumps(target_label)
    html_code = (
        "<script>"
        "var doc = window.parent.document;"
        "var attempts = 0;"
        f"var targetLabel = {safe_label_js};"
        "var focusInterval = setInterval(function() {"
        "  var inputs = doc.querySelectorAll('input[type=\"text\"]');"
        "  for (var i = 0; i < inputs.length; i++) {"
        "    if (inputs[i].getAttribute('aria-label') === targetLabel) {"
        "      inputs[i].focus();"
        "      clearInterval(focusInterval);"
        "      return;"
        "    }"
        "  }"
        "  attempts++;"
        "  if (attempts > 12) { clearInterval(focusInterval); }"
        "}, 50);"
        "</script>"
    )
    components.html(html_code, height=0, width=0)
