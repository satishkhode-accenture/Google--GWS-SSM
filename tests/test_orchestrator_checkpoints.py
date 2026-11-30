"""Orchestrator behaviour around human checkpoints (pricing and entity choice).

The orchestrator imports every agent and service, which need google-adk, Document AI and other
cloud SDKs. They are replaced with stubs here so the real orchestrator code runs against fakes.
"""

from __future__ import annotations

import importlib
import sys
import types
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import gws_ssm
from gws_ssm.models.case import RenewalCase
from gws_ssm.models.checkpoint import CheckpointType
from gws_ssm.models.renewal_state import RenewalStage, RenewalState
from gws_ssm.review import apply_checkpoint_decision

SRC = Path(gws_ssm.__file__).parent

STUBBED_MODULES = [
    "gws_ssm.agents.approval_drafter", "gws_ssm.agents.document_intake",
    "gws_ssm.agents.entity_resolver", "gws_ssm.agents.reconciliation",
    "gws_ssm.agents.sales_comms", "gws_ssm.connectors.workspace",
    "gws_ssm.infra.bigquery", "gws_ssm.infra.firestore",
    "gws_ssm.services.agreement_drafter", "gws_ssm.services.approval_tracker",
    "gws_ssm.services.booking_monitor", "gws_ssm.services.contract_fetcher",
    "gws_ssm.services.quote_builder", "gws_ssm.services.quote_validator",
    "gws_ssm.services.skyvine_filler", "gws_ssm.services.stage_automator",
]
STUBBED_PACKAGES = ["agents", "connectors", "infra", "services"]

CANDIDATES = [
    {"legal_entity_id": "LE1", "legal_entity_name": "Acme Inc", "contact_id": "C1"},
    {"legal_entity_id": "LE2", "legal_entity_name": "Acme GmbH", "contact_id": "C2"},
]


class FakeStore:
    def __init__(self) -> None:
        self.saves = 0

    async def save(self, state) -> None:
        self.saves += 1

    async def load(self, case_id):  # pragma: no cover - not used
        return None


class FakeResolver:
    def __init__(self, result: dict) -> None:
        self.result, self.calls = result, 0

    async def resolve(self, **kw):
        self.calls += 1
        return self.result


class FakeAutomator:
    def __init__(self) -> None:
        self.received: list[dict] = []

    async def create_opportunity(self, state, entity):
        self.received.append(entity)
        return "OPP-1"


@pytest.fixture
def orch(monkeypatch):
    for name in STUBBED_PACKAGES:
        pkg = types.ModuleType(f"gws_ssm.{name}")
        pkg.__path__ = [str(SRC / name)]  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, f"gws_ssm.{name}", pkg)
    for name in STUBBED_MODULES:
        monkeypatch.setitem(sys.modules, name, MagicMock())
    for name in ("gws_ssm.orchestrator", "gws_ssm.orchestrator.renewal_orchestrator"):
        monkeypatch.delitem(sys.modules, name, raising=False)

    module = importlib.import_module("gws_ssm.orchestrator.renewal_orchestrator")

    def make(resolver_result: dict | None = None):
        o = module.RenewalOrchestrator.__new__(module.RenewalOrchestrator)
        o._store = FakeStore()
        o._entity_resolver = FakeResolver(resolver_result or {})
        o._stage_automator = FakeAutomator()
        o._sales_comms = MagicMock()
        o._workspace = MagicMock()
        return o

    return make


def state_at(stage: RenewalStage) -> RenewalState:
    return RenewalState(
        case_id="c1",
        stage=stage,
        case=RenewalCase(case_id="c1", domain="acme.com", customer_name="Acme"),
    )


# ── opportunity / entity choice ──────────────────────────────────────────────

AMBIGUOUS = {
    "auto_resolved": False,
    "analyst_question": "Which entity?\n1. Acme Inc\n2. Acme GmbH",
    "reasoning": "Two entities on past deals",
    "candidates": CANDIDATES + ["not a dict"],
    "legal_entity_id": "LE1",
}


