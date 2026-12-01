from . import human_log_compat, human_logs_ui, run_logs_shell as shell


_RUNS_HTML = r'''
<section class="card"><form id="search-form"><label for="search">Search runs<input id="search" type="search" maxlength="120" placeholder="Name, plate, material, or owner"></label>
<div id="run-filters" class="filters" role="group" aria-label="Filter runs">
<button id="filter-all" type="button" class="secondary" data-filter="all" aria-pressed="true">All</button>
<button id="filter-mine" type="button" class="secondary" data-filter="mine" aria-pressed="false">Mine</button>
<button id="filter-open" type="button" class="secondary" data-filter="open" aria-pressed="false">Open</button>
<button id="filter-finished" type="button" class="secondary" data-filter="finished" aria-pressed="false">Finished</button>
<button id="filter-deleted" type="button" class="secondary" data-filter="deleted" aria-pressed="false">Trash / hidden runs</button>
</div><div class="actions"><button type="submit">Search</button><a class="quiet" href="/run-logs/start">Start a run</a></div></form>
<p id="list-status" class="status" role="status" aria-live="polite"></p></section>
<div id="run-list" class="run-list"></div>
<section id="empty-state" class="card empty" hidden><p>No runs match. Change the search or start a run.</p><a class="button" href="/run-logs/start">Start a run</a></section>
<nav id="run-pager" class="pager" aria-label="Run pages" hidden><button id="previous-page" type="button" class="secondary">Previous</button><span id="page-label"></span><button id="next-page" type="button" class="secondary">Next</button></nav>
'''

_SURVEY_JS = r'''
function hasRecordedSurvey(cycle) {
  return Object.keys(cycle.records || {}).length > 0 || Object.keys(cycle.summary || {}).length > 0 || cycle.growth_raw_mm != null;
}
'''

_RUNS_JS = _SURVEY_JS + r'''
const PAGE_SIZE = 20;
const FILTERS = new Set(['all', 'mine', 'open', 'finished', 'deleted']);
const listState = {q: '', filter: 'all', page: 1, runs: [], request: 0, detailRequest: 0};

function listRequestParameters() {
  const parameters = {};
  if (listState.q) parameters.search = listState.q;
  if (listState.filter === 'open' || listState.filter === 'finished') parameters.status = listState.filter;
  if (listState.filter === 'deleted') parameters.deleted = '1';
  if (pageParam('build_id')) parameters.build_id = pageParam('build_id');
  return parameters;
}
function showSelectedFilter() {
  for (const button of document.querySelectorAll('button[data-filter]')) {
    button.setAttribute('aria-pressed', String(button.dataset.filter === listState.filter));
  }
}
function keepListLocation() {
  setPageParams({q: listState.q || null, filter: listState.filter === 'all' ? null : listState.filter,
    page: listState.page === 1 ? null : listState.page});
}
function layerCount(record) {
  const layers = new Set((record?.layer_log || []).filter(row => row.layer != null).map(row => String(row.layer)));
  for (const cycle of record?.cycles || []) {
    if (hasRecordedSurvey(cycle) && cycle.layers?.length) layers.add(String(cycle.layers.at(-1)));
  }
  return layers.size;
}
function collectedLabel(summary) {
  return `Layers with data: ${summary.layers} · Touch surveys: ${summary.touch_surveys} · Temperatures: ${summary.temperatures}`+
    ` · Recorded files: ${summary.collected_files}`+
    (summary.cell_recordings == null ? '' : ` · Cell recordings: ${summary.cell_recordings}`);
}
async function fillLayerCounts(jobs, listToken, detailToken) {
  let cursor = 0;
  async function worker() {
    while (cursor < jobs.length) {
      const job = jobs[cursor++];
      try {
        const detail = await request('/api/run-logs/detail', {}, {run: job.run});
        if (listToken !== listState.request || detailToken !== listState.detailRequest) return;
        text(job.node, detail.collected ? collectedLabel(detail.collected) : `Layers recorded: ${layerCount(detail.record)}`);
      } catch {
        if (listToken !== listState.request || detailToken !== listState.detailRequest) return;
        text(job.node, 'Layers recorded: —');
      }
    }
  }
  const workers = Array.from({length: Math.min(3, jobs.length)}, () => worker());
  await Promise.all(workers);
}
async function renderListPage(listToken = listState.request) {
  const detailToken = ++listState.detailRequest;
  const pages = Math.max(1, Math.ceil(listState.runs.length / PAGE_SIZE));
  listState.page = Math.min(Math.max(1, listState.page), pages);
  keepListLocation();
  const start = (listState.page - 1) * PAGE_SIZE;
  const visible = listState.runs.slice(start, start + PAGE_SIZE);
  const list = $('run-list');
  list.replaceChildren();
  const jobs = [];
  for (const run of visible) {
    const card = element('a', 'tile run-card');
    card.href = pageHref('/run-logs/run', {run: run.run, build_id: pageParam('build_id')});
    const name = element('strong', '', runName(run));
    const started = element('span', 'muted', `Started: ${date(run.started_at)}`);
    const owner = element('span', 'muted', `Owner: ${runOwner(run) || '—'}`);
    const layers = element('span', 'muted', run.collected ? collectedLabel(run.collected) : 'Layers recorded: …');
    const runStatus = element('span', 'badge', run.trashed ? 'In Trash' : run.deleted ? 'Hidden' : run.status === 'finished' ? 'Finished' : 'Open');
    card.append(name, started, owner, layers, runStatus);
    if (run.description) card.append(element('span', 'muted', run.description));
    list.append(card);
    if (!run.collected) jobs.push({run: run.run, node: layers});
  }
  $('empty-state').hidden = Boolean(visible.length);
  $('run-pager').hidden = !listState.runs.length;
  $('previous-page').disabled = listState.page <= 1;
  $('next-page').disabled = listState.page >= pages;
  text($('page-label'), `Page ${listState.page} of ${pages}`);
  status('list-status', listState.runs.length ?
    `${listState.runs.length} run${listState.runs.length === 1 ? '' : 's'}` :
    'No runs match. Change the search or start a run.');
  await fillLayerCounts(jobs, listToken, detailToken);
}
async function loadList() {
  const token = ++listState.request;
  listState.q = $('search').value.trim();
  showSelectedFilter();
  status('list-status', 'Loading…');
  try {
    const data = await request('/api/run-logs', {}, listRequestParameters());
    if (token !== listState.request) return;
    let runs = [...(data.runs || [])];
    if (listState.filter === 'mine') runs = runs.filter(isMine);
    listState.runs = runs;
    await renderListPage(token);
    if (token === listState.request) status('page-status', 'Runs loaded.');
  } catch (error) {
    if (token !== listState.request) return;
    $('run-list').replaceChildren();
    $('empty-state').hidden = true;
    $('run-pager').hidden = true;
    status('list-status', error.message, true);
    status('page-status', error.message, true);
  }
}

$('search-form').addEventListener('submit', async event => {
  event.preventDefault(); listState.page = 1; await loadList();
});
for (const button of document.querySelectorAll('button[data-filter]')) {
  button.addEventListener('click', async () => {
    listState.filter = button.dataset.filter; listState.page = 1; await loadList();
  });
}
$('previous-page').addEventListener('click', async () => {
  if (listState.page <= 1) return; listState.page--; await renderListPage();
});
$('next-page').addEventListener('click', async () => {
  if (listState.page * PAGE_SIZE >= listState.runs.length) return; listState.page++; await renderListPage();
});

async function initialize() {
  try {
    await signIn();
    listState.q = pageParam('q') || '';
    const selected = pageParam('filter') || 'all';
    listState.filter = FILTERS.has(selected) ? selected : 'all';
    const requestedPage = Number(pageParam('page'));
    listState.page = Number.isInteger(requestedPage) && requestedPage > 0 ? requestedPage : 1;
    $('search').value = listState.q;
    showSelectedFilter();
    await loadList();
  } catch (error) {
    status('page-status', error.message, true);
  }
}
void initialize();
'''


