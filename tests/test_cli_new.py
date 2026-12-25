"""Tests for `parbaked new` — kernel-style scaffolding (#49, v1.0).

v1.0 strips the starter to the bare minimum: parbaked.toml + routes/ +
models.py + pyproject.toml + README. No main.py, no Dockerfile, no
fly.toml, no Jinja templates. ``parbaked deploy`` (#48) generates the
Dockerfile/fly.toml on demand. ``parbaked dev`` (#46) runs the kernel
runtime — no main.py needed.
"""

from __future__ import annotations

import tomllib
from pathlib import Path
from unittest.mock import patch

from typer.testing import CliRunner

from parbaked.cli.main import app as cli_app

runner = CliRunner()


def test_new_creates_kernel_layout(tmp_path: Path) -> None:
    """v1.0 layout: ~7 files, no main.py / Dockerfile / fly.toml."""
    result = runner.invoke(cli_app, ["new", "myapp", "--parent", str(tmp_path), "--no-install"])
    assert result.exit_code == 0, result.output
    proj = tmp_path / "myapp"
    for name in (
        ".gitignore",
        ".env.example",
        "README.md",
        "models.py",
        "hooks.py",              # #288 — auto-discovered lifecycle hooks
        "parbaked.toml",
        "pyproject.toml",
        "routes/_example.py",   # leading _ → discovery skips it; rename to mount
        "web/index.html",        # v1.3 placeholder
    ):
        assert (proj / name).exists(), f"missing {name}"


def test_new_does_not_ship_deprecated_files(tmp_path: Path) -> None:
    """v1.0 #49 removes the files ``parbaked deploy`` now generates
    (#48) and the Jinja scaffolding (kernel runtime does signup/login
    via API; user picks their own UI story)."""
    result = runner.invoke(cli_app, ["new", "myapp", "--parent", str(tmp_path), "--no-install"])
    assert result.exit_code == 0, result.output
    proj = tmp_path / "myapp"
    for unwanted in (
        "main.py",
        "Dockerfile",
        "fly.toml",
        ".dockerignore",
        "templates",
    ):
        assert not (proj / unwanted).exists(), (
            f"v1.0 starter shouldn't ship {unwanted}"
        )
    # .tpl source files must not survive in the output.
    for tpl in ("gitignore.tpl", "pyproject.toml.tpl", "parbaked.toml.tpl"):
        assert not (proj / tpl).exists(), f"{tpl} should have been renamed"


def test_new_ships_web_index_html_placeholder(tmp_path: Path) -> None:
    """v1.3 #116: the starter scaffolds a vanilla web/index.html so the
    user has something to log into immediately. ~80 lines, inline CSS+JS,
    no Tailwind / React / build step. Placeholder, intentionally rough."""
    result = runner.invoke(cli_app, ["new", "myapp", "--parent", str(tmp_path), "--no-install"])
    assert result.exit_code == 0, result.output
    index = tmp_path / "myapp" / "web" / "index.html"
    assert index.exists(), "missing web/index.html"
    body = index.read_text()
    # Lifecycle states the placeholder cycles through
    assert 'id="anon"' in body
    assert 'id="pending"' in body
    assert 'id="me"' in body
    # The three API endpoints it speaks to
    assert "/auth/signup" in body
    assert "/auth/login" in body
    assert "/auth/me" in body
    # Stores the JWT under the same key the rest of the kernel uses
    assert "parbaked_token" in body
    # No external frontend deps — inline only
    assert "tailwindcss" not in body
    assert "<script src=" not in body  # the only <script> is inline
    # App name substituted in
    assert "myapp" in body
    assert "{{APP_NAME}}" not in body


def test_new_parbaked_toml_carries_frontend_block(tmp_path: Path) -> None:
    """The starter's parbaked.toml must include the [frontend] block so
    the kernel runtime mounts web/ at /. ``build_command`` stays
    commented for the placeholder; the user uncomments it when they
    swap in a real Vite / Next / Astro build."""
    result = runner.invoke(cli_app, ["new", "myapp", "--parent", str(tmp_path), "--no-install"])
    assert result.exit_code == 0, result.output
    body = (tmp_path / "myapp" / "parbaked.toml").read_text()
    assert "[frontend]" in body
    assert 'source_dir = "web"' in body
    # build_command is commented (no Node build for the placeholder)
    assert "# build_command" in body


def test_new_parbaked_toml_is_slim(tmp_path: Path) -> None:
    """parbaked.toml ships ~10 lines — the pre-v1.3 67-line wall of
    commented-out config was scannable noise. Agents need a glanceable
    starting point: the one required key, the optional frontend block,
    and a link to the full reference. Everything else is in AGENTS.md."""
    result = runner.invoke(cli_app, ["new", "myapp", "--parent", str(tmp_path), "--no-install"])
    assert result.exit_code == 0, result.output
    body = (tmp_path / "myapp" / "parbaked.toml").read_text()
    # Under 20 lines — small enough to fit in a single screenful.
    assert body.count("\n") < 20, (
        f"parbaked.toml should be terse; got {body.count(chr(10))} lines"
    )
    # Required key is present + substituted.
    assert 'app_name = "myapp"' in body
    # [frontend] block carries through.
    assert "[frontend]" in body
    # Points at upstream docs rather than reproducing every option.
    assert "AGENTS.md" in body


