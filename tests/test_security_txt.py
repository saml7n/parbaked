"""Regression tests for RFC 9116 ``/.well-known/security.txt`` (#820)."""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.staticfiles import StaticFiles
from fastapi.testclient import TestClient

from parbaked import ParbakedConfig, runtime
from parbaked.config import FrontendConfig
from parbaked.email import ConsoleEmail
from parbaked.mcp import server as mcp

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


@pytest.mark.parametrize(
    ("contact", "expires"),
    [(None, None), (CONTACT, None), (" ", EXPIRES), ("malformed\ncontact", None)],
)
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


@pytest.mark.parametrize("suffix", ["\nPolicy: https://example.com/policy", "\n\n"])
def test_security_txt_rejects_multiline_field_values(tmp_path: Path, suffix: str) -> None:
    config = ParbakedConfig(security_txt_contact=CONTACT + suffix, security_txt_expires=EXPIRES)
    with pytest.raises(ValueError, match="security.txt field values must be on one line"):
        _client(tmp_path, config)


@pytest.mark.parametrize(
    "contact", ["security@example.com", "https://", "mailto:security @example.com", "mailto:a%ZZ"]
)
def test_security_txt_rejects_invalid_contact(tmp_path: Path, contact: str) -> None:
    config = ParbakedConfig(security_txt_contact=contact, security_txt_expires=EXPIRES)
    with pytest.raises(ValueError, match="Contact must be a valid URI with a scheme"):
        _client(tmp_path, config)


def test_security_txt_rejects_http_contact(tmp_path: Path) -> None:
    config = ParbakedConfig(
        security_txt_contact="http://example.com/contact", security_txt_expires=EXPIRES
    )
    with pytest.raises(ValueError, match="Contact web URIs must use HTTPS"):
        _client(tmp_path, config)


def test_security_txt_rejects_ftp_contact(tmp_path: Path) -> None:
    config = ParbakedConfig(
        security_txt_contact="ftp://example.com/security", security_txt_expires=EXPIRES
    )
    with pytest.raises(ValueError, match="Contact scheme must be HTTPS, mailto, or tel"):
        _client(tmp_path, config)


@pytest.mark.parametrize(
    "languages", ["en fr", "en,,fr", "en,", "en_US", "en-x", "en-u-ca-u-nu", "sl-rozaj-rozaj"]
)
def test_security_txt_rejects_invalid_preferred_languages(tmp_path: Path, languages: str) -> None:
    config = ParbakedConfig(
        security_txt_contact=CONTACT,
        security_txt_expires=EXPIRES,
        security_txt_preferred_languages=languages,
    )
    with pytest.raises(
        ValueError, match="Preferred-Languages must be comma-separated language tags"
    ):
        _client(tmp_path, config)


@pytest.mark.parametrize("languages", ["en, fr-CA", "en-US, zh-Hans, i-klingon, x-private"])
def test_security_txt_renders_preferred_language_tags(tmp_path: Path, languages: str) -> None:
    config = ParbakedConfig(
        security_txt_contact="tel:+1-202-555-0100",
        security_txt_expires=EXPIRES,
        security_txt_preferred_languages=languages,
    )
    with _client(tmp_path, config) as client:
        response = client.get(SECURITY_TXT_PATH)
        assert response.status_code == 200
        assert f"Preferred-Languages: {languages}" in response.text.splitlines()


@pytest.mark.parametrize(
    "expires",
    ["tomorrow", "2035-01-01T00:00:00", "2035-02-30T00:00:00Z", "2035-01-01T00:00:00+01:60"],
)
def test_security_txt_rejects_invalid_expires(tmp_path: Path, expires: str) -> None:
    config = ParbakedConfig(security_txt_contact=CONTACT, security_txt_expires=expires)
    with pytest.raises(ValueError, match="Expires must be an RFC 3339 timestamp with timezone"):
        _client(tmp_path, config)


def test_security_txt_accepts_trailing_newline_and_mailto_query(tmp_path: Path) -> None:
    config = ParbakedConfig(
        security_txt_contact="mailto:?to=security@example.com\r\n",
        security_txt_expires=EXPIRES + "\n",
        security_txt_policy="https://example.com/policy\n",
    )
    with _client(tmp_path, config) as client:
        response = client.get(SECURITY_TXT_PATH)
        assert response.status_code == 200
        assert response.text == (
            "Contact: mailto:?to=security@example.com\n"
            f"Expires: {EXPIRES}\n"
            "Policy: https://example.com/policy\n"
            "Preferred-Languages: en\n"
        )


@pytest.mark.parametrize("field", ["canonical", "policy"])
@pytest.mark.parametrize("value", ["not-a-uri", "http://example.com", "https://", "https://host:x"])
def test_security_txt_rejects_invalid_optional_uri(tmp_path: Path, field: str, value: str) -> None:
    config = ParbakedConfig(
        security_txt_contact=CONTACT,
        security_txt_expires=EXPIRES,
        **{f"security_txt_{field}": value},
    )
    with pytest.raises(ValueError, match=rf"{field.title()} must be a valid HTTPS URI"):
        _client(tmp_path, config)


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


def test_startup_with_frontend_file_ignores_invalid_fallback(tmp_path: Path) -> None:
    web = tmp_path / "web"
    (web / ".well-known").mkdir(parents=True)
    (web / "index.html").write_text("<h1>Home</h1>", encoding="utf-8")
    content = "Contact: mailto:frontend@example.com\n"
    (web / ".well-known" / "security.txt").write_text(content, encoding="utf-8")
    config = ParbakedConfig(
        frontend=FrontendConfig(source_dir="web"),
        security_txt_contact="not-a-uri",
        security_txt_expires="tomorrow",
    )
    with _client(tmp_path, config) as client:
        response = client.get(SECURITY_TXT_PATH)
        assert response.status_code == 200
        assert response.text == content


