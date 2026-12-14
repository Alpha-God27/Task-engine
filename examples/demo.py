"""A real, hands-on console for the example workflows.

This is the "use it like an application" harness: it publishes the JSON in
`examples/`, creates instances, lists what your roles allow, fires transitions,
runs the scheduler, and shows the audit trail. No test framework involved.

    python examples/demo.py                 # interactive menu
    python examples/demo.py --auto          # scripted end-to-end walkthrough
    python examples/demo.py --db sqlite:///demo.db   # persist to a file
    python examples/demo.py --db postgresql://...    # persist to PostgreSQL
    python examples/demo.py --seed          # the menu, pre-loaded with data

Every action goes through the same public API an application would call:
Engine.deploy / create_instance / available_actions / fire / run_scheduler_once /
get_history.
"""

from __future__ import annotations

import argparse
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

# Make the package importable when this file is run directly.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from workflow_engine.engine import Engine                      # noqa: E402
from workflow_engine.instances.model import thaw               # noqa: E402

EXAMPLES = Path(__file__).resolve().parent
EXAMPLE_FILES = ("DocumentApproval", "Requisition", "Application", "InterviewRound", "audit-check")


# ---------------------------------------------------------------------------
# a clock you can wind forward, so timers can be exercised without waiting days
# ---------------------------------------------------------------------------
class DemoClock:
    def __init__(self) -> None:
        self.now = datetime.now(timezone.utc).replace(microsecond=0)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, delta: timedelta) -> None:
        self.now += delta


def new_run_id(prefix: str = "run") -> str:
    """SEC-06: a fresh id for one demo execution.

    Every instance the demo creates carries it, so running the walkthrough twice
    produces two separate piles instead of one pile ordered by time.
    """
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    return f"{prefix}-{stamp}"


# ---------------------------------------------------------------------------
# building an engine from a --db argument
# ---------------------------------------------------------------------------
def build_engine(db_url: str | None, clock: DemoClock, *, reset: bool = False) -> Engine:
    from examples.udfs import build_registry

    registry = build_registry()

    if not db_url:
        return Engine.build(registry=registry, clock=clock)

    os.environ["DATABASE_URL"] = db_url
    from workflow_engine.db import create_db_adapter
    from workflow_engine.db.config import DBConfig
    from workflow_engine.db.migrations import migrate, reset as reset_schema
    from workflow_engine.instances.postgres import SqlInstanceStore
    from workflow_engine.instances.postgres_timers import SqlTimerStore
    from workflow_engine.schema import load_definition
    from workflow_engine.versioning.postgres import SqlDefinitionStore

    config = DBConfig.from_url(db_url)
    adapter = create_db_adapter(config)
    adapter.connect()
    if reset:
        reset_schema(adapter)            # drop this project's tables, then migrate
        print("  (database reset: tables dropped and re-created)")
    else:
        migrate(adapter)                 # tables + triggers, idempotent

    engine = Engine.build(
        definitions=SqlDefinitionStore(adapter),
        store=SqlInstanceStore(adapter),
        timers=SqlTimerStore(adapter),
        registry=registry,
        clock=clock,
        loader=load_definition,
    )
    engine._demo_adapter = adapter        # keep the connection alive
    return engine


def publish_examples(engine: Engine) -> list[str]:
    """Publish each example as its own batch, so one bad file cannot hide others.

    Requisition/Application/InterviewRound are published together because they
    reference one another (VAL-14 allows a relation to point inside the batch).
    """
    published: list[str] = []

    def _publish(names: tuple[str, ...]) -> None:
        paths = [EXAMPLES / f"{n}.json" for n in names]
        result = engine.deploy(*paths)
        published.extend(str(p.ref) for p in result.published)

    _publish(("Requisition", "Application", "InterviewRound"))
    _publish(("DocumentApproval",))
    _publish(("audit-check",))
    return published


# ---------------------------------------------------------------------------
# small presentation helpers
# ---------------------------------------------------------------------------
def line(char: str = "-", width: int = 74) -> None:
    print(char * width)


