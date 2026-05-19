"""The starter ``web/index.html`` pending-state copy must not leak
dev-server jargon or admin paths to end users.

Both leaks were live on the v1.3.0a2 deployment of ``notepad`` during
the v1.3 dogfood pass — a real fly URL telling users to "check the
dev server output" and pointing them at ``/auth/admin``. This pins
the corrected copy so future template tweaks don't regress.
"""

from __future__ import annotations

import re
from html.parser import HTMLParser
from pathlib import Path

from typer.testing import CliRunner

from parbaked.cli.main import app as cli_app

runner = CliRunner()


def _scaffold(tmp_path: Path) -> str:
    """Scaffold a starter project and return ``web/index.html`` contents."""
    result = runner.invoke(
        cli_app, ["new", "myapp", "--parent", str(tmp_path), "--no-install"]
    )
    assert result.exit_code == 0, result.output
    return (tmp_path / "myapp" / "web" / "index.html").read_text()


def test_pending_state_copy_has_no_dev_jargon(tmp_path: Path) -> None:
    result = runner.invoke(
        cli_app, ["new", "myapp", "--parent", str(tmp_path), "--no-install"]
    )
    assert result.exit_code == 0, result.output
    body = (tmp_path / "myapp" / "web" / "index.html").read_text()

    # The id="pending" block is the user-facing post-signup message.
    # Extract just that block so we don't false-positive on unrelated
    # template content (e.g. an admin link inside <script>).
    start = body.index('id="pending"')
    end = body.index("</div>", start)
    pending = body[start:end]

    assert "dev server" not in pending.lower(), pending
    assert "verify link" not in pending.lower(), pending
    assert "/auth/admin" not in pending, pending
    # Positive: we say something meaningful instead.
    assert "pending approval" in pending.lower(), pending


def test_starter_html_has_autocomplete_hints(tmp_path: Path) -> None:
    """Each form input must carry the standard ``autocomplete=`` hint so
    1Password / Bitwarden / Apple Keychain and the browser's own
    "save password?" prompt fire reliably (#225).

    Without these hints password managers silently miss the signup save
    prompt and don't auto-fill on login — a paper cut that makes the
    starter feel broken even though every API contract is fine.
    """
    result = runner.invoke(
        cli_app, ["new", "myapp", "--parent", str(tmp_path), "--no-install"]
    )
    assert result.exit_code == 0, result.output
    body = (tmp_path / "myapp" / "web" / "index.html").read_text()

    # Slice out each form block so we can assert the right hint lands on
    # the right field — a stray `autocomplete="email"` somewhere in the
    # document shouldn't satisfy the "signup email" assertion.
    def _form(form_id: str) -> str:
        start = body.index(f'id="{form_id}"')
        end = body.index("</form>", start)
        return body[start:end]

    signup = _form("signup-form")
    # Name field — "name" is the standard token.
    assert 'autocomplete="name"' in signup, signup
    # Email + new-password are the two that password managers absolutely
    # need to offer "save this credential?".
    assert 'autocomplete="email"' in signup, signup
    assert 'autocomplete="new-password"' in signup, signup

    login = _form("login-form")
    # Login email uses ``autocomplete="username"`` per the WHATWG spec —
    # even when the field is type="email" — because password managers
    # key off "username" to bind it to the password field.
    assert 'autocomplete="username"' in login, login
    assert 'autocomplete="current-password"' in login, login


def test_starter_html_includes_forgot_password_link(tmp_path: Path) -> None:
    """A vibe-coder who forgets their password needs a recovery affordance
    in the starter UI. parbaked's auth router already exposes
    ``POST /auth/forgot-password`` — the HTML must surface it (#171).
    """
    result = runner.invoke(
        cli_app, ["new", "myapp", "--parent", str(tmp_path), "--no-install"]
    )
    assert result.exit_code == 0, result.output
    body = (tmp_path / "myapp" / "web" / "index.html").read_text()

    # Visible "Forgot password?" affordance somewhere in the document.
    lower = body.lower()
    assert "forgot password" in lower, body

    # And it has to actually wire up the endpoint, not just say the words.
    # Either a form action or a fetch() call hitting /auth/forgot-password.
    assert "/auth/forgot-password" in body, body


