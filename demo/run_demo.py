"""Live demo of the analyst review screens, on sample data.

    python demo/run_demo.py            # then open http://localhost:8765/review

What is real: the review screens, every decision rule and the orchestrator that moves a case from one
stage to the next. What is not: the systems around them. Vector, Skyvine, Gemini, Firestore and Chat are
replaced by small fakes that return fixed, realistic answers, so nothing leaves this machine. The
walkthrough is in demo/WALKTHROUGH.md. "Reset demo" in the banner restores the starting state.
"""

from __future__ import annotations

import asyncio
import os
from contextlib import asynccontextmanager
import sys
import types
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

DELAY = float(os.environ.get("DEMO_DELAY", "0.8"))     # a short pause so each step looks like work
PORT = int(os.environ.get("DEMO_PORT", "8765"))
ANALYST = "demo.analyst@example.com"

# ── the real orchestrator imports every cloud SDK; stub the modules that need them ────────────────
import gws_ssm  # noqa: E402

_SRC = Path(gws_ssm.__file__).parent
for _pkg in ("agents", "connectors", "infra", "services"):
    _m = types.ModuleType(f"gws_ssm.{_pkg}")
    _m.__path__ = [str(_SRC / _pkg)]  # type: ignore[attr-defined]
    sys.modules[f"gws_ssm.{_pkg}"] = _m
for _name in (
    "agents.approval_drafter", "agents.document_intake", "agents.entity_resolver", "agents.reconciliation",
    "agents.sales_comms", "connectors.workspace", "infra.bigquery", "infra.firestore",
    "services.agreement_drafter", "services.approval_tracker", "services.booking_monitor",
    "services.contract_fetcher", "services.quote_builder", "services.quote_validator",
    "services.skyvine_filler", "services.stage_automator",
):
    sys.modules[f"gws_ssm.{_name}"] = MagicMock()

from fastapi import FastAPI, HTTPException  # noqa: E402
from fastapi.responses import HTMLResponse, RedirectResponse  # noqa: E402

from gws_ssm.identity import Identity  # noqa: E402
from gws_ssm.models.case import Channel, Document, PriorContractData, RenewalCase  # noqa: E402
from gws_ssm.models.checkpoint import CheckpointType  # noqa: E402
from gws_ssm.models.quote import QuoteLine, RenewalQuote, SkuRamp  # noqa: E402
from gws_ssm.models.renewal_state import RenewalStage, RenewalState  # noqa: E402
from gws_ssm.orchestrator.renewal_orchestrator import RenewalOrchestrator  # noqa: E402
from gws_ssm.review import _PAGE, build_router  # noqa: E402

HERO = "2001"
OUTBOX: list[dict] = []          # what would have gone to Vector / Google Chat
STATES: dict[str, RenewalState] = {}


# ── sample cases ──────────────────────────────────────────────────────────────

def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _case(cid: str, name: str, stage: RenewalStage, *, hours: float = 1, shadow: bool = True, **case) -> RenewalState:
    domain = name.split()[0].lower() + ".example.com"
    s = RenewalState(
        case_id=cid, stage=stage, shadow_mode=shadow,
        case=RenewalCase(case_id=cid, domain=domain, customer_name=name,
                         vector_case_url=f"https://vector.example.com/cases/{cid}",
                         sales_specialist_email="maria.sales@example.com", **case),
    )
    s.updated_at = _now() - timedelta(hours=hours)
    return s


ORDER_FORM = lambda: Document(                                                                     # noqa: E731
    doc_id="order_form.pdf", doc_type="order_form", ocr_confidence=0.93,
    extracted_fields={"customer_name": "Northwind Traders", "end_date": "2026-12-31",
                      "skus": [{"sku_id": "GWS-BS", "sku_name": "Business Standard", "quantity": 500},
                               {"sku_id": "GWS-BP", "sku_name": "Business Plus", "quantity": 50}]},
)


