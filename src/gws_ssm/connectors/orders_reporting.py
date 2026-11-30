"""Cloud Orders Reporting connector.

Returns offline subscription details used for the renewal baseline
and provisioning checks.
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


class OrdersReportingConnector:
    def __init__(self) -> None:
        self._base = _settings.orders_reporting_api_base_url
        self._client: httpx.AsyncClient | None = None

    async def _client_(self) -> httpx.AsyncClient:
        if self._client is None:
            api_key = await get_secret(_settings.secret_orders_reporting_api_key)
            self._client = httpx.AsyncClient(
                base_url=self._base,
                headers={"Authorization": f"Bearer {api_key}"},
                timeout=30.0,
            )
        return self._client

    @retry(stop=stop_after_attempt(3), wait=wait_exponential(min=1, max=10))
    async def get_subscription_details(self, domain: str) -> dict[str, Any]:
        client = await self._client_()
        resp = await client.get("/subscriptions", params={"domain": domain})
        resp.raise_for_status()
        return resp.json()

    @retry(stop=stop_after_attempt(3), wait=wait_exponential(min=1, max=10))
    async def get_order(self, order_id: str) -> dict[str, Any]:
        client = await self._client_()
        resp = await client.get(f"/orders/{order_id}")
        resp.raise_for_status()
        return resp.json()

    @retry(stop=stop_after_attempt(3), wait=wait_exponential(min=1, max=10))
    async def get_provisioning_status(self, order_id: str) -> dict[str, Any]:
        client = await self._client_()
        resp = await client.get(f"/orders/{order_id}/provisioning")
        resp.raise_for_status()
        return resp.json()

    async def close(self) -> None:
        if self._client:
            await self._client.aclose()
