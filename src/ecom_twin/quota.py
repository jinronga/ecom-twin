"""额度用完：从底座的报错里读出几点恢复，到点再接着跑（对照数字分身 task-retry）。

认得的写法：
- Claude Code：You've hit your session limit · resets 8pm (Asia/Shanghai) / resets Mon 12:00am /
  resets Oct 18 at 10am (Asia/Singapore)；旧版 Claude AI usage limit reached|1760000000
- Codex：You've hit your usage limit. ... try again at 3:05 PM / try again in 2 days 3 hours 5 minutes
认出是额度用完但读不出时间的，过一小时再试。
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

HIT = re.compile(r"(hit your [\w\s.-]{0,30}limit|usage limit (has been )?reached|out of (extra )?usage)", re.I)
NOTICE = re.compile(r"\s*(You've hit your|You have hit your|Claude AI usage limit|You're out of)", re.I)
EPOCH = re.compile(r"limit reached\|(\d{10})\b")
IN = re.compile(r"\bin ((?:\d+\s*(?:days?|hours?|hrs?|minutes?|mins?)[,\s]*(?:and\s+)?)+)", re.I)
UNIT = re.compile(r"(\d+)\s*(d|h|m)", re.I)
AT = re.compile(
    r"(?:resets?|try again)\s+(?:at\s+)?"
    r"(?:(?P<month>jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+(?P<day>\d{1,2})(?:st|nd|rd|th)?,?\s+(?:\d{4},?\s+)?(?:at\s+)?"
    r"|(?P<week>mon|tue|wed|thu|fri|sat|sun)[a-z]*\.?,?\s+(?:at\s+)?)?"
    r"(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?\s*(?P<half>am|pm)?(?:\s*\((?P<zone>[A-Za-z_+\-/0-9]+)\))?", re.I)
MONTHS = "jan feb mar apr may jun jul aug sep oct nov dec".split()
WEEK = "mon tue wed thu fri sat sun".split()

UNKNOWN_WAIT = timedelta(hours=1)
SLACK = timedelta(minutes=1)          # 恢复的那一刻先别抢，晚一分钟再跑
MAX_WAIT = timedelta(days=8)          # 周额度最长七天，算出来更久的多半是读错了
MAX_DEFERS = 5                        # 同一个任务连着被额度挡这么多次就不再自动等，交给人看


def resume_at(message: str, now: datetime | None = None) -> datetime | None:
    """不是额度用完返回 None；是的话返回什么时候接着跑（UTC）。"""
    text = message or ""
    if not HIT.search(text):
        return None
    now = now or datetime.now(timezone.utc)
    when = _parse(text, now)
    if when is None or not now < when <= now + MAX_WAIT:
        when = now + UNKNOWN_WAIT
    return (when + SLACK).astimezone(timezone.utc)


def is_notice(text: str) -> bool:
    """整段回复就是一句额度提示（有的版本不报错，直接当回复打出来），不是汇报里碰巧提到。"""
    return bool(NOTICE.match(text or "")) and len(text) < 300


def _parse(text: str, now: datetime) -> datetime | None:
    if m := EPOCH.search(text):
        return datetime.fromtimestamp(int(m.group(1)), tz=timezone.utc)
    if m := IN.search(text):
        spans = {"d": "days", "h": "hours", "m": "minutes"}
        return now + sum((timedelta(**{spans[u.lower()]: int(n)}) for n, u in UNIT.findall(m.group(1))), timedelta())
    m = AT.search(text)
    if not m:
        return None
    try:
        zone = ZoneInfo(m["zone"]) if m["zone"] else None
    except (ZoneInfoNotFoundError, ValueError):
        zone = None
    local = now.astimezone(zone)      # 没写时区就是这台电脑的时区
    hour, minute = int(m["hour"]), int(m["minute"] or 0)
    if hour > (12 if m["half"] else 23):
        return None
    if m["half"]:
        hour = hour % 12 + (12 if m["half"].lower() == "pm" else 0)
    try:
        when = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if m["month"]:
            when = when.replace(month=MONTHS.index(m["month"].lower()) + 1, day=int(m["day"]))
            if when < local - timedelta(days=180):      # 12 月底报的「Jan 2」是明年
                when = when.replace(year=when.year + 1)
        elif m["week"]:
            when += timedelta(days=(WEEK.index(m["week"].lower()) - when.weekday()) % 7)
            if when <= local:
                when += timedelta(days=7)
        elif when <= local:
            when += timedelta(days=1)
    except ValueError:
        return None
    return when


def spoken(when: datetime, now: datetime | None = None) -> str:
    """给人看的时间，按这台电脑的时区：「今天 20:01」「明天 00:01」「12-29 10:01」。"""
    local, today = when.astimezone(), (now or datetime.now(timezone.utc)).astimezone().date()
    days = (local.date() - today).days
    return {0: "今天 ", 1: "明天 "}.get(days, local.strftime("%m-%d ")) + local.strftime("%H:%M")
