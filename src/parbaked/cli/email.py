"""parbaked email <sub-command> — opinionated email setup, Resend-first."""

from __future__ import annotations

import json as _json
import sys as _sys
from contextlib import suppress
from pathlib import Path

import typer
from pydantic import ValidationError

from parbaked.cli._console import console, error, info, success
from parbaked.cli._project import NoDoubleSuggestionGroup, require_in_project
from parbaked.config import ParbakedConfig
from parbaked.email._http import HTTPEmailError, post_json
from parbaked.email.base import EmailMessage
from parbaked.email.smtp import SMTP_SENDER_REQUIRED
from parbaked.exceptions import ParbakedConfigError
from parbaked.operations.email_status import SANDBOX_SENDER

email_app = typer.Typer(
    help="Set up real email delivery.",
    no_args_is_help=True,
    # ``-h`` mirrors ``--help`` on this group too (#318 partial).
    context_settings={"help_option_names": ["-h", "--help"]},
    # Suppress the doubled "Did you mean X?" on subgroup-level typos
    # (#557) — see :class:`parbaked.cli._project.NoDoubleSuggestionGroup`.
    cls=NoDoubleSuggestionGroup,
)


_SETUP_BANNER = """\
─────────────────────────────────────────────────────────────
parbaked recommends Resend (https://resend.com)
  ✓ 3,000 emails/month free, no credit card
  ✓ Send from onboarding@resend.dev — no DNS setup needed
  ✓ Upgrade to your own domain later (one DNS record)

1. Open https://resend.com/signup (signs you up with email or GitHub)
2. Create an API key at https://resend.com/api-keys
3. Paste it below — anything starting with re_
─────────────────────────────────────────────────────────────
"""


def _write_env(env_path: Path, key: str, mail_from: str | None) -> None:
    """Append or update PARBAKED_RESEND_KEY + optional PARBAKED_MAIL_FROM in .env."""
    lines: list[str] = []
    existing = env_path.read_text().splitlines() if env_path.exists() else []
    seen_key = seen_from = False
    for line in existing:
        if line.startswith("PARBAKED_RESEND_KEY="):
            lines.append(f"PARBAKED_RESEND_KEY={key}")
            seen_key = True
        elif line.startswith("PARBAKED_MAIL_FROM=") and mail_from is not None:
            lines.append(f"PARBAKED_MAIL_FROM={mail_from}")
            seen_from = True
        else:
            lines.append(line)
    if not seen_key:
        lines.append(f"PARBAKED_RESEND_KEY={key}")
    if mail_from and not seen_from:
        lines.append(f"PARBAKED_MAIL_FROM={mail_from}")
    env_path.write_text("\n".join(lines) + "\n")


