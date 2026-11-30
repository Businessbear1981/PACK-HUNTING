"""
NEST State Store — durable JSON for the relationship layer.

The Field, Q:E6 and ORCA all held their state in memory and said so in their
own status output: "NOT BUILT -- in-memory only, lost on restart". That was
honest and it was survivable while nothing ran unattended. It stops being
survivable the moment ORCA works a desk overnight: a scheduled 2am run would
work a list that a deploy had already erased, and write the results somewhere
that would not survive until morning.

WHAT THIS IS
    A file-backed key/value store. One JSON document per namespace, written
    atomically, loaded once at construction.

WHAT THIS IS NOT
    A database. There is no query layer, no migration path, and no
    concurrency story beyond a process-local lock and an atomic replace. It
    is the smallest thing that makes overnight work real, and it is the wrong
    answer the moment two processes write the same namespace or the data
    outgrows memory. Both of those are Postgres, not a bigger version of this.

WHERE IT WRITES
    $NEST_STATE_DIR, or <repo>/.state if unset. The directory is gitignored:
    it holds real counterparty names and interaction history, which is
    exactly the class of thing that must not enter a git history.

DURABILITY
    Writes go to a temp file in the same directory, are flushed and fsync'd,
    then os.replace'd over the target -- atomic on POSIX and on Windows for
    same-volume replace. A crash mid-write leaves the previous good file, not
    a truncated one.

FAILURE POSTURE
    A store that cannot read its own file does NOT start empty and carry on.
    Silently continuing would present a wiped desk as an empty one, and the
    partner would never know the difference. It raises. A store that cannot
    WRITE degrades to memory-only and says so in status(), because refusing
    to serve a read because a write failed would be worse than the write
    having failed.
"""
from __future__ import annotations

import json
import os
import pathlib
import tempfile
import threading
from datetime import datetime, timezone

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]


class StateStoreError(Exception):
    pass


def state_dir() -> pathlib.Path:
    return pathlib.Path(os.getenv("NEST_STATE_DIR") or (REPO_ROOT / ".state"))


class StateStore:
    """One JSON document, loaded at construction, written atomically."""

    def __init__(self, namespace: str, *, directory: pathlib.Path | None = None):
        self.namespace = namespace
        self._lock = threading.RLock()
        self._dir = pathlib.Path(directory) if directory else state_dir()
        self._path = self._dir / f"{namespace}.json"
        self._data: dict = {}
        self._writable = True
        self._write_error: str | None = None
        self._loaded_from_disk = False
        self._load()

    # ------------------------------------------------------------- loading

    def _load(self) -> None:
        if not self._path.exists():
            self._probe_writable()
            return
        try:
            raw = self._path.read_text(encoding="utf-8")
        except OSError as e:
            raise StateStoreError(
                f"cannot read state for {self.namespace!r} at {self._path}: {e}. "
                "Refusing to start empty -- a wiped desk and an empty desk look "
                "identical to the person reading it."
            ) from e
        if not raw.strip():
            self._probe_writable()
            return
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as e:
            raise StateStoreError(
                f"state file for {self.namespace!r} is corrupt at {self._path}: {e}. "
                f"It has not been touched. Move it aside deliberately to start "
                f"fresh."
            ) from e
        if not isinstance(parsed, dict):
            raise StateStoreError(
                f"state file for {self.namespace!r} is not a JSON object")
        self._data = parsed
        self._loaded_from_disk = True
        self._probe_writable()

    def _probe_writable(self) -> None:
        """Find out now whether writes will work, not at 2am."""
        try:
            self._dir.mkdir(parents=True, exist_ok=True)
            # pid+thread in the name: concurrent processes probing the same
            # directory must not unlink each other's probe (pack-hunting fix;
            # a collision there wrongly flipped a healthy store to degraded).
            probe = self._dir / f".{self.namespace}.{os.getpid()}.{threading.get_ident()}.probe"
            probe.write_text("", encoding="utf-8")
            probe.unlink()
        except OSError as e:
            self._writable = False
            self._write_error = str(e)

    # ------------------------------------------------------------- writing

    def _flush(self) -> None:
        """Atomic replace. Caller holds the lock."""
        if not self._writable:
            return
        payload = json.dumps(
            {"namespace": self.namespace,
             "written_at": datetime.now(timezone.utc).isoformat(
                 timespec="seconds"),
             **self._data},
            indent=2, default=str)
        try:
            self._dir.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=str(self._dir),
                                       prefix=f".{self.namespace}.",
                                       suffix=".tmp")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(payload)
                    fh.flush()
                    os.fsync(fh.fileno())
                os.replace(tmp, self._path)
            except BaseException:
                # Never leave a temp file behind on a failed write.
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
        except OSError as e:
            self._writable = False
            self._write_error = str(e)

    # ---------------------------------------------------------------- api

    def get(self, key: str, default=None):
        with self._lock:
            return self._data.get(key, default)

    def put(self, key: str, value) -> None:
        with self._lock:
            self._data[key] = value
            self._flush()

    def put_many(self, items: dict) -> None:
        """One flush for many keys — the overnight run writes once, not
        once per task."""
        with self._lock:
            self._data.update(items)
            self._flush()

    def clear(self) -> None:
        with self._lock:
            self._data = {}
            self._flush()

    def reload(self) -> None:
        """Re-read the file from disk (pack-hunting addition). Used by
        FileArtifactStore while it holds a cross-process fcntl lock, so the
        load -> modify -> replace cycle sees every other process's writes.
        Same fail-loud posture as construction: a corrupt file raises."""
        with self._lock:
            if not self._path.exists():
                self._data = {}
                return
            try:
                raw = self._path.read_text(encoding="utf-8")
            except OSError as e:
                raise StateStoreError(f"cannot re-read state for {self.namespace!r} at {self._path}: {e}") from e
            if not raw.strip():
                self._data = {}
                return
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError as e:
                raise StateStoreError(
                    f"state file for {self.namespace!r} is corrupt at {self._path}: {e}. It has not been touched.") from e
            if not isinstance(parsed, dict):
                raise StateStoreError(f"state file for {self.namespace!r} is not a JSON object")
            # _flush() adds these two envelope fields; they are not data keys.
            parsed.pop("namespace", None)
            parsed.pop("written_at", None)
            self._data = parsed
            self._loaded_from_disk = True

    def status(self) -> dict:
        with self._lock:
            return {
                "namespace": self.namespace,
                "path": str(self._path),
                "durable": self._writable,
                "loaded_from_disk": self._loaded_from_disk,
                "keys": sorted(self._data),
                "write_error": self._write_error,
                "note": (
                    "Durable — survives restart."
                    if self._writable else
                    f"IN-MEMORY ONLY. Writes are failing ({self._write_error}); "
                    "anything recorded now is lost on restart."
                ),
            }
