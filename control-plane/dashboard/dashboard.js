// Apex Digital control plane: live runs from /api/stream, usage from /api/usage.
const $ = (s) => document.querySelector(s);
const el = (tag, props = {}, ...kids) => {
  const n = document.createElement(tag);
  for (const [k, v] of Object.entries(props)) {
    if (k === 'text') n.textContent = v;
    else if (k === 'dataset') Object.assign(n.dataset, v);
    else if (v !== undefined && v !== null) n.setAttribute(k, v);
  }
  for (const c of kids) if (c) n.append(c);
  return n;
};

const DONE_STEPS = new Set(['LIVE', 'DONE', 'QUALIFIED', 'APPROVED']);
const OPEN_STEPS = new Set(['PAUSED', 'ERROR', 'FALLBACK', 'DEPLOYING', 'HELD']);
const toneFor = (step) => (DONE_STEPS.has(step) ? 'done' : OPEN_STEPS.has(step) ? 'open' : '');
const fmtInt = (n) => (n == null ? 'none' : Math.round(n).toLocaleString());
const money = (n) => {
  if (n == null) return el('span', { text: 'none' });
  const [d, c] = n.toFixed(2).split('.');
  return el('span', {}, `$${Number(d).toLocaleString()}`, el('span', { class: 'c', text: `.${c}` }));
};
const STEP_NAMES = { qualify: 'Qualify', curate: 'Catalog', direct: 'Direction', code: 'Build', review: 'Finish review', fix: 'Fixes' };

// ---- the time window lives in the URL
const params = new URLSearchParams(location.search);
let windowKey = ['today', '7d', 'all'].includes(params.get('window')) ? params.get('window') : 'today';
function markWindow() {
  document.querySelectorAll('.tabs a').forEach((a) => {
    if (a.dataset.window === windowKey) a.setAttribute('aria-current', 'true');
    else a.removeAttribute('aria-current');
  });
}
document.querySelectorAll('.tabs a').forEach((a) =>
  a.addEventListener('click', (e) => {
    e.preventDefault();
    windowKey = a.dataset.window;
    history.replaceState(null, '', `?window=${windowKey}`);
    markWindow();
    if (lastUsage) renderUsage(lastUsage);
  })
);
markWindow();

// ---- start a campaign
async function launch(e) {
  e.preventDefault();
  const q = $('#q'), n = $('#n'), btn = $('#launch-btn'), note = $('#launch-note');
  if (!q.value.trim()) { q.setAttribute('aria-invalid', 'true'); q.focus(); return; }
  q.removeAttribute('aria-invalid');
  btn.disabled = true; btn.setAttribute('aria-busy', 'true'); btn.textContent = 'Starting';
  try {
    const r = await fetch(`/api/campaigns?query=${encodeURIComponent(q.value.trim())}&max_leads=${encodeURIComponent(n.value)}`, { method: 'POST' });
    if (!r.ok) throw new Error(`HTTP ${r.status}`);
    const data = await r.json();
    note.dataset.tone = 'done';
    note.textContent = `Queued "${q.value.trim()}" for up to ${data.max_leads} site${data.max_leads === 1 ? '' : 's'}. It shows under Latest run.`;
    q.value = '';
  } catch (err) {
    note.dataset.tone = 'error';
    note.textContent = `Could not start the campaign (${err.message}). Check that the control plane is running, then try again.`;
  } finally {
    btn.disabled = false; btn.removeAttribute('aria-busy'); btn.textContent = 'Run campaign';
  }
}
window.launch = launch;

// ---- usage
let lastUsage = null;
async function loadUsage() {
  try {
    const r = await fetch('/api/usage');
    if (!r.ok) throw new Error();
    lastUsage = await r.json();
    renderUsage(lastUsage);
  } catch {
    $('#by-step tbody').replaceChildren(el('tr', {}, el('td', { colspan: 5, class: 'empty', text: 'Usage could not be loaded. It refreshes every 15 seconds.' })));
  }
}