def test_starter_html_has_jwt_localstorage_note(tmp_path: Path) -> None:
    """The starter stores the session JWT in ``localStorage`` for vanilla-JS
    simplicity — but that's XSS-stealable. The HTML must document the
    trade-off so a vibe-coder making higher-stakes choices later has
    informed consent (#171).
    """
    result = runner.invoke(
        cli_app, ["new", "myapp", "--parent", str(tmp_path), "--no-install"]
    )
    assert result.exit_code == 0, result.output
    body = (tmp_path / "myapp" / "web" / "index.html").read_text()

    lower = body.lower()
    # One of these terms must appear so the warning isn't a vague aside.
    assert "xss-stealable" in lower or "httponly" in lower, body


def test_pending_screen_has_refresh_and_back_affordances(tmp_path: Path) -> None:
    """The ``#pending`` block used to be a dead-end: no way forward, no
    way back, only a browser reload to escape — and a reload dumps the
    user back at the signup form, not login (#296). Pin the two
    affordances that fix the dead-end:

      1. A "Refresh status" button that re-invokes the existing
         ``refresh()`` path so a user approved out-of-band lands on
         ``#me`` without a reload.
      2. A "Back to sign in" link that transitions to ``#anon`` with
         the login tab active — the escape hatch for a stale tab that
         landed here by mistake.
    """
    body = _scaffold(tmp_path)

    # Slice the pending block.
    start = body.index('id="pending"')
    end = body.index("</div>", start)
    pending = body[start:end]

    # Refresh button must exist with a stable id so the JS can wire to it.
    assert re.search(r'<button[^>]*id="pending-refresh"', pending), pending
    # And a "Back to sign in" anchor — must look like a link (anchor), not
    # a button, per #296's framing as a navigation affordance.
    assert re.search(r'<a[^>]*id="pending-back"', pending), pending
    # Surface copy: both affordances must be discoverable to a user, not
    # just stable selectors.
    assert "Refresh status" in pending, pending
    assert "Back to sign in" in pending, pending

    # And the JS must wire click handlers for both. Match either single-
    # or double-quoted IDs for robustness.
    assert re.search(
        r"pending-refresh['\"]\)\.addEventListener\(['\"]click['\"]", body
    ), body
    assert re.search(
        r"pending-back['\"]\)\.addEventListener\(['\"]click['\"]", body
    ), body


def test_me_view_is_not_placeholder(tmp_path: Path) -> None:
    """The signed-in ``#me`` view used to read as a literal "edit this
    file" placeholder — the climax of a 5-step onboarding flow was a
    message telling the user to leave the app (#295). Pin that the
    dashboard now renders the user's identity (name + email + signed-in
    timestamp) as the primary content, with the framework-handoff prose
    demoted to a subordinate footer note.
    """
    body = _scaffold(tmp_path)

    # Slice out just the #me block.
    start = body.index('id="me"')
    end = body.index("</div>", start)
    me = body[start:end]

    # User identity surfaces — name, email, and a signed-in-since
    # timestamp render as the main content, all wired to /auth/me.
    assert "me-name" in me, me
    assert "me-email" in me, me
    assert "me-since" in me, me

    # The framework-handoff prose still ships (we don't want to drop the
    # hint entirely), but it lives inside a <small> tag — visually
    # subordinate — rather than as the only paragraph in the block.
    assert "edit" in me.lower(), me
    assert "<small>" in me and "web/index.html" in me, me

    # And the JS must populate the timestamp on refresh — otherwise the
    # placeholder ellipsis stays. toLocaleString() is the canonical call.
    assert "me-since" in body
    assert "toLocaleString" in body, body


