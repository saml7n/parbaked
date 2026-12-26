import asyncio
import json
import os
import signal
import socket
import subprocess
import sys
from collections.abc import AsyncIterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, nullcontext
from datetime import UTC, datetime
from pathlib import Path
from textwrap import dedent

import httpx
import pytest
import uvicorn
from fastapi import Depends, Request
from mcp.server.fastmcp.exceptions import ToolError
from pydantic import BaseModel, Field
from sqlmodel import Session, SQLModel, select
from starlette.types import ASGIApp, Message

from parbaked import (
    RealtimeBroker,
    RealtimeEvent,
    User,
    UserStatus,
    create_app,
    current_user,
    publish_event,
    sse_response,
)
from parbaked.auth.jwt import create_jwt, decode_jwt
from parbaked.auth.tokens import create_email_change_token, create_password_reset_token
from parbaked.eject import eject
from parbaked.mcp.server import build_server
from parbaked.mcp.tools.add_model import tool_add_model
from parbaked.mcp.tools.add_route import tool_add_route
from parbaked.operations.api_keys import create_api_key
from parbaked.realtime import format_sse_event, get_realtime_broker

pytestmark = pytest.mark.usefixtures("hermetic_parbaked_env")


class Row(BaseModel):
    id: int
    updated_at: datetime


def test_replay_is_bounded_per_channel_and_filters_owners():
    broker = RealtimeBroker(history_size=2)
    assert broker.replay_since("one", 0) == []
    payload = {"value": ["before"]}
    first = broker.publish("one", "created", payload, owner_id="alice")
    payload["value"].append("after")
    assert first.data == {"value": ["before"]}
    second = broker.publish(
        "one", "updated", Row(id=1, updated_at=datetime(2026, 1, 1, tzinfo=UTC))
    )
    third = broker.publish("one", "deleted", {"id": 1}, owner_id="bob")
    other = broker.publish("two", "custom", {"id": 2})

    assert [first.id, second.id, third.id, other.id] == [1, 2, 3, 1]
    assert broker.replay_since("one", 0, owner_id="alice") == [second]
    assert broker.replay_since("one", 0, owner_id="bob") == [second, third]
    assert broker.replay_since("one", 0) == [second]
    assert broker.replay_since("one", 3, owner_id="bob") == []
    assert format_sse_event(second) == (
        'id: 2\nevent: updated\ndata: {"id": 1, "updated_at": "2026-01-01T00:00:00Z"}\n\n'
    )


def test_sse_uses_model_serialization_aliases():
    class AliasedRow(BaseModel):
        row_id: int = Field(serialization_alias="id")

    row = AliasedRow(row_id=1)
    expected = 'id: 1\nevent: created\ndata: {"id": 1}\n\n'
    assert format_sse_event(RealtimeEvent(1, "rows", "created", row)) == expected
    event = RealtimeBroker().publish("rows", "created", row)
    assert format_sse_event(event) == expected


@pytest.mark.parametrize("event", ["", "bad\nevent", "bad\revent", "\0"])
def test_invalid_event_name_does_not_advance_cursor(event):
    broker = RealtimeBroker()
    with pytest.raises(ValueError, match="single-line"):
        broker.publish("notes", event, {"id": 1})
    assert broker.replay_since("notes", 0) == []
    assert broker.publish("notes", "created", {"id": 1}).id == 1


@pytest.mark.asyncio
async def test_threaded_burst_drops_oldest_without_blocking():
    broker = RealtimeBroker(max_queue_size=2)
    subscriber, replay = broker._subscribe("notes", None, "alice")
    assert replay == []
    try:
        # Stalls this loop during publication to exercise bounded delivery
        # from a thread, not just a queue that has already been filled.
        with ThreadPoolExecutor() as executor:
            events = executor.submit(
                lambda: [broker.publish("notes", "created", i, owner_id="alice") for i in range(20)]
            ).result(timeout=2)
        assert [ev.id for ev in subscriber.pending] == [19, 20]
        await asyncio.sleep(0)
        assert subscriber.queue.get_nowait() == events[-2]
        assert subscriber.queue.get_nowait() == events[-1]
        assert subscriber.queue.empty()
    finally:
        broker._unsubscribe("notes", subscriber)


