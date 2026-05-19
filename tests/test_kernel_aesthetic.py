"""Regression tests for the kernel-rendered HTML visual contract (#294).

The kernel renders three full HTML pages that a user actually sees in
their browser after clicking a magic link:

- ``GET /auth/reset/{token}`` — the password-reset form.
- ``GET /auth/approve/{token}`` / ``GET /auth/verify/{token}`` — the
  admin-approve confirmation page and the email-verified confirmation
  page (both go through ``_ok_page`` / ``_err_page``).
- ``GET /auth/admin/login`` — the admin sign-in form.

All three used to drift from the starter ``web/index.html`` aesthetic
(different font, different max-width, different ``.err`` red). #294
hoisted the shared tokens — ``system-ui, -apple-system, sans-serif``
font, ``#111`` body text, ``#b00`` error red, ``#111`` button — into
``_form_css.py`` and the inline ``_PAGE_SHELL`` literal. This file
guards that alignment so a future tweak to either side doesn't
silently re-introduce the visual seam.

The assertions are deliberately narrow: we check the exact font stack
the starter ships with, the exact ``.err`` colour, and the button
``background: #111`` rule. We don't snapshot the whole CSS — that
would catch every cosmetic change and the test would just become a
goldenfile shadow of the source.
"""

from __future__ import annotations

import re
from io import StringIO
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from parbaked import ParbakedConfig
from parbaked.app import Parbaked
from parbaked.email import ConsoleEmail
from tests._admin_helpers import admin_force_session, admin_post

# Tokens the starter ``web/index.html`` ships with. Sourced from the
# template itself, NOT redeclared in code — if the starter ever changes
# its palette we want this list to track the change, not be a parallel
# definition the two can drift between.
_STARTER_HTML = (
    Path(__file__).resolve().parents[1]
    / "src"
    / "parbaked"
    / "cli"
    / "templates"
    / "starter"
    / "web"
    / "index.html"
).read_text()


def _starter_token(pattern: str) -> str:
    """Pull a single CSS value out of the starter HTML by regex.

    The tests below derive the expected font / colour / button tokens
    from the starter at runtime so they don't go stale if the starter
    is restyled — the contract is "kernel matches starter", not
    "kernel matches this hard-coded string". ``pattern`` must capture
    one group.
    """
    m = re.search(pattern, _STARTER_HTML)
    assert m, f"starter index.html did not match {pattern!r}"
    return m.group(1).strip()


# Starter tokens we expect the kernel HTML to mirror. Computed once so
# the per-test assertions read top-to-bottom.
_STARTER_FONT_STACK = _starter_token(r"font-family:\s*([^;]+);")
_STARTER_BODY_COLOR = _starter_token(r"body\s*\{[^}]*color:\s*(#[0-9a-fA-F]+)")
_STARTER_ERR_COLOR = _starter_token(r"\.err\s*\{\s*color:\s*(#[0-9a-fA-F]+)")
_STARTER_BUTTON_BG = _starter_token(r"button\s*\{[^}]*background:\s*(#[0-9a-fA-F]+)")
_STARTER_BUTTON_FG = _starter_token(r"button\s*\{[^}]*color:\s*(\w+)")


# ----- fixtures ---------------------------------------------------------


@pytest.fixture
def setup(tmp_path: Path):
    """A real :class:`Parbaked` app in email mode so we can exercise all
    three kernel surfaces (reset form, admin confirmation, admin login)
    from a single fixture. ``admin_email`` is set → admin auth runs the
    magic-link / email-mode path, but tests that need a session just
    call :func:`admin_force_session` to skip the round-trip.
    """
    buf = StringIO()
    config = ParbakedConfig(
        admin_email="admin@example.com",
        app_url="http://testserver",
        jwt_secret="x" * 32,
        approval_token_secret="x" * 32,
    )
    app = FastAPI()
    pb = Parbaked(
        app,
        config=config,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'test.db'}",
        admin_password="testadmin",
        email=ConsoleEmail(buffer=buf),
        banner=False,
    )
    return TestClient(app), buf, pb


