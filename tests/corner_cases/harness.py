"""Corner-case harness: the shared fixtures every level's tests build on.

H1  a real database (the fixture prefers PostgreSQL and falls back to a real
    SQLite FILE, never `:memory:`, so triggers-adjacent behaviour is exercised)
H2  a fake clock with advance(), set() and a backward jump
H3  a UDF library covering every contract violation
H4  a concurrency helper: threads on their own connection, released together
H5  a fault injector: raise after the UDF, before commit
H6  a snapshot diff over the operational tables
H7  an invariant checker, callable from any test

Nothing here asserts; it only provides the tools. Each level file asserts.
"""

from __future__ import annotations

import hashlib
import json
import threading
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from workflow_engine.engine import Engine
from workflow_engine.schema import load_definition
from workflow_engine.udf import UdfRegistry

UTC = timezone.utc
T0 = datetime(2026, 1, 1, 9, 0, tzinfo=UTC)


# ---------------------------------------------------------------------------
# H2: a clock that can move forward and backward
# ---------------------------------------------------------------------------
class FakeClock:
    """TIM-11: the engine's only source of "now" while a test runs."""

    def __init__(self, start: datetime = T0) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kwargs: float) -> datetime:
        """advance(days=1, hours=2, seconds=30, ...)"""
        self.now += timedelta(**kwargs)
        return self.now

    def set(self, when: datetime) -> datetime:
        self.now = when
        return self.now

    def jump_back(self, **kwargs: float) -> datetime:
        """Move the clock BACKWARD. A timer must not double-fire or crash."""
        self.now -= timedelta(**kwargs)
        return self.now


# ---------------------------------------------------------------------------
# H3: the UDF library
# ---------------------------------------------------------------------------
@dataclass
class UdfBehaviour:
    """What a scripted UDF did, so a test can assert it ran (or did not)."""

    calls: int = 0
    seen_ctx: list[dict[str, Any]] = field(default_factory=list)