@email_app.command("setup")
def setup(
    key: str = typer.Option(
        None,
        "--key",
        help="Resend API key. If omitted, you'll be prompted interactively.",
    ),
    mail_from: str = typer.Option(
        None,
        "--from",
        help="From address. Uses the configured sender or Resend's sandbox if unset.",
    ),
    env_file: Path = typer.Option(
        Path(".env"),
        "--env-file",
        help="Target .env file (default: ./.env).",
    ),
    as_json: bool = typer.Option(
        False,
        "--json",
        help=(
            "Emit a structured JSON envelope on stdout instead of the "
            'human banner — ``{"ok": true, "env_file": "...", '
            '"mail_from": "..."}`` on success, ``{"ok": false, '
            '"error": "..."}`` on failure. The API key value is NEVER '
            "included in either surface (mirrors ``admin reset-password "
            "--json``: write to the file, return the path)."
        ),
    ),
) -> None:
    """Set up Resend for real email delivery. Writes PARBAKED_RESEND_KEY to .env.

    ``--json`` emits the standard envelope on stdout so agents can
    branch on the result without parsing the human banner — same shape
    every other ``--json`` verb on this CLI uses (``admin signin
    --json``, ``users * --json``, ``email status --json``). When
    ``--json`` is set the interactive prompt for the missing key is
    refused as a usage error (agents must pass ``--key`` explicitly);
    the Resend key value itself is NEVER written to stdout — only the
    ``.env`` path it landed in. #769 sibling carry-over from
    ``admin reset-password --json`` (#749).
    """
    # #769: under ``--json`` an outside-project invocation must emit the
    # standard ``{"ok": false, "error": "..."}`` envelope to stderr +
    # exit 1, not the human ``✗`` banner. Thread ``as_json`` through the
    # shared ``require_in_project`` helper (same path every other
    # ``--json`` verb already uses).
    require_in_project("email setup", as_json=as_json)
    # #1004: shape-validate an explicit ``--from`` BEFORE anything is
    # persisted. Pre-fix a surrogate value crashed ``_write_env`` →
    # ``write_text`` with a raw ``UnicodeEncodeError`` (the persist
    # path encodes before Resend semantics ever matter), and any
    # malformed shape was silently written to ``.env``. ``mail_from``
    # is bare-address-only by contract — the display name is composed
    # separately from ``app_name`` by ``effective_mail_from_header()``
    # (``"{app_name} <{addr}>"``), so a display-name ``--from`` would
    # nest into a malformed header. Same shared guard as every other
    # email-typed parameter (#965 family, surface #5).
    if mail_from:
        from parbaked.cli._email_guard import reject_invalid_email_shape

        mail_from = reject_invalid_email_shape(mail_from, as_json=as_json)
    if key is None:
        if as_json:
            # No interactive prompt under ``--json`` — agents are the
            # prime audience and there's no terminal to prompt at.
            # Refuse with the standard envelope shape so the caller
            # branches structurally rather than hangs on stdin.
            print(
                _json.dumps(
                    {
                        "ok": False,
                        "error": (
                            "--key is required under --json (no interactive "
                            "prompt). Pass --key re_... explicitly."
                        ),
                    }
                ),
                file=_sys.stderr,
            )
            raise typer.Exit(1)
        # Banner contains URLs + glyphs but no rich markup — print it
        # verbatim so braces / brackets in any future copy don't get
        # accidentally parsed as markup.
        info(_SETUP_BANNER)
        key = typer.prompt("Resend API key", hide_input=False).strip()

    if not key.startswith("re_"):
        msg = "that doesn't look like a Resend API key (should start with 're_')."
        if as_json:
            print(
                _json.dumps({"ok": False, "error": msg}),
                file=_sys.stderr,
            )
            raise typer.Exit(1)
        error(msg)
        raise typer.Exit(1)

    _write_env(env_file, key, mail_from)
    if as_json:
        # Envelope payload: path + optional sender, never the key.
        # Mirrors ``admin reset-password --json``'s "return the path,
        # not the value" contract — the secrets are on disk, not in
        # stdout / shell scrollback.
        payload: dict = {
            "ok": True,
            "env_file": str(env_file.resolve()),
        }
        if mail_from:
            payload["mail_from"] = mail_from
        print(_json.dumps(payload))
        return

    success(f"wrote PARBAKED_RESEND_KEY to {env_file.resolve()}")
    if mail_from:
        success(f"wrote PARBAKED_MAIL_FROM={mail_from}")
    else:
        with suppress(ValidationError, ParbakedConfigError):
            sender = ParbakedConfig(_env_file=env_file).effective_mail_from()
            if sender == SANDBOX_SENDER:
                info(f"  (using Resend's sandbox sender: {SANDBOX_SENDER})")
                info("  Set PARBAKED_MAIL_FROM for your own domain later.")
            else:
                console.print(f"  Using configured sender: {sender}", markup=False)
    info("")
    info("To send a test email and confirm it works:")
    info("  parbaked email test you@example.com")


