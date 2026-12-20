"""Command line: validate, query, evaluate, maintain, approve, serve."""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path

from . import demo_data
from .evaluate import run_golden
from .loader import load_ontology, validate_ontology
from .models import Caller
from .service import OntologyService
from .store import Store


def _caller(args) -> Caller:
    attrs = {"region": args.region} if getattr(args, "region", None) else {}
    return Caller(role=args.role, agent_id=getattr(args, "agent", None), user=getattr(args, "user", None),
                  attrs=attrs)


def _service(args) -> OntologyService:
    today = date.fromisoformat(args.today) if getattr(args, "today", None) else None
    return OntologyService(args.ontology, args.db, store=Store(args.ops),
                           connectors=demo_data.connectors(args.db), today=today)


def _print(obj) -> None:
    print(json.dumps(obj, indent=2, default=str))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="agent-ontology", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    def common(p, db=True):
        p.add_argument("--ontology", default="ontology")
        if db:
            p.add_argument("--db", default="demo/source.db")
            p.add_argument("--ops", default="demo/ops.db")

    def who(p):
        p.add_argument("--role", default="analyst")
        p.add_argument("--region")
        p.add_argument("--agent", help="agent id; omit when a person is calling")
        p.add_argument("--user")

    p = sub.add_parser("seed-demo", help="create the demo sales database")
    p.add_argument("--db", default="demo/source.db")

    p = sub.add_parser("validate", help="static checks on the ontology files")
    common(p, db=False)

    for name in ("query", "explain"):
        p = sub.add_parser(name, help=f"{name} a structured request (JSON)")
        common(p); who(p)
        p.add_argument("--today")
        p.add_argument("request")

    p = sub.add_parser("describe", help="describe one object as a caller sees it")
    common(p); who(p)
    p.add_argument("name")

    p = sub.add_parser("eval", help="score the ontology on the golden set")
    common(p)
    p.add_argument("--golden", default="eval/golden.yaml")
    p.add_argument("--today", default=demo_data.DEMO_TODAY.isoformat())
    p.add_argument("--baseline", help="ontology folder to compare against, e.g. a checkout of main")
    p.add_argument("--min-accuracy", type=float, default=0.0)

    p = sub.add_parser("maintain", help="run the maintenance pipeline once")
    common(p)
    p.add_argument("--query-log", help="file of SQL statements from query history")
    p.add_argument("--out", default="proposals")
    p.add_argument("--llm", action="store_true", help="draft descriptions with the Anthropic API")

    p = sub.add_parser("approve", help="approve or reject a pending action, as a person")
    common(p); who(p)
    p.add_argument("approval_id", type=int)
    p.add_argument("--reject", action="store_true")

    p = sub.add_parser("serve", help="start the MCP server on stdio")
    common(p)

    args = parser.parse_args(argv)

    if args.command == "seed-demo":
        print(f"Created {demo_data.seed(args.db)}")
        return 0

    if args.command == "validate":
        problems = validate_ontology(args.ontology)
        for problem in problems:
            print(f"ERROR {problem}")
        if not problems:
            served = load_ontology(args.ontology)
            print(f"OK  {len(served.objects)} objects, {len(served.functions)} functions, "
                  f"{len(served.actions)} actions, {len(served.policies)} policies served "
                  f"(version {served.version})")
        return 1 if problems else 0

    if args.command in ("query", "explain"):
        service = _service(args)
        result = getattr(service, args.command)(_caller(args), json.loads(args.request))
        _print(result)
        return 1 if "error" in result else 0

    if args.command == "describe":
        result = _service(args).describe_object(_caller(args), args.name)
        _print(result)
        return 1 if "error" in result else 0

    if args.command == "eval":
        score = run_golden(_service(args), args.db, args.golden)
        for r in score["results"]:
            print(f"{'PASS' if r['passed'] else 'FAIL'}  {r['id']}" + (f"  ({r['reason']})" if r["reason"] else ""))
        print(f"accuracy {score['accuracy']:.0%} ({score['passed']}/{score['total']})")
        floor = args.min_accuracy
        if args.baseline:
            args.ontology = args.baseline
            base = run_golden(_service(args), args.db, args.golden)
            print(f"baseline {base['accuracy']:.0%} ({base['passed']}/{base['total']})")
            floor = max(floor, base["accuracy"])
        if score["accuracy"] < floor:
            print(f"BLOCKED accuracy is below {floor:.0%}")
            return 1
        return 0

    if args.command == "maintain":
        from .maintain.pipeline import run_once
        from .maintain.worker import HeuristicDrafter, LLMDrafter, anthropic_complete
        drafter = LLMDrafter(anthropic_complete()) if args.llm else HeuristicDrafter()
        log = Path(args.query_log).read_text() if args.query_log else ""
        report = run_once(args.db, args.ontology, Store(args.ops), drafter, log, args.out)
        print(f"proposed {len(report['proposed'])}, dropped by checks {len(report['failed_checks'])}, "
              f"skipped {len(report['skipped'])}, reported problems {len(report['needs_person'])}")
        print(f"Review {Path(args.out) / 'PR_BODY.md'}")
        return 0

    if args.command == "approve":
        result = _service(args).approve_action(_caller(args), args.approval_id, approve=not args.reject)
        _print(result)
        return 1 if "error" in result else 0

    if args.command == "serve":
        from .mcp_server import build_server
        build_server(args.ontology, args.db, args.ops, demo_data.connectors(args.db)).run()
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
