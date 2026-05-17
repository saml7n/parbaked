"""Tests for `parbaked new` — project scaffolding.

The starter is a packaged directory of `.tpl` files that get renamed and
``{{APP_NAME}}``-substituted into the user's project. Tests here are
golden-file style: scaffold a project into a tmp dir, then assert the
critical files exist with the right names and content shape.
"""

from __future__ import annotations

from pathlib import Path

from typer.testing import CliRunner

from parbaked.cli.main import app as cli_app

runner = CliRunner()


def test_new_creates_expected_files(tmp_path: Path) -> None:
    result = runner.invoke(cli_app, ["new", "myapp", "--parent", str(tmp_path)])
    assert result.exit_code == 0, result.output
    proj = tmp_path / "myapp"
    # Files that get renamed (.tpl stripped or explicit rename in main.py).
    for name in (
        ".gitignore",
        ".dockerignore",
        ".env.example",
        "Dockerfile",
        "README.md",
        "fly.toml",
        "main.py",
        "parbaked.toml",
        "pyproject.toml",
    ):
        assert (proj / name).exists(), f"missing {name}"
    # The .tpl source files must NOT survive in the output.
    for tpl in ("gitignore.tpl", "dockerignore.tpl", "fly.toml.tpl"):
        assert not (proj / tpl).exists(), f"{tpl} should have been renamed"


def test_new_dockerignore_excludes_secrets_and_db(tmp_path: Path) -> None:
    """The .dockerignore is load-bearing: without it, `COPY . .` in the
    Dockerfile bakes `.parbaked.json` (JWT signing key) and `parbaked.db`
    (dev users) into the production image. Both are a real security
    footgun. Regress-protect the patterns explicitly."""
    result = runner.invoke(cli_app, ["new", "myapp", "--parent", str(tmp_path)])
    assert result.exit_code == 0, result.output
    body = (tmp_path / "myapp" / ".dockerignore").read_text()
    # Secrets / dev state — image leak risk.
    assert ".parbaked.json" in body
    assert "*.db" in body
    assert ".env" in body
    # Build bloat — adds ~90 MB to the context.
    assert ".venv/" in body
    # Python noise.
    assert "__pycache__/" in body
    # Don't recursively include Docker's own files.
    assert "Dockerfile" in body
    assert ".dockerignore" in body


def test_new_substitutes_app_name(tmp_path: Path) -> None:
    """{{APP_NAME}} placeholder gets replaced in templated files."""
    result = runner.invoke(cli_app, ["new", "coolapp", "--parent", str(tmp_path)])
    assert result.exit_code == 0, result.output
    fly_toml = (tmp_path / "coolapp" / "fly.toml").read_text()
    assert 'app = "coolapp"' in fly_toml
    # Placeholder should be fully resolved — no leftover {{...}} markers.
    assert "{{APP_NAME}}" not in fly_toml


def test_new_rejects_path_traversal_in_name(tmp_path: Path) -> None:
    """Project names with slashes / dots get rejected up front."""
    for bad in ("../escape", "with/slash", "with\\backslash", ".hidden"):
        result = runner.invoke(cli_app, ["new", bad, "--parent", str(tmp_path)])
        assert result.exit_code != 0, f"{bad!r} should be rejected"


