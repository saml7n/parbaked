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

import typer

from parbaked.cli._console import error, info, success
from parbaked.cli.cmd_new import _validate_path_arg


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
    import json as _json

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
        if as_json:
            print(
                _json.dumps({"ok": False, "error": reason}),
                file=sys.stderr,
            )
            raise typer.Exit(1)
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
        payload = _tool_eject(target_dir=str(output), force=force)
        if not payload.get("ok"):
            # Error envelope (``{"ok": false, "error": "..."}``) —
            # same shape ``tool_eject`` returns on outside-project /
            # refused overwrite. Mirrored to stderr per the precedent
            # set by ``users show --json`` (#380) and ``status --json``
            # (#383): error payload to stderr, stdout empty, exit 1.
            print(_json.dumps(payload), file=sys.stderr)
            raise typer.Exit(1)
        print(_json.dumps(payload, indent=2))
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
    try:
        out = _eject(Path(output), config=config, force=force)
    except EjectError as exc:
        error(str(exc))
        raise typer.Exit(1) from exc
    success(f"exported parbaked data to {out}")
    info("")
    info("Read MANIFEST.md inside for the file map + format details.")
