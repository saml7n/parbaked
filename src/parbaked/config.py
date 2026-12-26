"""Runtime configuration for parbaked.

Settings load in this precedence (highest wins):

1. Explicit kwargs to ``ParbakedConfig(...)`` / ``Parbaked(...)``
2. ``PARBAKED_*`` environment variables
3. ``.env`` file (via pydantic-settings)
4. ``parbaked.toml`` at the project root
5. Hard-coded field defaults

``parbaked.toml`` is the v0.9 single source of truth (#44). Env vars override
file values so secrets stay out of git in prod. Existing v0.7 projects with no
``parbaked.toml`` keep working — the loader is fully backwards-compatible.
"""

from __future__ import annotations

import logging
import os
import re
import tomllib
import unicodedata
from contextvars import ContextVar
from ipaddress import IPv4Address, IPv6Address
from pathlib import Path
from typing import Any, Literal

import idna
from pydantic import (
    BaseModel,
    ConfigDict,
    EmailStr,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)
from pydantic_settings import (
    BaseSettings,
    DotEnvSettingsSource,
    EnvSettingsSource,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
    TomlConfigSettingsSource,
)

from parbaked.exceptions import ParbakedConfigError

logger = logging.getLogger("parbaked.config")

Environment = Literal["development", "production"]

_toml_file_override: ContextVar[Path | None] = ContextVar(
    "_parbaked_toml_file_override", default=None
)


class _StrictTomlConfigSettingsSource(TomlConfigSettingsSource):
    """TOML source that rejects unknown top-level keys (#191).

    The model itself stays ``extra="ignore"`` because env vars share the same
    namespace and operators routinely set ``PARBAKED_*`` env vars that aren't
    parbaked settings (fly.io sets its own ``PARBAKED_DEPLOY_*`` for example).
    Forbidding extras at the model level would refuse to boot on any of those.

    A TOML typo is different — the file IS parbaked's config, nothing else
    writes to it, so an unknown key is unambiguously a bug. We validate
    ``toml_data`` against the model's declared field names at source-
    construction time and raise loudly before pydantic ever sees the dict.
    """

    def __init__(self, settings_cls: type[BaseSettings]) -> None:
        override = _toml_file_override.get()
        if override is not None:
            super().__init__(settings_cls, toml_file=override)
        else:
            super().__init__(settings_cls)
        self._reject_unknown_keys(settings_cls, self.toml_data)

    def _read_file(self, file_path: Path) -> dict[str, Any]:
        """Catch ``tomllib.TOMLDecodeError`` and re-raise as a clean
        ``ParbakedConfigError`` (#335).

        Mirrors the loud-fail pedagogy of the ``hooks.py`` / ``models.py``
        autoload paths (see ``_autoload_consumer_hooks`` /
        ``_autoload_consumer_models`` in :mod:`parbaked.runtime`): name
        the file, include the underlying error type, AND explain why the
        loud fail is what the operator wants. Without this, a single
        missing quote in ``parbaked.toml`` dumps a 30-line ``tomllib``
        traceback through four stdlib frames and the operator has to
        guess that the failure is in their config file, not a parbaked
        bug.

        ``PermissionError`` (rare — a file present in ``is_file()`` but
        unreadable by the parbaked process) flows through the same
        catch with the same friendly shape, so a root-owned config in a
        non-root container doesn't surface as a bare ``PermissionError``
        traceback either.
        """
        try:
            data = super()._read_file(file_path)
        except tomllib.TOMLDecodeError as exc:
            from parbaked.exceptions import ParbakedConfigError

            raise ParbakedConfigError(
                f"Failed to parse parbaked.toml: {exc!r}. "
                "Fix the TOML syntax above — leaving it in place would "
                "let boot succeed with default config and silently miss "
                "your app_name, ratelimits, and [frontend] block."
            ) from exc
        except PermissionError as exc:
            from parbaked.exceptions import ParbakedConfigError

            raise ParbakedConfigError(
                f"Failed to read parbaked.toml at {file_path}: {exc!r}. "
                "Fix the file permissions above — leaving it unreadable "
                "would let boot succeed with default config and silently "
                "miss your app_name, ratelimits, and [frontend] block."
            ) from exc

        if "auth" in data:
            auth = data.pop("auth")
            if not isinstance(auth, dict) or auth.keys() - {
                "login_failure_threshold",
                "login_lockout_duration_minutes",
            }:
                from parbaked.exceptions import ParbakedConfigError

                raise ParbakedConfigError(
                    "parbaked.toml [auth] accepts login_failure_threshold and "
                    "login_lockout_duration_minutes."
                )
            data.update(auth)
        return data

    @staticmethod
    def _reject_unknown_keys(settings_cls: type[BaseSettings], data: dict[str, Any] | None) -> None:
        if not data:
            return
        allowed = set(settings_cls.model_fields.keys())
        unknown = sorted(k for k in data if k not in allowed)
        if unknown:
            # Surface a hint about the closest valid key so typos like
            # ``app_nmae`` → ``app_name`` are one glance away from the fix.
            import difflib

            hints = []
            for key in unknown:
                close = difflib.get_close_matches(key, allowed, n=1, cutoff=0.6)
                if close:
                    hints.append(f"{key!r} (did you mean {close[0]!r}?)")
                else:
                    hints.append(repr(key))
            # ``ParbakedConfigError`` subclasses ``ValueError`` so the
            # existing ``except ValueError`` clauses in the CLI + MCP
            # server still catch it (#221). New callers should catch
            # the specific parbaked type.
            from parbaked.exceptions import ParbakedConfigError

            raise ParbakedConfigError(
                "parbaked.toml contains unknown key(s): "
                + ", ".join(hints)
                + ". Remove or rename — silently ignoring typos means a "
                "setting you thought you'd configured never takes effect."
            )


