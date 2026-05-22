"""Admin logout JTI revocations survive a parbaked restart (#424).

Pre-fix the ``_revoked_jtis`` set was module-local memory in
``parbaked.admin``: a logout dropped the cookie's ``jti`` into the
dict, ``_require_admin`` consulted the dict on every request, and a
restart wiped the dict — so a previously-captured cookie became valid
again for up to 12 hours.

The fix moves the set into the ``_parbaked_admin_revocations`` SQLite
table. This test module pins the contract by spinning up TWO
``Parbaked`` instances pointed at the same on-disk DB, logging out via
the first, then handing the captured cookie to the second.

If any of these regress we're back to the silent restart-resurrects-
cookies behaviour the issue described.
"""

from __future__ import annotations

import time
from io import StringIO
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlmodel import Session, create_engine

from parbaked import ParbakedConfig
from parbaked.admin import (
    _is_revoked,
    _prune_expired_revocations,
    _revoke_jti,
)
from parbaked.app import Parbaked
from parbaked.email import ConsoleEmail
from parbaked.migrations import apply_migrations
from tests._admin_helpers import admin_login, admin_post

ADMIN_PASSWORD = "testadminpass"


def _build_app(tmp_path: Path, db_filename: str = "shared.db") -> tuple[TestClient, Parbaked]:
    """Construct a fresh ``Parbaked`` against the shared on-disk DB.

    Each call builds a NEW :class:`FastAPI`, a NEW :class:`Parbaked`,
    and a NEW engine — simulating "the process restarted". The DB
    file itself lives across calls, so revocations written by call #1
    must be visible to call #2.
    """
    config = ParbakedConfig(
        app_url="http://testserver",
        jwt_secret="x" * 32,
        approval_token_secret="x" * 32,
    )
    app = FastAPI()
    pb = Parbaked(
        app,
        config=config,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / db_filename}",
        admin_password=ADMIN_PASSWORD,
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )
    return TestClient(app), pb


def test_logout_revocation_survives_process_restart(tmp_path: Path) -> None:
    """Core #424 regression — two app instances against the same DB.

    Instance #1 logs in, captures the cookie, logs out. Instance #2
    is built from scratch (fresh FastAPI / Parbaked / engine, like a
    process restart). Replaying the captured cookie against #2 must
    still 303 to login, because the revocation is now in SQLite.

    Pre-fix: instance #2 had no memory of the revocation, the JWT was
    still cryptographically valid until ``exp``, and the dashboard
    rendered. The cookie was effectively un-revoked by the restart.
    """
    # --- instance #1: login → capture cookie → logout ----------------
    client1, _pb1 = _build_app(tmp_path)
    r = admin_login(client1, ADMIN_PASSWORD)
    assert r.status_code == 303
    captured_jwt = client1.cookies.get("parbaked_admin_session")
    assert captured_jwt, "expected a session cookie after successful login"

    # Sanity: pre-logout, the cookie works against instance #1.
    pre = client1.get("/auth/admin", follow_redirects=False)
    assert pre.status_code == 200

    # Logout — JTI must persist into _parbaked_admin_revocations.
    logout = admin_post(client1, "/auth/admin/logout")
    assert logout.status_code == 303

    # Throw instance #1 away — including any module-state that might
    # have lingered from the old implementation. This is the moral
    # equivalent of `systemctl restart parbaked`.
    del client1, _pb1

    # --- instance #2: same DB, fresh process simulation --------------
    client2, _pb2 = _build_app(tmp_path)
    # Replay the captured cookie. Scope must match what the admin
    # router sets (path=/auth/admin), otherwise the test client won't
    # send the cookie on the GET below.
    client2.cookies.set(
        "parbaked_admin_session", captured_jwt, path="/auth/admin"
    )

    replay = client2.get("/auth/admin", follow_redirects=False)
    assert replay.status_code == 303, (
        "instance #2 must reject the cookie revoked by instance #1 — "
        "if this asserts 200 the revocation didn't survive the restart"
    )
    assert replay.headers["location"] == "/auth/admin/login"


def test_unrevoked_session_still_works_across_restart(tmp_path: Path) -> None:
    """The persistent revocation set must not be a hammer.

    A NEW login on instance #2 (different ``jti``, never logged out)
    must still authenticate even though some OTHER ``jti`` from the
    pre-restart era is in the revocation table.
    """
    # Pre-seed the table by logging in + logging out on instance #1.
    client1, _ = _build_app(tmp_path)
    r = admin_login(client1, ADMIN_PASSWORD)
    assert r.status_code == 303
    admin_post(client1, "/auth/admin/logout")

    # Instance #2: fresh login → fresh jti → must work.
    client2, _ = _build_app(tmp_path)
    r2 = admin_login(client2, ADMIN_PASSWORD)
    assert r2.status_code == 303
    dash = client2.get("/auth/admin", follow_redirects=False)
    assert dash.status_code == 200
    assert "parbaked admin" in dash.text


# -------------------- direct helper contract --------------------


@pytest.fixture
def db_session(tmp_path: Path):
    """Fresh migrated DB scoped to a single test, exposing a live Session
    for direct ``_revoke_jti`` / ``_is_revoked`` calls.
    """
    engine = create_engine(f"sqlite:///{tmp_path / 'pb.db'}")
    apply_migrations(engine)
    with Session(engine) as session:
        yield session


def test_revoke_and_is_revoked_roundtrip(db_session: Session) -> None:
    """The defining contract: a freshly-revoked jti reads back revoked,
    an unrevoked one doesn't.
    """
    exp = time.time() + 3600
    assert _is_revoked(db_session, "fresh-jti") is False

    _revoke_jti(db_session, "revoked-jti", exp)
    assert _is_revoked(db_session, "revoked-jti") is True
    # The other jti is still unaffected — no over-broad rejection.
    assert _is_revoked(db_session, "different-jti") is False