def heading(text: str) -> None:
    print()
    line("=")
    print(text)
    line("=")


def show_instance(engine: Engine, instance_id: str) -> None:
    inst = engine.get_instance(instance_id)
    print(f"  {inst.id[:8]}  {inst.workflow} v{inst.workflow_version}")
    print(f"    state     {inst.state}")
    print(f"    ctx       {dict(thaw(inst.ctx))}")
    if inst.completed:
        print(f"    finished  {inst.completion_reason}")


def show_history(engine: Engine, instance_id: str) -> None:
    print("  history:")
    for row in engine.get_history(instance_id):
        who = row.actor
        print(
            f"    {row.at:%Y-%m-%d %H:%M}  "
            f"{(row.from_state or '<created>'):>14} -> {row.to_state:<14} "
            f"[{row.trigger}] {who}"
            + (f" ({row.udf})" if row.udf else "")
        )


def show_actions(engine: Engine, instance_id: str, roles: set[str]) -> None:
    actions = engine.available_actions(instance_id, roles)
    if not actions:
        print(f"  available actions for {sorted(roles)}: none")
        return
    print(f"  available actions for {sorted(roles)}:")
    for a in actions:
        print(f"    {a.action:<20} -> {list(a.targets)}  needs {list(a.roles)}")


def find_children(engine: Engine, parent_id: str, relation: str) -> list[str]:
    return [c.id for c in engine.get_children(parent_id, relation)]


def set_ctx(engine: Engine, instance_id: str, **updates) -> None:
    """Merge values into an instance's ctx the way an application would.

    `fire(..., inputs=...)` records what the caller sent on the history row, but a
    UDF only ever sees `ctx` (UDF-02). So a value a UDF must act on — a score, a
    rejection reason — belongs in ctx.
    """
    from dataclasses import replace

    inst = engine.get_instance(instance_id)
    merged = {**dict(thaw(inst.ctx)), **updates}
    with engine.store.transaction() as tx:
        tx.replace_instance(replace(inst, ctx=merged))


# ---------------------------------------------------------------------------
# SEC-06: every instance this demo creates belongs to one run
# ---------------------------------------------------------------------------
class RunScopedEngine:
    """The demo's engine, with a run id applied to every instance it creates.

    This is the smallest honest way to scope a whole session: `create_instance`
    gains the session's run id, and children inherit it automatically. The public
    API is unchanged — an application does the same thing with
    `engine.create_instance(..., run_id=...)` explicitly.
    """

    def __init__(self, engine: Engine, run_id: str) -> None:
        self._engine = engine
        self.run_id = run_id

    def create_instance(self, workflow: str, **kwargs):
        kwargs.setdefault("run_id", self.run_id)
        return self._engine.create_instance(workflow, **kwargs)

    def __getattr__(self, name):
        return getattr(self._engine, name)


