"""Who is the analyst? Taken from a verified Google token, never from what the client says.

Every review action records an email. The page used to send it in the request body, so anyone who
could reach the service could act as anyone. With ``AUTH_MODE`` set, the email comes from a token
Google signed and is checked here; the body's ``analyst_email`` is ignored.

  off     no check (local use / shadow runs). The body's email is used and is not trustworthy.
  iap     behind Identity-Aware Proxy: the signed ``X-Goog-IAP-JWT-Assertion`` header.
  google  Cloud Run IAM / any Google ID token: ``Authorization: Bearer <id token>``.

``AUTH_AUDIENCE`` is the IAP audience (``/projects/N/global/backendServices/ID``) or the service URL.
``ANALYST_ALLOWED_DOMAINS`` / ``ANALYST_ALLOWED_EMAILS`` (comma-separated) restrict who may review.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from fastapi import HTTPException, Request

logger = logging.getLogger(__name__)

IAP_CERTS_URL = "https://www.gstatic.com/iap/verify/public_key"
IAP_ISSUER = "https://cloud.google.com/iap"
MODES = ("off", "iap", "google")


@dataclass(frozen=True)
class Identity:
    email: str = ""
    verified: bool = False

    def attribute(self, claimed: str = "") -> str:
        """The email to record: the verified one if there is one, otherwise what the client claimed."""
        return self.email if self.verified else (claimed or "").strip()


Verifier = Callable[[str, str, str], dict[str, Any]]   # (token, audience, mode) -> claims; raises ValueError


def verify_google_token(token: str, audience: str, mode: str) -> dict[str, Any]:
    """Check the token's signature, expiry, audience and (for IAP) issuer, and return its claims."""
    from google.auth.transport import requests as ga_requests
    from google.oauth2 import id_token

    request = ga_requests.Request()
    if mode == "iap":
        claims = id_token.verify_token(token, request, audience=audience, certs_url=IAP_CERTS_URL)
        if claims.get("iss") != IAP_ISSUER:
            raise ValueError("Not an IAP token")
        return claims
    return id_token.verify_oauth2_token(token, request, audience=audience)


def require_auth_for_live(shadow_mode: bool, auth_mode: str) -> None:
    """A service that really writes to Vector and Chat must not trust a typed-in email."""
    if not shadow_mode and (auth_mode or "off").strip().lower() == "off":
        raise RuntimeError(
            "SHADOW_MODE=false needs AUTH_MODE=iap or google: with AUTH_MODE=off anyone who can reach "
            "the service can approve quotes and post to Chat as anyone."
        )


def _csv(value: str) -> set[str]:
    return {v.strip().lower() for v in (value or "").split(",") if v.strip()}


def build_authenticator(
    mode: str = "off",
    audience: str = "",
    allowed_domains: str = "",
    allowed_emails: str = "",
    verifier: Verifier = verify_google_token,
) -> Callable[[Request], Awaitable[Identity]]:
    """The FastAPI dependency that turns a request into an ``Identity`` (401/403 when it can't)."""
    mode = (mode or "off").strip().lower()
    if mode not in MODES:
        raise ValueError(f"AUTH_MODE must be one of {', '.join(MODES)} (got {mode!r})")
    if mode != "off" and not audience:
        raise ValueError("AUTH_AUDIENCE is required when AUTH_MODE is not 'off'")
    domains, emails = _csv(allowed_domains), _csv(allowed_emails)

    async def authenticate(request: Request) -> Identity:
        if mode == "off":
            return Identity()

        if mode == "iap":
            token = request.headers.get("x-goog-iap-jwt-assertion", "")
        else:
            scheme, _, value = request.headers.get("authorization", "").partition(" ")
            token = value.strip() if scheme.lower() == "bearer" else ""
        if not token:
            raise HTTPException(status_code=401, detail="Sign in required")

        try:
            claims = await asyncio.to_thread(verifier, token, audience, mode)
        except Exception as exc:                       # bad signature, expired, wrong audience, certs unreachable
            logger.warning("Rejected a token: %s", type(exc).__name__)
            raise HTTPException(status_code=401, detail="Sign in required") from exc

        email = str(claims.get("email") or "").strip().lower()
        if not email or claims.get("email_verified") is False:
            raise HTTPException(status_code=401, detail="Sign in required")
        if (domains or emails) and email not in emails and email.rpartition("@")[2] not in domains:
            raise HTTPException(status_code=403, detail="You are not allowed to review cases")
        return Identity(email=email, verified=True)

    return authenticate
