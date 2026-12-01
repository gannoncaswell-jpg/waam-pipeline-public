from . import run_logs_shell as shell
from .run_logs_drafts import DRAFT_TEXT_JS


_START_HTML = r'''
<section id="draft-note" class="notice" hidden><p id="draft-message"></p></section>
<section id="open-run-note" class="notice" hidden><p id="open-run-message"></p><div class="actions"><a id="keep-recording" class="button" href="/run-logs/record">Keep recording</a><a id="finish-open" class="button secondary" href="/run-logs/finish">Finish it</a></div></section>
<form id="start-form" class="card" data-draft><fieldset disabled><div class="grid two">
<label for="start-name">Run name<input id="start-name" name="name" required maxlength="40" autocomplete="off" placeholder="e.g. Wall specimen 03"></label>
<label for="start-collaborators"><span id="start-collaborators-label">Who's helping? (optional)</span><input id="start-collaborators" name="collaborators" maxlength="4000" autocomplete="off" aria-labelledby="start-collaborators-label" aria-describedby="start-collaborators-hint"><span id="start-collaborators-hint" class="hint">Emails, separated by commas. Your team can already see and add to every run, so no invitations are sent.</span></label>
</div><details><summary>More details (optional)</summary><div id="start-setup" class="grid"></div></details>
<label class="check" for="start-pin"><input id="start-pin" name="pin" type="checkbox" aria-describedby="start-pin-hint"><span>File my exports into this run</span></label>
<p id="start-pin-hint" class="help">Leave it off and each job's exports go to a run named after the job.</p>
<div class="actions"><button type="submit" class="big">Start the run</button><p id="start-status" class="status" role="status" aria-live="polite"></p></div></fieldset></form>
'''


_START_JS = r'''
const startForm = $('start-form');
let startDraft = null;
let logCreation = null;

async function loadStartDraft(id) {
  $('draft-note').hidden = false;
  try {
    const data = await request('/api/run-logs/drafts', {}, {draft: id});
    startDraft = data.draft;
    const steps = [];
    if (startDraft.export_sha256) steps.push('files its exported job into the run');
    if (startDraft.run_key) steps.push('links its cell run to the run');
    text($('draft-message'), `From the draft ${startDraft.job}: ${draftLine(startDraft)}. ` +
      (steps.length ? `Starting the run ${steps.join(' and ')}.` : ''));
    const name = field(startForm, 'name');
    if (!name.value.trim()) name.value = draftRunName(startDraft);
  } catch (error) {
    startDraft = null;
    text($('draft-message'), `That draft could not be used. ${error.message} You can still start a run without it.`);
  }
}

function setupInputs(container) {
  for (const [name, labelText, numeric, hint] of SETUP_FIELDS) {
    const label = document.createElement('label'); label.append(element('span', '', labelText));
    const input = document.createElement('input'); input.name = name;
    if (numeric) { input.type = 'number'; input.min = '0'; input.step = 'any'; input.inputMode = 'decimal'; }
    else { input.type = 'text'; input.maxLength = 120; }
    connectLabel(label, input, 'start-setup'); label.append(input);
    if (hint) {
      const hintNode = element('span', 'hint', hint); input.setAttribute('aria-label', labelText);
      describeControl(input, hintNode); label.append(hintNode);
    }
    container.append(label);
  }
}
function setupData(form) {
  const setup = {};
  for (const [name, , numeric] of SETUP_FIELDS) {
    const entry = numeric ? number(form, name) : value(form, name);
    if (entry !== null && entry !== '') setup[name] = entry;
  }
  return {setup, collaborators: value(form, 'collaborators').split(',').map(email => email.trim()).filter(Boolean)};
}
function updateLocks() { startForm.querySelector('fieldset').disabled = !state.workspace || state.busy; }
function showOpenRun(run) {
  $('open-run-note').hidden = false;
  text($('open-run-message'), `This workspace has an open run, ${runName(run)}. Finish it or keep recording.`);
  $('keep-recording').href = pageHref('/run-logs/record', {run: run.run});
  $('finish-open').href = pageHref('/run-logs/finish', {run: run.run});
}

setupInputs($('start-setup'));
hooks.locks = updateLocks; updateLocks();
startForm.addEventListener('submit', async event => {
  event.preventDefault();
  if (state.busy || !startForm.reportValidity() || !state.workspace) return;
  const data = {name: value(startForm, 'name'), ...setupData(startForm)};
  if (independentLogs) {
    const fingerprint = JSON.stringify(data);
    const key = draftStorageKey('create-command');
    if (!logCreation) {
      try { logCreation = JSON.parse(storage('session').get(key)); } catch { logCreation = null; }
    }
    if (!logCreation || logCreation.fingerprint !== fingerprint)
      logCreation = {fingerprint, id: 'log_' + crypto.randomUUID(), operation_id: 'op_' + crypto.randomUUID()};
    storage('session').set(key, JSON.stringify(logCreation));
    data.id = logCreation.id; data.operation_id = logCreation.operation_id;
  }
  if (startDraft) data.draft = startDraft.id;
  if (field(startForm, 'pin').checked) data.pin = true;
  const detail = await save(startForm, () => request('/api/run-logs/start', {method: 'POST',
    headers: {'Content-Type': 'application/json'}, body: JSON.stringify(data)}), {after: () => {
    dropDraft('start'); dirty.delete('start-form');
    storage('session').remove(draftStorageKey('create-command')); logCreation = null;
  }});
  if (detail) window.location.assign(pageHref('/run-logs/record', {run: detail.record.run}));
});

async function initialize() {
  try {
    await signIn(); keepDraft(startForm, 'start'); restoreDraft(startForm, 'start');
    if (independentLogs) {
      field(startForm, 'pin').checked = false; field(startForm, 'pin').closest('label').hidden = true;
      text($('start-pin-hint'), 'This starts a human log. Link exported runs from its Sources section.');
    }
    const draftId = pageParam('draft');
    if (draftId && !independentLogs) await loadStartDraft(draftId);
    try { const open = await myOpenRun(); if (open) showOpenRun(open); }
    catch (error) { updateLocks(); status('page-status', `The open-run check didn't work. ${error.message}`, true); return; }
    updateLocks();
    status('page-status', 'Ready to start a run.');
  } catch (error) { status('page-status', error.message, true); }
}
void initialize();
'''


