"""Regression tests for #801 (no os.chdir in create_app) and #802 (route sys.modules isolation)."""

from __future__ import annotations

import os
import sys
import textwrap
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from parbaked.runtime import create_app


def _write_project(
    root: Path,
    *,
    app_name: str,
    tag: str,
    route_rel: str = "api/users.py",
    with_frontend: bool = False,
) -> None:
    root.mkdir(parents=True, exist_ok=True)
    toml_lines = [
        f'app_name = "{app_name}"',
        'app_url = "http://testserver"',
        'admin_email = "admin@example.com"',
        'database_url = "sqlite:///./parbaked.db"',
    ]
    if with_frontend:
        toml_lines.extend(["", "[frontend]", 'source_dir = "web"'])
        web_dir = root / "web"
        web_dir.mkdir(exist_ok=True)
        (web_dir / "index.html").write_text(f"<html><body>{tag}</body></html>", encoding="utf-8")
    (root / "parbaked.toml").write_text("\n".join(toml_lines) + "\n", encoding="utf-8")
    (root / ".env").write_text(
        f"PARBAKED_JWT_SECRET={tag}-jwt-secret-at-least-32-bytes-long-0000\n"
        f"PARBAKED_APPROVAL_TOKEN_SECRET={tag}-approval-secret-at-least-32-bytes-0000\n",
        encoding="utf-8",
    )

    route_file = root / "routes" / route_rel
    route_file.parent.mkdir(parents=True, exist_ok=True)
    route_file.write_text(
        textwrap.dedent(
            f"""
            from fastapi import APIRouter

            APP_TAG = {tag!r}
            router = APIRouter()


            @router.get("/")
            def whoami():
                return {{"tag": APP_TAG, "module": __name__}}
            """
        ).lstrip(),
        encoding="utf-8",
    )


def test_create_app_does_not_call_os_chdir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    hermetic_parbaked_env: None,
) -> None:
    """#801: create_app(config_path=...) must never mutate process-global cwd."""
    outside = tmp_path / "outside"
    outside.mkdir()
    project = tmp_path / "proj_a"
    _write_project(project, app_name="NoChdirApp", tag="alpha", with_frontend=True)
    (project / "hooks.py").write_text(
        "def on_signup(user):\n    pass\n",
        encoding="utf-8",
    )

    monkeypatch.chdir(outside)
    before_cwd = Path.cwd()

    def _forbid_chdir(path: object) -> None:
        raise AssertionError(f"os.chdir({path!r}) must not be called during create_app")

    monkeypatch.setattr(os, "chdir", _forbid_chdir)

    app = create_app(config_path=project, banner=False)
    assert Path.cwd() == before_cwd

    pb = app.state.parbaked
    assert pb.config.app_name == "NoChdirApp"
    assert pb.config.jwt_secret.startswith("alpha-jwt-secret")
    assert pb._secrets_file.resolve() == (project / ".parbaked.json").resolve()
    assert (project / "parbaked.db").exists()
    assert not (outside / "parbaked.db").exists()
    assert not (outside / ".parbaked.json").exists()

    client = TestClient(app)
    resp = client.get("/api/users/")
    assert resp.status_code == 200
    assert resp.json()["tag"] == "alpha"

    front = client.get("/")
    assert front.status_code == 200
    assert "alpha" in front.text


def test_two_apps_same_route_layout_do_not_collide_in_sys_modules(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    hermetic_parbaked_env: None,
) -> None:
    """#802: two apps sharing routes/api/users.py get distinct sys.modules entries."""
    outside = tmp_path / "outside"
    outside.mkdir()
    proj_a = tmp_path / "app_a"
    proj_b = tmp_path / "app_b"
    _write_project(proj_a, app_name="AppA", tag="app-a")
    _write_project(proj_b, app_name="AppB", tag="app-b")

    monkeypatch.chdir(outside)

    app_a = create_app(config_path=proj_a, banner=False)
    app_b = create_app(config_path=proj_b, banner=False)

    data_a = TestClient(app_a).get("/api/users/").json()
    data_b = TestClient(app_b).get("/api/users/").json()

    assert data_a["tag"] == "app-a"
    assert data_b["tag"] == "app-b"
    assert data_a["module"] != data_b["module"]
    assert data_a["module"].startswith("parbaked_routes_")
    assert data_b["module"].startswith("parbaked_routes_")
    assert data_a["module"] in sys.modules
    assert data_b["module"] in sys.modules
    assert sys.modules[data_a["module"]].APP_TAG == "app-a"
    assert sys.modules[data_b["module"]].APP_TAG == "app-b"


def test_create_app_concurrent_multi_app_boot_isolation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    hermetic_parbaked_env: None,
) -> None:
    """#801 + #802: concurrent create_app calls stay isolated in config, routes, DB, frontend."""
    outside = tmp_path / "outside"
    outside.mkdir()
    projects = []
    for idx in range(4):
        proj = tmp_path / f"concurrent_app_{idx}"
        _write_project(
            proj,
            app_name=f"ConcurrentApp{idx}",
            tag=f"tag-{idx}",
            with_frontend=True,
        )
        projects.append((idx, proj))

    monkeypatch.chdir(outside)
    before_cwd = Path.cwd()

    def _boot(item: tuple[int, Path]):
        idx, proj = item
        app = create_app(config_path=proj, banner=False)
        return idx, app

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(_boot, projects))

    assert Path.cwd() == before_cwd
    seen_modules: set[str] = set()
    for idx, app in results:
        assert app.state.parbaked.config.app_name == f"ConcurrentApp{idx}"
        client = TestClient(app)
        payload = client.get("/api/users/").json()
        assert payload["tag"] == f"tag-{idx}"
        assert payload["module"] not in seen_modules
        seen_modules.add(payload["module"])
        assert f"tag-{idx}" in client.get("/").text


