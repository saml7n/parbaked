"""Admin sign-in magic links are genuinely one-shot (#205).

Pre-fix (#180 papered over the docs only), the token was just a JWT
with audience + iat + exp and was replayable for the full 15-minute
TTL. This test module pins the actual one-shot contract:

- A second verify of the same token fails (the token is burned).
- Minting two tokens before any verify still burns both as soon as one
  is used (rotation invalidates peers).
- A token whose nonce was manually rotated under it fails.
- End-to-end: the URL printed by ``parbaked admin signin`` works once,
  then bounces every subsequent click.

If any of these regress, the docstring promise ("one-shot admin sign-in
magic link") has become a lie again — which is the whole bug class #205
was filed to retire.
"""

from __future__ import annotations

import os
import re
import tempfile
from collections.abc import Iterator
from io import StringIO
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlmodel import Session, create_engine

from parbaked import ParbakedConfig
from parbaked.app import Parbaked
from parbaked.auth.tokens import (
    InvalidAdminSigninToken,
    create_admin_signin_token,
    verify_admin_signin_token,
)
from parbaked.email import ConsoleEmail
from parbaked.migrations import apply_migrations


def _cfg() -> ParbakedConfig:
    return ParbakedConfig(
        admin_email="ops@example.com",
        app_url="http://testserver",
        jwt_secret="x" * 32,
        approval_token_secret="x" * 32,
    )


@pytest.fixture
def db_session() -> Iterator[Session]:
    """Fresh migrated DB scoped to a single test.

    Per-test isolation matters here — the nonce row mutates on every
    verify, and we want each test to start from a known-clean state.
    """
    with tempfile.TemporaryDirectory() as tmp:
        engine = create_engine(f"sqlite:///{Path(tmp) / 'pb.db'}")
        apply_migrations(engine)
        with Session(engine) as session:
            yield session


# -------------------- direct verify contract --------------------


def test_token_succeeds_once_then_fails_on_replay(db_session) -> None:
    """The defining contract of #205 — a token verifies on first use and
    the same token raises ``InvalidAdminSigninToken`` on second use.

    This is what "one-shot" means in the docstring; pre-fix the second
    call returned None just like the first.
    """
    cfg = _cfg()
    token = create_admin_signin_token(cfg, db_session)

    # First verify succeeds (no raise, no return value).
    verify_admin_signin_token(token, cfg, db_session)

    # Second verify of the same token must fail — the nonce was rotated.
    with pytest.raises(InvalidAdminSigninToken) as exc:
        verify_admin_signin_token(token, cfg, db_session)
    assert "already used" in str(exc.value) or "superseded" in str(exc.value)


def test_minting_two_tokens_then_verifying_one_invalidates_the_other(
    db_session,
) -> None:
    """Both tokens carry the same nonce (the one snapshotted at mint
    time). The first verify rotates that nonce, which kills its peers.

    Operator scenario: admin asks "email me a link", forgets, asks
    again. Both inbox messages carry working URLs. The first click
    burns BOTH — the second URL is now dead. That's the intentional
    knock-on consequence the issue called out as a feature.
    """
    cfg = _cfg()
    token_a = create_admin_signin_token(cfg, db_session)
    token_b = create_admin_signin_token(cfg, db_session)
    # The two tokens carry the same nonce claim because no verify has run
    # between mints. Whether the resulting JWT strings are byte-identical
    # depends on whole-second iat/exp resolution and isn't load-bearing
    # for the one-shot contract — what matters is that burning one burns
    # the other.

    # Verify A succeeds → rotates the nonce → B's embedded nonce is stale.
    verify_admin_signin_token(token_a, cfg, db_session)

    with pytest.raises(InvalidAdminSigninToken):
        verify_admin_signin_token(token_b, cfg, db_session)


def test_token_fails_after_external_nonce_rotation(db_session) -> None:
    """Manually rotating the row (simulating a concurrent verify that
    finished first) makes any outstanding token fail the compare-and-swap.

    This is what guarantees the rotation is the only thing the
    correctness story rests on — not anything ambient about request
    timing or session caching.
    """
    cfg = _cfg()
    token = create_admin_signin_token(cfg, db_session)

    # Pretend a concurrent path already rotated the nonce.
    db_session.exec(
        text(
            "UPDATE _parbaked_admin_signin_nonce "
            "SET nonce = 'externally-rotated-value' WHERE id = 1"
        )
    )
    db_session.commit()

    with pytest.raises(InvalidAdminSigninToken):
        verify_admin_signin_token(token, cfg, db_session)


def test_token_without_nonce_claim_is_rejected(db_session) -> None:
    """A pre-#205 token (or anything we minted that's missing the claim)
    must NOT pass verify — the absence of the claim defeats the entire
    one-shot mechanism, so the safe answer is to refuse it.

    Forge a JWT with the right audience / signature but no ``nonce``
    claim, confirm it bounces.
    """
    from datetime import UTC, datetime, timedelta

    import jwt

    cfg = _cfg()
    secret = cfg.effective_approval_secret()
    payload = {
        "sub": "admin",
        "aud": "parbaked-admin-signin",
        "iss": f"parbaked:{cfg.app_name}",
        "iat": datetime.now(UTC),
        "exp": datetime.now(UTC) + timedelta(minutes=15),
    }
    legacy_token = jwt.encode(payload, secret, algorithm="HS256")

    with pytest.raises(InvalidAdminSigninToken) as exc:
        verify_admin_signin_token(legacy_token, cfg, db_session)
    assert "nonce" in str(exc.value).lower()


