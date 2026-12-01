"""Entity resolver: which past deals it reasons over, and how far the model's answer is trusted.

Regression: the resolver asked Vector for ``list_renewal_opportunities``, which looks forward
(contract ends within N days) and is fixed to stages 0-2, then kept only stage-"4" deals. It could
therefore never see a closed deal: the model was always given an empty list and the analyst was
never offered a candidate.
"""

from __future__ import annotations

import importlib
import sys
import types
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import gws_ssm

SRC = Path(gws_ssm.__file__).parent
TODAY = date(2026, 12, 1)


def deal(entity="LE1", contact="C1", *, days_ago=100, stage="4", domain="acme.com", **extra):
    d = {"domain": domain, "stage": stage, "legal_entity_id": entity, "legal_entity_name": f"{entity} Inc",
         "contact_id": contact, "contact_name": f"Name {contact}", "billing_account_id": f"BA-{entity}",
         "ppid": f"PP-{entity}", "close_date": (TODAY - timedelta(days=days_ago)).isoformat()}
    return {**d, **extra}


@pytest.fixture
def resolver_module(monkeypatch):
    for name in ("agents", "connectors", "infra"):
        pkg = types.ModuleType(f"gws_ssm.{name}")
        pkg.__path__ = [str(SRC / name)]  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, f"gws_ssm.{name}", pkg)
    for name in ("gws_ssm.connectors.vector", "gws_ssm.infra.bigquery"):
        monkeypatch.setitem(sys.modules, name, MagicMock())
    for name in ("google.adk", "google.adk.agents"):
        monkeypatch.setitem(sys.modules, name, types.ModuleType(name))
    sys.modules["google.adk.agents"].LlmAgent = lambda **kw: SimpleNamespace(**kw)
    monkeypatch.delitem(sys.modules, "gws_ssm.agents.entity_resolver", raising=False)
    return importlib.import_module("gws_ssm.agents.entity_resolver")


# ── recent_closed_deals ──────────────────────────────────────────────────────

def test_only_this_domains_closed_deals_are_kept(resolver_module):
    deals = [deal("LE1"), deal("LE2", stage="2"), deal("LE3", domain="other.com"), "junk", None, 5]
    kept = resolver_module.recent_closed_deals(deals, "acme.com", TODAY)
    assert [d["legal_entity_id"] for d in kept] == ["LE1"]


@pytest.mark.parametrize("stage", ["4", 4])
def test_the_stage_may_arrive_as_text_or_a_number(resolver_module, stage):
    assert len(resolver_module.recent_closed_deals([deal(stage=stage)], "acme.com", TODAY)) == 1


def test_deals_older_than_the_window_are_dropped_and_the_edge_is_inclusive(resolver_module):
    deals = [deal("NEW", days_ago=10), deal("EDGE", days_ago=730), deal("OLD", days_ago=731)]
    kept = resolver_module.recent_closed_deals(deals, "acme.com", TODAY)
    assert [d["legal_entity_id"] for d in kept] == ["NEW", "EDGE"]


def test_a_deal_with_no_readable_date_is_kept_and_sorted_last(resolver_module):
    deals = [deal("NODATE", close_date=None), deal("BAD", close_date="sometime"), deal("NEW", days_ago=5),
             deal("OLDER", days_ago=300)]
    kept = resolver_module.recent_closed_deals(deals, "acme.com", TODAY)
    assert [d["legal_entity_id"] for d in kept][:2] == ["NEW", "OLDER"]
    assert {d["legal_entity_id"] for d in kept[2:]} == {"NODATE", "BAD"}


def test_timestamps_are_read_by_their_date_part(resolver_module):
    kept = resolver_module.recent_closed_deals([deal(close_date="2026-11-30T09:30:00Z")], "acme.com", TODAY)
    assert len(kept) == 1


# ── candidates_from_deals ────────────────────────────────────────────────────

