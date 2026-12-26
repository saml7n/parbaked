"""Smoke tests for ``examples/`` — each subdirectory must be a runnable
kernel-runtime project, never the deprecated ``Parbaked(app)`` library-mode
shape (#147).

We assert the contract every example has to honour:

* a ``parbaked.toml`` at the root,
* a ``pyproject.toml`` pinning ``parbaked==<some-version>``,
* at least one Python file under ``routes/``,
* every Python file in the example imports cleanly via the same
  loader the kernel runtime uses (``_load_route_module``),
* no example source mentions ``Parbaked(app)`` or
  ``from parbaked import Parbaked`` — those shapes are exactly what
  AGENTS.md tells agents to stop using.

The deployable hobby apps also boot against isolated SQLite files.
"""

from __future__ import annotations

import contextlib
import gc
import os
import re
import shutil
import subprocess
import sys
import tomllib
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlmodel import SQLModel

from parbaked import __version__, eject, runtime
from parbaked.runtime import _load_route_module, create_app
from tests._admin_helpers import admin_login, admin_post

EXAMPLES_DIR = Path(__file__).resolve().parent.parent / "examples"

EXPECTED_EXAMPLES = {
    "minimal",
    "protected_routes",
    "with_resend",
    "per_user_data",
    "with_hooks",
    "custom_emails",
    "bookmark_board",
    "club_rsvp",
}


def _iter_example_dirs() -> Iterator[Path]:
    for child in sorted(EXAMPLES_DIR.iterdir()):
        if child.is_dir() and (child / "parbaked.toml").exists():
            yield child


EXAMPLE_DIRS = list(_iter_example_dirs())


def test_expected_examples_present() -> None:
    """Catch a delete-by-mistake before the rest of the suite fans out
    per-example and produces a wall of unrelated failures."""
    found = {p.name for p in EXAMPLE_DIRS}
    assert found == EXPECTED_EXAMPLES, (
        f"examples directory drift — expected {EXPECTED_EXAMPLES}, found {found}"
    )


@pytest.mark.parametrize("example", EXAMPLE_DIRS, ids=lambda p: p.name)
def test_example_has_required_files(example: Path) -> None:
    """Every example is a complete kernel-runtime project shape."""
    assert (example / "parbaked.toml").is_file(), f"{example.name} is missing parbaked.toml"
    assert (example / "pyproject.toml").is_file(), f"{example.name} is missing pyproject.toml"
    routes_dir = example / "routes"
    assert routes_dir.is_dir(), f"{example.name} is missing routes/"
    py_files = [p for p in routes_dir.rglob("*.py") if not p.name.startswith("_")]
    assert py_files, f"{example.name}/routes/ has no route files"


@pytest.mark.parametrize("example", EXAMPLE_DIRS, ids=lambda p: p.name)
def test_example_pyproject_pins_parbaked(example: Path) -> None:
    """``pyproject.toml`` MUST pin ``parbaked==<some-version>`` so a
    user copy-pasting the example always gets a known-good combination.

    We check the *current* ``__version__`` because the policy in
    ``examples/README.md`` is "bump these in lockstep with the top-level
    package version" — anything older is a stale example."""
    pyproject = example / "pyproject.toml"
    data = tomllib.loads(pyproject.read_text())
    deps = data.get("project", {}).get("dependencies", [])
    pinned = [d for d in deps if re.match(r"^parbaked==", d)]
    assert pinned, f"{example.name}/pyproject.toml must pin parbaked==<version>, got {deps}"
    # Pin must match the live package version — otherwise the example
    # claims to be for a version that doesn't exist anywhere yet.
    expected = f"parbaked=={__version__}"
    assert pinned[0] == expected, (
        f"{example.name}/pyproject.toml pins {pinned[0]} but parbaked.__version__ "
        f"is {__version__}. Bump the example in lockstep."
    )