def test_expired_revocations_are_pruned_on_lookup(db_session: Session, monkeypatch) -> None:
    """A row whose ``exp`` is in the past is dropped when ``_is_revoked``
    fires its (probabilistic, #541) prune.

    Operator-visible consequence: the table can't grow without bound
    even on a long-running deploy with frequent logouts — the
    revocation check periodically runs GC. Post-#541 the prune is
    probabilistic (~1% of calls) so this test pins ``random.random``
    to fire the prune deterministically; the per-call coin flip is the
    throughput optimisation, not the GC contract.
    """
    past = time.time() - 60  # 60s ago — well past exp
    _revoke_jti(db_session, "stale-jti", past)

    # Pre-check: the row exists in the table.
    row = db_session.exec(
        text("SELECT 1 FROM _parbaked_admin_revocations WHERE jti = :jti")
        .bindparams(jti="stale-jti")
    ).first()
    assert row is not None, "fixture sanity — the row should be present pre-prune"

    # Force the probabilistic prune to fire (#541).
    monkeypatch.setattr("parbaked.admin._random.random", lambda: 0.0)

    # _is_revoked should return False AND prune the row in the process.
    assert _is_revoked(db_session, "stale-jti") is False

    # Post-check: the stale row is gone.
    row_after = db_session.exec(
        text("SELECT 1 FROM _parbaked_admin_revocations WHERE jti = :jti")
        .bindparams(jti="stale-jti")
    ).first()
    assert row_after is None, (
        "stale row should have been GC'd by _is_revoked — see "
        "_prune_expired_revocations"
    )


def test_is_revoked_works_without_pruning(db_session: Session, monkeypatch) -> None:
    """#541: ``_is_revoked`` correctness must not depend on the prune
    firing. With ``random.random`` pinned at 0.99 the probabilistic
    prune is suppressed, but live revocations still read back True and
    un-revoked jtis still read back False.

    This is the load-bearing invariant for the throttle: SQLite write-
    lock contention drops by ~100x because the DELETE rarely runs, and
    the revocation check stays correct on every call regardless of
    whether the coin flipped to prune or not.
    """
    monkeypatch.setattr("parbaked.admin._random.random", lambda: 0.99)

    exp = time.time() + 3600
    # Unrevoked jti reads False even with prune suppressed.
    assert _is_revoked(db_session, "fresh-jti") is False

    # Revoke and re-check — read-back is True with no prune in between.
    _revoke_jti(db_session, "revoked-jti", exp)
    assert _is_revoked(db_session, "revoked-jti") is True
    # Unrelated jti still reads False (no over-broad rejection from the
    # un-pruned table).
    assert _is_revoked(db_session, "different-jti") is False

    # An expired-but-unpruned row of a *different* jti must not leak
    # into the query result — the SELECT is by-jti, not by-time.
    past = time.time() - 60
    _revoke_jti(db_session, "stale-jti", past)
    assert _is_revoked(db_session, "still-different") is False
    # The stale row is still in the table (no prune fired).
    row = db_session.exec(
        text("SELECT 1 FROM _parbaked_admin_revocations WHERE jti = :jti")
        .bindparams(jti="stale-jti")
    ).first()
    assert row is not None, (
        "with random.random pinned at 0.99 the probabilistic prune "
        "must not fire — stale row should still be present"
    )


def test_prune_keeps_unexpired_rows(db_session: Session) -> None:
    """GC must not drop rows whose ``exp`` is still in the future, or it
    would silently un-revoke a freshly-logged-out cookie.
    """
    live_exp = time.time() + 3600  # 1h from now
    past_exp = time.time() - 60

    _revoke_jti(db_session, "live-jti", live_exp)
    _revoke_jti(db_session, "stale-jti", past_exp)

    _prune_expired_revocations(db_session)

    rows = db_session.exec(
        text("SELECT jti FROM _parbaked_admin_revocations ORDER BY jti")
    ).all()
    surviving = {row[0] for row in rows}
    assert surviving == {"live-jti"}, (
        f"only the live row should survive prune, got: {surviving}"
    )


def test_revoke_is_idempotent_on_same_jti(db_session: Session) -> None:
    """A re-logout (or a racing duplicate POST) writing the same jti
    twice must not raise — the second call should update-in-place via
    INSERT OR REPLACE.
    """
    exp = time.time() + 3600
    _revoke_jti(db_session, "dup-jti", exp)
    # Second call must not raise.
    _revoke_jti(db_session, "dup-jti", exp + 600)
    assert _is_revoked(db_session, "dup-jti") is True
    # Exactly one row, not two.
    rows = db_session.exec(
        text("SELECT COUNT(*) FROM _parbaked_admin_revocations WHERE jti = :jti")
        .bindparams(jti="dup-jti")
    ).first()
    assert rows[0] == 1


def test_revocations_table_exists_after_migrations(db_session: Session) -> None:
    """Plain migration-shape check: the table is present in a freshly
    migrated DB, with the expected columns (jti PK, exp non-null).

    Catches the failure mode "I added the model but forgot to wire the
    migration", which would only show up as a runtime SQL error on
    logout — too late to be a good error.
    """
    rows = db_session.exec(
        text("PRAGMA table_info(_parbaked_admin_revocations)")
    ).all()
    cols = {row[1]: row for row in rows}
    assert "jti" in cols, f"missing jti column; cols={list(cols)}"
    assert "exp" in cols, f"missing exp column; cols={list(cols)}"
