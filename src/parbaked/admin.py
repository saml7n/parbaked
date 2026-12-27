"""Admin dashboard router.

Two sign-in paths, picked per-mode (no hybrids) — see #130:

- **Email mode** (``config.email_enabled``): the login form asks for an
  email. Submitting a matching ``admin_email`` sends a short-lived
  magic-link to that inbox. Clicking the link verifies the token, sets
  the session cookie, and redirects to ``/auth/admin``.
- **No-email mode** (the legacy default): the login form asks for the
  shared ``admin_password`` printed in the boot banner. Submitting the
  right value sets the session cookie directly.

Either way the cookie gates ``/auth/admin`` (the pending / active /
rejected dashboard) and the ``approve`` / ``reject`` action endpoints.
The session lives in an HttpOnly, SameSite=Lax cookie with a 12-hour
lifetime.

Break-glass when the admin inbox is unreachable: shell into the
deployment and run ``parbaked admin signin``. The CLI prints a one-time
signed URL using the local JWT secret — shell access IS the recovery
path, there is no shadow password.
"""

from __future__ import annotations

import logging
import math
import os
import random as _random
import secrets as _secrets
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from html import escape
from pathlib import Path
from urllib.parse import quote, urlencode
from uuid import UUID

from fastapi import APIRouter, Cookie, Depends, Form, HTTPException, Query, Request, status
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response
from slowapi import Limiter
from sqlalchemy import text
from sqlmodel import Session, select

from parbaked._clientip import client_ip
from parbaked._form_css import _FORM_CSS
from parbaked._time import as_utc
from parbaked.auth.models import User, UserStatus
from parbaked.auth.tokens import (
    InvalidAdminSession,
    InvalidAdminSigninToken,
    create_admin_session_token,
    verify_admin_session_token,
    verify_admin_signin_token,
)
from parbaked.config import ParbakedConfig
from parbaked.email.base import EmailTransport
from parbaked.email.templates import Templates
from parbaked.hooks import Hooks
from parbaked.logging import log_event
from parbaked.maintenance import MaintenanceMode, MaintenanceOptions
from parbaked.operations.admin import admin_signin_request
from parbaked.operations.users import ApproveOutcome, approve_user, is_erased_user, reject_user
from parbaked.realtime import close_realtime_owner

logger = logging.getLogger(__name__)

_COOKIE_NAME = "parbaked_admin_session"
_CSRF_COOKIE = "parbaked_admin_csrf"
_COOKIE_TTL_HOURS = 12


# Defense-in-depth (#692, same family as #653 / #665): the
# ``/auth/admin/signin/{token}`` bad-token bounce used to render a
# distinct title ("parbaked admin · sign in") and a full login form
# with a fresh CSRF cookie — visibly different from the opaque
# ``_err_page`` body that /auth/verify, /auth/approve, /auth/reject
# now return on the equivalent failure. An attacker probing the
# admin-signin surface could tell apart "token shape parsed but
# rejected" vs "wrong endpoint entirely" by the response title alone.
# Collapse every InvalidAdminSigninToken branch to one byte-identical
# opaque 400 page; audit logs still differentiate via the
# ``admin.signin.fail`` ``detail`` field.
_ADMIN_SIGNIN_OPAQUE_BODY = """\
<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Link invalid or expired</title>
<style>
  body { font-family: system-ui, -apple-system, sans-serif;
          background: #f6f7f9; color: #111; margin: 0; padding: 0;
          min-height: 100vh; display: flex; align-items: center;
          justify-content: center; line-height: 1.5; }
  .card { background: white; padding: 32px; border-radius: 8px;
           border: 1px solid #e5e7eb; max-width: 24rem; width: 100%;
           box-sizing: border-box; }
  h1 { font-size: 1.5rem; margin: 0 0 0.5rem 0; }
  p  { margin: 0; color: #555; }
  .ok    { color: #166534; }
  .nope  { color: #b00; }
</style>
</head>
<body>
  <div class="card">
    <h1 class="nope">Link invalid or expired</h1>
    <p>Sign-in link has already been used or is invalid.</p>
  </div>
</body>
</html>
"""


_ADMIN_NO_STORE_HEADERS = {
    "Cache-Control": "no-store",
    "Pragma": "no-cache",
}


def _admin_html_response(content: str, *, status_code: int = 200) -> HTMLResponse:
    return HTMLResponse(
        content,
        status_code=status_code,
        headers=_ADMIN_NO_STORE_HEADERS,
    )


def _admin_signin_opaque_page() -> HTMLResponse:
    """Byte-identical opaque 400 for every admin-signin bad-token branch.

    Mirrors :func:`parbaked.auth.router._decision_opaque_page` from #665
    and the verify-page collapse from #653 — same shell, same ``.nope``
    visual, distinct copy from the decision/verify pages so a sweep of
    the admin tree can't accidentally re-fork bodies across surfaces.
    """
    return HTMLResponse(
        _ADMIN_SIGNIN_OPAQUE_BODY,
        status_code=status.HTTP_400_BAD_REQUEST,
    )


# Persistent revocation set for admin session JWTs (#200, persisted in
# #424). Backed by the ``_parbaked_admin_revocations`` SQLite table
# (see :class:`parbaked.auth.models.AdminRevocation`); each row maps a
# ``jti`` → token ``exp`` (unix seconds).
#
# Why persist: parbaked is a single-instance kernel by design (see
# AGENTS.md + the production-safety check in app.py that warns on
# WEB_CONCURRENCY > 1), but the kernel restarts — deploys, machine
# cycles, OS reboots. Pre-#424 the revocation set lived in module
# memory, so a captured cookie became valid again after restart for
# the remainder of its 12-hour TTL. Mirroring the
# ``_parbaked_admin_signin_nonce`` precedent makes the contract
# "logout invalidates the session" hold across restarts too.
#
# Growth is bounded by logout-rate × max TTL: at one logout per minute
# and a 12-hour TTL ceiling that's ~720 rows — sub-millisecond PK
# lookups on SQLite. Pruning on every check keeps it tighter.


def _prune_expired_revocations(session: Session, *, now: float | None = None) -> None:
    """Drop rows whose token would have already expired anyway.

    Called from :func:`_is_revoked` on every admin request so the table
    stays bounded by the *current* live-token population, not the
    cumulative all-time logout count. The DELETE is cheap on a tiny
    PK-indexed table (<100 rows in any realistic deploy).
    """
    cutoff = now if now is not None else time.time()
    session.exec(
        text("DELETE FROM _parbaked_admin_revocations WHERE exp <= :now").bindparams(now=cutoff)
    )
    session.commit()


def _revoke_jti(session: Session, jti: str, exp_unix: float) -> None:
    """Mark a JWT ``jti`` as revoked until its ``exp`` is reached.

    Uses ``INSERT OR REPLACE`` so a re-logout of the same cookie (or a
    racing duplicate request) is idempotent rather than raising on the
    PK collision.
    """
    session.exec(
        text(
            "INSERT OR REPLACE INTO _parbaked_admin_revocations (jti, exp) VALUES (:jti, :exp)"
        ).bindparams(jti=jti, exp=float(exp_unix))
    )
    session.commit()


def _is_revoked(session: Session, jti: str, *, now: float | None = None) -> bool:
    """Return True if ``jti`` is in the live revocation set.

    Prunes expired rows on ~1% of calls (#541). Pre-#541 the prune
    fired on every admin auth check, issuing a write-locking DELETE on
    SQLite for every read-only request. Probabilistic GC keeps the
    table bounded over time without contending for the write lock on
    every request. Correctness holds because the JWT's own ``exp``
    check has already rejected an expired cookie before we read its
    ``jti`` here, so an un-pruned but expired revocation row cannot
    cause a live token to read back as revoked — by the time the
    matching ``jti`` could show up in this query, the cookie carrying
    it has already been rejected upstream.
    """
    if _random.random() < 0.01:
        _prune_expired_revocations(session, now=now)
    row = session.exec(
        text("SELECT 1 FROM _parbaked_admin_revocations WHERE jti = :jti").bindparams(jti=jti)
    ).first()
    return row is not None


def _mint_csrf() -> str:
    """Fresh CSRF token. 32 random bytes is overkill on purpose."""
    return _secrets.token_urlsafe(32)


_ADMIN_BUTTON_CSS = """\
  button {{ font: inherit; padding: 0.35rem 0.75rem; border-radius: 4px; border: 1px solid #ccc;
           background: white; cursor: pointer; margin-left: 0.5rem; }}
"""


