"""Banner sanity — the boot banner no longer advertises a static
``Admin user: admin`` line. The admin login form has no username
field; only a password. Mentioning a username was a UX-confusion bug
flagged during the v1.3 dogfood pass.
"""

from __future__ import annotations

from io import StringIO
from pathlib import Path

import pytest

from parbaked import runtime
from parbaked.email import ConsoleEmail


@pytest.fixture(autouse=True)
def _isolated(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    runtime._reset_for_tests()
    yield
    runtime._reset_for_tests()


def test_boot_banner_omits_admin_user(tmp_path: Path, capsys) -> None:
    runtime.create_app(
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'pb.db'}",
        admin_password="testadmin",
        email=ConsoleEmail(buffer=StringIO()),
        banner=True,
    )
    out = capsys.readouterr().out
    # Other banner content still present. The label was renamed to
    # "Admin UI:" in #328 when the banner grew Frontend/Backend
    # sections — same row, clearer audience.
    assert "parbaked v" in out
    assert "Admin UI:" in out
    # The line we removed
    assert "Admin user:" not in out
    assert "as `admin`" not in out
