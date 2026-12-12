"""Shared parsing helpers for upstream API payloads."""

import math
from typing import Any


def optional_float(value: Any) -> float | None:
    """Parse a value as float, returning None for missing, invalid, or non-finite values.

    NaN/inf would break JSON serialization and silently defeat numeric filters
    (nan >= x is always False), so they are treated as invalid input. Booleans
    are rejected too: float(True) is 1.0, so a JSON true in a numeric upstream
    field would silently become 1.0 instead of being treated as malformed.
    Underscores are rejected for the same reason: float("1_0") is 10.0, so an
    underscore in a numeric upstream field would silently parse as a
    measurement instead of being treated as malformed input.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, str) and "_" in value:
        return None
    try:
        result = float(value) if value not in (None, "") else None
    except (TypeError, ValueError, OverflowError):
        # A huge int (10**400) raises OverflowError on float(), not
        # ValueError: an upstream field holding one used to fail the
        # whole record instead of reading as "no data", like the NaN/inf
        # and garbage-string cases already do.
        return None
    if result is not None and not math.isfinite(result):
        return None
    return result


def optional_non_negative_float(value: Any) -> float | None:
    """Parse a value as a float that cannot be negative, else None.

    Lengths, speeds, and distances are magnitudes: a negative diameter,
    velocity, or miss distance from upstream is not a measurement, it is
    bad data. It reads as "no data" here, the way optional_float already
    treats NaN, inf, and garbage strings — the record survives, just
    without that one number.
    """
    result = optional_float(value)
    return result if result is None or result >= 0 else None


def optional_str(value: Any) -> str | None:
    """Return ``value`` when it is a string, else None.

    Upstream string fields sometimes arrive as null or a stray scalar; passing
    those into a pydantic ``str`` field raises ValidationError (a ValueError,
    which the API layer treats as an upstream failure) and drops the entire
    feed for one malformed record. Treating them as absent keeps the record
    alive instead.
    """
    return value if isinstance(value, str) else None
