"""BigQuery audit logger.

Every agent/service action is recorded with its source reference,
the agent/rule version, and the approver (if applicable).
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from typing import Any

from google.cloud import bigquery

from gws_ssm.config import get_settings

logger = logging.getLogger(__name__)


class AuditLogger:
    def __init__(self) -> None:
        settings = get_settings()
        self._client = bigquery.Client(project=settings.gcp_project_id)
        self._table = f"{settings.gcp_project_id}.{settings.bq_dataset}.{settings.bq_audit_table}"

    async def log(
        self,
        case_id: str,
        actor: str,
        action: str,
        source_ref: str | None = None,
        approver: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        row = {
            "event_time": datetime.utcnow().isoformat(),
            "case_id": case_id,
            "actor": actor,
            "action": action,
            "source_ref": source_ref or "",
            "approver": approver or "",
            "details_json": str(details or {}),
        }
        # The BigQuery client is synchronous; run it in a thread so an audit write never stalls the
        # event loop (other cases' requests share it).
        errors = await asyncio.to_thread(self._client.insert_rows_json, self._table, [row])
        if errors:
            logger.warning("BigQuery insert errors for case %s: %s", case_id, errors)
        else:
            logger.debug("Audit: case=%s actor=%s action=%s", case_id, actor, action)