def seed() -> dict[str, RenewalState]:
    out: dict[str, RenewalState] = {}

    # The case you walk end to end. It starts at RESEARCH; the orchestrator builds the baseline.
    hero = _case(HERO, "Northwind Traders", RenewalStage.RESEARCH, hours=2, chat_space_id=None)
    hero.case.documents = [ORDER_FORM()]
    out[HERO] = hero

    # A document the reader was unsure about.
    contoso = _case("2002", "Contoso Ltd", RenewalStage.RESEARCH, hours=26)
    contoso.case.documents = [Document(
        doc_id="renewal_order.pdf", doc_type="order_form", ocr_confidence=0.81,
        extracted_fields={"customer_name": "Contoso Ltd", "end_date": "2027-03-31", "seats": 1200,
                          "signers": "J. Alvarez"},
        doubtful_fields=["end_date", "seats"])]
    contoso.add_checkpoint(CheckpointType.FIELD_REVIEW, "Review 2 doubtful field(s) in renewal_order.pdf",
                           key="renewal_order.pdf")
    out["2002"] = contoso

    # A live-mode quote (has a Vector quote ID) with validation findings; approving "submits" to the fake.
    adv = _case("2003", "Adventure Works", RenewalStage.QUOTE, hours=5, shadow=False,
                opportunity_id="OPP-5521", quote_id="Q-7714")
    adv.quote = RenewalQuote(
        quote_id="Q-7714", opportunity_id="OPP-5521", domain=adv.case.domain,
        start_date=date(2027, 1, 1), end_date=date(2027, 12, 31), term_months=12, billing_frequency="annual",
        legal_entity_id="LE-310", legal_entity_name="Adventure Works Cycles Inc", billing_account_id="BA-88",
        contact_id="C-41", total_value=103680.0,
        lines=[QuoteLine(sku_id="GWS-BS", sku_name="Business Standard", quantity=750, list_price=14.4, discount=20.0,
                         net_price=11.52, entitlement_id=None,
                         ramps=[SkuRamp(year=1, quantity=750, discount=20.0, net_price=11.52, total_value=103680.0)])])
    adv.skyvine_request_text = "Skyvine request: 750 x Google Workspace Business Standard, 12 months, 20% discount"
    adv.add_checkpoint(CheckpointType.QUOTE_REVIEW, "Review and submit the quote in Vector. (1 validation issue)", payload={
        "issues": [{"code": "MISSING_ENTITLEMENT", "message": "SKU GWS-BS has no entitlement attached.",
                    "route": "cpq_bug"}],
        "explanation": "The Business Standard line has no entitlement. Attach the existing entitlement in Vector, "
                       "or file a CPQ bug if it is not offered.",
        "approval_reason": "Renewal of 750 Business Standard seats for Adventure Works, 12 months, 20% discount "
                           "as approved in Skyvine.",
    })
    out["2003"] = adv

    # A provisioned live case waiting for the close-out update.
    fab = _case("2004", "Fabrikam Inc", RenewalStage.CLOSE, hours=1, shadow=False, opportunity_id="OPP-4410",
                quote_id="Q-6602", chat_space_id="spaces/FABRIKAM", skyvine_request_id="SV-3391")
    fab.agreement_draft_id, fab.booking_order_id, fab.provisioning_ok = "AGR-9013", "ORD-55120", True
    fab.quote = RenewalQuote(quote_id="Q-6602", opportunity_id="OPP-4410", domain=fab.case.domain,
                             term_months=24, total_value=138240.0)
    fab.add_checkpoint(CheckpointType.CLOSE_OUT, "Post close-out update and close the Vector case.", payload={
        "draft_message": "Provisioning is complete: 500 Business Standard licences are live on fabrikam.example.com.\n"
                         "Quote Q-6602, order ORD-55120. Thanks all."})
    out["2004"] = fab

    # Adding a checkpoint stamps "now"; set how long each has been waiting (the queue shows oldest first).
    for cid, hours in {"2002": 26, "2003": 5, "2004": 1}.items():
        out[cid].updated_at = _now() - timedelta(hours=hours)
    return out


# ── fakes for the systems around the orchestrator ─────────────────────────────

async def _pause() -> None:
    await asyncio.sleep(DELAY)


class FakeFetcher:
    async def fetch(self, case_id, domain):
        await _pause()
        return {"google_admin": {}, "oreo": {}, "cloud_orders_reporting": {}}


