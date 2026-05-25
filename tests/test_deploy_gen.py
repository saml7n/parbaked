"""``parbaked deploy`` generates Dockerfile + fly.toml from parbaked.toml (#48).

Pins the templates' shape and the deploy command's wiring: project-root
user files always win, otherwise parbaked renders into ``.parbaked/build/``
and points ``fly deploy --config / --dockerfile`` at them. The generated
fly.toml carries the persistence story (#59) — ``[[mounts]]`` for the
``parbaked_data`` volume and ``PARBAKED_DATABASE_URL`` set to the mount
point.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from parbaked import ParbakedConfig
from parbaked.cli.deploy_gen import (
    BUILD_DIR,
    generate,
    user_owns_deploy_files,
    write_dockerignore_if_missing,
)
from parbaked.cli.main import app as cli_app
from parbaked.config import FrontendConfig


@pytest.fixture(autouse=True)
def _isolated_cwd(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for k in list(os.environ):
        if k.startswith("PARBAKED_"):
            monkeypatch.delenv(k, raising=False)


# -------------------- generate() --------------------


def test_generate_writes_dockerfile_and_fly_toml(tmp_path: Path) -> None:
    cfg = ParbakedConfig(app_name="testapp")
    dockerfile, fly_toml = generate(tmp_path / "build", cfg)
    assert dockerfile.exists()
    assert fly_toml.exists()


def test_generate_does_not_touch_project_root_dockerignore(tmp_path: Path) -> None:
    """#248 Devin follow-up: ``generate()`` is shared by deploy AND eject.
    Eject's contract is "leave the consumer's project root untouched."
    So ``generate()`` must NOT write ``.dockerignore`` to CWD — that's
    the deploy-specific caller's job (see
    ``test_write_dockerignore_if_missing_*``).
    """
    cfg = ParbakedConfig(app_name="testapp")
    generate(tmp_path / "build", cfg)
    assert not (tmp_path / ".dockerignore").exists(), (
        "generate() must not write .dockerignore — call "
        "write_dockerignore_if_missing() from the deploy path only"
    )


def test_write_dockerignore_if_missing_writes_to_build_context_root(
    tmp_path: Path,
) -> None:
    """#248: ``.dockerignore`` MUST land at the docker build-context root
    (CWD), not next to the Dockerfile in BUILD_DIR — Docker reads it from
    the build context. Without it, ``COPY . .`` clobbers the container's
    just-built ``.venv/`` with the host's wrong-platform venv and the CMD
    becomes a wrong-arch binary.

    Must list ``.venv/`` and ``.parbaked.json`` at minimum.
    """
    path = write_dockerignore_if_missing()
    assert path is not None
    assert path == Path(".dockerignore")
    body = path.read_text()
    assert ".venv/" in body, ".dockerignore must exclude .venv/ to fix #248"
    assert ".parbaked.json" in body, ".dockerignore must keep secrets out of the image"


def test_write_dockerignore_if_missing_preserves_user_owned_file(
    tmp_path: Path,
) -> None:
    """If the user has a hand-written ``.dockerignore`` at CWD, the helper
    must leave it untouched — overwriting their customisations on every
    deploy is the wrong default. They own the file once it exists.
    """
    user_content = "# my custom dockerignore\nfoo/\n"
    Path(".dockerignore").write_text(user_content)
    result = write_dockerignore_if_missing()
    assert result is None, "must return None when a user file already exists"
    assert Path(".dockerignore").read_text() == user_content


def test_generated_dockerfile_uses_kernel_runtime() -> None:
    """The CMD must invoke ``parbaked.runtime:create_app --factory`` so
    v1.0 kernel projects (no main.py) boot under uvicorn correctly.

    #247: since ``uv sync`` (the install command that actually accepts
    ``--frozen``) installs into ``.venv`` rather than the system
    interpreter, the CMD must call uvicorn from the venv — bare
    ``uvicorn`` would not be on PATH.
    """
    cfg = ParbakedConfig(app_name="testapp")
    dockerfile, _ = generate(Path("build"), cfg)
    body = dockerfile.read_text()
    assert "parbaked.runtime:create_app" in body
    assert "--factory" in body
    assert ".venv/bin/uvicorn" in body
    # main:app is the v0.7 library-mode CMD — must NOT be in the v1.0 template
    assert "main:app" not in body


def test_generated_dockerfile_passes_no_proxy_headers(tmp_path: Path) -> None:
    """#722: the CMD line MUST include ``--no-proxy-headers`` so
    uvicorn's ProxyHeadersMiddleware doesn't pre-mutate
    ``request.client.host`` from a request-supplied ``X-Forwarded-For``.
    parbaked owns the trust decision via ``trust_proxy_headers`` (the
    deploy generator sets ``PARBAKED_TRUST_PROXY_HEADERS=true`` in
    fly.toml's ``[env]``, and ``_clientip.client_ip`` then reads XFF
    directly). Letting uvicorn rewrite the scope opens a rate-limit
    bucket bypass on any deploy whose immediate uvicorn peer is loopback
    (``nginx → 127.0.0.1:8000 → uvicorn``)."""
    cfg = ParbakedConfig(app_name="testapp")
    dockerfile, _ = generate(tmp_path / "build", cfg)
    body = dockerfile.read_text()
    assert "--no-proxy-headers" in body, (
        f"--no-proxy-headers missing from Dockerfile CMD:\n{body}"
    )


# -------------------- v1.3 #158: reproducible Docker builds --------------------


def test_dockerfile_uses_uv_image(tmp_path: Path) -> None:
    """#158: drop ``python:3.12-slim`` + ``pip install uv`` in favour of
    the official ``ghcr.io/astral-sh/uv:python3.12-bookworm-slim`` base.
    Smaller image, uv bundled, one fewer layer.

    #247: the published tag pattern is ``python<X.Y>-<distro>-<variant>``,
    so the ``-slim`` variant suffix comes AFTER the distro. The
    ``slim-bookworm`` ordering does not exist on ghcr.io/astral-sh/uv
    and pulls return ``manifest unknown``.
    """
    cfg = ParbakedConfig(app_name="testapp")
    dockerfile, _ = generate(tmp_path / "build", cfg)
    body = dockerfile.read_text()
    assert body.startswith("FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim")
    # The old base + the now-redundant `pip install uv` line must be gone.
    assert "FROM python:3.12-slim" not in body
    assert "pip install --no-cache-dir uv" not in body
    # #247: the (broken) reversed tag must NOT come back via copy-paste.
    assert "python3.12-slim-bookworm" not in body


def test_dockerfile_copies_lockfile(tmp_path: Path) -> None:
    """#158: ``uv.lock`` ships into the image alongside ``pyproject.toml``
    so the build is reproducible. The ``uv.lock*`` glob keeps the file
    optional (legacy projects without a lock still build)."""
    cfg = ParbakedConfig(app_name="testapp")
    dockerfile, _ = generate(tmp_path / "build", cfg)
    body = dockerfile.read_text()
    assert "COPY pyproject.toml uv.lock*" in body


def test_dockerfile_uses_frozen_install(tmp_path: Path) -> None:
    """#158: ``--frozen`` refuses to mutate the lock at build time. If
    pyproject drifts from uv.lock, the build fails loudly instead of
    silently floating versions and resurrecting the "deploy broke on
    a Tuesday" footgun.

    #247: ``--frozen`` lives on ``uv sync``/``uv lock`` only — ``uv pip
    install`` does not accept it (the old Dockerfile shipped
    ``uv pip install --system --no-cache --frozen .`` which errored
    with ``unexpected argument '--frozen' found``). The install line
    must invoke ``uv sync --frozen``, the only form where the flag is
    valid AND actually pins to the lockfile.
    """
    cfg = ParbakedConfig(app_name="testapp")
    dockerfile, _ = generate(tmp_path / "build", cfg)
    body = dockerfile.read_text()
    # The RUN line that installs deps must invoke `uv sync --frozen`.
    run_lines = [ln for ln in body.splitlines() if ln.startswith("RUN ") and "uv sync" in ln]
    assert run_lines, "expected a RUN line invoking `uv sync`"
    assert all("--frozen" in ln for ln in run_lines)
    # #247: `--frozen` must NOT regress onto `uv pip install`.
    assert "uv pip install --system --no-cache --frozen" not in body
    assert "uv pip install" not in body or "--frozen" not in body


def test_multistage_dockerfile_uses_uv_image_and_lockfile(tmp_path: Path) -> None:
    """Same #158 fixes apply to the multi-stage (frontend) Dockerfile —
    runtime stage uses the uv base image and copies uv.lock for the
    ``--frozen`` install. #247: tag is ``python3.12-bookworm-slim``
    (variant after distro) and the install line invokes ``uv sync``."""
    from parbaked.cli.deploy_gen import _render_multistage_dockerfile
    from parbaked.config import FrontendConfig

    cfg = ParbakedConfig(
        app_name="testapp",
        frontend=FrontendConfig(
            source_dir="web",
            build_command="npm ci && npm run build",
            dist_subpath="dist",
        ),
    )
    body = _render_multistage_dockerfile(cfg)
    # Runtime stage base (#247: correct tag ordering)
    assert "FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim" in body
    assert "python3.12-slim-bookworm" not in body
    # Lockfile + --frozen on uv sync (the command that actually accepts the flag)
    assert "COPY pyproject.toml uv.lock*" in body
    run_lines = [ln for ln in body.splitlines() if ln.startswith("RUN ") and "uv sync" in ln]
    assert run_lines, "expected a RUN line invoking `uv sync`"
    assert all("--frozen" in ln for ln in run_lines)
    # The old base + `pip install uv` line are gone from the runtime stage
    assert "pip install --no-cache-dir uv" not in body
    # #247: `--frozen` must NOT regress onto `uv pip install`
    assert "uv pip install --system --no-cache --frozen" not in body


# -------------------- #803: generated Dockerfile runs as non-root ----------


def test_generated_dockerfile_drops_to_uid_1000_at_runtime(tmp_path: Path) -> None:
    """#803 SECURITY/MED + #851 STABLE-BLOCKER: the generated
    single-stage Dockerfile MUST drop privileges to uid 1000 before
    CMD runs.

    Pre-#851 this was done via an image-level ``USER parbaked``
    directive — but that switch happened at build time, and Fly's
    runtime volume mount at ``/data`` shadowed the build-time chown,
    leaving the volume root-owned and uid 1000 unable to write.

    Post-#851 the privilege drop happens at runtime via an entrypoint
    shim that ``chown -R``s ``/data`` *after* the mount, then
    ``exec gosu parbaked …``. #803's security goal (no root inside
    request handling) is preserved either way; this test pins that
    however the drop happens, it MUST happen before CMD."""
    cfg = ParbakedConfig(app_name="testapp")
    dockerfile, _ = generate(tmp_path / "build", cfg)
    body = dockerfile.read_text()
    # Either a ``USER parbaked`` directive or a gosu-based runtime drop
    # in the entrypoint. Both forms satisfy #803 — but pin that ONE
    # form is present so a future refactor doesn't silently delete
    # both.
    drops_at_build = "USER parbaked" in body
    drops_at_runtime = (
        "gosu parbaked" in body and "/usr/local/bin/parbaked-entrypoint" in body
    )
    assert drops_at_build or drops_at_runtime, (
        f"Dockerfile drops privileges via neither USER parbaked nor "
        f"gosu — every parbaked container would run as root.\n\n{body}"
    )
    # Pin the post-#851 runtime-drop pattern specifically, since image
    # build-time USER caused the prod regression on pre-existing fly
    # volumes. If a future refactor wants to go back to USER parbaked,
    # delete this assertion AND re-test against a pre-populated volume.
    assert drops_at_runtime, (
        f"Expected post-#851 entrypoint-shim privilege drop "
        f"(gosu + /usr/local/bin/parbaked-entrypoint). Image-level "
        f"``USER parbaked`` breaks pre-existing fly volumes (see "
        f"#851). Found:\n\n{body}"
    )


def test_generated_dockerfile_creates_non_root_user(tmp_path: Path) -> None:
    """#803 SECURITY/MED: the generated Dockerfile MUST create the
    ``parbaked`` user (uid 1000) before any privilege drop. Post-#851
    the drop happens at runtime via gosu, so ``useradd`` must precede
    the entrypoint-shim RUN."""
    cfg = ParbakedConfig(app_name="testapp")
    dockerfile, _ = generate(tmp_path / "build", cfg)
    body = dockerfile.read_text()
    assert "useradd" in body, (
        f"useradd missing — gosu parbaked would fail without an "
        f"existing user:\n{body}"
    )
    # Pin the uid so the volume-mounted /data path has stable ownership
    # across container restarts (fly volumes survive recreates).
    assert "-u 1000" in body, (
        "uid 1000 must be pinned so fly volume ownership is stable"
    )
    # useradd MUST come before the entrypoint-shim RUN that references
    # parbaked via gosu — order matters in Docker.
    useradd_idx = body.index("useradd")
    entrypoint_idx = body.index("parbaked-entrypoint")
    assert useradd_idx < entrypoint_idx, (
        "useradd must precede the parbaked-entrypoint RUN"
    )


def test_generated_dockerfile_chowns_workdir(tmp_path: Path) -> None:
    """#803 SECURITY/MED: the WORKDIR (``/app``) and the SQLite mount
    point (``/data``) MUST be chown'd to ``parbaked:parbaked`` so the
    non-root runtime user can write its database and any logs there.
    Without the chown, the process boot crashes on the first SQLite
    write attempt with EACCES."""
    cfg = ParbakedConfig(app_name="testapp")
    dockerfile, _ = generate(tmp_path / "build", cfg)
    body = dockerfile.read_text()
    assert "chown" in body, (
        f"chown missing — workdir would remain root-owned:\n{body}"
    )
    assert "parbaked:parbaked" in body, (
        "chown must target parbaked:parbaked so uid 1000 can write"
    )
    # Both /app (workdir) and /data (sqlite volume) must end up writable
    # by the runtime user.
    assert "/app" in body
    assert "/data" in body


def test_multistage_dockerfile_drops_to_uid_1000_at_runtime() -> None:
    """#803 SECURITY/MED + #851 STABLE-BLOCKER companion to the
    single-stage test: the multistage (frontend) Dockerfile runtime
    stage MUST drop to uid 1000 via the same entrypoint-shim pattern
    so the frontend deploy path doesn't regress the #851 fix on
    pre-existing fly volumes."""
    from parbaked.cli.deploy_gen import _render_multistage_dockerfile
    from parbaked.config import FrontendConfig

    cfg = ParbakedConfig(
        app_name="testapp",
        frontend=FrontendConfig(
            source_dir="web",
            build_command="npm ci && npm run build",
            dist_subpath="dist",
        ),
    )
    body = _render_multistage_dockerfile(cfg)
    assert "useradd" in body, (
        "useradd missing from multistage runtime stage"
    )
    assert "-u 1000" in body, (
        "uid 1000 must be pinned in multistage runtime stage"
    )
    assert "chown" in body and "parbaked:parbaked" in body, (
        "multistage runtime stage must chown workdir to parbaked"
    )
    # Post-#851: privilege drop via gosu at runtime, not USER at
    # build time. Same reasoning as the single-stage test.
    assert "gosu parbaked" in body and "parbaked-entrypoint" in body, (
        f"multistage Dockerfile missing entrypoint-shim privilege "
        f"drop (#851):\n{body}"
    )
    # Order: useradd → chown → entrypoint script → CMD. Frontend
    # COPY --from must also land under parbaked ownership.
    useradd_idx = body.index("useradd")
    entrypoint_idx = body.index("parbaked-entrypoint")
    cmd_idx = body.index("CMD [")
    assert useradd_idx < entrypoint_idx < cmd_idx, (
        f"useradd → entrypoint → CMD ordering broken:\n{body}"
    )


# -------------------- #851: entrypoint chowns /data at RUNTIME ------------
#
# Pre-fix, the Dockerfile chowned /data at BUILD time and switched to
# ``USER parbaked`` before CMD. Fly's runtime volume mount at /data
# then shadowed the build-time chown, so any pre-existing volume kept
# its prior root ownership and uid 1000 couldn't write to it. SQLite
# raised ``attempt to write a readonly database`` on every state-
# changing request, breaking fairshare2 on the a27→a28 upgrade path.
#
# These tests pin the post-fix shape: an entrypoint shim that chowns
# /data AT RUNTIME and exec's gosu parbaked, so the privilege drop
# happens after the mount lands.


def test_generated_dockerfile_installs_gosu(tmp_path: Path) -> None:
    """The runtime entrypoint exec's ``gosu parbaked …``. Without
    ``apt-get install gosu`` the entrypoint fails with ``command not
    found`` on the first boot. This is the immediate regression-guard
    against a future revert that strips the apt-get install line."""
    cfg = ParbakedConfig(app_name="testapp")
    dockerfile, _ = generate(tmp_path / "build", cfg)
    body = dockerfile.read_text()
    assert "gosu" in body, (
        f"gosu missing — entrypoint shim cannot drop privileges:\n{body}"
    )
    assert "apt-get install" in body and "gosu" in body, (
        "gosu must be installed via apt-get so the entrypoint can exec it"
    )


def test_generated_dockerfile_entrypoint_chowns_data_at_runtime(
    tmp_path: Path,
) -> None:
    """The entrypoint shim MUST chown /data at runtime, after the
    Fly volume mounts. Build-time chown is shadowed by the runtime
    mount — that's the #851 root cause."""
    cfg = ParbakedConfig(app_name="testapp")
    dockerfile, _ = generate(tmp_path / "build", cfg)
    body = dockerfile.read_text()
    # The entrypoint script body lives inline (printf) so we assert on
    # the literal string the printf produces.
    assert "chown -R parbaked:parbaked /data" in body, (
        f"entrypoint missing runtime chown of /data:\n{body}"
    )
    # The chown must live inside the entrypoint script, not at the
    # top-level Dockerfile (where it'd be shadowed by the mount).
    # Pin the entrypoint-script path so the chown is hooked into
    # docker-run's first action.
    assert "/usr/local/bin/parbaked-entrypoint" in body, (
        "entrypoint shim path missing — chown will not run after mount"
    )
    assert "ENTRYPOINT" in body and "parbaked-entrypoint" in body, (
        "Dockerfile must wire the entrypoint shim via ENTRYPOINT"
    )


