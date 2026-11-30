"""Firestore state store.

One document per renewal case in collection ``renewal_cases``.
The document key is the Vector case_id.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from google.cloud import firestore

from gws_ssm.config import get_settings
from gws_ssm.models.renewal_state import RenewalState

logger = logging.getLogger(__name__)

_COLLECTION = "renewal_cases"


class StateStore:
    def __init__(self) -> None:
        settings = get_settings()
        self._db = firestore.AsyncClient(
            project=settings.gcp_project_id,
            database=settings.firestore_database,
        )

    def _ref(self, case_id: str) -> firestore.AsyncDocumentReference:
        return self._db.collection(_COLLECTION).document(case_id)

    async def load(self, case_id: str) -> RenewalState | None:
        doc = await self._ref(case_id).get()
        if not doc.exists:
            return None
        return RenewalState.model_validate(doc.to_dict())

    async def save(self, state: RenewalState) -> None:
        state.updated_at = datetime.utcnow()
        await self._ref(state.case_id).set(state.model_dump(mode="json"))
        logger.debug("Saved state for case %s (stage=%s)", state.case_id, state.stage)

    async def update_field(self, case_id: str, **fields: Any) -> None:
        fields["updated_at"] = datetime.utcnow().isoformat()
        await self._ref(case_id).update(fields)

    async def list_with_pending(self) -> list[RenewalState]:
        """Return full state for non-terminal cases (callers filter for analyst work).

        Firestore cannot query for a non-empty array, so filtering happens in Python.
        """
        query = self._db.collection(_COLLECTION).where("stage", "not-in", ["done", "error"])
        return [RenewalState.model_validate(d.to_dict()) for d in await query.get()]

    async def list_active(self) -> list[str]:
        """Return case_ids for all non-terminal renewals."""
        terminal = {"done", "error"}
        query = self._db.collection(_COLLECTION).where("stage", "not-in", list(terminal))
        docs = await query.get()
        return [d.id for d in docs]