_FINISH_HTML = r'''
<section id="finish-message" class="card" hidden><p id="finish-message-text"></p><a id="finish-message-link" class="button" href="/run-logs/runs">Find a run</a></section>
<div id="finish-page" hidden>
<section class="card"><p id="finish-run-name" class="muted"></p><p id="finish-explanation">Finishing makes this run read-only. Check that its measurements, notes and files are saved first.</p></section>
<section class="card"><p id="conflict-note" class="notice" hidden>This run changed. Load the latest saved record before you try again. Your entries are still here.</p><button id="reload-button" type="button" class="secondary">Load the latest saved record</button></section>
<section id="draft-warning" class="notice" hidden><p>You have unsaved layer entries for this run in this browser. Save or clear them on the Record page first.</p><a id="draft-record-link" class="quiet" href="/run-logs/record">Go to Record a layer</a></section>
<form id="finish-form" class="card" data-draft><fieldset disabled><div class="grid two">
<label for="finish-outcome">How did it go?<select id="finish-outcome" name="outcome"><option value="completed">Completed</option><option value="stopped">Stopped early</option><option value="not-run">Not run</option></select></label>
<label for="finish-height">Final wall height (mm)<input id="finish-height" name="height_mm" type="number" min="0" step="any" inputmode="decimal"></label>
<label for="finish-width">Final wall width (mm)<input id="finish-width" name="width_mm" type="number" min="0" step="any" inputmode="decimal"></label>
<label class="full" for="finish-notes">Finish notes<textarea id="finish-notes" name="notes" maxlength="2000"></textarea></label></div>
<h2>Arc data</h2><p id="arc-data-state"></p><p id="arc-data-requirement">A completed or stopped run needs arc data before it can finish: a cell run linked to it that recorded the arc, or the arc monitor file from the controller (ARCMON.DAT or CSV). Add the file on the run page with Add a photo or file, or tick the box below and write why. A run you didn't weld doesn't need it.</p>
<div class="grid"><label class="check" for="finish-arcmon-waiver"><input id="finish-arcmon-waiver" name="arcmon_waiver" type="checkbox"><span>No arc data for this run (write why)</span></label>
<label for="finish-waiver-reason">Why there's no arc data<textarea id="finish-waiver-reason" name="waiver_reason" maxlength="2000"></textarea></label></div>
<div class="actions"><button type="submit" class="big">Finish the run</button><p id="finish-status" class="status" role="status" aria-live="polite"></p></div></fieldset></form>
</div>
'''


