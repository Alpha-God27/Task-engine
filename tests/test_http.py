"""API-03: the optional HTTP layer.

The layer is thin on purpose: it maps HTTP to the same Engine calls a Python user
makes. These tests drive `handle()` directly — no server, no framework — plus one
end-to-end pass through the ASGI adapter.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from workflow_engine import Config, Engine
from workflow_engine.http import Request, handle, create_app, HttpError, ROUTES
from workflow_engine.testing import fixed_registry, make_definition


@pytest.fixture
def engine():
    eng = Engine(Config(registry=fixed_registry(go="Done")))
    eng.deploy(make_definition("Demo"))
    yield eng
    eng.close()


@pytest.fixture
def instance(engine):
    return engine.create_instance("Demo").instance


# ===========================================================================
class TestRoutes:
    def test_it_reads_an_instance(self, engine, instance):
        response = handle(Request("GET", f"/instances/{instance.id}"), engine)
        assert response.status == 200
        assert response.body["state"] == "Start"
        assert response.body["workflow"] == "Demo"

    def test_it_reads_history(self, engine, instance):
        response = handle(Request("GET", f"/instances/{instance.id}/history"), engine)
        assert response.status == 200
        assert [row["to_state"] for row in response.body] == ["Start"]

    def test_it_lists_available_actions(self, engine, instance):
        response = handle(
            Request("GET", f"/instances/{instance.id}/actions",
                    roles=frozenset({"user"})),
            engine,
        )
        assert response.status == 200
        assert any(row["action"] == "go" for row in response.body)

    def test_it_creates_an_instance(self, engine):
        response = handle(
            Request("POST", "/instances", body={"workflow": "Demo"}),
            engine,
        )
        assert response.status == 201
        assert response.body["state"] == "Start"

    def test_create_requires_a_workflow(self, engine):
        with pytest.raises(HttpError) as exc:
            handle(Request("POST", "/instances", body={}), engine)
        assert exc.value.status == 400

    def test_it_fires_an_action(self, engine, instance):
        response = handle(
            Request(
                "POST", f"/instances/{instance.id}/actions/go",
                actor="alice", roles=frozenset({"user"}),
                body={"inputs": {"note": "ok"}},
            ),
            engine,
        )
        assert response.status == 200
        assert response.body["to_state"] == "Done"
        assert response.body["instance"]["state"] == "Done"

    def test_firing_without_an_actor_is_refused(self, engine, instance):
        """SEC-01: the engine owns no users, so the caller must say who they are."""
        with pytest.raises(HttpError) as exc:
            handle(Request("POST", f"/instances/{instance.id}/actions/go"), engine)
        assert exc.value.status == 401

    def test_firing_without_the_role_is_403(self, engine, instance):
        with pytest.raises(HttpError) as exc:
            handle(
                Request("POST", f"/instances/{instance.id}/actions/go",
                        actor="bob", roles=frozenset({"stranger"})),
                engine,
            )
        assert exc.value.status == 403

    def test_it_exports_a_graph(self, engine):
        response = handle(Request("GET", "/workflows/Demo/graph"), engine)
        assert response.status == 200
        assert response.body["graph"].startswith("stateDiagram-v2")

    def test_an_unknown_instance_is_404(self, engine):
        with pytest.raises(HttpError) as exc:
            handle(Request("GET", "/instances/nope"), engine)
        assert exc.value.status == 404

    def test_an_unknown_route_is_404(self, engine):
        with pytest.raises(HttpError) as exc:
            handle(Request("DELETE", "/instances"), engine)
        assert exc.value.status == 404

    def test_firing_a_terminal_instance_is_409(self, engine, instance):
        handle(Request("POST", f"/instances/{instance.id}/actions/go",
                       actor="a", roles=frozenset({"user"})), engine)
        with pytest.raises(HttpError) as exc:
            handle(Request("POST", f"/instances/{instance.id}/actions/go",
                           actor="a", roles=frozenset({"user"})), engine)
        assert exc.value.status == 409


# ===========================================================================
class TestAsgiAdapter:
    def _call(self, app, method: str, path: str, body: dict | None = None,
              headers: list[tuple[bytes, bytes]] | None = None):
        sent: list[dict] = []
        payload = json.dumps(body).encode() if body is not None else b""
        scope = {
            "type": "http", "method": method, "path": path,
            "headers": headers or [],
        }

        async def receive():
            return {"body": payload, "more_body": False}

        async def send(message):
            sent.append(message)

        asyncio.run(app(scope, receive, send))
        return sent

    def test_a_get_round_trips_json(self, engine, instance):
        app = create_app(engine)
        sent = self._call(app, "GET", f"/instances/{instance.id}")
        assert sent[0]["status"] == 200
        assert json.loads(sent[1]["body"])["state"] == "Start"

    def test_a_post_fires_with_headers_as_identity(self, engine, instance):
        app = create_app(engine)
        sent = self._call(
            app, "POST", f"/instances/{instance.id}/actions/go",
            headers=[(b"x-actor", b"alice"), (b"x-roles", b"user")],
        )
        assert sent[0]["status"] == 200
        assert json.loads(sent[1]["body"])["to_state"] == "Done"

    def test_an_error_becomes_a_json_body(self, engine):
        app = create_app(engine)
        sent = self._call(app, "GET", "/instances/nope")
        assert sent[0]["status"] == 404
        assert "detail" in json.loads(sent[1]["body"])


# ===========================================================================
class TestLayerIsOptional:
    def test_the_core_does_not_import_a_web_framework(self):
        """No FastAPI/Flask/Starlette anywhere in the import graph."""
        import sys

        assert "fastapi" not in sys.modules
        assert "flask" not in sys.modules
        assert "starlette" not in sys.modules

    def test_routes_are_declared_as_data(self):
        """A host can see what is exposed without reading the code."""
        assert ("GET", "/instances/{instance_id}") in ROUTES
        assert ("POST", "/instances/{instance_id}/actions/{action}") in ROUTES