def test_new_routes_directory_ships_example_stub(tmp_path: Path) -> None:
    """The starter ships ``routes/_example.py`` — leading underscore
    means route discovery (``runtime.py``) auto-skips it, so it loads
    as code-but-not-mounted. The user reads it to learn the shape of
    a route + how to depend on ``current_user``, then renames it
    (drop the ``_``) to flip it on. ``routes/__init__.py`` is gone —
    discovery uses ``importlib.util.spec_from_file_location``, not
    package imports, so an init module serves no purpose."""
    result = runner.invoke(cli_app, ["new", "myapp", "--parent", str(tmp_path), "--no-install"])
    assert result.exit_code == 0, result.output
    routes_dir = tmp_path / "myapp" / "routes"
    assert routes_dir.is_dir()
    files = sorted(p.name for p in routes_dir.iterdir())
    assert files == ["_example.py"]
    # No empty __init__.py
    assert not (routes_dir / "__init__.py").exists()
    body = (routes_dir / "_example.py").read_text()
    # Speaks the parbaked API the user will actually copy
    assert "from parbaked import current_user" in body
    assert "router = APIRouter()" in body
    assert "Depends(current_user)" in body


def test_new_models_py_is_empty_with_guidance(tmp_path: Path) -> None:
    """models.py ships as a docstring + a commented-out example.
    Commented code (vs. a docstring example) is faster to copy/paste
    in any editor: select the lines, hit the uncomment keybind, edit.
    Premature schema is still worse than empty, so nothing executes
    at boot.

    The docstring also states the user-extension convention up front
    (#361): parbaked owns the ``users`` table, and per-user data
    belongs in a related table keyed on ``users.id``. Without this,
    a dev landing in ``models.py`` first wouldn't know the rule
    (it was documented only at AGENTS.md "Wiring a per-user table")
    and might try to edit the vendored ``User`` model or drop
    parbaked thinking it didn't support custom user data."""
    result = runner.invoke(cli_app, ["new", "myapp", "--parent", str(tmp_path), "--no-install"])
    assert result.exit_code == 0, result.output
    body = (tmp_path / "myapp" / "models.py").read_text()
    # No live code — module body parses to docstring only.
    import ast

    tree = ast.parse(body)
    code_nodes = [
        n for n in tree.body
        if not (isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant))
    ]
    assert code_nodes == [], "models.py should be docstring-only at parse time"
    # Top-level docstring is the short pointer, not a multi-paragraph essay.
    assert tree.body, "models.py should have a module docstring"
    docstring = ast.get_docstring(tree)
    assert docstring is not None
    assert "AGENTS.md" in docstring
    # The example is now in commented code, not the docstring.
    assert "# class Note(SQLModel, table=True):" in body
    assert "# from sqlmodel import Field, SQLModel" in body
    assert 'foreign_key="users.id"' in body
    # #361: the user-extension convention is stated inline in the
    # docstring — not just at AGENTS.md "Wiring a per-user table".
    # A dev who lands in models.py first must see the rule without
    # leaving the file. Pin both the "owns the users table" framing
    # and the "don't try to extend" phrasing so a future rewrite
    # can't soften it into a vague aside.
    assert "owns the ``users`` table" in docstring, docstring
    assert "don't try to extend" in docstring, docstring
    # And the commented example carries an inline pointer to the
    # related-to-users pattern *above* the user_id FK line — that's
    # the moment a reader pauses on the FK and wants to know "why
    # not just add a column to users?".
    assert "Related-to-users pattern" in body, body
    # The pointer must sit *above* the user_id line, not below it —
    # readers scan top-down and the FK is the trigger for the question.
    body_lines = body.splitlines()
    pattern_idx = next(
        i for i, line in enumerate(body_lines) if "Related-to-users pattern" in line
    )
    user_id_idx = next(
        i for i, line in enumerate(body_lines) if "user_id: UUID" in line
    )
    assert pattern_idx < user_id_idx, (
        "Pattern comment must sit above the user_id FK line, not below it"
    )


