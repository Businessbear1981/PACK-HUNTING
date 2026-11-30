"""Child-process entry points for the multi-process stress tests (spawned, so
each child is a genuinely separate OS process with its own interpreter)."""
from __future__ import annotations

import asyncio
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from contracts.stigmergy_contracts import AgentRole, ArtifactKind, WriteOutcome, WriteRequest  # noqa: E402


def _store(backend: str, tmp: str, name: str):
    from tests.store_backends import make_store
    return make_store(backend, pathlib.Path(tmp), name)


def append_many(backend: str, tmp: str, name: str, worker: int, n: int) -> int:
    store = _store(backend, tmp, name)

    async def go():
        for i in range(n):
            r = await store.write(WriteRequest(
                key="hot", kind=ArtifactKind.FINDING, role=AgentRole.SCOUT, agent_id=f"p{worker}",
                content={"worker": worker, "i": i}, rationale="stress append"))
            assert r.outcome == WriteOutcome.OK
            await store.write(WriteRequest(
                key=f"own:{worker}", kind=ArtifactKind.FINDING, role=AgentRole.SCOUT, agent_id=f"p{worker}",
                content={"i": i}, rationale="stress own key"))
        return n
    return asyncio.run(go())


def try_claim(backend: str, tmp: str, name: str, worker: int, task_key: str, seen_version: int) -> bool:
    """Every worker listed the task when it was at `seen_version` (as `pack
    tasks` then `pack claim` does), so they all race on the same version."""
    store = _store(backend, tmp, name)

    async def go():
        head = (await store.read_all_versions(task_key))[seen_version - 1]
        r = await store.write(WriteRequest(
            key=task_key, kind=ArtifactKind.TASK, role=AgentRole.BUILDER, agent_id=f"p{worker}",
            content={**head.content, "status": "claimed", "claimed_by": f"p{worker}"},
            rationale=f"claim by p{worker}", parent_versions=(head.versioned_key,),
            expected_version=head.version), on_conflict="deposit")
        return r.outcome == WriteOutcome.OK
    return asyncio.run(go())


def retry_increment(backend: str, tmp: str, name: str, worker: int, n: int) -> int:
    """Read-modify-write counter via write_with_retry: the canonical
    conflict-resolution loop. Returns number of increments that landed."""
    store = _store(backend, tmp, name)

    async def go():
        landed = 0
        for _ in range(n):
            def build(cur):
                value = (cur.content["count"] if cur else 0) + 1
                return WriteRequest(key="counter", kind=ArtifactKind.FINDING, role=AgentRole.SCOUT,
                                    agent_id=f"p{worker}", content={"count": value}, rationale="increment",
                                    expected_version=cur.version if cur else 0)
            r = await store.write_with_retry("counter", build, max_attempts=500)
            landed += r.outcome == WriteOutcome.OK
        return landed
    return asyncio.run(go())
