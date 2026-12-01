"""The two opportunity lookups in the Vector connector ask different questions."""

from __future__ import annotations

import importlib
import sys
import types
from pathlib import Path

import httpx
import pytest

import gws_ssm

SRC = Path(gws_ssm.__file__).parent


@pytest.fixture
def vector(monkeypatch):
    pkg = types.ModuleType("gws_ssm.infra")
    pkg.__path__ = [str(SRC / "infra")]  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "gws_ssm.infra", pkg)
    secret = types.ModuleType("gws_ssm.infra.secret_manager")

    async def get_secret(name):
        return "test-key"

    secret.get_secret = get_secret
    monkeypatch.setitem(sys.modules, "gws_ssm.infra.secret_manager", secret)
    monkeypatch.delitem(sys.modules, "gws_ssm.connectors.vector", raising=False)
    module = importlib.import_module("gws_ssm.connectors.vector")
    requests: list[httpx.Request] = []

    def build(payload=None):
        def handler(request):
            requests.append(request)
            return httpx.Response(200, json=payload if payload is not None else {"opportunities": [{"id": "O1"}]})

        connector = module.VectorConnector()
        connector._client = httpx.AsyncClient(base_url="https://vector.test/v1", transport=httpx.MockTransport(handler))
        return connector

    return build, requests


async def test_closed_deals_are_looked_up_by_domain_and_stage_with_no_forward_window(vector):
    build, requests = vector
    deals = await build().list_closed_deals("acme.com")

    (req,) = requests
    assert req.url.path == "/v1/opportunities"
    assert dict(req.url.params) == {"domain": "acme.com", "stage": "4"}
    assert "end_within_days" not in req.url.params       # that filter looks forward; closed deals are in the past
    assert "type" not in req.url.params                  # a past new-business deal names the same entity
    assert deals == [{"id": "O1"}]


async def test_another_stage_can_be_asked_for(vector):
    build, requests = vector
    await build().list_closed_deals("acme.com", stage="3")
    assert requests[0].url.params["stage"] == "3"


@pytest.mark.parametrize("payload", [{}, {"opportunities": []}])
async def test_no_deals_is_an_empty_list(vector, payload):
    build, _ = vector
    assert await build(payload).list_closed_deals("acme.com") == []


async def test_the_scanners_forward_looking_query_is_unchanged(vector):
    # The scanner needs cases whose contract ends within N days, still at stages 0-2.
    build, requests = vector
    await build().list_renewal_opportunities(window_days=60)

    assert dict(requests[0].url.params) == {"type": "renewal", "end_within_days": "60", "stage": "0,1,2"}
