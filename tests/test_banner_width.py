"""Banner width sanity — long app URLs (custom domains) must not break
the box border.

#206 item 2: ``_print_banner`` previously used a fixed inner width of
64, so a long ``PARBAKED_APP_URL`` overflowed the right edge of the
border. ``.ljust(width)`` is a no-op when the content already exceeds
the target, which left the trailing ``║`` floating in mid-content.

The fix sizes the box to the longest content row (with 64 as the
historical floor). These tests check the box stays a clean rectangle
regardless of how long the URL is — including the ``Frontend:`` /
``Backend:`` sub-headers added in #328 (a blank spacer row separates
the two groups; the width calculation must still cover the longest
member row, not the spacer).
"""

from __future__ import annotations

from io import StringIO
from pathlib import Path

import pytest

from parbaked import ParbakedConfig, runtime
from parbaked.config import FrontendConfig
from parbaked.email import ConsoleEmail


@pytest.fixture(autouse=True)
def _isolated(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    runtime._reset_for_tests()
    yield
    runtime._reset_for_tests()


def _banner_lines(out: str) -> list[str]:
    """Extract just the boxed banner block from captured stdout."""
    lines = out.splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith("╔"))
    end = next(i for i, line in enumerate(lines) if line.startswith("╚"))
    return lines[start : end + 1]


def test_banner_box_is_rectangular_with_default_url(tmp_path: Path, capsys) -> None:
    runtime.create_app(
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'pb.db'}",
        admin_password="testadmin",
        email=ConsoleEmail(buffer=StringIO()),
        banner=True,
    )
    box = _banner_lines(capsys.readouterr().out)
    widths = {len(line) for line in box}
    assert len(widths) == 1, f"banner box is jagged: {widths=}"


def test_banner_box_is_rectangular_with_long_custom_domain(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    monkeypatch.setenv(
        "PARBAKED_APP_URL",
        "https://very-long-startup-name-that-overflows-the-default.example.com",
    )
    runtime.create_app(
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'pb.db'}",
        admin_password="testadmin",
        email=ConsoleEmail(buffer=StringIO()),
        banner=True,
    )
    out = capsys.readouterr().out
    box = _banner_lines(out)
    widths = {len(line) for line in box}
    assert len(widths) == 1, (
        f"banner box is jagged with long URL: {widths=}\n" + "\n".join(box)
    )
    # The long URL must still be present and intact (no silent truncation).
    assert (
        "https://very-long-startup-name-that-overflows-the-default.example.com"
        in out
    )


def test_banner_box_is_rectangular_with_frontend_section(
    tmp_path: Path, capsys
) -> None:
    """Frontend-mounted projects render an extra ``Frontend:`` section
    above ``Backend:`` (#328). The sub-headers + blank spacer row must
    not break the box border — same width invariant as the no-frontend
    case."""
    web = tmp_path / "web"
    web.mkdir()
    (web / "index.html").write_text("<h1>spa</h1>")
    cfg = ParbakedConfig(
        app_name="x", frontend=FrontendConfig(source_dir=str(web))
    )
    runtime.create_app(
        config=cfg,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'pb.db'}",
        admin_password="testadmin",
        email=ConsoleEmail(buffer=StringIO()),
        banner=True,
    )
    box = _banner_lines(capsys.readouterr().out)
    widths = {len(line) for line in box}
    assert len(widths) == 1, (
        f"banner box is jagged with Frontend section: {widths=}\n"
        + "\n".join(box)
    )
