"""Skyvine Request Filler (component #9) — deterministic.

Fills the ~30 Pricing Desk fields from Vector data, the renewal baseline
and the DPO/list-price sheet. The analyst submits; Skyvine API fallback
returns a pre-filled text block.
"""

from __future__ import annotations

import logging
from typing import Any

from gws_ssm.config import get_settings
from gws_ssm.connectors.skyvine import SkyvineFallback, SkyvineConnector
from gws_ssm.infra.bigquery import AuditLogger
from gws_ssm.models.case import PriorContractData
from gws_ssm.models.renewal_state import RenewalState

logger = logging.getLogger(__name__)

_settings = get_settings()


class SkyvineRequestFiller:
    def __init__(self) -> None:
        self._connector = SkyvineConnector()
        self._fallback = SkyvineFallback()
        self._audit = AuditLogger()

    async def fill(
        self,
        state: RenewalState,
        approved_skus: list[dict[str, Any]],
        list_prices: dict[str, float],
        use_case: str = "Annual renewal",
    ) -> dict[str, Any]:
        """Return a filled Skyvine payload (API) or pre-filled text (fallback)."""
        baseline = state.prior_contract
        case = state.case

        payload = {
            "customer_domain": case.domain,
            "rep_email": case.sales_specialist_email or "",
            "use_case": use_case,
            "skus": approved_skus,
            "term_months": _term(baseline),
            "current_contract_id": baseline.subscription_id if baseline else None,
            "partner_margin": baseline.partner_margin if baseline else None,
            "discounts": {s["sku_id"]: s.get("discount", 0.0) for s in approved_skus},
            "list_prices": list_prices,
            "billing_frequency": baseline.billing_frequency if baseline else "annual",
        }

        try:
            result = await self._connector.submit_pricing_request(payload)
            skyvine_id = result.get("id")
            await self._audit.log(
                case_id=state.case_id,
                actor="skyvine_filler",
                action="skyvine_request_submitted",
                source_ref=skyvine_id,
            )
            return {"mode": "api", "request_id": skyvine_id, "payload": payload}
        except Exception as exc:
            logger.warning("Skyvine API unavailable (%s); using fallback text", exc)
            text = self._fallback.build_request_text(
                domain=case.domain,
                skus=approved_skus,
                term_months=_term(baseline),
                discount=approved_skus[0].get("discount", 0.0) if approved_skus else 0.0,
                partner_margin=baseline.partner_margin if baseline else None,
                use_case=use_case,
                current_contract_id=baseline.subscription_id if baseline else None,
                list_prices=list_prices,
                rep_email=case.sales_specialist_email or "",
            )
            await self._audit.log(
                case_id=state.case_id,
                actor="skyvine_filler",
                action="skyvine_fallback_text_built",
            )
            return {"mode": "fallback", "text": text, "payload": payload}


def _term(baseline: PriorContractData | None) -> int:
    if baseline and baseline.contract_start and baseline.contract_end:
        return max(
            (baseline.contract_end.year - baseline.contract_start.year) * 12
            + baseline.contract_end.month
            - baseline.contract_start.month,
            12,
        )
    return 12