def test_logout_button_has_secondary_class(tmp_path: Path) -> None:
    """The logout button must be styled as a secondary action, not a
    primary CTA (#297).

    The pre-#297 starter rendered logout with the same solid-black fill
    as Sign in / Create account / Send reset link — making it the
    visually dominant action on the signed-in dashboard where it should
    be tertiary. Pin both the class wiring on the element AND the
    presence of a matching CSS rule so a future refactor that drops
    either one fails loudly rather than silently regressing.
    """
    body = _scaffold(tmp_path)

    # The logout button must carry the secondary class.
    assert re.search(
        r'<button[^>]*id="logout"[^>]*class="[^"]*\bsecondary\b',
        body,
    ) or re.search(
        r'<button[^>]*class="[^"]*\bsecondary\b[^"]*"[^>]*id="logout"',
        body,
    ), body

    # And the CSS rule must actually exist — without it the class is a
    # no-op and the button still renders as a primary CTA.
    assert "button.secondary" in body, body
    # The visual contract is "not solid-black fill": transparent or
    # similar low-weight background. Pin the keyword so a future restyle
    # can't accidentally re-apply background:#111 to .secondary.
    assert re.search(r"button\.secondary\s*{[^}]*background:\s*transparent", body), body


def test_starter_html_no_stale_todo_marker(tmp_path: Path) -> None:
    """The JWT-in-localStorage advisory used to carry a ``(TODO: replace
    with the follow-up issue ...)`` bracketed marker pointing at #171,
    which has since been closed. The TODO promised a successor issue that
    was never filed (#298). Drop the marker but keep the security note
    itself — a future re-introduction of a dangling TODO would re-raise
    the same problem.
    """
    body = _scaffold(tmp_path)

    # The security note must survive.
    lower = body.lower()
    assert "xss-stealable" in lower or "httponly" in lower, body
    # The bracketed TODO marker must be gone — both the literal "TODO:" /
    # "TODO " token next to the security note and any link back to the
    # closed parent #171. Matching just "TODO" is too coarse (could appear
    # legitimately in some future comment), so anchor on the historical
    # phrasing.
    assert "TODO: replace with the follow-up issue" not in body, body
    assert "issues/171" not in body, body


def test_signup_pending_copy_branches_on_email_sent(tmp_path: Path) -> None:
    """Post-signup copy must branch on ``SignupResponse.email_sent`` (#88).

    In no-email mode the server returns ``email_sent: false`` because no
    verification email actually went out. The pre-#241 starter shipped
    a single "check your inbox" message in both modes — a bald-faced lie
    for hobbyist deployments that never wired up Resend. Pin the
    conditional so future template tweaks don't silently regress.
    """
    body = _scaffold(tmp_path)

    # The JS must mention ``email_sent`` in a conditional context — i.e.
    # both the inbox-branch copy AND the admin-approval-branch copy are
    # present, and the response field name is what selects between them.
    assert "email_sent" in body, body
    assert "Check your inbox" in body, body
    assert "awaiting admin approval" in body, body


def test_forgot_password_copy_branches_on_email_enabled(tmp_path: Path) -> None:
    """Forgot-password success copy must branch on the response's
    ``email_enabled`` flag (#74).

    Email-mode users see "we've sent you a reset link"; no-email-mode
    users see "contact your admin". Both keep the anti-enumeration "if
    your account exists" framing so we never confirm an address.
    """
    body = _scaffold(tmp_path)

    assert "email_enabled" in body, body
    # Anti-enumeration framing appears in both branches.
    assert body.lower().count("if your account exists") >= 2, body
    # Email-mode branch.
    assert "sent you a reset link" in body, body
    # No-email-mode branch — copy must point the user at the admin
    # (out-of-band channel) but must NOT leak the CLI command name
    # (developer-facing, not end-user copy).
    assert "contact your admin" in body, body
    assert "parbaked users" not in body, body