def test_candidates_are_one_per_entity_and_contact_newest_first(resolver_module):
    deals = [deal("LE1", "C1", days_ago=10), deal("LE1", "C1", days_ago=200),
             deal("LE1", "C2", days_ago=50), deal("LE2", "C3", days_ago=5)]
    deals = resolver_module.recent_closed_deals(deals, "acme.com", TODAY)
    out = resolver_module.candidates_from_deals(deals)

    assert [(c["legal_entity_id"], c["contact_id"]) for c in out] == [("LE2", "C3"), ("LE1", "C1"), ("LE1", "C2")]
    assert set(out[0]) == {"legal_entity_id", "legal_entity_name", "contact_id", "contact_name",
                           "billing_account_id", "ppid", "close_date"}      # nothing else leaks from the deal


def test_empty_fields_are_left_out_of_a_candidate(resolver_module):
    (c,) = resolver_module.candidates_from_deals([deal(contact_name=None, ppid="")])
    assert "contact_name" not in c and "ppid" not in c and c["legal_entity_id"] == "LE1"


# ── ground_resolution ────────────────────────────────────────────────────────

def test_a_proposal_that_matches_a_real_deal_is_trusted(resolver_module):
    deals = [deal("LE1", "C1")]
    model = {"auto_resolved": True, "legal_entity_id": "LE1", "contact_id": "C1", "reasoning": "only one"}
    assert resolver_module.ground_resolution(model, deals) == model


@pytest.mark.parametrize("model", [
    {"auto_resolved": True, "legal_entity_id": "INVENTED", "contact_id": "C1"},
    {"auto_resolved": True, "legal_entity_id": "LE1", "contact_id": "INVENTED"},
    {"auto_resolved": True, "legal_entity_id": "LE1"},
    {"auto_resolved": True},
    {"auto_resolved": True, "legal_entity_id": None, "contact_id": None},
])
def test_a_proposal_that_matches_no_deal_is_sent_to_the_analyst(resolver_module, model):
    out = resolver_module.ground_resolution(model, [deal("LE1", "C1"), deal("LE2", "C2", contact_name=None)])

    assert out["auto_resolved"] is False
    assert "do not match any past deal" in out["analyst_question"]
    assert {c["legal_entity_id"] for c in out["candidates"]} == {"LE1", "LE2"}


def test_a_missing_id_in_the_data_never_matches_a_missing_id_in_the_answer(resolver_module):
    deals = [deal("LE1", "C1", legal_entity_id=None, contact_id=None)]
    out = resolver_module.ground_resolution({"auto_resolved": True}, deals)
    assert out["auto_resolved"] is False


def test_when_the_model_asks_the_analyst_its_own_candidates_and_question_are_kept(resolver_module):
    model = {"auto_resolved": False, "analyst_question": "Which one?\n1. A\n2. B",
             "candidates": [{"legal_entity_id": "LE1"}, {"legal_entity_id": "LE2"}]}
    assert resolver_module.ground_resolution(model, [deal("LE9", "C9")]) == model


def test_when_the_model_gives_no_usable_candidates_the_real_ones_are_filled_in(resolver_module):
    for candidates in (None, [], ["junk"], "none"):
        out = resolver_module.ground_resolution(
            {"auto_resolved": False, "analyst_question": "Which?", "candidates": candidates}, [deal("LE1", "C1")])
        assert [c["legal_entity_id"] for c in out["candidates"]] == ["LE1"]
        assert out["analyst_question"] == "Which?"


# ── the agent end to end ─────────────────────────────────────────────────────

class Vector:
    def __init__(self, deals):
        self.deals, self.asked = deals, []

    async def list_closed_deals(self, domain, stage="4"):
        self.asked.append((domain, stage))
        return self.deals


class Audit:
    def __init__(self): self.events = []
    async def log(self, **kw): self.events.append(kw)


