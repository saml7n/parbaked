"""Argv-level pre-typer guards for the parbaked CLI (#426 split).

These three guards run BEFORE ``app()`` dispatches in
:func:`parbaked.cli.main.cli_entry`. Pre-#426 they lived inline in
``main.py``; the #426 split moves the definitions here and re-exports
them from ``parbaked.cli.main`` so the legacy
``cli_main._argv_check_verbosity_mutex()`` / ``…_hint_leading_hyphen_name()``
/ ``…_check_new_path_args()`` / ``…_has_json_flag()`` import paths the
test suite uses still resolve.

Why argv-level instead of typer-level:

- ``_argv_check_verbosity_mutex`` (#401): typer's root callback already
  enforces the ``--quiet``/``--verbose`` mutex, but eager option callbacks
  (``--version`` / ``--install-completion`` / ``--show-completion``) fire
  with ``is_eager=True`` — they ``raise typer.Exit(...)`` before the root
  callback's body runs. Scanning argv before ``app()`` makes the mutex a
  real invariant rather than a per-callback dance.
- ``_argv_hint_leading_hyphen_name`` (#393 part 3): typer/click parses
  leading-hyphen tokens as short flags before ``_validate_app_name`` ever
  sees them, so ``parbaked new -leading-hyphen`` crashes with
  ``No such option '-l'``. We catch the pattern at argv level and surface
  the project-name rules + the POSIX ``--`` escape-hatch hint directly.
- ``_argv_check_new_path_args`` (#736): typer/click strips strings at NUL
  before ``_validate_app_name`` ever sees them, so ``parbaked new
  $'bad\\x00inj'`` silently scaffolds ``bad``. Scan raw argv before
  dispatch and apply the same #693 rules ``tool_scaffold`` does.

``_argv_has_json_flag`` is the helper every guard uses to decide whether
to emit the ``{"ok": false, "error": "..."}`` envelope on stderr or the
canonical human ``✗ ...`` line — same #538 contract every
typer-dispatched verb already honours. (Pre-#942 the verbosity mutex
helper alone surfaced the Click ``Error: ...`` shape in text mode;
#942 aligned it with the ``error()``-rendered ``✗`` envelope every
other argv-level guard already used.)
"""

from __future__ import annotations

import sys


def _argv_has_json_flag() -> bool:
    """Return True if ``--json`` appears as a bare token in argv (#678).

    Used by :func:`cli_entry`'s ``ParbakedConfigError`` catch and the
    three argv-level guards below to decide whether to emit a
    ``{"ok": false, "error": "..."}`` envelope on stderr or a human-readable
    ``error()`` line. We can't ask typer which command is running — by the
    time the exception is raised typer's already torn down its context —
    so we scan argv directly. POSIX ``--`` terminator is honoured so a
    positional value of ``--json`` (rare, but possible after the
    separator) doesn't trigger the JSON branch by mistake.
    """
    argv = sys.argv[1:]
    try:
        end = argv.index("--")
    except ValueError:
        end = len(argv)
    return "--json" in argv[:end]


