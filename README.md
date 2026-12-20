# agent-trace

**A finished agent run is not a correct one.**

An agent that loops thirty times, re-reads the same document, calls a tool whose
result it never uses, and then produces a plausible answer is a green row on
every dashboard built on completion. Nothing errors. The run finishes. The
scaffolding is quietly getting worse and the only metric watching will not move
until it has been bad for a week.

This scores the **trajectory** — how the agent got there — not just the answer.

```bash
make report
```

No API key, no services, no install. Standard library only. Python 3.10+.

Built by [Prashanth Nakka](https://www.linkedin.com/in/prashanthnakka) — six
years running production data platforms and infrastructure.

## The number this exists for

Over 306 labelled traces, 63 of them with a known bad trajectory:

```
did-it-finish baseline    14.3%   (9/63)
trajectory, strict        79.4%   (50/63)   false positives 0/243
```

**The signal almost every agent dashboard is built on catches 14% of bad runs.**
It catches exactly the ones that hit the step limit and never answered. Every
other failure — the loops, the thrash, the error churn, the agent that spent six
calls on results it discarded — finished normally and counted as a success.

Zero false positives on 243 clean and legitimate traces, and that is a hard CI
invariant rather than a tuned threshold. A trajectory checker that fires on
healthy runs gets switched off in a fortnight, and then its detection rate is
zero whatever this harness says.

## The detector I had to fix

First run of the eval: 23 false positives, all `thrash`.

The traces it flagged looked like this:

```
search → fetch_doc → search → fetch_doc
```

That is not thrash. That is a two-document lookup. My rule was "A B A B for two
cycles", which describes most of the healthy traces in the fleet.

Alternation is only a defect when the agent is **going back over ground it has
already covered**. The fixed rule needs three cycles *and* repeated arguments
inside the window — the agent re-asking something it already asked. False
positives went to zero and every real thrash case still fires.

Finding this also showed my synthetic thrash case was a strawman: it gave every
step a fresh argument, so nothing was being revisited and there was nothing to
detect. Both the detector and the test case were wrong, in opposite directions,
and they had been cancelling out.

## The trade, measured in both directions

Deciding whether two calls are "the same call" means hashing their arguments.
Whether you strip volatile fields first — `page`, `cursor`, `attempt`,
`timestamp` — changes which bugs you can see:

| | detection | false positives |
|---|---|---|
| **strict** (shipped) | 79.4% | **0** / 243 |
| **volatile** | 90.5% | 11 / 243 |

Volatile catches `retry_loop` 7/7 — a genuine loop whose arguments differ only
by a counter the agent increments itself. Strict misses it completely.

Volatile then reports all 11 legitimate paginated reads as loops. From inside
the trace, **eight pages of results and an agent stuck re-reading page one are
the same shape.** Telling them apart needs to know whether progress was made,
which is not in the trace unless the emitter put it there.

Neither setting is correct. The repo ships strict, prints both every run, and CI
fails if the trade ever stops reproducing — because if it does, one of the two
cases has quietly stopped being tested.

Pick per agent, not per fleet. An agent that never paginates should run volatile.

## What it detects

| Check | Severity | Catches |
|---|---|---|
| `loop` | defect | same call three or more times |
| `thrash` | defect | alternating two tools, revisiting calls already made |
| `error_churn` | defect / warn | failed calls; defect only if the run never recovered |
| `unused_work` | warn | tool results that never reached the answer |
| `empty_streak` | warn | consecutive calls that succeeded and returned nothing |
| `step_blowup` | warn | far more steps than this task class normally needs |

Two severities, and drift never blocks — same reasoning as the quality gates in
my other repos. `error_churn` is a **warning** when the agent recovered, because
recovering from a transient failure is the scaffolding working. It is still
worth seeing: a run that quietly retried past four timeouts today is a run that
fails outright tomorrow.

`step_blowup` compares against a **per-task-class median**, not a flat number. A
multi-hop research task legitimately takes ten times the steps of a lookup, and
one threshold for both either never fires or fires constantly. The baseline is
built from successful runs only — fold the blowups in and the median rises until
blowups look normal.

## Cost per successful task

```
per run                $0.0603   what a per-call dashboard reports
per successful task    $0.0686   what an answer actually costs
spent on failed runs     12.7%
```

An agent that answers half its tasks at half the price is not cheaper. Dividing
total spend by total runs cannot express that; it is the same arithmetic error
as counting a retried request once.

Failed runs stay in the numerator. They were paid for, and moving them out makes
a degrading agent look cheap right up until someone reads the invoice.

## Privacy is a schema decision

Steps carry `args_key`, a hash — never raw arguments. Tool arguments contain
customer data, and a trace file carrying them is a trace file that cannot leave
the environment that produced it. The detectors only need to know whether two
calls were *the same* call, which a hash answers without keeping anything
readable.

The consequence is a one-way door: **stripping volatile fields needs the raw
arguments, and by the time a trace is written they are gone.** Emit both keys at
source. It costs one extra hash and it is the only moment you still can.

## Blind spots

Printed on every eval run:

| Not caught | Why |
|---|---|
| a wrong answer from a tidy trajectory | `silent_wrong` finishes, uses every result, loops at nothing, takes a normal number of steps, and is wrong |
| pagination vs. a loop | identical shape from inside the trace; measured above in both directions |
| whether unused work was wasted | the call that ruled an option out also looks unused |
| uninstrumented agents | `used_in_answer=None` means unknown, never unused |

The first one is the important one. **There is deliberately no "the answer was
wrong" detector here.** Answer correctness needs a grader and a reference — a
different tool with different failure modes. Conflating the two leaves you
unable to say whether a regression was the model or the scaffolding, which is
the first question anyone asks.

CI tests the fourth: a trace with six uninstrumented steps must not be reported
as 100% waste. Treating unknown as unused would report every team that has not
wired this up yet as burning everything on nothing, which is how a tool loses
its audience in week one.

## Running it

```bash
make data      # 306 labelled traces, known failure modes
make report    # score the fleet
make eval      # detection, false positives, the strict/volatile trade
make ci        # everything the workflow runs
```

```bash
# one trajectory, step by step, with the flagged steps marked
python trace/cli.py --traces data/fleet.jsonl --trace f-0003

# gate a CI job on trajectory quality
python trace/cli.py --traces data/fleet.jsonl --max-defect-rate 0.05
```

Exit codes: `0` within budget, `1` over, `2` could not run. CI asserts all three
— a gate whose exit codes are wrong does not gate.

## Observability

`observability/agent.rules.yml` — 4 recording rules, 5 alerts. The success rate
alert is **last**, and the only page. By the time success rate moves, the
regression has been live for days.

`AgentTrajectoryQualityDegrading` comes first, as a ticket: defect rate above
10% means the agent is still answering but working harder to do it. That is the
window where a prompt or tool change reverts cheaply.

The quiet one is `AgentAnsweringWithoutSucceeding` — the gap between finishing
and succeeding. Every trace in that gap is a green row on a completion
dashboard, producing confident output that does not hold up. Nothing retries and
nothing alerts downstream.

## About the numbers

The fleet is synthetic and seeded, so CI gets the same figures every run. That
proves the detectors fire on trajectories shaped like these, not that the
thresholds are right for your agent. The blind spots above are the honest limit;
the false-positive count is the number to watch if you adopt it.

## Related

- [invoice-gap](https://github.com/prashanthnakka23/invoice-gap) — a token count is not a bill
- [release-gate](https://github.com/prashanthnakka23/release-gate) — decides whether a model version ships
- [contract-drift](https://github.com/prashanthnakka23/contract-drift) — a green Airflow task is not correct data
- [what-changed](https://github.com/prashanthnakka23/what-changed) — RCA that ranks what changed, not what looks similar
- [fde-preflight](https://github.com/prashanthnakka23/fde-preflight) — what breaks in a customer environment, before you promise a date
- [rag-platform](https://github.com/prashanthnakka23/rag-platform) — a 200 tells you nothing about whether retrieval worked
- [gpu-truth](https://github.com/prashanthnakka23/gpu-truth) — GPU metrics that report healthy while the hardware sits idle

Same argument throughout: the signal everyone watches cannot tell working from
broken. Build the one that can.

## License

MIT
