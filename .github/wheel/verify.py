"""Capture only test IDs, outcomes and provenance. Never archive fixture data or logs."""

import hashlib
import json
import os
import sys
import sysconfig
import tomllib
from collections import Counter
from importlib.metadata import version
from pathlib import Path

import pytest

import parbaked

# Keep selectors explicit so a renamed or removed module breaks the run.
MODULES = [
    "frontend",
    "log_filters",
    "log_format_default",
    "logging",
    "signup_password_redact",
    "resend",
    "email_shape_parity_all_surfaces",
    "html_emails",
    "signup_email_sent",
    "account_self_service",
    "require_admin",
    "admin_logout_survives_restart",
    "queue",
    "user_projection_tz",
    "route_autodiscovery",
    "cli_new",
    "cli_paths",
    "eject",
    "eject_round_trip",
    "eject_completeness",
    "operations_deploy",
    "config",
    "config_toml",
    "mcp_server",
    "ratelimit_decorator",
    "kernel_routes",
    "fly_app_name",
    "reserved_paths",
    "path_claim_registry",
    "migrations",
    "deploy_wizard",
]


class Results:
    def __init__(self):
        self.results = {}

    def pytest_collection_finish(self, session):
        for item in session.items:
            self.results[item.nodeid] = "missing"

    def pytest_runtest_logreport(self, report):
        if report.failed:
            self.results[report.nodeid] = "failed"
        elif report.skipped or hasattr(report, "wasxfail"):
            self.results[report.nodeid] = "skipped"
        elif report.when == "call":
            self.results[report.nodeid] = "passed"


def main():
    wheel = Path(sys.argv[1])
    package = Path(parbaked.__file__).resolve()
    expected = tomllib.loads(Path("pyproject.toml").read_text())["project"]["version"]
    if package != Path(sysconfig.get_path("purelib")).resolve() / "parbaked/__init__.py":
        raise SystemExit("Parbaked was not imported from this environment's site-packages")
    if parbaked.__version__ != expected or version("parbaked") != expected:
        raise SystemExit("Imported version differs from the source distribution")
    if os.getenv("GITHUB_REF_TYPE") == "tag" and os.environ["GITHUB_REF_NAME"] != "v" + expected:
        raise SystemExit("Tag differs from wheel version")
    stages = json.loads((Path(os.environ["RUNNER_TEMP"]) / "example-upgrade.json").read_text())
    if stages != {"seed": "1.4.0", "upgrade": expected, "restart": expected}:
        raise SystemExit("Missing example upgrade or restart evidence")
    results = Results()
    targets = [f"tests/test_{name}.py" for name in MODULES] + ["tests/test_wheel_surfaces.py"]
    code = pytest.main(["-q", "--tb=short", "--disable-warnings", *targets], plugins=[results])
    counts = Counter(results.results.values())
    # Hash parameter values because some cases use synthetic secrets or control characters.
    ids = {}
    for node, status in results.results.items():
        if not node.startswith("tests/test_wheel_surfaces.py::") and "[" in node:
            node = node.split("[", 1)[0] + "@" + hashlib.sha256(node.encode()).hexdigest()[:16]
        if node in ids:
            raise SystemExit("Duplicate test identifier")
        ids[node] = status
    data = {
        "schema": 2,
        "example_upgrade": stages,
        "repository": os.environ["GITHUB_REPOSITORY"],
        "run_id": os.environ["GITHUB_RUN_ID"],
        "run_attempt": os.environ["GITHUB_RUN_ATTEMPT"],
        "suite_sha": os.environ["GITHUB_SHA"],
        "commit_sha": os.environ["TARGET_SHA"],
        "wheel_sha256": hashlib.sha256(wheel.read_bytes()).hexdigest(),
        "version": parbaked.__version__,
        "import_path": str(package),
        "python": sys.version.split()[0],
        "dependencies": {
            k: version(k)
            for k in ("fastapi", "starlette", "mcp", "sqlalchemy", "pydantic", "uvicorn")
        },
        "pytest_exit": int(code),
        "counts": dict(counts),
        "tests": ids,
    }
    path = Path(os.environ["RUNNER_TEMP"]) / "wheel-results.json"
    path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n")
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as summary:
        print(f"Wheel `{expected}` from `{data['commit_sha']}`", file=summary)
        print(f"\nSHA-256 `{data['wheel_sha256']}`\n\nOutcomes `{dict(counts)}`", file=summary)
    if code or not ids or set(counts) != {"passed"}:
        raise SystemExit("Incomplete installed-wheel verification")


if __name__ == "__main__":
    main()
