"""Reconciliation Agent (component #5).

Merges data from Google Admin, Oreo and Cloud Orders Reporting into one
trusted renewal baseline. When sources disagree the agent flags the conflict
and asks the analyst to confirm before anything is built.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from google.adk.agents import LlmAgent

from gws_ssm.config import get_settings
from gws_ssm.infra.bigquery import AuditLogger
from gws_ssm.llm import parse_json_object, run_agent
from gws_ssm.models.case import Channel, PriorContractData

logger = logging.getLogger(__name__)

_settings = get_settings()

_INSTRUCTION = """
You are the Reconciliation Agent for GWS SSM renewals.

You receive data extracted from three sources — Google Admin, Oreo and Cloud Orders Reporting —
for the same customer domain. Your task:

1. Merge the three records into ONE canonical baseline with these fields:
   domain, off_domain_email, subscription_id, plan, channel,
   contract_start (ISO date), contract_end (ISO date), billing_id,
   billing_frequency, partner_margin (%), discounts (map of sku → %)

2. For every field where two or more sources give different values,
   add a human-readable conflict description to the "source_conflicts" list.
   Example: "contract_end: Admin says 2024-12-31, Oreo says 2025-01-15"

3. Mark the sources list with which tools contributed.

4. Never fill in a value you cannot see in the input data.
   Unknown fields must be absent or null — never guessed.

Respond with ONLY a JSON object matching the baseline schema.
"""


def _parse_dt(value: Any) -> datetime | None:
    """ISO date/datetime from the model's JSON; anything unreadable is treated as unknown."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return datetime.fromisoformat(value.strip())
    except ValueError:
        logger.warning("Ignoring unreadable contract date from reconciliation: %r", value)
        return None


class ReconciliationAgent:
    def __init__(self) -> None:
        self._audit = AuditLogger()
        self._agent = LlmAgent(
            name="reconciliation_agent",
            model=_settings.gemini_model,
            instruction=_INSTRUCTION,
        )

    async def reconcile(
        self,
        case_id: str,
        admin_data: dict[str, Any],
        oreo_data: dict[str, Any],
        orders_data: dict[str, Any],
    ) -> PriorContractData:
        prompt = (
            f"Google Admin data:\n{admin_data}\n\n"
            f"Oreo data:\n{oreo_data}\n\n"
            f"Cloud Orders Reporting data:\n{orders_data}"
        )
        # An unreadable answer raises (the orchestrator turns that into a visible ERROR state) rather
        # than silently producing an empty baseline that later stages would build on.
        raw = parse_json_object(await run_agent(self._agent, prompt), "The reconciliation agent")

        baseline = PriorContractData(
            domain=raw.get("domain", ""),
            off_domain_email=raw.get("off_domain_email"),
            subscription_id=raw.get("subscription_id"),
            plan=raw.get("plan"),
            channel=Channel(raw["channel"]) if raw.get("channel") else None,
            contract_start=_parse_dt(raw.get("contract_start")),
            contract_end=_parse_dt(raw.get("contract_end")),
            billing_id=raw.get("billing_id"),
            billing_frequency=raw.get("billing_frequency"),
            partner_margin=raw.get("partner_margin"),
            discounts=raw.get("discounts", {}),
            source_conflicts=raw.get("source_conflicts", []),
            sources=["google_admin", "oreo", "cloud_orders_reporting"],
        )

        await self._audit.log(
            case_id=case_id,
            actor="reconciliation_agent",
            action="baseline_built",
            details={
                "conflict_count": len(baseline.source_conflicts),
                "conflicts": baseline.source_conflicts,
            },
        )

        if baseline.source_conflicts:
            logger.warning(
                "Case %s baseline has %d conflict(s): %s",
                case_id,
                len(baseline.source_conflicts),
                baseline.source_conflicts,
            )
        return baseline
