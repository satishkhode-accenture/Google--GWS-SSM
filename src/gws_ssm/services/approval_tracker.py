"""Approval Tracker (component #13) — deterministic.

Polls Skyvine and the Vector deal room at a configured interval.
Nudges approvers after APPROVAL_NUDGE_HOURS.
Alerts the team and sales via Google Chat when approval lands.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any

from gws_ssm.clock import utcnow
from gws_ssm.config import get_settings
from gws_ssm.connectors.skyvine import SkyvineConnector
from gws_ssm.connectors.vector import VectorConnector
from gws_ssm.connectors.workspace import WorkspaceConnector
from gws_ssm.infra.bigquery import AuditLogger
from gws_ssm.infra.firestore import StateStore
from gws_ssm.models.renewal_state import RenewalStage, RenewalState

logger = logging.getLogger(__name__)

_settings = get_settings()


class ApprovalTracker:
    def __init__(self) -> None:
        self._skyvine = SkyvineConnector()
        self._vector = VectorConnector()
        self._workspace = WorkspaceConnector()
        self._store = StateStore()
        self._audit = AuditLogger()

    async def check(self, state: RenewalState) -> dict[str, Any]:
        """Poll both Skyvine and the deal room; return current approval status."""
        result: dict[str, Any] = {
            "skyvine_status": "unknown",
            "deal_room_status": "unknown",
            "approved": False,
            "needs_nudge": False,
        }

        # Skyvine check
        if state.case.skyvine_request_id:
            try:
                sv = await self._skyvine.get_request_status(state.case.skyvine_request_id)
                result["skyvine_status"] = sv.get("status", "pending")
            except Exception as exc:
                logger.warning("Skyvine status check failed: %s", exc)

        # Deal room check
        if state.case.quote_id:
            try:
                dr = await self._vector.get_deal_room_status(state.case.quote_id)
                result["deal_room_status"] = dr.get("status", "pending")
                result["approved"] = dr.get("status") in ("approved", "fast_track_approved")
            except Exception as exc:
                logger.warning("Deal room status check failed: %s", exc)

        # Nudge logic
        last_updated = state.updated_at
        nudge_threshold = timedelta(hours=_settings.approval_nudge_hours)
        if not result["approved"] and (utcnow() - last_updated) > nudge_threshold:
            result["needs_nudge"] = True

        await self._audit.log(
            case_id=state.case_id,
            actor="approval_tracker",
            action="approval_checked",
            details=result,
        )
        return result

    async def alert_on_approval(self, state: RenewalState) -> None:
        """Post approval notification to the case Chat space."""
        if not state.case.chat_space_id:
            return
        message = (
            f"✅ The quote for {state.case.domain} has been approved. "
            f"Preparing the legal agreement draft now."
        )
        if not state.shadow_mode:
            await self._workspace.send_chat_message(state.case.chat_space_id, message)
        else:
            logger.info("[SHADOW] Would send approval alert: %s", message)

        await self._audit.log(
            case_id=state.case_id,
            actor="approval_tracker",
            action="approval_alert_sent",
        )