async def test_ambiguous_entity_opens_a_checkpoint_with_the_candidates(orch):
    o, s = orch(AMBIGUOUS), state_at(RenewalStage.OPPORTUNITY)
    await o._stage_opportunity(s)

    (cp,) = s.open_checkpoints(CheckpointType.ENTITY_CHOICE)
    assert cp.title.startswith("Which entity?")
    assert cp.payload["candidates"] == CANDIDATES  # non-dict junk filtered out
    assert cp.payload["reasoning"] == "Two entities on past deals"
    assert cp.payload["proposal"] == {"legal_entity_id": "LE1"}
    assert s.stage == RenewalStage.OPPORTUNITY
    assert o._stage_automator.received == []


async def test_rerun_while_waiting_does_not_call_the_agent_or_duplicate(orch):
    o, s = orch(AMBIGUOUS), state_at(RenewalStage.OPPORTUNITY)
    await o._stage_opportunity(s)
    await o._stage_opportunity(s)
    await o._stage_opportunity(s)

    assert o._entity_resolver.calls == 1
    assert len(s.open_checkpoints(CheckpointType.ENTITY_CHOICE)) == 1


async def test_analysts_choice_is_used_and_not_asked_again(orch):
    # Regression: the choice used to be discarded, so the agent re-asked forever.
    o, s = orch(AMBIGUOUS), state_at(RenewalStage.OPPORTUNITY)
    await o._stage_opportunity(s)
    (cp,) = s.open_checkpoints(CheckpointType.ENTITY_CHOICE)

    apply_checkpoint_decision(s, cp.id, {"candidate_index": 1}, "a@x.com")
    await o._stage_opportunity(s)

    (entity,) = o._stage_automator.received
    assert entity["legal_entity_id"] == "LE2" and entity["source"] == "analyst"
    assert o._entity_resolver.calls == 1  # agent was not consulted again
    assert s.case.opportunity_id == "OPP-1"
    assert s.stage == RenewalStage.QUOTE
    assert s.open_checkpoints() == []


async def test_auto_resolved_entity_is_saved_for_the_quote_builder(orch):
    # Regression: the quote builder reads case.metadata["entity_resolution"], which nothing wrote.
    resolved = {"auto_resolved": True, "legal_entity_id": "LE1", "contact_id": "C1", "ppid": "P1"}
    o, s = orch(resolved), state_at(RenewalStage.OPPORTUNITY)
    await o._stage_opportunity(s)

    assert s.case.metadata["entity_resolution"] == resolved
    assert o._stage_automator.received == [resolved]
    assert s.stage == RenewalStage.QUOTE


async def test_missing_question_falls_back_to_a_default_title(orch):
    o, s = orch({"auto_resolved": False}), state_at(RenewalStage.OPPORTUNITY)
    await o._stage_opportunity(s)
    (cp,) = s.open_checkpoints(CheckpointType.ENTITY_CHOICE)
    assert cp.title == "Choose the legal entity and primary contact."
    assert cp.payload["candidates"] == []


# ── pricing ──────────────────────────────────────────────────────────────────

async def test_pricing_opens_one_checkpoint_however_often_it_runs(orch):
    o, s = orch(), state_at(RenewalStage.PRICING)
    for _ in range(3):
        await o._stage_pricing(s)
    assert len(s.open_checkpoints(CheckpointType.PRICING_CONFIRM)) == 1
    assert s.stage == RenewalStage.PRICING


async def test_resolved_pricing_moves_the_case_on_to_the_opportunity_stage(orch):
    # Regression: nothing ever moved a case out of PRICING.
    o, s = orch({"auto_resolved": True, "legal_entity_id": "LE1", "contact_id": "C1"}), state_at(RenewalStage.PRICING)
    await o._stage_pricing(s)
    (cp,) = s.open_checkpoints(CheckpointType.PRICING_CONFIRM)

    apply_checkpoint_decision(
        s, cp.id,
        {"confirmed": True, "confirmed_with": "sales@x.com", "method": "chat",
         "skus": [{"sku_id": "GWS-BS", "quantity": 5, "discounts": [20]}]},
        "a@x.com",
    )
    await o._stage_pricing(s)

    assert s.stage == RenewalStage.QUOTE  # pricing -> opportunity -> (auto-resolved) quote
    assert s.case.opportunity_id == "OPP-1"
    assert len(s.open_checkpoints(CheckpointType.PRICING_CONFIRM)) == 0
    assert any(a.action == "pricing_confirmed" for a in s.audit_trail)


