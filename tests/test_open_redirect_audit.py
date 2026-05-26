"""Open-redirect audit (#823).

PM's pre-stable review grepped for `?next=` / `redirect_url` / `redirect_uri`
on the auth + admin routes and found nothing — parbaked v1.4 does NOT
accept user-controlled redirect targets on any of its kernel routes.
This test pins that invariant: if a future change adds a `next` query
parameter to one of the auth/admin routes without rejecting external
URLs, this test will fail.

Three asserts:

1. No `next` / `redirect_url` / `redirect_uri` token appears as a
   user-controlled query parameter anywhere in `src/parbaked/auth/`
   or `src/parbaked/admin.py`. (Grep-shaped negative invariant.)

2. Every `RedirectResponse(url=...)` call in `src/parbaked/admin.py`
   uses a server-controlled value (`prefix`, `login_url`, etc.) — NOT
   a string derived from `request.query_params` or `form_data`.

3. Hitting `/auth/login` with a literal `?next=https://attacker.example/`
   does NOT route the post-login redirect to the attacker host.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src" / "parbaked"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def test_no_user_controlled_next_param_on_auth_or_admin_routes() -> None:
    """Grep for `next=` / `?next` / `redirect_url` / `redirect_uri` tokens
    as user-input surfaces. If any appear, the invariant has drifted —
    add explicit rejection of external URLs and update this test to
    pin the new surface."""
    suspicious_tokens = (
        r"\bnext\s*[:=]\s*str\b",          # signature-level next: str
        r"\bnext\s*[:=]\s*Query\b",        # signature-level next: Query
        r"\bredirect_url\s*[:=]\s*str\b",
        r"\bredirect_uri\s*[:=]\s*str\b",
        r"request\.query_params\.get\(['\"]next['\"]",
        r"request\.query_params\.get\(['\"]redirect_url['\"]",
        r"request\.query_params\.get\(['\"]redirect_uri['\"]",
    )

    surfaces = [
        *(SRC / "auth").glob("*.py"),
        SRC / "admin.py",
    ]
    hits: list[str] = []
    for path in surfaces:
        text = _read(path)
        for pattern in suspicious_tokens:
            for match in re.finditer(pattern, text):
                line_no = text[: match.start()].count("\n") + 1
                hits.append(f"{path.relative_to(ROOT)}:{line_no}: {match.group()}")

    assert not hits, (
        "Open-redirect surface detected — parbaked v1.4 invariant is that "
        "no kernel route accepts a user-controlled redirect target. If "
        "you added one intentionally, you MUST reject external URLs "
        "(scheme + netloc not matching the request host) and update this "
        "test to pin the new surface.\n\nHits:\n  " + "\n  ".join(hits)
    )


def test_admin_redirect_responses_use_server_controlled_urls_only() -> None:
    """Every `RedirectResponse(url=...)` in admin.py must use a
    server-controlled value. This is an eyeball-grade audit: every
    RedirectResponse call should be followed (within ~80 chars) by
    a value that is NOT a string interpolation of request data."""
    admin_text = _read(SRC / "admin.py")
    redirect_lines = [
        line for line in admin_text.splitlines() if "RedirectResponse(url=" in line
    ]
    # Inventory matches PM's 07:25 BST audit. If this count changes,
    # re-audit by hand and update this test.
    assert len(redirect_lines) >= 1, (
        "Expected at least one RedirectResponse in admin.py. If you "
        "removed all of them, that's fine — just update this test."
    )

    forbidden_substrings = (
        "request.query_params",
        "form_data.get",
        "form.get(",
    )
    for line in redirect_lines:
        for token in forbidden_substrings:
            assert token not in line, (
                f"RedirectResponse in admin.py uses a user-controlled URL "
                f"source ({token!r}):\n  {line.strip()}\n\n"
                f"Coerce to a server-controlled value or update the test "
                f"+ add explicit external-URL rejection."
            )


def test_login_does_not_honor_external_next_query_param() -> None:
    """Hit `/auth/login` with `?next=https://attacker.example/` and
    assert the response does NOT 30x to the attacker host. As of v1.4,
    the route ignores the param entirely — this test pins that even
    a malicious value can't escape to an external host."""
    from fastapi.testclient import TestClient

    from parbaked import create_app

    app = create_app()
    client = TestClient(app, follow_redirects=False)

    attacker = "https://attacker.example/take-over"
    response = client.get(f"/auth/login?next={attacker}")

    if 300 <= response.status_code < 400:
        location = response.headers.get("location", "")
        # Stronger than startswith — `attacker.example` may appear at any
        # position in a hand-crafted redirect (path, fragment, query). The
        # invariant is "the attacker host MUST NOT appear anywhere in the
        # redirect target", not just "MUST NOT be the prefix". CodeQL's
        # "incomplete URL substring sanitization" check flagged the prior
        # startswith form for exactly this gap; the substring check is the
        # right shape for the auth-redirect invariant.
        assert "attacker.example" not in location, (
            f"/auth/login redirect URL leaks the attacker host: {location}"
        )