# ---------------------------------------------------------------------------
# the scripted end-to-end walkthrough
# ---------------------------------------------------------------------------
def run_auto(engine: Engine, clock: DemoClock) -> None:
    heading("1. publish the example JSON")
    for ref in publish_examples(engine):
        print(f"  published {ref}")

    run_id = new_run_id("demo")
    engine = RunScopedEngine(engine, run_id)
    print(f"  every instance below belongs to run {run_id}")

    # ---------------------------------------------------------------- documents
    heading("2. DocumentApproval — a happy path")
    doc = engine.create_instance(
        "DocumentApproval", ctx={"title": "Q3 Compliance Report"}, actor="priya"
    ).instance
    show_instance(engine, doc.id)

    show_actions(engine, doc.id, {"author"})
    result = engine.fire(doc.id, "submit", actor="priya", roles={"author"},
                         inputs={"note": "please review"})
    print(f"  priya submitted -> {result.to_state}")

    show_actions(engine, doc.id, {"reviewer"})
    result = engine.fire(doc.id, "approve", actor="ravi", roles={"reviewer"})
    print(f"  ravi approved  -> {result.to_state}")
    show_instance(engine, doc.id)
    show_history(engine, doc.id)

    heading("3. DocumentApproval — a rejection with a reason")
    doc2 = engine.create_instance(
        "DocumentApproval", ctx={"title": "Budget Request"}, actor="priya"
    ).instance
    engine.fire(doc2.id, "submit", actor="priya", roles={"author"})
    # the UDF reads the reason from ctx; `inputs` is only the audit note
    set_ctx(engine, doc2.id, reason="missing cost breakdown")
    result = engine.fire(doc2.id, "reject", actor="ravi", roles={"reviewer"},
                         inputs={"note": "see ctx.reason"})
    print(f"  rejected -> {result.to_state} ({thaw(engine.get_instance(doc2.id).ctx)['decision']})")

    heading("4. a manager cannot do an author's action (role check)")
    doc3 = engine.create_instance("DocumentApproval", ctx={"title": "Draft"}).instance
    from workflow_engine.instances.errors import NotAuthorized

    try:
        engine.fire(doc3.id, "submit", actor="mallory", roles={"manager"})
        print("  ERROR: should have been refused")
    except NotAuthorized as exc:
        print(f"  refused as expected: {exc}")

    heading("5. a UDF can refuse a transition (bad data)")
    from workflow_engine.udf.errors import TransitionRejected

    doc4 = engine.create_instance("DocumentApproval", ctx={}).instance   # no title
    try:
        engine.fire(doc4.id, "submit", actor="priya", roles={"author"})
        print("  ERROR: should have been refused")
    except TransitionRejected as exc:
        print(f"  refused as expected: {exc}")
    print(f"  state unchanged: {engine.get_instance(doc4.id).state}")

    heading("6. idempotency — the same request twice")
    doc5 = engine.create_instance("DocumentApproval", ctx={"title": "Retry Me"}).instance
    first = engine.fire(doc5.id, "submit", actor="priya", roles={"author"},
                        idempotency_key="req-42")
    second = engine.fire(doc5.id, "submit", actor="priya", roles={"author"},
                         idempotency_key="req-42")
    print(f"  first  -> {first.to_state} (replayed={first.replayed})")
    print(f"  second -> {second.to_state} (replayed={second.replayed})")
    print(f"  history rows: {len(engine.get_history(doc5.id))} (only one transition was applied)")

    # ---------------------------------------------------------------- hierarchy
    heading("7. Requisition -> Application -> InterviewRound")
    req = engine.create_instance("Requisition", ctx={"role": "Backend Engineer"},
                                 actor="hiring_manager").instance
    app = engine.create_instance("Application", parent_id=req.id, relation="application",
                                 ctx={"candidate_email": "asha@example.test",
                                      "resume_score": 82},
                                 actor="recruiter").instance
    print(f"  requisition {req.id[:8]} in {req.state}")
    print(f"  application {app.id[:8]} in {app.state}")

    engine.fire(app.id, "pass_screening", actor="rita", roles={"recruiter"})
    print(f"  rita passed screening -> {engine.get_instance(app.id).state}")

    rnd = engine.create_instance("InterviewRound", parent_id=app.id, relation="interview",
                                 ctx={"score": 75}, actor="recruiter").instance
    print(f"  interview   {rnd.id[:8]} in {rnd.state}")

    engine.fire(rnd.id, "submit_feedback", actor="ivan", roles={"interviewer"},
                inputs={"note": "score is in ctx"})
    print(f"  ivan scored it   -> {engine.get_instance(rnd.id).state}")
    print(f"  application now  -> {engine.get_instance(app.id).state}")
    print(f"  requisition now  -> {engine.get_instance(req.id).state}   (cascade)")
    show_history(engine, req.id)

    heading("8. a rejected applicant blocks the requisition")
    req2 = engine.create_instance("Requisition", ctx={"role": "Designer"}).instance
    app2 = engine.create_instance("Application", parent_id=req2.id,
                                  relation="application",
                                  ctx={"resume_score": 20}).instance
    engine.fire(app2.id, "reject_screening", actor="rita", roles={"recruiter"})
    print(f"  application -> {engine.get_instance(app2.id).state}")
    print(f"  requisition -> {engine.get_instance(req2.id).state}")

    # ------------------------------------------------------------------- timers
    heading("9. timers — a candidate never shows up")
    print(f"  demo clock is {clock.now:%Y-%m-%d %H:%M}")
    req3 = engine.create_instance("Requisition").instance
    app3 = engine.create_instance("Application", parent_id=req3.id,
                                  relation="application",
                                  ctx={"resume_score": 90}).instance
    engine.fire(app3.id, "pass_screening", actor="rita", roles={"recruiter"})
    rnd3 = engine.create_instance("InterviewRound", parent_id=app3.id,
                                  relation="interview").instance
    print(f"  interview scheduled; scheduler fired={engine.run_scheduler_once().fired}")

    clock.advance(timedelta(days=8))
    print(f"  ... 8 days pass, clock is {clock.now:%Y-%m-%d}")
    report = engine.run_scheduler_once()
    # other instances created earlier may also have timers due; report each one
    for f in report.firings:
        if f.outcome == "fired":
            inst = engine.get_instance(f.instance_id)
            print(f"  timer fired: {inst.workflow} {f.from_state} -> {f.to_state}")
    print(f"  interview   -> {engine.get_instance(rnd3.id).state}")
    print(f"  application -> {engine.get_instance(app3.id).state}")

    heading("10. the audit trail of that cascade")
    for h in engine.get_history(rnd3.id):
        print(f"  interview   {h.from_state} -> {h.to_state} [{h.trigger}]")
    for h in engine.get_history(app3.id):
        print(f"  application {h.from_state} -> {h.to_state} [{h.trigger}] by {h.actor}")

    # ----------------------------------------------------------------- outbox
    heading("11. outbound effects queued by the UDFs")
    effects = getattr(engine.store, "effects", [])
    if not effects:
        print("  (none)")
    for e in effects:
        print(f"  {e.kind:<8} {dict(e.payload)}")

    # ------------------------------------------------------- SEC-06 run report
    heading("12. this whole run, separated from every other run")
    mine = engine.list_instances(run_id=run_id)
    print(f"  run id            {run_id}")
    print(f"  instances in run  {mine.total}")
    for inst in mine:
        flag = " DONE" if inst.completed else ""
        print(f"    {inst.id[:8]}  {inst.workflow:<18} {inst.state:<14}{flag}")
    rows = engine.list_history(run_id=run_id)
    print(f"  history rows      {len(rows)}")
    print(f"  all runs present  {engine.list_runs()}")
    print()
    print("  Run it again and this listing still shows only THIS run:")
    print(f"    engine.list_instances(run_id={run_id!r})")
    print(f"    engine.list_history(run_id={run_id!r})")

    heading("everything above ran through the public API. Try the menu next:")
    print("  python examples/demo.py --seed")


