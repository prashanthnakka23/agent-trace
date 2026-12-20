"""What an agent run looks like once you stop looking only at the answer.

A trace is an ordered list of steps. Each step is one thing the agent did: a
tool call, or the final answer. The format is deliberately small, because the
useful version of this is the one a team will actually emit from their agent
loop, and every field you add is a field somebody forgets to populate.

The design decision that matters: `args_key`, not `args`. Raw tool arguments
contain customer data, and a trace file that carries them is a trace file that
cannot leave the environment it was produced in. What the detectors need is only
whether two calls were *the same* call, which a stable hash answers without
keeping anything readable. Traces can then be collected centrally, which is the
difference between a tool that gets used and a tool that gets a security review.

`args_key` is produced by the emitting side. `canonical_args_key` here is the
reference implementation, so two services hashing the same call agree.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field

# Step kinds.
TOOL = "tool"
FINAL = "final"

# Outcomes of a tool call.
OK = "ok"
ERROR = "error"
TIMEOUT = "timeout"
EMPTY = "empty"          # succeeded and returned nothing useful

FAILED_OUTCOMES = {ERROR, TIMEOUT}


def canonical_args_key(args: dict) -> str:
    """Stable hash of tool arguments.

    Keys sorted, so argument order never changes the key. Values stringified
    rather than typed, because one service sends page=2 and another sends
    page="2", and a detector that treats those as different calls will miss the
    loop they are both part of.
    """
    flat = {str(k): str(v) for k, v in sorted(args.items())}
    blob = json.dumps(flat, separators=(",", ":"), sort_keys=True)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def volatile_args_key(args: dict, volatile: set) -> str:
    """Hash with volatile fields removed.

    Two calls that differ only by a cursor, page number, timestamp or request id
    are the same call for loop-detection purposes. This is what makes the
    difference between a detector that fires on real repetition and one that
    never fires at all, because almost nothing in a real trace repeats byte for
    byte.

    It is also where the false positives come from. Legitimate pagination
    produces exactly this shape, and so does an agent stuck re-reading page 1
    forever. See `detect.py` for how that is handled, and the README for why it
    cannot be fully solved from the trace alone.
    """
    kept = {k: v for k, v in args.items() if k not in volatile}
    return canonical_args_key(kept)


@dataclass
class Step:
    index: int
    kind: str = TOOL
    tool: str = ""
    args_key: str = ""
    outcome: str = OK
    # Did anything from this step's result reach the final answer? Emitted by
    # the agent loop when it can tell, left None when it cannot. None is a real
    # value here and is not treated as False: a detector that counts "unknown"
    # as "unused" reports every uninstrumented agent as pure waste.
    used_in_answer: bool | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    latency_ms: int = 0
    # Free-form, never parsed by the detectors. Here so a team can carry their
    # own ids without changing the schema.
    meta: dict = field(default_factory=dict)

    @property
    def failed(self) -> bool:
        return self.outcome in FAILED_OUTCOMES


@dataclass
class Trace:
    trace_id: str
    task_class: str              # e.g. "lookup", "multi-hop", "write"
    steps: list
    succeeded: bool = True       # did the run produce an acceptable answer
    label: str = ""              # eval only: the known failure mode, if any

    @property
    def tool_steps(self) -> list:
        return [s for s in self.steps if s.kind == TOOL]

    @property
    def n_steps(self) -> int:
        return len(self.tool_steps)

    @property
    def tokens(self) -> int:
        return sum(s.input_tokens + s.output_tokens for s in self.steps)

    @property
    def latency_ms(self) -> int:
        return sum(s.latency_ms for s in self.steps)

    @property
    def finished(self) -> bool:
        """Did the run reach a final answer at all.

        This is the baseline signal, and the one almost every agent dashboard
        is built on. `score.py` runs it as a comparison on every build, because
        a trajectory scorer that cannot beat "did it finish" is not worth
        operating.
        """
        return any(s.kind == FINAL for s in self.steps)


class BadTrace(ValueError):
    pass


def _step_from(d: dict, i: int) -> Step:
    known = {f for f in Step.__dataclass_fields__}
    unknown = set(d) - known
    if unknown:
        raise BadTrace(f"step {i}: unknown fields {sorted(unknown)}")
    kind = d.get("kind", TOOL)
    if kind not in (TOOL, FINAL):
        raise BadTrace(f"step {i}: kind must be {TOOL!r} or {FINAL!r}, got {kind!r}")
    if kind == TOOL and not d.get("tool"):
        raise BadTrace(f"step {i}: a tool step needs a tool name")
    out = d.get("outcome", OK)
    if out not in {OK, ERROR, TIMEOUT, EMPTY}:
        raise BadTrace(f"step {i}: unknown outcome {out!r}")
    return Step(**{**d, "index": d.get("index", i)})


def load(path) -> list:
    """Read a JSONL file of traces.

    Raises on anything it does not recognise rather than skipping the row. A
    trace loader that silently drops malformed lines reports a quiet, healthy
    fleet the day the emitter breaks.
    """
    traces = []
    with open(path, encoding="utf-8") as fh:
        for n, line in enumerate(fh, 1):
            if not line.strip():
                continue
            try:
                d = json.loads(line)
            except ValueError as exc:
                raise BadTrace(f"{path}:{n}: not JSON: {exc}") from exc
            if "trace_id" not in d or "steps" not in d:
                raise BadTrace(f"{path}:{n}: trace needs trace_id and steps")
            steps = [_step_from(s, i) for i, s in enumerate(d["steps"])]
            traces.append(Trace(
                trace_id=d["trace_id"],
                task_class=d.get("task_class", "unknown"),
                steps=steps,
                succeeded=bool(d.get("succeeded", True)),
                label=d.get("label", ""),
            ))
    if not traces:
        raise BadTrace(f"{path}: no traces. An empty file is not a healthy fleet.")
    return traces


def dump(path, traces) -> None:
    with open(path, "w", encoding="utf-8") as fh:
        for t in traces:
            fh.write(json.dumps({
                "trace_id": t.trace_id,
                "task_class": t.task_class,
                "succeeded": t.succeeded,
                "label": t.label,
                "steps": [asdict(s) for s in t.steps],
            }) + "\n")
