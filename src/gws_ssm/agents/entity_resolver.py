"""Entity Resolver Agent (component #7).

Proposes the primary contact, legal entity, PPID and billing account
for the opportunity, grounded in past stage-4 Vector deals for the domain.
When several matches exist the agent drafts a question for the analyst — it
never auto-picks.
"""

from __future__ import annotations

import logging
from datetime import date, timedelta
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


_LOOKBACK_DAYS = 730          # how far back a closed deal still counts as evidence
_MAX_DEALS_IN_PROMPT = 20
_CANDIDATE_FIELDS = (
    "legal_entity_id", "legal_entity_name", "contact_id", "contact_name",
    "billing_account_id", "ppid", "close_date",
)


def _close_date(deal: dict[str, Any]) -> date | None:
    try:
        return date.fromisoformat(str(deal.get("close_date"))[:10])
    except ValueError:
        return None


def recent_closed_deals(deals: list[Any], domain: str, today: date | None = None) -> list[dict[str, Any]]:
    """Stage-4 deals for ``domain`` within the look-back window, newest first.

    The Vector query is trusted only as a hint: domain and stage are checked again here (the stage can
    come back as 4 or "4"), deals older than the window are dropped, and a deal with no readable close
    date is kept (it can't be shown to be too old) and sorted last.
    """
    today = today or date.today()
    cutoff = today - timedelta(days=_LOOKBACK_DAYS)
    kept = []
    for d in deals:
        if not isinstance(d, dict) or d.get("domain") != domain or str(d.get("stage")) != "4":
            continue
        closed = _close_date(d)
        if closed is None or closed >= cutoff:
            kept.append((closed, d))
    kept.sort(key=lambda pair: pair[0] or date.min, reverse=True)
    return [d for _, d in kept]


def candidates_from_deals(deals: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One candidate per distinct (legal entity, contact) among the deals, newest first."""
    seen: set[tuple[Any, Any]] = set()
    out = []
    for d in deals:
        key = (d.get("legal_entity_id"), d.get("contact_id"))
        if key in seen:
            continue
        seen.add(key)
        out.append({k: d[k] for k in _CANDIDATE_FIELDS if d.get(k) not in (None, "")})
    return out


def ground_resolution(resolution: dict[str, Any], deals: list[dict[str, Any]]) -> dict[str, Any]:
    """Make sure the model only auto-resolves to an entity and contact that appear in a real deal,
    and that an analyst who is asked always has the real candidates to choose from."""
    entity_ids = {d.get("legal_entity_id") for d in deals if d.get("legal_entity_id")}
    contact_ids = {d.get("contact_id") for d in deals if d.get("contact_id")}
    out = dict(resolution)

    if out.get("auto_resolved") and not (
        out.get("legal_entity_id") in entity_ids and out.get("contact_id") in contact_ids
    ):
        logger.warning("Entity resolver proposed an entity/contact that is in no past deal; asking the analyst")
        out["auto_resolved"] = False
        out["analyst_question"] = (
            "The suggested legal entity and contact do not match any past deal for this domain. "
            "Choose the legal entity and primary contact."
        )

    if not out.get("auto_resolved") and not [c for c in out.get("candidates") or [] if isinstance(c, dict)]:
        out["candidates"] = candidates_from_deals(deals)
    return out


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
        deals = recent_closed_deals(await self._vector.list_closed_deals(domain), domain)

        if not deals:
            # Nothing to ground a proposal on, so don't ask the model at all: it could only invent one.
            resolution: dict[str, Any] = {
                "auto_resolved": False,
                "analyst_question": f"No past closed deals were found for {domain}. "
                "Enter the legal entity and primary contact.",
                "candidates": [],
                "reasoning": "There are no past stage-4 deals for this domain.",
            }
        else:
            prompt = (
                f"Domain: {domain}\n"
                f"Customer name: {customer_name}\n\n"
                f"Past stage-4 deals ({len(deals)}, newest first):\n{deals[:_MAX_DEALS_IN_PROMPT]}"
            )
            try:
                resolution = parse_json_object(await run_agent(self._agent, prompt), "The entity resolver")
            except LlmOutputError as exc:
                # Never auto-pick on an unreadable answer: the orchestrator asks the analyst instead.
                logger.warning("Case %s: %s; asking the analyst instead", case_id, exc)
                resolution = {}
            resolution = ground_resolution(resolution, deals)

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
