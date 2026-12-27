"""Admin dashboard + login form tests."""

from __future__ import annotations

import logging
import re
import shutil
import subprocess
from datetime import UTC, datetime
from io import StringIO
from pathlib import Path
from uuid import UUID

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from parbaked import queue
from parbaked.admin import _render_job_row
from parbaked.app import Parbaked
from parbaked.auth.models import User, UserStatus
from parbaked.email import ConsoleEmail
from parbaked.logging import audit_logger
from parbaked.queue import JobRecord
from tests._admin_helpers import admin_login, admin_post


@pytest.fixture
def setup(tmp_path: Path):
    from parbaked import ParbakedConfig

    # No-email mode (Path A in #130): admin_email unset, login form is the
    # shared-password form. Most tests in this module exercise the
    # password-login + dashboard flow. The one test that needs the verify
    # step (test_admin_dashboard_hides_unverified_users) uses its own
    # email-mode fixture below.
    config = ParbakedConfig()
    app = FastAPI()
    pb = Parbaked(
        app,
        config=config,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'test.db'}",
        admin_password="testadminpass",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )
    return TestClient(app), pb


@pytest.fixture
def setup_email_mode(tmp_path: Path):
    """Email-mode variant of :func:`setup` for tests that need
    ``email_enabled=True`` (and therefore the verify step to exist).
    Uses :func:`admin_force_session` to plant the session cookie since
    the login form in email mode sends a magic link rather than
    accepting a password.
    """
    from parbaked import ParbakedConfig

    config = ParbakedConfig(admin_email="admin@example.com")
    app = FastAPI()
    pb = Parbaked(
        app,
        config=config,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'test.db'}",
        admin_password="testadminpass",
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )
    return TestClient(app), pb


def _sign_in(client: TestClient, password: str = "testadminpass") -> None:
    """Convenience: log in so subsequent requests have the session cookie."""
    r = admin_login(client, password)
    assert r.status_code == 303
    assert "parbaked_admin_session" in client.cookies


# -------------------- login form --------------------


def test_login_form_renders(setup) -> None:
    client, _ = setup
    r = client.get("/auth/admin/login")
    assert r.status_code == 200
    assert 'name="password"' in r.text
    assert "<form" in r.text
    assert "parbaked admin" in r.text


def test_login_form_label_has_for_attribute(setup) -> None:
    """The password label must point at the input's id so tapping the
    label focuses the input on mobile (#241). Implicit association
    breaks in some assistive-tech stacks, so the explicit for= is the
    only safe bet.
    """
    client, _ = setup
    r = client.get("/auth/admin/login")
    assert r.status_code == 200
    # The input we're labeling: id="password" + name="password".
    assert 'id="password"' in r.text, r.text
    # And the label that points at it.
    assert '<label for="password">' in r.text, r.text


def test_email_mode_login_form_label_has_for_attribute(setup_email_mode) -> None:
    """Same expectation, email-mode variant: the email field's label
    must carry for="email" (#241). Email mode and password mode share a
    single ``_LOGIN_FORM_HTML`` template, so this protects against a
    future refactor that splits them and drops the attribute on one
    side.
    """
    client, _ = setup_email_mode
    r = client.get("/auth/admin/login")
    assert r.status_code == 200
    assert 'id="email"' in r.text, r.text
    assert '<label for="email">' in r.text, r.text


def test_login_with_correct_password_sets_cookie_and_redirects(setup) -> None:
    client, _ = setup
    r = admin_login(client, "testadminpass")
    assert r.status_code == 303
    assert r.headers["location"] == "/auth/admin"
    # Cookie set, HttpOnly
    set_cookie = r.headers.get("set-cookie", "")
    assert "parbaked_admin_session=" in set_cookie
    assert "HttpOnly" in set_cookie


def test_login_with_wrong_password_returns_form_with_error(setup) -> None:
    client, _ = setup
    r = admin_login(client, "wrong")
    assert r.status_code == 401
    assert "Incorrect password" in r.text
    # No session cookie issued
    assert "parbaked_admin_session" not in r.headers.get("set-cookie", "")


def test_logout_clears_cookie(setup) -> None:
    client, _ = setup
    _sign_in(client)
    r = admin_post(client, "/auth/admin/logout")
    assert r.status_code == 303
    assert r.headers["location"] == "/auth/admin/login"


# -------------------- dashboard access control --------------------


