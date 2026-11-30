"""
Second brain: an Obsidian-style markdown vault that the ArtifactStore
promotes into and that new runs recall from (ADR-0006).

The store stays the source of truth and the coordination mechanism
(ADR-0005). The vault is a *projection* of the artifacts that cleared
promotion -- one note per finding / insight / decision, YAML frontmatter
carrying the audit fields (agent_id, round, confidence, parent_versions,
rationale) and [[wikilinks]] that follow parent_versions, so Obsidian's graph
view IS the provenance graph.

Recall closes the loop: VaultSearchProvider plugs into the Scout role as an
ordinary SearchProvider, so a new run's Scout tasks pull prior notes in as
findings ("vault:<path>" sources). No agent talks to another agent and no
agent reads the vault directly except through a provider -- the same
myopic-roles rule as everything else.
"""
from __future__ import annotations

import json
import pathlib
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable, Optional

from contracts.stigmergy_contracts import ArtifactKind, ArtifactRecord
from orchestrators.stigmergy.providers import SearchHit, SearchProvider, _tokenize

NOTE_FOLDERS: dict[ArtifactKind, str] = {
    ArtifactKind.FINDING: "findings",
    ArtifactKind.INSIGHT: "insights",
    ArtifactKind.DECISION: "decisions",
}
_SLUG_RE = re.compile(r"[^A-Za-z0-9._-]+")


def slugify(key: str) -> str:
    """Artifact key -> note basename. Obsidian resolves [[name]] by basename,
    so this must be deterministic and unique per key within one vault."""
    s = _SLUG_RE.sub("-", key).strip("-.")
    return s[:150] or "note"


def parent_key(versioned: str) -> str:
    """'insight:abc@3' -> 'insight:abc'. Keys never contain '@' by contract."""
    return versioned.rsplit("@", 1)[0]


def _yaml_value(v: Any) -> str:
    # JSON scalars/arrays are valid YAML flow syntax and need no escaping rules.
    return json.dumps(v, ensure_ascii=False, default=str)


def render_frontmatter(meta: dict[str, Any]) -> str:
    return "---\n" + "".join(f"{k}: {_yaml_value(v)}\n" for k, v in meta.items()) + "---\n"


def parse_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    """Tolerant reader: our own notes are JSON-valued; hand-written notes
    (e.g. the 2026-11-28 Ardan vault) use plain YAML scalars/flow lists --
    anything not JSON-parseable is kept as the raw string."""
    if not text.startswith("---\n"):
        return {}, text
    end = text.find("\n---", 4)
    if end == -1:
        return {}, text
    meta: dict[str, Any] = {}
    for line in text[4:end].splitlines():
        if ":" not in line or line.startswith((" ", "\t", "-")):
            continue
        k, _, raw = line.partition(":")
        raw = raw.strip()
        try:
            meta[k.strip()] = json.loads(raw)
        except ValueError:
            meta[k.strip()] = raw
    body = text[end + 4:].lstrip("\n")
    return meta, body


def content_to_markdown(content: dict[str, Any]) -> str:
    """Kind-agnostic rendering of an artifact payload: prose fields first,
    claims as bullets, everything else as a small fenced JSON block."""
    parts: list[str] = []
    for f in ("text", "summary", "snippet", "statement", "decision"):
        if isinstance(content.get(f), str) and content[f].strip():
            parts.append(content[f].strip())
    claims = content.get("claims")
    if isinstance(claims, list) and claims:
        parts.append("\n".join(f"- {c}" for c in claims))
    sources = content.get("sources") or ([content["source"]] if content.get("source") else [])
    if sources:
        parts.append("**Sources**\n" + "\n".join(f"- {s}" for s in sources))
    shown = {"text", "summary", "snippet", "statement", "decision", "claims", "sources", "source", "title"}
    rest = {k: v for k, v in content.items() if k not in shown}
    if rest:
        parts.append("```json\n" + json.dumps(rest, indent=2, ensure_ascii=False, default=str) + "\n```")
    return "\n\n".join(parts)


@dataclass(frozen=True)
class RecalledNote:
    path: str          # relative to the vault root
    title: str
    score: float       # query-term coverage in [0, 1]; a ranking heuristic, not a probability
    meta: dict
    snippet: str