@asynccontextmanager
async def open_stream(
    app: ASGIApp, path: str, headers: dict[str, str] | None = None
) -> AsyncIterator[asyncio.Queue[Message]]:
    inbound: asyncio.Queue[Message] = asyncio.Queue()
    outbound: asyncio.Queue[Message] = asyncio.Queue()
    inbound.put_nowait({"type": "http.request", "body": b"", "more_body": False})
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "root_path": "",
        "query_string": b"",
        "headers": [
            (key.lower().encode(), value.encode()) for key, value in (headers or {}).items()
        ],
        "server": ("testserver", 80),
        "client": ("127.0.0.1", 1234),
    }
    task = asyncio.create_task(app(scope, inbound.get, outbound.put))
    try:
        yield outbound
    finally:
        inbound.put_nowait({"type": "http.disconnect"})
        await asyncio.wait_for(task, timeout=2)


async def start(messages: asyncio.Queue[Message]) -> dict[bytes, bytes]:
    message = await asyncio.wait_for(messages.get(), timeout=2)
    assert message["type"] == "http.response.start"
    assert message["status"] == 200
    return dict(message["headers"])


async def chunk(messages: asyncio.Queue[Message]) -> str:
    message = await asyncio.wait_for(messages.get(), timeout=2)
    assert message["type"] == "http.response.body"
    assert message["more_body"]
    return message["body"].decode()


async def finished(messages: asyncio.Queue[Message]) -> None:
    async with asyncio.timeout(2):
        while True:
            message = await messages.get()
            assert message["type"] == "http.response.body"
            if not message.get("more_body"):
                assert message.get("body", b"") == b""
                return
            assert message["body"] == b": keepalive\n\n"


async def wire_frame(messages: asyncio.Queue[Message]) -> tuple[str, str, dict]:
    async with asyncio.timeout(2):
        while (body := await chunk(messages)) == ": keepalive\n\n":
            pass
    assert body.endswith("\n\n")
    cursor, name, data = body.strip().split("\n")
    return (
        cursor.removeprefix("id: "),
        name.removeprefix("event: "),
        json.loads(data.removeprefix("data: ")),
    )


async def frame(messages: asyncio.Queue[Message]) -> tuple[int, str, dict]:
    cursor, name, data = await wire_frame(messages)
    nonce, sequence = cursor.split(":")
    assert len(nonce) == 16
    return int(sequence), name, data


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PARBAKED_DATABASE_URL", f"sqlite:///{tmp_path / 'db.sqlite3'}")
    (tmp_path / "parbaked.toml").write_text('app_name = "realtime-test"\n')
    (tmp_path / "routes").mkdir()
    previous_tables = set(SQLModel.metadata.tables)
    previous_models = sys.modules.get("models")
    yield tmp_path
    for table in set(SQLModel.metadata.tables) - previous_tables:
        SQLModel.metadata.remove(SQLModel.metadata.tables[table])
    if previous_models is None:
        sys.modules.pop("models", None)
    else:
        sys.modules["models"] = previous_models


def boot(project: Path):
    return create_app(secrets_file=project / ".secrets", banner=False)


def bearer(app, name: str) -> dict[str, str]:
    pb = app.state.parbaked
    with Session(pb.engine) as session:
        user = User(
            email=f"{name}@example.com", name=name, password_hash="unused", status=UserStatus.active
        )
        session.add(user)
        session.commit()
        return {"Authorization": f"Bearer {create_jwt(user.id, pb.config)}"}