class _LabelInputCollector(HTMLParser):
    """Walk the starter HTML to harvest every ``<input>`` ``id`` and
    every ``<label for=>`` target so we can verify the pairing.

    We use the stdlib HTMLParser instead of a regex so the test can't be
    fooled by attribute order or whitespace quirks in a future template.
    """

    def __init__(self) -> None:
        super().__init__()
        self.input_ids: list[str] = []
        self.label_fors: set[str] = set()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        d = {k: v for k, v in attrs}
        if tag == "input":
            input_id = d.get("id")
            input_type = d.get("type", "text")
            # Skip hidden inputs — those carry no visible label.
            if input_id and input_type != "hidden":
                self.input_ids.append(input_id)
        elif tag == "label":
            target = d.get("for")
            if target:
                self.label_fors.add(target)


def test_starter_html_every_input_has_matching_label_for(tmp_path: Path) -> None:
    """Every visible ``<input>`` with an ``id`` must have a sibling
    ``<label for="…">`` pointing at it (#241).

    Tapping a label should focus its input — that's a baseline mobile /
    a11y expectation. Implicit (wrapping) association breaks in some
    assistive-tech stacks, so the explicit ``for=`` is the only safe
    bet. There are five visible inputs today: signup (name, email,
    password), login (email, password), and forgot-password (email).
    """
    body = _scaffold(tmp_path)

    collector = _LabelInputCollector()
    collector.feed(body)

    # Sanity: we found the inputs we expect. If the starter ever drops
    # one of these we want a loud failure rather than a vacuously-true
    # "all inputs have labels (because there are none)" pass.
    assert len(collector.input_ids) >= 5, collector.input_ids

    missing = [i for i in collector.input_ids if i not in collector.label_fors]
    assert not missing, (
        f"Inputs without a matching <label for=>: {missing}. "
        f"Found label fors: {sorted(collector.label_fors)}"
    )


def test_starter_html_no_orphan_label_for_attrs(tmp_path: Path) -> None:
    """A ``<label for="…">`` whose target doesn't exist focuses nothing —
    a silent typo regression we want surfaced.
    """
    body = _scaffold(tmp_path)

    collector = _LabelInputCollector()
    collector.feed(body)

    input_ids = set(collector.input_ids)
    orphans = [t for t in collector.label_fors if t not in input_ids]
    # Allow at most none — every label-for target must resolve.
    assert not orphans, (
        f"<label for=> attrs with no matching input id: {orphans}. "
        f"Input ids: {sorted(input_ids)}"
    )


def test_forgot_password_affordance_uses_endpoint(tmp_path: Path) -> None:
    """Belt-and-braces: the response shape we just pinned is only useful
    if the JS actually hits the right endpoint. Existing #171 test
    asserts the URL string is present; this one re-asserts it next to
    the ``email_enabled`` assertion so a future refactor that drops the
    fetch can't silently break the mode-aware copy.
    """
    body = _scaffold(tmp_path)
    # /auth/forgot-password is the endpoint; email_enabled is the field.
    assert re.search(r"fetch\(['\"]/auth/forgot-password['\"]", body), body


