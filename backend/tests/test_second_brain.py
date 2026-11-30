"""Second brain + hub-and-spoke (ADR-0006): promotion, linking, recall,
scoping, push-down sync, and the `pack` CLI across real OS processes."""
from __future__ import annotations

import asyncio
import json
import pathlib
import subprocess
import sys

import pytest

from contracts.stigmergy_contracts import AgentRole, ArtifactKind, StoreQuery, WriteOutcome, WriteRequest
from orchestrators.stigmergy.hub import MOTHERSHIP, Brain, RegistryError, scan_secrets
from orchestrators.stigmergy.orchestrator import AgentFactory, run_pipeline
from orchestrators.stigmergy.providers import HeuristicLLMProvider, LocalCorpusSearchProvider
from orchestrators.stigmergy.second_brain import CombinedSearchProvider, Vault, VaultSearchProvider, parse_frontmatter, slugify
from orchestrators.stigmergy.store import InMemoryArtifactStore

BACKEND = pathlib.Path(__file__).resolve().parents[1]
REGISTRY = {
    "version": 1,
    "mothership": {"name": "CUBE Solutions mothership", "backend": {"type": "file"}},
    "promotion": {"min_confidence": 0.8, "min_critique_score": 0.7, "require_independent_critic": True},
    "companies": {
        "acme": {"name": "Acme", "members": ["bot-a", "bot-r"], "deny_terms": ["Project Nightjar"]},
        "beta": {"name": "Beta", "members": ["bot-b"]},
    },
    "bots": {
        "bot-a": {"companies": ["acme"], "roles": ["coordinator", "builder", "librarian"], "status": "active"},
        "bot-r": {"companies": ["acme"], "roles": ["reviewer", "qa"], "status": "active"},
        "bot-b": {"companies": ["beta"], "roles": ["builder", "librarian", "coordinator"], "status": "active"},
        "bot-p": {"companies": [], "roles": ["builder"], "status": "pending-onboarding"},
    },
}


@pytest.fixture
def brain(tmp_path):
    (tmp_path / "registry.json").write_text(json.dumps(REGISTRY))
    b = Brain(tmp_path)
    for s in ("acme", "beta", MOTHERSHIP):
        b.ensure_layout(s)
    return b


def run(c):
    return asyncio.run(c)


def deposit(brain, bot, role, where, key, kind=ArtifactKind.FINDING, conf=0.9, parents=(), **content):
    v = brain.view(bot, role, where)
    r = run(v.write(WriteRequest(key=key, kind=kind, role=role, agent_id=bot, content=content or {"text": key},
                                 rationale=f"test deposit of {key}", confidence=conf, parent_versions=parents)))
    assert r.outcome == WriteOutcome.OK
    return r.record


def critique(brain, key, score=0.9, verdict="pass", bot="bot-r", role=AgentRole.REVIEWER, scope="acme"):
    target = run(brain.store(scope).read(key))
    v = brain.view(bot, role, scope)
    return run(v.write(WriteRequest(key=f"critique:{key}:{bot}", kind=ArtifactKind.CRITIQUE, role=role, agent_id=bot,
                                    content={"target": key, "target_version": target.version, "verdict": verdict},
                                    confidence=score, rationale="checked against source",
                                    parent_versions=(target.versioned_key,)))).record


# ------------------------------------------------------------------ promotion

def test_promotion_requires_independent_passing_critique_and_confidence(brain):
    deposit(brain, "bot-a", AgentRole.BUILDER, "acme", "finding:dscr", text="Lender wants 1.25x DSCR", sources=["call notes 11/28"])
    res = run(brain.promote("acme", "finding:dscr", "bot-a"))
    assert not res["cleared"] and any("no passing independent critique" in r for r in res["reasons"])
    critique(brain, "finding:dscr", score=0.5)
    assert not run(brain.promote("acme", "finding:dscr", "bot-a"))["cleared"]   # weak critique
    critique(brain, "finding:dscr", score=0.92)                                    # new version of the critique
    res = run(brain.promote("acme", "finding:dscr", "bot-a"))
    assert res["cleared"], res["reasons"]
    audit = run(brain.store("acme").read_all_versions("promotion:finding:dscr"))
    assert [a.content["cleared"] for a in audit] == [False, False, True]   # refusals are audited too
    assert all(a.rationale.strip() for a in audit)