async def test_pricing_waits_when_another_checkpoint_is_open(orch):
    o, s = orch(), state_at(RenewalStage.PRICING)
    s.add_checkpoint(CheckpointType.BASELINE_CONFLICTS, "Confirm baseline conflicts")
    await o._stage_pricing(s)
    # Both the baseline conflict and the pricing confirmation are outstanding.
    assert {c.type for c in s.open_checkpoints()} == {
        CheckpointType.BASELINE_CONFLICTS, CheckpointType.PRICING_CONFIRM,
    }


# ── quote ────────────────────────────────────────────────────────────────────

class Counter:
    """Async callable returning a fixed value and counting calls."""

    def __init__(self, result) -> None:
        self.result, self.calls = result, 0

    async def __call__(self, *a, **kw):
        self.calls += 1
        return self.result


def wire_quote_stage(o, *, quote_id="Q-9", issues=None):
    from gws_ssm.models.quote import RenewalQuote

    quote = RenewalQuote(quote_id=quote_id, opportunity_id="OPP-1", domain="acme.com")
    validation = SimpleNamespace(
        passed=not issues,
        issues=issues or [],
        explanations={"combined": "Attach the entitlement."} if issues else {},
    )
    o._skyvine_filler = SimpleNamespace(fill=Counter({"text": "skyvine text", "request_id": "SV-1"}))
    o._quote_builder = SimpleNamespace(build=Counter(quote))
    o._quote_validator = SimpleNamespace(validate=Counter(validation))
    o._approval_drafter = SimpleNamespace(draft_approval_reason=Counter("Drafted reason."))
    return quote


def quote_state() -> RenewalState:
    s = state_at(RenewalStage.QUOTE)
    s.case.metadata["approved_skus"] = [{"sku_id": "GWS-BS", "quantity": 5}]
    return s


async def test_quote_stage_hands_the_analyst_everything_the_screen_needs(orch):
    o, s = orch(), quote_state()
    issues = [{"code": "MISSING_ENTITLEMENT", "message": "No entitlement.", "route": "cpq_bug", "details": {}}]
    quote = wire_quote_stage(o, issues=issues)

    await o._stage_quote(s)

    assert s.quote is quote
    assert s.case.quote_id == "Q-9"  # later stages (approval, agreement, close) look it up here
    (cp,) = s.open_checkpoints(CheckpointType.QUOTE_REVIEW)
    assert "1 validation issue" in cp.title
    assert cp.payload == {
        "issues": [{"code": "MISSING_ENTITLEMENT", "message": "No entitlement.", "route": "cpq_bug"}],
        "explanation": "Attach the entitlement.",
        "approval_reason": "Drafted reason.",
    }
    assert s.approval_reason_text == "Drafted reason."


async def test_quote_stage_without_issues_or_a_vector_quote(orch):
    o, s = orch(), quote_state()
    wire_quote_stage(o, quote_id=None)  # shadow mode: nothing created in Vector
    await o._stage_quote(s)

    assert s.case.quote_id is None
    (cp,) = s.open_checkpoints(CheckpointType.QUOTE_REVIEW)
    assert cp.title == "Review and submit the quote in Vector."
    assert cp.payload["issues"] == []


async def test_rerun_while_waiting_does_not_rebuild_or_recreate_the_quote(orch):
    # Regression: every run refilled Skyvine and, outside shadow mode, created another Vector quote.
    o, s = orch(), quote_state()
    wire_quote_stage(o)
    for _ in range(3):
        await o._stage_quote(s)

    assert o._quote_builder.build.calls == 1
    assert o._skyvine_filler.fill.calls == 1
    assert len(s.open_checkpoints(CheckpointType.QUOTE_REVIEW)) == 1