function renderUsage(u) {
  if (u.hallmark) $('#hallmark-version').textContent = `Hallmark ${u.hallmark}`;
  const t = u.totals[windowKey];
  const tally = { calls: fmtInt(t.calls), output: fmtInt(t.output), sites: fmtInt(u.sites[windowKey]) };
  document.querySelectorAll('#tally dd').forEach((dd) => {
    const k = dd.dataset.k;
    if (k === 'api_usd') dd.replaceChildren(money(t.api_usd));
    else dd.textContent = tally[k];
  });

  const steps = Object.entries(u.by_step).sort((a, b) => b[1].api_usd - a[1].api_usd);
  const max = Math.max(...steps.map(([, s]) => s.api_usd), 0);
  const body = $('#by-step tbody');
  if (!steps.length) {
    body.replaceChildren(el('tr', {}, el('td', { colspan: 5, class: 'empty', text: 'No Claude calls in the last 7 days. They appear here, by step, once a campaign runs.' })));
  } else {
    body.replaceChildren(...steps.map(([step, s]) => {
      const bar = el('span', { class: 'share' });
      bar.style.setProperty('--share', max ? (s.api_usd / max).toFixed(3) : 0);
      const cost = el('td', { class: 'r' }, money(s.api_usd), bar);
      return el('tr', {},
        el('td', { text: STEP_NAMES[step] || step }),
        el('td', { class: 'model', text: u.models[step] || '' }),
        el('td', { class: 'r', text: fmtInt(s.calls) }),
        el('td', { class: 'r', text: fmtInt(s.output) }),
        cost);
    }));
  }

  const ps = u.per_site_7d;
  $('#per-site').replaceChildren(...(ps.calls == null
    ? ['No site published in the last 7 days yet.']
    : [el('b', { text: fmtInt(ps.calls) }), ' Claude calls, ', el('b', { text: fmtInt(ps.output) }), ' tokens out and ', el('b', {}, money(ps.api_usd)), ` API-equivalent per site, averaged over ${u.sites['7d']} site${u.sites['7d'] === 1 ? '' : 's'}. Skipped leads are included, because qualifying them is part of the cost.`]));

  const g = u.google[windowKey] || {};
  const searches = g.google_places_search || 0, photos = g.google_places_photo || 0;
  $('#google').replaceChildren(el('b', { text: fmtInt(searches) }), ` text search${searches === 1 ? '' : 'es'} and `, el('b', { text: fmtInt(photos) }), ` photo request${photos === 1 ? '' : 's'}. Google bills these to your Maps account at its own rates.`);

  renderRun();
}

// ---- the latest run, as Dusk's account list
let lastJobs = {};
function renderRun() {
  const pane = $('#run-pane');
  const ids = Object.keys(lastJobs);
  const latestId = ids[ids.length - 1];
  const job = latestId ? lastJobs[latestId] : null;
  const leads = (lastUsage?.leads || []).filter((l) => !job || l.job === latestId);
  const shown = job ? leads : (lastUsage?.leads || []).slice(0, 6);

  $('#run-status').textContent = job ? `${job.status.toLowerCase()}, ${job.completed} of ${job.total} built` : shown.length ? 'Recent businesses' : 'No runs yet';

  if (!job && !shown.length) {
    pane.replaceChildren(el('p', { class: 'empty', text: 'No campaigns yet. Start one above: each business the run looks at appears here with what it cost.' }));
    return;
  }
  const title = el('div', { class: 'run__top' },
    el('p', { class: 'run__query', text: job ? job.query : 'Across recent runs' }),
    el('p', { class: 'run__step', text: job ? `${job.step.toLowerCase()}` : '' }));
  const list = el('ul', { class: 'accounts', role: 'list' }, ...shown.map((l) => {
    const outcome = l.outcome || 'in progress';
    const tone = outcome === 'published' ? 'done' : /fail|stopped|pause/.test(outcome) ? 'open' : '';
    const state = el('span', { class: 'account__state', dataset: { tone }, text: outcome });
    const calls = el('small', { text: `${fmtInt(l.calls)} Claude call${l.calls === 1 ? '' : 's'}` });
    if (l.url) calls.append(', ', el('a', { href: l.url, target: '_blank', rel: 'noopener', text: 'Live site' }));
    const name = el('span', { class: 'account__name' }, el('b', { text: l.lead }), calls);
    const right = money(l.api_usd);
    return el('li', { class: 'account' },
      el('span', { class: 'account__initial', 'aria-hidden': 'true', text: (l.lead || '?').trim()[0].toUpperCase() }),
      name, state, el('span', { class: 'account__cost' }, right));
  }));
  const kids = [title, shown.length ? list : el('p', { class: 'empty', text: 'Searching for businesses. Each one appears here once it is evaluated.' })];
  if (job && (job.status === 'PAUSED' || job.status === 'FAILED')) {
    kids.push(el('p', { class: 'strip', text: job.last_message }));
  }
  pane.replaceChildren(...kids);

  const others = ids.slice(0, -1).reverse().slice(0, 3).map((id) => lastJobs[id]);
  $('#jobs').replaceChildren(...others.map((j) => el('span', {}, el('b', { text: j.query }), `: ${j.status.toLowerCase()}, ${j.completed} of ${j.total} built`)));
}