def test_low_confidence_and_failed_critique_block(brain):
    deposit(brain, "bot-a", AgentRole.BUILDER, "acme", "finding:low", conf=0.5)
    critique(brain, "finding:low")
    assert any("confidence" in r for r in run(brain.promote("acme", "finding:low", "bot-a"))["reasons"])
    deposit(brain, "bot-a", AgentRole.BUILDER, "acme", "finding:bad")
    critique(brain, "finding:bad", verdict="fail")
    assert any("fail" in r for r in run(brain.promote("acme", "finding:bad", "bot-a"))["reasons"])


def test_critique_of_older_version_does_not_clear_newer_version(brain):
    deposit(brain, "bot-a", AgentRole.BUILDER, "acme", "finding:x")
    critique(brain, "finding:x")
    deposit(brain, "bot-a", AgentRole.BUILDER, "acme", "finding:x", text="changed after review")
    assert not run(brain.promote("acme", "finding:x", "bot-a"))["cleared"]


def test_note_frontmatter_and_wikilinks_follow_parent_versions(brain):
    f = deposit(brain, "bot-a", AgentRole.BUILDER, "acme", "finding:rate", text="Tax-exempt issuer must be the City")
    i = deposit(brain, "bot-a", AgentRole.BUILDER, "acme", "insight:issuer", kind=ArtifactKind.INSIGHT,
                parents=(f.versioned_key,), claims=["73 Holdings cannot issue tax-exempt bonds"])
    for k in ("finding:rate", "insight:issuer"):
        critique(brain, k)
        assert run(brain.promote("acme", k, "bot-a"))["cleared"]
    vault = brain.base("acme") / "vault"
    note = vault / "insights" / f"{slugify('insight:issuer')}.md"
    meta, body = parse_frontmatter(note.read_text())
    for field in ("agent_id", "round", "confidence", "parent_versions", "rationale"):
        assert field in meta
    assert meta["parent_versions"] == ["finding:rate@1"] and meta["agent_id"] == "bot-a"
    link = f"[[{slugify('finding:rate')}]]"
    assert link in body
    # the link resolves: Obsidian matches basenames
    assert (vault / "findings" / f"{slugify('finding:rate')}.md").exists()
    assert "73 Holdings cannot issue" in body


def test_up_promotion_lands_in_mothership_with_links_and_is_idempotent(brain):
    f = deposit(brain, "bot-a", AgentRole.BUILDER, "acme", "finding:a", text="Phase 1 ties at $65M")
    i = deposit(brain, "bot-a", AgentRole.COORDINATOR, "acme", "decision:a", kind=ArtifactKind.DECISION,
                parents=(f.versioned_key,), text="Lead with the Dancy senior facility")
    for k in ("finding:a", "decision:a"):
        critique(brain, k)
        res = run(brain.promote("acme", k, "bot-a", up=True))
        assert res["cleared"] and res["mothership_key"] == f"acme/{k}"
    hub = brain.store(MOTHERSHIP)
    rec = run(hub.read("acme/decision:a"))
    assert rec.content["origin"]["ref"] == "acme:decision:a@1"
    assert "acme/finding:a@1" in rec.parent_versions
    note = pathlib.Path(res["commons_note"]).read_text()
    assert f"[[{slugify('acme/finding:a')}]]" in note
    again = run(brain.promote("acme", "decision:a", "bot-a", up=True))
    assert again["already_promoted"] and len(run(hub.read_all_versions("acme/decision:a"))) == 1


