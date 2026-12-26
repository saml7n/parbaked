"""Workflow validation tests for cutting and publishing releases."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
CUT_RELEASE_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "cut-release.yml"
RELEASE_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "release.yml"


def _load_workflow(path: Path = CUT_RELEASE_WORKFLOW) -> dict:
    # BaseLoader keeps ``on`` as a string key instead of coercing it to bool True.
    data = yaml.load(path.read_text(), Loader=yaml.BaseLoader)
    assert isinstance(data, dict)
    return data


def test_cut_release_workflow_exists_and_uses_workflow_dispatch() -> None:
    assert CUT_RELEASE_WORKFLOW.is_file(), "Missing .github/workflows/cut-release.yml"
    wf = _load_workflow()

    on_cfg = wf["on"]
    assert list(on_cfg.keys()) == ["workflow_dispatch"]

    version_input = on_cfg["workflow_dispatch"]["inputs"]["version"]
    assert version_input["required"] == "true"
    assert version_input["type"] == "string"


def test_cut_release_workflow_permissions_and_checkout() -> None:
    wf = _load_workflow()
    assert wf["permissions"] == {"contents": "write"}

    steps = wf["jobs"]["cut-release"]["steps"]
    checkout = steps[0]
    assert checkout["uses"].startswith("actions/checkout@")
    assert checkout["with"]["ref"] == "main"
    assert checkout["with"]["fetch-depth"] == "0"


def test_cut_release_workflow_runs_lockstep_tests_and_pushes_annotated_tag() -> None:
    wf = _load_workflow()
    steps = wf["jobs"]["cut-release"]["steps"]
    run_blocks = [step.get("run", "") for step in steps]
    combined = "\n".join(run_blocks)

    assert "pyproject.toml" in combined
    assert "tests/test_release_consistency.py" in combined
    assert "uv run pytest -v" in combined
    assert 'git tag -a "${TAG}"' in combined
    assert 'git push origin "${TAG}"' in combined


def test_release_workflow_triggers_and_scopes_oidc_permissions() -> None:
    """Expose tag dispatch and grant OIDC only to the publishing jobs."""
    wf = _load_workflow(RELEASE_WORKFLOW)
    assert wf["on"]["push"]["tags"] == ["v*"]
    tag_input = wf["on"]["workflow_dispatch"]["inputs"]["tag"]
    assert tag_input["required"] == "true"
    assert tag_input["type"] == "string"
    assert wf["permissions"] == {"contents": "read"}
    assert {
        name: job["permissions"]
        for name, job in wf["jobs"].items()
        if job.get("permissions", {}).get("id-token") == "write"
    } == {
        "release": {"contents": "read", "id-token": "write"},
        "publish-mcp-registry": {"contents": "read", "id-token": "write"},
    }


def test_release_workflow_publishes_to_mcp_registry_after_pypi() -> None:
    """Check gating, dispatch retries, and the verified publisher command order."""
    jobs = _load_workflow(RELEASE_WORKFLOW)["jobs"]
    release = jobs["release"]
    registry = jobs["publish-mcp-registry"]
    assert registry["needs"] == "release"
    assert registry["if"] == release["if"]
    for marker in ("a", "b", "rc", "dev", "-"):
        assert f"!contains(github.ref_name, '{marker}')" in release["if"]

    pypi = next(step for step in release["steps"] if step["name"] == "Publish to PyPI")
    assert pypi["with"]["skip-existing"] == "${{ github.event_name == 'workflow_dispatch' }}"

    assert re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", registry["env"]["MCP_PUBLISHER_VERSION"])
    checkout, manifest_gate, install_cosign, verify, authenticate, publish = registry["steps"]
    assert checkout["with"]["ref"] == release["steps"][0]["with"]["ref"]
    assert manifest_gate["name"] == "Verify stable tag matches server.json version"
    assert re.fullmatch(r"sigstore/cosign-installer@[0-9a-f]{40}", install_cosign["uses"])
    assert "cosign verify-blob" in verify["run"]
    assert '"$archive.sigstore.json"' in verify["run"]
    assert "refs/tags/${MCP_PUBLISHER_VERSION}" in verify["run"]
    assert verify["run"].index("cosign verify-blob") < verify["run"].index("tar xzf")
    assert authenticate["run"] == "./mcp-publisher login github-oidc"
    assert publish["run"] == "./mcp-publisher publish"


@pytest.mark.parametrize(
    ("tag", "error"),
    [
        ("v1.5.0", ""),
        ("", "not a stable"),
        ("v1.5.0rc1", "not a stable"),
        ("v1.5.0-beta.1", "not a stable"),
        ("v1.5.1", "does not match"),
    ],
)
def test_release_workflow_checks_target_tag_before_publishing(
    tmp_path: Path, tag: str, error: str
) -> None:
    """Run the tag gate shared by tag pushes and manual dispatches."""
    steps = _load_workflow(RELEASE_WORKFLOW)["jobs"]["release"]["steps"]
    gate = next(step for step in steps if "TARGET_TAG" in step.get("env", {}))
    assert gate["env"]["TARGET_TAG"] == (
        "${{ github.event_name == 'workflow_dispatch' && inputs.tag || github.ref_name }}"
    )
    assert steps.index(gate) < next(
        index for index, step in enumerate(steps) if step["name"] == "Publish to PyPI"
    )
    script = gate["run"].split("<<'PY'\n", 1)[1].rsplit("\nPY", 1)[0]
    (tmp_path / "pyproject.toml").write_text('[project]\nversion = "1.5.0"\n')
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=tmp_path,
        env={**os.environ, "TARGET_TAG": tag},
        capture_output=True,
        text=True,
        check=False,
    )
    if error:
        assert result.returncode == 1
        assert error in result.stderr
    else:
        assert result.returncode == 0, result.stderr
        assert "Verified stable tag v1.5.0" in result.stdout


@pytest.mark.parametrize(
    ("tag", "manifest_version", "package_versions", "error"),
    [
        ("v1.5.0", "1.5.0", ["1.5.0", "1.5.0"], ""),
        ("v1.4.1", "1.4.1a6", ["1.4.1a6"], "server.json version '1.4.1a6'"),
        ("v1.4.1", "1.4.1", ["1.4.1", "1.4.1a6"], "server.json packages[1] version '1.4.1a6'"),
        ("", "1.5.0", ["1.5.0"], "not a stable"),
    ],
)
def test_registry_workflow_checks_manifest_versions_before_publishing(
    tmp_path: Path, tag: str, manifest_version: str, package_versions: list[str], error: str
) -> None:
    """Run the Registry gate against matching and mismatched tag manifests."""
    steps = _load_workflow(RELEASE_WORKFLOW)["jobs"]["publish-mcp-registry"]["steps"]
    gate = next(
        step for step in steps if step["name"] == "Verify stable tag matches server.json version"
    )
    assert gate["env"]["TARGET_TAG"] == (
        "${{ github.event_name == 'workflow_dispatch' && inputs.tag || github.ref_name }}"
    )
    (tmp_path / "server.json").write_text(
        json.dumps(
            {"version": manifest_version, "packages": [{"version": v} for v in package_versions]}
        )
    )
    script = gate["run"].split("<<'PY'\n", 1)[1].rsplit("\nPY", 1)[0]
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=tmp_path,
        env={**os.environ, "TARGET_TAG": tag},
        capture_output=True,
        text=True,
        check=False,
    )
    if error:
        assert result.returncode == 1
        assert error in result.stderr
    else:
        assert result.returncode == 0, result.stderr
        assert "Verified stable tag v1.5.0" in result.stdout