def test_new_pyproject_pins_parbaked_to_cli_version(tmp_path: Path) -> None:
    """The starter pyproject pins ``parbaked[mcp]==<_SCAFFOLD_PARBAKED_PIN>``
    — an EXACT pin (never loose ``>=``, which pre-#187 made Docker pull the
    latest STABLE while the CLI was on the alpha track, crashing the deploy
    on ``cannot import name 'get_session'``).

    #980: the pin is the last *PyPI-published* version (``_SCAFFOLD_PARBAKED_PIN``,
    a5), NOT the live ``__version__`` (a6/a7/… under the tag-only flow, which
    ``uv``/``parbaked dev`` can't resolve from PyPI). This is the CLI-surface
    sibling of ``test_operations_scaffold``'s decoupling check.
    """
    from parbaked import __version__
    from parbaked.operations.scaffold import _SCAFFOLD_PARBAKED_PIN

    result = runner.invoke(cli_app, ["new", "myapp", "--parent", str(tmp_path), "--no-install"])
    assert result.exit_code == 0, result.output
    body = (tmp_path / "myapp" / "pyproject.toml").read_text()
    deps = tomllib.loads(body)["project"]["dependencies"]
    # #187: starter pins ``parbaked[mcp]`` so ``parbaked mcp`` works
    # out-of-the-box in a freshly scaffolded project (batteries-included).
    # #980: pinned to the resolvable PyPI version, decoupled from __version__.
    assert f"parbaked[mcp]=={_SCAFFOLD_PARBAKED_PIN}" in deps, body
    # Decoupling guard: the live dev version must NOT leak into the pin
    # while the tag-only flow holds (it isn't on PyPI).
    if __version__ != _SCAFFOLD_PARBAKED_PIN:
        assert f"parbaked[mcp]=={__version__}" not in deps, body
    # The pre-v1.0 deps that have been removed
    for stale in ("uvicorn", "jinja2"):
        assert stale not in body.lower(), (
            f"starter pyproject shouldn't list {stale} directly — comes via parbaked"
        )
    dependencies = tomllib.loads(body)["project"]["dependencies"]
    assert "fastapi>=0.110,<0.137" in dependencies
    assert "mcp>=1.0,<2" in dependencies


def test_new_readme_is_terse(tmp_path: Path) -> None:
    """v1.0 README is ~10 lines — points at parbaked docs, doesn't
    duplicate them."""
    result = runner.invoke(cli_app, ["new", "myapp", "--parent", str(tmp_path), "--no-install"])
    assert result.exit_code == 0, result.output
    body = (tmp_path / "myapp" / "README.md").read_text()
    # Sanity: substitution happened
    assert "myapp" in body
    assert "{{APP_NAME}}" not in body
    # Mentions the two main commands
    assert "parbaked dev" in body
    assert "parbaked deploy" in body
    # Points at upstream docs rather than reproducing them
    assert "github.com/saml7n/parbaked" in body
    # Terse — keep it under ~30 lines
    assert body.count("\n") < 30, "README should stay terse"


def test_new_substitutes_app_name(tmp_path: Path) -> None:
    """{{APP_NAME}} placeholder gets replaced everywhere it appears."""
    result = runner.invoke(cli_app, ["new", "coolapp", "--parent", str(tmp_path)])
    assert result.exit_code == 0, result.output
    proj = tmp_path / "coolapp"
    parbaked_toml = (proj / "parbaked.toml").read_text()
    assert 'app_name = "coolapp"' in parbaked_toml
    # No leftover markers anywhere
    for name in ("parbaked.toml", "README.md", "pyproject.toml", ".env.example"):
        assert "{{APP_NAME}}" not in (proj / name).read_text(), (
            f"unresolved placeholder in {name}"
        )


def test_new_gitignore_excludes_build_dir_and_secrets(tmp_path: Path) -> None:
    """The .gitignore must exclude the .parbaked/ build cache (#48
    drops generated Dockerfile + fly.toml there) and the secrets file."""
    result = runner.invoke(cli_app, ["new", "myapp", "--parent", str(tmp_path), "--no-install"])
    assert result.exit_code == 0, result.output
    body = (tmp_path / "myapp" / ".gitignore").read_text()
    assert ".parbaked.json" in body
    assert ".parbaked/" in body
    assert "*.db" in body
    assert ".env" in body


def test_new_rejects_path_traversal_in_name(tmp_path: Path) -> None:
    """Project names with slashes / dots get rejected up front."""
    for bad in ("../escape", "with/slash", "with\\backslash", ".hidden"):
        result = runner.invoke(cli_app, ["new", bad, "--parent", str(tmp_path)])
        assert result.exit_code != 0, f"{bad!r} should be rejected"


def test_new_refuses_to_overwrite_without_force(tmp_path: Path) -> None:
    target = tmp_path / "myapp"
    target.mkdir()
    (target / "important.txt").write_text("don't lose me")
    result = runner.invoke(cli_app, ["new", "myapp", "--parent", str(tmp_path), "--no-install"])
    assert result.exit_code == 1
    assert (target / "important.txt").exists()


def test_new_force_refuses_on_dir_without_parbaked_toml(tmp_path: Path) -> None:
    """#389 (data-loss): ``--force`` on a directory whose files aren't a
    prior parbaked scaffold (no ``parbaked.toml`` sentinel) must refuse
    rather than ``shutil.rmtree``. The v1.3.1a2 implementation wiped any
    user files at the path; this guard keeps the operator's work safe
    when ``parbaked new --force`` is the wrong tool for the path."""
    target = tmp_path / "myapp"
    target.mkdir()
    (target / "userfile.txt").write_text("important user data")
    (target / "important.dat").write_text("more user data")
    result = runner.invoke(
        cli_app,
        ["new", "myapp", "--parent", str(tmp_path), "--no-install", "--force"],
    )
    assert result.exit_code == 1, result.output
    # Error message points at the missing sentinel so the operator knows
    # why ``--force`` refused and how to recover.
    assert "parbaked.toml" in result.output or "parbaked.toml" in result.stderr
    # User files survive — the whole point of the guard.
    assert (target / "userfile.txt").exists()
    assert (target / "userfile.txt").read_text() == "important user data"
    assert (target / "important.dat").exists()