// ---- live stream
const es = new EventSource('/api/stream');
let lastStatus = '';
es.onopen = () => { $('#offline').hidden = true; };
es.onerror = () => { $('#offline').hidden = false; };
es.onmessage = (e) => {
  const { jobs, logs, metrics } = JSON.parse(e.data);
  $('#offline').hidden = true;

  $('#m-success').textContent = fmtInt(metrics.success);
  $('#m-fallback').textContent = fmtInt(metrics.fallbacks);
  $('#m-429').textContent = fmtInt(metrics.rate_limit_429);
  $('#m-429').dataset.tone = metrics.rate_limit_429 ? 'open' : '';
  $('#m-503').textContent = fmtInt(metrics.server_busy_503);
  $('#m-fail').textContent = fmtInt(metrics.hard_fails);
  $('#m-tokens').textContent = `Tokens since the daemon started: ${fmtInt(metrics.input_tokens)} in, ${fmtInt(metrics.cache_read_tokens)} read from cache, ${fmtInt(metrics.output_tokens)} out.`;

  lastJobs = jobs;
  const status = Object.values(jobs).map((j) => `${j.status}${j.completed}${j.step}`).join('|');
  if (status !== lastStatus) { lastStatus = status; loadUsage(); }
  renderRun();

  const rows = logs.map((l) => el('tr', {},
    el('td', { text: l.time }),
    el('td', { dataset: { tone: toneFor(l.step) }, text: l.step.charAt(0) + l.step.slice(1).toLowerCase().replace(/_/g, ' ') }),
    el('td', { text: l.message }),
    el('td', {}, l.preview_url ? el('a', { href: l.preview_url, target: '_blank', rel: 'noopener', text: 'Live site' }) : null)));
  $('#logs').replaceChildren(...(rows.length ? rows : [el('tr', {}, el('td', { colspan: 4, class: 'empty', text: 'No activity yet. Start a campaign above and each step shows here as it runs.' }))]));
};

// ---- pages the quality gate held back
async function loadHeld() {
  const box = $('#held-list');
  try {
    const r = await fetch('/api/held');
    if (!r.ok) throw new Error();
    const held = await r.json();
    if (!held.length) {
      box.replaceChildren(el('p', { class: 'empty', text: 'Nothing held. Pages that miss the quality bar show here instead of going live.' }));
      return;
    }
    box.replaceChildren(el('ul', { class: 'accounts', role: 'list' }, ...held.map((h) => {
      const btn = el('button', { class: 'btn btn--quiet', type: 'button', text: 'Approve' });
      btn.addEventListener('click', () => approve(h, btn));
      const why = el('small', { text: (h.reasons || []).join('; ') });
      const name = el('span', { class: 'account__name' }, el('b', { text: h.name }), why);
      if (h.preview) why.append(' ', el('a', { href: h.preview, target: '_blank', rel: 'noopener', text: 'Look at it' }));
      return el('li', { class: 'account account--held' },
        el('span', { class: 'account__initial', 'aria-hidden': 'true', text: (h.name || '?').trim()[0].toUpperCase() }),
        name, btn);
    })));
  } catch {
    box.replaceChildren(el('p', { class: 'empty', text: 'Held pages could not be loaded. This refreshes every 15 seconds.' }));
  }
}

async function approve(h, btn) {
  if (!confirm(`Publish ${h.name} as it is? Its email is prepared but still waits in Notion until you set it to Queued.`)) return;
  btn.disabled = true; btn.setAttribute('aria-busy', 'true'); btn.textContent = 'Publishing';
  try {
    const r = await fetch(`/api/held/${encodeURIComponent(h.slug)}/approve`, { method: 'POST' });
    if (!r.ok) throw new Error(`HTTP ${r.status}`);
    loadHeld();
  } catch (err) {
    btn.disabled = false; btn.removeAttribute('aria-busy'); btn.textContent = 'Approve';
    alert(`Could not publish ${h.name} (${err.message}).`);
  }
}

loadUsage();
loadHeld();
setInterval(loadUsage, 15000);
setInterval(loadHeld, 15000);
