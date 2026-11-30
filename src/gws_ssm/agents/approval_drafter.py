"""Approval Drafter Agent (component #10).

Checks Skyvine pricing requests for completeness, then drafts:
  - The Skyvine request text (description field)
  - The deal-room approval reason
  - Exception text for fast-track partner-margin requests

Also pre-fills CPQ bug descriptions and DSS chat messages for quote exceptions,
per the GWS SSM ticket-creation SOP.
"""

from __future__ import annotations

import logging
from typing import Any

from google.adk.agents import LlmAgent
from google.adk.runners import InMemoryRunner

from gws_ssm.config import get_settings
from gws_ssm.infra.bigquery import AuditLogger
from gws_ssm.models.quote import DealCategory, RenewalQuote

logger = logging.getLogger(__name__)

_settings = get_settings()

_INSTRUCTION = """
You are the Approval Drafter for GWS SSM renewals at Google.

You receive a renewal case summary and a draft quote. You will be asked to
produce ONE of the following artefacts — the task is specified at the end of
each prompt.

SKYVINE REQUEST TEXT
Check that all mandatory fields are present (quantity, SKU, term, discount,
partner margin, use case). List any missing ones. Then write a concise Skyvine
Pricing Desk request description covering: customer domain, SKUs, quantities,
year-by-year discounts, partner margin, term, and use case.

DEAL ROOM APPROVAL REASON
Write the approval reason for the quote submission in Vector. Cover: deal type
(renewal/upgrade), customer, SKUs, quantities, discounts, term, and any
exceptions. Keep it under 300 words.

FAST-TRACK EXCEPTION TEXT (partner margin)
Write the justification for the fast-track exception request, linking the
Skyvine approval. Also draft the DSS chat message text asking for the
partner-margin update.

CPQ BUG DESCRIPTION
Write the description for a CPQ System Issue bug in Buganizer.
Fields: issue, domain, quote link, agreement IDs. Priority P1, Customer Issue.

Rules:
- Never commit Google to a price or approval; you draft only.
- Use factual, professional language.
- If a field value is missing, write [MISSING] in its place — never guess.
"""


class ApprovalDrafterAgent:
    def __init__(self) -> None:
        self._audit = AuditLogger()
        self._agent = LlmAgent(
            name="approval_drafter",
            model=_settings.gemini_model,
            instruction=_INSTRUCTION,
        )

    async def draft_skyvine_text(
        self,
        case_id: str,
        case_summary: dict[str, Any],
        quote: RenewalQuote,
    ) -> tuple[str, list[str]]:
        """Returns (drafted_text, missing_fields)."""
        runner = InMemoryRunner(agent=self._agent)
        prompt = (
            f"Task: SKYVINE REQUEST TEXT\n\n"
            f"Case summary: {case_summary}\n\n"
            f"Quote: {quote.model_dump()}"
        )
        result = await runner.run_async(prompt)
        text = result.final_response or ""

        missing = [line for line in text.splitlines() if "[MISSING]" in line]
        await self._audit.log(
            case_id=case_id,
            actor="approval_drafter",
            action="skyvine_text_drafted",
            details={"missing_fields": missing},
        )
        return text, missing

    async def draft_approval_reason(
        self,
        case_id: str,
        case_summary: dict[str, Any],
        quote: RenewalQuote,
    ) -> str:
        runner = InMemoryRunner(agent=self._agent)
        prompt = (
            f"Task: DEAL ROOM APPROVAL REASON\n\n"
            f"Case summary: {case_summary}\n\n"
            f"Quote: {quote.model_dump()}"
        )
        result = await runner.run_async(prompt)
        text = result.final_response or ""
        await self._audit.log(
            case_id=case_id,
            actor="approval_drafter",
            action="approval_reason_drafted",
        )
        return text

    async def draft_exception_text(
        self,
        case_id: str,
        issue_type: str,
        case_summary: dict[str, Any],
        quote: RenewalQuote,
    ) -> dict[str, str]:
        """Returns dict with keys: justification, dss_chat_message, cpq_bug_description."""
        runner = InMemoryRunner(agent=self._agent)
        task_map = {
            "fast_track_margin": "FAST-TRACK EXCEPTION TEXT (partner margin)",
            "cpq_entitlement": "CPQ BUG DESCRIPTION",
            "cpq_price": "CPQ BUG DESCRIPTION",
        }
        task = task_map.get(issue_type, "FAST-TRACK EXCEPTION TEXT (partner margin)")
        prompt = (
            f"Task: {task}\nIssue type: {issue_type}\n\n"
            f"Case summary: {case_summary}\n\n"
            f"Quote: {quote.model_dump()}"
        )
        result = await runner.run_async(prompt)
        text = result.final_response or ""
        await self._audit.log(
            case_id=case_id,
            actor="approval_drafter",
            action="exception_text_drafted",
            details={"issue_type": issue_type},
        )
        return {"exception_text": text}
