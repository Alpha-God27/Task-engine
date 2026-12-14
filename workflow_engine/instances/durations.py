"""TIM-01 / VAL-13: parsing ISO 8601 durations into a timedelta.

validation already checks the *shape* (VAL-13). This turns the string into time.

Supported, matching what validation accepts:
    P1D  PT1H  PT30M  PT45S  P1W  P1DT2H30M   P1Y  P1M

Years and months are calendar units, not fixed lengths, so they are converted
with the conventional averages (365.25 days, 30.44 days). A timer that needs
exact calendar arithmetic is TIM-14 ("business calendar"), which is [later].
"""

from __future__ import annotations

import re
from datetime import timedelta

_WEEK = re.compile(r"^P(?P<weeks>\d+(?:\.\d+)?)W$")

_STANDARD = re.compile(
    r"^P"
    r"(?:(?P<years>\d+(?:\.\d+)?)Y)?"
    r"(?:(?P<months>\d+(?:\.\d+)?)M)?"
    r"(?:(?P<days>\d+(?:\.\d+)?)D)?"
    r"(?:T"
    r"(?:(?P<hours>\d+(?:\.\d+)?)H)?"
    r"(?:(?P<minutes>\d+(?:\.\d+)?)M)?"
    r"(?:(?P<seconds>\d+(?:\.\d+)?)S)?"
    r")?$"
)

_DAYS_PER_YEAR = 365.25
_DAYS_PER_MONTH = 30.44

#: TIM-01: the longest duration that can be added to a datetime without
#: overflowing it. A duration past this is well-formed ISO-8601 but unusable, so
#: it is refused here with a clear message rather than blowing up at `now + delta`.
MAX_DURATION = timedelta(days=365 * 9999 - 2)


class DurationError(ValueError):
    """The string is not a duration this engine can turn into time."""


def parse_duration(value: str) -> timedelta:
    """TIM-01: 'PT1H' -> timedelta(hours=1). Raises DurationError otherwise."""
    if not isinstance(value, str):
        raise DurationError(f"a duration must be a string, got {type(value).__name__}")
    text = value.strip()
    if not text:
        raise DurationError("a duration must not be empty")

    week = _WEEK.match(text)
    if week:
        weeks = float(week.group("weeks"))
        if weeks <= 0:
            raise DurationError(f"duration '{value}' must be positive")
        return timedelta(weeks=weeks)

    match = _STANDARD.match(text)
    if not match:
        raise DurationError(f"'{value}' is not an ISO 8601 duration (e.g. 'PT1H', 'P1D')")

    if "T" in text:
        time_part = text.split("T", 1)[1]
        if not time_part:
            raise DurationError(f"'{value}' has a 'T' with no time components")

    parts = match.groupdict()
    if not any(parts.values()):
        raise DurationError(f"'{value}' has no duration components")

    total = timedelta(0)
    for key, value_text in parts.items():
        if value_text is None:
            continue
        amount = float(value_text)
        total += _component(key, amount)

    if total <= timedelta(0):
        raise DurationError(f"duration '{value}' must be positive")
    if total > MAX_DURATION:
        raise DurationError(
            f"duration '{value}' is too long to schedule: it exceeds the maximum "
            f"of {MAX_DURATION.days} days"
        )
    return total


def _component(name: str, amount: float) -> timedelta:
    if name == "years":
        return timedelta(days=amount * _DAYS_PER_YEAR)
    if name == "months":
        return timedelta(days=amount * _DAYS_PER_MONTH)
    if name == "days":
        return timedelta(days=amount)
    if name == "hours":
        return timedelta(hours=amount)
    if name == "minutes":
        return timedelta(minutes=amount)
    if name == "seconds":
        return timedelta(seconds=amount)
    raise DurationError(f"unknown duration component '{name}'")
