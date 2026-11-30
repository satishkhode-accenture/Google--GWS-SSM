"""Skyvine (Pricing Desk) connector.

Skyvine manages discount, trial and term-reset approvals.
Access path is unconfirmed; this module provides two modes:
  1. API mode  — submits and polls a REST endpoint.
  2. Fallback  — returns a pre-filled text block for the analyst to paste in.
The fallback is always available; API mode is activated when SKYVINE_API_BASE_URL
resolves and the secret is present.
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


class SkyvineConnector:
    """API mode — used when Skyvine exposes an HTTP endpoint."""

    def __init__(self) -> None:
        self._base = _settings.skyvine_api_base_url
        self._client: httpx.AsyncClient | None = None

    async def _client_(self) -> httpx.AsyncClient:
        if self._client is None:
            api_key = await get_secret(_settings.secret_skyvine_api_key)
            self._client = httpx.AsyncClient(
                base_url=self._base,
                headers={"Authorization": f"Bearer {api_key}"},
                timeout=30.0,
            )
        return self._client

    @retry(stop=stop_after_attempt(3), wait=wait_exponential(min=1, max=10))
    async def submit_pricing_request(self, payload: dict[str, Any]) -> dict[str, Any]:
        client = await self._client_()
        resp = await client.post("/pricing-requests", json=payload)
        resp.raise_for_status()
        return resp.json()

    @retry(stop=stop_after_attempt(3), wait=wait_exponential(min=1, max=10))
    async def get_request_status(self, request_id: str) -> dict[str, Any]:
        client = await self._client_()
        resp = await client.get(f"/pricing-requests/{request_id}")
        resp.raise_for_status()
        return resp.json()

    async def close(self) -> None:
        if self._client:
            await self._client.aclose()


class SkyvineFallback:
    """Fallback mode — analyst pastes the pre-filled text into Skyvine."""

    def build_request_text(
        self,
        domain: str,
        skus: list[dict[str, Any]],
        term_months: int,
        discount: float,
        partner_margin: float | None,
        use_case: str,
        current_contract_id: str | None,
        list_prices: dict[str, float],
        rep_email: str,
    ) -> str:
        lines = [
            f"Customer domain: {domain}",
            f"Rep email: {rep_email}",
            f"Term: {term_months} months",
            f"Use case: {use_case}",
            "",
            "SKUs and pricing:",
        ]
        for sku in skus:
            lp = list_prices.get(sku["sku_id"], 0.0)
            lines.append(
                f"  {sku['sku_name']} ({sku['sku_id']}): "
                f"qty {sku['quantity']}, discount {discount:.1f}%, "
                f"list price {lp:.4f}, net {lp * (1 - discount / 100):.4f}"
            )
        if partner_margin is not None:
            lines.append(f"\nPartner margin: {partner_margin:.1f}%")
        if current_contract_id:
            lines.append(f"\nCurrent contract ID: {current_contract_id}")
        return "\n".join(lines)
