"""Time zones that never raise, and how long ago something was.

Python reads zones from the operating system. Windows has no such database and small containers often lack it, and a zone
typed by hand can be wrong. A bad zone must not take a page down, so `zone()` falls back to UTC.
"""
from __future__ import annotations

import datetime as dt
import functools
import os
import sys
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

UTC = dt.UTC
AOE = dt.timezone(dt.timedelta(hours=-12), "AoE")          # "Anywhere on Earth": a date ends when it ends in the last place

# Windows names its zones differently. The common ones; anything else falls back to UTC and can be set in the settings.
_WINDOWS = {
    "Dateline Standard Time": "Etc/GMT+12", "Hawaiian Standard Time": "Pacific/Honolulu",
    "Alaskan Standard Time": "America/Anchorage", "Pacific Standard Time": "America/Los_Angeles",
    "Mountain Standard Time": "America/Denver", "US Mountain Standard Time": "America/Phoenix",
    "Central Standard Time": "America/Chicago", "Eastern Standard Time": "America/New_York",
    "Atlantic Standard Time": "America/Halifax", "E. South America Standard Time": "America/Sao_Paulo",
    "Argentina Standard Time": "America/Buenos_Aires", "SA Pacific Standard Time": "America/Bogota",
    "Pacific SA Standard Time": "America/Santiago", "UTC": "UTC", "GMT Standard Time": "Europe/London",
    "Greenwich Standard Time": "Atlantic/Reykjavik", "W. Europe Standard Time": "Europe/Berlin",
    "Romance Standard Time": "Europe/Paris", "Central Europe Standard Time": "Europe/Budapest",
    "Central European Standard Time": "Europe/Warsaw", "GTB Standard Time": "Europe/Bucharest",
    "FLE Standard Time": "Europe/Kiev", "E. Europe Standard Time": "Europe/Chisinau",
    "Israel Standard Time": "Asia/Jerusalem", "Egypt Standard Time": "Africa/Cairo",
    "South Africa Standard Time": "Africa/Johannesburg", "W. Central Africa Standard Time": "Africa/Lagos",
    "E. Africa Standard Time": "Africa/Nairobi", "Turkey Standard Time": "Europe/Istanbul",
    "Russian Standard Time": "Europe/Moscow", "Arab Standard Time": "Asia/Riyadh", "Arabian Standard Time": "Asia/Dubai",
    "Iran Standard Time": "Asia/Tehran", "Pakistan Standard Time": "Asia/Karachi", "India Standard Time": "Asia/Kolkata",
    "Bangladesh Standard Time": "Asia/Dhaka", "SE Asia Standard Time": "Asia/Bangkok", "China Standard Time": "Asia/Shanghai",
    "Singapore Standard Time": "Asia/Singapore", "Taipei Standard Time": "Asia/Taipei",
    "W. Australia Standard Time": "Australia/Perth", "Tokyo Standard Time": "Asia/Tokyo", "Korea Standard Time": "Asia/Seoul",
    "AUS Eastern Standard Time": "Australia/Sydney", "E. Australia Standard Time": "Australia/Brisbane",
    "New Zealand Standard Time": "Pacific/Auckland",
}


def is_zone(name: object) -> bool:
    """True for a zone this computer knows, e.g. 'Europe/Paris'."""
    if not isinstance(name, str) or not name.strip():
        return False
    if name == "UTC":
        return True
    try:
        ZoneInfo(name)
    except Exception:  # noqa: BLE001  (unknown key, no database, bad path: all mean "not usable")
        return False
    return True


def zone(name: str | None) -> dt.tzinfo:
    """The zone called `name`, or UTC when this computer does not know it."""
    if name and name != "UTC" and is_zone(name):
        return ZoneInfo(name)
    return UTC


def _windows_zone() -> str:
    import winreg  # type: ignore[import-not-found]
    key = r"SYSTEM\CurrentControlSet\Control\TimeZoneInformation"
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, key) as handle:  # type: ignore[attr-defined]
        name = winreg.QueryValueEx(handle, "TimeZoneKeyName")[0]    # type: ignore[attr-defined]
    return _WINDOWS.get(str(name).split("\0")[0], "")


def _unix_zone() -> str:
    link = Path("/etc/localtime")
    if link.is_symlink():
        parts = os.path.realpath(link).split("zoneinfo/")
        if len(parts) > 1:
            return parts[-1].removeprefix("posix/").removeprefix("right/")
    try:
        return Path("/etc/timezone").read_text(encoding="utf-8").strip()
    except OSError:
        return ""


@functools.lru_cache(maxsize=1)
def system_zone() -> str:
    """The name of this computer's zone, or 'UTC' when it cannot be found out."""
    candidates = [os.environ.get("TZ", "").lstrip(":")]
    try:
        candidates.append(_windows_zone() if sys.platform == "win32" else _unix_zone())
    except OSError:
        pass
    return next((name for name in candidates if is_zone(name)), "UTC")


def ago(value: Any, now: dt.datetime | None = None) -> str:
    """'5 min ago' for a moment (a datetime, or ISO text; without a zone it is UTC); after a week the day: 'on Dec 3'.
    '' for anything that is no moment."""
    try:
        when = value if isinstance(value, dt.datetime) else dt.datetime.fromisoformat(str(value))
    except ValueError:
        return ""
    when = when if when.tzinfo else when.replace(tzinfo=UTC)
    now = now or dt.datetime.now(when.tzinfo)
    minutes = int((now - when).total_seconds() // 60)
    if minutes < 1:                             # also a clock that is a little ahead
        return "just now"
    if minutes < 60:
        return f"{minutes} min ago"
    count, unit = (minutes // 60, "hour") if minutes < 24 * 60 else (minutes // (24 * 60), "day")
    if unit == "day" and count >= 7:
        return f"on {when:%b} {when.day}" + (f", {when.year}" if when.year != now.year else "")
    return f"{count} {unit}{'s' if count != 1 else ''} ago"
