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
from gws_ssm.models.case import Channel, RenewalCase
from gws_ssm.models.checkpoint import CheckpointType
from gws_ssm.models.quote import RenewalQuote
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

    async def record_effect(self, state, key, value):
        state.effects[key] = value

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

    assert s.quote == quote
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


async def test_a_quote_sent_back_and_re_entered_with_the_same_pricing_is_still_a_new_quote(orch):
    # The effects ledger would otherwise hand back the quote the analyst was just told to withdraw.
    from gws_ssm.review import apply_checkpoint_decision

    o, s = orch(), quote_state()
    s.shadow_mode = False
    quotes = iter([RenewalQuote(quote_id="Q-1", opportunity_id="OPP-1", domain="acme.com"),
                   RenewalQuote(quote_id="Q-2", opportunity_id="OPP-1", domain="acme.com")])
    wire_quote_stage(o)
    o._quote_builder = SimpleNamespace(build=lambda **kw: _async(next(quotes)))
    await o._stage_quote(s)
    (cp,) = s.open_checkpoints(CheckpointType.QUOTE_REVIEW)
    assert s.case.quote_id == "Q-1"

    apply_checkpoint_decision(s, cp.id, {"action": "send_back", "note": "Wrong discount"}, "a@x.com")
    s.case.metadata["approved_skus"] = [{"sku_id": "GWS-BS", "quantity": 5}]      # exactly the same pricing
    await o._stage_quote(s)

    assert s.case.quote_id == "Q-2"
    assert [c.payload["vector_id"] for c in s.open_checkpoints(CheckpointType.TASK)] == ["Q-1"]


async def _async(value):
    return value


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


# ── agreement ────────────────────────────────────────────────────────────────

PARTIES = {
    "bill_to": {"legal_entity_id": "LE1", "billing_account_id": "BA1"},
    "ship_to": {"legal_entity_id": "LE1"},
    "signer_id": "C9",
}
DRAFTED = {"status": "drafted", "agreement_id": "AGR-1", "cover_note": "Please review.",
           "terms": {"contract_type": "standard_renewal", "term_months": 12, "term_reset": False,
                     "clause_options": []}}


class FakeDrafter:
    def __init__(self, result: dict) -> None:
        self.result, self.calls = result, []

    async def draft(self, **kw):
        self.calls.append(kw)
        return self.result


def agreement_state(*, shadow=False, quote_id="Q-1", channel=None) -> RenewalState:
    from gws_ssm.models.case import Channel
    from gws_ssm.models.quote import RenewalQuote

    s = state_at(RenewalStage.AGREEMENT)
    s.shadow_mode = shadow
    s.quote = RenewalQuote(quote_id=quote_id, opportunity_id="OPP-1", domain="acme.com", term_months=24)
    s.case.quote_id = quote_id
    if channel:
        s.case.channel = Channel(channel)
    return s


def agreement_orch(orch, result=DRAFTED):
    o = orch()
    o._agreement_drafter = FakeDrafter(result)
    return o


async def test_agreement_is_never_drafted_with_empty_parties(orch):
    # Regression: bill_to / ship_to / signer_id were read from metadata nothing ever filled in, so
    # the agreement was created in Vector with empty parties.
    o, s = agreement_orch(orch), agreement_state()
    for _ in range(3):
        await o._stage_agreement(s)

    assert o._agreement_drafter.calls == []
    (cp,) = s.open_checkpoints(CheckpointType.AGREEMENT_REVIEW)
    assert cp.key == "parties_needed" and s.stage == RenewalStage.AGREEMENT


async def test_once_the_parties_are_given_the_agreement_is_drafted_and_reviewed(orch):
    from gws_ssm.review import apply_checkpoint_decision

    o, s = agreement_orch(orch), agreement_state()
    await o._stage_agreement(s)
    (cp,) = s.open_checkpoints(CheckpointType.AGREEMENT_REVIEW)
    apply_checkpoint_decision(s, cp.id, PARTIES, "a@x.com")
    await o._stage_agreement(s)

    (call,) = o._agreement_drafter.calls
    assert call["bill_to"] == PARTIES["bill_to"] and call["ship_to"] == PARTIES["ship_to"]
    assert call["signer_id"] == "C9" and call["quote_id"] == "Q-1" and call["term_months"] == 24
    assert s.stage == RenewalStage.CLOSE and s.agreement_draft_id == "AGR-1"
    (review,) = s.open_checkpoints(CheckpointType.AGREEMENT_REVIEW)
    assert review.key == "drafted"
    assert review.payload["cover_note"] == "Please review."          # was generated but thrown away
    assert review.payload["terms"]["contract_type"] == "standard_renewal"


async def test_custom_terms_are_escalated_not_drafted_with_parties_prompt_again(orch):
    from gws_ssm.review import apply_checkpoint_decision

    o = agreement_orch(orch, {"status": "escalated_to_dpo", "domain": "acme.com"})
    s = agreement_state()
    await o._stage_agreement(s)
    apply_checkpoint_decision(s, s.open_checkpoints()[0].id, {**PARTIES, "custom_terms": True}, "a@x.com")
    await o._stage_agreement(s)

    assert len(o._agreement_drafter.calls) == 1
    assert [c.key for c in s.open_checkpoints(CheckpointType.AGREEMENT_REVIEW)] == ["custom_terms"]
    assert s.stage == RenewalStage.CLOSE