@pytest.mark.parametrize("example", EXAMPLE_DIRS, ids=lambda p: p.name)
def test_example_routes_import_cleanly(example: Path, isolated_example_models: None) -> None:
    """Run each ``routes/*.py`` through the same loader the kernel
    runtime uses (``_load_route_module``). If a route file has a syntax
    error or a missing import, ``parbaked dev`` would also blow up at
    boot — surfacing the failure here keeps examples honest.

    We cd into the example dir so that intra-example imports
    (``from models import UserProfile`` etc.) resolve. The kernel
    runtime adds cwd to sys.path the same way."""
    routes_dir = example / "routes"
    prev_cwd = Path.cwd()
    added_to_path = False
    try:
        os.chdir(example)
        if str(example) not in sys.path:
            sys.path.insert(0, str(example))
            added_to_path = True

        for py_file in sorted(routes_dir.rglob("*.py")):
            if py_file.name.startswith("_"):
                continue
            rel = py_file.relative_to(routes_dir)
            module_name = f"parbaked_example_{example.name}__" + ".".join(
                p.replace("-", "_") for p in rel.with_suffix("").parts
            )
            try:
                _load_route_module(py_file, module_name)
            except Exception as exc:  # noqa: BLE001
                pytest.fail(f"{py_file.relative_to(EXAMPLES_DIR)} failed to import: {exc}")
            finally:
                sys.modules.pop(module_name, None)
    finally:
        if added_to_path:
            with contextlib.suppress(ValueError):
                sys.path.remove(str(example))
        os.chdir(prev_cwd)


@pytest.fixture
def isolated_example_models() -> Iterator[None]:
    def is_example_module(name: str) -> bool:
        return name in {"models", "parbaked_consumer_hooks"} or name.startswith(
            ("models.", "parbaked_routes_")
        )

    existing_modules = {
        name: module for name, module in sys.modules.copy().items() if is_example_module(name)
    }
    tables = set(SQLModel.metadata.tables)
    for name in existing_modules:
        del sys.modules[name]
    try:
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(runtime, "_active", runtime._active)
            yield
    finally:
        for name in tuple(sys.modules):
            if is_example_module(name):
                del sys.modules[name]
        sys.modules.update(existing_modules)
        for name in set(SQLModel.metadata.tables) - tables:
            SQLModel.metadata.remove(SQLModel.metadata.tables[name])
        gc.collect()


_FORBIDDEN_PATTERNS = (
    re.compile(r"\bParbaked\s*\(\s*app\b"),
    re.compile(r"from\s+parbaked\s+import\s+(?:[^\n]*,\s*)?Parbaked\b"),
)


@pytest.mark.parametrize("example", EXAMPLE_DIRS, ids=lambda p: p.name)
def test_example_does_not_use_deprecated_library_mode(example: Path) -> None:
    """The whole point of the rewrite — no example may use the v0.7/v0.8
    ``Parbaked(app)`` library-mode shape AGENTS.md explicitly tells
    agents to stop using."""
    for py_file in sorted(example.rglob("*.py")):
        source = py_file.read_text()
        for pattern in _FORBIDDEN_PATTERNS:
            assert not pattern.search(source), (
                f"{py_file.relative_to(EXAMPLES_DIR)} uses the deprecated "
                f"library-mode pattern matching {pattern.pattern!r} — "
                "rewrite as a kernel-runtime project (see AGENTS.md)."
            )


@pytest.fixture(params=["bookmark_board", "club_rsvp"])
def hobby_example(request: pytest.FixtureRequest) -> Path:
    return EXAMPLES_DIR / request.param


def test_hobby_example_deploy_files(hobby_example: Path) -> None:
    assert (hobby_example / "README.md").is_file()
    fly = tomllib.loads((hobby_example / "fly.toml").read_text())
    assert fly["mounts"] == [{"source": "parbaked_data", "destination": "/data"}]
    assert fly["http_service"]["checks"][0]["path"] == "/health"
    assert fly["env"]["PARBAKED_DATABASE_URL"] == "sqlite:////data/parbaked.db"
    assert "--no-proxy-headers" in (hobby_example / "Dockerfile").read_text()


ADMIN_PASSWORD = "synthetic-admin-password"