@pytest.mark.asyncio
async def test_kernel_stream_live_events_reconnect_and_owner_isolation(project):
    app = boot(project)
    alice = bearer(app, "alice")
    bob = bearer(app, "bob")

    @app.get("/api/notes/_stream")
    async def stream(request: Request, user: User = Depends(current_user)):
        return sse_response(request, "notes", owner_id=str(user.id), heartbeat_seconds=0.02)

    @app.post("/api/notes/{event}/{row_id}")
    def write(event: str, row_id: int, request: Request, user: User = Depends(current_user)):
        return publish_event(request, "notes", event, {"id": row_id}, owner_id=str(user.id))

    path = "/api/notes/_stream"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        assert (await client.get(path)).status_code == 401
        async with (
            open_stream(app, path, alice) as stream_alice,
            open_stream(app, path, {**bob, "Last-Event-ID": "invalid"}) as stream_bob,
        ):
            headers = await start(stream_alice)
            await start(stream_bob)
            assert headers[b"content-type"].startswith(b"text/event-stream")
            assert headers[b"cache-control"] == b"no-cache"
            assert headers[b"x-accel-buffering"] == b"no"
            assert await chunk(stream_alice) == ": keepalive\n\n"
            assert await chunk(stream_bob) == ": keepalive\n\n"

            for cursor, event in enumerate(("created", "updated", "deleted"), start=1):
                response = await client.post(f"/api/notes/{event}/1", headers=alice)
                assert response.status_code == 200
                event_id, name, data = await wire_frame(stream_alice)
                assert (event_id, name, data) == (
                    f"{app.state._parbaked_realtime.boot_nonce}:{cursor}",
                    event,
                    {"id": 1},
                )
                if cursor == 1:
                    first_event_id = event_id
            assert (await client.post("/api/notes/created/2", headers=bob)).status_code == 200
            assert await frame(stream_bob) == (4, "created", {"id": 2})
            assert await chunk(stream_alice) == ": keepalive\n\n"

        broker = app.state._parbaked_realtime
        assert not broker._channels["notes"].subscribers
        async with open_stream(app, path, {**alice, "Last-Event-ID": first_event_id}) as reconnect:
            await start(reconnect)
            assert await frame(reconnect) == (2, "updated", {"id": 1})
            # Publish while the client still has replay to consume.
            assert (await client.post("/api/notes/created/3", headers=alice)).status_code == 200
            assert await frame(reconnect) == (3, "deleted", {"id": 1})
            assert await frame(reconnect) == (5, "created", {"id": 3})
        async with open_stream(app, path, {**bob, "Last-Event-ID": "1"}) as reconnect:
            await start(reconnect)
            assert await frame(reconnect) == (4, "created", {"id": 2})
            assert await chunk(reconnect) == ": keepalive\n\n"


@pytest.mark.asyncio
async def test_stale_sse_cursor_replays_fresh_events_after_broker_restart(project):
    app = boot(project)

    @app.get("/events")
    async def stream(request: Request):
        return sse_response(request, "events", heartbeat_seconds=0.02)

    request = Request({"type": "http", "app": app})
    publish_event(request, "events", "created", {"old": True})
    publish_event(request, "events", "updated", {"old": True})
    async with open_stream(app, "/events", {"Last-Event-ID": "1"}) as messages:
        await start(messages)
        stale_cursor, name, data = await wire_frame(messages)
        assert (name, data) == ("updated", {"old": True})

    app.state._parbaked_realtime = RealtimeBroker()
    fresh = publish_event(request, "events", "created", {"fresh": True})
    assert fresh.id == 1
    async with open_stream(app, "/events", {"Last-Event-ID": stale_cursor}) as messages:
        await start(messages)
        new_cursor, name, data = await wire_frame(messages)
        assert new_cursor == f"{app.state._parbaked_realtime.boot_nonce}:1"
        assert (name, data) == ("created", {"fresh": True})
    async with open_stream(app, "/events", {"Last-Event-ID": "invalid:2"}) as messages:
        await start(messages)
        assert await chunk(messages) == ": keepalive\n\n"


