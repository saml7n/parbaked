"""Regression tests for RFC 9116 ``/.well-known/security.txt`` (#820)."""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from parbaked import ParbakedConfig, runtime
from parbaked.config import FrontendConfig
from parbaked.email import ConsoleEmail

SECURITY_TXT_PATH = "/.well-known/security.txt"
CONTACT = "mailto:security@example.com"
EXPIRES = "2035-01-01T00:00:00Z"


@pytest.fixture(autouse=True)
def _isolate_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.chdir(tmp_path)
    for key in list(os.environ):
        if key.casefold().startswith("parbaked_") or key.casefold() == "database_url":
            monkeypatch.delenv(key)
    runtime._reset_for_tests()
    yield
    runtime._reset_for_tests()


def _client(tmp_path: Path, config: ParbakedConfig | None = None) -> TestClient:
    app = runtime.create_app(
        config=config,
        secrets_file=tmp_path / ".parbaked.json",
        database_url=f"sqlite:///{tmp_path / 'parbaked.db'}",
        admin_password="testadminpassword",
        email=ConsoleEmail(),
        banner=False,
    )
    return TestClient(app)


@pytest.mark.parametrize(("contact", "expires"), [(None, None), (CONTACT, None), (" ", EXPIRES)])
def test_security_txt_defaults_off(
    tmp_path: Path, contact: str | None, expires: str | None
) -> None:
    config = ParbakedConfig(security_txt_contact=contact, security_txt_expires=expires)
    with _client(tmp_path, config) as client:
        assert client.get("/health").status_code == 200
        assert client.get(SECURITY_TXT_PATH).status_code == 404


def test_security_txt_serves_only_app_settings_on_get_and_head(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PARBAKED_SECURITY_TXT_CONTACT", CONTACT)
    monkeypatch.setenv("PARBAKED_SECURITY_TXT_EXPIRES", EXPIRES)
    monkeypatch.setenv("PARBAKED_SECURITY_TXT_POLICY", "https://example.com/disclosure")
    monkeypatch.setenv("PARBAKED_SECURITY_TXT_CANONICAL", f"https://example.com{SECURITY_TXT_PATH}")
    monkeypatch.setenv("PARBAKED_SECURITY_TXT_PREFERRED_LANGUAGES", "en, fr")
    with _client(tmp_path) as client:
        response = client.get(SECURITY_TXT_PATH)
        assert response.status_code == 200
        assert response.headers["content-type"] == "text/plain; charset=utf-8"
        assert response.text == (
            f"Contact: {CONTACT}\n"
            f"Expires: {EXPIRES}\n"
            "Policy: https://example.com/disclosure\n"
            f"Canonical: https://example.com{SECURITY_TXT_PATH}\n"
            "Preferred-Languages: en, fr\n"
        )
        head = client.head(SECURITY_TXT_PATH)
        assert head.status_code == 200
        assert head.headers["content-type"] == response.headers["content-type"]
        assert head.headers["content-length"] == response.headers["content-length"]
        assert head.content == b""
        assert SECURITY_TXT_PATH not in client.get("/openapi.json").json()["paths"]


def test_security_txt_rejects_multiline_field_values() -> None:
    with pytest.raises(ValidationError, match="security.txt field values must be on one line"):
        ParbakedConfig(security_txt_contact=f"{CONTACT}\nPolicy: https://example.com/policy")


@pytest.mark.parametrize(
    "contact", ["security@example.com", "https://", "mailto:security @example.com", "mailto:a%ZZ"]
)
def test_security_txt_rejects_invalid_contact(contact: str) -> None:
    with pytest.raises(ValidationError, match="Contact must be a valid URI with a scheme"):
        ParbakedConfig(security_txt_contact=contact, security_txt_expires=EXPIRES)


@pytest.mark.parametrize(
    "expires",
    ["tomorrow", "2035-01-01T00:00:00", "2035-02-30T00:00:00Z", "2035-01-01T00:00:00+01:60"],
)
def test_security_txt_rejects_invalid_expires(expires: str) -> None:
    with pytest.raises(
        ValidationError, match="Expires must be an RFC 3339 timestamp with timezone"
    ):
        ParbakedConfig(security_txt_contact=CONTACT, security_txt_expires=expires)


@pytest.mark.parametrize("expires", ["2027-12-31T23:59:59Z", "2027-12-31T23:59:59+05:30"])
def test_security_txt_renders_unquoted_toml_expires(tmp_path: Path, expires: str) -> None:
    (tmp_path / "parbaked.toml").write_text(
        f'security_txt_contact = "https://example.com/disclosure"\n'
        f"security_txt_expires = {expires}\n",
        encoding="utf-8",
    )
    with _client(tmp_path) as client:
        response = client.get(SECURITY_TXT_PATH)
        assert response.status_code == 200
        assert response.text.splitlines() == [
            "Contact: https://example.com/disclosure",
            f"Expires: {expires}",
            "Preferred-Languages: en",
        ]


def test_frontend_file_takes_precedence_over_configured_fallback(tmp_path: Path) -> None:
    dist = tmp_path / "web" / "dist"
    (dist / ".well-known").mkdir(parents=True)
    (dist / "index.html").write_text("<h1>Home</h1>", encoding="utf-8")
    config = ParbakedConfig(
        frontend=FrontendConfig(source_dir="web", build_command="npm run build"),
        security_txt_contact=CONTACT,
        security_txt_expires=EXPIRES,
    )
    with _client(tmp_path, config) as client:
        fallback = client.get(SECURITY_TXT_PATH)
        assert fallback.status_code == 200
        assert fallback.text == f"Contact: {CONTACT}\nExpires: {EXPIRES}\nPreferred-Languages: en\n"

        content = "Contact: mailto:frontend@example.com\n"
        (dist / ".well-known" / "security.txt").write_text(content, encoding="utf-8")
        response = client.get(SECURITY_TXT_PATH)
        assert response.status_code == 200
        assert response.text == content
        head = client.head(SECURITY_TXT_PATH)
        assert head.status_code == 200
        assert head.content == b""


def test_consumer_route_takes_precedence_without_startup_collision(tmp_path: Path) -> None:
    routes = tmp_path / "routes"
    routes.mkdir()
    (routes / "index.py").write_text(
        "from fastapi import APIRouter\n"
        "router = APIRouter()\n"
        f"@router.get({SECURITY_TXT_PATH!r})\n"
        "def disclosure():\n"
        "    return {'owner': 'consumer'}\n",
        encoding="utf-8",
    )
    config = ParbakedConfig(security_txt_contact=CONTACT, security_txt_expires=EXPIRES)
    with _client(tmp_path, config) as client:
        response = client.get(SECURITY_TXT_PATH)
        assert response.status_code == 200
        assert response.json() == {"owner": "consumer"}
        assert client.head(SECURITY_TXT_PATH).status_code == 405
