"""Pin the contract in ``docs/data-format-guarantees.md`` (#61).

The page is parbaked's stability commitment. These tests fail if any of
the documented formats drifts — preventing the contract from becoming
fiction without anyone noticing.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import jwt
import pytest

from parbaked import ParbakedConfig
from parbaked.auth.jwt import InvalidTokenError, create_jwt, decode_jwt
from parbaked.auth.passwords import hash_password, verify_password

DOC = Path(__file__).parent.parent / "docs" / "data-format-guarantees.md"
REPO_ROOT = Path(__file__).parent.parent
SRC = REPO_ROOT / "src" / "parbaked"


def test_doc_page_exists() -> None:
    assert DOC.exists(), "docs/data-format-guarantees.md must be present"


@pytest.mark.parametrize(
    "doc_path",
    [
        "docs/data-format-guarantees.md",
        "AGENTS.md",
        "README.md",
        "src/parbaked/eject.py",
        "src/parbaked/auth/tokens.py",
    ],
)
@pytest.mark.parametrize("stale_token", ["admin-invite", "admin_invite"])
def test_no_stale_admin_invite_references(doc_path: str, stale_token: str) -> None:
    """The admin-invite/claim flow was retired in #130 (PR #180).

    No live doc or code surface should still mention ``admin-invite`` or
    ``admin_invite`` — neither as an audience string, an email-subjects
    key, nor a CLI command. Catches the regression from #207.
    """
    body = (REPO_ROOT / doc_path).read_text()
    assert stale_token not in body, (
        f"{doc_path} still references {stale_token!r}; admin-invite was retired in #130"
    )


def test_doc_page_covers_required_sections() -> None:
    body = DOC.read_text()
    for heading in (
        "## Password hashes",
        "## Session tokens",
        "## Users table",
        "## Audit events",
        "## Schema version",
        "## Versioning policy",
    ):
        assert heading in body, f"missing section: {heading}"


def test_agents_md_documents_starter_replacement_contract() -> None:
    """AGENTS.md must spell out the frontend contract the starter ``web/index.html``
    satisfies invisibly (#316) — replacing the starter without knowing those
    contracts silently breaks credential autofill, accessibility, CSP, and 422
    error rendering (the fairshare regression that prompted the issue).

    Pins the section heading + the load-bearing contract names so the next agent
    that edits AGENTS.md can't quietly delete pieces of the list without the
    test going red.
    """
    body = (REPO_ROOT / "AGENTS.md").read_text()
    assert "## Replacing the starter — what you take on" in body, (
        "AGENTS.md is missing the starter-replacement contract section (#316)"
    )
    # Each contract the section enumerates — keep this list in sync with the
    # bolded lead-in of every paragraph under the heading.
    for contract in (
        "CSP nonce",
        "Label-for pairing",
        "autocomplete=",
        "FastAPI 422 `detail`",
        "JWT storage",
        "ARIA tablist",
        "/auth/forgot-password",
        "Pending / signed-in / anon",
    ):
        assert contract in body, (
            f"AGENTS.md 'Replacing the starter' section is missing the {contract!r} contract (#316)"
        )


def test_agents_md_documents_interim_v141_workarounds() -> None:
    """AGENTS.md must carry the v1.4.0 → v1.4.1 interim-guidance block
    for the one remaining agent-DX paper-cut whose proper fix is still
    deferred (TESTER finding #14 from the a29 Phase 4B sweep):


    - **#14** — sibling-relative imports inside ``routes/`` fail at
      boot (route files load under the internal ``parbaked_routes.*``
      namespace via ``importlib.util.spec_from_file_location``, so
      ``from ..models import X`` raises ``attempted relative import
      beyond top-level package``). v1.4.1 (#874) reclassifies the
      absolute-imports rule as a **permanent convention** rather
      than a workaround: the constraint is a CPython relative-import
      rule, not a parbaked-removable paper-cut. The scaffold's
      ``routes/_example.py`` now demonstrates the pattern; the rule
      also appears as a permanent line under "Wiring a route".

    TESTER finding **#13** (no public ``require_admin`` FastAPI
    dependency) was the second paper-cut documented in this block but
    has been resolved in v1.4.1 by issue #873: ``parbaked.require_admin``
    is now the canonical public surface. The corresponding workaround
    paragraph has been retired from AGENTS.md and this assertion no
    longer covers it.

    The remaining workaround was empirically verified against the
    v1.4.0a30 wheel before this test was added. Pin the block against
    accidental deletion — without these instructions in AGENTS.md, new
    users between v1.4.0 and v1.4.1 hit footguns we already know about.
    Retires entirely when v1.4.1 ships the relative-import fix as well.
    """
    body = (REPO_ROOT / "AGENTS.md").read_text()
    assert "Interim guidance — workarounds until v1.4.1" in body, (
        "AGENTS.md is missing the interim-guidance subsection heading (TESTER finding #14)"
    )
    # #13 superseded: AGENTS.md must point at the public ``require_admin``
    # helper, not the bare ``verify_admin_session_token`` workaround.
    assert "require_admin" in body, (
        "AGENTS.md must document the public `require_admin` FastAPI dependency (resolves #13)"
    )
    # #14: name the absolute-vs-relative imports distinction.
    assert "absolute imports" in body, (
        "AGENTS.md interim-guidance block must mention "
        "`absolute imports` (#14 workaround — routes/ sibling imports)"
    )
    # #14 post-#874: pin the permanent-convention reclassification so
    # the block can't silently regress back to "workaround until v1.4.1"
    # for the routes-imports paragraph. The #874 marker + "permanent
    # convention" wording together make the contract auditable.
    assert "permanent convention as of v1.4.1, #874" in body, (
        "AGENTS.md interim-guidance #14 paragraph must mark the "
        "absolute-imports rule as a permanent convention (post-#874), "
        "not a workaround scheduled to retire"
    )
    # #874 also re-emphasises the absolute-imports rule under the
    # main "Wiring a route" section so the convention is visible
    # without needing to scroll into the interim-guidance subsection.
    assert "Imports inside route files: use absolute imports" in body, (
        "AGENTS.md must surface the absolute-imports rule as a "
        "permanent bullet under 'Wiring a route' (#874), not only "
        "inside the interim-guidance subsection"
    )


def test_agents_md_documents_route_wiring_polish() -> None:
    """AGENTS.md's route-wiring section must carry the two #875 polish
    one-liners surfaced by TESTER's a30/a31/a32 Phase 4B sweeps:

    - **Hyphenated-path rejection.** ``tool_add_route('/foo-bar')`` and
      ``parbaked add-route '/foo-bar'`` both reject the hyphen because
      route files autoload via Python module imports and route names
      must therefore be valid Python identifiers (lowercase letters,
      digits, underscores; no hyphens, no dots, no leading digit).
      Without this note, agents drift toward URL-slug-style hyphenated
      paths and hit the 422 with no in-AGENTS.md context.
    - **``@ratelimit("5/minute")`` decorator + semantics.** Per a32
      TESTER's slowapi-semantics clarification, ``"5/minute"`` means
      *up to 5 requests in the minute window, the 6th gets 429*. Pin
      both the decorator one-liner AND the semantics wording so future
      copy edits don't drift the spec ("5 per minute", "5/min cap",
      etc. are slowapi-shaped strings with the same window semantics
      — keep the wording on the documented form).
    """
    body = (REPO_ROOT / "AGENTS.md").read_text()
    # Hyphenated-path: pin the example + the convention statement.
    assert "tool_add_route('/foo-bar')" in body, (
        "AGENTS.md route-wiring section must show the hyphenated-path "
        "rejection example `tool_add_route('/foo-bar')` (#875)"
    )
    assert "valid Python identifiers" in body, (
        "AGENTS.md route-wiring section must state the convention — "
        "route names must be `valid Python identifiers` (#875)"
    )
    # @ratelimit: pin the decorator one-liner + the slowapi semantics
    # wording so future edits don't drift "5/minute" away from
    # "up to 5 requests in the minute window".
    assert '@ratelimit("5/minute")' in body, (
        "AGENTS.md route-wiring section must show the "
        '`@ratelimit("5/minute")` decorator one-liner (#875)'
    )
    assert "up to 5 requests in the minute window" in body, (
        "AGENTS.md must pin the slowapi semantics wording — "
        "`up to 5 requests in the minute window` (#875, a32 TESTER)"
    )
    assert "the 6th gets 429" in body, (
        "AGENTS.md must pin the slowapi semantics wording — `the 6th gets 429` (#875, a32 TESTER)"
    )


def test_password_hash_matches_documented_format() -> None:
    """The docs commit to bcrypt 2b at cost 12. If we ever silently
    switch implementations (argon2, scrypt, different cost), this
    regression fires."""
    h = hash_password("correct horse battery staple")
    # bcrypt 2b prefix, cost 12, then $ + 22-char salt + 31-char hash = 53 chars total
    assert re.match(r"^\$2b\$12\$[A-Za-z0-9./]{53}$", h), (
        f"bcrypt hash format drifted from $2b$12$...: {h}"
    )
    # And round-trips.
    assert verify_password("correct horse battery staple", h) is True


def test_session_jwt_matches_documented_claims() -> None:
    """Docs commit to RFC 7519 JWT, HS256, with ``sub``/``iat``/``exp``/``iss``
    claims. Decode-without-verification against a fresh token to pin
    that promise — including the *negative* commitment that no other
    claims (email, name, audience, …) ride along (#198, #537)."""
    config = ParbakedConfig(jwt_secret="x" * 32, app_name="My App")
    from uuid import uuid4

    user_id = uuid4()
    token = create_jwt(user_id=user_id, config=config)

    # Decode without verification first so we can inspect the raw claims.
    payload = jwt.decode(token, options={"verify_signature": False})
    # The claim set is EXACTLY what the docs promise — nothing more.
    assert set(payload.keys()) == {"sub", "iat", "exp", "iss"}, (
        f"session JWT claim set drifted from docs/data-format-guarantees.md: "
        f"{sorted(payload.keys())}"
    )
    # sub is the UUID string (docs commitment).
    assert payload["sub"] == str(user_id)
    # iss is the per-deployment binding (docs commitment, #537).
    assert payload["iss"] == "parbaked:My App"

    # Verified decode via parbaked's own helper roundtrips.
    decoded = decode_jwt(token, config)
    assert decoded["sub"] == str(user_id)


def test_decode_jwt_rejects_none_algorithm() -> None:
    """The classic JWT "algorithm confusion" attack: an attacker forges a
    token with ``alg: none`` and an empty signature. ``decode_jwt`` is now
    pinned to HS256, so such a token MUST be rejected — even though it
    decodes cleanly when ``algorithms=["none"]`` is asked for. Pins the
    fix for the footgun the configurable ``jwt_algorithm`` knob enabled."""
    config = ParbakedConfig(jwt_secret="x" * 32)
    # PyJWT requires ``algorithm="none"`` and an explicit empty key to mint
    # an unsigned token. This is the attacker's forgery.
    forged = jwt.encode({"sub": "attacker"}, "", algorithm="none")
    with pytest.raises(InvalidTokenError):
        decode_jwt(forged, config)


def test_doc_page_references_canonical_specs() -> None:
    """The page should point readers at the canonical sources so they
    can verify compatibility without trusting parbaked's word."""
    body = DOC.read_text()
    # RFC 7519 (JWT) link present so adopters can sanity-check the
    # token structure independently.
    assert "RFC 7519" in body or "rfc7519" in body.lower()
    # bcrypt reference (OWASP cheat sheet or the spec) present.
    assert "bcrypt" in body.lower()


@pytest.mark.parametrize(
    "expected_event",
    [
        "signup",
        "verify",
        "verify.fail",
        "login.success",
        "login.fail",
        "approve",
        "reject",
        "password_reset.request",
        "password_reset.fail",
        "password_reset.success",
        "admin.login.success",
        "admin.login.fail",
        "admin.logout",
        "admin.signin.request",
        "admin.signin.success",
        "admin.signin.fail",
    ],
)
def test_doc_lists_documented_audit_events(expected_event: str) -> None:
    """If we add a new audit event we want to remember to document it
    on the guarantees page so consumers can rely on it. This test
    fails if the page falls out of sync with the events the codebase
    actually emits."""
    body = DOC.read_text()
    assert expected_event in body, f"audit event '{expected_event}' not documented"


# ----- audit-event parity (#175) -----------------------------------------
#
# The parametrized test above pins specific event names, but it only fails
# loudly in one direction (a documented event vanishing from the codebase
# would only be caught by re-running individual emission tests, and an
# undocumented new event slips through entirely). The two-way parity check
# below closes that gap so the doc and the source can't drift independently.

_EVENTS_LINE_RE = re.compile(r"^- \*\*Events emitted:\*\*\s*(.+)$", re.MULTILINE)
_BACKTICKED_RE = re.compile(r"`([a-zA-Z0-9_.]+)`")


def _documented_audit_events() -> set[str]:
    """Pull the canonical list off the ``- **Events emitted:**`` line.

    Scoped to that single line (not the whole "Audit events" section)
    because the section also backticks field names like ``event`` /
    ``user_id`` / ``log_format`` / ``json`` that aren't event names.
    Anything that needs to live on this line is, by definition, the
    contract.
    """
    body = DOC.read_text()
    match = _EVENTS_LINE_RE.search(body)
    assert match, (
        "Could not find '- **Events emitted:**' line in "
        "docs/data-format-guarantees.md — the parity test relies on it"
    )
    return set(_BACKTICKED_RE.findall(match.group(1)))


def _emitted_audit_events() -> set[str]:
    """Walk ``src/parbaked/`` and return every literal first-arg string
    passed to ``log_event(...)``.

    Uses AST so it's resilient to whitespace/multiline formatting (most
    of the codebase wraps these calls across several lines). Only string
    literals are collected: f-strings or dynamic event names would slip
    through silently — currently parbaked doesn't have any, but if that
    changes the limitation should be revisited (see ``Edge cases`` in
    issue #175).
    """
    names: set[str] = set()
    for py_file in SRC.rglob("*.py"):
        # ``src/`` is the source of truth for emission. Tests / examples /
        # docs explicitly excluded (they may mention event names without
        # emitting them).
        tree = ast.parse(py_file.read_text(), filename=str(py_file))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "log_event"
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)
            ):
                names.add(node.args[0].value)
    return names


