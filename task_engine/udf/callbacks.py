"""Callbacks: `before`, `after`, `on_enter`, `on_exit` (transitions-style hooks).

Why a separate registry from UDFs? Because they are different contracts:

* a **UDF** decides the target state and is required on every transition (DEF-04);
* a **callback** is a side effect that cannot change where the instance goes.

Keeping them apart means a callback cannot accidentally return a target and have
the engine honour it, and it means adding a callback never touches the UDF-04
target check.

    @register_callback("notify_finance")
    def notify_finance(ctx, engine):
        engine.enqueue_effect("webhook", {"url": "...", "body": ctx})

    "transitions": [{
        "from": ["Initiated"], "targets": ["Authorized"], "udf": "authorize_payment",
        "before": ["log_attempt"], "after_callbacks": ["notify_finance"],
        "trigger": "manual", "action": "authorize", "allowedRoles": ["finance"],
    }]

Every callback runs INSIDE the transition's transaction (TRN-05). One that raises
rolls back the whole move, exactly like a UDF. That is the point: a callback that
half-saved something would be worse than no callback.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, TypeVar

F = TypeVar("F", bound=Callable[..., Any])

#: A callback receives the instance's ctx and the narrow engine handle, and
#: returns nothing. A returned value is ignored on purpose: a callback must not
#: be able to redirect the transition.
Callback = Callable[[dict[str, Any], Any], None]


class CallbackError(RuntimeError):
    """A name in a `before`/`after`/`on_enter`/`on_exit` list is not registered."""

    def __init__(self, name: str, *, where: str) -> None:
        super().__init__(
            f"callback '{name}' used in {where} is not registered; "
            f"declare it with @register_callback('{name}') before deploying"
        )
        self.name = name


@dataclass(frozen=True)
class CallbackInfo:
    name: str
    func: Callback


class CallbackRegistry:
    """The set of callbacks a definition may name."""

    def __init__(self) -> None:
        self._callbacks: dict[str, CallbackInfo] = {}

    def register(self, name: str) -> Callable[[F], F]:
        """Decorator form."""
        def decorator(func: F) -> F:
            self.add(name, func)
            return func

        return decorator

    def add(self, name: str, func: Callable[..., Any]) -> CallbackInfo:
        if not name or not isinstance(name, str):
            raise ValueError(f"callback name must be a non-empty string, got {name!r}")
        info = CallbackInfo(name=name, func=func)
        self._callbacks[name] = info
        return info

    def get(self, name: str, *, where: str = "a transition") -> Callback:
        info = self._callbacks.get(name)
        if info is None:
            raise CallbackError(name, where=where)
        return info.func

    def __contains__(self, name: object) -> bool:
        return name in self._callbacks

    def __len__(self) -> int:
        return len(self._callbacks)

    def names(self) -> list[str]:
        return sorted(self._callbacks)


#: The process-wide registry the decorator targets, mirroring `default_registry`
#: for UDFs so `import` order is the only thing a caller has to think about.
default_callbacks = CallbackRegistry()


def register_callback(name: str) -> Callable[[F], F]:
    """Register a callback on the default registry."""
    return default_callbacks.register(name)


def run_callbacks(
    registry: CallbackRegistry | None,
    names: list[str] | tuple[str, ...],
    ctx: dict[str, Any],
    engine: Any,
    *,
    where: str,
) -> None:
    """Run each callback in order, inside the caller's transaction.

    A missing name raises before ANY callback runs, so a typo cannot execute half
    a list and then fail — the transaction would roll back anyway, but failing
    fast makes the error obvious instead of buried under a rollback.
    """
    if not names:
        return
    if registry is None:
        raise CallbackError(names[0], where=where)

    resolved = [registry.get(name, where=where) for name in names]
    for func in resolved:
        func(ctx, engine)