class FrontendConfig(BaseModel):
    """``[frontend]`` block in parbaked.toml (#115).

    Absence of the block = backend-only mode (today's behaviour, no
    changes). When present, the runtime mounts ``source_dir`` (or its
    ``dist_subpath`` if a build is configured) at ``/`` so the SPA
    ships from the same origin as the API. parbaked has no opinion on
    *what* lives in ``source_dir`` — Vite, Next, Astro, vanilla HTML.
    """

    source_dir: str = Field(
        default="web",
        description=(
            "Project-root-relative path holding the frontend. Defaults "
            "to ``web``. Mounted at ``/`` by the runtime after all auth + "
            "user routers, so HTML5 history routing falls back to "
            "index.html via ``StaticFiles(html=True)``."
        ),
    )
    build_command: str = Field(
        default="",
        description=(
            "Shell command run inside the build stage of the generated "
            "Dockerfile (e.g. ``npm ci && npm run build``). Empty (the "
            "default) → static-only: ``source_dir`` is served as-is from "
            "the runtime image, no Node build stage."
        ),
    )
    dist_subpath: str = Field(
        default="dist",
        description=(
            "Where the build output lands inside ``source_dir`` (e.g., "
            "Vite → ``dist``, Next static export → ``out``). Ignored when "
            "``build_command`` is empty."
        ),
    )
    build_image: str = Field(
        default="node:20-alpine",
        description=(
            "Base image for the build stage. Override for bun "
            "(``oven/bun:1``), pnpm, or a pinned Node version."
        ),
    )

    @field_validator("source_dir", "dist_subpath")
    @classmethod
    def _reject_containment_violations(cls, value: str, info: Any) -> str:
        """Reject path shapes that escape the project root at config-load (#603).

        The runtime equivalent of this check
        (:func:`parbaked.app._validate_frontend_mount_containment`, #528)
        only fires at boot — late enough that a misconfigured
        ``parbaked.toml`` will already have been parsed, the
        :class:`ParbakedConfig` instance constructed, and any caller that
        builds a config without calling ``create_app`` (tests, custom
        scripts, ``parbaked status``-style introspection) never sees the
        guard at all. Mirror the three obvious-bad shapes at the
        Pydantic-validator layer so they fail at TOML-load, before any
        HTTP serving, and consistently across ``parbaked dev`` and
        programmatic ``create_app`` callers.

        Rejected shapes:

        1. **Absolute paths** (``os.path.isabs(p)``). The field is
           documented as *project-root-relative* — every documented
           example is ``"web"``, ``"apps/web"``, etc. An absolute path
           bypasses the project-root abstraction and, even when it
           happens to land inside cwd, encodes a machine-specific path
           that doesn't survive ``parbaked deploy`` (the Dockerfile
           ``COPY`` line can't reach outside the build context).
        2. **``..`` segments anywhere in the path.** ``../etc``,
           ``frontend/../etc``, ``frontend/../../../etc`` all open the
           same containment-escape vector #528 closed at runtime. Reject
           any segment equal to ``..`` — note we deliberately don't
           resolve the path (that would require cwd, which the
           config-layer can't reach); a literal ``..`` segment is the
           syntactic shape the validator catches.
        3. **NUL bytes** (``\\x00``). ``Path`` operations on a NUL-
           containing string raise ``ValueError`` from the stdlib at
           use time, dumping a confusing traceback from deep inside
           ``StaticFiles`` instead of from the config layer. Reject
           at construction so the operator sees a clean
           ``ValidationError`` naming the field.

        The runtime check in :func:`parbaked.app._validate_frontend_mount_containment`
        stays in place as belt-and-braces: it catches the residual case
        where someone constructs the model with ``model_construct`` (the
        Pydantic escape hatch that skips validators) and then calls
        ``create_app``. Both layers fire at the right time.
        """
        field = info.field_name
        if not value:
            # Empty string is the documented "skip the frontend mount"
            # shape for ``dist_subpath`` when ``build_command`` is also
            # empty. Don't second-guess the runtime — it has its own
            # empty-check.
            return value
        if "\x00" in value:
            raise ValueError(
                f"frontend.{field} must not contain NUL bytes "
                f"(\\x00) — they crash ``Path``/``StaticFiles`` with a "
                f"raw stdlib ``ValueError`` deep inside the mount call. "
                f"Reject at config-load so the failure surfaces here."
            )
        if os.path.isabs(value):
            raise ValueError(
                f"frontend.{field} = {value!r} is an absolute path. "
                f"frontend.{field} is documented as project-root-"
                f'relative (e.g. ``"web"``, ``"apps/web"``). '
                f"Absolute paths bypass the project-root containment "
                f"check (#528) and don't survive ``parbaked deploy`` — "
                f"the generated Dockerfile can't ``COPY`` from outside "
                f"the build context. Set a project-root-relative path "
                f"instead, or remove the [frontend] block."
            )
        # Catch ``..`` segments syntactically — no cwd resolution needed
        # at this layer. ``Path(value).parts`` handles both forward-slash
        # and platform-native separators and is more reliable than a
        # naive ``".." in value`` (which would false-positive on
        # ``..foo``).
        if any(part == ".." for part in Path(value).parts):
            raise ValueError(
                f"frontend.{field} = {value!r} contains a ``..`` "
                f"segment — that's a containment-escape vector (#528). "
                f"Set a path that strictly stays inside the project "
                f'root (e.g. ``"web"``, ``"apps/web"``).'
            )
        return value


class EmailSubjects(BaseModel):
    """Per-template subject-line overrides (#144).

    Each field maps to one of the ``render_*`` functions in
    :mod:`parbaked.email.templates`. ``None`` (the default) keeps the
    hard-coded subject built into the template; setting a string replaces
    it. The string supports ``str.format``-style placeholders:

    * ``{app_name}`` — always available.
    * ``{user_name}`` — where a ``User`` is in scope (every template
      except ``admin_signin`` exposes this).
    * ``{user_email}`` — only in ``admin_approval_request``.

    Unknown placeholders are left intact rather than crashing, so a typo
    like ``"Hi {weird}"`` renders verbatim instead of breaking the send.

    Unknown *field names* (e.g. ``verify = "..."`` instead of
    ``user_verify``) are rejected at config-load time rather than silently
    dropped (#203). The top-level :class:`ParbakedConfig` keeps
    ``extra="ignore"`` because the env-var namespace is shared with
    fly/Docker tooling, but this nested block has a fixed schema — an
    unknown key is unambiguously a typo.
    """

    model_config = ConfigDict(extra="forbid")

    user_verify: str | None = None
    user_approved: str | None = None
    user_rejected: str | None = None
    admin_approval_request: str | None = None
    password_reset: str | None = None
    admin_signin: str | None = None
    email_change_verify: str | None = None
    email_changed_notice: str | None = None
    magic_link: str | None = None

    # Known placeholder set per template (#212). Mirrors the
    # ``_subject_for`` call sites in :mod:`parbaked.email.templates` —
    # every renderer passes ``app_name`` plus zero or more per-template
    # placeholders. Keep this dict in sync if a new renderer grows a
    # placeholder, or the typo-warning will misfire.
    _KNOWN_PLACEHOLDERS: dict[str, frozenset[str]] = {
        "user_verify": frozenset({"app_name", "user_name"}),
        "admin_approval_request": frozenset({"app_name", "user_name", "user_email"}),
        "user_approved": frozenset({"app_name", "user_name"}),
        "user_rejected": frozenset({"app_name", "user_name"}),
        "password_reset": frozenset({"app_name", "user_name"}),
        "admin_signin": frozenset({"app_name"}),
        "email_change_verify": frozenset({"app_name", "user_name"}),
        "email_changed_notice": frozenset({"app_name", "user_name"}),
        "magic_link": frozenset({"app_name", "user_name"}),
    }

    _PLACEHOLDER_RE = re.compile(r"\{([a-z_][a-z0-9_]*)\}")

    @model_validator(mode="after")
    def _warn_unknown_placeholders(self) -> EmailSubjects:
        """Warn at config-load when an override uses an unknown placeholder.

        ``_SafePlaceholders`` (in :mod:`parbaked.email.templates`)
        deliberately renders unknown ``{keys}`` verbatim so a typo
        doesn't blow up the entire email send — that's a forward-compat
        feature, not a bug. But it means a dev typo'ing ``{user_emial}``
        only finds out when their own verify email arrives with the
        literal placeholder in the subject.

        Catch it at boot instead: walk every user-supplied subject and
        log a WARNING if it references a placeholder that doesn't exist
        for that template. Don't raise — silent-fallback is the point.

        Also catches the case where a real placeholder is used in the
        wrong template (e.g. ``{user_email}`` is admin_approval_request-
        only; using it in ``user_verify`` will render verbatim).
        """
        for field_name, allowed in self._KNOWN_PLACEHOLDERS.items():
            value = getattr(self, field_name, None)
            if not value:
                continue
            used = set(self._PLACEHOLDER_RE.findall(value))
            unknown = used - allowed
            if unknown:
                logger.warning(
                    "email.subjects.%s references unknown placeholder(s) %s "
                    "— they'll render verbatim in the email subject. "
                    "Valid placeholders for this template: %s.",
                    field_name,
                    sorted(unknown),
                    sorted(allowed),
                )
        return self