# -------------------- end-to-end HTTP flow --------------------


@pytest.fixture
def email_mode_app(tmp_path: Path):
    """Email-mode parbaked instance with the in-memory ConsoleEmail buffer
    we'll scrape magic-link URLs out of.
    """
    buf = StringIO()
    config = _cfg()
    app = FastAPI()
    pb = Parbaked(
        app,
        config=config,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'pb.db'}",
        admin_password="not-used-in-email-mode",
        email=ConsoleEmail(buffer=buf),
        banner=False,
    )
    return TestClient(app), pb, buf


def _csrf(client: TestClient) -> str:
    return client.cookies["parbaked_admin_csrf"]


def _signin_url_from_buf(buf: StringIO) -> str:
    matches = re.findall(
        r"http://[^/]+/(auth/admin/signin/[A-Za-z0-9._-]+)", buf.getvalue()
    )
    assert matches, f"no admin signin URL in buffer:\n{buf.getvalue()}"
    return "/" + matches[-1]


def test_clicking_magic_link_twice_logs_in_once_and_bounces_the_second(
    email_mode_app,
) -> None:
    """End-to-end on the real HTTP route: the first GET sets the admin
    session cookie + 303s to the dashboard, the second GET on the same
    URL gets the 400 invalid-link page.

    This is the user-facing manifestation of the bug. Pre-fix both
    clicks landed in the dashboard.
    """
    client, _, buf = email_mode_app
    client.get("/auth/admin/login")  # plant CSRF cookie
    r = client.post(
        "/auth/admin/login",
        data={"email": "ops@example.com", "_csrf": _csrf(client)},
        follow_redirects=False,
    )
    assert r.status_code == 200

    signin_url = _signin_url_from_buf(buf)

    # First click: simulate a fresh browser (no prior cookies) — this is
    # how real users click the email link, possibly on a different
    # device than the one they typed the address on.
    first = TestClient(client.app)
    r1 = first.get(signin_url, follow_redirects=False)
    assert r1.status_code == 303
    assert r1.headers["location"] == "/auth/admin"
    assert "parbaked_admin_session" in first.cookies

    # Second click on the SAME URL — must bounce.
    second = TestClient(client.app)
    r2 = second.get(signin_url, follow_redirects=False)
    assert r2.status_code == 400
    assert "parbaked_admin_session" not in second.cookies
    # The user-facing error should mention the link is invalid/expired —
    # we don't leak that we know specifically why (used vs forged).
    assert "invalid" in r2.text.lower() or "expired" in r2.text.lower()


def test_admin_signin_cli_url_is_one_shot(tmp_path: Path, monkeypatch) -> None:
    """``parbaked admin signin`` mints a URL that works on the FIRST click
    and bounces on every subsequent one. The CLI flow shares the nonce
    table with the running app, so the rotation cuts across both
    surfaces — exactly the property an operator wants from a break-
    glass tool: it doesn't leave a lingering credential after use.
    """
    from typer.testing import CliRunner

    from parbaked.cli.main import app as cli_app

    monkeypatch.chdir(tmp_path)
    # Stub ``parbaked.toml`` so the #501 project-context guard on
    # ``admin signin`` doesn't refuse the invocation.
    (tmp_path / "parbaked.toml").write_text('app_name = "x"\n')
    for k in list(os.environ):
        if k.startswith("PARBAKED_"):
            monkeypatch.delenv(k, raising=False)

    # Boot a real parbaked instance against the same DB the CLI will
    # use — that's how the verify side resolves the same nonce row.
    config = _cfg()
    app = FastAPI()
    Parbaked(
        app,
        config=config,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'pb.db'}",
        admin_password="x",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )

    # The CLI reads env vars via ``load_config()``.
    monkeypatch.setenv("PARBAKED_DATABASE_URL", f"sqlite:///{tmp_path / 'pb.db'}")
    monkeypatch.setenv("PARBAKED_JWT_SECRET", "x" * 32)
    monkeypatch.setenv("PARBAKED_APPROVAL_TOKEN_SECRET", "x" * 32)
    monkeypatch.setenv("PARBAKED_APP_URL", "http://testserver")
    monkeypatch.setenv("PARBAKED_ADMIN_EMAIL", "ops@example.com")

    runner = CliRunner()
    result = runner.invoke(cli_app, ["admin", "signin"])
    assert result.exit_code == 0, result.output
    url_match = re.search(
        r"http://[^/]+/auth/admin/signin/[A-Za-z0-9._-]+", result.output
    )
    assert url_match is not None, f"no URL printed:\n{result.output}"
    signin_path = "/" + url_match.group(0).split("://", 1)[1].split("/", 1)[1]

    # First hit: drops the cookie and 303s to /auth/admin.
    client = TestClient(app)
    r = client.get(signin_path, follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == "/auth/admin"

    # Second hit on the same URL (fresh client so we're testing the
    # token itself, not whether the session cookie alone gets us in).
    fresh = TestClient(app)
    r2 = fresh.get(signin_path, follow_redirects=False)
    assert r2.status_code == 400
    assert "parbaked_admin_session" not in fresh.cookies
