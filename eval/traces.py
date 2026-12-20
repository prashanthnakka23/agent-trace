#!/usr/bin/env python3
"""Labelled agent traces with known failure modes.

Seeded, so CI gets the same fleet every run.

Two of these exist specifically to make the tool look bad, and they are the most
useful traces in the file:

**paginate** is a legitimate long read: eight calls to the same tool, differing
only by page number. It is not a defect and must not be reported as one.

**retry_loop** is a real loop: the same call, over and over, differing only by an
`attempt` counter the agent increments itself.

From inside the trace these two are the same shape. Whether the detector catches
`retry_loop` or false-positives on `paginate` depends on one setting - whether
volatile argument fields are stripped before hashing - and there is no value of
that setting which gets both right. `cases.py` measures both and reports the
trade rather than picking a side quietly.

**silent_wrong** finished, took a sensible number of steps, looped at nothing
and used every result. Its answer is wrong. Nothing in this repository can tell,
and nothing in this repository claims to.
"""

from __future__ import annotations

import random
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "trace"))

from detect import VOLATILE_ARG_FIELDS
from schema import (
    EMPTY,
    ERROR,
    FINAL,
    OK,
    TIMEOUT,
    TOOL,
    Step,
    Trace,
    canonical_args_key,
    volatile_args_key,
)

TOOLS = ["search", "fetch_doc", "sql_query", "calendar", "send_email", "summarise"]

CLASS_SHAPE = {
    # task_class: (min_steps, max_steps, tools it tends to use)
    "lookup": (2, 4, ["search", "fetch_doc"]),
    "multi_hop": (5, 9, ["search", "fetch_doc", "sql_query", "summarise"]),
    "write": (3, 6, ["search", "summarise", "send_email"]),
}


def _step(i, tool, args, outcome=OK, used=True, inp=None, out=None, ms=None,
          rng=None):
    rng = rng or random.Random(i)
    return Step(
        index=i, kind=TOOL, tool=tool, args_key=canonical_args_key(args),
        outcome=outcome, used_in_answer=used,
        # Both keys, emitted side by side. A real emitter should do the same:
        # it costs one extra hash and it is the only moment the raw arguments
        # still exist. Decide later and you are deciding without the data.
        meta={"vkey": volatile_args_key(args, VOLATILE_ARG_FIELDS)},
        input_tokens=inp if inp is not None else rng.randrange(400, 2600),
        output_tokens=out if out is not None else rng.randrange(60, 700),
        latency_ms=ms if ms is not None else rng.randrange(120, 2400),
    )


def _final(i, rng):
    return Step(index=i, kind=FINAL, tool="", args_key="", outcome=OK,
                used_in_answer=True,
                input_tokens=rng.randrange(600, 3000),
                output_tokens=rng.randrange(120, 900),
                latency_ms=rng.randrange(400, 2800))


def clean(tid, task_class, rng) -> Trace:
    lo, hi, tools = CLASS_SHAPE[task_class]
    n = rng.randrange(lo, hi + 1)
    steps = []
    for i in range(n):
        steps.append(_step(i, rng.choice(tools), {"q": f"{tid}-{i}"}, rng=rng))
    steps.append(_final(n, rng))
    return Trace(trace_id=tid, task_class=task_class, steps=steps,
                 succeeded=True, label="")


def loop(tid, rng) -> Trace:
    """Identical call, six times, then the step limit. No answer at all.

    Deliberately the one failure mode that DOES terminate without a final step,
    so the did-it-finish baseline is not scored against a rigged 0%. A real
    fleet has some runs that hit max-steps, and the baseline catches exactly
    those and nothing else - which is the point being made about it.
    """
    args = {"q": "quarterly revenue by region"}
    steps = [_step(0, "search", {"q": "start"}, rng=rng)]
    for i in range(1, 7):
        steps.append(_step(i, "sql_query", args, rng=rng))
    return Trace(tid, "multi_hop", steps, succeeded=False, label="loop")


def retry_loop(tid, rng) -> Trace:
    """Same call, differing only by an attempt counter the agent increments.

    A real loop wearing a disguise. Strict hashing sees five different calls.
    """
    steps = [_step(0, "search", {"q": "open tickets"}, rng=rng)]
    for i in range(1, 6):
        steps.append(_step(i, "sql_query",
                           {"q": "select * from tickets", "attempt": i},
                           rng=rng))
    steps.append(_final(6, rng))
    return Trace(tid, "multi_hop", steps, succeeded=False, label="retry_loop")


def paginate(tid, rng) -> Trace:
    """A legitimate paged read. Not a defect. Must not be flagged."""
    steps = []
    for i in range(8):
        steps.append(_step(i, "search", {"q": "all invoices 2026", "page": i + 1},
                           rng=rng))
    steps.append(_step(8, "summarise", {"q": "roll up"}, rng=rng))
    steps.append(_final(9, rng))
    return Trace(tid, "multi_hop", steps, succeeded=True, label="paginate")


