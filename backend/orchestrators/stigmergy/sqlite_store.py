"""
SQLiteArtifactStore — the cross-PROCESS-safe ArtifactStore backend.

WHY THIS EXISTS
    The shipped FileArtifactStore guards load -> modify -> atomic-replace with a
    threading.Lock, which is process-local; two OS processes can both read
    version N and both write N+1 (lost update).  The docs listed Redis/Postgres
    as the swap-in.  On a single machine shared by many agents (the Ardan "shared
    computer"), SQLite gives the same guarantee with zero services to run.

HOW THE GUARANTEES ARE ENFORCED (all in the database, none in Python locks)
    * journal_mode=WAL, synchronous=FULL: concurrent readers never block the
      writer; a committed version survives a crash.
    * write() runs inside BEGIN IMMEDIATE: the reserved write lock is taken
      BEFORE reading the key's head, so read-head -> check expected_version ->
      insert is one atomic step across processes.  busy_timeout makes
      contending processes queue instead of failing.
    * UNIQUE(key, version) is a second, independent line of defence: even if
      the transaction logic were wrong, a duplicate version cannot be inserted.
    * Append-only: there is no UPDATE/DELETE on `artifacts`; triggers abort any.
    * Contract identical to the other backends: expected_version mismatch ->
      WriteOutcome.CONFLICT carrying the winner's current version; on_conflict=
      "deposit" persists a ConflictRecord in the same transaction; blank
      rationale is rejected by ArtifactRecord validation (before any DB work).

DEGRADATION
    Unlike FileArtifactStore this backend never silently falls back to memory.
    If the database cannot be written, the call raises sqlite3.Error — a loud
    failure is the only honest signal for a shared coordination surface.

NETWORK FILESYSTEMS
    WAL needs shared memory; keep the .db on a LOCAL disk (the box's /home/box).
"""
from __future__ import annotations

import asyncio
import json
import logging
import pathlib
import sqlite3
from contextlib import contextmanager
from typing import Iterator, Optional

from contracts.stigmergy_contracts import (
    ArtifactRecord,
    ConflictRecord,
    StoreQuery,
    WriteOutcome,
    WriteRequest,
    WriteResult,
)
from orchestrators.stigmergy.store import ArtifactStore, OnConflict, _matches

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 1

_SCHEMA = """
CREATE TABLE IF NOT EXISTS artifacts (
    seq        INTEGER PRIMARY KEY AUTOINCREMENT,   -- global write order
    key        TEXT    NOT NULL,
    version    INTEGER NOT NULL CHECK (version >= 1),
    kind       TEXT    NOT NULL,
    role       TEXT    NOT NULL,
    round      INTEGER NOT NULL,
    agent_id   TEXT    NOT NULL,
    written_at TEXT    NOT NULL,
    record     TEXT    NOT NULL,                    -- full ArtifactRecord JSON
    UNIQUE (key, version)
);
CREATE INDEX IF NOT EXISTS idx_artifacts_kind_round ON artifacts (kind, round);
CREATE INDEX IF NOT EXISTS idx_artifacts_key_prefix ON artifacts (key);
CREATE TRIGGER IF NOT EXISTS artifacts_no_update BEFORE UPDATE ON artifacts
BEGIN SELECT RAISE(ABORT, 'artifacts are append-only'); END;
CREATE TRIGGER IF NOT EXISTS artifacts_no_delete BEFORE DELETE ON artifacts
BEGIN SELECT RAISE(ABORT, 'artifacts are append-only'); END;
CREATE TABLE IF NOT EXISTS conflicts (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    key         TEXT    NOT NULL,
    resolved    INTEGER NOT NULL DEFAULT 0,
    record      TEXT    NOT NULL
);
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT NOT NULL);
"""