def test_new_force_overwrites_prior_scaffold_with_sentinel(tmp_path: Path) -> None:
    """A directory containing a ``parbaked.toml`` is owned by a previous
    parbaked scaffold, so ``--force`` re-renders the template manifest
    in place. Re-scaffolding over a prior ``parbaked new`` keeps working
    (#389)."""
    target = tmp_path / "myapp"
    target.mkdir()
    # Simulate a prior scaffold: parbaked.toml sentinel + scaffold files.
    (target / "parbaked.toml").write_text('app_name = "myapp"\n')
    (target / "models.py").write_text("# old scaffold\n")
    (target / "routes").mkdir()
    (target / "routes" / "_example.py").write_text("# old route\n")
    result = runner.invoke(
        cli_app,
        ["new", "myapp", "--parent", str(tmp_path), "--no-install", "--force"],
    )
    assert result.exit_code == 0, result.output
    # Fresh scaffold landed.
    assert (target / "parbaked.toml").exists()
    assert (target / "web" / "index.html").exists()
    # The old scaffold-owned content is reset to the template default
    # (per-file overwrite — #402's non-destructive semantics).
    assert (target / "models.py").read_text() != "# old scaffold\n"


def test_new_force_preserves_user_added_files(tmp_path: Path) -> None:
    """#402 (data-loss iteration 2): ``--force`` on a prior parbaked
    scaffold must reset scaffold-owned files (parbaked.toml, models.py,
    hooks.py, routes/_example.py, etc.) WITHOUT destroying anything
    the user has added outside the template manifest.

    The #396 fix protected non-scaffold dirs but kept
    ``shutil.rmtree(target)`` for the parbaked-scaffold branch — so
    ``parbaked new <existing> --force`` still wiped any my-notes.md,
    scratch/, or hand-edited extra modules that weren't in the
    scaffold template. #402 drops the rmtree: per-file render means
    user-added files survive.
    """
    target = tmp_path / "halfbaked"
    target.mkdir()
    # Scaffold-owned files (will be overwritten back to template defaults).
    (target / "parbaked.toml").write_text('app_name = "halfbaked-old"\n')
    (target / "models.py").write_text(
        "# my custom edits\nclass MyCustomModel: pass\n"
    )
    # User-added files (NOT in the manifest — must survive).
    (target / "my-notes.md").write_text("- design idea: thing\n- design idea: other thing\n")
    (target / "notes").mkdir()
    (target / "notes" / "scratch.txt").write_text("scratch work, must survive\n")

    result = runner.invoke(
        cli_app,
        ["new", "halfbaked", "--parent", str(tmp_path), "--no-install", "--force"],
    )
    assert result.exit_code == 0, result.output

    # Scaffold-owned files reset to template defaults.
    assert (target / "parbaked.toml").exists()
    parbaked_toml = (target / "parbaked.toml").read_text()
    assert 'app_name = "halfbaked"' in parbaked_toml
    assert "halfbaked-old" not in parbaked_toml
    assert (target / "models.py").exists()
    assert "MyCustomModel" not in (target / "models.py").read_text()

    # User-added files preserved — the whole point of #402.
    assert (target / "my-notes.md").exists()
    assert (target / "my-notes.md").read_text() == (
        "- design idea: thing\n- design idea: other thing\n"
    )
    assert (target / "notes" / "scratch.txt").exists()
    assert (target / "notes" / "scratch.txt").read_text() == (
        "scratch work, must survive\n"
    )

    # INFO line lists the scaffold-owned files about to be overwritten
    # (the operator's ctrl-c chance). Output names a handful of the
    # manifest entries that existed prior to the run.
    assert "Overwriting scaffold files" in result.output
    assert "parbaked.toml" in result.output
    assert "models.py" in result.output


def test_new_force_never_calls_rmtree(tmp_path: Path) -> None:
    """#402: the ``--force`` code path must NEVER invoke
    ``shutil.rmtree``. The #396 fix removed it for empty / non-existent
    targets but kept it for the prior-scaffold branch — which is
    exactly the data-loss path #402 reports. This test patches
    ``shutil.rmtree`` to a sentinel that fails loudly on any call;
    if a future change re-introduces an rmtree anywhere in the
    ``--force`` code path, the test fails immediately.
    """
    from parbaked.cli import main as cli_main

    target = tmp_path / "halfbaked"
    target.mkdir()
    (target / "parbaked.toml").write_text('app_name = "halfbaked"\n')
    (target / "models.py").write_text("# user edits\n")
    (target / "my-notes.md").write_text("user notes\n")

    def _rmtree_sentinel(*args, **kwargs):  # noqa: ARG001
        import pytest as _pytest

        _pytest.fail(
            f"shutil.rmtree called in --force code path: args={args!r}"
        )

    with patch.object(cli_main.shutil, "rmtree", side_effect=_rmtree_sentinel):
        result = runner.invoke(
            cli_app,
            ["new", "halfbaked", "--parent", str(tmp_path), "--no-install", "--force"],
        )
    assert result.exit_code == 0, result.output
    # Sanity: the run completed AND the user file survived.
    assert (target / "my-notes.md").exists()