@pytest.mark.asyncio
async def test_password_reset_closes_only_the_revoked_owners_open_stream(project):
    app = boot(project)
    alice, bob = bearer(app, "alice"), bearer(app, "bob")
    config = app.state.parbaked.config
    with Session(app.state.parbaked.engine) as session:
        user = session.exec(select(User).where(User.email == "alice@example.com")).one()
        token = create_password_reset_token(user.id, user.password_hash, config)
        owner = str(user.id)

    @app.get("/api/private/_stream")
    async def stream(request: Request, user: User = Depends(current_user)):
        return sse_response(request, "private", owner_id=str(user.id), heartbeat_seconds=0.02)

    path = "/api/private/_stream"
    async with (
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client,
        open_stream(app, path, alice) as alice_stream,
        open_stream(app, path, bob) as bob_stream,
    ):
        await start(alice_stream)
        await start(bob_stream)
        assert await chunk(alice_stream) == ": keepalive\n\n"
        assert await chunk(bob_stream) == ": keepalive\n\n"
        broker = app.state._parbaked_realtime
        password = "new-sse-password-for-test"
        reset_path = f"/auth/reset/{token}"
        response = await client.post(reset_path, data={"password": password, "confirm": "mismatch"})
        assert response.status_code == 400
        broker.publish("private", "created", {"id": 1}, owner_id=owner)
        assert await frame(alice_stream) == (1, "created", {"id": 1})

        response = await client.post(reset_path, data={"password": password, "confirm": password})
        assert response.status_code == 200
        assert "Password updated" in response.text
        await finished(alice_stream)
        assert broker.close_owner(owner) == 0
        assert (await client.get(path, headers=alice)).status_code == 401
        broker.publish("private", "created", {"id": 2})
        assert await frame(bob_stream) == (2, "created", {"id": 2})


@pytest.mark.asyncio
async def test_email_confirmation_closes_the_owners_idle_stream(project):
    app = boot(project)
    alice = bearer(app, "alice")
    pb = app.state.parbaked
    with Session(pb.engine) as session:
        user = session.exec(select(User).where(User.email == "alice@example.com")).one()
        user.email_change_nonce = "pending-email-change"
        session.add(user)
        session.commit()
        token = create_email_change_token(
            user.id, "new@example.com", user.password_hash, user.email_change_nonce, pb.config
        )

    @app.get("/private")
    async def stream(request: Request, user: User = Depends(current_user)):
        return sse_response(request, "private", owner_id=str(user.id))

    async with (
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client,
        open_stream(app, "/private", alice) as messages,
    ):
        await start(messages)
        assert (await client.get("/auth/me/email/verify/invalid")).status_code == 400
        response = await client.get(f"/auth/me/email/verify/{token}")
        assert response.status_code == 200, response.text
        assert "Email updated" in response.text
        await finished(messages)


@pytest.mark.asyncio
@pytest.mark.parametrize("surface", ["cli", "mcp"])
async def test_separate_process_rejection_closes_private_stream(project, surface):
    app = boot(project)
    headers = bearer(app, "alice")
    pb = app.state.parbaked
    with Session(pb.engine) as session:
        user = session.exec(select(User).where(User.email == "alice@example.com")).one()
        owner_id = str(user.id)
        if surface == "mcp":
            _, key = create_api_key(session, user, name="realtime", config=pb.config)
            headers = {"X-API-Key": key}

    @app.get("/private")
    async def stream(request: Request, user: User = Depends(current_user)):
        return sse_response(
            request,
            "private",
            owner_id=str(user.id),
            heartbeat_seconds=15 if surface == "cli" else 0.02,
        )

    if surface == "cli":
        command = [
            sys.executable,
            "-c",
            "from parbaked.cli.main import cli_entry; cli_entry()",
            "users",
            "reject",
            "alice@example.com",
            "--no-email",
            "--json",
        ]
    else:
        command = [
            sys.executable,
            "-c",
            "import json; from parbaked.mcp.server import tool_users_reject; "
            "print(json.dumps(tool_users_reject('alice@example.com', no_email=True)))",
        ]
    broker = get_realtime_broker(Request({"type": "http", "app": app}))
    broker.publish("private", "created", {"id": 1}, owner_id=owner_id)
    async with open_stream(app, "/private", {**headers, "Last-Event-ID": "0"}) as messages:
        await start(messages)
        assert await frame(messages) == (1, "created", {"id": 1})
        result = await asyncio.to_thread(
            subprocess.run, command, capture_output=True, text=True, timeout=15
        )
        assert result.returncode == 0, result.stderr
        assert json.loads(result.stdout)["changed"]
        if surface == "cli":
            broker.publish("private", "created", {"id": 2}, owner_id=owner_id)
        await finished(messages)
        assert broker.close_owner(owner_id) == 0


