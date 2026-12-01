"""Vector (Salesforce-based CRM) connector.

Talks to the Vector MCP server or REST API. Covers:
  - Cases: read + write
  - Opportunities: read + write (stages 0–3)
  - Quotes: read + write (primary quote, lines, ramps, entitlements)
  - Deal room: read status
  - Legal agreements: create draft
  - Entitlements: read billing frequency
"""

from __future__ import annotations

import logging
from datetime import date, datetime
from typing import Any

import httpx
from tenacity import retry, stop_after_attempt, wait_exponential

from gws_ssm.config import get_settings
from gws_ssm.infra.secret_manager import get_secret

logger = logging.getLogger(__name__)

_settings = get_settings()


class VectorConnector:
    def __init__(self) -> None:
        self._base = _settings.vector_api_base_url
        self._client: httpx.AsyncClient | None = None

    async def _client_(self) -> httpx.AsyncClient:
        if self._client is None:
            api_key = await get_secret(_settings.secret_vector_api_key)
            self._client = httpx.AsyncClient(
                base_url=self._base,
                headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                timeout=30.0,
            )
        return self._client

    @retry(stop=stop_after_attempt(3), wait=wait_exponential(min=1, max=10))
    async def get_case(self, case_id: str) -> dict[str, Any]:
        client = await self._client_()
        resp = await client.get(f"/cases/{case_id}")
        resp.raise_for_status()
        return resp.json()

    @retry(stop=stop_after_attempt(3), wait=wait_exponential(min=1, max=10))
    async def list_renewal_opportunities(self, window_days: int = 90) -> list[dict[str, Any]]:
        """Return opportunities whose contract end date falls within the scan window."""
        client = await self._client_()
        resp = await client.get(
            "/opportunities",
            params={"type": "renewal", "end_within_days": window_days, "stage": "0,1,2"},
        )
        resp.raise_for_status()
        return resp.json().get("opportunities", [])

    @retry(stop=stop_after_attempt(3), wait=wait_exponential(min=1, max=10))
    async def list_closed_deals(self, domain: str, stage: str = "4") -> list[dict[str, Any]]:
        """Past opportunities for one domain that reached ``stage`` (4 = closed).

        This is not ``list_renewal_opportunities``: that one looks *forward* (contract ends within N
        days) and is fixed to stages 0-2, so it can never return a closed deal. Any type of deal is
        included, since a past new-business deal names the same legal entity and contact.
        The ``domain`` and ``stage`` query parameters are assumed to behave like the ones the other
        calls here already use; callers should still check ``domain`` and ``stage`` on the results.
        """
        client = await self._client_()
        resp = await client.get("/opportunities", params={"domain": domain, "stage": stage})
        resp.raise_for_status()
        return resp.json().get("opportunities", [])

    @retry(stop=stop_after_attempt(3), wait=wait_exponential(min=1, max=10))
    async def get_opportunity(self, opp_id: str) -> dict[str, Any]:
        client = await self._client_()
        resp = await client.get(f"/opportunities/{opp_id}")
        resp.raise_for_status()
        return resp.json()

    @retry(stop=stop_after_attempt(3), wait=wait_exponential(min=1, max=10))
    async def create_opportunity(self, payload: dict[str, Any]) -> dict[str, Any]:
        client = await self._client_()
        resp = await client.post("/opportunities", json=payload)
        resp.raise_for_status()
        logger.info("Created opportunity %s", resp.json().get("id"))
        return resp.json()

    @retry(stop=stop_after_attempt(3), wait=wait_exponential(min=1, max=10))
    async def update_opportunity(self, opp_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        client = await self._client_()
        resp = await client.patch(f"/opportunities/{opp_id}", json=payload)
        resp.raise_for_status()
        return resp.json()

    @retry(stop=stop_after_attempt(3), wait=wait_exponential(min=1, max=10))
    async def get_entitlements(self, domain: str) -> list[dict[str, Any]]:
        client = await self._client_()
        resp = await client.get("/entitlements", params={"domain": domain})
        resp.raise_for_status()
        return resp.json().get("entitlements", [])

    @retry(stop=stop_after_attempt(3), wait=wait_exponential(min=1, max=10))
    async def create_quote(self, opp_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        client = await self._client_()
        resp = await client.post(f"/opportunities/{opp_id}/quotes", json=payload)
        resp.raise_for_status()
        logger.info("Created quote %s", resp.json().get("id"))
        return resp.json()

    @retry(stop=stop_after_attempt(3), wait=wait_exponential(min=1, max=10))
    async def submit_quote(self, quote_id: str, approval_reason: str) -> dict[str, Any]:
        client = await self._client_()
        resp = await client.post(
            f"/quotes/{quote_id}/submit",
            json={"approval_reason": approval_reason},
        )
        resp.raise_for_status()
        return resp.json()

    @retry(stop=stop_after_attempt(3), wait=wait_exponential(min=1, max=10))
    async def get_deal_room_status(self, quote_id: str) -> dict[str, Any]:
        client = await self._client_()
        resp = await client.get(f"/quotes/{quote_id}/deal_room")
        resp.raise_for_status()
        return resp.json()

    @retry(stop=stop_after_attempt(3), wait=wait_exponential(min=1, max=10))
    async def create_legal_agreement(self, quote_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        client = await self._client_()
        resp = await client.post(f"/quotes/{quote_id}/agreements", json=payload)
        resp.raise_for_status()
        return resp.json()

    async def close(self) -> None:
        if self._client:
            await self._client.aclose()