@dataclass
class Vault:
    """One Obsidian vault on disk. Notes for promoted artifacts live under
    `<root>/<prefix>/<findings|insights|decisions>/<slug>.md`."""

    root: pathlib.Path
    link_prefix: str = ""   # basename prefix, e.g. "ardan-edge-capital--" in the mothership
    _cache: Optional[list[tuple[str, str, dict, str, set[str]]]] = field(default=None, repr=False)

    def __post_init__(self) -> None:
        self.root = pathlib.Path(self.root)

    def note_name(self, key: str) -> str:
        return f"{self.link_prefix}{slugify(key)}"

    def note_path(self, kind: ArtifactKind, key: str, folder: str = "") -> pathlib.Path:
        sub = NOTE_FOLDERS.get(kind, kind.value + "s")
        base = self.root / folder if folder else self.root
        return base / sub / f"{self.note_name(key)}.md"

    def write_note(
        self,
        record: ArtifactRecord,
        *,
        folder: str = "",
        extra_meta: Optional[dict[str, Any]] = None,
        link_parents: Iterable[str] = (),
        title: Optional[str] = None,
    ) -> pathlib.Path:
        """Write (or replace with a newer version) the note for `record`.
        Idempotent per (key, version): an older version never replaces a newer note."""
        path = self.note_path(record.kind, record.key, folder)
        if path.exists():
            old_meta, _ = parse_frontmatter(path.read_text(encoding="utf-8"))
            if isinstance(old_meta.get("version"), int) and old_meta["version"] >= record.version:
                return path
        title = title or record.content.get("title") or record.key
        meta = {
            "title": title,
            "key": record.key,
            "kind": record.kind.value,
            "version": record.version,
            "agent_id": record.agent_id,
            "role": record.role.value,
            "round": record.round,
            "confidence": record.confidence,
            "parent_versions": list(record.parent_versions),
            "rationale": record.rationale,
            "written_at": record.written_at.isoformat(),
            "promoted_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "tags": [f"kind/{record.kind.value}", "pack-hunting"],
            **(extra_meta or {}),
        }
        links = [f"- [[{self.link_prefix}{slugify(parent_key(p))}]] (`{p}`)" for p in link_parents]
        body = f"# {title}\n\n{content_to_markdown(record.content)}\n\n> **Why:** {record.rationale}\n"
        if links:
            body += "\n## Builds on\n" + "\n".join(links) + "\n"
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".md.tmp")
        tmp.write_text(render_frontmatter(meta) + "\n" + body, encoding="utf-8")
        tmp.replace(path)  # atomic: Obsidian/recall never sees a half-written note
        self._cache = None
        return path

    def _notes(self) -> list[tuple[str, str, dict, str, set[str]]]:
        if self._cache is None:
            notes = []
            if self.root.exists():
                for p in sorted(self.root.rglob("*.md")):
                    if any(part.startswith(".") for part in p.relative_to(self.root).parts):
                        continue
                    try:
                        text = p.read_text(encoding="utf-8", errors="ignore")
                    except OSError:
                        continue
                    meta, body = parse_frontmatter(text)
                    title = str(meta.get("title") or p.stem)
                    tokens = set(_tokenize(f"{title} {title} {body} {' '.join(map(str, meta.get('tags') or []))}"))
                    notes.append((str(p.relative_to(self.root)), title, meta, body, tokens))
            self._cache = notes
        return self._cache

    def recall(self, query: str, *, limit: int = 5, folders: Optional[Iterable[str]] = None,
               min_score: float = 0.15) -> list[RecalledNote]:
        """Rank notes by how much of the query they cover (title counted
        twice), tie-broken by recorded confidence. Real term overlap -- the
        same honest heuristic LocalCorpusSearchProvider uses."""
        q = set(_tokenize(query))
        if not q:
            return []
        prefixes = tuple(f.rstrip("/") + "/" for f in folders) if folders else None
        scored = []
        for rel, title, meta, body, tokens in self._notes():
            if prefixes and not rel.startswith(prefixes):
                continue
            cover = len(q & tokens) / len(q)
            if cover < min_score:
                continue
            conf = meta.get("confidence") if isinstance(meta.get("confidence"), (int, float)) else 0.5
            scored.append((cover, conf, rel, title, meta, body))
        scored.sort(key=lambda s: (s[0], s[1]), reverse=True)
        out = []
        for cover, _conf, rel, title, meta, body in scored[:limit]:
            prose = " ".join(l.strip() for l in body.splitlines() if l.strip() and not l.startswith(("#", "```", "-", ">")))
            out.append(RecalledNote(path=rel, title=title, score=round(cover, 4), meta=meta, snippet=prose[:600]))
        return out


class VaultSearchProvider(SearchProvider):
    """Recall as a Scout search provider: the colony remembers across runs
    without any role being handed the vault directly."""

    def __init__(self, *vaults: Vault, folders: Optional[Iterable[str]] = None) -> None:
        self._vaults = vaults
        self._folders = tuple(folders) if folders else None

    async def search(self, query: str, *, limit: int = 5) -> list[SearchHit]:
        hits: list[SearchHit] = []
        for v in self._vaults:
            for n in v.recall(query, limit=limit, folders=self._folders):
                if len(n.snippet) < 20:
                    continue
                hits.append(SearchHit(title=f"{n.title} (second brain)", snippet=n.snippet,
                                      source=f"vault:{v.root.name}/{n.path}", score=min(1.0, n.score)))
        hits.sort(key=lambda h: h.score, reverse=True)
        return hits[:limit]


class CombinedSearchProvider(SearchProvider):
    """Memory first, then the live corpus: merges hits from several
    providers by score, de-duplicated on source."""

    def __init__(self, *providers: SearchProvider) -> None:
        self._providers = providers

    async def search(self, query: str, *, limit: int = 5) -> list[SearchHit]:
        seen, merged = set(), []
        for p in self._providers:
            for h in await p.search(query, limit=limit):
                if h.source not in seen:
                    seen.add(h.source)
                    merged.append(h)
        merged.sort(key=lambda h: h.score, reverse=True)
        return merged[:limit]