def agent(module, deals, reply, monkeypatch, today=TODAY):
    calls: list[str] = []

    async def run_agent(a, prompt):
        calls.append(prompt)
        return reply

    monkeypatch.setattr(module, "run_agent", run_agent)
    monkeypatch.setattr(module, "date", types.SimpleNamespace(today=lambda: today, fromisoformat=date.fromisoformat))
    r = module.EntityResolverAgent.__new__(module.EntityResolverAgent)
    r._vector, r._audit, r._agent = Vector(deals), Audit(), "resolver-agent"
    return r, calls


async def test_it_asks_vector_for_this_domains_closed_deals(resolver_module, monkeypatch):
    r, _ = agent(resolver_module, [deal()], '{"auto_resolved": true, "legal_entity_id": "LE1", "contact_id": "C1"}', monkeypatch)
    await r.resolve("c1", "acme.com", "Acme")
    assert r._vector.asked == [("acme.com", "4")]


async def test_the_model_sees_only_recent_deals_newest_first_and_at_most_twenty(resolver_module, monkeypatch):
    deals = [deal(f"LE{i:02d}", f"C{i:02d}", days_ago=i) for i in range(1, 31)] + [deal("ANCIENT", days_ago=900)]
    r, calls = agent(resolver_module, deals, '{"auto_resolved": false}', monkeypatch)
    await r.resolve("c1", "acme.com", "Acme")

    (prompt,) = calls
    assert "Past stage-4 deals (30, newest first)" in prompt
    assert prompt.index("LE01") < prompt.index("LE02") < prompt.index("LE20")
    assert "LE21" not in prompt and "ANCIENT" not in prompt


async def test_a_grounded_answer_is_returned_and_audited(resolver_module, monkeypatch):
    r, _ = agent(resolver_module, [deal("LE1", "C1")],
                 '```json\n{"auto_resolved": true, "legal_entity_id": "LE1", "contact_id": "C1"}\n```', monkeypatch)
    out = await r.resolve("c1", "acme.com", "Acme")

    assert out["auto_resolved"] is True and out["legal_entity_id"] == "LE1"
    assert r._audit.events[-1]["details"] == {"auto_resolved": True, "legal_entity_id": "LE1"}


async def test_an_invented_entity_never_gets_through(resolver_module, monkeypatch):
    r, _ = agent(resolver_module, [deal("LE1", "C1")],
                 '{"auto_resolved": true, "legal_entity_id": "LE-MADE-UP", "contact_id": "C-MADE-UP"}', monkeypatch)
    out = await r.resolve("c1", "acme.com", "Acme")

    assert out["auto_resolved"] is False
    assert [c["legal_entity_id"] for c in out["candidates"]] == ["LE1"]      # the analyst picks from real ones


@pytest.mark.parametrize("reply", ["", "I am not sure which entity.", "[1]"])
async def test_an_unreadable_answer_asks_the_analyst_with_the_real_candidates(resolver_module, monkeypatch, reply):
    r, _ = agent(resolver_module, [deal("LE1", "C1"), deal("LE2", "C2")], reply, monkeypatch)
    out = await r.resolve("c1", "acme.com", "Acme")

    assert not out.get("auto_resolved")
    assert {c["legal_entity_id"] for c in out["candidates"]} == {"LE1", "LE2"}


async def test_with_no_past_deals_the_model_is_not_asked_at_all(resolver_module, monkeypatch):
    # Nothing to ground a proposal on: asking could only invite an invented entity.
    old_and_foreign = [deal("OLD", days_ago=2000), deal("X", domain="other.com"), deal("Y", stage="2")]
    r, calls = agent(resolver_module, old_and_foreign, '{"auto_resolved": true, "legal_entity_id": "LE1"}', monkeypatch)
    out = await r.resolve("c1", "acme.com", "Acme")

    assert calls == []
    assert out["auto_resolved"] is False and out["candidates"] == []
    assert "No past closed deals were found for acme.com" in out["analyst_question"]
    assert r._audit.events[-1]["details"]["auto_resolved"] is False
