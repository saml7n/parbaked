"""Shared DB / config / email helpers for the CLI subcommands.

The CLI commands run *outside* a FastAPI request — they need to reach the same
DB and use the same email transport as the running app does. This module
resolves both from the cwd's `.env` / env vars / `.parbaked.json`.
"""

from __future__ import annotations

import contextlib
import json
import weakref
from collections.abc import Iterator
from pathlib import Path

import typer
from pydantic import ValidationError
from sqlalchemy.engine import Engine
from sqlalchemy.exc import NoSuchModuleError
from sqlmodel import Session, create_engine

from parbaked.config import ParbakedConfig
from parbaked.email.base import EmailTransport
from parbaked.email.console import ConsoleEmail
from parbaked.email.resend import ResendEmail
from parbaked.email.smtp import SmtpEmail
from parbaked.exceptions import ParbakedConfigError

# All ``PARBAKED_*`` env var names get rendered with this prefix so the
# operator-facing error message names the variable they actually set in
# their shell or .env (not the python attribute name they never see).
_FIELD_TO_ENV_VAR_PREFIX = "PARBAKED_"


def _format_loc(loc: tuple) -> str:
    """Render a pydantic ``error['loc']`` tuple as ``PARBAKED_<UPPER>``.

    ``loc`` is the path through the nested model (e.g. ``("env",)`` or
    ``("email", "subjects", "user_verify")``). Join with underscores and
    prefix ``PARBAKED_`` so the rendered name matches what an operator
    would have typed in their shell or .env. Closes #734.
    """
    parts = [str(p) for p in loc if not isinstance(p, int)]
    return _FIELD_TO_ENV_VAR_PREFIX + "_".join(parts).upper()


def _format_validation_error(exc: ValidationError) -> str:
    """Translate a ``pydantic.ValidationError`` into a one-line operator hint.

    ValidationError can carry multiple sub-errors; the CLI surface only
    has room for a single line. We render every entry as
    ``PARBAKED_<FIELD>='<value>': <human reason>`` and join with ``; ``
    so a multi-error case (e.g. two bad env vars at once) doesn't hide
    the second one. Closes #734.
    """
    pieces: list[str] = []
    for err in exc.errors():
        env_var = _format_loc(err.get("loc", ()))
        # ``input`` carries the raw value pydantic rejected. ``repr`` so
        # the operator sees the literal value (including any leading /
        # trailing whitespace that would otherwise be invisible). Cap
        # length to keep the line legible if someone passes a huge value.
        raw = err.get("input", "")
        rendered_value = repr(raw)
        if len(rendered_value) > 80:
            rendered_value = rendered_value[:77] + "..."
        reason = err.get("msg", "invalid value")
        pieces.append(f"{env_var}={rendered_value}: {reason}")
    return "; ".join(pieces)


def _format_no_such_module(exc: NoSuchModuleError) -> str:
    """Translate sqlalchemy's ``NoSuchModuleError`` into a config-layer hint.

    Pydantic doesn't validate ``database_url`` syntax — sqlalchemy does,
    lazily, on first ``create_engine``. The raw error reads
    ``Can't load plugin: sqlalchemy.dialects:<scheme>`` which is
    inscrutable to anyone who doesn't already know sqlalchemy's plugin
    system — translate to a config-layer hint that names the env var.
    Closes #734.
    """
    return f"PARBAKED_DATABASE_URL: {exc!s}"


def _emit_load_error(message: str, *, as_json: bool) -> None:
    """Surface a translated config-load error and exit non-zero.

    Honours the same envelope discipline every other CLI verb uses
    (#627, #643, #662, etc.):

    - ``--json`` mode: ``{"ok": false, "error": "..."}`` on stdout,
      exit 1.
    - non-json mode: red ``✗ <message>`` on stderr, exit 1.

    Closes #734.
    """
    if as_json:
        print(json.dumps({"ok": False, "error": message}))
    else:
        # Local import — ``_console`` pulls in ``rich``; we don't want
        # to widen ``_db``'s import surface at module load.
        from parbaked.cli._console import error

        error(message)
    raise typer.Exit(1)


