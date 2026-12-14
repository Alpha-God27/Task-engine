# workflow-engine

A workflow engine driven by validated JSON definitions. Every transition runs a
registered Python function (a **UDF**); instances are pinned to the exact
definition version they started on; parents track their children; and timers are
durable so a crashed worker loses nothing.

Runs on Python 3.11+.

| Backend | Support | What you get |
|---|---|---|
| PostgreSQL 14+ | **Production** | Row locks (`SKIP LOCKED`), the immutability and append-only triggers, role grants, schema isolation |
| SQLite (file) | Development and tests | The full engine and audit trail; no `SKIP LOCKED`, no database triggers, no role grants |
| In-memory | Tests and a first look | No database at all; data is lost when the process exits |

`Engine(Config())` never asks which one you want and never reads your environment.
The opt-in `workflow-engine init` wizard is the one place a first-time user is
prompted; it writes `.env` and never runs on import.

It is a **library**, and it behaves like a guest in your application's database:
it does not decide where the database is, it does not create tables when imported,
and it does not open a connection behind your back.

---

## Install

```bash
pip install workflow-engine               # core: definitions, in-memory engine
pip install "workflow-engine[postgres]"   # + psycopg, alembic, sqlalchemy
```

The core install is dependency-light. `psycopg`, `alembic` and `sqlalchemy` come
with the `postgres` extra and are imported only when you use a database.

The package installs **one** top-level module, `workflow_engine`. It does not put
`db`, `schema`, `udf` or any other generic name into your `site-packages`.

---

## Contents

