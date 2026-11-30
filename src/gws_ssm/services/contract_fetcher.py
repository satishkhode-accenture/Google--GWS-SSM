"""Contract Fetcher (component #4) — deterministic.

Pulls subscription, dates, discounts, partner margin and billing details
from Google Admin, Oreo and Cloud Orders Reporting.
"""

from __future__ import annotations

import logging
from typing import Any

from gws_ssm.connectors.google_admin import GoogleAdminConnector
from gws_ssm.connectors.orders_reporting import OrdersReportingConnector
from gws_ssm.connectors.oreo import OreoConnector
from gws_ssm.infra.bigquery import AuditLogger

logger = logging.getLogger(__name__)


class ContractFetcher:
    def __init__(self) -> None:
        self._admin = GoogleAdminConnector()
        self._oreo = OreoConnector()
        self._orders = OrdersReportingConnector()
        self._audit = AuditLogger()

    async def fetch(self, case_id: str, domain: str) -> dict[str, Any]:
        """Return raw data from each source for the Reconciliation Agent."""
        admin_subs, admin_email, oreo_deals, orders_data = await _gather(
            self._admin, self._oreo, self._orders, domain
        )

        await self._audit.log(
            case_id=case_id,
            actor="contract_fetcher",
            action="sources_fetched",
            details={
                "admin_subscriptions": len(admin_subs),
                "oreo_deals": len(oreo_deals),
            },
        )
        return {
            "google_admin": {"subscriptions": admin_subs, "secondary_email": admin_email},
            "oreo": {"deals": oreo_deals},
            "cloud_orders_reporting": orders_data,
        }


async def _gather(
    admin: GoogleAdminConnector,
    oreo: OreoConnector,
    orders: OrdersReportingConnector,
    domain: str,
) -> tuple[list[Any], Any, list[Any], Any]:
    import asyncio

    return await asyncio.gather(
        admin.list_subscriptions(domain),
        admin.get_secondary_email(domain),
        oreo.get_deals_for_domain(domain),
        orders.get_subscription_details(domain),
        return_exceptions=False,
    )
