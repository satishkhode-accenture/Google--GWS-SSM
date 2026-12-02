"""The current UTC time as a naive datetime, as stored and compared throughout the app.

Replaces ``datetime.utcnow()`` (deprecated) without changing what it returns: stored timestamps and
the comparisons against them stay naive-UTC.
"""

from __future__ import annotations

from datetime import datetime, timezone


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)
