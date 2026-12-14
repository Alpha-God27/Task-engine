"""A small, dependency-free connection pool.

Why this exists
---------------
The engine held ONE connection for the adapter's whole life. That was wrong in
two ways:

* **PER-03 was accidentally right.** A failed attempt must be written outside the
  transaction that rolled back. With a single connection the write went through
  the same connection, and only survived because `transaction()` flips
  `autocommit` back on instead of tearing anything down. One refactor away from
  losing the audit trail.
* **Several workers could not share an adapter.** TIM-06 promises several
  scheduler processes running safely; one connection per adapter makes that true
  only by accident of process boundaries.

The pool gives each transaction scope its own connection, and gives a write
outside a transaction (the failed-attempt log, a worker heartbeat) a connection of
its own too.

It is deliberately small: no health-check thread, no background reaping. A
connection is validated when it is checked out and discarded if it is dead, which
is enough for a library that the host application owns.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any


class PoolClosedError(RuntimeError):
    """The pool has been closed; it cannot hand out connections any more."""


class PoolTimeoutError(TimeoutError):
    """No connection became free within the configured timeout."""


def _is_open(connection: Any) -> bool:
    """Best-effort liveness check that works for psycopg 2, psycopg 3 and sqlite.

    psycopg3 exposes `closed` as a bool, psycopg2 as an int (0 is open), and
    sqlite3 has no such attribute at all. Asking the object and defaulting to
    "open" keeps this adapter-agnostic.
    """
    closed = getattr(connection, "closed", False)
    return not closed


class ConnectionPool:
    """A bounded pool of connections created by `connect`.

    `connect` is any zero-argument callable returning a NEW open connection. When
    the host application already has a pool, it should not use this class at all —
    it passes a `connection_factory` that checks a connection out of ITS pool.
    """

    def __init__(
        self,
        connect: Callable[[], Any],
        *,
        max_size: int = 10,
        timeout_seconds: float = 30.0,
        name: str = "workflow-engine",
    ) -> None:
        if max_size < 1:
            raise ValueError(f"max_size must be at least 1, got {max_size}")
        self._connect = connect
        self._max_size = max_size
        self._timeout = timeout_seconds
        self._name = name

        self._condition = threading.Condition()
        self._idle: list[Any] = []
        self._created = 0
        #: transactions checked out right now; exposed for tests and metrics
        self._in_use = 0
        self._closed = False

    # ------------------------------------------------------------------ stats
    @property
    def stats(self) -> dict[str, int]:
        with self._condition:
            return {
                "idle": len(self._idle),
                "in_use": self._in_use,
                "created": self._created,
                "max_size": self._max_size,
            }

    # --------------------------------------------------------------- lifetime
    @contextmanager
    def acquire(self) -> Iterator[Any]:
        """Check out a connection, or block until one is free.

        The connection is returned to the pool when the block exits, whether it
        raised or not. A dead connection is discarded rather than reused.
        """
        connection = self._check_out()
        try:
            yield connection
        except BaseException:
            self._check_in(connection, healthy=_is_open(connection))
            raise
        else:
            self._check_in(connection, healthy=_is_open(connection))

    def _check_out(self) -> Any:
        deadline = time.monotonic() + self._timeout
        create = False
        with self._condition:
            while True:
                if self._closed:
                    raise PoolClosedError(f"pool '{self._name}' is closed")
                # Prefer an idle connection, dropping any that died while idle.
                while self._idle:
                    candidate = self._idle.pop()
                    if _is_open(candidate):
                        self._in_use += 1
                        return candidate
                    self._created -= 1
                    self._discard(candidate)
                if self._created < self._max_size:
                    self._created += 1
                    self._in_use += 1
                    create = True
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise PoolTimeoutError(
                        f"pool '{self._name}' is exhausted "
                        f"({self._max_size} in use) and no connection freed within "
                        f"{self._timeout:g}s"
                    )
                self._condition.wait(remaining)

        # Create outside the lock: connecting can take a network round trip and
        # must not block other threads from checking connections out.
        if create:
            try:
                return self._connect()
            except BaseException:
                with self._condition:
                    self._created -= 1
                    self._in_use -= 1
                    self._condition.notify()
                raise
        raise AssertionError("unreachable: _check_out must return or raise")

    def _check_in(self, connection: Any, *, healthy: bool) -> None:
        with self._condition:
            self._in_use -= 1
            if self._closed:
                self._created -= 1
                self._discard(connection)
            elif healthy:
                self._idle.append(connection)
            else:
                self._created -= 1
                self._discard(connection)
            self._condition.notify()

    def _discard(self, connection: Any) -> None:
        """Close a connection we will not reuse. Never raises."""
        try:
            connection.close()
        except Exception:      # noqa: BLE001 - discarding must not mask the real error
            pass

    def close_all(self) -> None:
        """Close every idle connection and refuse further checkouts.

        Connections still checked out are closed when they are returned, so a
        in-flight transaction is not torn out from under its caller.
        """
        with self._condition:
            self._closed = True
            idle, self._idle = self._idle, []
            self._created -= len(idle)
            self._condition.notify_all()
        for connection in idle:
            self._discard(connection)

    # ---------------------------------------------------------------- helpers
    def prewarm(self) -> None:
        """Open one connection and put it back, so `connect()` really connects.

        The old adapter connected eagerly; several call sites rely on `connect()`
        failing fast on a bad DSN rather than at the first query.
        """
        with self.acquire() as connection:
            if not _is_open(connection):
                raise PoolClosedError(f"pool '{self._name}' produced a closed connection")


class CallbackPool:
    """Adapt a host application's `connection_factory` to the pool interface.

    The host already owns a pool (SQLAlchemy, Django, psycopg_pool, a custom one).
    The contract is a context manager yielding a live connection:

        @contextmanager
        def factory():
            with host_pool.connection() as conn:
                yield conn

    A plain callable returning a connection is also accepted; the connection is
    then closed on release, because the engine has no way to hand it back.
    """

    def __init__(self, factory: Callable[[], Any], *, name: str = "host") -> None:
        self._factory = factory
        self._name = name
        self._closed = False

    @property
    def stats(self) -> dict[str, int]:
        return {"idle": 0, "in_use": 0, "created": 0, "max_size": 0}

    @contextmanager
    def acquire(self) -> Iterator[Any]:
        if self._closed:
            raise PoolClosedError(f"pool '{self._name}' is closed")
        produced = self._factory()
        # A context-manager factory (the common case) hands control of the
        # connection's lifetime back to the host when the block exits.
        if hasattr(produced, "__enter__"):
            with produced as connection:
                yield connection
            return
        try:
            yield produced
        finally:
            try:
                produced.close()
            except Exception:  # noqa: BLE001
                pass

    def close_all(self) -> None:
        self._closed = True

    def prewarm(self) -> None:
        with self.acquire() as connection:
            if not _is_open(connection):
                raise PoolClosedError(f"pool '{self._name}' produced a closed connection")