@pytest.mark.asyncio
async def test_uvicorn_sigterm_drains_an_open_sse_connection(project, monkeypatch):
    app = boot(project)

    @app.get("/events")
    async def stream(request: Request):
        return sse_response(request, "events", heartbeat_seconds=0.02)

    server = uvicorn.Server(uvicorn.Config(app, timeout_graceful_shutdown=1))
    monkeypatch.setattr(server, "capture_signals", nullcontext)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        server_task = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(5):
                while not server.started:
                    await asyncio.sleep(0.01)
            async with httpx.AsyncClient() as client:
                url = f"http://127.0.0.1:{listener.getsockname()[1]}/events"
                async with client.stream("GET", url) as response:
                    assert response.status_code == 200
                    assert await anext(response.aiter_bytes()) == b": keepalive\n\n"
                    server.handle_exit(signal.SIGTERM, None)
                    await asyncio.wait_for(asyncio.shield(server_task), timeout=4)
            assert server.lifespan.shutdown_event.is_set()
            assert app.state._parbaked_realtime.close_all() == 0
        finally:
            if not server_task.done():
                server_task.cancel()
                await asyncio.gather(server_task, return_exceptions=True)


@pytest.mark.asyncio
async def test_close_all_and_kernel_shutdown_finish_streams(project):
    app = boot(project)
    broker = get_realtime_broker(Request({"type": "http", "app": app}))

    @app.get("/api/{channel}/_stream")
    async def stream(request: Request, channel: str):
        return sse_response(request, channel, heartbeat_seconds=0.02)

    async with (
        open_stream(app, "/api/one/_stream") as first,
        open_stream(app, "/api/two/_stream") as second,
    ):
        await start(first)
        await start(second)
        assert await chunk(first) == ": keepalive\n\n"
        assert await chunk(second) == ": keepalive\n\n"
        assert broker.close_all() == 2
        await finished(first)
        await finished(second)
        assert broker.close_all() == 0

    async with open_stream(app, "/api/one/_stream") as messages:
        async with app.router.lifespan_context(app):
            await start(messages)
            assert await chunk(messages) == ": keepalive\n\n"
        await finished(messages)


@pytest.mark.parametrize("value", ["true", 1, None])
def test_generator_rejects_non_boolean_without_writes(project, value):
    assert tool_add_route("/api/notes", stream=value) == {
        "ok": False,
        "error": f"stream must be a bool, got {type(value).__name__}",
    }
    assert list((project / "routes").iterdir()) == []


@pytest.mark.asyncio
async def test_registered_mcp_tool_requires_a_boolean_stream_flag(project):
    server = build_server()
    target = project / "routes" / "notes.py"
    for value in ("true", 1):
        with pytest.raises(ToolError, match="valid boolean"):
            await server.call_tool("add_route", {"path": "/notes", "stream": value})
        assert not target.exists()
    await server.call_tool("add_route", {"path": "/notes", "stream": True})
    assert target.exists()