def test_generated_dockerfile_entrypoint_exec_gosu_parbaked(
    tmp_path: Path,
) -> None:
    """The entrypoint MUST drop privileges via ``exec gosu parbaked``
    so the request-handling uvicorn process runs as uid 1000, not
    root. ``exec`` (not bare ``gosu``) is required so signals
    (SIGTERM on fly scale-down) reach uvicorn cleanly."""
    cfg = ParbakedConfig(app_name="testapp")
    dockerfile, _ = generate(tmp_path / "build", cfg)
    body = dockerfile.read_text()
    assert "exec gosu parbaked" in body, (
        f"entrypoint missing ``exec gosu parbaked`` — uvicorn would "
        f"run as root or signals would not propagate:\n{body}"
    )


def test_generated_dockerfile_no_image_level_user_directive(
    tmp_path: Path,
) -> None:
    """Image-level ``USER parbaked`` is what caused #851: it ran the
    container's main process as uid 1000 from boot, before the
    entrypoint could chown the mounted /data. The post-fix shape
    keeps the container as root until the entrypoint drops via gosu.

    This is a tight invariant — if a future change re-adds
    ``USER parbaked``, fairshare2-shaped deployments break again.
    Delete this test only after replacing the entrypoint-shim with
    a different runtime-chown mechanism."""
    import re

    cfg = ParbakedConfig(app_name="testapp")
    dockerfile, _ = generate(tmp_path / "build", cfg)
    body = dockerfile.read_text()
    # Match the directive form, not text mentions in comments — the
    # comment block explains WHY USER parbaked was removed, so a naive
    # ``"USER parbaked" not in body`` false-fires on that. The Docker
    # directive begins at column 0.
    directives = re.findall(r"^USER parbaked\b", body, flags=re.MULTILINE)
    assert not directives, (
        f"USER parbaked directive re-introduced — this is the #851 "
        f"regression trigger. Use the entrypoint-shim drop instead:"
        f"\n{body}"
    )


