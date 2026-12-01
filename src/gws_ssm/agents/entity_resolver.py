"""Entity Resolver Agent (component #7).

Proposes the primary contact, legal entity, PPID and billing account
for the opportunity, grounded in past stage-4 Vector deals for the domain.
When several matches exist the agent drafts a question for the analyst — it
never auto-picks.
"""

from __future__ import annotations

import logging
from typing import Any

from google.adk.agents import LlmAgent

from gws_ssm.config import get_settings
from gws_ssm.connectors.vector import VectorConnector
from gws_ssm.infra.bigquery import AuditLogger
from gws_ssm.llm import LlmOutputError, parse_json_object, run_agent

logger = logging.getLogger(__name__)

_settings = get_settings()

_INSTRUCTION = """
You are the Entity Resolver for GWS SSM renewals.

Given:
- The domain and customer name from the renewal case.
- A list of past stage-4 Vector opportunities for this domain,
  each with: legal_entity_id, legal_entity_name, contact_id, contact_name,
  billing_account_id, ppid, close_date.

Your task:
1. If exactly ONE legal entity and ONE primary contact appeared on past
   stage-4 deals, propose them. Set "auto_resolved": true.
2. If multiple entities or contacts match, list all candidates and set
   "auto_resolved": false. Compose a short question for the analyst
   in "analyst_question" asking which entity/contact to use, with the
   options presented as a numbered list.
3. Always propose the most recent billing_account_id and ppid from past deals.
4. Explain your reasoning in one sentence under "reasoning".

Respond with JSON:
{
  "auto_resolved": bool,
  "legal_entity_id": "...",
  "legal_entity_name": "...",
  "contact_id": "...",
  "contact_name": "...",
  "billing_account_id": "...",
  "ppid": "...",
  "analyst_question": "...",   // empty string if auto_resolved
  "candidates": [...],         // only when not auto_resolved
  "reasoning": "..."
}
"""


class EntityResolverAgent:
    def __init__(self) -> None:
        self._vector = VectorConnector()
        self._audit = AuditLogger()
        self._agent = LlmAgent(
            name="entity_resolver",
            model=_settings.gemini_model,
            instruction=_INSTRUCTION,
        )

    async def resolve(
        self,
        case_id: str,
        domain: str,
        customer_name: str,
    ) -> dict[str, Any]:
        past_deals = await self._vector.list_renewal_opportunities(window_days=730)
        stage4 = [
            d for d in past_deals
            if d.get("domain") == domain and d.get("stage") == "4"
        ]

        prompt = (
            f"Domain: {domain}\n"
            f"Customer name: {customer_name}\n\n"
            f"Past stage-4 deals ({len(stage4)}):\n{stage4[:20]}"
        )
        try:
            resolution = parse_json_object(await run_agent(self._agent, prompt), "The entity resolver")
        except LlmOutputError as exc:
            # Never auto-pick on an unreadable answer: an empty resolution makes the orchestrator ask
            # the analyst, who can choose or enter the entity by hand.
            logger.warning("Case %s: %s; asking the analyst instead", case_id, exc)
            resolution = {}

        await self._audit.log(
            case_id=case_id,
            actor="entity_resolver",
            action="entity_resolved",
            details={
                "auto_resolved": resolution.get("auto_resolved"),
                "legal_entity_id": resolution.get("legal_entity_id"),
            },
        )
        return resolution
