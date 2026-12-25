"""Verify stale Refresh status responses cannot change the starter's active view."""

from __future__ import annotations

from pathlib import Path

from tests.test_spa_pending_refresh import _run_pending_script


def test_pending_refresh_ignores_late_200_and_401(tmp_path: Path) -> None:
    fetch_mock = """
const signupButton = {disabled: false};
const FormData = class {
  *[Symbol.iterator]() {}
};
let deferNextRefresh;
const fetch = async (url, options) => {
  requests.push([url, options]);
  if (url === '/auth/signup') {
    assert.equal(options.method, 'POST');
    return {status: 201, json: async () => ({email_sent: false})};
  }
  assert.equal(url, '/auth/me');
  assert.equal(options.headers.Authorization, 'Bearer retained-token');
  if (deferNextRefresh) {
    const pendingResponse = deferNextRefresh;
    deferNextRefresh = undefined;
    return pendingResponse;
  }
  return {ok: false, status: 403, json: async () => ({detail: 'Fresh pending status.'})};
};
"""
    scenario = """
(async () => {
  const backEvent = {preventDefault() {}};
  const signupEvent = {...backEvent, target: {querySelector: () => signupButton}};
  const lateResponses = [
    {ok: true, status: 200, json: async () => ({name: 'Stale User', email: 'stale@example.com'})},
    {ok: false, status: 401},
  ];
  for (const lateResponse of lateResponses) {
    for (const signUpAgain of [false, true]) {
      show('pending');
      storage.set('parbaked_token', 'retained-token');
      let resolveLate;
      deferNextRefresh = new Promise(resolve => { resolveLate = resolve; });
      requests.length = 0;
      const staleRefresh = $('pending-refresh').click();
      assert.equal(requests[0][0], '/auth/me');
      $('pending-back').click(backEvent);
      assert.equal($('anon').classList.contains('hidden'), false);
      assert.equal($('pending-status').textContent, '');

      if (signUpAgain) {
        await $('signup-form').submit(signupEvent);
        await $('pending-refresh').click();
        assert.equal($('pending-status').textContent, 'Fresh pending status.');
      }
      resolveLate(lateResponse);
      await staleRefresh;
      assert.equal($('anon').classList.contains('hidden'), signUpAgain);
      assert.equal($('pending').classList.contains('hidden'), !signUpAgain);
      assert.equal($('me').classList.contains('hidden'), true);
      assert.equal($('me-name').textContent, '');
      assert.equal($('pending-status').textContent, signUpAgain ? 'Fresh pending status.' : '');
      assert.equal(localStorage.getItem('parbaked_token'), 'retained-token');
    }
  }
})().catch(error => {
  console.error(error);
  process.exitCode = 1;
});
"""
    _run_pending_script(tmp_path, fetch_mock, scenario)