def _signup_and_approve(
    client: TestClient, buf: StringIO, pb, email: str, password: str
) -> str:
    """Signup → verify → admin-approve. Returns the user's id.

    Lifted verbatim from ``tests.test_password_reset`` so this file
    can stand alone — copying eight lines is cheaper than the
    cross-test-file import coupling.
    """
    r = client.post(
        "/auth/signup",
        json={"email": email, "name": "U", "password": password},
    )
    user_id = r.json()["user_id"]
    verify_url = re.search(r"http://[^/]+/(auth/verify/\S+)", buf.getvalue()).group(1)
    client.get("/" + verify_url)
    admin_force_session(client, pb.config)
    admin_post(client, f"/auth/admin/{user_id}/approve")
    return user_id


# ----- reset form (GET /auth/reset/{token}) ----------------------------


def test_reset_form_uses_starter_font_stack(setup) -> None:
    """The reset form is the most prominent kernel page — a user only
    sees it after clicking a magic link in their inbox. Its font
    stack must match the starter so the handoff back to the app is
    seamless (#294).
    """
    client, buf, pb = setup
    _signup_and_approve(client, buf, pb, "u@example.com", "originalpassword")
    buf.truncate(0)
    buf.seek(0)
    client.post("/auth/forgot-password", json={"email": "u@example.com"})
    matches = re.findall(
        r"http://[^/]+/(auth/reset/[A-Za-z0-9._-]+)", buf.getvalue()
    )
    r = client.get("/" + matches[-1])
    assert r.status_code == 200
    # The exact font-family declaration from the starter.
    assert f"font-family: {_STARTER_FONT_STACK}" in r.text, (
        f"reset form font stack diverged from starter ({_STARTER_FONT_STACK!r})"
    )
    # Sanity: ``system-ui`` is the very first family — guards against a
    # future refactor that keeps the literal but reorders.
    assert "system-ui" in r.text


def test_reset_form_uses_starter_button_style(setup) -> None:
    """Button: ``background: #111; color: white;`` — same as starter."""
    client, buf, pb = setup
    _signup_and_approve(client, buf, pb, "u@example.com", "originalpassword")
    buf.truncate(0)
    buf.seek(0)
    client.post("/auth/forgot-password", json={"email": "u@example.com"})
    matches = re.findall(
        r"http://[^/]+/(auth/reset/[A-Za-z0-9._-]+)", buf.getvalue()
    )
    r = client.get("/" + matches[-1])
    assert r.status_code == 200
    assert f"background: {_STARTER_BUTTON_BG}" in r.text
    assert f"color: {_STARTER_BUTTON_FG}" in r.text


def test_reset_form_uses_starter_err_color(setup) -> None:
    """``.err`` red must match the starter (``#b00``) so a mismatched
    password message on the reset form looks like the same kind of
    error the starter shows on a bad login attempt (#294).
    """
    client, buf, pb = setup
    _signup_and_approve(client, buf, pb, "u@example.com", "originalpassword")
    buf.truncate(0)
    buf.seek(0)
    client.post("/auth/forgot-password", json={"email": "u@example.com"})
    matches = re.findall(
        r"http://[^/]+/(auth/reset/[A-Za-z0-9._-]+)", buf.getvalue()
    )
    r = client.get("/" + matches[-1])
    assert r.status_code == 200
    # ``.err { color: #b00; ... }`` somewhere in the inline <style>.
    assert re.search(
        rf"\.err\s*\{{\s*color:\s*{re.escape(_STARTER_ERR_COLOR)}",
        r.text,
    ), f"reset form .err colour drifted from starter ({_STARTER_ERR_COLOR!r})"


def test_reset_form_uses_starter_body_color(setup) -> None:
    """Body text must read ``color: #111`` to match the starter."""
    client, buf, pb = setup
    _signup_and_approve(client, buf, pb, "u@example.com", "originalpassword")
    buf.truncate(0)
    buf.seek(0)
    client.post("/auth/forgot-password", json={"email": "u@example.com"})
    matches = re.findall(
        r"http://[^/]+/(auth/reset/[A-Za-z0-9._-]+)", buf.getvalue()
    )
    r = client.get("/" + matches[-1])
    assert r.status_code == 200
    assert f"color: {_STARTER_BODY_COLOR}" in r.text


