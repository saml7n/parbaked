"""Internal :class:`Parbaked` kernel building block.

This module defines the :class:`Parbaked` class that wires the auth router,
admin dashboard, rate limiting, DB engine, email transport, and migrations
onto a FastAPI app. It is the **internal** assembly used by
:func:`parbaked.runtime.create_app`; it is *not* the user-facing entry point.

Users should scaffold a project with ``parbaked new`` and run it with
``parbaked dev`` (which invokes ``parbaked.runtime:create_app`` as a factory).
The public API surface — ``create_app``, ``current_user``, ``get_session``,
``ParbakedConfig``, ``User``, ``UserStatus``, ``ConsoleEmail``, ``ResendEmail``,
``EmailTransport`` — is documented in ``AGENTS.md`` under "Public API surface".
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import secrets as _secrets
import sys
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from sqlalchemy import event, text
from sqlalchemy.engine import Engine, make_url
from sqlmodel import Session, SQLModel, create_engine

from parbaked._log_filters import install_access_log_redaction
from parbaked.admin import build_admin_router
from parbaked.admin_api import build_admin_api_router
from parbaked.auth.deps import make_current_user
from parbaked.auth.router import build_auth_router
from parbaked.auth.validators import install_validation_error_handler
from parbaked.body_limit import BodySizeLimitMiddleware
from parbaked.config import ParbakedConfig
from parbaked.content_type_guard import ContentTypeGuardMiddleware
from parbaked.email.base import EmailTransport
from parbaked.email.console import ConsoleEmail
from parbaked.email.resend import ResendEmail
from parbaked.email.templates import Templates
from parbaked.exceptions import ParbakedConfigError
from parbaked.hooks import Hooks, UserCallback
from parbaked.logging import configure_logging
from parbaked.migrations import apply_migrations
from parbaked.queue import (
    JobRecord,  # noqa: F401 — register JobRecord on SQLModel metadata so create_all picks up _parbaked_jobs (#308 part 1 / #445)
)
from parbaked.ratelimit import install_rate_limiting
from parbaked.security_headers import add_security_headers

_DEFAULT_SECRETS_PATH = Path(".parbaked.json")


def _install_sqlite_fk_pragma(engine: Engine) -> None:
    """Wire ``PRAGMA foreign_keys = ON`` onto every SQLite DBAPI
    connection produced by ``engine`` (#503).

    SQLite ships with FK enforcement OFF by default — the constraint is
    parsed at table-creation time but ignored at runtime, so consumer
    SQLModel fields like
    ``user_id: UUID = Field(foreign_key="users.id", ondelete="CASCADE")``
    silently no-op. Postgres enforces FKs unconditionally so the pragma
    only applies to SQLite engines; gating on
    ``engine.dialect.name == "sqlite"`` keeps the listener safe to wire
    against any future Postgres-backed deploy.

    The listener fires on every fresh DBAPI connect — SQLAlchemy pools
    reuse connections, so the pragma sticks for the lifetime of each
    pooled connection and re-applies whenever the pool grows or
    recycles. Idempotent at the engine level: re-installing for the
    same engine is fine (SQLAlchemy de-dupes), but we only call it
    once at engine-creation time anyway.
    """
    if not engine.url.drivername.startswith("sqlite"):
        return

    @event.listens_for(engine, "connect")
    def _set_sqlite_fk_pragma(dbapi_connection, connection_record):  # noqa: ARG001
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute("PRAGMA foreign_keys = ON")
        finally:
            cursor.close()


def _resolve_relative_sqlite_url(url: str, project_root: Path) -> str:
    """Resolve a relative SQLite file URL (including explicit drivers like
    ``sqlite+pysqlite:///`` and relative ``file:`` URIs) against
    ``project_root`` (#801)."""
    try:
        parsed = make_url(url)
    except Exception:
        return url
    if parsed.get_backend_name() != "sqlite":
        return url
    db = parsed.database
    if not db or db == ":memory:":
        return url
    if db.startswith("file:"):
        from urllib.parse import quote, unquote

        uri_path = db[len("file:") :]
        if (
            not uri_path
            or uri_path == ":memory:"
            or parsed.query.get("mode") == "memory"
            or uri_path.startswith("/")
            or Path(unquote(uri_path)).is_absolute()
        ):
            return url
        resolved = str((project_root / unquote(uri_path)).resolve())
        encoded = quote(resolved, safe="/:")
        return parsed.set(database=f"file:{encoded}").render_as_string(hide_password=False)
    if Path(db).is_absolute():
        return url
    resolved = str((project_root / db).resolve())
    return parsed.set(database=resolved).render_as_string(hide_password=False)


def _validate_frontend_mount_containment(
    config: ParbakedConfig,
    project_root: Path | None = None,
) -> None:
    """Reject ``[frontend]`` configurations whose served path escapes — or
    *is* — the project root (#528).

    The ``parbaked dev`` server mounts ``frontend.source_dir`` (optionally
    suffixed with ``dist_subpath``) as a Starlette ``StaticFiles``
    directory at ``/``. The mounted directory is consumer-controlled via
    ``parbaked.toml``. Without containment validation, three common
    misconfigurations all leak parbaked's own credentials:

    1. ``source_dir = "."`` — serves the project root itself, exposing
       ``.parbaked.json`` (the cached ``jwt_secret`` +
       ``approval_token_secret`` + ``admin_password``), ``.env``,
       ``parbaked.toml``, ``parbaked.db``, ``hooks.py``, and every source
       file. The first of those is a full account-takeover gift: anyone
       holding ``jwt_secret`` can forge admin JWTs end-to-end without a
       password.
    2. ``source_dir = ".."`` (or any traversal that resolves above the
       project root) — escapes the project entirely, e.g. a marker file
       placed in the parent directory becomes reachable as
       ``GET /marker.txt``.
    3. ``source_dir = "/etc"`` (or any other absolute path that lands
       outside the project) — full local-file-inclusion on whatever
       filesystem subtree the operator (or an attacker-controlled
       ``parbaked.toml``) points at.

    A fourth shape — ``source_dir = "web"`` (the documented default) plus
    ``dist_subpath = ".."`` — is harder to spot in code review because
    ``source_dir`` looks innocuous; the traversal hides one field down.
    This guard catches it the same way: the combined effective serve
    root must stay strictly inside the project root.

    The same containment discipline ``parbaked eject`` /
    ``parbaked deploy`` already apply at build time (#121,
    :func:`parbaked.cli.deploy_gen._validate_frontend_inside_project_root`).
    The deploy-time guard rejected ``COPY ../web/`` because the Docker
    build context can't reach outside it; this guard rejects the same
    family of paths at HTTP-serve time because the static mount must
    not reach outside it.

    Rejected paths raise :class:`ParbakedConfigError` with the resolved
    path and the reason — an operator with a typo can self-diagnose
    without grepping source. The error fires at boot, before any
    middleware or route is registered, so a misconfigured
    ``parbaked.toml`` cannot ever bind a port that would serve the
    sensitive files.

    A ``frontend.source_dir`` that points at a path which doesn't exist
    yet is fine — the existing runtime contract is "skip the mount
    silently when the directory is missing so a dev who hasn't built
    the frontend can still hit the API." The containment check operates
    on the resolved abstract path, not on filesystem existence.
    """
    if config.frontend is None or not config.frontend.source_dir:
        return
    resolved_root = project_root.resolve() if project_root is not None else Path.cwd().resolve()
    # ``project_root / abs_path`` returns ``abs_path`` (pathlib semantics
    # for absolute right-hand operands). ``project_root / "."`` resolves
    # to the project root itself. ``project_root / ".."`` escapes.
    source_resolved = (resolved_root / config.frontend.source_dir).resolve()
    # Match the per-mount path the runtime would actually serve, not
    # just ``source_dir`` — a ``dist_subpath = ".."`` slip is the more
    # camouflaged variant (#528 repro 2) and we want the same loud stop
    # for it. When ``build_command`` is empty, ``dist_subpath`` is
    # ignored at mount time, so we ignore it here too: matching the
    # runtime's effective-path logic keeps the guard predictable.
    if config.frontend.build_command:
        effective_resolved = (source_resolved / config.frontend.dist_subpath).resolve()
    else:
        effective_resolved = source_resolved

    def _reject(field: str, raw: str, resolved: Path, reason: str) -> None:
        raise ParbakedConfigError(
            f"parbaked refuses to mount [frontend] {field} = {raw!r} "
            f"(resolves to {resolved}): {reason}. The static mount serves "
            f"the resolved directory at ``/`` — a path that escapes (or "
            f"equals) the project root {resolved_root} would expose "
            f".parbaked.json (JWT secret), .env, parbaked.db, and every "
            f"source file to anyone who can reach the dev server.\n\n"
            f"Set {field} to a subdirectory strictly inside the project "
            f'root (e.g. ``source_dir = "web"``, the documented '
            f"default), or remove the [frontend] block if you don't want "
            f"a frontend mounted. Same containment ``parbaked deploy`` "
            f"already enforces at build time (#121)."
        )

    if not source_resolved.is_relative_to(resolved_root):
        _reject(
            "source_dir",
            config.frontend.source_dir,
            source_resolved,
            "path is outside the project root (containment violation)",
        )
    if source_resolved == resolved_root:
        # ``source_dir = "."`` — the literal project root. Serving it
        # leaks ``.parbaked.json`` etc. wholesale.
        _reject(
            "source_dir",
            config.frontend.source_dir,
            source_resolved,
            "path equals the project root (containment violation)",
        )
    if not effective_resolved.is_relative_to(resolved_root):
        _reject(
            "dist_subpath",
            config.frontend.dist_subpath,
            effective_resolved,
            "combined source_dir/dist_subpath escapes the project root (containment violation)",
        )
    if effective_resolved == resolved_root:
        # ``source_dir = "web"`` + ``dist_subpath = ".."`` resolves
        # back up to the project root — repro 2 in #528. Same leak.
        _reject(
            "dist_subpath",
            config.frontend.dist_subpath,
            effective_resolved,
            "combined source_dir/dist_subpath resolves to the project root (containment violation)",
        )


class Parbaked:
    """Internal kernel assembly behind :func:`parbaked.runtime.create_app`.

    This class is **not the user-facing entry point.** It is the building
    block ``create_app()`` uses to wire the auth router, admin dashboard,
    rate limiting, DB engine, email transport, and migrations onto a
    FastAPI app. Tests and other framework internals construct it directly;
    PoC authors should not.

    **Scaffolding a new project**::

        parbaked new myapp
        cd myapp
        parbaked dev

    **Custom ASGI entry point** (e.g. gunicorn) — use ``create_app``, not
    this class::

        # wsgi.py
        from parbaked.runtime import create_app
        app = create_app()

    **Framework-internal usage** (tests, ``create_app``, advanced wiring) is
    the only context where instantiating this class directly is appropriate::

        # internal / framework code — not for end users
        from fastapi import FastAPI
        from parbaked.app import Parbaked

        app = FastAPI()
        Parbaked(app)

    Every default is overridable via keyword args, env vars (``PARBAKED_*``),
    or by writing values into ``.parbaked.json`` before first boot. The
    public API surface is the eight symbols listed in ``AGENTS.md`` under
    "Public API surface"; ``Parbaked`` itself is intentionally not among
    them.

    See ``AGENTS.md`` "Public API surface".
    """

    def __init__(
        self,
        app: FastAPI | None = None,
        *,
        config: ParbakedConfig | None = None,
        database_url: str | None = None,
        engine: Engine | None = None,
        get_session: Callable[..., Iterator[Session]] | None = None,
        email: EmailTransport | None = None,
        templates: Templates | None = None,
        secrets_file: Path | str = _DEFAULT_SECRETS_PATH,
        project_root: Path | str | None = None,
        admin_password: str | None = None,
        banner: bool = True,
        on_signup: UserCallback | None = None,
        on_verify: UserCallback | None = None,
        on_approve: UserCallback | None = None,
        on_reject: UserCallback | None = None,
        on_delete: UserCallback | None = None,
    ) -> None:
        resolved_root = Path(project_root).resolve() if project_root is not None else None
        if resolved_root is not None:
            digest = hashlib.sha256(os.fsencode(resolved_root)).hexdigest()[:12]
            self.app_id: str = f"app_{digest}"
        else:
            self.app_id = f"app_{uuid.uuid4().hex[:12]}"
        raw_secrets = Path(secrets_file)
        if resolved_root is not None and not raw_secrets.is_absolute():
            self._secrets_file = resolved_root / raw_secrets
        else:
            self._secrets_file = raw_secrets
        self._generated: list[str] = []  # which secrets we auto-generated this boot
        self._from_disk: list[str] = []  # which secrets we loaded from .parbaked.json

        # ---- config -----------------------------------------------------
        self.config = config or (
            ParbakedConfig.from_project_root(resolved_root)
            if resolved_root is not None
            else ParbakedConfig()
        )

        # Refuse to boot when ``[frontend]`` is configured to serve a
        # directory outside (or *equal to*) the project root (#528). The
        # static mount that ``runtime.create_app`` adds later in the boot
        # would otherwise expose ``.parbaked.json`` (JWT secret), ``.env``,
        # ``parbaked.db``, and every source file. We run this before any
        # secrets load / engine create / middleware registration so a
        # misconfigured ``parbaked.toml`` can never bind a port that
        # would serve those files even for a single request. Same
        # containment discipline ``parbaked deploy`` / ``parbaked eject``
        # already enforce at build time (#121).
        _validate_frontend_mount_containment(self.config, project_root=resolved_root)

        # ---- logging ---------------------------------------------------
        # Idempotent — calling Parbaked twice doesn't double-install.
        configure_logging(self.config.effective_log_format())
        # #814 STABLE-BLOCKER — install the access-log redaction filter
        # on the ``uvicorn.access`` logger so token-bearing URL
        # segments (/auth/reset/<JWT>, /auth/verify/<token>,
        # /auth/admin/signin/<token>, /auth/me/email/verify/<token>,
        # /auth/approve/<token>, /auth/reject/<token>) and any
        # ``Authorization: Bearer <jwt>`` headers logged through this
        # logger are replaced with ``<redacted>`` before they reach
        # stdout. Pre-fix, external log aggregators (CloudWatch,
        # Datadog, Fly logs, Sentry breadcrumbs) captured live 1-hour
        # account-takeover credentials verbatim — OWASP-class attacker
        # primitive against any deployment with external log shipping.
        # Idempotent: re-running Parbaked() in the same process (test
        # suite, reload cycle) doesn't double-attach.
        install_access_log_redaction()
        stored = self._load_secrets()

        if not self.config.jwt_secret:
            self.config.jwt_secret = self._resolve_secret("jwt_secret", stored)
        if not self.config.approval_token_secret:
            self.config.approval_token_secret = self._resolve_secret(
                "approval_token_secret", stored
            )

        # Admin password: explicit arg > env > stored > generated
        env_admin = os.getenv("PARBAKED_ADMIN_PASSWORD")
        self.admin_password = (
            admin_password or env_admin or self._resolve_secret("admin_password", stored, length=18)
        )

        self._save_secrets(stored)

        # ---- production-mode safety ------------------------------------
        # When PARBAKED_ENV=production, refuse to boot with auto-generated
        # secrets and warn loudly about anything else that breaks the single-
        # instance assumption. Dev mode is unchanged.
        if self.config.env == "production":
            self._enforce_production_safety()

        # ---- trust_proxy_headers footgun (#794) ------------------------
        # ``trust_proxy_headers=True`` tells parbaked to honour the
        # leftmost ``X-Forwarded-For`` entry as the originating client
        # IP — for audit log records AND as the rate-limiter bucket
        # key. That's only safe when the immediately upstream proxy
        # OVERWRITES inbound XFF before forwarding. Fly's edge APPENDS
        # rather than overwrites (the #726 reproducer: 30/30 brute-
        # force attempts against /auth/login succeeded by rotating
        # XFF), and so do plenty of off-the-shelf reverse-proxy
        # configs. Pre-#794, an operator who flipped the knob on
        # without realising the append-vs-overwrite trap got a silent
        # rate-limit / audit-log bypass. Fire a one-shot stderr WARN
        # at boot so the trade-off is visible — not per-request, so
        # operator log streams aren't drowned. Safe default
        # (``trust_proxy_headers=False``) is silent.
        if self.config.trust_proxy_headers:
            print(
                "⚠ PARBAKED_TRUST_PROXY_HEADERS=true is dangerous if "
                "your proxy doesn't OVERWRITE X-Forwarded-For. Fly's edge "
                "APPENDS (see #726). Per-IP rate limits + audit trails can "
                "be IP-spoofed. Only set this if your proxy strips/"
                "overwrites inbound XFF.",
                file=sys.stderr,
                flush=True,
            )

        # ---- DB ---------------------------------------------------------
        if engine is not None:
            self.engine = engine
        else:
            # Precedence: explicit kwarg > config.database_url
            # (TOML / .env / PARBAKED_DATABASE_URL) > built-in default.
            url = database_url or self.config.database_url
            if resolved_root is not None and resolved_root != Path.cwd().resolve():
                url = _resolve_relative_sqlite_url(url, resolved_root)
            connect_args = {"check_same_thread": False} if url.startswith("sqlite") else {}
            self.engine = create_engine(url, connect_args=connect_args)
        self.database_url = str(self.engine.url)

        # Enable SQLite foreign-key enforcement on every connection
        # (#503). SQLite does not enforce ``FOREIGN KEY`` constraints by
        # default — operators have to set ``PRAGMA foreign_keys = ON``
        # per connection, and SQLAlchemy doesn't do this automatically.
        # Without the pragma, consumer SQLModels using
        # ``ondelete='CASCADE'`` (the documented per-user-table pattern
        # in AGENTS.md, e.g. ``user_id: UUID = Field(foreign_key="users.id",
        # ondelete="CASCADE")``) silently no-op: the constraint is
        # recorded in the schema but never enforced, so a
        # ``DELETE FROM users WHERE ...`` leaves orphan child rows
        # behind. That breaks the GDPR ``DELETE /auth/me`` contract and
        # any other cascade semantics consumers assume. Postgres
        # enforces FKs unconditionally so this is SQLite-only — gated
        # on the dialect name so the pragma never fires against
        # Postgres / MySQL (which would reject it). The listener fires
        # on every fresh DBAPI connect, so connection-pool checkouts
        # automatically get the pragma applied.
        _install_sqlite_fk_pragma(self.engine)

        if get_session is None:

            def _default_get_session() -> Iterator[Session]:
                with Session(self.engine) as session:
                    yield session

            self.get_session = _default_get_session
        else:
            self.get_session = get_session

        # ---- email ------------------------------------------------------
        # Opinionated: ResendEmail if an API key is configured, else
        # ConsoleEmail. Anyone wanting a different provider passes their own
        # EmailTransport in.
        if email is not None:
            self.email = email
        elif self.config.resend_key:
            self.email = ResendEmail(self.config)
        else:
            self.email = ConsoleEmail(config=self.config)

        # One-shot greppable INFO line whenever Resend is the active
        # transport (#225). The boot banner shows this visually too, but
        # operators verifying a freshly-set ``PARBAKED_RESEND_KEY`` want a
        # log line they can ``fly logs | grep resend`` against to confirm
        # the switch actually took effect.
        if isinstance(self.email, ResendEmail):
            logging.getLogger("parbaked.email").info(
                "Resend transport active, sending from %s",
                self.config.effective_mail_from(),
            )

        # ---- production-mode transport check ---------------------------
        # ``email_enabled`` flips True the moment ``admin_email`` is set,
        # even without ``resend_key``. In that state the signup / approval /
        # password-reset paths all try to send mail — but the transport is
        # ``ConsoleEmail``, which prints to stdout. On fly.io that stdout
        # goes to the log pipeline, not the admin's inbox: silent
        # misdelivery. Hard-fail the boot so the operator can't ship a
        # production app that quietly drops admin mail. (#194)
        if (
            self.config.env == "production"
            and self.config.admin_email
            and isinstance(self.email, ConsoleEmail)
        ):
            raise RuntimeError(
                "parbaked refuses to start in production with "
                f"admin_email={self.config.admin_email} but no real email "
                "transport configured. Verify / approval / password-reset "
                "emails would be printed to stdout (e.g. fly logs) instead "
                "of delivered.\n\n"
                "Set PARBAKED_RESEND_KEY to a Resend API key (or pass a "
                "custom EmailTransport via email=...) before booting.\n\n"
                "Get a free key at https://resend.com/api-keys, or run "
                "`parbaked email setup`."
            )

        # ---- assemble ---------------------------------------------------
        self.templates = templates or Templates()
        self.hooks = Hooks(
            on_signup=on_signup,
            on_verify=on_verify,
            on_approve=on_approve,
            on_reject=on_reject,
            on_delete=on_delete,
        )
        self.current_user = make_current_user(self.config, self.get_session)

        self._installed: bool = False

        if app is not None:
            self.install(app, banner=banner)

    # -- public --------------------------------------------------------

    def install(self, app: FastAPI, *, banner: bool = True) -> None:
        """Wire the auth router, admin dashboard, rate limiting, and health
        endpoint onto ``app``.

        Also creates the ``users`` table if it doesn't exist. Idempotent — safe
        to call multiple times.
        """
        if self._installed:
            return

        # Bind this Parbaked instance on the FastAPI app's ``state`` so
        # the public request-scoped helpers (``current_user`` /
        # ``get_session`` / ``session_scope``) can look it up via
        # ``request.app.state.parbaked`` — single source of truth, no
        # module-level mutation (#793 Lift 6). Pre-fix the helpers
        # consulted a module global (``runtime._active``) that
        # ``create_app()`` overwrote on every call, so a process running
        # two parbaked apps (pytest fixtures, mounted multi-tenant ASGI,
        # hot-reload harnesses) silently late-bound every request handler
        # to whichever app was created LAST. ``app.state`` is per-app by
        # construction — when a parent ASGI routes a request to subapp
        # via ``parent.mount("/sub", subapp)``, ``request.app`` is
        # ``subapp`` and the lookup returns the correct ``Parbaked``.
        app.state.parbaked = self

        if self.config.auto_migrate:
            # Brings parbaked's own DB up to the latest schema before any
            # request lands. Raises if a migration fails — the boot is
            # aborted rather than serving against a partial schema (#10).
            apply_migrations(self.engine)
        else:
            # Operator opted out; the DB might be stale. Be loud so the
            # mismatch isn't a silent surprise.
            SQLModel.metadata.create_all(self.engine)
            logging.getLogger("parbaked").warning(
                "auto_migrate=False; schema migrations were NOT applied. "
                "Run `parbaked admin migrate` to bring the DB up to date."
            )

        # Cap incoming bodies so a multi-MB POST to /auth/signup
        # can't tie up memory in the JSON parser (#167). parbaked's
        # biggest legit payload — the magic-link claim body — is well
        # under 1KB; default 8KB leaves comfortable headroom. The cap is
        # tunable via ``config.max_body_kb`` (#261) for deployments
        # whose consumer routes accept larger user content.
        app.add_middleware(
            BodySizeLimitMiddleware,
            max_bytes=self.config.max_body_kb * 1024,
        )

        # JSON-only endpoint Content-Type guard (TESTER a31 Phase 2B —
        # structural fix for the multipart-leak family). Rejects any
        # POST/PUT/PATCH to ``/auth/*`` or ``/admin/api/*`` whose body
        # declares a non-``application/json`` Content-Type with HTTP
        # **415 Unsupported Media Type** — BEFORE pydantic touches the
        # body. Pre-fix, a multipart / form-encoded / text/plain body
        # against ``/auth/signup`` produced a 422 whose ``input`` field
        # echoed the raw request body, including the bare password
        # value in plaintext; the a31 walker (#856) handled the
        # ``password=VALUE`` scalar shape but couldn't reach into
        # multipart envelopes. The boundary check forecloses every
        # current and future content-type variant in one move + fixes
        # the HTTP semantics (422 is "valid request, failed validation"
        # which is wrong for a content-type mismatch).
        #
        # Mounted AFTER the body-size limit so this guard wraps it on
        # the way in — Starlette's add_middleware appends to the outer
        # stack, so the LAST added runs FIRST. The 415-reject fires
        # before BodySizeLimit reads the body, but BodySizeLimit's own
        # check still runs for routes that pass the content-type gate.
        #
        # Form-based parbaked routes (admin login / logout / approve /
        # reject, password-reset form) are exempted by path-pattern
        # match inside the middleware — see
        # :data:`parbaked.content_type_guard._FORM_BASED_PATH_PATTERNS`.
        app.add_middleware(ContentTypeGuardMiddleware)

        # Sanitizing replacement for FastAPI's default
        # ``RequestValidationError`` handler (#414). A JSON body containing
        # a lone Unicode surrogate (e.g. ``"\ud800"``) used to crash with
        # HTTP 500 because the default handler echoes the bad input back
        # in ``detail`` and :class:`JSONResponse.render` can't UTF-8-encode
        # a lone surrogate. Public DoS lever — any unauthenticated client
        # could trip the 500 + log spam. The replacement handler scrubs
        # surrogates with U+FFFD before responding, so the same input gets
        # the usual 422 + structured detail every other malformed body
        # gets.
        install_validation_error_handler(app)

        # Defence-in-depth response headers for HTML pages (#200). Wired
        # before the routers so it sits at the bottom of the middleware
        # stack and stamps every HTML response on the way out.
        add_security_headers(app)

        limiter = install_rate_limiting(app, self.config)
        # Bind the limiter on the Parbaked instance so the public
        # ``@ratelimit`` decorator (#916) can look it up via
        # ``request.app.state.parbaked.limiter`` at request time — same
        # ``app.state.parbaked``-lookup contract ``require_admin`` (#873)
        # uses for ``config``. Module-level state is the wrong shape
        # (#793 Lift 6); per-app state is what consumer decorators need.
        self.limiter = limiter
        app.include_router(
            build_auth_router(
                self.config,
                self.get_session,
                self.email,
                limiter=limiter,
                templates=self.templates,
                hooks=self.hooks,
            )
        )
        app.include_router(
            build_admin_router(
                self.config,
                self.get_session,
                self.admin_password,
                self.email,
                self.templates,
                hooks=self.hooks,
                limiter=limiter,
            )
        )
        # JSON+Bearer admin API (#359). Sits at ``/admin/api/*`` so it
        # doesn't overlap the HTML admin tree at ``/auth/admin/*``.
        # Same ``self.hooks`` instance — so ``on_approve`` /
        # ``on_reject`` fire identically whether the operation came
        # from the HTML dashboard, the CLI, the MCP tool, or this
        # JSON API (the three-surface parity pinned by #332 + #356).
        app.include_router(
            build_admin_api_router(
                self.config,
                self.get_session,
                self.email,
                self.templates,
                hooks=self.hooks,
                limiter=limiter,
            )
        )

        # Health endpoint for fly.io / Cloudflare / k8s / any uptime probe.
        # Confirms the request loop is alive AND the DB is reachable (one
        # ``SELECT 1`` — constant-time on SQLite, sub-millisecond on Postgres,
        # no schema dependencies). Without the DB ping, fly's health check
        # greenlights a server whose SQLite file is missing/corrupt/locked
        # while every real request 500s (#419, originally #272 item 3).
        #
        # No auth — load balancers and uptime monitors hit it without
        # credentials. Exempted from slowapi so fly's polling (every few
        # seconds) doesn't burn the global rate-limit bucket for the proxy
        # IP and starve real traffic.
        engine = self.engine

        # ``methods=["GET", "HEAD"]`` so HEAD probes get the same 200 as
        # GET (with no body, per HTTP spec / Starlette behaviour) instead
        # of the default 405 (#564). Starlette/FastAPI doesn't auto-route
        # HEAD to GET unless the route is registered with HEAD in its
        # methods set; load balancers and uptime monitors (fly.io machine
        # health checks, Cloudflare ``health_check.method = "HEAD"``,
        # Pingdom / UptimeRobot HEAD probes) would otherwise fail-route
        # the deployment as unhealthy. ``include_in_schema=False`` because
        # the endpoint isn't part of the public API contract; uptime
        # probes hit a known path, not an OpenAPI doc.
        # 4B-LOW1 (a31 LOWs) — ``/healthz`` is the Kubernetes /
        # cloud-native idiomatic spelling, hit by every k8s probe and
        # most "is it up?" uptime configs. Pre-fix it fell through the
        # SPA-mount fallback and returned ``index.html`` (HTML, 200),
        # so a JSON-consuming liveness probe got a stable 200 from a
        # dead-DB deployment. Mount as an alias route on the same
        # handler so both spellings return byte-identical JSON.
        @app.api_route(
            "/health",
            methods=["GET", "HEAD"],
            include_in_schema=False,
        )
        @app.api_route(
            "/healthz",
            methods=["GET", "HEAD"],
            include_in_schema=False,
        )
        @limiter.exempt
        def _health() -> JSONResponse:
            # NOT ``async def``: the body does blocking DB I/O via
            # ``engine.connect()`` + ``execute(text("SELECT 1"))``.
            # An ``async`` endpoint runs directly on the event loop, so
            # the worst-case DB-down path (SQLite busy lock → 5s default,
            # pool exhaustion → up to 30s) would freeze *every other*
            # request the server is serving. FastAPI runs sync defs in
            # a threadpool executor — the blocking call now stays off
            # the loop. Devin caught this on PR #438 review.
            try:
                with engine.connect() as conn:
                    conn.execute(text("SELECT 1"))
            except Exception as exc:
                # Sanitise: surface the exception class name only, not the
                # full repr — DSNs, file paths, and driver-specific error
                # text can leak credentials or host details. Operators get
                # enough signal ("OperationalError") to grep logs for the
                # real traceback; uptime monitors get a stable, non-leaky
                # payload.
                return JSONResponse(
                    {
                        "status": "fail",
                        "db": "fail",
                        "error": type(exc).__name__,
                    },
                    status_code=503,
                )
            return JSONResponse({"status": "ok", "db": "ok"})

        self._installed = True
        if banner:
            self._print_banner()

    # -- internals -----------------------------------------------------

    def _resolve_secret(self, key: str, stored: dict, length: int = 32) -> str:
        if value := stored.get(key):
            # Persisted in .parbaked.json from a previous boot. Track so
            # production-mode safety can refuse: prod secrets must come
            # from env vars, not from a file that escapes alongside the
            # build (see #195).
            self._from_disk.append(key)
            return value
        value = _secrets.token_urlsafe(length)
        stored[key] = value
        self._generated.append(key)
        return value

    def _load_secrets(self) -> dict:
        if not self._secrets_file.exists():
            return {}
        try:
            return json.loads(self._secrets_file.read_text())
        except (OSError, json.JSONDecodeError):
            return {}

    def _save_secrets(self, data: dict) -> None:
        if not data:
            return
        # If we can't write the secrets file we'll just regenerate next boot.
        # Loud failure isn't worth blocking startup over.
        with contextlib.suppress(OSError):
            self._secrets_file.write_text(json.dumps(data, indent=2) + "\n")
            with contextlib.suppress(OSError):
                os.chmod(self._secrets_file, 0o600)
            # POSIX mode bits don't apply on Windows — ``os.chmod`` only
            # toggles the read-only bit there, leaving the file readable
            # by any user on the box. Adding a Windows-specific ACL
            # dependency (pywin32) just to plug this is overkill when
            # the env-var path already sidesteps the cached file entirely.
            # Log a one-shot warning so the operator knows. (#194)
            if sys.platform == "win32":
                logging.getLogger("parbaked").warning(
                    "Secrets cached at %s — Windows ACLs are not set, "
                    "so the file may be readable by other users on this "
                    "machine. Consider setting PARBAKED_* secrets as env "
                    "vars and deleting %s.",
                    self._secrets_file,
                    self._secrets_file,
                )

    _PROD_SECRET_HINTS = {
        "jwt_secret": "PARBAKED_JWT_SECRET",
        "approval_token_secret": "PARBAKED_APPROVAL_TOKEN_SECRET",
        "admin_password": "PARBAKED_ADMIN_PASSWORD",
    }

    def _enforce_production_safety(self) -> None:
        """Hard-fail on prod-unsafe boots; warn on prod-suspicious ones.

        Trip-wires:
        - any required secret was auto-generated → ``RuntimeError`` listing
          each unset env var with the exact ``openssl rand -hex 32`` command
        - any required secret was loaded from ``.parbaked.json`` →
          ``RuntimeError`` (#195). Persisted dev secrets defeat the
          rotation story; in prod the contract is env vars only (fly
          secrets / equivalent). The starter has no ``.dockerignore``, so
          a leftover ``.parbaked.json`` ships inside the prod image and
          silently authenticates prod traffic against dev-quality secrets.
        - more than one worker / instance detected → critical log warning
          (parbaked's in-memory rate limit + per-machine secret cache assume
          a single instance; the multi-instance failure mode is "users get
          logged out at random")
        - ``.parbaked.json`` exists in production → log warning recommending
          env-var-only secrets, since persisted secrets defeat the point of
          rotating them via env
        - ``app_url`` is plain http:// → log warning, the admin session
          cookie's ``Secure`` flag won't be set so the cookie is exposed
        """

        # In email mode (#130) the admin password is never read at
        # sign-in — the magic-link to ``admin_email`` is the credential.
        # An auto-generated value is fine; the trip-wire only matters
        # for credentials the running app would actually verify.
        # Admin mode is gated on admin_email, NOT email_enabled — same
        # fix as the login form (Devin Review on #180).
        def _is_unsafe(k: str) -> bool:
            return not (k == "admin_password" and bool(self.config.admin_email))

        unsafe_generated = [k for k in self._generated if _is_unsafe(k)]
        if unsafe_generated:
            cmds = "\n".join(
                f"  export {self._PROD_SECRET_HINTS[k]}=$(openssl rand -hex 32)"
                for k in unsafe_generated
                if k in self._PROD_SECRET_HINTS
            )
            raise RuntimeError(
                "parbaked refuses to start in production with auto-generated "
                f"secrets. The following were generated this boot: "
                f"{', '.join(unsafe_generated)}.\n\n"
                "Set them explicitly via environment variables (or fly "
                "secrets / equivalent) so they survive restarts AND match "
                "across machines:\n\n"
                f"{cmds}\n\n"
                "Then redeploy."
            )

        # Persisted dev secrets (#195). A pre-existing .parbaked.json from a
        # `parbaked dev` run hands the prod boot working secrets — so the
        # auto-generation trip-wire above never fires, and the container
        # ends up serving production traffic with dev-quality credentials.
        # The prod contract is env vars only.
        unsafe_persisted = [k for k in self._from_disk if _is_unsafe(k)]
        if unsafe_persisted:
            envs = ", ".join(
                self._PROD_SECRET_HINTS[k] for k in unsafe_persisted if k in self._PROD_SECRET_HINTS
            )
            raise RuntimeError(
                "parbaked refuses to start in production with secrets read "
                f"from {self._secrets_file}. The following were loaded from "
                f"disk this boot: {', '.join(unsafe_persisted)}.\n\n"
                "Production deploys must set secrets via env vars (fly "
                f"secrets / equivalent: {envs}). Persisted dev secrets "
                "defeat the rotation story and silently authenticate prod "
                "traffic with dev-quality credentials. Run `parbaked "
                "secrets` (or `parbaked push-secrets`) and remove "
                f"{self._secrets_file} before re-deploying."
            )

        # Multi-instance detection. We respect WEB_CONCURRENCY (Heroku/fly
        # convention) and the gunicorn/uvicorn --workers flag echoed into
        # the same env var. Anything other than 1 (or unset) is suspect.
        workers = os.environ.get("WEB_CONCURRENCY", "1")
        try:
            n_workers = int(workers)
        except ValueError:
            n_workers = 1
        if n_workers > 1:
            logging.getLogger("parbaked").critical(
                "parbaked is running in production with WEB_CONCURRENCY=%s. "
                "parbaked assumes a single instance — the in-memory rate "
                "limit and the .parbaked.json secret cache won't be shared "
                "between workers. Either set WEB_CONCURRENCY=1, or run a "
                "single uvicorn process behind a load balancer.",
                workers,
            )

        if self._secrets_file.exists():
            logging.getLogger("parbaked").warning(
                "parbaked is running in production but %s exists on disk. "
                "Prefer env-var-only secrets in production so they can be "
                "rotated without redeploying a new file.",
                self._secrets_file,
            )

        if self.config.app_url.startswith("http://"):
            logging.getLogger("parbaked").warning(
                "parbaked is running in production with app_url=%s. The "
                "admin session cookie's Secure flag won't be set, so the "
                "cookie can be exfiltrated over a plaintext connection. "
                "Set PARBAKED_APP_URL to your https:// origin.",
                self.config.app_url,
            )

    def _print_banner(self) -> None:
        from parbaked import __version__

        base_url = self.config.app_url.rstrip("/")
        admin_url = f"{base_url}/auth/admin"
        app_url = f"{base_url}/"
        if not self.config.email_enabled:
            email_status = "disabled (dashboard-only)"
        elif isinstance(self.email, ConsoleEmail):
            email_status = "Console (printed below)"
        elif isinstance(self.email, ResendEmail):
            # Flag the sandbox sender explicitly so an operator who left
            # PARBAKED_MAIL_FROM unset realises mail is going out from
            # Resend's shared onboarding address (#225). Easy to miss when
            # the banner just says "Resend → onboarding@resend.dev".
            mail_from = self.config.effective_mail_from()
            sandbox_tag = " (sandbox sender)" if not self.config.mail_from else ""
            email_status = f"Resend → {mail_from}{sandbox_tag}"
        else:
            email_status = type(self.email).__name__

        is_prod = self.config.env == "production"
        title = f"parbaked v{__version__} is running"
        if is_prod:
            title += " · production"

        # Build the label/value rows first so we can size the box around
        # the longest content. Each entry is the body text rendered inside
        # the "║  ...║" frame.
        #
        # Banner shape (#328): URLs are grouped by audience so an indie
        # dev's first 30 seconds doesn't mix a consumer-facing SPA mount
        # with the operator-only admin UI. The previous "Sign up at:
        # /auth/signup" row pointed at a POST JSON endpoint that 405s in
        # a browser — first click, lost trust.
        rows: list[str] = []
        has_frontend = self.config.frontend is not None
        if has_frontend:
            # Section header is left-aligned without indentation; the row
            # under it is indented to match the existing "Admin email:" /
            # "Database:" rows.
            rows.append("Frontend:")
            rows.append(f"  {'App:':<12}{app_url}")
            # Blank spacer between sections — rendered as a row of
            # padding inside the box border so the box stays rectangular.
            rows.append("")
        rows.append("Backend:")
        rows.append(f"  {'Admin UI:':<12}{admin_url}")
        # Per-mode admin badge (#130): in email mode the admin's inbox
        # IS the badge — print the address so the operator knows where
        # the sign-in link will go. In no-email mode fall back to the
        # printed password. In prod, the password is exactly the env
        # var the operator set — printing it would just be noise (and a
        # log-leak risk), so we suppress that line.
        # Admin mode is gated on admin_email, NOT email_enabled — a project
        # with resend_key (for user mail) but no admin_email still uses the
        # password gate. Devin Review on #180.
        if bool(self.config.admin_email):
            rows.append(f"  {'Admin email:':<12}{self.config.admin_email}")
        elif not is_prod:
            rows.append(f"  {'Admin pass:':<12}{self.admin_password}")
        rows.append(f"  {'Email out:':<12}{email_status}")
        rows.append(f"  {'Database:':<12}{self.database_url}")

        # Optional "Discovered:" block (#306). Only rendered when at
        # least one of ``models.py`` / ``hooks.py`` / ``routes/*.py``
        # actually contributed something — fresh ``parbaked new`` with
        # no overrides stays as terse as before. The block sits between
        # the main rows and any notes (auto-generated-secrets warning)
        # so the warning keeps the bottom-of-banner emphasis.
        discovered_rows = self._build_discovered_rows()

        # Optional dev-mode-only nudge rows. In prod, _enforce_production_safety
        # has already raised if any secret was auto-generated, so this branch
        # never fires there.
        notes: list[str] = []
        if self._generated and not is_prod:
            notes.append("⚠ Auto-generated secrets stored in .parbaked.json")
            notes.append("  Add it to .gitignore. For prod, set env vars instead.")

        # Compute the inner content width. 64 is the historical default;
        # grow when the longest row would otherwise overflow the box
        # border (long custom domains, multi-byte mail_from, etc. — #206).
        # ``len()`` on a str is the codepoint count, which matches what
        # the terminal renders for ASCII + the BMP characters parbaked
        # uses (URLs, emails, paths, the warn glyph). Wide East-Asian
        # text would still look off but isn't expected in any of these
        # fields.
        inner = 2 + max(
            (len(s) for s in (title, *rows, *discovered_rows, *notes)),
            default=0,
        )
        width = max(64, inner + 2)  # +2 for the right-side padding
        # `width - 2 - len(title)` is the title row's right-pad budget.
        # Both rows() and notes() use `.ljust(width - 2)` so they line up
        # with the border at the right.

        lines = [
            "",
            "╔" + "═" * width + "╗",
            "║  " + title + " " * (width - 2 - len(title)) + "║",
            "╠" + "═" * width + "╣",
        ]
        for row in rows:
            lines.append("║  " + row.ljust(width - 2) + "║")
        if discovered_rows:
            lines.append("║" + " " * width + "║")
            for row in discovered_rows:
                lines.append("║  " + row.ljust(width - 2) + "║")
        if notes:
            lines.append("║" + " " * width + "║")
            for note in notes:
                lines.append("║  " + note.ljust(width - 2) + "║")

        lines.append("╚" + "═" * width + "╝")
        lines.append("")
        print("\n".join(lines), flush=True)

    def _build_discovered_rows(self) -> list[str]:
        """Render the "Discovered:" sub-block for the boot banner (#306).

        Reports whatever ``runtime.create_app()`` auto-loaded — consumer
        tables from ``models.py``, lifecycle hooks from ``hooks.py``,
        route files from ``routes/``. The block is meant to collapse the
        "did my hook actually wire up?" debugging loop into a glance at
        the boot output: if you dropped a ``hooks.py`` and it's not
        listed here, parbaked didn't pick it up.

        Returns ``[]`` when ``runtime.create_app`` didn't stash a
        discovery snapshot (Parbaked constructed directly in a test, or
        nothing autoloaded) so the banner stays as compact as before
        for the no-overrides case. The "Discovered:" header line is
        included in the return so the caller can treat the rows as an
        atomic block.
        """
        snapshot = getattr(self, "_discovered", None)
        if not snapshot:
            return []
        models = snapshot.get("models") or []
        hooks = snapshot.get("hooks") or []
        route_total = snapshot.get("routes_total") or 0
        route_breakdown = snapshot.get("routes_by_subdir") or {}

        # Suppress the block entirely when nothing autoloaded — fresh
        # ``parbaked new`` with no consumer ``models.py`` / ``hooks.py``
        # / ``routes/*.py`` shouldn't pay banner real estate for empty
        # rows. The "common no-overrides case" wanted explicitly in
        # #306.
        if not models and not hooks and route_total == 0:
            return []

        rows: list[str] = ["Discovered:"]
        label_width = 10  # "models" / "hooks" / "routes" + padding
        if models:
            # Use "consumer table" / "consumer tables" — distinguishes
            # consumer-defined tables from parbaked's own (users, schema-
            # version). Drop the names too: long lists wrap the box
            # ugly, and the count + sample is what a consumer scanning
            # for "did my model autoload" actually wants.
            sample = ", ".join(models[:3])
            if len(models) > 3:
                sample += ", …"
            noun = "consumer table" if len(models) == 1 else "consumer tables"
            rows.append(f"  {'models':<{label_width}}{len(models)} {noun} ({sample})")
        if hooks:
            rows.append(f"  {'hooks':<{label_width}}{', '.join(hooks)}")
        if route_total:
            # Per-subdir breakdown only when there are non-root buckets
            # to show. A flat ``routes/index.py`` + ``routes/dashboard.py``
            # layout would otherwise render "5 (/ × 5)" which is noise.
            non_root = sorted((k, v) for k, v in route_breakdown.items() if k)
            root_count = route_breakdown.get("", 0)
            if non_root:
                parts = [f"/{name} × {count}" for name, count in non_root]
                # 4B-LOW2 (a31 LOWs) — when both flat (``routes/pin.py``)
                # and subdir (``routes/api/*.py``) files are mounted, the
                # flat bucket was silently dropped from the breakdown so
                # the displayed count and the listed parts disagreed
                # (banner said "4 (/api × 3)" instead of "4 (/api × 3,
                # / × 1)" and ``/pin`` looked unmounted). Include the
                # flat bucket explicitly when it co-exists with non-root
                # buckets — the all-flat case still suppresses (the
                # original "/ × N" noise we wanted to avoid).
                if root_count:
                    parts.append(f"/ × {root_count}")
                rows.append(f"  {'routes':<{label_width}}{route_total} ({', '.join(parts)})")
            else:
                rows.append(f"  {'routes':<{label_width}}{route_total}")
        return rows
