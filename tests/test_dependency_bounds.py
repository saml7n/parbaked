"""Compatibility bounds for the package and starter projects."""

import json
import tomllib
from importlib import metadata
from pathlib import Path
from unittest.mock import Mock

import pytest
from packaging.requirements import Requirement

from parbaked import _eject_standalone
from parbaked.operations.scaffold import scaffold_project

BOUNDS = ("fastapi>=0.110,<0.137", "mcp>=1.0,<2")
PACKAGE_BOUNDS = (*BOUNDS, "python-multipart>=0.0.37", "pyjwt>=2.15.1")
EJECT_BOUNDS = ("fastapi>=0.110,<0.137", "python-multipart>=0.0.37", "pyjwt>=2.15.1")


def _assert_bounds(dependencies: list[str], bounds: tuple[str, ...]) -> None:
    requirements = [Requirement(dependency) for dependency in dependencies]
    for bound in map(Requirement, bounds):
        assert [req for req in requirements if req.name.lower() == bound.name] == [bound]
    assert not any(req.name.lower() == "starlette" for req in requirements)


def test_declared_dependencies_have_compatibility_bounds() -> None:
    """The source declaration constrains the direct dependencies."""
    pyproject = Path(__file__).resolve().parents[1] / "pyproject.toml"
    _assert_bounds(tomllib.loads(pyproject.read_text())["project"]["dependencies"], PACKAGE_BOUNDS)


def test_installed_metadata_has_compatibility_bounds() -> None:
    """Distribution metadata carries the same bounds to the resolver."""
    requirements = metadata.requires("parbaked")
    assert requirements is not None
    _assert_bounds(requirements, PACKAGE_BOUNDS)


def test_standalone_eject_has_compatibility_bounds() -> None:
    """Standalone eject manifests carry the same direct bounds."""
    _assert_bounds(list(_eject_standalone._DEPENDENCIES), EJECT_BOUNDS)


@pytest.mark.parametrize(
    ("direct_url", "expected_parbaked"),
    [
        (None, "parbaked[mcp]==1.7.0"),
        (
            json.dumps(
                {
                    "url": "https://github.com/saml7n/parbaked.git",
                    "vcs_info": {"vcs": "git", "requested_revision": "dev", "commit_id": "a" * 40},
                }
            ),
            "parbaked[mcp] @ git+https://github.com/saml7n/parbaked.git@" + "a" * 40,
        ),
    ],
    ids=["published-pin", "git-override"],
)
def test_scaffold_has_compatibility_bounds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, direct_url: str | None, expected_parbaked: str
) -> None:
    """Both scaffold install modes preserve their pin and enforce the bounds."""
    dist = Mock(spec=metadata.Distribution)
    dist.read_text.return_value = direct_url
    monkeypatch.setattr(metadata, "distribution", lambda name: dist)

    scaffold_project(tmp_path, "demo")

    dependencies = tomllib.loads((tmp_path / "pyproject.toml").read_text())["project"][
        "dependencies"
    ]
    _assert_bounds(dependencies, BOUNDS)
    assert [dep for dep in dependencies if Requirement(dep).name == "parbaked"] == [
        expected_parbaked
    ]
