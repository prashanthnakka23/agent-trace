#!/usr/bin/env python3
"""Score a fleet of agent traces.

    python trace/cli.py --traces data/fleet.jsonl

Exit codes, because this is meant to run in CI against a recorded fleet:

    0  defect rate within budget
    1  defect rate over budget
    2  could not run

    --max-defect-rate  fail above this share of traces with a defect (default 0.10)
    --mode             strict (default) or volatile; see --help-modes
    --metrics PATH     Prometheus textfile
    --trace ID         full step-by-step for one trace
    --json
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from detect import step_baseline
from schema import BadTrace, load
from score import finished_baseline, summarise

BOLD, DIM, RESET = "\033[1m", "\033[2m", "\033[0m"
RED, YEL, GRN = "\033[31m", "\033[33m", "\033[32m"

MODES = """
strict (default)
    Two calls are the same call only if their arguments hash identically.
    Pagination is safe. A loop whose arguments carry an incrementing retry
    counter is invisible.

volatile
    Strips page, cursor, offset, attempt, timestamp and similar before
    hashing. Catches that loop. Reports legitimate paginated reads as loops.

Neither is correct and the repository ships strict. The eval measures both and
prints what each one costs. Pick per agent, not per fleet: an agent that never
paginates should run volatile.

The choice is made by whatever emits the trace, not here. Stripping needs the
raw arguments, and those are gone by the time a trace file is written - which is
the point of hashing them. Emit both keys at source; it is one extra hash.
"""


def rekey(traces, mode):
    if mode == "strict":
        return traces
    missing = 0
    for t in traces:
        for s in t.steps:
            vk = (s.meta or {}).get("vkey")
            if vk:
                s.args_key = vk
            elif s.kind == "tool":
                missing += 1
    if missing:
        print(f"warning: {missing} steps carry no volatile key and were left "
              f"strict. The emitter has to produce it; it cannot be recovered "
              f"from the hash.", file=sys.stderr)
    return traces


def render(s, verdicts, traces, color):
    def p(x, c):
        return f"{c}{x}{RESET}" if color else x

    defective = [v for v in verdicts if v.defects]
    warned = [v for v in verdicts if v.warnings and not v.defects]
    base_caught = sum(1 for t in traces if not finished_baseline(t))

    o = ["", p("  AGENT TRACE", BOLD),
         p(f"  {s.traces} traces · {s.succeeded} succeeded · "
           f"{len(defective)} with a defective trajectory", DIM), ""]

    o.append(f"  success rate             {s.success_rate:>7.1%}")
    o.append(f"  clean trajectory rate    {s.clean_rate:>7.1%}")
    o.append("")
    o.append(p("  cost", BOLD))
    o.append("")
    o.append(f"    per run                ${s.total_cost / max(s.traces, 1):>8.4f}   "
             f"{p('what a per-call dashboard reports', DIM)}")
    o.append(f"    per successful task    ${s.cost_per_successful_task:>8.4f}   "
             f"{p('what an answer actually costs', DIM)}")
    o.append(f"    spent on failed runs    {s.wasted_share:>8.1%}")
    o.append("")

    o.append(p("  findings", BOLD))
    o.append("")
    if not s.by_check:
        o.append(p("    none", GRN))
    for check, n in sorted(s.by_check.items(), key=lambda kv: -kv[1]):
        tone = RED if check in {"loop", "thrash"} else YEL
        o.append(f"    {p(check, tone):<28} {n:>5} finding(s)")
    o.append(p("    findings, not traces: one trajectory can trip several "
               "checks, and a thrash is usually a loop as well", DIM))
    o.append("")

    o.append(p("  by task class", BOLD))
    o.append("")
    for name, c in sorted(s.by_class.items(), key=lambda kv: -kv[1]["cost"]):
        o.append(f"    {name:<14} {c['n']:>5} runs   "
                 f"{c['steps'] / max(c['n'], 1):>5.1f} steps avg   "
                 f"${c['cost']:>8.4f}")
    o.append("")

    o.append(p("  against the signal most dashboards use", BOLD))
    o.append("")
    o.append(f"    did-it-finish flags    {base_caught:>5} of {s.traces} traces")
    o.append(f"    trajectory flags       {len(defective):>5} defective, "
             f"{len(warned)} warned")
    o.append(p("    a run that loops thirty times and then answers is a pass "
               "for the first and a defect for the second", DIM))
    o.append("")
    return "\n".join(o)


def render_one(traces, trace_id, baseline, color):
    t = next((x for x in traces if x.trace_id == trace_id), None)
    if t is None:
        return f"no trace {trace_id!r}"
    from detect import run_all
    findings = run_all(t, baseline)
    flagged = {i for f in findings for i in f.steps}
    o = ["", f"  {t.trace_id}  [{t.task_class}]  "
             f"{'succeeded' if t.succeeded else 'FAILED'}", ""]
    for s in t.steps:
        mark = "!" if s.index in flagged else " "
        if s.kind == "final":
            o.append(f"  {mark} {s.index:>3}  final answer")
            continue
        used = {True: "used", False: "unused", None: "?"}[s.used_in_answer]
        o.append(f"  {mark} {s.index:>3}  {s.tool:<12} {s.args_key[:10]}  "
                 f"{s.outcome:<8} {used:<6} "
                 f"{s.input_tokens + s.output_tokens:>6} tok")
    o.append("")
    for f in findings:
        o.append(f"  {f.severity.upper():<7} {f.check}: {f.detail}")
    o.append("")
    return "\n".join(o)


def write_metrics(path, s, verdicts, traces):
    defective = sum(1 for v in verdicts if v.defects)
    base = sum(1 for t in traces if not finished_baseline(t))
    lines = [
        "# HELP agent_trace_traces Traces scored in the last run.",
        "# TYPE agent_trace_traces gauge",
        f"agent_trace_traces {s.traces}",
        "# HELP agent_trace_success_rate Share of runs that produced an",
        "# acceptable answer.",
        "# TYPE agent_trace_success_rate gauge",
        f"agent_trace_success_rate {s.success_rate:.6f}",
        "# HELP agent_trace_defect_rate Share of runs with a defective",
        "# trajectory. Rises before the success rate falls, which is the",
        "# reason to watch it.",
        "# TYPE agent_trace_defect_rate gauge",
        f"agent_trace_defect_rate {defective / max(s.traces, 1):.6f}",
        "# HELP agent_trace_finished_rate Share of runs that reached a final",
        "# answer. The baseline signal, exported so the gap is visible.",
        "# TYPE agent_trace_finished_rate gauge",
        f"agent_trace_finished_rate {1 - base / max(s.traces, 1):.6f}",
        "# HELP agent_trace_cost_per_successful_task_usd Total spend over",
        "# tasks that worked. Failed runs are in the numerator; they were",
        "# paid for.",
        "# TYPE agent_trace_cost_per_successful_task_usd gauge",
        f"agent_trace_cost_per_successful_task_usd "
        f"{s.cost_per_successful_task:.6f}",
        "# HELP agent_trace_findings Findings by check.",
        "# TYPE agent_trace_findings gauge",
    ]
    for check, n in s.by_check.items():
        lines.append(f'agent_trace_findings{{check="{check}"}} {n}')
    for name, c in s.by_class.items():
        lines.append(f'agent_trace_steps_mean{{task_class="{name}"}} '
                     f'{c["steps"] / max(c["n"], 1):.4f}')
    lines += [
        "# HELP agent_trace_last_run_timestamp_seconds When this file was",
        "# written. Alert on its age; a stale textfile reports a healthy fleet.",
        "# TYPE agent_trace_last_run_timestamp_seconds gauge",
        f"agent_trace_last_run_timestamp_seconds {time.time():.0f}",
    ]
    Path(path).write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> int:
    ap = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--traces", required=True)
    ap.add_argument("--mode", default="strict", choices=["strict", "volatile"])
    ap.add_argument("--max-defect-rate", type=float, default=0.10)
    ap.add_argument("--metrics")
    ap.add_argument("--trace")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--no-color", action="store_true")
    ap.add_argument("--help-modes", action="store_true")
    args = ap.parse_args()

    if args.help_modes:
        print(MODES)
        return 0

    try:
        traces = load(args.traces)
    except (OSError, BadTrace) as exc:
        print(f"trace error: {exc}", file=sys.stderr)
        return 2

    traces = rekey(traces, args.mode)
    baseline = step_baseline(traces)
    s, verdicts = summarise(traces, baseline)
    color = not args.no_color and sys.stdout.isatty()

    if args.trace:
        print(render_one(traces, args.trace, baseline, color))
        return 0

    defective = sum(1 for v in verdicts if v.defects)
    rate = defective / max(s.traces, 1)

    if args.json:
        print(json.dumps({
            "traces": s.traces,
            "success_rate": round(s.success_rate, 4),
            "clean_rate": round(s.clean_rate, 4),
            "defect_rate": round(rate, 4),
            "cost_per_successful_task": round(s.cost_per_successful_task, 6),
            "wasted_share": round(s.wasted_share, 4),
            "by_check": s.by_check,
            "mode": args.mode,
        }, indent=2))
    else:
        print(render(s, verdicts, traces, color))

    if args.metrics:
        write_metrics(args.metrics, s, verdicts, traces)

    if rate > args.max_defect_rate:
        print(f"  FAIL defect rate {rate:.1%} over budget "
              f"{args.max_defect_rate:.1%}",
              file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
