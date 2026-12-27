"""Deploy operation (#228).

Renders ``Dockerfile`` + ``fly.toml`` from ``parbaked.toml`` and shells
out to ``fly deploy``. Shared by the CLI ``parbaked deploy`` command
and the MCP ``tool_deploy`` tool.

Pre-#228 the MCP server didn't have a Python entry point for "deploy"
and instead shelled out to the CLI binary::

    rc = subprocess.run(["parbaked", "deploy"], check=False).returncode

That was the canary the issue called out — the cross-surface
duplication this module closes (``mcp/server.py:475``). Both surfaces
now call :func:`run_deploy` directly.

Contract:

- Functions take an explicit :class:`ParbakedConfig` — never read
  module-level state.
- :func:`generate_deploy_files` writes the build artifacts and is pure
  bytes-on-disk + the existing fly-volume probe inside ``deploy_gen``.
  It does NOT invoke ``fly deploy``.
- :func:`run_deploy` runs the ``fly deploy`` subprocess and returns its
  exit code. Callers decide what to do with a non-zero code.
- Preconditions that depend on the CWD ( ``parbaked.toml`` exists, the
  project has been onboarded via ``parbaked init`` ) are the caller's
  job. Operations do the operation; surfaces decide the policy / UX.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from parbaked.cli.deploy_gen import (
    BUILD_DIR,
    ensure_volume,
    generate,
    write_dockerignore,
)
from parbaked.config import ParbakedConfig
from parbaked.exceptions import ParbakedDeployError

# Operations don't know about typer or the CLI console — the CLI passes
# a mapper that translates ``("info", msg)`` into ``info(msg)`` etc.,
# MCP passes ``None`` (silent) since its return dict only carries the
# final outcome.
PreflightMessageCallback = Callable[[str, str], None]


@dataclass(frozen=True)
class DeployFiles:
    """The build artifacts :func:`generate_deploy_files` produced.

    Surfaces use the structured fields to render their own progress
    output — the CLI prints typer banners, the MCP server returns a
    JSON-able dict — without needing to redo the bookkeeping each time.

    Attributes:
        dockerfile: Path to the rendered ``Dockerfile`` inside the
            build directory.
        fly_toml: Path to the rendered ``fly.toml``.
        dockerignore: Path to the framework-managed ``.dockerignore``
            at the project root. Always set — parbaked owns this file
            the same way it owns ``Dockerfile`` + ``fly.toml`` (#888).
        dockerignore_updated: ``True`` iff this call rewrote (or first-
            wrote) ``.dockerignore``. ``False`` means the on-disk
            content already matched the managed template, so the file
            was left untouched to keep ``git status`` quiet across no-
            op deploys.
        volume_ready: True iff :func:`ensure_volume` confirmed the
            ``parbaked_data`` fly volume exists (or just created it).
            ``False`` means we couldn't verify — non-fatal, fly itself
            will surface a clearer error at deploy time.
    """

    dockerfile: Path
    fly_toml: Path
    dockerignore: Path
    dockerignore_updated: bool
    volume_ready: bool


def generate_deploy_files(
    config: ParbakedConfig,
    *,
    build_dir: Path = BUILD_DIR,
    stdout: int | None = None,
) -> DeployFiles:
    """Render ``Dockerfile`` + ``fly.toml`` into ``build_dir`` and ensure
    the SQLite-persistence fly volume exists.

    Returns a :class:`DeployFiles` capturing every artifact the deploy
    needs so callers can print their own progress banner. Always
    rewrites ``.dockerignore`` at the build-context root (CWD) with
    the framework-managed content — Docker reads ``.dockerignore``
    from the context root, not from next to the Dockerfile, and
    pre-#248-era stale files were a silent upgrade-path footgun
    (#888). Hand-edits are clobbered; the escape hatch is to drop a
    hand-written ``Dockerfile`` at project root, which short-circuits
    the entire generation path via :func:`user_owns_deploy_files`.

    The rewrite is idempotent: if the on-disk bytes already match the
    template, the file is left untouched and ``dockerignore_updated``
    is ``False`` — no spurious mtime churn or ``git status`` noise
    across no-op deploys.

    May raise :class:`parbaked.exceptions.ParbakedDeployError` if
    ``frontend.source_dir`` resolves outside the project root (#121);
    the caller translates that to its native error format (typer-style
    err-echo, MCP ``{"ok": False}`` dict, etc.). The exception subclasses
    ``ValueError`` so legacy ``except ValueError`` clauses keep working.
    """
    dockerfile, fly_toml = generate(build_dir, config)
    # ``.dockerignore`` lands at the build-context root (CWD), not in
    # ``build_dir``. Only the deploy path needs this — ``eject`` shares
    # ``generate`` but must not touch the project root (#248).
    dockerignore, dockerignore_updated = write_dockerignore()
    # Ensure the SQLite volume exists. Non-fatal if this fails — fly
    # itself will surface a clearer error when the deploy hits the
    # missing volume, so we capture the boolean and let the caller
    # decide whether to surface it.
    volume_ready = ensure_volume(config) if stdout is None else ensure_volume(config, stdout=stdout)
    return DeployFiles(
        dockerfile=dockerfile,
        fly_toml=fly_toml,
        dockerignore=dockerignore,
        dockerignore_updated=dockerignore_updated,
        volume_ready=volume_ready,
    )


# Files we never treat as "frontend sources" for the preflight idempotency
# check (#407). Walking these would (a) be wildly slow on a typical Vite
# project (``node_modules`` runs into hundreds of MB) and (b) miss the
# point — they're not the inputs that influence the build output. The
# build output directory itself is also excluded so a freshly built
# ``dist/`` doesn't always count as "newer than itself" via filesystem
# timestamp quirks.
_FRONTEND_PREFLIGHT_IGNORED_DIRS: frozenset[str] = frozenset(
    {
        "node_modules",
        ".git",
        ".svelte-kit",
        ".next",
        ".vite",
        ".cache",
    }
)


def _newest_mtime(root: Path, *, ignore_dirs: frozenset[str], skip: Path) -> float:
    """Return the newest mtime under ``root`` (recursively), or 0.0 if empty.

    Skips any directory whose name is in ``ignore_dirs`` (matched by
    basename, not full path) and the entire subtree rooted at ``skip``.
    Used by :func:`frontend_preflight` to decide whether the build
    output is fresh enough to short-circuit the local npm invocation.

    Walking errors (permissions, broken symlinks) are non-fatal — we
    treat the unreadable entry as "we can't prove fresh" and fall
    through to a real build, which is the conservative choice.
    """
    newest = 0.0
    skip_resolved = skip.resolve() if skip.exists() else skip
    for dirpath, dirnames, filenames in os.walk(root):
        # In-place mutate ``dirnames`` so os.walk doesn't descend into
        # the ignored dirs. Cheaper than the post-hoc filter.
        dirnames[:] = [
            d
            for d in dirnames
            if d not in ignore_dirs and (Path(dirpath) / d).resolve() != skip_resolved
        ]
        for name in filenames:
            fp = Path(dirpath) / name
            try:
                mtime = fp.stat().st_mtime
            except OSError:
                continue
            if mtime > newest:
                newest = mtime
    return newest


def frontend_preflight(
    config: ParbakedConfig,
    *,
    on_message: PreflightMessageCallback | None = None,
    stdout: int | None = None,
) -> None:
    """Run the consumer's frontend build locally before ``fly deploy`` (#407).

    Catches `web/index.html` reference errors, Vite config breakage,
    missing-bundle issues, and TS compile errors in ~5 seconds locally
    rather than 30-60 seconds into the fly Docker upload. The diagnosis
    in #407 was that ``parbaked deploy`` pushed the source to fly's
    builder and only THEN ran the build inside the container image —
    confusing failure mode at the container layer for issues that are
    pure-frontend.

    Lives in the operations layer so both the CLI ``parbaked deploy``
    command AND the MCP ``tool_deploy`` tool exercise the same check.
    Pre-#450 review the CLI inlined the preflight while
    :func:`run_deploy` (the MCP entry point) skipped it entirely —
    surface drift that defeated the point of the operations-layer
    split (#228). Now :func:`run_deploy` invokes preflight by default
    and both surfaces can disable it via ``skip_frontend_preflight``.

    Skip conditions (any one short-circuits the preflight):

    - No ``[frontend]`` block in ``parbaked.toml`` — backend-only
      project, nothing to build.
    - ``frontend.source_dir`` doesn't exist on disk — likely a misconfig
      that ``generate_deploy_files`` will catch with a clearer error
      anyway, so we don't double-report here.
    - No ``package.json`` in the source dir — static-only frontend
      (vanilla HTML, no Node build step). The runtime serves
      ``source_dir`` as-is; nothing to pre-flight.
    - Build output directory exists and every file in it is newer than
      every source file (the idempotency check) — the operator just
      ran the build, no point repeating it.

    Raises :class:`parbaked.exceptions.ParbakedDeployError` if ``npm`` is
    not on PATH or the build command returns non-zero — the caller
    (CLI / MCP) maps that to its native error shape (``typer.Exit`` /
    ``{"ok": False}``). ``ParbakedDeployError`` subclasses ``ValueError``
    so existing ``except (ParbakedError, ValueError)`` clauses in the
    CLI and MCP surfaces stay green.

    ``on_message`` is an optional ``(level, msg)`` callback for progress
    output — the CLI plumbs it to its console helpers
    (info/success/error), MCP passes ``None`` to stay silent (its
    return dict carries the final outcome). KeyboardInterrupt during
    the build propagates to the caller — operations don't know about
    typer's exit-130 convention; the CLI converts.

    Always invokes ``npm run build`` rather than parsing
    ``config.frontend.build_command`` directly. The build script name
    is the npm convention — every package.json that has a build step
    declares it under ``scripts.build``, and that's the same script
    the Dockerfile build stage runs in CI. We avoid shell-parsing
    arbitrary commands (the issue body's ``shlex.split("npm ci &&
    npm run build")`` would mis-feed the ``&&`` as an argv token to
    ``npm`` and fail noisily for the wrong reason).
    """

    def _emit(level: str, msg: str) -> None:
        if on_message is not None:
            on_message(level, msg)

    if config.frontend is None:
        return
    source_dir = Path(config.frontend.source_dir)
    if not source_dir.is_dir():
        # Generator will raise a clearer error — let it.
        return
    package_json = source_dir / "package.json"
    if not package_json.is_file():
        # Static-only frontend — no Node build step, nothing to verify.
        return
    # Idempotency: if the build output is newer than every source file,
    # skip. Operators often run ``parbaked deploy`` after a local ``npm
    # run dev`` cycle that already produced an up-to-date ``dist/``.
    dist_subpath = config.frontend.dist_subpath or "dist"
    dist_dir = source_dir / dist_subpath
    if dist_dir.is_dir():
        dist_newest = _newest_mtime(
            dist_dir,
            ignore_dirs=_FRONTEND_PREFLIGHT_IGNORED_DIRS,
            skip=Path("/dev/null"),  # nothing to skip inside dist/
        )
        # Compare against the source tree EXCLUDING ``dist/`` itself —
        # otherwise ``dist_newest`` would always equal ``source_newest``
        # since dist is under source_dir.
        source_newest = _newest_mtime(
            source_dir,
            ignore_dirs=_FRONTEND_PREFLIGHT_IGNORED_DIRS,
            skip=dist_dir,
        )
        if dist_newest > 0 and dist_newest >= source_newest:
            _emit(
                "info",
                f"Frontend pre-flight: {dist_dir} is up to date — skipping local build.",
            )
            return
    if shutil.which("npm") is None:
        # Tester review (#450) follow-up: lead with the pnpm/yarn/bun
        # escape hatch — those package managers are common in the
        # parbaked target audience and the previous wording buried it
        # as a footnote. Production builds always run through the
        # Dockerfile build stage, so skipping the local preflight only
        # gives up the fast-fail loop, not correctness.
        raise ParbakedDeployError(
            "Frontend pre-flight needs ``npm`` on PATH but couldn't find "
            "it. If you use pnpm / yarn / bun, pass "
            "--skip-frontend-preflight — your CI build still runs the "
            "production Dockerfile build stage. Otherwise install Node.js "
            "(which ships npm): https://nodejs.org/ (or use `nvm install "
            "--lts`)."
        )
    _emit(
        "info",
        f"Frontend pre-flight: running `npm run build` in {source_dir}/ "
        "to catch errors before the fly upload…",
    )
    # ``shell=False`` (default) — argv is fixed, no shell interpolation
    # of the source_dir path. The build script's own internals run
    # under the user's shell as usual via npm's child-process plumbing.
    capture_stdout = stdout == subprocess.DEVNULL
    result = subprocess.run(
        ["npm", "run", "build"],
        cwd=str(source_dir),
        stdout=subprocess.PIPE if capture_stdout else stdout,
        **({"text": True, "errors": "replace"} if capture_stdout else {}),
        check=False,
    )
    if result.returncode != 0:
        if capture_stdout and result.stdout:
            sys.stderr.write(result.stdout)
        raise ParbakedDeployError(
            f"Frontend build failed locally (npm run build exited {result.returncode}). "
            "See the npm output above for the specific error.\n"
            "  Fix the build, or pass --skip-frontend-preflight to bypass "
            "(e.g. if you built on another machine)."
        )
    _emit("success", "frontend build passed locally — proceeding with fly deploy")


def run_deploy(
    config: ParbakedConfig,
    *,
    skip_frontend_preflight: bool = False,
    on_preflight_message: PreflightMessageCallback | None = None,
) -> int:
    """Generate build artifacts and invoke ``fly deploy``.

    Returns the ``fly deploy`` exit code. Does not raise on a non-zero
    code — the caller (CLI / MCP) decides whether to map that to
    ``typer.Exit`` or to an ``{"ok": False}`` dict.

    When ``[frontend]`` is configured in ``parbaked.toml``, runs the
    consumer's ``npm run build`` LOCALLY before invoking fly (#407) —
    catches frontend errors in ~5 seconds rather than 30-60s into the
    Docker upload. Pass ``skip_frontend_preflight=True`` to bypass
    (e.g. when the ``dist/`` was built on another machine, or you're
    using pnpm/yarn/bun and don't have ``npm`` on PATH). The CLI
    surfaces this as ``--skip-frontend-preflight``; the MCP surface
    can pass it from its own tool argument. **Both surfaces run the
    preflight by default** — pre-#450 only the CLI did, which defeated
    the operations-split point from #228.

    If the project root carries a hand-written ``Dockerfile`` or
    ``fly.toml`` (v0.7 projects, post-eject setups), defer to them and
    invoke plain ``fly deploy`` — no generated files, no
    ``--config``/``--dockerfile`` flags. This matches the documented
    "your files always win" contract in AGENTS.md and keeps the CLI +
    MCP surfaces in lockstep (#228 Devin: pre-refactor the MCP shelled
    out to the CLI and inherited this check; centralising it here is
    the fix). The preflight still runs in this branch — a frontend
    build can fail regardless of whose Dockerfile orchestrates the
    container build.

    May raise :class:`parbaked.exceptions.ParbakedDeployError` (or
    :class:`parbaked.exceptions.ParbakedConfigError`) from
    :func:`frontend_preflight` (missing ``npm`` / build failure) or
    :func:`generate_deploy_files` (malformed ``parbaked.toml`` /
    out-of-context frontend source dir; #121, #193, #221). Both subclass
    ``ValueError``, so legacy ``except ValueError`` clauses still
    catch them. The caller is also responsible for preconditions like
    "``parbaked init`` has been run" — operations do the operation;
    surfaces decide the policy / UX.
    """
    from parbaked.cli.deploy_gen import user_owns_deploy_files

    if not skip_frontend_preflight:
        frontend_preflight(config, on_message=on_preflight_message)

    if user_owns_deploy_files():
        return subprocess.run(["fly", "deploy"], check=False).returncode

    files = generate_deploy_files(config)
    return subprocess.run(
        [
            "fly",
            "deploy",
            "--config",
            str(files.fly_toml),
            "--dockerfile",
            str(files.dockerfile),
        ],
        check=False,
    ).returncode
