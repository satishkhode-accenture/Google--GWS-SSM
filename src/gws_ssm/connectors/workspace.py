"""Google Workspace connector.

Wraps Google Chat, Gmail and Drive APIs used for case communications,
document uploads and list-price / DPO-grid lookups.
"""

from __future__ import annotations

import base64
import logging
from typing import Any

import httpx

from gws_ssm.config import get_settings
from gws_ssm.infra.secret_manager import get_secret

logger = logging.getLogger(__name__)

_settings = get_settings()

_CHAT_BASE = "https://chat.googleapis.com/v1"
_GMAIL_BASE = "https://gmail.googleapis.com/gmail/v1"
_DRIVE_BASE = "https://www.googleapis.com/drive/v3"


class WorkspaceConnector:
    """Thin async wrapper; authentication uses a service account JSON from Secret Manager."""

    def __init__(self) -> None:
        self._headers: dict[str, str] | None = None
        self._client: httpx.AsyncClient | None = None

    async def _ensure_auth(self) -> dict[str, str]:
        if self._headers is None:
            # In production: exchange SA JSON for an access token via google-auth.
            sa_json = await get_secret(_settings.secret_workspace_sa)
            # Placeholder — real code would call google.oauth2.service_account
            self._headers = {"Authorization": f"Bearer {sa_json[:20]}...", "Content-Type": "application/json"}
        return self._headers

    async def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            headers = await self._ensure_auth()
            self._client = httpx.AsyncClient(headers=headers, timeout=30.0)
        return self._client

    # ── Chat ──────────────────────────────────────────────────────────────────

    async def send_chat_message(self, space_id: str, text: str) -> dict[str, Any]:
        client = await self._http()
        resp = await client.post(
            f"{_CHAT_BASE}/spaces/{space_id}/messages",
            json={"text": text},
        )
        resp.raise_for_status()
        return resp.json()

    async def join_space(self, space_id: str) -> None:
        client = await self._http()
        resp = await client.post(f"{_CHAT_BASE}/spaces/{space_id}/members", json={})
        if resp.status_code not in (200, 409):
            resp.raise_for_status()

    # ── Gmail ─────────────────────────────────────────────────────────────────

    async def send_email(self, to: str, subject: str, body: str) -> None:
        raw = (
            f"To: {to}\r\nSubject: {subject}\r\nContent-Type: text/plain\r\n\r\n{body}"
        )
        encoded = base64.urlsafe_b64encode(raw.encode()).decode()
        client = await self._http()
        resp = await client.post(
            f"{_GMAIL_BASE}/users/me/messages/send",
            json={"raw": encoded},
        )
        resp.raise_for_status()

    # ── Drive ─────────────────────────────────────────────────────────────────

    async def upload_file(self, name: str, content: bytes, mime_type: str, parent_folder_id: str) -> str:
        """Upload a file to Drive; returns the file ID."""
        client = await self._http()
        resp = await client.post(
            "https://www.googleapis.com/upload/drive/v3/files",
            params={"uploadType": "multipart"},
            content=content,
            headers={
                "Content-Type": f"{mime_type}",
                "X-Upload-Content-Type": mime_type,
                "X-Parent-Folder": parent_folder_id,
            },
        )
        resp.raise_for_status()
        return resp.json()["id"]

    async def get_sheet_values(self, spreadsheet_id: str, range_: str) -> list[list[Any]]:
        client = await self._http()
        resp = await client.get(
            f"https://sheets.googleapis.com/v4/spreadsheets/{spreadsheet_id}/values/{range_}"
        )
        resp.raise_for_status()
        return resp.json().get("values", [])

    async def close(self) -> None:
        if self._client:
            await self._client.aclose()