def _load_config_or_envelope(as_json: bool, *, mail_from: str | None = None) -> ParbakedConfig:
    """Canonical CLI pre-flight: load ``ParbakedConfig`` or surface envelope (#755 Lift 2).

    Single source of truth for "validate ``PARBAKED_*`` env vars / parbaked.toml
    / sqlalchemy URL before doing any side-effectful work" across every CLI
    entry point — the architectural lift that drains the #734 / #745 / #746 /
    #766 / #767 / #768 / #770 envelope family into one helper instead of
    leaving each verb to mirror the wrap on its own. Also fixes the
    #767 NEW-CLASS SECURITY regression where ``parbaked admin reset-password``
    silently rotated against a typo'd ``PARBAKED_ENV`` because the
    argv-pre-typer mechanism added in PR #763 fired before any
    ``load_config()`` call.

    Behaviour:

    - On clean config: returns a ``ParbakedConfig`` ready for use.
    - On ``pydantic.ValidationError`` / ``sqlalchemy.exc.NoSuchModuleError`` /
      ``ParbakedConfigError`` (TOML decode, unknown keys, permission):
      formats a friendly ``PARBAKED_<UPPER>='val': reason`` message and:
        * ``as_json=True``: emits ``{"ok": false, "error": "..."}`` on
          stdout, ``typer.Exit(1)``.
        * ``as_json=False``: red ``✗ <message>`` on stderr,
          ``typer.Exit(1)``.

    Distinguished from the underlying :func:`load_config` (three-mode helper
    that ALSO supports ``as_json=None`` for the in-process / MCP path) by an
    explicit ``bool`` type — the CLI never wants the "raise typed exception"
    mode of the three-mode helper; it always wants envelope-or-config. The
    MCP-side equivalent helper lives in :mod:`parbaked.mcp._shared` so the
    #760 per-tool split has a stable landing point.
    """
    return load_config(as_json=as_json, mail_from=mail_from)


def load_config(*, as_json: bool | None = None, mail_from: str | None = None) -> ParbakedConfig:
    """Load the JWT / approval-token secrets the running app uses.

    Reads ``.env`` + env vars (via pydantic-settings) and, for any
    secret still empty, falls back to whatever's in
    ``.parbaked.json``. This is the same fallback chain
    ``Parbaked.__init__`` runs, scoped to the two secrets that live on
    :class:`ParbakedConfig`:

    - ``jwt_secret``
    - ``approval_token_secret``

    The runtime ``Parbaked`` class also restores ``admin_password``
    from ``.parbaked.json``, but that secret is held on the
    ``Parbaked`` instance — not on :class:`ParbakedConfig` — so it has
    no slot here. CLI commands that need the admin password
    (``parbaked admin reset-password``, etc.) read ``.parbaked.json``
    directly. Documented per #212.

    Envelope discipline on invalid ``PARBAKED_*`` env vars (#734)
    ------------------------------------------------------------
    A typo like ``PARBAKED_ENV=prod`` (instead of ``production``) or
    ``PARBAKED_AUTO_MIGRATE=maybe`` used to dump a 50-line Rich +
    pydantic ``ValidationError`` panel on EVERY CLI verb that called
    ``load_config()``. Same for ``PARBAKED_DATABASE_URL=not://valid``
    (sqlalchemy ``NoSuchModuleError``). Wrap the construction so the
    CLI surface stays envelope-shaped.

    Three modes via the ``as_json`` kwarg:

    - ``as_json=False`` — non-json CLI: red ``✗ <message>`` on stderr,
      ``typer.Exit(1)``. Same shape every other CLI verb uses for
      operator-facing errors.
    - ``as_json=True`` — json CLI: ``{"ok": false, "error": "..."}``
      on stdout, ``typer.Exit(1)``. Matches the envelope contract
      every ``--json`` verb already follows.
    - ``as_json=None`` (default) — in-process / MCP: raise
      :class:`ParbakedConfigError` with the translated message. No
      printing, no ``typer.Exit``. MCP tools catch the typed error
      and surface their own envelope rather than getting a ``click``-
      ``Exit`` propagated through the transport.

    Same family as #635 / #640 / #641 / #642 / #661 / #662 / #693 /
    #714 / #718 / #725 / #727 but at the config-load boundary one
    layer up.
    """
    try:
        config = ParbakedConfig(mail_from=mail_from) if mail_from is not None else ParbakedConfig()
    except ValidationError as exc:
        message = _format_validation_error(exc)
        if as_json is None:
            raise ParbakedConfigError(message) from exc
        _emit_load_error(message, as_json=as_json)
        # _emit_load_error always raises typer.Exit; this is unreachable
        # but keeps type-checkers happy.
        raise ParbakedConfigError(message) from exc
    except NoSuchModuleError as exc:
        message = _format_no_such_module(exc)
        if as_json is None:
            raise ParbakedConfigError(message) from exc
        _emit_load_error(message, as_json=as_json)
        raise ParbakedConfigError(message) from exc
    # NOTE (#755 Lift 2): ``ParbakedConfigError`` from inside
    # ``ParbakedConfig`` (parbaked.toml decoder / unknown-key validator
    # / permission-denied paths, the #678 / #538 family) is deliberately
    # NOT caught here — it propagates so the top-level ``cli_entry``
    # catch handles it on **stderr** (matching the #678 contract every
    # ``ParbakedConfigError``-on-bad-toml test asserts). The pydantic /
    # sqlalchemy paths above on the other hand are the #734 family,
    # which routed through ``_emit_load_error`` (stdout under
    # ``as_json=True``). The lift unifies the *call site* across CLI
    # verbs, not the per-class output stream.

    # Fill in auto-generated secrets from .parbaked.json if env vars are unset
    # — matches the runtime Parbaked() behaviour for the two secrets that live
    # on ParbakedConfig. admin_password is intentionally not handled here; it
    # lives on the Parbaked instance, not the config (see docstring).
    secrets_file = Path(".parbaked.json")
    if secrets_file.exists():
        try:
            stored = json.loads(secrets_file.read_text())
            if not config.jwt_secret and stored.get("jwt_secret"):
                config.jwt_secret = stored["jwt_secret"]
            if not config.approval_token_secret and stored.get("approval_token_secret"):
                config.approval_token_secret = stored["approval_token_secret"]
        except (OSError, json.JSONDecodeError):
            pass

    return config


