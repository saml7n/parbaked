"""HMAC webhook primitive (#273).

Two surfaces under test:

- :func:`parbaked.verify_hmac` — pure HMAC compare with GitHub-style
  (``sha256=<hex>``) and Stripe-style (``t=<ts>,v1=<hex>``) header
  parsing + replay-window enforcement.
- :func:`parbaked.webhook` — FastAPI route decorator. 401 on missing /
  bad signature, 200 on valid signature, boot-raise on missing env var.

The whole point of the module is "stdlib only, no external crypto", so
the tests sign payloads themselves with stdlib ``hmac`` and feed those
back through the verifier — round-tripping rather than mocking the
crypto primitives.
"""

from __future__ import annotations

import hashlib
import hmac
import time

import pytest
from fastapi import APIRouter, FastAPI, Request
from fastapi.testclient import TestClient

from parbaked import verify_hmac, webhook

# ---- verify_hmac: GitHub-style ``sha256=<hex>`` ----


def _github_sign(body: bytes, secret: str) -> str:
    digest = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def test_verify_hmac_github_style_matches() -> None:
    body = b'{"zen": "Speak like a human."}'
    sig = _github_sign(body, "supersecret")
    assert verify_hmac(body, sig, "supersecret") is True


def test_verify_hmac_returns_false_for_tampered_body() -> None:
    sig = _github_sign(b'{"x": 1}', "k")
    # Same secret, same signature, but body changed in flight.
    assert verify_hmac(b'{"x": 2}', sig, "k") is False


def test_verify_hmac_returns_false_for_wrong_secret() -> None:
    body = b"hello"
    sig = _github_sign(body, "right-secret")
    assert verify_hmac(body, sig, "wrong-secret") is False


def test_verify_hmac_returns_false_on_empty_header() -> None:
    assert verify_hmac(b"body", "", "secret") is False


def test_verify_hmac_returns_false_on_malformed_signature_header() -> None:
    # Looks Stripe-ish but has no v1 / sha256 field.
    assert verify_hmac(b"body", "t=123,foo=bar", "secret") is False


def test_verify_hmac_rejects_str_body() -> None:
    """The signed payload must be bytes — silent re-encoding hides
    request-body-handling bugs in the caller."""
    with pytest.raises(TypeError):
        verify_hmac("hello", "sha256=deadbeef", "secret")  # type: ignore[arg-type]


def test_verify_hmac_raises_on_unsupported_algorithm() -> None:
    with pytest.raises(ValueError, match="unsupported"):
        verify_hmac(b"body", "sha256=abc", "secret", algorithm="md9000")


# ---- verify_hmac: Stripe-style ``t=<ts>,v1=<hex>`` ----


def _stripe_sign(body: bytes, secret: str, ts: int) -> str:
    payload = f"{ts}.".encode() + body
    digest = hmac.new(secret.encode(), payload, hashlib.sha256).hexdigest()
    return f"t={ts},v1={digest}"


def test_verify_hmac_stripe_style_matches() -> None:
    body = b'{"id": "evt_1"}'
    ts = int(time.time())
    sig = _stripe_sign(body, "whsec_test", ts)
    assert verify_hmac(body, sig, "whsec_test") is True


def test_verify_hmac_stripe_style_rejects_replay_outside_window() -> None:
    body = b'{"id": "evt_1"}'
    old_ts = int(time.time()) - 3600  # 1h ago
    sig = _stripe_sign(body, "whsec_test", old_ts)
    # max_age_seconds=300 (default) — 1h > 5min, must reject.
    assert verify_hmac(body, sig, "whsec_test") is False


def test_verify_hmac_stripe_style_accepts_replay_when_window_disabled() -> None:
    """``max_age_seconds=0`` disables the replay check."""
    body = b'{"id": "evt_1"}'
    old_ts = int(time.time()) - 3600
    sig = _stripe_sign(body, "whsec_test", old_ts)
    assert verify_hmac(body, sig, "whsec_test", max_age_seconds=0) is True


