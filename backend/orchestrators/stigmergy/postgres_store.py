"""
PostgresArtifactStore — the multi-MACHINE ArtifactStore backend ADR-0005 asked
for. Works against any Postgres 13+ including Supabase (plain tables + jsonb,
no extensions). Driver: asyncpg (optional dependency; imported lazily so the
rest of the package never needs it).

CONCURRENCY (enforced by the database, not by Python)
    * Every write runs in one transaction that first takes
      pg_advisory_xact_lock(hash(namespace, key)): writers to the SAME key queue,
      writers to different keys never block each other.
    * Inside the lock: read head version -> compare expected_version -> insert
      version+1. That is row-version optimistic concurrency with the check and
      the insert atomic.
    * UNIQUE (namespace, key, version) is an independent backstop: if the lock
      logic were ever bypassed, the losing insert raises unique_violation and is
      reported as WriteOutcome.CONFLICT -- never a silent duplicate.
    * Append-only: BEFORE UPDATE/DELETE triggers on pack_artifacts abort.

NAMESPACES
    One database can host many stores (one per company spoke plus the
    mothership): every row carries `namespace`. Supabase: enable RLS and give
    each bot's service role a policy on its own namespaces; this class does not
    manage roles or policies, and never reads credentials from anywhere except
    the DSN its caller passes in (an env var NAME such as PACK_PG_DSN).

CONNECTIONS
    One short-lived connection per call. Slower than a pool, but correct under
    asyncio.run()-per-call CLIs and pytest's per-test event loops, where a pool
    bound to a dead loop is a classic failure. Swap in a pool for a long-lived
    server process.
"""
from __future__ import annotations

import json
from typing import Any, Optional

from contracts.stigmergy_contracts import (
    ArtifactRecord,
    ConflictRecord,
    StoreQuery,
    WriteOutcome,
    WriteRequest,
    WriteResult,
)
from orchestrators.stigmergy.store import ArtifactStore, OnConflict, _matches

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS pack_artifacts (
    seq        BIGSERIAL PRIMARY KEY,
    namespace  TEXT        NOT NULL,
    key        TEXT        NOT NULL,
    version    INTEGER     NOT NULL CHECK (version >= 1),
    kind       TEXT        NOT NULL,
    role       TEXT        NOT NULL,
    round      INTEGER     NOT NULL,
    agent_id   TEXT        NOT NULL,
    written_at TIMESTAMPTZ NOT NULL,
    record     JSONB       NOT NULL,
    UNIQUE (namespace, key, version)
);
CREATE INDEX IF NOT EXISTS pack_artifacts_ns_kind_round ON pack_artifacts (namespace, kind, round);
CREATE INDEX IF NOT EXISTS pack_artifacts_ns_key ON pack_artifacts (namespace, key text_pattern_ops);
CREATE TABLE IF NOT EXISTS pack_conflicts (
    id         BIGSERIAL PRIMARY KEY,
    namespace  TEXT    NOT NULL,
    key        TEXT    NOT NULL,
    resolved   BOOLEAN NOT NULL DEFAULT FALSE,
    record     JSONB   NOT NULL
);
CREATE OR REPLACE FUNCTION pack_artifacts_append_only() RETURNS trigger AS $$
BEGIN RAISE EXCEPTION 'pack_artifacts is append-only'; END; $$ LANGUAGE plpgsql;
DROP TRIGGER IF EXISTS pack_artifacts_no_update ON pack_artifacts;
CREATE TRIGGER pack_artifacts_no_update BEFORE UPDATE OR DELETE ON pack_artifacts
    FOR EACH ROW EXECUTE FUNCTION pack_artifacts_append_only();