def open_engine(*, as_json: bool | None = None) -> Engine:
    """Same DB resolution as ``Parbaked.__init__`` so CLI commands and the
    running app always point at the same database. Reads
    ``config.database_url`` (which loads ``PARBAKED_DATABASE_URL`` /
    parbaked.toml / .env via pydantic-settings).

    Forwards ``as_json`` to ``load_config`` so invalid ``PARBAKED_*``
    env vars surface as the standard envelope rather than a raw
    pydantic / sqlalchemy traceback when callers hit the DB path
    without ever touching ``load_config`` directly (#734). See
    :func:`load_config` for the three-mode contract on ``as_json``.
    """
    try:
        return create_project_engine(load_config(as_json=as_json).database_url)
    except NoSuchModuleError as exc:
        # Belt-and-braces: pydantic-settings may not eagerly parse the URL
        # on every version path — catch the same error one layer down if
        # it slips past ``load_config``. Closes #734.
        message = _format_no_such_module(exc)
        if as_json is None:
            raise ParbakedConfigError(message) from exc
        _emit_load_error(message, as_json=as_json)
        raise ParbakedConfigError(message) from exc


def create_project_engine(url: str) -> Engine:
    from parbaked.maintenance import _database_path

    connect_args = {"check_same_thread": False} if url.startswith("sqlite") else {}
    engine = create_engine(url, connect_args=connect_args)
    db_path = _database_path(engine.url)
    if db_path is not None:
        from parbaked.backup import guard_offline_writes

        # A write mid-restore would be overwritten by the swap (#704).
        guard_offline_writes(engine, db_path)
        _GUARDED_DBS[engine] = db_path
    return engine


_GUARDED_DBS: weakref.WeakKeyDictionary[Engine, Path] = weakref.WeakKeyDictionary()


@contextlib.contextmanager
def hold_restore_lock(engine: Engine) -> Iterator[None]:
    """Keep a restore out for a whole multi-transaction job on ``engine``."""
    db_path = _GUARDED_DBS.get(engine)
    if db_path is None:
        yield
        return
    from parbaked.backup import offline_write_lock

    with offline_write_lock(db_path):
        yield


def open_session(*, as_json: bool | None = None) -> Iterator[Session]:
    """Yield a session against the project's DB. Caller iterates once."""
    engine = open_engine(as_json=as_json)
    with Session(engine) as session:
        yield session


def make_email_transport(config: ParbakedConfig) -> EmailTransport:
    """Pick the same configured transport as the app."""
    if config.resend_key:
        return ResendEmail(config)
    if config.smtp_host:
        return SmtpEmail(config)
    return ConsoleEmail(config=config)