def test_documented_audit_events_match_emitted_events() -> None:
    """Strict two-way parity between the doc's event list and the
    ``log_event(...)`` call sites in source (#175).

    Fails with a clear diff in either direction:
    - ``Events emitted but undocumented`` — new event added to source
      without updating the stability contract on the doc page.
    - ``Events documented but never emitted`` — doc lists an event that
      no source call site actually fires (typo, deleted feature, etc.).

    Catches the class of drift filed as #157 and #175. The test
    ``test_doc_lists_documented_audit_events`` above remains for clarity
    on which exact names are part of the contract.
    """
    documented = _documented_audit_events()
    emitted = _emitted_audit_events()

    missing_from_doc = emitted - documented
    invented_by_doc = documented - emitted

    assert not missing_from_doc, (
        "Audit events emitted by source but not documented in "
        f"docs/data-format-guarantees.md: {sorted(missing_from_doc)}. "
        "Add them to the '- **Events emitted:**' line."
    )
    assert not invented_by_doc, (
        "Audit events documented in docs/data-format-guarantees.md but "
        f"never emitted by source: {sorted(invented_by_doc)}. "
        "Either emit them via log_event(...) or remove from the doc."
    )


def test_doc_documents_password_change_intent() -> None:
    """#571: there's no authenticated ``POST /auth/me/password`` endpoint;
    password changes go exclusively through forgot-password → reset-token.
    The data-format-guarantees doc must spell out that this is a deliberate
    choice (not a missing feature) — agents reading the source for a
    "change password" entry point should land on the docs explanation
    instead of trying to implement it themselves.
    """
    body = DOC.read_text()
    assert "Password change flow" in body, (
        "data-format-guarantees.md missing the '### Password change flow' section (#571)"
    )
    # Pin the two load-bearing words so the rationale can't be silently
    # rewritten into a "TODO add this endpoint" stub.
    assert "/auth/forgot-password" in body
    assert "/auth/me/password" in body
    assert "CSRF" in body


