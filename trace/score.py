"""Scoring a trajectory, and the baseline it has to beat.

`finished_baseline` is what almost every agent dashboard actually measures: did
the run reach a final answer. It is run on every build and printed next to the
real score, because a trajectory scorer that cannot beat "did it finish" is an
expensive way to produce a number nobody needs.

The headline operational metric is `cost_per_successful_task`, not cost per run
and not cost per call. An agent that answers half its tasks at half the price is
not cheaper. That distinction disappears the moment you divide total spend by
total runs, which is what a per-call cost dashboard does by construction.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from detect import DEFECT, WARN, run_all
from schema import Trace

# Dollars per million tokens, blended. The absolute number does not matter to
# anything here; the ratio between a clean trajectory and a loop does.
BLENDED_RATE = 5.00


@dataclass
class Verdict:
    trace_id: str
    task_class: str
    succeeded: bool
    clean: bool
    steps: int
    tokens: int
    cost_usd: float
    findings: list = field(default_factory=list)

    @property
    def defects(self) -> list:
        return [f for f in self.findings if f.severity == DEFECT]

    @property
    def warnings(self) -> list:
        return [f for f in self.findings if f.severity == WARN]


def cost_of(t: Trace) -> float:
    return t.tokens * BLENDED_RATE / 1_000_000


def judge(t: Trace, baseline: dict | None = None) -> Verdict:
    findings = run_all(t, baseline)
    return Verdict(
        trace_id=t.trace_id,
        task_class=t.task_class,
        succeeded=t.succeeded,
        clean=not any(f.severity == DEFECT for f in findings),
        steps=t.n_steps,
        tokens=t.tokens,
        cost_usd=cost_of(t),
        findings=findings,
    )


def finished_baseline(t: Trace) -> bool:
    """The baseline: a run is 'fine' if it produced a final answer.

    Kept in the codebase and scored on every build rather than described in a
    README. A baseline you do not run is a baseline you are not actually beating.
    """
    return t.finished


@dataclass
class Summary:
    traces: int = 0
    succeeded: int = 0
    clean: int = 0
    total_cost: float = 0.0
    successful_cost: float = 0.0
    wasted_cost: float = 0.0
    by_check: dict = field(default_factory=dict)
    by_class: dict = field(default_factory=dict)

    @property
    def success_rate(self) -> float:
        return self.succeeded / self.traces if self.traces else 0.0

    @property
    def clean_rate(self) -> float:
        return self.clean / self.traces if self.traces else 0.0

    @property
    def cost_per_successful_task(self) -> float:
        """Total spend divided by tasks that actually worked.

        Total spend, not just the spend on successful runs. The failed runs were
        paid for too, and burying them makes a degrading agent look cheap right
        up until someone reads the invoice.
        """
        return self.total_cost / self.succeeded if self.succeeded else float("inf")

    @property
    def wasted_share(self) -> float:
        return self.wasted_cost / self.total_cost if self.total_cost else 0.0


def summarise(traces, baseline: dict | None = None) -> tuple:
    s = Summary()
    verdicts = []
    for t in traces:
        v = judge(t, baseline)
        verdicts.append(v)
        s.traces += 1
        s.succeeded += bool(t.succeeded)
        s.clean += bool(v.clean)
        s.total_cost += v.cost_usd
        if t.succeeded:
            s.successful_cost += v.cost_usd
        else:
            s.wasted_cost += v.cost_usd
        for f in v.findings:
            s.by_check[f.check] = s.by_check.get(f.check, 0) + 1
        c = s.by_class.setdefault(t.task_class, {"n": 0, "steps": 0, "cost": 0.0})
        c["n"] += 1
        c["steps"] += t.n_steps
        c["cost"] += v.cost_usd
    return s, verdicts
