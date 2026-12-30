"""Standards-only timezone resolution: IANA tzdb (RFC 6557) and ISO 8601 offsets."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone, tzinfo
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

_ISO_OFFSET_RE = re.compile(r"^(?:UTC|GMT)?([+-])(\d{1,2})(?::?(\d{2}))?$")


def local_timezone() -> tzinfo | None:
    """Return the system local timezone."""
    return datetime.now().astimezone().tzinfo


def resolve_timezone(tz_name: str | None) -> tzinfo | None:
    """Resolve system local, UTC/GMT/Z, ISO 8601 offset, or official IANA tzdb name."""
    if not tz_name or not tz_name.strip():
        return local_timezone()

    raw = tz_name.strip()
    upper = raw.upper()
    if upper in ("UTC", "GMT", "Z"):
        return timezone.utc

    match = _ISO_OFFSET_RE.match(upper)
    if match:
        sign, h_str, m_str = match.groups()
        hours = int(h_str)
        mins = int(m_str) if m_str is not None else 0
        total_min = hours * 60 + mins
        if hours > 14 or mins > 59 or total_min > 14 * 60:
            raise ValueError(f"invalid ISO 8601 UTC offset '{tz_name}'")
        if total_min == 0:
            return timezone.utc
        signed_min = total_min if sign == "+" else -total_min
        return timezone(timedelta(minutes=signed_min), name=f"UTC{sign}{hours:02d}:{mins:02d}")

    try:
        return ZoneInfo(raw)
    except ZoneInfoNotFoundError:
        if "/" not in raw:
            try:
                return ZoneInfo(upper)
            except ZoneInfoNotFoundError:
                pass
        raise ValueError(
            f"unknown timezone '{tz_name}'. Use an IANA name (CET, EET, Europe/Amsterdam) "
            f"or ISO 8601 offset (UTC+02:00, UTC-08:00)."
        ) from None


def format_tz_label(dt: datetime, is_utc: bool) -> str:
    """Format timezone header label without duplicating numeric UTC offsets."""
    if is_utc:
        return "UTC (+00:00)"
    tz_raw = dt.strftime("%z")
    tz_off = f"{tz_raw[:3]}:{tz_raw[3:]}" if len(tz_raw) == 5 else tz_raw
    name = dt.tzname() or tz_raw or "LOC"
    if tz_off and (name == f"UTC{tz_off}" or name == tz_off):
        return name
    return f"{name} ({tz_off})" if tz_off else name
