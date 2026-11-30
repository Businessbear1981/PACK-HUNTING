# ADR-0006: Hub-and-spoke second brains on Pack Hunting — companies remember, and meet only in the commons

**Status:** Accepted · 2026-11-30
**Deciders:** Sean Gilmore (product ask, t211u–t219u), implemented by Ardan Edge Capital's bot
**Builds on:** ADR-0005 (all coordination through a shared, versioned ArtifactStore). Nothing here relaxes it.

## Context

Sean runs several companies, each with its own bot (Ardan Edge Capital, CUBE Solutions / CUBY, ORCA / Willey,
Finesse, Fatso, Quantum Watt, Cleo, Ari). He wants them connected "through the environment, all the time",
not through MCP or bot-to-bot API messages, and he wants the colony to remember across runs. ADR-0005 gave
us the coordination primitive but left three gaps:

1. `FileArtifactStore` was single-process only; separate bots are separate OS processes.
2. Nothing persisted *knowledge*. Each run started cold.
3. One flat store would mix every company's data. Company data has to stay scoped.

## Decision

**Stores.** Close gap 1 with three cross-process backends behind the unchanged `ArtifactStore` ABC, all held to
one contract suite (`tests/test_store_contract.py`) plus multi-process stress (`tests/test_store_multiprocess.py`):
`FileArtifactStore` now takes an `fcntl` lock and reloads under it (one machine, local disk);
`SQLiteArtifactStore` (WAL + `BEGIN IMMEDIATE` + `UNIQUE(key,version)`); `PostgresArtifactStore`
(asyncpg, per-key `pg_advisory_xact_lock` + `UNIQUE(namespace,key,version)`, append-only triggers;
Supabase-compatible, many stores per database via `namespace`).

**Second brain.** An Obsidian-style markdown vault is a *projection* of cleared artifacts
(`second_brain.py`): one note per finding / insight / decision, YAML frontmatter with
`agent_id, round, confidence, parent_versions, rationale` (plus key, version, critiques), and `[[wikilinks]]`
that follow `parent_versions`, so Obsidian's graph is the provenance graph. Recall is a `SearchProvider`
(`VaultSearchProvider`, composable with the corpus via `CombinedSearchProvider`): a new run's Scout tasks pull
prior notes in as ordinary findings with `vault:` sources. No role is handed the vault directly.

**Hub and spoke** (`hub.py`, layout under `/home/box/shared/brain/`):

- Each company is a **spoke** — `companies/<slug>/{store,vault}` — readable and writable only by member bots.
- The **mothership** (CUBE Solutions mothership) is the hub — `mothership/{store,vault/commons}`. Its store backend is
  chosen in `registry.json` and resolved through `register_backend()`, so CUBY can back it with the CUBE engine
  (Durable Objects) by registering one factory; it is done when it passes the contract suite unchanged.
- **Up**: only `promote --up`, only for artifacts that clear: promotable kind; confidence ≥ threshold (0.8);
  a passing critique (score ≥ 0.7, verdict ≠ fail) **of that exact version** by an agent other than the author;
  and the company-scope filter (not marked company-only, no registry `deny_terms`), soft-PII filter (no emails,
  phones, street addresses, DOB, account numbers — names and roles only) and secret filter. Every attempt,
  cleared or refused, is a `promotion` artifact in the spoke.
- **Down**: the mothership deposits tasks (`target_companies`) and commons knowledge; `sync` mirrors commons
  into the spoke's vault (`vault/commons/`) and store (`commons/<key>` findings) so the spoke's own roles see it.
- **Sideways**: never. Spokes meet only in the commons.
- **Myopic bots**: `ScopedView` = `MyopicView` (reads) + `ROLE_WRITES` (writes) + membership + secret scan.
  New build roles join the research roles: coordinator, builder, reviewer, qa, librarian.

Contract bumped additively to **1.1.0** (new kinds `decision`, `promotion`; new roles). 1.0.0 records load unchanged.

## Why

- **Environment, not messages, across companies too.** Promotion and sync are store writes with rationales;
  ADR-0005's audit-trail-as-mechanism carries over intact, including for refusals.
- **Scoped by default, shared by clearance.** A spoke leaks nothing unless a librarian promotes a critiqued,
  high-confidence, PII-clean artifact — and the refusal reasons are recorded.
- **Memory without a new mechanism.** Recall reuses the Scout's search-provider seam; the vault is plain
  markdown that humans browse in Obsidian and bots grep.
- **Backend freedom.** File today (zero services), SQLite/Postgres when volume or machines grow, CUBE engine
  when CUBY ships it — one ABC, one test suite.

## Consequences

- On one shared box, scopes are enforced by `hub.py` / the `pack` CLI, not by the OS: any process can read any
  file. That is acceptable for Sean's own bots; tenant isolation for outside parties needs Postgres RLS or the
  CUBE engine's per-tenant Durable Objects.
- File stores rewrite their JSON per write (O(size)); fine for coordination state, not bulk data.
- PII/secret filters are pattern backstops, not proof. Promotion still needs a librarian's judgment.
- Critique independence is by `agent_id`. A bot's own verifier sub-agent counts only if registered as a
  separate agent and it actually re-checks the source; that is recorded in the critique's rationale.
- Notes are regenerated from the store. Hand edits to promoted notes are overwritten by the next version;
  humans write free-form notes elsewhere in the vault.