def test_multistage_dockerfile_runtime_chown_pattern() -> None:
    """Mirror of the #851 single-stage tests for the multistage
    (frontend) deploy path. Frontend deploys must use the same
    entrypoint-shim pattern — fly volumes apply to both."""
    from parbaked.cli.deploy_gen import _render_multistage_dockerfile
    from parbaked.config import FrontendConfig

    cfg = ParbakedConfig(
        app_name="testapp",
        frontend=FrontendConfig(
            source_dir="web",
            build_command="npm ci && npm run build",
            dist_subpath="dist",
        ),
    )
    body = _render_multistage_dockerfile(cfg)
    assert "gosu" in body, "multistage missing gosu install"
    assert "chown -R parbaked:parbaked /data" in body, (
        "multistage entrypoint missing runtime /data chown"
    )
    assert "exec gosu parbaked" in body, (
        "multistage entrypoint missing exec gosu parbaked"
    )
    import re

    assert not re.findall(r"^USER parbaked\b", body, flags=re.MULTILINE), (
        "multistage re-introduced USER parbaked directive — "
        "#851 regression trigger"
    )
    assert "ENTRYPOINT" in body and "parbaked-entrypoint" in body


def test_multistage_dockerfile_passes_no_proxy_headers() -> None:
    """#722 companion to the single-stage test: the multistage (frontend)
    Dockerfile CMD also passes ``--no-proxy-headers`` so the deploy is
    consistent across the with/without-frontend templates."""
    from parbaked.cli.deploy_gen import _render_multistage_dockerfile
    from parbaked.config import FrontendConfig

    cfg = ParbakedConfig(
        app_name="testapp",
        frontend=FrontendConfig(
            source_dir="web",
            build_command="npm ci && npm run build",
            dist_subpath="dist",
        ),
    )
    body = _render_multistage_dockerfile(cfg)
    assert "--no-proxy-headers" in body, (
        f"--no-proxy-headers missing from multistage Dockerfile:\n{body}"
    )


