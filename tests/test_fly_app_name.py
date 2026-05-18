"""``pick_fly_app_name`` + ``deploy_gen`` reading cached state.

The 5-char random suffix on fly app names is parbaked's opinionated
answer to fly's global namespace. These tests pin the contract so a
careless refactor doesn't accidentally:

- regress to ``app_name`` as-is (re-introducing the ``Name has already
  been taken`` bail every external user hits on their first deploy)
- re-roll the suffix on every redeploy (which would target a *new* fly
  app each time — orphans + lost data)
"""

from __future__ import annotations

import json
import string
from pathlib import Path

import pytest

from parbaked.cli import deploy_wizard
from parbaked.cli.deploy_wizard import (
    _sanitise_base,
    load_state,
    pick_fly_app_name,
)


@pytest.fixture(autouse=True)
def _isolated(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    yield


def test_sanitise_strips_disallowed_chars() -> None:
    assert _sanitise_base("My App") == "my-app"
    assert _sanitise_base("Foo_Bar.baz") == "foo-bar-baz"
    assert _sanitise_base("---hello---") == "hello"


def test_sanitise_falls_back_when_empty() -> None:
    # All-disallowed input must not produce an empty fly app prefix
    # (fly rejects empty names + the wizard would then claim
    # something like ``-abcde`` which is also invalid).
    assert _sanitise_base("!!!") == "parbaked-app"
    assert _sanitise_base("") == "parbaked-app"


def test_pick_fly_app_name_appends_suffix() -> None:
    name = pick_fly_app_name("myapp")
    assert name.startswith("myapp-")
    suffix = name[len("myapp-"):]
    assert len(suffix) == 5
    allowed = set(string.ascii_lowercase + string.digits)
    assert set(suffix).issubset(allowed)


def test_pick_fly_app_name_is_random_per_call() -> None:
    # Without persisted state, two calls produce different suffixes
    # (collision-probability ~1.7e-8 for 36^5 — fine for a test).
    names = {pick_fly_app_name("myapp") for _ in range(10)}
    assert len(names) > 1


def test_pick_fly_app_name_reuses_cached_state(tmp_path: Path) -> None:
    deploy_wizard._save_state({"fly_app_name": "myapp-frozen"})
    for _ in range(3):
        assert pick_fly_app_name("myapp") == "myapp-frozen"


def test_load_state_returns_empty_when_absent() -> None:
    assert load_state() == {}


def test_load_state_round_trips_through_save() -> None:
    deploy_wizard._save_state({"fly_app_name": "abc-xyz12"})
    assert load_state()["fly_app_name"] == "abc-xyz12"


# -------------------- deploy_gen consumes cached name --------------------


def test_deploy_gen_uses_cached_fly_app_name(tmp_path: Path) -> None:
    """``parbaked deploy`` regenerates ``.parbaked/build/fly.toml`` every
    run. Without consulting state, it would rewrite ``app = "<cfg-name>"``
    and point fly deploy at the wrong app on every re-deploy after the
    suffix was assigned."""
    from parbaked.cli.deploy_gen import generate
    from parbaked.config import ParbakedConfig

    # parbaked.toml uses the user-facing project label
    (tmp_path / "parbaked.toml").write_text('app_name = "notepad"\n')
    # Wizard cached the random-suffix name
    (tmp_path / ".parbaked").mkdir()
    (tmp_path / ".parbaked" / "deploy.json").write_text(
        json.dumps({"fly_app_name": "notepad-7k2p9"})
    )

    config = ParbakedConfig()
    build_dir = tmp_path / ".parbaked" / "build"
    _, fly_toml = generate(build_dir, config)

    body = fly_toml.read_text()
    assert 'app = "notepad-7k2p9"' in body, body
    assert 'app = "notepad"' not in body.replace("notepad-7k2p9", ""), body


def test_deploy_gen_falls_back_to_config_when_no_state(tmp_path: Path) -> None:
    """Pre-suffix v1.3.0a* projects deployed before the random-suffix
    feature have no state file. ``parbaked deploy`` must still work for
    them by falling back to ``config.app_name`` exactly as before."""
    from parbaked.cli.deploy_gen import generate
    from parbaked.config import ParbakedConfig

    (tmp_path / "parbaked.toml").write_text('app_name = "legacy-app"\n')
    config = ParbakedConfig()
    build_dir = tmp_path / ".parbaked" / "build"
    _, fly_toml = generate(build_dir, config)

    body = fly_toml.read_text()
    assert 'app = "legacy-app"' in body
