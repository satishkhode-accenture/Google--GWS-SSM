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

from fastapi import FastAPI  # noqa: E402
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


class FakeReconciliation:
    async def reconcile(self, **kw):
        await _pause()
        return PriorContractData(
            domain="northwind.example.com", subscription_id="SUB-30417", plan="Business Standard",
            channel=Channel.DIRECT, billing_frequency="annual", partner_margin=10.0,
            contract_start=datetime(2025, 1, 1), contract_end=datetime(2026, 12, 31),
            discounts={"GWS-BS": 20.0, "GWS-BP": 15.0},
            source_conflicts=[
                "contract_end: Admin says 2026-12-31, Oreo says 2027-01-15",
                "partner_margin: Oreo says 10%, Cloud Orders Reporting says 12%.",
            ],
            sources=["google_admin", "oreo", "cloud_orders_reporting"],
        )


class FakeResolver:
    async def resolve(self, **kw):
        await _pause()
        return {
            "auto_resolved": False,
            "analyst_question": "Two legal entities closed deals with Northwind in the last 24 months. Which one is "
                                "this renewal for?",
            "reasoning": "Northwind Traders Inc (US) and Northwind EMEA GmbH both appear on stage-4 deals.",
            "candidates": [
                {"legal_entity_id": "LE-100", "legal_entity_name": "Northwind Traders Inc", "contact_id": "C-1",
                 "contact_name": "Ann Lee", "billing_account_id": "BA-9", "ppid": "PP-1", "close_date": "2025-06-30"},
                {"legal_entity_id": "LE-200", "legal_entity_name": "Northwind EMEA GmbH", "contact_id": "C-2",
                 "contact_name": "Bob Roy", "billing_account_id": "BA-7", "ppid": "PP-2", "close_date": "2024-11-02"},
            ],
            "proposal": {"legal_entity_id": "LE-100", "contact_id": "C-1"},
        }


class FakeAutomator:
    async def create_opportunity(self, state, entity):
        await _pause()
        return "OPP-2001"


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


class FakeApprovalTracker:
    """A submitted quote is waiting for approval in the deal room: nothing yet, so the case waits."""

    async def check(self, state):
        return {"approved": False, "needs_nudge": False}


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
orch._approval_tracker = FakeApprovalTracker()

BANNER = (
    '<div style="background:#1f3a8a;color:#fff;padding:6px 14px;font:13px system-ui;display:flex;gap:14px;'
    'align-items:center"><b>DEMO</b><span>Sample data. Nothing is sent to Vector, Skyvine or Chat '
    '(<a href="/demo/outbox" target="_blank" style="color:#bcd">what would have been sent</a>).</span>'
    '<span style="flex:1"></span><a href="/demo/reset" style="color:#fff">Reset demo</a></div>'
)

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
    return HTMLResponse(html.replace("<body>", "<body>" + BANNER, 1))


async def reset_state() -> None:
    STATES.clear()
    STATES.update(seed())
    OUTBOX.clear()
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
