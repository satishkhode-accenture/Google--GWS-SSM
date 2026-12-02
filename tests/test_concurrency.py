"""Two writers on one case: the later save must be refused, never silently overwrite the earlier one.

Regression: ``StateStore.save`` was a blind ``set``. An analyst decision saved while the orchestrator
was mid-run (it holds a copy loaded earlier and saves it back) was wiped out by the orchestrator's save.
"""

from __future__ import annotations

import importlib
import sys
import types
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import gws_ssm
from gws_ssm.models.case import RenewalCase
from gws_ssm.models.checkpoint import CheckpointType
from gws_ssm.models.quote import RenewalQuote
from gws_ssm.models.renewal_state import (
    CaseConflictError, RenewalStage, RenewalState, check_version, effect_key, merge_effects,
)
from gws_ssm.review import build_router

SRC = Path(gws_ssm.__file__).parent


class VersionedStore:
    """Same contract as StateStore: copies in and out, refuses a save from a stale copy."""

    def __init__(self, *states: RenewalState) -> None:
        self.docs = {s.case_id: s.model_dump(mode="json") for s in states}
        self.fail_record = False

    async def load(self, case_id):
        d = self.docs.get(case_id)
        return RenewalState.model_validate(d) if d else None

    async def record_effect(self, state, key, value):
        if self.fail_record:
            raise RuntimeError("database unavailable")
        self.docs[state.case_id].setdefault("effects", {})[key] = value     # no version change
        state.effects[key] = value

    async def save(self, state):
        stored = self.docs.get(state.case_id)
        check_version(state.case_id, None if stored is None else stored.get("version", 0), state.version)
        data = state.model_dump(mode="json")
        data["version"] = state.version + 1
        data["effects"] = merge_effects(data.get("effects"), (stored or {}).get("effects"))
        self.docs[state.case_id] = data
        state.effects = data["effects"]
        state.version += 1

    async def list_with_pending(self):
        return [RenewalState.model_validate(d) for d in self.docs.values()]


def make_state(case_id="c1", **kw) -> RenewalState:
    return RenewalState(case_id=case_id, case=RenewalCase(case_id=case_id, domain="acme.com", customer_name="Acme"), **kw)


# ── the rule ─────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("stored, expected", [(None, 0), (0, 0), (7, 7)])
def test_a_save_from_the_current_version_is_allowed(stored, expected):
    check_version("c1", stored, expected)


@pytest.mark.parametrize("stored, expected", [(1, 0), (8, 7), (0, 3), (None, 2)])
def test_a_save_from_any_other_version_is_refused(stored, expected):
    with pytest.raises(CaseConflictError):
        check_version("c1", stored, expected)


def test_a_document_saved_before_versions_existed_counts_as_version_zero():
    d = make_state().model_dump(mode="json")
    d.pop("version")
    assert RenewalState.model_validate(d).version == 0


# ── the store contract ───────────────────────────────────────────────────────

async def test_second_save_from_a_stale_copy_is_refused_and_the_first_survives():
    store = VersionedStore(make_state())
    analyst, orchestrator = await store.load("c1"), await store.load("c1")

    analyst.add_checkpoint(CheckpointType.TASK, "analyst change")
    await store.save(analyst)

    orchestrator.stage = RenewalStage.PRICING
    with pytest.raises(CaseConflictError):
        await store.save(orchestrator)

    saved = await store.load("c1")
    assert saved.stage == RenewalStage.INTAKE and len(saved.checkpoints) == 1


async def test_the_same_object_can_be_saved_repeatedly():
    # The orchestrator saves one state object several times in a run.
    store = VersionedStore(make_state())
    s = await store.load("c1")
    for stage in (RenewalStage.RESEARCH, RenewalStage.PRICING):
        s.stage = stage
        await store.save(s)
    assert (await store.load("c1")).version == 2


# ── the orchestrator ─────────────────────────────────────────────────────────

@pytest.fixture
def orchestrator_module(monkeypatch):
    for name in ("agents", "connectors", "infra", "services"):
        pkg = types.ModuleType(f"gws_ssm.{name}")
        pkg.__path__ = [str(SRC / name)]  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, f"gws_ssm.{name}", pkg)
    for name in (
        "gws_ssm.agents.approval_drafter", "gws_ssm.agents.document_intake", "gws_ssm.agents.entity_resolver",
        "gws_ssm.agents.reconciliation", "gws_ssm.agents.sales_comms", "gws_ssm.connectors.workspace",
        "gws_ssm.infra.bigquery", "gws_ssm.infra.firestore", "gws_ssm.services.agreement_drafter",
        "gws_ssm.services.approval_tracker", "gws_ssm.services.booking_monitor",
        "gws_ssm.services.contract_fetcher", "gws_ssm.services.quote_builder",
        "gws_ssm.services.quote_validator", "gws_ssm.services.skyvine_filler", "gws_ssm.services.stage_automator",
    ):
        monkeypatch.setitem(sys.modules, name, MagicMock())
    for name in ("gws_ssm.orchestrator", "gws_ssm.orchestrator.renewal_orchestrator"):
        monkeypatch.delitem(sys.modules, name, raising=False)
    return importlib.import_module("gws_ssm.orchestrator.renewal_orchestrator")


