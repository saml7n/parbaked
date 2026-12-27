"""Regression tests for the optional seed.py fixture convention (#1029)."""

from __future__ import annotations

import importlib
import json
import os
import sqlite3
import subprocess
import sys
import sysconfig
import venv
from contextlib import closing
from pathlib import Path
from typing import get_type_hints

import pytest
from fastapi.testclient import TestClient
from sqlmodel import SQLModel
from typer.testing import CliRunner

from parbaked import backup
from parbaked.auth.models import User
from parbaked.auth.passwords import verify_password
from parbaked.cli.main import app, cli_entry
from parbaked.config import ParbakedConfig
from parbaked.mcp import server as mcp
from parbaked.migrations import LATEST_VERSION
from parbaked.runtime import create_app
from parbaked.seed import ensure_user, run_seed

pytestmark = pytest.mark.usefixtures("hermetic_parbaked_env")
runner = CliRunner()


def test_ensure_user_return_type_resolves() -> None:
    assert get_type_hints(ensure_user)["return"] == tuple[User, bool]


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "parbaked.toml").write_text('app_name = "seed-test"\n', encoding="utf-8")
    return tmp_path


def _cli_json(*args: str, fail: bool = False) -> dict:
    result = runner.invoke(app, ["seed", *args, "--json"])
    assert result.exit_code == int(fail), result.output
    if fail:
        assert result.stdout == ""
    payload = json.loads(result.stderr if fail else result.stdout)
    assert payload["ok"] is not fail
    return payload


def _run_python(project: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, *args],
        cwd=project,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def test_idempotent_seed_creates_and_preserves_fixtures(project: Path) -> None:
    (project / "models.py").write_text(
        "from sqlmodel import Field, SQLModel\n"
        "from uuid import UUID\n"
        "class SeedNote(SQLModel, table=True):\n"
        "    owner_id: UUID = Field(primary_key=True, foreign_key='users.id')\n"
        "    title: str\n",
        encoding="utf-8",
    )
    (project / "seed.py").write_text(
        "from parbaked.seed import ensure_user, get_or_create\n"
        "def seed(session):\n"
        "    from models import SeedNote\n"
        "    user, user_created = ensure_user(session, ' Demo@Example.test ', name='Demo')\n"
        "    assert user.approved_at >= user.created_at\n"
        "    assert user.email_verified_at >= user.created_at\n"
        "    _, note_created = get_or_create(session, SeedNote, owner_id=user.id, "
        "defaults={'title': 'Welcome'})\n"
        "    ensure_user(session, 'pending@example.test', status='pending', verified=False)\n"
        "    return {'user': user_created, 'note': note_created}\n",
        encoding="utf-8",
    )

    previous_models = sys.modules.get("models")
    try:
        first = _cli_json()
        assert first == {
            "ok": True,
            "seed_file": str(project / "seed.py"),
            "database": "sqlite:///./parbaked.db",
            "result": {"user": True, "note": True},
        }
        with closing(sqlite3.connect(project / "parbaked.db")) as db:
            user_id, password_hash, status, verified_at = db.execute(
                "SELECT id, password_hash, status, email_verified_at FROM users WHERE email = ?",
                ("demo@example.test",),
            ).fetchone()
            assert status == "active"
            assert verified_at is not None
            assert verify_password("password123", password_hash)
            assert db.execute(
                "SELECT status, email_verified_at FROM users WHERE email = 'pending@example.test'"
            ).fetchone() == ("pending", None)
            assert db.execute(
                "SELECT status, approved_at FROM users ORDER BY status"
            ).fetchall() == [
                ("active", verified_at),
                ("pending", None),
            ]
            with db:
                db.execute("UPDATE users SET name = 'Changed' WHERE id = ?", (user_id,))
                db.execute("UPDATE seednote SET title = 'Edited'")

            second = _cli_json()
            assert second["result"] == {"user": False, "note": False}
            assert db.execute("SELECT COUNT(*) FROM users").fetchone() == (2,)
            assert db.execute("SELECT owner_id, title FROM seednote").fetchall() == [
                (user_id, "Edited")
            ]
            assert db.execute(
                "SELECT name, password_hash, email_verified_at FROM users WHERE id = ?", (user_id,)
            ).fetchone() == ("Changed", password_hash, verified_at)
            assert db.execute("SELECT version FROM _parbaked_schema_version").fetchone() == (
                LATEST_VERSION(),
            )
    finally:
        if previous_models is None:
            sys.modules.pop("models", None)
        else:
            sys.modules["models"] = previous_models
        if "seednote" in SQLModel.metadata.tables:
            SQLModel.metadata.remove(SQLModel.metadata.tables["seednote"])


