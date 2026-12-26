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
  const items = await api('/events/');
  $('#items').replaceChildren();
  if (!items.length) {
    const empty = document.createElement('li');
    empty.textContent = 'No events yet.';
    $('#items').append(empty);
  }
  for (const event of items) {
    const row = document.createElement('li');
    const title = document.createElement('strong');
    title.textContent = event.title + ' · ' + event.day;
    row.append(title);
    const stats = document.createElement('p');
    stats.textContent = 'Going: ' + event.counts.going + ' · Maybe: ' + event.counts.maybe +
      ' · No: ' + event.counts.no + ' · Your RSVP: ' + (event.my_status ?? 'not set');
    row.append(stats);
    for (const status of ['going', 'maybe', 'no']) {
      const button = document.createElement('button');
      button.textContent = status[0].toUpperCase() + status.slice(1);
      button.setAttribute('aria-pressed', status === event.my_status);
      button.onclick = () => run(async () => {
        await api('/events/' + event.id + '/rsvp', {body: {status}});
        await refresh();
      });
      row.append(button, ' ');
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
    await api('/events/', {body: Object.fromEntries(new FormData(form)), member: false});
    form.reset();
    if (token) await refresh();
    $('#message').textContent = 'Event created.';
  });
};