1. [Quick start](#quick-start)
2. [The host application's setup](#the-host-applications-setup)
3. [Try it for real (no pytest)](#try-it-for-real-no-pytest)
4. [The mental model](#the-mental-model)
5. [Using the eight example workflows](#using-the-eight-example-workflows)
6. [Walkthrough: DocumentApproval](#walkthrough-documentapproval)
7. [Walkthrough: the 3-level recruitment hierarchy](#walkthrough-the-3-level-recruitment-hierarchy)
8. [Timers](#timers)
9. [Running against PostgreSQL](#running-against-postgresql)
10. [Audit, idempotency and retention](#audit-idempotency-and-retention)
11. [Masking sensitive fields (SEC-05)](#masking-sensitive-fields-sec-05)
12. [Metrics (OPS-02)](#metrics-ops-02)
13. [Structured fire logs (OPS-03)](#structured-fire-logs-ops-03)
14. [Separating runs (run_id)](#separating-runs-run_id)
15. [The definition format](#the-definition-format)
16. [Testing your own workflows](#testing-your-own-workflows)
17. [Drawing a workflow](#drawing-a-workflow)
18. [Callbacks and internal transitions](#callbacks-and-internal-transitions)
19. [Common mistakes](#common-mistakes)
20. [What is where](#what-is-where)
21. [Tests](#tests)

---

## Quick start

In-memory, no database, nothing to install beyond the package:

```python
from workflow_engine import Engine, Config, UdfRegistry

reg = UdfRegistry()

@reg.register("go")
def go(ctx, engine):
    return "Done"

eng = Engine(Config(registry=reg))        # in-memory adapters
eng.deploy({                              # validate → publish, in one call
    "name": "Tiny", "version": 1,
    "states": [{"name": "Start", "is_start_state": True},
               {"name": "Done", "is_end_state": True, "outcome": "ok"}],
    "transitions": [{"from": ["Start"], "targets": ["Done"], "udf": "go",
                     "trigger": "manual", "action": "go", "allowedRoles": ["user"]}],
})

inst = eng.create_instance("Tiny").instance
print(inst.state)                                        # Start
print(eng.fire(inst.id, "go", actor="me", roles={"user"}).to_state)   # Done
eng.close()
```

If that runs, the rest of this document is detail.

---

## The host application's setup

Five steps, in the order you actually do them.

```bash
pip install "workflow-engine[postgres]"
export DATABASE_URL=postgresql://app:pw@localhost:5432/mydb
workflow-engine migrate --dsn "$DATABASE_URL"     # once, or per deploy
```

### Setup with a schema

Keeping this library's seven tables out of `public` is one flag on every command.
`--schema` (or `WORKFLOW_SCHEMA`) creates the schema if missing and puts both the
tables and `alembic_version` inside it:

```bash
export WORKFLOW_SCHEMA=workflow
workflow-engine migrate --dsn "$DATABASE_URL" --schema "$WORKFLOW_SCHEMA"
workflow-engine check   --dsn "$DATABASE_URL" --schema "$WORKFLOW_SCHEMA"
workflow-engine scheduler --schema "$WORKFLOW_SCHEMA"
```

```python
engine = Engine(Config(
    dsn=os.environ["DATABASE_URL"],
    schema=os.environ["WORKFLOW_SCHEMA"],
))
```

The CLI and `Config` now agree: the schema you migrate into is the schema the
engine checks at startup. `reset --schema` drops only that schema's tables.
Application grants also target the real schema (`migrate --app-role myapp`).

```python
from workflow_engine import Engine, Config, register_udf

engine = Engine(Config(
    dsn=os.environ["DATABASE_URL"],   # or pass connection_factory=...
    schema="workflow",                # keeps our tables out of your public
    pool_size=10,
    ctx_max_bytes=64_000,
))
engine.load_definitions("workflows/")  # deploy every *.json in a directory
```

```bash
workflow-engine scheduler --worker-id sched-1    # a separate process
```

### What the engine does and does not do

| It does | It does not |
|---|---|
| open a pool, one connection per transaction | decide which database you use |
| verify the schema revision at startup | migrate automatically when you import it |
| refuse to run against a schema it does not understand | create tables as a side effect of `import` |
| take a PostgreSQL advisory lock while migrating | run a hidden background connection |

**Why `dsn=None` does not read your environment.** An explicit `Config()` builds
an in-memory engine. It will not silently adopt a production DSN because a stray
`.env` or shell variable happens to be set. Pass `Config(env_fallback=True)` to
opt into `WORKFLOW_DATABASE_URL` / `DATABASE_URL` / `.env` — that is what the CLI
does.

### Using your own connection pool

Django, SQLAlchemy or FastAPI apps usually already have one. Hand it over:

```python
from contextlib import contextmanager

@contextmanager
def factory():
    with my_pool.connection() as conn:   # or session.bind.raw_connection()
        yield conn

engine = Engine(Config(connection_factory=factory, schema="workflow"))
```

The engine never closes a connection it did not create.

### Two roles

`workflow-engine migrate --app-role myapp` applies `grants.sql` and prints what it
did. The rule that matters: the application role gets `SELECT` and `INSERT` on
`instance_history` and **no** `UPDATE` or `DELETE`. The append-only trigger in the
schema enforces the same thing even if a grant is misconfigured.

### The commands

| Command | What it does |
|---|---|
| `workflow-engine init` | opt-in wizard: backend, DSN, schema, writes `.env`, migrate |
| `workflow-engine migrate --dsn ...` | create or upgrade the schema (advisory-locked); `--schema` creates it |
| `workflow-engine migrate --app-role myapp` | …and apply the application grants in the configured schema |
| `workflow-engine check --dsn ...` | schema version + connectivity; **exit 2 if no DSN**, 1 if unhealthy |
| `workflow-engine check --udf-module app:build_registry` | also run the UDF-09 startup check |
| `workflow-engine scheduler` | run the timer loop (safe to run several at once) |
| `workflow-engine validate path.json` | validate a definition, no database needed |
| `workflow-engine viz path.json` | print a definition's graph; `--out DIR` writes files |
| `workflow-engine reset --dsn ...` | drop and recreate **this library's** tables; `--schema` limits it |

`init` never prompts when stdin is not a TTY, when `--non-interactive` is passed,
or when `CI` is set; in those modes it requires `--db`. `check --allow-memory` is
the explicit opt-in for a library-only health check with no database.

`check` verifies the schema and the connection. With
`--udf-module app:build_registry` it also imports your registry and runs the
UDF-09 startup check against live instances; without it, that check happens when
`Engine(...)` starts, which is where it belongs.

---

## Try it for real (no pytest)

`examples/demo.py` is a real console over the example workflows. It is not a test:
it publishes the JSON, creates instances, lists what your roles allow, fires
transitions, runs the scheduler and prints the audit trail — all through the same
public API your application would call.

```bash
python examples/demo.py --auto      # a scripted walkthrough, then exit
python examples/demo.py --seed      # an interactive menu, pre-loaded with data
```

The walkthrough covers document approval, a rejected applicant, a role refusal, a
UDF refusal, idempotency, the 3-level cascade, timers and the outbox. Sample of the
output:

```
7. Requisition -> Application -> InterviewRound
  requisition 787f7dbd in Open
  application 6efbc02f in Screening
  rita passed screening -> Interviewing
  ivan scored it   -> Completed
  application now  -> Hired
  requisition now  -> Filled   (cascade)
```

### Interactive menu

`--seed` gives you a numbered menu:

```
 1) list instances            2) create a Requisition
 3) create a Document         4) create an Application under a Requisition
 5) create an InterviewRound  6) show one instance
 7) show what my roles allow  8) fire an action
 9) run the scheduler        10) advance the clock
11) show history             12) show queued effects
13) publish the example JSON  q) quit
```

A typical session: create a Requisition → create an Application under it → pass
screening → create an InterviewRound → fire `submit_feedback` → watch the
Application and the Requisition move on their own.

Two things the menu makes obvious:

- **`fire` needs a role, not a user.** The engine owns no accounts (SEC-01): you
  tell it the actor's name and the roles they hold, and it checks the transition's
  `allowedRoles`. Option 7 shows exactly what those roles permit.
- **UDFs read `ctx`, not `inputs`.** Option 8 asks for `key=value` pairs and merges
  them into `ctx` before firing, because that is what the UDF sees. `inputs` is only
  the audit note recorded on the history row.

### Against a real database

```bash
python examples/demo.py --auto --db "sqlite:///demo.db"
python examples/demo.py --auto --db "postgresql://user:pass@localhost/workflow_engine"
python examples/demo.py --seed --db "sqlite:///demo.db" --reset   # drop and start over
```

Both dialects run the full walkthrough. `--reset` drops this project's tables and
recreates them, which is the fastest way out of a database left messy by an
earlier experiment.

> Driving the examples this way found five defects that the unit suite could not:
> a missing auto-increment on `instance_history.id` under SQLite, a
> PostgreSQL-only `FOR UPDATE SKIP LOCKED` in the timer claim, a PostgreSQL-only
> `DROP TABLE ... CASCADE` in `reset()`, a `Requisition` transition that could not
> reach the `Cancelled` state its UDF returned, and one unloadable stored
> definition blocking every later publish. All five are fixed and pinned in
> `tests/test_real_use_bugs.py`.

---

## The mental model

```
JSON definition ──validate──► draft ──publish──► published version (immutable)
                                                      │
                                              create_instance()
                                                      ▼
                                                   instance  ──fire(action)──► new state
                                                      │                          │
                                                      │                    + history row
                                                      │                    + outbox effects
                                                      ▼
                                            session record in instance_history
```

Five things are worth knowing before you write a definition:

| Concept | What it means |
|---|---|
| **State** | A named status. Exactly one start state (unless you pass `start_state`), one or more end states. |
| **Transition** | A move between states, always executed by a **UDF**. There is no separate condition field (DEF-04). |
| **UDF** | `def f(ctx, engine) -> target_state_name`. Return one of the transition's `targets`. Raise to refuse. |
| **Trigger** | `manual` (a caller fires it), `timer` (the scheduler fires it after a duration), or `child-event` (a child's change fires it). |
| **Version** | An integer. Published versions never change; an instance stays on the version it started with for its whole life (VER-06). |

---

## Using the eight example workflows

The `examples/` directory holds real, valid definitions. All eight load and
validate out of the box:

```bash
workflow-engine load examples/DocumentApproval.json
workflow-engine validate examples/DocumentApproval.json
```

```
examples/
├── DocumentApproval.json   4 states, 4 transitions   manual + timer
├── Requisition.json        3 states, 3 transitions   child-event + timer
├── Application.json        4 states, 5 transitions   child-event + timer
├── InterviewRound.json     3 states, 2 transitions   manual + timer
├── Payment.json            8 states, 6 transitions   manual + child-event + timer
├── PaymentCharge.json      5 states, 2 transitions   manual + child-event
├── ChargeAttempt.json      3 states, 1 transition    manual
└── audit-check.json        3 states, 1 transition    manual
```

The four recruitment files form a **3-level hierarchy**:

```
Requisition (Open → Filled)
   └── application : Application (Screening → Interviewing → Hired)
          └── interview : InterviewRound (Scheduled → Completed)
```

The three payment files form a second hierarchy, and show a different join rule:

```
Payment (Initiated → Authorized → Captured → Settled / Refunded)
   └── charge : PaymentCharge (Queued → Processing → Succeeded / Failed)
          └── attempt : ChargeAttempt (Queued → Approved / Declined)
```

`examples/payment_demo.py` runs the two real scenarios (captured-then-settled and
declined-then-refunded) and writes their diagrams:

```bash
uv run python examples/payment_demo.py
```

`audit-check.json` is a standalone single-step workflow, useful as a smoke test.

**Publishing requires every UDF the definition names to be registered.** Deploy
`DocumentApproval` with an empty registry and the gate blocks it:

```python
from workflow_engine import Engine, Config, UdfRegistry
from workflow_engine import PublishBlocked

eng = Engine.build(registry=UdfRegistry())
try:
    eng.deploy("examples/DocumentApproval.json")
except PublishBlocked as exc:
    print(sorted({e.code for e in exc.errors}))     # ['UNKNOWN_UDF']
```

That is VAL-10 doing its job: a definition cannot go live pointing at code that
does not exist.

---

## Walkthrough: DocumentApproval

### Step 1 — write the UDFs

The contract is `udf(ctx, engine) -> target state name` (UDF-02). `ctx` is a
private deep copy: mutate it and the new state stores it. Returning a state
outside the transition's `targets` is rejected (UDF-04).

```python
from workflow_engine import UdfRegistry

reg = UdfRegistry()

@reg.register("submit_for_review")
def submit_for_review(ctx, engine):
    return "UnderReview"

@reg.register("evaluate_review_approval")
def evaluate_review_approval(ctx, engine):
    return "Approved"

@reg.register("evaluate_review_rejection")
def evaluate_review_rejection(ctx, engine):
    return "Rejected"

@reg.register("handle_review_timeout")
def handle_review_timeout(ctx, engine):
    return "Rejected"
```

### Step 2 — deploy (validate + save draft + publish)

`Engine.deploy()` takes dicts, JSON strings, or file paths, saves each as a
draft, runs the publish gate over them **as one batch** (so siblings can refer
to each other), and publishes. If anything is wrong, nothing is published.

```python
from workflow_engine import Engine

eng = Engine.build(registry=reg)
result = eng.deploy("examples/DocumentApproval.json")
print([str(p.ref) for p in result.published])      # ['DocumentApproval v1']
```

### Step 3 — create an instance

```python
created = eng.create_instance("DocumentApproval", ctx={"score": 9})
inst = created.instance
print(inst.state)        # Draft
print(inst.workflow_version)   # 1
```

### Step 4 — ask what the caller may do, then do it

```python
from workflow_engine import Engine

print([a.action for a in eng.available_actions(inst.id, {"author"})])
# ['submit']            — author can submit from Draft

print([a.action for a in eng.available_actions(inst.id, {"reviewer"})])
# []                    — reviewer has nothing to do yet

r = eng.fire(inst.id, "submit", actor="alice", roles={"author"})
print(r.to_state)       # UnderReview

print([a.action for a in eng.available_actions(inst.id, {"reviewer"})])
# ['approve', 'reject']

r = eng.fire(inst.id, "approve", actor="bob", roles={"reviewer"})
print(r.to_state)       # Approved
```

`available_actions` never runs a UDF and never changes state (TRN-03) — it is
safe to call to draw a UI.

### Step 5 — read the history

```python
for h in eng.get_history(inst.id):
    print(h.from_state, "->", h.to_state, h.trigger, h.actor)

# None -> Draft create system
# Draft -> UnderReview manual alice
# UnderReview -> Approved manual bob
```

The instance is now finished, and it says so without being deleted:

```python
done = eng.get_instance(inst.id)
print(done.completed)           # True
print(done.completion_reason)   # reached end state 'Approved' via 'approve'
```

A finished instance rejects every further action with `TerminalInstanceState`
(INS-04).

---

## Walkthrough: the 3-level recruitment hierarchy

Deploy the three related workflows **in one `deploy()` call** so the relations
resolve inside the batch (VAL-14):

```python
eng.deploy(
    "examples/Requisition.json",
    "examples/Application.json",
    "examples/InterviewRound.json",
)
```

Now create the tree. A child is created with `parent_id` + `relation`; the
relation name must be declared in the parent's `relations` map (DEF-07).

```python
req = eng.create_instance("Requisition").instance
app = eng.create_instance("Application", parent_id=req.id, relation="application").instance
rnd = eng.create_instance("InterviewRound", parent_id=app.id, relation="interview").instance

print(req.state, app.state, rnd.state)      # Open Screening Scheduled
```

`Application` only watches its interviews from the `Interviewing` state (that is
where its `child-event` transition starts), so move it there first:

```python
eng.fire(app.id, "pass_screening", actor="rita", roles={"recruiter"})
print(eng.get_instance(app.id).state)      # Interviewing
```

Now move the grandchild. The engine evaluates the **parent's** `child-event`
transitions inside the same transaction (PAR-05), and because the parent's own move
is itself a child change for the level above it, the reaction **climbs the tree**:

```python
result = eng.fire(rnd.id, "submit_feedback", actor="ivan", roles={"interviewer"})

print(eng.get_instance(rnd.id).state)      # Completed
print(eng.get_instance(app.id).state)      # Hired      ← Application reacted
print(eng.get_instance(req.id).state)      # Filled     ← Requisition reacted too

print([(f.depth, f.to_state) for f in result.parent_firings])
# [(1, 'Hired'), (2, 'Filled')]            ← depth 1 = parent, depth 2 = grandparent
```

The climb walks `parent_id` upwards and stops at any of:

- the root (an instance with no parent),
- a level whose definition has **no** matching `child-event` transition for that
  relation, or
- a level that did not actually move (for example PAR-09 held it back because a
  child is still active — see the note below).

Two guards keep a malformed tree safe: the walk is capped at
`MAX_PROPAGATION_DEPTH` (5, matching VAL-15's nesting limit) and an instance is
never evaluated twice in one climb, so a `parent_id` cycle cannot loop. The whole
climb runs in the one transaction, so the grandchild's change and every ancestor
reaction commit or roll back together.

Each hop still writes its own history row, so the chain is fully auditable:

```python
for h in eng.get_history(app.id):
    print(h.from_state, "->", h.to_state, h.trigger, h.udf)
# None -> Screening create None
# Screening -> Interviewing manual screen_applicant
# Interviewing -> Hired child-event evaluate_interview_results
```

> **Reactions stay explicit.** Nothing is inferred: a grandparent only moves if its
> definition declares a `child-event` transition for the relation its child fills.
> The recursion decides *how far* a change travels; the definitions decide *what*
> each level does when it arrives.

> **A parent that cannot legally finish (PAR-09).** A parent may not enter a
> terminal state while any of its children is still running. On the **child-event**
> path a blocked reaction is skipped, not raised: a rule about the parent must not
> undo a legitimate child step, so the climb simply stops there. On a **manual**
> action or a **timer** it raises `ParentHasLiveChildren`. Either way the escape
> hatch is the same and lives in the parent's UDF:
>
> ```python
> @reg.register("close_requisition")
> def close_requisition(ctx, engine):
>     engine.cancel_children("application")    # finish each live child first
>     return "Closed"
> ```
>
> `cancel_children` fires the given action on every child that has not finished,
> in the same transaction, so if one refuses, the parent's move rolls back too.

### A parent reacts however the child moved

A `child-event` transition does not care *how* the child changed state. A manual
`fire()`, a timer fired by the scheduler, and a `child-event` moving the child all
run PAR-05 the same way, in the child's own transaction. So an interview that
simply **times out** still notifies its `Application` parent:

```python
from datetime import timedelta

clock.now += timedelta(days=8)          # past InterviewRound's P7D no-show timer
eng.run_scheduler_once()

print(eng.get_instance(rnd.id).state)   # Failed   ← the timer moved the child
print(eng.get_instance(app.id).state)   # the parent reacted (see below)
```

What the parent lands on is up to its UDF. A naive stub that always returns
`"Hired"` will mark a no-show as hired, which is wrong — so read the child's
outcome, exactly as PAR-07 intends (joins read outcomes, never state names):

```python
@reg.register("evaluate_interview_results")
def evaluate_interview_results(ctx, engine):
    interviews = engine.children("interview")          # the ChildRefs
    if all(i.is_terminal and i.outcome == "passed" for i in interviews):
        return "Hired"
    return "Rejected"
```

With that UDF, a timed-out interview makes the application `Rejected`:

```python
print(eng.get_instance(app.id).state)   # Rejected
```

And a parent's move is a *real* state change, not just a column update. The
parent UDF's `ctx` edits are stored, its `engine.enqueue_effect(...)` calls reach
the outbox, and entering a state with a timer transition arms that timer:

```python
# a parent that moves into a state with an `after` transition
eng.fire(kid.id, "go", actor="a", roles={"r"})
print(eng.get_instance(parent.id).state)          # Watching
print(len(eng.timers.pending_for(parent.id)))     # 1  ← armed by the child-event move
clock.now += timedelta(hours=3)
eng.run_scheduler_once()
print(eng.get_instance(parent.id).state)          # TimedOut
```

This was the source of six issues, now covered by `tests/test_parent_propagation.py`:

| # | Bug (before the fix) | Now |
|---|---|---|
| 1 | a timer-fired child change never reached the parent | the scheduler runs PAR-05 too |
| 2 | the parent UDF's `ctx` edits were discarded | stored, with the history row |
| 3 | the parent UDF's outbox effects were dropped | committed to `effect_outbox` |
| 4 | a parent could land in a timed state with no timer | its timer is armed |
| 5 | a timer UDF calling `engine.children()` crashed (`backend` was `None`) | the scheduler shares the engine's handle backend |
| 6 | a change stopped at the direct parent; the grandparent never heard | the climb is recursive, capped at `MAX_PROPAGATION_DEPTH` with a cycle guard |

Bug 5 is why a `child-event` UDF that reads `engine.children(...)` works identically
whether the child moved by `fire()` or by a timer. Issue 6 is the recursion: a move
at any level is a child change for the level above it, so one `fire()` can ripple to
the root.

---

## Timers

Timer transitions fire from the scheduler, not from `fire()`. A timer is armed
on state entry and cancelled on exit (TIM-02).

```python
from datetime import datetime, timedelta, timezone

class Clock:
    def __init__(self):
        self.now = datetime(2026, 1, 1, 9, 0, tzinfo=timezone.utc)
    def __call__(self):
        return self.now

clock = Clock()
eng = Engine.build(registry=reg, clock=clock)        # injectable clock (TIM-11)
eng.deploy("examples/InterviewRound.json")

inst = eng.create_instance("InterviewRound").instance
print(eng.get_instance(inst.id).state)               # Scheduled
print(eng.run_scheduler_once().fired)                # 0 — not due yet

clock.now += timedelta(days=8)                       # P7D elapsed
print(eng.run_scheduler_once().fired)                # 1
print(eng.get_instance(inst.id).state)               # Failed  (interview_no_show)
```

In production, run the scheduler as its own process:

```python
eng.run_scheduler_forever(interval_seconds=5)        # or call run_scheduler_once() on your own cadence
```

Several workers may run at once: timers are claimed with `FOR UPDATE SKIP LOCKED`
and guarded by a state-entry token, so a timer cannot double-fire (TIM-06, TIM-07).

### Several timers on one state

A state may declare more than one timer transition — "remind after 2 days,
auto-reject after 7" — and **both are armed** (TIM-02):

```python
"transitions": [
    {"from": ["Onboarding"], "targets": ["Expired"], "udf": "remind",
     "trigger": "timer", "after": "P2D"},
    {"from": ["Onboarding"], "targets": ["Expired"], "udf": "reject",
     "trigger": "timer", "after": "P7D"},
]
```

`eng.timers.pending_for(inst.id)` returns **two** timers. The earlier one fires
first; its move out of the state cancels the other. Arming the *same* transition
twice for the same visit is still idempotent — the old row is cancelled, not
duplicated. The identity of a timer is `(instance, state entry, transition)`, not
just the state entry.

The state-entry token is `{entry_seq}@{instant}`. `entry_seq` is a per-instance
counter incremented on **every** entry, so two visits to a state are
distinguishable even when they begin in the same microsecond — which is the
normal case under an injected clock, and easy to hit with a fast self loop.

---

## Running against PostgreSQL

```bash
cp .env.example .env          # set DATABASE_URL=postgresql://user:pass@host:5432/db
workflow-engine migrate       # must run before the app starts
workflow-engine check         # schema version + connectivity
```

Then build the engine from settings instead of the in-memory defaults:

```python
from workflow_engine import Engine

eng = Engine.from_settings(registry=reg, migrate_schema=False)
```

`from_settings()` reads `DATABASE_URL` (and `WORKFLOW_SCHEMA`) and wires the SQL
adapters — PostgreSQL or a file SQLite. With no `DATABASE_URL` it logs a warning
and falls back to in-memory (D-05).

Schema changes are Alembic revisions in `migrations/versions/`, never hand-edited
SQL:

```bash
alembic revision -m "add index on state_timer"
alembic upgrade head
```

`workflow-engine reset` drops this project's tables and re-migrates — it is
destructive and meant for local development.

---

## Audit, idempotency and retention

**History is append-only.** `instance_history` records `from`, `to`, `action`,
`trigger`, `udf`, `actor`, idempotency key, a `ctx` snapshot, and the timestamp.
It also records the caller's `inputs` so the row explains *why* a move happened:

```python
eng.fire(
    inst.id, "submit", actor="alice", roles={"author"},
    inputs={"comment": "looks good", "priority": 2},
)
print(eng.get_history(inst.id)[-1].inputs)     # {'comment': 'looks good', 'priority': 2}
```

`inputs` is audit metadata only — it is **not** merged into `ctx`, so the UDF
never sees it.

**Idempotency.** Pass the same key and a repeated call returns the earlier result
and changes nothing (TRN-04):

```python
a = eng.fire(inst.id, "submit", actor="alice", roles={"author"}, idempotency_key="k-1")
b = eng.fire(inst.id, "submit", actor="alice", roles={"author"}, idempotency_key="k-1")
print(b.replayed)                              # True
print(len(eng.get_history(inst.id)))           # unchanged
```

**Retention (PER-07).** Snapshots are redacted, never deleted. Set a window and
call `redact_history()` periodically:

```python
# WORKFLOW_HISTORY_RETENTION_DAYS=30 in .env, or pass it to Engine.build(...)
eng.redact_history()                 # clears ctx on rows older than the window
```

The row, its from/to/action/trigger/udf/actor and timestamp survive; only the
`ctx` payload is emptied and the row is marked `redacted=True`. In PostgreSQL an
append-only trigger permits exactly this one update and refuses every other
rewrite and every delete.

**Failed attempts** are stored outside the rolled-back transaction, so a failed
UDF never erases its audit trail (TRN-06 / PER-03). Read them from the store or
via the reports the store exposes (`failed_attempts`).

---

## Masking sensitive fields (SEC-05)

Dotted paths, with `*` matching one level of a mapping or a sequence. Masking is
applied to every **stored** snapshot — history, failed-attempt details and the
transfer row — and never to the live `ctx` a UDF reads.

```python
engine = Engine(Config(
    dsn=os.environ["DATABASE_URL"],
    mask_fields=("ssn", "candidate.email", "payment.*.card"),
    mask_marker="***",        # default; set mask_hash=True for SHA-256
))
```

The same settings come from the environment:

```bash
WORKFLOW_MASK_FIELDS=ssn,candidate.email,payment.*.card
WORKFLOW_MASK_MARKER=***
WORKFLOW_MASK_HASH=0
```

A path that does not exist is a no-op, an existing `None` becomes the marker, and
a missing nested level does not raise. The engine never logs `ctx`, so no second
masking path is needed for logs.

## Metrics (OPS-02)

`engine.metrics()` is a read-only, JSON-serialisable dict; no per-instance labels
and no dependency:

```python
m = engine.metrics()
m["instances_by_workflow_and_state"]["DocumentApproval"]["Draft"]
m["time_in_state"]["DocumentApproval"]["UnderReview"]["oldest_seconds"]
m["timers"]["overdue"]["InterviewRound"]
m["failed_attempts"]["Payment"]["authorize_payment"]

print(engine.metrics_prometheus())     # optional Prometheus text format
```

The queries are served by the indexes added in schema revision `0008`. An empty
database returns zeros, and terminal instances are excluded from time-in-state.

## Structured fire logs (OPS-03)

Every transition attempt writes exactly one record to the
`workflow_engine.fire` logger — manual, timer, child-event, replay, refusal and
failure alike:

```
workflow fire ok workflow=DocumentApproval Draft->UnderReview action=submit
trigger=manual udf=submit_for_review actor=alice duration_ms=0.4
```

The record carries `instance_id, workflow, workflow_version, action, trigger,
actor, from_state, to_state, udf, duration_ms, result, error_code,
idempotent_replay, run_id` in `record.workflow_engine` (ready for a JSON
formatter). It never includes `ctx`, `inputs` or a masked field. `result` is
`ok`, `rejected` or `failed`; refusals log at WARNING and failures at ERROR. A
broken log handler cannot roll back a transition.

---

## Separating runs (run_id)

If you run the same workflow twice, the two executions are otherwise one pile told
apart only by `created_at` — no field says "these four instances are run 2", and
when something fails you cannot tell which run it belonged to. `run_id` fixes that
(SEC-06): pass it when you create an instance and every row written for it carries
the same id.

```python
run = eng.create_instance("Requisition", ctx={"role": "Backend"}, run_id="run-2026-01-01")
app = eng.create_instance(
    "Application",
    parent_id=run.instance.id,
    relation="application",
    ctx={"resume_score": 80},
)                                       # children INHERIT the parent's run_id
eng.fire(app.id, "pass_screening", actor="rita", roles={"recruiter"})
```

Now each run can be read on its own:

```python
eng.list_instances(run_id="run-2026-01-01").total     # 2, this run only
eng.list_history(run_id="run-2026-01-01")             # every transition in this run
eng.list_failed_attempts(run_id="run-2026-01-01")     # what broke in this run
eng.list_runs()                                       # ['run-2026-01-01', ...]
```

Running it a second time with a different id leaves the first untouched:

```python
eng.create_instance("Requisition", run_id="run-2026-01-02")
eng.list_instances(run_id="run-2026-01-01").total     # still 2
eng.list_instances(run_id="run-2026-01-02").total     # 1
eng.list_instances().total                            # 3 — nothing filters by default
```

What the id is attached to, and how it behaves:

| Row | `run_id` | Notes |
|---|---|---|
| `workflow_instance` | yes | fixed at creation, survives every state change |
| `instance_history` | yes | copied from the instance, so a report reads one run directly |
| `failed_attempt` | yes | a failure is attributable to the run that caused it |
| `effect_outbox` | column exists | **not populated yet** — an effect comes from a UDF outcome; do not assume it is attributable |

Rules worth knowing:

- **`deploy()` is idempotent.** Deploying the same JSON twice is a no-op, so
  re-running an example, a fixture or a container against a persistent database
  works. Deploying a *different* body on an already-published version still raises:
  published definitions are immutable (VER-02); publish the change as a new version.
- **Children inherit.** A child created without a `run_id` takes its parent's, so a
  run stays one coherent pile even across the hierarchy. Pass one explicitly to
  override.
- **`run_id` is identity, not metadata.** A state change never rewrites it, and
  `replace_instance` will not let a hand-rebuilt record drop it.
- **It is durable identity, not ctx.** PER-07 retention redacts `ctx`; it can never
  erase a `run_id`, so run separation survives retention.
- **Optional.** Leave it out and nothing changes: rows have `run_id = NULL` and the
  unscoped listings return everything. This is not multi-tenancy enforcement — it
  is a scope you can filter and report on.
- **Format.** Starts with a letter or digit, then letters/digits/`_ . : -`, up to
  128 characters. A timestamp-shaped id (`2026-01-01T09:00`) or a tenant slug is
  fine.

The demo does this automatically: each `python examples/demo.py --auto` run gets
its own id, prints it, and ends with a listing that shows only that run.

---

## The definition format

```json
{
  "name": "DocumentApproval",
  "version": 1,
  "relations": {},
  "states": [
    {"name": "Draft", "is_start_state": true},
    {"name": "UnderReview", "label": "Under Review", "stage": "review"},
    {"name": "Approved", "is_end_state": true, "outcome": "approved"}
  ],
  "transitions": [
    {"from": ["Draft"], "targets": ["UnderReview"], "udf": "submit_for_review",
     "trigger": "manual", "action": "submit", "allowedRoles": ["author"]},
    {"from": ["UnderReview"], "targets": ["Approved"], "udf": "decide",
     "trigger": "manual", "action": "approve", "allowedRoles": ["reviewer"]},
    {"from": ["UnderReview"], "targets": ["Approved"], "udf": "expire",
     "trigger": "timer", "after": "P7D"}
  ]
}
```

**State** fields: `name`, `is_start_state`, `is_end_state`, `label`, `stage`,
`outcome` (end states only), `form_id` (opaque, the engine never reads it).

**Transition** fields by trigger:

| `trigger` | required | forbidden |
|---|---|---|
| `manual` | `action`, non-empty `allowedRoles` | `after`, `relation` |
| `timer` | `after` (ISO-8601 duration, e.g. `P7D`, `PT1H`) | `action`, `relation` |
| `child-event` | `relation` (must be declared in `relations`) | `action`, `after` |

`from` may be a single state name or a list; a list expands into one transition
per source state at load time (DEF-06).

---

## Common mistakes

| Symptom | Cause | Fix |
|---|---|---|
| `PublishBlocked` with `UNKNOWN_UDF` | a definition names a UDF that is not registered | register it, or fix the name |
| `PublishBlocked` with `UNKNOWN_RELATION_WORKFLOW` | `relations` points at a workflow that is neither published nor in the same `deploy()` batch | deploy the child workflow in the same call |
| `TransitionNotAllowed` | no manual transition with that `action` leaves the current state | check `available_actions()` first |
| `NotAuthorized` | the caller's roles do not intersect `allowedRoles` | pass the right roles |
| `TerminalInstanceState` | the instance already reached an end state | nothing to do — it is finished |
| `ParentNotActive` | trying to create a child of an instance that already finished | create children while the parent is active |
| `ParentHasLiveChildren` | you tried to finish a parent whose child is still running (PAR-09) | let the child finish, or `engine.cancel_children("kid")` first |
| `InvalidRelation` | the `relation` is not declared in the parent's `relations` | add it to the parent definition |
| `ConcurrencyConflict` | two callers moved the same instance at once | re-read the instance and retry |
| A timer "never fires" | you never ran the scheduler | call `run_scheduler_once()` / `run_scheduler_forever()` |
| `check` exits 2 | no DSN configured | pass `--dsn`, set `DATABASE_URL`, or use `--allow-memory` |
| Startup says "no workflow schema" | you migrated `public` but configured `schema="workflow"` | migrate with the same `--schema` |
| A sensitive field is visible in history | it is not in `mask_fields` | add its dotted path (live `ctx` stays unmasked by design) |
| `WORKFLOW_DB_DRIVER` does nothing | it was removed | the driver is inferred from the DSN scheme |

---

## What is where

| Package | Spec section | Contents |
|---|---|---|
| `workflow_engine/schema/` | DEF-01→10 | definition models, published JSON Schema, loader |
| `workflow_engine/validation/` | VAL-01→20 | pure validators, structured `Issue`s, publish gate |
| `workflow_engine/udf/` | UDF-01→10 | registry, executor + contract, narrow handle, outbox |
| `workflow_engine/versioning/` | VER-01→10 | lifecycle rules, `DefinitionStore` port, memory + SQL adapters |
| `workflow_engine/instances/` | INS, TRN, PAR, TIM | instance service, transitions, parents, timers, scheduler |
| `workflow_engine/instances/masking.py` | SEC-05 | dotted-path masking for stored snapshots |
| `workflow_engine/instances/metrics.py` | OPS-02 | the metrics read model + Prometheus text renderer |
| `workflow_engine/observability.py` | OPS-03 | the one structured record per fire attempt |
| `workflow_engine/init_wizard.py` | T-09 | the opt-in `init` wizard; never runs on import |
| `workflow_engine/db/` | PER | adapter ports, connection pool, SQLite + PostgreSQL, settings |
| `workflow_engine/migrations/` | PER-06 | Alembic revisions, shipped as package data |
| `workflow_engine/engine.py` | API-02 | `Engine`, `build`, `from_settings`, module-level functions |
| `workflow_engine/config.py` | API-01 | `Config`: DSN, schema, pool, ctx limit |
| `workflow_engine/cli.py` | API-03 | the `workflow-engine` command |
| `workflow_engine/testing/` | TST | `FakeClock`, `in_memory_engine`, `temporary_schema`, pytest plugin |
| `workflow_engine/viz.py` | VIZ-01→10 | Mermaid, DOT, hierarchy, invalid-draft marking |
| `workflow_engine/http.py` | API-03 | optional thin HTTP layer (no framework dependency) |
| `workflow_engine/grants.sql` | PER-08 | the application-role grant template |
| `examples/` | DEF-10 | the five definitions, `udfs.py`, and `demo.py` |
| `docs/erd.md`, `docs/erd.html` | PER | entity-relationship diagrams of the seven tables |
| `tests/` | TST | one test per requirement, plus store contract suites |

Each package follows the same shape: `errors` → vocabulary (`model`) → **port**
(Protocol) → **in-memory reference adapter** → **contract suite** → **rules**
(the service) → spec-named tests. That is why nothing needs a database to be
tested, and why pointing it at PostgreSQL only swaps two files.

---

## Callbacks and internal transitions

A UDF decides *where* the instance goes. A **callback** is a side effect that
cannot change that — a separate registry, so a callback can never redirect a
transition by returning a state name.

```python
from workflow_engine import register_callback

@register_callback("notify_finance")
def notify_finance(ctx, engine):
    engine.enqueue_effect("webhook", {"url": "https://...", "body": ctx})
```

```json
{
  "from": ["Initiated"], "targets": ["Authorized"], "udf": "authorize_payment",
  "trigger": "manual", "action": "authorize", "allowedRoles": ["finance"],
  "before": ["log_attempt"],
  "afterCallbacks": ["notify_finance"]
}
```

| Hook | When | May edit ctx |
|---|---|---|
| `before` (transition) | before the UDF, in the source state | yes |
| `on_exit` (state) | before the UDF, in the source state | yes |
| `afterCallbacks` (transition) | after the UDF, before the write | yes |
| `on_enter` (state) | after the UDF, before the write | yes |

Order: `before` → `on_exit` → **UDF** → `afterCallbacks` → `on_enter`.

Everything runs **inside the transition's transaction**. A callback that raises
rolls the whole move back — state change, history row and all — exactly like a
failing UDF. `on_enter` does *not* fire when an instance is created in that
state; only an actual entry counts.

Timer-fired moves run the same hooks, so a definition behaves identically whether
a human or the clock caused the change.

### Internal transitions

`"internal": true` records the event **without moving**:

```json
{ "from": ["Working"], "targets": ["Working"], "udf": "note",
  "trigger": "manual", "action": "note", "allowedRoles": ["r"],
  "internal": true, "afterCallbacks": ["bump_retry_count"] }
```

No state change, no `on_enter`/`on_exit`, no timer re-arm — but a history row with
`trigger: "internal"`, so the event is auditable. Use it for "something happened
here": a retry counter, an audit ping, a note.

`export_graph` renders a definition without running it. It works on a **draft
that would not pass validation** — that is the point: you look at it and see what
is wrong.

```python
print(engine.export_graph("DocumentApproval"))            # Mermaid stateDiagram-v2
print(engine.export_graph("DocumentApproval", fmt="dot")) # Graphviz DOT
print(engine.export_hierarchy("Requisition"))             # the workflow tree
```

```mermaid
stateDiagram-v2
    state "Screening" as Screening
    state "Hired [outcome: hired]" as Hired
    [*] --> Screening
    Screening --> Rejected : reject_screening [recruiter]
    Screening -.-> Rejected : P14D / expire_screening
    Interviewing -.-> Hired : interview / evaluate_interview_results
```

| What | How it appears |
|---|---|
| start / end | `[*]` markers; DOT uses `circle` / `doublecircle` |
| outcome | in the end state's label |
| manual edge | `action [role1/role2]` |
| timer edge | dotted, labelled with the ISO duration |
| child-event edge | dotted, labelled with the relation |
| unreachable / dead end | marked in the label; DOT also colours the node red |
| one instance | `instance_id=` marks the current state and the path taken |

SVG/PNG rendering needs the optional dependency:

```bash
pip install "workflow-engine[viz]"
```

```python
from workflow_engine.viz import render
render(engine.export_graph("Doc", fmt="dot"), fmt="svg")
```

The core never imports graphviz; without the extra it says so.

### Where the diagrams go

`export_graph` returns a **string** — right for a REPL, useless for a wiki. To
write files:

```python
engine.export_to("docs/diagrams")        # every workflow, 4 text formats
```

or from the command line:

```bash
workflow-engine viz examples/*.json --out docs/diagrams
```

| Format | File | Needs Graphviz |
|---|---|---|
| `mermaid` | `.mmd` | no |
| `dot` | `.dot` | no |
| `html` | `.html` | **no** — renders Mermaid in the browser |
| `md` | `.md` | no — a fenced Mermaid block |
| `svg` / `png` | `.svg` / `.png` | **yes** (`dot` binary + Python package) |

`html` is the one to open: a self-contained page with the diagram, a legend, and
the DOT source in a collapsible section.

This repo's own output is committed at **[`docs/diagrams/`](docs/diagrams/)** —
open `docs/diagrams/index.html`. Regenerate with:

```bash
uv run python docs/diagrams/generate.py
```

A test (`tests/test_viz_output.py`) fails if the committed `.mmd` files drift from
what the current renderer produces, so those diagrams cannot go stale silently.

---

## Tests

```bash
pytest -q                                        # full suite; PostgreSQL tests run when DATABASE_URL is set
pytest -q tests/test_postgres_integration.py     # the real-server tests
pytest -q tests/test_schema_isolation.py         # `schema=` keeps tables out of public
pytest -q tests/test_config_and_engine.py        # Config -> Engine, and the startup check
PACKAGING_TEST=1 pytest -q tests/test_packaging.py   # builds a wheel, installs it in a venv
pytest -q tests/test_real_use_bugs.py            # bugs only a real SQLite file exposed
pytest -q tests/test_run_segregation.py          # SEC-06 run scoping
pytest -q tests/test_readme_example.py           # proves this README's example still runs
pytest -q tests/test_masking.py                  # SEC-05
pytest -q tests/test_metrics.py                  # OPS-02
pytest -q tests/test_fire_logging.py             # OPS-03
pytest -q tests/test_cli_schema.py               # T-01/T-02 on real PostgreSQL
pytest -q tests/test_init_wizard.py              # T-09
```

The PostgreSQL integration tests drop and recreate this project's tables before
each run, so do not point `DATABASE_URL` at a database whose data you care about.
The `schema=` tests use their own disposable schemas and leave `public` alone.

Testing your own workflows: see [Testing your own workflows](#testing-your-own-workflows).

---

## Guarantees worth knowing

- **Definitions are immutable once published**, enforced by the service and by a
  PostgreSQL trigger — a hand-written `UPDATE` is refused too (VER-02).
- **History is append-only**, enforced by a trigger; retention redacts snapshots
  instead of deleting rows (PER-02, PER-07, PER-08).
- **A transition is one transaction**: the UDF runs, the state moves, the history
  row is written, and timers re-arm together (TRN-05).
- **A failed UDF rolls back everything** and the attempt is recorded outside the
  rolled-back transaction, so the audit trail survives (TRN-06).
- **Timers cannot double-fire**: claimed with `FOR UPDATE SKIP LOCKED`, guarded by
  the state-entry token that armed them (TIM-06, TIM-07). The token includes a
  per-instance entry counter, so two visits in the same microsecond are still
  told apart.
- **A state may arm several timers at once**, one per timer transition, and
  re-arming one transition is idempotent (TIM-02).
- **A parent cannot finish while a child is running** (PAR-09). The check is at
  the shared commit step, so it applies to a manual action, a timer and a child
  event alike. To close a parent deliberately, cancel its children first in the
  same UDF — `engine.cancel_children("kid")` — which fires each child's action in
  the same transaction.
- **An instance is pinned to its version forever**, even after that version is
  retired; running instances carry on (VER-06, VER-07).
- **A child change always reaches its ancestors**, however the child moved —
  manual, timer or child event (PAR-05). The reaction climbs the whole tree in one
  transaction, depth-capped and cycle-guarded, and each parent's move stores its
  UDF's `ctx`/effects and re-arms its timers, exactly like a normal transition.
- **Runs stay separate**: every instance, history row and failed attempt can carry
  a `run_id`, so two executions of the same workflow never blend and a failure is
  attributable to the run that caused it (SEC-06).
- **Idempotency**: a repeated `fire` with the same key returns the earlier result
  and changes nothing (TRN-04).
- **Nothing is deleted**: finished instances are flagged (`completed`), timers are
  cancelled by status, and outbox effects are closed by `delivered_at`.
- **The library is a guest in your database**: importing it opens nothing and
  creates nothing; `Engine(Config())` will not adopt a stray `DATABASE_URL` unless
  you ask with `env_fallback=True`; `schema=` puts every table (and
  `alembic_version`) in your chosen schema; and `Engine(...)` refuses to start
  against a schema revision it does not understand rather than failing mid-flight.
- **One connection per transaction**: the engine checks a connection out of the
  pool for each scope, which is what makes the failed-attempt log (`PER-03`)
  genuinely independent of the transaction that rolled back.
- **Only `workflow_engine` is installed**: no `db`, `schema` or `udf` package lands
  in your `site-packages`.
- **Schema setup is one flag**: `--schema` / `WORKFLOW_SCHEMA` creates the schema,
  puts the tables and `alembic_version` inside it, and `reset`/grants never touch
  `public`.
- **Masking is opt-in and snapshot-only**: a configured path never appears in a
  stored history, failed-attempt or transfer row; the live `ctx` is untouched.
- **One log record per fire attempt, never with `ctx`**: success at INFO, refusal
  at WARNING, failure at ERROR; a broken handler cannot undo a committed move.
- **Metrics are read-only and index-backed**: `engine.metrics()` needs SELECT and
  uses the `0008` indexes; an empty database returns zeros.
