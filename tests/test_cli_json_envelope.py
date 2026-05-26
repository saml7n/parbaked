"""Tests for #748 — argv-level CLI pre-typer helpers honour ``--json``.

Three helpers in ``parbaked.cli.main`` run BEFORE typer dispatch:

- :func:`parbaked.cli.main._argv_check_verbosity_mutex` (#401)
- :func:`parbaked.cli.main._argv_hint_leading_hyphen_name` (#393 part 3)
- :func:`parbaked.cli.main._argv_check_new_path_args` (#736)

Pre-#748 each emitted raw text on stderr regardless of ``--json``, so
``parbaked -q -v status --json`` printed a raw text line (then
``Error: ...`` for the mutex helper specifically) instead of the
standard ``{"ok": false, "error": "..."}`` envelope every
typer-dispatched verb already honours. Net effect: a consumer doing
``parbaked … --json | jq`` on these argv-pre-typer failure paths got
a JSONDecodeError on a raw-text line — directly contradicting the
#538 contract.

#942 follow-up: the mutex helper's text-mode body (NOT under
``--json``) was also aligned from the Click ``Error: ...`` shape to
the canonical ``✗ ...`` envelope every other argv-level guard already
emits. The JSON-mode body is unchanged from #748.

The fix: each helper detects ``--json`` in argv via the shared
:func:`parbaked.cli.main._argv_has_json_flag` and emits the envelope
on stderr instead of the human text. The existing exit code (2) and
stream (stderr) are unchanged — only the *body* on stderr differs
between the human and JSON surfaces.

These tests exercise each helper directly with monkeypatched
``sys.argv`` (mirroring the existing ``test_cli.py`` / ``test_cli_new.py``
test shape for these helpers) so the JSON-vs-text branch is pinned in
isolation from typer dispatch.
"""

from __future__ import annotations

import json
import sys as _sys

import pytest

# -------------------- #748 part 1: verbosity mutex --------------------


def test_verbosity_mutex_with_json_returns_envelope(monkeypatch, capsys) -> None:
    """``parbaked -q -v status --json`` exits 2 with a ``{"ok": false,
    "error": "..."}`` envelope on stderr, not the raw ``Error: ...``
    line (#748).

    Without the fix, ``_argv_check_verbosity_mutex`` writes
    ``Error: --quiet/-q and --verbose/-v are mutually exclusive.\\n``
    to stderr regardless of ``--json`` — a downstream
    ``parbaked -q -v status --json | jq`` consumer can't parse it.
    """
    from parbaked.cli import main as cli_main

    monkeypatch.setattr(
        _sys, "argv", ["parbaked", "-q", "-v", "status", "--json"]
    )
    with pytest.raises(SystemExit) as excinfo:
        cli_main._argv_check_verbosity_mutex()
    assert excinfo.value.code == 2

    err = capsys.readouterr().err.strip()
    # Envelope must be valid JSON, not a raw ``Error: ...`` line.
    payload = json.loads(err)
    assert payload["ok"] is False
    assert "mutually exclusive" in payload["error"]
    # The plain-text ``Error:`` prefix must NOT appear — the whole
    # point of the JSON branch is to suppress it.
    assert "Error:" not in err


def test_verbosity_mutex_long_flags_with_json_returns_envelope(
    monkeypatch, capsys
) -> None:
    """``parbaked --quiet --verbose --version --json`` also emits the
    envelope — long-flag combo + eager ``--version`` flag (#748)."""
    from parbaked.cli import main as cli_main

    monkeypatch.setattr(
        _sys,
        "argv",
        ["parbaked", "--quiet", "--verbose", "--version", "--json"],
    )
    with pytest.raises(SystemExit) as excinfo:
        cli_main._argv_check_verbosity_mutex()
    assert excinfo.value.code == 2

    err = capsys.readouterr().err.strip()
    payload = json.loads(err)
    assert payload == {
        "ok": False,
        "error": "--quiet/-q and --verbose/-v are mutually exclusive.",
    }


def test_verbosity_mutex_without_json_still_emits_text(
    monkeypatch, capsys
) -> None:
    """Sanity: the human-text path emits the canonical ``✗`` envelope
    on stderr — only the JSON-mode path is the alternate envelope (#942
    aligned the text-mode shape; #748 added the JSON branch).

    Pre-#942 the text-mode body was ``Error: --quiet/-q and --verbose/-v
    are mutually exclusive.`` (raw Click usage-error shape). #942
    wrapped this argv-level guard to use ``error()`` like every other
    argv-level guard already does, so the on-wire body now starts with
    ``✗``. The JSON-mode envelope shape is unchanged.
    """
    from parbaked.cli import main as cli_main

    monkeypatch.setattr(_sys, "argv", ["parbaked", "-q", "-v", "status"])
    with pytest.raises(SystemExit) as excinfo:
        cli_main._argv_check_verbosity_mutex()
    assert excinfo.value.code == 2

    err = capsys.readouterr().err
    # #942: canonical ``✗`` envelope, NOT the Click ``Error:`` shape.
    assert "✗" in err
    assert "Error:" not in err
    assert "mutually exclusive" in err
    # And the body is NOT JSON in text mode.
    with pytest.raises(json.JSONDecodeError):
        json.loads(err.strip())


