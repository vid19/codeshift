#!/usr/bin/env python3
"""CodeShift runner.

    python run.py --config configs/braces.json --memory M0 --context C0 --repair R1

Phase 1 default is the control configuration: M0 + C0 + R1.
Use --provider fake to exercise the whole pipeline with no API key and no cost.
"""
from __future__ import annotations

import argparse
from dataclasses import asdict
import json
import os
import sys
import time

from codeshift.analyzer import analyze
from codeshift.llm import LLMClient
from codeshift.planner import plan_migration
from codeshift.orchestrator import Orchestrator, prepare_working_copy
from codeshift.strategies import build_context, build_memory
from codeshift.trace import Trace
from codeshift.validator import Validator


def main() -> int:
    p = argparse.ArgumentParser(description="CodeShift migration run")
    p.add_argument("--config", required=True, help="repo config JSON")
    p.add_argument("--repo-path", default=None,
                   help="override the repo path in the config")
    p.add_argument("--memory", default="M0", choices=["M0", "M1", "M2", "M3"])
    p.add_argument("--context", default="C0", choices=["C0", "C1", "C2"])
    p.add_argument("--repair", default="R1", choices=["R0", "R1", "R2"])
    p.add_argument("--provider", default="anthropic", choices=["anthropic", "fake"])
    p.add_argument("--model", default="claude-haiku-5-5",
                   help="cheap model while developing; switch for real runs")
    p.add_argument("--planner", choices=["on", "off"], default="off",
                   help="enable the LLM planner (default: analyzer order, no planner calls)")
    p.add_argument("--planner-model", default="claude-haiku-5-5",
                   help="Anthropic planner model, independent of --model")
    p.add_argument("--planner-only", action="store_true",
                   help="save planning artifacts and exit before migration")
    p.add_argument("--max-repairs", type=int, default=2)
    p.add_argument("--context-budget", type=int, default=16000, help="tokens")
    p.add_argument("--checkpoint-every", type=int, default=0,
                   help="run the test suite every N accepted files (0 = only at the end)")
    p.add_argument("--no-strict", action="store_true",
                   help="disable tsc strict mode (smoke testing only)")
    p.add_argument("--runs-dir", default="runs")
    p.add_argument("--seed-label", default="1", help="label to distinguish repeat runs")
    args = p.parse_args()

    with open(args.config) as fh:
        cfg = json.load(fh)

    source_repo = os.path.expanduser(args.repo_path or cfg["path"])
    if not os.path.isdir(source_repo):
        print(f"repo not found: {source_repo}", file=sys.stderr)
        return 2

    tag = f"{cfg['repo']}__{args.memory}-{args.context}-{args.repair}__{args.seed_label}"
    if args.planner == "on":
        tag += "__planner-on"
    if args.planner_only:
        tag += "__planner-only"
    run_dir = os.path.join(args.runs_dir, tag)
    work_dir = os.path.join(run_dir, "work")
    os.makedirs(run_dir, exist_ok=True)

    if not args.planner_only:
        print(f"[{tag}] preparing working copy")
        prepare_working_copy(source_repo, work_dir)

    index = analyze(source_repo if args.planner_only else work_dir, cfg["source_dirs"],
                    cfg.get("extra_files", []), cfg.get("exclude", []))
    print(f"[{tag}] {len(index)} source files; order: {', '.join(index.order)}")

    trace = Trace(os.path.join(run_dir, "trace.jsonl"))
    trace.log("planner_start", mode=args.planner,
              model=args.planner_model if args.planner == "on" else None,
              planner_only=args.planner_only)
    try:
        planning = plan_migration(index, args.planner, args.planner_model)
    except (Exception, SystemExit) as exc:
        failed = getattr(exc, "planner_result", None)
        artifact = {"mode": args.planner, "status": "failed", "error": str(exc)}
        if failed is not None:
            artifact.update(failed.to_dict())
        with open(os.path.join(run_dir, "plan.json"), "w") as fh:
            json.dump(artifact, fh, indent=2)
        trace.log("planner_failed", **artifact)
        trace.close()
        print(f"Planning failed: {exc}", file=sys.stderr)
        return 2
    planner_artifact = planning.to_dict()
    planner_artifact.update(status="ok", planner_only=args.planner_only,
                            analyzer_order=index.order,
                            execution_order=[t.file for t in planning.plan.tasks])
    with open(os.path.join(run_dir, "plan.json"), "w") as fh:
        json.dump(planner_artifact, fh, indent=2)
    trace.log("planner_complete", **planner_artifact)
    if args.planner_only:
        trace.close()
        print(f"[{tag}] plan saved to {run_dir}/plan.json; migration not started")
        return 0

    validator = Validator(work_dir, cfg["source_dirs"], cfg.get("extra_files", []),
                          cfg["test_command"], strict=not args.no_strict)

    pre = validator.test()
    print(f"[{tag}] pre-migration tests: {'pass' if pre.ok else 'FAIL'}")
    if not pre.ok:
        print(f"[{tag}] warning: tests do not pass before migration; "
              f"behaviour preservation cannot be measured", file=sys.stderr)

    orch = Orchestrator(
        work_dir=work_dir, index=index, validator=validator,
        memory=build_memory(args.memory), context=build_context(args.context),
        llm=LLMClient(provider=args.provider, model=args.model),
        trace=trace, repair=args.repair, max_repairs=args.max_repairs,
        context_budget=args.context_budget,
        checkpoint_every=args.checkpoint_every,
        plan=planning.plan,
    )

    t0 = time.time()
    try:
        result = orch.run()
    except RuntimeError as exc:
        trace.log("run_failed", error=str(exc))
        print(str(exc), file=sys.stderr)
        return 2
    finally:
        trace.close()

    summary = result.summary()
    summary["planner"] = planner_artifact
    summary["repo"] = cfg["repo"]
    summary["pre_migration_tests_ok"] = pre.ok
    with open(os.path.join(run_dir, "result.json"), "w") as fh:
        json.dump({"summary": summary,
                   "files": [asdict(o) for o in result.outcomes]},
                  fh, indent=2, default=str)

    print(f"\n=== {tag} ===")
    print(f"  files accepted       {summary['files_accepted']}/{summary['files_total']}")
    print(f"  clean on first pass  {summary['first_pass_clean']}")
    print(f"  repair iterations    {summary['repair_iterations']}")
    tsc_line = "pass" if summary["final_compile_ok"] else f"FAIL ({summary['final_errors']} errors)"
    print(f"  final tsc            {tsc_line}")
    print(f"  tests after          {'pass' if summary['tests_ok'] else 'FAIL'}")
    print(f"  final repair attempts {summary['final_repair_iterations']}")
    print(f"  migration success    {summary['migration_success']}")
    print(f"  LLM calls            {summary['llm_calls']}")
    print(f"  tokens in/out        {summary['input_tokens']:,} / {summary['output_tokens']:,}")
    print(f"  wall time            {time.time() - t0:.1f}s")
    print(f"  artifacts            {run_dir}/")
    return 0 if summary["migration_success"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