_DASHBOARD_HTML = (
    """\
<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>parbaked admin · {app_name}</title>
<style>
  :root {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; }}
  body {{ max-width: 64rem; margin: 2rem auto; padding: 0 1.5rem; color: #111; }}
  h1 {{ font-size: 1.4rem; margin-bottom: 0.25rem; }}
  .sub {{ color: #666; font-size: 0.875rem; margin-bottom: 2rem; }}
  h2 {{ font-size: 1.05rem; margin-top: 2rem; color: #333; }}
  table {{ width: 100%; border-collapse: collapse; font-size: 0.9rem; }}
  th, td {{ text-align: left; padding: 0.5rem 0.75rem; border-bottom: 1px solid #eee; }}
  th {{ font-weight: 600; color: #555; background: #fafafa; }}
  td.actions {{ text-align: right; }}
"""
    + _ADMIN_BUTTON_CSS
    + """
  button.approve {{ background: #15803d; color: white; border-color: #15803d; }}
  button.reject {{ background: #b91c1c; color: white; border-color: #b91c1c; }}
  .empty {{ color: #888; font-style: italic; padding: 0.5rem 0.75rem; }}
  .badge {{ font-size: 0.7rem; padding: 0.1rem 0.5rem; border-radius: 999px;
           background: #eee; color: #666; text-transform: uppercase; letter-spacing: 0.04em; }}
  .badge.pending {{ background: #fef3c7; color: #92400e; }}
  .badge.active  {{ background: #dcfce7; color: #166534; }}
  .badge.rejected {{ background: #fee2e2; color: #991b1b; }}
  .signout-form {{ display: inline; }}
  .signout-button {{ background: none; border: 0; padding: 0; margin: 0;
           color: #2563eb; cursor: pointer; font-size: inherit;
           text-decoration: underline; }}
  nav.admin-nav {{ margin: 0.25rem 0 1.25rem; font-size: 0.875rem; }}
  nav.admin-nav a {{ margin-right: 1rem; color: #2563eb; text-decoration: none; }}
  nav.admin-nav a.active {{ color: #111; font-weight: 600; text-decoration: underline; }}
</style>
</head>
<body>
  <h1>parbaked admin</h1>
  <div class="sub">{app_name} · {pending_summary} ·
    <form method="post" action="{logout_action}" class="signout-form">
      <input type="hidden" name="_csrf" value="{csrf}">
      <button type="submit" class="signout-button">Sign out</button>
    </form>
  </div>
  <nav class="admin-nav">
    <a class="active" href="{users_href}">Users</a>
    <a href="{jobs_href}">Jobs</a>
    <a href="{backups_href}">Backups</a>
  </nav>

  <form method="post" action="{maintenance_action}">
    <input type="hidden" name="_csrf" value="{csrf}">
    <label for="maintenance-mode">Maintenance mode: <strong>{maintenance_mode}</strong></label>
    <select id="maintenance-mode" name="mode">
      {maintenance_options}
    </select>
    <button type="submit">Update</button>
  </form>

  <h2>Pending</h2>
  {pending_table}

  <h2>Active</h2>
  {active_table}

  <h2>Rejected</h2>
  {rejected_table}
</body>
</html>
"""
)


_LOGIN_FORM_HTML = (
    """\
<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>parbaked admin · sign in</title>
<style>
"""
    + _FORM_CSS
    + """
</style>
</head>
<body>
  <form method="post" action="{action}" class="card">
    <h1>parbaked admin</h1>
    <p class="sub">{sub}</p>
    {message_html}
    <input type="hidden" name="_csrf" value="{csrf}">
    <label for="{field_id}">{field_label}</label>
    <input id="{field_id}" name="{field_name}" type="{field_type}" autofocus required{field_extra}>
    <button type="submit">{submit_label}</button>
  </form>
</body>
</html>
"""
)


def _render_password_login_form(action_url: str, csrf: str, error: str | None = None) -> str:
    """No-email mode: form asks for the shared admin password."""
    message_html = f'<p class="err">{escape(error)}</p>' if error else ""
    return _LOGIN_FORM_HTML.format(
        action=escape(action_url, quote=True),
        csrf=escape(csrf, quote=True),
        sub="Sign in to manage signups.",
        message_html=message_html,
        field_id="password",
        field_name="password",
        field_label="Admin password",
        field_type="password",
        field_extra="",
        submit_label="Sign in",
    )


def _render_email_login_form(
    action_url: str,
    csrf: str,
    *,
    error: str | None = None,
    info: str | None = None,
) -> str:
    """Email mode: form asks for the admin email; on submit a magic link
    is mailed if the address matches ``config.admin_email``."""
    if error:
        message_html = f'<p class="err">{escape(error)}</p>'
    elif info:
        message_html = f'<p class="ok">{escape(info)}</p>'
    else:
        message_html = ""
    return _LOGIN_FORM_HTML.format(
        action=escape(action_url, quote=True),
        csrf=escape(csrf, quote=True),
        sub="Enter your admin email — we'll send a one-time sign-in link.",
        message_html=message_html,
        field_id="email",
        field_name="email",
        field_label="Your admin email",
        field_type="email",
        field_extra=' inputmode="email" autocomplete="email"',
        submit_label="Email me a sign-in link",
    )


def _render_action_row(
    user: User,
    prefix: str,
    csrf: str,
    *,
    when: str,
    actions: list[tuple[str, str, str]],
) -> str:
    """Render a dashboard row with one or more action-form buttons.

    ``actions`` is a list of ``(path_suffix, button_class, button_label)``
    tuples — each tuple becomes one ``<form>`` posting to
    ``<prefix>/<user.id>/<path_suffix>``. ``when`` is the pre-formatted
    timestamp cell (callers pick the right field — ``created_at`` for
    pending, ``approved_at`` for active, ``revoked_at`` for rejected; see
    #220).

    Escaping: ``user.name`` and ``user.email`` are user-controlled at
    signup so they must be HTML-escaped; ``prefix`` and ``csrf`` come
    from parbaked but are escaped defensively. ``user.id`` is a UUID
    (safe alphabet) and the action triple is hard-coded by the caller.
    """
    safe_prefix = escape(prefix, quote=True)
    safe_csrf = escape(csrf, quote=True)
    forms = "\n          ".join(
        f'<form method="post" action="{safe_prefix}/{user.id}/{path}" style="display: inline">\n'
        f'            <input type="hidden" name="_csrf" value="{safe_csrf}">\n'
        f'            <button class="{cls}" type="submit">{label}</button>\n'
        f"          </form>"
        for path, cls, label in actions
    )
    return f"""\
      <tr>
        <td>{escape(user.name)}</td>
        <td>{escape(user.email)}</td>
        <td>{when}</td>
        <td class="actions">
          {forms}
        </td>
      </tr>"""


def _table(rows: list[str], headers: list[str]) -> str:
    if not rows:
        return '<p class="empty">None</p>'
    header_row = "".join(f"<th>{h}</th>" for h in headers)
    body = "\n".join(rows)
    return f"<table><thead><tr>{header_row}</tr></thead><tbody>\n{body}\n</tbody></table>"


# ----- jobs dashboard (#446) ----------------------------------------
#
# Display-only renderer for ``/auth/admin/jobs``. Lives at module level
# (not inside ``build_admin_router``) so the helpers are unit-testable
# without spinning a FastAPI app. The route handler in the router is
# the thin shim that pulls Query parameters + the DB session and
# delegates here.
#
# Per the spec (#446) and the task note:
#
# - Status filter chips: ``all`` (default) | ``pending`` | ``running``
#   | ``done`` | ``failed`` | ``cancelled``. The unknown / empty value
#   falls back to ``all`` rather than 4xx — operators bookmarking the
#   page shouldn't get a hard error if a future status name doesn't
#   exist anymore.
# - Pagination: ``?page=N`` with 50 rows per page (offset paging is
#   fine at the scale of one SQLite instance; cursor paging would be
#   over-engineering for a queue that's pruned via ``jobs purge``).
# - Per-row View details disclosure (``<details>``): the full
#   ``args_json`` + ``last_error``.