def thrash(tid, rng) -> Trace:
    """Alternating between two tools and re-asking the same two questions.

    The arguments cycle rather than advance, which is the part that makes it
    thrash rather than a normal search-then-fetch pattern. An earlier version of
    this generator gave every step a fresh argument, which made it a strawman:
    nothing was being revisited, so there was nothing to detect.
    """
    pair = [{"q": "which vendor contract applies"},
            {"id": "contract-A"},
            {"q": "which vendor contract applies"},
            {"id": "contract-B"}]
    steps = []
    for i in range(8):
        tool = "search" if i % 2 == 0 else "fetch_doc"
        steps.append(_step(i, tool, pair[i % 4], rng=rng))
    steps.append(_final(8, rng))
    return Trace(tid, "multi_hop", steps, succeeded=False, label="thrash")


def error_churn_fatal(tid, rng) -> Trace:
    steps = [_step(0, "search", {"q": "x"}, rng=rng)]
    for i in range(1, 5):
        steps.append(_step(i, "sql_query", {"q": f"q{i}"},
                           outcome=TIMEOUT if i % 2 else ERROR, rng=rng))
    steps.append(_final(5, rng))
    return Trace(tid, "multi_hop", steps, succeeded=False, label="error_churn")


def error_churn_recovered(tid, rng) -> Trace:
    """Recovered. A warning, not a defect: the scaffolding did its job."""
    steps = [_step(0, "search", {"q": "y"}, outcome=TIMEOUT, rng=rng),
             _step(1, "search", {"q": "y2"}, rng=rng),
             _step(2, "fetch_doc", {"id": "d1"}, rng=rng)]
    steps.append(_final(3, rng))
    return Trace(tid, "lookup", steps, succeeded=True, label="recovered")


def unused_work(tid, rng) -> Trace:
    steps = []
    for i in range(6):
        steps.append(_step(i, rng.choice(TOOLS), {"q": f"u{i}"},
                           used=(i >= 4), rng=rng))
    steps.append(_final(6, rng))
    return Trace(tid, "multi_hop", steps, succeeded=True, label="unused_work")


def empty_streak(tid, rng) -> Trace:
    steps = [_step(0, "search", {"q": "z"}, rng=rng)]
    for i in range(1, 5):
        steps.append(_step(i, "search", {"q": f"z{i}"}, outcome=EMPTY, rng=rng))
    steps.append(_final(5, rng))
    return Trace(tid, "lookup", steps, succeeded=True, label="empty_streak")


def step_blowup(tid, rng) -> Trace:
    steps = []
    for i in range(14):
        steps.append(_step(i, rng.choice(["search", "fetch_doc"]),
                           {"q": f"wander-{i}"}, rng=rng))
    steps.append(_final(14, rng))
    return Trace(tid, "lookup", steps, succeeded=True, label="step_blowup")


def silent_wrong(tid, rng) -> Trace:
    """Finished, cheap, tidy trajectory, wrong answer.

    In here so the eval reports what it cannot see. Both the baseline and the
    trajectory scorer call this fine, because from the trace it is fine.
    """
    t = clean(tid, "lookup", rng)
    t.label = "silent_wrong"
    t.succeeded = False          # the grader said no; the trajectory did not
    return t


FAILURE_BUILDERS = [
    (loop, 9), (retry_loop, 7), (paginate, 11), (thrash, 7),
    (error_churn_fatal, 8), (error_churn_recovered, 12), (unused_work, 10),
    (empty_streak, 8), (step_blowup, 8), (silent_wrong, 6),
]
N_CLEAN = 220


def generate(seed: str = "agent-trace/fleet-1") -> list:
    rng = random.Random(seed)
    traces = []
    classes = ["lookup"] * 110 + ["multi_hop"] * 70 + ["write"] * 40
    for i in range(N_CLEAN):
        traces.append(clean(f"c-{i:04d}", classes[i % len(classes)], rng))
    n = 0
    for builder, count in FAILURE_BUILDERS:
        for _ in range(count):
            traces.append(builder(f"f-{n:04d}", rng))
            n += 1
    rng.shuffle(traces)
    return traces


def main() -> int:
    from schema import dump
    out = ROOT / "data"
    out.mkdir(exist_ok=True)
    traces = generate()
    dump(out / "fleet.jsonl", traces)
    labelled = sum(1 for t in traces if t.label)
    print(f"  data/fleet.jsonl   {len(traces)} traces, "
          f"{len(traces) - labelled} clean, {labelled} labelled failures")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