async def test_reseller_deals_need_no_parties(orch):
    o = agreement_orch(orch, {"status": "partner_notified", "domain": "acme.com"})
    s = agreement_state(channel="reseller")
    await o._stage_agreement(s)

    (call,) = o._agreement_drafter.calls
    assert call["bill_to"] == {} and call["signer_id"] == ""
    assert [c.key for c in s.open_checkpoints(CheckpointType.AGREEMENT_REVIEW)] == ["partner_notified"]


async def test_shadow_mode_reaches_the_agreement_stage_without_a_vector_quote(orch):
    # Regression: the stage returned early whenever case.quote_id was empty, which is always the case
    # in shadow mode, so the drafter's shadow path was unreachable.
    o, s = agreement_orch(orch), agreement_state(shadow=True, quote_id=None)
    s.case.metadata.update(PARTIES)
    await o._stage_agreement(s)

    (call,) = o._agreement_drafter.calls
    assert call["quote_id"] == "" and call["shadow_mode"] is True
    assert s.stage == RenewalStage.CLOSE


async def test_outside_shadow_mode_a_missing_quote_id_still_stops_the_stage(orch):
    o, s = agreement_orch(orch), agreement_state(shadow=False, quote_id=None)
    s.case.metadata.update(PARTIES)
    await o._stage_agreement(s)

    assert o._agreement_drafter.calls == [] and s.open_checkpoints() == []
    assert s.stage == RenewalStage.AGREEMENT


async def test_redraft_asks_for_the_parties_again_and_drafts_a_new_agreement(orch):
    from gws_ssm.review import agreement_context, apply_checkpoint_decision

    o, s = agreement_orch(orch), agreement_state()
    s.case.metadata.update(PARTIES)
    await o._stage_agreement(s)
    (review,) = s.open_checkpoints(CheckpointType.AGREEMENT_REVIEW)
    assert s.stage == RenewalStage.CLOSE

    apply_checkpoint_decision(s, review.id, {"action": "redraft", "note": "Wrong bill-to"}, "a@x.com")
    await o._stage_agreement(s)                      # back in AGREEMENT: asks, doesn't redraft blindly
    assert len(o._agreement_drafter.calls) == 1
    (ask,) = s.open_checkpoints(CheckpointType.AGREEMENT_REVIEW)
    assert ask.key == "parties_needed"
    assert agreement_context(s)["prefill"]["bill_to"] == PARTIES["bill_to"]

    apply_checkpoint_decision(s, ask.id, {**PARTIES, "signer_id": "C10"}, "a@x.com")
    await o._stage_agreement(s)
    assert len(o._agreement_drafter.calls) == 2
    assert o._agreement_drafter.calls[1]["signer_id"] == "C10"
    assert s.stage == RenewalStage.CLOSE


async def test_agreement_stage_waits_while_a_review_is_open(orch):
    o, s = agreement_orch(orch), agreement_state()
    s.case.metadata.update(PARTIES)
    s.add_checkpoint(CheckpointType.AGREEMENT_REVIEW, "waiting", key="parties_needed")
    await o._stage_agreement(s)
    assert o._agreement_drafter.calls == [] and o._store.saves == 0


# ── close ────────────────────────────────────────────────────────────────────

def close_orch(orch, monitor_result: dict):
    o = orch()
    o._booking_monitor = SimpleNamespace(check_booking=Counter(monitor_result))
    o._sales_comms = SimpleNamespace(draft_milestone_update=Counter("Provisioning complete: 500 licences live."))
    return o


def close_state() -> RenewalState:
    s = state_at(RenewalStage.CLOSE)
    s.shadow_mode = False        # the real path: booking and provisioning are polled
    s.case.quote_id = "Q-1"
    s.case.opportunity_id = "OPP-1"
    return s


PROVISIONED = {"provisioning_ok": True, "order_id": "ORD-7", "booking_status": "booked"}


async def test_provisioned_case_waits_in_close_instead_of_being_marked_done(orch):
    # Regression: the case went straight to DONE / CLOSED while the task was raised. The review queue
    # skips DONE cases, so the analyst never saw the task, and the case was "closed" before anyone closed it.
    o, s = close_orch(orch, PROVISIONED), close_state()
    await o._stage_close(s)

    assert s.stage == RenewalStage.CLOSE
    assert s.case.status.value != "closed"
    assert s.provisioning_ok is True and s.booking_order_id == "ORD-7"   # the order ID was never saved
    (cp,) = s.open_checkpoints(CheckpointType.CLOSE_OUT)
    assert cp.payload == {"draft_message": "Provisioning complete: 500 licences live."}
    assert any(a.action == "provisioning_confirmed" for a in s.audit_trail)