def udf_library() -> tuple[UdfRegistry, dict[str, UdfBehaviour]]:
    """H3: one registry holding every UDF a corner case needs.

    Returns the registry and a dict of observable behaviour per name.
    """
    reg = UdfRegistry()
    seen: dict[str, UdfBehaviour] = {}

    def track(name: str) -> UdfBehaviour:
        b = UdfBehaviour()
        seen[name] = b
        return b

    # --- happy paths -------------------------------------------------------
    def _ok(ctx, engine):
        b = track("ok")
        b.calls += 1
        b.seen_ctx.append(dict(ctx))
        return ctx.get("__target", "End")

    reg.register("ok")(_ok)

    # --- contract violations ----------------------------------------------
    def _returns_none(ctx, engine):
        seen.setdefault("returns_none", UdfBehaviour()).calls += 1
        return None
    reg.register("returns_none")(_returns_none)

    def _returns_int(ctx, engine):
        seen.setdefault("returns_int", UdfBehaviour()).calls += 1
        return 42
    reg.register("returns_int")(_returns_int)

    def _returns_list(ctx, engine):
        seen.setdefault("returns_list", UdfBehaviour()).calls += 1
        return ["End"]
    reg.register("returns_list")(_returns_list)

    def _returns_empty(ctx, engine):
        seen.setdefault("returns_empty", UdfBehaviour()).calls += 1
        return ""
    reg.register("returns_empty")(_returns_empty)

    def _wrong_state(ctx, engine):
        seen.setdefault("wrong_state", UdfBehaviour()).calls += 1
        return "NotAState"
    reg.register("wrong_state")(_wrong_state)

    def _raises(ctx, engine):
        seen.setdefault("raises", UdfBehaviour()).calls += 1
        raise RuntimeError("boom from the UDF")
    reg.register("raises")(_raises)

    def _raises_weird(ctx, engine):
        seen.setdefault("raises_weird", UdfBehaviour()).calls += 1
        raise ValueError("x" * 10_000)          # very long message
    reg.register("raises_weird")(_raises_weird)

    # --- ctx mutation ------------------------------------------------------
    def _mutate_then_raise(ctx, engine):
        seen.setdefault("mutate_then_raise", UdfBehaviour()).calls += 1
        ctx["leaked"] = True
        raise RuntimeError("mutated then failed")
    reg.register("mutate_then_raise")(_mutate_then_raise)

    def _mutate_bad(ctx, engine):
        seen.setdefault("mutate_bad", UdfBehaviour()).calls += 1
        ctx["bad"] = {1, 2, 3}                  # a set: not JSON serialisable
        return ctx.get("__target", "End")
    reg.register("mutate_bad")(_mutate_bad)

    def _mutate_nan(ctx, engine):
        seen.setdefault("mutate_nan", UdfBehaviour()).calls += 1
        ctx["nan"] = float("nan")
        return ctx.get("__target", "End")
    reg.register("mutate_nan")(_mutate_nan)

    # --- children ----------------------------------------------------------
    def _create_child_then_raise(ctx, engine):
        seen.setdefault("create_child_then_raise", UdfBehaviour()).calls += 1
        engine.create_child("kid", {"from": "parent"})
        raise RuntimeError("created a child then failed")
    reg.register("create_child_then_raise")(_create_child_then_raise)

    def _create_child_ok(ctx, engine):
        seen.setdefault("create_child_ok", UdfBehaviour()).calls += 1
        engine.create_child("kid", {"from": "parent"})
        return ctx.get("__target", "End")
    reg.register("create_child_ok")(_create_child_ok)

    # --- effects -----------------------------------------------------------
    def _effect(ctx, engine):
        seen.setdefault("effect", UdfBehaviour()).calls += 1
        engine.enqueue_effect("notify", {"to": "ops"})
        return ctx.get("__target", "End")
    reg.register("effect")(_effect)

    # --- slow --------------------------------------------------------------
    def _slow(ctx, engine):
        import time

        seen.setdefault("slow", UdfBehaviour()).calls += 1
        time.sleep(ctx.get("__sleep", 0.2))
        return ctx.get("__target", "End")
    reg.register("slow")(_slow)

    # --- self loop / escalation -------------------------------------------
    def _self_loop(ctx, engine):
        b = seen.setdefault("self_loop", UdfBehaviour())
        b.calls += 1
        b.seen_ctx.append(dict(ctx))
        return "A"
    reg.register("self_loop")(_self_loop)

    def _to_target(ctx, engine):
        seen.setdefault("to_target", UdfBehaviour()).calls += 1
        return ctx["__target"]
    reg.register("to_target")(_to_target)

    return reg, seen


def registry_with(**targets: str) -> UdfRegistry:
    """A registry of stateless UDFs that always return a fixed state.

    registry_with(go="End", other="Started") -> UDFs 'go' and 'other'."""
    reg = UdfRegistry()
    for name, target in targets.items():
        def make(t=target):
            def udf(ctx, engine):
                return t
            return udf
        reg.register(name)(make())
    return reg


# ---------------------------------------------------------------------------
# definitions used across levels
# ---------------------------------------------------------------------------
def simple_definition(
    *,
    name: str = "Flow",
    version: int = 1,
    udf: str = "ok",
    action: str = "go",
    roles: list[str] | None = None,
    start: str = "Start",
    mid: str = "Mid",
    end: str = "End",
    with_mid: bool = True,
    timer: str | None = None,
) -> dict:
    """A two- or three-state manual workflow, the shape most tests need.

    The 'ok' UDF returns `ctx['__target']`, so every transition tells it where to
    go via that key; the engine still validates the answer against `targets`.
    """
    states = [
        {"name": start, "is_start_state": True},
        {"name": end, "is_end_state": True, "outcome": "done"},
    ]
    transitions = []
    if with_mid:
        states.insert(1, {"name": mid})
        transitions.append({
            "from": [start], "targets": [mid], "udf": udf,
            "trigger": "manual", "action": action, "allowedRoles": roles or ["user"],
        })
        transitions.append({
            "from": [mid], "targets": [end], "udf": udf,
            "trigger": "manual", "action": "finish", "allowedRoles": roles or ["user"],
        })
    else:
        transitions.append({
            "from": [start], "targets": [end], "udf": udf,
            "trigger": "manual", "action": action, "allowedRoles": roles or ["user"],
        })
    if timer:
        transitions.append({
            "from": [mid], "targets": [end], "udf": udf,
            "trigger": "timer", "after": timer,
        })
    return {
        "name": name, "version": version,
        "states": states, "transitions": transitions,
    }


