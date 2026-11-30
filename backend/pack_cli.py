#!/usr/bin/env python3
"""
`pack` -- the Pack Hunting CLI every bot runs from its own Shell.

Bots coordinate ONLY through the stores this CLI reads and writes (ADR-0005,
ADR-0006): no messaging, no MCP, no API calls between bots.

  pack [--root DIR] (--company SLUG | --mothership) --agent BOT [--role ROLE] [--json] <command> ...

Commands
  status                         health of the selected store (+ registry summary)
  whoami                         your bot's companies and roles
  deposit  --kind K --key KEY --rationale WHY (--text T | --content JSON) [--confidence C]
           [--parents k@v,...] [--expected-version N] [--title T] [--sources s1,s2]
  read KEY | history KEY         latest version | every version
  query    [--kind K ...] [--prefix P] [--round N] [--all-versions]
  task-add TITLE --key KEY --rationale WHY [--directive D] [--for-role builder] [--targets a,b|*] [--acceptance A]
  tasks    [--all]               pending tasks (mothership: those targeted at --for-company too)
  claim KEY [--rationale WHY]    exactly one claimant wins; losers exit 3
  complete KEY --status done|failed --rationale WHY [--result-key K]
  critique KEY --score S --rationale WHY [--verdict pass|fail] [--issues "a;b"]
  promote KEY [--up]             spoke vault; --up also to mothership commons (clearance enforced)
  sync                           pull commons + list hub tasks for this company
  recall QUERY [--limit N]       search this scope's vault (spoke: own + commons mirror)
  conflicts [--all]

Exit codes: 0 ok, 1 error, 2 usage, 3 conflict/lost claim, 4 not found,
5 permission/scope refused, 6 promotion refused.
Env: PACK_BRAIN_HOME (default /home/box/shared/brain), PACK_AGENT, PACK_COMPANY.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from contracts.stigmergy_contracts import (  # noqa: E402
    AgentRole, ArtifactKind, ArtifactRecord, StoreQuery, TaskStatus, WriteOutcome, WriteRequest,
)
from orchestrators.stigmergy.hub import MOTHERSHIP, Brain, RegistryError  # noqa: E402

EXIT_OK, EXIT_ERR, EXIT_USAGE, EXIT_CONFLICT, EXIT_NOTFOUND, EXIT_PERM, EXIT_REFUSED = 0, 1, 2, 3, 4, 5, 6


def _rec(r: ArtifactRecord) -> dict:
    return r.model_dump(mode="json")


def _print(args, obj, human: str = "") -> None:
    if args.json or not human:
        print(json.dumps(obj, indent=2, default=str, ensure_ascii=False))
    else:
        print(human)


def _line(r: ArtifactRecord) -> str:
    title = r.content.get("title") or r.content.get("directive") or r.content.get("text", "")
    status = f" [{r.content['status']}]" if "status" in r.content else ""
    conf = f" conf={r.confidence:.2f}" if r.confidence is not None else ""
    return f"{r.key}@{r.version} {r.kind.value}{status}{conf} by {r.agent_id}: {str(title)[:90]}"


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="pack", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--root", default=os.environ.get("PACK_BRAIN_HOME", "/home/box/shared/brain"))
    scope = p.add_mutually_exclusive_group()
    scope.add_argument("--company", default=os.environ.get("PACK_COMPANY"))
    scope.add_argument("--mothership", action="store_true")
    p.add_argument("--agent", default=os.environ.get("PACK_AGENT"))
    p.add_argument("--role", help="defaults to your bot's first registered role")
    p.add_argument("--json", action="store_true")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status"); sub.add_parser("whoami")
    d = sub.add_parser("deposit")
    d.add_argument("--kind", required=True, choices=[k.value for k in ArtifactKind])
    d.add_argument("--key", required=True); d.add_argument("--rationale", required=True)
    d.add_argument("--text"); d.add_argument("--content"); d.add_argument("--title")
    d.add_argument("--sources", help="comma-separated source refs")
    d.add_argument("--confidence", type=float); d.add_argument("--parents", default="")
    d.add_argument("--expected-version", type=int); d.add_argument("--round", type=int, default=0)
    for name in ("read", "history"):
        sub.add_parser(name).add_argument("key")
    q = sub.add_parser("query")
    q.add_argument("--kind", action="append", choices=[k.value for k in ArtifactKind])
    q.add_argument("--prefix"); q.add_argument("--round", type=int); q.add_argument("--all-versions", action="store_true")
    t = sub.add_parser("task-add")
    t.add_argument("title"); t.add_argument("--key", required=True); t.add_argument("--rationale", required=True)
    t.add_argument("--directive"); t.add_argument("--for-role", default="builder", choices=[r.value for r in AgentRole])
    t.add_argument("--targets", default="", help="mothership: company slugs, comma-separated, or *")
    t.add_argument("--acceptance", default=""); t.add_argument("--inputs", default="", help="comma-separated keys")
    t.add_argument("--round", type=int, default=0)
    ts = sub.add_parser("tasks"); ts.add_argument("--all", action="store_true"); ts.add_argument("--for-company")
    cl = sub.add_parser("claim")
    cl.add_argument("key"); cl.add_argument("--rationale", help="optional: why you are taking this task (recorded on the claim)")
    c = sub.add_parser("complete")
    c.add_argument("key"); c.add_argument("--status", required=True, choices=["done", "failed"])
    c.add_argument("--rationale", required=True); c.add_argument("--result-key")
    cr = sub.add_parser("critique")
    cr.add_argument("key"); cr.add_argument("--score", type=float, required=True); cr.add_argument("--rationale", required=True)
    cr.add_argument("--verdict", default="pass", choices=["pass", "fail"]); cr.add_argument("--issues", default="")
    pr = sub.add_parser("promote"); pr.add_argument("key"); pr.add_argument("--up", action="store_true")
    sub.add_parser("sync")
    rc = sub.add_parser("recall"); rc.add_argument("query"); rc.add_argument("--limit", type=int, default=5)
    sub.add_parser("conflicts").add_argument("--all", action="store_true")
    return p


async def main_async(args) -> int:
    brain = Brain(args.root)
    reg = brain.registry
    if args.cmd == "status" and not args.agent:
        scopes = {s: brain.store(s).status() for s in [MOTHERSHIP] + [c for c in reg.companies if (brain.root / "companies" / c / "store").exists()]}
        _print(args, {"root": str(brain.root), "stores": scopes,
                      "bots": {b: v.get("status") for b, v in reg.bots.items()}},
               "\n".join(f"{s}: {st.get('backend')} keys={st.get('keys')} durable={st.get('durable')}" for s, st in scopes.items()))
        return EXIT_OK
    if not args.agent:
        print("pack: --agent (or PACK_AGENT) is required: your bot id from registry.json", file=sys.stderr)
        return EXIT_USAGE
    bot = reg.bot(args.agent)
    if args.cmd == "whoami":
        _print(args, {"agent": args.agent, **bot})
        return EXIT_OK
    scope = MOTHERSHIP if args.mothership else (args.company or (bot.get("companies") or [None])[0])
    if not scope:
        print("pack: choose --company SLUG or --mothership", file=sys.stderr)
        return EXIT_USAGE
    role = AgentRole(args.role or bot["roles"][0])

    if args.cmd == "promote":
        res = await brain.promote(scope, args.key, args.agent, up=args.up)
        _print(args, res, ("promoted " if res["cleared"] else "REFUSED ") + f"{args.key}@{res['version']}"
               + ("" if res["cleared"] else "\n  - " + "\n  - ".join(res["reasons"]))
               + (f"\n  note: {res.get('note')}" if res.get("note") else "")
               + (f"\n  mothership: {res.get('mothership_key')}@{res.get('mothership_version')}" if res.get("mothership_key") else ""))
        return EXIT_OK if res["cleared"] else EXIT_REFUSED
    if args.cmd == "sync":
        if scope == MOTHERSHIP:
            print("pack: sync runs from a company spoke", file=sys.stderr)
            return EXIT_USAGE
        res = await brain.sync(scope, args.agent)
        _print(args, res, f"commons: {res['commons_seen']} artifact(s), {res['mirrored']} newly mirrored\n"
               + "open hub tasks for you:\n" + ("\n".join(f"  {t['key']}@{t['version']}: {t['title']}" for t in res["open_tasks"]) or "  (none)"))
        return EXIT_OK
    if args.cmd == "recall":
        reg.check(args.agent, scope, role)
        notes = brain.recall(scope, args.query, limit=args.limit)
        _print(args, [n.__dict__ for n in notes],
               "\n".join(f"{n.score:.2f}  {n.path}  ({n.meta.get('confidence', '-')})\n      {n.snippet[:160]}" for n in notes) or "(no matching notes)")
        return EXIT_OK

    view = brain.view(args.agent, role, scope)
    if args.cmd == "status":
        _print(args, {"scope": scope, "role": role.value, **view.store.status()})
        return EXIT_OK
    if args.cmd in ("read", "history"):
        recs = await view.history(args.key) if args.cmd == "history" else [r for r in [await view.read(args.key)] if r]
        if not recs:
            print(f"pack: {args.key} not found in {scope}", file=sys.stderr)
            return EXIT_NOTFOUND
        _print(args, [_rec(r) for r in recs] if args.cmd == "history" else _rec(recs[0]))
        return EXIT_OK
    if args.cmd == "query":
        kinds = tuple(ArtifactKind(k) for k in args.kind) if args.kind else None
        recs = await view.query(StoreQuery(kinds=kinds, key_prefix=args.prefix, round_eq=args.round, only_latest=not args.all_versions))
        _print(args, [_rec(r) for r in recs], "\n".join(_line(r) for r in recs) or "(nothing)")
        return EXIT_OK
    if args.cmd == "conflicts":
        cs = await view.store.conflicts(unresolved_only=not args.all)
        _print(args, [c.model_dump(mode="json") for c in cs])
        return EXIT_OK
    if args.cmd == "tasks":
        recs = await view.query(StoreQuery(kinds=(ArtifactKind.TASK,)))
        target = args.for_company
        recs = [r for r in recs if (args.all or r.content.get("status") == "pending")
                and (not target or target in r.content.get("target_companies", []) or "*" in r.content.get("target_companies", []))]
        _print(args, [_rec(r) for r in recs], "\n".join(_line(r) for r in recs) or "(no tasks)")
        return EXIT_OK

    # ---- writes ----
    if args.cmd == "deposit":
        content = json.loads(args.content) if args.content else {}
        if args.text: content["text"] = args.text
        if args.title: content["title"] = args.title
        if args.sources: content["sources"] = [s.strip() for s in args.sources.split(",") if s.strip()]
        req = WriteRequest(key=args.key, kind=ArtifactKind(args.kind), role=role, agent_id=args.agent, content=content,
                           rationale=args.rationale, round=args.round, confidence=args.confidence,
                           parent_versions=tuple(p for p in args.parents.split(",") if p), expected_version=args.expected_version)
        return _report_write(args, await view.write(req, on_conflict="deposit"))
    if args.cmd == "task-add":
        content = {"title": args.title, "directive": args.directive or args.title, "target_role": args.for_role,
                   "round": args.round, "status": TaskStatus.PENDING.value, "input_keys": [k for k in args.inputs.split(",") if k],
                   "result_key": None, "claimed_by": None, "acceptance": args.acceptance,
                   "target_companies": [t.strip() for t in args.targets.split(",") if t.strip()] if args.targets else ([scope] if scope != MOTHERSHIP else ["*"])}
        req = WriteRequest(key=args.key, kind=ArtifactKind.TASK, role=role, agent_id=args.agent, content=content,
                           rationale=args.rationale, round=args.round, expected_version=0)
        return _report_write(args, await view.write(req, on_conflict="deposit"))
    if args.cmd in ("claim", "complete"):
        head = await view.read(args.key)
        if head is None or head.kind != ArtifactKind.TASK:
            print(f"pack: no task {args.key} in {scope}", file=sys.stderr)
            return EXIT_NOTFOUND
        if args.cmd == "claim":
            if head.content.get("status") != "pending":
                print(f"pack: {args.key} is {head.content.get('status')} by {head.content.get('claimed_by')}", file=sys.stderr)
                return EXIT_CONFLICT
            why = f"claimed by {args.agent}" + (f": {args.rationale.strip()}" if args.rationale and args.rationale.strip() else "")
            content = {**head.content, "status": "claimed", "claimed_by": args.agent}
        else:
            if head.content.get("claimed_by") != args.agent:
                print(f"pack: {args.key} is claimed by {head.content.get('claimed_by')}, not you", file=sys.stderr)
                return EXIT_PERM
            content, why = {**head.content, "status": args.status, "result_key": args.result_key}, args.rationale
        req = WriteRequest(key=args.key, kind=ArtifactKind.TASK, role=role, agent_id=args.agent, content=content,
                           rationale=why, round=head.round, parent_versions=(head.versioned_key,), expected_version=head.version)
        return _report_write(args, await view.write(req, on_conflict="deposit"))
    if args.cmd == "critique":
        target = await view.read(args.key)
        if target is None:
            print(f"pack: {args.key} not found in {scope}", file=sys.stderr)
            return EXIT_NOTFOUND
        req = WriteRequest(key=f"critique:{args.key}:{args.agent}", kind=ArtifactKind.CRITIQUE, role=role, agent_id=args.agent,
                           content={"target": args.key, "target_version": target.version, "verdict": args.verdict,
                                    "issues": [i.strip() for i in args.issues.split(";") if i.strip()]},
                           confidence=args.score, rationale=args.rationale, parent_versions=(target.versioned_key,))
        return _report_write(args, await view.write(req))
    print(f"pack: unknown command {args.cmd}", file=sys.stderr)
    return EXIT_USAGE


def _report_write(args, res) -> int:
    if res.outcome == WriteOutcome.CONFLICT:
        _print(args, res.model_dump(mode="json"),
               f"CONFLICT on {res.conflict.key}: you expected v{res.conflict.expected_version}, head is v{res.conflict.actual_version}. Re-read and retry.")
        return EXIT_CONFLICT
    _print(args, res.model_dump(mode="json"), f"{res.outcome.value}: {res.record.key}@{res.record.version}" + (f" ({res.note})" if res.note else ""))
    return EXIT_OK


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return asyncio.run(main_async(args))
    except (RegistryError, PermissionError) as e:
        print(f"pack: {e}", file=sys.stderr)
        return EXIT_PERM
    except KeyError as e:
        print(f"pack: not found: {e}", file=sys.stderr)
        return EXIT_NOTFOUND
    except (ValueError, json.JSONDecodeError) as e:
        print(f"pack: invalid input: {e}", file=sys.stderr)
        return EXIT_USAGE


if __name__ == "__main__":
    sys.exit(main())
