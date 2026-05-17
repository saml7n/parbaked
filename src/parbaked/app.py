"""The :class:`Parbaked` one-call setup class.

Goal: ``Parbaked(app)`` should be the *only* line a PoC author has to write to
get signup-with-approval + rate limiting + an admin dashboard.

Everything is overridable — pass an explicit ``config``, ``engine``,
``email``, etc. — but the defaults are tuned so the empty-args form Just Works
in development. Secrets that aren't set via env vars are generated on first
boot and persisted to ``.parbaked.json`` (which is gitignored, like ``.env``).
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import secrets as _secrets
from collections.abc import Callable, Iterator
from pathlib import Path

from fastapi import FastAPI
from sqlalchemy.engine import Engine
from sqlmodel import Session, SQLModel, create_engine

from parbaked.admin import build_admin_router
from parbaked.auth.deps import make_current_user
from parbaked.auth.router import build_auth_router
from parbaked.config import ParbakedConfig
from parbaked.email.base import EmailTransport
from parbaked.email.console import ConsoleEmail
from parbaked.email.resend import ResendEmail
from parbaked.email.templates import Templates
from parbaked.hooks import Hooks, UserCallback
from parbaked.logging import configure_logging
from parbaked.migrations import apply_migrations
from parbaked.ratelimit import install_rate_limiting

_DEFAULT_SECRETS_PATH = Path(".parbaked.json")
_DEFAULT_DATABASE_URL = "sqlite:///./parbaked.db"


class Parbaked:
    """One-call setup for the parbaked stack.

    Typical usage — zero configuration, everything auto-generated:

        from fastapi import FastAPI
        from parbaked import Parbaked

        app = FastAPI()
        parbaked = Parbaked(app)

        @app.get("/profile")
        def profile(user = Depends(parbaked.current_user)):
            return {"email": user.email}

    Every default is overridable via keyword args, env vars (``PARBAKED_*``),
    or by writing values into ``.parbaked.json`` before first boot.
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
        admin_password: str | None = None,
        banner: bool = True,
        on_signup: UserCallback | None = None,
        on_verify: UserCallback | None = None,
        on_approve: UserCallback | None = None,
        on_reject: UserCallback | None = None,
    ) -> None:
        self._secrets_file = Path(secrets_file)
        self._generated: list[str] = []  # which secrets we auto-generated this boot

        # ---- config -----------------------------------------------------
        self.config = config or ParbakedConfig()

        # ---- logging ---------------------------------------------------
        # Idempotent — calling Parbaked twice doesn't double-install.
        configure_logging(self.config.effective_log_format())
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
            admin_password
            or env_admin
            or self._resolve_secret("admin_password", stored, length=18)
        )

        self._save_secrets(stored)

        # ---- production-mode safety ------------------------------------
        # When PARBAKED_ENV=production, refuse to boot with auto-generated
        # secrets and warn loudly about anything else that breaks the single-
        # instance assumption. Dev mode is unchanged.
        if self.config.env == "production":
            self._enforce_production_safety()

        # ---- DB ---------------------------------------------------------
        if engine is not None:
            self.engine = engine
        else:
            # Precedence: explicit kwarg > config.database_url (TOML or
            # PARBAKED_DATABASE_URL env) > legacy DATABASE_URL > default.
            # The legacy DATABASE_URL path is back-compat for v0.7/v0.8;
            # v1.0 drops it. We log a one-time hint when it's the active
            # source so operators see the migration prompt.
            #
            # ``model_fields_set`` tells us which fields were provided by
            # SOME source (env, .env, TOML) vs left at default. Without
            # this, a user explicitly setting ``database_url`` to the
            # default value would still trigger the legacy fallback —
            # exactly the schema-mixing footgun this PR removes.
            db_url_explicitly_set = "database_url" in self.config.model_fields_set
            using_legacy = (
                database_url is None
                and not db_url_explicitly_set
                and os.getenv("DATABASE_URL")
            )
            if using_legacy:
                url = os.getenv("DATABASE_URL")
                logging.getLogger("parbaked").info(
                    "Using legacy DATABASE_URL=%s for parbaked tables. v1.0 "
                    "will drop this fallback — set `database_url` in "
                    "parbaked.toml (or the PARBAKED_DATABASE_URL env var) "
                    "to make it explicit.",
                    url,
                )
            else:
                url = database_url or self.config.database_url
            connect_args = (
                {"check_same_thread": False} if url.startswith("sqlite") else {}
            )
            self.engine = create_engine(url, connect_args=connect_args)
        self.database_url = str(self.engine.url)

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
            self.email = ConsoleEmail()

        # ---- assemble ---------------------------------------------------
        self.templates = templates or Templates()
        self.hooks = Hooks(
            on_signup=on_signup,
            on_verify=on_verify,
            on_approve=on_approve,
            on_reject=on_reject,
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

        limiter = install_rate_limiting(app, self.config)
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
        if self.config.google_enabled:
            from parbaked.auth.google import build_google_router

            app.include_router(
                build_google_router(
                    self.config,
                    self.get_session,
                    self.email,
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
            )
        )

        # Health endpoint for fly.io / Cloudflare / k8s / any uptime probe.
        # Intentionally simple — just confirms the process is running and the
        # event loop is responsive. No DB ping (don't want to amplify upstream
        # outages by failing the health check too).
        @app.get("/health", include_in_schema=False)
        async def _health() -> dict[str, str]:
            return {"status": "ok"}

        self._installed = True
        if banner:
            self._print_banner()

    # -- internals -----------------------------------------------------

    def _resolve_secret(self, key: str, stored: dict, length: int = 32) -> str:
        if value := stored.get(key):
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
        if self._generated:
            cmds = "\n".join(
                f"  export {self._PROD_SECRET_HINTS[k]}=$(openssl rand -hex 32)"
                for k in self._generated if k in self._PROD_SECRET_HINTS
            )
            raise RuntimeError(
                "parbaked refuses to start in production with auto-generated "
                f"secrets. The following were generated this boot: "
                f"{', '.join(self._generated)}.\n\n"
                "Set them explicitly via environment variables (or fly "
                "secrets / equivalent) so they survive restarts AND match "
                "across machines:\n\n"
                f"{cmds}\n\n"
                "Then redeploy."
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

        admin_url = f"{self.config.app_url.rstrip('/')}/auth/admin"
        signup_url = f"{self.config.app_url.rstrip('/')}/auth/signup"
        if isinstance(self.email, ConsoleEmail):
            email_status = "Console (printed below)"
        elif isinstance(self.email, ResendEmail):
            email_status = f"Resend → {self.config.effective_mail_from()}"
        else:
            email_status = type(self.email).__name__

        width = 64
        is_prod = self.config.env == "production"
        title = f"parbaked v{__version__} is running"
        if is_prod:
            title += " · production"
        lines = [
            "",
            "╔" + "═" * width + "╗",
            "║  " + title + " " * (width - 2 - len(title)) + "║",
            "╠" + "═" * width + "╣",
            "║  " + f"{'Sign up at:':<14}{signup_url}".ljust(width - 2) + "║",
            "║  " + f"{'Admin panel:':<14}{admin_url}".ljust(width - 2) + "║",
            "║  " + f"{'Admin user:':<14}{'admin'}".ljust(width - 2) + "║",
        ]
        # In prod the admin password is exactly the env var the operator
        # set — printing it would just be noise (and a log-leak risk).
        if not is_prod:
            lines.append(
                "║  " + f"{'Admin pass:':<14}{self.admin_password}".ljust(width - 2) + "║"
            )
        lines.append("║  " + f"{'Email out:':<14}{email_status}".ljust(width - 2) + "║")
        lines.append("║  " + f"{'Database:':<14}{self.database_url}".ljust(width - 2) + "║")

        # Dev-mode-only nudge. In prod, _enforce_production_safety has
        # already raised if any secret was auto-generated, so this branch
        # never fires there.
        if self._generated and not is_prod:
            lines.append("║" + " " * width + "║")
            note1 = "⚠ Auto-generated secrets stored in .parbaked.json"
            note2 = "  Add it to .gitignore. For prod, set env vars instead."
            lines.append("║  " + note1.ljust(width - 2) + "║")
            lines.append("║  " + note2.ljust(width - 2) + "║")

        lines.append("╚" + "═" * width + "╝")
        lines.append("")
        print("\n".join(lines), flush=True)
