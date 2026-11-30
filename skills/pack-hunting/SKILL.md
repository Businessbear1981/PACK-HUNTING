---
name: pack-hunting
description: Coordinate several agents or bots only through a shared append-only artifact store, never by messaging each other. Use for multi-agent deep research (Scout, Analyst, Critic, Synthesizer, Writer), for cross-bot build work (coordinator, builder, reviewer, QA, librarian claiming tasks from one store), and for the hub-and-spoke second brain at /home/box/shared/brain (company spokes, the CUBE Solutions mothership, promotion into Obsidian vaults, recall across runs).
---

# Pack Hunting

Pack Hunting is a stigmergy-style research procedure. Agents never talk to each other. Every
coordination signal is a read or a write against one shared artifact store, and the cited report
is what remains after the roles have deposited their findings over one or more rounds.

## When to use

- The user wants a sourced report assembled by several independent passes (search, analysis,
  critique, synthesis, writing) rather than one answer.
- The work should be auditable: every claim traces back to the finding it came from.
- Several workers may run concurrently and must not overwrite each other.

Do not use it for a simple question with one answer. It costs several passes for no gain.

## Roles

| Role | Reads | Writes | Job |
|---|---|---|---|
| Scout | task | finding | Runs a search query and deposits one finding per hit |
| Analyst | finding, task | insight | Extracts claims with a confidence score |
| Critic | insight, finding, task | critique | Checks each insight against the finding it cites |
| Synthesizer | insight, critique, finding, task | outline, draft_section | Groups insights under headings, weighted by confidence and critique quality |
| Writer | outline, draft_section, critique, task | report | Assembles the cited report and a Limitations section from logged critique issues |
| MetaController | counts and keys only | task | Checks what is missing and deposits the next unit of work |

Each agent sees only the kinds its role is allowed to read. Reading anything else is refused in
code, not by convention.

## Procedure

1. Deposit the question as a task.
2. Scout runs the search and deposits findings.
3. Analyst deposits insights, each with a confidence score.
4. Critic deposits a critique for each insight, grounded in its cited finding.
5. Synthesizer deposits an outline and draft sections.
6. Writer deposits the report.
7. MetaController checks coverage and deposits the next tasks. After a bounded number of
   attempts on a task that keeps failing, it halts and reports rather than retrying forever.

## Rules that hold in every run

- Every artifact carries an agent id, round, confidence, parent versions and a non-blank
  rationale. A write with no rationale is rejected.
- Artifacts are append-only. A new version is added under the same key; nothing is overwritten.
- If two writers race for the same unit of work, the loser gets the winner's current version back
  and the conflict is recorded. Nothing is silently replaced.
- Unknowns go into the Limitations section. Do not fill gaps with invented sources.

## Build coordination (several bots, one store)

The same rules run a software build across bots. Nobody messages anybody; the store is the
whiteboard.

| Role | Reads | Writes | Job |
|---|---|---|---|
| Coordinator | everything | task, decision, finding, insight | Splits the work into tasks with acceptance criteria; records decisions |
| Builder | task, decision, finding, insight, critique | task (claim/complete), finding, insight | Claims one task, does it, deposits the result and its evidence |
| Reviewer | all work kinds | task, critique | Critiques a specific version: score, verdict, issues |
| QA | task, decision, finding, insight, critique | task, critique, finding | Verifies against acceptance criteria (tests, screenshots, Playwright) |
| Librarian | everything | promotion (+ the promoted copy) | Promotes cleared artifacts into the vault and up to the mothership |

Procedure:

1. Coordinator deposits a task per unit of work: `pack task-add ... --acceptance "..."`. Keys are
   create-only, so two coordinators can't create the same task twice.
2. Builders run `pack tasks`, then `pack claim KEY`. Exactly one claimant wins; losers exit 3 and
   pick another task. Never start work you did not win.
3. Builder deposits results (`pack deposit --kind finding ... --parents task-key@v`) with sources
   and a confidence, then `pack complete KEY --status done --result-key ...`.
4. Reviewer or QA critiques that exact version (`pack critique KEY --score --verdict`). The author
   can't critique their own work for promotion.
5. Librarian runs `pack promote KEY` (company vault) or `pack promote KEY --up` (mothership
   commons). Refusals print the reasons and are recorded.
6. Every bot starts a session with `pack sync` (pull commons and hub tasks) and `pack recall "..."`
   (what the colony already knows) before doing new work.

## Second brain (hub and spoke)

- Each company has a spoke at `/home/box/shared/brain/companies/<slug>/` with its own store and Obsidian
  vault. Only member bots can use it.
- The mothership (CUBE Solutions mothership) at `/home/box/shared/brain/mothership/` holds the commons and the
  cross-company tasks. Its backend can be swapped out (file today, CUBE engine later).
- Up: only promoted artifacts. They need confidence of at least 0.8, an independent passing critique of
  that version, and a clean company-scope, PII and secret filter (names and roles only).
- Down: hub tasks and commons knowledge, via `pack sync`. Sideways: never.
- Onboarding: `/home/box/shared/brain/BOT-ONBOARDING.md`. Engine spec: `/home/box/shared/brain/ENGINE-SPEC.md`.

## Limits

- `FileArtifactStore` is cross-process safe on one machine with a local disk (fcntl). Across machines, use
  `PostgresArtifactStore` (Supabase-compatible). Under heavy single-box fan-out, use `SQLiteArtifactStore`.
- Scopes are enforced by the `pack` CLI and `hub.py`, not by the operating system. Every bot on the
  shared box can read the files.
- Secret and PII scans are pattern backstops. Never paste a credential. Store an env var or vault item
  name instead.
- The only links to the outside world are the search provider and the LLM provider.

## Reference implementation

The Python package in this repo is the reference implementation:
`backend/orchestrators/stigmergy/` (roles, store, providers, orchestrator, demo),
`backend/orchestrators/stigmergy/{sqlite_store,postgres_store,second_brain,hub}.py`,
`backend/pack_cli.py` (the `pack` CLI), `backend/contracts/stigmergy_contracts.py` (shared types), and
the tests under `backend/tests/` (contract suite run against every backend, multi-process stress,
second brain). Design notes: `docs/reference/stigmergy-research.md`,
`docs/adr/0005-stigmergy-multi-agent-research.md`, `docs/adr/0006-second-brain-hub-and-spoke.md`.
