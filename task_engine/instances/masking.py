"""SEC-05 / D-02: field-level masking for stored snapshots.

The live `ctx` is never masked — a UDF reads and writes the real values. Masking
is applied only where data leaves the engine's private memory and becomes
durable or reportable:

* every `instance_history.ctx` snapshot (create, manual, timer, child-event,
  internal, transfer);
* a failed attempt's `details`;
* anything an application exports from those rows.

Paths are dotted, with `*` matching one level of a mapping or a sequence:

    "ssn"                    a top-level field
    "candidate.email"        a nested field
    "payment.*.card"         one wildcard level
    "items.*.card"           every element of a list of mappings

A path that does not exist is a no-op, not an error. A field that exists is
replaced with the configured marker (`"***"` by default) or, when enabled, a
one-way SHA-256 hash. The engine itself never logs ctx, so no second masking
path is needed for logs.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from typing import Any

DEFAULT_MARKER = "***"


def _copy(value: Any) -> Any:
    """A mutable copy that also handles MappingProxyType and tuples.

    `copy.deepcopy` cannot pickle a mappingproxy, which is exactly what
    `freeze(ctx)` produces. Walking the value ourselves is both simpler and
    correct for the shapes ctx permits.
    """
    if isinstance(value, Mapping):
        return {k: _copy(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_copy(v) for v in value]
    return value


def _hash(value: Any) -> str:
    if isinstance(value, str):
        raw = value
    else:
        raw = json.dumps(value, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class Masker:
    """A reusable, config-driven masker.

    An empty field list makes the masker a no-op, which is the default: masking
    is opt-in, and a definition that never handles sensitive data pays nothing.
    """

    def __init__(
        self,
        fields: Sequence[str] = (),
        *,
        marker: str = DEFAULT_MARKER,
        hash_values: bool = False,
    ) -> None:
        self._patterns: tuple[tuple[str, ...], ...] = tuple(
            tuple(part for part in str(path).split(".") if part)
            for path in fields
            if str(path).strip()
        )
        self._marker = marker if marker else DEFAULT_MARKER
        self._hash = bool(hash_values)

    @property
    def fields(self) -> tuple[str, ...]:
        return tuple(".".join(p) for p in self._patterns)

    def __call__(self, value: Any) -> Any:
        if not self._patterns or value is None:
            return value
        masked = _copy(value)
        for parts in self._patterns:
            masked = self._walk(masked, parts)
        return masked

    def _masked(self, value: Any) -> Any:
        return _hash(value) if self._hash else self._marker

    def _walk(self, current: Any, parts: tuple[str, ...]) -> Any:
        if not parts:
            return self._masked(current)

        key, rest = parts[0], parts[1:]
        if isinstance(current, Mapping):
            if key == "*":
                return {k: self._walk(v, rest) for k, v in current.items()}
            if key not in current:
                return {k: v for k, v in current.items()}
            return {
                k: (self._walk(v, rest) if rest else self._masked(v))
                if k == key else v
                for k, v in current.items()
            }

        if isinstance(current, (list, tuple)):
            if key == "*":
                return [self._walk(v, rest) for v in current]
            if key.isdigit():
                index = int(key)
                if 0 <= index < len(current):
                    out = list(current)
                    item = current[index]
                    out[index] = self._walk(item, rest) if rest else self._masked(item)
                    return out
            return list(current)

        return current


def mask_mapping(value: Any, masker: Masker | None) -> Any:
    """Convenience for callers that only sometimes have a masker."""
    return masker(value) if masker is not None else value


def masker_from(fields: Sequence[str] = (), *, marker: str = DEFAULT_MARKER,
                hash_values: bool = False) -> Masker:
    return Masker(fields, marker=marker, hash_values=hash_values)