def test_generated_fly_toml_substitutes_app_name() -> None:
    cfg = ParbakedConfig(app_name="myapp-prod")
    _, fly_toml = generate(Path("build"), cfg)
    body = fly_toml.read_text()
    assert 'app = "myapp-prod"' in body


def test_generated_fly_toml_carries_volume_mount() -> None:
    """v1.0 #59: persistence by default. The ``[[mounts]]`` stanza must
    appear so SQLite survives machine restarts, and the env var must
    point the parbaked DB at the mount."""
    cfg = ParbakedConfig(app_name="myapp")
    _, fly_toml = generate(Path("build"), cfg)
    body = fly_toml.read_text()
    assert "[[mounts]]" in body
    assert 'source = "parbaked_data"' in body
    assert 'destination = "/data"' in body
    # DB lives on the volume in prod
    assert 'PARBAKED_DATABASE_URL = "sqlite:////data/parbaked.db"' in body
    assert 'PARBAKED_ENV = "production"' in body


def test_generated_fly_toml_sets_app_url_to_fly_dev() -> None:
    """#204: every fly deploy needs ``PARBAKED_APP_URL`` set to the
    public fly URL — otherwise magic links (signup verify, admin signin,
    password reset, approval) fall back to ``http://localhost:8000`` and
    become unusable in production.

    The base URL is derived from the wizard-cached ``fly_app_name`` so
    it matches the random-suffix slug fly.io actually claimed (#150),
    not the user-facing ``app_name`` label.
    """
    cfg = ParbakedConfig(app_name="myapp")
    _, fly_toml = generate(Path("build"), cfg)
    body = fly_toml.read_text()
    assert 'PARBAKED_APP_URL = "https://myapp.fly.dev"' in body