@pytest.fixture
def hobby_app(
    request: pytest.FixtureRequest,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    isolated_example_models: None,
) -> Iterator[TestClient]:
    example = shutil.copytree(
        EXAMPLES_DIR / request.param,
        tmp_path / request.param,
        ignore=shutil.ignore_patterns(".env", ".parbaked.json", ".venv", "__pycache__", "*.db*"),
    )
    monkeypatch.setenv("PARBAKED_DATABASE_URL", f"sqlite:///{tmp_path / 'hobby.db'}")
    monkeypatch.setenv("PARBAKED_ADMIN_PASSWORD", ADMIN_PASSWORD)
    monkeypatch.syspath_prepend(str(example))
    with TestClient(create_app(config_path=example / "parbaked.toml")) as client:
        assert client.get("/health").status_code == 200
        page = client.get("/")
        assert page.status_code == 200
        assert page.headers["content-type"].startswith("text/html")
        assert "Request access" in page.text
        assert '<script type="module" src="/app.js"></script>' in page.text
        script = client.get("/app.js")
        assert script.status_code == 200
        assert script.headers["content-type"].startswith("text/javascript")
        yield client


def member_headers(client: TestClient, name: str) -> dict[str, str]:
    credentials = {"email": f"{name}@example.com", "password": "synthetic-member-password"}
    signup = client.post("/auth/signup", json={"name": name, **credentials})
    assert signup.status_code == 201, signup.text
    assert client.post("/auth/login", json=credentials).status_code == 403
    assert admin_login(client, ADMIN_PASSWORD).status_code == 303
    assert admin_post(client, f"/auth/admin/{signup.json()['user_id']}/approve").status_code == 303
    login = client.post("/auth/login", json=credentials)
    assert login.status_code == 200, login.text
    return {"Authorization": f"Bearer {login.json()['access_token']}"}


@pytest.mark.parametrize("hobby_app", ["bookmark_board"], indirect=True)
def test_bookmark_board(hobby_app: TestClient) -> None:
    link = {"title": "Example", "url": "https://example.com/", "note": "Read later"}
    assert hobby_app.get("/bookmarks/").status_code == 401
    assert hobby_app.post("/bookmarks/", json=link).status_code == 401
    assert hobby_app.delete("/bookmarks/1").status_code == 401

    owner = member_headers(hobby_app, "owner")
    guest = member_headers(hobby_app, "guest")
    assert hobby_app.get("/bookmarks/", headers=owner).json() == []
    assert (
        hobby_app.post(
            "/bookmarks/", json={**link, "url": "javascript:alert(1)"}, headers=owner
        ).status_code
        == 422
    )
    created = hobby_app.post("/bookmarks/", json=link, headers=owner)
    assert created.status_code == 201, created.text
    bookmark = created.json()
    assert bookmark["can_delete"]
    assert bookmark["created_at"]
    assert datetime.fromisoformat(bookmark["created_at"]).utcoffset() == UTC.utcoffset(None)
    assert {key: bookmark[key] for key in link} == link
    assert hobby_app.get("/bookmarks/", headers=guest).json() == [{**bookmark, "can_delete": False}]

    path = f"/bookmarks/{bookmark['id']}"
    assert hobby_app.delete(path, headers=guest).status_code == 403
    assert hobby_app.delete(path, headers=owner).status_code == 204
    assert hobby_app.delete(path, headers=owner).status_code == 404
    assert hobby_app.get("/bookmarks/", headers=guest).json() == []

    assert hobby_app.post("/bookmarks/", json=link, headers=owner).status_code == 201
    assert (
        hobby_app.post(
            "/bookmarks/", json={**link, "title": "Keep this"}, headers=guest
        ).status_code
        == 201
    )
    assert hobby_app.delete("/auth/me", headers=owner).status_code == 204
    assert [item["title"] for item in hobby_app.get("/bookmarks/", headers=guest).json()] == [
        "Keep this"
    ]