def test_agents_md_pins_admin_api_envelope() -> None:
    body = (REPO_ROOT / "AGENTS.md").read_text()
    section = body.split("### Admin JSON+Bearer API", 1)[1].split("\n## ", 1)[0]
    for fragment in (
        "published in `/openapi.json`",
        "{ok, users, next_cursor}",
        "{ok, user}",
        "{ok, user, fired_hooks}",
        "{ok, email, token_issued, valid_for_hours}",
        "{ok, jti, email, invite_url, expires_at}",
        "{ok, jti, email, revoked}",
        "204 No Content",
        "ratelimit_admin_login",
        "ratelimit_admin_reset",
    ):
        assert fragment in section
    for code in (400, 401, 403, 404, 409, 422, 429):
        assert f"`{code}`" in section


def test_agents_md_catalogue_lists_all_email_templates() -> None:
    """#575: the transactional email catalogue in AGENTS.md must list all
    eight templates parbaked actually renders. Pre-fix the catalogue was
    just the ``[email.subjects]`` toml block, which only enumerated six —
    the two email-change templates (#275) weren't listed anywhere as
    "transactional emails parbaked sends."
    """
    body = (REPO_ROOT / "AGENTS.md").read_text()
    assert "Transactional email catalogue" in body
    for template_key in (
        "user_verify",
        "admin_approval_request",
        "user_approved",
        "user_rejected",
        "password_reset",
        "admin_signin",
        "email_change_verify",
        "email_changed_notice",
    ):
        assert f"`{template_key}`" in body, (
            f"AGENTS.md email catalogue missing template `{template_key}` (#575)"
        )