def test_generated_fly_toml_uses_cached_fly_app_name_for_app_url(
    tmp_path: Path,
) -> None:
    """The app URL must use the wizard-cached fly app name (the random-
    suffix slug from #150), not the raw ``app_name`` from parbaked.toml —
    otherwise ``https://notepad.fly.dev`` would point at someone else's
    app after the global-namespace collision.
    """
    (tmp_path / ".parbaked").mkdir()
    (tmp_path / ".parbaked" / "deploy.json").write_text(
        '{"fly_app_name": "notepad-7k2p9"}\n'
    )
    cfg = ParbakedConfig(app_name="notepad")
    _, fly_toml = generate(tmp_path / "build", cfg)
    body = fly_toml.read_text()
    assert 'PARBAKED_APP_URL = "https://notepad-7k2p9.fly.dev"' in body
    # And not the un-suffixed name
    assert 'PARBAKED_APP_URL = "https://notepad.fly.dev"' not in body


def test_generated_fly_toml_omits_app_url_when_user_set_it_in_toml(
    tmp_path: Path,
) -> None:
    """#204 regression guard: if the user has set ``app_url`` explicitly
    in ``parbaked.toml`` (custom domain, cloudflared tunnel, etc.), the
    generated fly.toml must NOT inject ``PARBAKED_APP_URL``. Env vars
    beat toml values in pydantic-settings, so writing the env var
    unconditionally would silently clobber the user's choice.
    """
    (tmp_path / "parbaked.toml").write_text(
        'app_name = "myapp"\napp_url = "https://custom.example.com"\n'
    )
    cfg = ParbakedConfig(
        app_name="myapp", app_url="https://custom.example.com"
    )
    _, fly_toml = generate(tmp_path / "build", cfg)
    body = fly_toml.read_text()
    assert "PARBAKED_APP_URL" not in body
    # Sanity: the other [env] keys still render
    assert 'PARBAKED_ENV = "production"' in body


def test_generated_fly_toml_does_not_set_trust_proxy_headers() -> None:
    """#726 SECURITY/HIGH: the generated ``fly.toml`` MUST NOT set
    ``PARBAKED_TRUST_PROXY_HEADERS = "true"``. Previously (under #134)
    the template flipped it on with the justification "fly.io's edge
    strips inbound X-Forwarded-For" — empirical testing on prod
    (fairshare2-a7rk2.fly.dev, a21 wheel) falsified that premise:
    Fly's edge APPENDS to XFF, doesn't strip it. With the flag on,
    ``_clientip.client_ip`` read the attacker-supplied leftmost XFF
    directly at the application layer (bypassing the
    ``--no-proxy-headers`` uvicorn-layer fix from #722), letting a
    rotating ``X-Forwarded-For`` header buy a fresh rate-limit bucket
    per request. Leaving the env var unset means the safe-default
    ``trust_proxy_headers=False`` applies and the rate limiter buckets
    on the Fly edge IP — closing the brute-force bypass."""
    cfg = ParbakedConfig(app_name="myapp")
    _, fly_toml = generate(Path("build"), cfg)
    body = fly_toml.read_text()
    assert 'PARBAKED_TRUST_PROXY_HEADERS = "true"' not in body, (
        "Generated fly.toml must NOT enable trust_proxy_headers (#726): "
        "Fly's edge APPENDS to XFF rather than stripping it, so trusting "
        "the header lets attackers spoof per-request rate-limit buckets."
    )
    # Tighten the negative — no assignment form of the env var should
    # render (catches a stray reintroduction with e.g. lower-case "true"
    # or single-quoted value). The variable name itself appears in the
    # explanatory comment, so we look specifically for an ``=`` form.
    assert "PARBAKED_TRUST_PROXY_HEADERS =" not in body, (
        "Generated fly.toml must not assign PARBAKED_TRUST_PROXY_HEADERS "
        "in the [env] block (#726). Found an assignment line:\n"
        + "\n".join(
            ln for ln in body.splitlines()
            if "PARBAKED_TRUST_PROXY_HEADERS" in ln and "=" in ln.split("#", 1)[0]
        )
    )


