"""UDF-07: backward compatibility.

The rule: a breaking change to a UDF gets a NEW UDF NAME and a NEW definition
version. Old instances keep running on the old name, new instances use the new.

Code cannot tell whether a change is breaking, so this module forces a human
decision instead. A manifest file (committed to git) records every UDF's
signature and a hash of its source. CI compares it with the live registry:

    removed          blocking  - definitions pinned to old versions would break
    params_changed   blocking  - the contract changed
    code_changed     review    - was it a bug fix or a breaking change?
    added            info

To acknowledge a reviewed change, regenerate the manifest and commit it.
"""

from __future__ import annotations

import hashlib
import inspect
import json
import textwrap
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from workflow_engine.udf.registry import UdfRegistry

MANIFEST_VERSION = 1

ChangeKind = Literal["removed", "params_changed", "code_changed", "added"]


@dataclass(frozen=True)
class ManifestChange:
    kind: ChangeKind
    udf: str
    message: str

    @property
    def blocking(self) -> bool:
        return self.kind in ("removed", "params_changed")


def _source_hash(func: Any) -> str | None:
    try:
        source = inspect.getsource(inspect.unwrap(func))
    except (OSError, TypeError, ValueError):
        return None
    return hashlib.sha256(textwrap.dedent(source).encode("utf-8")).hexdigest()


def build_manifest(registry: UdfRegistry) -> dict[str, Any]:
    return {
        "manifest_version": MANIFEST_VERSION,
        "udfs": {
            info.name: {
                "params": list(info.params),
                "source_sha256": _source_hash(info.func),
                "replaced_by": info.replaced_by,
            }
            for info in registry.infos()
        },
    }


def save_manifest(registry: UdfRegistry, path: str | Path) -> None:
    Path(path).write_text(
        json.dumps(build_manifest(registry), indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def load_manifest(path: str | Path) -> dict[str, Any]:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def diff_manifests(committed: dict[str, Any], current: dict[str, Any]) -> list[ManifestChange]:
    old, new = committed.get("udfs", {}), current.get("udfs", {})
    changes: list[ManifestChange] = []

    for name in sorted(old.keys() - new.keys()):
        changes.append(ManifestChange(
            "removed", name,
            f"UDF '{name}' was removed, but definitions pinned to older versions may "
            "still use it. Keep the old name registered and give the new behaviour a new name.",
        ))
    for name in sorted(old.keys() & new.keys()):
        if old[name]["params"] != new[name]["params"]:
            changes.append(ManifestChange(
                "params_changed", name,
                f"UDF '{name}' changed its signature from {old[name]['params']} to "
                f"{new[name]['params']}. Register the new version under a new name.",
            ))
        elif (
            old[name]["source_sha256"] is not None
            and new[name]["source_sha256"] is not None
            and old[name]["source_sha256"] != new[name]["source_sha256"]
        ):
            changes.append(ManifestChange(
                "code_changed", name,
                f"UDF '{name}' changed. If its behaviour changed in a way that could "
                "alter outcomes for running instances, register it under a new name "
                "and publish a new definition version. Otherwise regenerate the manifest.",
            ))
    for name in sorted(new.keys() - old.keys()):
        changes.append(ManifestChange("added", name, f"UDF '{name}' is new."))
    return changes


def check_manifest(registry: UdfRegistry, path: str | Path) -> list[ManifestChange]:
    """Compare the registry with the committed manifest (a missing file counts as empty)."""
    committed = load_manifest(path) if Path(path).exists() else {"udfs": {}}
    return diff_manifests(committed, build_manifest(registry))


def deprecated_udf_references(defn: Any, registry: UdfRegistry) -> list[tuple[int, str, str]]:
    """(transition index, udf, replaced_by) for every transition that uses a
    UDF marked replaced_by. Surface these as warnings when publishing a new version."""
    found = []
    for i, t in enumerate(defn.transitions):
        name = getattr(t, "udf", None)
        if name and name in registry and registry.get(name).replaced_by:
            found.append((i, name, registry.get(name).replaced_by))
    return found
