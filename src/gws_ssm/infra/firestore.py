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
from gws_ssm.models.renewal_state import RenewalState, check_version, merge_effects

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
        """Write the case only if nobody else saved it since it was loaded.

        Raises ``CaseConflictError`` otherwise; the caller reloads and redoes its change. On success
        ``state.version`` is advanced so the same object can be saved again.
        """
        expected = state.version
        state.updated_at = datetime.utcnow()
        data = state.model_dump(mode="json")
        data["version"] = expected + 1
        ref = self._ref(state.case_id)

        @firestore.async_transactional
        async def commit(transaction: Any) -> None:
            snap = await ref.get(transaction=transaction)
            stored = int((snap.to_dict() or {}).get("version") or 0) if snap.exists else None
            check_version(state.case_id, stored, expected)
            # Effects recorded by someone else since we loaded must survive this save.
            data["effects"] = merge_effects(data.get("effects"), (snap.to_dict() or {}).get("effects"))
            transaction.set(ref, data)

        await commit(self._db.transaction())
        state.version = expected + 1
        state.effects = data["effects"]
        logger.debug("Saved state for case %s (stage=%s, v%d)", state.case_id, state.stage, state.version)

    async def record_effect(self, state: RenewalState, key: str, value: Any) -> None:
        """Note that an external call succeeded, immediately and whatever else is happening to the case.

        A field-path update that does not touch ``version``: it can't conflict with another writer,
        and ``save`` merges it back in, so even a refused or stale save leaves the entry in place.
        """
        await self._ref(state.case_id).update({f"effects.{key}": value})
        state.effects[key] = value

    async def update_field(self, case_id: str, **fields: Any) -> None:
        fields["updated_at"] = datetime.utcnow().isoformat()
        fields["version"] = firestore.Increment(1)  # a write that skips the version would defeat the lock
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
