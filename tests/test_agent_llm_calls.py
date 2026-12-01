"""Each place that asks Gemini something sends the right prompt and uses the answer correctly.

The agent and service modules are loaded for real with the cloud SDKs stubbed, and ``run_agent`` is
replaced by a recorder. (How ``run_agent`` itself behaves against ADK is covered in test_llm.py.)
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
from gws_ssm.models.case import Channel
from gws_ssm.models.quote import QuoteLine, RenewalQuote

SRC = Path(gws_ssm.__file__).parent


class Audit:
    def __init__(self) -> None:
        self.events: list[dict] = []

    async def log(self, **kw) -> None:
        self.events.append(kw)


@pytest.fixture
def load(monkeypatch):
    """``load("agents.sales_comms", reply)`` -> (module, prompts) with run_agent answering ``reply``."""
    for name in ("agents", "services", "connectors", "infra"):
        pkg = types.ModuleType(f"gws_ssm.{name}")
        pkg.__path__ = [str(SRC / name)]  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, f"gws_ssm.{name}", pkg)
    for name in ("gws_ssm.connectors.vector", "gws_ssm.connectors.workspace", "gws_ssm.infra.bigquery"):
        monkeypatch.setitem(sys.modules, name, MagicMock())
    for name in ("google.adk", "google.adk.agents"):
        monkeypatch.setitem(sys.modules, name, types.ModuleType(name))
    sys.modules["google.adk.agents"].LlmAgent = lambda **kw: SimpleNamespace(**kw)

    def _load(dotted: str, reply: str):
        monkeypatch.delitem(sys.modules, f"gws_ssm.{dotted}", raising=False)
        module = importlib.import_module(f"gws_ssm.{dotted}")
        prompts: list[tuple[object, str]] = []

        async def run_agent(agent, prompt):
            prompts.append((agent, prompt))
            return reply

        monkeypatch.setattr(module, "run_agent", run_agent)
        return module, prompts

    return _load


def make_quote(**kw) -> RenewalQuote:
    return RenewalQuote(opportunity_id="OPP-1", domain="acme.com", **kw)


# ── approval drafter ─────────────────────────────────────────────────────────

async def test_skyvine_text_is_drafted_and_missing_fields_listed(load):
    module, prompts = load("agents.approval_drafter", "Customer: acme.com\nSeats: [MISSING]\nTerm: 12")
    agent = module.ApprovalDrafterAgent.__new__(module.ApprovalDrafterAgent)
    agent._agent, agent._audit = "the-agent", Audit()

    text, missing = await agent.draft_skyvine_text("c1", {"domain": "acme.com"}, make_quote())

    assert text.startswith("Customer: acme.com") and missing == ["Seats: [MISSING]"]
    (target, prompt), = prompts
    assert target == "the-agent" and "SKYVINE REQUEST TEXT" in prompt and "acme.com" in prompt
    assert agent._audit.events[-1]["action"] == "skyvine_text_drafted"


async def test_approval_reason_and_exception_text(load):
    module, prompts = load("agents.approval_drafter", "Renewal for Acme, 12 months.")
    agent = module.ApprovalDrafterAgent.__new__(module.ApprovalDrafterAgent)
    agent._agent, agent._audit = object(), Audit()

    assert await agent.draft_approval_reason("c1", {"domain": "acme.com"}, make_quote()) == "Renewal for Acme, 12 months."
    assert "DEAL ROOM APPROVAL REASON" in prompts[-1][1]

    result = await agent.draft_exception_text("c1", "cpq_entitlement", {"domain": "acme.com"}, make_quote())
    assert result == {"exception_text": "Renewal for Acme, 12 months."}
    assert "CPQ BUG DESCRIPTION" in prompts[-1][1] and "cpq_entitlement" in prompts[-1][1]


# ── sales comms ──────────────────────────────────────────────────────────────

async def test_milestone_update_and_question(load):
    module, prompts = load("agents.sales_comms", "Provisioning is complete.")
    agent = module.SalesCommsDrafterAgent.__new__(module.SalesCommsDrafterAgent)
    agent._agent, agent._audit = object(), Audit()

    assert await agent.draft_milestone_update("c1", "provisioned", {"domain": "acme.com"}) == "Provisioning is complete."
    assert "Milestone: provisioned" in prompts[-1][1] and "acme.com" in prompts[-1][1]
    assert agent._audit.events[-1]["details"] == {"milestone": "provisioned"}

    assert await agent.draft_question("c1", "primary_contact", {"options": ["Ann", "Bob"]}) == "Provisioning is complete."
    assert "primary_contact" in prompts[-1][1] and "Ann" in prompts[-1][1]


# ── agreement drafter ────────────────────────────────────────────────────────

async def test_the_cover_note_comes_from_the_model_and_is_returned(load):
    module, prompts = load("services.agreement_drafter", "Please review the attached renewal.")
    drafter = module.AgreementDrafter.__new__(module.AgreementDrafter)
    drafter._vector, drafter._llm, drafter._audit = MagicMock(), "cover-agent", Audit()

    result = await drafter.draft(
        case_id="c1", quote_id="Q-1", domain="acme.com", channel=Channel.DIRECT,
        bill_to={"legal_entity_id": "LE1"}, ship_to={"legal_entity_id": "LE1"}, signer_id="C1",
        term_months=24, shadow_mode=True,
    )

    assert result["status"] == "drafted" and result["cover_note"] == "Please review the attached renewal."
    assert result["terms"]["term_months"] == 24 and result["terms"]["contract_type"] == "standard_renewal"
    (target, prompt), = prompts
    assert target == "cover-agent" and "acme.com" in prompt and "24 months" in prompt


async def test_reseller_and_custom_terms_never_ask_the_model(load):
    module, prompts = load("services.agreement_drafter", "unused")
    drafter = module.AgreementDrafter.__new__(module.AgreementDrafter)
    drafter._vector, drafter._llm, drafter._audit = MagicMock(), object(), Audit()
    base = dict(case_id="c1", quote_id="Q-1", domain="acme.com", ship_to={}, signer_id="", term_months=12)

    assert (await drafter.draft(channel=Channel.RESELLER, bill_to={}, **base))["status"] == "partner_notified"
    assert (await drafter.draft(channel=Channel.DIRECT, bill_to={"custom_terms": True}, **base))["status"] == "escalated_to_dpo"
    assert prompts == []


# ── quote validator ──────────────────────────────────────────────────────────

def _validator(module):
    v = module.QuoteValidator.__new__(module.QuoteValidator)
    v._audit, v._explain_agent = Audit(), "explain-agent"
    return v


async def test_validation_issues_are_explained_by_the_model(load):
    module, prompts = load("services.quote_validator", "Attach the entitlement and re-check the price.")
    quote = make_quote(lines=[QuoteLine(sku_id="GWS-BS", sku_name="BS", quantity=1, list_price=10.0,
                                         discount=0.0, net_price=10.0, entitlement_id=None)])

    result = await _validator(module).validate("c1", quote, [{"sku_id": "GWS-BS", "list_price": 10.0, "discount": 0}])

    assert not result.passed and [i["code"] for i in result.issues] == ["MISSING_ENTITLEMENT"]
    assert result.explanations == {"combined": "Attach the entitlement and re-check the price."}
    (target, prompt), = prompts
    assert target == "explain-agent" and "[MISSING_ENTITLEMENT]" in prompt and "GWS-BS" in prompt


async def test_a_clean_quote_costs_no_model_call(load):
    module, prompts = load("services.quote_validator", "unused")
    quote = make_quote(lines=[QuoteLine(sku_id="GWS-BS", sku_name="BS", quantity=1, list_price=10.0,
                                         discount=0.0, net_price=10.0, entitlement_id="ENT-1")])

    result = await _validator(module).validate("c1", quote, [{"sku_id": "GWS-BS", "list_price": 10.0, "discount": 0}])

    assert result.passed and result.explanations == {} and prompts == []


# ── entity resolver ──────────────────────────────────────────────────────────

class _Vector:
    def __init__(self, deals): self.deals = deals

    async def list_renewal_opportunities(self, window_days=90):
        return self.deals


def _resolver(module, deals):
    r = module.EntityResolverAgent.__new__(module.EntityResolverAgent)
    r._vector, r._audit, r._agent = _Vector(deals), Audit(), "resolver-agent"
    return r


DEALS = [
    {"domain": "acme.com", "stage": "4", "legal_entity_id": "LE1"},
    {"domain": "acme.com", "stage": "4", "legal_entity_id": "LE2"},
    {"domain": "acme.com", "stage": "2", "legal_entity_id": "LE9"},     # not a closed deal
    {"domain": "other.com", "stage": "4", "legal_entity_id": "LE7"},    # someone else's
]


async def test_the_resolver_reads_the_models_json_and_only_offers_this_domains_closed_deals(load):
    module, prompts = load("agents.entity_resolver", '```json\n{"auto_resolved": true, "legal_entity_id": "LE1"}\n```')
    resolver = _resolver(module, DEALS)

    resolution = await resolver.resolve("c1", "acme.com", "Acme")

    assert resolution == {"auto_resolved": True, "legal_entity_id": "LE1"}
    (_, prompt), = prompts
    assert "Past stage-4 deals (2)" in prompt and "LE1" in prompt and "LE2" in prompt
    assert "LE9" not in prompt and "LE7" not in prompt
    assert resolver._audit.events[-1]["details"] == {"auto_resolved": True, "legal_entity_id": "LE1"}


@pytest.mark.parametrize("reply", ["", "I am not sure which entity.", "[1]"])
async def test_an_unreadable_answer_falls_back_to_asking_the_analyst_never_to_picking(load, reply, caplog):
    module, _ = load("agents.entity_resolver", reply)
    resolution = await _resolver(module, DEALS).resolve("c1", "acme.com", "Acme")

    assert resolution == {}                     # not auto_resolved -> the orchestrator opens an entity-choice task
    assert not resolution.get("auto_resolved")