@pytest.mark.parametrize("hobby_app", ["club_rsvp"], indirect=True)
def test_club_rsvp(hobby_app: TestClient) -> None:
    event = {"title": "First club meeting", "day": "2030-06-08"}
    assert hobby_app.get("/events/").status_code == 401
    assert hobby_app.post("/events/", json=event).status_code == 401
    assert hobby_app.post("/events/1/rsvp", json={"status": "going"}).status_code == 401

    first = member_headers(hobby_app, "first")
    second = member_headers(hobby_app, "second")
    assert hobby_app.get("/events/", headers=first).json() == []
    assert hobby_app.post("/events/", json=event, headers=first).status_code == 403
    assert hobby_app.post("/events/", json=event).status_code == 403
    for site in ("cross-site", "same-site"):
        assert (
            hobby_app.post("/events/", json=event, headers={"Sec-Fetch-Site": site}).status_code
            == 403
        )
    assert (
        hobby_app.post(
            "/events/", json=event, headers={"Authorization": "Basic unused"}
        ).status_code
        == 403
    )
    created = hobby_app.post("/events/", json=event, headers={"Sec-Fetch-Site": "same-origin"})
    assert created.status_code == 201, created.text
    event = created.json()
    path = f"/events/{event['id']}/rsvp"
    assert hobby_app.get("/events/", headers=first).json() == [
        {**event, "counts": {"going": 0, "maybe": 0, "no": 0}, "my_status": None}
    ]
    assert hobby_app.post(path, json={"status": "invalid"}, headers=first).status_code == 422
    assert (
        hobby_app.post("/events/999/rsvp", json={"status": "going"}, headers=first).status_code
        == 404
    )

    for headers, status in [(first, "going"), (second, "no"), (first, "maybe")]:
        rsvp = hobby_app.post(path, json={"status": status}, headers=headers)
        assert rsvp.status_code == 200, rsvp.text
        assert rsvp.json() == {"status": status}
    counts = {"going": 0, "maybe": 1, "no": 1}
    assert hobby_app.get("/events/", headers=first).json() == [
        {**event, "counts": counts, "my_status": "maybe"}
    ]
    assert hobby_app.get("/events/", headers=second).json() == [
        {**event, "counts": counts, "my_status": "no"}
    ]
    assert hobby_app.delete("/auth/me", headers=first).status_code == 204
    assert hobby_app.get("/events/", headers=second).json() == [
        {**event, "counts": {"going": 0, "maybe": 0, "no": 1}, "my_status": "no"}
    ]


@pytest.mark.parametrize("hobby_app", ["bookmark_board", "club_rsvp"], indirect=True)
def test_standalone_hobby_export(
    hobby_app: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = hobby_app.app.state.parbaked.config
    project = next(tmp_path.glob("*/parbaked.toml")).parent
    monkeypatch.chdir(project)
    export = eject(project / "export", config=config, standalone=True)
    script = """
import sys
from importlib.abc import MetaPathFinder

class NoParbaked(MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname.split(".")[0] == "parbaked":
            raise ModuleNotFoundError(fullname)

sys.meta_path.insert(0, NoParbaked())
from fastapi.testclient import TestClient
from main import create_app

with TestClient(create_app()) as client:
    endpoint = sys.argv[1]
    assert client.get("/health").status_code == 200
    assert '<script type="module" src="/app.js"></script>' in client.get("/").text
    assert client.get("/app.js").headers["content-type"].startswith("text/javascript")
    assert client.get(endpoint).status_code == 401

    credentials = {"email": "member@example.com", "password": "synthetic-member-password"}
    admin = client.post("/auth/admin/login", json={"password": "synthetic-admin-password"})
    assert admin.status_code == 200, admin.text
    admin_headers = {"Authorization": "Bearer " + admin.json()["access_token"]}
    signup = client.post("/auth/signup", json={"name": "Member", **credentials})
    assert signup.status_code == 201, signup.text
    approval = client.post("/admin/api/users/member@example.com/approve", headers=admin_headers)
    assert approval.status_code == 200, approval.text
    login = client.post("/auth/login", json=credentials)
    assert login.status_code == 200, login.text
    member = {"Authorization": "Bearer " + login.json()["access_token"]}
    assert client.get(endpoint, headers=member).json() == []

    if endpoint == "/bookmarks/":
        bookmark = {"title": "Example", "url": "https://example.com/"}
        created = client.post(endpoint, json=bookmark, headers=member)
        assert created.status_code == 201, created.text
    else:
        event = {"title": "Club meetup", "day": "2030-06-08"}
        created = client.post(endpoint, json=event, headers=admin_headers)
        assert created.status_code == 201, created.text
        rsvp = client.post(
            f"/events/{created.json()['id']}/rsvp", json={"status": "going"}, headers=member
        )
        assert rsvp.status_code == 200, rsvp.text
    assert len(client.get(endpoint, headers=member).json()) == 1
"""
    endpoint = "/bookmarks/" if project.name == "bookmark_board" else "/events/"
    result = subprocess.run(
        [sys.executable, "-c", script, endpoint],
        cwd=export,
        env={**os.environ, "DATABASE_URL": "sqlite:///./standalone.db", "PYTHONPATH": ""},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
