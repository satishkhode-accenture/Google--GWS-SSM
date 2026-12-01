"""The Reconciliation Agent must keep the contract dates the model returns.

Regression: the prompt asks for contract_start / contract_end, but they were never copied into the
baseline, so the contract term (used for pricing years and the quote) was always 12 months.
"""

from __future__ import annotations

import importlib
import json
import logging
import sys
import types
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import gws_ssm

SRC = Path(gws_ssm.__file__).parent


@pytest.fixture
def reconciliation(monkeypatch):
    for name in ("agents", "infra"):
        pkg = types.ModuleType(f"gws_ssm.{name}")
        pkg.__path__ = [str(SRC / name)]  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, f"gws_ssm.{name}", pkg)
    for name in ("google.adk", "google.adk.agents"):
        monkeypatch.setitem(sys.modules, name, types.ModuleType(name))
    sys.modules["google.adk.agents"].LlmAgent = lambda **kw: SimpleNamespace(**kw)
    monkeypatch.setitem(sys.modules, "gws_ssm.infra.bigquery", MagicMock())
    monkeypatch.delitem(sys.modules, "gws_ssm.agents.reconciliation", raising=False)

    module = importlib.import_module("gws_ssm.agents.reconciliation")

    def run(raw):
        reply = raw if isinstance(raw, str) else json.dumps(raw)

        async def run_agent(agent, prompt):
            return reply

        module.run_agent = run_agent
        agent = module.ReconciliationAgent.__new__(module.ReconciliationAgent)
        agent._agent = object()

        async def log(**kw): ...

        agent._audit = SimpleNamespace(log=log)
        return agent.reconcile("c1", {}, {}, {})

    return run


async def test_contract_dates_are_kept(reconciliation):
    b = await reconciliation({
        "domain": "acme.com", "subscription_id": "SUB-1",
        "contract_start": "2025-01-01", "contract_end": "2027-01-01",
    })
    assert b.contract_start == datetime(2025, 1, 1)
    assert b.contract_end == datetime(2027, 1, 1)
    assert b.term_months == 24  # was always 12 before the fix


async def test_full_iso_timestamps_are_accepted(reconciliation):
    b = await reconciliation({"domain": "a.com", "contract_start": "2025-01-01T00:00:00",
                              "contract_end": "2025-12-31T23:59:59"})
    assert b.contract_end == datetime(2025, 12, 31, 23, 59, 59)


@pytest.mark.parametrize("bad", [None, "", "   ", "soon", "2025-13-40", 20250101, ["2025-01-01"]])
async def test_missing_or_unreadable_dates_become_unknown_not_a_crash(reconciliation, bad, caplog):
    with caplog.at_level(logging.WARNING):
        b = await reconciliation({"domain": "a.com", "contract_start": bad, "contract_end": bad})
    assert b.contract_start is None and b.contract_end is None
    assert b.term_months == 12


async def test_other_fields_and_conflicts_are_unchanged(reconciliation):
    b = await reconciliation({
        "domain": "a.com", "plan": "Business Plus", "channel": "reseller", "partner_margin": 8,
        "discounts": {"GWS-BS": 20}, "source_conflicts": ["plan: Admin says A, Oreo says B"],
    })
    assert (b.plan, b.partner_margin, b.discounts) == ("Business Plus", 8, {"GWS-BS": 20})
    assert b.channel.value == "reseller"
    assert b.source_conflicts == ["plan: Admin says A, Oreo says B"]
    assert b.sources == ["google_admin", "oreo", "cloud_orders_reporting"]


async def test_fenced_json_is_accepted(reconciliation):
    fenced = "```json\n" + json.dumps({"domain": "a.com", "plan": "Business Plus"}) + "\n```"
    b = await reconciliation(fenced)
    assert b.plan == "Business Plus"


@pytest.mark.parametrize("reply", ["", "I could not reconcile these.", "[1, 2, 3]"])
async def test_an_unreadable_answer_raises_instead_of_building_an_empty_baseline(reconciliation, reply):
    # The orchestrator turns the exception into a visible ERROR state. Previously `{}` produced a
    # baseline with no domain and no data that later stages quietly built on.
    from gws_ssm.llm import LlmOutputError

    with pytest.raises(LlmOutputError):
        await reconciliation(reply)
