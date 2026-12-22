"""TickFlow K 线时间戳 → 北京交易日期（唯一口径，update_daily / tickflow_update 共用）。

2026-12-22 修复云端收盘刷新链路死锁：
  TickFlow 的 timestamp 是北京时间零点（= 前一日 16:00 UTC）。此前：
  - update_daily.py 用 `pd.Timestamp(t, unit="ms")` 取朴素 UTC 日期；
  - tickflow_update.py 用 `datetime.fromtimestamp(t/1000)`（依赖机器 TZ）。
  在 GitHub Actions（UTC）runner 上两者都会把 2026-12-21 的 K 线标成 2026-12-20，
  `update_daily` 探样判 TickFlow 滞后 → 回退腾讯降级源且只补池内 1 只 →
  其余 7400+ 只停在旧日期 → `universe_cal` 覆盖校验 0/20 拒绝推进 → 链 rc=1 →
  `保存数据缓存` 因 always() 把不完整缓存写回，次日复现。
  这里固定按 UTC+8 换算，与运行机器时区无关。
"""
from datetime import datetime, timedelta, timezone

_CST8 = timezone(timedelta(hours=8))


def ms_to_cst_date(t_ms):
    """毫秒时间戳 → 北京日期 YYYY-MM-DD（int/float/numpy 数值均可）。"""
    return datetime.fromtimestamp(int(t_ms) / 1000, tz=_CST8).strftime("%Y-%m-%d")
