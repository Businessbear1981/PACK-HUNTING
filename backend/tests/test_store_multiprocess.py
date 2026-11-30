"""
Concurrency stress across OS processes (ADR-0005's open gap) and the
conflict-resolution strategy, against every backend that can be shared
between processes. Processes are spawned, not forked: no shared memory, no
shared Python locks -- only the backend's own locking stands between them.
"""
from __future__ import annotations

import asyncio
import multiprocessing as mp

import pytest

from contracts.stigmergy_contracts import AgentRole, ArtifactKind, StoreQuery, WriteOutcome, WriteRequest
from tests import _mp_worker
from tests.store_backends import PROCESS_BACKENDS, make_store

PROCS = 8
PER_PROC = 25


def _pool():
    return mp.get_context("spawn").Pool(PROCS)


@pytest.mark.stress
@pytest.mark.parametrize("backend", PROCESS_BACKENDS)
def test_many_processes_append_same_key_no_lost_or_duplicate_versions(backend, tmp_path):
    make_store(backend, tmp_path, "stress")  # create schema/file once
    with _pool() as pool:
        done = pool.starmap(_mp_worker.append_many, [(backend, str(tmp_path), "stress", w, PER_PROC) for w in range(PROCS)])
    assert sum(done) == PROCS * PER_PROC
    store = make_store(backend, tmp_path, "stress")
    hist = asyncio.run(store.read_all_versions("hot"))
    assert [h.version for h in hist] == list(range(1, PROCS * PER_PROC + 1))
    pairs = {(h.content["worker"], h.content["i"]) for h in hist}
    assert len(pairs) == PROCS * PER_PROC  # every write present exactly once
    for w in range(PROCS):  # each worker's private key also intact
        assert len(asyncio.run(store.read_all_versions(f"own:{w}"))) == PER_PROC
    assert len(asyncio.run(store.audit_log())) == 2 * PROCS * PER_PROC


@pytest.mark.stress
@pytest.mark.parametrize("backend", PROCESS_BACKENDS)
def test_many_processes_race_one_claim_exactly_one_wins(backend, tmp_path):
    store = make_store(backend, tmp_path, "claim")
    asyncio.run(store.write(WriteRequest(key="task:build-cube", kind=ArtifactKind.TASK, role=AgentRole.COORDINATOR,
                                         agent_id="coord", content={"status": "pending"}, rationale="seed task")))
    with _pool() as pool:
        wins = pool.starmap(_mp_worker.try_claim, [(backend, str(tmp_path), "claim", w, "task:build-cube", 1) for w in range(PROCS)])
    assert sum(wins) == 1
    head = asyncio.run(store.read("task:build-cube"))
    assert head.version == 2 and head.content["status"] == "claimed"
    conflicts = asyncio.run(store.conflicts())
    assert len(conflicts) == PROCS - 1
    assert {c.actual_version for c in conflicts} == {2}
    assert head.content["claimed_by"] not in {c.attempted_by for c in conflicts}


@pytest.mark.stress
@pytest.mark.parametrize("backend", PROCESS_BACKENDS)
def test_conflict_resolution_retry_loop_converges_across_processes(backend, tmp_path):
    """Read-modify-write under contention: losers re-read, reapply and retry
    (write_with_retry). Final counter must equal total increments -- no lost
    updates, which last-write-wins would produce."""
    make_store(backend, tmp_path, "counter")
    n = 10
    with _pool() as pool:
        landed = pool.starmap(_mp_worker.retry_increment, [(backend, str(tmp_path), "counter", w, n) for w in range(PROCS)])
    assert sum(landed) == PROCS * n
    store = make_store(backend, tmp_path, "counter")
    head = asyncio.run(store.read("counter"))
    assert head.content["count"] == PROCS * n and head.version == PROCS * n


@pytest.mark.parametrize("backend", ["memory", "file", "sqlite", pytest.param("postgres", marks=pytest.mark.postgres)])
def test_conflict_resolution_append_only_proposals_then_merge(backend, tmp_path):
    """The other half of the strategy: competing proposals are appended (no
    expected_version), a reconciler reads full history and writes a merged
    head that cites every proposal it merged. Nothing is lost or overwritten."""
    store = make_store(backend, tmp_path, "merge")

    async def go():
        await asyncio.gather(*(store.write(WriteRequest(
            key="outline:cube", kind=ArtifactKind.OUTLINE, role=AgentRole.SYNTHESIZER, agent_id=f"s{i}",
            content={"headings": [f"room-{i}"]}, rationale="proposal")) for i in range(4)))
        hist = await store.read_all_versions("outline:cube")
        merged = sorted({h for r in hist for h in r.content["headings"]})
        head = hist[-1]
        r = await store.write(WriteRequest(
            key="outline:cube", kind=ArtifactKind.OUTLINE, role=AgentRole.SYNTHESIZER, agent_id="merger",
            content={"headings": merged, "merged": True}, rationale="merge of all proposals",
            parent_versions=tuple(h.versioned_key for h in hist), expected_version=head.version))
        return r, await store.read_all_versions("outline:cube")
    r, hist = asyncio.run(go())
    assert r.outcome == WriteOutcome.OK and r.record.version == 5
    assert r.record.content["headings"] == ["room-0", "room-1", "room-2", "room-3"]
    assert len(r.record.parent_versions) == 4 and len(hist) == 5


def test_file_store_without_cross_process_lock_is_opt_in(tmp_path):
    from orchestrators.stigmergy.store import FileArtifactStore
    s = FileArtifactStore("x", directory=tmp_path)
    assert s.status()["cross_process"] is True
    assert FileArtifactStore("y", directory=tmp_path, cross_process=False).status()["cross_process"] is False
