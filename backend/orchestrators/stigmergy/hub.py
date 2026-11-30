"""
Hub-and-spoke second brains (ADR-0006).

    companies/<slug>/          one SPOKE per company/program
        store/                 its own Pack ArtifactStore (company-scoped)
        vault/                 its own Obsidian vault (promoted notes + commons mirror)
    mothership/                the HUB: CUBE Solutions mothership
        store/                 pluggable ArtifactStore (file today; CUBE engine later)
        vault/commons/         notes promoted up from every spoke
    registry.json              bots, companies, roles, promotion rules, mothership backend

Flow rules (enforced here, not by convention):
  * UP: only `promote(..., up=True)` moves data spoke -> mothership, and only
    for artifacts that clear `clearance()`: allowed kind, confidence >= the
    threshold, an independent passing critique, and the company-scope / PII /
    secret filter. Every attempt -- cleared or refused -- is recorded as a
    PROMOTION artifact in the spoke, so refusals are auditable too.
  * DOWN: the mothership pushes TASKs (content.target_companies) and commons
    knowledge; `sync()` mirrors commons into a spoke's vault and store.
  * SIDEWAYS: never. A spoke cannot read another spoke; companies meet only
    in the commons.
  * Bots act through `view()`: a ScopedView that applies the role's
    MyopicView on read and ROLE_WRITES on write, and refuses scopes the bot
    is not a member of.

This is coordination through the environment (ADR-0005), extended across
companies: no bot messages another bot; they read and write stores.

Honest boundary: on one shared box the filesystem is readable by every bot.
Scopes are enforced by everything that goes through this module and the
`pack` CLI; they are not an OS-level security boundary. Real isolation is a
backend concern (Postgres RLS / the CUBE engine's per-tenant Durable Objects).
"""
from __future__ import annotations

import asyncio
import json
import pathlib
import re
from dataclasses import dataclass
from typing import Any, Callable, Optional

from contracts.stigmergy_contracts import (
    AgentRole,
    ArtifactKind,
    ArtifactRecord,
    StoreQuery,
    WriteOutcome,
    WriteRequest,
    WriteResult,
)
from orchestrators.stigmergy.agents import ROLE_VIEWS, ROLE_WRITES, MyopicView
from orchestrators.stigmergy.second_brain import Vault, parent_key
from orchestrators.stigmergy.store import ArtifactStore, FileArtifactStore

MOTHERSHIP = "mothership"
_SLUG_OK = re.compile(r"^[a-z0-9][a-z0-9-]{1,62}$")

# --------------------------------------------------------------- backends
# The mothership (and any spoke) store is chosen by registry config. CUBY can
# back the hub with the CUBE engine by registering a factory named e.g.
# "cube-engine" that returns an ArtifactStore over Durable Objects; it is done
# when it passes tests/test_store_contract.py unchanged.

BackendFactory = Callable[[dict, pathlib.Path], ArtifactStore]
BACKENDS: dict[str, BackendFactory] = {}


def register_backend(name: str, factory: BackendFactory) -> None:
    BACKENDS[name] = factory


def _file_backend(cfg: dict, base: pathlib.Path) -> ArtifactStore:
    return FileArtifactStore(cfg.get("namespace", "artifacts"), directory=base / "store")


def _sqlite_backend(cfg: dict, base: pathlib.Path) -> ArtifactStore:
    from orchestrators.stigmergy.sqlite_store import SQLiteArtifactStore
    return SQLiteArtifactStore(base / "store" / cfg.get("filename", "artifacts.db"))


def _postgres_backend(cfg: dict, base: pathlib.Path) -> ArtifactStore:
    import os
    from orchestrators.stigmergy.postgres_store import PostgresArtifactStore
    env = cfg.get("dsn_env", "PACK_PG_DSN")   # the registry stores an env var NAME, never a DSN
    dsn = os.environ.get(env)
    if not dsn:
        raise RuntimeError(f"postgres backend needs env var {env} (value is never stored in the registry)")
    return PostgresArtifactStore(dsn, namespace=cfg.get("namespace", base.name))


register_backend("file", _file_backend)
register_backend("sqlite", _sqlite_backend)
register_backend("postgres", _postgres_backend)