def test_dashboard_without_cookie_redirects_to_login(setup) -> None:
    client, _ = setup
    r = client.get("/auth/admin", follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == "/auth/admin/login"


def test_dashboard_with_valid_cookie_renders(setup) -> None:
    client, _ = setup
    _sign_in(client)
    r = client.get("/auth/admin")
    assert r.status_code == 200
    assert "parbaked admin" in r.text
    assert "Pending" in r.text


def test_dashboard_sign_out_form_inside_header_container(setup) -> None:
    """Regression for HTML parse bug: putting a ``<form>`` inside a ``<p>`` makes
    the parser implicitly close the paragraph at the ``<form>`` start tag. That
    left a stray "·" at the end of the (now-closed) `<p>` and floated the Sign
    out button as a block-level sibling on its own line — visible as a
    layout glitch and an orphaned separator in the rendered dashboard.

    The header container must be a ``<div>`` (or other flow-content element)
    so the form nests properly and the inline layout works.
    """
    client, _ = setup
    _sign_in(client)
    body = client.get("/auth/admin").text
    # Find the .sub container and the first <form> after it. The form must
    # live INSIDE the container, i.e. its opening tag must appear before the
    # container's closing tag.
    sub_open = body.find('class="sub"')
    assert sub_open >= 0, "missing .sub header container"
    # Container is a <div>, not a <p>, so <form> is allowed inside.
    assert body[body.rfind("<", 0, sub_open) : sub_open + len('class="sub"')].startswith("<div"), (
        "expected the .sub header to be a <div>, not a <p> (forms aren't valid inside <p>)"
    )
    container_close = body.find("</div>", sub_open)
    form_open = body.find("<form", sub_open)
    assert 0 < form_open < container_close, (
        "Sign-out form must appear inside the .sub container so the inline "
        "layout works (parser used to auto-close <p> at <form>)"
    )


def test_dashboard_with_forged_cookie_redirects_to_login(setup) -> None:
    client, _ = setup
    client.cookies.set("parbaked_admin_session", "not-a-real-jwt")
    r = client.get("/auth/admin", follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == "/auth/admin/login"


def test_approve_without_cookie_returns_401(setup) -> None:
    """POST endpoints don't redirect — they 401 so clients see auth required."""
    client, _ = setup
    # Make a user to target
    signup = client.post(
        "/auth/signup",
        json={"email": "u@example.com", "name": "U", "password": "longenoughpassword"},
    )
    user_id = signup.json()["user_id"]
    r = client.post(f"/auth/admin/{user_id}/approve", follow_redirects=False)
    assert r.status_code == 401


# -------------------- approve / reject via dashboard --------------------


def test_admin_can_approve_pending_user(setup) -> None:
    client, _ = setup
    _sign_in(client)

    signup = client.post(
        "/auth/signup",
        json={"email": "u@example.com", "name": "U", "password": "longenoughpassword"},
    )
    user_id = signup.json()["user_id"]

    r = admin_post(client, f"/auth/admin/{user_id}/approve")
    assert r.status_code == 303

    login = client.post(
        "/auth/login",
        json={"email": "u@example.com", "password": "longenoughpassword"},
    )
    assert login.status_code == 200


def test_admin_can_reject_pending_user(setup) -> None:
    client, _ = setup
    _sign_in(client)

    signup = client.post(
        "/auth/signup",
        json={"email": "u@example.com", "name": "U", "password": "longenoughpassword"},
    )
    user_id = signup.json()["user_id"]

    r = admin_post(client, f"/auth/admin/{user_id}/reject")
    assert r.status_code == 303

    login = client.post(
        "/auth/login",
        json={"email": "u@example.com", "password": "longenoughpassword"},
    )
    assert login.status_code == 403


@pytest.mark.parametrize(
    ("action", "expected"), [("approve", UserStatus.active), ("reject", UserStatus.rejected)]
)
@pytest.mark.parametrize("suffix", ["", "/"])
@pytest.mark.parametrize("id_format", ["{0}", "{0.hex}", "{{{0}}}", "{0.urn}"])
def test_admin_user_action_form_content_type(setup, action, expected, suffix, id_format) -> None:
    client, pb = setup
    _sign_in(client)
    signup = client.post(
        "/auth/signup",
        json={"email": "u@example.com", "name": "U", "password": "longenoughpassword"},
    )
    assert signup.status_code == 201
    user_id = UUID(signup.json()["user_id"])
    path = f"/auth/admin/{id_format.format(user_id)}/{action}{suffix}"

    dashboard = client.get("/auth/admin")
    assert dashboard.status_code == 200
    csrf = client.cookies["parbaked_admin_csrf"]
    assert f'name="_csrf" value="{csrf}"' in dashboard.text

    missing = client.post(path, data={"unused": "value"})
    assert missing.status_code == 422, missing.text
    assert missing.json()["detail"][0]["loc"] == ["body", "_csrf"]
    bad = client.post(path, data={"_csrf": "invalid"})
    assert bad.status_code == 403, bad.text
    with Session(pb.engine) as session:
        assert session.get(User, user_id).status == UserStatus.pending

    response = client.post(path, data={"_csrf": csrf})
    assert response.status_code == 200, response.text
    assert [r.status_code for r in response.history] == ([307, 303] if suffix else [303])
    with Session(pb.engine) as session:
        assert session.get(User, user_id).status == expected


@pytest.mark.parametrize("action", ["approve", "reject"])
@pytest.mark.parametrize("suffix", ["", "/"])
def test_admin_user_api_still_rejects_form_content_type(setup, action, suffix) -> None:
    client, _ = setup
    response = client.post(
        f"/admin/api/users/u@example.com/{action}{suffix}", data={"email_user": "false"}
    )
    assert response.status_code == 415
    assert response.json() == {"detail": "Content-Type must be application/json."}


def test_admin_dashboard_hides_unverified_users(setup_email_mode) -> None:
    """Bot signups (unverified) should NOT clutter the admin queue.

    The whole point of the verification step is to keep noise out of the
    pending list. Unverified users only appear as a count in the header.

    Uses :func:`setup_email_mode` because the verify step only exists
    when ``config.email_enabled`` — in no-email mode signups are auto-
    verified at row insert and the unverified bucket would always be 0.
    """
    from tests._admin_helpers import admin_force_session

    client, pb = setup_email_mode
    admin_force_session(client, pb.config)

    for email in ("a@example.com", "b@example.com", "c@example.com"):
        client.post(
            "/auth/signup",
            json={"email": email, "name": email, "password": "longenoughpassword"},
        )

    page = client.get("/auth/admin").text
    pending_section = page.split("<h2>Pending</h2>")[1].split("<h2>Active</h2>")[0]

    # No unverified user should appear in the Pending table
    assert "a@example.com" not in pending_section
    assert "b@example.com" not in pending_section
    assert "c@example.com" not in pending_section
    # ...but the header should call out the hidden count
    assert "3 unverified (hidden)" in page


# -------------------- restore / suspend via dashboard (#73) --------------------


def _make_active_user(client: TestClient, email: str = "u@example.com") -> str:
    """Signup → admin-approve. Returns the user_id."""
    signup = client.post(
        "/auth/signup",
        json={"email": email, "name": "U", "password": "longenoughpassword"},
    )
    user_id = signup.json()["user_id"]
    admin_post(client, f"/auth/admin/{user_id}/approve")
    return user_id


def test_active_row_renders_suspend_button(setup) -> None:
    """Active table needs the user.id-bearing form so suspend is one click."""
    client, _ = setup
    _sign_in(client)
    _make_active_user(client)
    page = client.get("/auth/admin").text
    active_section = page.split("<h2>Active</h2>")[1].split("<h2>Rejected</h2>")[0]
    assert "Suspend" in active_section
    assert "/approve" not in active_section  # only Suspend in active rows


def test_rejected_row_renders_restore_button(setup) -> None:
    client, _ = setup
    _sign_in(client)
    user_id = _make_active_user(client)
    admin_post(client, f"/auth/admin/{user_id}/reject")
    page = client.get("/auth/admin").text
    rejected_section = page.split("<h2>Rejected</h2>")[1]
    assert "Restore" in rejected_section
    assert "/approve" in rejected_section


def test_suspend_flips_active_to_rejected_and_revokes_sessions(setup) -> None:
    """Suspend = reject = sets revoked_at, kicking outstanding JWTs."""
    client, _ = setup
    _sign_in(client)
    user_id = _make_active_user(client)

    # The user has a live session
    login = client.post(
        "/auth/login",
        json={"email": "u@example.com", "password": "longenoughpassword"},
    )
    assert login.status_code == 200
    body = login.json()
    token = body["access_token"]
    me = client.get("/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert me.status_code == 200

    r = admin_post(client, f"/auth/admin/{user_id}/reject")
    assert r.status_code == 303

    # Status flip — login is now refused
    relogin = client.post(
        "/auth/login",
        json={"email": "u@example.com", "password": "longenoughpassword"},
    )
    assert relogin.status_code == 403
    # The pre-suspend JWT is now revoked
    after = client.get("/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert after.status_code == 401


def test_restore_flips_rejected_back_to_active(setup) -> None:
    """Restore = approve. The user can log in again with a fresh login."""
    client, _ = setup
    _sign_in(client)
    user_id = _make_active_user(client)
    admin_post(client, f"/auth/admin/{user_id}/reject")
    # Confirm we're really rejected first
    blocked = client.post(
        "/auth/login",
        json={"email": "u@example.com", "password": "longenoughpassword"},
    )
    assert blocked.status_code == 403

    r = admin_post(client, f"/auth/admin/{user_id}/approve")
    assert r.status_code == 303

    login = client.post(
        "/auth/login",
        json={"email": "u@example.com", "password": "longenoughpassword"},
    )
    assert login.status_code == 200


def test_restore_does_not_clear_revoked_at(setup) -> None:
    """Per #73 spec: restoring must NOT un-revoke prior JWTs. revoked_at
    stays set so pre-suspend tokens still 401 even after restore."""
    client, pb = setup
    _sign_in(client)
    user_id = _make_active_user(client)
    admin_post(client, f"/auth/admin/{user_id}/reject")

    # Grab revoked_at after reject
    with Session(pb.engine) as s:
        u = s.exec(select(User).where(User.email == "u@example.com")).first()
        revoked_after_reject = u.revoked_at
    assert revoked_after_reject is not None

    admin_post(client, f"/auth/admin/{user_id}/approve")

    with Session(pb.engine) as s:
        u = s.exec(select(User).where(User.email == "u@example.com")).first()
        # revoked_at unchanged — pre-suspend JWTs stay revoked
        assert u.revoked_at == revoked_after_reject
        assert u.status.value == "active"


def test_rejected_table_shows_rejected_at(setup) -> None:
    """Rejected table must surface ``revoked_at`` (when reject happened),
    not ``approved_at`` — the latter is either null (never approved)
    or stale (approved-then-rejected). Header says "Rejected at" and
    the cell shows the revoked_at timestamp. See #220.
    """
    client, pb = setup
    _sign_in(client)

    # Sign up then reject directly (no prior approve — so approved_at is null).
    signup = client.post(
        "/auth/signup",
        json={
            "email": "rejected@example.com",
            "name": "Rejected User",
            "password": "longenoughpassword",
        },
    )
    user_id = signup.json()["user_id"]
    admin_post(client, f"/auth/admin/{user_id}/reject")

    # Grab the actual revoked_at timestamp set by reject_user.
    with Session(pb.engine) as s:
        u = s.exec(select(User).where(User.email == "rejected@example.com")).first()
        assert u.approved_at is None  # confirm precondition
        assert u.revoked_at is not None
        expected_when = u.revoked_at.strftime("%Y-%m-%d %H:%M")

    page = client.get("/auth/admin").text
    rejected_section = page.split("<h2>Rejected</h2>")[1]

    # Header column for the rejected table is "Rejected at" — NOT
    # "Approved" (which was the bug: the row renderer cribbed the
    # active-row template that surfaces approved_at).
    rejected_table_header = rejected_section.split("<tbody>")[0]
    assert "Rejected at" in rejected_table_header
    assert "Approved" not in rejected_table_header
    # The cell value is the revoked_at timestamp, not blank / not the
    # created_at fallback.
    assert expected_when in rejected_section
    assert "rejected@example.com" in rejected_section


# -------------------- jobs dashboard --------------------


@pytest.mark.parametrize("status_filter", ["all", "failed"])
def test_jobs_dashboard_renders_on_empty_queue(setup, monkeypatch, status_filter) -> None:
    monkeypatch.setattr(queue, "_REGISTRY", {})
    client, _ = setup
    _sign_in(client)
    r = client.get("/auth/admin/jobs", params={"status": status_filter})
    assert r.status_code == 200
    body = r.text
    assert "parbaked admin · jobs" in body
    assert "No jobs yet." in body
    assert "No jobs match this filter." not in body
    assert "from parbaked import queue as q" in body
    assert "@q.register\ndef send_welcome_email(user_id: str) -&gt; None:" in body
    assert 'q.enqueue(send_welcome_email, user_id="...")' in body
    assert 'docs/queue.md">docs/queue.md</a>' in body
    # Every status chip must be present so a future name addition trips
    # this test if we forget to update the renderer.
    for chip in ("all", "pending", "running", "done", "failed", "cancelled"):
        assert f">{chip}</a>" in body
    assert "page 1 of 1" in body


def test_jobs_dashboard_redirects_to_login_without_session(setup) -> None:
    """Same cookie-gate as the user dashboard — anonymous GET → 303 to
    login, no jobs surface leaked."""
    client, _ = setup
    r = client.get("/auth/admin/jobs", follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == "/auth/admin/login"


def test_jobs_dashboard_lists_existing_rows(setup) -> None:
    """A few rows of mixed status — table renders, every status badge
    classname is present so the badge CSS lights up correctly."""
    from datetime import UTC, datetime

    from sqlmodel import Session

    from parbaked.queue import JobRecord

    client, pb = setup
    with Session(pb.engine) as session:
        session.add(
            JobRecord(
                function_ref="m.pending_fn",
                args_json='{"k": "v"}',
                status="pending",
            )
        )
        session.add(
            JobRecord(
                function_ref="m.done_fn",
                args_json="{}",
                status="done",
                completed_at=datetime(2026, 5, 1, tzinfo=UTC),
            )
        )
        session.add(
            JobRecord(
                function_ref="m.failed_fn",
                args_json="{}",
                status="failed",
                attempts=3,
                last_error="RuntimeError('upstream 5xx')",
                completed_at=datetime(2026, 5, 1, tzinfo=UTC),
            )
        )
        session.add(
            JobRecord(
                function_ref="m.cancelled_fn",
                args_json="{}",
                status="cancelled",
                completed_at=datetime(2026, 5, 1, tzinfo=UTC),
            )
        )
        session.commit()

    _sign_in(client)
    r = client.get("/auth/admin/jobs")
    assert r.status_code == 200
    body = r.text
    # Function refs render in the table.
    assert "m.pending_fn" in body
    assert "m.done_fn" in body
    assert "m.failed_fn" in body
    assert "m.cancelled_fn" in body
    # Each status uses its own badge class so the CSS picks the right colour.
    for cls in ("badge pending", "badge done", "badge failed", "badge cancelled"):
        assert cls in body
    # Failed row exposes the truncated error preview.
    assert "upstream 5xx" in body
    # Summary header counts the rows correctly.
    assert "4 job(s)" in body


def test_jobs_dashboard_status_filter_narrows_table(setup) -> None:
    """``?status=failed`` shows only failed rows; the chip for that
    status is active, and the page summary mirrors the filter."""
    from sqlmodel import Session

    from parbaked.queue import JobRecord

    client, pb = setup
    with Session(pb.engine) as session:
        session.add(
            JobRecord(
                function_ref="m.fn",
                args_json="{}",
                status="pending",
            )
        )
        session.add(
            JobRecord(
                function_ref="m.fn",
                args_json="{}",
                status="failed",
                attempts=3,
                last_error="boom",
            )
        )
        session.commit()

    _sign_in(client)
    r = client.get("/auth/admin/jobs?status=failed")
    assert r.status_code == 200
    body = r.text
    assert "1 job(s)" in body
    assert "filter: failed" in body
    # Only the failed row's error preview is in the page; the pending
    # row's function ref appears in the test only via the function_ref
    # column — but since both rows have the same function_ref string,
    # we instead assert on the badge presence.
    assert "badge failed" in body
    assert "badge pending" not in body


@pytest.mark.parametrize("status_filter", ["zzzbogus", '<em title="sample">not-a-status</em>'])
def test_jobs_dashboard_invalid_status_silently_coerces_to_all(
    setup, monkeypatch, status_filter
) -> None:
    """A bookmark referencing a removed status doesn't 4xx — the
    renderer coerces to 'all'. Operators bookmarking the page
    shouldn't get a hard error on a future status rename."""
    client, _ = setup
    monkeypatch.setattr(queue, "_REGISTRY", {"jobs.example": lambda: None})
    _sign_in(client)
    r = client.get("/auth/admin/jobs", params={"status": status_filter})
    assert r.status_code == 200
    assert "No jobs match this filter." in r.text
    assert status_filter not in r.text


def _seed_job(pb, status, **extra) -> int:
    with Session(pb.engine) as session:
        row = JobRecord(function_ref="jobs.example", args_json="{}", status=status, **extra)
        session.add(row)
        session.commit()
        return row.id


def test_jobs_dashboard_empty_filter_is_not_onboarding_when_jobs_exist(setup, monkeypatch) -> None:
    monkeypatch.setattr(queue, "_REGISTRY", {})
    client, pb = setup
    _seed_job(pb, "pending")
    _sign_in(client)
    response = client.get("/auth/admin/jobs?status=failed")
    assert response.status_code == 200
    assert "No jobs match this filter." in response.text
    assert "No jobs yet." not in response.text


@pytest.mark.parametrize(
    ("job_status", "scheduled", "recurring_key", "actions"),
    [
        ("pending", False, None, ["cancel", "purge"]),
        ("pending", True, None, ["cancel", "purge"]),
        ("running", False, None, []),
        ("failed", False, None, ["retry", "purge"]),
        ("done", False, None, ["purge"]),
        ("cancelled", False, None, ["purge"]),
        ("pending", True, "jobs.daily", []),
        ("failed", False, "jobs.daily", ["purge"]),
    ],
)
def test_jobs_dashboard_row_actions(setup, job_status, scheduled, recurring_key, actions) -> None:
    client, pb = setup
    run_after = datetime(2030, 1, 2, 3, 4, 5, tzinfo=UTC) if scheduled else None
    job_id = _seed_job(pb, job_status, run_after=run_after, recurring_key=recurring_key)
    _sign_in(client)
    client.cookies.delete("parbaked_admin_csrf", path="/auth/admin")
    response = client.get("/auth/admin/jobs")
    assert response.status_code == 200
    body = response.text
    assert re.findall(r'data-job-action="([^"]+)"', body) == actions
    for action in actions:
        assert f'data-url="/auth/admin/api/jobs/{job_id}/{action}"' in body
    csrf = client.cookies["parbaked_admin_csrf"]
    assert f'data-csrf="{csrf}"' in body
    nonce = re.search(r'<script nonce="([^"]+)"', body)[1]
    assert f"'nonce-{nonce}'" in response.headers["Content-Security-Policy"]
    assert client.get("/auth/admin/jobs?type=recurring").status_code == 200
    assert client.cookies["parbaked_admin_csrf"] == csrf
    if scheduled:
        assert "run_after: 2030-01-02T03:04:05+00:00" in body


def test_render_job_row_displays_naive_run_after_as_utc() -> None:
    row = JobRecord(function_ref="jobs.example", id=1, run_after=datetime(2030, 1, 2, 3, 4, 5))
    assert "run_after: 2030-01-02T03:04:05+00:00" in _render_job_row(row, "/auth/admin")


def test_job_action_navigation_returns_to_previous_page_only_when_empty(setup) -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required to execute the dashboard's JavaScript")

    client, pb = setup
    _seed_job(pb, "failed")
    _sign_in(client)
    page = client.get("/auth/admin/jobs?status=failed")
    script = re.search(r'<script nonce="[^"]*">(.*?)</script>', page.text, re.DOTALL)
    assert script is not None
    harness = """
const assert = require('node:assert/strict');
const origin = 'https://example.test/auth/admin/jobs';
let click, reload, destination, result;
const badge = {textContent: 'failed'};
const row = {querySelector: () => badge};
const button = {
  dataset: {url: '/auth/admin/api/jobs/42/retry'},
  closest: () => row,
};
const table = {
  dataset: {csrf: 'token'},
  tBodies: [{rows: []}],
  addEventListener: (_, handler) => { click = handler; },
  querySelectorAll: () => [button],
};
const document = {querySelector: () => table, getElementById: () => ({})};
const location = {
  reload: () => { reload = true; },
  assign: url => { destination = url; },
};
const fetch = async () => ({ok: true, json: async () => result});
"""
    cases = """
(async () => {
  const cases = [
    ['purge', 'all', 3, 1, undefined, 2],
    ['retry', 'failed', 3, 1, 'pending', 2],
    ['cancel', 'pending', 2, 1, 'cancelled', 1],
    ['retry', 'all', 3, 1, 'pending', null],
    ['retry', 'pending', 3, 1, 'pending', null],
    ['purge', 'failed', 3, 2, undefined, null],
    ['purge', 'failed', 1, 1, undefined, null],
  ];
  for (const [action, filter, page, rows, status, previous] of cases) {
    button.dataset.jobAction = action;
    table.dataset.statusFilter = filter;
    table.tBodies[0].rows = Array(rows).fill(row);
    location.href = origin + `?status=${filter}&page=${page}&keep=value`;
    reload = false;
    destination = undefined;
    result = {ok: true, status};
    start();
    await click({target: {closest: () => button}});
    assert.equal(reload, previous === null);
    assert.equal(destination, previous === null ? undefined :
      origin + `?status=${filter}&page=${previous}&keep=value`);
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
    result = subprocess.run(
        [node, "-"],
        input=harness + "\nfunction start() {\n" + script[1] + "\n}\n" + cases,
        encoding="utf-8",
        capture_output=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    ("action", "initial", "expected", "transport"),
    [
        ("retry", "failed", "pending", "header"),
        ("cancel", "pending", "cancelled", "json"),
        ("purge", "pending", None, "form"),
        ("purge", "failed", None, "header"),
        ("purge", "done", None, "header"),
        ("purge", "cancelled", None, "header"),
    ],
)
def test_admin_job_action_updates_one_row_and_audits(
    setup, caplog, action, initial, expected, transport
) -> None:
    client, pb = setup
    job_id = _seed_job(pb, initial, attempts=3, last_error="synthetic error")
    sibling_id = _seed_job(pb, initial)
    _sign_in(client)
    csrf = client.cookies["parbaked_admin_csrf"]
    options = {
        "header": {"headers": {"X-CSRF-Token": csrf}},
        "json": {"json": {"_csrf": csrf}},
        "form": {"data": {"_csrf": csrf}},
    }
    with caplog.at_level(logging.INFO, logger=audit_logger().name):
        response = client.post(f"/auth/admin/api/jobs/{job_id}/{action}", **options[transport])
    assert response.status_code == 200
    assert response.json()["ok"] is True
    assert response.json()["id"] == job_id
    with Session(pb.engine) as session:
        row = session.get(JobRecord, job_id)
        assert session.get(JobRecord, sibling_id).status == initial
        if expected is None:
            assert row is None
            assert response.json()["deleted"] == 1
        else:
            assert response.json()["status"] == row.status == expected
            if action == "retry":
                assert row.attempts == 0 and row.last_error is None
            else:
                assert row.completed_at is not None
    (event,) = [record for record in caplog.records if record.msg == f"admin.jobs.{action}"]
    assert (event.user_id, event.action, event.job_id, event.success) == (
        "admin",
        action,
        job_id,
        True,
    )
    assert event.created > 0


@pytest.mark.parametrize("action", ["retry", "cancel", "purge"])
def test_admin_job_action_requires_session_and_csrf(setup, action) -> None:
    client, pb = setup
    job_id = _seed_job(pb, "failed" if action == "retry" else "pending")
    url = f"/auth/admin/api/jobs/{job_id}/{action}"
    assert client.post(url, follow_redirects=False).status_code == 401
    _sign_in(client)
    assert client.post(url).status_code == 403
    assert client.post(url, headers={"X-CSRF-Token": "wrong"}).status_code == 403
    assert client.post(url, json={"_csrf": "☃"}).status_code == 403
    assert client.post(url, data={"_csrf": "wrong"}).status_code == 403
    csrf = client.cookies["parbaked_admin_csrf"]
    client.cookies.delete("parbaked_admin_csrf", path="/auth/admin")
    assert client.post(url, headers={"X-CSRF-Token": csrf}).status_code == 403
    with Session(pb.engine) as session:
        assert session.get(JobRecord, job_id).status == (
            "failed" if action == "retry" else "pending"
        )


@pytest.mark.parametrize("action", ["retry", "cancel", "purge"])
def test_admin_job_action_rejects_running_and_missing_rows(setup, action) -> None:
    client, pb = setup
    job_id = _seed_job(pb, "running")
    _sign_in(client)
    headers = {"X-CSRF-Token": client.cookies["parbaked_admin_csrf"]}
    response = client.post(f"/auth/admin/api/jobs/{job_id}/{action}", headers=headers)
    assert response.status_code == 409
    assert "running" in response.json()["detail"]
    assert client.post(f"/auth/admin/api/jobs/9999/{action}", headers=headers).status_code == 404
    with Session(pb.engine) as session:
        assert session.get(JobRecord, job_id).status == "running"


@pytest.mark.parametrize(
    ("action", "initial", "recurring_key"),
    [
        ("cancel", "done", None),
        ("cancel", "pending", "jobs.daily"),
        ("retry", "failed", "jobs.daily"),
        ("purge", "pending", "jobs.daily"),
    ],
)
def test_admin_job_action_respects_terminal_and_recurring_guards(
    setup, action, initial, recurring_key
) -> None:
    client, pb = setup
    job_id = _seed_job(pb, initial, recurring_key=recurring_key)
    _sign_in(client)
    headers = {"X-CSRF-Token": client.cookies["parbaked_admin_csrf"]}
    response = client.post(f"/auth/admin/api/jobs/{job_id}/{action}", headers=headers)
    assert response.status_code == 409
    with Session(pb.engine) as session:
        assert session.get(JobRecord, job_id).status == initial


@pytest.mark.parametrize("status_filter", ["all", "done"])
def test_jobs_dashboard_paginates(setup, status_filter) -> None:
    """120 rows + page size 50 = 3 pages. Page 2 has its prev/next
    links enabled and the page summary reads "page 2 of 3"."""
    from sqlmodel import Session

    from parbaked.queue import JobRecord

    client, pb = setup
    with Session(pb.engine) as session:
        for i in range(120):
            session.add(
                JobRecord(
                    function_ref=f"m.fn_{i}",
                    args_json="{}",
                    status="done",
                )
            )
        session.commit()

    _sign_in(client)
    r = client.get("/auth/admin/jobs", params={"page": 2, "status": status_filter})
    assert r.status_code == 200
    body = r.text
    assert "page 2 of 3" in body
    assert "?page=1" in body  # prev link
    assert "?page=3" in body  # next link
    suffix = "" if status_filter == "all" else "&amp;status=done"
    assert f'href="/auth/admin/jobs?page=1{suffix}"' in body
    assert f'href="/auth/admin/jobs?page=3{suffix}"' in body


def test_jobs_dashboard_first_page_disables_prev(setup) -> None:
    """Page 1 has the prev link rendered as a disabled span, not an
    ``<a>``; same logic on the last page for next."""
    from sqlmodel import Session

    from parbaked.queue import JobRecord

    client, pb = setup
    with Session(pb.engine) as session:
        session.add(
            JobRecord(
                function_ref="m.fn",
                args_json="{}",
                status="done",
            )
        )
        session.commit()

    _sign_in(client)
    r = client.get("/auth/admin/jobs")
    body = r.text
    # Single row → page 1 of 1 → both prev AND next are disabled spans.
    assert 'class="stale"' in body
    # Two stale spans on the pager — prev + next.
    assert body.count('class="stale"') == 2


def test_admin_dashboard_nav_links_to_jobs(setup) -> None:
    """The main user-list dashboard's nav row links to the jobs
    page so an admin clicking through finds it without typing the URL."""
    client, _ = setup
    _sign_in(client)
    r = client.get("/auth/admin")
    body = r.text
    # The "Jobs" link in the admin nav points at the new dashboard.
    assert 'href="/auth/admin/jobs"' in body
    assert ">Jobs</a>" in body


# -------------------- #896: admin UI row-corruption envelope --------------------
#
# Sibling of the CLI / MCP #896 fixes. Pre-fix, an off-band corrupt
# ``_parbaked_jobs`` row (raw-sqlite tampering) caused the admin UI's
# row-materialisation in ``_render_jobs_dashboard`` to raise
# ``ValueError`` / ``ValidationError`` / ``InvalidRequestError``,
# bubbling out as a FastAPI 500 with a stderr stack trace in dev mode.
# Now the renderer catches the family and emits a friendly "couldn't
# load jobs" body with a 500 status (so monitoring still pages on it)
# but no traceback in the response.


def test_admin_jobs_dashboard_corrupt_row_renders_friendly_error(setup, caplog) -> None:
    """#896 sibling (admin UI): a corrupt ``enqueued_at`` used to leak
    the underlying ``ValueError`` traceback out as a FastAPI 500. Now
    the page renders the friendly recovery hint with no traceback in
    the body."""
    import sqlite3

    client, pb = setup
    # Drop a corrupt row directly into the test DB.
    con = sqlite3.connect(str(pb.engine.url.database))
    con.execute(
        "INSERT INTO _parbaked_jobs "
        "(function_ref, args_json, enqueued_at, attempts, status) "
        "VALUES ('m.fn', '{}', 'NOT-A-TIMESTAMP', 0, 'pending')"
    )
    con.commit()
    con.close()

    _sign_in(client)
    r = client.get("/auth/admin/jobs")
    # 500 (something IS broken) but no leaked traceback.
    assert r.status_code == 500
    assert "Traceback" not in r.text
    assert "failed to deserialise" in r.text
    assert "Underlying error" not in r.text
    assert "ValueError" not in r.text
    assert "NOT-A-TIMESTAMP" not in r.text
    # Recovery hint names the right tooling.
    assert "sqlite3" in r.text
    assert "Admin jobs dashboard could not load job rows (ValueError)" in caplog.text
    assert "NOT-A-TIMESTAMP" not in caplog.text


@pytest.mark.parametrize(("action", "status"), [("retry", "failed"), ("cancel", "pending")])
def test_admin_job_action_corrupt_row_returns_friendly_error(setup, caplog, action, status) -> None:
    client, pb = setup
    job_id = _seed_job(pb, status)
    with pb.engine.begin() as connection:
        connection.exec_driver_sql(
            "UPDATE _parbaked_jobs SET enqueued_at = 'NOT-A-TIMESTAMP' WHERE id = ?", (job_id,)
        )

    _sign_in(client)
    headers = {"X-CSRF-Token": client.cookies["parbaked_admin_csrf"]}
    response = client.post(f"/auth/admin/api/jobs/{job_id}/{action}", headers=headers)
    assert response.status_code == 500
    assert response.json() == {
        "detail": "Job row failed to deserialise (possible database corruption)"
    }
    assert "Admin job action could not load job row (ValueError)" in caplog.text
    assert "NOT-A-TIMESTAMP" not in caplog.text


@pytest.mark.parametrize(
    "path",
    [
        "/auth/admin",
        "/auth/admin/jobs",
        "/auth/admin/jobs?type=recurring",
        "/auth/admin/backups",
    ],
)
def test_authenticated_admin_html_pages_set_no_store_headers(
    setup, tmp_path: Path, monkeypatch, path: str
) -> None:
    monkeypatch.chdir(tmp_path)
    client, _ = setup
    _sign_in(client)

    response = client.get(path)
    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]
    assert response.headers.get("cache-control") == "no-store"
    assert response.headers.get("pragma") == "no-cache"


def test_authenticated_admin_html_error_responses_set_no_store_headers(setup, monkeypatch) -> None:
    import sqlite3

    client, pb = setup
    _sign_in(client)

    def _boom(_options):
        raise OSError("disk full")

    monkeypatch.setattr(client.app.state.maintenance, "update", _boom)
    csrf = client.cookies["parbaked_admin_csrf"]
    maint_response = client.post(
        "/auth/admin/maintenance",
        data={"mode": "full", "_csrf": csrf},
    )
    assert maint_response.status_code == 500
    assert maint_response.headers.get("cache-control") == "no-store"
    assert maint_response.headers.get("pragma") == "no-cache"

    con = sqlite3.connect(str(pb.engine.url.database))
    con.execute(
        "INSERT INTO _parbaked_jobs "
        "(function_ref, args_json, enqueued_at, attempts, status) "
        "VALUES ('m.fn', '{}', 'NOT-A-TIMESTAMP', 0, 'pending')"
    )
    con.commit()
    con.close()

    jobs_response = client.get("/auth/admin/jobs")
    assert jobs_response.status_code == 500
    assert jobs_response.headers.get("cache-control") == "no-store"
    assert jobs_response.headers.get("pragma") == "no-cache"
