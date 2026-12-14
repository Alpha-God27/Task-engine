"""API-02 / TIM-13: the module-level functions the spec names.

Everything up to here has been methods on services, which keeps the rules
testable but does not match the surface tasks.md promises. This module is the
thin facade that does:

    engine = Engine.from_settings()            # reads .env / DATABASE_URL
    engine.validate_definition(defn)
    engine.save_draft(body); engine.publish(...)
    engine.create_instance("Doc", ctx={...})
    engine.available_actions("i-1", {"reviewer"})
    engine.fire("i-1", "approve", actor="alice", roles={"reviewer"})
    engine.get_instance("i-1"); engine.get_history("i-1"); engine.get_children("i-1")
    engine.run_scheduler_once()
    engine.run_scheduler_forever()

Module-level wrappers (fire, create_instance, ...) live at the bottom and use a
module default engine, for the "import the library and call a function" style
API-01 asks for.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from workflow_engine.instances.children import EngineBackend
from workflow_engine.instances.memory import InMemoryInstanceStore
from workflow_engine.instances.scheduler import Scheduler, SchedulerReport
from workflow_engine.instances.service import InstanceService
from workflow_engine.instances.store import InstanceFilter, InstanceStore, Page
from workflow_engine.instances.timer_memory import InMemoryTimerStore
from workflow_engine.instances.timers import TimerStore
from workflow_engine.instances.transitions import FireResult, TransitionService
from workflow_engine.schema import load_definition
from workflow_engine.udf.registry import UdfRegistry, default_registry
from workflow_engine.validation.gate import PublishGate
from workflow_engine.versioning.errors import DefinitionNotFound, InvalidStatusTransition
from workflow_engine.versioning.memory import InMemoryDefinitionStore
from workflow_engine.versioning.model import DefinitionRef, Status, StoredDefinition
from workflow_engine.versioning.service import DefinitionService, PublishResult, SaveResult
from workflow_engine.versioning.store import DefinitionStore

log = logging.getLogger("workflow_engine.engine")


def _as_definition_source(value: Mapping[str, Any] | str | Path) -> Mapping[str, Any] | str | Path:
    """A string that names an existing file is a path, not JSON text.

    `load_definition` already reads a Path from disk and parses a str as JSON.
    `deploy("examples/Doc.json")` was documented as accepting a path but a str is
    parsed as JSON, so it failed with "Invalid JSON text". Resolving an existing
    path here makes the documented call work while leaving genuine JSON strings
    untouched.
    """
    if isinstance(value, str) and not value.lstrip().startswith(("{", "[")):
        candidate = Path(value)
        if candidate.is_file():
            return candidate
    return value


@dataclass
class Engine:
    """Every piece wired together, with the spec's function names on it.

    `Engine(Config(...))` is the documented way for a host application to build
    one. `Engine.build(...)` remains for tests and for callers that supply their
    own adapters, and `Engine.from_settings()` reads the environment.
    """

    definitions: DefinitionService
    instances: InstanceService
    transitions: TransitionService
    scheduler: Scheduler
    registry: UdfRegistry
    store: InstanceStore
    timers: TimerStore
    clock: Callable[[], datetime]
    #: PER-07: age after which history ctx snapshots are redacted. None = keep.
    history_retention_days: int | None = None
    #: The adapter this engine opened, when it was built from a Config. `close()`
    #: releases its pool; an engine handed its stores has no adapter here and
    #: close() is a no-op, because the caller owns what it passed in.
    adapter: Any = None

    def __init__(self, config: Any = None, **kwargs: Any) -> None:
        """Build from a `Config`, or accept the already-wired services.

        Two entry points, one object: `Engine(Config(...))` is what a host
        application writes; `Engine(store=..., timers=...)` is what the wiring
        code and tests already use. Keeping both on one class means there is no
        second engine type that can drift from this one.
        """
        from workflow_engine.config import Config

        if isinstance(config, Config):
            built = config.build_engine()
            self.__dict__.update(built.__dict__)
            return
        if config is not None:
            raise TypeError(
                "Engine() takes a Config (or no argument and keyword services), "
                f"got {type(config).__name__}"
            )
        required = (
            "definitions", "instances", "transitions", "scheduler",
            "registry", "store", "timers", "clock",
        )
        missing = [name for name in required if name not in kwargs]
        if missing:
            raise TypeError(
                "Engine() is missing required services: " + ", ".join(missing)
                + ". Build one with Engine(Config(...)) or Engine.build(...)."
            )
        for name in required:
            setattr(self, name, kwargs.pop(name))
        self.history_retention_days = kwargs.pop("history_retention_days", None)
        self.adapter = kwargs.pop("adapter", None)
        if kwargs:
            raise TypeError(f"Engine() got unexpected arguments: {', '.join(kwargs)}")

    def close(self) -> None:
        """Release the connection pool, if this engine opened one.

        Safe to call twice. An engine built with caller-supplied stores does not
        own its connections, so this does nothing for it.
        """
        adapter, self.adapter = self.adapter, None
        if adapter is not None:
            try:
                adapter.disconnect()
            except Exception:      # noqa: BLE001 - closing must not raise on teardown
                pass

    def __enter__(self) -> "Engine":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    # ============================================================ definitions
    def load_definitions(self, source: str | Path) -> PublishResult:
        """Deploy every *.json definition in a directory, or one file.

        The one call the setup flow names: `engine.load_definitions("workflows/")`.
        Files are deployed as one batch, so a definition may reference a sibling
        being deployed at the same time (VAL-14). Already-published identical
        bodies are left alone, so running it twice is safe.
        """
        path = Path(source)
        if path.is_dir():
            files = sorted(p for p in path.glob("*.json") if p.is_file())
            if not files:
                raise FileNotFoundError(f"no *.json definitions in {path}")
            return self.deploy(*files)
        if path.is_file():
            return self.deploy(path)
        raise FileNotFoundError(f"no such definition file or directory: {path}")

    # ================================================================ section 4
    def save_draft(self, body: Mapping[str, Any]) -> SaveResult:
        return self.definitions.save_draft(body)

    def publish(self, *refs: DefinitionRef) -> PublishResult:
        return self.definitions.publish(*refs)

    def retire(self, ref: DefinitionRef) -> StoredDefinition:
        return self.definitions.retire(ref)

    def latest_published(self, name: str):
        return self.definitions.latest_published(name)

    def list_draft_revisions(self, name: str, version: int):
        """PER-02: the recorded writes to a draft version, oldest first."""
        return self.definitions.list_draft_revisions(DefinitionRef(name, version))

    def deploy(self, *bodies: Mapping[str, Any] | str | Path) -> PublishResult:
        """The one call that matters: take JSON and make it runnable.

        Accepts dicts, JSON strings or file paths (DEF-10). Saves each as a
        draft, runs the publish gate over all of them at once (so a batch can
        reference its siblings under VAL-14), and publishes.

        DEPLOY IS IDEMPOTENT. Deploying the same definition twice is a no-op, not
        an error: a version that is already published with an identical body is
        left alone. This matters because running an example, a fixture or a
        container twice against a persistent database is normal, and the old
        behaviour failed the second time with DefinitionImmutable. If the version
        is already published with a DIFFERENT body that is a real conflict —
        published definitions are immutable (VER-02), so the caller must create
        the next version instead. That case still raises.

        Raises PublishBlocked with the findings if the gate rejects anything;
        nothing is published in that case.
        """
        parsed = [load_definition(_as_definition_source(b)) for b in bodies]

        refs: list[DefinitionRef] = []
        for definition in parsed:
            ref = DefinitionRef(definition.name, definition.version)
            if self._already_deployed(ref, definition.model_dump(by_alias=True)):
                continue                      # idempotent: identical, published
            self.definitions.save_draft(definition.model_dump(by_alias=True))
            refs.append(ref)
        if not refs:
            # everything was already deployed; report the current state
            published = tuple(
                stored for stored in (
                    self.definitions.get(DefinitionRef(d.name, d.version))
                    for d in parsed
                ) if stored is not None
            )
            return PublishResult(published=published, warnings=())
        return self.definitions.publish(*refs)

    def _already_deployed(self, ref: DefinitionRef, body: Mapping[str, Any]) -> bool:
        """True when `ref` is already published with exactly this body.

        A different body on a published version is NOT "already deployed": that is
        a mutation of an immutable version and must surface to the caller.
        """
        import json

        current = self.definitions.get(ref)
        if current is None or current.status is not Status.PUBLISHED:
            return False

        def canonical(value: Any) -> str:
            from workflow_engine.versioning.model import thaw

            return json.dumps(thaw(value), sort_keys=True, separators=(",", ":"))

        if canonical(current.body) == canonical(body):
            return True
        raise InvalidStatusTransition(
            f"{ref} is already published with a different body; published "
            "definitions are immutable (VER-02) — publish the change as a new "
            "version instead"
        )

    # ================================================================ section 5
    def create_instance(
        self,
        workflow: str,
        *,
        ctx: Mapping[str, Any] | None = None,
        parent_id: str | None = None,
        relation: str | None = None,
        start_state: str | None = None,
        actor: str = "system",
        run_id: str | None = None,
    ):
        return self.instances.create_instance(
            workflow,
            ctx=ctx,
            parent_id=parent_id,
            relation=relation,
            start_state=start_state,
            actor=actor,
            run_id=run_id,
        )

    def get_instance(self, instance_id: str):
        return self.instances.get_instance(instance_id)

    def get_history(self, instance_id: str):
        return self.instances.get_history(instance_id)

    # ================================================================ SEC-06
    def list_history(self, *, run_id: str | None = None, limit: int | None = None, offset: int = 0):
        """History across instances, optionally scoped to one run."""
        return self.instances.list_history(run_id=run_id, limit=limit, offset=offset)

    def list_runs(self) -> list[str]:
        """Every distinct run id present, newest first."""
        return self.instances.list_runs()

    def list_failed_attempts(self, *, run_id: str | None = None):
        """Failures, optionally scoped to one run."""
        return self.instances.list_failed_attempts(run_id=run_id)

    def get_children(self, instance_id: str, relation: str | None = None):
        return self.instances.get_children(instance_id, relation)

    # ================================================================ PER-07
    def redact_history(self, *, older_than_days: int | None = None, limit: int | None = None) -> int:
        """PER-07: age out history ctx snapshots, keeping every audit row.

        Uses the configured retention window unless one is given. Nothing is
        deleted: only ctx is emptied and the row is marked redacted, so
        from/to/action/trigger/udf/actor/timestamp and inputs survive.

        Returns how many snapshots were redacted. A no-op when no window is set.
        """
        days = self.history_retention_days if older_than_days is None else older_than_days
        if days is None:
            return 0
        from datetime import timedelta

        cutoff = self.clock() - timedelta(days=days)
        redact = getattr(self.store, "redact_history_ctx", None)
        if redact is None:
            raise NotImplementedError(
                f"{type(self.store).__name__} does not implement redact_history_ctx"
            )
        return redact(older_than=cutoff, limit=limit)

    def list_instances(self, **kwargs: Any) -> Page:
        return self.instances.list_instances(**kwargs)

    # ================================================================ section 6
    def available_actions(self, instance: Any, roles: Any = None):
        return self.transitions.available_actions(instance, roles)

    def fire(
        self,
        instance: Any,
        action: str,
        *,
        actor: str,
        roles: Any = None,
        idempotency_key: str | None = None,
        inputs: Mapping[str, Any] | None = None,
    ) -> FireResult:
        return self.transitions.fire(
            instance,
            action,
            actor=actor,
            roles=roles,
            idempotency_key=idempotency_key,
            inputs=inputs,
        )

    # ================================================================ section 8
    def run_scheduler_once(self, *, limit: int = 10) -> SchedulerReport:
        """TIM-13: one claim-and-fire pass."""
        return self.scheduler.run_once(limit=limit)

    def run_scheduler_forever(
        self,
        *,
        interval_seconds: float = 1.0,
        limit: int = 10,
        on_report: Callable[[SchedulerReport], None] | None = None,
    ) -> None:
        """TIM-13: run until stop_scheduler() is called."""
        self.scheduler.run_forever(
            interval_seconds=interval_seconds, limit=limit, on_report=on_report
        )

    def stop_scheduler(self) -> None:
        self.scheduler.stop()

    # ================================================================ OPS-01
    def find_stuck(self, *, older_than: timedelta = timedelta(hours=1)) -> list["Stuck"]:
        """OPS-01: non-terminal instances idle past the threshold, with failed timers.

        The method form of the module-level `find_stuck`, so `engine.find_stuck()`
        works without passing the engine back in.
        """
        return find_stuck(older_than=older_than, engine=self)

    # ================================================================ OPS-02
    def metrics(self, *, now: Any = None) -> dict[str, Any]:
        """OPS-02: read-only counts for dashboards and health checks.

        A plain dict (D-03), so it serialises to JSON without a dependency. Uses
        each store's indexed aggregate when available and falls back to the public
        listing API for a custom adapter.
        """
        from workflow_engine.instances.metrics import collect

        return collect(self, now=now)

    def metrics_prometheus(self, *, now: Any = None) -> str:
        """OPS-02 / D-03: the same metrics in Prometheus text exposition format."""
        from workflow_engine.instances.metrics import to_prometheus_text

        return to_prometheus_text(self.metrics(now=now))

    # ================================================================ VIZ
    def export_graph(
        self,
        name: str,
        *,
        fmt: str = "mermaid",
        instance_id: str | None = None,
        version: int | None = None,
    ) -> str:
        """VIZ-01/02: draw a definition as Mermaid (`fmt="mermaid"`) or DOT.

        Works on a draft that would not pass validation — that is the point of
        VIZ-07: look at it, see the unreachable and dead-end states marked.

        `instance_id` overlays one instance: its current state and the path it has
        taken (VIZ-06). Without it the graph is the definition alone.
        """
        from workflow_engine.viz import build_graph, to_dot, to_mermaid

        defn = self._definition_for_export(name, version)
        instance = None
        history = None
        if instance_id is not None:
            instance = self.get_instance(instance_id)
            history = self.get_history(instance_id)

        graph = build_graph(defn, instance=instance, history=history)
        if fmt == "mermaid":
            return to_mermaid(graph)
        if fmt == "dot":
            return to_dot(graph)
        raise ValueError(f"fmt must be 'mermaid' or 'dot', got {fmt!r}")

    def export_hierarchy(self, name: str, *, fmt: str = "mermaid") -> str:
        """VIZ-08: the workflow tree — workflows as nodes, relations as edges."""
        from workflow_engine.viz import build_hierarchy, hierarchy_to_mermaid

        root = build_hierarchy(name, resolve=self._definition_for_export)
        if fmt == "mermaid":
            return hierarchy_to_mermaid(root)
        raise ValueError(f"fmt must be 'mermaid', got {fmt!r}")

    def export_to(
        self,
        output_dir: str | Path,
        *,
        names: list[str] | None = None,
        formats: tuple[str, ...] = ("mermaid", "dot", "html", "md"),
        hierarchy: str | None = None,
        instance_id: str | None = None,
    ) -> list[Path]:
        """Write diagrams for several workflows into a directory (VIZ output).

        `export_graph` hands back a string; this is the call that leaves files
        behind. Defaults to the four text formats, which need no Graphviz.

        `names` defaults to every workflow the definition store knows about.
        `hierarchy` also writes a tree diagram for that workflow.
        """
        from workflow_engine.viz import build_graph, build_hierarchy, write_graph

        if names is None:
            names = self._all_workflow_names()

        written: list[Path] = []
        for name in names:
            defn = self._definition_for_export(name)
            inst = self.get_instance(instance_id) if instance_id else None
            hist = self.get_history(instance_id) if instance_id else None
            graph = build_graph(defn, instance=inst, history=hist)
            written.extend(
                write_graph(output_dir, name, graph=graph, formats=formats)
            )

        if hierarchy is not None:
            root = build_hierarchy(hierarchy, resolve=self._definition_for_export)
            written.extend(
                write_graph(
                    output_dir, f"{hierarchy}.hierarchy",
                    hierarchy=root, formats=formats,
                )
            )
        return written

    def _all_workflow_names(self) -> list[str]:
        """Every workflow name this engine knows about, drafts included."""
        names: list[str] = []
        store = self.definitions._store  # noqa: SLF001 - the port has list_names
        if hasattr(store, "list_names"):
            names = list(store.list_names())
        return sorted(names)

    def _definition_for_export(self, name: str, version: int | None = None) -> Any:
        """The definition to draw, as a loaded object (with `.states`, `.transitions`).

        In order: the version asked for; else the latest PUBLISHED version; else
        the newest draft. The draft fallback matters — VIZ-07 exists to look at a
        definition that would not pass validation, so requiring it to be published
        first would defeat the purpose.
        """
        if version is not None:
            ref = DefinitionRef(name, version)
        else:
            published = self.definitions.latest_published(name)
            if published is not None:
                ref = DefinitionRef(name, published.version)
            else:
                versions = self.definitions.list_versions(name)
                if not versions:
                    raise DefinitionNotFound(name)
                ref = DefinitionRef(name, max(v.version for v in versions))

        stored = self.definitions.get(ref)
        if stored is None:
            raise DefinitionNotFound(name)
        return load_definition(stored.body)

    # ================================================================ UDF-09
    def verify_live_udfs(self):
        """UDF-09: startup check against real instances."""
        from workflow_engine.instances.live import LiveInstances
        from workflow_engine.udf.usage import verify_live_udfs

        live = LiveInstances(self.store, self.definitions)
        return verify_live_udfs(self.registry, live, also_check=live.also_check())

    # ================================================================ wiring
    @classmethod
    def build(
        cls,
        *,
        definitions: DefinitionStore | None = None,
        store: InstanceStore | None = None,
        timers: TimerStore | None = None,
        registry: UdfRegistry | None = None,
        clock: Callable[[], datetime] | None = None,
        loader: Callable[[Mapping[str, Any]], Any] | None = None,
        gate: Callable[..., Any] | None = None,
        roles: Any = None,
        worker_id: str = "scheduler",
        timer_max_attempts: int = 3,
        timer_stale_seconds: float = 300.0,
        gate_on_publish: bool = True,
        history_retention_days: int | None = None,
        max_ctx_bytes: int | None = None,
        callbacks: Any = None,
        mask_fields: Any = (),
        mask_marker: str = "***",
        mask_hash: bool = False,
    ) -> "Engine":
        """Wire an engine from whatever adapters you supply.

        The defaults are the in-memory ones, so this works with no database.
        Use from_settings() for the .env-driven, database-backed engine.
        """
        def_store = definitions or InMemoryDefinitionStore()
        inst_store = store or InMemoryInstanceStore()
        timer_store = timers or InMemoryTimerStore()
        reg = registry if registry is not None else default_registry

        # The instance service needs definition OBJECTS (.states, .transitions),
        # not the stored mapping. Forgetting this loader is why a freshly
        # published workflow refused to instantiate, so it defaults here rather
        # than being left to the caller.
        loader = loader or load_definition

        # VAL-20 / VAL-10: publish validates the definition AND checks every UDF
        # against the live registry. Wiring it here is what makes publishing
        # meaningful; without a gate, any definition could be published.
        if gate is None and gate_on_publish:
            gate = PublishGate(reg, roles=roles)

        definitions_service = DefinitionService(def_store, loader=loader, gate=gate)
        # SEC-05: one masker, shared by every component that writes history.
        masker = None
        if mask_fields:
            from workflow_engine.instances.masking import Masker

            masker = Masker(mask_fields, marker=mask_marker, hash_values=mask_hash)
        # TIM-11: every component shares one clock. Before, only the scheduler
        # received it, so timers were armed from real time and could never come
        # due under an injected clock in a test.
        instances_service = InstanceService(
            inst_store, definitions_service, clock=clock, masker=masker
        )
        if max_ctx_bytes is not None:
            # INS-07: the size limit is a policy the host sets, so it is threaded
            # through rather than buried as a module constant.
            instances_service = InstanceService(
                inst_store, definitions_service, clock=clock,
                max_ctx_bytes=max_ctx_bytes, masker=masker,
            )
        instances_service.use_timers(timer_store)
        # PAR-02/PAR-10: a UDF needs a backend for create_child/children/etc.
        # The transition service builds one for manual fires; the scheduler needs
        # its own, or a TIMER UDF that calls engine.children() gets None and
        # crashes. Both share one backend: it holds no per-call state, only the
        # store and service it delegates to.
        transitions_service = TransitionService(
            inst_store, instances_service, reg, clock=clock, timers=timer_store,
            masker=masker,
        )
        #: Callbacks named by state/transition hooks; shared with the scheduler so
        #: a timer-fired move runs the same callbacks as a manual one.
        transitions_service._callbacks = callbacks
        backend = EngineBackend(
            inst_store,
            instances_service,
            # a child fired from a UDF goes through the same rules as a top-level call
            lambda child_id, action, actor, roles: transitions_service.fire(
                child_id, action, actor=actor, roles=roles
            ),
        )
        transitions_service.use_backend(backend)
        scheduler = Scheduler(
            inst_store,
            timer_store,
            instances_service,
            reg,
            # TIM-11: the scheduler must use the same injectable clock as the
            # rest of the engine, otherwise a test cannot make a timer come due.
            clock=clock,
            worker_id=worker_id,
            max_attempts=timer_max_attempts,
            stale_after=timedelta(seconds=timer_stale_seconds),
            # TIMER UDFs run through the same handle, so they can create and read
            # children exactly like a manual UDF (PAR-05/PAR-06).
            backend=backend,
            callbacks=callbacks,
            masker=masker,
        )
        return cls(
            definitions=definitions_service,
            instances=instances_service,
            transitions=transitions_service,
            scheduler=scheduler,
            registry=reg,
            store=inst_store,
            timers=timer_store,
            clock=clock or (lambda: datetime.now().astimezone()),
            history_retention_days=history_retention_days,
        )

    @classmethod
    def from_settings(
        cls,
        *,
        registry: UdfRegistry | None = None,
        clock: Callable[[], datetime] | None = None,
        roles: Any = None,
        migrate_schema: bool = False,
    ) -> "Engine":
        """Build the engine the way an application should: from .env / DATABASE_URL.

        With a DATABASE_URL this uses the SQL stores (PostgreSQL or file SQLite),
        so JSON you publish is stored for real and instances survive a restart.
        With none, it falls back to in-memory and logs a warning (D-05).
        """
        from workflow_engine.db.errors import ConfigError
        from workflow_engine.db.settings import load_settings

        settings = load_settings()
        reg = registry if registry is not None else default_registry

        if not settings.has_database:
            log.warning(
                "No DATABASE_URL/WORKFLOW_DATABASE_URL configured; using the "
                "in-memory adapters. Instances will not survive this process."
            )
            return cls.build(
                registry=reg, clock=clock, roles=roles,
                mask_fields=settings.mask_fields,
                mask_marker=settings.mask_marker,
                mask_hash=settings.mask_hash,
            )

        config = settings.db_config()
        if migrate_schema and config.driver == "sqlite" and config.database == ":memory:":
            # T-04: Alembic opens its own connection; a second `:memory:` is a
            # different database. Migrating it and then running on the first one
            # would silently leave the engine with no tables.
            raise ConfigError(
                "migrate_schema=True cannot be used with an in-memory SQLite "
                "database; use a file path (sqlite:///workflow.db), PostgreSQL, "
                "or create the schema yourself."
            )

        from workflow_engine.db import create_db_adapter
        from workflow_engine.instances.postgres import SqlInstanceStore
        from workflow_engine.instances.postgres_timers import SqlTimerStore
        from workflow_engine.versioning.postgres import SqlDefinitionStore

        adapter = create_db_adapter(config)
        adapter.connect()

        if migrate_schema:
            from workflow_engine.db.migrations import migrate

            migrate(adapter, schema=settings.schema)

        return cls.build(
            definitions=SqlDefinitionStore(adapter),
            store=SqlInstanceStore(adapter),
            timers=SqlTimerStore(adapter, max_attempts=settings.timer_max_attempts),
            registry=reg,
            clock=clock,
            roles=roles,
            loader=load_definition,
            worker_id=settings.worker_id,
            timer_max_attempts=settings.timer_max_attempts,
            timer_stale_seconds=float(settings.timer_stale_seconds),
            history_retention_days=settings.history_retention_days,
            mask_fields=settings.mask_fields,
            mask_marker=settings.mask_marker,
            mask_hash=settings.mask_hash,
        )


# --------------------------------------------------------------------------
# API-02: module-level functions over a default engine
# --------------------------------------------------------------------------
_default: Engine | None = None


def default_engine() -> Engine:
    """The process-wide engine, built on first use from .env if it exists."""
    global _default
    if _default is None:
        _default = Engine.build()
    return _default


def set_default_engine(engine: Engine | None) -> None:
    """Replace the process-wide engine (used by tests and by application setup)."""
    global _default
    _default = engine


def create_instance(workflow: str, **kwargs: Any):
    return default_engine().create_instance(workflow, **kwargs)


def get_instance(instance_id: str):
    return default_engine().get_instance(instance_id)


def get_history(instance_id: str):
    return default_engine().get_history(instance_id)


def get_children(instance_id: str, relation: str | None = None):
    return default_engine().get_children(instance_id, relation)


def available_actions(instance: Any, roles: Any = None):
    return default_engine().available_actions(instance, roles)


def fire(instance: Any, action: str, **kwargs: Any) -> FireResult:
    return default_engine().fire(instance, action, **kwargs)


def run_scheduler_once(*, limit: int = 10) -> SchedulerReport:
    return default_engine().run_scheduler_once(limit=limit)


def run_scheduler_forever(**kwargs: Any) -> None:
    return default_engine().run_scheduler_forever(**kwargs)


@dataclass(frozen=True)
class Stuck:
    """OPS-01: a non-terminal instance that has not moved for a while."""

    instance: Any
    idle_for: timedelta
    failed_timers: tuple[Any, ...]


def find_stuck(
    *, older_than: timedelta = timedelta(hours=1), engine: Engine | None = None
) -> list[Stuck]:
    """OPS-01: non-terminal instances idle beyond the threshold, with failed timers."""
    eng = engine or default_engine()
    now = eng.clock()
    out: list[Stuck] = []
    failed = {t.instance_id for t in eng.timers.failed()} if hasattr(eng.timers, "failed") else set()

    offset = 0
    while True:
        page = eng.store.list_instances(InstanceFilter(), limit=500, offset=offset)
        for instance in page:
            defn = eng.instances.definition_for(instance)
            if instance.state in {s.name for s in defn.states if s.is_end_state}:
                continue
            idle = now - instance.state_entered_at
            if idle >= older_than:
                timers = ()
                if instance.id in failed and hasattr(eng.timers, "failed"):
                    timers = tuple(t for t in eng.timers.failed() if t.instance_id == instance.id)
                out.append(Stuck(instance=instance, idle_for=idle, failed_timers=timers))
        offset += 500
        if offset >= page.total:
            break
    return out