_FINISH_JS = r'''
const finishForm = $('finish-form'), sessionStore = storage('session');
let finishRun = null, arcFileTotal = 0, cellArcRuns = 0;

function showArcState() {
  const parts = [];
  if (arcFileTotal) parts.push(`This run has ${arcFileTotal} arc monitor file${arcFileTotal === 1 ? '' : 's'}.`);
  if (cellArcRuns) parts.push(`It has arc data from ${cellArcRuns} linked cell run${cellArcRuns === 1 ? '' : 's'}, which counts.`);
  text($('arc-data-state'), parts.length ? parts.join(' ') : "This run doesn't have arc data yet.");
}
async function loadCellArc() {
  try {
    const data = await request('/api/run-logs/cell', {}, {run: finishRun});
    cellArcRuns = data.arc_data === true ? (data.cell_runs || []).filter(item => item.means).length : 0;
  } catch { cellArcRuns = 0; }
  if ($('arc-data-state')) showArcState();
}

function finishUpdate(data) {
  const send = extra => request('/api/run-logs/update', {method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({revision: state.detail.revision, action: 'finish', data, ...extra})}, {run: finishRun});
  return send({}).catch(error => {

    if (error.reason !== 'stage2_pendant') throw error;
    if (!window.confirm(`${error.message} Have you checked the pendant?`)) {
      const declined = new Error('Pendant check not confirmed, so the run was not finished.');
      declined.status = 400;
      throw declined;
    }
    return send({pendant_checked: true});
  });
}
function arcFiles(record) {
  if (Array.isArray(record.arc_monitor?.files) && record.arc_monitor.files.length) return record.arc_monitor.files.length;
  return (record.files || []).filter(file => String(file.kind || '').toLowerCase() === 'arcmon').length;
}
function showFinishMessage(message, href, label) {
  const page = $('finish-page'); if (page) page.remove();
  $('finish-message').hidden = false; text($('finish-message-text'), message);
  $('finish-message-link').href = href; text($('finish-message-link'), label);
  status('page-status', message, true);
}
function heldRunDraft() {
  if (!state.workspace || !finishRun) return false;
  return Boolean(sessionStore.get(`runlogs:draft:${state.workspace}:${finishRun}`) ||
    sessionStore.get(`runlogs:${state.workspace}:note:${finishRun}`));
}
function showDraftWarning() {
  const blocked = heldRunDraft(); $('draft-warning').hidden = !blocked;
  if (blocked) $('draft-record-link').href = pageHref('/run-logs/record', {run: finishRun});
  return blocked;
}
function updateLocks() {
  const form = $('finish-form');
  if (form) form.querySelector('fieldset').disabled = state.busy || !state.detail?.can_manage || state.detail?.record?.status !== 'open';
  const reload = $('reload-button'); if (reload) reload.disabled = state.busy;
}
function renderFinishDetail(detail) {
  state.detail = detail;
  const record = detail.record, runLink = pageHref('/run-logs/run', {run: record.run});
  if (record.status !== 'open') { showFinishMessage('This run is already finished.', runLink, 'See the run'); return false; }
  if (!detail.can_manage) {
    showFinishMessage(`Only the owner (${runOwner(record) || 'unknown'}) or an admin can finish this run.`, runLink, 'See the run'); return false;
  }
  $('finish-message').hidden = true; $('finish-page').hidden = false; text($('finish-run-name'), runName(record));
  if (record.human_log) {
    text($('finish-explanation'), 'Finish this human log with its outcome and any unresolved evidence. Archive runs are sealed separately. Later corrections will be recorded as amendments after a report is issued.');
    text($('arc-data-requirement'), 'Record missing arc evidence and unresolved attempts here. Missing evidence remains identified in the report; finishing this human log does not seal its archive runs.');
  }
  arcFileTotal = arcFiles(record);
  showArcState();
  return true;
}

hooks.locks = updateLocks; updateLocks();
finishForm.addEventListener('submit', async event => {
  event.preventDefault();
  if (state.busy || !finishForm.reportValidity() || !state.detail) return;
  if (!state.detail.can_manage || state.detail.record.status !== 'open') return;
  if (showDraftWarning()) {
    status('finish-status', 'You have unsaved layer entries for this run in this browser. Save or clear them on the Record page first.', true); return;
  }
  const outcome = value(finishForm, 'outcome'), waiver = field(finishForm, 'arcmon_waiver').checked;
  if (!state.detail.record.human_log && outcome !== 'not-run' && !arcFileTotal && !cellArcRuns && !waiver) {
    status('finish-status', 'Add an arc monitor file, or tick No arc data for this run and write why.', true); return;
  }
  if (!window.confirm(state.detail.record.human_log ? `Finish ${runName(state.detail.record)}? Later corrections remain possible and are recorded.` : `Finish ${runName(state.detail.record)}? You can't change it afterwards.`)) return;
  const data = {outcome, height_mm: number(finishForm, 'height_mm'), width_mm: number(finishForm, 'width_mm'),
    notes: value(finishForm, 'notes'), arcmon_waiver: waiver, waiver_reason: value(finishForm, 'waiver_reason')};
  const detail = await save(finishForm, () => finishUpdate(data), {after: () => {
    dropDraft(`finish:${finishRun}`); dirty.delete('finish-form');
  }});
  if (detail) window.location.assign(pageHref('/run-logs/run', {run: detail.record.run}));
});
$('reload-button').addEventListener('click', async () => {
  if (state.busy || !finishRun) return;
  state.busy = true; hooks.locks?.();
  try {
    const detail = await request('/api/run-logs/detail', {}, {run: finishRun});
    if (!renderFinishDetail(detail)) return;
    $('conflict-note').hidden = true;
    showDraftWarning();
    status('page-status', 'Latest saved record loaded. Your unsaved entries are still here.');
  } catch (error) { status('page-status', error.message, true); }
  finally { state.busy = false; hooks.locks?.(); }
});

async function initialize() {
  try {
    await signIn(); finishRun = pageParam('run');
    if (!finishRun) { showFinishMessage('Choose a run before finishing it.', '/run-logs/runs', 'Find a run'); return; }
    state.busy = true; hooks.locks?.();
    try {
      const detail = await request('/api/run-logs/detail', {}, {run: finishRun});
      if (!renderFinishDetail(detail)) return;
      keepDraft(finishForm, `finish:${finishRun}`); restoreDraft(finishForm, `finish:${finishRun}`);
      showDraftWarning(); status('page-status', 'Review the run, then finish it when everything is saved.');
      await loadCellArc();
    } catch (error) { showFinishMessage(`This run couldn't be loaded. ${error.message}`, '/run-logs/runs', 'Find a run'); }
    finally { state.busy = false; hooks.locks?.(); }
  } catch (error) { showFinishMessage(error.message, '/run-logs/runs', 'Find a run'); }
}
void initialize();
'''


def render_start() -> str:
    return shell.page(
        "start", "Start a run", "Start a run", _START_HTML, DRAFT_TEXT_JS + _START_JS,
        intro="Give the run a short name. You can add the setup now or later.",
    )


def render_finish() -> str:
    return shell.page(
        "finish", "Finish a run", "Finish a run", _FINISH_HTML, _FINISH_JS,
        intro="Check the last measurements and explain any missing arc data.",
    )
