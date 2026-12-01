"""The Workspace connector: real token handling, request shapes and the bugs it used to have.

Regressions: the Authorization header was ``"Bearer " + secret[:20] + "..."`` (a slice of the key),
fixed for the client's whole life although tokens expire hourly; Drive uploads sent raw bytes with a
made-up ``X-Parent-Folder`` header; Gmail messages were built with an f-string that allowed header
injection and mangled non-ASCII text.
"""

from __future__ import annotations

import base64
import email
import importlib
import json
import sys
import types
from email import policy
from pathlib import Path
from unittest.mock import MagicMock

import httpx
import pytest

import gws_ssm

SRC = Path(gws_ssm.__file__).parent


class FakeCredentials:
    """Stands in for google-auth credentials: a token that is invalid until refreshed."""

    def __init__(self, label: str = "app") -> None:
        self.label, self.valid, self.token, self.refreshes, self.subject = label, False, None, 0, None

    def with_subject(self, subject: str) -> "FakeCredentials":
        c = FakeCredentials(f"user:{subject}")
        c.subject = subject
        return c


def fake_refresh(creds: FakeCredentials) -> None:
    creds.refreshes += 1
    creds.token = f"{creds.label}-token-{creds.refreshes}"
    creds.valid = True


@pytest.fixture
def make(monkeypatch):
    pkg = types.ModuleType("gws_ssm.infra")
    pkg.__path__ = [str(SRC / "infra")]  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "gws_ssm.infra", pkg)
    secret = types.ModuleType("gws_ssm.infra.secret_manager")

    async def get_secret(name: str) -> str:
        secret.requested.append(name)
        return '{"type": "service_account"}'

    secret.get_secret, secret.requested = get_secret, []
    monkeypatch.setitem(sys.modules, "gws_ssm.infra.secret_manager", secret)
    monkeypatch.delitem(sys.modules, "gws_ssm.connectors.workspace", raising=False)
    module = importlib.import_module("gws_ssm.connectors.workspace")
    requests: list[httpx.Request] = []

    def build(responses=None, delegated="admin@acme.com"):
        monkeypatch.setattr(module._settings, "workspace_delegated_user", delegated, raising=False)
        created: list[FakeCredentials] = []

        def factory(sa_json):
            created.append(FakeCredentials())
            return created[-1]

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return (responses or (lambda r: httpx.Response(200, json={"id": "X", "values": [["a"]]})))(request)

        connector = module.WorkspaceConnector(
            credentials_factory=factory, transport=httpx.MockTransport(handler), refresh=fake_refresh)
        return connector, requests, created, secret

    return build


# ── tokens ───────────────────────────────────────────────────────────────────

async def test_requests_carry_a_real_token_not_a_slice_of_the_secret(make):
    c, requests, _, secret = make()
    await c.send_chat_message("spaces/AAA", "hi")

    assert requests[0].headers["Authorization"] == "Bearer app-token-1"
    assert secret.requested == ["gws-ssm-workspace-sa"]
    assert "service_account" not in requests[0].headers["Authorization"]


async def test_a_valid_token_is_reused_and_the_key_is_fetched_once(make):
    c, requests, created, secret = make()
    for _ in range(3):
        await c.send_chat_message("spaces/AAA", "hi")

    assert created[0].refreshes == 1 and len(created) == 1 and secret.requested == ["gws-ssm-workspace-sa"]
    assert {r.headers["Authorization"] for r in requests} == {"Bearer app-token-1"}


async def test_an_expired_token_is_refreshed_before_the_next_call(make):
    # Regression: the header was built once, so every call after the first hour failed with 401.
    c, requests, created, _ = make()
    await c.send_chat_message("spaces/AAA", "one")
    created[0].valid = False                      # the hour is up
    await c.send_chat_message("spaces/AAA", "two")

    assert [r.headers["Authorization"] for r in requests] == ["Bearer app-token-1", "Bearer app-token-2"]


async def test_the_refresh_does_not_block_the_event_loop(make):
    import asyncio
    import threading
    import time

    c, _, _, _ = make()
    seen = {}

    def slow_refresh(creds):
        seen["thread"] = threading.get_ident()
        time.sleep(0.2)
        fake_refresh(creds)

    c._refresh = slow_refresh
    stamps = [time.monotonic()]

    async def ticker():
        for _ in range(8):
            await asyncio.sleep(0.02)
            stamps.append(time.monotonic())

    await asyncio.gather(ticker(), c.send_chat_message("spaces/AAA", "hi"))
    assert seen["thread"] != threading.get_ident()
    assert max(b - a for a, b in zip(stamps, stamps[1:])) < 0.15


