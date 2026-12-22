/* TechPulse configuration UI. No build step, no dependencies.
 * All server data is inserted as text nodes, never as HTML. */
'use strict';

// ── Helpers ──────────────────────────────────────────────────────────────────

function h(tag, attrs, ...children) {
  const el = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs || {})) {
    if (value === null || value === undefined || value === false) continue;
    if (key === 'class') el.className = value;
    else if (key === 'style') el.style.cssText = value; // CSSOM is allowed by the CSP; style attributes are not
    else if (key.startsWith('on') && typeof value === 'function') el.addEventListener(key.slice(2), value);
    else if (key === 'value') el.value = value;
    else if (key === 'checked') el.checked = Boolean(value);
    else if (value === true) el.setAttribute(key, '');
    else el.setAttribute(key, String(value));
  }
  for (const child of children.flat(Infinity)) {
    if (child === null || child === undefined || child === false) continue;
    el.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return el;
}

function safeUrl(url) {
  return typeof url === 'string' && /^https?:\/\//i.test(url) ? url : '#';
}

function extLink(url, text) {
  return h('a', { href: safeUrl(url), target: '_blank', rel: 'noopener noreferrer' }, text);
}

class ApiError extends Error {
  constructor(message, status, data) {
    super(message);
    this.status = status;
    this.data = data;
  }
}

function detailText(data) {
  if (!data) return '';
  if (typeof data.detail === 'string') return data.detail;
  if (Array.isArray(data.detail)) {
    return data.detail.map((d) => `${(d.loc || []).slice(1).join('.')}: ${d.msg}`).join('; ');
  }
  return '';
}

async function api(method, path, body) {
  const options = { method, headers: {}, credentials: 'same-origin' };
  if (body !== undefined) {
    options.headers['Content-Type'] = 'application/json';
    options.body = JSON.stringify(body);
  }
  let response;
  try {
    response = await fetch(path, options);
  } catch (err) {
    throw new ApiError('Cannot reach the server. Check your connection.', 0, null);
  }
  let data = null;
  try { data = await response.json(); } catch (err) { /* empty or non-JSON body */ }
  if (response.status === 401 && !path.startsWith('/api/auth/')) {
    showLogin();
    throw new ApiError('Sign in required.', 401, data);
  }
  if (!response.ok) throw new ApiError(detailText(data) || `Request failed (HTTP ${response.status}).`, response.status, data);
  return data;
}

function toast(message, kind = 'ok') {
  const el = h('div', { class: `toast ${kind}` }, message);
  document.getElementById('toasts').append(el);
  setTimeout(() => el.remove(), kind === 'error' ? 8000 : 4000);
}

async function withBusy(button, fn) {
  const label = button.textContent;
  button.disabled = true;
  button.textContent = 'Working…';
  try {
    return await fn();
  } catch (err) {
    if (err.status !== 401) toast(err.message, 'error');
    return undefined;
  } finally {
    button.disabled = false;
    button.textContent = label;
  }
}

function relTime(iso) {
  if (!iso) return 'never';
  const seconds = (new Date(iso).getTime() - Date.now()) / 1000;
  const abs = Math.abs(seconds);
  const units = [[60, 'second', 1], [3600, 'minute', 60], [86400, 'hour', 3600], [604800, 'day', 86400], [Infinity, 'week', 604800]];
  const [, unit, size] = units.find(([limit]) => abs < limit);
  const value = Math.round(seconds / size);
  return new Intl.RelativeTimeFormat(undefined, { numeric: 'auto' }).format(value, unit);
}

function fmtDate(iso) {
  return iso ? new Date(iso).toLocaleString(undefined, { dateStyle: 'medium', timeStyle: 'short' }) : '';
}

function duration(run) {
  if (!run.started_at) return '';
  const end = run.finished_at ? new Date(run.finished_at) : new Date();
  const s = Math.max(0, Math.round((end - new Date(run.started_at)) / 1000));
  return s < 60 ? `${s}s` : `${Math.floor(s / 60)}m ${s % 60}s`;
}

const STATUS_KIND = {
  succeeded: 'ok', delivered: 'ok', ready: 'info', ok: 'ok', not_modified: 'ok',
  running: 'info', queued: 'info', failed: 'err', error: 'err', interrupted: 'warn', skipped: 'warn',
  rejected: 'muted', empty: 'warn',
};

function badge(text, kind) {
  return h('span', { class: `badge ${kind || STATUS_KIND[text] || ''}` }, String(text).replace(/_/g, ' '));
}

function score(value) {
  return value === null || value === undefined ? '' : Number(value).toFixed(1);
}

function pageHead(title, subtitle, ...actions) {
  return h('div', { class: 'page-head' },
    h('div', null, h('h1', null, title), subtitle ? h('p', { class: 'muted' }, subtitle) : null),
    actions.length ? h('div', { class: 'btn-row' }, actions) : null);
}

