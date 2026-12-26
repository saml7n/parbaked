const $ = selector => document.querySelector(selector);
let token;
async function api(path, {method = 'GET', body, member = true} = {}) {
  const headers = {};
  if (member && token) headers.Authorization = 'Bearer ' + token;
  if (body) {
    method = 'POST';
    headers['Content-Type'] = 'application/json';
  }
  const response = await fetch(path, {method, headers, body: JSON.stringify(body)});
  if (response.status === 204) return;
  const data = await response.json();
  if (!response.ok) {
    const {detail} = data;
    const message = Array.isArray(detail)
      ? detail.map(error => error?.msg ?? JSON.stringify(error)).join('; ')
      : typeof detail === 'string' ? detail : JSON.stringify(detail);
    throw new Error(message || 'Request failed (' + response.status + ').');
  }
  return data;
}
async function run(action) {
  $('#message').textContent = '';
  try { await action(); }
  catch (error) { $('#message').textContent = error.message; }
}
async function refresh() {
  const items = await api('/bookmarks/');
  $('#items').replaceChildren();
  if (!items.length) {
    const empty = document.createElement('li');
    empty.textContent = 'No bookmarks yet. Add the first link!';
    $('#items').append(empty);
  }
  for (const bookmark of items) {
    const row = document.createElement('li');
    const link = document.createElement('a');
    link.href = bookmark.url;
    link.textContent = bookmark.title;
    row.append(link);
    if (bookmark.note) row.append(' — ' + bookmark.note);
    if (bookmark.can_delete) {
      const remove = document.createElement('button');
      remove.textContent = 'Delete';
      remove.onclick = () => run(async () => {
        await api('/bookmarks/' + bookmark.id, {method: 'DELETE'});
        await refresh();
      });
      row.append(' ', remove);
    }
    $('#items').append(row);
  }
}
$('#auth').onsubmit = event => {
  event.preventDefault();
  const {name, email, password} = Object.fromEntries(new FormData(event.currentTarget));
  run(async () => {
    if (event.submitter?.value === 'signup') {
      await api('/auth/signup', {body: {name, email, password}});
      $('#message').textContent = 'Access requested. Sign in once an admin approves you.';
    } else {
      token = (await api('/auth/login', {body: {email, password}})).access_token;
      $('#auth').reset();
      $('#auth').hidden = true;
      $('#member').hidden = false;
      await refresh();
    }
  });
};
$('#logout').onclick = () => {
  token = undefined;
  $('#items').replaceChildren();
  $('#member').hidden = true;
  $('#auth').hidden = false;
  $('#message').textContent = '';
};
$('#add').onsubmit = event => {
  event.preventDefault();
  const form = event.currentTarget;
  run(async () => {
    await api('/bookmarks/', {body: Object.fromEntries(new FormData(form))});
    form.reset();
    await refresh();
  });
};