async def test_concurrent_calls_share_one_refresh(make):
    import asyncio

    c, _, created, _ = make()
    await asyncio.gather(*(c.send_chat_message("spaces/AAA", str(i)) for i in range(5)))
    assert created[0].refreshes == 1


# ── Chat ─────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("space", ["spaces/AAA", "AAA"])
async def test_chat_message_goes_to_the_space_as_the_app(make, space):
    c, requests, created, _ = make()
    result = await c.send_chat_message(space, "Provisioning is complete.")

    (req,) = requests
    assert str(req.url) == "https://chat.googleapis.com/v1/spaces/AAA/messages" and req.method == "POST"
    assert json.loads(req.content) == {"text": "Provisioning is complete."}
    assert created[0].subject is None and result == {"id": "X", "values": [["a"]]}


async def test_a_chat_error_is_raised_not_swallowed(make):
    c, _, _, _ = make(lambda r: httpx.Response(403, json={"error": "denied"}))
    with pytest.raises(httpx.HTTPStatusError):
        await c.send_chat_message("spaces/AAA", "hi")


async def test_joining_a_space_you_are_already_in_is_fine(make):
    c, _, _, _ = make(lambda r: httpx.Response(409))
    await c.join_space("spaces/AAA")

    c2, _, _, _ = make(lambda r: httpx.Response(500))
    with pytest.raises(httpx.HTTPStatusError):
        await c2.join_space("spaces/AAA")


# ── delegation (Gmail and Drive act for a user) ──────────────────────────────

async def test_gmail_and_drive_act_for_the_delegated_user_but_chat_does_not(make):
    c, requests, created, _ = make(delegated="admin@acme.com")
    await c.send_chat_message("spaces/AAA", "hi")
    await c.send_email("sales@acme.com", "Hello", "Body")
    await c.upload_file("a.pdf", b"x", "application/pdf", "FOLDER")

    chat, mail, drive = requests
    assert chat.headers["Authorization"] == "Bearer app-token-1"
    assert mail.headers["Authorization"] == drive.headers["Authorization"] == "Bearer user:admin@acme.com-token-1"
    assert created[0].subject is None                       # the app credentials are never altered


async def test_gmail_and_drive_refuse_to_run_without_a_delegated_user(make):
    c, requests, _, _ = make(delegated="")
    with pytest.raises(RuntimeError, match="WORKSPACE_DELEGATED_USER"):
        await c.send_email("a@b.com", "s", "b")
    with pytest.raises(RuntimeError, match="WORKSPACE_DELEGATED_USER"):
        await c.upload_file("a.pdf", b"x", "application/pdf", "F")
    assert requests == []
    await c.send_chat_message("spaces/AAA", "hi")           # Chat needs no delegation
    assert len(requests) == 1


# ── Gmail ────────────────────────────────────────────────────────────────────

def _sent_message(requests) -> email.message.EmailMessage:
    raw = json.loads(requests[-1].content)["raw"]
    return email.message_from_bytes(base64.urlsafe_b64decode(raw), policy=policy.default)


async def test_an_email_is_a_well_formed_message(make):
    c, requests, _, _ = make()
    await c.send_email("sales@acme.com", "Renewal update", "The quote is approved.")

    assert str(requests[0].url) == "https://gmail.googleapis.com/gmail/v1/users/me/messages/send"
    msg = _sent_message(requests)
    assert msg["To"] == "sales@acme.com" and msg["Subject"] == "Renewal update"
    assert msg.get_content().strip() == "The quote is approved."


async def test_non_ascii_text_survives(make):
    c, requests, _, _ = make()
    await c.send_email("sales@acme.com", "Renovación ✓", "Café — 12 meses €")
    msg = _sent_message(requests)
    assert msg["Subject"] == "Renovación ✓" and "Café — 12 meses €" in msg.get_content()


