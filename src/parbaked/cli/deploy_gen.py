"""Generate ``Dockerfile`` + ``fly.toml`` from ``parbaked.toml`` (#48 v1.0).

v1.0 ``parbaked new`` (#49) stops shipping a hand-written Dockerfile and
fly.toml in the starter — instead ``parbaked deploy`` produces them on
demand from ``parbaked.toml`` into ``.parbaked/build/``. The user has
two fewer files to maintain, and the templates parbaked ships can
evolve (new Python version, new fly.io best-practices) without
forcing every existing project to re-template by hand.

Project-root ``Dockerfile`` or ``fly.toml`` always wins — if you've
ejected (#60) or hand-customized, parbaked never clobbers your files.

The generated ``fly.toml`` carries the v1.0 persistence story (#59):
an ``[[mounts]]`` stanza for ``parbaked_data`` → ``/data`` plus
``PARBAKED_DATABASE_URL=sqlite:////data/parbaked.db`` in ``[env]``.
``ensure_volume`` creates the volume idempotently on first deploy so
the indie dev never has to know what a fly volume is.
"""

from __future__ import annotations

import json
import logging
import subprocess
from importlib import resources
from pathlib import Path

from parbaked.config import ParbakedConfig

logger = logging.getLogger("parbaked.deploy")

BUILD_DIR = Path(".parbaked/build")
VOLUME_NAME = "parbaked_data"


def _read_template(name: str) -> str:
    pkg = resources.files("parbaked.cli.deploy_templates")
    return (pkg / name).read_text()


def _render(content: str, mapping: dict[str, str]) -> str:
    """Replace ``{{KEY}}`` markers from mapping. No Jinja — too heavy."""
    for key, value in mapping.items():
        content = content.replace("{{" + key + "}}", value)
    return content


def generate(target_dir: Path, config: ParbakedConfig) -> tuple[Path, Path]:
    """Render Dockerfile + fly.toml into ``target_dir`` from ``config``.

    Returns ``(dockerfile_path, fly_toml_path)``. Overwrites existing
    files in the target dir — this is the parbaked-owned build cache,
    not user code.
    """
    target_dir.mkdir(parents=True, exist_ok=True)
    mapping = {
        "APP_NAME": config.app_name,
        "FLY_REGION": config.fly_region,
        "FLY_MAX_MACHINES": str(config.fly_max_machines),
        "FLY_MEMORY": config.fly_memory,
    }

    dockerfile_path = target_dir / "Dockerfile"
    dockerfile_path.write_text(_render(_read_template("Dockerfile.tpl"), mapping))

    fly_toml_path = target_dir / "fly.toml"
    fly_toml_path.write_text(_render(_read_template("fly.toml.tpl"), mapping))

    return dockerfile_path, fly_toml_path


def user_owns_deploy_files() -> bool:
    """True if a hand-written ``Dockerfile`` or ``fly.toml`` exists at
    project root. v0.7-style projects always hit this branch; v1.0
    kernel projects don't.
    """
    return Path("Dockerfile").exists() or Path("fly.toml").exists()


def ensure_volume(config: ParbakedConfig) -> bool:
    """Create the ``parbaked_data`` volume on fly.io if missing.

    Returns ``True`` if the volume was created (or already existed and
    we confirmed it), ``False`` if we couldn't verify either way (fly
    CLI errored, parse failed). Non-fatal — ``parbaked deploy`` will
    proceed regardless and fly itself will surface volume errors with
    a clearer message than we could.
    """
    try:
        result = subprocess.run(
            ["fly", "volumes", "list", "--json"],
            capture_output=True,
            text=True,
            check=False,
        )
    except (FileNotFoundError, OSError) as exc:
        logger.debug("fly volumes list failed: %s", exc)
        return False

    if result.returncode == 0:
        try:
            volumes = json.loads(result.stdout)
            for vol in volumes:
                if vol.get("name") == VOLUME_NAME:
                    return True  # exists
        except (json.JSONDecodeError, AttributeError, TypeError):
            pass

    # Create the volume. ``--yes`` skips the interactive confirmation;
    # ``--region`` picks the same region the generated fly.toml uses.
    create = subprocess.run(
        [
            "fly", "volumes", "create", VOLUME_NAME,
            "--size", "1",
            "--region", config.fly_region,
            "--yes",
        ],
        check=False,
    )
    return create.returncode == 0