def orchestrator(module, store):
    o = module.RenewalOrchestrator.__new__(module.RenewalOrchestrator)
    o._store, o._workspace, o._sales_comms = store, MagicMock(), MagicMock()
    return o


async def test_an_analyst_save_during_a_run_is_kept_and_the_run_starts_over(orchestrator_module):
    store = VersionedStore(make_state())
    o = orchestrator(orchestrator_module, store)
    attempts = []

    original = o._stage_intake

    async def intake_with_analyst_interrupting_once(state):
        attempts.append(state.version)
        if len(attempts) == 1:  # the analyst saves while this run holds the old copy
            other = await store.load("c1")
            other.add_checkpoint(CheckpointType.TASK, "analyst change")
            await store.save(other)
        await original(state)

    o._stage_intake = intake_with_analyst_interrupting_once
    await o.run("c1")

    saved = await store.load("c1")
    assert [cp.title for cp in saved.checkpoints] == ["analyst change"]      # not overwritten
    assert saved.stage == RenewalStage.RESEARCH                              # and the run still finished
    assert attempts == [0, 1]


async def test_a_conflict_is_not_recorded_as_a_case_error(orchestrator_module):
    store = VersionedStore(make_state())
    o = orchestrator(orchestrator_module, store)

    async def always_conflicts(state):
        raise CaseConflictError("changed")

    o._stage_intake = always_conflicts
    await o.run("c1")        # gives up after a few attempts without raising

    saved = await store.load("c1")
    assert saved.stage == RenewalStage.INTAKE and saved.audit_trail == []


# ── the review endpoints ─────────────────────────────────────────────────────

def test_resolving_a_checkpoint_on_a_case_that_just_changed_is_a_409_and_changes_nothing():
    s = make_state()
    s.add_checkpoint(CheckpointType.TASK, "do it", key="t")
    store = VersionedStore(s)
    real_load = store.load

    async def load_then_someone_saves(case_id):
        copy = await real_load(case_id)
        rival = await real_load(case_id)
        rival.add_audit("orchestrator", "tick")
        await store.save(rival)             # lands after this request loaded its copy
        return copy

    store.load = load_then_someone_saves
    app = FastAPI()
    app.include_router(build_router(store))
    cp_id = s.checkpoints[0].id

    r = TestClient(app).post(f"/cases/c1/checkpoints/{cp_id}/resolve",
                             json={"decision": {"done": True}, "analyst_email": "a@x.com"})

    assert r.status_code == 409 and "changed while you were working" in r.json()["detail"]
    saved = RenewalState.model_validate(store.docs["c1"])
    assert [a.action for a in saved.audit_trail] == ["tick"]                 # rival's save intact
    assert saved.open_checkpoints(CheckpointType.TASK)                        # analyst's not applied


# ── side effects are not repeated ────────────────────────────────────────────

def quote_state() -> RenewalState:
    s = make_state(shadow_mode=False, quote=RenewalQuote(opportunity_id="OPP-1", domain="acme.com", quote_id="Q-1"))
    s.case.quote_id = "Q-1"
    s.add_checkpoint(CheckpointType.QUOTE_REVIEW, "Review", key="")
    return s


class Calls:
    def __init__(self) -> None:
        self.n = 0

    async def __call__(self, *a):
        self.n += 1


def resolve(store, submit, cp_id, rival=None):
    app = FastAPI()
    app.include_router(build_router(store, submit_quote=submit))
    return TestClient(app).post(f"/cases/c1/checkpoints/{cp_id}/resolve",
                                json={"decision": {"action": "approve", "approval_reason": "Because."}, "analyst_email": "a@x.com"})


def test_a_quote_whose_decision_save_was_refused_is_not_submitted_again_on_retry():
    s = quote_state()
    store = VersionedStore(s)
    submit, cp_id = Calls(), s.checkpoints[0].id
    real_load, loads = store.load, []

    async def first_load_is_overtaken(case_id):
        copy = await real_load(case_id)
        loads.append(1)
        if len(loads) == 1:            # someone saves after the first request loaded its copy
            rival = await real_load(case_id)
            rival.add_audit("orchestrator", "tick")
            await store.save(rival)
        return copy

    store.load = first_load_is_overtaken
    first = resolve(store, submit, cp_id)
    assert first.status_code == 409 and submit.n == 1          # sent, then the decision could not be saved

    second = resolve(store, submit, cp_id)                     # the analyst tries again
    assert second.status_code == 200
    assert submit.n == 1                                       # not sent twice
    saved = RenewalState.model_validate(store.docs["c1"])
    assert not saved.open_checkpoints(CheckpointType.QUOTE_REVIEW)
    assert [a.action for a in saved.audit_trail].count("quote_submitted") == 1


