"""TIM-10: one canonical text form for stored times.

The adapters store timestamps as ISO-8601 text so SQLite and PostgreSQL keep
identical value formats. That only works if every write uses the same rendering:
"2026-01-01T09:00:00+00:00" and "2026-01-01T14:30:00+05:30" are the same instant
but sort differently as text, which would break timer ordering (TIM-12) and the
due_at comparison in claim_due.

So every timestamp goes through utc_text() on the way in. It:
  * requires an aware datetime (TIM-10: all times are UTC)
  * converts to UTC
  * renders with a fixed-width, lexicographically sortable format
"""

from __future__ import annotations

from datetime import datetime, timezone


def utc_text(value: datetime) -> str:
    """A UTC datetime as sortable ISO-8601 text.

    >>> utc_text(datetime(2026, 1, 1, 9, 0, tzinfo=timezone.utc))
    '2026-01-01T09:00:00.000000+00:00'
    """
    if not isinstance(value, datetime):
        raise TypeError(f"expected a datetime, got {type(value).__name__}")
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("naive datetime: TIM-10 requires every stored time to be UTC")
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds")


def parse_text(value: object) -> datetime | None:
    """The inverse of utc_text, tolerant of older rows and of datetime passthrough.

    Returns None for a NULL column: the adapters read nullable timestamp columns
    (published_at, claimed_at, completed_at, ...) through this same helper.
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    text = str(value)
    # a trailing Z is valid ISO-8601 but datetime.fromisoformat on 3.11 wants +00:00
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def utc_text_or_none(value: datetime | None) -> str | None:
    return None if value is None else utc_text(value)