# ---------------------------------------------------------------------------
# the interactive menu
# ---------------------------------------------------------------------------
MENU = """
 1) list instances            2) create a Requisition
 3) create a Document         4) create an Application under a Requisition
 5) create an InterviewRound  6) show one instance
 7) show what my roles allow  8) fire an action
 9) run the scheduler        10) advance the clock
11) show history             12) show queued effects
13) publish the example JSON 14) show only THIS run
15) list every run            q) quit
"""


def _ask(prompt: str, default: str = "") -> str:
    value = input(f"{prompt}{f' [{default}]' if default else ''}: ").strip()
    return value or default


def _pick_instance(engine: Engine, workflow: str | None = None,
                   run_id: str | None = None) -> str | None:
    from workflow_engine.instances.store import InstanceFilter

    flt = InstanceFilter(workflow=workflow, run_id=run_id)
    page = list(engine.store.list_instances(flt, limit=50))
    if not page:
        print("  no instances yet — create one first")
        return None
    if len(page) == 1:
        print(f"  using the only match: {page[0].id[:8]}  {page[0].workflow} {page[0].state}")
        return page[0].id

    for n, i in enumerate(page, 1):
        marker = " (done)" if i.completed else ""
        print(f"  [{n}] {i.id[:8]}  {i.workflow:<18} {i.state}{marker}")
    answer = _ask("  number (or an id prefix)")
    if answer.isdigit() and 1 <= int(answer) <= len(page):
        return page[int(answer) - 1].id
    matches = [i.id for i in page if i.id.startswith(answer)] if answer else []
    if len(matches) != 1:
        print("  need exactly one match")
        return None
    return matches[0]