@pytest.mark.parametrize("opted_in", [False, True])
def test_frontend_permission_error_remains_unauthorized(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, opted_in: bool
) -> None:
    web = tmp_path / "web"
    web.mkdir()
    (web / "index.html").write_text("<h1>Home</h1>", encoding="utf-8")
    original_lookup = StaticFiles.lookup_path

    def lookup_path(static: StaticFiles, path: str):
        if Path(path).as_posix() == SECURITY_TXT_PATH.lstrip("/"):
            raise PermissionError(path)
        return original_lookup(static, path)

    monkeypatch.setattr(StaticFiles, "lookup_path", lookup_path)
    config = ParbakedConfig(
        frontend=FrontendConfig(source_dir="web"),
        security_txt_contact=CONTACT if opted_in else None,
        security_txt_expires=EXPIRES if opted_in else None,
    )
    with _client(tmp_path, config) as client:
        assert client.get(SECURITY_TXT_PATH).status_code == 401


def test_frontend_directory_cannot_override_configured_fallback(tmp_path: Path) -> None:
    web = tmp_path / "web"
    directory = web / ".well-known" / "security.txt"
    directory.mkdir(parents=True)
    (directory / "index.html").write_text("<h1>Not a disclosure file</h1>", encoding="utf-8")
    (web / "index.html").write_text("<h1>Home</h1>", encoding="utf-8")
    config = ParbakedConfig(
        frontend=FrontendConfig(source_dir="web"),
        security_txt_contact=CONTACT,
        security_txt_expires=EXPIRES,
    )
    with _client(tmp_path, config) as client:
        response = client.get(SECURITY_TXT_PATH, follow_redirects=False)
        assert response.status_code == 200
        assert response.text.startswith(f"Contact: {CONTACT}\nExpires: {EXPIRES}\n")


@pytest.mark.parametrize(("contact", "expires"), [(CONTACT, EXPIRES), ("not-a-uri", "tomorrow")])
def test_consumer_route_takes_precedence_without_startup_collision(
    tmp_path: Path, contact: str, expires: str
) -> None:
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
    config = ParbakedConfig(security_txt_contact=contact, security_txt_expires=expires)
    with _client(tmp_path, config) as client:
        response = client.get(SECURITY_TXT_PATH)
        assert response.status_code == 200
        assert response.json() == {"owner": "consumer"}
        assert client.head(SECURITY_TXT_PATH).status_code == 405


@pytest.mark.parametrize(
    "owner", [None, "unrelated_route", "unrelated_index", "route", "prefixed_route", "frontend"]
)
def test_mcp_dev_checks_active_disclosure_before_spawn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, owner: str | None
) -> None:
    toml = f'security_txt_contact = "{CONTACT}"\nsecurity_txt_expires = "tomorrow"\n'
    if owner in {"route", "unrelated_route"}:
        project_site = tmp_path / "project-site"
        project_site.mkdir()
        (project_site / "synthetic_disclosure_dependency.py").write_text(
            'DISCLOSURE = "app disclosure"\n', encoding="utf-8"
        )
        route_file = tmp_path / "routes" / ("index.py" if owner == "route" else "api.py")
        route_file.parent.mkdir()
        route_file.write_text(
            "from fastapi import APIRouter\n"
            "from synthetic_disclosure_dependency import DISCLOSURE\n"
            "router = APIRouter()\n"
            f"router.add_api_route({SECURITY_TXT_PATH!r}, lambda: DISCLOSURE)\n",
            encoding="utf-8",
        )
    elif owner in {"unrelated_index", "prefixed_route"}:
        routes = tmp_path / "routes"
        routes.mkdir()
        route_file = routes / ("index.py" if owner == "unrelated_index" else ".well-known.py")
        path = "/" if owner == "unrelated_index" else "/security.txt"
        route_file.write_text(
            "from fastapi import APIRouter\n"
            f"DISCLOSURE_PATH = {SECURITY_TXT_PATH!r}\n"
            "router = APIRouter()\n"
            f"@router.get(path={path!r})\n"
            "def view():\n"
            "    return 'app disclosure'\n",
            encoding="utf-8",
        )
    elif owner == "frontend":
        web = tmp_path / "web"
        (web / ".well-known").mkdir(parents=True)
        (web / "index.html").write_text("<h1>Home</h1>", encoding="utf-8")
        (web / ".well-known" / "security.txt").write_text("App disclosure", encoding="utf-8")
        toml += '[frontend]\nsource_dir = "web"\n'
    (tmp_path / "parbaked.toml").write_text(toml, encoding="utf-8")

    launches = []

    def popen(*args, **kwargs):
        launches.append(args)
        kwargs["stdout"].close()
        return SimpleNamespace(pid=123)

    monkeypatch.setattr(mcp, "_port_bindable", lambda _port: True)
    monkeypatch.setattr(mcp, "_port_in_use", lambda _port: False)
    monkeypatch.setattr(mcp.subprocess, "Popen", popen)
    result = mcp.tool_dev()
    if owner in {None, "unrelated_route", "unrelated_index"}:
        assert result["ok"] is False
        assert "Expires must be an RFC 3339 timestamp with timezone" in result["error"]
        assert not launches
    else:
        assert result["ok"] is True, result
        assert len(launches) == 1
    if owner == "route":
        monkeypatch.syspath_prepend(str(project_site))
    if owner in {"route", "prefixed_route"}:
        with _client(tmp_path) as client:
            disclosure = client.get(SECURITY_TXT_PATH)
            assert disclosure.status_code == 200
            assert disclosure.json() == "app disclosure"