_JOBS_DASHBOARD_HTML = (
    """\
<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>parbaked admin · jobs · {app_name}</title>
<style>
  :root {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; }}
  body {{ max-width: 72rem; margin: 2rem auto; padding: 0 1.5rem; color: #111; }}
  h1 {{ font-size: 1.4rem; margin-bottom: 0.25rem; }}
  .sub {{ color: #666; font-size: 0.875rem; margin-bottom: 1rem; }}
  nav.admin-nav {{ margin-bottom: 1rem; font-size: 0.875rem; }}
  nav.admin-nav a {{ margin-right: 1rem; color: #2563eb; text-decoration: none; }}
  nav.admin-nav a.active {{ color: #111; font-weight: 600; text-decoration: underline; }}
  .filters {{ display: flex; gap: 0.5rem; flex-wrap: wrap; align-items: center;
              margin-bottom: 1rem; }}
  .chip {{ font-size: 0.8rem; padding: 0.2rem 0.65rem; border-radius: 999px;
          background: #f3f4f6; color: #374151; text-decoration: none; border: 1px solid #e5e7eb; }}
  .chip.active {{ background: #111; color: #fff; border-color: #111; }}
  .health-strip {{ display: flex; flex-wrap: wrap; align-items: center; gap: 0.5rem 0.75rem;
                   padding: 0.55rem 0.85rem; margin-bottom: 1rem; border-radius: 6px;
                   background: #f9fafb; border: 1px solid #e5e7eb;
                   font-size: 0.84rem; color: #374151; }}
  .health-strip a {{ color: #111; text-decoration: none; font-weight: 500; }}
  .health-strip a:hover {{ color: #2563eb; text-decoration: underline; }}
  .health-strip .sep {{ color: #9ca3af; }}
  .heartbeat {{ display: inline-flex; align-items: center; gap: 0.35rem; font-weight: 500;
                padding: 0.15rem 0.55rem; border-radius: 999px; font-size: 0.8rem; }}
  .heartbeat-ok {{ background: #dcfce7; color: #166534; }}
  .heartbeat-warn {{ background: #fef3c7; color: #92400e; }}
  .heartbeat-stale {{ background: #fee2e2; color: #991b1b; }}
  .heartbeat-none {{ background: #e5e7eb; color: #374151; }}
  .heartbeat-meta {{ color: #6b7280; font-size: 0.75rem; font-weight: 400; }}
  .fn-filter {{ display: inline-flex; align-items: center; gap: 0.35rem; margin-left: auto; }}
  .fn-filter select {{ font-size: 0.8rem; padding: 0.2rem 0.45rem; border: 1px solid #d1d5db;
                       border-radius: 4px; background: #fff; color: #111; }}
  .fn-filter button {{ font-size: 0.8rem; padding: 0.2rem 0.6rem; }}
  table {{ width: 100%; border-collapse: collapse; font-size: 0.875rem; }}
  th, td {{ text-align: left; padding: 0.45rem 0.6rem; border-bottom: 1px solid #eee;
            vertical-align: top; }}
  th {{ font-weight: 600; color: #555; background: #fafafa; }}
  td.id {{ text-align: right; color: #6b7280; font-variant-numeric: tabular-nums; }}
  td.fn {{ font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 0.78rem; }}
  td.error {{ color: #b91c1c; font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
              font-size: 0.78rem; max-width: 32ch; overflow-wrap: anywhere; }}
  .empty {{ color: #888; font-style: italic; padding: 0.75rem; }}
  .badge {{ font-size: 0.7rem; padding: 0.1rem 0.55rem; border-radius: 999px;
            text-transform: lowercase; }}
  .badge.pending   {{ background: #fef3c7; color: #92400e; }}
  .badge.running   {{ background: #dbeafe; color: #1e40af; }}
  .badge.done      {{ background: #dcfce7; color: #166534; }}
  .badge.failed    {{ background: #fee2e2; color: #991b1b; }}
  .badge.cancelled {{ background: #e5e7eb; color: #374151; }}
  details {{ margin-top: 0.4rem; }}
  details summary {{ cursor: pointer; color: #2563eb; font-size: 0.78rem; }}
  details pre {{ white-space: pre-wrap; background: #f9fafb; padding: 0.6rem; border-radius: 4px;
                 font-size: 0.75rem; color: #111; }}
  .pager {{ margin-top: 1rem; display: flex; gap: 0.75rem; align-items: center;
            font-size: 0.85rem; color: #6b7280; }}
  .pager a {{ color: #2563eb; text-decoration: none; }}
  .pager .stale {{ color: #d1d5db; pointer-events: none; }}
"""
    + _ADMIN_BUTTON_CSS
    + """
</style>
</head>
<body>
  <h1>parbaked admin · jobs</h1>
  <div class="sub">{app_name} · {summary}</div>
  <nav class="admin-nav">
    <a href="{users_href}">Users</a>
    <a class="active" href="{jobs_href}">Jobs</a>
    <a href="{backups_href}">Backups</a>
  </nav>
  <nav class="admin-nav" aria-label="Job views">
    <a href="{jobs_href}">All Jobs</a>
    <a href="{jobs_href}?type=recurring">Recurring</a>
  </nav>
  {health_strip_html}
  <div class="filters">
    {filter_chips}
    {function_filter_html}
  </div>
  {table_html}
  <div class="pager">
    {pager_html}
  </div>
  {actions_script}
</body>
</html>
"""
)

_JOB_ACTIONS_SCRIPT = """\
<script nonce="{nonce}">
(() => {{
  const table = document.querySelector("table[data-job-actions]");
  const error = document.getElementById("job-action-error");
  let busy = false;
  table.addEventListener("click", async event => {{
    const button = event.target.closest("button[data-job-action]");
    if (!button || busy) return;
    busy = true;
    const row = button.closest("tr");
    const badge = row.querySelector(".badge");
    const previous = badge.textContent;
    const action = button.dataset.jobAction;
    const buttons = table.querySelectorAll("button[data-job-action]");
    for (const control of buttons) control.disabled = true;
    error.textContent = "";
    if (action === "purge") {{
      row.hidden = true;
    }} else {{
      const next = action === "retry" ? "pending" : "cancelled";
      badge.textContent = next;
      badge.className = "badge " + next;
    }}
    let message = "Could not update the job. Refresh the page to check its status.";
    try {{
      const response = await fetch(button.dataset.url, {{
        method: "POST",
        headers: {{"X-CSRF-Token": table.dataset.csrf}},
      }});
      const body = await response.json();
      if (response.ok) {{
        const filter = table.dataset.statusFilter;
        const leavesPage = action === "purge" || (filter !== "all" && body.status !== filter);
        const url = new URL(location.href);
        const page = Number(url.searchParams.get("page"));
        if (leavesPage && table.tBodies[0].rows.length === 1 && page > 1) {{
          url.searchParams.set("page", String(page - 1));
          location.assign(url.href);
        }} else {{
          location.reload();
        }}
        return;
      }}
      if (typeof body.detail === "string") message = body.detail;
    }} catch {{
      // The request may have reached the server even if no response arrived.
    }}
    row.hidden = false;
    badge.textContent = previous;
    badge.className = "badge " + previous;
    for (const control of buttons) control.disabled = false;
    button.focus();
    error.textContent = message;
    busy = false;
  }});
}})();
</script>
"""

_JOBS_ONBOARDING_HTML = """\
<h2>No jobs yet.</h2>
<p>parbaked includes a durable background-job queue. To use it:</p>
<pre><code>from parbaked import queue as q

@q.register
def send_welcome_email(user_id: str) -&gt; None:
    ...

q.enqueue(send_welcome_email, user_id="...")</code></pre>
<p>See <a href="https://github.com/saml7n/parbaked/blob/main/docs/queue.md">docs/queue.md</a>
for retries, scheduling, and idempotency.</p>
"""

_JOB_ROW_ACTIONS = {
    "pending": ("cancel", "purge"),
    "done": ("purge",),
    "failed": ("retry", "purge"),
    "cancelled": ("purge",),
}


# Status filter is locked to this whitelist; ``all`` means no filter.
# Order is what's rendered as the chip row.
_JOBS_DASHBOARD_FILTERS: tuple[str, ...] = (
    "all",
    "pending",
    "running",
    "done",
    "failed",
    "cancelled",
)

# Hardcoded page size per the spec (#446). 50 rows is the sweet spot —
# big enough to give the operator a real view of the queue, small
# enough that the page renders fast on a slow box.
_JOBS_DASHBOARD_PAGE_SIZE = 50


def _format_relative_age(seconds: float) -> str:
    """Format a non-negative duration in seconds as a compact human age (e.g. ``2s``, ``4m``)."""
    whole = max(0, int(seconds))
    if whole < 60:
        return f"{whole}s"
    if whole < 3600:
        return f"{whole // 60}m"
    if whole < 86400:
        return f"{whole // 3600}h"
    return f"{whole // 86400}d"


def _jobs_url(
    base_href: str,
    *,
    status_filter: str = "all",
    function_filter: str = "",
    since_filter: str = "",
    page: int | None = None,
) -> str:
    params: dict[str, str] = {}
    if page is not None:
        params["page"] = str(page)
    if status_filter and status_filter != "all":
        params["status"] = status_filter
    if function_filter:
        params["function"] = function_filter
    if since_filter:
        params["since"] = since_filter
    return f"{base_href}?{urlencode(params)}" if params else base_href


def _render_heartbeat_badge(session: Session, now: datetime, *, running_count: int = 0) -> str:
    from parbaked.queue import get_worker_heartbeat, has_live_executing_worker

    hb = get_worker_heartbeat(session)
    if hb is None:
        return '<span class="heartbeat heartbeat-none">● Worker: no heartbeat yet</span>'

    age_seconds = max(0.0, (now - hb["worker_last_polled_at"]).total_seconds())
    age_label = _format_relative_age(age_seconds)
    bind = session.get_bind()
    engine_url = str(bind.url) if bind is not None and hasattr(bind, "url") else ""
    if age_seconds < 30:
        cls = "heartbeat heartbeat-ok"
        label = f"● Worker: last polled {age_label} ago"
    elif (
        running_count > 0
        and hb["worker_pid"] == os.getpid()
        and has_live_executing_worker(engine_url)
    ):
        cls = "heartbeat heartbeat-ok"
        label = f"● Worker: running job (last polled {age_label} ago)"
    elif age_seconds < 300:
        cls = "heartbeat heartbeat-warn"
        label = f"● Worker: last polled {age_label} ago"
    else:
        cls = "heartbeat heartbeat-stale"
        label = f"● Worker: stale (last polled {age_label} ago)"

    meta_parts: list[str] = []
    if hb["poll_interval_seconds"] is not None and math.isfinite(hb["poll_interval_seconds"]):
        interval = hb["poll_interval_seconds"]
        interval_str = f"{int(interval)}s" if interval == int(interval) else f"{interval:g}s"
        meta_parts.append(f"poll: {interval_str}")
    if hb["worker_pid"] is not None:
        meta_parts.append(f"pid: {hb['worker_pid']}")
    tooltip = " · ".join(meta_parts)
    title_attr = f' title="{escape(tooltip, quote=True)}"' if tooltip else ""
    meta_html = f' <span class="heartbeat-meta">({escape(tooltip)})</span>' if tooltip else ""
    return f'<span class="{cls}"{title_attr}>{escape(label)}{meta_html}</span>'


