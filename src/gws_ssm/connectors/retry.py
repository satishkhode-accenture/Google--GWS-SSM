"""Retry policies for the HTTP connectors.

The old blanket ``@retry`` retried *any* exception three times, including a 404 or 422 that can never
succeed, and it re-sent POSTs after a timeout or 5xx, which may already have been carried out, so a
lost response could create a second quote or opportunity.

  retry_reads   safe to repeat: network errors, timeouts, 429 and 5xx.
  retry_writes  creating or submitting something: only when the request provably never arrived
                (could not connect) or the server said "slow down" (429). Anything else is raised so
                the caller (and the analyst) decides, instead of silently repeating it.

Both give up after three attempts and re-raise the original error.
"""

from __future__ import annotations

import httpx
from tenacity import retry, retry_if_exception, stop_after_attempt, wait_exponential

_wait = wait_exponential(min=1, max=10)
WAIT = _wait                      # replaced in tests so they don't sleep


def _backoff(retry_state):
    return WAIT(retry_state)


def _status(exc: BaseException) -> int | None:
    return exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None


def _is_transient(exc: BaseException) -> bool:
    return isinstance(exc, httpx.TransportError) or _status(exc) in {429, 500, 502, 503, 504}


def _never_arrived(exc: BaseException) -> bool:
    return isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout)) or _status(exc) == 429


def retry_reads():
    return retry(retry=retry_if_exception(_is_transient), stop=stop_after_attempt(3), wait=_backoff, reraise=True)


def retry_writes():
    return retry(retry=retry_if_exception(_never_arrived), stop=stop_after_attempt(3), wait=_backoff, reraise=True)