@pytest.mark.parametrize("field", ["to", "subject"])
async def test_header_injection_is_rejected(make, field):
    # Regression: an f-string let "x@y.com\r\nBcc: attacker@evil.com" add recipients.
    c, requests, _, _ = make()
    args = {"to": "sales@acme.com", "subject": "Hello", "body": "b"}
    args[field] = "x@y.com\r\nBcc: attacker@evil.com"
    with pytest.raises(ValueError):
        await c.send_email(**args)
    assert requests == []


# ── Drive ────────────────────────────────────────────────────────────────────

def _parts(request: httpx.Request) -> list[tuple[dict[str, str], bytes]]:
    boundary = request.headers["Content-Type"].split("boundary=")[1]
    out = []
    for chunk in request.content.split(f"--{boundary}".encode())[1:]:
        if chunk.strip() == b"--":
            continue
        head, _, body = chunk.partition(b"\r\n\r\n")
        headers = dict(line.split(": ", 1) for line in head.decode().strip().split("\r\n") if line)
        out.append((headers, body[:-2] if body.endswith(b"\r\n") else body))
    return out


async def test_drive_upload_is_a_proper_multipart_request_with_the_parent_folder(make):
    # Regression: the file was sent as a raw body with a made-up X-Parent-Folder header, so Drive
    # created an untitled file in the root.
    c, requests, _, _ = make(lambda r: httpx.Response(200, json={"id": "FILE-1"}))
    content = b"%PDF-1.4 \x00\xff binary \r\n bytes"
    file_id = await c.upload_file("order form.pdf", content, "application/pdf", "FOLDER-9")

    assert file_id == "FILE-1"
    (req,) = requests
    assert req.url.path == "/upload/drive/v3/files"
    assert dict(req.url.params) == {"uploadType": "multipart", "supportsAllDrives": "true"}
    assert req.headers["Content-Type"].startswith("multipart/related; boundary=")
    assert "X-Parent-Folder" not in req.headers

    (meta_headers, meta), (file_headers, body) = _parts(req)
    assert json.loads(meta) == {"name": "order form.pdf", "parents": ["FOLDER-9"]}
    assert meta_headers["Content-Type"].startswith("application/json")
    assert file_headers["Content-Type"] == "application/pdf" and body == content   # byte-for-byte


# ── Sheets ───────────────────────────────────────────────────────────────────

async def test_sheet_values_are_requested_with_an_encoded_range(make):
    c, requests, _, _ = make(lambda r: httpx.Response(200, json={"values": [["SKU", "Price"], ["GWS-BS", "14.4"]]}))
    values = await c.get_sheet_values("SHEET-1", "List Prices!A1:B2")

    assert values == [["SKU", "Price"], ["GWS-BS", "14.4"]]
    assert requests[0].url.raw_path.decode().endswith("/spreadsheets/SHEET-1/values/List%20Prices%21A1%3AB2")


async def test_an_empty_sheet_range_is_an_empty_list(make):
    c, _, _, _ = make(lambda r: httpx.Response(200, json={}))
    assert await c.get_sheet_values("S", "A1") == []


# ── the real google-auth (no network: a throwaway key, nothing is refreshed) ──

def _service_account_json() -> str:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ).decode()
    return json.dumps({
        "type": "service_account", "project_id": "p", "private_key_id": "k1", "private_key": pem,
        "client_email": "ssm@p.iam.gserviceaccount.com", "token_uri": "https://oauth2.googleapis.com/token",
    })


def test_real_google_auth_builds_scoped_credentials_from_our_secret_format(make):
    pytest.importorskip("google.oauth2.service_account")
    pytest.importorskip("cryptography")
    module = importlib.import_module("gws_ssm.connectors.workspace")

    creds = module._service_account_credentials(_service_account_json())

    assert creds.service_account_email == "ssm@p.iam.gserviceaccount.com"
    assert set(creds.scopes) == set(module._SCOPES)
    assert creds.valid is False and creds.token is None          # nothing fetched yet; refreshed on first use
    delegated = creds.with_subject("admin@acme.com")
    assert delegated._subject == "admin@acme.com" and creds._subject is None
    assert set(delegated.scopes) == set(module._SCOPES)


def test_a_malformed_secret_is_reported_not_silently_accepted(make):
    pytest.importorskip("google.oauth2.service_account")
    module = importlib.import_module("gws_ssm.connectors.workspace")
    with pytest.raises(ValueError):
        module._service_account_credentials('{"type": "service_account"}')   # no key, no email
    with pytest.raises(ValueError):
        module._service_account_credentials("not json")
