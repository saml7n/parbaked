"""End-to-end tests for the kernel ``/health`` endpoint (#419,
originally #272 item 3).

The probe must:

1. Return ``200`` with ``{"status": "ok", "db": "ok"}`` on success.
2. Return ``503`` with ``{"status": "fail", "db": "fail", "error": "..."}``
   when the DB ping raises — and NOT leak the underlying traceback / DSN /
   driver error text.
3. Be reachable without any auth (load balancers and uptime monitors hit
   it unauthenticated).
4. Be exempt from slowapi's per-IP rate limit — fly's machine health
   check polls every few seconds, so the bucket can't be allowed to fill
   up and starve real traffic.
"""

from __future__ import annotations

from io import StringIO
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from parbaked.app import Parbaked
from parbaked.email import ConsoleEmail


@pytest.fixture
def secrets_file(tmp_path: Path) -> Path:
    return tmp_path / ".parbaked.json"


@pytest.fixture
def db_url(tmp_path: Path) -> str:
    return f"sqlite:///{tmp_path / 'test.db'}"


def _build(secrets_file: Path, db_url: str) -> tuple[FastAPI, Parbaked]:
    app = FastAPI()
    pb = Parbaked(
        app,
        secrets_file=secrets_file,
        database_url=db_url,
        email=ConsoleEmail(buffer=StringIO()),
        banner=False,
    )
    return app, pb


# -------------------- happy path --------------------


def test_health_returns_200_with_db_ok(secrets_file: Path, db_url: str) -> None:
    app, _ = _build(secrets_file, db_url)
    client = TestClient(app)
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json() == {"status": "ok", "db": "ok"}


def test_health_does_not_require_auth(secrets_file: Path, db_url: str) -> None:
    """Load balancers / uptime monitors hit /health without credentials."""
    app, _ = _build(secrets_file, db_url)
    client = TestClient(app)
    # No Authorization / Cookie headers — the request must still succeed.
    r = client.get("/health", headers={})
    assert r.status_code == 200


# -------------------- DB-down branch --------------------


