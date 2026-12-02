"""Booking Monitor (component #15) — deterministic.

Tracks signature execution, booking and provisioning on the quote.
If provisioning fails or runs past one day:
  - Opens an OMPF ticket or Cloud Helpdesk case with the order number.
Verifies licences in Google Admin once provisioned.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any

from gws_ssm.clock import utcnow
from gws_ssm.connectors.google_admin import GoogleAdminConnector
from gws_ssm.connectors.orders_reporting import OrdersReportingConnector
from gws_ssm.connectors.vector import VectorConnector
from gws_ssm.infra.bigquery import AuditLogger

logger = logging.getLogger(__name__)

_PROVISIONING_TIMEOUT_HOURS = 24


class BookingMonitor:
    def __init__(self) -> None:
        self._vector = VectorConnector()
        self._orders = OrdersReportingConnector()
        self._admin = GoogleAdminConnector()
        self._audit = AuditLogger()

    async def check_booking(self, case_id: str, quote_id: str) -> dict[str, Any]:
        deal_room = await self._vector.get_deal_room_status(quote_id)
        status = deal_room.get("booking_status", "pending")
        order_id = deal_room.get("order_id")

        result: dict[str, Any] = {
            "booking_status": status,
            "order_id": order_id,
            "provisioning_ok": False,
            "ticket_raised": False,
        }

        if status == "booked" and order_id:
            prov = await self._orders.get_provisioning_status(order_id)
            prov_status = prov.get("status", "pending")
            result["provisioning_status"] = prov_status

            if prov_status == "complete":
                result["provisioning_ok"] = True
                await self._audit.log(
                    case_id=case_id,
                    actor="booking_monitor",
                    action="provisioning_confirmed",
                    source_ref=order_id,
                )
            elif _is_timed_out(prov.get("started_at")):
                result["ticket_raised"] = True
                await self._raise_helpdesk_case(case_id, order_id, "provisioning_timeout")
            elif prov_status == "failed":
                result["ticket_raised"] = True
                await self._raise_helpdesk_case(case_id, order_id, "provisioning_failed")

        await self._audit.log(
            case_id=case_id,
            actor="booking_monitor",
            action="booking_checked",
            details=result,
        )
        return result

    async def verify_licences(self, case_id: str, domain: str, expected_qty: int) -> bool:
        subs = await self._admin.list_subscriptions(domain)
        actual = sum(s.get("seats", {}).get("licensedNumberOfSeats", 0) for s in subs)
        ok = actual >= expected_qty
        await self._audit.log(
            case_id=case_id,
            actor="booking_monitor",
            action="licences_verified",
            details={"expected": expected_qty, "actual": actual, "ok": ok},
        )
        return ok

    async def _raise_helpdesk_case(self, case_id: str, order_id: str, reason: str) -> None:
        # In production: call Cloud Helpdesk API or OMPF API
        logger.warning(
            "Case %s: raising helpdesk ticket for order %s, reason=%s",
            case_id,
            order_id,
            reason,
        )
        await self._audit.log(
            case_id=case_id,
            actor="booking_monitor",
            action="helpdesk_ticket_raised",
            source_ref=order_id,
            details={"reason": reason},
        )


def _is_timed_out(started_at: str | None) -> bool:
    if not started_at:
        return False
    try:
        start = datetime.fromisoformat(started_at)
        return (utcnow() - start) > timedelta(hours=_PROVISIONING_TIMEOUT_HOURS)
    except ValueError:
        return False