def test_pii_and_company_scope_filters_block_up_but_not_local(brain):
    deposit(brain, "bot-a", AgentRole.BUILDER, "acme", "finding:contact", text="Reach Garrick at garrick@example.com")
    critique(brain, "finding:contact")
    up = run(brain.promote("acme", "finding:contact", "bot-a", up=True))
    assert not up["cleared"] and any("PII" in r for r in up["reasons"])
    assert run(brain.promote("acme", "finding:contact", "bot-a"))["cleared"]   # fine inside the spoke
    deposit(brain, "bot-a", AgentRole.BUILDER, "acme", "finding:code", text="Project Nightjar budget is set")
    critique(brain, "finding:code")
    assert any("restricted terms" in r for r in run(brain.promote("acme", "finding:code", "bot-a", up=True))["reasons"])
    deposit(brain, "bot-a", AgentRole.BUILDER, "acme", "finding:conf", text="internal", scope="company-only")
    critique(brain, "finding:conf")
    assert any("company-only" in r for r in run(brain.promote("acme", "finding:conf", "bot-a", up=True))["reasons"])
    assert run(brain.store(MOTHERSHIP).query(StoreQuery())) == []


def test_secrets_are_refused_at_deposit_everywhere(brain):
    v = brain.view("bot-a", AgentRole.BUILDER, "acme")
    for bad in ["sk-ant-api03-abcdefghijklmnopqrstuvwxyz012345", "password = hunter2hunter2",
                "postgresql://u:pw@db.example.com/x", "SSN 123-45-6789"]:
        with pytest.raises(PermissionError):
            run(v.write(WriteRequest(key="finding:s", kind=ArtifactKind.FINDING, role=AgentRole.BUILDER,
                                     agent_id="bot-a", content={"text": bad}, rationale="test")))
    assert run(brain.store("acme").read("finding:s")) is None
    assert scan_secrets("env var name SUPABASE_SERVICE_ROLE_KEY only") == []   # names are fine


# ------------------------------------------------------------------ scoping

def test_company_data_stays_scoped_and_roles_are_myopic(brain):
    with pytest.raises(RegistryError):
        brain.view("bot-b", AgentRole.BUILDER, "acme")          # not a member
    with pytest.raises(RegistryError):
        brain.view("bot-r", AgentRole.BUILDER, "acme")          # doesn't hold the role
    with pytest.raises(RegistryError):
        brain.view("bot-p", AgentRole.BUILDER, MOTHERSHIP)      # not onboarded
    rv = brain.view("bot-r", AgentRole.REVIEWER, "acme")
    with pytest.raises(PermissionError):                         # reviewers critique, they don't deposit findings
        run(rv.write(WriteRequest(key="finding:z", kind=ArtifactKind.FINDING, role=AgentRole.REVIEWER,
                                  agent_id="bot-r", content={}, rationale="x")))
    deposit(brain, "bot-a", AgentRole.BUILDER, "acme", "finding:p")
    critique(brain, "finding:p")
    run(brain.promote("acme", "finding:p", "bot-a"))
    bv = brain.view("bot-a", AgentRole.BUILDER, "acme")
    with pytest.raises(PermissionError):                         # builder view excludes promotion records
        run(bv.read("promotion:finding:p"))
    with pytest.raises(RegistryError):
        run(brain.promote("acme", "finding:p", "bot-r"))         # only librarians promote