def test_generated_fly_toml_has_726_comment() -> None:
    """#726: the generated ``fly.toml`` carries an explanatory comment at
    the spot where ``PARBAKED_TRUST_PROXY_HEADERS`` used to be set, so
    an operator opening the file understands why parbaked deliberately
    no longer trusts XFF on Fly (and what the v1.5 follow-up is)."""
    cfg = ParbakedConfig(app_name="myapp")
    _, fly_toml = generate(Path("build"), cfg)
    body = fly_toml.read_text()
    assert "#726" in body, (
        "Generated fly.toml must reference #726 so operators can find "
        "the design rationale for not trusting proxy headers on Fly."
    )


def test_generated_fly_toml_uses_config_region_and_caps() -> None:
    cfg = ParbakedConfig(
        app_name="myapp",
        fly_region="ord",
        fly_max_machines=5,
        fly_memory="1gb",
    )
    _, fly_toml = generate(Path("build"), cfg)
    body = fly_toml.read_text()
    assert 'primary_region = "ord"' in body
    assert "max_machines_running = 5" in body
    assert 'memory = "1gb"' in body


def test_generated_fly_toml_keeps_cost_protection_defaults() -> None:
    """Regress-protect the cost-cap settings that are the whole reason
    parbaked exists. Removing any of these silently is a bill footgun."""
    cfg = ParbakedConfig(app_name="myapp")
    _, fly_toml = generate(Path("build"), cfg)
    body = fly_toml.read_text()
    assert 'auto_stop_machines = "stop"' in body
    assert "min_machines_running = 0" in body
    assert "max_machines_running = 2" in body  # default cap


def test_generate_overwrites_existing_files_in_build_dir(tmp_path: Path) -> None:
    """The build dir is parbaked-owned — re-running deploy stomps prior
    output. (User files at project root take a different path, see
    ``user_owns_deploy_files``.)"""
    build = tmp_path / "build"
    build.mkdir()
    (build / "Dockerfile").write_text("stale content")
    cfg = ParbakedConfig(app_name="myapp")
    dockerfile, _ = generate(build, cfg)
    assert "stale content" not in dockerfile.read_text()


# -------------------- user_owns_deploy_files() --------------------


def test_user_owns_returns_false_in_empty_dir(tmp_path: Path) -> None:
    # tmp_path is already cwd via the isolated_cwd fixture
    assert user_owns_deploy_files() is False


def test_user_owns_returns_true_if_dockerfile_present(tmp_path: Path) -> None:
    (tmp_path / "Dockerfile").write_text("FROM python:3.12-slim\n")
    assert user_owns_deploy_files() is True


def test_user_owns_returns_true_if_fly_toml_present(tmp_path: Path) -> None:
    (tmp_path / "fly.toml").write_text("app = 'x'\n")
    assert user_owns_deploy_files() is True


# -------------------- ensure_volume passes -a <app> (#341) --------------------
#
# Without an explicit ``-a <fly_app_name>``, flyctl falls back to
# probing cwd for ``fly.toml`` — but parbaked's fly.toml lives at
# ``.parbaked/build/fly.toml`` (and may not even be rendered yet at
# this point in the deploy flow). The ``fly volumes create`` call
# then leaks "Error: the config for your app is missing an app name"
# to stderr as ``parbaked deploy``'s first stdout line, even though
# the deploy ultimately succeeds via a later ``fly deploy --config
# ...`` invocation. Pin the argv so the regression can't sneak back.


def test_ensure_volume_passes_app_flag_to_fly_volumes_list(tmp_path: Path) -> None:
    """``fly volumes list`` MUST carry ``-a <fly_app_name>`` so flyctl
    doesn't fall back to probing cwd for ``fly.toml`` (#341)."""
    from parbaked.cli.deploy_gen import ensure_volume

    (tmp_path / ".parbaked").mkdir()
    (tmp_path / ".parbaked" / "deploy.json").write_text(
        '{"fly_app_name": "demo-vqa28"}\n'
    )

    captured: list[list[str]] = []

    def fake_run(cmd, *args, **kwargs):
        captured.append(list(cmd))
        # First call is ``fly volumes list``; return a JSON array with the
        # volume already present so we short-circuit without hitting the
        # ``volumes create`` branch.
        class _R:
            returncode = 0
            stdout = '[{"name": "parbaked_data"}]'
            stderr = ""
        return _R()

    cfg = ParbakedConfig(app_name="demo")
    with patch("parbaked.cli.deploy_gen.subprocess.run", side_effect=fake_run):
        result = ensure_volume(cfg)

    assert result is True
    assert captured, "fly volumes list was never invoked"
    list_cmd = captured[0]
    assert list_cmd[:3] == ["fly", "volumes", "list"]
    assert "-a" in list_cmd
    assert list_cmd[list_cmd.index("-a") + 1] == "demo-vqa28"


