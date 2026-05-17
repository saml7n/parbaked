"""Kernel runtime — ``create_app()`` finds your routes instead of you wiring them (#45).

Convention::

    routes/index.py         → /
    routes/dashboard.py     → /dashboard
    routes/api/users.py     → /api/users

Each file must expose a module-level ``router: APIRouter``. Files without
one (or files starting with ``_``) are skipped quietly. Import errors
abort startup with a diagnostic that names the offending file — no
silent skipping of broken modules.

User routes that want the authenticated active user::

    from fastapi import APIRouter, Depends
    from parbaked.runtime import current_user

    router = APIRouter()

    @router.get("")
    def view(user = Depends(current_user)):
        return {"email": user.email}

The dependency resolves to the active Parbaked instance set up by
``create_app()``.
"""

from __future__ import annotations

import importlib.util
import logging
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Depends, FastAPI
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlmodel import Session

from parbaked.app import Parbaked
from parbaked.config import ParbakedConfig

if TYPE_CHECKING:
    from parbaked.auth.models import User

logger = logging.getLogger("parbaked.runtime")

_active: Parbaked | None = None
_bearer = HTTPBearer(auto_error=False)


def _get_active() -> Parbaked:
    if _active is None:
        raise RuntimeError(
            "parbaked.runtime has no active instance — call create_app() "
            "before issuing requests (or use Parbaked(app) directly)."
        )
    return _active


async def current_user(
    creds: HTTPAuthorizationCredentials | None = Depends(_bearer),
) -> User:
    """FastAPI dependency for the authenticated active user.

    Late-binds to the active Parbaked instance so route files can import
    this at module load — before ``create_app()`` has run.
    """
    pb = _get_active()
    with Session(pb.engine) as session:
        return await pb.current_user(creds=creds, session=session)


def _path_to_prefix(rel: Path) -> str:
    """Convert ``routes/api/users.py`` → ``/api/users``, ``index.py`` → ``""``."""
    parts = list(rel.with_suffix("").parts)
    if parts and parts[-1] == "index":
        parts = parts[:-1]
    if not parts:
        return ""
    return "/" + "/".join(parts)


def _load_route_module(file_path: Path, module_name: str) -> Any:
    """Import a routes/*.py file. Raises on import failure with the file path."""
    spec = importlib.util.spec_from_file_location(module_name, file_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot build import spec for {file_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


def _discover_routes(app: FastAPI, routes_dir: Path) -> int:
    """Walk ``routes_dir``, mount any module-level ``router`` onto ``app``.

    Returns the number of routers mounted. Raises ``RuntimeError`` with
    the offending path on the first import failure — partial discovery
    is worse than a clear stop.
    """
    if not routes_dir.exists():
        logger.debug("routes_dir %s does not exist — skipping discovery.", routes_dir)
        return 0

    count = 0
    for file_path in sorted(routes_dir.rglob("*.py")):
        if file_path.name.startswith("_"):
            continue
        rel = file_path.relative_to(routes_dir)
        module_name = "parbaked_routes." + ".".join(
            p.replace("-", "_") for p in rel.with_suffix("").parts
        )
        try:
            module = _load_route_module(file_path, module_name)
        except Exception as exc:
            raise RuntimeError(
                f"Failed to import route file {file_path}: {exc}"
            ) from exc

        router = getattr(module, "router", None)
        if not isinstance(router, APIRouter):
            logger.debug(
                "Skipping %s — no module-level `router: APIRouter`.", file_path
            )
            continue
        prefix = _path_to_prefix(rel)
        app.include_router(router, prefix=prefix)
        count += 1
        logger.info("Mounted %s at %s", file_path, prefix or "/")
    return count


def create_app(
    *,
    routes_dir: Path | str | None = None,
    config: ParbakedConfig | None = None,
    **parbaked_kwargs: Any,
) -> FastAPI:
    """Build a FastAPI app with parbaked wired up + routes auto-discovered.

    ``routes_dir`` defaults to ``config.routes_dir`` (set in parbaked.toml
    or via ``PARBAKED_ROUTES_DIR``). Extra kwargs are forwarded to
    :class:`Parbaked` — pass ``email=``, ``database_url=``, hooks, etc.
    """
    global _active
    cfg = config or ParbakedConfig()
    app = FastAPI()
    pb = Parbaked(app, config=cfg, **parbaked_kwargs)
    _active = pb

    resolved_routes_dir = Path(routes_dir) if routes_dir is not None else Path(cfg.routes_dir)
    _discover_routes(app, resolved_routes_dir)
    return app


def _reset_for_tests() -> None:
    """Clear the module-level active instance. Test-only."""
    global _active
    _active = None