def test_sync_pushes_commons_and_tasks_down_but_never_sideways(brain):
    deposit(brain, "bot-a", AgentRole.BUILDER, "acme", "finding:k", text="Bank-qualified limit matters for the 2027A series")
    critique(brain, "finding:k")
    assert run(brain.promote("acme", "finding:k", "bot-a", up=True))["cleared"]
    deposit(brain, "bot-a", AgentRole.BUILDER, "acme", "finding:private", text="acme-only working note")
    hv = brain.view("bot-a", AgentRole.COORDINATOR, MOTHERSHIP)
    run(hv.write(WriteRequest(key="task:beta-1", kind=ArtifactKind.TASK, role=AgentRole.COORDINATOR, agent_id="bot-a",
                              content={"title": "Beta: wire the room kit", "status": "pending", "target_companies": ["beta"]},
                              rationale="hub pushes work down")))
    res = run(brain.sync("beta", "bot-b"))
    assert res["mirrored"] == 1 and [t["key"] for t in res["open_tasks"]] == ["task:beta-1"]
    beta = brain.store("beta")
    mirrored = run(beta.read("commons/acme/finding:k"))
    assert mirrored.content["mirror_of"] == "mothership:acme/finding:k@1"
    assert run(beta.read("finding:private")) is None and run(beta.read("commons/acme/finding:private")) is None
    assert (brain.base("beta") / "vault" / "commons" / "findings" / f"{slugify('acme/finding:k')}.md").exists()
    assert run(brain.sync("beta", "bot-b"))["mirrored"] == 0          # idempotent
    assert run(brain.sync("acme", "bot-a"))["mirrored"] == 0          # own work not mirrored back
    hits = brain.recall("beta", "bank qualified limit 2027A")
    assert hits and "acme" in hits[0].path


# ------------------------------------------------------------------ recall

def test_recall_ranks_by_query_coverage(tmp_path):
    v = Vault(tmp_path)
    from contracts.stigmergy_contracts import ArtifactRecord
    for key, text, conf in [("finding:arena", "The arena district special tax bond is not investment grade", 0.9),
                            ("finding:hotel", "Horn Lake hotel tax sunsets in 2030", 0.85),
                            ("finding:noise", "Unrelated note about logos", 0.99)]:
        v.write_note(ArtifactRecord(key=key, kind=ArtifactKind.FINDING, version=1, round=0, role=AgentRole.BUILDER,
                                    agent_id="a", content={"text": text}, confidence=conf, rationale="seed"))
    hits = v.recall("arena special tax bond rating")
    assert hits[0].meta["key"] == "finding:arena" and all(h.meta["key"] != "finding:noise" for h in hits)


def test_new_run_seeds_from_vault_through_scout(tmp_path):
    """The colony remembers: a fresh store + a vault from a prior run -> the
    Scout's findings cite vault notes, and the pipeline still completes."""
    v = Vault(tmp_path / "vault")
    from contracts.stigmergy_contracts import ArtifactRecord
    v.write_note(ArtifactRecord(
        key="finding:prior", kind=ArtifactKind.FINDING, version=1, round=0, role=AgentRole.SCOUT, agent_id="scout-old",
        content={"text": "Stigmergy coordination means agents communicate only by modifying a shared environment, "
                          "never by sending each other messages, which keeps the audit trail complete."},
        confidence=0.9, rationale="prior run"))
    corpus = LocalCorpusSearchProvider(BACKEND.parent / "docs")
    search = CombinedSearchProvider(VaultSearchProvider(v), corpus)
    store = InMemoryArtifactStore()
    report = run(run_pipeline(store, "How do stigmergy agents communicate through a shared environment?",
                              AgentFactory(search, HeuristicLLMProvider())))
    findings = run(store.query(StoreQuery(kinds=(ArtifactKind.FINDING,))))
    assert any(f.content["source"].startswith("vault:") for f in findings)
    assert report is not None


# ------------------------------------------------------------------ CLI across processes

def _cli(root, *args):
    return subprocess.run([sys.executable, str(BACKEND / "pack_cli.py"), "--root", str(root), *args],
                          capture_output=True, text=True, timeout=60)


