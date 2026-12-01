"""Google Workspace connector.

Wraps Google Chat, Gmail, Drive and Sheets APIs used for case communications, document uploads and
list-price / DPO-grid lookups.

Authentication is a service account whose JSON key is kept in Secret Manager. Chat posts as the app
itself. Gmail and Drive act for a user, which needs domain-wide delegation: set
``WORKSPACE_DELEGATED_USER`` to the user to act as. Tokens last about an hour, so one is fetched per
request and refreshed when it has expired.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import uuid
from collections.abc import Callable
from email.message import EmailMessage
from typing import Any
from urllib.parse import quote

import httpx

from gws_ssm.config import get_settings
from gws_ssm.infra.secret_manager import get_secret

logger = logging.getLogger(__name__)

_settings = get_settings()

_CHAT_BASE = "https://chat.googleapis.com/v1"
_GMAIL_BASE = "https://gmail.googleapis.com/gmail/v1"
_DRIVE_BASE = "https://www.googleapis.com/drive/v3"
_DRIVE_UPLOAD = "https://www.googleapis.com/upload/drive/v3/files"
_SHEETS_BASE = "https://sheets.googleapis.com/v4"

_SCOPES = [
    "https://www.googleapis.com/auth/chat.bot",
    "https://www.googleapis.com/auth/gmail.send",
    "https://www.googleapis.com/auth/drive",
    "https://www.googleapis.com/auth/spreadsheets.readonly",
]


def _service_account_credentials(sa_json: str) -> Any:
    from google.oauth2 import service_account

    return service_account.Credentials.from_service_account_info(json.loads(sa_json), scopes=_SCOPES)


def _refresh(credentials: Any) -> None:
    from google.auth.transport.requests import Request

    credentials.refresh(Request())


class WorkspaceConnector:
    """Thin async wrapper over the Workspace REST APIs.

    ``credentials_factory`` (secret JSON -> google-auth credentials) and ``transport`` (an httpx
    transport) exist so tests can run without Google.
    """

    def __init__(
        self,
        credentials_factory: Callable[[str], Any] = _service_account_credentials,
        transport: httpx.AsyncBaseTransport | None = None,
        refresh: Callable[[Any], None] = _refresh,
    ) -> None:
        self._factory = credentials_factory
        self._transport = transport
        self._refresh = refresh
        self._app_credentials: Any = None
        self._user_credentials: Any = None
        self._client: httpx.AsyncClient | None = None
        self._lock = asyncio.Lock()

    # ── auth ─────────────────────────────────────────────────────────────────

    async def _token(self, *, as_user: bool = False) -> str:
        """A valid access token, refreshing it if it is missing or has expired."""
        async with self._lock:
            if self._app_credentials is None:
                self._app_credentials = self._factory(await get_secret(_settings.secret_workspace_sa))
            if as_user:
                subject = _settings.workspace_delegated_user
                if not subject:
                    raise RuntimeError(
                        "Gmail and Drive act for a user: set WORKSPACE_DELEGATED_USER (domain-wide delegation)"
                    )
                if self._user_credentials is None:
                    self._user_credentials = self._app_credentials.with_subject(subject)
            creds = self._user_credentials if as_user else self._app_credentials
            if not creds.valid:
                await asyncio.to_thread(self._refresh, creds)   # blocking network call
            return creds.token

    async def _call(self, method: str, url: str, *, as_user: bool = False, **kwargs: Any) -> httpx.Response:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=30.0, transport=self._transport)
        headers = {**kwargs.pop("headers", {}), "Authorization": f"Bearer {await self._token(as_user=as_user)}"}
        resp = await self._client.request(method, url, headers=headers, **kwargs)
        resp.raise_for_status()
        return resp

    # ── Chat ─────────────────────────────────────────────────────────────────

    async def send_chat_message(self, space_id: str, text: str) -> dict[str, Any]:
        resp = await self._call("POST", f"{_CHAT_BASE}/{_space(space_id)}/messages", json={"text": text})
        return resp.json()

    async def join_space(self, space_id: str) -> None:
        try:
            await self._call("POST", f"{_CHAT_BASE}/{_space(space_id)}/members", json={})
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 409:      # already a member
                raise

    # ── Gmail ────────────────────────────────────────────────────────────────

    async def send_email(self, to: str, subject: str, body: str) -> None:
        message = EmailMessage()                      # encodes non-ASCII text and rejects header injection
        message["To"] = to
        message["Subject"] = subject
        message.set_content(body)
        raw = base64.urlsafe_b64encode(message.as_bytes()).decode()
        await self._call("POST", f"{_GMAIL_BASE}/users/me/messages/send", as_user=True, json={"raw": raw})

    # ── Drive ────────────────────────────────────────────────────────────────

    async def upload_file(self, name: str, content: bytes, mime_type: str, parent_folder_id: str) -> str:
        """Upload a file into a Drive folder; returns the file ID."""
        boundary = f"gws-ssm-{uuid.uuid4().hex}"
        metadata = json.dumps({"name": name, "parents": [parent_folder_id]})
        body = (
            f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n{metadata}\r\n"
            f"--{boundary}\r\nContent-Type: {mime_type}\r\n\r\n"
        ).encode() + content + f"\r\n--{boundary}--".encode()
        resp = await self._call(
            "POST",
            _DRIVE_UPLOAD,
            as_user=True,
            params={"uploadType": "multipart", "supportsAllDrives": "true"},
            content=body,
            headers={"Content-Type": f"multipart/related; boundary={boundary}"},
        )
        return resp.json()["id"]

    # ── Sheets ───────────────────────────────────────────────────────────────

    async def get_sheet_values(self, spreadsheet_id: str, range_: str) -> list[list[Any]]:
        resp = await self._call(
            "GET", f"{_SHEETS_BASE}/spreadsheets/{quote(spreadsheet_id, safe='')}/values/{quote(range_, safe='')}"
        )
        return resp.json().get("values", [])

    async def close(self) -> None:
        if self._client:
            await self._client.aclose()


def _space(space_id: str) -> str:
    """Chat resource name; accepts a bare ID or the full ``spaces/AAA`` form."""
    return space_id if space_id.startswith("spaces/") else f"spaces/{space_id}"
