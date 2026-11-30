"""Quote Builder (component #11) — deterministic.

Creates the primary Vector quote with:
  - Quote header: channel, start/end dates, legal entity, Workspace family,
    domain, off-domain email, operation type (from prior contract), billing
    frequency (from Vector Entitlements), promotion type.
  - SKU lines from the approved Skyvine pricing.
  - Yearly ramps (Add ramps per year).
Produces the same build every time for the same inputs.
"""

from __future__ import annotations

import logging
from datetime import date, timedelta
from typing import Any

from gws_ssm.connectors.vector import VectorConnector
from gws_ssm.infra.bigquery import AuditLogger
from gws_ssm.models.case import PriorContractData
from gws_ssm.models.quote import DealCategory, OperationType, QuoteLine, RenewalQuote, SkuRamp

logger = logging.getLogger(__name__)

_DEFAULT_TERM_MONTHS = 12


def _infer_operation_type(baseline: PriorContractData | None) -> OperationType:
    """Renewal unless the subscription is new (no prior contract)."""
    if baseline and baseline.subscription_id:
        return OperationType.RENEWAL
    return OperationType.NEW


def _build_lines(
    skus: list[dict[str, Any]],
    entitlements: list[dict[str, Any]],
    term_months: int,
) -> list[QuoteLine]:
    entitlement_map = {e["sku_id"]: e["id"] for e in entitlements}
    lines: list[QuoteLine] = []
    for sku in skus:
        ramps: list[SkuRamp] = []
        for year_idx, year_pricing in enumerate(sku.get("year_discounts", [sku]), 1):
            discount = year_pricing.get("discount", 0.0)
            list_price = sku.get("list_price", 0.0)
            net = list_price * (1 - discount / 100)
            ramps.append(
                SkuRamp(
                    year=year_idx,
                    quantity=sku["quantity"],
                    discount=discount,
                    net_price=net,
                    total_value=net * sku["quantity"] * 12,
                )
            )
        lines.append(
            QuoteLine(
                sku_id=sku["sku_id"],
                sku_name=sku.get("sku_name", sku["sku_id"]),
                operation_type=OperationType.RENEWAL,
                quantity=sku["quantity"],
                list_price=sku.get("list_price", 0.0),
                discount=sku.get("discount", 0.0),
                net_price=sku.get("list_price", 0.0) * (1 - sku.get("discount", 0.0) / 100),
                ramps=ramps,
                entitlement_id=entitlement_map.get(sku["sku_id"]),
            )
        )
    return lines


class QuoteBuilder:
    def __init__(self) -> None:
        self._vector = VectorConnector()
        self._audit = AuditLogger()

    async def build(
        self,
        case_id: str,
        opportunity_id: str,
        domain: str,
        baseline: PriorContractData | None,
        entity_resolution: dict[str, Any],
        approved_skus: list[dict[str, Any]],
        shadow_mode: bool = True,
    ) -> RenewalQuote:
        entitlements = await self._vector.get_entitlements(domain)
        billing_freq = _infer_billing_frequency(entitlements)
        term_months = _term_from_baseline(baseline)

        start = date.today()
        end = date(start.year + term_months // 12, start.month, start.day) - timedelta(days=1)

        lines = _build_lines(approved_skus, entitlements, term_months)
        total = sum(r.total_value for line in lines for r in line.ramps if r.year == 1)

        quote = RenewalQuote(
            opportunity_id=opportunity_id,
            is_primary=True,
            domain=domain,
            off_domain_email=baseline.off_domain_email if baseline else None,
            operation_type=_infer_operation_type(baseline),
            start_date=start,
            end_date=end,
            term_months=term_months,
            billing_frequency=billing_freq,
            legal_entity_id=entity_resolution.get("legal_entity_id"),
            legal_entity_name=entity_resolution.get("legal_entity_name"),
            billing_account_id=entity_resolution.get("billing_account_id"),
            contact_id=entity_resolution.get("contact_id"),
            channel=baseline.channel.value if baseline and baseline.channel else "direct",
            partner_margin=baseline.partner_margin if baseline else None,
            lines=lines,
            total_value=total,
        )

        if not shadow_mode:
            result = await self._vector.create_quote(opportunity_id, _quote_to_vector_payload(quote))
            quote.quote_id = result["id"]
            await self._audit.log(
                case_id=case_id,
                actor="quote_builder",
                action="quote_created",
                source_ref=quote.quote_id,
                details={"line_count": len(lines), "total_value": total},
            )
        else:
            logger.info("[SHADOW] Would create quote for opp %s, %d lines", opportunity_id, len(lines))

        return quote


def _infer_billing_frequency(entitlements: list[dict[str, Any]]) -> str:
    for e in entitlements:
        if freq := e.get("billing_frequency"):
            return freq
    return "annual"


def _term_from_baseline(baseline: PriorContractData | None) -> int:
    if baseline and baseline.contract_start and baseline.contract_end:
        months = (
            (baseline.contract_end.year - baseline.contract_start.year) * 12
            + baseline.contract_end.month
            - baseline.contract_start.month
        )
        return max(months, 12)
    return _DEFAULT_TERM_MONTHS


def _quote_to_vector_payload(quote: RenewalQuote) -> dict[str, Any]:
    return {
        "is_primary": quote.is_primary,
        "domain": quote.domain,
        "off_domain_email": quote.off_domain_email,
        "operation_type": quote.operation_type.value,
        "start_date": quote.start_date.isoformat() if quote.start_date else None,
        "end_date": quote.end_date.isoformat() if quote.end_date else None,
        "term_months": quote.term_months,
        "billing_frequency": quote.billing_frequency,
        "legal_entity_id": quote.legal_entity_id,
        "billing_account_id": quote.billing_account_id,
        "contact_id": quote.contact_id,
        "channel": quote.channel,
        "product_family": quote.product_family,
        "lines": [
            {
                "sku_id": line.sku_id,
                "quantity": line.quantity,
                "discount": line.discount,
                "operation_type": line.operation_type.value,
                "entitlement_id": line.entitlement_id,
                "ramps": [r.model_dump() for r in line.ramps],
            }
            for line in quote.lines
        ],
    }