# -------------------- #748 part 2: leading-hyphen hint --------------------


def test_leading_hyphen_hint_with_json_returns_envelope(
    monkeypatch, capsys
) -> None:
    """``parbaked new -bad --json`` exits 2 with the standard envelope
    on stderr instead of the human ``✗`` line (#748).

    Pre-#748, ``_argv_hint_leading_hyphen_name`` called the rich
    ``error()`` helper unconditionally — the agent consumer parsing
    stderr as JSON got an SGR-coloured ``✗ Project name must be …``
    line and a JSONDecodeError.
    """
    from parbaked.cli import main as cli_main

    monkeypatch.setattr(
        _sys, "argv", ["parbaked", "new", "-leading-hyphen", "--json"]
    )
    with pytest.raises(SystemExit) as excinfo:
        cli_main._argv_hint_leading_hyphen_name()
    assert excinfo.value.code == 2

    err = capsys.readouterr().err.strip()
    payload = json.loads(err)
    assert payload["ok"] is False
    # The rules-cite content must still be intact — only the envelope
    # shape changes between text and JSON modes.
    assert "-leading-hyphen" in payload["error"]
    assert "lowercase" in payload["error"].lower() or "letter" in payload["error"].lower()


def test_leading_hyphen_hint_without_json_still_emits_text(
    monkeypatch, capsys
) -> None:
    """Sanity: text-mode path is unchanged. ``parbaked new -bad`` still
    gets the human ``✗`` line — only ``--json`` triggers the envelope
    branch (#748).
    """
    from parbaked.cli import main as cli_main

    monkeypatch.setattr(
        _sys, "argv", ["parbaked", "new", "-leading-hyphen"]
    )
    with pytest.raises(SystemExit) as excinfo:
        cli_main._argv_hint_leading_hyphen_name()
    assert excinfo.value.code == 2

    captured = capsys.readouterr()
    body = captured.out + captured.err
    assert "-leading-hyphen" in body
    # Not a JSON envelope — the human path must produce un-parsable text.
    with pytest.raises(json.JSONDecodeError):
        json.loads(body.strip())


# -------------------- #748 part 3: argv path-arg check --------------------


def test_argv_path_arg_check_with_json_returns_envelope(
    monkeypatch, capsys
) -> None:
    """``parbaked new $'bad\\x00inj' --json`` exits 2 with the
    standard envelope on stderr instead of the human ``✗`` line
    (#748).

    Pre-#748, ``_argv_check_new_path_args`` always called ``error()``
    on the friendly-message branch — same JSONDecodeError problem on
    the agent side that the verbosity-mutex and leading-hyphen helpers
    had.
    """
    from parbaked.cli import main as cli_main

    monkeypatch.setattr(
        _sys,
        "argv",
        ["parbaked", "new", "bad\x00inj", "--parent", "/tmp", "--json"],
    )
    with pytest.raises(SystemExit) as excinfo:
        cli_main._argv_check_new_path_args()
    assert excinfo.value.code == 2

    err = capsys.readouterr().err.strip()
    payload = json.loads(err)
    assert payload["ok"] is False
    # Rejection reason must mention the field (``name``) so the agent
    # can branch on it — same content the text-mode ``error()`` line
    # would have shown.
    assert "name" in payload["error"].lower()


def test_argv_path_arg_check_nul_in_parent_with_json_returns_envelope(
    monkeypatch, capsys
) -> None:
    """NUL byte in ``--parent`` + ``--json`` also emits the envelope
    on stderr (#748)."""
    from parbaked.cli import main as cli_main

    monkeypatch.setattr(
        _sys,
        "argv",
        ["parbaked", "new", "ok", "--parent", "/tmp\x00bad", "--json"],
    )
    with pytest.raises(SystemExit) as excinfo:
        cli_main._argv_check_new_path_args()
    assert excinfo.value.code == 2

    err = capsys.readouterr().err.strip()
    payload = json.loads(err)
    assert payload["ok"] is False
    assert "--parent" in payload["error"] or "parent" in payload["error"].lower()


def test_argv_path_arg_check_without_json_still_emits_text(
    monkeypatch, capsys
) -> None:
    """Sanity: text-mode path is unchanged. ``parbaked new $'bad\\x00inj'``
    still gets the human ``✗`` line — only ``--json`` triggers the
    envelope branch (#748).
    """
    from parbaked.cli import main as cli_main

    monkeypatch.setattr(
        _sys,
        "argv",
        ["parbaked", "new", "bad\x00inj", "--parent", "/tmp"],
    )
    with pytest.raises(SystemExit) as excinfo:
        cli_main._argv_check_new_path_args()
    assert excinfo.value.code == 2

    captured = capsys.readouterr()
    body = captured.out + captured.err
    # Not JSON in text mode.
    with pytest.raises(json.JSONDecodeError):
        json.loads(body.strip())
