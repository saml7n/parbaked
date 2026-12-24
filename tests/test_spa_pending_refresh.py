"""Regression tests for starter SPA pending-screen "Refresh status" (#296).

Verifies that clicking ``#pending-refresh`` actually calls ``/auth/me`` and
reflects the current approval state (transitioning to ``#me`` on 200, or
staying on ``#pending`` with inline status feedback on 401/403/network error)
instead of dropping the user onto ``#anon``.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from parbaked.cli.main import app as cli_app

runner = CliRunner()


def _render_index(tmp_path: Path) -> str:
    result = runner.invoke(
        cli_app, ["new", "spa-pending-app", "--parent", str(tmp_path), "--no-install"]
    )
    assert result.exit_code == 0, result.output
    return (tmp_path / "spa-pending-app" / "web" / "index.html").read_text(encoding="utf-8")


def _extract_pending_refresh_handler(html: str) -> str:
    m = re.search(
        r"\$\(['\"]pending-refresh['\"]\)\.addEventListener\(['\"]click['\"],\s*async\s*\(\)\s*=>\s*\{(.*?)\n\}\);",
        html,
        re.DOTALL,
    )
    assert m is not None, "pending-refresh click handler not found"
    return m.group(1)


def test_pending_refresh_calls_auth_me_and_stays_on_pending_when_unapproved(
    tmp_path: Path,
) -> None:
    html = _render_index(tmp_path)
    handler = _extract_pending_refresh_handler(html)

    # Must render an inline status element inside #pending
    assert 'id="pending-status"' in html
    pending = html.split('id="pending"', 1)[1].split('id="me"', 1)[0]
    assert '<p id="pending-status" role="status" aria-live="polite"' in pending

    # Must probe /auth/me directly rather than delegating to refresh() which
    # short-circuits to show('anon') when localStorage has no token.
    assert "fetch('/auth/me'" in handler
    assert "await refresh()" not in handler

    # Must transition to #me on 200 and keep the user on #pending (never #anon)
    # on 403 / 401 / 5xx / network error, with distinct status messages.
    assert "show('me')" in handler
    assert "show('pending')" in handler
    assert "show('anon')" not in handler
    assert "r.status === 403" in handler
    assert "r.status === 401" in handler
    assert "Could not check status right now" in handler
    assert "Not signed in yet" in handler
    rejected = handler.split("if (r.status === 401) {", 1)[1].split("return;", 1)[0]
    assert "localStorage.removeItem('parbaked_token')" in rejected
    assert (
        "$('pending-status').textContent =\n"
        "        'Not signed in yet — once an admin approves your account, use Back to sign in.'"
        in rejected
    )
    assert "show('pending')" in rejected
    assert "pendingRefreshGen" in handler
    assert "classList.contains('hidden')" in handler
    assert "btn.disabled = true" in handler
    assert "btn.disabled = false" in handler


def test_pending_back_and_signup_clear_status_and_invalidate_inflight_refresh(
    tmp_path: Path,
) -> None:
    html = _render_index(tmp_path)

    # #pending-back increments pendingRefreshGen, clears #pending-status, and transitions to #anon
    m = re.search(
        r"\$\(['\"]pending-back['\"]\)\.addEventListener\(['\"]click['\"],.*?\n\}\);",
        html,
        re.DOTALL,
    )
    assert m is not None
    block = m.group(0)
    assert "pendingRefreshGen += 1" in block
    assert "$('pending-status').textContent = ''" in block
    assert "$('pending-refresh').disabled = false" in block
    assert "showAuthTab('login')" in block
    assert "show('anon')" in block

    # Entering #pending from signup also clears stale #pending-status
    signup_m = re.search(
        r"\$\(['\"]signup-form['\"]\)\.addEventListener\(['\"]submit['\"],.*?\n\}\);",
        html,
        re.DOTALL,
    )
    assert signup_m is not None
    signup_block = signup_m.group(0)
    assert "$('pending-status').textContent = ''" in signup_block
    assert "pendingRefreshGen += 1" in signup_block
    assert "$('pending-refresh').disabled = false" in signup_block


def _run_pending_script(tmp_path: Path, fetch_mock: str, scenario: str) -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required to execute the scaffold's JavaScript")

    html = _render_index(tmp_path)
    script = re.search(r'<script nonce="[^"]*">(.*?)</script>', html, re.DOTALL)
    assert script is not None
    dom = """