def _argv_check_verbosity_mutex() -> None:
    """Pre-flight ``--quiet`` / ``--verbose`` mutex check (#401, second
    iteration of #393 part 1).

    The root callback already enforces the mutex (see
    :func:`_root_callback`) — but eager option callbacks
    (``--version``, ``--install-completion``, ``--show-completion``)
    are wired with ``is_eager=True``, which means typer/click fires
    them and calls ``raise typer.Exit(...)`` *before* the root callback
    body runs. So pre-#401, ``parbaked --quiet --verbose --version``
    printed the version with both flags accepted, contradicting the
    help-text "mutually exclusive" claim.

    Scanning ``sys.argv`` before ``app()`` makes the constraint a
    real invariant rather than a per-callback dance: any future eager
    flag inherits the check for free.

    Caveat — false positives if ``-v`` appears as a *value* to some
    other option (e.g. a hypothetical ``--name -v``). The POSIX ``--``
    terminator is the operator's documented escape hatch and is
    honoured here: tokens after ``--`` are not scanned. The
    ``--flag=value`` form keeps the value glued to the flag with
    ``=``, so it never appears as a bare ``-v`` / ``--verbose``
    either.
    """
    argv = sys.argv[1:]
    # ``--`` terminates option parsing per POSIX — everything after
    # is a positional value, never an option, so we must not scan it.
    try:
        end = argv.index("--")
    except ValueError:
        end = len(argv)
    head = argv[:end]
    has_q = False
    has_v = False
    for token in head:
        if token in ("--quiet", "-q"):
            has_q = True
        elif token in ("--verbose", "-v"):
            has_v = True
        elif len(token) >= 2 and token.startswith("-") and not token.startswith("--"):
            # Combined short flags (Devin caught — #401 review): click
            # parses ``-qv`` as ``-q -v``, but as a single argv token
            # neither equality check above matches. Scan the
            # character set so ``-qv`` / ``-vq`` / ``-qvh`` trip the
            # mutex like the spaced form. Skip the leading ``-``.
            chars = set(token[1:])
            if "q" in chars:
                has_q = True
            if "v" in chars:
                has_v = True
    if has_q and has_v:
        # Wrap in parbaked's canonical envelope (#942): every other
        # argv-level guard (``_argv_hint_leading_hyphen_name``,
        # ``_argv_check_new_path_args``) surfaces text-mode rejections
        # through ``error()`` (red ``✗`` glyph + message on stderr), but
        # pre-#942 this one branch wrote a raw Click-style
        # ``Error: ...\n`` line — single asymmetric site in an otherwise
        # uniform envelope discipline. Aligning here means an operator /
        # agent who greps stderr for ``✗`` catches every CLI rejection
        # without a special case for the mutex.
        #
        # Honour ``--json`` (#748): if the operator opted into the JSON
        # envelope contract, emit the standard ``{"ok": false, "error":
        # "..."}`` shape on stderr instead of the human ``✗ ...``
        # line. Same #538 contract every typer-dispatched verb already
        # honours — extending it to the argv-level pre-typer guards
        # closes the last surface where ``parbaked … --json`` could
        # still leak raw text past the JSON channel.
        msg = "--quiet/-q and --verbose/-v are mutually exclusive."
        if _argv_has_json_flag():
            import json as _json

            sys.stderr.write(_json.dumps({"ok": False, "error": msg}) + "\n")
        else:
            from parbaked.cli._console import error

            error(msg)
        sys.exit(2)


def _argv_hint_leading_hyphen_name() -> None:
    """Pre-flight check for ``parbaked new -<…>`` (#393 part 3).

    typer/click parses leading-hyphen tokens as short flags before
    ``_validate_app_name`` ever runs, so ``parbaked new -leading-hyphen``
    crashes with the unhelpful ``No such option '-l'`` (the parser sees
    ``-l`` + ``eading-hyphen``-as-value, not a project name).
    ``_validate_app_name`` already rejects leading-hyphen names with a
    clear rules-cite — it just never gets the chance.

    Workaround: scan ``sys.argv`` before typer dispatches. If the
    operator typed ``parbaked new`` followed by a token starting with
    ``-`` that isn't one of the known ``new`` long-option names, emit
    the project-name rules error directly and exit 2. The known-flag
    short-list mirrors ``new``'s typer.Option declarations above —
    keep in sync if a flag is added there.
    """
    argv = sys.argv[1:]
    # Skip the root-level flags (``-q`` / ``-v`` / ``-V`` / ``-h``) to
    # find the subcommand. ``--`` terminates option parsing per POSIX
    # convention and is the operator's documented escape hatch
    # (``parbaked new -- -leading-hyphen``), so a literal ``--`` token
    # means we're already in the right shape — bail out.
    if "--" in argv:
        return
    try:
        new_idx = argv.index("new")
    except ValueError:
        return
    rest = argv[new_idx + 1 :]
    if not rest:
        return
    first = rest[0]
    if not first.startswith("-"):
        return
    # Known ``new`` flags — long form only, since the misparse case is
    # exactly "the operator passed a short-flag-looking token". Keep
    # in sync with the typer.Option declarations above.
    known_new_flags = {
        "--parent",
        "-p",
        "--force",
        "-f",
        "--deploy",
        "--skip-onboarding",
        "--open",
        "--no-install",
        "-h",
        "--help",
    }
    # Tolerate ``--flag=value`` form by splitting on the first ``=``.
    bare = first.split("=", 1)[0]
    if bare in known_new_flags:
        return
    # Looks like a project-name with a leading hyphen — emit the same
    # rules-cite ``_validate_app_name`` would, plus a ``--`` separator
    # hint so the operator knows the escape hatch.
    msg = (
        "Project name must be lowercase, start with a letter, "
        "use only letters/digits/hyphens, no trailing hyphen. "
        f"(Got {first!r}.) If you really meant a leading-hyphen "
        f"name, use the POSIX ``--`` separator: "
        f"``parbaked new -- {first!r}``."
    )
    # Honour ``--json`` (#748): emit the standard envelope on stderr
    # instead of the human ``✗`` line so ``parbaked new -bad --json |
    # jq`` parses cleanly. Same #538 contract the typer-dispatched
    # verbs already honour.
    if _argv_has_json_flag():
        import json as _json

        print(_json.dumps({"ok": False, "error": msg}), file=sys.stderr)
    else:
        from parbaked.cli._console import error

        error(msg)
    sys.exit(2)