def test_verify_hmac_stripe_style_rejects_non_integer_timestamp() -> None:
    body = b"x"
    # Sign with the right secret but plant a non-integer timestamp.
    # The signature won't validate against the same payload, so this
    # rejects on the digest path rather than the parse path — but the
    # important thing is "no crash".
    digest = hmac.new(b"k", b"abc.x", hashlib.sha256).hexdigest()
    sig = f"t=abc,v1={digest}"
    assert verify_hmac(body, sig, "k") is False


def test_verify_hmac_uses_compare_digest(monkeypatch: pytest.MonkeyPatch) -> None:
    """Constant-time compare goes through ``hmac.compare_digest`` —
    verify the stdlib call happens. The actual constant-time guarantee
    is the stdlib's; we just pin that we didn't accidentally swap in
    ``==``."""
    import sys

    # ``from parbaked.webhook import webhook`` in the package __init__
    # makes ``parbaked.webhook`` resolve to the decorator function at
    # the package-attribute level. Grab the module from sys.modules.
    webhook_module = sys.modules["parbaked.webhook"]

    called: list[tuple[str, str]] = []
    real = hmac.compare_digest

    def spy(a, b):  # noqa: ANN001
        called.append((a, b))
        return real(a, b)

    monkeypatch.setattr(webhook_module.hmac, "compare_digest", spy)
    body = b"payload"
    sig = _github_sign(body, "s")
    assert verify_hmac(body, sig, "s") is True
    assert len(called) == 1


# ---- verify_hmac: separate-header timestamp (Twilio-style) ----


def test_verify_hmac_separate_timestamp_header_enforces_replay_window() -> None:
    """When the timestamp arrives in its own header (Twilio shape), the
    replay-window check still fires — the signature itself is over the
    body alone, but the timestamp is checked against the wall clock."""
    body = b"hello"
    sig = _github_sign(body, "k")  # signature is over body only
    old_ts = str(int(time.time()) - 3600)
    assert (
        verify_hmac(
            body, sig, "k", timestamp_header_value=old_ts, max_age_seconds=300
        )
        is False
    )


# ---- decorator: 401 / 200 paths ----


def _build_app_with_route(handler) -> TestClient:
    app = FastAPI()
    router = APIRouter()
    router.add_api_route("/wh", handler, methods=["POST"])
    app.include_router(router)
    return TestClient(app)