class _EmailConfig(BaseModel):
    """``[email]`` block in parbaked.toml.

    Currently exposes only :class:`EmailSubjects` under ``[email.subjects]``;
    grows later for ``[email.bodies]`` once the body-templating story is
    nailed down (#144).
    """

    subjects: EmailSubjects = Field(default_factory=EmailSubjects)


class BackupsConfig(BaseModel):
    """``[backups]`` block in parbaked.toml (#704).

    Single-word keys so the ``_`` env-nested delimiter maps
    ``PARBAKED_BACKUPS_DIR`` / ``PARBAKED_BACKUPS_DAILY`` cleanly.
    """

    model_config = ConfigDict(extra="forbid")

    enabled: bool = Field(
        default=True,
        description="Run the scheduled backup job on app boot. Env: PARBAKED_BACKUPS_ENABLED.",
    )
    dir: str = Field(
        default=".parbaked/backups",
        min_length=1,
        description=(
            "Backup directory. Relative paths resolve against the project "
            "root. Env: PARBAKED_BACKUPS_DIR."
        ),
    )
    daily: int = Field(default=7, ge=1, description="Daily backups to keep.")
    weekly: int = Field(default=4, ge=0, description="Weekly backups to keep.")
    hours: int = Field(default=24, ge=1, description="Hours between scheduled backups.")

    @field_validator("dir")
    @classmethod
    def _validate_dir(cls, value: str) -> str:
        if "\x00" in value:
            raise ValueError("backups.dir must not contain NUL bytes")
        return value