function resultBox(result) {
  return h('div', { class: `result ${result.ok ? 'ok' : 'err'}` },
    h('strong', null, result.message),
    result.details && result.details.length ? h('ul', null, result.details.map((d) => h('li', null, d))) : null);
}

// Tag editor for list settings.
function tagEditor(initial, placeholder) {
  let values = [...(initial || [])];
  const input = h('input', { type: 'text', placeholder: placeholder || 'Type and press Enter' });
  const box = h('div', { class: 'tags' });
  const listeners = [];
  const changed = () => listeners.forEach((fn) => fn());

  function render() {
    box.replaceChildren(...values.map((v, i) => h('span', { class: 'chip' }, v,
      h('button', { type: 'button', 'aria-label': `Remove ${v}`, onclick: () => { values.splice(i, 1); render(); changed(); } }, '×'))), input);
  }
  function addFromInput() {
    const parts = input.value.split(',').map((s) => s.trim()).filter(Boolean);
    for (const p of parts) if (!values.some((v) => v.toLowerCase() === p.toLowerCase())) values.push(p);
    input.value = '';
    render();
    input.focus();
    if (parts.length) changed();
  }
  input.addEventListener('keydown', (e) => {
    if (e.key === 'Enter' || e.key === ',') { e.preventDefault(); addFromInput(); }
    else if (e.key === 'Backspace' && !input.value && values.length) { values.pop(); render(); changed(); }
  });
  input.addEventListener('blur', () => { if (input.value.trim()) addFromInput(); });
  box.addEventListener('click', (e) => { if (e.target === box) input.focus(); });
  render();
  return {
    el: box,
    get value() { return input.value.trim() ? [...values, ...input.value.split(',').map((s) => s.trim()).filter(Boolean)] : [...values]; },
    onChange(fn) { listeners.push(fn); },
  };
}

// ── App shell ────────────────────────────────────────────────────────────────

const app = document.getElementById('app');
let refreshTimer = null;
let currentVersion = '';

function setRefresh(fn, ms) {
  clearInterval(refreshTimer);
  refreshTimer = fn ? setInterval(() => { if (!document.hidden) fn(); }, ms) : null;
}

function showLogin(passwordConfigured = true) {
  setRefresh(null);
  document.getElementById('topbar').hidden = true;
  const password = h('input', { type: 'password', id: 'password', autocomplete: 'current-password', required: true });
  const error = h('p', { class: 'error', hidden: true });
  const button = h('button', { class: 'btn', type: 'submit' }, 'Sign in');
  const form = h('form', {
    class: 'card',
    onsubmit: async (e) => {
      e.preventDefault();
      error.hidden = true;
      button.disabled = true;
      try {
        await api('POST', '/api/auth/login', { password: password.value });
        start();
      } catch (err) {
        error.textContent = err.message;
        error.hidden = false;
        password.select();
      } finally {
        button.disabled = false;
      }
    },
  },
  h('div', { class: 'field' }, h('label', { for: 'password' }, 'Admin password'), password),
  error, button);
  if (!passwordConfigured) {
    form.replaceChildren(h('h2', null, 'Sign-in is not set up'),
      h('p', null, 'Set ADMIN_PASSWORD in the server\'s .env file and restart the app container.'));
  }
  app.replaceChildren(h('div', { class: 'login' },
    h('div', { class: 'brand' }, 'TechPulse'), form));
  if (passwordConfigured) password.focus();
}

const PAGES = { dashboard: renderDashboard, feeds: renderFeeds, interests: renderInterests, articles: renderArticles, runs: renderRuns, settings: renderSettings };