def test_new_force_on_empty_dir_skips_rmtree(tmp_path: Path) -> None:
    """An empty (or non-existent) target needs no rmtree — there's
    nothing to destroy. Patch ``shutil.rmtree`` to prove it never gets
    called for the empty case (#389): the implementation must not sneak
    a destructive call in for paths that don't need one."""
    from parbaked.cli import main as cli_main

    target = tmp_path / "myapp"
    target.mkdir()  # empty dir
    with patch.object(cli_main.shutil, "rmtree") as mock_rmtree:
        result = runner.invoke(
            cli_app,
            ["new", "myapp", "--parent", str(tmp_path), "--no-install", "--force"],
        )
    assert result.exit_code == 0, result.output
    assert mock_rmtree.call_count == 0, (
        "shutil.rmtree must not run when target is empty"
    )
    assert (target / "parbaked.toml").exists()


def test_new_force_on_nonexistent_dir_skips_rmtree(tmp_path: Path) -> None:
    """A non-existent target needs no rmtree — same argument as the
    empty-dir case. Patch + assert never-called (#389)."""
    from parbaked.cli import main as cli_main

    target = tmp_path / "myapp"  # does not exist
    assert not target.exists()
    with patch.object(cli_main.shutil, "rmtree") as mock_rmtree:
        result = runner.invoke(
            cli_app,
            ["new", "myapp", "--parent", str(tmp_path), "--no-install", "--force"],
        )
    assert result.exit_code == 0, result.output
    assert mock_rmtree.call_count == 0, (
        "shutil.rmtree must not run when target doesn't exist"
    )
    assert (target / "parbaked.toml").exists()


def test_parbaked_new_produces_uv_lock(tmp_path: Path, monkeypatch) -> None:
    """#158: scaffolded projects must ship with a ``uv.lock`` so the
    generated Dockerfile's ``uv sync --frozen`` has something to
    pin against. ``_bootstrap_project_venv`` runs ``uv sync`` (which
    writes the lock as a side effect) and falls back to ``uv lock`` if
    the file is still missing.

    We can't shell out to real ``uv`` from this test (slow, network),
    so we stub ``subprocess.run`` to record the invocations and write a
    plausible ``uv.lock`` on the ``uv lock`` call — and then assert the
    file ends up on disk."""
    from parbaked.cli import main as cli_main

    calls: list[list[str]] = []

    class _R:
        returncode = 0

    def fake_run(cmd, cwd=None, check=False, **kwargs):
        calls.append(list(cmd))
        # Simulate ``uv lock`` writing the file (and ``uv sync`` *not*
        # writing it, to force the fallback path — belt-and-braces test).
        if cmd[:2] == ["uv", "lock"] and cwd is not None:
            (Path(cwd) / "uv.lock").write_text("# stub lock\n")
        return _R()

    monkeypatch.setattr(cli_main.shutil, "which", lambda _: "/usr/local/bin/uv")
    monkeypatch.setattr("subprocess.run", fake_run)

    result = runner.invoke(cli_app, ["new", "myapp", "--parent", str(tmp_path)])
    assert result.exit_code == 0, result.output

    # Sanity: uv sync was called first.
    assert calls and calls[0] == ["uv", "sync"]
    # The lockfile ends up on disk (either via uv sync or the fallback).
    assert (tmp_path / "myapp" / "uv.lock").exists()


# -------------------- leading-hyphen project name (#393 part 3) --------------------
#
# Pre-#393, ``parbaked new "-leading-hyphen"`` crashed with the
# unhelpful ``No such option '-l'.`` — typer/click parsed the
# leading-hyphen token as a short flag long before
# ``_validate_app_name`` got the chance to reject it on the
# project-name rules. ``cli_entry`` pre-scans ``sys.argv`` so the
# operator gets a rules-cite + a ``--`` escape-hatch hint instead.
#
# The pre-flight check reads ``sys.argv`` directly, so we exercise the
# helper (``_argv_hint_leading_hyphen_name``) with monkeypatched
# ``sys.argv`` rather than going through ``CliRunner.invoke`` (which
# bypasses ``sys.argv``).


def test_leading_hyphen_name_emits_rules_hint(monkeypatch, capsys) -> None:
    """``parbaked new -leading-hyphen`` exits 2 with a clear project-name
    rules-cite instead of the cryptic ``No such option '-l'.`` (#393
    part 3).
    """
    import sys as _sys

    from parbaked.cli import main as cli_main

    monkeypatch.setattr(_sys, "argv", ["parbaked", "new", "-leading-hyphen"])
    try:
        cli_main._argv_hint_leading_hyphen_name()
    except SystemExit as exc:
        assert exc.code == 2
    else:
        raise AssertionError("expected SystemExit(2)")
    captured = capsys.readouterr()
    # Error wording mentions the offending name + the ``--`` escape
    # hatch. Substring matches are spelling-tolerant — a future
    # re-word that keeps both signals passes.
    err = captured.out + captured.err
    assert "-leading-hyphen" in err
    assert "--" in err
    assert "lowercase" in err.lower() or "letter" in err.lower()


