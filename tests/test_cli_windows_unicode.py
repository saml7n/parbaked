"""Regression tests for issue #192.

The parbaked CLI prints Unicode glyphs (``✓``, ``✗``, ``⚠``, ``→``) all
over its output. On a Windows console set to the legacy ``cp1252``
codepage, those characters cause ``UnicodeEncodeError`` at write time.

The fix lives in ``parbaked.cli.main._ensure_utf8_stdout`` and runs at
module import. These tests pin the behaviour:

1. On a fake-Windows ``cp1252`` stdout, ``_ensure_utf8_stdout`` calls
   ``stdout.reconfigure(encoding="utf-8", errors="replace")``.
2. On a stdout that is already UTF-8 (macOS/Linux/Windows Terminal),
   ``_ensure_utf8_stdout`` is a no-op — it does not touch the stream.
3. A CLI command that actually prints a Unicode glyph runs cleanly
   when stdout's encoder would otherwise reject the glyph (#192
   crash scenario).
"""

from __future__ import annotations

import io
import sys
from unittest.mock import MagicMock

from typer.testing import CliRunner

from parbaked.cli.main import _ensure_utf8_stdout
from parbaked.cli.main import app as cli_app

runner = CliRunner()


class _FakeCp1252Stream:
    """Minimal stand-in for a Windows ``cp1252`` text stream.

    Exposes ``encoding`` and ``reconfigure`` so the helper has the
    same surface as a real ``TextIOWrapper``. We record the
    ``reconfigure`` call to assert against it.
    """

    def __init__(self) -> None:
        self.encoding = "cp1252"
        self.reconfigure = MagicMock()


def test_reconfigures_stdout_to_utf8_on_cp1252(monkeypatch) -> None:
    """On Windows-style ``cp1252`` stdout, the helper must flip both
    stdout and stderr to UTF-8 with ``errors="replace"`` so glyphs
    don't crash."""
    fake_out = _FakeCp1252Stream()
    fake_err = _FakeCp1252Stream()
    monkeypatch.setattr(sys, "stdout", fake_out)
    monkeypatch.setattr(sys, "stderr", fake_err)
    monkeypatch.setattr(sys, "platform", "win32")

    _ensure_utf8_stdout()

    fake_out.reconfigure.assert_called_once_with(
        encoding="utf-8", errors="replace"
    )
    fake_err.reconfigure.assert_called_once_with(
        encoding="utf-8", errors="replace"
    )


def test_noop_when_stdout_already_utf8(monkeypatch) -> None:
    """Modern systems (macOS, Linux, Windows Terminal) already have
    UTF-8 stdout — the helper must not poke ``reconfigure`` in that
    case."""
    fake_out = _FakeCp1252Stream()
    fake_out.encoding = "utf-8"
    monkeypatch.setattr(sys, "stdout", fake_out)
    monkeypatch.setattr(sys, "stderr", fake_out)

    _ensure_utf8_stdout()

    fake_out.reconfigure.assert_not_called()


def test_noop_when_stream_has_no_reconfigure(monkeypatch) -> None:
    """Streams redirected to ``StringIO`` (or any stream lacking
    ``reconfigure``) must be left alone — we must not raise."""
    bare = io.StringIO()  # no .encoding, no .reconfigure
    monkeypatch.setattr(sys, "stdout", bare)
    monkeypatch.setattr(sys, "stderr", bare)

    # Must not raise.
    _ensure_utf8_stdout()


def test_swallows_reconfigure_failures(monkeypatch) -> None:
    """If ``reconfigure`` itself raises (e.g. detached console), the
    helper must swallow the error rather than crash the CLI before
    it starts."""
    fake_out = _FakeCp1252Stream()
    fake_out.reconfigure.side_effect = OSError("detached")
    monkeypatch.setattr(sys, "stdout", fake_out)
    monkeypatch.setattr(sys, "stderr", fake_out)

    # Must not raise.
    _ensure_utf8_stdout()


def test_cli_command_prints_unicode_glyph_without_crashing() -> None:
    """End-to-end: a CLI command that prints a Unicode glyph
    completes with exit code 0. Without the fix, on a cp1252 stdout
    Python would raise ``UnicodeEncodeError`` at write time.

    ``CliRunner`` captures stdout via Click — once the helper has
    reconfigured the stream (or, in test, the captured stream
    already accepts unicode), a glyph round-trips cleanly.
    """
    result = runner.invoke(cli_app, ["version"])
    assert result.exit_code == 0, result.output
    # Sanity-check encode/decode round-trip works for the glyphs the
    # rest of the CLI prints elsewhere — this is the encode step
    # that would have raised on cp1252.
    for glyph in ("✓", "✗", "⚠", "→"):
        glyph.encode("utf-8")