@email_app.command("test")
def test(
    recipient: str = typer.Argument(..., help="Where to send the test email"),
    key: str = typer.Option(
        None,
        "--key",
        help=(
            "Resend API key. Defaults to PARBAKED_RESEND_KEY from env / "
            ".env (via the canonical config-load helper)."
        ),
    ),
    mail_from: str = typer.Option(
        None,
        "--from",
        help=(
            "From address. Defaults to PARBAKED_MAIL_FROM or PARBAKED_FROM_EMAIL "
            "from env / .env, else Resend's sandbox sender (onboarding@resend.dev)."
        ),
    ),
    as_json: bool = typer.Option(
        False,
        "--json",
        help=(
            "Emit a structured JSON envelope on stdout instead of the "
            'human banner — ``{"ok": true, "recipient": "...", '
            '"mail_from": "..."}`` on success, ``{"ok": false, '
            '"error": "..."}`` on failure (outside-project, '
            "missing key, Resend rejection)."
        ),
    ),
) -> None:
    """Send a one-off test email. Useful to verify Resend is wired up.

    ``--json`` emits the standard envelope on stdout so agents can
    branch on the send result without parsing the human banner — same
    shape every other ``--json`` verb on this CLI uses. The API key
    value is NEVER included in either surface. #769 sibling carry-over.
    """
    require_in_project("email test", as_json=as_json)
    # #998: shape-validate (and #1001: whitespace-normalize) the
    # recipient BEFORE the config load, the console echo, and the
    # outbound Resend call. Pre-fix this was the 5th email-arg CLI
    # verb and the only one with NO shape guard — a lone-surrogate
    # recipient crashed the rich-console echo below with a raw
    # ``UnicodeEncodeError`` traceback, and any malformed shape was
    # round-tripped to Resend just to be rejected remotely. Same
    # shared guard (canonical envelope, both output modes) the
    # ``users`` verbs run — see ``parbaked.cli._email_guard``.
    from parbaked.cli._email_guard import reject_invalid_email_shape

    recipient = reject_invalid_email_shape(recipient, as_json=as_json)
    # #1004: an explicit ``--from`` is caller argv — validate it the
    # same way (bare address only; see the ``setup`` twin above for
    # the full reasoning). A CONFIG-sourced ``mail_from`` (the .env
    # backfill below) is deliberately NOT re-validated here: it's
    # operator-owned config — ``email setup`` is now the guarded write
    # path, and a hand-edited bad value surfaces as Resend's rejection
    # envelope at send time, not a crash.
    if mail_from:
        mail_from = reject_invalid_email_shape(mail_from, as_json=as_json)
    # #782: pre-flight ``_load_config_or_envelope`` so a bad ``PARBAKED_*``
    # env var (e.g. ``PARBAKED_ENV=prod`` typo) surfaces the standard
    # ``✗ PARBAKED_<UPPER>='val': reason`` envelope + ``typer.Exit(1)``
    # BEFORE we make any outbound Resend HTTP call. Last mole in the #755
    # Lift 2 sweep gap — every other config-touching verb was already
    # covered; ``email test`` was missed in the audit.
    from parbaked.cli._db import _load_config_or_envelope

    # #901: backfill ``key`` / ``mail_from`` from the canonical
    # config-load helper so ``PARBAKED_RESEND_KEY`` / ``PARBAKED_MAIL_FROM``
    # set in ``.env`` (not exported to the shell) are honoured — every
    # other CLI verb (``dev``, ``admin signin``, ``users *``) inherits
    # ``.env`` via ``load_config()``; ``email test`` was the asymmetric
    # site that only honoured explicit ``--key`` / ``PARBAKED_*`` already
    # in ``os.environ``. ``--key`` / ``--from`` still win over .env when
    # explicitly passed (env > .env precedence preserved by checking
    # truthiness before backfilling).
    config = _load_config_or_envelope(as_json=as_json)
    if not key:
        key = config.resend_key or None
    if not mail_from:
        mail_from = config.effective_mail_from()
    if not key:
        msg = (
            "no API key. Set PARBAKED_RESEND_KEY or pass --key. "
            "Run `parbaked email setup` for an interactive walkthrough."
        )
        if as_json:
            print(
                _json.dumps({"ok": False, "error": msg}),
                file=_sys.stderr,
            )
            raise typer.Exit(1)
        error(msg)
        raise typer.Exit(1)

    msg = EmailMessage(
        to=recipient,
        subject="parbaked test email",
        body=(
            "This is a test email from parbaked.\n\n"
            "If you're seeing this, your Resend setup is working.\n"
        ),
    )
    if not as_json:
        info(f"→ sending test email to {recipient!r}...")
    try:
        post_json(
            "https://api.resend.com/emails",
            {
                "from": mail_from,
                "to": [msg.to],
                "subject": msg.subject,
                "text": msg.body,
            },
            headers={"Authorization": f"Bearer {key}"},
        )
    except HTTPEmailError as exc:
        err_msg = f"Resend rejected the send: {exc}"
        if as_json:
            print(
                _json.dumps({"ok": False, "error": err_msg}),
                file=_sys.stderr,
            )
            raise typer.Exit(1) from exc
        error(f"Resend rejected the send:\n  {exc}")
        raise typer.Exit(1) from exc

    if as_json:
        print(
            _json.dumps(
                {
                    "ok": True,
                    "recipient": recipient,
                    "mail_from": mail_from,
                }
            )
        )
        return
    success(f"sent. Check the inbox for {recipient!r}.")