async function route() {
  const [page, arg] = (location.hash.replace(/^#\/?/, '') || 'dashboard').split('/');
  const render = PAGES[page] || renderDashboard;
  document.querySelectorAll('#nav a').forEach((a) => a.classList.toggle('active', a.dataset.page === page));
  setRefresh(null);
  app.replaceChildren(h('p', { class: 'muted loading' }, 'Loading…'));
  try {
    await render(arg);
  } catch (err) {
    if (err.status === 401) return;
    app.replaceChildren(h('div', { class: 'card' }, h('h2', null, 'Something went wrong'), h('p', null, err.message),
      h('button', { class: 'btn ghost', onclick: route }, 'Try again')));
  }
}

async function start() {
  let state;
  try {
    state = await api('GET', '/api/auth/state');
  } catch (err) {
    app.replaceChildren(h('div', { class: 'card' }, h('h2', null, 'Server unavailable'), h('p', null, err.message)));
    return;
  }
  currentVersion = state.version;
  if (!state.authenticated) { showLogin(state.password_configured); return; }
  document.getElementById('topbar').hidden = false;
  route();
}

document.getElementById('logout').addEventListener('click', async () => {
  try { await api('POST', '/api/auth/logout', {}); } catch (err) { /* already signed out */ }
  showLogin();
});
window.addEventListener('hashchange', route);
document.addEventListener('DOMContentLoaded', start);

// ── Dashboard ────────────────────────────────────────────────────────────────

function healthItem(title, state, detail) {
  return h('div', { class: 'tile health' }, h('span', { class: `dot ${state}` }),
    h('div', null, h('div', { class: 'title' }, title), h('div', { class: 'sub' }, detail)));
}

function jobRow(job, refresh) {
  const last = job.last_run;
  const active = job.active_run;
  let action;
  if (active) action = badge(active.status);
  else {
    action = h('button', {
      class: 'btn small ghost', type: 'button', disabled: Boolean(job.blocked_reason), title: job.blocked_reason || '',
      onclick: (e) => withBusy(e.currentTarget, async () => {
        const res = await api('POST', `/api/jobs/${job.name}/run`, {});
        toast(res.message, 'info');
        refresh();
      }),
    }, 'Run now');
  }
  return h('tr', null,
    h('td', null, h('div', { class: 'cell-title' }, job.label), h('div', { class: 'cell-sub' }, job.description)),
    h('td', null, last ? [badge(last.status), ' ', h('span', { class: 'muted small', title: fmtDate(last.finished_at) }, relTime(last.finished_at))] : h('span', { class: 'muted' }, 'Never run'),
      last && last.error ? h('div', { class: 'cell-sub' }, last.error.slice(0, 160)) : null),
    h('td', null, job.scheduled ? (job.next_run ? h('span', { title: fmtDate(job.next_run) }, relTime(job.next_run)) : h('span', { class: 'muted' }, job.blocked_reason ? 'Not configured' : 'Off')) : h('span', { class: 'muted' }, 'Manual only')),
    h('td', { class: 'num' }, action));
}

async function renderDashboard() {
  const s = await api('GET', '/api/status');
  const a = s.articles;
  const worker = s.worker;
  const issues = s.issues.length
    ? h('ul', { class: 'issues' }, s.issues.map((i) => h('li', { class: `issue ${i.level}` }, h('span', { class: 'lvl' }, i.level), h('span', null, i.message))))
    : h('p', { class: 'muted' }, 'No problems found. Everything needed to collect, analyse and send digests is set up.');

  app.replaceChildren(
    pageHead('Dashboard', `TechPulse ${s.version}`,
      h('button', { class: 'btn', type: 'button', onclick: (e) => withBusy(e.currentTarget, async () => {
        const res = await api('POST', '/api/jobs/pipeline/run', {});
        toast(res.message, 'info');
        renderDashboard();
      }) }, 'Run pipeline now')),
    h('div', { class: 'grid cols-4' },
      healthItem('Database', s.database.ok ? 'ok' : 'err', s.database.ok ? `pgvector ${s.database.pgvector || '?'} · schema ${s.database.schema}` : 'Unreachable'),
      healthItem('Worker', worker.ok ? 'ok' : 'err', worker.ok ? (worker.current_job ? `Running ${worker.current_job}` : `Idle · seen ${worker.age_seconds}s ago`) : (worker.seen ? `Last seen ${worker.age_seconds}s ago` : 'Never seen')),
      healthItem('AI provider', s.ai_configured ? 'ok' : 'err', s.ai_configured ? `${s.llm_24h.calls} calls today · ${s.llm_24h.failures} failed` : 'No API key'),
      healthItem('Delivery', s.delivery_channels.length ? 'ok' : 'warn', s.delivery_channels.length ? s.delivery_channels.join(' and ') : 'No channel')),
    h('div', { class: 'card' }, h('h2', null, 'Configuration'), issues),
    h('div', { class: 'grid cols-6' },
      [['Waiting for analysis', a.queued, `${a.collected_24h} collected today`], ['Ready for digest', a.ready, ''],
        ['Delivered', a.delivered, `${a.delivered_7d} in the last 7 days`], ['Rejected', a.rejected, ''],
        ['Failed', a.failed, a.failed ? 'See Articles' : ''], ['Active feeds', s.feeds.active, s.feeds.failing ? `${s.feeds.failing} failing` : `${s.feeds.total} total`]]
        .map(([label, value, sub]) => h('div', { class: 'tile' }, h('div', { class: 'label' }, label), h('div', { class: 'value' }, value), h('div', { class: 'sub' }, sub)))),
    h('div', { class: 'card' }, h('h2', null, 'Jobs'),
      h('div', { class: 'table-wrap' }, h('table', null,
        h('thead', null, h('tr', null, h('th', null, 'Job'), h('th', null, 'Last run'), h('th', null, 'Next run'), h('th', null, ''))),
        h('tbody', null, s.jobs.map((j) => jobRow(j, renderDashboard))))),
      h('p', { class: 'muted small', style: 'margin:10px 0 0' }, `AI usage in the last 24 hours: ${s.llm_24h.calls} calls, ${Number(s.llm_24h.tokens).toLocaleString()} tokens.`)),
  );
  setRefresh(async () => { if (location.hash.startsWith('#/dashboard') || !location.hash) { try { await renderDashboard(); } catch (err) { /* keep last view */ } } }, 10000);
}

// ── Feeds ────────────────────────────────────────────────────────────────────

async function renderFeeds() {
  const { feeds } = await api('GET', '/api/feeds');
  const url = h('input', { type: 'url', id: 'feed-url', placeholder: 'https://example.com/feed.xml', required: true });
  const name = h('input', { type: 'text', id: 'feed-name', placeholder: 'Optional: uses the feed title' });
  const check = h('input', { type: 'checkbox', checked: true, id: 'feed-check' });
  const testOut = h('div');
  const addBtn = h('button', { class: 'btn', type: 'submit' }, 'Add feed');
  const testBtn = h('button', { class: 'btn ghost', type: 'button', onclick: (e) => withBusy(e.currentTarget, async () => {
    if (!url.value) { url.focus(); return; }
    testOut.replaceChildren(resultBox(await api('POST', '/api/feeds/test', { url: url.value })));
  }) }, 'Test');
  const form = h('form', {
    onsubmit: (e) => {
      e.preventDefault();
      withBusy(addBtn, async () => {
        const res = await api('POST', '/api/feeds', { url: url.value, name: name.value, validate: check.checked });
        toast(`Added ${res.feed.name}.`);
        renderFeeds();
      });
    },
  },
  h('div', { class: 'inline-form' },
    h('div', null, h('label', { for: 'feed-url' }, 'Feed URL'), url),
    h('div', null, h('label', { for: 'feed-name' }, 'Name'), name),
    h('div', { class: 'btn-row' }, testBtn, addBtn)),
  h('label', { class: 'check', style: 'margin-top:10px' }, check, 'Check that the URL is a working feed before adding it'),
  testOut);

  const importText = h('textarea', { placeholder: 'One feed per line:\nhttps://example.com/feed.xml\nMy Blog | https://blog.example.com/rss' });
  const importBtn = h('button', { class: 'btn ghost', type: 'button', onclick: (e) => withBusy(e.currentTarget, async () => {
    const res = await api('POST', '/api/feeds/import', { text: importText.value });
    toast(`Added ${res.added}, already present ${res.existing}${res.invalid.length ? `, ${res.invalid.length} invalid line(s)` : ''}.`, res.invalid.length ? 'info' : 'ok');
    renderFeeds();
  }) }, 'Import');

  const rows = feeds.map((f) => {
    const toggle = h('input', { type: 'checkbox', checked: f.is_active, 'aria-label': `Active: ${f.name}`, onchange: async (e) => {
      try {
        await api('PATCH', `/api/feeds/${f.id}`, { is_active: e.target.checked });
        toast(e.target.checked ? `${f.name} enabled.` : `${f.name} paused.`);
      } catch (err) { e.target.checked = !e.target.checked; toast(err.message, 'error'); }
    } });
    const nameCell = h('td', null, h('div', { class: 'cell-title' }, f.name), h('a', { class: 'cell-sub truncate', href: safeUrl(f.url), target: '_blank', rel: 'noopener noreferrer', title: f.url }, f.url));
    const rename = h('button', { class: 'link-btn', type: 'button', onclick: async () => {
      const next = prompt('Feed name', f.name);
      if (next === null || next.trim() === f.name) return;
      try { await api('PATCH', `/api/feeds/${f.id}`, { name: next.trim() }); toast('Renamed.'); renderFeeds(); } catch (err) { toast(err.message, 'error'); }
    } }, 'Rename');
    const remove = h('button', { class: 'btn danger small', type: 'button', onclick: async (e) => {
      if (!confirm(`Delete ${f.name}? Its articles stay in the archive.`)) return;
      await withBusy(e.currentTarget, async () => { await api('DELETE', `/api/feeds/${f.id}`); toast(`Deleted ${f.name}.`); renderFeeds(); });
    } }, 'Delete');
    const status = f.last_status ? badge(f.last_status) : h('span', { class: 'muted' }, 'Not fetched yet');
    return h('tr', null, nameCell,
      h('td', null, status, f.consecutive_failures ? h('div', { class: 'cell-sub' }, `${f.consecutive_failures} failure(s) in a row`) : null,
        f.last_error ? h('div', { class: 'cell-sub', title: f.last_error }, f.last_error.slice(0, 80)) : null),
      h('td', { title: fmtDate(f.last_fetched_at) }, relTime(f.last_fetched_at)),
      h('td', { class: 'num' }, `${f.delivered} / ${f.ready} / ${f.rejected}`),
      h('td', { class: 'num' }, Number(f.quality).toFixed(2)),
      h('td', null, toggle),
      h('td', { class: 'num' }, h('div', { class: 'btn-row', style: 'justify-content:flex-end' }, rename, remove)));
  });

  app.replaceChildren(
    pageHead('Feeds', 'RSS and Atom sources. Paused feeds are skipped by the collector.'),
    h('div', { class: 'card' }, h('h2', null, 'Add a feed'), form,
      h('details', { style: 'margin-top:16px' }, h('summary', null, 'Import several feeds'), importText, h('div', { class: 'btn-row', style: 'margin-top:8px' }, importBtn))),
    h('div', { class: 'card' }, h('h2', null, `Your feeds (${feeds.length})`),
      feeds.length ? h('div', { class: 'table-wrap' }, h('table', null,
        h('thead', null, h('tr', null, h('th', null, 'Feed'), h('th', null, 'Last fetch'), h('th', null, 'When'),
          h('th', { class: 'num', title: 'Delivered / ready / rejected articles' }, 'Articles'), h('th', { class: 'num', title: 'Share of delivered articles with positive feedback, smoothed' }, 'Quality'), h('th', null, 'Active'), h('th', null, ''))),
        h('tbody', null, rows)))
        : h('p', { class: 'empty' }, 'No feeds yet. Add one above to start collecting.')),
  );
}

// ── Settings forms ───────────────────────────────────────────────────────────

let settingsCache = null;

function timezoneList() {
  try { return Intl.supportedValuesOf('timeZone'); } catch (err) { return ['UTC']; }
}

function buildField(field, state) {
  const id = `f-${field.key}`;
  const wrap = h('div', { class: 'field' });
  const error = h('div', { class: 'error', hidden: true });
  let control;
  let read;

  if (field.type === 'bool') {
    const input = h('input', { type: 'checkbox', id, checked: field.value });
    control = h('label', { class: 'check', for: id }, input, field.label);
    read = () => input.checked;
    input.addEventListener('change', () => state.touch(field.key));
  } else if (field.type === 'list') {
    const editor = tagEditor(field.value, 'Type a topic and press Enter');
    control = editor.el;
    read = () => editor.value;
    editor.onChange(() => state.touch(field.key));
  } else if (field.secret) {
    const input = h('input', { type: 'password', id, autocomplete: 'new-password', spellcheck: 'false',
      placeholder: field.is_set ? `Saved (${field.hint}). Type to replace.` : (field.placeholder || 'Not set') });
    const clear = h('input', { type: 'checkbox' });
    control = h('div', null, input, field.is_set && field.source === 'saved'
      ? h('label', { class: 'check small', style: 'margin-top:6px' }, clear, 'Remove the saved value') : null);
    input.addEventListener('input', () => state.touch(field.key));
    clear.addEventListener('change', () => { input.disabled = clear.checked; state.touch(field.key); });
    read = () => (clear.checked ? '' : input.value);
    state.secretTyped[field.key] = () => clear.checked || input.value !== '';
  } else {
    const attrs = { id, value: field.value ?? '', placeholder: field.placeholder || '', spellcheck: 'false' };
    if (field.type === 'int' || field.type === 'float') {
      Object.assign(attrs, { type: 'number', min: field.min ?? null, max: field.max ?? null, step: field.type === 'int' ? 1 : (field.max <= 1 ? 0.01 : 0.1) });
    } else {
      attrs.type = field.type === 'url' ? 'url' : 'text';
    }
    if (field.type === 'timezone') attrs.list = 'tz-list';
    const input = h('input', attrs);
    control = input;
    input.addEventListener('input', () => state.touch(field.key));
    read = () => {
      if (field.type === 'int' || field.type === 'float') return input.value === '' ? input.value : Number(input.value);
      return input.value;
    };
    if (field.type === 'timezone' && !document.getElementById('tz-list')) {
      document.body.append(h('datalist', { id: 'tz-list' }, timezoneList().map((z) => h('option', { value: z }))));
    }
  }

  const source = { saved: 'Saved here', env: 'From .env', default: 'Default', error: 'Unreadable' }[field.source] || field.source;
  const meta = h('div', { class: 'field-meta' },
    h('span', { class: `badge ${field.source === 'saved' ? 'info' : field.source === 'error' ? 'err' : ''}` }, source),
    field.source === 'saved' ? h('button', { class: 'link-btn', type: 'button', onclick: () => state.reset(field.key) },
      field.secret ? 'Use .env or default' : 'Reset to default') : null);

  if (field.type === 'bool') wrap.append(h('div', { class: 'field-head' }, control, meta));
  else wrap.append(h('div', { class: 'field-head' }, h('label', { for: id }, field.label), meta), control);
  if (field.help) wrap.append(h('div', { class: 'help' }, field.help));
  if (field.type !== 'bool' && !field.secret && field.default !== null && field.default !== undefined && field.default !== '' && !(Array.isArray(field.default) && !field.default.length)) {
    wrap.append(h('div', { class: 'help' }, `Default: ${Array.isArray(field.default) ? field.default.join(', ') : field.default}`));
  }
  wrap.append(error);
  state.readers[field.key] = read;
  state.errors[field.key] = (msg) => {
    wrap.classList.toggle('invalid', Boolean(msg));
    error.textContent = msg || '';
    error.hidden = !msg;
  };
  return wrap;
}

function groupForm(group, onSaved) {
  const state = {
    readers: {}, errors: {}, secretTyped: {}, dirty: new Set(),
    touch(key) { this.dirty.add(key); saveBtn.disabled = false; },
    async reset(key) {
      await save({ [key]: null }, `Reset ${group.fields.find((f) => f.key === key).label}.`);
    },
    changes(forTest = false) {
      const out = {};
      for (const f of group.fields) {
        if (f.secret) {
          if (this.secretTyped[f.key] && this.secretTyped[f.key]()) out[f.key] = this.readers[f.key]();
        } else if (forTest || this.dirty.has(f.key)) {
          out[f.key] = this.readers[f.key]();
        }
      }
      return out;
    },
  };
  const result = h('div');
  const saveBtn = h('button', { class: 'btn', type: 'submit', disabled: true }, 'Save');

  async function save(values, message) {
    Object.values(state.errors).forEach((fn) => fn(null));
    try {
      const res = await api('PUT', `/api/settings/${group.key}`, { values });
      toast(message || `${group.label} saved.`);
      onSaved(res.group);
    } catch (err) {
      if (err.status === 422 && err.data && err.data.errors) {
        for (const [key, msg] of Object.entries(err.data.errors)) (state.errors[key] || (() => {}))(msg);
        toast('Some values need fixing.', 'error');
      } else if (err.status !== 401) {
        toast(err.message, 'error');
      }
    }
  }

  const fields = group.fields.map((f) => buildField(f, state));
  const testBtn = group.test ? h('button', { class: 'btn ghost', type: 'button', onclick: (e) => withBusy(e.currentTarget, async () => {
    result.replaceChildren(h('p', { class: 'muted small' }, 'Testing…'));
    try {
      result.replaceChildren(resultBox(await api('POST', `/api/settings/${group.key}/test`, { values: state.changes(true) })));
    } catch (err) {
      if (err.status === 422 && err.data && err.data.errors) {
        for (const [key, msg] of Object.entries(err.data.errors)) (state.errors[key] || (() => {}))(msg);
      }
      result.replaceChildren(resultBox({ ok: false, message: err.message }));
    }
  }) }, 'Test connection') : null;

  return h('form', {
    class: 'card', novalidate: true,
    onsubmit: (e) => {
      e.preventDefault();
      const values = state.changes();
      if (!Object.keys(values).length) { toast('Nothing changed.', 'info'); return; }
      withBusy(saveBtn, () => save(values));
    },
  },
  h('h2', null, group.label), h('p', { class: 'muted' }, group.description),
  fields,
  h('div', { class: 'btn-row' }, saveBtn, testBtn),
  result);
}

async function loadSettings() {
  settingsCache = (await api('GET', '/api/settings')).groups;
  return settingsCache;
}

async function renderSettings(selected) {
  const groups = (await loadSettings()).filter((g) => g.page === 'settings');
  const current = groups.find((g) => g.key === selected) || groups[0];
  const holder = h('div');
  const show = (group) => holder.replaceChildren(groupForm(group, (updated) => show(updated)));
  show(current);
  app.replaceChildren(
    pageHead('Settings', 'Changes apply to the next job without a restart. Values from .env are used until you save your own.'),
    h('div', { class: 'split' },
      h('nav', { class: 'side-nav', 'aria-label': 'Settings sections' },
        groups.map((g) => h('a', { href: `#/settings/${g.key}`, class: g.key === current.key ? 'active' : '' }, g.label))),
      holder));
}

async function renderInterests() {
  const group = (await loadSettings()).find((g) => g.key === 'interests');
  const holder = h('div');
  const show = (g) => holder.replaceChildren(groupForm(g, (updated) => show(updated)));
  show(group);
  app.replaceChildren(
    pageHead('Interests', 'Tell TechPulse what you care about. Matching is case-insensitive and works on words or phrases.'),
    holder,
    h('div', { class: 'card' }, h('h2', null, 'How these are used'),
      h('ul', null,
        h('li', null, 'Tracked topics are given to the AI, which scores each article for relevance to them, and are matched against the topics it extracts.'),
        h('li', null, 'Blocked keywords drop an article before any AI call when they appear in its title or text.'),
        h('li', null, 'Priority topics add a boost to the score of matching articles.'),
        h('li', null, 'Like, Dislike and Save in your digests also teach the ranking what you prefer.'))));
}

// ── Articles ─────────────────────────────────────────────────────────────────

const articleFilters = { status: '', q: '', min_score: '' };

function articleActions(a, refresh) {
  const buttons = [];
  const feedback = (signal, label) => h('button', { class: 'btn ghost small', type: 'button', onclick: (e) => withBusy(e.currentTarget, async () => {
    await api('POST', `/api/articles/${a.id}/feedback`, { signal });
    toast(`${label} recorded.`);
    refresh();
  }) }, label);
  if (a.status === 'ready' || a.status === 'delivered') {
    buttons.push(feedback('more_like_this', 'Like'), feedback('less_like_this', 'Dislike'), feedback('saved', 'Save'));
  }
  if (a.status === 'rejected' || a.status === 'failed') {
    buttons.push(h('button', { class: 'btn ghost small', type: 'button', onclick: (e) => withBusy(e.currentTarget, async () => {
      await api('POST', `/api/articles/${a.id}/requeue`, {});
      toast('Queued for analysis in the next pipeline run.');
      refresh();
    }) }, 'Analyse again'));
  }
  return h('div', { class: 'btn-row', style: 'justify-content:flex-end' }, buttons);
}

function articleRow(a, refresh) {
  const notes = [];
  if (a.reject_reason) notes.push(`Rejected: ${a.reject_reason}`);
  if (a.last_error) notes.push(`Error (${a.attempts} attempt${a.attempts === 1 ? '' : 's'}): ${a.last_error}`);
  if (a.signals && a.signals.length) notes.push(`Feedback: ${a.signals.join(', ').replace(/_/g, ' ')}`);
  const scoreTitle = [a.llm_score !== null ? `AI relevance ${score(a.llm_score)}` : null,
    a.novelty_score !== null ? `novelty ${Number(a.novelty_score).toFixed(2)}` : null,
    a.source_quality !== null ? `source ${Number(a.source_quality).toFixed(2)}` : null].filter(Boolean).join(', ');
  return h('tr', null,
    h('td', null, h('div', { class: 'cell-title' }, extLink(a.url, a.title)),
      a.summary ? h('div', { class: 'cell-sub' }, a.summary) : null,
      notes.map((n) => h('div', { class: 'cell-sub' }, n))),
    h('td', null, a.source || ''),
    h('td', null, badge(a.status)),
    h('td', { class: 'num', title: scoreTitle }, score(a.score)),
    h('td', { title: fmtDate(a.created_at) }, relTime(a.created_at)),
    h('td', { class: 'num' }, articleActions(a, refresh)));
}

async function renderArticles() {
  let offset = 0;
  const body = h('tbody');
  const count = h('span', { class: 'muted small' });
  const more = h('button', { class: 'btn ghost', type: 'button', hidden: true }, 'Load more');

  async function load(reset) {
    if (reset) { offset = 0; body.replaceChildren(); }
    const params = new URLSearchParams({ limit: '50', offset: String(offset) });
    for (const [k, v] of Object.entries(articleFilters)) if (v !== '') params.set(k, v);
    const res = await api('GET', `/api/articles?${params}`);
    const refresh = () => load(true);
    res.articles.forEach((a) => body.append(articleRow(a, refresh)));
    offset += res.articles.length;
    count.textContent = `${res.total} article${res.total === 1 ? '' : 's'}`;
    more.hidden = offset >= res.total;
    if (!res.total) body.append(h('tr', null, h('td', { colspan: 6, class: 'empty' }, 'No articles match.')));
  }
  more.addEventListener('click', (e) => withBusy(e.currentTarget, () => load(false)));

  const status = h('select', { id: 'f-status', onchange: () => { articleFilters.status = status.value; load(true); } },
    [['', 'All'], ['queued', 'Waiting'], ['ready', 'Ready'], ['delivered', 'Delivered'], ['rejected', 'Rejected'], ['failed', 'Failed']]
      .map(([v, label]) => h('option', { value: v, selected: articleFilters.status === v }, label)));
  let timer;
  const search = h('input', { type: 'text', id: 'f-q', placeholder: 'Title or source', value: articleFilters.q,
    oninput: () => { clearTimeout(timer); timer = setTimeout(() => { articleFilters.q = search.value; load(true); }, 300); } });
  const minScore = h('input', { type: 'number', id: 'f-min', min: 0, max: 10, step: 0.5, value: articleFilters.min_score,
    onchange: () => { articleFilters.min_score = minScore.value; load(true); } });

  const question = h('input', { type: 'text', id: 'ask', placeholder: 'For example: what changed in Python packaging this month?', maxlength: 500 });
  const answer = h('div');
  const askBtn = h('button', { class: 'btn', type: 'submit' }, 'Ask');
  const askForm = h('form', { onsubmit: (e) => {
    e.preventDefault();
    if (question.value.trim().length < 3) { question.focus(); return; }
    withBusy(askBtn, async () => {
      answer.replaceChildren(h('p', { class: 'muted' }, 'Searching your archive…'));
      try {
        const res = await api('POST', '/api/ask', { question: question.value });
        answer.replaceChildren(h('div', { class: 'answer', style: 'margin-top:12px' }, res.answer),
          res.sources.length ? h('ol', { class: 'sources' }, res.sources.map((s) => h('li', null, extLink(s.url, s.title),
            h('span', { class: 'muted small' }, ` · similarity ${s.similarity}${s.published_at ? ` · ${s.published_at.slice(0, 10)}` : ''}`)))) : null);
      } catch (err) {
        answer.replaceChildren(resultBox({ ok: false, message: err.message }));
      }
    });
  } }, h('div', { class: 'inline-form', style: 'grid-template-columns: 1fr auto' }, h('div', null, h('label', { for: 'ask' }, 'Ask your archive'), question), askBtn));

  app.replaceChildren(
    pageHead('Articles', 'Everything the pipeline has seen, with the reason for each decision.'),
    h('div', { class: 'card' }, askForm, answer),
    h('div', { class: 'card' },
      h('div', { class: 'filters' },
        h('div', null, h('label', { for: 'f-status' }, 'Status'), status),
        h('div', { class: 'grow' }, h('label', { for: 'f-q' }, 'Search'), search),
        h('div', null, h('label', { for: 'f-min' }, 'Minimum score'), minScore),
        count),
      h('div', { class: 'table-wrap' }, h('table', null,
        h('thead', null, h('tr', null, h('th', null, 'Article'), h('th', null, 'Source'), h('th', null, 'Status'), h('th', { class: 'num' }, 'Score'), h('th', null, 'Collected'), h('th', null, ''))),
        body)),
      h('div', { class: 'btn-row', style: 'justify-content:center;margin-top:12px' }, more)));
  await load(true);
}

// ── Runs ─────────────────────────────────────────────────────────────────────

let runsJob = '';

async function renderRuns() {
  const body = h('tbody');
  const open = new Set();

  async function load() {
    const res = await api('GET', `/api/runs?limit=100${runsJob ? `&job=${encodeURIComponent(runsJob)}` : ''}`);
    body.replaceChildren();
    for (const r of res.runs) {
      const details = h('tr', { hidden: !open.has(r.id) }, h('td', { colspan: 7 }, h('pre', null, JSON.stringify(r.stats, null, 2))));
      const row = h('tr', { class: 'clickable', onclick: () => { details.hidden = !details.hidden; if (details.hidden) open.delete(r.id); else open.add(r.id); } },
        h('td', { class: 'num' }, r.id), h('td', null, r.job), h('td', null, r.trigger), h('td', null, badge(r.status)),
        h('td', { title: fmtDate(r.started_at || r.queued_at) }, relTime(r.started_at || r.queued_at)),
        h('td', null, duration(r)),
        h('td', null, r.error ? h('span', { class: 'small', title: r.error }, r.error.slice(0, 140)) : ''));
      body.append(row, details);
    }
    if (!res.runs.length) body.append(h('tr', null, h('td', { colspan: 7, class: 'empty' }, 'No runs yet.')));
    const active = res.runs.some((r) => r.status === 'queued' || r.status === 'running');
    setRefresh(active ? () => load().catch(() => {}) : null, 4000);
  }

  const job = h('select', { id: 'runs-job', onchange: () => { runsJob = job.value; load(); } },
    [['', 'All jobs'], ['pipeline', 'Full pipeline'], ['collect', 'Collect'], ['enrich', 'Analyse'], ['deliver', 'Send digest'], ['export', 'Export'], ['purge', 'Clean up']]
      .map(([v, label]) => h('option', { value: v, selected: runsJob === v }, label)));

  app.replaceChildren(
    pageHead('Runs', 'Job history. Click a run to see its statistics.',
      h('button', { class: 'btn ghost', type: 'button', onclick: (e) => withBusy(e.currentTarget, load) }, 'Refresh')),
    h('div', { class: 'card' },
      h('div', { class: 'filters' }, h('div', null, h('label', { for: 'runs-job' }, 'Job'), job)),
      h('div', { class: 'table-wrap' }, h('table', null,
        h('thead', null, h('tr', null, h('th', { class: 'num' }, '#'), h('th', null, 'Job'), h('th', null, 'Trigger'), h('th', null, 'Status'), h('th', null, 'Started'), h('th', null, 'Duration'), h('th', null, 'Error'))),
        body))));
  await load();
}