def test_new_base_html_has_hidden_fallback(tmp_path: Path) -> None:
    """The starter's signup + dashboard templates rely on Tailwind's ``.hidden``
    utility to keep the post-submit success state and the pre-fetch "Loading…"
    state out of view until JS swaps them in. Tailwind ships via CDN — if the
    user is on a flaky network, behind a corporate proxy, or just experiencing
    FOUC, both states render *visibly stacked* until the CDN script loads.

    The fix is a 1-line inline fallback in base.html. This test prevents
    accidental removal of that fallback.
    """
    import re

    result = runner.invoke(cli_app, ["new", "myapp", "--parent", str(tmp_path)])
    assert result.exit_code == 0, result.output
    base = (tmp_path / "myapp" / "templates" / "base.html").read_text()
    # Match the actual <style>…</style> block, not just any `.hidden` mention —
    # an HTML comment that includes ".hidden" describing the fix would falsely
    # satisfy a plain substring search.
    style_match = re.search(
        r"<style[^>]*>([^<]*\.hidden[^<]*\{[^}]*display\s*:\s*none[^}]*\})",
        base,
        flags=re.IGNORECASE,
    )
    assert style_match, "expected an inline <style> block with a `.hidden{display:none}` rule"
    # Must come before the Tailwind script so it applies before the CDN
    # fetch resolves.
    tailwind_idx = base.find("cdn.tailwindcss.com")
    assert tailwind_idx >= 0, "expected the Tailwind CDN script to still be present"
    assert style_match.start() < tailwind_idx, (
        "the inline .hidden fallback must appear BEFORE the Tailwind CDN "
        "script so it applies during the time before the CDN script loads"
    )


def test_new_login_page_has_forgot_password_link(tmp_path: Path) -> None:
    """Recovery path (#85): the starter login form must link to a
    forgot-password page, the page must exist, and the route handler
    must be wired in main.py. parbaked's underlying
    /auth/forgot-password endpoint already works — this just makes it
    reachable from the rendered UI."""
    result = runner.invoke(cli_app, ["new", "myapp", "--parent", str(tmp_path)])
    assert result.exit_code == 0, result.output
    proj = tmp_path / "myapp"

    login = (proj / "templates" / "login.html").read_text()
    assert 'href="/forgot-password"' in login

    forgot = (proj / "templates" / "forgot_password.html")
    assert forgot.exists(), "missing forgot_password.html"
    body = forgot.read_text()
    # The form POSTs to the parbaked endpoint (always returns 202,
    # mirrors the no-enumeration stance on the page itself).
    assert "/auth/forgot-password" in body
    # "Check your inbox"-style success card lives on the same page
    # (so users see immediate confirmation without a separate route).
    assert 'id="sent"' in body

    main_py = (proj / "main.py").read_text()
    assert "/forgot-password" in main_py
    assert "forgot_password.html" in main_py


def test_new_base_html_has_auth_aware_nav(tmp_path: Path) -> None:
    """The base nav must NOT unconditionally render 'Sign up / Log in'
    when the user is already signed in (#87). The script picks
    ``#nav-anon`` vs ``#nav-auth`` off the ``parbaked_token`` localStorage
    key, and exposes a logout that clears it. Both fragments start
    hidden so neither flashes before the script runs."""
    result = runner.invoke(cli_app, ["new", "myapp", "--parent", str(tmp_path)])
    assert result.exit_code == 0, result.output
    base = (tmp_path / "myapp" / "templates" / "base.html").read_text()
    # Both nav fragments exist
    assert 'id="nav-anon"' in base
    assert 'id="nav-auth"' in base
    # Both start hidden so we never flash the wrong state
    assert 'id="nav-anon" class="hidden' in base
    assert 'id="nav-auth" class="hidden' in base
    # The script picks the right one off localStorage
    assert "parbaked_token" in base
    # Logout clears the token and reloads (so subsequent pages see anon nav)
    assert 'id="nav-logout"' in base
    assert "removeItem('parbaked_token')" in base
    # /auth/me runs to refresh the display name AND clear stale tokens
    assert "/auth/me" in base


def test_new_refuses_to_overwrite_without_force(tmp_path: Path) -> None:
    target = tmp_path / "myapp"
    target.mkdir()
    (target / "important.txt").write_text("don't lose me")
    result = runner.invoke(cli_app, ["new", "myapp", "--parent", str(tmp_path)])
    assert result.exit_code == 1
    assert (target / "important.txt").exists()


def test_new_overwrites_with_force(tmp_path: Path) -> None:
    target = tmp_path / "myapp"
    target.mkdir()
    (target / "stale.txt").write_text("old")
    result = runner.invoke(
        cli_app, ["new", "myapp", "--parent", str(tmp_path), "--force"]
    )
    assert result.exit_code == 0, result.output
    assert not (target / "stale.txt").exists()
    assert (target / "main.py").exists()