def test_ensure_volume_passes_app_flag_to_fly_volumes_create(tmp_path: Path) -> None:
    """``fly volumes create`` MUST carry ``-a <fly_app_name>`` so the
    create branch doesn't leak a spurious "missing app name" error
    onto ``parbaked deploy``'s stdout (#341 was triggered by the
    create branch specifically — list captures stderr; create doesn't)."""
    from parbaked.cli.deploy_gen import ensure_volume

    (tmp_path / ".parbaked").mkdir()
    (tmp_path / ".parbaked" / "deploy.json").write_text(
        '{"fly_app_name": "demo-vqa28"}\n'
    )

    captured: list[list[str]] = []

    def fake_run(cmd, *args, **kwargs):
        captured.append(list(cmd))
        # First call: ``volumes list`` → return empty list so the create
        # branch fires. Second call: ``volumes create`` → return 0.
        class _R:
            returncode = 0
            stdout = "[]"
            stderr = ""
        return _R()

    cfg = ParbakedConfig(app_name="demo")
    with patch("parbaked.cli.deploy_gen.subprocess.run", side_effect=fake_run):
        ensure_volume(cfg)

    assert len(captured) == 2, captured
    create_cmd = captured[1]
    assert create_cmd[:3] == ["fly", "volumes", "create"]
    assert "-a" in create_cmd
    assert create_cmd[create_cmd.index("-a") + 1] == "demo-vqa28"


# -------------------- parbaked deploy CLI --------------------


def _capture_run(captured: dict):
    def fake_run(cmd, env=None, check=False, stdin=None, capture_output=False, text=False):
        captured.setdefault("cmds", []).append(cmd)
        class _R:
            returncode = 0
            stdout = "[]"
            stderr = ""
        return _R()
    return fake_run


def test_deploy_uses_user_dockerfile_when_present(tmp_path: Path, monkeypatch) -> None:
    """Existing v0.7-style projects with a checked-in Dockerfile must not
    have it clobbered. parbaked falls back to bare ``fly deploy``."""
    (tmp_path / "Dockerfile").write_text("FROM python:3.12-slim\n")
    captured: dict = {}
    runner = CliRunner()
    with patch("parbaked.cli.ops.shutil.which", return_value="/x/fly"), \
         patch("parbaked.cli.ops.subprocess.run", side_effect=_capture_run(captured)):
        result = runner.invoke(cli_app, ["deploy"])
    assert result.exit_code == 0, result.output
    cmds = captured["cmds"]
    assert cmds == [["fly", "deploy"]]


def test_deploy_generates_files_when_no_user_dockerfile(
    tmp_path: Path, monkeypatch
) -> None:
    (tmp_path / "parbaked.toml").write_text('app_name = "test-deploy"\n')
    # Simulate completed `parbaked init`: wizard caches the claimed fly
    # app name to `.parbaked/deploy.json`. Without it, the deploy
    # precondition (#153) would short-circuit before generating files.
    (tmp_path / ".parbaked").mkdir()
    (tmp_path / ".parbaked" / "deploy.json").write_text(
        '{"fly_app_name": "test-deploy-abcde"}\n'
    )
    captured: dict = {}
    runner = CliRunner()
    with patch("parbaked.cli.ops.shutil.which", return_value="/x/fly"), \
         patch("parbaked.cli.deploy_gen.subprocess.run", side_effect=_capture_run(captured)), \
         patch("parbaked.cli.ops.subprocess.run", side_effect=_capture_run(captured)):
        result = runner.invoke(cli_app, ["deploy"])
    assert result.exit_code == 0, result.output

    # Files generated
    assert (tmp_path / BUILD_DIR / "Dockerfile").exists()
    assert (tmp_path / BUILD_DIR / "fly.toml").exists()

    # fly deploy invoked with --config + --dockerfile pointing at them
    deploy_cmd = next(c for c in captured["cmds"] if c[:2] == ["fly", "deploy"])
    assert "--config" in deploy_cmd
    assert "--dockerfile" in deploy_cmd
    config_idx = deploy_cmd.index("--config")
    dockerfile_idx = deploy_cmd.index("--dockerfile")
    assert "fly.toml" in deploy_cmd[config_idx + 1]
    assert "Dockerfile" in deploy_cmd[dockerfile_idx + 1]


def test_deploy_errors_without_parbaked_toml_or_dockerfile(
    tmp_path: Path, monkeypatch
) -> None:
    """Empty project → clean error pointing at ``parbaked new``."""
    runner = CliRunner()
    with patch("parbaked.cli.ops.shutil.which", return_value="/x/fly"):
        result = runner.invoke(cli_app, ["deploy"])
    assert result.exit_code == 1
    assert "parbaked new" in result.output


# -------------------- frontend.source_dir must stay inside project root (#121) --------------------


def test_generate_rejects_source_dir_escaping_project_root(tmp_path: Path) -> None:
    """``source_dir = "../web"`` (the callme/fairshare monorepo shape)
    can't deploy because Docker can't COPY outside the build context.
    Post-#603 the validator catches it at config-load — the deploy
    layer's #121 guard stays as belt-and-braces but never runs because
    ``FrontendConfig`` construction fails first."""
    with pytest.raises(ValueError) as exc_info:
        FrontendConfig(
            source_dir="../web",
            build_command="npm ci && npm run build",
        )
    msg = str(exc_info.value)
    assert "../web" in msg


def test_generate_rejects_absolute_source_dir_outside_project_root(
    tmp_path: Path,
) -> None:
    """Absolute paths are rejected at the config-validator layer (#603)
    — long before ``generate()`` is reached. Pin the new contract: the
    failure surfaces at ``FrontendConfig(...)``, with a message that
    names ``absolute path``."""
    outside = tmp_path.parent / "elsewhere"
    with pytest.raises(ValueError, match="absolute path"):
        FrontendConfig(source_dir=str(outside))