PROFILES = {
    "Northwind": dict(
        contract=(datetime(2025, 1, 1), datetime(2026, 12, 31)), conflicts=[
            "contract_end: Admin says 2026-12-31, Oreo says 2027-01-15",
            "partner_margin: Oreo says 10%, Cloud Orders Reporting says 12%."], margin=10.0,
        question="Two legal entities closed deals with Northwind in the last 24 months. Which one is this renewal for?",
        candidates=[
            {"legal_entity_id": "LE-100", "legal_entity_name": "Northwind Traders Inc", "contact_id": "C-1",
             "contact_name": "Ann Lee", "billing_account_id": "BA-9", "ppid": "PP-1", "close_date": "2025-06-30"},
            {"legal_entity_id": "LE-200", "legal_entity_name": "Northwind EMEA GmbH", "contact_id": "C-2",
             "contact_name": "Bob Roy", "billing_account_id": "BA-7", "ppid": "PP-2", "close_date": "2024-11-02"}]),
    "Contoso": dict(
        contract=(datetime(2025, 4, 1), datetime(2027, 3, 31)), conflicts=[
            "contract_end: Admin says 2027-03-31, Oreo says 2027-04-15"], margin=0.0,
        question="Two legal entities closed deals with Contoso in the last 24 months. Which one is this renewal for?",
        candidates=[
            {"legal_entity_id": "LE-410", "legal_entity_name": "Contoso Ltd", "contact_id": "C-11",
             "contact_name": "Dana Cruz", "billing_account_id": "BA-21", "ppid": "PP-11", "close_date": "2025-03-28"},
            {"legal_entity_id": "LE-420", "legal_entity_name": "Contoso Europe SARL", "contact_id": "C-12",
             "contact_name": "Luc Moreau", "billing_account_id": "BA-22", "ppid": "PP-12", "close_date": "2024-09-14"}]),
}


def _profile(customer_name: str) -> dict:
    return PROFILES.get((customer_name or "").split()[0], PROFILES["Northwind"])


class FakeReconciliation:
    async def reconcile(self, *, case_id, **kw):
        await _pause()
        case = STATES[case_id].case
        p = _profile(case.customer_name)
        return PriorContractData(
            domain=case.domain, subscription_id="SUB-" + case_id, plan="Business Standard",
            channel=Channel.DIRECT, billing_frequency="annual", partner_margin=p["margin"],
            contract_start=p["contract"][0], contract_end=p["contract"][1],
            discounts={"GWS-BS": 20.0, "GWS-BP": 15.0}, source_conflicts=list(p["conflicts"]),
            sources=["google_admin", "oreo", "cloud_orders_reporting"],
        )


class FakeResolver:
    async def resolve(self, *, customer_name=None, **kw):
        await _pause()
        p = _profile(customer_name)
        return {"auto_resolved": False, "analyst_question": p["question"],
                "reasoning": " and ".join(c["legal_entity_name"] for c in p["candidates"]) + " both appear on stage-4 deals.",
                "candidates": p["candidates"],
                "proposal": {k: p["candidates"][0][k] for k in ("legal_entity_id", "contact_id")}}


class FakeAutomator:
    async def create_opportunity(self, state, entity):
        await _pause()
        return "OPP-" + state.case_id


class FakeSkyvine:
    async def fill(self, *, state, approved_skus, list_prices):
        await _pause()
        lines = "; ".join(f"{s['quantity']} x {s['sku_name']} at {s['discount']:g}% off" for s in approved_skus)
        return {"text": f"Skyvine request for {state.case.customer_name}: {lines}.", "request_id": None}


