"""UDF-01 and UDF-02: register UDFs by name, and check their signature.

    registry = UdfRegistry()

    @registry.register("approve_if_small")
    def approve_if_small(ctx, engine):
        return "Approved" if ctx["amount"] < 1000 else "NeedsReview"

The decorator returns the function unchanged, so a UDF can still be called
directly in a unit test.
"""

from __future__ import annotations

import inspect
import re
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from typing import Any, TypeVar

from workflow_engine.udf.audit import DEFAULT_FORBIDDEN_IMPORTS, find_forbidden_imports_in_function
from workflow_engine.udf.errors import UdfNotFound, UdfRegistrationError

# Same shape as state and workflow names, so a UDF name can be used in the JSON schema.
UDF_NAME_PATTERN = re.compile(r"^[A-Za-z][A-Za-z0-9_-]*$")

F = TypeVar("F", bound=Callable[..., Any])


@dataclass(frozen=True)
class UdfInfo:
    name: str
    func: Callable[..., Any]
    module: str
    qualname: str
    params: tuple[str, ...]
    replaced_by: str | None = None  # UDF-07: the name that supersedes this one


class UdfRegistry:
    def __init__(
        self, *, forbidden_imports: Iterable[str] = DEFAULT_FORBIDDEN_IMPORTS
    ) -> None:
        """forbidden_imports: library names a UDF's module may not import (UDF-06).
        Pass () to switch the check off."""
        self._udfs: dict[str, UdfInfo] = {}
        self._forbidden = tuple(forbidden_imports)

    # ------------------------------------------------------------ registering
    def register(self, name: str, *, replaced_by: str | None = None) -> Callable[[F], F]:
        """Decorator form of add()."""

        def decorator(func: F) -> F:
            self.add(name, func, replaced_by=replaced_by)
            return func

        return decorator

    def add(
        self, name: str, func: Callable[..., Any], *, replaced_by: str | None = None
    ) -> UdfInfo:
        if not isinstance(name, str) or not UDF_NAME_PATTERN.fullmatch(name):
            raise UdfRegistrationError(
                f"invalid UDF name {name!r}: use letters, digits, '_' or '-', "
                "and start with a letter"
            )
        if replaced_by is not None and not UDF_NAME_PATTERN.fullmatch(replaced_by):
            raise UdfRegistrationError(f"invalid replaced_by name {replaced_by!r}")
        if name in self._udfs:
            old = self._udfs[name]
            raise UdfRegistrationError(
                f"UDF '{name}' is already registered by {old.module}.{old.qualname}"
            )
        if not callable(func):
            raise UdfRegistrationError(f"UDF '{name}' must be callable")
        if inspect.iscoroutinefunction(func):
            raise UdfRegistrationError(
                f"UDF '{name}' is async. UDFs are plain functions: udf(ctx, engine)"
            )

        # UDF-02: the contract is udf(ctx, engine) -> target state name
        try:
            signature = inspect.signature(func)
        except (TypeError, ValueError) as exc:
            raise UdfRegistrationError(f"UDF '{name}': cannot read its signature ({exc})") from exc
        try:
            signature.bind(None, None)
        except TypeError as exc:
            raise UdfRegistrationError(
                f"UDF '{name}' must accept exactly (ctx, engine); its signature is "
                f"{signature} ({exc})"
            ) from exc

        # UDF-06: no database libraries in the module that defines the UDF
        violations = find_forbidden_imports_in_function(func, self._forbidden)
        if violations:
            raise UdfRegistrationError(
                f"UDF '{name}' lives in a module that imports a database library "
                f"({'; '.join(violations)}). UDFs have no direct database access; "
                "use the engine handle instead."
            )
        info = UdfInfo(
            name=name,
            func=func,
            module=getattr(func, "__module__", "?"),
            qualname=getattr(func, "__qualname__", repr(func)),
            params=tuple(signature.parameters),
            replaced_by=replaced_by,
        )
        self._udfs[name] = info
        return info

    # ------------------------------------------------------------ reading
    def get(self, name: str) -> UdfInfo:
        try:
            return self._udfs[name]
        except KeyError:
            raise UdfNotFound(name) from None

    def __contains__(self, name: object) -> bool:
        return name in self._udfs

    def __len__(self) -> int:
        return len(self._udfs)

    def __iter__(self) -> Iterator[UdfInfo]:
        return iter(self.infos())

    def infos(self) -> list[UdfInfo]:
        """All registered UDFs, sorted by name."""
        return [self._udfs[n] for n in sorted(self._udfs)]

    def names(self) -> frozenset[str]:
        return frozenset(self._udfs)

    @property
    def udfs(self) -> frozenset[str]:
        """The registered names. Lets this registry be passed to the publish-time
        validator (VAL-10), which only needs `name in registry.udfs`."""
        return self.names()


# A convenient default for small projects. Larger ones should create their own
# registry and pass it in, which keeps tests independent of each other.
default_registry = UdfRegistry()


def register_udf(name: str, *, replaced_by: str | None = None) -> Callable[[F], F]:
    """Register a UDF on the default registry (API-02)."""
    return default_registry.register(name, replaced_by=replaced_by)