def test_a_failed_submit_leaves_no_entry_so_it_can_be_retried():
    s = quote_state()
    store = VersionedStore(s)

    async def boom(*a):
        raise RuntimeError("vector down")

    assert resolve(store, boom, s.checkpoints[0].id).status_code == 502
    ok = Calls()
    assert resolve(store, ok, s.checkpoints[0].id).status_code == 200 and ok.n == 1


def test_a_sent_quote_that_could_not_be_recorded_says_so_instead_of_pretending_nothing_happened():
    s = quote_state()
    store = VersionedStore(s)
    store.fail_record = True
    submit = Calls()

    r = resolve(store, submit, s.checkpoints[0].id)

    assert r.status_code == 502 and submit.n == 1
    assert "could not be recorded" in r.json()["detail"] and "Nothing was changed" not in r.json()["detail"]


async def test_a_stale_save_cannot_erase_an_entry_recorded_meanwhile():
    store = VersionedStore(make_state())
    stale, other = await store.load("c1"), await store.load("c1")
    await store.record_effect(other, effect_key("create_opportunity"), "OPP-1")

    stale.add_audit("orchestrator", "tick")
    await store.save(stale)            # no version change from record_effect, so this is allowed

    assert (await store.load("c1")).effects == {effect_key("create_opportunity"): "OPP-1"}
    assert stale.effects == {effect_key("create_opportunity"): "OPP-1"}


async def test_the_orchestrator_does_not_create_a_second_opportunity_when_its_save_is_refused(orchestrator_module):
    s = make_state(stage=RenewalStage.OPPORTUNITY)
    s.case.metadata["entity_resolution"] = {"legal_entity_id": "LE1", "contact_id": "C1"}
    store = VersionedStore(s)
    o = orchestrator(orchestrator_module, store)
    created = []

    class Automator:
        async def create_opportunity(self, state, entity):
            created.append(1)
            if len(created) == 1:      # an analyst save lands while the first attempt is mid-run
                other = await store.load("c1")
                other.add_audit("analyst", "edit")
                await store.save(other)
            return "OPP-1"

    o._stage_automator = Automator()
    await o.run("c1")

    saved = await store.load("c1")
    assert created == [1]                                   # one opportunity in Vector, not two
    assert saved.case.opportunity_id == "OPP-1" and saved.stage == RenewalStage.QUOTE


# ── run_to_wait ──────────────────────────────────────────────────────────────

async def test_run_to_wait_keeps_going_until_a_stage_makes_no_progress(orchestrator_module):
    # Regression: after an analyst's decision the case advanced one stage and then sat idle until
    # something else called the orchestrator again.
    store = VersionedStore(make_state())
    o = orchestrator(orchestrator_module, store)
    ran = []

    async def advance(state, to):
        ran.append(state.stage)
        state.stage = to
        await store.save(state)

    async def waiting(state):
        ran.append(state.stage)                  # waiting on someone: saves nothing, stage unchanged

    o._stage_intake = lambda s: advance(s, RenewalStage.RESEARCH)
    o._stage_research = lambda s: advance(s, RenewalStage.PRICING)
    o._stage_pricing = waiting

    await o.run_to_wait("c1")

    assert ran == [RenewalStage.INTAKE, RenewalStage.RESEARCH, RenewalStage.PRICING]
    assert (await store.load("c1")).stage == RenewalStage.PRICING


async def test_run_to_wait_stops_at_a_finished_case_and_is_bounded(orchestrator_module):
    store = VersionedStore(make_state(stage=RenewalStage.DONE))
    o = orchestrator(orchestrator_module, store)
    o.run = lambda case_id: (_ for _ in ()).throw(AssertionError("must not run a finished case"))
    await o.run_to_wait("c1")

    store = VersionedStore(make_state())
    o = orchestrator(orchestrator_module, store)
    calls = []

    async def flip(case_id):                      # a stage that always "changes" the case
        s = await store.load(case_id)
        s.stage = RenewalStage.PRICING if s.stage == RenewalStage.RESEARCH else RenewalStage.RESEARCH
        await store.save(s)
        calls.append(1)

    o.run = flip
    await o.run_to_wait("c1", max_steps=5)
    assert len(calls) == 5