def test_leading_hyphen_known_new_flag_is_not_flagged(monkeypatch) -> None:
    """Known ``new`` flags like ``--parent`` and ``--no-install`` must
    pass the pre-flight check unchanged — only bare-name leading-hyphen
    tokens get the rules-cite, real flags fall through to typer (#393
    part 3).
    """
    import sys as _sys

    from parbaked.cli import main as cli_main

    # ``--parent`` is a known new flag — pre-flight must not raise.
    monkeypatch.setattr(_sys, "argv", ["parbaked", "new", "--parent", "/tmp"])
    cli_main._argv_hint_leading_hyphen_name()  # no exception expected
    # ``--no-install`` likewise.
    monkeypatch.setattr(_sys, "argv", ["parbaked", "new", "--no-install", "ok"])
    cli_main._argv_hint_leading_hyphen_name()


def test_leading_hyphen_after_double_dash_separator_is_allowed(
    monkeypatch,
) -> None:
    """The POSIX ``--`` separator is the documented escape hatch — once
    the operator types it, the pre-flight check stays out of the way
    and ``_validate_app_name`` (which still rejects the name) takes
    over via typer's normal arg parsing (#393 part 3).
    """
    import sys as _sys

    from parbaked.cli import main as cli_main

    monkeypatch.setattr(
        _sys, "argv", ["parbaked", "new", "--", "-leading-hyphen"]
    )
    cli_main._argv_hint_leading_hyphen_name()  # no exception expected


def test_leading_hyphen_normal_name_is_not_flagged(monkeypatch) -> None:
    """A normal project name (``myapp``) passes the pre-flight check
    untouched — the guard fires only on tokens that *start with a
    hyphen* (#393 part 3).
    """
    import sys as _sys

    from parbaked.cli import main as cli_main

    monkeypatch.setattr(_sys, "argv", ["parbaked", "new", "myapp"])
    cli_main._argv_hint_leading_hyphen_name()  # no exception expected


def test_leading_hyphen_no_new_subcommand_is_not_flagged(monkeypatch) -> None:
    """If ``new`` isn't in argv at all, the pre-flight check is a
    no-op — only the ``parbaked new <name>`` shape is the misparse
    case (#393 part 3).
    """
    import sys as _sys

    from parbaked.cli import main as cli_main

    monkeypatch.setattr(_sys, "argv", ["parbaked", "version", "--json"])
    cli_main._argv_hint_leading_hyphen_name()  # no exception expected


# ---------------------------------------------------------------------------
# #736 — CLI/MCP parity on ``parbaked new`` path-arg guards.
#
# Pre-fix, ``parbaked new $'bad\x00inj' --parent /tmp --no-install``
# silently scaffolded ``/tmp/bad`` (Typer's argv handling strips at the
# NUL byte before the validator sees it), and OS-rejected ``--parent``
# values (``/``, ``/usr``, ``/zz/nonexistent``) dumped a raw Rich +
# ``OSError`` traceback past the friendly-error envelope. Same family
# as #693 (MCP ``tool_scaffold``) — these tests lock down the CLI side.
# ---------------------------------------------------------------------------


def test_new_rejects_nul_in_name(tmp_path: Path) -> None:
    """NUL byte in ``name`` is rejected with the friendly ``✗`` line
    + exit 2; no project directory materialises on disk (#736).

    Note: real-argv invocation can't repro the NUL case (POSIX execve
    truncates argv strings at NUL before Python sees them), but the
    in-body ``_validate_path_arg`` check catches it via the CliRunner
    / programmatic path that DOES preserve the NUL byte in the str.
    """
    result = runner.invoke(
        cli_app,
        ["new", "bad\x00inj", "--parent", str(tmp_path), "--no-install"],
    )
    assert result.exit_code != 0, result.output
    assert "NUL" in result.output or "control" in result.output
    # No project directory landed on disk under either the truncated
    # or the full name.
    assert not (tmp_path / "bad").exists()
    assert not (tmp_path / "bad\x00inj").exists()


def test_new_rejects_nul_in_parent(tmp_path: Path) -> None:
    """NUL byte in ``--parent`` rejected with the friendly ``✗`` line
    + exit 2; no scaffold runs (#736).
    """
    result = runner.invoke(
        cli_app,
        ["new", "myapp", "--parent", f"{tmp_path}\x00bad", "--no-install"],
    )
    assert result.exit_code != 0, result.output
    assert "NUL" in result.output or "control" in result.output
    # The clean ``tmp_path`` must stay empty — the scaffold never ran.
    assert not (tmp_path / "myapp").exists()


def test_new_rejects_control_chars_in_name(tmp_path: Path) -> None:
    """Non-NUL ASCII control chars (BEL ``\\x07``, ESC ``\\x1b``) in
    ``name`` are also rejected up front — same family as the NUL
    case, same friendly-envelope shape (#736).
    """
    for bad in ("evil\x07name", "esc\x1bname", "del\x7fname"):
        result = runner.invoke(
            cli_app,
            ["new", bad, "--parent", str(tmp_path), "--no-install"],
        )
        assert result.exit_code != 0, f"{bad!r}: {result.output}"
        assert "control" in result.output or "NUL" in result.output, (
            f"{bad!r}: {result.output}"
        )


