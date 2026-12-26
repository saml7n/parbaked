"""Direct unit tests for :mod:`parbaked.operations.scaffold` (#228).

The CLI ``parbaked new`` and the MCP ``tool_scaffold`` both wrap
:func:`scaffold_project`; pre-#228 each had its own copy of the
template-walk loop, and the MCP server imported a private helper from
``parbaked.cli.main``. These tests exercise the operation directly —
no typer / no MCP runtime — to lock the contract independent of either
wrapper.
"""

from __future__ import annotations

import json
import tomllib
from pathlib import Path

import pytest

from parbaked.operations import scaffold as scaffold_mod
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


def test_scaffold_project_pins_resolvable_pypi_version(
    tmp_path: Path,
) -> None:
    """#980: the generated ``pyproject.toml`` must pin parbaked to the
    last PyPI-published version (``_SCAFFOLD_PARBAKED_PIN``), NOT the live
    ``__version__`` — which advances past PyPI under the tag-only flow and
    would make ``uv``/``parbaked dev`` fail with ``No solution found``.
    """
    from parbaked import __version__
    from parbaked.operations.scaffold import _SCAFFOLD_PARBAKED_PIN

    target = tmp_path / "demo"
    target.mkdir()

    scaffold_project(target, "demo")

    pyproject = (target / "pyproject.toml").read_text()
    assert "{{PARBAKED_DEP}}" not in pyproject
    assert "{{PARBAKED_VERSION}}" not in pyproject
    deps = tomllib.loads(pyproject)["project"]["dependencies"]
    # The dependency pin is the resolvable PyPI version…
    assert f"parbaked[mcp]=={_SCAFFOLD_PARBAKED_PIN}" in deps
    # …and the constant is hard-pinned to the last PyPI release (1.5.0), so a
    # stale or unpublished pin is caught here.
    assert _SCAFFOLD_PARBAKED_PIN == "1.5.0"
    # Decoupling guard: while the tag-only flow holds, the live dev
    # version must NOT be what gets pinned into the consumer project.
    if __version__ != _SCAFFOLD_PARBAKED_PIN:
        assert f"parbaked[mcp]=={__version__}" not in deps


def test_scaffold_project_skips_byte_compiled_artifacts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#529: ``parbaked new`` / ``tool_scaffold`` crashed with
    ``UnicodeDecodeError`` when the packaged templates dir had a stray
    ``.pyc`` or ``__pycache__/`` from ``python -m compileall``,
    ``uv pip install --compile-bytecode``, or an LSP that auto-imported
    a templates module.

    Reproduce by pointing the walk at a temp templates tree that
    contains a real binary ``.pyc`` alongside the source ``.tpl``
    files, then assert the walk completes and lays down the source
    files without touching the binary one.
    """
    # Build a synthetic templates dir mirroring the real layout: a
    # ``models.py.tpl`` plus the kind of byte-compiled artifacts the
    # issue reports (a ``__pycache__/`` next to a stray ``hooks.pyc``).
    fake_templates = tmp_path / "_fake_templates"
    fake_templates.mkdir()
    (fake_templates / "parbaked.toml.tpl").write_text('app_name = "{{APP_NAME}}"\n')
    (fake_templates / "gitignore.tpl").write_text(".venv\n")
    (fake_templates / "pyproject.toml.tpl").write_text("[project]\nname = '{{APP_NAME}}'\n")
    (fake_templates / "models.py.tpl").write_text("class Demo: pass\n")
    # Real binary .pyc — magic number bytes that genuinely cannot decode
    # as UTF-8. The issue's UnicodeDecodeError fires off ``read_text()``
    # so we must use a byte sequence that's invalid UTF-8, not a fake
    # text file with a ``.pyc`` suffix.
    pycache = fake_templates / "__pycache__"
    pycache.mkdir()
    (pycache / "hooks.cpython-314.pyc").write_bytes(b"\xcc\r\r\n\x00\x00\x00\x00")
    (fake_templates / "stray.pyc").write_bytes(b"\xcc\r\r\n\x00\x00\x00\x00")

    monkeypatch.setattr(scaffold_mod, "_starter_templates_dir", lambda: fake_templates)

    target = tmp_path / "demo"
    target.mkdir()

    # Must not raise — pre-fix this crashed at ``read_text()`` on the
    # first binary .pyc the walk encountered.
    scaffold_project(target, "demo")

    # The text templates landed.
    assert (target / "parbaked.toml").exists()
    assert (target / "models.py").exists()
    # The byte-compiled artifacts did NOT land anywhere in the output.
    assert not (target / "__pycache__").exists()
    assert not (target / "stray.pyc").exists()
    assert not (target / "hooks.cpython-314.pyc").exists()


def test_scaffold_manifest_skips_byte_compiled_artifacts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The manifest helper drives the ``--force`` warning in
    ``parbaked new``; it must walk the same set of files
    ``scaffold_project`` writes — i.e. also skip ``__pycache__`` /
    ``.pyc`` / ``.pyo`` (#529). A divergence would either over-warn
    the operator about phantom .pyc overwrites or under-warn them by
    missing a real scaffold-owned file in the iteration the manifest
    drives.
    """
    fake_templates = tmp_path / "_fake_templates"
    fake_templates.mkdir()
    (fake_templates / "parbaked.toml.tpl").write_text('app_name = "x"\n')
    (fake_templates / "models.py.tpl").write_text("# m\n")
    pycache = fake_templates / "__pycache__"
    pycache.mkdir()
    (pycache / "hooks.cpython-314.pyc").write_bytes(b"\xcc\r\r\n")

    monkeypatch.setattr(scaffold_mod, "_starter_templates_dir", lambda: fake_templates)

    manifest = scaffold_mod.scaffold_template_manifest()
    rendered = {str(p) for p in manifest}
    assert "parbaked.toml" in rendered
    assert "models.py" in rendered
    # No __pycache__-derived entries in the manifest.
    assert not any(".pyc" in s or "__pycache__" in s for s in rendered), (
        f"manifest leaked byte-compiled artifacts: {rendered!r}"
    )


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