@pytest.mark.parametrize(
    ("route_source", "blocked"),
    [
        ('router = APIRouter()\n@router.get("/notes/_stream")', True),
        (
            'router = APIRouter(prefix="/notes")\n@router.api_route("/_stream", methods=["GET"])',
            True,
        ),
        ('router = APIRouter()\n@router.post("/notes/_stream")', False),
        ('router = APIRouter()\n@router.get("/notes/_stream/")', True),
    ],
)
def test_generated_stream_does_not_collide_with_existing_get(project, route_source, blocked):
    api = project / "routes" / "api"
    api.mkdir()
    source = api / "index.py"
    text = f"from fastapi import APIRouter\n{route_source}\ndef existing(): return {{}}\n"
    source.write_text(text)

    result = tool_add_route("/api/notes", stream=True)

    assert result["ok"] is not blocked
    assert (api / "notes.py").exists() is not blocked
    assert source.read_text() == text
    if blocked:
        assert "GET /api/notes/_stream is already registered" in result["error"]
        assert "index.py" in result["error"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("methods", "blocked"),
    [
        (', methods=["GET"]', True),
        ("", True),
        (', methods=["get", "POST"]', True),
        (', methods=["POST"]', False),
    ],
)
async def test_generated_stream_checks_imperative_route_registrations(project, methods, blocked):
    (project / "routes" / "index.py").write_text(
        "from fastapi import APIRouter\n"
        "router = APIRouter()\n"
        'def existing(): return {"existing": True}\n'
        f'router.add_api_route("/notes/_stream", existing{methods})\n'
    )

    result = tool_add_route("/notes", stream=True)

    assert result["ok"] is not blocked
    assert (project / "routes" / "notes.py").exists() is not blocked
    if blocked:
        assert "GET /notes/_stream is already registered" in result["error"]
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=boot(project)), base_url="http://testserver"
        ) as client:
            response = await client.get("/notes/_stream")
            assert response.json() == {"existing": True}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("template", "blocked"),
    [
        ("/notes/{slug}", True),
        ("/notes/{slug}/", True),
        ("/{path:path}", True),
        ("/notes/{note_id:int}", False),
        ("/notes/{slug:unknown}", False),
    ],
)
async def test_generated_stream_checks_parameterized_get_routes(project, template, blocked):
    source = project / "routes" / "index.py"
    source.write_text(
        "from fastapi import APIRouter\n"
        "router = APIRouter()\n"
        f"@router.get({template!r})\n"
        'def existing(): return {"existing": True}\n'
    )

    result = tool_add_route("/notes", stream=True)

    assert result["ok"] is not blocked
    assert (project / "routes" / "notes.py").exists() is not blocked
    if blocked:
        assert "GET /notes/_stream is already registered" in result["error"]
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=boot(project)), base_url="http://testserver"
        ) as client:
            response = await client.get("/notes/_stream", follow_redirects=True)
            assert response.json() == {"existing": True}


@pytest.mark.asyncio
async def test_generated_routes_are_opt_in_and_static_stream_precedes_path_param(project):
    public = tool_add_route("/api/public_notes/{note_id}", stream=True)
    private = tool_add_route(
        "/api/private_notes", http_method="delete", requires_auth=True, stream=True
    )
    plain = tool_add_route("/api/plain")
    assert public["stream"] is private["stream"] is True
    assert public["stream_at"] == "/api/public_notes/_stream"
    assert private["stream_at"] == "/api/private_notes/_stream"
    assert "stream" not in plain and "stream_at" not in plain
    assert (
        "# publish_event(_pb_request, '/api/public_notes', 'created', row)"
        in (project / public["file"]).read_text()
    )
    assert "row, owner_id=str(user.id))" in (project / private["file"]).read_text()

    app = boot(project)
    alice = bearer(app, "alice")
    broker = get_realtime_broker(Request({"type": "http", "app": app}))
    another_app = boot(project)
    another_broker = get_realtime_broker(Request({"type": "http", "app": another_app}))
    assert broker is not another_broker
    event = broker.publish("/api/public_notes", "created", {"id": 1})
    assert isinstance(event, RealtimeEvent)
    assert another_broker.replay_since("/api/public_notes", 0) == []
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        schema = (await client.get("/openapi.json")).json()
        for route in (public, private):
            assert schema["paths"][route["stream_at"]]["get"]["responses"]["200"]["content"] == {
                "text/event-stream": {"schema": {"type": "string"}},
            }
        assert (await client.get(private["stream_at"])).status_code == 401
        assert (await client.get("/api/plain/_stream")).status_code == 404
        assert (await client.get("/api/public_notes/1")).json() == {"ok": True}
    async with open_stream(app, public["stream_at"], {"Last-Event-ID": "0"}) as messages:
        await start(messages)
        assert await frame(messages) == (1, "created", {"id": 1})
    async with open_stream(app, private["stream_at"], alice) as messages:
        await start(messages)