def test_ensure_user_reuses_mixed_case_email(project: Path) -> None:
    (project / "seed.py").write_text(
        "from parbaked.seed import ensure_user\n"
        "def seed(session):\n"
        "    user, created = ensure_user(session, ' Demo@example.COM ', name='Original')\n"
        "    return {'id': str(user.id), 'email': user.email, 'created': created}\n",
        encoding="utf-8",
    )
    first = _cli_json()["result"]
    assert first["created"] is True
    with closing(sqlite3.connect(project / "parbaked.db")) as db, db:
        db.execute("UPDATE users SET email = 'DeMo@Example.com'")
    assert _cli_json()["result"] == {
        "id": first["id"],
        "email": "DeMo@Example.com",
        "created": False,
    }


def test_zero_arg_hook_can_return_nothing_and_print_without_polluting_json(
    project: Path,
) -> None:
    (project / "seed.py").write_text(
        "print('loading fixtures')\ndef seed():\n    print('running fixtures')\n",
        encoding="utf-8",
    )
    result = runner.invoke(app, ["seed", "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["result"] is None
    assert result.stderr == ""


def test_json_hook_error_does_not_mix_prints_with_stderr(project: Path) -> None:
    (project / "seed.py").write_text(
        "print('loading fixtures')\n"
        "def seed():\n"
        "    print('running fixtures')\n"
        "    raise RuntimeError('fixture aborted')\n",
        encoding="utf-8",
    )
    result = _run_python(
        project, "-c", "from parbaked.cli.main import cli_entry; cli_entry()", "seed", "--json"
    )
    assert result.returncode == 1, result
    assert result.stdout == ""
    assert json.loads(result.stderr) == {"ok": False, "error": "Seed failed: fixture aborted"}


@pytest.mark.parametrize(
    "command",
    [
        ("from parbaked.cli.main import cli_entry; cli_entry()", "seed", "--json"),
        ("import json; from parbaked.mcp.server import tool_seed; print(json.dumps(tool_seed()))",),
    ],
    ids=["cli", "mcp-tool"],
)
def test_child_stdout_does_not_pollute_json(project: Path, command: tuple[str, ...]) -> None:
    (project / "seed.py").write_text(
        "import subprocess, sys\n"
        "def seed():\n"
        "    subprocess.run([sys.executable, '-c', \"print('child noise')\"], check=True)\n"
        "    return 'seed result'\n",
        encoding="utf-8",
    )
    result = _run_python(project, "-c", *command)
    assert result.returncode == 0, result
    payload = json.loads(result.stdout)
    assert payload["ok"] is True
    assert payload["result"] == "seed result"
    assert "child noise" not in result.stderr


def test_seed_human_output(project: Path) -> None:
    (project / "seed.py").write_text("def seed(session):\n    pass\n", encoding="utf-8")
    result = runner.invoke(app, ["seed"])
    assert result.exit_code == 0, result.output
    assert "Ran seed hook" in result.stdout


@pytest.mark.parametrize("raises", [False, True])
def test_seed_quiet_preserves_worker_stderr(project: Path, raises: bool) -> None:
    (project / "seed.py").write_text(
        "import sys\n"
        "def seed():\n"
        "    print('fixture progress')\n"
        "    print('fixture warning', file=sys.stderr)\n"
        + ("    raise RuntimeError('fixture aborted')\n" if raises else ""),
        encoding="utf-8",
    )
    result = _run_python(
        project, "-c", "from parbaked.cli.main import cli_entry; cli_entry()", "-q", "seed"
    )
    assert result.returncode == int(raises), result
    assert result.stdout == ""
    assert "fixture warning" in result.stderr
    assert ("fixture aborted" in result.stderr) == raises


def test_outside_project_error_matches_mcp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    payload = _cli_json(fail=True)
    assert payload == mcp.tool_seed()
    assert "parbaked.toml" in payload["error"]
    assert "parbaked seed" in payload["error"]


@pytest.mark.parametrize("directory", [False, True])
def test_missing_seed_file(project: Path, directory: bool) -> None:
    if directory:
        (project / "seed.py").mkdir()
    payload = _cli_json(fail=True)
    assert payload == mcp.tool_seed()
    assert str(project / "seed.py") in payload["error"]
    assert "def seed(session)" in payload["error"]
    assert not (project / "parbaked.db").exists()


@pytest.mark.parametrize(
    ("source", "message"),
    [
        ("def seed(:\n", "invalid syntax"),
        ("import no_such_fixture_module\n", "no_such_fixture_module"),
        ("raise SystemExit('fixture import aborted')\n", "fixture import aborted"),
        ("message = 'nothing to run'\n", "must define a synchronous seed"),
        ("seed = True\n", "must define a synchronous seed"),
        ("async def seed(session):\n    pass\n", "must define a synchronous seed"),
        ("def seed(session, extra):\n    pass\n", "must define seed(session) or seed()"),
    ],
)
def test_invalid_seed_file(project: Path, source: str, message: str) -> None:
    target = project / "seed.py"
    target.write_text(source, encoding="utf-8")
    error = _cli_json(fail=True)["error"]
    assert str(target) in error
    assert message in error
    assert "parbaked_consumer_seed" not in sys.modules
    assert not (project / "parbaked.db").exists()


def test_hook_error_rolls_back_flushed_inserts(project: Path) -> None:
    (project / "seed.py").write_text(
        "from parbaked.seed import ensure_user\n"
        "def seed(session):\n"
        "    ensure_user(session, 'demo@example.test')\n"
        "    raise RuntimeError('fixture aborted')\n",
        encoding="utf-8",
    )
    assert _cli_json(fail=True)["error"] == "Seed failed: fixture aborted"
    with closing(sqlite3.connect(project / "parbaked.db")) as db:
        assert db.execute("SELECT COUNT(*) FROM users").fetchone() == (0,)


@pytest.mark.parametrize("end_hook_transaction", ["savepoint", "commit"])
@pytest.mark.parametrize("raises", [False, True])
def test_seed_owns_outer_transaction(
    project: Path, end_hook_transaction: str, raises: bool
) -> None:
    before_insert = (
        "    session.connection().exec_driver_sql('SAVEPOINT fixture')\n"
        if end_hook_transaction == "savepoint"
        else ""
    )
    after_insert = (
        "    session.connection().exec_driver_sql('RELEASE SAVEPOINT fixture')\n"
        if end_hook_transaction == "savepoint"
        else "    session.commit()\n"
    )
    finish = "    raise RuntimeError('fixture aborted')\n" if raises else ""
    (project / "seed.py").write_text(
        "from parbaked.seed import ensure_user\n"
        "def seed(session):\n"
        f"{before_insert}"
        "    ensure_user(session, 'demo@example.com')\n"
        f"{after_insert}{finish}",
        encoding="utf-8",
    )
    payload = _cli_json(fail=raises)
    if raises:
        assert payload["error"] == "Seed failed: fixture aborted"
    with closing(sqlite3.connect(project / "parbaked.db")) as db:
        assert db.execute("SELECT COUNT(*) FROM users").fetchone() == (int(not raises),)


@pytest.mark.parametrize("sqlite_uri", [False, True])
def test_seed_respects_restore_lock(
    project: Path, monkeypatch: pytest.MonkeyPatch, sqlite_uri: bool
) -> None:
    (project / "seed.py").write_text(
        "def seed():\n    raise AssertionError('hook must not run')\n", encoding="utf-8"
    )
    db_path = project / "parbaked.db"
    if sqlite_uri:
        db_path = project / "fixture data.db"
        monkeypatch.setenv("PARBAKED_DATABASE_URL", "sqlite:///file:fixture%20data.db?uri=true")
    lock = backup.RestoreLock(db_path)
    assert lock.acquire()
    try:
        assert "`parbaked restore` is running" in _cli_json(fail=True)["error"]
        assert not db_path.exists()
    finally:
        lock.release()


def test_custom_file_and_non_json_result_match_mcp(project: Path) -> None:
    target = project / "fixtures" / "demo.py"
    target.parent.mkdir()
    target.write_text(
        "from datetime import date\ndef seed():\n    return date(2030, 1, 2)\n",
        encoding="utf-8",
    )
    payload = _cli_json("-f", "fixtures/demo.py")
    assert payload["seed_file"] == str(target)
    assert payload["result"] == "2030-01-02"
    assert mcp.tool_seed(file="fixtures/demo.py") == payload


def test_mcp_runs_current_source_after_same_size_edit(project: Path) -> None:
    target = project / "seed.py"
    target.write_text("def seed():\n    return 1\n", encoding="utf-8")
    original = target.stat()
    assert mcp.tool_seed()["result"] == 1
    target.write_text("def seed():\n    return 2\n", encoding="utf-8")
    os.utime(target, ns=(original.st_atime_ns, original.st_mtime_ns))
    assert mcp.tool_seed()["result"] == 2


def test_mcp_reloads_cached_helper_even_after_same_size_edit(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    helper = project / "seed_test_helper.py"
    helper.write_text("VALUE = 'old'\n", encoding="utf-8")
    (project / "seed.py").write_text(
        "import seed_test_helper\ndef seed():\n    return seed_test_helper.VALUE\n",
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(project))
    monkeypatch.delitem(sys.modules, helper.stem, raising=False)
    try:
        previously_loaded = importlib.import_module(helper.stem)
        original = helper.stat()
        assert mcp.tool_seed()["result"] == "old"
        helper.write_text("VALUE = 'new'\n", encoding="utf-8")
        os.utime(helper, ns=(original.st_atime_ns, original.st_mtime_ns))
        assert mcp.tool_seed()["result"] == "new"
        assert sys.modules[helper.stem] is previously_loaded
    finally:
        sys.modules.pop(helper.stem, None)


def test_mcp_keeps_model_enum_identity_across_seeds(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (project / "seed_test_enums.py").write_text(
        "from enum import Enum\nclass FixtureState(Enum):\n    READY = 'ready'\n",
        encoding="utf-8",
    )
    (project / "models.py").write_text(
        "from sqlmodel import Field, SQLModel\n"
        "from seed_test_enums import FixtureState\n"
        "class SeedEnumNote(SQLModel, table=True):\n"
        "    id: int = Field(primary_key=True)\n"
        "    state: FixtureState\n",
        encoding="utf-8",
    )
    (project / "seed.py").write_text(
        "from models import SeedEnumNote\n"
        "from parbaked.seed import get_or_create\n"
        "from seed_test_enums import FixtureState\n"
        "def seed(session):\n"
        "    note, created = get_or_create(session, SeedEnumNote, id=1, "
        "defaults={'state': FixtureState.READY})\n"
        "    session.refresh(note)\n"
        "    return {'created': created, 'same_enum': note.state is FixtureState.READY}\n",
        encoding="utf-8",
    )
    monkeypatch.delitem(sys.modules, "models", raising=False)
    monkeypatch.delitem(sys.modules, "seed_test_enums", raising=False)
    try:
        assert mcp.tool_seed()["result"] == {"created": True, "same_enum": True}
        assert mcp.tool_seed()["result"] == {"created": False, "same_enum": True}
    finally:
        sys.modules.pop("models", None)
        sys.modules.pop("seed_test_enums", None)
        if (table := SQLModel.metadata.tables.get("seedenumnote")) is not None:
            SQLModel.metadata.remove(table)


def test_mcp_seed_imports_package_after_doctor(project: Path) -> None:
    package = project / "fixture_package"
    package.mkdir()
    (package / "__init__.py").touch()
    (package / "enums.py").write_text(
        "from enum import Enum\nclass FixtureState(Enum):\n    READY = 'ready'\n",
        encoding="utf-8",
    )
    (project / "models.py").write_text(
        "from sqlmodel import Field, SQLModel\n"
        "from fixture_package.enums import FixtureState\n"
        "class DoctorNote(SQLModel, table=True):\n"
        "    id: int = Field(primary_key=True)\n"
        "    state: FixtureState\n",
        encoding="utf-8",
    )
    (project / "seed.py").write_text(
        "import fixture_package.enums\ndef seed():\n"
        "    return fixture_package.enums.FixtureState.READY.value\n",
        encoding="utf-8",
    )
    (project / "parbaked.db").touch()
    result = _run_python(
        project,
        "-c",
        "import json, sys\nfrom parbaked.mcp import server\n"
        "server.tool_doctor()\n"
        "assert 'fixture_package.enums' in sys.modules\n"
        "print(json.dumps(server.tool_seed()))\n",
    )
    assert result.returncode == 0, result
    assert json.loads(result.stdout)["result"] == "ready"


def test_mcp_reloads_namespace_helper(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    namespace = project / "seed_namespace_fixtures"
    namespace.mkdir()
    helper = namespace / "helper.py"
    helper.write_text("VALUE = 'first'\n", encoding="utf-8")
    (project / "seed.py").write_text(
        "from seed_namespace_fixtures import helper\ndef seed():\n    return helper.VALUE\n",
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(project))
    with monkeypatch.context() as modules:
        for name in ("seed_namespace_fixtures", "seed_namespace_fixtures.helper"):
            modules.delitem(sys.modules, name, raising=False)
        try:
            importlib.import_module("seed_namespace_fixtures.helper")
            original = helper.stat()
            assert mcp.tool_seed()["result"] == "first"
            helper.write_text("VALUE = 'other'\n", encoding="utf-8")
            os.utime(helper, ns=(original.st_atime_ns, original.st_mtime_ns))
            assert mcp.tool_seed()["result"] == "other"
        finally:
            sys.modules.pop("seed_namespace_fixtures.helper", None)
            sys.modules.pop("seed_namespace_fixtures", None)


def test_mcp_retries_seed_with_inline_table(project: Path) -> None:
    (project / "seed.py").write_text(
        "from parbaked.seed import get_or_create\n"
        "from sqlmodel import Field, SQLModel\n"
        "class InlineFixture(SQLModel, table=True):\n"
        "    id: int = Field(primary_key=True)\n"
        "def seed(session):\n"
        "    return get_or_create(session, InlineFixture, id=1)[1]\n",
        encoding="utf-8",
    )
    assert mcp.tool_seed()["result"] is True
    assert mcp.tool_seed()["result"] is False
    assert "inlinefixture" not in SQLModel.metadata.tables


def test_mcp_seed_does_not_carry_tables_between_projects(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (project / "models.py").write_text(
        "from sqlmodel import Field, SQLModel\n"
        "class ProjectATable(SQLModel, table=True):\n"
        "    id: int = Field(primary_key=True)\n",
        encoding="utf-8",
    )
    (project / "seed.py").write_text("def seed():\n    pass\n", encoding="utf-8")
    assert mcp.tool_seed()["ok"]
    second = project / "second"
    second.mkdir()
    (second / "parbaked.toml").write_text('app_name = "second"\n', encoding="utf-8")
    (second / "seed.py").write_text("def seed():\n    pass\n", encoding="utf-8")
    monkeypatch.chdir(second)
    assert mcp.tool_seed()["ok"]
    for root, expected in ((project, True), (second, False)):
        with closing(sqlite3.connect(root / "parbaked.db")) as db:
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master")}
            assert ("projectatable" in tables) is expected


def test_seed_uses_project_venv_interpreter(project: Path) -> None:
    venv_root = project / ".venv"
    builder = venv.EnvBuilder()
    builder.create(venv_root)
    interpreter = Path(builder.ensure_directories(venv_root).env_exe)
    site_packages = Path(
        subprocess.check_output(
            [str(interpreter), "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"],
            text=True,
        ).strip()
    )
    (site_packages / "test_dependencies.pth").write_text(
        f"{sysconfig.get_path('purelib')}\n", encoding="utf-8"
    )
    (project / "seed.py").write_text(
        "import sys\ndef seed():\n"
        "    return {'executable': sys.executable, 'prefix': sys.prefix}\n",
        encoding="utf-8",
    )
    result = mcp.tool_seed()["result"]
    assert Path(result["executable"]).parent == interpreter.parent
    assert Path(result["prefix"]) == venv_root


def test_seed_reports_worker_exit_without_result(project: Path) -> None:
    (project / "seed.py").write_text("import os\ndef seed():\n    os._exit(7)\n", encoding="utf-8")
    assert _cli_json(fail=True)["error"] == "Seed worker exited without a result (exit 7)."


def test_seed_worker_preserves_pythonpath(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    external = project / "external"
    external.mkdir()
    (external / "seed_external_dep.py").write_text("VALUE = 'configured'\n", encoding="utf-8")
    monkeypatch.setenv("PYTHONPATH", str(external))
    (project / "models.py").write_text("from seed_external_dep import VALUE\n", encoding="utf-8")
    (project / "seed.py").write_text(
        "from seed_external_dep import VALUE\ndef seed():\n    return VALUE\n", encoding="utf-8"
    )
    assert _cli_json()["result"] == "configured"


def test_cli_seed_worker_inherits_piped_stdin(project: Path) -> None:
    (project / "seed.py").write_text("def seed():\n    return input()\n", encoding="utf-8")
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "from parbaked.cli.main import cli_entry; cli_entry()",
            "seed",
            "--json",
        ],
        cwd=project,
        input="fixture from stdin\n",
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result
    assert json.loads(result.stdout)["result"] == "fixture from stdin"


def test_seed_symlink_loop_has_json_error(project: Path) -> None:
    path = project / "seed.py"
    try:
        path.symlink_to(path.name)
    except (NotImplementedError, OSError):
        pytest.skip("Creating symlinks is not supported in this environment.")
    assert _cli_json(fail=True)["error"].startswith("Invalid seed path:")


@pytest.mark.parametrize("windows_layout", [False, True])
def test_seed_can_import_project_venv_dependency(project: Path, windows_layout: bool) -> None:
    version = f"python{sys.version_info.major}.{sys.version_info.minor}"
    package_dir = (
        project / ".venv" / ("Lib" if windows_layout else f"lib/{version}") / "site-packages"
    )
    package_dir.mkdir(parents=True)
    module = f"seed_test_venv_dep_{int(windows_layout)}"
    (package_dir / f"{module}.py").write_text("VALUE = 'external dependency'\n", encoding="utf-8")
    (project / "seed.py").write_text(
        f"from {module} import VALUE\ndef seed():\n    return VALUE\n",
        encoding="utf-8",
    )
    try:
        assert mcp.tool_seed()["result"] == "external dependency"
        assert str(package_dir) not in sys.path
    finally:
        sys.modules.pop(module, None)


def test_mcp_rejects_seed_file_outside_project(project: Path) -> None:
    (project / "seed.py").symlink_to(project.parent / "external.py")
    assert mcp.tool_seed() == {
        "ok": False,
        "error": "The MCP seed file must be inside the project root.",
    }


def test_direct_runner_resolves_database_against_project_root(tmp_path: Path) -> None:
    root = tmp_path / "project"
    root.mkdir()
    (root / "seed.py").write_text("def seed(*args):\n    return len(args)\n", encoding="utf-8")
    assert (
        run_seed(root, config=ParbakedConfig(database_url="sqlite:///fixtures.db"))["result"] == 1
    )
    assert (root / "fixtures.db").is_file()
    assert str(root) not in sys.path


def test_production_requires_force(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PARBAKED_ENV", "production")
    monkeypatch.setenv("PARBAKED_JWT_SECRET", "synthetic-test-secret-at-least-32-bytes")
    (project / "seed.py").write_text("def seed(session):\n    return 42\n", encoding="utf-8")
    payload = _cli_json(fail=True)
    assert payload == mcp.tool_seed()
    assert "production" in payload["error"]
    assert "--force" in payload["error"]
    assert not (project / "parbaked.db").exists()
    assert _cli_json("--force")["result"] == 42
    assert mcp.tool_seed(force=True)["result"] == 42


@pytest.mark.parametrize("stale_database", [False, True])
def test_manual_migration_mode_requires_current_schema(
    project: Path, monkeypatch: pytest.MonkeyPatch, stale_database: bool
) -> None:
    seed_file = project / "seed.py"
    seed_file.write_text(
        "from parbaked.seed import ensure_user\n"
        "def seed(session):\n"
        "    _, created = ensure_user(session, 'demo@example.com')\n"
        "    return created\n",
        encoding="utf-8",
    )
    db_path = project / "parbaked.db"
    stale_version = LATEST_VERSION() - 1
    if stale_database:
        assert runner.invoke(app, ["admin", "migrate", "--json"]).exit_code == 0
        with closing(sqlite3.connect(db_path)) as db, db:
            db.execute("UPDATE _parbaked_schema_version SET version = ?", (stale_version,))

    monkeypatch.setenv("PARBAKED_AUTO_MIGRATE", "false")
    payload = _cli_json(fail=True)
    assert payload == mcp.tool_seed()
    assert payload["error"] == (
        "Pending database migrations exist and PARBAKED_AUTO_MIGRATE=false. "
        "Run `parbaked admin migrate` before seeding."
    )
    with closing(sqlite3.connect(db_path)) as db:
        if stale_database:
            assert db.execute("SELECT version FROM _parbaked_schema_version").fetchone() == (
                stale_version,
            )
            assert db.execute("SELECT COUNT(*) FROM users").fetchone() == (0,)
        else:
            assert (
                db.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall() == []
            )

    migrate = runner.invoke(app, ["admin", "migrate", "--json"])
    assert migrate.exit_code == 0, migrate.output
    assert _cli_json()["result"] is True
    assert mcp.tool_seed()["result"] is False


@pytest.mark.parametrize(
    "url",
    [
        "sqlite://",
        "sqlite:///:memory:",
        "sqlite:///file::memory:?cache=shared&uri=true",
        "sqlite:///file:fixtures?mode=memory&cache=shared&uri=true",
    ],
)
def test_seed_rejects_in_memory_sqlite(
    project: Path, monkeypatch: pytest.MonkeyPatch, url: str
) -> None:
    monkeypatch.setenv("PARBAKED_DATABASE_URL", url)
    (project / "seed.py").write_text("raise AssertionError('must not load')\n", encoding="utf-8")
    payload = _cli_json(fail=True)
    assert payload == mcp.tool_seed()
    assert "persistent SQLite database file" in payload["error"]
    assert "discarded when the command exits" in payload["error"]


def test_invalid_config_error_matches_mcp(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PARBAKED_ENV", "prod")
    result = runner.invoke(app, ["seed", "--json"])
    assert result.exit_code == 1, result.output
    assert result.stderr == ""
    payload = json.loads(result.stdout)
    assert payload["ok"] is False
    assert payload == mcp.tool_seed()
    assert "PARBAKED_ENV" in payload["error"]


def test_bad_toml_error_uses_console_entry_stderr(
    project: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    (project / "parbaked.toml").write_text("app_name = [\n", encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["parbaked", "seed", "--json"])
    with pytest.raises(SystemExit) as exc:
        cli_entry()
    assert exc.value.code == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    payload = json.loads(captured.err)
    assert payload["ok"] is False
    assert "parbaked.toml" in payload["error"]
    assert payload == mcp.tool_seed()


def test_documented_fixture_user_can_log_in(project: Path) -> None:
    (project / "seed.py").write_text(
        "from parbaked.seed import ensure_user\n"
        "def seed(session):\n"
        "    ensure_user(session, 'demo@example.com', name='Demo')\n",
        encoding="utf-8",
    )
    _cli_json()
    with TestClient(create_app()) as client:
        response = client.post(
            "/auth/login", json={"email": "demo@example.com", "password": "password123"}
        )
    assert response.status_code == 200
    assert response.json()["user"]["email"] == "demo@example.com"


def test_seeded_decomposed_email_can_log_in(project: Path) -> None:
    (project / "seed.py").write_text(
        "from parbaked.seed import ensure_user\n"
        "def seed(session):\n"
        "    return ensure_user(session, 'cafe\\u0301@example.com')[0].email\n",
        encoding="utf-8",
    )
    assert _cli_json()["result"] == "café@example.com"
    with TestClient(create_app()) as client:
        response = client.post(
            "/auth/login", json={"email": "cafe\u0301@example.com", "password": "password123"}
        )
    assert response.status_code == 200
    assert response.json()["user"]["email"] == "café@example.com"


@pytest.mark.parametrize("flags", [[], ["--standalone"]])
def test_eject_preserves_seed_file_and_lists_it(project: Path, flags: list[str]) -> None:
    script = "from parbaked.seed import ensure_user\ndef seed(session):\n    pass\n"
    (project / "seed.py").write_text(script, encoding="utf-8")
    result = runner.invoke(app, ["eject", *flags, "--json"])
    assert result.exit_code == 0, result.output
    export = project / "parbaked-export"
    expected = script.replace("parbaked.seed", "_standalone_seed") if flags else script
    assert (export / "seed.py").read_text(encoding="utf-8") == expected
    assert "- ``seed.py``" in (export / "MANIFEST.md").read_text(encoding="utf-8")
