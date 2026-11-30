"""Sales Comms Drafter Agent (component #16).

Drafts update messages for the case's shared Google Chat space at each
renewal milestone. Uses today's standard email fields:
request_type, opportunity_id, quote_id, ticket_ids, stage.

The analyst reviews the draft before it is sent.
"""

from __future__ import annotations

import logging
from typing import Any

from google.adk.agents import LlmAgent
from google.adk.runners import InMemoryRunner

from gws_ssm.config import get_settings
from gws_ssm.infra.bigquery import AuditLogger

logger = logging.getLogger(__name__)

_settings = get_settings()

_INSTRUCTION = """
You are the Sales Comms Drafter for GWS SSM renewals.

You write short, professional updates for a Google Chat space shared with
the sales specialist on a renewal case. The analyst will review and send each
message.

Milestones and their expected message tone:
- received        → "Request received. We will review and come back to you."
- pricing_pending → "Pricing is confirmed. We are preparing the opportunity."
- quote_pending   → "The quote is under review by [DSS/DPO]. We will update you on approval."
- approved        → "The quote has been approved. We are preparing the legal agreement."
- signed          → "The order form is signed. We will confirm provisioning shortly."
- provisioned     → "Provisioning is complete. [n] licences are live on [domain]."
- close_out       → Full close-out message: request type, opportunity ID, quote ID,
                     ticket IDs, stage.

If you need to ask the sales specialist a question (e.g. confirming the
primary contact), draft a polite question with the specific options or missing
details clearly stated.

Rules:
- Keep messages under 200 words.
- Use the tone of a professional B2B support team.
- Never include internal system notes or agent names.
- Replace any placeholder values ([MISSING]) with a clear request for the data.
"""


class SalesCommsDrafterAgent:
    def __init__(self) -> None:
        self._audit = AuditLogger()
        self._agent = LlmAgent(
            name="sales_comms_drafter",
            model=_settings.gemini_model,
            instruction=_INSTRUCTION,
        )

    async def draft_milestone_update(
        self,
        case_id: str,
        milestone: str,
        context: dict[str, Any],
    ) -> str:
        runner = InMemoryRunner(agent=self._agent)
        prompt = f"Milestone: {milestone}\n\nContext:\n{context}"
        result = await runner.run_async(prompt)
        text = result.final_response or ""

        await self._audit.log(
            case_id=case_id,
            actor="sales_comms_drafter",
            action="milestone_update_drafted",
            details={"milestone": milestone},
        )
        return text

    async def draft_question(
        self,
        case_id: str,
        question_type: str,
        context: dict[str, Any],
    ) -> str:
        runner = InMemoryRunner(agent=self._agent)
        prompt = f"Draft a question for sales.\nQuestion type: {question_type}\nContext: {context}"
        result = await runner.run_async(prompt)
        return result.final_response or ""