def test_register_docstring_warns_about_thread_kill_asymmetry() -> None:
    """#563: ``@register(timeout=N)`` users need to know Python threads
    can't be killed mid-execution. The job row is marked failed when
    the timeout fires, but the underlying function keeps running until
    it returns — side effects can land *after* the failure mark. The
    docstring is the only surface where users learn this; pin the text
    so a future cleanup doesn't strip it.
    """
    from parbaked.queue import register

    # Newlines in the docstring break naïve substring matches — normalise
    # whitespace first so the test pins meaning, not formatting.
    doc = " ".join((register.__doc__ or "").lower().split())
    assert "cannot be killed" in doc
    assert "idempotent" in doc
    assert "side effects" in doc or "side-effect" in doc


def test_doc_lists_users_table_columns_we_actually_ship() -> None:
    """Every column on the User model must appear in the docs schema
    table. Catches the case where we add a column and forget to
    document it (breaking the eject promise)."""
    from parbaked.auth.models import User

    body = DOC.read_text()
    documented_columns = body  # simple substring check below
    for field_name in User.model_fields:
        # ``model_fields`` includes SQLModel relationships too; SchemaVersion
        # and computed fields don't apply here.
        if field_name in {"email_verified"}:  # @property, not a column
            continue
        assert f"`{field_name}`" in documented_columns, (
            f"users.{field_name} column not documented in data-format-guarantees.md"
        )