def test_health_returns_503_when_db_unreachable(
    secrets_file: Path, db_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Monkeypatch ``engine.connect`` to raise — the route must catch it,
    return 503 with the structured payload, and NOT include any
    traceback / DSN / driver text in the body.
    """
    app, pb = _build(secrets_file, db_url)

    class _BoomError(RuntimeError):
        pass

    def _raise(*_args: object, **_kwargs: object) -> object:
        raise _BoomError("postgresql://user:hunter2@db.internal/secret unreachable")

    monkeypatch.setattr(pb.engine, "connect", _raise)

    client = TestClient(app)
    r = client.get("/health")
    assert r.status_code == 503
    body = r.json()
    assert body["status"] == "fail"
    assert body["db"] == "fail"
    # Sanitised error: class name only, never the raw repr.
    assert body["error"] == "_BoomError"
    # No traceback / DSN / password leak.
    raw = r.text
    assert "hunter2" not in raw
    assert "Traceback" not in raw
    assert "db.internal" not in raw


# -------------------- rate-limit exemption --------------------


def test_health_is_exempt_from_rate_limit(secrets_file: Path, db_url: str) -> None:
    """Fly's machine health check polls every few seconds; without an
    exemption the per-IP global bucket (default ``100/minute``) would
    eventually 429 the probe and fly would mark the machine unhealthy.
    Hammer the endpoint 100x in a single second — all must come back 200.
    """
    app, _ = _build(secrets_file, db_url)
    client = TestClient(app)
    statuses = [client.get("/health").status_code for _ in range(100)]
    assert statuses == [200] * 100
    assert 429 not in statuses


# -------------------- HEAD probe (#564) --------------------


def test_head_health_returns_200_with_empty_body(
    secrets_file: Path, db_url: str
) -> None:
    """Load balancers and uptime monitors that probe with HEAD (fly's
    machine ``health_check.method = "HEAD"``, Cloudflare, Pingdom,
    UptimeRobot) used to get a 405 because the route was registered
    GET-only and FastAPI / Starlette doesn't auto-route HEAD to GET
    unless HEAD is in the route's methods set. A 405 fail-routes the
    deployment as down.

    HEAD must:
    1. return the same 200 status code as GET on the healthy path,
    2. carry no body (per HTTP spec — Starlette strips it
       automatically once HEAD is in the route's methods).
    """
    app, _ = _build(secrets_file, db_url)
    client = TestClient(app)
    r = client.head("/health")
    assert r.status_code == 200
    assert r.content == b"", (
        f"HEAD must carry no body per HTTP spec, got {r.content!r}"
    )


def test_head_health_returns_503_when_db_unreachable(
    secrets_file: Path, db_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """HEAD must walk the same code path as GET — including the DB ping
    that flips to 503 when the engine raises. Otherwise an uptime probe
    using HEAD would silently miss the DB-down failure mode #419 / #272
    item 3 added the ping to catch.
    """
    app, pb = _build(secrets_file, db_url)

    def _raise(*_args: object, **_kwargs: object) -> object:
        raise RuntimeError("db down")

    monkeypatch.setattr(pb.engine, "connect", _raise)

    client = TestClient(app)
    r = client.head("/health")
    assert r.status_code == 503
    # HEAD must still carry no body (the 503 body would be the
    # sanitised JSON GET returns, stripped on the way out).
    assert r.content == b""


# -------------------- 4B-LOW1 (a31 LOWs): /healthz alias --------------------


def test_healthz_returns_same_payload_as_health(
    secrets_file: Path, db_url: str
) -> None:
    """4B-LOW1 (a31 LOWs) — ``/healthz`` is the Kubernetes / cloud-native
    idiomatic spelling, hit by every k8s probe and most uptime configs.
    Pre-fix, the route wasn't mounted and the SPA fallback caught the
    path and returned ``index.html`` (HTML, 200), so a JSON-consuming
    liveness probe got a stable 200 from a dead-DB deployment. Pin both
    spellings to the same JSON body + status code so the alias stays a
    real alias going forward."""
    app, _ = _build(secrets_file, db_url)
    client = TestClient(app)
    health = client.get("/health")
    healthz = client.get("/healthz")
    assert health.status_code == 200
    assert healthz.status_code == 200
    assert healthz.json() == health.json()
    assert healthz.json() == {"status": "ok", "db": "ok"}


def test_healthz_503_when_db_unreachable(
    secrets_file: Path, db_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The alias must walk the same handler so the DB-down 503 fires on
    both paths. A k8s probe at ``/healthz`` against a dead-DB pod must
    flip to 503, not silently return 200 HTML."""
    app, pb = _build(secrets_file, db_url)

    def _raise(*_args: object, **_kwargs: object) -> object:
        raise RuntimeError("db down")

    monkeypatch.setattr(pb.engine, "connect", _raise)

    client = TestClient(app)
    r = client.get("/healthz")
    assert r.status_code == 503
    body = r.json()
    assert body["status"] == "fail"
    assert body["db"] == "fail"


def test_healthz_supports_head(secrets_file: Path, db_url: str) -> None:
    """HEAD ``/healthz`` must work for the same reasons HEAD ``/health``
    does — k8s + cloud LB probes use HEAD too."""
    app, _ = _build(secrets_file, db_url)
    client = TestClient(app)
    r = client.head("/healthz")
    assert r.status_code == 200


# -------------------- #943: full-shape pin --------------------


def test_healthz_body_shape_pinned_exact_keys(
    secrets_file: Path, db_url: str
) -> None:
    """#943 — ``/healthz`` (and ``/health``, same handler) returns the
    exact two-key body ``{"status": "ok", "db": "ok"}`` on the healthy
    path. The earlier acceptance for the k8s-alias work (#912 / #898)
    left the response-body shape unspecified — pinning it post-hoc here
    so a future refactor that adds a third key (``version``,
    ``uptime``, ...) is caught as a public-contract change.

    The contract is the **exact** set of keys, not a subset — an extra
    field on a load-balancer-polled JSON endpoint is a breaking change
    for downstream consumers that pattern-match the body (some uptime
    monitors do, k8s exec probes do, internal dashboards do). Adding
    a key needs the deprecation cycle from
    ``docs/data-format-guarantees.md``.
    """
    app, _ = _build(secrets_file, db_url)
    client = TestClient(app)

    for path in ("/health", "/healthz"):
        r = client.get(path)
        assert r.status_code == 200, path
        body = r.json()
        # Exact-set assertion — extra keys would slip past a subset check.
        assert set(body.keys()) == {"status", "db"}, (path, body)
        assert body == {"status": "ok", "db": "ok"}, (path, body)


def test_healthz_body_shape_pinned_failure_path(
    secrets_file: Path, db_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#943 — DB-down branch returns the exact three-key body
    ``{"status": "fail", "db": "fail", "error": "<ExceptionClassName>"}``.

    Three-key contract: ``status`` + ``db`` (both literal ``"fail"``)
    plus a sanitised ``error`` carrying ONLY the exception class name —
    never the repr / message / DSN / driver text. Same exact-set
    discipline as the healthy-path pin: extra keys slipping in is a
    breaking change.
    """
    app, pb = _build(secrets_file, db_url)

    class _PinError(RuntimeError):
        pass

    def _raise(*_args: object, **_kwargs: object) -> object:
        raise _PinError("postgres://user:hunter2@db.internal/x")

    monkeypatch.setattr(pb.engine, "connect", _raise)

    client = TestClient(app)
    for path in ("/health", "/healthz"):
        r = client.get(path)
        assert r.status_code == 503, path
        body = r.json()
        assert set(body.keys()) == {"status", "db", "error"}, (path, body)
        assert body == {
            "status": "fail",
            "db": "fail",
            "error": "_PinError",
        }, (path, body)
