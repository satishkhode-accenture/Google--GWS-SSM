"""Google Admin connector.

Retrieves customer subscription data: active subscriptions, plan, channel,
secondary (off-domain) email, billing ID via the Admin SDK or a custom connector.
"""

from __future__ import annotations

import logging
from typing import Any

import httpx
from tenacity import retry, stop_after_attempt, wait_exponential

from gws_ssm.config import get_settings
from gws_ssm.infra.secret_manager import get_secret

logger = logging.getLogger(__name__)

_settings = get_settings()


class GoogleAdminConnector:
    def __init__(self) -> None:
        self._base = _settings.google_admin_api_base_url
        self._client: httpx.AsyncClient | None = None

    async def _client_(self) -> httpx.AsyncClient:
        if self._client is None:
            sa_json = await get_secret(_settings.secret_google_admin_sa)
            # In production: use google-auth with the service account to obtain a token.
            # Here we pass it via the Authorization header as a bearer token placeholder.
            self._client = httpx.AsyncClient(
                base_url=self._base,
                headers={"X-SA-Credentials": sa_json, "Content-Type": "application/json"},
                timeout=30.0,
            )
        return self._client

    @retry(stop=stop_after_attempt(3), wait=wait_exponential(min=1, max=10))
    async def get_customer(self, domain: str) -> dict[str, Any]:
        """Return the Dasher customer record for a domain."""
        client = await self._client_()
        resp = await client.get("/customers/my_customer", params={"domain": domain})
        resp.raise_for_status()
        return resp.json()

    @retry(stop=stop_after_attempt(3), wait=wait_exponential(min=1, max=10))
    async def list_subscriptions(self, domain: str) -> list[dict[str, Any]]:
        """Return active subscriptions including plan, channel and billing details."""
        client = await self._client_()
        resp = await client.get(
            "/subscriptions",
            params={"customerId": domain, "maxResults": 100},
        )
        resp.raise_for_status()
        return resp.json().get("subscriptions", [])

    @retry(stop=stop_after_attempt(3), wait=wait_exponential(min=1, max=10))
    async def get_secondary_email(self, domain: str) -> str | None:
        """Return the off-domain email (secondary admin contact)."""
        client = await self._client_()
        resp = await client.get(f"/users", params={"domain": domain, "query": "isAdmin=true"})
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        users = resp.json().get("users", [])
        for user in users:
            recovery = user.get("recoveryEmail")
            if recovery and not recovery.endswith(domain):
                return recovery
        return None

    async def close(self) -> None:
        if self._client:
            await self._client.aclose()