def test_generate_accepts_default_source_dir(tmp_path: Path) -> None:
    """``source_dir = "web"`` (the default) is inside the project root —
    must keep working."""
    cfg = ParbakedConfig(
        app_name="myproj",
        frontend=FrontendConfig(source_dir="web"),
    )
    dockerfile, _ = generate(tmp_path / "build", cfg)
    assert dockerfile.exists()


def test_generate_accepts_explicit_dot_relative_source_dir(tmp_path: Path) -> None:
    """``source_dir = "./web"`` resolves to the same thing as ``"web"`` —
    must be accepted."""
    cfg = ParbakedConfig(
        app_name="myproj",
        frontend=FrontendConfig(source_dir="./web"),
    )
    dockerfile, _ = generate(tmp_path / "build", cfg)
    assert dockerfile.exists()


def test_generate_accepts_nested_source_dir(tmp_path: Path) -> None:
    """``source_dir = "apps/web"`` (frontend nested under the project
    root) is fine — Docker can COPY it."""
    cfg = ParbakedConfig(
        app_name="myproj",
        frontend=FrontendConfig(source_dir="apps/web"),
    )
    dockerfile, _ = generate(tmp_path / "build", cfg)
    assert dockerfile.exists()


def test_generate_rejects_absolute_source_dir_even_inside_project_root(
    tmp_path: Path,
) -> None:
    """Post-#603 absolute paths are rejected at the config layer
    regardless of whether they happen to point inside cwd — the field
    is documented as project-root-relative, and absolute paths don't
    survive ``parbaked deploy`` (Docker ``COPY`` can't reach outside
    the build context). Tighten the contract here too: same shape, same
    failure."""
    inside = tmp_path / "web"
    with pytest.raises(ValueError, match="absolute path"):
        FrontendConfig(source_dir=str(inside))


# -------------------- #247: docker build actually works --------------------


def _docker_available() -> bool:
    """True iff a working docker daemon is reachable from this test env.

    The string-comparison tests above (#158) pinned the Dockerfile's
    SHAPE but missed the bug that landed #247: the published RUN line
    looked plausible (``uv pip install --system --no-cache --frozen .``)
    yet ``uv pip install`` rejects ``--frozen``, so every generated
    Dockerfile failed at ``docker build`` with ``unexpected argument
    '--frozen' found``. Asserting against the real ``docker build``
    output is the only way to catch that class of bug. Skip cleanly
    when docker is not on PATH or the daemon isn't running so CI
    without docker still gets a green signal.
    """
    if shutil.which("docker") is None:
        return False
    try:
        res = subprocess.run(
            ["docker", "info"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return res.returncode == 0 and "Server Version" in res.stdout


@pytest.mark.skipif(not _docker_available(), reason="docker daemon not available")
def test_generated_dockerfile_actually_builds(tmp_path: Path) -> None:
    """#247: the generated Dockerfile must pass ``docker build``.

    Build a minimal-but-realistic fixture project (pyproject.toml +
    pre-resolved uv.lock) against the rendered Dockerfile and assert
    the build exits 0. This is the test #247 says is missing — the
    existing string-comparison tests passed for the broken-build
    version because they never invoked the daemon.

    We use ``fastapi``/``uvicorn`` as a stand-in for parbaked in the
    fixture so the lockfile resolves quickly and offline-friendly mirrors
    aren't required (parbaked itself has many transitive deps and is
    overkill for what we're verifying — that ``uv sync --frozen --no-cache``
    runs to completion against the rendered image).
    """
    # Render the Dockerfile via the actual code path users hit.
    cfg = ParbakedConfig(app_name="dockerbuild-test")
    build_dir = tmp_path / "build"
    dockerfile, _ = generate(build_dir, cfg)

    # Minimal fixture pyproject — parbaked itself isn't on PyPI in test
    # mode and would slow the build a lot. The point is to exercise
    # ``uv sync --frozen --no-cache``, not to install parbaked.
    (build_dir / "pyproject.toml").write_text(
        "[project]\n"
        'name = "dockerbuild-test"\n'
        'version = "0.0.1"\n'
        'requires-python = ">=3.11"\n'
        "dependencies = [\n"
        '    "fastapi>=0.110",\n'
        '    "uvicorn>=0.27",\n'
        "]\n"
    )

    # Materialise uv.lock via real uv so the test exercises the same
    # lockfile shape `parbaked new` produces in the wild. If uv isn't
    # available, skip — the build can't be reproducible without it.
    if shutil.which("uv") is None:
        pytest.skip("uv not on PATH; can't materialise fixture lockfile")
    lock_res = subprocess.run(
        ["uv", "lock"],
        cwd=build_dir,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert lock_res.returncode == 0, (
        f"uv lock failed:\nstdout={lock_res.stdout}\nstderr={lock_res.stderr}"
    )
    assert (build_dir / "uv.lock").exists()

    # Now the real assertion: the generated Dockerfile passes docker build.
    build_res = subprocess.run(
        ["docker", "build", "-t", "parbaked-test-build-247", "."],
        cwd=build_dir,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    assert build_res.returncode == 0, (
        "docker build failed against generated Dockerfile.\n"
        f"--- Dockerfile ---\n{dockerfile.read_text()}\n"
        f"--- stdout ---\n{build_res.stdout}\n"
        f"--- stderr ---\n{build_res.stderr}\n"
    )