class FakeQuoteBuilder:
    async def build(self, *, case_id, opportunity_id, domain, baseline, entity_resolution, approved_skus, shadow_mode):
        await _pause()
        term = baseline.term_months if baseline else 12
        lines, total = [], 0.0
        for s in approved_skus:
            years = max(term // 12, 1)
            disc = [d["discount"] for d in s.get("year_discounts", [])] or [s["discount"]] * years
            ramps = []
            for y, d in enumerate(disc, start=1):
                net = round(s["list_price"] * (1 - d / 100), 2)
                ramps.append(SkuRamp(year=y, quantity=s["quantity"], discount=d, net_price=net,
                                     total_value=round(net * s["quantity"] * 12, 2)))
            total += ramps[0].total_value
            lines.append(QuoteLine(
                sku_id=s["sku_id"], sku_name=s["sku_name"], quantity=s["quantity"], list_price=s["list_price"],
                discount=disc[0], net_price=ramps[0].net_price,
                entitlement_id=None if s["sku_id"] == "GWS-BP" else "ENT-" + s["sku_id"], ramps=ramps))
        return RenewalQuote(
            opportunity_id=opportunity_id, domain=domain, term_months=term, billing_frequency="annual",
            start_date=date(2027, 1, 1), end_date=date(2027 + term // 12 - 1, 12, 31),
            legal_entity_id=entity_resolution.get("legal_entity_id"),
            legal_entity_name=entity_resolution.get("legal_entity_name"),
            billing_account_id=entity_resolution.get("billing_account_id"),
            contact_id=entity_resolution.get("contact_id"), total_value=round(total, 2), lines=lines)


class FakeValidator:
    async def validate(self, *, case_id, quote, approved_skus):
        await _pause()
        missing = [line.sku_id for line in quote.lines if not line.entitlement_id]
        issues = [{"code": "MISSING_ENTITLEMENT", "message": f"SKU {sku} has no entitlement attached.",
                   "route": "cpq_bug"} for sku in missing]
        return SimpleNamespace(
            passed=not issues, issues=issues,
            explanations={"combined": "Attach the existing entitlement in Vector, or file a CPQ bug if the SKU is "
                                      "not offered on this account."} if issues else {})


class FakeApprovalDrafter:
    async def draft_approval_reason(self, *, case_id, case_summary, quote):
        await _pause()
        seats = sum(line.quantity for line in quote.lines)
        return (f"Renewal for {case_summary['domain']}: {seats} seats across {len(quote.lines)} SKU(s), "
                f"{quote.term_months} months, pricing as approved in Skyvine.")


class FakeAgreementDrafter:
    async def draft(self, *, case_id, quote_id, domain, channel, bill_to, ship_to, signer_id, term_months, shadow_mode):
        await _pause()
        return {
            "status": "drafted", "agreement_id": "SHADOW-AGR-ID",
            "cover_note": f"Hi Maria,\n\nPlease review the attached {term_months}-month renewal agreement for "
                          f"{domain}. Next step: confirm the draft with the customer and tell us when it is agreed.\n\n"
                          "Thanks,\nSSM Renewals",
            "terms": {"contract_type": "standard_renewal", "term_months": term_months, "term_reset": False,
                      "clause_options": []},
        }


EVENTS: dict[str, set[str]] = {}   # outside-world events the chat can trigger: "approval", "provisioning"


class FakeApprovalTracker:
    """Waits for the deal-room approval until the demo says it arrived."""

    async def check(self, state):
        return {"approved": "approval" in EVENTS.get(state.case_id, ()), "needs_nudge": False}

    async def alert_on_approval(self, state):
        return None


class FakeBookingMonitor:
    """Booking and provisioning are done by other systems; the demo says when."""

    async def check_booking(self, *, case_id, quote_id):
        if "provisioning" in EVENTS.get(case_id, ()):
            return {"provisioning_ok": True, "order_id": "ORD-" + case_id}
        return {"provisioning_ok": False}


class FakeComms:
    async def draft_milestone_update(self, *, case_id, milestone, context):
        await _pause()
        return (f"Provisioning is complete for {context.get('domain')}. Licences are live and the renewal is closed "
                "out. Thank you all.")


class Store:
    """In-memory stand-in for Firestore with the same interface (including the stale-save refusal)."""

    async def load(self, case_id):
        s = STATES.get(case_id)
        return s.model_copy(deep=True) if s else None

    async def save(self, state):
        state.version += 1
        STATES[state.case_id] = state

    async def record_effect(self, state, key, value):
        state.effects[key] = value

    async def list_with_pending(self):
        return [s.model_copy(deep=True) for s in STATES.values()]


async def fake_submit(quote_id, reason):
    OUTBOX.append({"to": "Vector", "action": "submit quote", "quote_id": quote_id, "approval_reason": reason})


async def fake_post(space, text):
    OUTBOX.append({"to": "Google Chat", "space": space, "text": text})


async def demo_user() -> Identity:
    return Identity(email=ANALYST, verified=True)


# ── the app ───────────────────────────────────────────────────────────────────

store = Store()
orch = RenewalOrchestrator.__new__(RenewalOrchestrator)
orch._store, orch._workspace = store, MagicMock()
orch._contract_fetcher, orch._reconciliation = FakeFetcher(), FakeReconciliation()
orch._entity_resolver, orch._stage_automator = FakeResolver(), FakeAutomator()
orch._skyvine_filler, orch._quote_builder = FakeSkyvine(), FakeQuoteBuilder()
orch._quote_validator, orch._approval_drafter = FakeValidator(), FakeApprovalDrafter()
orch._agreement_drafter, orch._sales_comms = FakeAgreementDrafter(), FakeComms()
orch._approval_tracker, orch._booking_monitor = FakeApprovalTracker(), FakeBookingMonitor()

BANNER = (
    '<div style="background:#1f3a8a;color:#fff;padding:6px 14px;font:13px system-ui;display:flex;gap:14px;'
    'align-items:center"><b>DEMO</b><span>Sample data. Nothing is sent to Vector, Skyvine or Chat '
    '(<a href="/demo/outbox" target="_blank" style="color:#bcd">what would have been sent</a>).</span>'
    '<span style="flex:1"></span><a href="/demo/reset" style="color:#fff">Reset demo</a></div>'
)

MARIA = "maria.sales@example.com"
_BS = {"sku_id": "GWS-BS", "sku_name": "Business Standard", "quantity": 500}
_BP = {"sku_id": "GWS-BP", "sku_name": "Business Plus", "quantity": 50}

# What the chat assistant says and does at each screen. "decision" is exactly what an analyst's clicks would send.
STEPS: list[dict] = [
    dict(id="n1", group="main", n=1, case="2001", customer="Northwind", type="baseline_conflicts",
         title="Confirm the renewal baseline",
         before="Google Admin, Oreo and Cloud Orders Reporting disagree on the contract end date and the partner margin. "
                "Nothing is built on a baseline you have not confirmed.",
         does="choose 2026-12-31 (Admin) for the end date and 10% (Oreo) for the margin, then confirm the baseline.",
         then="Baseline confirmed. The system now asks for the year-by-year pricing agreed with sales.",
         decision={"baseline": {"contract_end": "2026-12-31", "partner_margin": 10.0}}),
    dict(id="n2", group="main", n=2, case="2001", customer="Northwind", type="pricing_confirm",
         title="Confirm pricing with the sales specialist",
         before="Each SKU needs a discount per contract year, agreed with sales. Who confirmed it, and how, is recorded.",
         does=f"enter 20% / 25% for Business Standard and 15% / 15% for Business Plus, confirmed with {MARIA} by chat.",
         then="Pricing confirmed. The agent now looks for the legal entity and found two it cannot choose between.",
         decision={"confirmed": True, "confirmed_with": MARIA, "method": "chat",
                   "skus": [{**_BS, "discounts": [20, 25]}, {**_BP, "discounts": [15, 15]}]}),
    dict(id="n3", group="main", n=3, case="2001", customer="Northwind", type="entity_choice",
         title="Choose the legal entity and contact",
         before="Two past deals match: Northwind Traders Inc (US) and Northwind EMEA GmbH. The agent will not guess.",
         does="pick Northwind Traders Inc (contact Ann Lee).",
         then="Entity saved. The Vector opportunity is created and the case asks for Skyvine-approved pricing.",
         decision={"candidate_index": 0}),
    dict(id="n4", group="main", n=4, case="2001", customer="Northwind", type="skyvine_pricing",
         title="Skyvine-approved pricing",
         before="The rows are pre-filled from the order form and the pricing you just confirmed. A two-year term needs two "
                "yearly discounts per SKU.",
         does="enter list prices 14.40 and 21.60, the confirmed discounts and approval reference SV-3391.",
         then="Pricing saved. The quote is built and checked; it has a validation finding to look at.",
         decision={"approval_ref": "SV-3391", "skus": [{**_BS, "list_price": 14.4, "year_discounts": [20, 25]},
                                                       {**_BP, "list_price": 21.6, "year_discounts": [15, 15]}]}),
    dict(id="n5", group="main", n=5, case="2001", customer="Northwind", type="quote_review",
         title="Review the quote",
         before="The quote built from that pricing. One SKU has no entitlement; you cannot approve with an unacknowledged "
                "issue or a [MISSING] placeholder in the reason.",
         does="tick the acknowledgement and approve (shadow), keeping the drafted approval reason.",
         then="Approved in shadow mode: nothing was submitted. Next the agreement needs its parties.",
         decision={"action": "approve", "acknowledged_issues": True, "approval_reason": "@proposed"}),
    dict(id="n6", group="main", n=6, case="2001", customer="Northwind", type="agreement_review", key="parties_needed",
         title="Who is the agreement with?",
         before="Nothing is drafted with empty parties, so the system asks first.",
         does="enter bill-to LE-100 / BA-9, ship-to LE-100 and signer C-1, then draft the agreement.",
         then="Agreement drafted, with a cover note for the sales specialist.",
         decision={"bill_to": {"legal_entity_id": "LE-100", "billing_account_id": "BA-9"},
                   "ship_to": {"legal_entity_id": "LE-100"}, "signer_id": "C-1"}),
    dict(id="n7", group="main", n=7, case="2001", customer="Northwind", type="agreement_review", key="drafted",
         title="Review the agreement draft",
         before="The draft and the cover note. You confirm it was agreed with the customer, or send it back for a re-draft.",
         does=f"confirm the draft with {MARIA}, by email.",
         then="Draft confirmed. The last step is the close-out update.",
         decision={"action": "confirm", "confirmed": True, "confirmed_with": MARIA, "method": "email"}),
    dict(id="n8", group="main", n=8, case="2001", customer="Northwind", type="close_out",
         title="Close out",
         before="A draft update for sales. The case closes only when you say Vector is closed.",
         does="mark the update as posted by you and tick that the case is closed in Vector.",
         then="Case closed. It has left the queue.",
         decision={"post_method": "manual", "vector_case_closed": True}),
    # ── Contoso Ltd: starts at a doubtful document, then runs the whole pipeline ──
    dict(id="c1", group="contoso", n=1, case="2002", customer="Contoso", kind="doc", title="Document the reader was unsure about",
         before="Two extracted fields were flagged as doubtful. Low-confidence reads are never silently trusted.",
         does="correct seats to 1250 and confirm the end date as read.",
         then="Both fields reviewed. The system now builds the baseline from the three source systems.",
         decision={"doc_id": "renewal_order.pdf", "corrections": {"seats": 1250}, "confirmed": ["end_date"]}),
    dict(id="c2", group="contoso", n=2, case="2002", customer="Contoso", type="baseline_conflicts",
         title="Confirm the renewal baseline",
         before="Google Admin says the contract ends 2027-03-31, Oreo says 2027-04-15. The document you just reviewed "
                "agrees with Admin.",
         does="choose 2027-03-31 (Admin) and confirm the baseline.",
         then="Baseline confirmed.",
         decision={"baseline": {"contract_end": "2027-03-31", "partner_margin": 0.0}}),
    dict(id="c3", group="contoso", n=3, case="2002", customer="Contoso", type="pricing_confirm",
         title="Confirm pricing with the sales specialist",
         before="A 24-month term needs a discount for each of the two years, agreed with sales.",
         does=f"enter 10% / 12% for Business Standard (1150 seats) and 8% / 8% for Business Plus (100 seats), confirmed "
              f"with {MARIA} by chat. That is the corrected 1250 seats.",
         then="Pricing confirmed. The agent now looks for the legal entity.",
         decision={"confirmed": True, "confirmed_with": MARIA, "method": "chat",
                   "skus": [{**_BS, "quantity": 1150, "discounts": [10, 12]}, {**_BP, "quantity": 100, "discounts": [8, 8]}]}),
    dict(id="c4", group="contoso", n=4, case="2002", customer="Contoso", type="entity_choice",
         title="Choose the legal entity and contact",
         before="Contoso Ltd and Contoso Europe SARL both appear on past deals. The agent will not guess.",
         does="pick Contoso Ltd (contact Dana Cruz).",
         then="Entity saved and the opportunity created. Next: Skyvine-approved pricing.",
         decision={"candidate_index": 0}),
    dict(id="c5", group="contoso", n=5, case="2002", customer="Contoso", type="skyvine_pricing",
         title="Skyvine-approved pricing",
         before="Rows are pre-filled from the pricing just confirmed.",
         does="enter list prices 14.40 and 21.60, the confirmed discounts and approval reference SV-4120.",
         then="Pricing saved. The quote is built and checked.",
         decision={"approval_ref": "SV-4120", "skus": [{**_BS, "quantity": 1150, "list_price": 14.4, "year_discounts": [10, 12]},
                                                       {**_BP, "quantity": 100, "list_price": 21.6, "year_discounts": [8, 8]}]}),
    dict(id="c6", group="contoso", n=6, case="2002", customer="Contoso", type="quote_review",
         title="Review the quote",
         before="The quote built from that pricing. Business Plus has no entitlement, so there is a validation finding.",
         does="acknowledge it and approve (shadow), keeping the drafted approval reason.",
         then="Approved in shadow mode; nothing was submitted. Next the agreement needs its parties.",
         decision={"action": "approve", "acknowledged_issues": True, "approval_reason": "@proposed"}),
    dict(id="c7", group="contoso", n=7, case="2002", customer="Contoso", type="agreement_review", key="parties_needed",
         title="Who is the agreement with?",
         before="Nothing is drafted with empty parties.",
         does="enter bill-to LE-410 / BA-21, ship-to LE-410 and signer C-11, then draft the agreement.",
         then="Agreement drafted, with a cover note for sales.",
         decision={"bill_to": {"legal_entity_id": "LE-410", "billing_account_id": "BA-21"},
                   "ship_to": {"legal_entity_id": "LE-410"}, "signer_id": "C-11"}),
    dict(id="c8", group="contoso", n=8, case="2002", customer="Contoso", type="agreement_review", key="drafted",
         title="Review the agreement draft",
         before="Confirm the draft was agreed with the customer, or send it back.",
         does=f"confirm the draft with {MARIA}, by email.",
         then="Draft confirmed. The last step is the close-out update.",
         decision={"action": "confirm", "confirmed": True, "confirmed_with": MARIA, "method": "email"}),
    dict(id="c9", group="contoso", n=9, case="2002", customer="Contoso", type="close_out", title="Close out",
         before="A draft update for sales. The case closes only when you say Vector is closed.",
         does="mark the update as posted by you and tick that the case is closed in Vector.",
         then="Case closed. It has left the queue.",
         decision={"post_method": "manual", "vector_case_closed": True}),
    # ── Adventure Works: a live case, so it also waits on outside systems ──
    dict(id="a1", group="adventure", n=1, case="2003", customer="Adventure Works", type="quote_review",
         title="Review and submit the quote", outbox=True,
         before="This case is live: it has a Vector quote ID, so approving submits the quote. It has one validation finding.",
         does="acknowledge the finding and approve and submit.",
         then="Quote Q-7714 submitted (to the stand-in; see the call below). The case now waits for the deal-room approval.",
         decision={"action": "approve", "acknowledged_issues": True,
                   "approval_reason": "Renewal of 750 seats, 12 months, 20% discount."}),
    dict(id="a2", group="adventure", n=2, case="2003", customer="Adventure Works", kind="event", event="approval",
         when_stage="approval", title="Deal-room approval (outside system)",
         before="Nothing for the analyst to do: approvers sign off in the deal room. The system polls and nudges them.",
         does="simulate the approvers signing off.",
         then="Approval received. The case moves on to the agreement and needs its parties.", decision={}),
    dict(id="a3", group="adventure", n=3, case="2003", customer="Adventure Works", type="agreement_review", key="parties_needed",
         title="Who is the agreement with?",
         before="Nothing is drafted with empty parties.",
         does="enter bill-to LE-310 / BA-88, ship-to LE-310 and signer C-41 (from the quote).",
         then="Agreement created in Vector (stand-in) with a cover note for sales.",
         decision={"bill_to": {"legal_entity_id": "LE-310", "billing_account_id": "BA-88"},
                   "ship_to": {"legal_entity_id": "LE-310"}, "signer_id": "C-41"}),
    dict(id="a4", group="adventure", n=4, case="2003", customer="Adventure Works", type="agreement_review", key="drafted",
         title="Review the agreement draft",
         before="Confirm the draft was agreed with the customer, or send it back.",
         does=f"confirm the draft with {MARIA}, by email.",
         then="Draft confirmed. Now the order has to be booked and provisioned by the other systems.",
         decision={"action": "confirm", "confirmed": True, "confirmed_with": MARIA, "method": "email"}),
    dict(id="a5", group="adventure", n=5, case="2003", customer="Adventure Works", kind="event", event="provisioning",
         when_stage="close", title="Booking and provisioning (outside system)",
         before="Nothing for the analyst to do: the booking monitor watches for the order and the licences going live.",
         does="simulate the booking and provisioning completing.",
         then="Provisioning confirmed (order ORD-2003). The close-out update is drafted for you.", decision={}),
    dict(id="a6", group="adventure", n=6, case="2003", customer="Adventure Works", type="close_out", title="Close out",
         before="The drafted update to sales. The case closes only when you say Vector is closed.",
         does="mark the update as posted by you and tick that the case is closed in Vector.",
         then="Case closed. It has left the queue.",
         decision={"post_method": "manual", "vector_case_closed": True}),
    # ── Fabrikam Inc: already provisioned, so only the close-out is left ──
    dict(id="f1", group="fabrikam", n=1, case="2004", customer="Fabrikam", type="close_out",
         title="Close out (post to Chat)", outbox=True,
         before="This live case is already provisioned (order ORD-55120), so close-out is the only screen left. The update "
                "can be posted straight to the Chat space of the case.",
         does="post the update to the Chat space and tick that Vector is closed.",
         then="Posted (to the stand-in; see below) and the case is closed.",
         decision={"post_method": "chat", "vector_case_closed": True,
                   "message": "Provisioning is complete for fabrikam.example.com. Licences are live."}),
]


def step_open(step: dict) -> bool:
    """Is this step's screen (or outside event) the one the case is waiting on right now?"""
    s = STATES.get(step["case"])
    if s is None:
        return False
    opened = [c for c in s.checkpoints if c.is_open]
    if step.get("kind") == "doc":
        return any(d.doubtful_fields for d in s.case.documents)
    if step.get("kind") == "event":
        return str(s.stage) == step["when_stage"] and not opened and step["event"] not in EVENTS.get(s.case_id, ())
    return any(c.type == step["type"] and (not step.get("key") or c.key == step["key"]) for c in opened)


def next_step(group: str) -> dict | None:
    return next((st for st in STEPS if st["group"] == group and step_open(st)), None)


CHAT = (Path(__file__).parent / "chat.html").read_text(encoding="utf-8")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    await reset_state()
    print(f"\n  Demo ready: http://localhost:{PORT}/review   (walkthrough: demo/WALKTHROUGH.md)\n")
    yield


app = FastAPI(title="GWS SSM review demo", lifespan=lifespan)


@app.get("/", include_in_schema=False)
async def home() -> RedirectResponse:
    return RedirectResponse("/review")


@app.get("/review", include_in_schema=False)       # registered before the router's own, so it wins
async def review_page() -> HTMLResponse:
    html = Path(_PAGE).read_text(encoding="utf-8")
    html = html.replace("<body>", "<body>" + BANNER, 1)
    return HTMLResponse(html.replace("</body>", CHAT + "</body>", 1))


@app.get("/demo/steps", include_in_schema=False)
async def steps() -> dict:
    return {"steps": STEPS}


@app.get("/demo/next/{group}", include_in_schema=False)
async def next_for(group: str) -> dict:
    st = next_step(group)
    return {"step": st["id"] if st else None}


@app.post("/demo/event/{case_id}/{event}", include_in_schema=False)
async def event(case_id: str, event: str) -> dict:
    """An outside system finishes (deal-room approval, booking and provisioning); the case carries on."""
    if event not in ("approval", "provisioning") or case_id not in STATES:
        raise HTTPException(404, "unknown case or event")
    EVENTS.setdefault(case_id, set()).add(event)
    await orch.run_to_wait(case_id)
    return {"ok": True, "stage": str(STATES[case_id].stage)}


async def reset_state() -> None:
    STATES.clear()
    STATES.update(seed())
    OUTBOX.clear()
    EVENTS.clear()
    await orch.run_to_wait(HERO)    # builds the Northwind baseline, then asks for pricing confirmation
    STATES[HERO].updated_at = _now() - timedelta(hours=30)   # the oldest, so it is first in the queue


@app.get("/demo/reset", include_in_schema=False)
async def reset() -> RedirectResponse:
    await reset_state()
    return RedirectResponse("/review")


@app.get("/demo/outbox")
async def outbox() -> dict:
    return {"note": "Calls the real system would have made. Nothing was sent.", "outbox": OUTBOX}


app.include_router(build_router(store, run_case=orch.run_to_wait, submit_quote=fake_submit, post_update=fake_post,
                                authenticate=demo_user))


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="127.0.0.1", port=PORT, log_level="warning")