def test_failed_route_import_cleans_up_sys_modules(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    hermetic_parbaked_env: None,
) -> None:
    """#802: a failing route module does not leave a partial entry in sys.modules."""
    proj = tmp_path / "broken_app"
    _write_project(proj, app_name="BrokenApp", tag="broken")
    (proj / "routes" / "api" / "users.py").write_text(
        "raise ValueError('boom during import')\n",
        encoding="utf-8",
    )

    monkeypatch.chdir(tmp_path)
    before_keys = {k for k in sys.modules if k.startswith("parbaked_routes_")}

    with pytest.raises(RuntimeError, match="boom during import"):
        create_app(config_path=proj, banner=False)

    after_keys = {k for k in sys.modules if k.startswith("parbaked_routes_")}
    assert after_keys == before_keys


def test_same_project_restart_keeps_stable_route_module_name(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    hermetic_parbaked_env: None,
) -> None:
    """#802: restarting the same app preserves route __name__ for durable queue function_ref."""
    outside = tmp_path / "outside"
    outside.mkdir()
    proj = tmp_path / "restart_app"
    _write_project(proj, app_name="RestartApp", tag="restart")

    monkeypatch.chdir(outside)
    app_1 = create_app(config_path=proj, banner=False)
    app_2 = create_app(config_path=proj, banner=False)

    mod_1 = TestClient(app_1).get("/api/users/").json()["module"]
    mod_2 = TestClient(app_2).get("/api/users/").json()["module"]
    assert mod_1 == mod_2
    assert mod_1.startswith("parbaked_routes_app_")


def test_create_app_resolves_explicit_sqlite_driver_relative_url(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    hermetic_parbaked_env: None,
) -> None:
    """#801: explicit SQLite driver URLs (sqlite+pysqlite:///./...) resolve under project_root."""
    outside = tmp_path / "outside"
    outside.mkdir()
    proj = tmp_path / "pysqlite_app"
    _write_project(proj, app_name="PySqliteApp", tag="pysqlite")
    (proj / "parbaked.toml").write_text(
        'app_name = "PySqliteApp"\n'
        'app_url = "http://testserver"\n'
        'admin_email = "admin@example.com"\n'
        'database_url = "sqlite+pysqlite:///./custom.db"\n',
        encoding="utf-8",
    )

    monkeypatch.chdir(outside)
    create_app(config_path=proj, banner=False)

    assert (proj / "custom.db").exists()
    assert not (outside / "custom.db").exists()


def test_create_app_resolves_relative_sqlite_file_uri(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    hermetic_parbaked_env,  # noqa: ARG001
) -> None:
    """Relative SQLite ``file:`` URIs resolve against project_root, not cwd (#801)."""
    from parbaked.app import _resolve_relative_sqlite_url

    outside = tmp_path / "outside"
    outside.mkdir()
    proj = tmp_path / "proj_uri"
    _write_project(proj, app_name="URI App", tag="uri")
    (proj / "parbaked.toml").write_text(
        'database_url = "sqlite:///file:relative-uri.db?mode=rwc&uri=true"\n',
        encoding="utf-8",
    )

    monkeypatch.chdir(outside)
    create_app(config_path=proj, banner=False)

    assert (proj / "relative-uri.db").exists()
    assert not (outside / "relative-uri.db").exists()

    # In-memory and absolute file: URIs must remain untouched.
    mem_uri = "sqlite:///file:memdb?mode=memory&cache=shared&uri=true"
    assert _resolve_relative_sqlite_url(mem_uri, proj) == mem_uri
    abs_uri = f"sqlite:///file:{(tmp_path / 'abs.db').resolve()}?mode=rwc&uri=true"
    assert _resolve_relative_sqlite_url(abs_uri, proj) == abs_uri


def test_worker_resolves_legacy_parbaked_routes_job_function_ref(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    hermetic_parbaked_env,  # noqa: ARG001
) -> None:
    """Pending jobs persisted before #802 under ``parbaked_routes.<mod>.<fn>``
    still execute after upgrade when a single app registers that route."""
    import json

    from sqlmodel import Session

    from parbaked.queue import _REGISTRY, JobRecord, JobWorker

    outside = tmp_path / "outside"
    outside.mkdir()
    proj = tmp_path / "proj_legacy_job"
    _write_project(proj, app_name="Legacy Job App", tag="legacy")
    marker = proj / "ran.txt"
    (proj / "routes" / "items.py").write_text(
        f"""\
from pathlib import Path
from fastapi import APIRouter
from parbaked.queue import register

router = APIRouter()

@register
def process_order(order_id: int) -> None:
    Path({str(marker)!r}).write_text(str(order_id), encoding="utf-8")
""",
        encoding="utf-8",
    )

    saved_registry = dict(_REGISTRY)
    _REGISTRY.clear()
    try:
        monkeypatch.chdir(outside)
        app = create_app(config_path=proj, banner=False)
        if getattr(app.state, "parbaked_worker", None) is not None:
            app.state.parbaked_worker.stop()
        engine = app.state.parbaked.engine

        with Session(engine) as session:
            job = JobRecord(
                function_ref="parbaked_routes.items.process_order",
                args_json=json.dumps({"order_id": 42}),
                status="pending",
            )
            session.add(job)
            session.commit()
            session.refresh(job)
            job_id = job.id

        worker = JobWorker(engine)
        assert worker._tick() is True

        with Session(engine) as session:
            updated = session.get(JobRecord, job_id)
            assert updated is not None
            assert updated.status == "done"
            assert updated.last_error is None
        assert marker.read_text(encoding="utf-8") == "42"
    finally:
        _REGISTRY.clear()
        _REGISTRY.update(saved_registry)
