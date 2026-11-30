"""One contract-term rule for pricing, the quote, Skyvine and the Vector opportunity.

Regression: the end date is the last day of the term, but each place counted raw month differences
and treated it as exclusive. A 2024-01-01 -> 2026-12-31 contract came out as 35 months, dropping a
whole contract year (and its yearly ramp). Each service also kept its own copy of that arithmetic.
"""

from __future__ import annotations

import importlib
import sys
import types
from datetime import date, datetime
from pathlib import Path
from unittest.mock import MagicMock

import pytest

import gws_ssm
from gws_ssm.models.case import PriorContractData, RenewalCase
from gws_ssm.models.renewal_state import RenewalState

SRC = Path(gws_ssm.__file__).parent


def baseline(start: datetime | None, end: datetime | None) -> PriorContractData:
    return PriorContractData(domain="acme.com", contract_start=start, contract_end=end)


@pytest.mark.parametrize(
    "start, end, expected",
    [
        (datetime(2024, 1, 1), datetime(2024, 12, 31), 12),      # one calendar year
        (datetime(2024, 1, 1), datetime(2025, 12, 31), 24),      # was 23 -> one ramp instead of two
        (datetime(2024, 1, 1), datetime(2026, 12, 31), 36),      # was 35
        (datetime(2024, 3, 15), datetime(2026, 3, 14), 24),      # anniversary-to-day-before
        (datetime(2025, 1, 1), datetime(2027, 1, 1), 24),        # end on the 1st still 24
        (datetime(2025, 1, 1), datetime(2028, 1, 1), 36),
        (datetime(2024, 2, 1), datetime(2025, 1, 31), 12),
        (datetime(2024, 1, 1), datetime(2024, 6, 30), 12),       # never below 12
        (datetime(2024, 1, 1), datetime(2024, 2, 29), 12),       # leap-year end of February
        (None, datetime(2025, 1, 1), 12),                        # unknown dates -> default
        (datetime(2025, 1, 1), None, 12),
        (None, None, 12),
    ],
)
def test_term_months(start, end, expected):
    assert baseline(start, end).term_months == expected


def test_leap_day_end_does_not_crash_or_overcount():
    assert baseline(datetime(2023, 3, 1), datetime(2024, 2, 29)).term_months == 12


@pytest.fixture
def services(monkeypatch):
    """The real quote builder, Skyvine filler and stage automator, with cloud SDKs stubbed."""
    for name in ("connectors", "infra", "services"):
        pkg = types.ModuleType(f"gws_ssm.{name}")
        pkg.__path__ = [str(SRC / name)]  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, f"gws_ssm.{name}", pkg)
    for name in ("gws_ssm.connectors.vector", "gws_ssm.connectors.skyvine", "gws_ssm.infra.bigquery"):
        monkeypatch.setitem(sys.modules, name, MagicMock())
    mods = {}
    for name in ("quote_builder", "skyvine_filler", "stage_automator"):
        monkeypatch.delitem(sys.modules, f"gws_ssm.services.{name}", raising=False)
        mods[name] = importlib.import_module(f"gws_ssm.services.{name}")
    return types.SimpleNamespace(**mods)


def test_every_service_uses_the_shared_rule(services):
    b = baseline(datetime(2024, 1, 1), datetime(2026, 12, 31))
    assert services.quote_builder._term_from_baseline(b) == 36
    assert services.skyvine_filler._term(b) == 36

    state = RenewalState(
        case_id="c1", case=RenewalCase(case_id="c1", domain="acme.com", customer_name="Acme"),
        prior_contract=b,
    )
    assert services.stage_automator._build_opportunity_payload(state, {})["term_months"] == 36


def test_services_default_to_twelve_months_without_a_baseline(services):
    assert services.quote_builder._term_from_baseline(None) == 12
    assert services.skyvine_filler._term(None) == 12


def test_opportunity_close_date_works_in_every_month(services, monkeypatch):
    # Regression: date.today().replace(month=month + 2) raised ValueError in November and December.
    state = RenewalState(
        case_id="c1", case=RenewalCase(case_id="c1", domain="acme.com", customer_name="Acme"),
    )
    real_date = date

    for frozen, expected in [
        (date(2026, 1, 31), "2026-03-31"),
        (date(2026, 10, 15), "2026-12-15"),
        (date(2026, 11, 30), "2027-01-30"),
        (date(2026, 12, 31), "2027-02-28"),   # day clamps to the end of February
    ]:
        class FrozenDate(real_date):
            @classmethod
            def today(cls, _frozen=frozen):
                return _frozen

        monkeypatch.setattr(services.stage_automator, "date", FrozenDate)
        payload = services.stage_automator._build_opportunity_payload(state, {})
        assert payload["close_date"] == expected
