"""Direct unit tests for :mod:`parbaked.operations.scaffold` (#228).

The CLI ``parbaked new`` and the MCP ``tool_scaffold`` both wrap
:func:`scaffold_project`; pre-#228 each had its own copy of the
template-walk loop, and the MCP server imported a private helper from
``parbaked.cli.main``. These tests exercise the operation directly —
no typer / no MCP runtime — to lock the contract independent of either
wrapper.
"""

from __future__ import annotations

from pathlib import Path

from parbaked.operations.scaffold import scaffold_project


def test_scaffold_project_creates_kernel_layout(tmp_path: Path) -> None:
    """The walk must lay down every file the starter ships, including the
    files that get renamed (``gitignore.tpl`` → ``.gitignore``) and those
    that just have the ``.tpl`` suffix stripped (``models.py.tpl`` →
    ``models.py``).
    """
    target = tmp_path / "myapp"
    target.mkdir()

    scaffold_project(target, "myapp")

    # Files written via the explicit-rename map.
    assert (target / ".gitignore").exists()
    assert (target / "pyproject.toml").exists()
    assert (target / "parbaked.toml").exists()

    # Files written via the generic ``.tpl`` strip.
    assert (target / "models.py").exists()
    # _example.py is intentionally not auto-mounted (leading underscore).
    assert (target / "routes" / "_example.py").exists()


def test_scaffold_project_renders_app_name_placeholder(tmp_path: Path) -> None:
    """``{{APP_NAME}}`` in the templates must be replaced everywhere the
    name appears.
    """
    target = tmp_path / "leaderboard"
    target.mkdir()

    scaffold_project(target, "leaderboard")

    # ``parbaked.toml`` carries ``app_name = "{{APP_NAME}}"`` — the
    # placeholder must resolve.
    toml = (target / "parbaked.toml").read_text()
    assert "{{APP_NAME}}" not in toml
    assert "leaderboard" in toml


def test_scaffold_project_renders_parbaked_version_placeholder(
    tmp_path: Path,
) -> None:
    """``{{PARBAKED_VERSION}}`` in ``pyproject.toml.tpl`` must resolve to
    the installed parbaked version — otherwise ``uv sync`` in the
    generated project would float versions.
    """
    from parbaked import __version__

    target = tmp_path / "demo"
    target.mkdir()

    scaffold_project(target, "demo")

    pyproject = (target / "pyproject.toml").read_text()
    assert "{{PARBAKED_VERSION}}" not in pyproject
    assert __version__ in pyproject


def test_scaffold_project_creates_nested_directories(tmp_path: Path) -> None:
    """The walk must ``mkdir(parents=True)`` for nested template paths —
    if a template lives at ``routes/_example.py.tpl`` and ``routes/`` is
    missing in ``target``, the walk must create it rather than crash.
    """
    target = tmp_path / "nested"
    target.mkdir()
    # Don't pre-create ``routes/`` — the operation must do it.

    scaffold_project(target, "nested")

    assert (target / "routes").is_dir()
    assert (target / "routes" / "_example.py").is_file()
