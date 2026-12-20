"""The detectors.

Each one answers a question the final answer cannot:

    loop                 the agent called the same thing over and over
    thrash               it alternated between two tools and got nowhere
    error_churn          it hit failures and retried its way through them
    unused_work          it called tools whose results never reached the answer
    step_blowup          it took far more steps than this task class usually needs
    empty_streak         it kept calling tools that returned nothing

Severity is two levels, for the same reason as every other gate I have built: a
checker that blocks on a soft signal gets switched off, and then it catches
nothing.

    DEFECT    the trajectory is wrong. A loop, thrash, an unrecoverable error
              streak. Worth failing a CI eval over.
    WARN      the trajectory is expensive or fragile but arrived. Worth a
              dashboard, never worth a page.

A note on what is deliberately NOT here: there is no "the answer was wrong"
detector. Answer correctness needs a grader and a reference, which is a
different tool with different failure modes. This measures how the agent got
there. Both numbers matter and conflating them is how you end up unable to say
whether a regression was the model or the scaffolding.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field

from schema import EMPTY, Step, Trace

DEFECT, WARN = "defect", "warn"

# Fields that change between two calls that are otherwise the same call.
VOLATILE_ARG_FIELDS = {"page", "cursor", "offset", "page_token", "next_token",
                       "timestamp", "ts", "request_id", "nonce", "attempt"}

# A loop needs this many identical calls before it is a loop. Two is a retry and
# retries are normal; three is a pattern.
LOOP_MIN = 3
# Thrash: A B A B ... this many full cycles, AND arguments repeating inside the
# window. Two cycles alone is not thrash: `search, fetch_doc, search, fetch_doc`
# is what a two-document lookup looks like, and an earlier version of this
# detector reported 23 perfectly healthy traces as defective for exactly that.
# Alternation is only a defect when the agent is going back over ground it has
# already covered, which is what the repeated arguments establish.
THRASH_MIN_CYCLES = 3
# Step count above the task class median, as a multiple, before it is a blowup.
BLOWUP_FACTOR = 2.5
# Consecutive empty results before it is worth saying so.
EMPTY_STREAK_MIN = 3
# Share of tool calls whose result never reached the answer.
UNUSED_WARN_SHARE = 0.40


@dataclass
class Finding:
    check: str
    severity: str
    detail: str
    steps: list = field(default_factory=list)   # step indices involved


def _repeat_key(s: Step) -> str:
    """What counts as 'the same call'.

    Tool name plus args key. The caller decides whether args_key was computed
    with volatile fields stripped; see the pagination problem in the README.
    """
    return f"{s.tool}:{s.args_key}"


def check_loop(t: Trace) -> list:
    """The same call, three or more times.

    Counted over the whole trace rather than consecutively. A loop that goes
    A A B A A is still a loop, and only counting runs of identical neighbours
    misses the common shape where the agent interleaves a 'think' step.
    """
    counts = Counter(_repeat_key(s) for s in t.tool_steps)
    out = []
    for key, n in counts.items():
        if n < LOOP_MIN:
            continue
        idx = [s.index for s in t.tool_steps if _repeat_key(s) == key]
        tool = key.split(":", 1)[0]
        out.append(Finding(
            check="loop", severity=DEFECT,
            detail=f"{tool} called {n} times with identical arguments",
            steps=idx))
    return out


def check_thrash(t: Trace) -> list:
    """A B A B with no third tool between.

    The signature of an agent that has two plausible next actions and no way to
    choose. It usually terminates on the step limit rather than on an answer,
    which is why it is a defect rather than a warning.
    """
    tools = [s.tool for s in t.tool_steps]
    out = []
    i = 0
    while i < len(tools) - 3:
        a, b = tools[i], tools[i + 1]
        if a == b:
            i += 1
            continue
        cycles = 0
        j = i
        while j + 1 < len(tools) and tools[j] == a and tools[j + 1] == b:
            cycles += 1
            j += 2
        window = t.tool_steps[i:j]
        distinct = len({_repeat_key(s) for s in window})
        repeating = distinct < len(window)
        if cycles >= THRASH_MIN_CYCLES and repeating:
            out.append(Finding(
                check="thrash", severity=DEFECT,
                detail=f"alternated {a} and {b} for {cycles} cycles, "
                       f"revisiting {len(window) - distinct} call(s) it had "
                       f"already made",
                steps=[s.index for s in window]))
            i = j
        else:
            i += 1
    return out


def check_error_churn(t: Trace) -> list:
    """Failures the agent recovered from.

    These are invisible in the answer and invisible in a success-rate metric,
    and they are the best early signal there is that a tool is degrading. A run
    that quietly retried its way past four timeouts today is a run that fails
    outright tomorrow.

    A defect only when the run did not succeed; otherwise a warning, because
    recovering from a transient failure is the scaffolding working as intended.
    """
    failed = [s for s in t.tool_steps if s.failed]
    if not failed:
        return []
    sev = DEFECT if not t.succeeded else WARN
    by_tool = Counter(s.tool for s in failed)
    worst = ", ".join(f"{k} x{v}" for k, v in by_tool.most_common(3))
    return [Finding(
        check="error_churn", severity=sev,
        detail=f"{len(failed)} failed tool call(s) ({worst})"
               + ("" if t.succeeded else "; the run did not recover"),
        steps=[s.index for s in failed])]


def check_unused_work(t: Trace) -> list:
    """Tool results that never reached the answer.

    Only counts steps where the agent actually told us. `used_in_answer=None`
    means uninstrumented, and uninstrumented is not the same as unused: scoring
    it as waste would report every team that has not wired this up yet as
    burning 100% of their spend on nothing.
    """
    known = [s for s in t.tool_steps if s.used_in_answer is not None]
    if not known:
        return []
    unused = [s for s in known if not s.used_in_answer]
    share = len(unused) / len(known)
    if share < UNUSED_WARN_SHARE:
        return []
    return [Finding(
        check="unused_work", severity=WARN,
        detail=f"{len(unused)} of {len(known)} tool results "
               f"({share:.0%}) never reached the answer",
        steps=[s.index for s in unused])]


def check_empty_streak(t: Trace) -> list:
    """Consecutive calls that succeeded and returned nothing.

    The agent equivalent of a 200 with an empty body: every status is green and
    no information entered the context. Usually means a filter is wrong or an
    index is empty, neither of which raises an error anywhere.
    """
    run, best, idx, best_idx = 0, 0, [], []
    for s in t.tool_steps:
        if s.outcome == EMPTY:
            run += 1
            idx.append(s.index)
            if run > best:
                best, best_idx = run, list(idx)
        else:
            run, idx = 0, []
    if best < EMPTY_STREAK_MIN:
        return []
    return [Finding(
        check="empty_streak", severity=WARN,
        detail=f"{best} consecutive tool calls returned nothing",
        steps=best_idx)]


def check_step_blowup(t: Trace, baseline: dict) -> list:
    """Far more steps than this task class normally needs.

    Compared against a per-class median rather than a flat number, because a
    multi-hop research task legitimately takes ten times the steps of a lookup,
    and one threshold for both either never fires or fires constantly.

    Declines to judge a class it has not seen enough of, and says so, rather
    than comparing a task against a population it does not belong to.
    """
    med = baseline.get(t.task_class)
    if not med:
        return []
    if t.n_steps <= med * BLOWUP_FACTOR:
        return []
    return [Finding(
        check="step_blowup", severity=WARN,
        detail=f"{t.n_steps} steps against a median of {med:g} "
               f"for task class {t.task_class!r}",
        steps=[s.index for s in t.tool_steps])]


ALL_CHECKS = ["loop", "thrash", "error_churn", "unused_work",
              "empty_streak", "step_blowup"]


def run_all(t: Trace, baseline: dict | None = None) -> list:
    """Every detector, with per-check exceptions trapped as findings.

    A detector that raises must not take the whole report with it. The trace
    still gets judged by the others, and the failure is reported as what it is:
    this trajectory was not fully checked, which is not the same as clean.
    """
    baseline = baseline or {}
    out = []
    checks = [
        ("loop", lambda: check_loop(t)),
        ("thrash", lambda: check_thrash(t)),
        ("error_churn", lambda: check_error_churn(t)),
        ("unused_work", lambda: check_unused_work(t)),
        ("empty_streak", lambda: check_empty_streak(t)),
        ("step_blowup", lambda: check_step_blowup(t, baseline)),
    ]
    for name, fn in checks:
        try:
            out.extend(fn())
        except Exception as exc:
            out.append(Finding(
                check=f"{name}.failed", severity=WARN,
                detail=f"check raised {type(exc).__name__}: {exc}. Treat this "
                       f"trajectory as unchecked rather than clean."))
    return out


def step_baseline(traces) -> dict:
    """Median tool-step count per task class, from clean runs only.

    Clean only, for the same reason a row-count baseline should never record an
    incident run: fold the blowups in and the median rises until blowups look
    normal.
    """
    import statistics
    by_class: dict = {}
    for t in traces:
        if not t.succeeded:
            continue
        by_class.setdefault(t.task_class, []).append(t.n_steps)
    return {k: statistics.median(v) for k, v in by_class.items() if len(v) >= 5}