const assert = require('node:assert/strict');
const elements = new Map();
const document = {
  getElementById(id) {
    if (!elements.has(id)) {
      const classes = new Set();
      const handlers = new Map();
      elements.set(id, {
        textContent: '',
        disabled: false,
        classList: { add: c => classes.add(c), remove: c => classes.delete(c),
                     toggle: (c, enabled) => enabled ? classes.add(c) : classes.delete(c),
                     contains: c => classes.has(c) },
        setAttribute: () => {},
        addEventListener: (event, handler) => handlers.set(event, handler),
        click: (event) => handlers.get('click')(event),
        submit: (event) => handlers.get('submit')(event),
      });
    }
    return elements.get(id);
  },
};
const storage = new Map();
const localStorage = { getItem: key => storage.get(key) ?? null,
                       removeItem: key => storage.delete(key) };
const requests = [];
"""
    result = subprocess.run(
        [node, "-"],
        input=dom + fetch_mock + script.group(1) + scenario,
        encoding="utf-8",
        capture_output=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_pending_refresh_click_reflects_auth_status(tmp_path: Path) -> None:
    fetch_mock = """
let response = { ok: false, status: 401 };
const fetch = async (url, options) => {
  requests.push([url, options]);
  return response;
};
"""
    scenario = """
(async () => {
  show('pending');
  storage.set('parbaked_token', 'rejected-token');
  await $('pending-refresh').click();
  assert.deepEqual(requests, [['/auth/me', {headers: {Authorization: 'Bearer rejected-token'}}]]);
  assert.equal($('pending').classList.contains('hidden'), false);
  assert.equal($('anon').classList.contains('hidden'), true);
  assert.equal($('pending-status').textContent,
    'Not signed in yet — once an admin approves your account, use Back to sign in.');
  assert.equal(localStorage.getItem('parbaked_token'), null);
  assert.equal($('pending-refresh').disabled, false);

  requests.length = 0;
  $('pending-status').textContent = '';
  await $('pending-refresh').click();
  assert.deepEqual(requests, [['/auth/me', {}]]);
  assert.equal($('pending').classList.contains('hidden'), false);
  assert.equal($('pending-status').textContent,
    'Not signed in yet — once an admin approves your account, use Back to sign in.');
  assert.equal($('pending-refresh').disabled, false);

  storage.set('parbaked_token', 'pending-token');
  const authenticatedRequest = ['/auth/me', {headers: {Authorization: 'Bearer pending-token'}}];
  const retryCases = [
    [{ok: false, status: 403, json: async () => ({detail: 'Approval still pending.'})},
     'Approval still pending.'],
    [{ok: false, status: 503}, 'Could not check status right now — please try again.'],
  ];
  for (const [reply, message] of retryCases) {
    response = reply;
    requests.length = 0;
    await $('pending-refresh').click();
    assert.deepEqual(requests, [authenticatedRequest]);
    assert.equal($('pending').classList.contains('hidden'), false);
    assert.equal($('anon').classList.contains('hidden'), true);
    assert.equal($('me').classList.contains('hidden'), true);
    assert.equal($('pending-status').textContent, message);
    assert.equal(localStorage.getItem('parbaked_token'), 'pending-token');
    assert.equal($('pending-refresh').disabled, false);
  }

  response = {ok: true, status: 200,
              json: async () => ({name: 'Approved User', email: 'approved@example.com'})};
  requests.length = 0;
  await $('pending-refresh').click();
  assert.deepEqual(requests, [authenticatedRequest]);
  assert.equal($('me').classList.contains('hidden'), false);
  assert.equal($('pending').classList.contains('hidden'), true);
  assert.equal($('anon').classList.contains('hidden'), true);
  assert.equal($('me-name').textContent, 'Approved User');
  assert.equal($('me-email').textContent, 'approved@example.com');
  assert.equal($('pending-refresh').disabled, false);
})().catch(error => {
  console.error(error);
  process.exitCode = 1;
});
"""
    _run_pending_script(tmp_path, fetch_mock, scenario)
