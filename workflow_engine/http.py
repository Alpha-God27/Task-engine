"""API-03: a thin, OPTIONAL HTTP layer in its own module.

Deliberately not a framework. There is no dependency on FastAPI, Flask or Starlette
in the core, and this module imports nothing until you call `create_app()`. The
layer is thin on purpose: it maps HTTP in and out of the same Engine calls a Python
user makes, and holds no logic of its own. If your app already has a framework,
copy the four handlers into it rather than mounting this.

    from workflow_engine.http import create_app
    app = create_app(engine)           # a WSGI/ASGI-agnostic callable

`handle(request, engine)` is a plain function taking a small request object and
returning a small response object, so it is testable with no server and adaptable
to whichever framework you already run.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

__all__ = ["Request", "Response", "handle", "create_app", "ROUTES", "create_http_app"]


@dataclass
class Request:
    method: str
    path: str
    #: path parameters the router already extracted (e.g. {"instance_id": "..."})
    params: Mapping[str, str] = field(default_factory=dict)
    #: parsed JSON body, when there is one
    body: Mapping[str, Any] | None = None
    #: the caller's identity and roles; the engine owns no users (SEC-01)
    actor: str | None = None
    roles: frozenset[str] = field(default_factory=frozenset)


@dataclass
class Response:
    status: int
    body: Any = None


class HttpError(Exception):
    def __init__(self, status: int, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail


#: (method, path template) -> handler name. Kept as data so a host can see exactly
#: what this layer exposes without reading the code.
ROUTES = {
    ("GET", "/instances/{instance_id}"): "get_instance",
    ("GET", "/instances/{instance_id}/history"): "get_history",
    ("GET", "/instances/{instance_id}/actions"): "available_actions",
    ("POST", "/instances"): "create_instance",
    ("POST", "/instances/{instance_id}/actions/{action}"): "fire",
    ("GET", "/workflows/{name}/graph"): "export_graph",
}


def handle(request: Request, engine: Any) -> Response:
    """Route one request to the engine. No I/O, no framework, no globals."""
    from workflow_engine import (
        ConcurrencyConflict,
        InstanceNotFound,
        NotAuthorized,
        TerminalInstanceState,
        TransitionError,
        TransitionNotAllowed,
        VersioningError,
    )

    route = _route_name(request)
    # Path parameters are derived from the path here, not trusted from the caller:
    # a Request built by hand (or by a framework adapter that forgot to fill them)
    # must not be able to crash a handler with a KeyError.
    params = {**_match(request.path, request.method), **dict(request.params)}
    try:
        if route == "get_history":
            rows = engine.get_history(params["instance_id"])
            return Response(200, [_history_row(h) for h in rows])

        if route == "available_actions":
            inst = engine.get_instance(params["instance_id"])
            actions = engine.available_actions(inst, request.roles)
            return Response(200, [_action_row(a) for a in actions])

        if route == "get_instance":
            return Response(200, _instance_row(engine.get_instance(params["instance_id"])))

        if route == "create_instance":
            body = dict(request.body or {})
            workflow = body.pop("workflow", None)
            if not workflow:
                raise HttpError(400, "workflow is required")
            created = engine.create_instance(workflow, **body)
            return Response(201, _instance_row(created.instance))

        if route == "fire":
            if not request.actor:
                raise HttpError(401, "actor is required (SEC-01)")
            body = dict(request.body or {})
            result = engine.fire(
                params["instance_id"],
                params["action"],
                actor=request.actor,
                roles=request.roles,
                inputs=body.get("inputs"),
                idempotency_key=body.get("idempotency_key"),
            )
            return Response(200, {
                "instance": _instance_row(result.instance),
                "from_state": result.from_state,
                "to_state": result.to_state,
                "action": result.action,
            })

        if route == "export_graph":
            fmt = params.get("fmt") or "mermaid"
            return Response(200, {
                "format": fmt,
                "graph": engine.export_graph(params["name"], fmt=fmt),
            })

        raise HttpError(404, f"no route for {request.method} {request.path}")

    except HttpError:
        raise
    except InstanceNotFound as exc:
        raise HttpError(404, str(exc)) from exc
    except NotAuthorized as exc:
        raise HttpError(403, str(exc)) from exc
    except (TerminalInstanceState, TransitionNotAllowed, ConcurrencyConflict) as exc:
        raise HttpError(409, str(exc)) from exc
    except TransitionError as exc:
        raise HttpError(400, str(exc)) from exc
    except VersioningError as exc:
        raise HttpError(422, str(exc)) from exc


def create_app(engine: Any) -> Any:
    """An ASGI application wrapping `handle`.

    Uses only the ASGI contract (callable(scope, receive, send)), so it runs on
    Uvicorn/Hypercorn without this package depending on either.
    """
    import json

    async def app(scope: dict, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            raise RuntimeError("workflow_engine.http only handles HTTP")

        body = b""
        while True:
            message = await receive()
            body += message.get("body", b"")
            if not message.get("more_body", False):
                break

        parsed = json.loads(body) if body else None
        actor = None
        roles: frozenset[str] = frozenset()
        for header, value in scope.get("headers", []):
            if header == b"x-actor":
                actor = value.decode()
            elif header == b"x-roles":
                roles = frozenset(value.decode().split(","))

        request = Request(
            method=scope["method"],
            path=scope["path"],
            params=_match(scope["path"], scope["method"]),
            body=parsed,
            actor=actor,
            roles=roles,
        )
        try:
            response = handle(request, engine)
            status, payload = response.status, response.body
        except HttpError as exc:
            status, payload = exc.status, {"detail": exc.detail}

        encoded = json.dumps(payload).encode()
        await send({
            "type": "http.response.start",
            "status": status,
            "headers": [(b"content-type", b"application/json")],
        })
        await send({"type": "http.response.body", "body": encoded})

    return app


def create_http_app(engine: Any) -> Any:
    """Alias kept for the name in the task list (API-03)."""
    return create_app(engine)


def _route_name(request: Request) -> str | None:
    """Which ROUTES handler this request matches, by method AND path template."""
    import re

    for (method, template), handler in ROUTES.items():
        if method != request.method:
            continue
        pattern = "^" + re.sub(r"\{(\w+)\}", r"(?P<\1>[^/]+)", template) + "$"
        if re.match(pattern, request.path):
            return handler
    return None


def _match(path: str, method: str | None = None) -> dict[str, str]:
    """Extract path parameters for `path`, for the ASGI adapter."""
    import re

    for (route_method, template), _handler in ROUTES.items():
        if method is not None and route_method != method:
            continue
        pattern = "^" + re.sub(r"\{(\w+)\}", r"(?P<\1>[^/]+)", template) + "$"
        found = re.match(pattern, path)
        if found:
            return found.groupdict()
    return {}


# ---------------------------------------------------------------------------
def _instance_row(instance: Any) -> dict[str, Any]:
    return {
        "id": instance.id,
        "workflow": instance.workflow,
        "version": instance.workflow_version,
        "state": instance.state,
        "completed": instance.completed,
        "parent_id": instance.parent_id,
        "relation": instance.relation,
    }


def _history_row(entry: Any) -> dict[str, Any]:
    return {
        "from_state": entry.from_state,
        "to_state": entry.to_state,
        "action": entry.action,
        "trigger": entry.trigger,
        "udf": entry.udf,
        "actor": entry.actor,
        "at": entry.at.isoformat() if entry.at else None,
    }


def _action_row(action: Any) -> dict[str, Any]:
    if isinstance(action, str):
        return {"action": action}
    return {"action": getattr(action, "action", str(action)),
            "targets": list(getattr(action, "targets", ()) or ())}
