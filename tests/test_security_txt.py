"""Regression tests for RFC 9116 ``/.well-known/security.txt`` (#820)."""

from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

from parbaked.app import Parbaked


def test_security_txt_is_mounted_on_get_and_head(tmp_path: Path) -> None:
    app = FastAPI()
    Parbaked(
        app,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'parbaked.db'}",
        admin_password="testadminpassword",
        banner=False,
    )
    client = TestClient(app)

    resp = client.get("/.well-known/security.txt")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/plain")
    assert "Contact:" in resp.text
    assert "Expires:" in resp.text

    head_resp = client.head("/.well-known/security.txt")
    assert head_resp.status_code == 200
    assert head_resp.headers["content-type"].startswith("text/plain")