# --------------------------------------------------------------------- #355
# Install-source-aware pinning. When parbaked itself was installed from a
# git URL (``uv tool install ... @ git+...``), the scaffold must pin the
# new project to the same git URL — pinning to PyPI in that case silently
# downgrades the consumer's runtime to whatever's on PyPI even though the
# CLI is N commits ahead. The detection rides PEP 610 ``direct_url.json``.


class _FakeDist:
    """Minimal stand-in for ``importlib.metadata.Distribution``.

    Only implements ``read_text`` because that's the surface
    :func:`_parbaked_install_spec` calls; the real Distribution does a
    bunch of egg-info / dist-info bookkeeping we don't need here.
    """

    def __init__(self, direct_url: str | None) -> None:
        self._direct_url = direct_url

    def read_text(self, name: str) -> str | None:
        if name == "direct_url.json":
            return self._direct_url
        return None


@pytest.fixture
def _patch_dist(monkeypatch: pytest.MonkeyPatch):
    """Replace ``importlib.metadata.distribution`` inside the scaffold
    module so each test controls what ``direct_url.json`` looks like."""

    def _install(direct_url: str | None) -> None:
        def _fake_dist(name: str) -> _FakeDist:
            assert name == "parbaked", f"unexpected distribution lookup: {name!r}"
            return _FakeDist(direct_url)

        monkeypatch.setattr(scaffold_mod.importlib.metadata, "distribution", _fake_dist)

    return _install


def test_install_spec_falls_back_to_pypi_when_no_direct_url(_patch_dist) -> None:
    """No ``direct_url.json`` (classic ``pip install parbaked`` from
    PyPI) → pin to ``parbaked[mcp]==<_SCAFFOLD_PARBAKED_PIN>``. This is the
    pre-#355 PyPI-pin path, now pinned to the last *published* version
    rather than the live ``__version__`` (#980)."""
    from parbaked.operations.scaffold import _SCAFFOLD_PARBAKED_PIN

    _patch_dist(None)
    assert scaffold_mod._parbaked_install_spec() == f"parbaked[mcp]=={_SCAFFOLD_PARBAKED_PIN}"