@email_app.command("status")
def status(
    as_json: bool = typer.Option(
        False,
        "--json",
        help="Emit the same JSON structure the MCP tool returns.",
    ),
) -> None:
    """Report the current email transport, sender, and key state.

    Mirrors the MCP ``email_setup_status`` tool so the agent surface
    and the human CLI surface answer the same question with the same
    data sources. The default output is a human-readable summary;
    ``--json`` emits the exact dict the MCP tool returns — useful for
    piping into ``jq`` or letting an agent parse the output of a CLI
    invocation.

    Never prints the Resend API key value, only whether one is
    configured — admin tooling that prints secrets is how secrets
    end up in shell history.

    ``--json`` mode delegates to the MCP ``tool_email_setup_status``
    function so the CLI JSON surface and the MCP tool surface can't
    drift — same keys, same value types, byte-for-byte
    interchangeable. On not-in-a-project ``--json`` writes the same
    envelope shape the MCP tool does on error
    (``{"ok": false, "error": "not in a parbaked project (no
    parbaked.toml)"}``) to stderr with exit 1, keeping stdout empty so
    ``parbaked email status --json | jq`` doesn't parse human prose by
    accident. ANSI styling is suppressed in JSON mode.
    """
    if as_json:
        # Delegate to the canonical MCP tool implementation so the CLI
        # JSON surface and the MCP tool surface stay lockstep — same
        # keys, same value types, byte-for-byte interchangeable. Use
        # plain ``print`` rather than ``console.print`` so rich's
        # terminal-width line-wrapping doesn't insert newlines mid-
        # string and break ``parbaked email status --json | jq`` on
        # narrow terminals / CI.
        #
        # Pre-validate via ``load_config(as_json=True)`` so an invalid
        # ``PARBAKED_*`` env var surfaces as the standard ``{"ok": false,
        # "error": "..."}`` envelope on stdout rather than a raw pydantic
        # / sqlalchemy traceback leaking through the MCP tool's own
        # ``load_config()`` call (#734).
        from parbaked.cli._db import load_config as _load_config_for_json

        _load_config_for_json(as_json=True)
        from parbaked.mcp.server import (
            tool_email_setup_status as _tool_email_setup_status,
        )

        payload = _tool_email_setup_status()
        if not payload.get("ok"):
            # Error envelope (``{"ok": false, "error": "..."}``) — same
            # shape ``tool_email_setup_status`` returns on missing
            # parbaked.toml, mirrored to stderr per the precedent set
            # by ``users show --json`` (#380) and ``status --json``
            # (#383): error payload to stderr, stdout empty, exit 1,
            # so a consumer branching on ``payload["ok"]`` against
            # either surface works.
            print(_json.dumps(payload), file=_sys.stderr)
            raise typer.Exit(1)
        print(_json.dumps(payload, indent=2))
        return

    require_in_project("email status")

    from parbaked.cli._db import load_config
    from parbaked.operations.email_status import get_email_status

    config = load_config(as_json=as_json)

    status = get_email_status(config)

    # ``markup=False`` because user-supplied values (mail_from with
    # angle brackets, etc.) must not be parsed as rich markup.
    def _row(label: str, value: str) -> None:
        console.print(f"{label:18s}{value}", markup=False, highlight=False)

    _row("Mode:", "enabled" if status.enabled else "disabled")
    _row("Transport:", status.transport)
    if status.sender is not None:
        sender_display = status.sender
        if status.sandbox_sender:
            sender_display += "  (Resend sandbox)"
        _row("From:", sender_display)
    if status.admin_email:
        _row("Admin email:", str(status.admin_email))
    if status.mode != "smtp":
        _row("Resend key:", "configured" if status.key_configured else "not set")

    # Next-step hint per mode — the single most useful field for a
    # vibe-coding operator wondering "why isn't my email working?"
    info("")
    if not status.enabled:
        info(
            "Dashboard-only mode. Run `parbaked email setup` or set "
            "PARBAKED_SMTP_HOST to enable real email."
        )
    elif status.mode == "console":
        info(
            "Emails print to stdout (no Resend key). "
            "Run `parbaked email setup` or set PARBAKED_SMTP_HOST for real delivery."
        )
    elif status.mode == "smtp" and status.sender is None:
        info(SMTP_SENDER_REQUIRED)
    elif status.sandbox_sender:
        info(
            "Resend sandbox sender — only delivers to your Resend account owner. "
            "Verify a domain at resend.com/domains and set PARBAKED_MAIL_FROM."
        )
    else:
        success("Email is configured for real delivery.")
