"""Single-instance maintenance state and HTTP request gate."""

from __future__ import annotations

import logging
import os
import re
import sys
from datetime import UTC, datetime
from enum import StrEnum
from html import escape
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import unquote, urlparse

from pydantic import BaseModel, Field, model_validator
from sqlalchemy.engine import URL, make_url
from starlette._utils import get_route_path
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers
from starlette.responses import HTMLResponse, JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

logger = logging.getLogger(__name__)


class MaintenanceMode(StrEnum):
    off = "off"
    full = "full"
    signups = "signups"


class MaintenanceOptions(BaseModel):
    enabled: bool
    mode: MaintenanceMode | None = None
    message: str | None = None
    retry_after: int | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def _validate_enabled_mode(self) -> MaintenanceOptions:
        if self.enabled and self.mode == MaintenanceMode.off:
            raise ValueError("mode cannot be 'off' when enabled is True")
        return self


class MaintenanceState(BaseModel, frozen=True):
    enabled: bool = False
    mode: MaintenanceMode = MaintenanceMode.off
    message: str | None = None
    retry_after: int | None = Field(default=None, ge=0)
    updated_at: str | None = None


def _database_path(database_url: str | URL) -> Path | None:
    url = make_url(database_url)
    database = url.database
    if url.get_backend_name() != "sqlite" or not database or database == ":memory:":
        return None
    uri_enabled = str(url.query.get("uri", "")).strip().lower() in {
        "true",
        "yes",
        "on",
        "y",
        "t",
        "1",
    }
    if database.startswith("file:") and uri_enabled:
        if database.startswith("file://"):
            uri = urlparse(database)
            if uri.netloc not in {"", "localhost"}:
                return None
            database = f"file:{uri.path}"
        database = unquote(database.removeprefix("file:"))
        if not database or database == ":memory:" or url.query.get("mode") == "memory":
            return None
        if sys.platform == "win32" and re.match(r"^/[A-Za-z]:/", database):
            database = database[1:]
    return Path(database).absolute()


class MaintenanceStore:
    def __init__(self, database_url: str | URL) -> None:
        self._database_path = _database_path(database_url)
        self._state = MaintenanceState()

    @property
    def file_backed(self) -> bool:
        return self._database_path is not None

    @property
    def path(self) -> Path | None:
        if self._database_path is None:
            return None
        return Path(f"{self._database_path.resolve()}.maintenance.json")

    def read(self, *, strict: bool = False) -> MaintenanceState:
        try:
            path = self.path
            if path is None:
                return self._state
            return MaintenanceState.model_validate_json(path.read_bytes())
        except FileNotFoundError:
            return MaintenanceState()
        except (OSError, ValueError, TypeError, RuntimeError) as exc:
            if strict:
                raise
            logger.warning(
                "Could not read maintenance state (%s); treating it as off.", type(exc).__name__
            )
            return MaintenanceState()

    def update(self, options: MaintenanceOptions) -> MaintenanceState:
        path = self.path
        if not options.enabled:
            if path is not None:
                path.unlink(missing_ok=True)
            self._state = MaintenanceState()
            return self._state

        state = MaintenanceState(
            enabled=True,
            mode=options.mode or MaintenanceMode.full,
            message=options.message,
            retry_after=options.retry_after,
            updated_at=datetime.now(UTC).isoformat(),
        )
        if path is None:
            self._state = state
        else:
            with NamedTemporaryFile(dir=path.parent, delete=False) as temp:
                temp_path = Path(temp.name)
                try:
                    temp.write(state.model_dump_json().encode("utf-8"))
                    temp.close()
                    os.chmod(temp_path, 0o644)
                    os.replace(temp_path, path)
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

    def score(exact: str, wildcard: str) -> tuple[float, int]:
        if exact in qualities:
            return qualities[exact], 2
        if wildcard in qualities:
            return qualities[wildcard], 1
        return qualities.get("*/*", 0), 0

    html_score = score("text/html", "text/*")
    return html_score[0] > 0 and html_score > score("application/json", "application/*")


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
        state = await run_in_threadpool(store.read) if store.file_backed else store.read()
        invite_token = (
            path.removeprefix("/auth/invite/") if path.startswith("/auth/invite/") else ""
        )
        blocked = state.mode == MaintenanceMode.full or (
            state.mode == MaintenanceMode.signups
            and scope["method"] == "POST"
            and (path == "/auth/signup" or (invite_token and "/" not in invite_token))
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
