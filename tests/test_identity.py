"""The analyst's identity comes from a verified token, never from the request body.

Regression: every review action recorded whatever ``analyst_email`` the client sent, so anyone who
could reach the service could act as, and be audited as, someone else.
"""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from gws_ssm.identity import Identity, build_authenticator
from gws_ssm.models.case import RenewalCase
from gws_ssm.models.checkpoint import CheckpointType
from gws_ssm.models.renewal_state import RenewalState
from gws_ssm.review import build_router

TOKENS = {
    "good": {"email": "Ann@Acme.com", "email_verified": True},
    "other-domain": {"email": "eve@evil.com", "email_verified": True},
    "unverified": {"email": "ann@acme.com", "email_verified": False},
    "no-email": {"sub": "123"},
}


def verifier(token, audience, mode):
    assert audience == "AUD"
    if token not in TOKENS:
        raise ValueError("bad signature")
    return TOKENS[token]


class Store:
    def __init__(self):
        s = RenewalState(case_id="c1", case=RenewalCase(case_id="c1", domain="a.com", customer_name="A"))
        self.cp = s.add_checkpoint(CheckpointType.TASK, "Do it")
        self.state = s

    async def load(self, case_id):
        return self.state.model_copy(deep=True) if case_id == "c1" else None

    async def save(self, state): self.state = state
    async def record_effect(self, state, key, value): state.effects[key] = value
    async def list_with_pending(self): return [self.state]


def client(mode="iap", domains="acme.com", emails=""):
    store = Store()
    app = FastAPI()
    auth = build_authenticator(mode, "AUD" if mode != "off" else "", domains, emails, verifier)
    app.include_router(build_router(store, authenticate=auth))
    return TestClient(app), store


def resolve(c, store, headers=None, claimed="spoof@acme.com"):
    return c.post(f"/cases/c1/checkpoints/{store.cp.id}/resolve",
                  json={"decision": {}, "analyst_email": claimed}, headers=headers or {})


IAP = {"x-goog-iap-jwt-assertion": "good"}


def test_the_verified_email_is_recorded_and_the_claimed_one_is_ignored():
    c, store = client()
    assert resolve(c, store, IAP).status_code == 200

    saved_cp = store.state.checkpoints[0]
    assert saved_cp.resolved_by == "ann@acme.com"                       # lower-cased, from the token
    audit = [a for a in store.state.audit_trail if a.action == "checkpoint_resolved"]
    assert audit[0].details["by"] == "ann@acme.com"
    assert "spoof@acme.com" not in repr(store.state.model_dump())


def test_no_token_is_401_and_nothing_changes():
    c, store = client()
    r = resolve(c, store)
    assert r.status_code == 401 and store.state.checkpoints[0].is_open


@pytest.mark.parametrize("token", ["forged", "unverified", "no-email"])
def test_a_bad_token_is_401(token):
    c, store = client()
    assert resolve(c, store, {"x-goog-iap-jwt-assertion": token}).status_code == 401
    assert store.state.checkpoints[0].is_open


def test_someone_outside_the_allowed_domains_is_403():
    c, store = client()
    r = resolve(c, store, {"x-goog-iap-jwt-assertion": "other-domain"})
    assert r.status_code == 403 and store.state.checkpoints[0].is_open


def test_an_individually_allowed_email_gets_in_and_no_list_means_anyone_signed_in():
    c, store = client(domains="", emails="eve@evil.com")
    assert resolve(c, store, {"x-goog-iap-jwt-assertion": "other-domain"}).status_code == 200
    c, store = client(domains="", emails="")
    assert resolve(c, store, {"x-goog-iap-jwt-assertion": "other-domain"}).status_code == 200


def test_every_review_route_needs_the_sign_in_not_only_the_writes():
    c, _ = client()
    for path in ("/review", "/review/queue", "/review/whoami"):
        assert c.get(path).status_code == 401, path
    assert c.get("/review/whoami", headers=IAP).json() == {"email": "ann@acme.com", "verified": True}


def test_google_mode_reads_a_bearer_token_and_ignores_the_iap_header():
    c, store = client("google")
    assert resolve(c, store, IAP).status_code == 401
    assert resolve(c, store, {"authorization": "Bearer good"}).status_code == 200


def test_with_auth_off_the_claimed_email_is_used_and_not_called_verified():
    c, store = client("off", domains="")
    assert resolve(c, store).status_code == 200
    assert store.state.checkpoints[0].resolved_by == "spoof@acme.com"
    assert c.get("/review/whoami").json() == {"email": "", "verified": False}


def test_a_misconfiguration_fails_at_startup_not_per_request():
    with pytest.raises(ValueError, match="AUTH_MODE"):
        build_authenticator("oauth")
    with pytest.raises(ValueError, match="AUTH_AUDIENCE"):
        build_authenticator("iap", "")


def test_attribute_prefers_the_verified_email():
    assert Identity("a@x.com", True).attribute("b@x.com") == "a@x.com"
    assert Identity().attribute("  b@x.com ") == "b@x.com"


@pytest.mark.parametrize("shadow, mode, fails", [
    (True, "off", False), (True, "iap", False), (False, "iap", False), (False, "google", False),
    (False, "off", True), (False, "", True), (False, " OFF ", True),
])
def test_a_live_service_refuses_to_start_without_authentication(shadow, mode, fails):
    from gws_ssm.identity import require_auth_for_live

    if fails:
        with pytest.raises(RuntimeError, match="AUTH_MODE"):
            require_auth_for_live(shadow, mode)
    else:
        require_auth_for_live(shadow, mode)