def run_menu(engine: Engine, clock: DemoClock, seed: bool) -> None:
    heading("workflow engine demo")
    refs = publish_examples(engine)
    print(f"  published {len(refs)} definitions: {', '.join(refs)}")

    # SEC-06: this session writes into one run, so a later session never mixes in
    run_id = new_run_id("menu")
    engine = RunScopedEngine(engine, run_id)
    print(f"  this session is run {run_id}")
    print("  (option 14 lists only this run; option 15 lists every run)")

    if seed:
        req = engine.create_instance("Requisition", ctx={"role": "Backend"}).instance
        engine.create_instance("Application", parent_id=req.id, relation="application",
                               ctx={"candidate_email": "a@example.test",
                                    "resume_score": 75}).instance
        engine.create_instance("DocumentApproval", ctx={"title": "Seeded doc"}).instance
        print("  seeded a requisition (with an application) and a document")

    while True:
        print(MENU)
        choice = _ask("choice", "q").lower()

        if choice in ("q", "quit", "exit"):
            print("bye")
            return

        if choice == "1":
            from workflow_engine.instances.store import InstanceFilter

            scope = _ask(f"  show only this run ({run_id})? y/n", "y").lower()
            flt = InstanceFilter() if scope.startswith("n") else InstanceFilter(run_id=run_id)
            page = engine.store.list_instances(flt, limit=100)
            where = "every run" if scope.startswith("n") else f"run {run_id}"
            print(f"  {page.total} instance(s) in {where}")
            for i in page:
                print(f"  {i.id[:8]}  {i.workflow:<18} {i.state:<14}"
                      f"{' DONE' if i.completed else ''}  run={i.run_id}")

        elif choice == "2":
            role = _ask("role title", "Backend Engineer")
            inst = engine.create_instance("Requisition", ctx={"role": role}).instance
            print(f"  created requisition {inst.id[:8]} in {inst.state}")

        elif choice == "3":
            title = _ask("document title", "Untitled")
            inst = engine.create_instance("DocumentApproval", ctx={"title": title}).instance
            print(f"  created document {inst.id[:8]} in {inst.state}")

        elif choice == "4":
            req_id = _pick_instance(engine, "Requisition")
            if not req_id:
                continue
            score = _ask("resume score", "70")
            inst = engine.create_instance(
                "Application", parent_id=req_id, relation="application",
                ctx={"resume_score": int(score)},
            ).instance
            print(f"  created application {inst.id[:8]} in {inst.state}")

        elif choice == "5":
            app_id = _pick_instance(engine, "Application")
            if not app_id:
                continue
            inst = engine.create_instance(
                "InterviewRound", parent_id=app_id, relation="interview"
            ).instance
            print(f"  created interview {inst.id[:8]} in {inst.state}")

        elif choice == "6":
            iid = _pick_instance(engine)
            if iid:
                show_instance(engine, iid)

        elif choice == "7":
            iid = _pick_instance(engine)
            if iid:
                roles = set(_ask("your roles (comma separated)", "recruiter").split(","))
                show_actions(engine, iid, {r.strip() for r in roles if r.strip()})

        elif choice == "8":
            iid = _pick_instance(engine)
            if not iid:
                continue
            roles = {r.strip() for r in _ask("your roles", "recruiter").split(",") if r.strip()}
            actor = _ask("your name", "demo-user")
            show_actions(engine, iid, roles)
            action = _ask("action")
            if not action:
                continue
            print("  the UDF reads ctx. Leave blank to finish. Examples: score=75  reason=missing docs")
            ctx_update = {}
            while True:
                pair = _ask("  ctx key=value (blank to finish)")
                if not pair:
                    break
                if "=" in pair:
                    k, v = pair.split("=", 1)
                    ctx_update[k.strip()] = _coerce(v.strip())
                else:
                    print("  expected key=value")
            if ctx_update:
                set_ctx(engine, iid, **ctx_update)
            try:
                result = engine.fire(iid, action, actor=actor, roles=roles)
                print(f"  {action} -> {result.to_state}")
            except Exception as exc:                      # noqa: BLE001 - a console reports
                print(f"  refused: {type(exc).__name__}: {exc}")

        elif choice == "9":
            report = engine.run_scheduler_once()
            print(f"  claimed={report.claimed} fired={report.fired} "
                  f"stale={report.stale} rejected={report.rejected} failed={report.failed}")

        elif choice == "10":
            days = float(_ask("advance how many days", "1"))
            clock.advance(timedelta(days=days))
            print(f"  clock is now {clock.now:%Y-%m-%d %H:%M}")

        elif choice == "11":
            iid = _pick_instance(engine)
            if iid:
                show_history(engine, iid)

        elif choice == "12":
            for e in getattr(engine.store, "effects", []):
                print(f"  {e.kind:<8} {dict(e.payload)}")

        elif choice == "13":
            for ref in publish_examples(engine):
                print(f"  published {ref}")

        elif choice == "14":
            mine = engine.list_instances(run_id=run_id)
            rows = engine.list_history(run_id=run_id)
            print(f"  run {run_id}")
            print(f"  instances: {mine.total}   history rows: {len(rows)}")
            for i in mine:
                print(f"    {i.id[:8]}  {i.workflow:<18} {i.state:<14}"
                      f"{' DONE' if i.completed else ''}")
            for h in rows:
                print(f"    {(h.from_state or '<created>'):>14} -> {h.to_state:<14} "
                      f"[{h.trigger}] {h.actor}")

        elif choice == "15":
            runs = engine.list_runs()
            if not runs:
                print("  no run-scoped instances yet")
            for r in runs:
                count = engine.list_instances(run_id=r).total
                rows = len(engine.list_history(run_id=r))
                marker = "  <- this session" if r == run_id else ""
                print(f"  {r:<32} {count:>3} instances, {rows:>3} history rows{marker}")

        else:
            print("  unknown choice")


def _coerce(text: str):
    """Turn '75' into 75 and 'true' into True, so a console value fits the UDF."""
    if text.lower() in ("true", "false"):
        return text.lower() == "true"
    try:
        return int(text)
    except ValueError:
        pass
    try:
        return float(text)
    except ValueError:
        return text


# ---------------------------------------------------------------------------
def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Try the example workflows for real.")
    parser.add_argument("--auto", action="store_true", help="run a scripted walkthrough and exit")
    parser.add_argument("--seed", action="store_true", help="pre-load the menu with data")
    parser.add_argument("--db", default=None,
                        help="sqlite:///demo.db or postgresql://user:pass@host/db")
    parser.add_argument("--reset", action="store_true",
                        help="with --db: drop this project's tables first (destructive)")
    args = parser.parse_args(argv)

    clock = DemoClock()
    engine = build_engine(args.db, clock, reset=args.reset)
    try:
        if args.auto:
            run_auto(engine, clock)
        else:
            run_menu(engine, clock, seed=args.seed)
    finally:
        adapter = getattr(engine, "_demo_adapter", None)
        if adapter is not None:
            adapter.disconnect()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
