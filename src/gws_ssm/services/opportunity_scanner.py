"""Opportunity Scanner (component #2) — deterministic.

Triggered by Cloud Scheduler. Finds:
  1. New Vector cases created from the Google Form intake.
  2. Renewal opportunities whose contract end date falls within the scan window.
Returns case_ids for the orchestrator to process.
"""

from __future__ import annotations

import logging

from gws_ssm.config import get_settings
from gws_ssm.connectors.vector import VectorConnector
from gws_ssm.infra.bigquery import AuditLogger
from gws_ssm.infra.firestore import StateStore
from gws_ssm.models.case import CaseStatus, Channel, RenewalCase
from gws_ssm.models.renewal_state import CaseConflictError, RenewalStage, RenewalState

logger = logging.getLogger(__name__)

_settings = get_settings()


class OpportunityScanner:
    def __init__(self) -> None:
        self._vector = VectorConnector()
        self._store = StateStore()
        self._audit = AuditLogger()

    async def scan(self) -> list[str]:
        """Return case_ids of newly discovered renewals not yet in Firestore."""
        opps = await self._vector.list_renewal_opportunities(
            window_days=_settings.renewal_scan_window_days
        )
        new_case_ids: list[str] = []

        for opp in opps:
            case_id = opp.get("case_id") or opp.get("id")
            if not case_id:
                continue

            existing = await self._store.load(case_id)
            if existing:
                continue

            raw_case = await self._vector.get_case(case_id)
            case = RenewalCase(
                case_id=case_id,
                vector_case_url=raw_case.get("url"),
                domain=raw_case.get("domain", ""),
                customer_name=raw_case.get("account_name", ""),
                channel=Channel(raw_case.get("channel", "direct")),
                sales_specialist_email=raw_case.get("owner_email"),
                chat_space_id=raw_case.get("chat_space_id"),
                status=CaseStatus.NEW,
            )
            state = RenewalState(
                case_id=case_id,
                stage=RenewalStage.INTAKE,
                case=case,
                shadow_mode=_settings.shadow_mode,
            )
            try:
                await self._store.save(state)
            except CaseConflictError:
                logger.info("Scanner: case %s was opened by someone else meanwhile; skipping", case_id)
                continue
            new_case_ids.append(case_id)

            await self._audit.log(
                case_id=case_id,
                actor="opportunity_scanner",
                action="case_opened",
                details={"domain": case.domain},
            )
            logger.info("Scanner: opened case %s for domain %s", case_id, case.domain)

        logger.info("Scanner: found %d new case(s)", len(new_case_ids))
        return new_case_ids