@pytest.mark.asyncio
async def test_multipart_post_emits_created_after_commit_and_only_for_owner(project):
    (project / "models.py").write_text("from sqlmodel import Field, SQLModel\n")
    assert tool_add_model("SsePhoto", {"image": "file"}, per_user=True)["ok"]
    route = tool_add_route("/api/sse_photos", http_method="post", model="SsePhoto", stream=True)
    assert route["multipart"] and route["requires_auth"]
    app = boot(project)
    alice = bearer(app, "alice")
    bob = bearer(app, "bob")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        assert (await client.post(route["mounted_at"], headers=alice)).status_code == 422
        assert (await client.get(route["stream_at"])).status_code == 401
        response = await client.post(
            route["mounted_at"], headers=alice, files={"image": ("test.png", b"png", "image/png")}
        )
        assert response.status_code == 200, response.text
    async with open_stream(app, route["stream_at"], {**alice, "Last-Event-ID": "0"}) as messages:
        await start(messages)
        assert await frame(messages) == (1, "created", response.json())
    broker = app.state._parbaked_realtime
    with Session(app.state.parbaked.engine) as session:
        assert len(session.exec(select(sys.modules["models"].SsePhoto)).all()) == 1
    bob_id = decode_jwt(bob["Authorization"].split()[1], app.state.parbaked.config)["sub"]
    assert not broker.replay_since("/api/sse_photos", 0, owner_id=bob_id)


def test_eject_carries_runnable_realtime_without_parbaked(project):
    route = tool_add_route("/api/notes", stream=True)
    source = project / route["file"]
    source.write_text(
        source.read_text().replace(
            "from parbaked import sse_response",
            "from parbaked import RealtimeBroker, RealtimeEvent, publish_event, sse_response",
        )
    )
    app = boot(project)
    output = eject(project / "export", config=app.state.parbaked.config, standalone=True)
    assert "uvicorn main:app --timeout-graceful-shutdown 5" in (output / "MANIFEST.md").read_text()
    assert (
        "from main import RealtimeBroker, RealtimeEvent, publish_event, sse_response"
        in (output / route["file"]).read_text()
    )
    code = dedent("""\
        import asyncio
        import importlib.abc
        import sys
        from pathlib import Path

        from fastapi import Request

        class DenyParbaked(importlib.abc.MetaPathFinder):
            def find_spec(self, fullname, path, target=None):
                if fullname.split(".")[0] == "parbaked":
                    raise AssertionError("standalone app imported parbaked")

        sys.meta_path.insert(0, DenyParbaked())
        sys.path.insert(0, str(Path.cwd()))
        from main import app, publish_event, sse_response

        assert "/api/notes/_stream" in app.openapi()["paths"]

        async def verify():
            request = Request({"type": "http", "app": app, "headers": [(b"last-event-id", b"0")]})
            publish_event(request, "/api/notes", "created", {"id": 1})
            response = sse_response(request, "/api/notes", last_event_id=0)
            nonce = app.state._parbaked_realtime.boot_nonce
            expected = f"id: {nonce}:1\\nevent: created\\ndata: {{\\"id\\": 1}}\\n\\n"
            async with app.router.lifespan_context(app):
                assert await anext(response.body_iterator) == expected
            try:
                await asyncio.wait_for(anext(response.body_iterator), timeout=2)
            except StopAsyncIteration:
                pass
            else:
                raise AssertionError("standalone lifespan left the SSE stream open")

        asyncio.run(verify())
        """)
    result = subprocess.run(
        [sys.executable, "-I", "-c", code],
        cwd=output,
        capture_output=True,
        text=True,
        env={**os.environ, "DATABASE_URL": f"sqlite:///{output / 'standalone.sqlite3'}"},
        timeout=15,
    )
    assert result.returncode == 0, result.stderr
