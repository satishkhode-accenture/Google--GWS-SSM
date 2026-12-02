"""StateStore against an in-memory stand-in for Firestore.

This checks our use of the transaction (version check, version bump, effects merge, field-path
update), not Firestore itself; that still needs one run against a real database.
"""

from __future__ import annotations

import importlib
import sys
import types

import pytest

from gws_ssm.models.case import RenewalCase
from gws_ssm.models.renewal_state import CaseConflictError, RenewalState


class Snap:
    def __init__(self, data): self._d = data
    exists = property(lambda self: self._d is not None)
    def to_dict(self): return None if self._d is None else dict(self._d)


class Ref:
    def __init__(self, db, key): self.db, self.key = db, key
    async def get(self, transaction=None): return Snap(self.db.docs.get(self.key))
    async def update(self, fields):
        doc = self.db.docs[self.key]
        for path, value in fields.items():
            target = doc
            *parents, leaf = path.split(".")
            for p in parents:
                target = target.setdefault(p, {})
            target[leaf] = value


class Tx:
    def __init__(self, db): self.db, self.writes = db, []
    def set(self, ref, data): self.writes.append((ref, data))


class Db:
    def __init__(self): self.docs, self.before_commit = {}, None
    def collection(self, name): return types.SimpleNamespace(document=lambda k: Ref(self, k))
    def transaction(self): return Tx(self)


@pytest.fixture
def store(monkeypatch):
    fs = types.ModuleType("google.cloud.firestore")
    db = Db()
    fs.AsyncClient = lambda **kw: db
    fs.AsyncDocumentReference = Ref

    def async_transactional(fn):
        async def run(tx):
            await fn(tx)
            if db.before_commit:
                db.before_commit()                # someone else writes while we are inside the transaction
            for ref, data in tx.writes:
                ref.db.docs[ref.key] = data
        return run

    fs.async_transactional = async_transactional
    fs.Increment = lambda n: ("inc", n)
    cloud = types.ModuleType("google.cloud")
    cloud.firestore = fs
    monkeypatch.setitem(sys.modules, "google.cloud", cloud)
    monkeypatch.setitem(sys.modules, "google.cloud.firestore", fs)
    import gws_ssm
    from pathlib import Path
    pkg = types.ModuleType("gws_ssm.infra")      # the real package's __init__ pulls in other cloud SDKs
    pkg.__path__ = [str(Path(gws_ssm.__file__).parent / "infra")]  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "gws_ssm.infra", pkg)
    monkeypatch.delitem(sys.modules, "gws_ssm.infra.firestore", raising=False)
    monkeypatch.setattr("gws_ssm.config.get_settings",
                        lambda: types.SimpleNamespace(gcp_project_id="p", firestore_database="d"))
    module = importlib.import_module("gws_ssm.infra.firestore")
    s = module.StateStore()
    s.db = db
    return s


def new_state(case_id="c1") -> RenewalState:
    return RenewalState(case_id=case_id, case=RenewalCase(case_id=case_id, domain="a.com", customer_name="A"))


async def test_first_save_creates_version_one_and_the_object_can_be_saved_again(store):
    s = new_state()
    await store.save(s)
    assert s.version == 1 and store.db.docs["c1"]["version"] == 1
    await store.save(s)
    assert s.version == 2 and (await store.load("c1")).version == 2


async def test_a_second_creator_of_the_same_case_is_refused(store):
    await store.save(new_state())
    with pytest.raises(CaseConflictError):
        await store.save(new_state())              # version 0 against a stored version 1


async def test_a_stale_copy_is_refused_and_the_stored_case_is_unchanged(store):
    await store.save(new_state())
    a, b = await store.load("c1"), await store.load("c1")
    a.add_audit("x", "first")
    await store.save(a)
    b.add_audit("x", "second")
    with pytest.raises(CaseConflictError):
        await store.save(b)
    assert [e.action for e in (await store.load("c1")).audit_trail] == ["first"]


async def test_a_document_saved_before_versions_existed_can_be_saved(store):
    s = new_state()
    d = s.model_dump(mode="json")
    d.pop("version")
    store.db.docs["c1"] = d
    loaded = await store.load("c1")
    await store.save(loaded)
    assert store.db.docs["c1"]["version"] == 1


async def test_a_recorded_effect_survives_a_save_from_a_copy_that_missed_it(store):
    await store.save(new_state())
    stale, other = await store.load("c1"), await store.load("c1")
    await store.record_effect(other, "e_chat_received", {"ok": True})
    assert store.db.docs["c1"]["version"] == 1               # recording does not change the version

    await store.save(stale)
    assert store.db.docs["c1"]["effects"] == {"e_chat_received": {"ok": True}}
    assert stale.effects == {"e_chat_received": {"ok": True}}


async def test_update_field_bumps_the_version(store):
    await store.save(new_state())
    await store.update_field("c1", stage="error")
    assert store.db.docs["c1"]["version"] == ("inc", 1)       # Increment is applied by Firestore itself