_RUN_HTML_START = r'''
<section id="load-error" class="card" hidden><p id="load-error-message"></p><a class="button" href="/run-logs/runs">Find a run</a></section>
<div id="run-detail" hidden>
<section class="card"><div class="summary-line"><span id="run-state" class="badge"></span></div><h2 id="run-title" class="run-title"></h2>
<p id="permission-note" class="notice"></p><div class="actions"><a id="record-next" class="button big" hidden>Record next layer</a><a id="finish-link" class="button secondary" hidden>Finish run</a></div>
<div id="run-pin-panel" class="actions" hidden><button id="pin-run" type="button" hidden>File my exports into this run</button><p id="run-pinned-line" class="muted" hidden>Exports from your workbench file into this run.</p><button id="unpin-run" type="button" class="secondary" hidden>Unpin</button></div>
<div id="conflict-note" class="notice" hidden><p>Another teammate changed this run. Your entries are still here.</p><button id="reload-button" type="button" class="secondary">Load the latest saved record</button></div>
<dl id="setup-summary"></dl>
<nav class="jump-links" aria-label="On this page"><a href="#layers-section">Layers</a><a href="#touch-section">Touch surveys</a><a href="#temperature-section">Temperatures</a><a href="#files-section">Notes and files</a><a href="#cell-section">From the cell</a><a href="#downloads-section">Downloads</a></nav></section>
<section id="downloads-section" class="card"><h2>Downloads</h2><a id="csv-link" class="button secondary" href="/api/run-logs/export" download>Download CSV</a>
<a id="weld-log-link" class="button secondary" href="/api/run-logs/weld-data-log" download>Weld Data Log (in, °F)</a>
<a id="weld-log-metric-link" class="button secondary" href="/api/run-logs/weld-data-log" download>Weld Data Log (mm, °C)</a>
<a id="weld-pdf-link" class="button secondary" href="/api/run-logs/weld-data-log" download>PDF report (in, °F)</a>
<a id="weld-pdf-metric-link" class="button secondary" href="/api/run-logs/weld-data-log" download>PDF report (mm, °C)</a>
<a id="reading-tables-link" class="button secondary" href="/api/run-logs/weld-data-log" download>Reading tables (CSV ZIP)</a></section>
<section id="run-history-panel" class="card" hidden><h2>Run history</h2>
<p id="run-history-note"></p><label id="delete-reason-label" for="delete-reason">Reason<input id="delete-reason" maxlength="1000" placeholder="Why should this run be removed?"></label>
<div class="actions"><button id="delete-empty-run" type="button" class="secondary" hidden>Hide empty run</button><button id="restore-run" type="button" hidden>Restore run</button><a href="/run-logs/runs?filter=deleted">Trash / hidden runs</a></div>
<div id="trash-controls" hidden><p>Move this finished run to Trash for seven days. After that, Fred permanently erases its archive and private recovery files. Saved build settings and shared cell recordings remain. Existing backups follow their own retention policy.</p>
<label for="trash-confirmation">Type the run ID shown above<input id="trash-confirmation" autocomplete="off"></label>
<button id="trash-run" type="button" class="secondary" hidden>Move to Trash — delete after 7 days</button></div>
<p id="run-history-status" class="status" role="status" aria-live="polite"></p></section>
<details id="manage-panel" class="card" hidden><summary>Edit setup and crew</summary>
<form id="setup-form" data-draft><fieldset><div id="edit-setup" class="grid"></div><label for="run-crew" style="margin-top:14px">Crew emails<input id="run-crew" name="collaborators" maxlength="4000" placeholder="Separate addresses with commas"></label>
<p class="help">Crew records who helped with this run. Teammates already have access, so no invitations are sent.</p>
<div class="actions"><button type="submit">Save setup and crew</button><button id="setup-reset" type="button" class="secondary">Discard changes</button><p id="setup-status" class="status" role="status" aria-live="polite"></p></div></fieldset></form></details>
<section id="layers-section" class="card"><h2>Layers</h2><div class="table-wrap"><table class="layer-table" role="table"><thead role="rowgroup"><tr role="row"><th role="columnheader" scope="col">Layer</th><th role="columnheader" scope="col">Pass</th><th role="columnheader" scope="col">Plate temperature before welding</th><th role="columnheader" scope="col">Cooling</th><th role="columnheader" scope="col">Height / width (mm)</th><th role="columnheader" scope="col">Width ÷ height</th><th role="columnheader" scope="col">Volts / amps / arc time</th><th role="columnheader" scope="col">Plate kept hot</th><th role="columnheader" scope="col">Note</th><th role="columnheader" scope="col">Saved</th></tr></thead><tbody id="layer-rows" role="rowgroup"></tbody></table></div></section>
<section class="card"><h2>Hottest plate temperature before a layer</h2><p class="hint">interpass, ASME IX QW-406.3</p><p id="max-interpass"></p></section>
<section id="touch-section" class="card"><h2>Recorded touch surveys</h2><p class="hint">Raw growth is the measured change used by the next cycle. The commanded step can be capped. Neither is an absolute part height.</p><div class="table-wrap"><table><thead><tr><th>Cycle / layer</th><th>Touches</th><th>Measured growth (mm)</th><th>Commanded step (mm)</th><th>Top Z in part frame (mm)</th><th>Height above first-layer surface (mm)</th><th>Source</th></tr></thead><tbody id="touch-rows"></tbody></table></div></section>
<section id="temperature-section" class="card"><h2>Temperatures</h2><div class="table-wrap"><table><thead><tr><th>Temperature</th><th>When</th><th>Note</th><th>Saved</th></tr></thead><tbody id="temperature-rows"></tbody></table></div></section>
<section id="files-section" class="card"><h2>Notes and files</h2><h3>Notes</h3><ul id="notes" class="notes"></ul><h3>Files</h3>
<div class="table-wrap"><table><thead><tr><th>File</th><th>Type</th><th>Size</th><th>Added</th></tr></thead><tbody id="file-rows"></tbody></table></div>
'''

_RUN_HTML_END = r'''
</section>
<section id="cell-section" class="card"><h2>From the cell</h2>
<div id="cell-live" class="notice" hidden><h3>Running now</h3><p id="cell-live-job"></p><p id="cell-live-arc"></p>
<img id="cell-live-image" alt="Latest thermal camera picture" hidden><p id="cell-live-thermal"></p>
<p id="cell-live-settings" class="hint" hidden></p></div>
<p id="cell-status" class="muted">Loading the cell data…</p><div id="cell-runs"></div></section>
<details class="card"><summary>Record history</summary><div class="table-wrap"><table><thead><tr><th>Action</th><th>By</th><th>Time</th></tr></thead><tbody id="audit-rows"></tbody></table></div></details>
</div>
'''