def _render_health_strip(
    session: Session,
    *,
    base_href: str,
    now: datetime,
) -> str:
    since_24h = (now - timedelta(hours=24)).isoformat()
    row = session.execute(
        text(
            "SELECT "
            "COALESCE(SUM(CASE WHEN status = 'pending' THEN 1 ELSE 0 END), 0) AS pending_count, "
            "COALESCE(SUM(CASE WHEN status = 'running' THEN 1 ELSE 0 END), 0) AS running_count, "
            "COALESCE(SUM(CASE WHEN status = 'done' "
            "AND julianday(COALESCE(completed_at, enqueued_at)) >= julianday(:since_24h) "
            "THEN 1 ELSE 0 END), 0) AS done_today, "
            "COALESCE(SUM(CASE WHEN status = 'failed' "
            "AND julianday(COALESCE(completed_at, enqueued_at)) >= julianday(:since_24h) "
            "THEN 1 ELSE 0 END), 0) AS failed_today, "
            "MIN(CASE WHEN status = 'pending' "
            "THEN datetime(enqueued_at) ELSE NULL END) AS oldest_pending_at "
            "FROM _parbaked_jobs"
        ),
        {"since_24h": since_24h},
    ).one()

    pending_count = int(row[0] or 0)
    running_count = int(row[1] or 0)
    done_today = int(row[2] or 0)
    failed_today = int(row[3] or 0)
    oldest_pending_raw = row[4]

    pending_href = _jobs_url(base_href, status_filter="pending")
    running_href = _jobs_url(base_href, status_filter="running")
    done_href = _jobs_url(base_href, status_filter="done", since_filter="24h")
    failed_href = _jobs_url(base_href, status_filter="failed", since_filter="24h")

    parts = [
        f'<a href="{escape(pending_href, quote=True)}">{pending_count} pending</a>',
        f'<a href="{escape(running_href, quote=True)}">{running_count} running</a>',
        f'<a href="{escape(done_href, quote=True)}">{done_today} done today</a>',
        f'<a href="{escape(failed_href, quote=True)}">{failed_today} failed today</a>',
    ]

    if pending_count > 0 and oldest_pending_raw:
        oldest_dt: datetime | None = None
        if isinstance(oldest_pending_raw, datetime):
            oldest_dt = as_utc(oldest_pending_raw)
        elif isinstance(oldest_pending_raw, str):
            try:
                oldest_dt = as_utc(datetime.fromisoformat(oldest_pending_raw))
            except ValueError:
                oldest_dt = None
        if oldest_dt is not None:
            age_label = _format_relative_age((now - oldest_dt).total_seconds())
            parts.append(f"<span>oldest pending: {escape(age_label)} ago</span>")

    sep = ' <span class="sep">·</span> '
    heartbeat_html = _render_heartbeat_badge(session, now, running_count=running_count)
    return f'<div class="health-strip">{heartbeat_html}{sep}{sep.join(parts)}</div>'


def _render_function_filter(
    session: Session,
    *,
    base_href: str,
    status_filter: str,
    function_filter: str,
    since_filter: str,
) -> str:
    fn_rows = session.execute(
        text(
            "SELECT DISTINCT function_ref FROM _parbaked_jobs "
            "WHERE function_ref IS NOT NULL AND function_ref != '' "
            "ORDER BY function_ref ASC"
        )
    ).all()
    fn_names = [str(r[0]) for r in fn_rows]
    if function_filter and function_filter not in fn_names:
        fn_names.append(function_filter)
        fn_names.sort()

    hidden_inputs = []
    if status_filter != "all":
        hidden_inputs.append(
            f'<input type="hidden" name="status" value="{escape(status_filter, quote=True)}">'
        )
    if since_filter:
        hidden_inputs.append(
            f'<input type="hidden" name="since" value="{escape(since_filter, quote=True)}">'
        )

    options = ['<option value="">All functions</option>']
    for fn_name in fn_names:
        selected = " selected" if fn_name == function_filter else ""
        escaped_fn = escape(fn_name, quote=True)
        options.append(f'<option value="{escaped_fn}"{selected}>{escape(fn_name)}</option>')

    return (
        f'<form method="get" action="{escape(base_href, quote=True)}" class="fn-filter">'
        f"{''.join(hidden_inputs)}"
        f'<select name="function" aria-label="Filter by function">{"".join(options)}</select>'
        f'<button type="submit">Filter</button>'
        f"</form>"
    )