class _AuthLayoutCollector(HTMLParser):
    """Walk the starter HTML to harvest the auth tablist + tabpanels so we
    can pin the login-first layout (#293).

    Tracks every element with ``role="tab"`` / ``role="tabpanel"`` /
    ``role="tablist"`` and remembers their ``aria-selected`` /
    ``aria-hidden`` / ``id`` so the test assertions can speak in
    accessibility-tree terms rather than DOM-order or selector terms.
    """

    def __init__(self) -> None:
        super().__init__()
        self.tablists: list[dict[str, str]] = []
        self.tabs: list[dict[str, str]] = []
        self.tabpanels: list[dict[str, str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        d = {k: (v or "") for k, v in attrs}
        role = d.get("role")
        if role == "tablist":
            self.tablists.append(d)
        elif role == "tab":
            self.tabs.append(d)
        elif role == "tabpanel":
            self.tabpanels.append(d)


def test_starter_html_uses_login_first_tablist(tmp_path: Path) -> None:
    """The starter must show login first with a sign-up toggle (#293).

    Before this issue the starter stacked both forms vertically with an
    ``<hr>`` between them — readable but it screamed "2010 forum".
    Switching to a tablist gives us a single, scan-friendly auth surface
    where the most common return action (log in) is one click, signup
    is one click away, and screen readers get a proper tab pattern.
    """
    body = _scaffold(tmp_path)

    collector = _AuthLayoutCollector()
    collector.feed(body)

    # Exactly one tablist, with both tabs and both tabpanels inside it.
    assert len(collector.tablists) == 1, collector.tablists
    tab_ids = {t.get("id") for t in collector.tabs}
    assert tab_ids == {"tab-login", "tab-signup"}, tab_ids
    panel_ids = {p.get("id") for p in collector.tabpanels}
    assert panel_ids == {"panel-login", "panel-signup"}, panel_ids


def test_starter_html_defaults_to_login_panel(tmp_path: Path) -> None:
    """Login must be the visible default; signup must start hidden (#293).

    The persona here is a returning user, not a fresh visitor. Every
    modern app (Gmail, Notion, Linear, GitHub) defaults to the login
    panel because that's the more common arrival action. parbaked's
    starter should match.
    """
    body = _scaffold(tmp_path)

    collector = _AuthLayoutCollector()
    collector.feed(body)

    tabs = {t["id"]: t for t in collector.tabs}
    panels = {p["id"]: p for p in collector.tabpanels}

    # Login tab is selected; signup tab is not.
    assert tabs["tab-login"].get("aria-selected") == "true", tabs["tab-login"]
    assert tabs["tab-signup"].get("aria-selected") == "false", tabs["tab-signup"]

    # Login panel is exposed to AT; signup panel is hidden. We accept
    # both "missing" and "false" on the login panel since either keeps
    # it in the accessibility tree.
    login_hidden = panels["panel-login"].get("aria-hidden", "false")
    assert login_hidden != "true", panels["panel-login"]
    assert panels["panel-signup"].get("aria-hidden") == "true", panels["panel-signup"]


def test_starter_html_drops_stacked_hr_between_auth_forms(tmp_path: Path) -> None:
    """The pre-#293 starter had an ``<hr>`` between the stacked signup +
    login forms — a literal horizontal rule that announced "this layout
    is two forms glued together". With the tablist that separator is
    gone. Pin it so a future template doesn't quietly reintroduce
    the stacked layout.
    """
    body = _scaffold(tmp_path)

    # Slice out just the #anon block so we don't false-positive on a
    # decorative <hr> elsewhere in the document (e.g. inside #me).
    start = body.index('id="anon"')
    # Anchor on the next sibling block's HTML comment marker so we
    # capture both `<section role="tabpanel">` blocks — the prior
    # ``</div>\n\n`` anchor matched the INNER tablist `</div>` and
    # vacuously sliced only the header, missing the panels where a
    # regression <hr> would actually appear (#293 Devin).
    end = body.index("</div>\n\n<!-- Pending", start)
    anon = body[start:end]
    assert "<hr" not in anon, anon


def test_starter_html_signup_tab_swaps_panels(tmp_path: Path) -> None:
    """The toggle is the whole point of #293 — clicking Sign up must swap
    which panel is visible. We can't run the JS in a unit test, so
    instead pin the two contracts that make the swap work:

      1. Both tabs have ``aria-controls`` pointing at the right panel.
      2. The inline script wires a click handler on each tab.

    If a future refactor drops either, the toggle silently breaks.
    """
    body = _scaffold(tmp_path)

    collector = _AuthLayoutCollector()
    collector.feed(body)

    tabs = {t["id"]: t for t in collector.tabs}
    assert tabs["tab-login"].get("aria-controls") == "panel-login", tabs["tab-login"]
    assert tabs["tab-signup"].get("aria-controls") == "panel-signup", tabs["tab-signup"]

    # Click handlers — match either single- or double-quoted IDs to keep
    # the assertion robust to minor refactors.
    assert re.search(
        r"tab-login['\"]\)\.addEventListener\(['\"]click['\"]", body
    ), body
    assert re.search(
        r"tab-signup['\"]\)\.addEventListener\(['\"]click['\"]", body
    ), body


def test_starter_html_preserves_csp_nonce(tmp_path: Path) -> None:
    """The CSP-nonce placeholder on the inline ``<script>`` must survive
    the layout refactor (#262). Without it the browser refuses to
    execute the script and the entire starter goes dark.
    """
    body = _scaffold(tmp_path)
    assert '<script nonce="{{__CSP_NONCE__}}">' in body, body


def test_starter_html_forms_still_post_to_correct_endpoints(tmp_path: Path) -> None:
    """The layout move must not have rewired any auth endpoint URLs.

    These three endpoints are the entire anonymous surface — signup,
    login, forgot-password. If a refactor lands on a typo, the starter
    looks correct but no auth flow works.
    """
    body = _scaffold(tmp_path)

    assert re.search(r"fetch\(['\"]/auth/signup['\"]", body), body
    assert re.search(r"fetch\(['\"]/auth/login['\"]", body), body
    assert re.search(r"fetch\(['\"]/auth/forgot-password['\"]", body), body


def test_starter_html_normalises_array_shaped_detail(tmp_path: Path) -> None:
    """FastAPI 422s return ``detail`` as an array of error objects, not a
    string. The starter must normalise that shape before assigning it to
    ``textContent`` — otherwise the inline error reads the literal
    "[object Object]" (#303).

    We can't run the JS in a unit test, so we pin the contract three ways:

      1. A ``formatDetail`` helper exists in the inline script.
      2. It branches on ``Array.isArray`` (the 422 case).
      3. It pulls ``.msg`` off each entry — that's the human-readable
         pydantic field. Without this the join would still produce
         "[object Object];[object Object]" for a multi-error body.
    """
    body = _scaffold(tmp_path)

    # The helper itself must be declared so both error handlers can call it.
    assert "formatDetail" in body, body
    assert "Array.isArray" in body, body
    # The map() must reach for `.msg` on each pydantic error entry — that's
    # the field that carries the human copy ("value is not a valid email
    # address: ..."). Match either `.msg` property access or `['msg']` /
    # `["msg"]` index access so a future refactor that swaps style still
    # passes.
    assert re.search(r"\.msg|\[['\"]msg['\"]\]", body), body


def test_starter_html_signup_handler_uses_format_detail(tmp_path: Path) -> None:
    """The signup handler is the one that actually trips on #303 — an
    invalid email hits FastAPI's 422 path and the array-shaped detail
    falls straight into ``textContent``. Pin that the signup catch
    branch routes through ``formatDetail`` rather than assigning the
    raw response detail.
    """
    body = _scaffold(tmp_path)

    # Slice the signup submit handler so we don't false-positive on a
    # formatDetail call elsewhere in the script. Anchor on the fetch URL
    # we just pinned in the previous test and walk to the next handler.
    start = body.index("/auth/signup")
    end = body.index("/auth/login", start)
    signup_handler = body[start:end]
    assert "formatDetail" in signup_handler, signup_handler
    # And the raw `.detail` shouldn't be assigned straight to textContent —
    # if it were, the formatDetail call above would be dead code.
    assert "= (await r.json()).detail" not in signup_handler, signup_handler


def test_starter_html_login_handler_uses_format_detail(tmp_path: Path) -> None:
    """The login handler shares the same shape mistake — a 422 on a
    malformed login body would render "[object Object]" too. Pin that
    its !r.ok branch also routes through ``formatDetail`` (#303).
    """
    body = _scaffold(tmp_path)

    start = body.index("/auth/login")
    # The forgot-password handler is the next /auth/ fetch — walk to it.
    end = body.index("/auth/forgot-password", start)
    login_handler = body[start:end]
    assert "formatDetail" in login_handler, login_handler
    assert "= (await r.json()).detail" not in login_handler, login_handler