# ----- admin-approve confirmation page ---------------------------------


def test_admin_approve_confirmation_uses_starter_font_stack(setup) -> None:
    """``_PAGE_SHELL`` (admin-approve + email-verified confirmation
    pages) used to ship its own font stack. After #294 it must match
    the starter so a click on the approve magic-link in the admin's
    inbox lands on a page that visually belongs to the same product.
    """
    client, buf, pb = setup
    # Create a pending user and lift the approve URL straight out of
    # the email buffer. The admin click is just a GET — no session
    # needed for the confirmation page itself.
    client.post(
        "/auth/signup",
        json={
            "email": "u@example.com",
            "name": "U",
            "password": "longenoughpassword",
        },
    )
    verify_url = re.search(
        r"http://[^/]+/(auth/verify/\S+)", buf.getvalue()
    ).group(1)
    client.get("/" + verify_url)
    approve_url = re.search(
        r"http://[^/]+/(auth/approve/[A-Za-z0-9._-]+)", buf.getvalue()
    ).group(1)
    r = client.get("/" + approve_url)
    assert r.status_code == 200
    assert "Approved" in r.text  # sanity check we hit the success branch
    assert f"font-family: {_STARTER_FONT_STACK}" in r.text
    assert "system-ui" in r.text


def test_verify_email_confirmation_uses_starter_font_stack(client, email_buffer) -> None:
    """The other ``_PAGE_SHELL`` surface: ``Email verified`` page after
    a fresh user clicks the verify link.
    """
    client.post(
        "/auth/signup",
        json={
            "email": "alice@example.com",
            "name": "Alice",
            "password": "correcthorsebatterystaple",
        },
    )
    body = email_buffer.getvalue()
    verify_url = re.search(r"http://[^/]+(/auth/verify/\S+)", body).group(1)
    r = client.get(verify_url)
    assert r.status_code == 200
    assert "Email verified" in r.text
    assert f"font-family: {_STARTER_FONT_STACK}" in r.text


def test_error_page_uses_starter_font_stack(client) -> None:
    """``_err_page`` (bad-token landing) must also carry the shared
    font stack. This is the page a user lands on if their reset link
    has expired — first impression of the product after a frustrating
    click should still feel like the same product.
    """
    r = client.get("/auth/reset/not-a-real-token")
    assert r.status_code == 400
    assert "Link invalid or expired" in r.text
    assert f"font-family: {_STARTER_FONT_STACK}" in r.text


# ----- admin login form ------------------------------------------------


def test_admin_login_form_uses_starter_font_stack(setup) -> None:
    """The admin login form shares ``_FORM_CSS`` with the reset form
    after #188, so harmonising one harmonises the other. Lock that in.
    """
    client, _, _ = setup
    r = client.get("/auth/admin/login")
    assert r.status_code == 200
    assert f"font-family: {_STARTER_FONT_STACK}" in r.text
    assert "system-ui" in r.text


def test_admin_login_form_uses_starter_button_style(setup) -> None:
    client, _, _ = setup
    r = client.get("/auth/admin/login")
    assert r.status_code == 200
    assert f"background: {_STARTER_BUTTON_BG}" in r.text
    assert f"color: {_STARTER_BUTTON_FG}" in r.text


# ----- no-duplication contract -----------------------------------------


def test_form_css_is_imported_not_duplicated() -> None:
    """``_FORM_CSS`` must be referenced by both ``admin.py`` and
    ``auth/router.py`` — never inlined. The whole point of #188 / #294
    is that one definition feeds every form-shell page. A future
    refactor that copy-pastes the CSS back into either module would
    silently let drift creep in again.
    """
    from parbaked import _form_css, admin
    from parbaked.auth import router

    # Both kernel modules import the shared constant.
    assert admin._FORM_CSS is _form_css._FORM_CSS
    assert router._FORM_CSS is _form_css._FORM_CSS