# --------------------------------------------------------------- clearance

SECRET_PATTERNS = [
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"), "private key"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "AWS access key"),
    (re.compile(r"\b(sk|rk|pk)_(live|test)_[A-Za-z0-9]{10,}"), "Stripe key"),
    (re.compile(r"\bsk-(ant-|proj-|or-)?[A-Za-z0-9_-]{20,}"), "API key (sk-...)"),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}"), "GitHub token"),
    (re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}"), "Slack token"),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{15,}\.[A-Za-z0-9_-]{15,}\.[A-Za-z0-9_-]{10,}"), "JWT"),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"), "Google API key"),
    (re.compile(r"(?i)\b(password|passwd|secret|api[_-]?key|token|dsn)\b\s*[:=]\s*['\"]?[^\s'\"]{8,}"), "credential assignment"),
    (re.compile(r"(?i)postgres(ql)?://[^\s:/]+:[^\s@]+@"), "connection string with password"),
]
HARD_PII_PATTERNS = [
    (re.compile(r"\b\d{3}-\d{2}-\d{4}\b"), "SSN-like number"),
    (re.compile(r"\b(?:\d[ -]?){15,16}\b"), "card-like number"),
]
SOFT_PII_PATTERNS = [  # allowed inside a company spoke, blocked from the commons
    (re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"), "email address"),
    (re.compile(r"(?<!\d)(?:\+?1[ .-]?)?\(?\d{3}\)?[ .-]\d{3}[ .-]\d{4}(?!\d)"), "phone number"),
    (re.compile(r"\b\d{2,6}\s+[A-Z][a-z]+(?:\s[A-Z][a-z]+)*\s(?:St|Street|Ave|Avenue|Rd|Road|Dr|Drive|Ln|Lane|Blvd|Ct|Court)\b\.?"), "street address"),
    (re.compile(r"(?i)\b(DOB|date of birth)\b"), "date of birth"),
    (re.compile(r"(?i)\b(acct|account|routing)\s*(no\.?|number|#)\s*[:#]?\s*\d{4,}"), "account number"),
]


def scan_secrets(text: str) -> list[str]:
    """Names of secret patterns found. Deposits with any hit are refused
    everywhere (spoke and hub): the shared box never holds credentials."""
    return [name for rx, name in SECRET_PATTERNS + HARD_PII_PATTERNS if rx.search(text)]


def scan_soft_pii(text: str) -> list[str]:
    return [name for rx, name in SOFT_PII_PATTERNS if rx.search(text)]


def _critique_target(c: ArtifactRecord) -> Optional[str]:
    return c.content.get("target") or c.content.get("critiqued_insight")


# --------------------------------------------------------------- registry

class RegistryError(PermissionError):
    pass


@dataclass
class Registry:
    data: dict

    @classmethod
    def load(cls, path: pathlib.Path) -> "Registry":
        return cls(json.loads(pathlib.Path(path).read_text(encoding="utf-8")))

    @property
    def companies(self) -> dict[str, dict]:
        return self.data.get("companies", {})

    @property
    def bots(self) -> dict[str, dict]:
        return self.data.get("bots", {})

    @property
    def promotion(self) -> dict:
        return {"min_confidence": 0.8, "min_critique_score": 0.7, "require_independent_critic": True,
                "allowed_kinds": ["finding", "insight", "decision"], **self.data.get("promotion", {})}

    def bot(self, bot_id: str) -> dict:
        if bot_id not in self.bots:
            raise RegistryError(f"unknown bot {bot_id!r}: add it to registry.json first (see BOT-ONBOARDING.md)")
        return self.bots[bot_id]

    def company(self, slug: str) -> dict:
        if slug not in self.companies:
            raise RegistryError(f"unknown company {slug!r}")
        return self.companies[slug]

    def check(self, bot_id: str, scope: str, role: AgentRole) -> None:
        b = self.bot(bot_id)
        if b.get("status", "active") != "active":
            raise RegistryError(f"bot {bot_id!r} is {b.get('status')!r}, not active: finish onboarding first")
        if role.value not in b.get("roles", []):
            raise RegistryError(f"bot {bot_id!r} does not hold role {role.value!r} (has {b.get('roles')})")
        if scope == MOTHERSHIP:
            return  # every active bot may work the hub, inside its role's view
        c = self.company(scope)
        if bot_id not in c.get("members", []):
            raise RegistryError(f"bot {bot_id!r} is not a member of {scope!r}; company data stays scoped")


class ScopedView:
    """A bot's handle on one store: MyopicView for reads, ROLE_WRITES for
    writes, secret/hard-PII scan on every write, mandatory rationale (the
    record contract) -- the only way the CLI touches a store."""

    def __init__(self, store: ArtifactStore, bot_id: str, role: AgentRole, scope: str) -> None:
        self.store, self.bot_id, self.role, self.scope = store, bot_id, role, scope
        self._view = MyopicView(store, ROLE_VIEWS[role])

    async def read(self, key: str) -> Optional[ArtifactRecord]:
        return await self._view.read(key)

    async def history(self, key: str) -> list[ArtifactRecord]:
        head = await self._view.read(key)  # permission check on kind
        return await self.store.read_all_versions(key) if head else []

    async def query(self, q: StoreQuery) -> list[ArtifactRecord]:
        return await self._view.query(q)

    async def write(self, request: WriteRequest, *, on_conflict: str = "reject") -> WriteResult:
        if request.kind not in ROLE_WRITES[self.role]:
            raise PermissionError(f"role {self.role.value!r} may not write kind {request.kind.value!r}")
        if request.agent_id != self.bot_id or request.role != self.role:
            raise PermissionError("agent_id/role on the request must be the calling bot's own")
        hits = scan_secrets(json.dumps(request.content, default=str) + " " + request.rationale + " " + request.key)
        if hits:
            raise PermissionError(f"refused: looks like it contains {', '.join(sorted(set(hits)))}. "
                                  "Store a reference (an env var or vault item NAME), never the value.")
        return await self._view.write(request, on_conflict=on_conflict)


# --------------------------------------------------------------- the brain

@dataclass
class Clearance:
    cleared: bool
    reasons: list[str]
    critiques: list[ArtifactRecord]


class Brain:
    def __init__(self, root: "str | pathlib.Path") -> None:
        self.root = pathlib.Path(root)
        self.registry = Registry.load(self.root / "registry.json")
        self._stores: dict[str, ArtifactStore] = {}

    # ---- layout ----------------------------------------------------------
    def base(self, scope: str) -> pathlib.Path:
        if scope == MOTHERSHIP:
            return self.root / MOTHERSHIP
        if not _SLUG_OK.match(scope):
            raise RegistryError(f"bad company slug {scope!r}")
        self.registry.company(scope)
        return self.root / "companies" / scope

    def store(self, scope: str) -> ArtifactStore:
        if scope not in self._stores:
            cfg = (self.registry.data.get("mothership", {}).get("backend") if scope == MOTHERSHIP
                   else self.registry.company(scope).get("backend")) or {"type": "file"}
            kind = cfg.get("type", "file")
            if kind not in BACKENDS:
                raise RegistryError(f"backend {kind!r} is not registered here (known: {sorted(BACKENDS)})")
            self._stores[scope] = BACKENDS[kind](cfg, self.base(scope))
        return self._stores[scope]

    def vault(self, scope: str) -> Vault:
        return Vault(self.base(scope) / "vault")

    def view(self, bot_id: str, role: AgentRole, scope: str) -> ScopedView:
        self.registry.check(bot_id, scope, role)
        return ScopedView(self.store(scope), bot_id, role, scope)

    def ensure_layout(self, scope: str) -> pathlib.Path:
        base = self.base(scope)
        for sub in ("store", "vault/findings", "vault/insights", "vault/decisions",
                    "vault/commons" if scope != MOTHERSHIP else "vault/commons"):
            (base / sub).mkdir(parents=True, exist_ok=True)
        return base

    # ---- clearance ---------------------------------------------------------
    async def clearance(self, scope: str, record: ArtifactRecord, *, up: bool) -> Clearance:
        rules = self.registry.promotion
        reasons: list[str] = []
        if record.kind.value not in rules["allowed_kinds"]:
            reasons.append(f"kind {record.kind.value!r} is not promotable (allowed: {rules['allowed_kinds']})")
        if record.confidence is None or record.confidence < rules["min_confidence"]:
            reasons.append(f"confidence {record.confidence} < threshold {rules['min_confidence']}")
        all_crit = await self.store(scope).query(StoreQuery(kinds=(ArtifactKind.CRITIQUE,)))
        crits = [c for c in all_crit if _critique_target(c) == record.key
                 and c.content.get("target_version", record.version) == record.version]
        passing = [c for c in crits
                   if (c.confidence or 0) >= rules["min_critique_score"] and c.content.get("verdict", "pass") != "fail"
                   and (not rules["require_independent_critic"] or c.agent_id != record.agent_id)]
        if any(c.content.get("verdict") == "fail" for c in crits):
            reasons.append("a critique of this version says fail")
        elif not passing:
            reasons.append(f"no passing independent critique of {record.versioned_key} "
                           f"(need score >= {rules['min_critique_score']} from an agent other than {record.agent_id})")
        text = json.dumps(record.content, default=str) + " " + record.rationale
        if scan_secrets(text):
            reasons.append(f"secret/hard-PII filter: {sorted(set(scan_secrets(text)))}")
        if up:
            if record.content.get("scope") in {"company-only", "confidential"} or record.content.get("clearance") == "company-only":
                reasons.append("marked company-only")
            pii = scan_soft_pii(text)
            if pii:
                reasons.append(f"PII filter (commons allows names and roles only): {sorted(set(pii))}")
            low = text.lower()
            denied = [t for t in self.registry.company(scope).get("deny_terms", []) if t.lower() in low]
            if denied:
                reasons.append(f"company-scope filter: mentions restricted terms {denied}")
        return Clearance(cleared=not reasons, reasons=reasons, critiques=passing)

    # ---- promotion -----------------------------------------------------------
    async def promote(self, scope: str, key: str, bot_id: str, *, up: bool = False) -> dict:
        """Promote the head of `key` in spoke `scope` into its vault, and with
        up=True into the mothership store + commons vault. Bot must hold the
        librarian role in that spoke."""
        if scope == MOTHERSHIP:
            raise RegistryError("promote runs from a company spoke; the mothership pushes down with `sync`")
        self.registry.check(bot_id, scope, AgentRole.LIBRARIAN)
        spoke = self.store(scope)
        record = await spoke.read(key)
        if record is None:
            raise KeyError(key)
        clr = await self.clearance(scope, record, up=up)
        audit_key = f"promotion:{key}"
        result: dict[str, Any] = {"key": key, "version": record.version, "cleared": clr.cleared,
                                  "reasons": clr.reasons, "up": up}
        if clr.cleared:
            note = self.vault(scope).write_note(
                record, extra_meta={"company": scope, "critiques": [c.versioned_key for c in clr.critiques]},
                link_parents=record.parent_versions)
            result["note"] = str(note)
            if up:
                result.update(await self._push_up(scope, record, clr, bot_id))
        await spoke.write(WriteRequest(
            key=audit_key, kind=ArtifactKind.PROMOTION, role=AgentRole.LIBRARIAN, agent_id=bot_id,
            content={"target": record.versioned_key, "up": up, "cleared": clr.cleared, "reasons": clr.reasons,
                     "critiques": [c.versioned_key for c in clr.critiques],
                     "mothership_key": result.get("mothership_key")},
            confidence=record.confidence,
            rationale=("cleared promotion rules" if clr.cleared else "refused: " + "; ".join(clr.reasons)),
            parent_versions=(record.versioned_key, *[c.versioned_key for c in clr.critiques])))
        return result

    async def _push_up(self, scope: str, record: ArtifactRecord, clr: Clearance, bot_id: str) -> dict:
        hub = self.store(MOTHERSHIP)
        mkey = f"{scope}/{record.key}"
        head = await hub.read(mkey)
        origin = f"{scope}:{record.versioned_key}"
        if head and head.content.get("origin", {}).get("ref") == origin:
            return {"mothership_key": mkey, "mothership_version": head.version, "already_promoted": True}
        content = {**record.content, "origin": {"company": scope, "ref": origin, "agent_id": record.agent_id,
                                                "critiques": [c.versioned_key for c in clr.critiques]}}
        parents = tuple(f"{scope}/{p}" for p in record.parent_versions) + (origin,)
        res = await hub.write_with_retry(mkey, lambda cur: WriteRequest(
            key=mkey, kind=record.kind, role=AgentRole.LIBRARIAN, agent_id=bot_id, round=record.round,
            content=content, confidence=record.confidence,
            rationale=f"promoted from {scope} after clearance: {record.rationale}",
            parent_versions=parents, expected_version=cur.version if cur else 0))
        if res.outcome not in (WriteOutcome.OK, WriteOutcome.DEGRADED):
            raise RuntimeError(f"mothership write failed: {res.note}")
        hub_vault = Vault(self.base(MOTHERSHIP) / "vault", link_prefix="")
        note = hub_vault.write_note(
            res.record, folder="commons", extra_meta={"company": scope, "origin": origin},
            link_parents=[f"{scope}/{p}" for p in record.parent_versions], title=record.content.get("title") or record.key)
        # links inside the commons use the promoted key names: "<scope>/<key>"
        return {"mothership_key": mkey, "mothership_version": res.record.version, "commons_note": str(note)}

    # ---- push down / sync -----------------------------------------------------
    async def sync(self, scope: str, bot_id: str) -> dict:
        """Pull commons knowledge into the spoke (vault mirror + store
        findings the spoke's own roles can read) and list hub tasks for it."""
        role = AgentRole(self.registry.bot(bot_id)["roles"][0])
        self.registry.check(bot_id, scope, role)
        hub, spoke = self.store(MOTHERSHIP), self.store(scope)
        knowledge = await hub.query(StoreQuery(kinds=(ArtifactKind.FINDING, ArtifactKind.INSIGHT, ArtifactKind.DECISION)))
        mirror = Vault(self.base(scope) / "vault")
        mirrored = 0
        knowledge = [r for r in knowledge if r.content.get("origin", {}).get("company") != scope]  # own work is already local
        for rec in knowledge:
            mkey = f"commons/{rec.key}"
            mirror.write_note(rec, folder="commons", extra_meta={"mirror_of": f"mothership:{rec.versioned_key}"},
                              link_parents=rec.parent_versions)
            cur = await spoke.read(mkey)
            if cur and cur.content.get("mirror_of") == f"mothership:{rec.versioned_key}":
                continue
            r = await spoke.write(WriteRequest(
                key=mkey, kind=ArtifactKind.FINDING, role=AgentRole.LIBRARIAN, agent_id=bot_id, round=rec.round,
                content={"title": rec.content.get("title", rec.key), "snippet": _snippet(rec),
                         "source": f"mothership:{rec.versioned_key}", "mirror_of": f"mothership:{rec.versioned_key}"},
                confidence=rec.confidence, rationale="commons knowledge synced down from the mothership",
                parent_versions=(f"mothership:{rec.versioned_key}",), expected_version=cur.version if cur else 0))
            mirrored += r.outcome == WriteOutcome.OK
        tasks = await hub.query(StoreQuery(kinds=(ArtifactKind.TASK,)))
        mine = [t for t in tasks if t.content.get("status") == "pending"
                and (scope in t.content.get("target_companies", []) or "*" in t.content.get("target_companies", []))]
        return {"commons_seen": len(knowledge), "mirrored": mirrored,
                "open_tasks": [{"key": t.key, "version": t.version, "title": t.content.get("title", t.content.get("directive"))} for t in mine]}

    def recall(self, scope: str, query: str, *, limit: int = 5):
        """Spoke recall = its own vault (incl. commons mirror). Hub recall =
        commons only. Never another spoke's vault."""
        return self.vault(scope).recall(query, limit=limit)


def _snippet(rec: ArtifactRecord) -> str:
    for f in ("text", "summary", "snippet", "statement", "decision"):
        if isinstance(rec.content.get(f), str):
            return rec.content[f][:600]
    if rec.content.get("claims"):
        return " ".join(map(str, rec.content["claims"]))[:600]
    return json.dumps(rec.content, default=str)[:600]


def run(coro):
    return asyncio.run(coro)