class UploadsConfig(BaseModel):
    """``[uploads]`` block in parbaked.toml (#705).

    Local-disk, single-instance file uploads. Files are stored under
    ``<root>/<table>/<row-id>/<filename>``.
    """

    model_config = ConfigDict(extra="forbid")

    root: str = Field(
        default="./uploads",
        description="Local directory for uploaded files (relative to project root or absolute).",
    )
    max_size_bytes: int = Field(
        default=10 * 1024 * 1024,
        gt=0,
        description="Maximum allowed file size in bytes (default 10MB).",
    )
    allowed_mime_types: list[str] = Field(
        default_factory=list,
        description=(
            "Allowed MIME types (e.g. ['image/png', 'image/*', 'application/pdf']). "
            "Empty list allows any MIME type."
        ),
    )
    signed_url_ttl_seconds: int = Field(
        default=3600,
        gt=0,
        description="Default lifetime in seconds for signed download URLs.",
    )

    @field_validator("root")
    @classmethod
    def _validate_root(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("uploads.root must not be empty")
        if "\x00" in stripped:
            raise ValueError("uploads.root must not contain NUL bytes")
        return stripped


_RATELIMIT_RE = re.compile(r"^\d+/(second|seconds|minute|minutes|hour|hours|day|days)$")
"""Strict slowapi ``<count>/<period>`` shape (#622).

slowapi's ``limiter.limit(value)`` parses the rate-limit string at
call time, not decoration time — a malformed value (``"5/min"``,
``"5 / minute"``, anything that doesn't match its internal regex)
silently disables the limiter on that route with no warning, no log
line, no boot-time failure. For auth surfaces (``/auth/login``,
``/auth/signup``, ``/auth/forgot-password``, admin reset) that
silent-bypass is a security control quietly going dark. Validate at
config load instead.
"""


_MAIL_ATOM = r"[A-Za-z0-9!#$%&'*+/=?^_`{|}~\x80-\U0010ffff-]+"
_MAIL_LOCAL = re.compile(rf'{_MAIL_ATOM}(?:\.{_MAIL_ATOM})*|"(?:[^"\\]|\\.)+"')
_MAIL_DOMAIN_LABEL = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?")


class ParbakedConfig(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="PARBAKED_",
        env_file=".env",
        # Nested-block env-var support (#144). Delimiter is a single ``_`` so
        # ``PARBAKED_EMAIL_SUBJECTS_USER_VERIFY`` flows naturally through to
        # ``config.email.subjects.user_verify``. ``env_nested_max_split=2``
        # bounds the split to the two outer levels (``email`` → ``subjects``)
        # — without it, pydantic-settings would try every underscore split
        # and never land on a leaf field that itself contains underscores
        # (e.g. ``user_verify``). It also stops the parser from misreading
        # legacy flat keys like ``PARBAKED_JWT_SECRET`` as nested.
        env_nested_delimiter="_",
        env_nested_max_split=2,
        toml_file="parbaked.toml",
        extra="ignore",
        case_sensitive=False,
    )

    @classmethod
    def from_project_root(
        cls,
        project_root: Path | str,
        **kwargs: Any,
    ) -> ParbakedConfig:
        """Load config from ``project_root`` (``.env`` and ``parbaked.toml``)
        without mutating the process-global working directory (#801)."""
        root = Path(project_root).resolve()
        token = _toml_file_override.set(root / "parbaked.toml")
        try:
            return cls(_env_file=root / ".env", **kwargs)
        finally:
            _toml_file_override.reset(token)

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        # Tuple order is precedence — earlier wins.
        # Kwargs > env > .env > parbaked.toml > Docker secrets.
        return (
            init_settings,
            env_settings,
            dotenv_settings,
            _StrictTomlConfigSettingsSource(settings_cls),
            file_secret_settings,
        )

    # ---- Environment ----------------------------------------------------
    env: Environment = Field(
        default="development",
        description=(
            "Deployment environment. Defaults to ``development`` — auto-"
            "generates secrets, prints them in the banner, no extra guard"
            "rails. Set ``PARBAKED_ENV=production`` and parbaked refuses "
            "to start if any required secret was auto-generated (rather "
            "than provided via env), warns loudly if it detects more than "
            "one worker / instance, and suppresses the admin password in "
            "the banner."
        ),
    )

    # ---- Branding -------------------------------------------------------
    app_name: str = Field(
        default="My App",
        max_length=80,
        description=(
            "Used in email subjects and bodies. Renders directly into the "
            "``From:`` header display name via "
            ":meth:`effective_mail_from_header` — RFC 5322 reserves "
            "``<``, ``>``, CR and LF in that position, so an empty / "
            "whitespace-only / newline-containing value produces a "
            "malformed header at send time. Validated at config load "
            "(#583): rejects empty / whitespace-only strings, anything "
            "containing CR/LF, anything containing ``<`` or ``>`` "
            "(header-injection class), and anything over 80 chars. "
            "Also rejects Unicode format / control characters "
            "(categories ``Cf`` and ``Cc``, #604) — RTL overrides "
            "(U+202E), zero-width joiners (U+200B/C/D), and BOM "
            "(U+FEFF) are display-spoofing vectors when ``app_name`` "
            "is rendered in admin UIs or email subjects. Normal "
            "accents, emoji, and non-ASCII punctuation stay accepted."
        ),
    )
    app_url: str = Field(
        default="http://localhost:8000",
        description="Public base URL — used to build approval magic links",
    )
    login_path: str = Field(
        default="/",
        description=(
            "Path on your app where users sign in. Used in welcome emails so "
            "the 'sign in here' link points at YOUR login page (an HTML form), "
            "not parbaked's POST-only /auth/login API endpoint. Defaults to "
            "/, which matches the parbaked starter template — the starter "
            "serves an HTML page with login + signup forms at the root mount. "
            "Override to /login (or wherever) if your app has a dedicated "
            "login page. Closes #166."
        ),
    )

    # ---- Auth secrets ---------------------------------------------------
    jwt_secret: str = Field(
        default="",
        description=(
            "HMAC secret for JWT signing. MUST be set in production — "
            "an empty / whitespace-only value is rejected at config "
            "load when ``env=production`` (#538). In development the "
            "field stays empty by default and a random key is generated "
            "at startup (sessions reset on restart)."
        ),
    )
    jwt_expiry_days: int = Field(
        default=7,
        ge=1,
        le=3650,
        description=(
            "How long a user-session JWT is valid, in days. Bounded "
            "[1, 3650] (#582): zero / negative renders every issued "
            "token already-expired (every login round-trips to a 401), "
            "and values beyond ~10 years overflow downstream time-math "
            "and defeat the whole point of a session lifetime. The "
            "default — 7 — matches the welcome-back cadence most "
            "consumer apps land on."
        ),
    )

    approval_token_secret: str = Field(
        default="",
        description=(
            "HMAC secret for admin approval magic links. Falls back to "
            "``jwt_secret`` if unset, but a separate secret is recommended."
        ),
    )
    approval_token_expiry_hours: int = Field(
        default=72,
        description=(
            "Shared TTL for two distinct magic links: the admin "
            "approve/reject email (``create_approval_token``) AND the "
            "user-facing email-verification link (``create_verify_token``). "
            "The name predates the verify flow; both audiences live on the "
            "same knob today because their threat models are near-identical "
            "(intercepted-inbox replay over a bounded window). If you ever "
            "need different TTLs for the two, split this into "
            "``verify_token_expiry_hours`` + a renamed approval field — "
            "``password_reset_expiry_hours`` is the precedent."
        ),
    )
    password_reset_expiry_hours: int = Field(
        default=1,
        description=(
            "How long a password-reset magic link is valid. Short by design — "
            "reset emails are the highest-value phishing target. One hour is "
            "long enough for a real user to switch devices and finish the flow."
        ),
    )

    magic_link_login_enabled: bool = Field(
        default=False, description="Enable end-user magic-link login."
    )
    magic_link_expiry_minutes: int = Field(default=15, ge=1, le=1440)
    invite_token_expiry_hours: int = Field(default=168, ge=1, le=720)
    login_failure_threshold: int = Field(default=5, ge=0, description="0 disables new lockouts.")
    login_lockout_duration_minutes: int = Field(default=15, ge=1, le=525_600)
    api_keys_max_per_user: int = Field(
        default=25,
        ge=1,
        le=500,
        description="Maximum number of active (non-revoked) API keys a user may hold.",
    )
    api_key_max_expiry_days: int = Field(
        default=365,
        ge=1,
        le=3650,
        description="Maximum allowed expiry in days when creating an API key.",
    )
    email_subject_magic_link: str | None = Field(
        default=None, description="Override the magic-link login email subject."
    )

    @property
    def email_enabled(self) -> bool:
        """Dashboard-only mode detector (#74).

        parbaked operates in no-email mode when none of ``resend_key``,
        ``smtp_host``, or ``admin_email`` is configured. In that mode the signup
        flow skips email verification entirely (admin's manual triage
        is the bot filter), forgot-password returns 202 with a
        "contact your admin" body, and the boot banner reads
        ``Email: disabled (dashboard-only)``.

        Setting any of these flips parbaked back into the full email path.
        """
        return bool(self.resend_key or self.smtp_host or self.admin_email)

    # ---- Admin ----------------------------------------------------------
    admin_email: EmailStr | None = Field(
        default=None,
        description="Where signup-approval emails are sent. Required for the approval flow.",
    )

    # ---- Email transport -----------------------------------------------
    resend_key: str = Field(
        default="",
        description=(
            "Resend API key (re_xxx). Env var: PARBAKED_RESEND_KEY. Get one free "
            "at https://resend.com/api-keys or run `parbaked email setup`. When "
            "set, parbaked sends real email via Resend."
        ),
    )
    mail_from: str = Field(
        default="",
        description=(
            "From address for outbound emails. Takes precedence over "
            "PARBAKED_FROM_EMAIL; defaults to onboarding@resend.dev for Resend. "
            "SMTP requires an explicit sender."
        ),
    )
    smtp_host: str = Field(
        default="", description="SMTP server hostname. Used when no Resend key is configured."
    )
    smtp_port: int = Field(default=587, ge=1, le=65535, description="SMTP server port.")
    smtp_user: str = Field(default="", repr=False, description="Optional SMTP username.")
    smtp_pass: str = Field(default="", repr=False, description="Optional SMTP password.")
    from_email: str = Field(
        default="", description="From address for outbound emails when PARBAKED_MAIL_FROM is unset."
    )

    @staticmethod
    def _validate_mail_sender(value: str) -> str:
        message = "mail sender must be a bare email address (no display name or enclosing brackets)"
        if "\r" in value or "\n" in value:
            raise ParbakedConfigError(message)
        sender = value.strip()
        if not sender:
            return ""

        local, at, domain = sender.rpartition("@")
        if (
            not at
            or not _MAIL_LOCAL.fullmatch(local)
            or any(unicodedata.category(c).startswith("C") for c in sender)
            or (not local.startswith('"') and any(c.isspace() for c in local))
        ):
            raise ParbakedConfigError(message)
        try:
            if domain.startswith("[") and domain.endswith("]"):
                literal = domain[1:-1]
                if literal.lower().startswith("ipv6:") and "%" not in literal:
                    IPv6Address(literal[5:])
                else:
                    IPv4Address(literal)
            elif domain.isascii():
                if len(domain) > 253 or not all(
                    _MAIL_DOMAIN_LABEL.fullmatch(label) for label in domain.split(".")
                ):
                    raise ValueError("invalid domain")
            elif idna.encode(domain, uts46=True).endswith(b"."):
                raise ValueError("trailing dot")
        except (idna.IDNAError, ValueError) as exc:
            raise ParbakedConfigError(message) from exc
        return sender

    @model_validator(mode="after")
    def _validate_configured_mail_sender(self) -> ParbakedConfig:
        field, sender = self._mail_sender_setting()
        try:
            self._validate_mail_sender(sender)
        except ParbakedConfigError as exc:
            raise ValidationError.from_exception_data(
                type(self).__name__,
                [{"type": "value_error", "loc": (field,), "input": sender, "ctx": {"error": exc}}],
            ) from exc
        return self

    @field_validator("smtp_port", mode="before")
    @classmethod
    def _default_blank_smtp_port(cls, value: Any) -> Any:
        if value is None or (isinstance(value, str) and not value.strip()):
            return cls.model_fields["smtp_port"].default
        return value

    # ---- Migrations -----------------------------------------------------
    auto_migrate: bool = Field(
        default=True,
        description=(
            "When True (the default), parbaked runs pending schema "
            "migrations against its own DB on every boot, before serving "
            "the first request. Failed migrations refuse to boot. Set to "
            "False to gate migrations behind ``parbaked admin migrate`` "
            "instead — useful when you want migration changes to be a "
            "deliberate, separate deploy step. Env var: "
            "``PARBAKED_AUTO_MIGRATE``."
        ),
    )

    # ---- Database -------------------------------------------------------
    database_url: str = Field(
        default="sqlite:///./parbaked.db",
        description=(
            "Where parbaked's own tables live (#47). Separate from any DB "
            "the user's app code uses — parbaked stops mixing its schema "
            "into the consumer's models. SQLite is the only supported "
            "engine; technically other SQLAlchemy URLs work but they are "
            "unsupported (no docs, no test matrix). TOML key: "
            "``database_url`` (the file is already called parbaked.toml so "
            "no prefix needed). Env var: ``PARBAKED_DATABASE_URL``."
        ),
    )

    # ---- Routes ---------------------------------------------------------
    routes_dir: str = Field(
        default="routes",
        description=(
            "Directory walked by ``parbaked.runtime.create_app()`` for "
            "convention-based route discovery (#45). Every ``.py`` file "
            "with a module-level ``router: APIRouter`` is mounted; file "
            "path becomes URL prefix (``routes/api/users.py`` → "
            "``/api/users``, ``routes/index.py`` → ``/``). Relative paths "
            "resolve from the current working directory. Env var: "
            "``PARBAKED_ROUTES_DIR``."
        ),
    )

    # ---- Logging --------------------------------------------------------
    log_format: str = Field(
        default="",
        description=(
            "Audit-log format. ``json`` emits one JSON object per line, ready "
            "for shipping to CloudWatch / Datadog / Logflare / fly.io's log "
            "shipper. ``text`` prints human-readable lines for dev terminals. "
            "When unset (the default), parbaked picks the right value for "
            "the environment: ``json`` in production (operators almost "
            "always have a log shipper expecting structured input), ``text`` "
            "in development. Set explicitly to override. Env var: "
            "``PARBAKED_LOG_FORMAT``."
        ),
    )
    log_redact_pii: bool = Field(
        default=False,
        description=(
            "Hash email addresses and omit IP addresses in audit events. "
            "Env var: ``PARBAKED_LOG_REDACT_PII``."
        ),
    )

    # ---- Networking / proxy ---------------------------------------------
    trust_proxy_headers: bool = Field(
        default=False,
        description=(
            "When True, parbaked uses the leftmost entry of "
            "``X-Forwarded-For`` as the client IP in audit logs AND as the "
            "rate-limiter bucket key. Defaults to False — safe-by-default "
            "for apps exposed directly to the public internet, where "
            "clients can otherwise spoof that header to poison audit logs "
            "and bypass per-IP rate limits.\n\n"
            "WARNING (#794): only safe when the upstream proxy OVERWRITES "
            "inbound ``X-Forwarded-For`` before forwarding. If the proxy "
            "merely APPENDS to XFF (Fly's edge does this — see #726; "
            "plenty of off-the-shelf reverse-proxy configs do too), "
            "attackers can spoof the client IP by sending their own "
            "``X-Forwarded-For`` header and bypass per-IP rate limits + "
            "poison audit trails. Pre-#726, the deploy generator used to "
            "flip this on automatically in fly.toml; #726 removed that "
            "because Fly turned out to append rather than overwrite. "
            "``parbaked tunnel`` still flips it on for the cloudflared "
            "session (cloudflared overwrites). The runtime emits a one-"
            "shot stderr WARN at boot whenever this knob is True, naming "
            "the append-vs-overwrite trap. Set explicitly to True only "
            "when you've verified your proxy strips/overwrites inbound "
            "XFF before forwarding."
        ),
    )

    # ---- fly.io deploy --------------------------------------------------
    # Used by ``parbaked deploy`` (#48) when generating fly.toml. Only
    # consulted when no hand-written ``fly.toml`` exists at project root.

    fly_region: str = Field(
        default="lhr",
        description=(
            "fly.io primary region for generated ``fly.toml`` (e.g., "
            "``lhr``, ``ord``, ``syd``). Only consulted when ``parbaked "
            "deploy`` generates fly.toml — ignored if you have one at "
            "project root. Env var: ``PARBAKED_FLY_REGION``."
        ),
    )
    fly_max_machines: int = Field(
        default=2,
        description=(
            "Cost cap: ``max_machines_running`` in generated fly.toml. "
            "Default 2 — enough to ride out a traffic spike, not enough "
            "to autoscale your way to a bill. Bump deliberately."
        ),
    )
    fly_memory: str = Field(
        default="256mb",
        description=(
            "VM memory size in generated fly.toml (e.g., ``256mb``, "
            "``512mb``, ``1gb``). Cheapest fly tier is 256mb — bump only "
            "if you actually need it."
        ),
    )

    # ---- Email subjects (optional) -------------------------------------
    email: _EmailConfig = Field(
        default_factory=_EmailConfig,
        description=(
            "``[email]`` block in parbaked.toml (#144). Currently houses "
            "``[email.subjects]`` for 1-line subject-line overrides per "
            "template — see :class:`EmailSubjects`. Heavier-weight "
            "reskinning of bodies still goes through "
            ":class:`parbaked.email.templates.Templates`."
        ),
    )

    # ---- Frontend (optional) -------------------------------------------
    frontend: FrontendConfig | None = Field(
        default=None,
        description=(
            "Optional ``[frontend]`` block in parbaked.toml (#115). When "
            "present, the deploy generator emits a multi-stage Dockerfile "
            "(if ``build_command`` is set) and the runtime mounts the "
            "frontend at ``/``. Absent = backend-only mode (no behaviour "
            "change). See :class:`FrontendConfig` for the field shape."
        ),
    )

    # ---- Backups (#704) -------------------------------------------------
    backups: BackupsConfig = Field(
        default_factory=BackupsConfig,
        description=(
            "``[backups]`` block in parbaked.toml (#704): scheduled SQLite "
            "backups and retention. See :class:`BackupsConfig`."
        ),
    )

    # ---- File uploads (local-disk, #705) --------------------------------
    uploads: UploadsConfig = Field(
        default_factory=UploadsConfig,
        description=(
            "``[uploads]`` block in parbaked.toml (#705). Configures local-disk "
            "file upload root, max file size, allowed MIME types, and signed URL TTL."
        ),
    )

    # ---- Durable queue --------------------------------------------------
    queue_max_pending: int = Field(
        default=1000, ge=0, description="0 disables the pending job cap."
    )

    # ---- Rate limiting --------------------------------------------------
    ratelimit_signup: str = Field(default="5/minute", description="Per-IP limit on /auth/signup")
    ratelimit_login: str = Field(default="10/minute", description="Per-IP limit on /auth/login")
    ratelimit_password_reset: str = Field(
        default="5/minute",
        description=(
            "Per-IP limit on /auth/forgot-password. Tight by default — the "
            "endpoint sends real email + always returns 202, so it's a free "
            "email-flood weapon if left unlimited. 5/minute matches the "
            "documented value the regression brief / AGENTS.md table promise "
            "(#565); the prior 3/minute was unintended drift and slightly "
            "hostile to legit users on slow typing."
        ),
    )
    ratelimit_reset_token: str = Field(
        default="10/minute",
        description=(
            "Per-IP limit on GET/POST /auth/reset/{token}. The reset link "
            "carries a TTL'd, fingerprint-bound token, but without an "
            "endpoint-specific cap the route falls under the global "
            "100/minute — wide enough for a same-IP attacker to attempt "
            "many guesses against intercepted prefixes or to flood the "
            "form-render path. 10/minute is the same conservative-but-"
            "usable default used elsewhere on the auth flow (#566). "
            "Note: keying is per-IP (see ``parbaked.ratelimit`` docstring) "
            "— shared NATs share the bucket."
        ),
    )
    ratelimit_admin_login: str = Field(
        default="5/minute",
        description=(
            "Per-IP limit on POST /auth/admin/login. Without this the "
            "endpoint sits under the global cap (100/minute) — wide "
            "enough to brute-force a short admin password before any "
            "human notices (#167). Mirrors ``ratelimit_login`` by "
            "default; tighten further if you operate from a small set "
            "of admin IPs."
        ),
    )
    ratelimit_admin_reset: str = Field(
        default="10/hour",
        description=(
            "Per-IP limit on POST /admin/api/users/{email}/reset-password "
            "(JSON admin API). Tighter than ``ratelimit_admin_login`` "
            "(default 5/minute) because the reset response body carries "
            "a full account-takeover URL — a leaked Bearer token at the "
            "login bucket could drain ~600 reset URLs/hour. 10/hour "
            "covers the realistic operator-issued-reset cadence (#450 "
            "tester review)."
        ),
    )
    ratelimit_global: str = Field(
        default="100/minute",
        description="Default per-IP limit applied to all parbaked routes",
    )

    @field_validator(
        "ratelimit_signup",
        "ratelimit_login",
        "ratelimit_password_reset",
        "ratelimit_reset_token",
        "ratelimit_admin_login",
        "ratelimit_admin_reset",
        "ratelimit_global",
    )
    @classmethod
    def _validate_ratelimit_format(cls, value: str, info: Any) -> str:
        """Reject malformed slowapi rate-limit strings at config load (#622).

        slowapi's ``limiter.limit(value)`` validates the format at call
        time inside the decorator wrapper — a typo like ``"5/min"``
        (missing ``ute``) or ``"5 / minute"`` (interior spaces) makes
        the parser silently treat the route as unlimited. The
        operator-visible symptoms are zero: boot succeeds, no warning,
        no log line. For brute-force-protected endpoints
        (``/auth/login``, ``/auth/signup``, ``/auth/forgot-password``,
        ``/admin/api/users/.../reset-password``) that silent-disable
        is the worst possible failure mode for a security control.

        Strip + lowercase before matching so trailing whitespace from
        a copy-paste and case noise (``"5/MINUTE"``) survive — but
        anything that doesn't match the strict ``<count>/<period>``
        shape fails fast with a message naming the field and value.
        """
        normalised = value.strip().lower()
        if not _RATELIMIT_RE.fullmatch(normalised):
            raise ValueError(
                f"rate-limit value {value!r} on field "
                f"{info.field_name!r} doesn't match required format "
                f"'<count>/<period>' where period is one of second, "
                f"seconds, minute, minutes, hour, hours, day, days "
                f"(e.g. '5/minute', '100/hour'). slowapi silently "
                f"treats malformed values as unlimited — boot-time "
                f"validation prevents brute-force protection from "
                f"going dark unnoticed (#622)."
            )
        return normalised

    # ---- Body size limit ------------------------------------------------
    max_body_kb: int = Field(
        default=8,
        ge=1,
        description=(
            "Cap on the declared Content-Length for POST/PUT/PATCH "
            "requests, in kilobytes (#167, #261). 8KB is comfortable for "
            "parbaked's own auth payloads (longest legit body is ~1KB). "
            "Bump this if your consumer routes accept larger user "
            "content (image uploads, long markdown bodies, CSV imports) "
            "— for image-size uploads, prefer scoping the middleware "
            "off those routes or using a presigned-URL pattern, since "
            "8KB → many MB is a much wider DoS surface."
        ),
    )

    @field_validator("app_url")
    @classmethod
    def _validate_app_url(cls, value: str) -> str:
        """Reject ``app_url`` values that aren't a parseable HTTP(S) URL (#751).

        Pre-fix, ``PARBAKED_APP_URL='not a url'`` (or any junk string —
        whitespace, missing scheme, control chars) flowed through to
        the field verbatim. ``parbaked status --json`` then echoed
        ``"app_url": "not a url"`` and, worse, magic-link emails
        rendered with the junk substituted into the ``href`` —
        silently broken sign-in / approval flows that look like a
        parbaked bug from the operator's side.

        Use :class:`pydantic.AnyHttpUrl` to gate on the structural
        shape (scheme + host) without forcing https-only — local dev
        commonly uses ``http://localhost:8000`` and the production
        upgrade is the operator's call, not ours. We parse via
        ``AnyHttpUrl`` and then return the original string (rather
        than ``HttpUrl``'s normalised form) so downstream
        ``app_url.rstrip("/")`` / ``app_url.startswith("http://")``
        checks across the codebase keep working with the value the
        operator typed. Empty string is rejected too — ``app_url`` has
        a non-empty default, so an explicit empty value is a typo,
        not a "use the default" signal.
        """
        # ``str.strip() == ""`` catches both empty and whitespace-only.
        # The default is ``http://localhost:8000`` — an empty value
        # arriving here means the operator set ``PARBAKED_APP_URL=``
        # or ``app_url = ""`` in parbaked.toml, which is a typo we
        # want to surface (#751).
        if not value or not value.strip():
            raise ValueError(
                "app_url must not be empty — it gates the magic-link "
                "href in every outbound email. Set a value like "
                "'http://localhost:8000' (dev) or 'https://yourdomain.com' "
                "(prod), or unset the variable to fall back to the "
                "default."
            )
        # Use ``AnyHttpUrl`` for the structural-shape check. ``HttpUrl``
        # would force a TLD on the host and reject ``http://localhost``
        # — the dev-default — so ``AnyHttpUrl`` is the right primitive
        # here.
        from pydantic import AnyHttpUrl, TypeAdapter
        from pydantic import ValidationError as _ValidationError

        try:
            TypeAdapter(AnyHttpUrl).validate_python(value)
        except _ValidationError as exc:
            raise ValueError(
                f"app_url={value!r} is not a valid URL — every "
                f"outbound email's magic-link href is built from "
                f"this value, so a bad URL silently corrupts the "
                f"sign-in / approval flow. Set a scheme + host like "
                f"'http://localhost:8000' or 'https://yourdomain.com'."
            ) from exc
        return value

    @field_validator("app_name")
    @classmethod
    def _validate_app_name(cls, value: str) -> str:
        """Reject ``app_name`` shapes that produce a malformed ``From:`` header (#583).

        ``app_name`` renders directly into the email ``From:`` header
        display name via :meth:`effective_mail_from_header` —
        ``"<app_name> <addr@example.com>"``. RFC 5322 disallows
        ``CR``/``LF`` in any header field (header-injection vector)
        and treats unbalanced ``<``/``>`` as a syntax error. An empty
        / whitespace-only name renders as ``" <addr@example.com>"``
        which fails strict address parsers and silently drops mail in
        some providers' anti-spam pipelines. Reject these at config
        load instead of producing a quietly-malformed header at send
        time.

        ``max_length=80`` is enforced by the ``Field`` constraint; this
        validator covers the shape constraints that don't fit into
        scalar Field args.
        """
        # ``str.strip() == ""`` catches both empty and whitespace-only
        # (``" "``, ``"\t"``, ``"\n"``).
        if not value or not value.strip():
            raise ValueError(
                "app_name must not be empty or whitespace-only — it "
                "renders into the email From: header display name, "
                "and an empty value produces a malformed header that "
                "some mail providers silently drop."
            )
        for bad in ("\r", "\n"):
            if bad in value:
                raise ValueError(
                    "app_name must not contain CR or LF — these are "
                    "header-injection characters and produce a "
                    "malformed email From: header."
                )
        for bad in ("<", ">"):
            if bad in value:
                raise ValueError(
                    f"app_name must not contain {bad!r} — the email "
                    "From: header uses < and > to delimit the address, "
                    "and an embedded one produces a malformed header."
                )
        # Unicode format / control character rejection (#604). The
        # CRLF check above already catches the two ``Cc`` cases that
        # matter for the email header (``\r``, ``\n``), but ``app_name``
        # also renders into admin UIs and email subjects where bidi
        # overrides (U+202E ``RIGHT-TO-LEFT OVERRIDE``) and zero-width
        # chars (U+200B ``ZERO WIDTH SPACE``, U+FEFF ``BOM``) become
        # display-spoofing vectors — an attacker who controls
        # ``app_name`` can make ``"safe"`` render as ``"efas"`` in a
        # browser or hide invisible joiners that defeat string-equal
        # checks downstream. ``Cf`` (format) and ``Cc`` (control) is
        # the right pair to reject as a category: it covers every
        # currently-defined bidi / zero-width / BOM codepoint plus any
        # future format chars Unicode adds, without touching letters
        # (``L*``), marks (``M*`` — accents), punctuation, or symbols
        # (emoji live in ``So`` / ``Sm``).
        for ch in value:
            if unicodedata.category(ch) in {"Cf", "Cc"}:
                raise ValueError(
                    "app_name must not contain Unicode format or "
                    "control characters (e.g. U+202E right-to-left "
                    "override, U+200B zero-width space, U+FEFF byte-"
                    "order mark). These are invisible in most "
                    "renderers but reorder or hide adjacent "
                    "characters, making the displayed app_name a "
                    "spoofing vector. Got codepoint "
                    f"U+{ord(ch):04X} ({unicodedata.name(ch, 'unnamed')!r})."
                )
        return value

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        # Post-construction guard for the ``jwt_secret`` prod-entropy
        # floor (#578, #600, #538). Runs AFTER pydantic finishes parsing
        # so we can raise :class:`ParbakedConfigError` cleanly — a
        # ``@model_validator(mode="after")`` or ``model_post_init``
        # exception gets wrapped inside ``ValidationError`` and the
        # caller-facing exception class is lost.
        #
        # In production mode the chain is:
        #
        # 1. **empty / whitespace-only → reject** (#538). The previous
        #    validator short-circuited on ``and self.jwt_secret`` and
        #    silently allowed ``jwt_secret=""`` through. That handed the
        #    empty value to :func:`parbaked.auth.jwt._resolve_secret`,
        #    which then generated a per-process ephemeral secret —
        #    breaking multi-process deploys (each worker signs with a
        #    different key) AND invalidating every session on restart.
        # 2. **< 32 non-whitespace chars → reject** (#578 + #600). Catches
        #    placeholders like ``"secret"`` / ``" "`` / 32 spaces.
        #
        # Dev mode is unchanged — the ``jwt_secret=""`` autogen path in
        # :class:`parbaked.app.Parbaked` is intentional for dev ergonomics
        # and the ephemeral fallback in ``auth/jwt.py`` is the legitimate
        # safety net for direct ``ParbakedConfig`` usage in dev.
        if self.env == "production":
            stripped = self.jwt_secret.strip()
            if not stripped:
                from parbaked.exceptions import ParbakedConfigError

                raise ParbakedConfigError(
                    "jwt_secret must be set in production (got empty). "
                    "An empty value falls back to a per-process ephemeral "
                    "secret in parbaked.auth.jwt — that breaks multi-"
                    "process deploys (each worker signs with a different "
                    "key, sessions look invalid on the other workers) AND "
                    "invalidates every issued session on every restart. "
                    "Generate a strong secret with `openssl rand -hex 32` "
                    "and set it via PARBAKED_JWT_SECRET (or fly secrets / "
                    "equivalent)."
                )
            if len(stripped) < 32:
                from parbaked.exceptions import ParbakedConfigError

                raise ParbakedConfigError(
                    "jwt_secret must be at least 32 non-whitespace "
                    "characters in production mode. Got a value of "
                    f"length {len(self.jwt_secret)} "
                    f"({len(stripped)} after stripping whitespace). "
                    "Generate a strong secret with "
                    "`openssl rand -hex 32` and set it via "
                    "PARBAKED_JWT_SECRET (or fly secrets / equivalent). "
                    "The auto-generated dev secrets use ~43 chars of "
                    "base64url for the same reason — short or "
                    'placeholder values like "secret" / " " / '
                    "32 spaces have near-zero entropy and are trivial "
                    "to brute-force against issued tokens."
                )

            # Post-construction guard for the ``approval_token_secret``
            # prod-entropy floor (#902). Independent of jwt_secret's
            # floor because the fallback chain in
            # :meth:`effective_approval_secret` only kicks in when
            # ``approval_token_secret`` is empty — if an operator
            # explicitly sets it to a weak value (``"secret"``,
            # ``"x" * 4``, etc.) jwt_secret's validator never sees the
            # value and the weak secret keys every admin-approval /
            # email-verify / password-reset HMAC. Defense-in-depth:
            # only the explicit-non-empty path is validated; empty is
            # allowed through so the documented fallback continues to
            # work.
            #
            # v1.4.1: WARN-only back-compat shim (#948). The a4 hard-fail
            # wedged production apps (e.g. fairshare2) that had been
            # running cleanly with a <48-char ``approval_token_secret``
            # since well before #902 landed. Per
            # [[feedback-back-compat-default]] the entropy floor stays as
            # an advisory deprecation banner in the v1.4.x line and the
            # raise returns in v1.5.0.
            if self.approval_token_secret:
                approval_stripped = self.approval_token_secret.strip()
                if len(approval_stripped) < 48:
                    # DEPRECATION: hard-fail in v1.5.0 per #948. Replace
                    # the ``logger.warning(...)`` block below with the
                    # original ``raise ParbakedConfigError(...)`` (kept
                    # in git history at v1.4.1a4's
                    # ``src/parbaked/config.py`` line ~1034) when cutting
                    # v1.5.0.
                    logger.warning(
                        "approval_token_secret is %d non-whitespace "
                        "characters; v1.5.0 will require >=48 in "
                        "production mode (advisory in v1.4.x). The "
                        "current value keys the HMAC on admin-approval, "
                        "email-verify, and password-reset magic links — "
                        "rotate to a stronger secret (`openssl rand -hex "
                        "32`) before upgrading to v1.5.0 to avoid a "
                        "hard-fail at startup. Leaving "
                        "PARBAKED_APPROVAL_TOKEN_SECRET unset inherits "
                        "the documented jwt_secret fallback.",
                        len(approval_stripped),
                    )

    def effective_approval_secret(self) -> str:
        """Return the secret used to sign approval tokens (fallback chain)."""
        return self.approval_token_secret or self.jwt_secret

    def effective_log_format(self) -> str:
        """Resolve ``log_format`` against the env when no explicit value.

        Production deploys almost always sit behind a log shipper that
        expects structured input — defaulting to ``json`` there saves the
        operator the "why aren't my logs parsing?" round-trip. Dev keeps
        ``text`` because that's what humans want to read in a terminal.
        """
        if self.log_format:
            return self.log_format
        return "json" if self.env == "production" else "text"

    def _mail_sender_setting(self) -> tuple[str, str]:
        if self.mail_from.strip():
            return "mail_from", self.mail_from
        return "from_email", self.from_email

    @classmethod
    def read_configured_mail_sender(cls, env_file: Path) -> str:
        """Read only the sender settings, without validating runtime configuration."""
        sources = (EnvSettingsSource(cls), DotEnvSettingsSource(cls, env_file=env_file))
        toml = _StrictTomlConfigSettingsSource(cls).toml_data
        for field_name in ("mail_from", "from_email"):
            field = cls.model_fields[field_name]
            for source in sources:
                value, _, _ = source.get_field_value(field, field_name)
                if value is not None:
                    break
            else:
                value = toml.get(field_name)
            if value is None:
                continue
            try:
                if not isinstance(value, str):
                    raise ParbakedConfigError("mail sender must be a bare email address")
                if field_name == "mail_from" and not value.strip():
                    continue
                return cls._validate_mail_sender(value)
            except ParbakedConfigError as exc:
                raise ParbakedConfigError(f"PARBAKED_{field_name.upper()}: {exc}") from exc
        return ""

    def _configured_mail_from(self) -> str:
        _, sender = self._mail_sender_setting()
        return self._validate_mail_sender(sender)

    def effective_mail_from(self) -> str:
        """From address — falls back to Resend's sandbox if unset."""
        return self._configured_mail_from() or "onboarding@resend.dev"

    def effective_smtp_from(self) -> str | None:
        """Configured SMTP sender; there is no SMTP sandbox fallback."""
        sender = self._configured_mail_from()
        return sender if sender and sender.lower() != "onboarding@resend.dev" else None

    def effective_mail_from_header(self) -> str:
        """Full ``From:`` header value — ``"App Name <addr@example.com>"`` (#224).

        Including the display name keeps inboxes from flagging the mail as
        spam ("from no-name@onboarding.resend.dev"). The app_name comes from
        config and is rendered verbatim — operators picking a name with weird
        characters (commas, angle brackets) will produce a malformed header,
        but that's a config-time problem, not a runtime one.
        """
        return f"{self.app_name} <{self.effective_mail_from()}>"