def test_install_spec_falls_back_to_pypi_for_editable_install(_patch_dist) -> None:
    """``direct_url.json`` with a ``dir_info`` block (editable / local
    checkout install) → still pin to PyPI. We can't write the local
    path into a consumer's pyproject — it wouldn't resolve on their
    machine, let alone in the deployed Docker image."""
    from parbaked.operations.scaffold import _SCAFFOLD_PARBAKED_PIN

    _patch_dist(
        json.dumps(
            {
                "url": "file:///Users/dev/Projects/parbaked",
                "dir_info": {"editable": True},
            }
        )
    )
    assert scaffold_mod._parbaked_install_spec() == f"parbaked[mcp]=={_SCAFFOLD_PARBAKED_PIN}"


def test_install_spec_uses_git_url_when_installed_from_vcs(_patch_dist) -> None:
    """``direct_url.json`` with a ``vcs_info`` block (e.g.
    ``uv tool install ... @ git+https://github.com/saml7n/parbaked.git@main``)
    → pin the scaffolded project to the same git URL at the resolved
    commit SHA. The CLI and the runtime then run the same code.

    Closes #355.
    """
    _patch_dist(
        json.dumps(
            {
                "url": "https://github.com/saml7n/parbaked.git",
                "vcs_info": {
                    "vcs": "git",
                    "requested_revision": "main",
                    "commit_id": "deadbeef" * 5,
                },
            }
        )
    )
    spec = scaffold_mod._parbaked_install_spec()
    assert spec == (
        "parbaked[mcp] @ git+https://github.com/saml7n/parbaked.git@" + ("deadbeef" * 5)
    )


def test_install_spec_falls_back_to_requested_revision_without_commit(
    _patch_dist,
) -> None:
    """Older installers may write ``requested_revision`` (branch / tag)
    without a resolved ``commit_id``. The spec must still pin — to the
    requested ref — rather than silently dropping the git URL and
    pinning to PyPI."""
    _patch_dist(
        json.dumps(
            {
                "url": "https://github.com/saml7n/parbaked.git",
                "vcs_info": {"vcs": "git", "requested_revision": "v1.3.0a6"},
            }
        )
    )
    assert (
        scaffold_mod._parbaked_install_spec()
        == "parbaked[mcp] @ git+https://github.com/saml7n/parbaked.git@v1.3.0a6"
    )


def test_install_spec_falls_back_to_main_without_any_ref(_patch_dist) -> None:
    """Edge case: ``vcs_info`` present but neither ``commit_id`` nor
    ``requested_revision`` is recorded. We pin to ``main`` rather than
    write a bare ``git+<url>`` that could resolve to whatever the
    default branch later renames to."""
    _patch_dist(
        json.dumps(
            {
                "url": "https://github.com/saml7n/parbaked.git",
                "vcs_info": {"vcs": "git"},
            }
        )
    )
    assert (
        scaffold_mod._parbaked_install_spec()
        == "parbaked[mcp] @ git+https://github.com/saml7n/parbaked.git@main"
    )


def test_install_spec_ignores_malformed_direct_url(_patch_dist) -> None:
    """A truncated / non-JSON ``direct_url.json`` must not crash the
    scaffold — we fall back to the PyPI pin rather than propagating
    a ``json.JSONDecodeError`` out of a user-facing CLI command."""
    from parbaked.operations.scaffold import _SCAFFOLD_PARBAKED_PIN

    _patch_dist("not-json {{")
    assert scaffold_mod._parbaked_install_spec() == f"parbaked[mcp]=={_SCAFFOLD_PARBAKED_PIN}"


def test_scaffold_project_renders_git_dep_into_pyproject(tmp_path: Path, _patch_dist) -> None:
    """End-to-end through the walk: a git-installed parbaked must
    result in the scaffolded ``pyproject.toml`` carrying the git URL,
    not the PyPI pin.
    """
    _patch_dist(
        json.dumps(
            {
                "url": "https://github.com/saml7n/parbaked.git",
                "vcs_info": {
                    "vcs": "git",
                    "requested_revision": "main",
                    "commit_id": "a" * 40,
                },
            }
        )
    )

    target = tmp_path / "demo"
    target.mkdir()
    scaffold_project(target, "demo")

    body = (target / "pyproject.toml").read_text()
    assert ("parbaked[mcp] @ git+https://github.com/saml7n/parbaked.git@" + ("a" * 40)) in body
    # The PyPI pin must NOT appear — otherwise both lines would land and
    # uv would pick the second, defeating the fix.
    assert "parbaked[mcp]==" not in body
