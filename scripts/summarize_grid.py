"""Summarise experiment-grid runs: one row per run, then means per (repo, memory, context).

Usage (from the repo root):
    python scripts/summarize_grid.py [runs_dir ...]      # default: runs/grid

Each runs_dir holds run folders named the way run.py names them, e.g.
    webpack-sources__M2-C2-R1__run-3__repair-context-on/
Folders whose label is not `run-<N>` are skipped. Only result.json and
trace.jsonl are read, so a folder of copied results from another machine
works too. Nothing is modified.

Columns: full = runs where every file was accepted; accepted / first-pass /
repairs / input k are mean±sd over runs; rejected counts files by basename.
"""
import glob
import json
import os
import re
import statistics as st
import sys
from collections import Counter, defaultdict

NAME = re.compile(r"^(?P<repo>[^_]+(?:-[^_]+)*)__(?P<mem>M\d)-(?P<ctx>C\d)-(?P<rep>R\d)__(?P<label>run-\d+)")


def load(run_dir):
    m = NAME.match(os.path.basename(run_dir))
    path = os.path.join(run_dir, "result.json")
    if not m or not os.path.exists(path):
        return None
    with open(path) as fh:
        r = json.load(fh)
    s = r["summary"]
    retries = recalls = 0
    trace = os.path.join(run_dir, "trace.jsonl")
    if os.path.exists(trace):
        with open(trace) as fh:
            for line in fh:
                e = json.loads(line)
                if e.get("event") == "model_retry":
                    retries += 1
                elif e.get("event") == "memory_recalled" and e.get("records"):
                    recalls += 1
    rejected = [f["rel_path"] for f in r.get("files", []) if f.get("status") == "rejected"]
    return {
        **m.groupdict(),
        "total": s["files_total"], "accepted": s["files_accepted"],
        "first_pass": s["first_pass_clean"], "repairs": s["repair_iterations"],
        "final_repairs": s.get("final_repair_iterations", 0),
        "ok": bool(s["final_compile_ok"] and s["tests_ok"]),
        "full": s["files_accepted"] == s["files_total"],
        "input_k": s["input_tokens"] / 1000, "cost": s["estimated_api_cost_usd"],
        "minutes": s["total_wall_seconds"] / 60, "retries": retries,
        "recalls": recalls, "rejected": rejected,
    }


def mean_sd(values):
    if not values:
        return "-"
    m = st.mean(values)
    return f"{m:.1f}±{st.stdev(values):.1f}" if len(values) > 1 else f"{m:.1f}"


def main(dirs):
    rows = [row for d in dirs for p in sorted(glob.glob(os.path.join(d, "*")))
            if (row := load(p))]
    print("## Runs")
    for r in rows:
        print(f"{r['repo']:16} {r['mem']}-{r['ctx']} {r['label']:6} acc {r['accepted']}/{r['total']}"
              f" fp {r['first_pass']:2} rep {r['repairs']:2} frep {r['final_repairs']}"
              f" ok {'T' if r['ok'] else 'F'} in {r['input_k']:.0f}k ${r['cost']:.3f}"
              f" {r['minutes']:.0f}m retries {r['retries']} recalls {r['recalls']} rej {r['rejected']}")
    groups = defaultdict(list)
    for r in rows:
        groups[(r["repo"], r["mem"], r["ctx"])].append(r)
    print("\n## Means (mean±sd over runs)")
    print("| repo | config | n | full | accepted | first-pass | repairs | input k | cost $ | rejected (count) |")
    print("|---|---|---|---|---|---|---|---|---|---|")
    for (repo, mem, ctx), rs in sorted(groups.items()):
        rej = Counter(f.split("/")[-1] for r in rs for f in r["rejected"])
        print(f"| {repo} | {mem}-{ctx} | {len(rs)} | {sum(r['full'] for r in rs)}/{len(rs)}"
              f" | {mean_sd([r['accepted'] for r in rs])} | {mean_sd([r['first_pass'] for r in rs])}"
              f" | {mean_sd([r['repairs'] for r in rs])} | {mean_sd([r['input_k'] for r in rs])}"
              f" | {st.mean(r['cost'] for r in rs):.3f} | {dict(rej) or '-'} |")
    print(f"\nTotal cost ${sum(r['cost'] for r in rows):.2f}, retries {sum(r['retries'] for r in rows)},"
          f" runs {len(rows)}")


if __name__ == "__main__":
    main(sys.argv[1:] or ["runs/grid"])