def test_new_rejects_control_chars_in_parent(tmp_path: Path) -> None:
    """Non-NUL ASCII control chars in ``--parent`` are also rejected
    up front (#736).
    """
    result = runner.invoke(
        cli_app,
        ["new", "myapp", "--parent", f"{tmp_path}\x07bad", "--no-install"],
    )
    assert result.exit_code != 0, result.output
    assert "control" in result.output or "NUL" in result.output


def test_new_handles_readonly_parent(tmp_path: Path, monkeypatch) -> None:
    """``--parent`` pointing at a path the OS refuses to write to
    (read-only fs, permission-denied) surfaces as the friendly
    ``✗ cannot create '<target>': <reason>`` line + exit 1, not a
    raw Rich/``OSError`` traceback (#736).
    """
    real_mkdir = Path.mkdir

    def fake_mkdir(self, *args, **kwargs):
        # Only intercept the scaffold-target mkdir; let setup mkdirs
        # under tmp_path proceed normally so the test scaffolding isn't
        # broken by the patch.
        if self.name == "myapp":
            raise PermissionError(13, "Permission denied")
        return real_mkdir(self, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", fake_mkdir)
    result = runner.invoke(
        cli_app,
        ["new", "myapp", "--parent", str(tmp_path), "--no-install"],
    )
    assert result.exit_code == 1, result.output
    assert "cannot create" in result.output
    assert "Permission denied" in result.output
    # Friendly envelope only — no Rich traceback panel.
    assert "Traceback" not in result.output
    assert "PermissionError" not in result.output


def test_new_handles_nonexistent_parent(tmp_path: Path, monkeypatch) -> None:
    """``--parent`` pointing at a path that can't be created (parent
    chain unwritable) surfaces as the friendly ``✗ cannot create ...``
    line + exit 1 (#736).
    """
    real_mkdir = Path.mkdir

    def fake_mkdir(self, *args, **kwargs):
        if self.name == "myapp":
            # Mimic the macOS read-only-fs errno the issue reports for
            # ``--parent /zz/nonexistent``.
            raise OSError(30, "Read-only file system")
        return real_mkdir(self, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", fake_mkdir)
    result = runner.invoke(
        cli_app,
        ["new", "myapp", "--parent", str(tmp_path), "--no-install"],
    )
    assert result.exit_code == 1, result.output
    assert "cannot create" in result.output
    assert "Read-only file system" in result.output
    assert "Traceback" not in result.output


def test_new_with_valid_parent_works(tmp_path: Path) -> None:
    """Sanity: the path-arg guards + mkdir-wrap don't break the
    common-case (valid parent, normal name) — the scaffold still
    materialises (#736).
    """
    result = runner.invoke(
        cli_app,
        ["new", "myapp", "--parent", str(tmp_path), "--no-install"],
    )
    assert result.exit_code == 0, result.output
    assert (tmp_path / "myapp" / "parbaked.toml").exists()


def test_argv_check_new_path_args_rejects_nul_in_name(monkeypatch) -> None:
    """Direct call: ``_argv_check_new_path_args`` rejects a NUL byte
    in the positional ``name`` with ``sys.exit(2)`` (#736).
    """
    import sys as _sys

    from parbaked.cli import main as cli_main

    monkeypatch.setattr(
        _sys, "argv", ["parbaked", "new", "bad\x00inj", "--parent", "/tmp"]
    )
    try:
        cli_main._argv_check_new_path_args()
    except SystemExit as exc:
        assert exc.code == 2
    else:
        raise AssertionError("expected SystemExit(2)")


def test_argv_check_new_path_args_rejects_nul_in_parent(monkeypatch) -> None:
    """Direct call: ``_argv_check_new_path_args`` rejects a NUL byte
    in ``--parent`` with ``sys.exit(2)`` (#736).
    """
    import sys as _sys

    from parbaked.cli import main as cli_main

    monkeypatch.setattr(
        _sys, "argv", ["parbaked", "new", "ok", "--parent", "/tmp\x00bad"]
    )
    try:
        cli_main._argv_check_new_path_args()
    except SystemExit as exc:
        assert exc.code == 2
    else:
        raise AssertionError("expected SystemExit(2)")


def test_argv_check_new_path_args_accepts_clean_args(monkeypatch) -> None:
    """Clean ``name`` + ``--parent`` argv must pass the pre-flight
    check unchanged — only NUL / control / surrogate / Cf|Cc category
    chars trip the guard (#736).
    """
    import sys as _sys

    from parbaked.cli import main as cli_main

    monkeypatch.setattr(
        _sys,
        "argv",
        ["parbaked", "new", "myapp", "--parent", "/tmp", "--no-install"],
    )
    cli_main._argv_check_new_path_args()  # no exception expected


def test_argv_check_new_path_args_skips_when_no_new_subcommand(monkeypatch) -> None:
    """If ``new`` isn't in argv, the pre-flight check is a no-op (#736)."""
    import sys as _sys

    from parbaked.cli import main as cli_main

    monkeypatch.setattr(_sys, "argv", ["parbaked", "version"])
    cli_main._argv_check_new_path_args()  # no exception expected


# ============================================================
# #753 — ``parbaked new --parent <bad>`` distinguishes
# ENOENT / EACCES / EROFS in the friendly error.
# ============================================================
#
# Pre-fix, ``parbaked new myapp --parent /does/not/exist`` ran
# ``mkdir(parents=True, exist_ok=True)`` against the resolved target,
# which on macOS walks up to the read-only ``/`` and surfaces EROFS
# via the #736 ``except OSError`` wrap. The operator sees "Read-only
# file system" — a misleading hint when the real fix is "the parent
# directory you named doesn't exist."
#
# Post-fix, a pre-flight stat on ``--parent`` classifies the three
# common cases BEFORE mkdir runs, surfacing the right hint:
#
# - ENOENT  → ``✗ --parent '<path>' does not exist``
# - EACCES  → ``✗ --parent '<path>' is not writable (permission denied)``
# - EROFS   → ``✗ --parent '<path>' is on a read-only filesystem``
#
# Anything else (mid-path failure during mkdir, target ``name``
# colliding with a regular file along the way) falls through to the
# existing #736 OSError wrap.


def test_new_distinguishes_enoent_parent(tmp_path: Path) -> None:
    """``--parent`` pointing at a non-existent path surfaces the
    ENOENT-specific hint (#753).

    Triggering case from the brief: a path with a missing parent
    chain. Pre-fix the operator saw "Read-only file system" because
    mkdir(parents=True) walked up to ``/`` on macOS; post-fix the
    pre-flight stat catches ``FileNotFoundError`` and surfaces
    ``does not exist`` instead.
    """
    bogus = tmp_path / "does" / "not" / "exist"
    result = runner.invoke(
        cli_app,
        ["new", "myapp", "--parent", str(bogus), "--no-install"],
    )
    assert result.exit_code == 1, result.output
    # The ENOENT-specific phrasing — "does not exist" — must appear,
    # and the misleading pre-fix "Read-only file system" hint must
    # NOT show up.
    assert "does not exist" in result.output, result.output
    assert "Read-only" not in result.output, result.output
    # Friendly envelope only — no Rich traceback.
    assert "Traceback" not in result.output


def test_new_distinguishes_eacces_parent(tmp_path: Path, monkeypatch) -> None:
    """``--parent`` pointing at a path that exists but refuses to
    stat with EACCES surfaces the permission-denied hint (#753).

    We mock ``Path.stat`` (not ``Path.mkdir``) because the new
    pre-flight runs ``parent_path.stat()`` BEFORE mkdir, and the
    EACCES classification happens at the stat() catch site. Using
    a real chmod-based fixture would be flaky on CI runners that
    run as root (root bypasses mode bits) — the mock pins the
    classification path."""
    real_stat = Path.stat

    def fake_stat(self, *args, **kwargs):
        # Only intercept the caller's literal ``--parent`` path so
        # tmp_path scaffolding mkdirs still work.
        if str(self) == str(tmp_path / "denied"):
            raise PermissionError(13, "Permission denied")
        return real_stat(self, *args, **kwargs)

    # The path must exist as a string the validator runs against —
    # we never touch its real bytes since the mock intercepts. No
    # need to create it.
    monkeypatch.setattr(Path, "stat", fake_stat)
    result = runner.invoke(
        cli_app,
        ["new", "myapp", "--parent", str(tmp_path / "denied"), "--no-install"],
    )
    assert result.exit_code == 1, result.output
    assert "not writable" in result.output, result.output
    assert "permission denied" in result.output.lower(), result.output
    assert "Traceback" not in result.output


def test_new_distinguishes_erofs_parent(tmp_path: Path, monkeypatch) -> None:
    """``--parent`` pointing at a read-only filesystem surfaces the
    EROFS-specific hint (#753). Mocks ``Path.stat`` to raise the
    OSError with the EROFS errno (30 on Linux/macOS)."""
    import errno

    real_stat = Path.stat

    def fake_stat(self, *args, **kwargs):
        if str(self) == str(tmp_path / "rofs"):
            raise OSError(errno.EROFS, "Read-only file system")
        return real_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", fake_stat)
    result = runner.invoke(
        cli_app,
        ["new", "myapp", "--parent", str(tmp_path / "rofs"), "--no-install"],
    )
    assert result.exit_code == 1, result.output
    assert "read-only filesystem" in result.output.lower(), result.output
    # ``--parent`` prefix must be present so the operator knows
    # which arg the OS is complaining about (the misleading
    # "cannot create '<target>': Read-only file system" the pre-
    # fix message produced pointed at the target, not the parent).
    assert "--parent" in result.output, result.output
    assert "Traceback" not in result.output


def test_new_valid_parent_still_works(tmp_path: Path) -> None:
    """Sanity: a valid, existing parent still scaffolds (#753).

    The pre-flight distinguisher must not over-reject the common
    happy path. Mirrors ``test_new_with_valid_parent_works`` (#736)
    but pinned against the #753 stat-call addition specifically."""
    result = runner.invoke(
        cli_app,
        ["new", "myapp2", "--parent", str(tmp_path), "--no-install"],
    )
    assert result.exit_code == 0, result.output
    assert (tmp_path / "myapp2" / "parbaked.toml").exists()
