from . import run_logs_shell as shell


DRAFT_TEXT_JS = r'''
function draftWhen(value) {
  const parsed = new Date(value || '');
  if (Number.isNaN(parsed.getTime())) return '—';
  return parsed.toLocaleString([], {weekday: 'short', month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit'});
}
function draftClock(value) {
  const parsed = new Date(value || '');
  return Number.isNaN(parsed.getTime()) ? '—' : parsed.toLocaleTimeString([], {hour: 'numeric', minute: '2-digit'});
}
function draftDuration(seconds) {
  const total = Math.max(0, Math.round(Number(seconds) || 0)), minutes = Math.floor(total / 60), rest = total % 60;
  return minutes ? `${minutes} min ${rest} s` : `${rest} s`;
}
function matchText(match) {
  if (!match) return '';
  const lines = match.lines_differ;
  const label = match.reason ? `${match.label}. ${match.reason}` : match.label;
  return lines == null ? label : `${label}, ${lines} line${lines === 1 ? '' : 's'} differ`;
}
function recordingNotes(recording) {
  const parts = [], identity = recording.job_identity;
  if (identity?.kind === 'multiple') {
    const jobs = Array.isArray(identity.jobs) ? identity.jobs.filter(job => typeof job === 'string' && job) : [];
    if (jobs.length) parts.push(`Observed jobs: ${jobs.join(', ')}`);
  } else if (identity?.kind === 'cleanup') parts.push('Cleanup recording');
  else if (identity?.kind === 'motion') parts.push('Motion recording');
  else if (identity?.kind === 'stage2') {
    const jobs = Array.isArray(identity.jobs) ? identity.jobs.filter(job => typeof job === 'string' && job) : [];
    parts.push(`Stage 2 master recording: ${jobs.join(', ')}`);
  }
  if (recording.start_job && (identity?.kind === 'multiple' ||
      String(recording.start_job).toUpperCase() !== String(recording.job || '').toUpperCase())) {
    parts.push(`First observed job: ${recording.start_job}`);
  }
  return parts;
}
function draftLine(draft) {
  const parts = [];
  if (draft.exported) parts.push(`exported ${draftWhen(draft.exported.at)} by ${draft.exported.by || 'an unknown account'}`);
  if (draft.sent) parts.push(`sent to the cell ${draftWhen(draft.sent.at)}`);
  if (draft.ran) {
    const ended = draft.ran.ended_at ? `–${draftClock(draft.ran.ended_at)}` : '';
    parts.push(`ran ${draftWhen(draft.ran.started_at)}${ended}, arc on ${draftDuration(draft.ran.arc_on_s)}`);
    parts.push(`job ${draft.job || 'Unknown job'}`);
    if (draft.thermal) {
      const rawPeak = draft.thermal.peak_c, peak = Number(rawPeak);
      const peakText = rawPeak != null && rawPeak !== '' && Number.isFinite(peak) ? `${Math.round(peak)} °C` : '—';
      const peakRange = draft.thermal.peak_range === 'above' ? ' (some pixels above range)' : '';
      const cooling = Math.max(0, Math.round(Number(draft.thermal.cooling) || 0));
      parts.push(`peak ${peakText}${peakRange} · ${cooling} cooling reading${cooling === 1 ? '' : 's'}`);
    }
  }
  parts.push(...recordingNotes(draft));
  if (draft.match) parts.push(matchText(draft.match));
  return parts.join(' · ');
}
function draftRunName(draft) {
  const parsed = new Date(draft.ran?.started_at || draft.exported?.at || '');
  const pad = value => String(value).padStart(2, '0');
  const day = Number.isNaN(parsed.getTime()) ? '' :
    ` ${parsed.getFullYear()}-${pad(parsed.getMonth() + 1)}-${pad(parsed.getDate())}`;
  return String(draft.job || 'JOB').slice(0, 29) + day;
}
'''


