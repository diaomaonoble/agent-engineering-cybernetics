"""User-installed cybernetics plugin: operator CLI, no permanent model tools."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from . import state


def _setup(parser: argparse.ArgumentParser) -> None:
    sub = parser.add_subparsers(dest="operation", required=True)
    start = sub.add_parser("start", help="Create a draft bound to an existing Hermes session")
    start.add_argument("session_id")
    start.add_argument("--goal", default="")
    for name in ("show", "progress", "completion-check", "recover", "cancel-wakes"):
        view = sub.add_parser(name)
        view.add_argument("project_id")
    checkpoint = sub.add_parser("checkpoint", help="Persist main/side branches and acceptance from a JSON file")
    checkpoint.add_argument("project_id")
    checkpoint.add_argument("--file", required=True)
    checkpoint.add_argument("--expected-version", required=True, type=int)
    checkpoint.add_argument("--note", required=True)
    renew = sub.add_parser("renew", help="Explicitly confirmed new window, same project/question budget")
    renew.add_argument("project_id")
    renew.add_argument("--charter", required=True)
    renew.add_argument("--expected-version", required=True, type=int)
    wake = sub.add_parser("wake", help="Explicitly create/read back a finite native same-session wake")
    wake.add_argument("project_id")
    wake.add_argument("--minutes", default=10, type=int)
    for action in ("confirm", "pause", "resume", "block", "complete", "cancel"):
        p = sub.add_parser(action)
        p.add_argument("project_id")
        p.add_argument("--expected-version", type=int)
        if action == "confirm":
            p.add_argument("--charter", required=True, help="Confirmed project charter/main branches")
    question = sub.add_parser("question")
    question.add_argument("project_id")
    question.add_argument("body")
    answer = sub.add_parser("answer")
    answer.add_argument("project_id")
    answer.add_argument("question_id")
    answer.add_argument("answer")
    evidence = sub.add_parser("record-evidence", help="Register an artifact for a blackboard branch; does not mark it verified")
    evidence.add_argument("project_id")
    evidence.add_argument("branch_id")
    evidence.add_argument("--artifact", dest="artifact_path", required=True)
    evidence.add_argument("--producer", required=True)
    evidence.add_argument("--summary", required=True)
    evidence.add_argument("--expected-version", type=int)
    verify = sub.add_parser("verify-evidence", help="Read back artifact plus a separate independent review report")
    verify.add_argument("project_id")
    verify.add_argument("evidence_id")
    verify.add_argument("--verifier", required=True)
    verify.add_argument("--report", dest="report_path", required=True)
    verify.add_argument("--summary", required=True)
    verify.add_argument("--expected-version", type=int)


def _run(args: argparse.Namespace) -> int:
    try:
        op = args.operation
        if op == "start":
            result = state.create(args.session_id, args.goal)
        elif op in {"show", "progress", "completion-check", "recover", "cancel-wakes"}:
            fn = {"show": state.get, "progress": state.progress, "completion-check": state.completion_check,
                  "recover": state.recover, "cancel-wakes": state.cancel_wakes}[op]
            result = fn(args.project_id)
        elif op == "checkpoint":
            board = json.loads(Path(args.file).read_text(encoding="utf-8-sig"))
            result = state.checkpoint(args.project_id, board, expected_version=args.expected_version, note=args.note)
        elif op == "renew":
            result = state.renew(args.project_id, charter=args.charter, expected_version=args.expected_version)
        elif op == "wake":
            result = state.ensure_wake(args.project_id, minutes=args.minutes)
        elif op in {"confirm", "pause", "resume", "block", "complete", "cancel"}:
            target = {"confirm": "running", "pause": "paused", "resume": "running", "block": "blocked", "complete": "completed", "cancel": "cancelled"}[op]
            result = state.transition(args.project_id, target, charter=getattr(args, "charter", ""),
                                      expected_version=args.expected_version)
        elif op == "question":
            result = state.add_question(args.project_id, args.body)
        elif op == "record-evidence":
            result = state.record_evidence(args.project_id, args.branch_id,
                                           artifact_path=args.artifact_path, producer=args.producer,
                                           summary=args.summary, expected_version=args.expected_version)
        elif op == "verify-evidence":
            result = state.verify_evidence(args.project_id, args.evidence_id, verifier=args.verifier,
                                           report_path=args.report_path, summary=args.summary,
                                           expected_version=args.expected_version)
        else:
            result = state.answer_question(args.project_id, args.question_id, args.answer)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except (state.StateError, OSError, json.JSONDecodeError) as exc:
        print(f"操作被拒绝：{exc}")
        raise SystemExit(2) from exc


def register(ctx) -> None:
    ctx.register_cli_command(
        name="cybernetics", help="Manage Agent engineering cybernetics projects",
        setup_fn=_setup, handler_fn=_run,
    )