"""


def _asyncpg():
    try:
        import asyncpg  # type: ignore
    except ImportError as exc:  # pragma: no cover - exercised only without the extra
        raise RuntimeError("PostgresArtifactStore needs `pip install asyncpg`") from exc
    return asyncpg


class PostgresArtifactStore(ArtifactStore):
    def __init__(self, dsn: str, *, namespace: str = "default", create_schema: bool = True) -> None:
        self._dsn = dsn
        self._ns = namespace
        self._create_schema = create_schema
        self._schema_ready = False
        self._last_error: Optional[str] = None

    async def _connect(self):
        asyncpg = _asyncpg()
        conn = await asyncpg.connect(self._dsn)
        if self._create_schema and not self._schema_ready:
            # Only run DDL when the schema is missing: re-running the trigger
            # DDL takes ACCESS EXCLUSIVE and deadlocks against live writers.
            if await conn.fetchval("SELECT to_regclass('pack_conflicts') IS NOT NULL AND EXISTS "
                                   "(SELECT 1 FROM pg_trigger WHERE tgname = 'pack_artifacts_no_update')"):
                self._schema_ready = True
                return conn
            # Serialise DDL across processes: CREATE ... IF NOT EXISTS still races.
            async with conn.transaction():
                await conn.execute("SELECT pg_advisory_xact_lock(7314001)")
                await conn.execute(SCHEMA_SQL)
            self._schema_ready = True
        return conn

    @staticmethod
    def _rec(raw: Any) -> ArtifactRecord:
        data = json.loads(raw) if isinstance(raw, str) else raw
        return ArtifactRecord.model_validate(data, strict=False)

    def _conflict(self, request: WriteRequest, current: int) -> ConflictRecord:
        return ConflictRecord(
            key=request.key,
            attempted_by=request.agent_id,
            attempted_role=request.role,
            expected_version=request.expected_version if request.expected_version is not None else current,
            actual_version=current,
            attempted_content=request.content,
        )

    async def write(self, request: WriteRequest, *, on_conflict: OnConflict = "reject") -> WriteResult:
        asyncpg = _asyncpg()
        conn = await self._connect()
        try:
            try:
                async with conn.transaction():
                    await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", f"{self._ns}\x1f{request.key}")
                    current = await conn.fetchval(
                        "SELECT COALESCE(MAX(version), 0) FROM pack_artifacts WHERE namespace = $1 AND key = $2",
                        self._ns, request.key,
                    )
                    if request.expected_version is not None and request.expected_version != current:
                        conflict = self._conflict(request, current)
                        if on_conflict == "deposit":
                            await conn.execute(
                                "INSERT INTO pack_conflicts (namespace, key, record) VALUES ($1, $2, $3::jsonb)",
                                self._ns, request.key, conflict.model_dump_json(),
                            )
                        return WriteResult(
                            outcome=WriteOutcome.CONFLICT, conflict=conflict,
                            note=f"expected version {request.expected_version}, actual is {current}",
                        )
                    record = ArtifactRecord(
                        key=request.key, kind=request.kind, version=current + 1, round=request.round,
                        role=request.role, agent_id=request.agent_id, content=request.content,
                        confidence=request.confidence, rationale=request.rationale,
                        parent_versions=request.parent_versions,
                    )
                    await conn.execute(
                        "INSERT INTO pack_artifacts (namespace, key, version, kind, role, round, agent_id, written_at, record) "
                        "VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9::jsonb)",
                        self._ns, record.key, record.version, record.kind.value, record.role.value, record.round,
                        record.agent_id, record.written_at, record.model_dump_json(),
                    )
                    return WriteResult(outcome=WriteOutcome.OK, record=record)
            except asyncpg.UniqueViolationError:
                current = await conn.fetchval(
                    "SELECT COALESCE(MAX(version), 0) FROM pack_artifacts WHERE namespace = $1 AND key = $2",
                    self._ns, request.key,
                )
                return WriteResult(outcome=WriteOutcome.CONFLICT, conflict=self._conflict(request, current),
                                   note="unique (key, version) backstop fired")
        finally:
            await conn.close()

    async def _fetch(self, sql: str, *args) -> list:
        conn = await self._connect()
        try:
            return await conn.fetch(sql, *args)
        finally:
            await conn.close()

    async def read(self, key: str) -> Optional[ArtifactRecord]:
        rows = await self._fetch(
            "SELECT record FROM pack_artifacts WHERE namespace = $1 AND key = $2 ORDER BY version DESC LIMIT 1", self._ns, key)
        return self._rec(rows[0]["record"]) if rows else None

    async def read_all_versions(self, key: str) -> list[ArtifactRecord]:
        rows = await self._fetch(
            "SELECT record FROM pack_artifacts WHERE namespace = $1 AND key = $2 ORDER BY version", self._ns, key)
        return [self._rec(r["record"]) for r in rows]

    async def query(self, q: StoreQuery) -> list[ArtifactRecord]:
        where, args = ["a.namespace = $1"], [self._ns]

        def arg(v) -> str:
            args.append(v)
            return f"${len(args)}"

        if q.kinds is not None:
            where.append(f"a.kind = ANY({arg([k.value for k in q.kinds])}::text[])")
        if q.roles is not None:
            where.append(f"a.role = ANY({arg([r.value for r in q.roles])}::text[])")
        if q.round_eq is not None:
            where.append(f"a.round = {arg(q.round_eq)}")
        if q.round_lte is not None:
            where.append(f"a.round <= {arg(q.round_lte)}")
        if q.key_prefix is not None:
            where.append(f"left(a.key, length({arg(q.key_prefix)})) = ${len(args)}")
        if q.only_latest:
            where.append("a.version = (SELECT MAX(b.version) FROM pack_artifacts b WHERE b.namespace = a.namespace AND b.key = a.key)")
        rows = await self._fetch("SELECT a.record FROM pack_artifacts a WHERE " + " AND ".join(where) + " ORDER BY a.seq", *args)
        return [r for r in (self._rec(x["record"]) for x in rows) if _matches(r, q)]

    async def audit_log(self) -> list[ArtifactRecord]:
        rows = await self._fetch("SELECT record FROM pack_artifacts WHERE namespace = $1 ORDER BY seq", self._ns)
        return [self._rec(r["record"]) for r in rows]

    async def conflicts(self, *, unresolved_only: bool = True) -> list[ConflictRecord]:
        sql = "SELECT record FROM pack_conflicts WHERE namespace = $1" + (" AND NOT resolved" if unresolved_only else "") + " ORDER BY id"
        rows = await self._fetch(sql, self._ns)
        return [ConflictRecord.model_validate(json.loads(r["record"]) if isinstance(r["record"], str) else r["record"], strict=False) for r in rows]

    def status(self) -> dict:
        # Sync + must never raise: report config, not a live probe (a probe
        # would need an event loop the caller may already be running).
        return {
            "backend": "postgres",
            "durable": True,
            "namespace": self._ns,
            "dsn": "(set; value never reported)",
            "note": "multi-machine safe (advisory xact lock per key + UNIQUE(namespace,key,version))",
        }