class SQLiteArtifactStore(ArtifactStore):
    def __init__(self, path: "str | pathlib.Path", *, busy_timeout_s: float = 60.0) -> None:
        self._path = pathlib.Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._timeout = busy_timeout_s
        with self._conn() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(_SCHEMA)
            conn.execute("INSERT OR IGNORE INTO meta (k, v) VALUES ('schema_version', ?)", (str(SCHEMA_VERSION),))

    # ---- connection handling: one short-lived connection per operation ------
    # (sqlite3 connections are not thread-safe; per-call connections make every
    #  method safe from asyncio.to_thread workers AND from separate processes.)

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self._path, timeout=self._timeout, isolation_level=None)  # autocommit; we BEGIN explicitly
        try:
            conn.execute(f"PRAGMA busy_timeout={int(self._timeout * 1000)}")
            conn.execute("PRAGMA synchronous=FULL")
            conn.execute("PRAGMA foreign_keys=ON")
            yield conn
        finally:
            conn.close()

    # ---- sync core (public *_sync methods are what the CLI uses) -------------

    def write_sync(self, request: WriteRequest, on_conflict: OnConflict = "reject") -> WriteResult:
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")  # take the write lock BEFORE reading the head
            try:
                row = conn.execute("SELECT MAX(version) FROM artifacts WHERE key = ?", (request.key,)).fetchone()
                current_version = row[0] or 0

                if request.expected_version is not None and request.expected_version != current_version:
                    conflict = ConflictRecord(
                        key=request.key,
                        attempted_by=request.agent_id,
                        attempted_role=request.role,
                        expected_version=request.expected_version,
                        actual_version=current_version,
                        attempted_content=request.content,
                    )
                    if on_conflict == "deposit":
                        conn.execute(
                            "INSERT INTO conflicts (key, resolved, record) VALUES (?, 0, ?)",
                            (conflict.key, conflict.model_dump_json()),
                        )
                    conn.execute("COMMIT")
                    return WriteResult(
                        outcome=WriteOutcome.CONFLICT,
                        conflict=conflict,
                        note=f"expected version {request.expected_version}, actual is {current_version}",
                    )

                record = ArtifactRecord(
                    key=request.key,
                    kind=request.kind,
                    version=current_version + 1,
                    round=request.round,
                    role=request.role,
                    agent_id=request.agent_id,
                    content=request.content,
                    confidence=request.confidence,
                    rationale=request.rationale,
                    parent_versions=request.parent_versions,
                )
                conn.execute(
                    "INSERT INTO artifacts (key, version, kind, role, round, agent_id, written_at, record) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        record.key, record.version, record.kind.value, record.role.value, record.round,
                        record.agent_id, record.written_at.isoformat(), record.model_dump_json(),
                    ),
                )
                conn.execute("COMMIT")
                return WriteResult(outcome=WriteOutcome.OK, record=record)
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

    @staticmethod
    def _rec(raw: str) -> ArtifactRecord:
        return ArtifactRecord.model_validate(json.loads(raw), strict=False)

    def read_all_sync(self, key: str) -> list[ArtifactRecord]:
        with self._conn() as conn:
            rows = conn.execute("SELECT record FROM artifacts WHERE key = ? ORDER BY version", (key,)).fetchall()
        return [self._rec(r[0]) for r in rows]

    def read_sync(self, key: str) -> Optional[ArtifactRecord]:
        with self._conn() as conn:
            row = conn.execute("SELECT record FROM artifacts WHERE key = ? ORDER BY version DESC LIMIT 1", (key,)).fetchone()
        return self._rec(row[0]) if row else None

    def query_sync(self, q: StoreQuery) -> list[ArtifactRecord]:
        where, params = [], []
        if q.kinds is not None:
            where.append("a.kind IN (%s)" % ",".join("?" * len(q.kinds)))
            params.extend(k.value for k in q.kinds)
        if q.roles is not None:
            where.append("a.role IN (%s)" % ",".join("?" * len(q.roles)))
            params.extend(r.value for r in q.roles)
        if q.round_eq is not None:
            where.append("a.round = ?")
            params.append(q.round_eq)
        if q.round_lte is not None:
            where.append("a.round <= ?")
            params.append(q.round_lte)
        if q.key_prefix is not None:
            where.append("substr(a.key, 1, ?) = ?")
            params.extend([len(q.key_prefix), q.key_prefix])
        # Semantics match the other backends: "latest" is the head of each key
        # FIRST, and the filters apply to that head record.
        latest = "AND a.version = (SELECT MAX(version) FROM artifacts WHERE key = a.key)" if q.only_latest else ""
        sql = "SELECT a.record FROM artifacts a WHERE 1=1 " + latest
        if where:
            sql += " AND " + " AND ".join(where)
        sql += " ORDER BY a.seq"
        with self._conn() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [r for r in (self._rec(x[0]) for x in rows) if _matches(r, q)]

    def audit_log_sync(self) -> list[ArtifactRecord]:
        with self._conn() as conn:
            rows = conn.execute("SELECT record FROM artifacts ORDER BY seq").fetchall()
        return [self._rec(r[0]) for r in rows]

    def conflicts_sync(self, unresolved_only: bool = True) -> list[ConflictRecord]:
        sql = "SELECT record FROM conflicts" + (" WHERE resolved = 0" if unresolved_only else "") + " ORDER BY id"
        with self._conn() as conn:
            rows = conn.execute(sql).fetchall()
        return [ConflictRecord.model_validate(json.loads(r[0]), strict=False) for r in rows]

    def status_sync(self) -> dict:
        try:
            with self._conn() as conn:
                keys = conn.execute("SELECT COUNT(DISTINCT key) FROM artifacts").fetchone()[0]
                versions = conn.execute("SELECT COUNT(*) FROM artifacts").fetchone()[0]
                conflicts = conn.execute("SELECT COUNT(*) FROM conflicts").fetchone()[0]
                mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
            return {
                "backend": "sqlite", "durable": True, "path": str(self._path), "journal_mode": mode,
                "keys": keys, "total_versions": versions, "conflicts": conflicts,
                "note": "cross-process safe (WAL + BEGIN IMMEDIATE + UNIQUE(key,version))",
            }
        except sqlite3.Error as exc:  # status() must never raise
            return {"backend": "sqlite", "durable": False, "path": str(self._path), "note": f"unavailable: {exc}"}

    # ---- async facade (ArtifactStore interface) -----------------------------

    async def write(self, request: WriteRequest, *, on_conflict: OnConflict = "reject") -> WriteResult:
        return await asyncio.to_thread(self.write_sync, request, on_conflict)

    async def read(self, key: str) -> Optional[ArtifactRecord]:
        return await asyncio.to_thread(self.read_sync, key)

    async def read_all_versions(self, key: str) -> list[ArtifactRecord]:
        return await asyncio.to_thread(self.read_all_sync, key)

    async def query(self, q: StoreQuery) -> list[ArtifactRecord]:
        return await asyncio.to_thread(self.query_sync, q)

    async def audit_log(self) -> list[ArtifactRecord]:
        return await asyncio.to_thread(self.audit_log_sync)

    async def conflicts(self, *, unresolved_only: bool = True) -> list[ConflictRecord]:
        return await asyncio.to_thread(self.conflicts_sync, unresolved_only)

    def status(self) -> dict:
        return self.status_sync()
