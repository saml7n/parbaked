"""Boot banner groups URLs by audience: Frontend vs Backend (#328).

Before #328 the banner mixed a "Sign up at: /auth/signup" row in with
the operator-only admin URL. ``/auth/signup`` is a POST JSON endpoint —
visiting it in a browser returns ``{"detail":"Method Not Allowed"}``.
An indie dev who reads the banner and clicks that URL gets a 405 in
their first 30 seconds, which is exactly the wrong first impression
parbaked wants to give.

The fix splits the URL rows into two visually-grouped sections so the
audience for each row is obvious:

- ``Frontend:`` — the consumer-mounted SPA at ``/``. Only shown when
  ``config.frontend`` is set (backend-only projects don't get an empty
  group).
- ``Backend:`` — operator-only surface (``/auth/admin``).

These tests pin the new shape so a future refactor that re-introduces
``/auth/signup`` as a "page" row fails loudly.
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


# -------------------- Frontend section --------------------


def test_banner_shows_frontend_section_when_frontend_configured(
    tmp_path: Path, capsys
) -> None:
    """``[frontend]`` block configured → banner surfaces a ``Frontend:``
    sub-header with an ``App:`` row pointing at ``/``. This is the
    URL an indie dev actually wants to click first (the SPA login/
    signup tablist), so it needs to be visually distinct from the
    admin URL."""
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
    out = capsys.readouterr().out
    assert "Frontend:" in out, (
        "Banner should render a 'Frontend:' section when config.frontend "
        "is set (#328)."
    )
    assert "App:" in out, (
        "Frontend section should include an 'App:' row pointing at /."
    )
    # The row points at /, NOT /auth/signup — that's the whole point of #328.
    assert "http://localhost:8000/" in out


def test_banner_omits_frontend_section_when_no_frontend_configured(
    tmp_path: Path, capsys
) -> None:
    """No ``[frontend]`` block → no ``Frontend:`` section, only
    ``Backend:`` (#328 acceptance: "When no frontend is mounted, the
    Frontend section is omitted, not shown empty")."""
    runtime.create_app(
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'pb.db'}",
        admin_password="testadmin",
        email=ConsoleEmail(buffer=StringIO()),
        banner=True,
    )
    out = capsys.readouterr().out
    assert "Frontend:" not in out, (
        "Banner should NOT render a 'Frontend:' section when "
        "config.frontend is None — empty group is just noise (#328)."
    )
    # Backend section still appears with its admin URL.
    assert "Backend:" in out
    assert "Admin UI:" in out
    assert "http://localhost:8000/auth/admin" in out


# -------------------- /auth/signup no longer surfaced --------------------


def test_banner_does_not_surface_auth_signup_as_a_page(
    tmp_path: Path, capsys
) -> None:
    """The whole reason #328 exists: ``/auth/signup`` is a POST JSON
    endpoint, not a page. The banner used to show ``Sign up at:
    http://localhost:8000/auth/signup`` which 405s in a browser. Pin
    the regression — that literal string must not be in the banner."""
    runtime.create_app(
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'pb.db'}",
        admin_password="testadmin",
        email=ConsoleEmail(buffer=StringIO()),
        banner=True,
    )
    out = capsys.readouterr().out
    assert "/auth/signup" not in out, (
        "Banner must not surface /auth/signup — it's a POST JSON "
        "endpoint, not a page (#328)."
    )
    assert "Sign up at:" not in out, (
        "The 'Sign up at:' label was the misleading row from #328 — "
        "it shouldn't exist anymore."
    )