_DRAFTS_HTML = r'''
<section class="card"><div id="draft-filters" class="filters" role="group" aria-label="Filter drafts">
<button id="filter-all" type="button" class="secondary" data-filter="all" aria-pressed="true">All</button>
<button id="filter-runs" type="button" class="secondary" data-filter="runs" aria-pressed="false">Runs</button>
<button id="filter-exported" type="button" class="secondary" data-filter="exported" aria-pressed="false">Exported only</button>
<button id="filter-cell" type="button" class="secondary" data-filter="cell" aria-pressed="false">Ran on the cell</button>
<button id="filter-mine" type="button" class="secondary" data-filter="mine" aria-pressed="false">Mine</button>
</div>
<p class="help">Saved builds keep their own run on the Builds page. This list is for older runs and unfiled recordings; review their evidence before filing them. Export and cell-only entries cover the last 60 days.</p>
<p id="list-status" class="status" role="status" aria-live="polite"></p></section>
<div id="draft-list" class="run-list"></div>
<section id="empty-state" class="card empty" hidden><p id="empty-message">No drafts to finish.</p></section>
<details id="dismissed-panel" class="card"><summary id="dismissed-summary">Dismissed (0)</summary><div id="dismissed-list" class="run-list"></div></details>
'''

_DRAFTS_JS = r'''
const FILTERS = new Set(['all', 'runs', 'exported', 'cell', 'mine']);
const REASONS = [['dry-run', 'Dry run'], ['test', 'Test'], ['sense-only', 'Sense only'], ['mistake', 'Mistake'],
  ['other', 'Other']];
const draftState = {filter: 'all', drafts: [], dismissed: [], request: 0, signature: null, loading: false, timer: null};

function showSelectedFilter() {
  for (const button of document.querySelectorAll('button[data-filter]')) {
    button.setAttribute('aria-pressed', String(button.dataset.filter === draftState.filter));
  }
}
function visibleDrafts() {
  const filter = draftState.filter;
  return draftState.drafts.filter(draft => filter === 'all' || (filter === 'runs' && draft.kind === 'run') ||
    (filter === 'exported' && (draft.kind === 'export' || (draft.kind === 'run' && (draft.exports || []).length))) ||
    (filter === 'cell' && (draft.kind === 'cell' || (draft.kind === 'run' && (draft.cell_runs || []).length))) ||
    (filter === 'mine' && draft.mine === true));
}
function lockDrafts() {
  for (const id of ['draft-list', 'dismissed-list']) {
    for (const control of $(id).querySelectorAll('button, select, input')) {
      control.disabled = state.busy || control.dataset.empty === 'true';
    }
  }
}
function postDraft(path, body) {
  return request(path, {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)});
}
async function act(noteNode, operation, message) {
  if (state.busy) return;
  state.busy = true; lockDrafts();
  if (noteNode) note(noteNode, 'Saving…');
  try {
    const result = await operation();
    state.busy = false;
    await loadDrafts();
    status('page-status', message(result));
    status('list-status', message(result));
  } catch (error) {
    if (noteNode) note(noteNode, `Not saved: ${error.message}`, true);
    status('page-status', `Not saved: ${error.message}`, true);
  } finally {
    state.busy = false; lockDrafts();
  }
}
async function fillRuns(select, button, noteNode) {
  note(noteNode, 'Loading open runs…');
  try {
    const data = await request('/api/run-logs', {}, {status: 'open'});
    const open = (data.runs || []).filter(run => run.status === 'open');
    select.replaceChildren();
    for (const run of open) {
      const option = element('option', '', `${runName(run)} (owner ${runOwner(run) || 'unknown'})`);
      option.value = run.run; option.setAttribute('value', run.run); select.append(option);
    }
    if (open.length) select.value = open[0].run;
    button.dataset.empty = String(!open.length); lockDrafts();
    note(noteNode, open.length ? '' : 'No run is open. Use Make a run log instead.');
  } catch (error) { note(noteNode, error.message, true); }
}
function runChoice(draft) {
  const panel = element('details', 'draft-panel'), form = document.createElement('form');
  const label = element('label', '', 'Open run to add it to'), select = document.createElement('select');
  select.name = 'run'; connectLabel(label, select, 'draft-run');
  select.setAttribute('aria-label', `Open run to add it to: ${draft.job}`); label.append(select);
  const add = element('button', '', 'Add to this run'); add.type = 'submit';
  add.setAttribute('aria-label', `Add to this run: ${draft.job}`);
  const noteNode = element('p', 'status'); noteNode.setAttribute('role', 'status');
  form.append(label, element('div', 'actions', add), noteNode);
  const summary = element('summary', 'quiet', 'Add to a run');
  summary.setAttribute('aria-label', `Add to a run: ${draft.job}`); panel.append(summary, form);
  let loaded = false;
  panel.addEventListener('toggle', async () => {
    if (!panel.open || loaded) return;
    loaded = true; await fillRuns(select, add, noteNode);
  });
  form.addEventListener('submit', async event => {
    event.preventDefault();
    if (!select.value) { note(noteNode, 'Choose an open run first.', true); return; }
    await act(noteNode, () => postDraft('/api/run-logs/drafts/file', {draft: draft.id, run: select.value}),
      detail => `Added ${draft.job} to ${runName(detail.record)}.`);
  });
  return panel;
}
function dismissChoice(draft) {
  const panel = element('details', 'draft-panel'), form = document.createElement('form');
  const reasonLabel = element('label', '', 'Why is it not a real run?'), reason = document.createElement('select');
  reason.name = 'reason';
  for (const [key, label] of REASONS) {
    const option = element('option', '', label); option.value = key; option.setAttribute('value', key); reason.append(option);
  }
  reason.value = REASONS[0][0];
  connectLabel(reasonLabel, reason, 'draft-reason');
  reason.setAttribute('aria-label', `Why is it not a real run? ${draft.job}`); reasonLabel.append(reason);
  const textLabel = element('label', '', 'Say more (needed for Other)'), said = document.createElement('input');
  said.name = 'text'; said.type = 'text'; said.maxLength = 200;
  connectLabel(textLabel, said, 'draft-reason-text');
  said.setAttribute('aria-label', `Say more (needed for Other): ${draft.job}`); textLabel.append(said);
  const button = element('button', 'secondary', 'Mark not a real run'); button.type = 'submit';
  button.setAttribute('aria-label', `Mark not a real run: ${draft.job}`);
  const noteNode = element('p', 'status'); noteNode.setAttribute('role', 'status');
  form.append(reasonLabel, textLabel, element('div', 'actions', button), noteNode);
  const summary = element('summary', 'quiet', 'Not a real run');
  summary.setAttribute('aria-label', `Not a real run: ${draft.job}`); panel.append(summary, form);
  form.addEventListener('submit', async event => {
    event.preventDefault();
    const chosen = reason.value, words = said.value.trim();
    if (chosen === 'other' && !words) { note(noteNode, 'Say why for Other.', true); return; }
    await act(noteNode, () => postDraft('/api/run-logs/drafts/dismiss', {draft: draft.id, reason: chosen, text: words}),
      () => `${draft.job} is marked not a real run. It is listed under Dismissed.`);
  });
  return panel;
}
function startRunControl(draft) {
  const name = draft.start_run.name;
  const button = element('button', '', `Start a run named ${name}`); button.type = 'button';
  button.setAttribute('aria-label', `Start a run named ${name}`);
  button.addEventListener('click', () => act(null,
    () => postDraft('/api/run-logs/drafts/start', {draft: draft.id}),
    detail => `Started ${runName(detail.record)} and linked ${draft.job}.`));
  return button;
}
function runDraftCard(draft) {
  const card = element('article', 'card draft-card'), run = draft.run || {};
  card.append(element('h2', 'run-title', draft.job || 'Unnamed job'),
    element('p', '', `Run ${run.name || run.run} \u00b7 started ${draftWhen(run.started_at)} by ${runOwner(run) || 'an unknown account'}`));
  if ((draft.exports || []).length) {
    card.append(element('h3', '', 'Exports'));
    const exports = element('ul', 'notes');
    for (const item of draft.exports) exports.append(element('li', '', `${item.label}: ${item.name} \u00b7 ${draftWhen(item.at)}`));
    card.append(exports);
  } else card.append(element('p', 'muted', 'No exports are filed in this run.'));
  if ((draft.cell_runs || []).length) {
    card.append(element('h3', '', 'Matched cell runs'));
    const cellRuns = element('ul', 'notes');
    for (const item of draft.cell_runs) {
      const facts = [`${item.job}, ${draftWhen(item.started_at)}`, `arc on ${draftDuration(item.arc_on_s)}`];
      facts.push(...recordingNotes(item));
      if (item.arc_data) facts.push('arc data');
      if (item.thermal) {
        const rawPeak = item.thermal.peak_c, peak = Number(rawPeak);
        const peakText = rawPeak != null && rawPeak !== '' && Number.isFinite(peak) ? `${Math.round(peak)} °C` : '—';
        const peakRange = item.thermal.peak_range === 'above' ? ' (some pixels above range)' : '';
        const cooling = Math.max(0, Math.round(Number(item.thermal.cooling) || 0));
        facts.push(`peak ${peakText}${peakRange} · ${cooling} cooling reading${cooling === 1 ? '' : 's'}`);
      }
      if (item.match) facts.push(item.match);
      cellRuns.append(element('li', '', facts.join(' \u00b7 ')));
    }
    card.append(cellRuns);
  }
  card.append(element('p', 'muted', `Last activity ${draftWhen(draft.at)}`));
  if (draft.dismissed) {
    const why = draft.dismissed.text ? `${draft.dismissed.label}: ${draft.dismissed.text}` : draft.dismissed.label;
    card.append(element('p', 'muted', `Not a real run (${why}). Marked by ${draft.dismissed.by || 'unknown'}, ${date(draft.dismissed.at)}.`));
  }
  const actions = element('div', 'actions');
  if (!draft.dismissed && draft.can_act) {
    const finish = element('a', 'button', 'Finish');
    finish.href = pageHref('/run-logs/finish', {run: run.run});
    finish.setAttribute('aria-label', `Finish run ${run.run}`); actions.append(finish);
  }
  const open = element('a', 'button secondary', 'Open run');
  open.href = pageHref('/run-logs/run', {run: run.run});
  open.setAttribute('aria-label', `Open run ${run.run}`); actions.append(open);
  if (!draft.can_act) {
    card.append(element('p', 'muted', `Only ${draft.who_can_act} can finish, dismiss or restore this run.`));
  } else if (draft.dismissed) {
    const restore = element('button', 'secondary', 'Restore'); restore.type = 'button';
    restore.setAttribute('aria-label', `Restore run ${run.run}`);
    restore.addEventListener('click', () => act(null,
      () => postDraft('/api/run-logs/drafts/restore', {draft: draft.id}),
      () => `${draft.job} is back in Drafts.`));
    actions.append(restore);
  } else actions.append(dismissChoice(draft));
  card.append(actions);
  return card;
}
function draftCard(draft) {
  if (draft.kind === 'run') return runDraftCard(draft);
  const card = element('article', 'card draft-card');
  card.append(element('h2', 'run-title', draft.job || 'Unnamed job'), element('p', '', draftLine(draft)));
  if ((draft.changed_during || []).length) {
    card.append(element('p', 'notice', `Changed during the run: ${draft.changed_during.join(', ')}`));
  }
  if (draft.dismissed) {
    const why = draft.dismissed.text ? `${draft.dismissed.label}: ${draft.dismissed.text}` : draft.dismissed.label;
    card.append(element('p', 'muted', `Not a real run (${why}). Marked by ${draft.dismissed.by || 'unknown'}, ${date(draft.dismissed.at)}.`));
  }
  if (!draft.can_act) {
    card.append(element('p', 'muted', `Only ${draft.who_can_act} can file, dismiss or restore this draft.`));
  } else if (draft.dismissed) {
    const restore = element('button', 'secondary', 'Restore'); restore.type = 'button';
    restore.setAttribute('aria-label', `Restore ${draft.job}`);
    restore.addEventListener('click', () => act(null, () => postDraft('/api/run-logs/drafts/restore', {draft: draft.id}),
      () => `${draft.job} is back in Drafts.`));
    card.append(element('div', 'actions', restore));
  } else {
    const actions = element('div', 'actions');
    if (draft.start_run) actions.append(startRunControl(draft));
    else {
      const make = element('a', 'button', 'Make a run log');
      make.href = pageHref('/run-logs/start', {draft: draft.id});
      make.setAttribute('aria-label', `Make a run log from ${draft.job}`);
      actions.append(make);
    }
    actions.append(runChoice(draft), dismissChoice(draft));
    card.append(actions);
  }
  return card;
}
function renderDrafts() {
  showSelectedFilter();
  setPageParams({filter: draftState.filter === 'all' ? null : draftState.filter});
  const list = $('draft-list'), shown = visibleDrafts();
  list.replaceChildren();
  for (const draft of shown) list.append(draftCard(draft));
  $('empty-state').hidden = Boolean(shown.length);
  text($('empty-message'), draftState.drafts.length ? 'No drafts match this filter.' :
    'No drafts to finish. Every recent export and cell run is in a run log.');
  status('list-status', `${shown.length} draft${shown.length === 1 ? '' : 's'}`);
  const dismissed = $('dismissed-list');
  dismissed.replaceChildren();
  for (const draft of draftState.dismissed) dismissed.append(draftCard(draft));
  if (!draftState.dismissed.length) dismissed.append(element('p', 'muted', 'Nothing is marked not a real run.'));
  text($('dismissed-summary'), `Dismissed (${draftState.dismissed.length})`);
  lockDrafts();
}
async function loadDrafts(quiet = false) {
  if (draftState.loading) return;
  draftState.loading = true;
  const token = ++draftState.request;
  if (!quiet) status('list-status', 'Loading…');
  try {
    const data = await request('/api/run-logs/drafts');
    if (token !== draftState.request) return;
    const signature = JSON.stringify(data);
    if (signature === draftState.signature) return;
    draftState.signature = signature;
    draftState.drafts = Array.isArray(data.drafts) ? data.drafts : [];
    draftState.dismissed = Array.isArray(data.dismissed) ? data.dismissed : [];
    renderDrafts();
  } finally {
    if (token === draftState.request) draftState.loading = false;
  }
}
function draftRefreshBlocked() {
  const focused = document.activeElement?.closest?.('.draft-card');
  const panelOpen = [...document.querySelectorAll('.draft-panel')].some(panel => panel.open);
  return state.busy || document.visibilityState !== 'visible' || Boolean(focused) || panelOpen;
}
function refreshDrafts() {
  if (draftRefreshBlocked()) return;
  void loadDrafts(true).catch(() => {});
}
function startDraftRefresh() {
  if (!draftState.timer) draftState.timer = window.setInterval(refreshDrafts, 10000);
}

for (const button of document.querySelectorAll('button[data-filter]')) {
  button.addEventListener('click', () => { draftState.filter = button.dataset.filter; renderDrafts(); });
}

async function initialize() {
  try {
    await signIn();
    const selected = pageParam('filter') || 'all';
    draftState.filter = FILTERS.has(selected) ? selected : 'all';
    showSelectedFilter();
    await loadDrafts();
    startDraftRefresh();
    status('page-status', 'Drafts loaded.');
  } catch (error) {
    status('list-status', error.message, true);
    status('page-status', error.message, true);
  }
}
document.addEventListener('visibilitychange', () => {
  if (document.visibilityState === 'visible') refreshDrafts();
});
void initialize();
'''


def render_drafts() -> str:
    return shell.page(
        "drafts", "Unfiled work", "Unfiled work", _DRAFTS_HTML, DRAFT_TEXT_JS + _DRAFTS_JS,
        intro="Older runs and unmatched recordings. Saved builds keep one draft and their own run.",
    )
