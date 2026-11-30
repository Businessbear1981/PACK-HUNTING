"""
The ArtifactStore contract, run identically against every backend
(in-memory, fcntl FileArtifactStore, SQLite, Postgres). A new backend --
e.g. the CUBE engine's Durable Objects adapter -- is done when it passes this
file unchanged.
"""
from __future__ import annotations

import asyncio

import pytest
from pydantic import ValidationError

from contracts.stigmergy_contracts import AgentRole, ArtifactKind, StoreQuery, WriteOutcome, WriteRequest
from tests.store_backends import ALL_BACKENDS, make_store


def req(key, *, kind=ArtifactKind.FINDING, role=AgentRole.SCOUT, agent="a1", content=None, ev=None, round_=0, conf=None, parents=()):
    return WriteRequest(key=key, kind=kind, role=role, agent_id=agent, content=content or {"v": key},
                        rationale="contract test", expected_version=ev, round=round_, confidence=conf,
                        parent_versions=parents)


@pytest.fixture(params=ALL_BACKENDS)
def store(request, tmp_path):
    return make_store(request.param, tmp_path)


def run(coro):
    return asyncio.run(coro)


def test_first_write_is_version_1_and_readable(store):
    r = run(store.write(req("k")))
    assert r.outcome == WriteOutcome.OK and r.record.version == 1
    got = run(store.read("k"))
    assert got.version == 1 and got.content == {"v": "k"} and got.rationale == "contract test"


def test_read_missing_is_none_and_history_empty(store):
    assert run(store.read("nope")) is None
    assert run(store.read_all_versions("nope")) == []


def test_append_only_versions_are_monotonic_and_history_kept(store):
    for i in range(3):
        run(store.write(req("k", content={"i": i})))
    hist = run(store.read_all_versions("k"))
    assert [h.version for h in hist] == [1, 2, 3]
    assert [h.content["i"] for h in hist] == [0, 1, 2]
    assert run(store.read("k")).content == {"i": 2}


def test_expected_version_match_succeeds(store):
    run(store.write(req("k")))
    r = run(store.write(req("k", ev=1)))
    assert r.outcome == WriteOutcome.OK and r.record.version == 2


def test_create_only_with_expected_version_zero(store):
    assert run(store.write(req("k", ev=0))).outcome == WriteOutcome.OK
    r = run(store.write(req("k", ev=0)))
    assert r.outcome == WriteOutcome.CONFLICT and r.conflict.actual_version == 1


def test_stale_expected_version_conflicts_and_never_overwrites(store):
    run(store.write(req("k", content={"w": "first"})))
    run(store.write(req("k", content={"w": "second"})))
    r = run(store.write(req("k", content={"w": "stale"}, ev=1, agent="loser")))
    assert r.outcome == WriteOutcome.CONFLICT
    assert r.conflict.expected_version == 1 and r.conflict.actual_version == 2
    assert r.conflict.attempted_by == "loser"
    assert run(store.read("k")).content == {"w": "second"}
    assert len(run(store.read_all_versions("k"))) == 2


def test_reject_does_not_log_conflict_but_deposit_does(store):
    run(store.write(req("k")))
    run(store.write(req("k", ev=5), on_conflict="reject"))
    assert run(store.conflicts()) == []
    run(store.write(req("k", ev=5, agent="b"), on_conflict="deposit"))
    c = run(store.conflicts())
    assert len(c) == 1 and c[0].attempted_by == "b" and c[0].expected_version == 5


def test_blank_rationale_rejected_before_store(store):
    # WriteRequest is only the call shape; ArtifactRecord enforces the rule,
    # so every backend must raise before anything is persisted.
    bad = WriteRequest(key="k", kind=ArtifactKind.FINDING, role=AgentRole.SCOUT, agent_id="a", content={}, rationale=" ")
    with pytest.raises(ValidationError):
        run(store.write(bad))
    assert run(store.read("k")) is None


def test_query_filters_and_latest_semantics(store):
    run(store.write(req("finding:1", round_=0)))
    run(store.write(req("finding:2", round_=1)))
    run(store.write(req("insight:1", kind=ArtifactKind.INSIGHT, role=AgentRole.ANALYST, round_=1)))
    run(store.write(req("finding:1", round_=2)))  # head of finding:1 moves to round 2
    kinds = run(store.query(StoreQuery(kinds=(ArtifactKind.FINDING,))))
    assert sorted(r.key for r in kinds) == ["finding:1", "finding:2"]
    # latest-first semantics: finding:1's head is round 2, so round_eq=0 excludes it
    assert run(store.query(StoreQuery(round_eq=0))) == []
    assert {r.key for r in run(store.query(StoreQuery(round_lte=1)))} == {"finding:2", "insight:1"}
    assert len(run(store.query(StoreQuery(key_prefix="finding:", only_latest=False)))) == 3
    assert [r.key for r in run(store.query(StoreQuery(roles=(AgentRole.ANALYST,))))] == ["insight:1"]


def test_audit_log_has_every_version_in_write_order(store):
    for k in ["a", "b", "a", "c"]:
        run(store.write(req(k)))
    log = run(store.audit_log())
    assert [(r.key, r.version) for r in log] == [("a", 1), ("b", 1), ("a", 2), ("c", 1)]


def test_parent_versions_and_confidence_round_trip(store):
    r = run(store.write(req("i", kind=ArtifactKind.INSIGHT, role=AgentRole.ANALYST, conf=0.83, parents=("finding:1@1",))))
    got = run(store.read("i"))
    assert got.confidence == pytest.approx(0.83) and got.parent_versions == ("finding:1@1",)
    assert got.versioned_key == "i@1" and r.record.versioned_key == "i@1"


def test_new_1_1_kinds_and_roles_are_storable(store):
    r = run(store.write(req("decision:x", kind=ArtifactKind.DECISION, role=AgentRole.COORDINATOR)))
    assert r.outcome == WriteOutcome.OK
    assert run(store.read("decision:x")).role == AgentRole.COORDINATOR


def test_concurrent_coroutines_lose_nothing(store):
    async def go():
        await asyncio.gather(*(store.write(req("hot", agent=f"w{i}")) for i in range(40)))
        return await store.read_all_versions("hot")
    hist = run(go())
    assert [h.version for h in hist] == list(range(1, 41))


def test_concurrent_claims_exactly_one_winner(store):
    run(store.write(req("task:1", kind=ArtifactKind.TASK, role=AgentRole.META_CONTROLLER)))
    async def go():
        return await asyncio.gather(*(store.write(req("task:1", kind=ArtifactKind.TASK, role=AgentRole.META_CONTROLLER, agent=f"c{i}", ev=1), on_conflict="deposit") for i in range(12)))
    results = run(go())
    assert sum(r.outcome == WriteOutcome.OK for r in results) == 1
    assert len(run(store.conflicts())) == 11


def test_status_never_raises_and_names_backend(store):
    s = store.status()
    assert s["backend"] in {"in_memory", "file", "sqlite", "postgres"} and "durable" in s
