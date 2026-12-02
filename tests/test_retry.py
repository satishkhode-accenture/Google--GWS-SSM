"""Retries: repeat what is safe to repeat, never re-send a create or submit that may have gone through.

Regression: every connector call was retried three times on *any* error, so a 404 was retried
pointlessly and a POST whose response was lost (timeout, 502) was sent again, which can create a
second quote, opportunity or agreement in Vector.
"""

from __future__ import annotations

import importlib
import sys
import types
from pathlib import Path

import httpx
import pytest
from tenacity import wait_none

import gws_ssm

SRC = Path(gws_ssm.__file__).parent


@pytest.fixture
def vector(monkeypatch):
    for name in ("infra", "connectors"):
        pkg = types.ModuleType(f"gws_ssm.{name}")
        pkg.__path__ = [str(SRC / name)]  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, f"gws_ssm.{name}", pkg)
    secret = types.ModuleType("gws_ssm.infra.secret_manager")

    async def get_secret(name):
        return "k"

    secret.get_secret = get_secret
    monkeypatch.setitem(sys.modules, "gws_ssm.infra.secret_manager", secret)
    monkeypatch.delitem(sys.modules, "gws_ssm.connectors.vector", raising=False)
    monkeypatch.setattr(importlib.import_module("gws_ssm.connectors.retry"), "WAIT", wait_none())
    module = importlib.import_module("gws_ssm.connectors.vector")

    def build(*responses):
        """Answers with each response (or raises it, if it is an exception) in turn."""
        queue, calls = list(responses), []

        def handler(request):
            calls.append(request)
            r = queue.pop(0) if len(queue) > 1 else queue[0]
            if isinstance(r, Exception):
                raise r
            return r

        c = module.VectorConnector()
        c._client = httpx.AsyncClient(base_url="https://v.test", transport=httpx.MockTransport(handler))
        return c, calls

    return build


def ok(body=None): return httpx.Response(200, json=body or {"id": "X", "opportunities": [], "entitlements": []})
def status(code): return httpx.Response(code, json={})


# ── reads ────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("failure", [status(503), status(429), status(500), httpx.ReadTimeout("slow")])
async def test_a_read_is_retried_after_a_transient_failure(vector, failure):
    c, calls = vector(failure, ok())
    assert await c.get_opportunity("O1") == {"id": "X", "opportunities": [], "entitlements": []}
    assert len(calls) == 2


@pytest.mark.parametrize("code", [400, 401, 403, 404, 422])
async def test_a_read_that_can_never_succeed_is_not_retried(vector, code):
    c, calls = vector(status(code))
    with pytest.raises(httpx.HTTPStatusError) as e:
        await c.get_opportunity("O1")
    assert e.value.response.status_code == code and len(calls) == 1


async def test_a_read_gives_up_after_three_attempts_with_the_original_error(vector):
    c, calls = vector(status(503))
    with pytest.raises(httpx.HTTPStatusError):         # not a tenacity RetryError
        await c.get_opportunity("O1")
    assert len(calls) == 3


# ── writes ───────────────────────────────────────────────────────────────────

WRITES = [
    lambda c: c.create_opportunity({"a": 1}),
    lambda c: c.create_quote("O1", {"a": 1}),
    lambda c: c.submit_quote("Q1", "why"),
    lambda c: c.create_legal_agreement("Q1", {"a": 1}),
]


@pytest.mark.parametrize("call", WRITES)
@pytest.mark.parametrize("failure", [httpx.ReadTimeout("lost"), status(502), status(503), status(500),
                                     httpx.RemoteProtocolError("dropped")])
async def test_a_create_or_submit_is_not_sent_again_when_it_may_have_gone_through(vector, call, failure):
    c, calls = vector(failure, ok())
    with pytest.raises((httpx.HTTPError, httpx.TransportError)):
        await call(c)
    assert len(calls) == 1


@pytest.mark.parametrize("call", WRITES)
@pytest.mark.parametrize("failure", [httpx.ConnectError("refused"), httpx.ConnectTimeout("no route"), status(429)])
async def test_a_create_or_submit_is_retried_when_it_provably_never_arrived(vector, call, failure):
    c, calls = vector(failure, ok())
    await call(c)
    assert len(calls) == 2
