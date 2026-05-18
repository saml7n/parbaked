"""The starter ``web/index.html`` pending-state copy must not leak
dev-server jargon or admin paths to end users.

Both leaks were live on the v1.3.0a2 deployment of ``notepad`` during
the v1.3 dogfood pass — a real fly URL telling users to "check the
dev server output" and pointing them at ``/auth/admin``. This pins
the corrected copy so future template tweaks don't regress.
"""

from __future__ import annotations

from pathlib import Path

from typer.testing import CliRunner

from parbaked.cli.main import app as cli_app

runner = CliRunner()


def test_pending_state_copy_has_no_dev_jargon(tmp_path: Path) -> None:
    result = runner.invoke(
        cli_app, ["new", "myapp", "--parent", str(tmp_path), "--no-install"]
    )
    assert result.exit_code == 0, result.output
    body = (tmp_path / "myapp" / "web" / "index.html").read_text()

    # The id="pending" block is the user-facing post-signup message.
    # Extract just that block so we don't false-positive on unrelated
    # template content (e.g. an admin link inside <script>).
    start = body.index('id="pending"')
    end = body.index("</div>", start)
    pending = body[start:end]

    assert "dev server" not in pending.lower(), pending
    assert "verify link" not in pending.lower(), pending
    assert "/auth/admin" not in pending, pending
    # Positive: we say something meaningful instead.
    assert "pending approval" in pending.lower(), pending


def test_starter_html_has_autocomplete_hints(tmp_path: Path) -> None:
    """Each form input must carry the standard ``autocomplete=`` hint so
    1Password / Bitwarden / Apple Keychain and the browser's own
    "save password?" prompt fire reliably (#225).

    Without these hints password managers silently miss the signup save
    prompt and don't auto-fill on login — a paper cut that makes the
    starter feel broken even though every API contract is fine.
    """
    result = runner.invoke(
        cli_app, ["new", "myapp", "--parent", str(tmp_path), "--no-install"]
    )
    assert result.exit_code == 0, result.output
    body = (tmp_path / "myapp" / "web" / "index.html").read_text()

    # Slice out each form block so we can assert the right hint lands on
    # the right field — a stray `autocomplete="email"` somewhere in the
    # document shouldn't satisfy the "signup email" assertion.
    def _form(form_id: str) -> str:
        start = body.index(f'id="{form_id}"')
        end = body.index("</form>", start)
        return body[start:end]

    signup = _form("signup-form")
    # Name field — "name" is the standard token.
    assert 'autocomplete="name"' in signup, signup
    # Email + new-password are the two that password managers absolutely
    # need to offer "save this credential?".
    assert 'autocomplete="email"' in signup, signup
    assert 'autocomplete="new-password"' in signup, signup

    login = _form("login-form")
    # Login email uses ``autocomplete="username"`` per the WHATWG spec —
    # even when the field is type="email" — because password managers
    # key off "username" to bind it to the password field.
    assert 'autocomplete="username"' in login, login
    assert 'autocomplete="current-password"' in login, login


def test_starter_html_includes_forgot_password_link(tmp_path: Path) -> None:
    """A vibe-coder who forgets their password needs a recovery affordance
    in the starter UI. parbaked's auth router already exposes
    ``POST /auth/forgot-password`` — the HTML must surface it (#171).
    """
    result = runner.invoke(
        cli_app, ["new", "myapp", "--parent", str(tmp_path), "--no-install"]
    )
    assert result.exit_code == 0, result.output
    body = (tmp_path / "myapp" / "web" / "index.html").read_text()

    # Visible "Forgot password?" affordance somewhere in the document.
    lower = body.lower()
    assert "forgot password" in lower, body

    # And it has to actually wire up the endpoint, not just say the words.
    # Either a form action or a fetch() call hitting /auth/forgot-password.
    assert "/auth/forgot-password" in body, body


def test_starter_html_has_jwt_localstorage_note(tmp_path: Path) -> None:
    """The starter stores the session JWT in ``localStorage`` for vanilla-JS
    simplicity — but that's XSS-stealable. The HTML must document the
    trade-off so a vibe-coder making higher-stakes choices later has
    informed consent (#171).
    """
    result = runner.invoke(
        cli_app, ["new", "myapp", "--parent", str(tmp_path), "--no-install"]
    )
    assert result.exit_code == 0, result.output
    body = (tmp_path / "myapp" / "web" / "index.html").read_text()

    lower = body.lower()
    # One of these terms must appear so the warning isn't a vague aside.
    assert "xss-stealable" in lower or "httponly" in lower, body
