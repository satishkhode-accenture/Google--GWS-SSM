"""Quote Validator (component #12) — hybrid.

Rule-based checks with Gemini-generated explanations for each issue.
Routes exceptions per the GWS SSM ticket-creation SOP:
  - Missing/incorrect entitlement → CPQ System Issue bug in Buganizer
  - Wrong total / net price       → CPQ System Issue bug
  - Partner margin, fast-track    → Exception request + DSS chat
  - Partner margin, elevated      → Deal room note
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

from google.adk.agents import LlmAgent
from google.adk.runners import InMemoryRunner

from gws_ssm.config import get_settings
from gws_ssm.infra.bigquery import AuditLogger
from gws_ssm.models.quote import DealCategory, RenewalQuote

logger = logging.getLogger(__name__)

_settings = get_settings()

_TOLERANCE = 0.01  # 1% tolerance on price checks

_EXPLAIN_INSTRUCTION = """
You are a quote validation assistant for GWS SSM renewals.
Given a list of validation issues found by the rule engine, write a concise
human-readable explanation for each issue that an analyst can include in a
Buganizer CPQ bug or an exception request.
Keep each explanation under 50 words. Be factual and precise.
"""


@dataclass
class ValidationResult:
    passed: bool = True
    issues: list[dict[str, Any]] = field(default_factory=list)
    explanations: dict[str, str] = field(default_factory=dict)

    def add_issue(self, code: str, message: str, route: str, details: dict[str, Any] | None = None) -> None:
        self.passed = False
        self.issues.append({"code": code, "message": message, "route": route, "details": details or {}})


class QuoteValidator:
    def __init__(self) -> None:
        self._audit = AuditLogger()
        self._explain_agent = LlmAgent(
            name="quote_validator_explainer",
            model=_settings.gemini_model,
            instruction=_EXPLAIN_INSTRUCTION,
        )

    async def validate(
        self,
        case_id: str,
        quote: RenewalQuote,
        approved_skus: list[dict[str, Any]],
        deal_category: DealCategory = DealCategory.FAST_TRACK,
    ) -> ValidationResult:
        result = ValidationResult()

        # Rule 1: each line must have an entitlement
        for line in quote.lines:
            if not line.entitlement_id:
                result.add_issue(
                    code="MISSING_ENTITLEMENT",
                    message=f"SKU {line.sku_id} has no entitlement attached.",
                    route="cpq_bug",
                    details={"sku_id": line.sku_id},
                )

        # Rule 2: net price matches approved pricing within tolerance
        approved_map = {s["sku_id"]: s for s in approved_skus}
        for line in quote.lines:
            approved = approved_map.get(line.sku_id)
            if not approved:
                continue
            expected = approved.get("list_price", 0) * (1 - approved.get("discount", 0) / 100)
            if abs(line.net_price - expected) / max(expected, 0.01) > _TOLERANCE:
                result.add_issue(
                    code="PRICE_MISMATCH",
                    message=f"SKU {line.sku_id}: quote net {line.net_price:.4f} ≠ approved {expected:.4f}.",
                    route="cpq_bug",
                    details={"sku_id": line.sku_id, "quote_net": line.net_price, "approved_net": expected},
                )

        # Rule 3: term is consistent with ramps
        for line in quote.lines:
            if line.ramps and len(line.ramps) != quote.term_months // 12:
                result.add_issue(
                    code="RAMP_TERM_MISMATCH",
                    message=f"SKU {line.sku_id}: {len(line.ramps)} ramp(s) for a {quote.term_months}-month term.",
                    route="cpq_bug",
                    details={"sku_id": line.sku_id},
                )

        # Rule 4: partner margin checks
        if quote.partner_margin is not None and quote.partner_margin > 0:
            margin_route = "fast_track_exception" if deal_category == DealCategory.FAST_TRACK else "deal_room"
            result.add_issue(
                code="PARTNER_MARGIN",
                message=f"Partner margin {quote.partner_margin}% requires {margin_route} approval.",
                route=margin_route,
                details={"margin": quote.partner_margin, "deal_category": deal_category.value},
            )

        # Gemini explains each issue
        if result.issues:
            runner = InMemoryRunner(agent=self._explain_agent)
            issues_text = "\n".join(
                f"- [{i['code']}] {i['message']}" for i in result.issues
            )
            explanation_result = await runner.run_async(
                f"Explain these quote validation issues:\n{issues_text}"
            )
            result.explanations = {"combined": explanation_result.final_response or ""}

        await self._audit.log(
            case_id=case_id,
            actor="quote_validator",
            action="quote_validated",
            details={"passed": result.passed, "issue_count": len(result.issues)},
        )
        return result
