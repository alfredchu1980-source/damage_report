# lc_scheduler.py
import sys
import time

from lc_service import (
    _execute_scheduled_sync,
    get_hk_now,
    get_scheduler_status,
    start_internal_hourly_scheduler,
)

if __name__ == "__main__":
    if "--once" in sys.argv:
        _execute_scheduled_sync(trigger_source="CLI_MANUAL_ONCE")
        sys.exit(0)

    print("=" * 64)
    print("🛡️  「最後防線」獨立背景自動排程服務已啟動 (C:\\last checking)")
    print("⏰ 07:00 - 22:30 每 30 分鐘全量同步 (+ 13:05 截單補抓)")
    print("📅 07:00 / 15:15 / 21:15 自動核對未掃描運單 Pick up date 改期")
    print("🏭 14:00-15:00 / 19:15-20:00 / 00:15-01:00 每 5 分鐘 IN_HUB 巡邏")
    print("=" * 64)

    # 啟動與主系統完全一致的背景排程執行緒
    start_internal_hourly_scheduler()

    last_printed_run = ""
    try:
        while True:
            time.sleep(15)
            status = get_scheduler_status()
            run_ts = status.get("last_run_hk", "")
            if run_ts and run_ts != "尚未執行" and run_ts != last_printed_run:
                last_printed_run = run_ts
                now_str = get_hk_now().strftime("%Y-%m-%d %H:%M:%S")
                print(
                    f"[{now_str} HKT] 狀態：{status.get('last_status')} ｜ "
                    f"更新：{status.get('last_total')} 筆（取消 {status.get('last_cancel')} 筆）｜ "
                    f"耗時：{status.get('last_duration')} 秒 ｜ 下次排程：{status.get('next_run_hk')}"
                )
                if status.get("last_error"):
                    print(f"   ⚠️ 異常明細：{status.get('last_error')}")
    except KeyboardInterrupt:
        print("\n🛑 排程服務已手動停止。")