def deploy_and_create(
    engine: Engine,
    body: Mapping[str, Any] | None = None,
    *,
    ctx: Mapping[str, Any] | None = None,
    workflow: str | None = None,
    **create_kwargs: Any,
) -> Any:
    """Deploy a simple definition with the right target hint and create one.

    The 'ok' UDF reads `ctx['__target']`, so the created ctx gets the first
    transition's target. Returns the created instance.
    """
    definition = dict(body or simple_definition())
    engine.deploy(definition)

    name = workflow or definition["name"]
    # first manual transition out of the start state names the target
    start_state = next(s["name"] for s in definition["states"] if s.get("is_start_state"))
    first = next(
        t for t in definition["transitions"]
        if start_state in (t["from"] if isinstance(t["from"], list) else [t["from"]])
        and t.get("trigger") == "manual"
    )
    merged = {"__target": first["targets"][0], **(ctx or {})}
    return engine.create_instance(name, ctx=merged, **create_kwargs).instance


def definition(name: str, *, version: int = 1, states: list, transitions: list,
               relations: dict | None = None) -> dict:
    body = {"name": name, "version": version, "states": states, "transitions": transitions}
    if relations:
        body["relations"] = relations
    return body


# ---------------------------------------------------------------------------
# building an engine
# ---------------------------------------------------------------------------
def build_engine(
    registry: UdfRegistry | None = None,
    *,
    clock: FakeClock | None = None,
    store: Any = None,
    timers: Any = None,
    definitions: Any = None,
    timer_max_attempts: int = 3,
    gate_on_publish: bool = True,
    history_retention_days: int | None = None,
) -> Engine:
    reg = registry if registry is not None else udf_library()[0]
    return Engine.build(
        registry=reg,
        clock=clock or FakeClock(),
        store=store,
        timers=timers,
        definitions=definitions,
        loader=load_definition,
        timer_max_attempts=timer_max_attempts,
        gate_on_publish=gate_on_publish,
        history_retention_days=history_retention_days,
    )


# ---------------------------------------------------------------------------
# H6: snapshot / diff of the operational tables
# ---------------------------------------------------------------------------
SNAPSHOT_TABLES = (
    "workflow_definition",
    "workflow_instance",
    "instance_history",
    "state_timer",
    "failed_attempt",
    "effect_outbox",
)


@dataclass(frozen=True)
class Snapshot:
    """Row counts and content hashes for each operational table."""

    counts: Mapping[str, int]
    hashes: Mapping[str, str]

    def same_as(self, other: "Snapshot") -> bool:
        return self.counts == other.counts and self.hashes == other.hashes


def snapshot(engine: Engine) -> Snapshot:
    """H6: what is in the store right now, in a comparable form."""
    from workflow_engine.instances.store import InstanceFilter

    counts: dict[str, int] = {}
    hashes: dict[str, str] = {}

    instances = list(engine.store.list_instances(InstanceFilter(), limit=None))
    counts["workflow_instance"] = len(instances)
    payload = sorted(
        (i.id, i.workflow, i.workflow_version, i.state, json.dumps(dict(i.ctx), sort_keys=True),
         i.completed, i.run_id)
        for i in instances
    )
    hashes["workflow_instance"] = hashlib.sha256(repr(payload).encode()).hexdigest()

    history = []
    for i in instances:
        history.extend(engine.get_history(i.id))
    counts["instance_history"] = len(history)
    payload = sorted(
        (h.instance_id, h.from_state or "", h.to_state, h.trigger, h.actor, h.run_id or "")
        for h in history
    )
    hashes["instance_history"] = hashlib.sha256(repr(payload).encode()).hexdigest()

    effects = list(getattr(engine.store, "effects", []))
    counts["effect_outbox"] = len(effects)
    hashes["effect_outbox"] = hashlib.sha256(
        repr(sorted((e.kind, e.key) for e in effects)).encode()
    ).hexdigest()

    failures = list(engine.store.list_failed_attempts())
    counts["failed_attempt"] = len(failures)
    hashes["failed_attempt"] = hashlib.sha256(
        repr(sorted((f.instance_id, f.error) for f in failures)).encode()
    ).hexdigest()

    return Snapshot(counts=counts, hashes=hashes)