def _argv_check_new_path_args() -> None:
    """Pre-flight NUL / control-char guard on ``parbaked new``'s
    positional ``name`` and ``--parent`` value (#736).

    Typer/click's argv handling strips strings at NUL before
    ``_validate_app_name`` ever sees them, so ``parbaked new
    $'bad\\x00inj' --parent /tmp`` silently scaffolds ``/tmp/bad``. The
    CLI-side ``_validate_path_arg`` call inside ``new()`` runs against
    the post-strip value and never sees the NUL.

    Mirror the ``_argv_hint_leading_hyphen_name`` pattern: scan raw
    ``sys.argv`` before typer dispatches, apply the same #693 /
    ``tool_scaffold`` rules, and bail with exit 2 if either field
    contains a NUL byte / ASCII control char / surrogate codepoint /
    Cf|Cc category char. Same rejection text as
    ``_validate_path_arg`` for parity with the MCP envelope.
    """
    argv = sys.argv[1:]
    try:
        new_idx = argv.index("new")
    except ValueError:
        return
    rest = argv[new_idx + 1 :]
    # Honour ``--`` terminator — everything after is a positional.
    # We still want to validate the name positional (it can sit after
    # ``--``), but we should stop looking for ``--parent`` past the
    # terminator since downstream tokens are values, not flags.
    parent_value: str | None = None
    name_value: str | None = None
    saw_terminator = False
    i = 0
    while i < len(rest):
        tok = rest[i]
        if tok == "--" and not saw_terminator:
            saw_terminator = True
            i += 1
            continue
        if not saw_terminator and (tok == "--parent" or tok == "-p"):
            if i + 1 < len(rest):
                parent_value = rest[i + 1]
                i += 2
                continue
            i += 1
            continue
        if not saw_terminator and (tok.startswith("--parent=") or tok.startswith("-p=")):
            parent_value = tok.split("=", 1)[1]
            i += 1
            continue
        # Skip other recognised ``new`` flags so we don't mistake a
        # flag-token like ``--no-install`` for the positional name.
        if not saw_terminator and tok in {
            "--force",
            "-f",
            "--deploy",
            "--skip-onboarding",
            "--open",
            "--yes",
            "-y",
            "--no-install",
            "-h",
            "--help",
        }:
            i += 1
            continue
        # First non-flag token (or first token after ``--``) is the
        # positional ``name``.
        if name_value is None and (saw_terminator or not tok.startswith("-")):
            name_value = tok
            i += 1
            continue
        i += 1
    # Lazy import to avoid the circular-ish ``cli.main -> cmd_new ->
    # _argv_guards`` chain: ``_validate_path_arg`` lives in
    # ``cli.cmd_new`` and isn't loaded yet when this module is imported.
    from parbaked.cli.cmd_new import _validate_path_arg

    for field, value in (("name", name_value), ("--parent", parent_value)):
        if value is None:
            continue
        reason = _validate_path_arg(value, field)
        if reason is not None:
            # Honour ``--json`` (#748): emit the standard envelope on
            # stderr instead of the human ``✗`` line so ``parbaked new
            # $'bad\\x00inj' --json | jq`` parses cleanly. Same #538
            # contract the typer-dispatched verbs already honour.
            if _argv_has_json_flag():
                import json as _json

                print(_json.dumps({"ok": False, "error": reason}), file=sys.stderr)
            else:
                from parbaked.cli._console import error

                error(reason)
            sys.exit(2)