def test_cli_end_to_end_and_parallel_claim(brain):
    root = brain.root
    r = _cli(root, "--mothership", "--agent", "bot-a", "--role", "coordinator", "task-add", "Build room kit",
             "--key", "task:kit", "--rationale", "first hub task", "--targets", "acme,beta")
    assert r.returncode == 0, r.stderr
    assert _cli(root, "--mothership", "--agent", "bot-a", "--role", "coordinator", "task-add", "dup",
                "--key", "task:kit", "--rationale", "dup").returncode == 3        # create-only
    procs = [subprocess.Popen([sys.executable, str(BACKEND / "pack_cli.py"), "--root", str(root), "--mothership",
                               "--agent", a, "--role", "builder", "claim", "task:kit"],
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE) for a in ["bot-a", "bot-b"] * 3]
    codes = [p.wait(60) for p in procs]
    assert codes.count(0) == 1 and set(codes) <= {0, 3}
    head = run(brain.store(MOTHERSHIP).read("task:kit"))
    winner = head.content["claimed_by"]
    loser = "bot-b" if winner == "bot-a" else "bot-a"
    assert _cli(root, "--mothership", "--agent", loser, "--role", "builder", "complete", "task:kit",
                "--status", "done", "--rationale", "x").returncode == 5
    assert _cli(root, "--mothership", "--agent", winner, "--role", "builder", "complete", "task:kit",
                "--status", "done", "--rationale", "shipped").returncode == 0
    # deposit -> critique -> promote via CLI; rationale is mandatory
    assert _cli(root, "--company", "acme", "--agent", "bot-a", "--role", "builder", "deposit", "--kind", "finding",
                "--key", "finding:cli", "--text", "x", "--rationale", " ").returncode == 2
    assert _cli(root, "--company", "acme", "--agent", "bot-a", "--role", "builder", "deposit", "--kind", "finding",
                "--key", "finding:cli", "--text", "Deal room cube ships first", "--confidence", "0.9",
                "--rationale", "decided in session").returncode == 0
    assert _cli(root, "--company", "acme", "--agent", "bot-a", "--role", "librarian", "promote", "finding:cli").returncode == 6
    assert _cli(root, "--company", "acme", "--agent", "bot-r", "--role", "reviewer", "critique", "finding:cli",
                "--score", "0.9", "--rationale", "matches transcript").returncode == 0
    r = _cli(root, "--company", "acme", "--agent", "bot-a", "--role", "librarian", "--json", "promote", "finding:cli", "--up")
    assert r.returncode == 0, r.stdout + r.stderr
    assert json.loads(r.stdout)["mothership_key"] == "acme/finding:cli"
    r = _cli(root, "--company", "beta", "--agent", "bot-b", "sync")
    assert r.returncode == 0 and "1 newly mirrored" in r.stdout
    r = _cli(root, "--company", "beta", "--agent", "bot-b", "recall", "deal room cube")
    assert "finding-cli" in r.stdout or "acme-finding-cli" in r.stdout
    assert _cli(root, "--company", "acme", "--agent", "bot-b", "query").returncode == 5    # not a member
    assert _cli(root, "--company", "acme", "--agent", "bot-a", "deposit", "--kind", "finding", "--key", "finding:leak",
                "--text", "token: ghp_abcdefghijklmnopqrstuvwxyz0123456789", "--rationale", "oops").returncode == 5


def test_self_critique_does_not_clear(brain):
    deposit(brain, "bot-r", AgentRole.QA, "acme", "finding:qa", text="QA verified the map loads on phones")
    critique(brain, "finding:qa", bot="bot-r", role=AgentRole.REVIEWER)
    res = run(brain.promote("acme", "finding:qa", "bot-a"))
    assert not res["cleared"] and any("independent" in r for r in res["reasons"])


def test_cli_claim_accepts_optional_rationale(brain):
    root = brain.root
    for key in ("task:r1", "task:r2"):
        assert _cli(root, "--mothership", "--agent", "bot-a", "--role", "coordinator", "task-add", key,
                    "--key", key, "--rationale", "seed").returncode == 0
    r = _cli(root, "--mothership", "--agent", "bot-b", "--role", "builder", "claim", "task:r1",
             "--rationale", "onboarding step 2")
    assert r.returncode == 0, r.stderr
    head = run(brain.store(MOTHERSHIP).read("task:r1"))
    assert head.content["claimed_by"] == "bot-b" and head.rationale == "claimed by bot-b: onboarding step 2"
    assert _cli(root, "--mothership", "--agent", "bot-b", "--role", "builder", "claim", "task:r2").returncode == 0
    assert run(brain.store(MOTHERSHIP).read("task:r2")).rationale == "claimed by bot-b"