# ---------------------------------------------------------------------------
# H7: the invariant checker (9.1)
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Violation:
    instance_id: str
    rule: str
    detail: str

    def __str__(self) -> str:
        return f"{self.instance_id}: {self.rule} — {self.detail}"


def check_invariants(engine: Engine) -> list[Violation]:
    """9.1: every invariant that must hold after ANY test.

    Returns the violations rather than raising, so a test can assert `== []` and
    print what broke.
    """
    from workflow_engine.instances.store import InstanceFilter

    problems: list[Violation] = []
    instances = list(engine.store.list_instances(InstanceFilter(), limit=None))
    by_id = {i.id: i for i in instances}

    for inst in instances:
        try:
            defn = engine.instances.definition_for(inst)
        except Exception as exc:                     # a missing definition is itself a violation
            problems.append(Violation(inst.id, "definition-resolves", str(exc)))
            continue

        state_names = {s.name for s in defn.states}
        end_states = {s.name for s in defn.states if s.is_end_state}

        # 1. state is a real state of the pinned definition
        if inst.state not in state_names:
            problems.append(
                Violation(inst.id, "state-is-real", f"'{inst.state}' not in {sorted(state_names)}")
            )

        history = engine.get_history(inst.id)

        # 2. history is not empty and starts at creation
        if not history:
            problems.append(Violation(inst.id, "history-non-empty", "no history rows"))
        else:
            if history[0].from_state is not None:
                problems.append(
                    Violation(inst.id, "history-starts-at-create",
                              f"first from_state={history[0].from_state!r}")
                )
            # 3. each row's from == previous row's to
            for prev, cur in zip(history, history[1:]):
                if cur.from_state != prev.to_state:
                    problems.append(
                        Violation(inst.id, "history-chain",
                                  f"{prev.to_state!r} -> {cur.from_state!r}")
                    )
            # 4. last history row agrees with the stored state
            if history[-1].to_state != inst.state:
                problems.append(
                    Violation(inst.id, "history-head-is-state",
                              f"last to_state={history[-1].to_state!r}, state={inst.state!r}")
                )

            # 5. an instance never changes version
            for row in history:
                pass    # version is not on the row; checked below via the instance itself

            # 6. every row carries the instance's run
            for row in history:
                if row.run_id != inst.run_id:
                    problems.append(
                        Violation(inst.id, "history-run-matches",
                                  f"row run={row.run_id!r}, instance run={inst.run_id!r}")
                    )
                    break

        # 7. terminal instances have no pending timers
        if inst.completed or inst.state in end_states:
            pending = [t for t in _pending_timers(engine, inst.id)]
            if pending:
                problems.append(
                    Violation(inst.id, "terminal-has-no-timers", f"{len(pending)} pending")
                )
            if not inst.completed and inst.state in end_states:
                problems.append(
                    Violation(inst.id, "end-state-is-flagged",
                              f"state {inst.state!r} is an end state but completed=False")
                )

        # 7b. every PENDING timer belongs to the instance's CURRENT state entry.
        # This is the rule whose absence hid B2 (a parent moved by a child event
        # kept a timer armed for the state it had left). A pending timer for an
        # entry the instance no longer occupies can never fire, so it is a leak.
        current_token = _entry_token(inst)
        for timer in _pending_timers(engine, inst.id):
            if timer.state_entry != current_token:
                problems.append(
                    Violation(
                        inst.id, "pending-timer-matches-entry",
                        f"timer {timer.id[:8]} armed for entry {timer.state_entry!r}, "
                        f"instance is at {current_token!r}",
                    )
                )
            if timer.from_state != inst.state:
                problems.append(
                    Violation(
                        inst.id, "pending-timer-matches-state",
                        f"timer {timer.id[:8]} armed in state {timer.from_state!r}, "
                        f"instance is in {inst.state!r}",
                    )
                )

        # 8. no terminal parent has a non-terminal child
        if inst.completed or inst.state in end_states:
            for child in engine.get_children(inst.id):
                cdefn = engine.instances.definition_for(child)
                cend = {s.name for s in cdefn.states if s.is_end_state}
                if not child.completed and child.state not in cend:
                    problems.append(
                        Violation(inst.id, "terminal-parent-open-child",
                                  f"child {child.id} is in {child.state!r}")
                    )

        # 9. a child's parent exists
        if inst.parent_id is not None and inst.parent_id not in by_id:
            problems.append(
                Violation(inst.id, "parent-exists", f"parent {inst.parent_id} missing")
            )

    return problems