async def test_rerunning_while_waiting_does_not_poll_booking_again_or_duplicate(orch):
    o, s = close_orch(orch, PROVISIONED), close_state()
    for _ in range(3):
        await o._stage_close(s)
    assert o._booking_monitor.check_booking.calls == 1
    assert len(s.open_checkpoints(CheckpointType.CLOSE_OUT)) == 1


async def test_not_yet_provisioned_keeps_polling_and_raises_nothing(orch):
    o, s = close_orch(orch, {"provisioning_ok": False, "booking_status": "pending"}), close_state()
    await o._stage_close(s)
    await o._stage_close(s)

    assert o._booking_monitor.check_booking.calls == 2
    assert s.open_checkpoints() == [] and s.stage == RenewalStage.CLOSE and s.booking_order_id is None


async def test_closing_out_finishes_the_case_and_stops_all_further_monitoring(orch):
    from gws_ssm.review import apply_checkpoint_decision

    o, s = close_orch(orch, PROVISIONED), close_state()
    s.case.chat_space_id = "spaces/AAA"
    o._workspace = SimpleNamespace(send_chat_message=Counter({}))
    await o._stage_close(s)
    (cp,) = s.open_checkpoints(CheckpointType.CLOSE_OUT)

    apply_checkpoint_decision(
        s, cp.id, {"post_method": "manual", "vector_case_closed": True}, "a@x.com")
    assert s.stage == RenewalStage.DONE

    await o._stage_close(s)                          # a late re-run changes nothing
    assert o._booking_monitor.check_booking.calls == 1 and s.open_checkpoints() == []


async def test_shadow_case_is_not_polled_but_still_gets_a_close_out_task(orch):
    # Regression: with no Vector quote there was nothing to poll and nothing was raised, so a shadow
    # case sat in CLOSE forever and could never be finished.
    o, s = close_orch(orch, PROVISIONED), close_state()
    s.shadow_mode, s.case.quote_id = True, None
    await o._stage_close(s)

    assert o._booking_monitor.check_booking.calls == 0
    (cp,) = s.open_checkpoints()
    assert cp.type == CheckpointType.CLOSE_OUT and cp.payload["simulated"] is True
    assert cp.payload["draft_message"] and s.provisioning_ok is None and s.booking_order_id is None
    assert s.stage == RenewalStage.CLOSE
    assert any(a.action == "close_out_simulated" for a in s.audit_trail)


async def test_shadow_rerun_does_not_duplicate_the_close_out_task(orch):
    o, s = close_orch(orch, PROVISIONED), close_state()
    s.shadow_mode = True
    for _ in range(3):
        await o._stage_close(s)
    assert len(s.open_checkpoints(CheckpointType.CLOSE_OUT)) == 1


async def test_shadow_close_out_can_be_finished_and_the_case_is_done(orch):
    o, s = close_orch(orch, PROVISIONED), close_state()
    s.shadow_mode = True
    await o._stage_close(s)
    (cp,) = s.open_checkpoints()

    apply_checkpoint_decision(s, cp.id, {"post_method": "manual", "vector_case_closed": True}, "a@x.com")
    await o._stage_close(s)          # a later run must not raise the task again

    assert s.stage == RenewalStage.DONE and s.open_checkpoints() == []


async def test_shadow_case_moves_from_approval_to_agreement_without_polling(orch):
    o = orch()
    o._approval_tracker = SimpleNamespace(check=Counter({"approved": False}))
    o._agreement_drafter = SimpleNamespace(draft=Counter({"status": "partner_notified"}))
    s = state_at(RenewalStage.APPROVAL)
    s.shadow_mode = True
    s.quote = RenewalQuote(opportunity_id="OPP-1", domain="acme.com")
    s.case.channel = Channel.RESELLER

    await o._stage_approval(s)

    assert o._approval_tracker.check.calls == 0
    assert s.stage == RenewalStage.CLOSE
    assert any(a.action == "approval_simulated" for a in s.audit_trail)


async def test_a_real_case_still_waits_for_the_approval_it_is_polling(orch):
    o = orch()
    o._approval_tracker = SimpleNamespace(check=Counter({"approved": False}))
    s = state_at(RenewalStage.APPROVAL)
    s.shadow_mode = False

    await o._stage_approval(s)

    assert o._approval_tracker.check.calls == 1 and s.stage == RenewalStage.APPROVAL


async def test_shadow_close_out_waits_until_the_agreement_has_been_confirmed(orch):
    o, s = close_orch(orch, PROVISIONED), close_state()
    s.shadow_mode = True
    s.add_checkpoint(CheckpointType.AGREEMENT_REVIEW, "Review the draft", key="drafted")

    await o._stage_close(s)
    assert s.open_checkpoints(CheckpointType.CLOSE_OUT) == []

    for cp in s.open_checkpoints(CheckpointType.AGREEMENT_REVIEW):
        s.resolve_checkpoint(cp, "a@x.com", {"action": "confirm"})
    await o._stage_close(s)
    assert len(s.open_checkpoints(CheckpointType.CLOSE_OUT)) == 1
