#!/usr/bin/env python3
"""Does trajectory scoring beat "did it finish"?

Three numbers:

    detection          of a known bad trajectory, did the right check fire
    false positives    on a clean or legitimate trace, did anything fire
    baseline           what "did the run produce an answer" scores on the same
                       fleet, run every build rather than described

And one trade, measured in both directions rather than decided quietly: whether
to strip volatile argument fields before deciding two calls are the same call.

    strict    pagination is safe, a loop wearing a retry counter is missed
    volatile  that loop is caught, pagination is reported as a loop

Neither setting is correct. The repository ships strict and says why.

    python eval/cases.py            run and print
    python eval/cases.py --check    enforce invariants and compare to baseline.json
    python eval/cases.py --write    relock eval/baseline.json
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "trace"))
sys.path.insert(0, str(ROOT / "eval"))

from detect import DEFECT, run_all, step_baseline
from score import finished_baseline, summarise
from traces import generate

LOCK = Path(__file__).resolve().parent / "baseline.json"

# label -> the check that should fire for it
EXPECTED = {
    "loop": "loop",
    "retry_loop": "loop",
    "thrash": "thrash",
    "error_churn": "error_churn",
    "unused_work": "unused_work",
    "empty_streak": "empty_streak",
    "step_blowup": "step_blowup",
}

# Labels that are NOT defects. Anything firing at DEFECT severity on these is a
# false positive, and false positives are what get a checker switched off.
LEGITIMATE = {"", "paginate", "recovered"}

BLIND_SPOTS = [
    ("a wrong answer from a tidy trajectory",
     "silent_wrong finishes, uses every result, loops at nothing and takes a "
     "normal number of steps. Its answer is wrong. Both the baseline and this "
     "scorer call it fine, because from the trace it is fine. Answer "
     "correctness needs a grader and a reference; this measures how the agent "
     "got there, and conflating the two leaves you unable to say whether a "
     "regression was the model or the scaffolding."),
    ("pagination versus a loop",
     "identical shape from inside the trace. Distinguishing them needs to know "
     "whether progress was made, which is not in the trace unless the emitter "
     "puts it there. Measured below in both directions."),
    ("whether unused work was wasted",
     "a tool result that did not reach the answer may have been the call that "
     "ruled an option out. used_in_answer is a cost signal, never a correctness "
     "one, and it is a warning for that reason."),
    ("uninstrumented agents",
     "used_in_answer=None is treated as unknown, not as unused. The alternative "
     "reports every team that has not wired it up as burning everything on "
     "nothing, which is how a tool loses its audience in week one."),
]


def rekey(traces, mode: str):
    """Return traces keyed by the chosen hashing mode. Does not mutate."""
    if mode == "strict":
        return traces
    import copy
    out = copy.deepcopy(traces)
    for t in out:
        for s in t.steps:
            vk = (s.meta or {}).get("vkey")
            if vk:
                s.args_key = vk
    return out


def evaluate(traces, baseline: dict, mode: str) -> dict:
    t2 = rekey(traces, mode)
    detected = {k: [0, 0] for k in set(EXPECTED.values())}
    per_label = {}
    fp_traces, fp_findings = 0, 0

    for t in t2:
        findings = run_all(t, baseline)
        names = {f.check for f in findings}
        defect_names = {f.check for f in findings if f.severity == DEFECT}

        if t.label in LEGITIMATE:
            if defect_names:
                fp_traces += 1
                fp_findings += len(defect_names)
            continue

        want = EXPECTED.get(t.label)
        row = per_label.setdefault(t.label, {"n": 0, "hit": 0, "expected": want})
        row["n"] += 1
        if want and want in names:
            row["hit"] += 1
            detected[want][0] += 1
        if want:
            detected[want][1] += 1

    total_n = sum(r["n"] for r in per_label.values())
    total_hit = sum(r["hit"] for r in per_label.values())
    legit = [t for t in t2 if t.label in LEGITIMATE]
    return {
        "mode": mode,
        "detection_rate": round(total_hit / total_n, 4) if total_n else 0.0,
        "detected": total_hit,
        "detectable": total_n,
        "false_positive_traces": fp_traces,
        "legitimate_traces": len(legit),
        "false_positive_rate": round(fp_traces / len(legit), 4) if legit else 0.0,
        "per_label": {k: {"hit": v["hit"], "n": v["n"], "expected": v["expected"]}
                      for k, v in sorted(per_label.items())},
    }


def run() -> dict:
    traces = generate()
    baseline = step_baseline(traces)
    s, _ = summarise(traces, baseline)

    strict = evaluate(traces, baseline, "strict")
    volatile = evaluate(traces, baseline, "volatile")

    # The baseline everyone actually ships: did it finish.
    bad = [t for t in traces if t.label and t.label not in LEGITIMATE]
    base_caught = sum(1 for t in bad if not finished_baseline(t))

    return {
        "traces": len(traces),
        "task_classes": {k: int(v) for k, v in baseline.items()},
        "success_rate": round(s.success_rate, 4),
        "clean_rate": round(s.clean_rate, 4),
        "cost_per_successful_task": round(s.cost_per_successful_task, 6),
        "naive_cost_per_run": round(s.total_cost / s.traces, 6),
        "wasted_share": round(s.wasted_share, 4),
        "strict": strict,
        "volatile": volatile,
        "baseline_finished_detection": round(base_caught / len(bad), 4),
        "baseline_caught": base_caught,
        "baseline_of": len(bad),
    }


def summarise_text(r: dict) -> str:
    o = ["", "  AGENT-TRACE EVAL", ""]
    o.append(f"  {r['traces']} traces  ·  success rate {r['success_rate']:.1%}"
             f"  ·  clean trajectory rate {r['clean_rate']:.1%}")
    o.append("")
    o.append("  detection of known bad trajectories")
    o.append("")
    o.append(f"    did-it-finish baseline   "
             f"{r['baseline_finished_detection']:>6.1%}   "
             f"({r['baseline_caught']}/{r['baseline_of']})")
    for key in ("strict", "volatile"):
        m = r[key]
        o.append(f"    trajectory, {key:<8}     {m['detection_rate']:>6.1%}   "
                 f"({m['detected']}/{m['detectable']})   "
                 f"false positives {m['false_positive_traces']}"
                 f"/{m['legitimate_traces']}")
    o.append("")
    o.append("  per failure mode (strict, as shipped)")
    o.append("")
    for label, v in r["strict"]["per_label"].items():
        mark = "ok  " if v["hit"] == v["n"] else ("MISS" if v["hit"] == 0 else "part")
        exp = (f"expects {v['expected']}" if v["expected"]
               else "no detector, by design")
        o.append(f"    {mark}  {label:<16} {v['hit']}/{v['n']}   {exp}")
    o.append("")
    v_rl = r["volatile"]["per_label"].get("retry_loop", {})
    o.append(f"  the trade: strict misses retry_loop "
             f"({r['strict']['per_label'].get('retry_loop', {}).get('hit', 0)}"
             f"/{r['strict']['per_label'].get('retry_loop', {}).get('n', 0)}), "
             f"volatile catches it ({v_rl.get('hit', 0)}/{v_rl.get('n', 0)})")
    o.append(f"  and volatile then reports "
             f"{r['volatile']['false_positive_traces']} legitimate trace(s) as "
             f"defective, against {r['strict']['false_positive_traces']} for strict")
    o.append("")
    o.append("  cost")
    o.append("")
    o.append(f"    per run                  ${r['naive_cost_per_run']:.4f}   "
             f"what a per-call dashboard reports")
    o.append(f"    per SUCCESSFUL task      ${r['cost_per_successful_task']:.4f}   "
             f"what you actually pay for an answer")
    o.append(f"    spend on failed runs     {r['wasted_share']:.1%}")
    o.append("")
    o.append("  blind spots")
    o.append("")
    for name, why in BLIND_SPOTS:
        o.append(f"    {name}")
        for line in _wrap(why, 68):
            o.append(f"        {line}")
    o.append("")
    return "\n".join(o)


def _wrap(text, width):
    words, line, out = text.split(), "", []
    for w in words:
        if len(line) + len(w) + 1 > width:
            out.append(line)
            line = w
        else:
            line = f"{line} {w}".strip()
    if line:
        out.append(line)
    return out


LOCKED = ["traces", "success_rate", "clean_rate", "cost_per_successful_task",
          "naive_cost_per_run", "wasted_share", "baseline_finished_detection"]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--write", action="store_true")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()

    r = run()
    print(json.dumps(r, indent=2) if args.json else summarise_text(r))

    if args.write:
        payload = {k: r[k] for k in LOCKED}
        payload["strict"] = r["strict"]
        payload["volatile"] = r["volatile"]
        LOCK.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        print(f"  locked {LOCK}")
        return 0

    if args.check:
        # Hard invariants. Not thresholds somebody can relax by relocking.
        if r["strict"]["false_positive_rate"] > 0:
            print(f"  FAIL strict mode flagged "
                  f"{r['strict']['false_positive_traces']} legitimate trace(s) "
                  f"as defective", file=sys.stderr)
            return 1
        if r["strict"]["detection_rate"] <= r["baseline_finished_detection"]:
            print(f"  FAIL trajectory scoring "
                  f"({r['strict']['detection_rate']:.1%}) does not beat the "
                  f"did-it-finish baseline "
                  f"({r['baseline_finished_detection']:.1%})", file=sys.stderr)
            return 1
        if r["volatile"]["false_positive_traces"] <= r["strict"]["false_positive_traces"]:
            print("  FAIL the documented pagination trade no longer reproduces; "
                  "volatile mode should cost false positives", file=sys.stderr)
            return 1

        if not LOCK.exists():
            print("no locked baseline; run --write first", file=sys.stderr)
            return 1
        locked = json.loads(LOCK.read_text(encoding="utf-8"))
        drift = [f"{k}: {locked[k]} -> {r[k]}" for k in LOCKED if locked[k] != r[k]]
        if drift:
            print("  REGRESSION against eval/baseline.json", file=sys.stderr)
            for d in drift:
                print(f"    {d}", file=sys.stderr)
            return 1
        print("  invariants hold, no drift against eval/baseline.json")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