# ----------------------- eject scope clarification (#812 + #972) -----------


def test_readme_documents_v15_eject_runtime_lift_scope_split() -> None:
    """README.md must spell out the v1.4.x-vs-v1.5.0 scope split for the
    escape-hatch promise so readers don't infer runtime independence
    that isn't there yet (#812 PM ruling 2026-06-02).

    Today's archive is portable for data + consumer code + deploy
    files; the standalone-runtime lift (generated ``main.py`` +
    de-parbaked ``pyproject.toml``) is tracked in #972 for v1.5.0.
    Without this pin the README could regress to the pre-clarification
    "no lobster trap" framing that overstated runtime portability.
    """
    body = (REPO_ROOT / "README.md").read_text()
    # The v1.5 / #972 runtime-lift roadmap reference must be present.
    assert "#972" in body, "README.md must reference #972 for the v1.5 runtime lift"
    assert "v1.5" in body
    # The honest framing of what's NOT yet portable must name the
    # parbaked-runtime CMD that the export still boots from.
    assert "uvicorn parbaked.runtime:create_app" in body, (
        "README.md must surface the current `uvicorn parbaked.runtime:create_app` "
        "CMD so readers know runtime portability is a v1.5.0 milestone (#812 + #972)"
    )


def test_agents_md_documents_v15_eject_runtime_lift_scope_split() -> None:
    """AGENTS.md off-boarding section must carry the v1.4.x-vs-v1.5.0
    scope split (#812 PM ruling 2026-06-02).

    Pin both the heading and the load-bearing #972 + version markers
    so a future docs refactor can't quietly collapse this back into
    the pre-clarification framing.
    """
    body = (REPO_ROOT / "AGENTS.md").read_text()
    assert 'What "no lobster trap" means in v1.4.x' in body, (
        "AGENTS.md off-boarding section must carry the scope-split heading (#812)"
    )
    assert "#972" in body, "AGENTS.md must reference #972 for the v1.5 runtime lift"
    assert "v1.5.0" in body
    # The current Dockerfile CMD that still imports parbaked must be
    # named so the runtime-coupling-today claim is verifiable.
    assert "uvicorn parbaked.runtime:create_app" in body
    # The portable-today list must enumerate the three half-promises
    # (data / consumer code / deploy files) so a future trim can't drop
    # one silently.
    assert "Portable today" in body
    # The consumer-code copy is the load-bearing fact (post-prior #812
    # fix); pin the symbol names so the AGENTS.md sub-list can't drift.
    for symbol in ("hooks.py", "models.py", "routes/", "web/", "pyproject.toml"):
        assert symbol in body
