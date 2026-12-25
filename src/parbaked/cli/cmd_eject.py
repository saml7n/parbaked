"""``parbaked eject`` — self-contained off-boarding export (#426 split).

Pre-#426 lived inline in ``cli/main.py``. The actual eject machinery has
lived in ``parbaked.eject`` since #228; this file just holds the typer
wrapper that prints progress banners / translates exceptions into
``typer.Exit`` envelopes. ``main.py`` re-exports :func:`eject_cmd` so
the legacy ``from parbaked.cli.main import eject_cmd`` path stays
resolvable.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import typer

from parbaked.cli._console import error, info, success
from parbaked.cli.cmd_new import _validate_path_arg


def _emit_eject_envelope(
    envelope: dict[str, Any],
    *,
    as_json: bool,
) -> None:
    """Render an ``eject`` envelope and enforce RC=1 on ``ok: false``.

    Mirrors the :func:`parbaked.cli.jobs._emit_envelope` contract so the
    eject surface speaks the same RC discipline as ``jobs list/retry/
    cancel/purge`` (#11 RC-parity sweep, Sam 2026-05-25): ANY envelope
    carrying ``ok: false`` ``raise typer.Exit(1)``, regardless of
    ``--json``. The non-JSON path used to live on an implicit
    ``except EjectError → raise typer.Exit(1)`` ladder; lifting both
    paths through a single bridge makes the RC=1-on-failure invariant
    structural rather than spread across two divergent code paths.

    Stream discipline (#643, extends #627): under ``--json``, success
    envelopes go to stdout, error envelopes go to stderr — keeps
    ``parbaked eject --json | jq`` from choking on error output.
    Non-JSON failures route through :func:`error` (stderr, friendly
    wording, no traceback) the same way every other CLI verb's
    human-mode failure does.

    Refs: #921 (original RC=0-on-traceback security concern),
    [[feedback-tester-request-changes-blocks-merge]] (TESTER PR #952
    request-changes that triggered this lift).
    """
    import json as _json

    ok = bool(envelope.get("ok", False))
    if as_json:
        rendered = _json.dumps(envelope)
        if ok:
            # Success envelope: keep the legacy human-friendly
            # ``indent=2`` shape so existing ``--json`` consumers see no
            # whitespace drift on the happy path.
            print(_json.dumps(envelope, indent=2))
            return
        # ``ok: false`` → stderr + RC=1 (#643 stream discipline + #11
        # RC parity). Same contract every other ``--json`` CLI verb
        # honours.
        print(rendered, file=sys.stderr)
        raise typer.Exit(1)
    if not ok:
        error(envelope.get("error", "eject failed"))
        raise typer.Exit(1)


def eject_cmd(
    output: str = typer.Option(
        "parbaked-export",
        "--output", "-o",
        help=(
            "Directory to write the export into. Refuses to overwrite "
            "a non-empty directory unless it's a prior parbaked-export "
            "or --force is passed."
        ),
    ),
    force: bool = typer.Option(
        False,
        "--force",
        help=(
            "Overwrite a non-empty output directory even when it isn't "
            "a prior parbaked-export. Files are still written by name "
            "(no rmtree)."
        ),
    ),
    standalone: bool = typer.Option(
        False,
        "--standalone",
        help="Generate a FastAPI runtime that does not require parbaked.",
    ),
    as_json: bool = typer.Option(
        False,
        "--json",
        help="Emit the same JSON envelope the MCP `tool_eject` returns.",
    ),
) -> None:
    """Produce a self-contained export the operator can take anywhere.

    Writes schema.postgres.sql + schema.sqlite.sql + schema.sql (a
    back-compat copy of the dialect file matching the live engine) +
    data/*.csv + Dockerfile + fly.toml + .env.example + MANIFEST.md.
    The MANIFEST points at the Data Format Guarantees doc — the
    contract every byte in the export is built against.

    Idempotent over a prior export — running ``parbaked eject`` again
    against the default ``parbaked-export/`` directory recognises the
    prior MANIFEST.md sentinel and overwrites in place. Pointing at a
    non-empty arbitrary directory is refused unless you pass
    ``--force`` (#290).

    ``--json`` emits the exact ``{"ok": true, "target": "...",
    "files": [...]}`` envelope ``tool_eject`` returns — same keys,
    same value types — so the CLI and MCP surfaces are byte-for-byte
    interchangeable (#551). On failure ``--json`` writes the
    ``{"ok": false, "error": "..."}`` envelope to stderr with exit 1
    (outside-project, refused overwrite, etc.), keeping stdout empty
    so ``parbaked eject --json | jq`` doesn't parse a human banner by
    accident. ANSI styling is suppressed in JSON mode.
    """
    # #744: sibling-family completion of #736. Pre-fix, ``parbaked eject
    # --output /usr/parbaked-export-test`` dumped a raw Rich
    # ``PermissionError`` traceback (output_dir.mkdir(parents=True,
    # exist_ok=True) past the friendly-error envelope in non-JSON mode),
    # and Cf/Cc-category chars (U+202E RLO, U+200B ZWSP, U+FEFF BOM)
    # produced spoofable export directories (RLO is arbitrary-write-
    # adjacent — the directory the operator scans during off-boarding
    # has a reversed-display name). Apply the same path-arg guards
    # ``new`` got in #736 to ``eject``'s ``--output``. The ``--json``
    # path already hits the same guards via ``tool_eject`` (#683 / #714
    # / #715); this catches the human path.
    #
    # ``output`` is typed as ``str`` (not ``Path``) so this validator
    # runs BEFORE click's ``Path`` type-cast — keeping the friendly
    # envelope on a NUL-containing string (``Path(...)`` itself raises
    # ``ValueError('embedded null character in path')`` past the
    # error-handler chain).
    reason = _validate_path_arg(output, "--output")
    if reason is not None:
        # Path-arg guards return RC=2 in non-JSON (typer convention for
        # invalid-argument) and RC=1 in JSON (envelope convention) —
        # this asymmetry pre-dates the #952 RC=1 bridge (see #744) and
        # is preserved: argument-validation failure is distinct from
        # runtime-envelope failure in the non-JSON surface.
        if as_json:
            _emit_eject_envelope(
                {"ok": False, "error": reason}, as_json=True,
            )
        error(reason)
        raise typer.Exit(2)

    if as_json:
        # Delegate to the canonical MCP tool implementation so the CLI
        # JSON surface and the MCP tool surface stay lockstep — same
        # keys, same value types, byte-for-byte interchangeable. Use
        # plain ``print`` rather than ``console.print`` so rich's
        # terminal-width line-wrapping doesn't break
        # ``parbaked eject --json | jq`` on narrow terminals / CI.
        # Same delegation pattern ``status --json`` / ``deploy status
        # --json`` / ``email status --json`` already follow.
        from parbaked.mcp.server import tool_eject as _tool_eject

        # ``tool_eject`` honours the same default (``parbaked-export``)
        # but resolves relative paths against cwd internally — pass
        # the raw ``output`` string so the containment check there
        # treats the path identically to a fresh MCP call.
        payload = _tool_eject(target_dir=str(output), force=force, standalone=standalone)
        # #952 RC=1 bridge: ANY ``ok: false`` envelope from
        # ``tool_eject`` (corrupt-row, refused-overwrite, containment,
        # path-validation, type-guard, ``ParbakedConfig`` failure)
        # routes through :func:`_emit_eject_envelope` which exits
        # RC=1. Same contract ``jobs list/retry/cancel/purge`` honours
        # via :func:`parbaked.cli.jobs._emit_envelope` (#11 RC parity).
        _emit_eject_envelope(payload, as_json=True)
        return

    from parbaked.cli._db import _load_config_or_envelope
    from parbaked.cli._project import require_in_project
    from parbaked.eject import eject as _eject
    from parbaked.exceptions import EjectError

    require_in_project("eject")

    # #766 / #755 Lift 2: route ``ParbakedConfig`` through the shared
    # envelope helper. Pre-fix the non-JSON ``eject`` path constructed
    # ``ParbakedConfig()`` directly — a typo like ``PARBAKED_ENV=prod``
    # leaked a raw pydantic ``ValidationError`` traceback (only
    # ``ParbakedConfigError`` flowed through ``cli_entry``'s top-level
    # catch, not ``ValidationError``). The JSON path already went via
    # ``tool_eject`` which uses ``load_config(as_json=True)`` internally;
    # this brings the human path to the same shape.
    config = _load_config_or_envelope(as_json=False)
    # #952 RC=1 bridge (non-JSON twin): build an envelope on
    # ``EjectError`` and route through :func:`_emit_eject_envelope` so
    # both ``--json`` and human paths converge on the same RC=1-on-
    # ``ok: false`` invariant. The original (pre-#921) bug was
    # specifically that the non-JSON path returned RC=0 despite a wall
    # of traceback — making the bridge structural (one helper, both
    # paths) means a future regression would have to break the bridge
    # itself, not just one branch of an if-as_json ladder.
    # #931: collect skipped-table names + warning prose so the human
    # path can surface partial-success too. The JSON path returns the
    # same fields via the ``tool_eject`` delegation above; this
    # mirrors that on the text path so a consumer table declared in
    # models.py but missing from the live DB doesn't silently vanish
    # off the operator's terminal.
    skipped_tables: list[str] = []
    warnings: list[str] = []
    try:
        out = _eject(
            Path(output),
            config=config,
            force=force,
            standalone=standalone,
            skipped_tables_out=skipped_tables,
            warnings_out=warnings,
        )
    except EjectError as exc:
        _emit_eject_envelope(
            {"ok": False, "error": str(exc)}, as_json=False,
        )
        # ``_emit_eject_envelope`` raises ``typer.Exit(1)`` on
        # ``ok: false``; this ``raise`` is unreachable but keeps the
        # ``from exc`` chain explicit for any future refactor where
        # the helper might be called in a non-exiting mode.
        raise typer.Exit(1) from exc
    success(f"exported parbaked data to {out}")
    if skipped_tables:
        info("")
        info(
            f"⚠ skipped consumer tables (not in live DB): "
            f"{', '.join(sorted(skipped_tables))}"
        )
        info("  Run `parbaked dev` to materialise them, then re-eject.")
    info("")
    info("Read MANIFEST.md inside for the file map + format details.")
