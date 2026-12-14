"""OPS-02 / D-03: the metrics API.

`engine.metrics()` returns a plain, JSON-serialisable dictionary. It is a read
model only — it needs SELECT access and never changes a row.

Shape:

    {
      "generated_at": "2026-...",
      "instances_by_workflow_and_state": {workflow: {state: count}},
      "time_in_state": {
          workflow: {
              state: {"oldest_seconds": float, "buckets": {...}}
          }
      },
      "timers": {
          "pending": {workflow: count},
          "overdue": {workflow: count},
          "failed": {workflow: count},
      },
      "failed_attempts": {workflow: {udf_or_empty: count}},
    }

`to_prometheus_text` is an optional renderer: it uses no third-party package, so
there is nothing extra to install and the core stays dependency-light. Labels are
limited to workflow, state and UDF — never an instance id, which would explode
cardinality.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from workflow_engine.instances.store import InstanceFilter

#: Time-in-state buckets, in seconds. `None` means "at least the previous one".
BUCKETS: tuple[tuple[str, float | None], ...] = (
    ("lt_1h", 3_600),
    ("lt_1d", 86_400),
    ("lt_7d", 604_800),
    ("gte_7d", None),
)


def empty_buckets() -> dict[str, int]:
    return {name: 0 for name, _ in BUCKETS}


def bucket_for(seconds: float) -> str:
    for name, limit in BUCKETS:
        if limit is None or seconds < limit:
            return name
    return BUCKETS[-1][0]


def collect(engine: Any, *, now: datetime | None = None) -> dict[str, Any]:
    """Read the metrics from an engine's stores.

    Uses a store's `metrics()` method when it has one; otherwise falls back to
    the public `list_instances()` API so a custom adapter still works (slower,
    but correct and read-only).
    """
    moment = now or engine.clock()
    store = engine.store
    timer_store = getattr(engine, "timers", None)

    if hasattr(store, "metrics"):
        instance_metrics = store.metrics(moment)
    else:
        instance_metrics = _scan_instances(engine, moment)

    timer_metrics = (
        timer_store.metrics(moment) if hasattr(timer_store, "metrics")
        else {"pending": {}, "overdue": {}, "failed": {}}
    )

    return {
        "generated_at": moment.isoformat(),
        "instances_by_workflow_and_state": instance_metrics.get(
            "instances_by_workflow_and_state", {}
        ),
        "time_in_state": instance_metrics.get("time_in_state", {}),
        "timers": timer_metrics,
        "failed_attempts": instance_metrics.get("failed_attempts", {}),
    }


def _scan_instances(engine: Any, now: datetime) -> dict[str, Any]:
    counts: dict[str, dict[str, int]] = {}
    time_in: dict[str, dict[str, dict[str, Any]]] = {}

    offset = 0
    while True:
        page = engine.store.list_instances(InstanceFilter(), limit=500, offset=offset)
        for inst in page:
            counts.setdefault(inst.workflow, {})
            counts[inst.workflow][inst.state] = counts[inst.workflow].get(inst.state, 0) + 1
            if not inst.completed:
                age = max(0.0, (now - inst.state_entered_at).total_seconds())
                entry = time_in.setdefault(inst.workflow, {}).setdefault(
                    inst.state, {"oldest_seconds": age, "buckets": empty_buckets()}
                )
                entry["oldest_seconds"] = max(entry["oldest_seconds"], age)
                entry["buckets"][bucket_for(age)] += 1
        offset += len(page)
        if not page.has_more:
            break

    failed: dict[str, dict[str, int]] = {}
    for attempt in getattr(engine.store, "failed_attempts", []):
        failed.setdefault(attempt.workflow, {})
        key = attempt.udf or ""
        failed[attempt.workflow][key] = failed[attempt.workflow].get(key, 0) + 1

    return {
        "instances_by_workflow_and_state": counts,
        "time_in_state": time_in,
        "failed_attempts": failed,
    }


def to_prometheus_text(metrics: dict[str, Any]) -> str:
    """Render the dict as Prometheus text exposition format (v0.0.4).

    No dependency, no labels that identify an instance.
    """
    lines: list[str] = []

    def sample(name: str, value: float, **labels: str) -> None:
        if labels:
            rendered = ",".join(f'{k}="{v}"' for k, v in sorted(labels.items()))
            lines.append(f"{name}{{{rendered}}} {value}")
        else:
            lines.append(f"{name} {value}")

    instances = metrics.get("instances_by_workflow_and_state", {})
    lines.append("# HELP workflow_instances Number of instances by workflow and state.")
    lines.append("# TYPE workflow_instances gauge")
    for workflow, states in sorted(instances.items()):
        for state, count in sorted(states.items()):
            sample("workflow_instances", count, workflow=workflow, state=state)

    time_in = metrics.get("time_in_state", {})
    lines.append("# HELP workflow_time_in_state_oldest_seconds Age of the oldest live instance.")
    lines.append("# TYPE workflow_time_in_state_oldest_seconds gauge")
    for workflow, states in sorted(time_in.items()):
        for state, details in sorted(states.items()):
            sample(
                "workflow_time_in_state_oldest_seconds",
                details.get("oldest_seconds", 0),
                workflow=workflow, state=state,
            )
            for bucket, count in sorted(details.get("buckets", {}).items()):
                sample(
                    "workflow_time_in_state_bucket",
                    count, workflow=workflow, state=state, bucket=bucket,
                )

    timers = metrics.get("timers", {})
    lines.append("# HELP workflow_timers Number of timers by status and workflow.")
    lines.append("# TYPE workflow_timers gauge")
    for status in ("pending", "overdue", "failed"):
        for workflow, count in sorted(timers.get(status, {}).items()):
            sample("workflow_timers", count, workflow=workflow, status=status)

    failed = metrics.get("failed_attempts", {})
    lines.append("# HELP workflow_failed_attempts Failed transitions by workflow and UDF.")
    lines.append("# TYPE workflow_failed_attempts counter")
    for workflow, udfs in sorted(failed.items()):
        for udf, count in sorted(udfs.items()):
            sample("workflow_failed_attempts", count, workflow=workflow, udf=udf)

    return "\n".join(lines) + "\n"
