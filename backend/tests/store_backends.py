"""Backend factories shared by the contract, stress and conflict suites.

Every ArtifactStore backend must pass the same tests. Postgres runs only when
PACK_PG_DSN names a DISPOSABLE database (each test uses a fresh namespace, so
it never touches other data, but don't point it at production anyway).
"""
from __future__ import annotations

import os
import pathlib
import uuid

import pytest

from orchestrators.stigmergy.store import FileArtifactStore, InMemoryArtifactStore
from orchestrators.stigmergy.sqlite_store import SQLiteArtifactStore

PG_DSN = os.environ.get("PACK_PG_DSN")


def make_store(backend: str, tmp: pathlib.Path, name: str = "contract"):
    if backend == "memory":
        return InMemoryArtifactStore()
    if backend == "file":
        return FileArtifactStore(name, directory=tmp)
    if backend == "sqlite":
        return SQLiteArtifactStore(tmp / f"{name}.db")
    if backend == "postgres":
        if not PG_DSN:
            pytest.skip("PACK_PG_DSN not set")
        from orchestrators.stigmergy.postgres_store import PostgresArtifactStore
        # Namespace must be unique per test run (pytest reuses tmp dir names
        # across sessions) but stable within one test, so child processes of
        # the same test share it: keep a marker file in the tmp dir.
        marker = tmp / f".pg-namespace-{name}"
        if not marker.exists():
            marker.write_text(f"test-{name}-{uuid.uuid4().hex}")
        return PostgresArtifactStore(PG_DSN, namespace=marker.read_text())
    raise ValueError(backend)


ALL_BACKENDS = ["memory", "file", "sqlite", pytest.param("postgres", marks=pytest.mark.postgres)]
# Backends whose state survives across OS processes (memory cannot).
PROCESS_BACKENDS = ["file", "sqlite", pytest.param("postgres", marks=pytest.mark.postgres)]


def unique_tmp(tmp_path: pathlib.Path) -> pathlib.Path:
    d = tmp_path / uuid.uuid4().hex[:8]
    d.mkdir()
    return d
