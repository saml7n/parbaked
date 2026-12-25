"""Workflow YAML validation tests for ``.github/workflows/cut-release.yml`` (#375)."""

from __future__ import annotations

from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
CUT_RELEASE_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "cut-release.yml"


def _load_workflow() -> dict:
    # BaseLoader keeps ``on`` as a string key instead of coercing it to bool True.
    data = yaml.load(CUT_RELEASE_WORKFLOW.read_text(), Loader=yaml.BaseLoader)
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