_RUN_JS = _SURVEY_JS + r'''
const STAGES = {'before-weld': 'Before welding', 'after-weld': 'After welding',
  'before-interpass': 'Before interpass', 'after-interpass': 'After interpass', other: 'Other'};
const FILE_KINDS = {ATTACH: 'Photo or other file', attachment: 'Photo or other file',
  ARCMON: 'Arc monitor file', arcmon: 'Arc monitor file'};
const OUTCOMES = {completed: 'Completed', stopped: 'Stopped early', 'not-run': 'Not run'};
const END_REASONS = {stopped: 'The job stopped', interrupted: 'Cut off by a power loss or a recorder restart'};
let pinnedRun = null, pinLoaded = false;
const CELL_COOLING_MARKS = ['0', '10', '30', '60'];
const cellViewState = {runId: null, signature: null, loading: false, timer: null,
  series: new Map(), seriesHosts: new Map(), openCycles: new Set(), openRecordings: new Set()};
const liveViewState = {timer: null, loading: false, stopped: false, after: -1, runKey: null, row: null,
  imageSeq: null};

function fileKind(file) {
  if (file.kind === 'ATTACH' && String(file.name || '').toUpperCase().endsWith('.JBI')) return 'Robot job (.JBI)';
  return FILE_KINDS[file.kind] || file.kind;
}
function cellDuration(seconds) {
  if (seconds == null || seconds === '' || !Number.isFinite(Number(seconds))) return 'Unknown';
  const total = Math.max(0, Math.round(Number(seconds) || 0)), minutes = Math.floor(total / 60), rest = total % 60;
  return minutes ? `${minutes} min ${rest} s` : `${rest} s`;
}
function cellFigures(means) {
  if (!means) return 'No arc-on samples were recorded.';
  const label = means.coverage?.status === 'complete' ? 'covered intervals' : 'partial or unknown coverage';
  return `${cellValue(means.volts, 1)} V, ${cellValue(means.amps)} A, wire ${cellValue(means.wfs)} in/min (${label})`;
}
function cellMatch(match) {
  if (!match) return '—';
  const lines = match.lines_differ;
  return lines == null ? match.label : `${match.label}, ${lines} line${lines === 1 ? '' : 's'} differ`;
}
function cellRunName(item) {
  return item.job || 'Unknown job';
}
function cellValue(value, digits = 0) {
  if (value == null || value === '' || !Number.isFinite(Number(value))) return '—';
  return digits ? Number(value).toFixed(digits) : String(Math.round(Number(value)));
}
function cellTemperature(value, rangeFlag = null, settling = false) {
  const rangeText = rangeFlag === 'below' || rangeFlag === 'above' ? `${rangeFlag} range` : '';
  const shown = value == null || value === '' || !Number.isFinite(Number(value)) ? rangeText || '—' :
    `${Math.round(Number(value))} °C${rangeText ? ` · ${rangeText}` : ''}`;
  return `${shown}${settling ? ' (settling)' : ''}`;
}
function layersForCellRun(data, runKey) {


  const seen = new Set();
  const entries = data.layer_candidates ? Object.entries(data.layer_candidates).flatMap(([layer, choices]) =>
    choices.map(choice => [layer, choice])) : Object.entries(data.layers && typeof data.layers === 'object' ? data.layers : {});
  return entries
    .filter(([, figures]) => figures?.run_key === runKey)
    .filter(([, figures]) => {
      if (!figures.execution_id) return true;
      const key = JSON.stringify([figures.archive || null, figures.execution_id]);
      if (seen.has(key)) return false;
      seen.add(key); return true;
    })
    .sort((left, right) => {
      const a = Number(left[0]), b = Number(right[0]);
      return Number.isFinite(a) && Number.isFinite(b) ? a - b : left[0].localeCompare(right[0]);
    });
}


function steadyFor(steady, layer, figures) {
  if (!steady || typeof steady !== 'object') return null;
  const key = figures?.execution_id || `${figures?.run_key}:${layer}`;
  const found = Object.hasOwn(steady, key) ? steady[key] : null;
  return found && typeof found === 'object' ? found : null;
}
function appendCellLayerTable(section, entries, steady = null) {
  if (!entries.length) return;
  section.append(element('h4', '', 'Layers from this cell run'));
  const headers = ['Layer', 'Arc on (s)', 'Covered arc (s)', 'Coverage', 'Mean V (covered)', 'Mean A (covered)', 'Wire (in/min, covered)', 'Peak °C',
    'Interpass before next layer °C', 'Cooling 0 s °C', 'Cooling 10 s °C', 'Cooling 30 s °C',
    'Cooling 60 s °C', 'Steady A', 'Steady V', 'Arc energy (J/mm)', 'Heat input (J/mm, estimate)'];
  const wrap = element('div', 'table-wrap'), table = element('table', 'cell-layer-table');
  const head = document.createElement('thead'), headRow = document.createElement('tr');
  for (const label of headers) {
    const heading = element('th', '', label); heading.setAttribute('scope', 'col'); headRow.append(heading);
  }
  head.append(headRow);
  const body = document.createElement('tbody');
  for (const [layer, figures] of entries) {
    const thermal = figures.thermal || {}, cooling = thermal.cooling || {}, ranges = thermal.cooling_range || {};
    const settling = thermal.cooling_settling || {};
    appendCells(body, [figures.label || layer, cellValue(figures.arc_s), cellValue(figures.covered_arc_s),
      figures.coverage?.status || 'unknown', cellValue(figures.volts, 1), cellValue(figures.amps),
      cellValue(figures.wfs), cellTemperature(thermal.peak_c, thermal.peak_range),
      cellTemperature(thermal.interpass_next_c, thermal.interpass_next_range),
      ...CELL_COOLING_MARKS.map(mark => cellTemperature(cooling[mark], ranges[mark], settling[mark] === true)),
      ...steadyCells(steadyFor(steady, layer, figures))], headers);
  }
  table.append(head, body); wrap.append(table); section.append(wrap);
  const shown = entries.map(([layer, figures]) => steadyFor(steady, layer, figures)).filter(Boolean);
  const incomplete = shown.filter(found => !found.competing && found.coverage && found.coverage.status !== 'complete');

  const coverageNote = incomplete.some(found => found.blanked) ?
    ' * WARNING: recording coverage is incomplete: the weld figures are withheld.' :
    incomplete.length ? ' * Recording coverage is incomplete: the figure is over the samples that were recorded.' : '';
  const competingNote = shown.some(found => found.competing) ? ' Competing: a pass was struck more than once in ' +
    'that recording; its attempts are not combined (choose one on the record page).' : '';


  const reasons = [...new Set([...entries.map(([, figures]) => figures.coverage),
    ...incomplete.map(found => found.coverage)]
    .filter(coverage => coverage && coverage.status !== 'complete')
    .flatMap(coverage => Array.isArray(coverage.reasons) ? coverage.reasons : [])
    .filter(reason => typeof reason === 'string' && reason))];
  const reasonNote = reasons.length ? ' Coverage: ' + reasons.join(' ') : '';
  section.append(element('p', incomplete.some(found => found.blanked) ? 'notice' : 'muted',
    'Steady columns: arc on minus the first 2 s and last 1 s of each pass; ' +
    'heat input is 0.8 × arc energy, an estimate. Arc time is covered sample time; ' +
    'folded gaps are not counted.' + coverageNote + reasonNote + competingNote));
}
function steadyCells(figures) {
  if (!figures) return ['—', '—', '—', '—'];
  if (figures.competing) return [`competing (${figures.attempts} attempts)`, '—', '—', '—'];
  const caveat = figures.coverage && figures.coverage.status !== 'complete' ? ' *' : '';
  return [cellValue(figures.amps, 1) + caveat, cellValue(figures.volts, 2) + caveat,
    cellValue(figures.arc_energy_j_mm) + caveat, cellValue(figures.heat_input_j_mm) + caveat];
}
function appendUnmappedCooling(section, item, entries) {
  if (entries.length || !(item.cooling || []).length) return;
  section.append(element('h4', '', 'Cooling after each arc-off'));
  const list = element('ul', 'cell-cooling-list');
  for (const event of item.cooling) {
    const skipped = new Set((event.skipped || []).map(mark => String(mark)));
    const marks = event.marks || {};
    const readings = CELL_COOLING_MARKS.map(mark => {
      const isSettling = marks[mark]?.settling === true;
      return skipped.has(mark) ? `${mark} s skipped (arc restarted)${isSettling ? ' (settling)' : ''}` :
        `${mark} s ${cellTemperature(marks[mark]?.max_c, marks[mark]?.range, isSettling)}`;
    });
    const where = [event.job || item.job, event.line == null ? '' : `line ${event.line}`]
      .filter(Boolean).join(', ');
    list.append(element('li', '', `Arc off ${date(event.arc_off_at)}${where ? ` · ${where}` : ''} · ${readings.join(' · ')}`));
  }
  section.append(list);
}
function seriesSignature(item) {
  return JSON.stringify([item.samples, item.arc_on_s, item.ended_at, item.thermal?.peak_c,
    item.thermal?.cooling, item.thermal?.revision]);
}
function seriesDuration(data) {
  const values = [...(data.arc?.t || []), ...(data.thermal?.t || []),
    ...(Array.isArray(data.ranges) ? data.ranges.map(change => change?.t) : [])];
  for (const event of data.cooling || []) {
    values.push(Number(event.arc_off_s) || 0);
    for (const mark of CELL_COOLING_MARKS) if (event.marks?.[mark] != null) {
      values.push((Number(event.arc_off_s) || 0) + Number(mark));
    }
  }
  return Math.max(0, ...values.filter(value => Number.isFinite(Number(value))).map(Number));
}
function renderCellSeries(host, data, item) {
  host.replaceChildren();
  const canvas = element('canvas', 'cell-series-chart');
  canvas.width = 900; canvas.height = 330;
  canvas.setAttribute('width', '900'); canvas.setAttribute('height', '330'); canvas.setAttribute('role', 'img');
  const thermal = data.thermal || {}, cooling = Array.isArray(data.cooling) ? data.cooling : [];
  const rangeSwitches = (Array.isArray(data.ranges) ? data.ranges : [])
    .filter(change => change && Number.isFinite(Number(change.t)) && change.case != null);
  const peaks = [...(thermal.frame_max || []), item.thermal?.peak_c]
    .filter(value => value != null && Number.isFinite(Number(value))).map(Number);
  const peak = peaks.length ? Math.max(...peaks) : null, duration = seriesDuration(data);
  const peakText = peak == null ? ((thermal.frame_above || []).length ? 'above range' : '—') :
    `${Math.round(peak)} °C`;
  canvas.setAttribute('aria-label', `Arc and temperature over ${cellDuration(duration)}: peak ${peakText}, ` +
    `${cooling.length} arc-off${cooling.length === 1 ? '' : 's'}` +
    `${rangeSwitches.length ? `, ${rangeSwitches.length} range switch${rangeSwitches.length === 1 ? '' : 'es'}` : ''}`);
  host.append(canvas);
  const context = typeof canvas.getContext === 'function' ? canvas.getContext('2d') : null;
  if (!context) return;

  const left = 48, right = 68, top = 58, bottom = 36;
  const width = canvas.width - left - right, height = canvas.height - top - bottom;
  const x = value => left + Math.max(0, Number(value) || 0) / Math.max(1, duration) * width;
  const temperatureValues = [...(thermal.frame_max || []), ...(thermal.spot || [])]
    .filter(value => value != null && Number.isFinite(Number(value))).map(Number);
  for (const event of cooling) for (const mark of CELL_COOLING_MARKS) {
    const value = event.marks?.[mark];
    if (value != null && Number.isFinite(Number(value))) temperatureValues.push(Number(value));
  }
  let low = temperatureValues.length ? Math.min(...temperatureValues) : 0;
  let high = temperatureValues.length ? Math.max(...temperatureValues) : 1;
  if (low === high) { low -= 1; high += 1; }
  const yTemperature = value => top + (high - Number(value)) / (high - low) * height;
  const arcY = values => {
    const valid = values.filter(value => value != null && Number.isFinite(Number(value))).map(Number);
    let minimum = valid.length ? Math.min(...valid) : 0, maximum = valid.length ? Math.max(...valid) : 1;
    if (minimum === maximum) { minimum -= 1; maximum += 1; }
    return value => top + (maximum - Number(value)) / (maximum - minimum) * height;
  };
  function drawLine(times, values, colour, y) {
    context.strokeStyle = colour; context.lineWidth = 1.5; context.beginPath();
    let drawing = false;
    for (let index = 0; index < Math.min(times.length, values.length); index++) {
      const value = values[index];
      if (value == null || !Number.isFinite(Number(value))) { drawing = false; continue; }
      const px = x(times[index]), py = y(value);
      if (drawing) context.lineTo(px, py); else { context.moveTo(px, py); drawing = true; }
    }
    context.stroke();
  }
  context.clearRect(0, 0, canvas.width, canvas.height);
  context.strokeStyle = '#777'; context.lineWidth = 1; context.strokeRect(left, top, width, height);
  const arc = data.arc || {}, arcTimes = arc.t || [], thermalTimes = thermal.t || [];
  drawLine(arcTimes, arc.volts || [], '#2563eb', arcY(arc.volts || []));
  drawLine(arcTimes, arc.amps || [], '#d97706', arcY(arc.amps || []));
  drawLine(arcTimes, arc.wfs || [], '#059669', arcY(arc.wfs || []));
  drawLine(thermalTimes, thermal.frame_max || [], '#dc2626', yTemperature);
  drawLine(thermalTimes, thermal.spot || [], '#7c3aed', yTemperature);
  for (const event of cooling) {
    const arcOff = Number(event.arc_off_s) || 0;
    context.save(); context.strokeStyle = '#6b7280'; context.setLineDash([4, 4]); context.beginPath();
    context.moveTo(x(arcOff), top); context.lineTo(x(arcOff), top + height); context.stroke(); context.restore();
    for (const mark of CELL_COOLING_MARKS) {
      const value = event.marks?.[mark];
      if (value == null || !Number.isFinite(Number(value))) continue;
      context.fillStyle = '#7c3aed'; context.beginPath();
      context.arc(x(arcOff + Number(mark)), yTemperature(value), 3.5, 0, Math.PI * 2); context.fill();
    }
  }
  for (const index of thermal.frame_above || []) {
    const at = thermalTimes[index], value = thermal.frame_max?.[index];
    if (at == null) continue;
    context.strokeStyle = '#111827'; context.lineWidth = 2; context.beginPath();
    context.arc(x(at), yTemperature(value == null ? high : value), 5, 0, Math.PI * 2); context.stroke();
  }
  context.font = '12px "IBM Plex Sans", sans-serif';
  for (const change of rangeSwitches) {
    const at = x(change.t), axis = top + height;
    context.save(); context.strokeStyle = '#0f766e'; context.fillStyle = '#0f766e'; context.beginPath();
    context.moveTo(at, axis); context.lineTo(at, axis + 7); context.stroke();
    context.fillText(`case ${change.case}`, Math.min(at + 3, canvas.width - right - 38), axis + 18); context.restore();
  }
  const legend = [['#2563eb', 'volts'], ['#d97706', 'amps'], ['#059669', 'wire speed'],
    ['#dc2626', 'frame max'], ['#7c3aed', thermal.spot_label || 'spot']];
  if ((thermal.frame_above || []).length) legend.push(['#111827', 'above range']);
  if (rangeSwitches.length) legend.push(['#0f766e', 'range switch']);
  let legendX = left;
  for (const [colour, label] of legend) {
    context.strokeStyle = colour; context.strokeRect(legendX, 19, 12, 8);
    context.fillStyle = '#111827'; context.fillText(label, legendX + 17, 28); legendX += 27 + label.length * 7;
  }
  context.fillText('normalised arc values', left, canvas.height - 9);
  context.fillText(`${Math.round(high)} °C`, canvas.width - right + 8, top + 5);
  context.fillText(`${Math.round(low)} °C`, canvas.width - right + 8, top + height);
}
function ensureCellSeries(item, runId, host) {
  if (!item.run_key) return;
  const signature = seriesSignature(item), key = String(item.run_key);
  cellViewState.seriesHosts.set(key, {host, signature});
  let cached = cellViewState.series.get(key);
  if (!cached || cached.signature !== signature) {
    cached = {signature, data: null, promise: null};
    cached.promise = request('/api/run-logs/cell-series', {}, {run: runId, run_key: item.run_key})
      .then(data => {
        if (cellViewState.series.get(key) === cached) cached.data = data;
        return data;
      }, error => {
        if (cellViewState.series.get(key) === cached) cellViewState.series.delete(key);
        throw error;
      });
    cellViewState.series.set(key, cached);
  }
  if (cached.data) { renderCellSeries(host, cached.data, item); return; }
  host.replaceChildren(element('p', 'muted', 'Loading the time-aligned view…'));
  cached.promise.then(data => {
    const shown = cellViewState.seriesHosts.get(key);
    if (shown?.host === host && shown.signature === signature) renderCellSeries(host, data, item);
  }, () => {
    const shown = cellViewState.seriesHosts.get(key);
    if (shown?.host === host && shown.signature === signature) {
      host.replaceChildren(element('p', 'muted', 'The chart could not be loaded.'));
    }
  });
}
function retryMissingCellSeries(data, runId) {
  for (const item of Array.isArray(data.cell_runs) ? data.cell_runs : []) {
    if (!item.run_key) continue;
    const key = String(item.run_key), signature = seriesSignature(item);
    const shown = cellViewState.seriesHosts.get(key);
    if (shown?.signature === signature && !cellViewState.series.has(key)) {
      ensureCellSeries(item, runId, shown.host);
    }
  }
}



function cellCycleKey(item) {
  const job = String(item.job || '');
  const match = /_C(\d{2,})$/i.exec(job);
  return match ? `C${match[1]}` : job || 'Unknown job';
}


function cellGroups(items) {
  const groups = [];
  for (const item of items) {
    const key = cellCycleKey(item), last = groups.at(-1);
    if (last && last.key === key) last.members.push(item);
    else groups.push({key, id: `${key}:${item.run_key || groups.length}`, members: [item]});
  }
  return groups;
}
function cellClock(value) {
  if (!value) return '—';
  const parsed = new Date(value);
  return Number.isNaN(parsed.getTime()) ? String(value) : parsed.toLocaleTimeString();
}
function cellMeans(items) {


  const finite = value => typeof value === 'number' && Number.isFinite(value);
  let weight = 0, volts = 0, amps = 0;
  for (const item of items) {
    const means = item.means, covered = means?.covered_arc_s;
    if (!finite(covered) || covered <= 0 || !finite(means.volts) || !finite(means.amps)) continue;
    weight += covered; volts += covered * means.volts; amps += covered * means.amps;
  }
  return weight ? {volts: volts / weight, amps: amps / weight} : null;
}
function cellArc(items) {


  let seconds = 0, partial = false;
  for (const item of items) {
    if (item.arc_on_s > 0) seconds += Number(item.arc_on_s);
    else if (item.means) { partial = true; seconds += Number(item.means.covered_arc_s) || 0; }
  }
  if (!partial) return seconds > 0 ? `arc ${cellDuration(seconds)}` : 'no arc';
  return seconds > 0 ? `arc at least ${cellDuration(seconds)}` : 'arc time unknown';
}
function cellFeedback(items) {
  const means = cellMeans(items);
  return means ? `${cellValue(means.amps)} A, ${cellValue(means.volts, 1)} V` : null;
}
function cellSummaryFacts(items) {
  const facts = [`${items.length} recording${items.length === 1 ? '' : 's'}`, cellArc(items)];
  const feedback = cellFeedback(items);
  if (feedback) facts.push(feedback);
  const ends = items.map(item => item.ended_at).filter(Boolean).sort();
  facts.push(`${date(items[0].started_at)}${ends.length ? ` to ${cellClock(ends.at(-1))}` : ''}`);
  return facts;
}
function cellFlags(items) {
  const flags = [];
  if (items.some(item => item.means?.coverage && item.means.coverage.status !== 'complete')) {
    flags.push('coverage incomplete');
  }
  if (items.some(item => (item.changed_during || []).length)) flags.push('changed during the run');
  if (items.some(item => item.link === 'manual')) flags.push('linked by hand');
  if (items.some(item => item.job_identity?.kind === 'multiple')) flags.push('several jobs');
  return flags;
}
function cellFold(cls, title, facts, flags, open, onOpen) {
  const fold = element('details', cls);
  const summary = element('summary', '', title);
  if (facts.length) summary.append(element('span', 'cell-fold-facts', ` · ${facts.join(' · ')}`));
  for (const flag of flags) summary.append(element('span', 'badge cell-flag', flag));
  fold.append(summary);
  fold.open = open;
  if (open) fold.setAttribute('open', '');
  fold.addEventListener('toggle', () => onOpen(fold.open));
  return fold;
}
function renderCellRecording(item, data, runId) {
  const section = element('div', 'cell-run');
  section.append(element('h3', '', `${cellRunName(item)}, ran ${date(item.started_at)}`));
  const facts = element('dl');
  appendFact(facts, 'Ended', date(item.ended_at));
  appendFact(facts, 'Why it ended', END_REASONS[item.end_reason] || item.end_reason);
  const identity = item.job_identity;
  if (identity?.kind === 'multiple') {
    const jobs = Array.isArray(identity.jobs) ? identity.jobs.filter(job => typeof job === 'string' && job) : [];
    if (jobs.length) appendFact(facts, 'Observed jobs', jobs.join(', '));
  } else if (identity?.kind === 'cleanup') appendFact(facts, 'Recording type', 'Cleanup recording');
  else if (identity?.kind === 'motion') appendFact(facts, 'Recording type', 'Motion recording');
  else if (identity?.kind === 'stage2') {
    const cycles = (identity.cycles || []).map(cycle => `${cycle.job} (C${String(cycle.cycle).padStart(2, '0')})`);
    appendFact(facts, 'Recording type', 'Stage 2 master recording');
    appendFact(facts, 'Cycle jobs in it', cycles.join(', ') || 'none');
    if (identity.reason) appendFact(facts, 'Not attributed', identity.reason);
  }
  if (item.start_job && (identity?.kind === 'multiple' ||
      String(item.start_job).toUpperCase() !== String(item.job || '').toUpperCase())) {
    appendFact(facts, 'First observed job', item.start_job);
  }
  appendFact(facts, 'Arc on', cellDuration(item.arc_on_s));
  appendFact(facts, 'Covered arc intervals', cellDuration(item.means?.covered_arc_s));
  appendFact(facts, 'While the arc was on', cellFigures(item.means), 'time-weighted feedback over valid covered intervals');
  appendFact(facts, 'Matched to', cellMatch(item.match));
  appendFact(facts, 'Linked', item.link === 'manual' ? 'By hand, from Drafts' : 'Automatically');
  section.append(facts);
  const capture = item.job_capture;
  if (capture?.source === 'controller-watch') {
    const provenance = element('div', 'job-capture');
    const qualification = 'Controller copy observed before and after this recording';
    provenance.append(element('h4', '', 'Controller watched copy'), element('p', 'muted', qualification),
      element('p', 'muted', `First seen ${date(capture.first_seen)} · Last seen ${date(capture.last_seen)}`));
    if (typeof capture.qualification === 'string' && capture.qualification && capture.qualification !== qualification) {
      provenance.append(element('p', 'muted', capture.qualification));
    }
    section.append(provenance);
  }
  if ((item.changed_during || []).length) {
    section.append(element('p', 'notice', `Changed during the run: ${item.changed_during.join(', ')}`));
  }
  if (item.has_csv) {
    const csv = element('a', 'button secondary', 'Download the cell data (CSV)');
    csv.href = url('/api/run-logs/cell/csv', {run: runId, key: item.run_key}).href; csv.setAttribute('download', '');
    csv.setAttribute('aria-label', `Download the cell data (CSV) for ${cellRunName(item)}, ${date(item.started_at)}`);
    section.append(element('div', 'actions', csv));
  }
  if ((item.files || []).length) {
    section.append(element('h4', '', 'Files copied from the controller'));
    const list = element('ul', 'notes');
    for (const file of item.files) {
      const link = element('a', 'quiet', `${file.path} (${file.phase === 'start' ? 'at the start' : 'at the end'})`);
      link.href = url('/api/run-logs/cell/file', {run: runId, key: item.run_key, phase: file.phase, path: file.path}).href;
      link.setAttribute('download', '');
      list.append(element('li', '', link));
    }
    section.append(list);
  }
  const series = element('div', 'cell-series');
  section.append(series);
  const layerEntries = layersForCellRun(data, item.run_key);
  appendCellLayerTable(section, layerEntries, data.steady);
  if (item.layer_availability?.available === false && typeof item.layer_availability.reason === 'string'
      && item.layer_availability.reason) {
    section.append(element('p', 'muted', item.layer_availability.reason));
  }
  if (item.layer_availability?.available === true && typeof item.layer_availability.caveat === 'string'
      && item.layer_availability.caveat) {
    section.append(element('p', 'notice', item.layer_availability.caveat));
  }
  appendUnmappedCooling(section, item, layerEntries);
  return {section, series};
}
function renderCell(data, runId) {
  const box = $('cell-runs'); box.replaceChildren();
  cellViewState.seriesHosts.clear();
  const items = Array.isArray(data.cell_runs) ? data.cell_runs : [];
  const groups = cellGroups(items);
  text($('cell-status'), items.length ? `${items.length} cell run${items.length === 1 ? ' is' : 's are'} linked to this run` +
    (groups.length > 1 ? `, in ${groups.length} cycles. Open a cycle to see its recordings.` : '.') :
    'No cell runs are linked to this run.');
  for (const {key, id, members} of groups) {
    const cycle = /^C\d+$/.test(key);
    const title = cycle ? `Cycle ${key.slice(1)} · ${cellRunName(members[0])}` : key;
    const groupOpen = groups.length === 1 || cellViewState.openCycles.has(id);
    const body = element('div', 'cell-cycle-body'), shown = [];
    const group = cellFold('cell-cycle', title, cellSummaryFacts(members), cellFlags(members), groupOpen, open => {
      if (!open) { cellViewState.openCycles.delete(id); return; }
      cellViewState.openCycles.add(id);
      for (const entry of shown) if (entry.fold.open) ensureCellSeries(entry.item, runId, entry.series);
    });
    for (const item of members) {
      const {section, series} = renderCellRecording(item, data, runId);
      const recordingKey = String(item.run_key || '');
      const recordingOpen = members.length === 1 || cellViewState.openRecordings.has(recordingKey);
      const kind = {cleanup: 'cleanup', motion: 'motion', multiple: 'several jobs', stage2: 'Stage 2 master'}[item.job_identity?.kind];
      const facts = [kind, cellArc([item]), cellFeedback([item])].filter(Boolean);
      const fold = cellFold('cell-run-fold', `${cellClock(item.started_at)} to ${cellClock(item.ended_at)}`, facts,
        cellFlags([item]).filter(flag => flag !== 'several jobs'), recordingOpen, open => {
          if (!open) { cellViewState.openRecordings.delete(recordingKey); return; }
          cellViewState.openRecordings.add(recordingKey);
          if (group.open) ensureCellSeries(item, runId, series);
        });
      fold.append(section);
      body.append(fold);
      shown.push({item, series, fold});

      if (groupOpen && recordingOpen) ensureCellSeries(item, runId, series);
    }
    group.append(body);
    box.append(group);
  }
  if (data.layer_note) box.append(element('p', 'muted', data.layer_note));
}
async function loadCell(runId) {
  if (cellViewState.loading) return;
  cellViewState.runId = runId; cellViewState.loading = true;
  try {
    const data = await request('/api/run-logs/cell', {}, {run: runId});
    const signature = JSON.stringify(data);
    if (signature !== cellViewState.signature) {
      cellViewState.signature = signature; renderCell(data, runId);
    }
    retryMissingCellSeries(data, runId);
  } catch (error) {
    text($('cell-status'), 'The cell data could not be loaded. ' + error.message);
  } finally {
    cellViewState.loading = false;
  }
}
function compactCellDecimal(value, digits) {
  if (value == null || !Number.isFinite(Number(value))) return '—';
  return String(Number(Number(value).toFixed(digits)));
}
function liveSettings(view) {
  const settings = view?.settings_line;
  if (!settings) return '';
  return `Emissivity ${compactCellDecimal(settings.emissivity, 2)}${view.emissivity_default ? ' (default)' : ''}` +
    ` · ambient ${compactCellDecimal(settings.ambient_c, 1)} °C`;
}
function renderCellLive(live, thermal) {
  const box = $('cell-live');
  if (!live?.run || live.state === 'idle') { box.hidden = true; return; }
  if (live.run.run_key !== liveViewState.runKey) {
    liveViewState.runKey = live.run.run_key; liveViewState.row = null;
  }
  const rows = Array.isArray(live.rows) ? live.rows : [];
  if (rows.length) liveViewState.row = rows[rows.length - 1];
  box.hidden = false;
  const job = live.run.current_job || live.run.job || 'Unknown job';
  const first = live.run.job && String(live.run.job).toUpperCase() !== String(job).toUpperCase() ?
    ` · First observed job: ${live.run.job}` : '';
  text($('cell-live-job'), `${job}${live.run.line == null ? '' : `, line ${live.run.line}`}${first}`);
  const row = liveViewState.row;
  text($('cell-live-arc'), row ?
    `${(Number(row.fb_volts) / 10).toFixed(1)} V, ${Math.round(Number(row.fb_amps))} A, ` +
      `wire ${Math.round(Number(row.fb_wfs))} in/min` :
    'Waiting for arc readings.');
  const picture = $('cell-live-image'), thermalText = $('cell-live-thermal');
  if (!thermal || thermal.stale) {
    picture.hidden = true;
    const age = Math.max(0, Math.round(Number(thermal?.age_s) || 0));
    text(thermalText, `No new picture for ${age} s`);
  } else {
    const frame = thermal.stats?.frame;
    text(thermalText, `Frame max ${cellTemperature(frame?.max_c, frame?.range)} · ` +
      `interpass ${cellTemperature(thermal.interpass_max_c)}` +
      `${thermal.settling ? ' · Settling after a range change' : ''}`);
    if (thermal.image && thermal.seq != null) {
      if (liveViewState.imageSeq !== thermal.seq) {
        picture.src = url('/api/cell/thermal/image', {seq: thermal.seq}).href;
        picture.setAttribute('src', picture.src); liveViewState.imageSeq = thermal.seq;
      }
      picture.hidden = false;
    } else {
      picture.hidden = true;
    }
  }
  const settings = $('cell-live-settings'), line = liveSettings(thermal);
  settings.hidden = !line; settings.textContent = line;
}
function stopLivePolling() {
  if (liveViewState.timer) window.clearInterval(liveViewState.timer);
  liveViewState.timer = null; liveViewState.stopped = true; $('cell-live').hidden = true;
}
async function pollCellLive() {
  if (liveViewState.loading || liveViewState.stopped || document.visibilityState !== 'visible') return;
  if (state.detail?.record?.status !== 'open') { stopLivePolling(); return; }
  liveViewState.loading = true;
  try {
    const [live, thermal] = await Promise.all([
      request('/api/cell/live', {}, {after: liveViewState.after}),
      request('/api/cell/thermal'),
    ]);
    const changedRun = live.run?.run_key !== liveViewState.runKey && liveViewState.runKey != null;
    if (changedRun) {
      liveViewState.after = -1; liveViewState.row = null;
    }
    if (!changedRun && live.last_seq != null) liveViewState.after = Number(live.last_seq);
    renderCellLive(live, thermal);
  } catch (error) {
    if (error.status === 403) stopLivePolling();
  } finally {
    liveViewState.loading = false;
  }
}
function startCellPolling(runId, live) {
  cellViewState.runId = runId;
  if (!cellViewState.timer) {
    cellViewState.timer = window.setInterval(() => {
      if (document.visibilityState === 'visible') void loadCell(runId);
    }, 10000);
  }
  if (!live || liveViewState.timer) return;
  liveViewState.stopped = false;
  liveViewState.timer = window.setInterval(() => { void pollCellLive(); }, 2000);
  if (document.visibilityState === 'visible') void pollCellLive();
}
document.addEventListener('visibilitychange', () => {
  if (document.visibilityState !== 'visible' || !cellViewState.runId) return;
  void loadCell(cellViewState.runId);
  if (state.detail?.record?.status === 'open' && liveViewState.timer) void pollCellLive();
});

function setupInputs(container) {
  if (!container || container.children.length) return;
  for (const [name, labelText, numeric, hint] of SETUP_FIELDS) {
    const label = document.createElement('label');
    label.append(element('span', '', labelText));
    const input = document.createElement('input'); input.name = name;
    if (numeric) { input.type = 'number'; input.min = '0'; input.step = 'any'; input.inputMode = 'decimal'; }
    else { input.type = 'text'; input.maxLength = 120; }
    connectLabel(label, input, 'run-setup'); label.append(input);
    if (hint) {
      const hintNode = element('span', 'hint', hint); input.setAttribute('aria-label', labelText);
      describeControl(input, hintNode); label.append(hintNode);
    }
    container.append(label);
  }
}
function setupData(form) {
  const result = {};
  for (const [name, , numeric] of SETUP_FIELDS) {
    const entry = numeric ? number(form, name) : value(form, name);
    result[name] = entry !== null && entry !== '' ? entry : null;
  }
  return {setup: result,
    collaborators: value(form, 'collaborators').split(',').map(email => email.trim()).filter(Boolean)};
}
function loadSetup(record) {
  const form = $('setup-form');
  if (!form) return;
  for (const [name] of SETUP_FIELDS) field(form, name).value = record.setup?.[name] ?? '';
  field(form, 'collaborators').value = (record.collaborators || []).join(', ');
}
function update(action, data) {
  return request('/api/run-logs/update', {method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({revision: state.detail.revision, action, data})}, {run: state.detail.record.run});
}
function appendFact(list, labelText, content, hint = '', missing = '—', small = false) {
  const term = element('dt', small ? 'hint' : '');
  term.append(element('span', '', labelText));
  if (hint) term.append(element('span', 'hint', hint));
  const definition = element('dd', small ? 'hint' : '');
  text(definition, content == null || content === '' ? missing : content);
  list.append(term, definition);
}
function appendSetupSummary(list, record, open, canManage) {
  let recorded = 0;
  for (const [name, label, , hint] of SETUP_FIELDS) {
    const value = record.setup?.[name];
    if (value == null || value === '') continue;
    appendFact(list, label, value, hint || ''); recorded++;
  }
  if (recorded) return;
  const term = element('dt', '', 'Setup'), definition = element('dd', 'setup-empty');
  definition.append(element('span', '', open ? 'No setup recorded yet' : 'No setup recorded.'));
  if (open && canManage) {
    const edit = element('button', 'secondary', 'Edit setup'); edit.type = 'button';
    edit.addEventListener('click', () => {
      const panel = $('manage-panel');
      if (!panel || panel.hidden) return;
      panel.open = true; panel.scrollIntoView(); panel.querySelector('input')?.focus();
    });
    definition.append(edit);
  } else if (open) {
    definition.append(element('span', '', `Ask the owner (${runOwner(record) || 'unknown'}) or an admin to add it.`));
  }
  list.append(term, definition);
}
function fileLink(record, filename) {
  if (!filename) return '—';
  if (!filename.startsWith(record.run + '_') || !/^[A-Za-z0-9_.-]+$/.test(filename)) return filename;
  const link = element('a', '', filename);
  link.href = url('/api/run-logs/file', {run: record.run, file: filename}).href;
  link.setAttribute('download', '');
  return link;
}
function imageUnavailableText(reading) {
  if (reading?.image_status !== 'unavailable') return '';
  const reason = typeof reading.image_note === 'string' ?
    reading.image_note.trim().replace(/^Image unavailable:\s*/i, '').slice(0, 200) : '';
  return reason ? `Image unavailable: ${reason}` : 'Image unavailable';
}
function withThermalImage(label, imageName, reading = null) {
  const runId = state.detail?.record?.run;
  const unavailable = imageUnavailableText(reading);
  if (unavailable) {
    const wrap = element('span', 'thermal-reading', label);
    wrap.append(element('span', 'hint image-unavailable', ` · ${unavailable}`));
    return wrap;
  }
  if (!imageName || !runId) return label;
  const wrap = element('span', 'thermal-reading', label);
  const link = element('a', 'thermal-thumb');
  link.href = url('/api/run-logs/file', {run: runId, file: imageName}).href;
  link.target = '_blank'; link.rel = 'noopener';
  const img = document.createElement('img');
  img.src = link.href; img.alt = ''; img.loading = 'lazy';
  link.append(img); wrap.append(link);
  return wrap;
}
function coolingCell(row) {
  const entries = Object.entries(row.readings || {});
  entries.sort((left, right) => Number(left[0]) - Number(right[0]));
  if (!entries.length) return '—';
  const box = element('div', 'cooling-summary');
  box.append(element('small', 'cooling-basis', row.readings_basis === 'arc_off' ?
    'After the arc stops' : 'After reaching park (old sheet)'));
  const list = element('ul', 'cooling-readings');
  for (const [seconds, entry] of entries) {
    const item = element('li', '');
    item.append(withThermalImage(`${Number(seconds)} s ${temperature(entry, row.unit)}`,
      row.reading_images?.[seconds], row.reading_provenance?.[seconds]));
    list.append(item);
  }
  box.append(list); return box;
}
function savedCell(record, row) {
  let saved = date(row.at);
  if (row.provenance?.source === 'ocr') saved += ` · paper ${row.provenance.packet} p${row.provenance.page}, checked by ${row.provenance.reviewed_by}`;
  else if (row.provenance?.source === 'excel') saved += ` · Excel workbook …${String(row.provenance.workbook).slice(-6)}, pushed by ${row.provenance.pushed_by}`;
  const cell = element('span', '', saved);
  if (record.status === 'open') {
    const link = element('a', 'quiet', 'Open');
    link.href = pageHref('/run-logs/record', {run: record.run, ir_layer: row.layer, pass: row.pass, build_id: pageParam('build_id')});
    link.setAttribute('aria-label', `Open layer ${row.layer}, pass ${row.pass ?? 'whole layer'}`);
    cell.append(element('span', '', ' · '), link);
  }
  return cell;
}
function renderTables(record, derived = {}) {
  const maximum = derived?.max_interpass;
  if (maximum == null) {
    text($('max-interpass'), 'No plate temperatures before a layer have been recorded.');
  } else {
    const converted = maximum.unit === 'F' ? ` (${Number(maximum.value_c).toFixed(1)} °C)` : '';
    const pass = maximum.pass == null ? '' : `, pass ${maximum.pass}`;
    const rows = maximum.rows == null ? '' : `, from ${maximum.rows} row${maximum.rows === 1 ? '' : 's'}`;
    text($('max-interpass'), `${temperature(maximum.value, maximum.unit)}${converted}, layer ${maximum.layer}${pass}${rows}.`);
  }
  const layerBody = $('layer-rows'); layerBody.replaceChildren();
  const layerLabels = ['Layer', 'Pass', 'Plate temperature before welding', 'Cooling', 'Height / width (mm)',
    'Width ÷ height', 'Volts / amps / arc time', 'Plate kept hot', 'Note', 'Saved'];
  const rows = [...(record.layer_log || [])].sort((a, b) => Number(a.layer) - Number(b.layer) || Number(a.pass || 0) - Number(b.pass || 0));
  for (const row of rows) {
    const ratio = derived?.ratios?.[`${row.layer}:${row.pass ?? ''}`];
    const dimensions = `${row.height_mm ?? '—'} / ${row.width_mm ?? '—'}${row.height_source ? ' · ' + row.height_source : ''}`;
    const electrical = `${row.voltage_v ?? '—'} V / ${row.current_a ?? '—'} A / ${row.arc_time_s ?? '—'} s`;
    appendCells(layerBody, [row.layer, row.pass ?? 'Whole layer', withThermalImage(temperature(row.pre_weld, row.unit),
      row.pre_weld_image, row.pre_weld_provenance),
      coolingCell(row), dimensions, ratio == null ? '—' : Number(ratio).toFixed(2), electrical,
      row.interpass_held === true ? 'Yes' : row.interpass_held === false ? 'No' : '—', row.note,
      savedCell(record, row)], layerLabels);
  }
  if (!rows.length) emptyTable(layerBody, 10, 'No layers have been recorded yet.', 'Layers');
  const touches = $('touch-rows'); touches.replaceChildren();
  for (const cycle of record.cycles || []) {
    if (!hasRecordedSurvey(cycle)) continue;
    const summary = cycle.summary || {};
    const source = fileLink(record, cycle.var_file);
    appendCells(touches, [`${cycle.cycle} / ${(cycle.layers || []).at(-1) ?? '—'}`,
      cycle.touches ?? summary.n ?? cycle.records?.length ?? '—', cycle.growth_raw_mm ?? '—',
      cycle.step_mm ?? '—', summary.mean_top_z_mm ?? '—', summary.height_mean_mm ?? '—', source]);
  }
  if (!touches.children.length) emptyTable(touches, 7, 'No imported touch surveys. Raw setup or survey files, when present, are available below.');
  const temperatures = $('temperature-rows'); temperatures.replaceChildren();
  const activeTemps = (record.temperatures || []).filter(row => !row.voided);
  for (const row of activeTemps) appendCells(temperatures,
    [withThermalImage(temperature(row.value, row.unit), row.image, row), STAGES[row.stage] || row.stage, row.note, date(row.at)]);
  if (!activeTemps.length) emptyTable(temperatures, 4, 'No temperature readings have been saved yet.');


  const files = $('file-rows'); files.replaceChildren();
  for (const file of record.files || []) appendCells(files,
    [fileLink(record, file.name), fileKind(file), file.bytes == null ? '—' : `${(file.bytes / 1024).toFixed(1)} KB`, date(file.added_at)]);
  if (!(record.files || []).length) emptyTable(files, 4, 'No files have been uploaded yet.');
  const notes = $('notes'); notes.replaceChildren();
  for (const entry of record.notes || []) {
    const item = document.createElement('li'), body = document.createElement('p'), when = document.createElement('small');
    text(body, entry.text); text(when, date(entry.at)); item.append(body, when); notes.append(item);
  }
  if (!(record.notes || []).length) notes.append(element('li', 'muted', 'No notes have been saved yet.'));
  const audit = $('audit-rows'); audit.replaceChildren();
  for (const entry of [...(record.audit || [])].reverse()) appendCells(audit,
    [entry.action, entry.display_actor || entry.by || entry.actor, date(entry.at)]);
  if (!(record.audit || []).length) emptyTable(audit, 3, 'No run changes have been recorded yet.');
}
function paintPin() {
  const record = state.detail?.record, eligible = pinLoaded && !record?.human_log && record?.status === 'open' &&
    record.workspace === state.workspace, selected = eligible && pinnedRun?.run === record.run;
  $('run-pin-panel').hidden = !eligible;
  $('pin-run').hidden = !eligible || selected;
  $('run-pinned-line').hidden = !selected;
  $('unpin-run').hidden = !selected;
  if (record?.run) {
    $('pin-run').setAttribute('aria-label', `Pin run ${record.run} for exports`);
    $('unpin-run').setAttribute('aria-label', `Unpin run ${record.run}`);
  }
}
async function refreshPinState() {
  pinLoaded = false; paintPin();
  const data = await request('/api/run-logs/pinned');
  pinnedRun = data.pinned || null; pinLoaded = true; paintPin();
}
async function changePin(action) {
  const record = state.detail?.record;
  if (state.busy || !pinLoaded || record?.status !== 'open' || record.workspace !== state.workspace) return;
  state.busy = true; hooks.locks?.();
  try {
    await request(`/api/run-logs/${action}`, {method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({run: record.run})});
    await refreshPinState();
    status('page-status', action === 'pin' ? 'Your exports now file into this run.' : 'This run is no longer pinned.');
  } catch (error) { status('page-status', error.message, true); }
  finally { state.busy = false; hooks.locks?.(); }
}
function updateLocks() {
  const open = canEnter();
  const setup = $('setup-form');
  if (setup) setup.querySelector('fieldset').disabled = state.busy || !open || !state.detail?.can_manage;
  for (const id of ['note-form', 'upload-form', 'temperature-form']) {
    const form = $(id); if (form) form.querySelector('fieldset').disabled = state.busy || !open;
  }
  const reload = $('reload-button'); if (reload) reload.disabled = state.busy;
  for (const id of ['pin-run', 'unpin-run']) $(id).disabled = state.busy || $(id).hidden;
  if(state.detail) renderRunHistory(state.detail);
}
function renderDetail(detail, fresh = false) {
  state.detail = detail;
  const record = detail.record, open = record.status === 'open';
  const editable = canEnter(record);
  $('load-error').hidden = true; $('run-detail').hidden = false;
  text($('run-title'), runName(record));
  text($('run-state'), detail.lifecycle?.trashed ? 'In Trash' : detail.lifecycle?.deleted ? 'Hidden' : open ? 'Open' : 'Finished');
  renderRunHistory(detail);
  const summary = $('setup-summary'); summary.replaceChildren();
  appendFact(summary, 'Run ID', record.run);
  appendFact(summary, 'Owner', runOwner(record));
  if (record.description) appendFact(summary, 'Description', record.description);
  appendFact(summary, 'Crew', (record.collaborators || []).join(', '), '', 'None listed');
  appendFact(summary, 'Started', date(record.started_at));
  if (record.finished_at) appendFact(summary, 'Finished', date(record.finished_at));
  if (record.outcome) appendFact(summary, 'Outcome', OUTCOMES[record.outcome] || record.outcome);
  if (record.recovery) appendFact(summary, 'Recovered data', 'Recorded observations recovered from archived evidence; the original sealed record is retained.');
  appendSetupSummary(summary, record, open, detail.can_manage);
  if (record.measurements?.height_mm != null) appendFact(summary, 'Final height (mm)', record.measurements.height_mm);
  const finalSurvey = record.cycles?.filter(cycle => cycle.measurement_only && cycle.status === 'imported').at(-1)?.summary;
  if (Number.isFinite(finalSurvey?.height_mean_mm)) appendFact(summary, 'Final height above first-layer surface (mm)',
    `${finalSurvey.height_mean_mm.toFixed(2)} average · ${finalSurvey.height_count} matched stations`);
  if (Number.isFinite(finalSurvey?.mean_top_z_mm)) appendFact(summary, 'Final touched top Z (mm, part frame)',
    `${finalSurvey.mean_top_z_mm.toFixed(2)} average · ${finalSurvey.min_top_z_mm.toFixed(2)}–${finalSurvey.max_top_z_mm.toFixed(2)}`);
  if (record.measurements?.width_mm != null) appendFact(summary, 'Final width (mm)', record.measurements.width_mm);
  if (record.arc_monitor?.waiver?.reason) appendFact(summary, 'No arc data reason', record.arc_monitor.waiver.reason);
  const cellArc = record.arc_monitor?.cell_runs || [];
  if (cellArc.length) appendFact(summary, 'Arc data', `From ${cellArc.length} linked cell run${cellArc.length === 1 ? '' : 's'}`);
  if (record.data_class === 'controlled') appendFact(summary, 'Data class', 'Controlled', '', '—', true);
  const recordNext = $('record-next'); recordNext.hidden = false;
  text(recordNext, editable ? 'Record next layer' : 'View recorded layers');
  recordNext.href = pageHref('/run-logs/record', {run: record.run, build_id: pageParam('build_id')});
  const finish = $('finish-link'); finish.hidden = !open || !detail.can_manage;
  if (!finish.hidden) finish.href = pageHref('/run-logs/finish', {run: record.run});
  text($('permission-note'), record.human_log ? (record.amendment?.length ? 'Changes await a new report issue. The previously issued report is retained.' : 'Team entries are saved in this log. Archive runs are managed separately.') : !open ? "This run is finished. It's a read-only report." :
    detail.can_manage ? 'You can finish this run or change its setup.' :
      `Only the owner (${runOwner(record) || 'unknown'}) or an admin can finish this run or change its setup.`);
  $('csv-link').href = url('/api/run-logs/export', {run: record.run}).href;


  const fileCopy = open ? {file: '1'} : {};
  const buildId = pageParam('build_id');
  $('weld-log-link').href = url('/api/run-logs/weld-data-log', {run: record.run, units: 'imperial', build_id: buildId, ...fileCopy}).href;
  $('weld-log-metric-link').href = url('/api/run-logs/weld-data-log', {run: record.run, units: 'metric', build_id: buildId}).href;
  $('weld-pdf-link').href = url('/api/run-logs/weld-data-log', {run: record.run, units: 'imperial', format: 'pdf', build_id: buildId}).href;
  $('weld-pdf-metric-link').href = url('/api/run-logs/weld-data-log', {run: record.run, units: 'metric', format: 'pdf', build_id: buildId}).href;
  $('reading-tables-link').href = url('/api/run-logs/weld-data-log', {run: record.run, format: 'zip', build_id: buildId}).href;
  const manage = $('manage-panel');
  if (manage && editable && detail.can_manage) {
    manage.hidden = false;
    if (fresh) loadSetup(record);
  } else if (manage) manage.remove();
  const entries = $('entry-forms');
  if (entries && editable) entries.hidden = false;
  else if (entries) entries.remove();
  renderTables(record, detail.derived);
  paintPin();
  updateLocks();
  status('page-status', 'Run loaded.');
  void loadHumanSources(record);
}

let pendingHistoryCommand = null;
function renderRunHistory(detail) {
  const life = detail.lifecycle;
  $('run-history-panel').hidden = !life || !detail.can_manage || detail.record.status !== 'finished';
  $('delete-empty-run').hidden = !life || life.requested_deleted;
  if (life?.can_trash || life?.trashed) $('delete-empty-run').hidden = true;
  $('delete-empty-run').disabled = state.busy || !life?.can_delete;
  $('restore-run').hidden = !life?.can_restore && !life?.can_restore_trash;
  $('restore-run').disabled = state.busy;
  $('delete-reason-label').hidden = !life?.can_delete && !life?.can_trash;
  $('trash-controls').hidden = !life?.can_trash && !life?.can_restore_trash;
  $('trash-run').hidden = !life?.can_trash;
  $('trash-run').disabled = state.busy;
  $('trash-confirmation').disabled = state.busy;
  text($('run-history-note'), life?.reason || (life?.requested_deleted ?
    'This run is hidden. It has no deletion deadline. Restore it to return it to the normal run list.' : life?.can_trash ?
    'Administrators can move this finished run to Trash. Enter a reason and its exact run ID below.' : life?.can_delete ?
    'No collected data was found. Hide keeps the files and allows you to restore this run later.' :
    `This run cannot be hidden as empty. ${(life?.reasons || []).join(' ')}`));
  if (life?.trashed) text($('run-history-note'),
    `In Trash. Restore is available to administrators until ${date(life.purge_after)}. After that, the run and its own files are permanently deleted.`);
}
let pendingTrashCommand = null;
async function changeTrash(action) {
  const detail = state.detail, life = detail?.lifecycle;
  if (state.busy || !(action === 'trash' ? life?.can_trash : life?.can_restore_trash)) return;
  const confirmation = $('trash-confirmation').value.trim();
  const reason = action === 'trash' ? $('delete-reason').value.trim() : 'Restored by an administrator during the seven-day window.';
  if (confirmation !== detail.record.run || !reason) {
    status('run-history-status', `Enter a reason and type ${detail.record.run} to confirm.`, true); return;
  }
  const signature = JSON.stringify([action, detail.record.run, detail.revision, life.history_revision, life.trash_revision, reason]);
  if (pendingTrashCommand?.signature !== signature) {
    if (action === 'trash' && !window.confirm(`Move ${detail.record.run} to Trash? You have seven days to restore it. Then its run files are permanently deleted.`)) return;
    pendingTrashCommand = {signature, body:{revision:detail.revision, history_revision:life.history_revision,
      trash_revision:life.trash_revision ?? null, operation_id:'op_'+globalThis.crypto.randomUUID(), reason, confirmation}};
  }
  state.busy = true; updateLocks(); renderRunHistory(detail);
  try {
    const updated = await request('/api/run-logs/'+action, {method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify(pendingTrashCommand.body)}, {run:detail.record.run, build_id:pageParam('build_id')});
    pendingTrashCommand = null; $('trash-confirmation').value = ''; renderDetail(updated);
    status('run-history-status', action === 'trash' ? 'Moved to Trash. The deletion date is shown above.' : 'Run restored.');
  } catch (error) {
    if (error.status === 409) { pendingTrashCommand = null; $('conflict-note').hidden = false; }
    status('run-history-status', error.message, true);
  } finally { state.busy = false; updateLocks(); if (state.detail) renderRunHistory(state.detail); }
}
async function changeRunHistory(action) {
  const detail = state.detail, life = detail?.lifecycle;
  if (state.busy || !detail?.can_manage || !(action === 'delete-empty' ? life?.can_delete : life?.can_restore)) return;
  const reason = action === 'delete-empty' ? $('delete-reason').value.trim() : 'Restored by the run owner or administrator.';
  if (!reason) { status('run-history-status', 'Enter a reason before deleting this run.', true); return; }
  const signature = JSON.stringify([action,detail.record.run,detail.revision,life.history_revision,reason]);
  if (pendingHistoryCommand?.signature !== signature) {
    if (action === 'delete-empty' && !window.confirm(`Hide empty run “${runName(detail.record)}”? Its files remain and you can restore it from Trash / hidden runs.`)) return;
    pendingHistoryCommand = {signature,body:{revision:detail.revision,history_revision:life.history_revision,
      operation_id:'op_'+globalThis.crypto.randomUUID(),reason}};
  }
  state.busy = true; updateLocks(); renderRunHistory(detail);
  try {
    const updated = await request('/api/run-logs/'+action,{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify(pendingHistoryCommand.body)},{run:detail.record.run,build_id:pageParam('build_id')});
    pendingHistoryCommand = null;
    renderDetail(updated);
    status('run-history-status', action === 'delete-empty' ? 'Hidden without erasing files. You can restore it here.' : 'Run restored.');
  } catch (error) {
    if (error.status === 409) { pendingHistoryCommand = null; $('conflict-note').hidden = false; }
    status('run-history-status', error.message, true);
  } finally { state.busy = false; updateLocks(); if(state.detail) renderRunHistory(state.detail); }
}
function showLoadError(message) {
  $('run-detail').hidden = true; $('load-error').hidden = false;
  text($('load-error-message'), message);
  status('page-status', message, true);
}

setupInputs($('edit-setup'));
hooks.locks = updateLocks;
updateLocks();
const setupForm = $('setup-form');
setupForm.addEventListener('submit', async event => {
  event.preventDefault();
  if (!setupForm.reportValidity()) return;
  if (!state.detail || !canEnter() || !state.detail.can_manage) {
    status('setup-status', "You can't change this run's setup.", true); return;
  }
  const data = setupData(setupForm);
  await save(setupForm, () => update('setup', data), {after: detail => {
    renderDetail(detail); loadSetup(detail.record);
  }});
});
$('setup-reset').addEventListener('click', () => {
  if (state.busy || !state.detail) return;
  loadSetup(state.detail.record); dirty.delete('setup-form'); status('setup-status', '');
});
$('pin-run').addEventListener('click', () => changePin('pin'));
$('unpin-run').addEventListener('click', () => changePin('unpin'));
$('delete-empty-run').addEventListener('click', () => changeRunHistory('delete-empty'));
$('restore-run').addEventListener('click', () => state.detail?.lifecycle?.trashed ? changeTrash('restore-trash') : changeRunHistory('restore'));
$('trash-run').addEventListener('click', () => changeTrash('trash'));
$('reload-button').addEventListener('click', async () => {
  if (state.busy || !state.detail) return;
  state.busy = true; hooks.locks?.();
  try {
    const detail = await request('/api/run-logs/detail', {}, {run: state.detail.record.run});
    renderDetail(detail, !dirty.has('setup-form'));
    $('conflict-note').hidden = true;
    status('page-status', 'Latest saved record loaded. Your unsaved entries are still here.');
  } catch (error) { status('page-status', error.message, true); }
  finally { state.busy = false; hooks.locks?.(); }
});
bindEntryForms(detail => renderDetail(detail), {
  noteDraftKey: () => state.detail?.record?.run ? `note:${state.detail.record.run}` : null,
});

async function initialize() {
  try {
    await signIn();
    const run = pageParam('run');
    if (!run) { showLoadError('Choose a run to open.'); return; }
    state.busy = true; hooks.locks?.();
    try {
      const detail = await request('/api/run-logs/detail', {}, {run});
      renderDetail(detail, true);
      if (canEnter(detail.record) && $('note-form')) {
        keepDraft($('note-form'), `note:${detail.record.run}`);
        restoreDraft($('note-form'), `note:${detail.record.run}`);
      }
      try { await refreshPinState(); }
      catch (error) { status('page-status', error.message, true); }
    } catch (error) { showLoadError(`This run couldn't be loaded. ${error.message}`); }
    finally { state.busy = false; hooks.locks?.(); }
    if (state.detail?.record?.run) {
      await loadCell(state.detail.record.run);
      startCellPolling(state.detail.record.run, state.detail.record.status === 'open');
    }
  } catch (error) { showLoadError(error.message); }
}
void initialize();
'''


def render_runs() -> str:
    body = _RUNS_HTML
    if human_log_compat.enabled():
        body = body.replace('<button id="filter-deleted" type="button" class="secondary" data-filter="deleted" aria-pressed="false">Trash / hidden runs</button>', '')
    return shell.page(
        "runs", "Find a run", "Find a run", body, _RUNS_JS,
        intro="Search your team's runs or filter the list.",
    )


def render_run() -> str:
    body = _RUN_HTML_START + human_logs_ui.HTML + shell.ENTRY_FORMS_HTML() + _RUN_HTML_END
    return shell.page("run", "Run", "Run", body, shell.ENTRY_FORMS_JS + human_logs_ui.JS + _RUN_JS)
