"""DeepSeek 官方人民币模型费率。第三方端点的计价由调用者单独处理。"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from urllib.parse import urlsplit

from .cost import Prices

BEIJING = timezone(timedelta(hours=8))
# 价格及旧模型别名：https://api-docs.deepseek.com/zh-cn/quick_start/pricing/
# 生效日期：https://api-docs.deepseek.com/zh-cn/updates/
_PEAK: dict[str, Prices] = {
    "flash": {"inputHit": .04, "inputMiss": 2, "output": 8},
    "pro": {"inputHit": .30, "inputMiss": 9, "output": 27},
}
_EFFECTIVE = {
    "flash": datetime(2026, 9, 10, 12, tzinfo=BEIJING),
    "pro": datetime(2026, 8, 17, tzinfo=BEIJING),
}
_FAMILIES = {
    "deepseek-flash": "flash", "deepseek-v4-flash": "flash", "deepseek-v4-flash-vision-exp": "flash",
    "deepseek-v4.1-flash": "flash", "deepseek-v4.1-flash-1017": "flash",
    "deepseek-v4-pro": "pro", "deepseek-v4-pro-0813": "pro",
}
# 国务院办公厅公布的放假日期。DeepSeek 单列周末全天闲时，即使调休上班也按周末处理。
# https://www.gov.cn/zhengce/zhengceku/202511/content_7047091.htm
# https://www.gov.cn/zhengce/content/202611/content_7085101.htm
_HOLIDAYS = {
    2026: ((101, 103), (215, 223), (404, 406), (501, 505), (619, 621), (925, 927), (1001, 1007)),
    2027: ((101, 103), (205, 213), (403, 405), (501, 505), (609, 609), (915, 915), (1001, 1007)),
}


def is_official(base_url: str) -> bool:
    try:
        url = urlsplit(base_url)
        return (url.scheme == "https" and url.hostname == "api.deepseek.com" and url.port in (None, 443)
                and url.username is None and not url.query and not url.fragment
                and url.path.rstrip("/") in {"", "/v1", "/beta", "/anthropic", "/anthropic/v1"})
    except ValueError:
        return False


def model_family(model: str) -> str | None:
    return _FAMILIES.get(model.lower())


def _peak_day(day: date) -> bool:
    month_day = day.month * 100 + day.day
    return day.weekday() < 5 and not any(lo <= month_day <= hi for lo, hi in _HOLIDAYS[day.year])


def official_prices(family: str | None, started: int, finished: int,
                    server_time: int | None) -> tuple[str, Prices | None]:
    """检查整个请求是否落在同一费率。官方尚未公布跨峰谷请求的扣费取时规则。"""
    if family not in _PEAK or family is None:
        return "unknown-model", None
    if finished < started or (server_time is not None and type(server_time) is not int):
        return "unknown-time", None
    stamps = (started, finished) if server_time is None else (started, finished, server_time)
    try:
        begin = datetime.fromtimestamp(min(stamps), BEIJING)
        end = datetime.fromtimestamp(max(stamps), BEIJING)
    except (OSError, OverflowError, ValueError):
        return "unknown-time", None
    if begin < _EFFECTIVE[family] or begin.year not in _HOLIDAYS or end.year not in _HOLIDAYS:
        return "unknown-time", None

    day = begin.date()
    while day <= end.date():
        if _peak_day(day):
            for opening, closing in ((9, 12), (14, 18)):
                peak_start = datetime.combine(day, time(opening), BEIJING)
                peak_end = datetime.combine(day, time(closing), BEIJING)
                if peak_start <= begin <= end < peak_end:
                    return "official-peak", _PEAK[family]
                if begin < peak_end and end >= peak_start:
                    return "unknown-time", None
        day += timedelta(days=1)
    peak = _PEAK[family]
    return "official-offpeak", {
        "inputHit": peak["inputHit"] / 2, "inputMiss": peak["inputMiss"] / 2, "output": peak["output"] / 2,
    }