def test_decorator_returns_401_on_missing_signature_header(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("WH_SECRET", "s")

    @webhook(secret_env="WH_SECRET", signature_header="X-Sig")
    async def handler(request: Request):
        return {"ok": True}

    client = _build_app_with_route(handler)
    r = client.post("/wh", content=b"body")
    assert r.status_code == 401
    assert r.json() == {"detail": "invalid signature"}


def test_decorator_returns_401_on_invalid_signature(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("WH_SECRET", "s")

    @webhook(secret_env="WH_SECRET", signature_header="X-Sig")
    async def handler(request: Request):
        return {"ok": True}

    client = _build_app_with_route(handler)
    r = client.post("/wh", content=b"body", headers={"X-Sig": "sha256=deadbeef"})
    assert r.status_code == 401


def test_decorator_returns_200_on_valid_signature(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("WH_SECRET", "supersecret")
    body = b'{"zen": "Practicality beats purity."}'

    @webhook(secret_env="WH_SECRET", signature_header="X-Hub-Signature-256")
    async def handler(request: Request):
        payload = await request.json()
        return {"received": payload["zen"]}

    client = _build_app_with_route(handler)
    sig = _github_sign(body, "supersecret")
    r = client.post(
        "/wh", content=body, headers={"X-Hub-Signature-256": sig}
    )
    assert r.status_code == 200, r.text
    assert r.json() == {"received": "Practicality beats purity."}


def test_decorator_works_with_sync_handler(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The decorator wraps a sync handler too — runs it in a thread so
    blocking work doesn't stall the event loop."""
    monkeypatch.setenv("WH_SECRET", "s")
    body = b"ping"

    @webhook(secret_env="WH_SECRET", signature_header="X-Sig")
    def handler(request: Request):
        return {"ok": True}

    client = _build_app_with_route(handler)
    sig = _github_sign(body, "s")
    r = client.post("/wh", content=body, headers={"X-Sig": sig})
    assert r.status_code == 200
    assert r.json() == {"ok": True}


def test_decorator_boot_raises_when_secret_env_unset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A missing env var at decoration time crashes boot — better than
    a silent 401 on every request."""
    monkeypatch.delenv("DOES_NOT_EXIST_WH", raising=False)
    with pytest.raises(RuntimeError, match="DOES_NOT_EXIST_WH"):

        @webhook(secret_env="DOES_NOT_EXIST_WH", signature_header="X-Sig")
        async def handler(request: Request):
            return {"ok": True}


def test_decorator_boot_raises_when_secret_env_is_empty_string(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#273 Devin: an env var SET to an empty string passes the
    "is the key present" check but fails the per-request `if not secret`
    check — silent 401 on every request, the exact failure mode the
    boot-time crash is supposed to prevent. Reject empty strings up
    front."""
    monkeypatch.setenv("EMPTY_WH_SECRET", "")
    with pytest.raises(RuntimeError, match="EMPTY_WH_SECRET"):

        @webhook(secret_env="EMPTY_WH_SECRET", signature_header="X-Sig")
        async def handler(request: Request):
            return {"ok": True}


def test_decorator_raises_on_handler_without_request_param(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The decorator needs the Request to read body+headers. A handler
    that doesn't accept one is broken."""
    monkeypatch.setenv("WH_SECRET", "s")

    @webhook(secret_env="WH_SECRET", signature_header="X-Sig")
    async def handler():  # no Request param at all
        return {"ok": True}

    app = FastAPI()
    router = APIRouter()
    router.add_api_route("/wh", handler, methods=["POST"])
    app.include_router(router)
    client = TestClient(app, raise_server_exceptions=False)
    sig_body = b"x"
    sig = _github_sign(sig_body, "s")
    r = client.post("/wh", content=sig_body, headers={"X-Sig": sig})
    # FastAPI wraps the RuntimeError as a 500.
    assert r.status_code == 500


# ---- Stripe-style end-to-end through the decorator ----


def test_decorator_handles_stripe_style_header(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("STRIPE_SECRET", "whsec_test")
    body = b'{"id": "evt_1"}'
    ts = int(time.time())

    @webhook(
        secret_env="STRIPE_SECRET",
        signature_header="Stripe-Signature",
    )
    async def handler(request: Request):
        return {"ok": True}

    client = _build_app_with_route(handler)
    sig = _stripe_sign(body, "whsec_test", ts)
    r = client.post(
        "/wh", content=body, headers={"Stripe-Signature": sig}
    )
    assert r.status_code == 200, r.text


def test_decorator_rejects_replayed_stripe_signature(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The default replay window is 300s. A signature from an hour ago
    must 401 even though the digest itself is valid."""
    monkeypatch.setenv("STRIPE_SECRET", "whsec_test")
    body = b'{"id": "evt_1"}'
    old_ts = int(time.time()) - 3600

    @webhook(
        secret_env="STRIPE_SECRET",
        signature_header="Stripe-Signature",
    )
    async def handler(request: Request):
        return {"ok": True}

    client = _build_app_with_route(handler)
    sig = _stripe_sign(body, "whsec_test", old_ts)
    r = client.post(
        "/wh", content=body, headers={"Stripe-Signature": sig}
    )
    assert r.status_code == 401


# ---- env-var teardown safety ----


def test_secret_env_re_read_on_each_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If the env var is unset between boot and request — pathological,
    but possible — we still 401 cleanly rather than crashing."""
    monkeypatch.setenv("MAYBE_SECRET", "s")

    @webhook(secret_env="MAYBE_SECRET", signature_header="X-Sig")
    async def handler(request: Request):
        return {"ok": True}

    monkeypatch.delenv("MAYBE_SECRET", raising=False)
    client = _build_app_with_route(handler)
    r = client.post(
        "/wh",
        content=b"x",
        headers={"X-Sig": _github_sign(b"x", "s")},
    )
    assert r.status_code == 401


def test_verify_hmac_config_attached_to_wrapper(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``__parbaked_webhook__`` exposes the decorator config for tests
    + future tooling."""
    monkeypatch.setenv("WH_SECRET", "s")

    @webhook(
        secret_env="WH_SECRET",
        signature_header="X-Hub-Signature-256",
        max_age_seconds=60,
    )
    async def handler(request: Request):
        return {"ok": True}

    cfg = handler.__parbaked_webhook__
    assert cfg.secret_env == "WH_SECRET"
    assert cfg.signature_header == "X-Hub-Signature-256"
    assert cfg.max_age_seconds == 60


def test_webhook_top_level_reexport() -> None:
    """``from parbaked import webhook, verify_hmac`` is the documented
    import path — pin it."""
    import parbaked

    assert "webhook" in parbaked.__all__
    assert "verify_hmac" in parbaked.__all__
    assert parbaked.webhook is webhook
    assert parbaked.verify_hmac is verify_hmac


# ---- #3a (a31 LOWs): algo-tag validation in named-algo headers ----


def test_verify_hmac_rejects_wrong_algo_tag_with_right_hex() -> None:
    """#3a (a31 LOWs) — a header like ``md5=<sha256_hex>`` must NOT
    validate under a sha256-configured decorator. Pre-fix,
    ``_parse_signature_header`` did ``value.partition("=")`` and only
    validated the RHS hex against the configured digestmod; the algo
    name was discarded, so a sender shipping a sha256 digest tagged
    ``md5=`` would be accepted as if the decorator's expected sha256
    matched. The fix validates the algo-tag name when present."""
    body = b"hello"
    digest = hmac.new(b"k", body, hashlib.sha256).hexdigest()
    # Right hex (sha256), wrong tag name.
    sig = f"md5={digest}"
    assert verify_hmac(body, sig, "k", algorithm="sha256") is False


def test_verify_hmac_accepts_bare_hex_with_no_algo_tag() -> None:
    """The docstring tolerates bare-hex (some providers ship the
    signature without a prefix). The #3a fix MUST NOT regress that
    path — when there's no ``algo=`` prefix there's nothing to
    validate against, so the hex-only compare stays the source of
    truth."""
    body = b"twilio-style"
    digest = hmac.new(b"k", body, hashlib.sha256).hexdigest()
    # Bare hex — no algo= prefix.
    assert verify_hmac(body, digest, "k", algorithm="sha256") is True


def test_verify_hmac_accepts_matching_algo_tag() -> None:
    """Sanity: a correctly-tagged ``sha256=<sha256_hex>`` still
    validates. Would catch a regression where the algo-tag check fired
    on the happy path."""
    body = b"happy"
    digest = hmac.new(b"k", body, hashlib.sha256).hexdigest()
    sig = f"sha256={digest}"
    assert verify_hmac(body, sig, "k", algorithm="sha256") is True


def test_verify_hmac_stripe_rejects_wrong_named_algo() -> None:
    """Stripe-style headers can carry ``sha256=<hex>`` as a key (the
    bare ``sha256`` alternate alongside ``v1``). If the sender mis-
    labels the algo (``md5=<sha256_hex>``), the algo-tag validation
    in the comma-list branch must also reject."""
    body = b"stripe-ish"
    ts = str(int(time.time()))
    digest = hmac.new(b"k", f"{ts}.".encode() + body, hashlib.sha256).hexdigest()
    # Use a wrong key name — must not be picked up as a valid sig.
    sig = f"t={ts},md5={digest}"
    assert verify_hmac(body, sig, "k", algorithm="sha256") is False


def test_verify_hmac_stripe_v1_still_treated_as_sha256() -> None:
    """Stripe documents ``v1=`` as their sha256-bound signature key.
    The #3a fix preserves the alias — ``v1=<sha256_hex>`` against a
    sha256-configured decorator must keep validating, otherwise we'd
    break the Stripe wire format the existing tests already pin."""
    body = b"stripe"
    ts = str(int(time.time()))
    digest = hmac.new(b"k", f"{ts}.".encode() + body, hashlib.sha256).hexdigest()
    sig = f"t={ts},v1={digest}"
    assert verify_hmac(body, sig, "k", algorithm="sha256") is True


@pytest.mark.usefixtures("hermetic_parbaked_env")
@pytest.mark.parametrize(
    ("algorithm", "signature_format", "status"),
    [
        ("sha256", "md5={digest}", 401),
        ("sha256", "sha256={digest}", 200),
        ("sha256", "SHA256={digest}", 200),
        ("sha256", "{digest}", 200),
        ("sha256", "t={ts},v1={digest}", 200),
        ("sha256", "", 401),
        ("sha512", "sha512={digest}", 200),
        ("sha512", "sha256={digest}", 401),
        ("sha512", "t={ts},v1={digest}", 401),
    ],
)
def test_decorator_binds_signature_tag_to_configured_algorithm(
    monkeypatch: pytest.MonkeyPatch, algorithm: str, signature_format: str, status: int
) -> None:
    secret = "webhook-test-secret"
    monkeypatch.setenv("WH_SECRET", secret)
    body = b"payload"
    ts = int(time.time())
    signed_body = f"{ts}.".encode() + body if "{ts}" in signature_format else body
    digest = hmac.new(secret.encode(), signed_body, algorithm).hexdigest()
    signature = signature_format.format(ts=ts, digest=digest)

    @webhook(secret_env="WH_SECRET", signature_header="X-Sig", algorithm=algorithm)
    async def handler(request: Request) -> dict[str, bool]:
        return {"ok": True}

    response = _build_app_with_route(handler).post(
        "/wh", content=body, headers={"X-Sig": signature}
    )
    assert response.status_code == status
    assert response.json() == ({"ok": True} if status == 200 else {"detail": "invalid signature"})


# ---- #900: empty algo-tag (=<hex>) sibling of #3a ----


def test_verify_hmac_rejects_empty_algo_tag_with_right_hex() -> None:
    """#900 (sibling of #3a) — a header of shape ``=<hex>`` has an
    empty algo-tag with a bare hex on the RHS. The presence of ``=``
    signalled a named-algo shape, so we MUST NOT fall through to the
    bare-hex path and silently accept the hex against the configured
    digestmod under no algo binding. Pre-fix, the GitHub-style branch
    only validated the algo-tag when it was non-empty (``and algo_tag``
    clause), so an empty tag was discarded and the hex was trusted
    blind. Defense-in-depth: an attacker still needs the secret, but
    the empty-key shape should be refused by the parser."""
    body = b"hello"
    digest = hmac.new(b"k", body, hashlib.sha256).hexdigest()
    # Empty tag, correct hex: must NOT validate even though the hex
    # would round-trip under a bare-hex parse.
    sig = f"={digest}"
    assert verify_hmac(body, sig, "k", algorithm="sha256") is False


def test_verify_hmac_rejects_bare_equals_sign() -> None:
    """#900 boundary case: a header consisting only of ``=`` has both
    an empty algo-tag and an empty hex. Already rejected pre-fix via
    the ``sig or None`` path returning ``None`` from the parser, but
    pin the behaviour so the new empty-algo-tag guard doesn't
    accidentally change the result."""
    assert verify_hmac(b"x", "=", "k", algorithm="sha256") is False


def test_verify_hmac_stripe_rejects_empty_key_part() -> None:
    """#900 sibling site — the Stripe-style comma-list branch parses
    each ``key=value`` part the same way; an empty key like
    ``t=<ts>,=<hex>`` MUST NOT be picked up as a signature. The
    existing ``v1``/``sha256`` allowlist already excludes this
    implicitly, but the explicit guard pins the invariant so a future
    allowlist expansion (e.g. adding a third algo) can't silently
    regress empty-key acceptance."""
    body = b"stripe-ish"
    ts = str(int(time.time()))
    digest = hmac.new(b"k", f"{ts}.".encode() + body, hashlib.sha256).hexdigest()
    # Empty key part instead of v1=/sha256=.
    sig = f"t={ts},={digest}"
    assert verify_hmac(body, sig, "k", algorithm="sha256") is False