def _render_jobs_dashboard(
    session: Session,
    *,
    status_filter: str,
    page: int,
    config: ParbakedConfig,
    prefix: str,
    csrf: str,
    nonce: str,
    function_filter: str = "",
    since_filter: str = "",
) -> HTMLResponse:
    """Render the ``/auth/admin/jobs`` page.

    Lives at module level (rather than inside ``build_admin_router``)
    so unit tests can call into the renderer without spinning a
    FastAPI app — same precedent as the project's other reusable
    renderers. The caller (the route handler) is responsible for
    auth + CSRF; this helper is pure formatting.

    Behaviour:

    - ``status_filter='all'`` (default) shows every row; any other
      value must be in :data:`_JOBS_DASHBOARD_FILTERS` or we silently
      coerce to ``all`` rather than 4xx (operator bookmarks shouldn't
      hard-fail on a renamed status).
    - Page is clamped to ``>= 1`` (FastAPI's ``Query(..., ge=1)``
      already enforces this at the route boundary, but the renderer
      defends in depth so direct callers can't slip a 0 / negative
      offset past).
    - The total count is fetched once and used to compute the next-
      page link's enabled state — no fancy SQL paging, just
      ``LIMIT/OFFSET`` against a single table.
    """
    # Late import — keeps :mod:`parbaked.admin` from pulling the queue
    # surface (and SQLModel registration of :class:`JobRecord`) into
    # every parbaked process at import time. Apps that never use the
    # durable queue would otherwise pay this cost for nothing.
    from pydantic import ValidationError as _PydValidationError
    from sqlalchemy.exc import InvalidRequestError as _InvalidRequestError

    from parbaked.queue import _REGISTRY, JobRecord, _load_job_records

    if status_filter not in _JOBS_DASHBOARD_FILTERS:
        # Silently coerce — see docstring. An invalid filter shows the
        # "all" view rather than a 4xx.
        status_filter = "all"
    function_filter = (function_filter or "").strip()
    since_filter = "24h" if since_filter == "24h" else ""
    page = max(1, int(page))
    now = datetime.now(UTC)
    base_href = f"{prefix}/jobs"

    # COUNT(*) over the (possibly-filtered) set drives the pager. Two
    # queries — count + page slice — is cheap on SQLite at the scale
    # parbaked targets.
    from sqlalchemy import func

    base_query = select(JobRecord)
    all_jobs_count = select(func.count()).select_from(JobRecord)
    count_query = all_jobs_count
    if status_filter != "all":
        base_query = base_query.where(JobRecord.status == status_filter)
        count_query = count_query.where(JobRecord.status == status_filter)
    if function_filter:
        base_query = base_query.where(JobRecord.function_ref == function_filter)
        count_query = count_query.where(JobRecord.function_ref == function_filter)
    if since_filter == "24h":
        cutoff_iso = (now - timedelta(hours=24)).isoformat()
        since_expr = func.julianday(
            func.coalesce(JobRecord.completed_at, JobRecord.enqueued_at)
        ) >= func.julianday(cutoff_iso)
        base_query = base_query.where(since_expr)
        count_query = count_query.where(since_expr)
    total = session.exec(count_query).one()
    if isinstance(total, tuple):  # SQLAlchemy 2.x quirks vs SQLModel
        total = total[0]
    total = int(total)

    total_pages = max(1, (total + _JOBS_DASHBOARD_PAGE_SIZE - 1) // _JOBS_DASHBOARD_PAGE_SIZE)
    page = min(page, total_pages)
    offset = (page - 1) * _JOBS_DASHBOARD_PAGE_SIZE
    # #896 — off-band ``_parbaked_jobs`` row corruption (raw-sqlite
    # tampering) makes the row-materialisation here raise
    # ``ValueError`` / ``ValidationError`` / ``InvalidRequestError``.
    # Pre-fix that bubbled out as a FastAPI 500 (and a stderr stack
    # trace in dev). Render the friendly "couldn't load jobs" page
    # instead — same family-collapse as the CLI / MCP ``jobs *``
    # surfaces. Severity-wise this surface is lower than CLI/MCP
    # (admin-auth-gated, no traceback in the HTML body), but the
    # structural-discipline default (Sam 2026-05-24) widens it
    # alongside the headline fix.
    try:
        rows = _load_job_records(
            session,
            base_query.order_by(JobRecord.enqueued_at.desc())
            .limit(_JOBS_DASHBOARD_PAGE_SIZE)
            .offset(offset),
        )
    except (ValueError, _PydValidationError, _InvalidRequestError) as exc:
        logger.error("Admin jobs dashboard could not load job rows (%s)", type(exc).__name__)
        body = _JOBS_DASHBOARD_HTML.format(
            app_name=escape(config.app_name),
            summary=escape(f"{total} job(s) — error loading rows"),
            users_href=escape(prefix, quote=True),
            jobs_href=escape(f"{prefix}/jobs", quote=True),
            backups_href=escape(f"{prefix}/backups", quote=True),
            health_strip_html="",
            filter_chips="",
            function_filter_html="",
            table_html=(
                '<p class="empty">_parbaked_jobs row failed to '
                "deserialise — likely off-band row corruption "
                "(hand-edited DB or raw SQL write). Inspect via "
                "<code>sqlite3 parbaked.db &quot;SELECT * FROM "
                "_parbaked_jobs&quot;</code>.</p>"
            ),
            pager_html="",
            actions_script="",
        )
        return _admin_html_response(body, status_code=500)

    # ---- health strip & function filter -----------------------------
    health_strip_html = _render_health_strip(session, base_href=base_href, now=now)
    function_filter_html = _render_function_filter(
        session,
        base_href=base_href,
        status_filter=status_filter,
        function_filter=function_filter,
        since_filter=since_filter,
    )

    # ---- chips ------------------------------------------------------
    chip_links = []
    for name in _JOBS_DASHBOARD_FILTERS:
        cls = "chip active" if name == status_filter else "chip"
        href = _jobs_url(
            base_href,
            status_filter=name,
            function_filter=function_filter,
            since_filter=since_filter,
        )
        chip_links.append(f'<a class="{cls}" href="{escape(href, quote=True)}">{escape(name)}</a>')
    if since_filter == "24h":
        clear_since_href = _jobs_url(
            base_href,
            status_filter=status_filter,
            function_filter=function_filter,
        )
        chip_links.append(
            f'<a class="chip active" href="{escape(clear_since_href, quote=True)}">'
            "last 24h &times;</a>"
        )
    filter_chips_html = "\n    ".join(chip_links)

    # ---- table ------------------------------------------------------
    actions_script = ""
    if not rows:
        table_html = '<p class="empty">No jobs match this filter.</p>'
        if (
            not _REGISTRY
            and total == 0
            and not function_filter
            and not since_filter
            and (status_filter == "all" or session.exec(all_jobs_count).one() == 0)
        ):
            table_html = _JOBS_ONBOARDING_HTML
    else:
        body_rows = "\n".join(_render_job_row(row, prefix) for row in rows)
        table_html = (
            '<p id="job-action-error" role="alert"></p>'
            f'<table data-job-actions data-csrf="{escape(csrf, quote=True)}" '
            f'data-status-filter="{status_filter}">\n'
            "<thead><tr>"
            "<th>id</th><th>function</th><th>status</th>"
            "<th>attempts</th><th>enqueued</th><th>last activity</th><th>actions</th>"
            "</tr></thead>\n"
            f"<tbody>\n{body_rows}\n</tbody>"
            "</table>"
        )
        actions_script = _JOB_ACTIONS_SCRIPT.format(nonce=escape(nonce, quote=True))

    # ---- pager ------------------------------------------------------
    last_page = max(1, (total + _JOBS_DASHBOARD_PAGE_SIZE - 1) // _JOBS_DASHBOARD_PAGE_SIZE)
    prev_disabled = page <= 1
    next_disabled = page >= last_page

    if prev_disabled:
        prev_html = '<span class="stale">‹ prev</span>'
    else:
        prev_href = _jobs_url(
            base_href,
            status_filter=status_filter,
            function_filter=function_filter,
            since_filter=since_filter,
            page=page - 1,
        )
        prev_html = f'<a href="{escape(prev_href, quote=True)}">‹ prev</a>'
    if next_disabled:
        next_html = '<span class="stale">next ›</span>'
    else:
        next_href = _jobs_url(
            base_href,
            status_filter=status_filter,
            function_filter=function_filter,
            since_filter=since_filter,
            page=page + 1,
        )
        next_html = f'<a href="{escape(next_href, quote=True)}">next ›</a>'
    page_label = escape(f"page {page} of {last_page}")
    pager_html = f"{prev_html}<span>{page_label}</span>{next_html}"

    summary = f"{total} job(s)"
    if status_filter != "all":
        summary += f" · filter: {status_filter}"
    if function_filter:
        summary += f" · function: {function_filter}"
    if since_filter:
        summary += f" · since: {since_filter}"

    body = _JOBS_DASHBOARD_HTML.format(
        app_name=escape(config.app_name),
        summary=escape(summary),
        users_href=escape(prefix, quote=True),
        jobs_href=escape(f"{prefix}/jobs", quote=True),
        backups_href=escape(f"{prefix}/backups", quote=True),
        health_strip_html=health_strip_html,
        filter_chips=filter_chips_html,
        function_filter_html=function_filter_html,
        table_html=table_html,
        pager_html=pager_html,
        actions_script=actions_script,
    )
    return _admin_html_response(body)


def _render_recurring_dashboard(session: Session, config, prefix: str, csrf: str) -> HTMLResponse:
    from parbaked.queue import list_recurring_jobs

    base_href = escape(f"{prefix}/jobs", quote=True)
    csrf = escape(csrf, quote=True)
    rows = []
    for job in list_recurring_jobs(session):
        action = "resume" if job["paused"] else "pause"
        state = "Paused" if job["paused"] else "Active"
        key = escape(job["recurring_key"], quote=True)
        schedule = escape(job["schedule"])
        timestamps = "".join(
            f"<td>{escape(job[field] or '—')}</td>" for field in ("next_run_at", "last_run_at")
        )
        rows.append(
            f'<tr><td class="fn">{key}</td><td>{schedule}</td><td>{state}</td>{timestamps}'
            f'<td><form method="post" action="{base_href}/recurring/{action}">'
            f'<input type="hidden" name="_csrf" value="{csrf}">'
            f'<input type="hidden" name="key" value="{key}">'
            f'<button type="submit">{action.title()}</button></form></td></tr>'
        )
    table = '<p class="empty">No recurring jobs registered.</p>'
    if rows:
        table = (
            "<table><thead><tr><th>Function / key</th><th>Schedule</th><th>Status</th>"
            "<th>Next run (UTC)</th><th>Last run (UTC)</th><th>Action</th></tr></thead>"
            f"<tbody>{''.join(rows)}</tbody></table>"
        )
    return _admin_html_response(
        _JOBS_DASHBOARD_HTML.format(
            app_name=escape(config.app_name),
            summary="Recurring jobs",
            users_href=escape(prefix, quote=True),
            jobs_href=base_href,
            backups_href=escape(f"{prefix}/backups", quote=True),
            health_strip_html="",
            filter_chips="",
            function_filter_html="",
            table_html=table,
            pager_html="",
            actions_script="",
        )
    )


def _render_job_row(row, prefix: str) -> str:
    """Render one row of the jobs table.

    Pulled out of :func:`_render_jobs_dashboard` so the row-format
    contract has a single test target — the disclosure block, the
    error preview, the badge class, the timestamp formatting all live
    here and can be unit-tested without rendering the whole page.

    ``last_error`` is HTML-escaped before being placed in both the
    table cell (truncated preview) and the disclosure (full text).
    ``args_json`` is escaped too — the operator may have enqueued a
    job with a kwarg whose value contains ``<`` / ``>`` / ``&`` (an
    email signature, a snippet of HTML), and we mustn't render it
    verbatim into the page.
    """
    badge_class = (
        row.status
        if row.status in {"pending", "running", "done", "failed", "cancelled"}
        else "pending"
    )
    enqueued = row.enqueued_at.strftime("%Y-%m-%d %H:%M") if row.enqueued_at else "—"
    if row.status == "failed" and row.last_error:
        last_activity = f'<span class="error-line">{escape((row.last_error or "")[:60])}</span>'
    elif row.completed_at:
        last_activity = row.completed_at.strftime("%Y-%m-%d %H:%M")
    elif row.started_at:
        last_activity = f"started {row.started_at.strftime('%Y-%m-%d %H:%M')}"
    else:
        last_activity = "—"

    detail_lines = [
        f"args_json: {row.args_json}",
    ]
    if row.last_error:
        detail_lines.append(f"last_error: {row.last_error}")
    if row.run_after:
        detail_lines.append(f"run_after: {as_utc(row.run_after).isoformat()}")
    details_block = (
        "<details>"
        "<summary>View details</summary>"
        f"<pre>{escape(chr(10).join(detail_lines))}</pre>"
        "</details>"
    )
    actions = _JOB_ROW_ACTIONS.get(row.status, ())
    if row.recurring_key is not None:
        actions = ("purge",) if row.status in {"done", "failed", "cancelled"} else ()
    action_base = escape(f"{prefix}/api/jobs/{row.id}", quote=True)
    buttons = " ".join(
        f'<button type="button" data-job-action="{action}" data-url="{action_base}/{action}">'
        f"{action.title()}</button>"
        for action in actions
    )
    return (
        "<tr>"
        f'<td class="id">{row.id}</td>'
        f'<td class="fn">{escape(row.function_ref)}{details_block}</td>'
        f'<td><span class="badge {badge_class}">{escape(row.status)}</span></td>'
        f"<td>{row.attempts}</td>"
        f"<td>{enqueued}</td>"
        f'<td class="error">{last_activity}</td>'
        f'<td class="actions">{buttons}</td>'
        "</tr>"
    )


_BACKUPS_DASHBOARD_HTML = """\
<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>parbaked admin · backups · {app_name}</title>
<style>
  :root {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; }}
  body {{ max-width: 72rem; margin: 2rem auto; padding: 0 1.5rem; color: #111; }}
  h1 {{ font-size: 1.4rem; margin-bottom: 0.25rem; }}
  .sub {{ color: #666; font-size: 0.875rem; margin-bottom: 1rem; }}
  nav.admin-nav {{ margin-bottom: 1rem; font-size: 0.875rem; }}
  nav.admin-nav a {{ margin-right: 1rem; color: #2563eb; text-decoration: none; }}
  nav.admin-nav a.active {{ color: #111; font-weight: 600; text-decoration: underline; }}
  table {{ width: 100%; border-collapse: collapse; font-size: 0.875rem; }}
  th, td {{ text-align: left; padding: 0.45rem 0.6rem; border-bottom: 1px solid #eee; }}
  th {{ font-weight: 600; color: #555; background: #fafafa; }}
  td.size {{ text-align: right; font-variant-numeric: tabular-nums; }}
  .empty {{ color: #888; font-style: italic; padding: 0.75rem; }}
  a.download {{ color: #2563eb; text-decoration: none; }}
</style>
</head>
<body>
  <h1>parbaked admin · backups</h1>
  <p class="sub">{summary}</p>
  <nav class="admin-nav">
    <a href="{users_href}">Users</a>
    <a href="{jobs_href}">Jobs</a>
    <a class="active" href="{backups_href}">Backups</a>
  </nav>
  {table_html}
</body>
</html>
"""


def _backups_directory(request: Request, config: ParbakedConfig) -> Path:
    """The dir the runtime resolved against the project root, else config."""
    from parbaked.backup import backup_dir

    resolved = getattr(request.app.state, "parbaked_backup_dir", None)
    return resolved if resolved is not None else backup_dir(config)


def _live_db_path(request: Request, config: ParbakedConfig) -> Path | None:
    from parbaked.backup import BackupError, sqlite_db_path

    resolved = getattr(request.app.state, "parbaked_db_path", None)
    if resolved is not None:
        return resolved
    try:
        return sqlite_db_path(config.database_url)
    except BackupError:
        return None


def _render_backups_dashboard(
    *, config: ParbakedConfig, directory: Path, prefix: str, live: Path | None = None
) -> HTMLResponse:
    """Render ``/auth/admin/backups`` (#704): name, size, timestamp, download."""
    from parbaked.backup import list_backups

    items = list_backups(directory, live=live)
    if not items:
        table_html = '<p class="empty">No backups yet.</p>'
    else:
        rows = []
        for item in items:
            href = escape(f"{prefix}/backups/{quote(item.name)}", quote=True)
            rows.append(
                "<tr>"
                f"<td>{escape(item.name)}</td>"
                f'<td class="size">{item.size_bytes:,} bytes</td>'
                f"<td>{escape(item.modified_at.strftime('%Y-%m-%d %H:%M:%S UTC'))}</td>"
                f'<td><a class="download" href="{href}" download>Download</a></td>'
                "</tr>"
            )
        table_html = _table(rows, ["file", "size", "modified", ""])
    body = _BACKUPS_DASHBOARD_HTML.format(
        app_name=escape(config.app_name),
        summary=escape(f"{len(items)} backup(s) in {directory}"),
        users_href=escape(prefix, quote=True),
        jobs_href=escape(f"{prefix}/jobs", quote=True),
        backups_href=escape(f"{prefix}/backups", quote=True),
        table_html=table_html,
    )
    return _admin_html_response(body)


def build_admin_router(
    config: ParbakedConfig,
    get_session: Callable[..., Session],
    admin_password: str,
    email: EmailTransport,
    templates: Templates,
    *,
    hooks: Hooks | None = None,
    limiter: Limiter | None = None,
    prefix: str = "/auth/admin",
) -> APIRouter:
    hooks = hooks or Hooks()
    router = APIRouter(prefix=prefix, tags=["admin"], include_in_schema=False)
    actions_prefix = prefix  # forms POST to /auth/admin/<id>/<action>
    login_url = f"{prefix}/login"

    # slowapi requires the decorator at definition time, so we resolve to a
    # no-op when no limiter is provided (tests, framework-internal callers).
    def _limit(rule: str) -> Callable[[Callable], Callable]:
        if limiter is None:
            return lambda f: f
        return limiter.limit(rule)

    # Cookies are only marked Secure when the public URL is HTTPS — otherwise
    # browsers reject the Set-Cookie on plain http://localhost dev.
    cookie_secure = config.app_url.startswith("https://")

    def _set_csrf_cookie(response: Response, token: str) -> None:
        """Plant the CSRF cookie on a response. Same lifetime/scope as the
        session cookie — both expire together so a stale form doesn't carry
        a token whose session is already gone.
        """
        response.set_cookie(
            key=_CSRF_COOKIE,
            value=token,
            max_age=_COOKIE_TTL_HOURS * 3600,
            httponly=True,  # server-side double-submit; JS never reads it
            secure=cookie_secure,
            samesite="lax",
            path=prefix,
        )

    def _check_csrf(request: Request, form_csrf: str | None) -> None:
        """Reject the request if form ``_csrf`` doesn't match the cookie.

        This is the second leg of a double-submit cookie. SameSite=Lax on
        the session cookie is the first leg; this catches the cases Lax
        doesn't (older browsers, top-level form navigation, etc.).
        """
        cookie = request.cookies.get(_CSRF_COOKIE)
        if (
            not cookie
            or not cookie.isascii()
            or not form_csrf
            or not form_csrf.isascii()
            or not _secrets.compare_digest(cookie, form_csrf)
        ):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="CSRF token missing or invalid — refresh the page and retry.",
            )

    def _set_session_cookie(response: Response) -> None:
        """Mint + plant the admin session cookie. Used by both login paths.

        Path is ``/`` (not ``prefix``) so the cookie is sent on routes the
        consumer mounts OUTSIDE ``/auth/admin/*`` — exactly the use case
        the public ``parbaked.require_admin`` dependency (#873) documents.
        With ``Path=/auth/admin``, a browser would refuse to send the
        cookie on e.g. ``/admin/stats`` and ``require_admin`` would 401
        in every browser test (#897). Widening is safe: the cookie is
        ``HttpOnly`` (JS can't read it on consumer routes) and ``Secure``
        (HTTPS-only), so the Path scope was defence-in-depth, not a
        security boundary. The logout ``delete_cookie`` must mirror this
        Path or browsers won't clear the cookie on sign-out.
        """
        token = create_admin_session_token(config, ttl_hours=_COOKIE_TTL_HOURS)
        response.set_cookie(
            key=_COOKIE_NAME,
            value=token,
            max_age=_COOKIE_TTL_HOURS * 3600,
            httponly=True,
            secure=cookie_secure,
            samesite="lax",
            path="/",  # widened from prefix in #897 — see docstring
        )

    def _require_admin(
        request: Request,
        session_cookie: str | None = Cookie(default=None, alias=_COOKIE_NAME),
        session: Session = Depends(get_session),
    ) -> str:
        """Check the admin session cookie. Redirect to login if missing/invalid.

        Tokens whose ``jti`` is in the persistent ``_parbaked_admin_revocations``
        table (i.e. the admin explicitly logged out) are rejected the
        same way an expired token would be — even though the JWT's own
        ``exp`` may still be in the future. This is the defence-in-depth
        half of #200, made restart-safe in #424.
        """
        if session_cookie:
            try:
                payload = verify_admin_session_token(session_cookie, config)
                jti = payload.get("jti")
                if not jti or not _is_revoked(session, str(jti)):
                    return payload["sub"]
            except InvalidAdminSession:
                pass

        # No valid cookie. For browser navigation (GET), redirect to login.
        # For mutating actions (POST), tell the client they need to sign in.
        if request.method == "GET":
            raise HTTPException(
                status_code=status.HTTP_303_SEE_OTHER,
                headers={"Location": login_url},
            )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Admin session expired — sign in again.",
        )

    # ----- login form ------------------------------------------------

    @router.get("/login", response_class=HTMLResponse)
    def login_form() -> HTMLResponse:
        csrf = _mint_csrf()
        # Mode gate is exclusively admin_email — NOT email_enabled.
        # email_enabled is True whenever any transport is configured
        # (e.g. resend_key for user-verification mail). Using it here
        # would lock the admin out if resend_key is set without
        # admin_email: form renders email-mode, no expected address to
        # match, no magic link ever mailed, password form never shown.
        # Caught by Devin Review on PR #180.
        if bool(config.admin_email):
            html = _render_email_login_form(login_url, csrf)
        else:
            html = _render_password_login_form(login_url, csrf)
        response = HTMLResponse(html)
        _set_csrf_cookie(response, csrf)
        return response

    @router.post("/login")
    @_limit(config.ratelimit_admin_login)
    def login_submit(
        request: Request,
        csrf_token: str = Form(..., alias="_csrf"),
        password: str | None = Form(default=None),
        email_addr: str | None = Form(default=None, alias="email"),
        session: Session = Depends(get_session),
    ) -> Response:
        _check_csrf(request, csrf_token)
        ip = client_ip(request, config)

        if bool(config.admin_email):
            # Email-mode sign in (#130). Whoever submits the right
            # admin email gets a magic link mailed to that inbox; the
            # link is the credential. We respond with the same "check
            # your inbox" page regardless of whether the address
            # matches — same no-enumeration discipline the
            # forgot-password endpoint has used since v0.8. The
            # matched-flag returned by the service is for the audit
            # log; we deliberately don't surface it in the response.
            admin_signin_request(
                email_addr,
                session,
                config=config,
                email_transport=email,
                templates=templates,
                signin_url_prefix=prefix,
                ip=ip,
            )
            csrf = _mint_csrf()
            response = HTMLResponse(
                _render_email_login_form(
                    login_url,
                    csrf,
                    info=("If that's the admin address, a sign-in link is on its way."),
                )
            )
            _set_csrf_cookie(response, csrf)
            return response

        # No-email mode: password login.
        if not password or not _secrets.compare_digest(password, admin_password):
            log_event(
                "admin.login.fail",
                redact_pii=config.log_redact_pii,
                ip=ip,
                success=False,
                extra={"reason": "bad_password"},
            )
            # Re-mint the CSRF token on the error page so the next attempt
            # has a fresh value (matches the cookie we're about to set).
            csrf = _mint_csrf()
            response = HTMLResponse(
                _render_password_login_form(login_url, csrf, error="Incorrect password."),
                status_code=status.HTTP_401_UNAUTHORIZED,
            )
            _set_csrf_cookie(response, csrf)
            return response
        response = RedirectResponse(url=prefix, status_code=status.HTTP_303_SEE_OTHER)
        _set_session_cookie(response)
        log_event(
            "admin.login.success",
            redact_pii=config.log_redact_pii,
            ip=ip,
            success=True,
        )
        return response

    # #730: per-IP rate-limit on the admin magic-link click path. Same
    # ``ratelimit_reset_token`` knob as the 4 user-side token-click GETs
    # in ``auth/router.py`` so all five sibling endpoints share the
    # #566 precedent. Pre-fix the admin signin click landed under the
    # wide global 100/minute, leaving an attacker free to spray rotating
    # garbage tokens against this route.
    @router.get("/signin/{token}")
    @_limit(config.ratelimit_reset_token)
    def signin(
        request: Request,
        token: str,
        session: Session = Depends(get_session),
    ) -> Response:
        """Land the admin from an emailed magic link (#130).

        Verifies the audience-scoped token, sets the admin session
        cookie, and redirects to the dashboard. Reachable in both modes
        but only minted by the email-mode login submit (and by the
        ``parbaked admin signin`` break-glass CLI). A stale or forged
        link returns the byte-identical opaque 400 page from
        :func:`_admin_signin_opaque_page` (#692, same family as #653 /
        #665) — the admin still gets the truth in audit logs.

        The verify rotates the per-admin signin nonce on success (#205),
        burning the just-used token and any peers. A second click of
        the same URL lands here again, fails the nonce check, and gets
        the same opaque page — indistinguishable from "garbled token"
        or "expired token" to the public response, distinct in the
        audit trail.
        """
        ip = client_ip(request, config)
        try:
            verify_admin_signin_token(token, config, session)
        except InvalidAdminSigninToken as exc:
            log_event(
                "admin.signin.fail",
                redact_pii=config.log_redact_pii,
                ip=ip,
                success=False,
                extra={"reason": "invalid_token", "detail": str(exc)},
            )
            return _admin_signin_opaque_page()

        response = RedirectResponse(url=prefix, status_code=status.HTTP_303_SEE_OTHER)
        _set_session_cookie(response)
        log_event(
            "admin.signin.success",
            redact_pii=config.log_redact_pii,
            ip=ip,
            success=True,
        )
        return response

    @router.post("/logout")
    def logout(
        request: Request,
        csrf_token: str = Form(..., alias="_csrf"),
        session_cookie: str | None = Cookie(default=None, alias=_COOKIE_NAME),
        session: Session = Depends(get_session),
    ) -> Response:
        _check_csrf(request, csrf_token)
        # Server-side revoke: drop the current token's ``jti`` into the
        # persistent revocation table so a captured cookie can't be
        # replayed after logout (#200), and so the rejection survives a
        # parbaked restart (#424). Best-effort — a logout request with
        # no cookie or a forged cookie still clears the client-side
        # state.
        if session_cookie:
            try:
                payload = verify_admin_session_token(session_cookie, config)
                jti = payload.get("jti")
                exp = payload.get("exp")
                if jti and exp:
                    _prune_expired_revocations(session)
                    _revoke_jti(session, str(jti), float(exp))
            except InvalidAdminSession:
                pass
        response = RedirectResponse(url=login_url, status_code=status.HTTP_303_SEE_OTHER)
        # Path MUST mirror the write site (#897): the session cookie is
        # set with Path=/ so the consumer's admin-gated routes outside
        # /auth/admin/* can read it. If we delete-cookie at Path=prefix,
        # the browser keeps the Path=/ cookie around and a stale
        # post-logout JWT lingers in the jar — the revocation table
        # would still reject it, but the cookie itself would be visibly
        # present. CSRF cookie stays at Path=prefix because it's never
        # widened on the write side either.
        response.delete_cookie(key=_COOKIE_NAME, path="/")
        response.delete_cookie(key=_CSRF_COOKIE, path=prefix)
        log_event(
            "admin.logout",
            redact_pii=config.log_redact_pii,
            ip=client_ip(request, config),
            success=True,
        )
        return response

    @router.get("", response_class=HTMLResponse, dependencies=[Depends(_require_admin)])
    def dashboard(request: Request, session: Session = Depends(get_session)) -> HTMLResponse:
        csrf = _mint_csrf()
        maintenance = request.app.state.maintenance.read()
        all_users = list(session.exec(select(User).order_by(User.created_at.desc())).all())
        # Unverified signups are deliberately hidden — they haven't proven they
        # own the email yet, so they're filed under "noise" until then.
        verified_pending = [
            u
            for u in all_users
            if u.status == UserStatus.pending and u.email_verified_at is not None
        ]
        unverified_count = sum(
            1 for u in all_users if u.status == UserStatus.pending and u.email_verified_at is None
        )
        active = [u for u in all_users if u.status == UserStatus.active]
        rejected = [u for u in all_users if u.status == UserStatus.rejected]

        pending_table = _table(
            [
                _render_action_row(
                    u,
                    actions_prefix,
                    csrf,
                    when=u.created_at.strftime("%Y-%m-%d %H:%M"),
                    actions=[
                        ("approve", "approve", "Approve"),
                        ("reject", "reject", "Reject"),
                    ],
                )
                for u in verified_pending
            ],
            ["Name", "Email", "Signed up", ""],
        )
        active_table = _table(
            [
                _render_action_row(
                    u,
                    actions_prefix,
                    csrf,
                    when=(u.approved_at or u.created_at).strftime("%Y-%m-%d %H:%M"),
                    actions=[("reject", "reject", "Suspend")],
                )
                for u in active
            ],
            ["Name", "Email", "Approved", ""],
        )
        rejected_table = _table(
            [
                _render_action_row(
                    u,
                    actions_prefix,
                    csrf,
                    when=(u.revoked_at or u.created_at).strftime("%Y-%m-%d %H:%M"),
                    actions=[] if is_erased_user(u) else [("approve", "approve", "Restore")],
                )
                for u in rejected
            ],
            ["Name", "Email", "Rejected at", ""],
        )

        unverified_note = f" · {unverified_count} unverified (hidden)" if unverified_count else ""
        response = _admin_html_response(
            _DASHBOARD_HTML.format(
                app_name=escape(config.app_name),
                pending_summary=f"{len(verified_pending)} pending{unverified_note}",
                pending_table=pending_table,  # rows already escaped per-cell
                active_table=active_table,
                rejected_table=rejected_table,
                logout_action=escape(f"{prefix}/logout", quote=True),
                csrf=escape(csrf, quote=True),
                maintenance_action=escape(f"{prefix}/maintenance", quote=True),
                maintenance_mode=maintenance.mode,
                maintenance_options="".join(
                    f'<option value="{mode}"{" selected" if mode == maintenance.mode else ""}>'
                    f"{label}</option>"
                    for mode, label in (
                        (MaintenanceMode.off, "Off"),
                        (MaintenanceMode.full, "Full maintenance"),
                        (MaintenanceMode.signups, "Pause signups"),
                    )
                ),
                # Nav links for the cross-page admin chrome added in
                # #446 — Users (this page) is rendered active; Jobs
                # routes to the new dashboard at ``/auth/admin/jobs``.
                users_href=escape(prefix, quote=True),
                jobs_href=escape(f"{prefix}/jobs", quote=True),
                backups_href=escape(f"{prefix}/backups", quote=True),
            )
        )
        _set_csrf_cookie(response, csrf)
        return response

    @router.post("/maintenance", dependencies=[Depends(_require_admin)])
    def set_maintenance(
        request: Request,
        mode: MaintenanceMode = Form(...),
        csrf_token: str = Form(..., alias="_csrf"),
    ) -> Response:
        _check_csrf(request, csrf_token)
        store = request.app.state.maintenance
        current = store.read()
        try:
            state = store.update(
                MaintenanceOptions(
                    enabled=mode != MaintenanceMode.off,
                    mode=mode,
                    message=current.message if mode != MaintenanceMode.off else None,
                    retry_after=current.retry_after if mode != MaintenanceMode.off else None,
                )
            )
        except OSError:
            return _admin_html_response(
                "<!doctype html><html lang='en'><title>Maintenance update failed</title>"
                "<h1>Could not update maintenance mode.</h1>"
                f'<p><a href="{escape(prefix, quote=True)}">Return to admin dashboard</a></p>'
                "</html>",
                status_code=500,
            )
        log_event(
            "admin.maintenance.update",
            redact_pii=config.log_redact_pii,
            ip=client_ip(request, config),
            extra={"mode": state.mode, "via": "dashboard"},
        )
        return RedirectResponse(url=prefix, status_code=status.HTTP_303_SEE_OTHER)

    @router.post("/{user_id}/approve", dependencies=[Depends(_require_admin)])
    def approve(
        request: Request,
        user_id: UUID,
        csrf_token: str = Form(..., alias="_csrf"),
        session: Session = Depends(get_session),
    ) -> RedirectResponse:
        _check_csrf(request, csrf_token)
        user = session.get(User, user_id)
        if user is None:
            raise HTTPException(status_code=404, detail="User not found")
        outcome = approve_user(
            user,
            session,
            config=config,
            email=email,
            templates=templates,
            hooks=hooks,
            via="dashboard",
            ip=client_ip(request, config),
        )
        if outcome is ApproveOutcome.erased:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Cannot restore an erased account",
            )
        return RedirectResponse(url=prefix, status_code=status.HTTP_303_SEE_OTHER)

    @router.post("/{user_id}/reject", dependencies=[Depends(_require_admin)])
    def reject(
        request: Request,
        user_id: UUID,
        csrf_token: str = Form(..., alias="_csrf"),
        session: Session = Depends(get_session),
    ) -> RedirectResponse:
        _check_csrf(request, csrf_token)
        user = session.get(User, user_id)
        if user is None:
            raise HTTPException(status_code=404, detail="User not found")
        reject_user(
            user,
            session,
            config=config,
            email=email,
            templates=templates,
            hooks=hooks,
            via="dashboard",
            ip=client_ip(request, config),
            on_revoked=lambda: close_realtime_owner(request.app, str(user_id)),
        )
        return RedirectResponse(url=prefix, status_code=status.HTTP_303_SEE_OTHER)

    # ----- jobs dashboard -----------------------------------------
    @router.get(
        "/jobs",
        response_class=HTMLResponse,
        dependencies=[Depends(_require_admin)],
    )
    def jobs_dashboard(
        request: Request,
        session: Session = Depends(get_session),
        # ``status`` collides with the FastAPI ``status`` module imported
        # at the top — alias to ``status_filter`` internally but expose
        # the spec'd ``?status=`` query name to the browser. ``Query(...)``
        # makes the alias explicit (FastAPI defaults to the parameter
        # name otherwise).
        status_filter: str = Query("all", alias="status"),
        function_filter: str = Query("", alias="function"),
        since_filter: str = Query("", alias="since"),
        page: int = Query(1, ge=1),
        job_type: str = Query("all", alias="type"),
    ) -> HTMLResponse:
        csrf = request.cookies.get(_CSRF_COOKIE)
        response_csrf = csrf or _mint_csrf()
        if job_type == "recurring":
            response = _render_recurring_dashboard(session, config, prefix, response_csrf)
        else:
            response = _render_jobs_dashboard(
                session,
                status_filter=status_filter,
                page=page,
                config=config,
                prefix=prefix,
                csrf=response_csrf,
                nonce=getattr(request.state, "csp_nonce", ""),
                function_filter=function_filter,
                since_filter=since_filter,
            )
        if not csrf:
            _set_csrf_cookie(response, response_csrf)
        return response

    @router.get(
        "/backups",
        response_class=HTMLResponse,
        dependencies=[Depends(_require_admin)],
    )
    def backups_dashboard(request: Request) -> HTMLResponse:
        return _render_backups_dashboard(
            config=config,
            directory=_backups_directory(request, config),
            prefix=prefix,
            live=_live_db_path(request, config),
        )

    @router.get("/backups/{name}", dependencies=[Depends(_require_admin)])
    def backups_download(request: Request, name: str) -> FileResponse:
        from parbaked.backup import list_backups

        # Only names from the listing are served — never a caller-built path.
        directory = _backups_directory(request, config)
        match = next(
            (
                item
                for item in list_backups(directory, live=_live_db_path(request, config))
                if item.name == name
            ),
            None,
        )
        if match is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Backup not found")
        return FileResponse(
            match.path,
            media_type="application/vnd.sqlite3",
            filename=match.name,
            headers={"Cache-Control": "no-store"},
        )

    async def _check_job_csrf(request: Request) -> None:
        token = request.headers.get("X-CSRF-Token")
        content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if token is None and content_type == "application/json":
            try:
                body = await request.json()
            except ValueError:
                body = None
            if isinstance(body, dict):
                token = body.get("_csrf")
        elif token is None and content_type in {
            "application/x-www-form-urlencoded",
            "multipart/form-data",
        }:
            async with request.form() as form:
                token = form.get("_csrf")
        _check_csrf(request, token if isinstance(token, str) else None)

    @router.post("/api/jobs/{job_id}/{action}")
    def change_job(
        request: Request,
        job_id: int,
        action: str,
        subject: str = Depends(_require_admin),
        _csrf: None = Depends(_check_job_csrf),
        session: Session = Depends(get_session),
    ) -> dict:
        from parbaked.queue import _CORRUPT_ROW_EXC, cancel_job, purge_job, retry_job

        operation = {"retry": retry_job, "cancel": cancel_job, "purge": purge_job}.get(action)
        if operation is None:
            raise HTTPException(status_code=404, detail="Unknown job action")
        if not -(2**63) <= job_id < 2**63:
            raise HTTPException(status_code=404, detail=f"no job with id {job_id}")

        try:
            result = operation(job_id, session.get_bind())
        except _CORRUPT_ROW_EXC as exc:
            logger.error("Admin job action could not load job row (%s)", type(exc).__name__)
            raise HTTPException(
                status_code=500,
                detail="Job row failed to deserialise (possible database corruption)",
            ) from None
        log_event(
            f"admin.jobs.{action}",
            user_id=subject,
            redact_pii=config.log_redact_pii,
            ip=client_ip(request, config),
            success=result["ok"],
            extra={"job_id": job_id, "action": action, "via": "dashboard"},
        )
        if not result["ok"]:
            detail = result["error"]
            code = 404 if detail == f"no job with id {job_id}" else 409
            raise HTTPException(status_code=code, detail=detail)
        return result

    @router.post("/jobs/recurring/{action}", dependencies=[Depends(_require_admin)])
    def change_recurring_job(
        request: Request,
        action: str,
        key: str = Form(...),
        csrf_token: str = Form(..., alias="_csrf"),
        session: Session = Depends(get_session),
    ) -> Response:
        from parbaked.queue import QueueFullError, pause_recurring_job, resume_recurring_job

        _check_csrf(request, csrf_token)
        if action == "pause":
            result = pause_recurring_job(session, key)
        elif action == "resume":
            try:
                result = resume_recurring_job(session, key, max_pending=config.queue_max_pending)
            except QueueFullError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
        else:
            raise HTTPException(status_code=404, detail="Unknown recurring job action")
        if not result["ok"]:
            raise HTTPException(status_code=404, detail=result["error"])
        return RedirectResponse(f"{prefix}/jobs?type=recurring", status_code=303)

    return router
