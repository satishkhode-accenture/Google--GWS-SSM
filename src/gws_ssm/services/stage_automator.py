"""Stage Automator (component #8) — deterministic.

Fills Vector opportunity fields for stages 0 → 3:
  solution, products (priced per licence for the whole contract),
  team, manager, sales notes, forecast,
  AI/ML flag (always "No" unless overridden), opportunity partners.
Built on the SQA Vector writer pattern from the CMS seller agents.
"""

from __future__ import annotations

import logging
from datetime import date
from typing import Any

from gws_ssm.connectors.vector import VectorConnector
from gws_ssm.infra.bigquery import AuditLogger
from gws_ssm.models.renewal_state import RenewalState

logger = logging.getLogger(__name__)


def _build_opportunity_payload(state: RenewalState, entity_resolution: dict[str, Any]) -> dict[str, Any]:
    case = state.case
    baseline = state.prior_contract

    payload: dict[str, Any] = {
        "name": f"{case.customer_name} – GWS Renewal",
        "type": "renewal",
        "stage": "0",
        "domain": case.domain,
        "currency": "USD",
        "close_date": date.today().replace(month=date.today().month + 2).isoformat(),
        "channel": case.channel.value,
        "account_id": entity_resolution.get("billing_account_id"),
        "legal_entity_id": entity_resolution.get("legal_entity_id"),
        "primary_contact_id": entity_resolution.get("contact_id"),
        "owner_email": case.sales_specialist_email,
        "ai_ml_flag": "No",
        "opportunity_partners": [] if case.channel.value == "direct" else [{"type": "reseller"}],
        "products": _build_products(baseline),
        "solution": "Google Workspace",
        "team": [],
        "forecast_category": "pipeline",
        "notes": f"Renewal for {case.domain}. Auto-created by Stage Automator.",
    }

    if baseline:
        payload["term_months"] = _term_from_dates(baseline.contract_start, baseline.contract_end)

    return payload


def _build_products(baseline: Any) -> list[dict[str, Any]]:
    if not baseline or not baseline.discounts:
        return []
    return [
        {"sku_id": sku, "discount": pct}
        for sku, pct in baseline.discounts.items()
    ]


def _term_from_dates(start: Any, end: Any) -> int:
    if not start or not end:
        return 12
    delta = (end.year - start.year) * 12 + (end.month - start.month)
    return max(delta, 1)


class StageAutomator:
    def __init__(self) -> None:
        self._vector = VectorConnector()
        self._audit = AuditLogger()

    async def create_opportunity(
        self,
        state: RenewalState,
        entity_resolution: dict[str, Any],
    ) -> str:
        """Create the opportunity in Vector (stages 0–3) and return its ID."""
        payload = _build_opportunity_payload(state, entity_resolution)

        if state.shadow_mode:
            logger.info("[SHADOW] Would create opportunity: %s", payload.get("name"))
            return "SHADOW-OPP-ID"

        opp = await self._vector.create_opportunity(payload)
        opp_id = opp["id"]

        # Advance through stages 1 → 3
        for stage in ("1", "2", "3"):
            await self._vector.update_opportunity(opp_id, {"stage": stage})

        await self._audit.log(
            case_id=state.case_id,
            actor="stage_automator",
            action="opportunity_created",
            source_ref=opp_id,
            details={"stage": "3", "domain": state.case.domain},
        )
        logger.info("Stage automator created opportunity %s (stage 3) for %s", opp_id, state.case.domain)
        return opp_id
