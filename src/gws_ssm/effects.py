"""Run an external call at most once per case, however often the surrounding work is retried.

A case save can be refused (someone else changed the case) after a call to Vector or Chat has
already succeeded; the retry would then repeat the call. Each such call goes through ``once``: its
result is written to the case's ledger as soon as it succeeds, and a retry reuses that result.

One gap remains: a crash between the call succeeding and the ledger write repeats the call.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from typing import Any, TypeVar

from gws_ssm.models.renewal_state import RenewalState

T = TypeVar("T")


class EffectNotRecorded(Exception):
    """The call succeeded but could not be written to the ledger, so a retry would repeat it."""


def json_safe(value: Any) -> Any:
    """What can be stored in the ledger: the JSON form of a result (and what a replay returns)."""
    return json.loads(json.dumps(value, default=str))


async def once(
    store: Any,
    state: RenewalState,
    key: str,
    call: Callable[[], Awaitable[T]],
    *,
    encode: Callable[[T], Any] = json_safe,
    decode: Callable[[Any], Any] = lambda v: v,
) -> tuple[Any, bool]:
    """``(result, performed)``: ``call`` is awaited only if ``key`` is not in the ledger yet."""
    if key in state.effects:
        return decode(state.effects[key]), False
    stored = encode(await call())          # a failing call leaves no entry, so it can be retried
    try:
        await store.record_effect(state, key, stored)
    except Exception as exc:
        raise EffectNotRecorded(key) from exc
    return decode(stored), True