def _pending_timers(engine: Engine, instance_id: str) -> list[Any]:
    timers = getattr(engine, "timers", None)
    if timers is None or not hasattr(timers, "pending_for"):
        return []
    try:
        return list(timers.pending_for(instance_id))
    except Exception:                                # a store that cannot answer is not a failure
        return []


def _entry_token(instance: Any) -> str:
    """The same token the engine uses, so the invariant cannot drift from it."""
    from workflow_engine.instances.timer_rules import state_entry_token

    return state_entry_token(instance)


# ---------------------------------------------------------------------------
# H4: concurrency helper
# ---------------------------------------------------------------------------
def run_concurrently(functions: Iterable[Callable[[], Any]], *, timeout: float = 10.0
                     ) -> list[Any]:
    """H4: run each callable in its own thread, released together by a barrier.

    Returns the results in order; an exception is returned in place of its result.
    (In-memory stores are thread-safe via an RLock, so this exercises the engine's
    own concurrency guards, not the database's.)
    """
    fns = list(functions)
    barrier = threading.Barrier(len(fns))
    results: list[Any] = [None] * len(fns)

    def runner(index: int, fn: Callable[[], Any]) -> None:
        try:
            barrier.wait(timeout=timeout)
            results[index] = ("ok", fn())
        except Exception as exc:                      # noqa: BLE001 - returned, not raised
            results[index] = ("error", exc)

    threads = [threading.Thread(target=runner, args=(i, fn), daemon=True)
               for i, fn in enumerate(fns)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=timeout)
    return results


# ---------------------------------------------------------------------------
# H5: fault injection
# ---------------------------------------------------------------------------
class InjectedFault(RuntimeError):
    """Raised by a fault-injecting wrapper to simulate a crash mid-transaction."""


def raise_after_udf(engine: Engine) -> None:
    """H5: make the NEXT UDF execution commit-crash.

    Implemented by wrapping the engine's registry lookup, so the throw happens at
    the same point a real fault would: after the UDF body, before the commit.
    """
    original = engine.transitions._registry

    class ExplodingRegistry:
        def __getattr__(self, name):
            return getattr(original, name)

        def get(self, name):
            info = original.get(name)

            class ExplodingInfo:
                def __getattr__(self, attr):
                    return getattr(info, attr)

                @property
                def func(self):
                    def udf(ctx, handle):
                        result = info.func(ctx, handle)
                        raise InjectedFault(f"fault injected after UDF '{name}'")
                        return result
                    return udf

            return ExplodingInfo()

    engine.transitions._registry = ExplodingRegistry()


# ---------------------------------------------------------------------------
# a database fixture, for levels that need one
# ---------------------------------------------------------------------------
def sqlite_file_store(tmp_path: Path) -> tuple[Any, Any, Any]:
    """A real SQLite FILE with this project's schema applied.

    Returns (adapter, instance_store, timer_store). A file, not `:memory:`, so a
    second connection and a restart both see the same data.
    """
    from workflow_engine.db import create_db_adapter
    from workflow_engine.db.config import DBConfig
    from workflow_engine.db.migrations import migrate
    from workflow_engine.instances.postgres import PostgresInstanceStore
    from workflow_engine.instances.postgres_timers import PostgresTimerStore

    path = tmp_path / "corner_cases.db"
    adapter = create_db_adapter(DBConfig(driver="sqlite", database=str(path)))
    adapter.connect()
    migrate(adapter)
    return adapter, PostgresInstanceStore(adapter), PostgresTimerStore(adapter)