async def test_sent_back_quote_is_rebuilt_only_after_new_pricing(orch):
    from gws_ssm.review import apply_checkpoint_decision

    o, s = orch(), quote_state()
    wire_quote_stage(o)
    await o._stage_quote(s)
    (cp,) = s.open_checkpoints(CheckpointType.QUOTE_REVIEW)

    apply_checkpoint_decision(s, cp.id, {"action": "send_back", "note": "Wrong discount"}, "a@x.com")
    await o._stage_quote(s)

    assert o._quote_builder.build.calls == 1  # no pricing -> asks for it instead of rebuilding
    assert [c.type for c in s.open_checkpoints()] == [CheckpointType.SKYVINE_PRICING]

    s.case.metadata["approved_skus"] = [{"sku_id": "GWS-BS", "quantity": 7}]  # pricing supplied again
    await o._stage_quote(s)
    assert o._quote_builder.build.calls == 2
    assert s.open_checkpoints(CheckpointType.QUOTE_REVIEW)


async def test_analysts_skyvine_pricing_reaches_the_quote_builder_and_filler(orch):
    from gws_ssm.models.quote import RenewalQuote
    from gws_ssm.review import apply_checkpoint_decision

    seen: dict[str, dict] = {}

    async def fill(**kw):
        seen["fill"] = kw
        return {"text": "t"}

    async def build(**kw):
        seen["build"] = kw
        return RenewalQuote(opportunity_id="OPP-1", domain="acme.com")

    async def validate(**kw):
        return SimpleNamespace(passed=True, issues=[], explanations={})

    o, s = orch(), state_at(RenewalStage.QUOTE)
    o._skyvine_filler = SimpleNamespace(fill=fill)
    o._quote_builder = SimpleNamespace(build=build)
    o._quote_validator = SimpleNamespace(validate=validate)
    o._approval_drafter = SimpleNamespace(draft_approval_reason=Counter("Reason."))

    await o._stage_quote(s)  # no pricing yet
    (cp,) = s.open_checkpoints(CheckpointType.SKYVINE_PRICING)
    assert "build" not in seen

    apply_checkpoint_decision(
        s, cp.id,
        {"skus": [{"sku_id": "GWS-BS", "sku_name": "Business Standard", "quantity": 500,
                   "list_price": 14.4, "discount": 20}]},
        "a@x.com",
    )
    await o._stage_quote(s)

    expected = [{"sku_id": "GWS-BS", "sku_name": "Business Standard", "quantity": 500,
                 "list_price": 14.4, "discount": 20.0}]
    assert seen["build"]["approved_skus"] == expected
    assert seen["fill"]["approved_skus"] == expected
    assert seen["fill"]["list_prices"] == {"GWS-BS": 14.4}
    assert s.open_checkpoints(CheckpointType.QUOTE_REVIEW)


# ── baseline conflicts gate ──────────────────────────────────────────────────

async def test_nothing_is_built_until_baseline_conflicts_are_confirmed(orch):
    o = orch({"auto_resolved": True, "legal_entity_id": "LE1", "contact_id": "C1"})
    s = state_at(RenewalStage.PRICING)
    conflicts = s.add_checkpoint(CheckpointType.BASELINE_CONFLICTS, "Confirm baseline conflicts (1)")

    await o._stage_pricing(s)                       # opens the pricing confirmation alongside
    (pricing,) = s.open_checkpoints(CheckpointType.PRICING_CONFIRM)
    s.resolve_checkpoint(pricing, "a@x.com")        # analyst confirms pricing with sales first
    await o._stage_pricing(s)

    assert s.stage == RenewalStage.PRICING          # still waiting on the baseline
    assert o._stage_automator.received == [] and s.case.opportunity_id is None
    assert o._entity_resolver.calls == 0
    assert [c.type for c in s.open_checkpoints()] == [CheckpointType.BASELINE_CONFLICTS]

    s.resolve_checkpoint(conflicts, "a@x.com")      # baseline confirmed -> the case moves on
    await o._stage_pricing(s)
    assert s.stage == RenewalStage.QUOTE and s.case.opportunity_id == "OPP-1"


async def test_pricing_proceeds_normally_when_there_were_no_conflicts(orch):
    o = orch({"auto_resolved": True, "legal_entity_id": "LE1", "contact_id": "C1"})
    s = state_at(RenewalStage.PRICING)
    await o._stage_pricing(s)
    s.resolve_checkpoint(s.open_checkpoints(CheckpointType.PRICING_CONFIRM)[0])
    await o._stage_pricing(s)
    assert s.stage == RenewalStage.QUOTE
