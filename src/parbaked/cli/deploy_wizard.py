"""First-run fly.io onboarding wizard (#82, v1.1).

Drives the path from "I just scaffolded a parbaked app" to "live URL on
fly.io" with as few decision points as possible. Detects flyctl, drives
``fly auth``, runs ``fly launch``, pushes secrets, calls
``parbaked deploy``. Caches state to ``.parbaked/deploy.json`` so the
wizard never re-fires — subsequent ``parbaked deploy`` runs go straight
to the deploy step.

The whole module assumes the indie / vibe-coder persona: each step has
one clear next action, no docs URLs to chase, no toggles. Power users
pass ``--skip-onboarding`` and the wizard is a no-op.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import secrets
import shutil
import string
import subprocess
import sys
import tempfile
import webbrowser
from datetime import UTC, datetime
from pathlib import Path

import typer

from parbaked.cli._console import (
    child_stdout,
    console,
    error,
    get_verbosity,
    info,
    stderr_console,
    success,
    warn,
)
from parbaked.exceptions import ParbakedConfigError

STATE_DIR = Path(".parbaked")
STATE_FILE = STATE_DIR / "deploy.json"

# fly app names: lowercase letters, digits, dashes. Suffix length 5 gives
# ~60 million combinations — comfortably collision-free for the indie
# tier (single user, a few projects). Re-using the same project name
# across machines re-rolls the suffix; the state file persists the chosen
# name on first deploy so subsequent ``parbaked deploy`` runs land on the
# same fly app.
_SUFFIX_ALPHABET = string.ascii_lowercase + string.digits
_SUFFIX_LEN = 5

# #938: fly app names are capped at 30 chars total (fly Machines docs +
# observed ``Name too long`` rejection at 31). After the ``-<5-char-
# suffix>`` join the base portion has 30 - 1 (dash) - 5 (suffix) = 24
# characters of headroom. Pre-fix a 10K-char input fell through
# ``_sanitise_base`` unchanged and only got rejected downstream by
# ``fly apps create`` — opaque late surface for what is really an
# argv-shape rejection.
_FLY_APP_NAME_MAX = 30
_BASE_MAX = _FLY_APP_NAME_MAX - 1 - _SUFFIX_LEN  # 24

_INSTALL_HINTS = {
    "darwin": "brew install flyctl",
    "win32": "winget install --id=Fly.io.flyctl",
    "linux": "curl -L https://fly.io/install.sh | sh",
}


def _install_hint() -> str:
    """OS-specific one-liner for installing flyctl."""
    return _INSTALL_HINTS.get(sys.platform, "https://fly.io/docs/flyctl/install/")


def _flyctl_present() -> bool:
    return shutil.which("fly") is not None


def _logged_in() -> bool:
    """True if ``fly auth whoami`` returns 0 (a valid session)."""
    try:
        r = subprocess.run(
            ["fly", "auth", "whoami"],
            capture_output=True,
            text=True,
            check=False,
        )
    except (FileNotFoundError, OSError):
        return False
    return r.returncode == 0


def _fly_app_exists(name: str) -> bool:
    """True if ``fly status`` finds an app with this name."""
    try:
        r = subprocess.run(
            ["fly", "status", "--app", name],
            capture_output=True,
            text=True,
            check=False,
        )
    except (FileNotFoundError, OSError):
        return False
    return r.returncode == 0


def _load_state() -> dict:
    if not STATE_FILE.exists():
        return {}
    try:
        return json.loads(STATE_FILE.read_text())
    except (OSError, json.JSONDecodeError):
        return {}


def _save_state(data: dict) -> None:
    # #939: wrap the FS-collision cases (``.parbaked`` exists as a
    # regular file; ``.parbaked/deploy.json`` exists as a directory)
    # with a diagnostic that names the offending path. Pre-fix the
    # caller saw a raw ``FileExistsError`` / ``IsADirectoryError`` from
    # deep inside ``pathlib`` — opaque for the user, and downstream
    # callers (CLI ``deploy``, MCP ``tool_deploy``) had to know the
    # underlying exception types to translate.
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
    except FileExistsError as exc:
        # ``.parbaked`` exists, but as a regular file — ``mkdir`` with
        # ``exist_ok=True`` only swallows the case where the existing
        # entry is itself a directory. Wrap with the concrete path so
        # the user knows which file to move out of the way.
        raise ParbakedConfigError(
            f"Cannot create state directory: {STATE_DIR.resolve()} exists "
            f"as a regular file (not a directory). Move or rename that "
            f"file so parbaked can write its deploy state there."
        ) from exc
    try:
        STATE_FILE.write_text(json.dumps(data, indent=2) + "\n")
    except IsADirectoryError as exc:
        # ``.parbaked/deploy.json`` exists, but as a directory. Same
        # treatment as the mkdir branch above — name the path so the
        # user can resolve the collision without grepping the trace.
        raise ParbakedConfigError(
            f"Cannot write deploy state: {STATE_FILE.resolve()} exists "
            f"as a directory (not a regular file). Remove or rename "
            f"that directory so parbaked can write its deploy state."
        ) from exc


def already_onboarded() -> bool:
    """``True`` once ``fly_app_name`` has been cached — i.e. the wizard
    has at least claimed the fly app.

    ``parbaked deploy`` checks this and short-circuits the wizard so
    the second-and-onwards deploy is zero-prompt. If a first wizard
    run failed at the ``_step_deploy`` step (network blip, fly outage,
    image build error), ``fly_app_name`` is still cached so the user's
    retry runs the deploy step directly with the right target — no
    need to re-claim the app + re-push secrets.
    """
    return bool(_load_state().get("fly_app_name"))


def load_state() -> dict:
    """Public read of ``.parbaked/deploy.json``. Returns ``{}`` if absent.

    Other parts of parbaked (``deploy_gen``, ``destroy``) prefer the cached
    fly app name from this state over re-deriving from ``parbaked.toml`` —
    that's how the random-suffix slug survives across redeploys without
    being re-rolled each time.
    """
    return _load_state()


def _sanitise_base(base: str) -> str:
    """Lowercase + dash-collapse a project name into fly's allowed alphabet.

    Result is clamped at :data:`_BASE_MAX` chars so the joined
    ``<base>-<suffix>`` stays under fly's 30-char app-name ceiling
    (#938). Pre-fix a 10K-char input fell through unchanged and only
    got rejected downstream by ``fly apps create`` with an opaque
    ``Name has length ... exceeds`` error; the cap surfaces the same
    rejection synchronously at the wizard boundary.
    """
    sanitised = re.sub(r"[^a-z0-9-]+", "-", base.lower()).strip("-")
    if len(sanitised) > _BASE_MAX:
        # Re-``strip("-")`` AFTER the truncation so we never hand fly a
        # name ending in a dash (which fly rejects with a separate error
        # at create time). Edge case: ``_BASE_MAX`` chars of dashes from
        # a long ``"---foo---"`` input — the strip leaves a non-empty
        # core; only the all-disallowed branch below falls back to the
        # canonical ``parbaked-app`` placeholder.
        sanitised = sanitised[:_BASE_MAX].rstrip("-")
    return sanitised or "parbaked-app"


def pick_fly_app_name(base: str) -> str:
    """Return the cached fly app name from state, or generate a new one.

    On first call (no state yet) builds ``<sanitised-base>-<5-char-suffix>``.
    The 5-char random suffix is the parbaked-opinionated answer to fly's
    *global* app-name uniqueness: common project names (``notepad``,
    ``todo``, ``tasks``) are nearly always taken on fly's shared
    namespace, and forcing the user to invent something unique on first
    deploy is friction we should absorb.

    On second-and-onwards calls (post-deploy state file exists) returns
    the previously chosen name verbatim so ``parbaked deploy`` redeploys
    to the same app.
    """
    cached = _load_state().get("fly_app_name")
    if cached:
        return cached
    suffix = "".join(secrets.choice(_SUFFIX_ALPHABET) for _ in range(_SUFFIX_LEN))
    return f"{_sanitise_base(base)}-{suffix}"


def _step_install_flyctl() -> None:
    if _flyctl_present():
        success("flyctl detected")
        return
    error("flyctl is required but not on PATH.")
    stderr_console.print("")
    stderr_console.print("Install it with:")
    stderr_console.print(f"  {_install_hint()}", markup=False, highlight=False)
    stderr_console.print("")
    stderr_console.print("Then re-run `parbaked init` (or `parbaked new <name> --deploy`).")
    raise typer.Exit(1)


def _step_login() -> None:
    if _logged_in():
        success("fly.io session active")
        return
    info("Not signed in to fly.io. Opening the browser for `fly auth signup`…")
    # Try signup first; fly.io routes existing users into login from the same
    # URL, so this works whether the user has an account or not.
    rc = subprocess.run(["fly", "auth", "signup"], stdout=child_stdout(), check=False).returncode
    if rc != 0 or not _logged_in():
        error("fly auth didn't complete. Re-run when you're signed in.")
        raise typer.Exit(1)
    success("signed in")


def _confirm_create(app_name: str, *, yes: bool) -> bool:
    """Prompt the operator before claiming the fly app (#932).

    Returns ``True`` if the create should proceed, ``False`` to abort.
    ``yes=True`` skips the prompt and returns ``True`` — same
    non-interactive escape hatch as :func:`_confirm_deploy` (CI runs,
    ``parbaked new --deploy``, agent automations with explicit
    consent on a different surface).

    Why this exists: pre-#932, ``run_wizard`` ran ``fly apps create``
    + ``fly secrets import`` end-to-end on an already-authed flyctl
    session before the existing deploy-confirm prompt fired. By the
    time the operator saw "Deploy to fly.io now? [y/N]", a paid-tier
    billable fly app had already been created and secrets pushed.
    Pressing "n" at that point left an orphan fly app on the user's
    account. The gate now fires BEFORE any flyctl side-effect on a
    fresh project, while the existing deploy-confirm continues to
    gate the spend-money step (``fly deploy`` → docker build →
    volume create → machine launch).

    Default N — the create step is billable on fly's tier model and
    requires explicit consent. ``typer.confirm`` writes the prompt to
    stderr; the False default matches the issue's ``[y/N]`` UX
    contract. Tests monkeypatch ``typer.confirm`` to stub the answer
    without driving stdin.
    """
    if yes:
        info("--yes set; skipping fly app create confirmation prompt.")
        return True
    return typer.confirm(
        f"Create fly app `{app_name}`? "
        "This claims the name on your fly.io account and pushes "
        "parbaked secrets to it.",
        default=False,
        err=get_verbosity() == "quiet",
    )


def _step_launch(app_name: str, *, yes: bool = False) -> None:
    """Claim the fly app name via ``fly apps create``.

    Was previously ``fly launch --copy-config --no-deploy``, but launch
    writes a fresh ``fly.toml`` at the project root if it doesn't find
    one to copy. That file then short-circuits ``parbaked deploy``'s
    own deploy-target generator (``user_owns_deploy_files()`` returns
    True), and the resulting bare ``fly deploy`` fails because the
    launch-generated fly.toml has no ``[build]`` section + there's no
    Dockerfile at root. Caught on real-fly e2e against the user's
    account.

    ``fly apps create`` just claims the name in the user's personal
    org and stops there. No filesystem side-effects, no fly.toml
    generation — leaves the field clear for parbaked's own generator
    (which writes to ``.parbaked/build/``).

    #932: when the app doesn't yet exist (i.e. we are about to call
    ``fly apps create`` for real), confirm with the operator first.
    On decline we exit cleanly (status 0) with no flyctl side-effect.
    The re-entry path (app already claimed) skips the prompt — there
    is no billable side-effect to gate, and the operator already
    consented on the first run.
    """
    if _fly_app_exists(app_name):
        success(f"fly app `{app_name}` already exists")
        return

    if not _confirm_create(app_name, yes=yes):
        # Operator declined the create. Exit cleanly (status 0) with
        # NO flyctl side-effect — no orphan app, no secrets pushed,
        # no state cached. The fly app name was not claimed, so a
        # re-run can pick a fresh suffix without orphaning anything.
        info("")
        info(
            "Aborted before claiming any fly app. "
            "Re-run `parbaked init` when you're ready to deploy."
        )
        raise typer.Exit(0)

    info(f"Claiming fly app `{app_name}`…")
    rc = subprocess.run(
        ["fly", "apps", "create", "--name", app_name],
        stdout=child_stdout(),
        check=False,
    ).returncode
    if rc != 0:
        error("fly apps create failed — see above for fly's output.")
        raise typer.Exit(1)
    success(f"fly app `{app_name}` claimed")


_PROD_SECRETS_ALL = ("jwt_secret", "approval_token_secret", "admin_password")
# In email mode (#130) the admin password is dead weight — the sign-in
# magic link from the admin inbox is the credential. Don't push the
# auto-generated dev password to fly secrets in that case; an env var
# whose value is never read just clutters the secrets list and
# misleads anyone diagnosing later.
_PROD_SECRETS_EMAIL_MODE = ("jwt_secret", "approval_token_secret")


def _select_prod_secrets() -> tuple[str, ...]:
    """Return the secret keys to push, dropping ``admin_password`` in email mode.

    Mode gate is exclusively ``admin_email`` — not ``email_enabled``.
    ``email_enabled`` is True whenever any transport is configured (e.g.
    a project sets ``resend_key`` for user-verification mail without
    setting ``admin_email`` — those still use the password gate). Devin
    Review on #180 caught this.
    """
    from parbaked.config import ParbakedConfig

    try:
        config = ParbakedConfig()
    except Exception:  # noqa: BLE001 — config errors elsewhere will surface louder
        return _PROD_SECRETS_ALL
    if bool(config.admin_email):
        return _PROD_SECRETS_EMAIL_MODE
    return _PROD_SECRETS_ALL


def _parse_env_keys(env_text: str) -> set[str]:
    """Extract KEY names from a ``.env``-style payload.

    Lenient on purpose: skips blank lines, ``#`` comments, and lines with
    no ``=``. Doesn't try to validate values — we only care which keys
    the user already supplied so we know which parbaked-required keys to
    top up.
    """
    keys: set[str] = set()
    for raw in env_text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            continue
        key = line.split("=", 1)[0].strip()
        # ``export FOO=bar`` is valid in some .env dialects.
        if key.startswith("export "):
            key = key[len("export ") :].strip()
        if key:
            keys.add(key)
    return keys


def _push_secrets_via_stdin(app_name: str, pair_tuples: list[tuple[str, str]]) -> int:
    """Push ``KEY=VALUE`` pairs to fly secrets via stdin, never argv.

    Values on argv leak via ``/proc/<pid>/cmdline`` and ``ps``; #135
    pinned the contract that this codepath always uses stdin. Returns
    the fly CLI's exit code (or 130 on Ctrl-C).
    """
    with tempfile.NamedTemporaryFile("w", delete=False) as fh:
        for env_name, value in pair_tuples:
            fh.write(f"{env_name}={value}\n")
        tempfile_path = fh.name

    try:
        with open(tempfile_path, "rb") as fh:
            rc = subprocess.run(
                ["fly", "secrets", "import", "--app", app_name],
                stdin=fh,
                stdout=child_stdout(),
                check=False,
            ).returncode
    except KeyboardInterrupt:
        rc = 130
    finally:
        # ``tempfile_path`` is the ``NamedTemporaryFile`` this same
        # function created above (``delete=False`` because we hand it
        # to fly via stdin first). Convention per #397's audit rule.
        # safety: lifetime — tempfile we created in this function.
        Path(tempfile_path).unlink(missing_ok=True)
    return rc


def _persist_generated_secrets(pj: Path, stored: dict, freshly_generated: dict[str, str]) -> None:
    """Write freshly-generated wizard secrets to ``.parbaked.json`` (#284).

    Merges into any pre-existing ``.parbaked.json`` contents (``stored``)
    rather than clobbering: a user who's been running ``parbaked dev``
    locally already has dev-side secrets there, and we want the wizard
    to add to that file, not overwrite it. ``stored`` is the same dict
    the caller already read; we extend it with the new values.

    chmod 600 mirrors what ``ParbakedApp._save_secrets`` does for the
    dev-mode path. On Windows POSIX mode bits are largely a no-op
    (the file may remain readable by other users on the box) so we
    surface the same one-shot warning the app-side path does (#194).

    Prints a "✓ Secrets written to .parbaked.json" footer with the
    generated admin password (when one was minted) so the operator can
    log in to /auth/admin without ``fly ssh``. JWT/approval-token
    values aren't echoed — they're machine-only, the operator never
    reads them.
    """
    merged = {**stored, **freshly_generated}
    try:
        pj.write_text(json.dumps(merged, indent=2) + "\n")
    except OSError as exc:
        warn(
            f"Could not write {pj}: {exc}. The admin password lives only "
            "in fly secrets — recover it with `fly ssh console -C "
            "'parbaked admin signin'`."
        )
        return
    with contextlib.suppress(OSError):
        os.chmod(pj, 0o600)
    if sys.platform == "win32":
        # Same trip-wire app.py emits on dev-mode boots — chmod 600 is a
        # no-op on Windows, so a .parbaked.json on a shared machine may
        # be readable by other users.
        logging.getLogger("parbaked").warning(
            "Secrets cached at %s — Windows ACLs are not set, so the "
            "file may be readable by other users on this machine. "
            "Consider setting PARBAKED_* secrets as env vars and "
            "deleting %s.",
            pj,
            pj,
        )
    success(f"Secrets written to {pj} (chmod 600). Keep this file safe.")
    admin_password = freshly_generated.get("admin_password")
    if admin_password:
        # markup=False + highlight=False render the value verbatim so
        # rich doesn't recolour or reformat it — operator should be able
        # to copy-paste straight into the /auth/admin login form.
        console.print(
            f"  Admin password: {admin_password}",
            markup=False,
            highlight=False,
        )


def _abort_secrets_import(rc: int, source: str) -> None:
    error(
        f"fly secrets import {source} failed (exit code {rc}). "
        "Deployment stopped. Fix the secret import error, then rerun `parbaked init`."
    )
    raise typer.Exit(code=130 if rc == 130 else 1)


def _step_push_secrets(app_name: str) -> None:
    """Push the parbaked secrets to fly so the prod-safety check passes.

    Production-mode safety (#40) refuses to boot when any required
    secret was auto-generated on the machine. The wizard generates the
    fly.toml with ``PARBAKED_ENV=production``, so without these secrets
    the deploy crashes on boot — caught on real-fly e2e.

    Sources, in priority order:

    1. ``.env`` at project root — if it contains assignments,
       ``fly secrets import``-ed verbatim. Common case is a partial ``.env`` (e.g. just
       ``PARBAKED_ADMIN_EMAIL``) copied from ``.env.example``.
    2. **Top-up** for any parbaked-required key the ``.env`` didn't
       provide: pull from ``.parbaked.json`` (auto-generated dev
       secrets from previous local ``parbaked dev`` runs) if present,
       otherwise generate a fresh ``token_urlsafe(32)``. The top-up is
       pushed in a separate ``fly secrets import`` call via stdin (#135),
       NOT merged into the user's ``.env`` on disk.
    3. If ``.env`` is absent or contains no assignments, source the full required set from
       ``.parbaked.json`` / freshly-generated values.

    Without step 2, a ``.env`` containing only ``PARBAKED_ADMIN_EMAIL``
    (which the docs explicitly recommend) shipped an app that refused
    to boot — see #236.

    Email mode (``PARBAKED_ADMIN_EMAIL`` set) skips
    ``PARBAKED_ADMIN_PASSWORD`` entirely — the admin sign-in path uses
    a magic link to the configured inbox, the shared password is never
    read at login. See #130.

    Persistence (#284): any parbaked secret that's freshly generated by
    this run (i.e. neither in ``.env`` nor in ``.parbaked.json``) is
    written to ``.parbaked.json`` (chmod 600) AFTER the fly push
    succeeds. Without this, the operator has no way to read the admin
    password short of ``fly ssh`` — the post-deploy banner points at
    ``/auth/admin`` but the password the wizard just minted lives
    nowhere on the local box. ``.env``-sourced values are NOT mirrored
    here (the user already has them in ``.env``; mirroring would
    duplicate the secret across two on-disk locations).
    """
    required_keys = _select_prod_secrets()
    required_env_names = {f"PARBAKED_{k.upper()}" for k in required_keys}

    env_file = Path(".env")
    env_keys = _parse_env_keys(env_file.read_text()) if env_file.exists() else set()
    if env_keys:
        info(f"Pushing {env_file} to fly secrets…")
        try:
            with env_file.open("rb") as fh:
                rc = subprocess.run(
                    ["fly", "secrets", "import", "--app", app_name],
                    stdin=fh,
                    stdout=child_stdout(),
                    check=False,
                ).returncode
        except KeyboardInterrupt:
            rc = 130
        if rc != 0:
            _abort_secrets_import(rc, "from .env")
        success("secrets pushed from .env")

    # Identify the parbaked-required secrets the .env didn't provide.
    # When no .env was pushed above, ``env_keys`` is empty and this set
    # equals the full required set — same behaviour as the old
    # generate-from-scratch path.
    missing_env_names = required_env_names - env_keys
    if not missing_env_names:
        return

    pj = Path(".parbaked.json")
    stored: dict = {}
    if pj.exists():
        try:
            stored = json.loads(pj.read_text())
        except (OSError, json.JSONDecodeError):
            stored = {}

    pair_tuples: list[tuple[str, str]] = []
    freshly_generated: dict[str, str] = {}
    # Preserve the canonical required-key order so the on-the-wire
    # payload is deterministic — easier to reason about in tests and in
    # ``fly secrets list`` output.
    for key in required_keys:
        env_name = f"PARBAKED_{key.upper()}"
        if env_name not in missing_env_names:
            continue
        cached_value = stored.get(key)
        if cached_value:
            value = cached_value
        else:
            value = secrets.token_urlsafe(32)
            freshly_generated[key] = value
        pair_tuples.append((env_name, value))

    if env_file.exists():
        info(f"Topping up missing parbaked secrets ({', '.join(name for name, _ in pair_tuples)})…")
    else:
        info("Pushing parbaked secrets to fly secrets…")

    rc = _push_secrets_via_stdin(app_name, pair_tuples)
    if rc != 0:
        _abort_secrets_import(rc, "for missing parbaked secrets")
    success(f"secrets pushed ({', '.join(name for name, _ in pair_tuples)})")

    # Persist any freshly-generated values to .parbaked.json so the
    # operator can read them back later (the admin password being the
    # interesting one — the wizard's post-deploy banner directs them at
    # /auth/admin and they need a credential to log in). See #284.
    if freshly_generated:
        _persist_generated_secrets(pj, stored, freshly_generated)


def _confirm_deploy(app_name: str, *, yes: bool) -> bool:
    """Prompt the operator before running ``fly deploy`` (#490).

    Returns ``True`` if the deploy should proceed, ``False`` to abort.
    ``yes=True`` skips the prompt and returns ``True`` — that's the
    non-interactive escape hatch for CI, ``parbaked new --deploy``,
    and agent automations that have explicit user consent on a
    different surface.

    Why this exists: pre-#490, ``parbaked init`` ran end-to-end on an
    already-authed flyctl session with no confirmation, creating a
    paid fly app + volume + live deploy before the operator had a
    chance to abort. The tester filed it as a stable-blocker after a
    fresh-scaffold inspection (``parbaked init`` to "see what the
    wizard does") left an orphan paid app behind that
    ``parbaked destroy`` then refused to clean up under the
    auto-mode-classifier guard. The prompt fires AFTER the
    irreversible-but-free steps (claim app name, push secrets) and
    BEFORE the spend-money step (``fly deploy`` triggers the
    docker-build → volume-create → machine-launch chain).

    The full ``https://<app>.fly.dev`` URL is printed BEFORE the
    prompt so an operator who hits Ctrl-C late at least knows what
    they're aborting (the post-deploy banner used to be the first
    place the URL appeared, which was too late). Same Panel border
    style as ``_print_post_deploy_banner`` for visual continuity.
    """
    from rich.panel import Panel

    url = f"https://{app_name}.fly.dev"
    body = f"  fly app:  [cyan]{app_name}[/cyan]\n  URL:      [cyan]{url}[/cyan]"
    console.print("")
    console.print(Panel(body, title="Ready to deploy", border_style="yellow"))
    if yes:
        info("--yes set; skipping confirmation prompt.")
        return True
    # Default N — the spend-money action requires explicit consent.
    # ``typer.confirm`` writes the prompt to stderr; the False default
    # matches the issue's "[y/N]" UX contract. Tests monkeypatch
    # ``typer.confirm`` to stub the answer without driving stdin.
    return typer.confirm(
        "Deploy to fly.io now? This will create a paid volume and launch the app.",
        default=False,
        err=get_verbosity() == "quiet",
    )


def _step_deploy(app_name: str) -> None:
    """Hand off to the regular `parbaked deploy` code path."""
    info("Deploying… (this can take a couple of minutes)")
    from parbaked.cli.ops import deploy

    try:
        deploy()
    except typer.Exit as exc:
        if exc.exit_code != 0:
            raise


def _print_post_deploy_banner(app_name: str) -> None:
    """Show the post-deploy summary as a rich Panel.

    The pre-rich version was a hand-drawn ``─`` rule above and below five
    plaintext lines. A Panel is the rich equivalent — same boxed shape,
    plus titled border + cyan URL highlighting that matches the rest of
    the CLI's house style.
    """
    from rich.panel import Panel

    url = f"https://{app_name}.fly.dev"
    body = (
        f"  Live at:  [cyan]{url}[/cyan]\n"
        f"  Admin:    [cyan]{url}/auth/admin[/cyan]\n"
        f"  Sign up:  POST [cyan]{url}/auth/signup[/cyan]\n"
        "\n"
        "  Tail logs:    [bold]parbaked logs[/bold]\n"
        "  Re-deploy:    [bold]parbaked deploy[/bold]"
    )
    console.print("")
    console.print(Panel(body, title="Deployed", border_style="green"))


def run_wizard(
    app_name: str,
    *,
    open_browser: bool = False,
    yes: bool = False,
) -> None:
    """Drive the full first-run flow. Caches state on success.

    Raises ``typer.Exit`` with a non-zero code on any failure step;
    the calling CLI command should propagate that exit code.

    ``yes=True`` skips BOTH the pre-create confirmation (#932) and
    the pre-deploy confirmation (#490). The flag is the documented
    non-interactive escape hatch — CI runs, ``parbaked new --deploy``,
    and agent automations that have explicit user consent on a
    different surface pass it through. By default each prompt is
    shown with default N: pre-#932 / pre-#490, an already-authed
    flyctl session would run end-to-end without any pause, creating
    a paid fly app + volume + live deploy before the operator could
    abort.

    Sequence on a fresh project:

      1. ``Create fly app '<name>'? [y/N]`` (#932) — fires BEFORE
         any flyctl side-effect. Decline exits cleanly (status 0)
         with no fly app claimed, no secrets pushed, no state cached.
      2. ``fly apps create`` (billable claim).
      3. ``fly secrets import`` (pushes the parbaked secrets the
         prod-safety gate requires).
      4. ``Deploy to fly.io now? [y/N]`` (#490) — fires BEFORE the
         spend-money step. Decline exits cleanly (status 0); the
         already-claimed fly app + secrets stay in place so the
         operator can resume with ``parbaked deploy``.
      5. ``fly deploy`` (docker build → volume create → machine
         launch chain).

    The ``fly_app_name`` state is persisted between steps 2 and 3 so
    that an operator who declines step 4 (or is killed during step 3)
    and later runs ``parbaked deploy`` lands on the same fly app —
    no re-rolling the random suffix, no orphan app on the user's
    account.
    """
    info("Setting up your first fly.io deploy…")
    info(
        "parbaked deploy uses fly.io; minimal apps run ~$3-5/mo "
        "(est. before allowances). See https://fly.io/docs/about/pricing/"
    )
    info("")
    _step_install_flyctl()
    _step_login()
    # #932: ``_step_launch`` now gates ``fly apps create`` behind its
    # own y/N confirm. ``yes`` skips the prompt the same way it skips
    # the existing deploy-confirm — same non-interactive escape hatch
    # for CI / ``parbaked new --deploy`` / agent automations.
    _step_launch(app_name, yes=yes)

    # Persist ``fly_app_name`` IMMEDIATELY after ``fly apps create``
    # succeeds — BEFORE any subsequent step (push_secrets, deploy)
    # that can fail or be killed mid-flight. See #9.
    #
    # Pre-fix: ``_save_state`` ran only after ``_step_push_secrets``
    # completed. If the operator Ctrl-C'd during ``fly secrets
    # import`` (e.g. browser-tab-close, OS reboot, terminal kill),
    # ``.parbaked/deploy.json`` was empty. A re-run then called
    # ``pick_fly_app_name`` → no cached name → rolled a fresh random
    # suffix → claimed a SECOND fly app. The first was orphaned: the
    # operator pays for two fly apps, and ``parbaked destroy`` only
    # sees the second.
    #
    # Post-fix: ``pick_fly_app_name`` on the retry reads the cached
    # ``fly_app_name`` and re-uses it. ``_step_launch`` is idempotent
    # via ``_fly_app_exists`` (skips ``fly apps create`` when the
    # name's already claimed), so retries continue cleanly from the
    # interrupted step.
    #
    _save_state({**_load_state(), "fly_app_name": app_name})

    _step_push_secrets(app_name)

    if not _confirm_deploy(app_name, yes=yes):
        # Operator declined. Exit cleanly (status 0) with a pointer
        # at the resume command — the fly app name and secrets are
        # already in place, so ``parbaked deploy`` is a one-shot from
        # here. Match the success-banner Panel shape so the abort
        # path doesn't feel like an error.
        info("")
        info(
            "Skipped fly deploy. The fly app name and secrets are "
            "already in place — when you're ready, run "
            "`parbaked deploy`."
        )
        raise typer.Exit(0)

    _step_deploy(app_name)

    _save_state(
        {
            "fly_app_name": app_name,
            "first_deploy_at": datetime.now(UTC).isoformat(),
        }
    )
    _print_post_deploy_banner(app_name)
    if open_browser:
        with contextlib.suppress(Exception):
            webbrowser.open(f"https://{app_name}.fly.dev")
