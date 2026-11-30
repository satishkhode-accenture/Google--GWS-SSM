"""Agreement Drafter (component #14) — hybrid.

On quote approval:
  - Direct deals: creates the legal agreement draft in Vector (standard terms only).
  - Reseller deals: notifies the partner instead.
  - Custom language / clause options → routed to DPO or DSS; not auto-drafted.
Gemini is used for the cover note; agreement creation itself is deterministic.
"""

from __future__ import annotations

import logging
from typing import Any

from google.adk.agents import LlmAgent
from google.adk.runners import InMemoryRunner

from gws_ssm.config import get_settings
from gws_ssm.connectors.vector import VectorConnector
from gws_ssm.connectors.workspace import WorkspaceConnector
from gws_ssm.infra.bigquery import AuditLogger
from gws_ssm.models.case import Channel

logger = logging.getLogger(__name__)

_settings = get_settings()

_COVER_NOTE_INSTRUCTION = """
Write a short, professional cover note (under 100 words) for a legal agreement
draft being sent to a sales specialist for review before it goes to the customer.
Mention: customer domain, agreement type (renewal), next step (sales confirms with customer).
"""


class AgreementDrafter:
    def __init__(self) -> None:
        self._vector = VectorConnector()
        self._workspace = WorkspaceConnector()
        self._audit = AuditLogger()
        self._llm = LlmAgent(
            name="agreement_cover_drafter",
            model=_settings.gemini_model,
            instruction=_COVER_NOTE_INSTRUCTION,
        )

    async def draft(
        self,
        case_id: str,
        quote_id: str,
        domain: str,
        channel: Channel,
        bill_to: dict[str, Any],
        ship_to: dict[str, Any],
        signer_id: str,
        term_months: int,
        shadow_mode: bool = True,
    ) -> dict[str, Any]:
        if channel == Channel.RESELLER:
            return await self._notify_partner(case_id, domain, shadow_mode)

        custom_flag = bill_to.get("custom_terms") or ship_to.get("custom_terms")
        if custom_flag:
            await self._audit.log(
                case_id=case_id,
                actor="agreement_drafter",
                action="custom_terms_flagged",
                details={"domain": domain},
            )
            return {"status": "escalated_to_dpo", "domain": domain}

        payload = {
            "contract_type": "standard_renewal",
            "term_months": term_months,
            "term_reset": False,
            "bill_to": bill_to,
            "ship_to": ship_to,
            "signer_id": signer_id,
            "clause_options": [],
        }

        if not shadow_mode:
            agreement = await self._vector.create_legal_agreement(quote_id, payload)
            agreement_id = agreement["id"]
        else:
            agreement_id = "SHADOW-AGR-ID"
            logger.info("[SHADOW] Would create agreement for domain %s", domain)

        runner = InMemoryRunner(agent=self._llm)
        cover = await runner.run_async(f"Domain: {domain}, Term: {term_months} months")
        cover_note = cover.final_response or ""

        await self._audit.log(
            case_id=case_id,
            actor="agreement_drafter",
            action="agreement_drafted",
            source_ref=agreement_id,
        )
        terms = {k: payload[k] for k in ("contract_type", "term_months", "term_reset", "clause_options")}
        return {"status": "drafted", "agreement_id": agreement_id, "cover_note": cover_note, "terms": terms}

    async def _notify_partner(self, case_id: str, domain: str, shadow_mode: bool) -> dict[str, Any]:
        await self._audit.log(
            case_id=case_id,
            actor="agreement_drafter",
            action="partner_notified",
            details={"domain": domain},
        )
        logger.info("Reseller deal for %s — partner notification triggered", domain)
        return {"status": "partner_notified", "domain": domain}
