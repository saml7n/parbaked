"""Single-instance maintenance state and HTTP request gate."""

from __future__ import annotations

import os
from datetime import UTC, datetime
from enum import StrEnum
from html import escape
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import unquote

from pydantic import BaseModel, Field
from sqlalchemy.engine import URL, make_url
from starlette._utils import get_route_path
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers
from starlette.responses import HTMLResponse, JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send


class MaintenanceMode(StrEnum):
    off = "off"
    full = "full"
    signups = "signups"


class MaintenanceOptions(BaseModel):
    enabled: bool
    mode: MaintenanceMode | None = None
    message: str | None = None
    retry_after: int | None = Field(default=None, ge=0)


class MaintenanceState(BaseModel, frozen=True):
    enabled: bool = False
    mode: MaintenanceMode = MaintenanceMode.off
    message: str | None = None
    retry_after: int | None = Field(default=None, ge=0)
    updated_at: str | None = None


def _state_path(database_url: str | URL) -> Path | None:
    url = make_url(database_url)
    database = url.database
    if url.get_backend_name() != "sqlite" or not database or database == ":memory:":
        return None
    if database.startswith("file:") and url.query.get("uri") in {"true", "1", "yes", "on"}:
        database = unquote(database.removeprefix("file:"))
        if not database or database == ":memory:" or url.query.get("mode") == "memory":
            return None
    return Path(f"{database}.maintenance.json").absolute()


class MaintenanceStore:
    def __init__(self, database_url: str | URL) -> None:
        self.path = _state_path(database_url)
        self._state = MaintenanceState()

    def read(self) -> MaintenanceState:
        if self.path is None:
            return self._state
        try:
            data = self.path.read_bytes()
        except FileNotFoundError:
            return MaintenanceState()
        return MaintenanceState.model_validate_json(data)

    def update(self, options: MaintenanceOptions) -> MaintenanceState:
        mode = (options.mode or MaintenanceMode.full) if options.enabled else MaintenanceMode.off
        state = MaintenanceState(
            enabled=mode != MaintenanceMode.off,
            mode=mode,
            message=options.message,
            retry_after=options.retry_after,
            updated_at=datetime.now(UTC).isoformat(),
        )
        if self.path is None:
            self._state = state
        else:
            with NamedTemporaryFile(dir=self.path.parent, delete=False) as temp:
                temp_path = Path(temp.name)
                try:
                    temp.write(state.model_dump_json().encode("utf-8"))
                    temp.close()
                    os.replace(temp_path, self.path)
                finally:
                    temp_path.unlink(missing_ok=True)
        return state


def _prefers_html(headers: Headers) -> bool:
    qualities: dict[str, float] = {}
    for accept in headers.getlist("accept"):
        for item in accept.split(","):
            media_type, *params = item.lower().split(";")
            quality = 1.0
            for param in params:
                key, _, value = param.strip().partition("=")
                if key == "q":
                    try:
                        quality = float(value)
                    except ValueError:
                        quality = 0
                    break
            media_type = media_type.strip()
            if 0 <= quality <= 1:
                qualities[media_type] = max(quality, qualities.get(media_type, 0))
    json_quality = qualities.get(
        "application/json", qualities.get("application/*", qualities.get("*/*", 0))
    )
    html_quality = qualities.get("text/html", 0)
    return html_quality > 0 and (
        html_quality > json_quality
        or (html_quality == json_quality and "application/json" not in qualities)
    )


class MaintenanceModeMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = get_route_path(scope).rstrip("/")
        if path in {"/health", "/healthz", "/auth/admin", "/admin/api"} or path.startswith(
            ("/auth/admin/", "/admin/api/")
        ):
            await self.app(scope, receive, send)
            return

        store: MaintenanceStore = scope["app"].state.maintenance
        state = await run_in_threadpool(store.read) if store.path is not None else store.read()
        blocked = state.mode == MaintenanceMode.full or (
            state.mode == MaintenanceMode.signups
            and scope["method"] == "POST"
            and path == "/auth/signup"
        )
        if not state.enabled or not blocked:
            await self.app(scope, receive, send)
            return

        default = (
            "Signups are temporarily paused."
            if state.mode == MaintenanceMode.signups
            else "This app is temporarily offline for maintenance. Please try again later."
        )
        detail = state.message or default
        headers = {"Cache-Control": "no-store", "Vary": "Accept"}
        if state.retry_after is not None:
            headers["Retry-After"] = str(state.retry_after)
        if _prefers_html(Headers(scope=scope)):
            response = HTMLResponse(
                '<!doctype html><html lang="en"><meta charset="utf-8">'
                '<meta name="viewport" content="width=device-width, initial-scale=1">'
                "<title>Maintenance</title><main><h1>Maintenance</h1>"
                f"<p>{escape(detail)}</p></main></html>",
                status_code=503,
                headers=headers,
            )
        else:
            response = JSONResponse(
                {"detail": detail, "maintenance": True, "mode": state.mode},
                status_code=503,
                headers=headers,
            )
        await response(scope, receive, send)
