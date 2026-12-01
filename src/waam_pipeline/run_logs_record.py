from . import run_logs_shell as shell


_RECORD_HTML_START = r'''
<section id="load-error" class="card" hidden><p id="load-error-message"></p><a class="button" href="/run-logs/runs">Find a run</a></section>
<section id="finished-note" class="card" hidden><p>This run is finished, so its layers can't change.</p><p id="finished-run-name"></p><a id="finished-run-link" class="button" href="/run-logs/run">See the run</a></section>
<div id="record-page" hidden>
<div id="record-auto-note" class="notice" hidden><p>Auto run: each exported cycle opens its layers here, and its VAR.DAT import records them. Add what the cell can't measure: height, width and a note.</p>
<label class="check" for="record-follow"><input id="record-follow" type="checkbox" checked><span>Follow the cell to the next open layer</span></label></div>
<section class="card"><p id="run-name" class="muted"></p><h2 id="layer-heading"></h2><p id="slot-physical" class="hint" hidden></p><p id="saved-state" class="muted"></p>
<div id="cell-moved" class="notice" hidden><p id="cell-moved-text"></p><button id="cell-moved-jump" type="button" class="secondary">Jump to it</button></div>
<nav class="layer-nav" aria-label="Choose a layer"><button id="previous-layer" type="button" class="secondary big" aria-label="Previous layer">← Previous</button><button id="next-layer" type="button" class="secondary big" aria-label="Next layer">Next →</button></nav>
<div id="pass-panel" hidden><p class="help">Other saved passes for this layer</p><div id="pass-buttons" class="actions"></div></div>
<a id="run-page-link" class="quiet" href="/run-logs/run">See the run</a></section>
<form id="layer-form" data-draft><fieldset><input name="layer" type="hidden">
<section class="step"><span class="step-number">1</span><h2>Before you weld</h2><div class="grid two">
<label for="record-pre-weld">Plate temperature before welding<input id="record-pre-weld" name="pre_weld" type="number" min="-50" max="2000" step="any" inputmode="decimal"></label>
<label for="record-unit">Temperature unit<select id="record-unit" name="unit"><option value="F">°F</option><option value="C">°C</option></select></label></div></section>
<section class="step"><span class="step-number">2</span><h2>Weld the layer <span class="hint">optional</span></h2>
<div id="cell-attempts" class="notice" hidden></div><div id="cell-layer" class="notice" hidden><p id="cell-layer-text"></p><button id="use-cell" type="button" class="secondary">Use these</button></div><div class="grid">
  <label for="record-voltage">Measured volts (V)<input id="record-voltage" name="voltage_v" type="number" min="0" max="200" step="any" inputmode="decimal"><span id="record-voltage-cell" class="hint" hidden>from the cell</span></label>
  <label for="record-current">Measured amps (A)<input id="record-current" name="current_a" type="number" min="0" max="2000" step="any" inputmode="decimal"><span id="record-current-cell" class="hint" hidden>from the cell</span></label>
  <label for="record-arc-time">Arc time (s)<input id="record-arc-time" name="arc_time_s" type="number" min="0" max="3600" step="any" inputmode="decimal"><span id="record-arc-time-cell" class="hint" hidden>from the cell</span></label></div></section>
<section class="step"><span class="step-number">3</span><h2>When the arc stops</h2><div class="grid">
<label id="reading-0-label" for="record-reading-0">Right when the arc stops<input id="record-reading-0" name="reading_0" type="number" min="-50" max="2000" step="any" inputmode="decimal"><span id="record-reading-0-cell" class="hint" hidden>from the cell</span></label>
<label id="reading-10-label" for="record-reading-10">10 s after<input id="record-reading-10" name="reading_10" type="number" min="-50" max="2000" step="any" inputmode="decimal"><span id="record-reading-10-cell" class="hint" hidden>from the cell</span></label>
<label id="reading-30-label" for="record-reading-30">30 s after<input id="record-reading-30" name="reading_30" type="number" min="-50" max="2000" step="any" inputmode="decimal"><span id="record-reading-30-cell" class="hint" hidden>from the cell</span></label>
<label id="reading-60-label" for="record-reading-60">60 s after<input id="record-reading-60" name="reading_60" type="number" min="-50" max="2000" step="any" inputmode="decimal"><span id="record-reading-60-cell" class="hint" hidden>from the cell</span></label></div>
<div class="actions"><button id="timer-button" type="button" class="secondary">Start timer</button><p id="timer-status" class="status" role="status" aria-live="polite"></p></div></section>
<section class="step"><span class="step-number">4</span><h2>Measure the wall</h2><div class="grid two">
<label for="record-height">Wall height (mm)<input id="record-height" name="height_mm" type="number" min="0" max="1000" step="any" inputmode="decimal"></label>
<label for="record-width">Wall width (mm)<input id="record-width" name="width_mm" type="number" min="0" max="1000" step="any" inputmode="decimal"></label></div></section>
<details class="card"><summary>More</summary><div class="grid two">
<label for="record-pass"><span id="record-pass-label">Pass</span><input id="record-pass" name="pass" type="number" min="1" step="1" inputmode="numeric" aria-labelledby="record-pass-label" aria-describedby="record-pass-hint"><span id="record-pass-hint" class="hint">Leave blank for the whole layer.</span></label>
<label class="check" for="record-interpass-held"><input id="record-interpass-held" name="interpass_held" type="checkbox" aria-labelledby="record-interpass-label" aria-describedby="record-interpass-hint"><span><span id="record-interpass-label">Plate kept hot between layers</span><span id="record-interpass-hint" class="hint">interpass held</span></span></label>
  <label class="full" for="record-note">Note for this layer<textarea id="record-note" name="note" maxlength="200"></textarea></label>
<label id="park-travel-field" for="record-park-travel" hidden>Seconds to drive to park (old sheets only)<input id="record-park-travel" name="park_travel_s_est" type="number" min="0" max="7200" step="any" inputmode="decimal"></label>
<div class="full"><h3>Other cooling readings</h3><p id="legacy-readings-notice" class="notice" hidden>This layer's readings were timed from arriving at park. They keep that timing.</p><div id="readings"></div><button id="add-reading" type="button" class="secondary">Add a reading</button></div>
</div></details>
<div class="actions"><button id="save-layer" type="submit" class="big">Save layer</button><button id="clear-layer" type="button" class="secondary">Clear form</button><p id="layer-status" class="status" role="status" aria-live="polite"></p></div>
</fieldset></form>
<div id="conflict-note" class="notice" hidden><p>Another teammate changed this run. Your entries are still here.</p><button id="reload-button" type="button" class="secondary">Load the latest</button></div>
'''


_RECORD_HTML_END = r'''
</div>
<section id="run-record" class="card" hidden aria-labelledby="run-record-heading">
<p id="record-status" class="status" role="status" aria-live="polite"></p>
<details id="run-record-fold">
<summary><h2 id="run-record-heading">What was recorded</h2></summary>
<p id="record-run-name" class="muted"></p>
<p id="record-downloads" class="actions" hidden><a id="record-weld-log-link" class="button secondary" href="/api/run-logs/weld-data-log" download>Weld Data Log (in, °F)</a>
<a id="record-weld-log-metric-link" class="button secondary" href="/api/run-logs/weld-data-log" download>Weld Data Log (mm, °C)</a>
<a id="record-reading-tables-link" class="button secondary" href="/api/run-logs/weld-data-log" download>Reading tables (CSV ZIP)</a></p>
<div id="gaps-strip" class="gaps-strip" role="group" aria-label="Every layer of this run, by what was recorded"></div>
<p class="muted gaps-key"><span class="gap-key ok">recorded</span> <span class="gap-key partial">partial</span> <span class="gap-key missing">missing</span> <span class="gap-key na">not expected</span> · each bar's cells: plan, arc samples, thermal, T-before, T-after, log row, height × width</p>
<div class="record-layout">
<nav id="layer-list" class="layer-list" aria-label="Layers and beads" aria-describedby="layer-list-hint"></nav>
<div class="record-detail">
<p id="layer-list-hint" class="hint">Arrow keys move through the layers (up and down) and beads (left and right).</p>
<div class="grid two">
<label for="layer-picker">Layer<select id="layer-picker"></select></label>
<label for="bead-picker">Bead<select id="bead-picker" disabled><option value="">All beads</option></select></label></div>
<h3 id="selection-heading" class="selection-heading"></h3><p id="selection-state"></p>
<section aria-labelledby="weld-heading"><h3 id="weld-heading">Weld</h3><div id="weld-summary"></div><div id="weld-charts" class="charts"></div></section>
<section aria-labelledby="interpass-heading"><h3 id="interpass-heading">Interpass readings</h3><div id="interpass-table"></div></section>
<section aria-labelledby="thermal-heading"><h3 id="thermal-heading">Cooling after arc-off</h3>
<div class="grid two"><label for="threshold-input"><span id="threshold-label">Interpass target (°C)</span><input id="threshold-input" type="number" min="-40" max="2552" step="any" inputmode="decimal" aria-labelledby="threshold-label"></label></div>
<p id="dwell-readout" class="status"></p><div id="thermal-chart" class="charts"></div><p id="thermal-marks" class="muted"></p></section>
<section aria-labelledby="entries-heading"><h3 id="entries-heading">Log entries</h3><div id="layer-entries"></div></section>
</div></div>
<section aria-labelledby="width-surveys-heading">
<details id="width-surveys-fold">
<summary><h3 id="width-surveys-heading">Experimental width surveys</h3></summary>
<p class="hint">Wire contact readings are kept separately from manual widths. They are not physically qualified, do not fill the Width box, and are not used to control the process. Calibration spread is repeatability, not total measurement uncertainty.</p>
<div id="width-surveys"></div>
<div id="width-record-controls"><form id="width-record-form" hidden><fieldset><legend>File an experimental survey</legend>
<p class="hint">Choose a filed plan and its exact cell recording. This imports saved evidence; it does not run a job or read the controller.</p>
<div class="grid two"><label for="width-source">Source run<select id="width-source" required></select></label>
<label for="width-plan">Filed plan<select id="width-plan" required></select></label>
<label for="width-calibration">Accepted calibration<select id="width-calibration"><option value="">None — keep raw spans</option></select></label>
<label for="width-cell-run">Cell recording key<input id="width-cell-run" required maxlength="64" autocomplete="off"></label></div>
<button id="width-record-button" type="submit">File survey evidence</button>
</fieldset></form></div><p id="width-status" class="status" role="status" aria-live="polite"></p>
</details>
</section>
</details>
</section>
'''


_RECORD_JS = r'''
const layerForm = $('layer-form');
const localStore = storage('local'), sessionStore = storage('session');
const FIXED_SECONDS = ['0', '10', '30', '60'];
const FIELD_NAMES = ['layer', 'pass', 'unit', 'pre_weld', 'reading_0', 'reading_10', 'reading_30', 'reading_60',
  'height_mm', 'width_mm', 'park_travel_s_est', 'current_a', 'voltage_v', 'arc_time_s', 'interpass_held', 'note'];
const TIMER_POINTS = [
  {seconds: 0, name: 'reading_0', label: 'Right when the arc stops'},
  {seconds: 10, name: 'reading_10', label: '10 s after'},
  {seconds: 30, name: 'reading_30', label: '30 s after'},
  {seconds: 60, name: 'reading_60', label: '60 s after'},
];


const layerState = {layer: 0, pass: null, unit: 'F', preferredUnit: 'F', timer: null, timerStarted: null, timerPrompt: -1,
  timed: false};

const CELL_FIELDS = [['voltage_v', 'volts', 'record-voltage-cell', 1], ['current_a', 'amps', 'record-current-cell', 0],
  ['arc_time_s', 'arc_s', 'record-arc-time-cell', 0]];
const COOLING_CELL_FIELDS = FIXED_SECONDS.map(seconds =>
  [`reading_${seconds}`, seconds, `record-reading-${seconds}-cell`]);
let activeRun = null, cellLayers = {}, cellCandidates = {}, acceptedCell = null;
function heldValue() {
  const input=field(layerForm,'interpass_held');
  return independentLogs ? (input.value==='' ? null : input.value==='yes') : input.checked;
}
function setHeld(value) {
  const input=field(layerForm,'interpass_held');
  if (independentLogs) input.value=value==null ? '' : value ? 'yes' : 'no';
  else input.checked=value===true;
}
function cellSlot() {
  return independentLogs && layerState.pass != null ? `${layerState.layer}:p${layerState.pass}` : String(layerState.layer);
}

function renderAttemptChoices() {
  const host = $('cell-attempts'); host.replaceChildren();
  const choices = independentLogs || layerState.pass == null ? cellCandidates[cellSlot()] || [] : [];
  host.hidden = choices.length < (independentLogs ? 1 : 2);
  if (host.hidden) return;
  host.append(element('p', '', 'Select the attempt whose evidence belongs in this row. Typed measurements are kept.'));
  for (const choice of choices) {
    const selected = cellLayers[cellSlot()];
    const button = element('button', 'secondary', `${choice.label ? choice.label+' · ' : ''}${date(choice.started_at)}${choice.seq_from!=null ? ' · sample '+choice.seq_from : ''} · ${choice.coverage?.status || 'unknown'} coverage`);
    button.type = 'button';
    button.disabled = state.busy || !canEnter() ||
      (selected?.selected && selected.evidence_sha256 === choice.evidence_sha256);
    button.addEventListener('click', async () => {
      if (state.busy) return;
      state.busy = true; updateLocks(); renderAttemptChoices();
      try {
        state.detail = await update('cell-selection', {layer: layerState.layer,
          ...(independentLogs ? {pass:layerState.pass} : {}),
          run_key: choice.run_key, evidence_sha256: choice.evidence_sha256,
          ...(choice.archive ? {archive: choice.archive} : {})});
        await loadCellLayers();
        status('layer-status', 'Attempt selected. Your typed entries were kept.');
      } catch (error) { status('layer-status', error.message, true); }
      finally { state.busy = false; updateLocks(); refreshCellChrome(); }
    });
    host.append(button);
  }
}

function cellEntry() {
  if ((!independentLogs && layerState.pass != null) || !Object.hasOwn(cellLayers, cellSlot())) return null;
  const entry = cellLayers[cellSlot()];
  if (!entry || typeof entry !== 'object') return null;
  const hasArc = CELL_FIELDS.some(([, key]) => entry[key] != null && entry[key] !== '' && Number.isFinite(Number(entry[key])));
  const hasThermal = entry.thermal && typeof entry.thermal === 'object';
  return hasArc || hasThermal ? entry : null;
}
function clearCellMarks() {
  for (const [, , mark] of [...CELL_FIELDS, ...COOLING_CELL_FIELDS]) {
    const node = $(mark); if (node) node.hidden = true;
  }
}
function imageUnavailableText(reading) {
  if (reading?.image_status !== 'unavailable') return '';
  const reason = typeof reading.image_note === 'string' ?
    reading.image_note.trim().replace(/^Image unavailable:\s*/i, '').slice(0, 200) : '';
  return reason ? `Image unavailable: ${reason}` : 'Image unavailable';
}
function clearImageNotices() {
  for (const notice of layerForm.querySelectorAll('.image-unavailable')) notice.remove();
}
function paintImageNotice(input, reading) {
  const message = imageUnavailableText(reading);
  if (message) input.closest('label').append(element('span', 'hint image-unavailable', message));
}
function cellTemperatureValue(celsius) {
  if (celsius == null || celsius === '') return null;
  const measured = Number(celsius);
  if (!Number.isFinite(measured)) return null;
  return Math.round(layerState.unit === 'F' ? measured * 9 / 5 + 32 : measured);
}
function cellCoolingText(entry) {
  const thermal = entry.thermal, cooling = thermal?.cooling;
  if (!cooling || typeof cooling !== 'object') return '';
  const ranges = thermal.cooling_range || {};
  const readings = FIXED_SECONDS.map(seconds => {
    if (ranges[seconds] === 'below' || ranges[seconds] === 'above') return `${ranges[seconds]} range`;
    return cellTemperatureValue(cooling[seconds]) ?? '—';
  });
  return `cooling 0/10/30/60 s: ${readings.join(', ')} °${layerState.unit}`;
}
function refreshCellChrome() {
  renderAttemptChoices();
  const box = $('cell-layer'); if (!box) return;
  const entry = cellEntry(); box.hidden = !entry;
  if (entry) {
    const parts = [];
    if (entry.source_unavailable) parts.push('Showing the saved selection; its current source is unavailable');
    if (entry.newer_evidence) parts.push('Newer evidence is available; the saved selection is unchanged');
    if (entry.coverage && entry.coverage.status !== 'complete')
      parts.push('Incomplete weld coverage; full-weld figures cannot be filled from this recording');
    if ([entry.volts, entry.amps, entry.arc_s].every(value =>
      value != null && value !== '' && Number.isFinite(Number(value)))) {
      parts.push(`${Number(entry.volts).toFixed(1)} V, ${Math.round(entry.amps)} A, arc ${Math.round(entry.arc_s)} s`);
    }
    const cooling = cellCoolingText(entry); if (cooling) parts.push(cooling);
    text($('cell-layer-text'), `From the cell: ${parts.join(' · ')}`);
  }
  const use = $('use-cell'); if (use) use.disabled = state.busy || !canEnter();
}
function useCell() {
  const entry = cellEntry();
  if (!entry || state.busy || !canEnter()) return;
  if (independentLogs && entry.archive) {
    if (acceptedCell && acceptedCell.evidence_sha256 !== entry.evidence_sha256 &&
        Object.entries(acceptedCell.fields).some(([name,measured])=>number(layerForm,name)===measured)) {
      status('layer-status','Clear the earlier accepted cell values before using a different attempt.',true); return;
    }
    if (!acceptedCell || acceptedCell.evidence_sha256 !== entry.evidence_sha256)
      acceptedCell={archive:entry.archive,run_key:entry.run_key,evidence_sha256:entry.evidence_sha256,fields:{}};
  }
  let weldFilled = 0, coolingFilled = 0;
  for (const [name, key, mark, digits] of CELL_FIELDS) {
    if (entry.coverage && entry.coverage.status !== 'complete') continue;
    const input = field(layerForm, name), raw = entry[key], measured = Number(raw);

    if (input.value.trim() !== '' || raw == null || raw === '' || !Number.isFinite(measured)) continue;
    const rounded = Number(measured.toFixed(digits));
    if (rounded < Number(input.getAttribute('min')) || rounded > Number(input.getAttribute('max'))) continue;
    input.value = String(rounded); $(mark).hidden = false; weldFilled++;
    if (independentLogs && acceptedCell) acceptedCell.fields[name]=rounded;
  }
  if (layerForm.dataset.readingsBasis !== 'park') {
    const cooling = entry.thermal?.cooling || {}, ranges = entry.thermal?.cooling_range || {};
    const settling = entry.thermal?.cooling_settling || {};
    for (const [name, seconds, mark] of COOLING_CELL_FIELDS) {
      const input = field(layerForm, name), measured = cellTemperatureValue(cooling[seconds]);
      if (input.value.trim() !== '' || measured == null || ranges[seconds] != null || settling[seconds] === true) continue;
      if (measured < Number(input.getAttribute('min')) || measured > Number(input.getAttribute('max'))) continue;
      input.value = String(measured); $(mark).hidden = false; coolingFilled++;
      if (independentLogs && acceptedCell) acceptedCell.fields[name]=measured;
    }
  }
  if (weldFilled || coolingFilled) { markDirty(layerForm); persistLayerDraft(); }
  let message;
  if (weldFilled && coolingFilled) message = 'Filled the empty weld and cooling boxes from the cell. Check them before you save.';
  else if (weldFilled) message = 'Filled the empty weld boxes from the cell. Check them before you save.';
  else if (coolingFilled) message = 'Filled the empty cooling boxes from the cell. Check them before you save.';
  else if (entry.thermal?.cooling) message = 'The weld and cooling boxes already have values or no usable cell readings, so nothing was changed.';
  else message = 'The weld boxes already have values, so nothing was changed.';
  status('layer-status', message);
}
async function loadCellLayers() {
  try {
    const data = await request('/api/run-logs/cell', {}, {run: activeRun});
    cellLayers = data.layers && typeof data.layers === 'object' && !Array.isArray(data.layers) ? data.layers : {};
    cellCandidates = data.layer_candidates || {};
  } catch { cellLayers = {}; cellCandidates = {}; }
  refreshCellChrome();
}

function validWhole(raw, minimum) {
  if (raw == null || raw === '') return null;
  const parsed = Number(raw);
  return Number.isInteger(parsed) && parsed >= minimum ? parsed : null;
}
function normalizedPass(raw) { return raw == null || raw === '' ? null : Number(raw); }
function sameSlot(row, layer, pass) {
  return Number(row.layer) === layer && normalizedPass(row.pass) === pass;
}
function rowFor(layer = layerState.layer, pass = layerState.pass) {
  return (state.detail?.record?.layer_log || []).find(row => sameSlot(row, layer, pass)) || null;
}
function draftKey() { return activeRun && state.workspace ? `runlogs:draft:${state.workspace}:${activeRun}` : null; }
function clearLayerDraft() {
  const key = draftKey(); if (key) sessionStore.remove(key);
  dirty.delete('layer-form');
}
function rememberedUnit() {
  const saved = localStore.get('runlogs:unit');
  return saved === 'C' || saved === 'F' ? saved : 'F';
}
function update(action, data) {
  return request('/api/run-logs/update', {method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({revision: state.detail.revision, action, data})}, {run: state.detail.record.run});
}
function addReading(seconds = '', measured = '', secondsLabel = layerForm.dataset.readingsBasis === 'park' ?
                    'Seconds after park' : 'Seconds after arc off') {
  const row = document.createElement('div'); row.className = 'reading';
  for (const [name, labelText, entry, minimum, maximum] of [
    ['seconds', secondsLabel, seconds, 0, 7200], ['temperature', 'Temperature', measured, -50, 2000],
  ]) {
    const label = document.createElement('label'); text(label, labelText);
    const input = document.createElement('input'); input.type = 'number'; input.step = 'any';
    input.min = String(minimum); input.max = String(maximum); input.required = true;
    input.dataset.reading = name; input.value = entry; input.inputMode = 'decimal';
    input.addEventListener('input', () => {
      for (const notice of row.querySelectorAll('.image-unavailable')) notice.remove();
    });
    connectLabel(label, input, `cooling-${name}`); label.append(input); row.append(label);
  }
  const remove = element('button', 'secondary', 'Remove'); remove.type = 'button';
  remove.addEventListener('click', () => {
    if (state.busy) return;
    row.remove(); markDirty(layerForm); persistLayerDraft();
  });
  row.append(remove); $('readings').append(row);
  return row;
}
function layerData(form) {
  const readings = {};
  for (const seconds of FIXED_SECONDS) {
    const measured = value(form, `reading_${seconds}`);
    if (measured !== '') readings[seconds] = Number(measured);
  }
  for (const row of $('readings').children) {
    const seconds = row.querySelector('[data-reading=seconds]').value.trim();
    const measured = row.querySelector('[data-reading=temperature]').value.trim();
    if (!seconds || !measured) throw new Error('Each cooling reading needs both seconds and temperature.');
    const key = String(Number(seconds));
    if (Object.hasOwn(readings, key)) throw new Error('Cooling reading times must be different.');
    readings[key] = Number(measured);
  }
  const height = number(form, 'height_mm');
  const data = {layer: number(form, 'layer'), pass: number(form, 'pass'), pass_base: 1, unit: value(form, 'unit'),
    pre_weld: number(form, 'pre_weld'), readings, park_travel_s_est: number(form, 'park_travel_s_est'),
    height_mm: height, height_source: height == null ? null : state.layerHeightSource || 'manual', width_mm: number(form, 'width_mm'),
    current_a: number(form, 'current_a'), voltage_v: number(form, 'voltage_v'), arc_time_s: number(form, 'arc_time_s'),
    interpass_held: heldValue(), note: value(form, 'note')};
  if (form.dataset.readingsBasis !== 'park') data.readings_basis = 'arc_off';
  if (independentLogs && acceptedCell) {
    const fields=Object.fromEntries(Object.entries(acceptedCell.fields).filter(([name,measured])=>number(form,name)===measured));
    if (Object.keys(fields).length) data.cell_evidence={...acceptedCell,fields};
  }
  return data;
}
function applyReadingBasis(basis) {
  layerForm.dataset.readingsBasis = basis;
  const legacy = basis === 'park';
  $('legacy-readings-notice').hidden = !legacy;
  $('park-travel-field').hidden = !legacy;
  for (const seconds of FIXED_SECONDS) field(layerForm, `reading_${seconds}`).disabled = legacy;
}
function resetLayerForm() {
  acceptedCell = null;
  clearImageNotices();
  resetForm(layerForm); $('readings').replaceChildren();
  layerState.unit = value(layerForm, 'unit');
  state.layerHeightSource = null; delete layerForm.dataset.readingsBasis;
  for (const seconds of FIXED_SECONDS) field(layerForm, `reading_${seconds}`).disabled = false;
  $('legacy-readings-notice').hidden = true; $('park-travel-field').hidden = true;
}
function editLayer(row) {
  resetLayerForm();
  if (independentLogs && row.cell_evidence) {
    const {archive,run_key,evidence_sha256,fields}=row.cell_evidence;
    acceptedCell={archive,run_key,evidence_sha256,fields:{...fields}};
  }
  for (const name of ['layer', 'pass', 'unit', 'pre_weld', 'height_mm', 'width_mm', 'park_travel_s_est',
    'current_a', 'voltage_v', 'arc_time_s', 'note']) field(layerForm, name).value = row[name] ?? '';
  layerState.unit = value(layerForm, 'unit');
  setHeld(row.interpass_held);
  const savedReadings = Object.entries(row.readings || {});
  const legacy = row.readings_basis == null && savedReadings.length > 0;
  applyReadingBasis(legacy ? 'park' : 'arc_off');
  paintImageNotice(field(layerForm, 'pre_weld'), row.pre_weld_provenance);
  for (const [seconds, reading] of savedReadings) {
    const fixed = FIXED_SECONDS.includes(String(Number(seconds)));
    if (!legacy && fixed) {
      const input = field(layerForm, `reading_${Number(seconds)}`); input.value = reading;
      paintImageNotice(input, row.reading_provenance?.[seconds]);
    } else {
      const added = addReading(seconds, reading, legacy ? 'Seconds after park' : 'Seconds after arc off');
      paintImageNotice(added.querySelector('[data-reading=temperature]'), row.reading_provenance?.[seconds]);
    }
  }
  state.layerHeightSource = row.height_source || null;
}
function emptyLayer(layer, pass) {
  resetLayerForm();
  field(layerForm, 'layer').value = layer;
  field(layerForm, 'pass').value = pass ?? '';
  field(layerForm, 'unit').value = layerState.preferredUnit;
  layerState.unit = layerState.preferredUnit;
  applyReadingBasis('arc_off');
}
function layerLabel(layer) { return layer === 0 ? 'Layer 0 (first layer)' : `Layer ${layer}`; }
function renderPassButtons() {
  const container = $('pass-buttons'); container.replaceChildren();
  const seen = new Set(), passes = [];
  for (const row of state.detail?.record?.layer_log || []) {
    if (Number(row.layer) !== layerState.layer) continue;
    const pass = normalizedPass(row.pass), key = pass == null ? 'whole' : String(pass);
    if (seen.has(key) || pass === layerState.pass) continue;
    seen.add(key); passes.push(pass);
  }
  passes.sort((left, right) => left == null ? -1 : right == null ? 1 : left - right);
  for (const pass of passes) {
    const button = element('button', 'secondary pass-slot', pass == null ? 'Whole layer' : `Pass ${pass}`);
    button.type = 'button'; button.addEventListener('click', () => navigateSlot(layerState.layer, pass));
    container.append(button);
  }
  $('pass-panel').hidden = !passes.length;
}
function refreshSlotChrome() {
  text($('layer-heading'), layerLabel(layerState.layer));
  const saved = rowFor(); text($('saved-state'), saved ? `Saved ${date(saved.at)}` : 'Not recorded yet');
  text($('save-layer'), `Save layer ${layerState.layer}`);
  renderPassButtons(); refreshCellChrome(); updateLocks();
}
function clearDueLabels() {
  for (const point of TIMER_POINTS) {
    const label = $(`${point.name.replace('_', '-')}-label`); if (label) label.classList.remove('due');
  }
}
function stopTimer(message = '', clearDue = false) {
  if (layerState.timer != null) window.clearInterval(layerState.timer);
  layerState.timer = null; layerState.timerStarted = null; layerState.timerPrompt = -1;
  const button = $('timer-button'); if (button) text(button, 'Start timer');
  if ((message || clearDue) && $('timer-status')) status('timer-status', message);
  if (clearDue) clearDueLabels();
}
function timerTick() {
  if (layerState.timerStarted == null) return;
  const elapsed = Math.max(0, (Date.now() - layerState.timerStarted) / 1000);
  let reached = -1;
  for (let index = 0; index < TIMER_POINTS.length; index++) if (elapsed >= TIMER_POINTS[index].seconds) reached = index;
  if (reached > layerState.timerPrompt) {
    const point = TIMER_POINTS[reached]; layerState.timerPrompt = reached;
    status('timer-status', `Now: ${point.label}. Type the temperature.`);
    $(`${point.name.replace('_', '-')}-label`).classList.add('due');
    field(layerForm, point.name).focus();
    try { navigator.vibrate?.(200); } catch {}
    if (point.seconds === 60) stopTimer("That's all four readings.");
    return;
  }
  const next = TIMER_POINTS.find(point => point.seconds > elapsed);
  if (next) status('timer-status', `Next: ${next.label}, in ${Math.max(0, Math.ceil(next.seconds - elapsed))} s`);
}
function startTimer() {
  if (state.busy || layerForm.dataset.readingsBasis === 'park' || !canEnter()) return;
  clearDueLabels(); layerState.timerStarted = Date.now(); layerState.timerPrompt = -1; layerState.timed = true;
  layerState.timer = window.setInterval(timerTick, 250); text($('timer-button'), 'Stop timer'); timerTick();
}
function openSlot(layer, pass = null) {
  stopTimer('', true);
  layerState.layer = layer; layerState.pass = pass;
  const saved = rowFor(layer, pass);
  clearCellMarks();
  if (saved) editLayer(saved); else emptyLayer(layer, pass);
  setPageParams({ir_layer: layer, layer: null, pass}); dirty.delete('layer-form'); status('layer-status', '');
  refreshSlotChrome(); followFormSlot(layer, pass);
}
function navigateSlot(layer, pass = null) {
  if (state.busy) return;
  if (dirty.has('layer-form') && !window.confirm(`Discard your unsaved entries for layer ${layerState.layer}?`)) return;
  clearLayerDraft(); releaseFollow(); openSlot(layer, pass);
}

function releaseFollow() {
  layerState.timed = false;
  const moved = $('cell-moved'); if (moved) moved.hidden = true;
}

function urlLayer() { return validWhole(pageParam('ir_layer') ?? pageParam('layer'), 0); }
function draftObject() {
  const draft = {};
  for (const name of FIELD_NAMES) {
    const input = field(layerForm, name);
    draft[name] = name === 'interpass_held' ? heldValue() : input.value;
  }
  draft.layer = number(layerForm, 'layer'); draft.pass = number(layerForm, 'pass'); draft.unit = value(layerForm, 'unit');
  draft.otherReadings = [...$('readings').children].map(row => ({
    seconds: row.querySelector('[data-reading=seconds]').value,
    temperature: row.querySelector('[data-reading=temperature]').value,
  }));
  draft.basis = layerForm.dataset.readingsBasis || 'arc_off'; draft.heightSource = state.layerHeightSource || null;
  if (independentLogs) draft.acceptedCell=acceptedCell;
  return draft;
}
function persistLayerDraft() {
  const key = draftKey();
  if (!key || !dirty.has('layer-form')) return;
  sessionStore.set(key, JSON.stringify(draftObject()));
}
function readLayerDraft() {
  const key = draftKey(), raw = key ? sessionStore.get(key) : null;
  if (!raw) return null;
  try {
    const draft = JSON.parse(raw), layer = validWhole(draft?.layer, 0);
    const pass = draft?.pass == null || draft.pass === '' ? null : validWhole(draft.pass, 1);
    if (layer == null || (draft?.pass != null && draft.pass !== '' && pass == null) || !['F', 'C'].includes(draft.unit) ||
        !['arc_off', 'park'].includes(draft.basis) || !Array.isArray(draft.otherReadings) ||
        !draft.otherReadings.every(reading => reading && typeof reading === 'object')) throw new Error('invalid');
    draft.layer = layer; draft.pass = pass; return draft;
  } catch { sessionStore.remove(key); return null; }
}
function restoreLayerDraft(draft) {
  openSlot(draft.layer, draft.pass);
  clearImageNotices();
  applyReadingBasis(draft.basis);
  for (const name of FIELD_NAMES) {
    if (!Object.hasOwn(draft, name)) continue;
    const input = field(layerForm, name);
    if (name === 'interpass_held') setHeld(draft[name]);
    else input.value = draft[name] ?? '';
  }
  $('readings').replaceChildren();
  for (const reading of draft.otherReadings) addReading(reading.seconds ?? '', reading.temperature ?? '');
  state.layerHeightSource = draft.heightSource || null;
  if (independentLogs) acceptedCell=draft.acceptedCell || null;
  layerState.unit = value(layerForm, 'unit');
  dirty.add('layer-form');
  const message = `We kept your unsaved entries for layer ${draft.layer}. Save them or clear the form.`;
  status('layer-status', message); status('page-status', message); updateLocks();
}
function updateLocks() {
  const open = canEnter();
  if (layerForm) layerForm.querySelector('fieldset').disabled = state.busy || !open;
  const previous = $('previous-layer'); if (previous) previous.disabled = state.busy || !open || layerState.layer === 0;
  const next = $('next-layer'); if (next) next.disabled = state.busy || !open;
  const timer = $('timer-button'); if (timer) timer.disabled = state.busy || !open || layerForm.dataset.readingsBasis === 'park';
  for (const button of document.querySelectorAll('.pass-slot')) button.disabled = state.busy || !open;
  const use = $('use-cell'); if (use) use.disabled = state.busy || !open;
  for (const id of ['note-form', 'upload-form', 'temperature-form']) {
    const form = $(id); if (form) form.querySelector('fieldset').disabled = state.busy || !open;
  }
  const reload = $('reload-button'); if (reload) reload.disabled = state.busy;
}
function showLoadError(message) {
  const page = $('record-page'); if (page) page.hidden = true;
  $('finished-note').hidden = true; $('load-error').hidden = false;
  text($('load-error-message'), message); status('page-status', message, true);
}
function showFinished(record) {
  const fold = $('run-record-fold'); if (fold) fold.open = true;
  $('load-error').hidden = true; $('finished-note').hidden = false;
  text($('finished-run-name'), runName(record));
  $('finished-run-link').href = pageHref('/run-logs/run', {run: record.run, build_id: pageParam('build_id')});
  const page = $('record-page'); if (page) page.remove();
  widthForm.remove();
  status('page-status', "This run is finished, so its layers can't change.");
}

$('add-reading').addEventListener('click', () => {
  if (state.busy) return;
  addReading(); markDirty(layerForm); persistLayerDraft();
});
$('timer-button').addEventListener('click', () => {
  if (layerState.timer == null) startTimer(); else stopTimer('Timer stopped.');
});
$('previous-layer').addEventListener('click', () => {
  if (layerState.layer > 0) navigateSlot(layerState.layer - 1, null);
});
$('next-layer').addEventListener('click', () => navigateSlot(layerState.layer + 1, null));
$('clear-layer').addEventListener('click', () => {
  if (state.busy) return;
  if (dirty.has('layer-form') && !window.confirm('Discard what you typed in this form?')) return;
  clearLayerDraft(); openSlot(layerState.layer, layerState.pass); status('layer-status', 'Form cleared.');
});
const unitInput = field(layerForm, 'unit');

unitInput.addEventListener('input', event => event.stopPropagation());
unitInput.addEventListener('change', event => {
  event.stopPropagation();
  const selected = value(layerForm, 'unit'), previous = layerState.unit;
  if (selected === previous) return;
  if (selected !== 'F' && selected !== 'C') { unitInput.value = previous; return; }
  const inputs = ['pre_weld', ...FIXED_SECONDS.map(seconds => `reading_${seconds}`)].map(name => field(layerForm, name));
  inputs.push(...$('readings').querySelectorAll('[data-reading=temperature]'));
  let convert = false;
  if (inputs.some(input => input.value.trim() !== '')) {
    convert = window.confirm(`Convert the temperatures in this form from °${previous} to °${selected}?`);
    if (!convert && !window.confirm(`Keep the same numbers and mark them as °${selected} instead?`)) {
      unitInput.value = previous;
      return;
    }
  }
  if (convert) {
    for (const input of inputs) {
      if (input.value.trim() === '') continue;
      const measured = Number(input.value);
      if (!Number.isFinite(measured)) continue;
      const converted = selected === 'F' ? measured * 9 / 5 + 32 : (measured - 32) * 5 / 9;
      input.value = Number(converted.toFixed(2));
      if (independentLogs && acceptedCell?.fields[input.name] === measured)
        acceptedCell.fields[input.name]=Number(input.value);
    }
  }
  if (independentLogs && acceptedCell && !convert)
    acceptedCell.fields=Object.fromEntries(Object.entries(acceptedCell.fields).filter(([name])=>!name.startsWith('reading_')));
  layerState.unit = selected; layerState.preferredUnit = selected; localStore.set('runlogs:unit', selected);
  refreshCellChrome(); markDirty(layerForm); persistLayerDraft();
});
field(layerForm, 'height_mm').addEventListener('input', () => { state.layerHeightSource = 'manual'; });
for (const [name, , mark] of CELL_FIELDS) field(layerForm, name).addEventListener('input', () => { $(mark).hidden = true; });
for (const [name, , mark] of COOLING_CELL_FIELDS) field(layerForm, name).addEventListener('input', () => {
  $(mark).hidden = true;
  for (const notice of field(layerForm, name).closest('label').querySelectorAll('.image-unavailable')) notice.remove();
});
field(layerForm, 'pre_weld').addEventListener('input', () => {
  for (const notice of field(layerForm, 'pre_weld').closest('label').querySelectorAll('.image-unavailable')) notice.remove();
});
$('use-cell').addEventListener('click', useCell);
layerForm.addEventListener('input', persistLayerDraft);
layerForm.addEventListener('change', persistLayerDraft);
layerForm.addEventListener('submit', async event => {
  event.preventDefault();
  if (state.busy || !layerForm.reportValidity() || !canEnter()) return;
  let data;
  try { data = layerData(layerForm); }
  catch (error) { status('layer-status', error.message, true); return; }
  const exists = (state.detail.record.layer_log || []).some(row => sameSlot(row, data.layer, data.pass));
  const slot = data.pass == null ? 'the whole layer' : `pass ${data.pass}`;
  if (exists && !window.confirm(`Replace the saved values for layer ${data.layer}, ${slot}?`)) return;
  const savedLayer = data.layer;
  const detail = await save(layerForm, () => update('layer-row', data), {reset: false, after: () => {
    clearLayerDraft(); stopTimer('', true); releaseFollow(); openSlot(savedLayer + 1, null);
  }});
  if (!detail) return;
  const message = `Saved layer ${savedLayer}. You're on layer ${savedLayer + 1} now.`;
  status('layer-status', message); status('page-status', message);
});
$('reload-button').addEventListener('click', async () => {
  if (state.busy || !state.detail) return;
  state.busy = true; hooks.locks?.();
  try {
    const detail = await request('/api/run-logs/detail', {}, {run: activeRun});
    state.detail = detail; text($('run-name'), runName(detail.record)); refreshSlotChrome();
    $('conflict-note').hidden = true;
    status('page-status', 'Latest saved record loaded. Your unsaved entries are still here.');
  } catch (error) { status('page-status', error.message, true); }
  finally { state.busy = false; hooks.locks?.(); }
});
window.addEventListener('pagehide', () => { stopTimer(); stopRecordPoll(); });
hooks.locks = updateLocks;
updateLocks();
bindEntryForms(() => refreshSlotChrome(), {noteDraftKey: () => activeRun ? `note:${activeRun}` : null});


const SVG_NS = 'http://www.w3.org/2000/svg';
const RECORD_ITEMS = ['plan', 'arc', 'thermal', 't_before', 't_after', 'row', 'size'];
const ITEM_NAMES = {plan: 'plan', arc: 'arc samples', thermal: 'thermal', t_before: 'T-before', t_after: 'T-after',
  row: 'log row', size: 'height × width'};
const STATUS_WORDS = {recorded: '✓ Recorded', partial: '◐ Partial', missing: '✕ Missing'};

const recordView = {data: null, token: 0, thresholdC: null, moving: false, poll: null, keyboard: false, openKey: null,
  attempt: null, want: {}, jump: null};

function svgNode(tag, attributes = {}) {
  const node = document.createElementNS(SVG_NS, tag);
  for (const [key, item] of Object.entries(attributes)) node.setAttribute(key, String(item));
  return node;
}
function finiteNumber(item) { return item != null && item !== '' && Number.isFinite(Number(item)); }
function fixed(item, digits = 1) { return finiteNumber(item) ? Number(item).toFixed(digits) : '—'; }

function lineChart(caption, unit, series, lines = [], xLabel = 's') {
  const width = 340, height = 170, left = 44, right = 10, top = 12, bottom = 28;
  const drawn = series.filter(item => item.t.length && item.v.some(finiteNumber));
  const figure = element('figure', 'chart'); figure.append(element('figcaption', '', caption));
  if (!drawn.length) { figure.append(element('p', 'muted', 'No data.')); return figure; }
  const xs = drawn.flatMap(item => item.t.map(Number)), ys = drawn.flatMap(item => item.v.filter(finiteNumber).map(Number));
  ys.push(...lines.map(line => Number(line.y)).filter(Number.isFinite));
  let low = Math.min(...ys), high = Math.max(...ys);
  if (high - low < 1e-9) { low -= 1; high += 1; }
  const xLow = Math.min(...xs), xHigh = Math.max(...xs) > xLow ? Math.max(...xs) : xLow + 1;
  const x = value => left + (value - xLow) / (xHigh - xLow) * (width - left - right);
  const y = value => top + (high - value) / (high - low) * (height - top - bottom);
  const svg = svgNode('svg', {viewBox: `0 0 ${width} ${height}`, role: 'img', class: 'line-chart'});
  svg.setAttribute('aria-label', `${caption}: ${drawn.map(item => `${item.name} ${fixed(Math.min(...item.v.filter(finiteNumber)))}–` +
    `${fixed(Math.max(...item.v.filter(finiteNumber)))} ${unit}`).join('; ')} over ${fixed(xHigh - xLow, 0)} ${xLabel}`);
  svg.append(svgNode('line', {x1: left, y1: height - bottom, x2: width - right, y2: height - bottom, class: 'axis'}));
  svg.append(svgNode('line', {x1: left, y1: top, x2: left, y2: height - bottom, class: 'axis'}));
  for (const [value, anchorY] of [[high, top + 4], [low, height - bottom]]) {
    const label = svgNode('text', {x: left - 4, y: anchorY, 'text-anchor': 'end', class: 'tick'});
    label.textContent = fixed(value, Math.abs(high - low) < 10 ? 1 : 0); svg.append(label);
  }
  for (const [value, anchor] of [[xLow, 'start'], [xHigh, 'end']]) {
    const label = svgNode('text', {x: x(value), y: height - 10, 'text-anchor': anchor, class: 'tick'});
    label.textContent = `${fixed(value, 0)} ${xLabel}`; svg.append(label);
  }
  for (const line of lines) {
    if (!Number.isFinite(Number(line.y))) continue;
    svg.append(svgNode('line', {x1: left, y1: y(line.y), x2: width - right, y2: y(line.y), class: `hline ${line.cls}`}));
    const label = svgNode('text', {x: width - right - 2, y: y(line.y) - 3, 'text-anchor': 'end', class: `tick ${line.cls}`});
    label.textContent = line.label; svg.append(label);
  }
  for (const item of drawn) {
    let run = [];
    const flush = () => {
      if (run.length > 1) svg.append(svgNode('polyline', {points: run.join(' '), class: `series ${item.cls}`}));
      run = [];
    };
    item.t.forEach((time, index) => {
      const value = item.v[index];
      if (!finiteNumber(value)) { flush(); return; }
      run.push(`${x(Number(time)).toFixed(1)},${y(Number(value)).toFixed(1)}`);
    });
    flush();
  }
  figure.append(svg);
  const legend = element('ul', 'legend');
  for (const item of drawn) legend.append(element('li', `key ${item.cls}`, item.name));
  for (const line of lines) if (Number.isFinite(Number(line.y))) legend.append(element('li', `key ${line.cls}`, line.label));
  figure.append(legend);
  return figure;
}
function definitionList(pairs) {
  const list = element('dl', 'figures');
  for (const [term, detail] of pairs) { list.append(element('dt', '', term)); list.append(element('dd', '', detail)); }
  return list;
}
function statText(item, digits) {
  if (!item) return '—';
  return `${fixed(item.mean, digits)} ± ${fixed(item.sd, digits)} (P5 ${fixed(item.p5, digits)}, P95 ${fixed(item.p95, digits)})`;
}
function selectedItem() {
  const data = recordView.data, selected = data?.selected;
  if (!selected) return null;
  const layer = data.layers.find(item => item.layer === selected.layer);
  return {layer, bead: selected.bead == null ? null : layer?.beads.find(item => item.key === selected.bead) || null};
}

function attemptBadge(item) {
  if (item.competing) return `${item.attempts} competing attempts: none selected`;
  if (item.attempts > 1) return `${item.attempts} attempts${item.selected || item.selected_attempts ? ', selected one shown' : ''}`;
  return '';
}
function slotText(item) {
  const status = STATUS_WORDS[item.status] || item.status;
  return item.missing.length ? `${status}: ${item.missing.join(', ')}` : status;
}
function renderGapsStrip() {
  const strip = $('gaps-strip'); strip.replaceChildren();
  for (const layer of recordView.data.layers) {
    const bar = element('button', `gap-bar ${layer.status}`); bar.type = 'button';
    bar.dataset.layer = String(layer.layer);
    bar.setAttribute('aria-label', `${layer.label}: ${slotText(layer)}`); bar.title = `${layer.label}: ${slotText(layer)}`;
    if (recordView.data.selected?.layer === layer.layer) bar.setAttribute('aria-current', 'true');
    for (const key of RECORD_ITEMS) bar.append(element('span', `gap-cell ${layer.items[key]}`));
    bar.append(element('span', 'gap-number', String(layer.layer)));
    bar.addEventListener('click', () => chooseRecordSlot(layer.layer, null));
    strip.append(bar);
  }
}
function renderLayerList() {
  const list = $('layer-list');
  const hadFocus = Boolean(list.contains?.(document.activeElement)) || recordView.keyboard;
  list.replaceChildren();
  const selected = recordView.data.selected;
  for (const layer of recordView.data.layers) {
    const group = element('div', 'layer-group');
    const button = element('button', `slot ${layer.status}`); button.type = 'button';
    button.dataset.layer = String(layer.layer);
    const current = selected?.layer === layer.layer && selected?.bead == null;
    button.setAttribute('aria-current', String(current));
    button.append(element('strong', '', layer.label[0].toUpperCase() + layer.label.slice(1)));
    if (layer.auto) button.append(element('span', 'badge', `Auto C${String(layer.auto.cycle).padStart(2, '0')}: ${layer.auto.status}`));
    if (!layer.beads.length && attemptBadge(layer)) button.append(element('span', 'badge', attemptBadge(layer)));
    button.append(element('span', 'slot-state', slotText(layer)));
    button.addEventListener('click', () => chooseRecordSlot(layer.layer, null));
    group.append(button);
    for (const bead of layer.beads) {
      const child = element('button', `slot bead ${bead.status}`); child.type = 'button';
      child.dataset.layer = String(layer.layer); child.dataset.bead = bead.key;
      child.setAttribute('aria-current', String(selected?.layer === layer.layer && selected?.bead === bead.key));
      child.append(element('strong', '', `Bead ${bead.bead}`));
      if (attemptBadge(bead)) child.append(element('span', 'badge', attemptBadge(bead)));
      child.append(element('span', 'slot-state', slotText(bead)));
      child.addEventListener('click', () => chooseRecordSlot(layer.layer, bead.key));
      group.append(child);
    }
    list.append(group);
  }

  if (hadFocus) [...list.querySelectorAll('.slot')].find(node => node.getAttribute('aria-current') === 'true')?.focus();
  recordView.keyboard = false;
}
function renderPickers() {
  const data = recordView.data, layerPicker = $('layer-picker'), beadPicker = $('bead-picker');
  layerPicker.replaceChildren();
  for (const layer of data.layers) {
    const option = element('option', '', `${layer.label[0].toUpperCase() + layer.label.slice(1)} · ${STATUS_WORDS[layer.status] || layer.status}`);
    option.value = String(layer.layer); option.setAttribute('value', String(layer.layer)); layerPicker.append(option);
  }
  layerPicker.value = String(data.selected?.layer ?? '');
  beadPicker.replaceChildren();
  const all = element('option', '', 'All beads'); all.value = ''; all.setAttribute('value', ''); beadPicker.append(all);
  const layer = selectedItem()?.layer;
  for (const bead of layer?.beads || []) {
    const option = element('option', '', `Bead ${bead.bead}`); option.value = bead.key; option.setAttribute('value', bead.key);
    beadPicker.append(option);
  }
  beadPicker.value = data.selected?.bead ?? '';
  beadPicker.disabled = !(layer?.beads || []).length;
}
function attemptText(item) {
  const parts = [date(item.started_at)];
  if (item.seq_from != null) parts.push(`samples ${item.seq_from}–${item.seq_to}`);
  if (item.arc_s != null || item.covered_arc_s != null) parts.push(`${fixed(item.arc_s ?? item.covered_arc_s, 0)} s arc`);
  parts.push(`${item.coverage?.status || 'unknown'} coverage`);
  return parts.join(' · ');
}
function renderAttempts(weld) {
  const box = element('div', 'attempts');
  for (const used of weld?.attempts || []) {
    const how = used.preview ? 'Previewing (not selected)' : used.selected ? 'Selected attempt' : 'The only attempt';
    box.append(element('p', 'muted', `${weld.attempts.length > 1 ? `Bead ${used.bead}: ` : ''}${how}: ${attemptText(used)}`));
  }
  for (const group of weld?.competing || []) {
    const heading = group.selected ? `Bead ${group.bead}: ${group.attempts.length} attempts recorded; the selected one is used.` :
      `Bead ${group.bead}: ${group.attempts.length} competing attempts, none selected. Their figures are not combined; ` +
      'select one in step 2 of the form below, or preview one here.';
    box.append(element('p', group.selected ? 'muted' : 'notice', heading));
    const list = element('div', 'actions');
    for (const item of group.attempts) {
      const button = element('button', 'secondary', `Preview ${attemptText(item)}`); button.type = 'button';
      button.dataset.attempt = item.execution_id || '';
      button.setAttribute('aria-pressed', String(recordView.attempt === item.execution_id));
      button.addEventListener('click', () => {
        const selected = recordView.data?.selected;
        recordView.attempt = item.execution_id;
        void loadRecordView({layer: selected?.layer, bead: selected?.bead ?? undefined});
      });
      list.append(button);
    }
    box.append(list);
  }
  return box;
}
function renderWeld(weld) {
  const summary = weld?.summary, attempts = renderAttempts(weld);
  if (!summary || !summary.samples) {
    $('weld-summary').replaceChildren(element('p', 'muted', weld?.competing?.length ?
      'No attempt is selected for this selection.' : 'No arc samples for this selection.'), attempts);
    $('weld-charts').replaceChildren(); return;
  }
  const travel = summary.travel_mm_min == null ? '' : `, ${summary.travel_basis} travel ${fixed(summary.travel_mm_min, 0)} mm/min`;
  const heat = summary.heat_input_j_mm == null ? '—' :
    `${fixed(summary.heat_input_j_mm, 1)} J/mm (${fixed(summary.heat_input_kj_mm, 3)} kJ/mm, estimate: η ${summary.efficiency}${travel})`;
  const coverage = summary.coverage?.status && summary.coverage.status !== 'complete' ? ` · ${summary.coverage.status} coverage` : '';
  $('weld-summary').replaceChildren(attempts, definitionList([
    ['Arc', `${date(summary.arc_start)} → ${date(summary.arc_end)} · ${fixed(summary.arc_s)} s arc · ${summary.samples} samples, ${summary.steady_samples} steady${coverage}`],
    ['Amps', `set ${statText(summary.cmd?.amps, 0)} · live ${statText(summary.fb?.amps, 1)}`],
    ['Volts', `set ${statText(summary.cmd?.volts, 1)} · live ${statText(summary.fb?.volts, 2)}`],
    ['Wire feed', `set ${statText(summary.cmd?.wfs, 0)} · live ${statText(summary.fb?.wfs, 0)}`],
    ['Arc power', summary.arc_power_w == null ? '—' : `${fixed(summary.arc_power_w, 1)} W (mean of V × A)`],
    ['Arc energy', summary.arc_energy_j_mm == null ? '—' : `${fixed(summary.arc_energy_j_mm, 1)} J/mm`],
    ['Heat input', heat],
    ...summary.notes.map(item => ['Note', item]),
  ]));
  const series = weld.series, charts = $('weld-charts'); charts.replaceChildren();
  for (const [channel, name, unit] of [['amps', 'Current', 'A'], ['volts', 'Voltage', 'V'], ['wfs', 'Wire feed', 'WFS']]) {
    charts.append(lineChart(`${name} (${unit}) over arc time`, unit, [
      {name: 'commanded', t: series.t, v: series[`cmd_${channel}`], cls: 'cmd'},
      {name: 'live', t: series.t, v: series[`fb_${channel}`], cls: 'fb'}], [], 's arc'));
  }
}
function readingText(reading) {
  if (!reading) return 'Not recorded';
  const kind = reading.estimate ? 'estimate' : `measured (${reading.source})`;
  const band = finiteNumber(reading.plus_minus_c) ? ` ±${fixed(reading.plus_minus_c)}` : '';
    const parts = [`${fixed(reading.value_c)}${band} °C`];
    if (reading.calibration) parts.push(`calibration ${reading.calibration}`);
  if (reading.unit === 'F' && finiteNumber(reading.value)) parts.push(`(${fixed(reading.value, 0)} °F)`);
  parts.push(`· ${kind}`);
  if (reading.s_after_arc_off != null) parts.push(`· ${fixed(reading.s_after_arc_off, 0)} s after arc-off`);
  if (reading.range) parts.push(`· ${reading.range}`);
  if (reading.note) parts.push(`· ${reading.note}`);
  return parts.join(' ');
}
function renderInterpass(readings) {
  const box = $('interpass-table'); box.replaceChildren();
  if (!readings) return;
  if (!readings.expected) { box.append(element('p', 'muted', readings.why || 'No interpass readings for this selection.')); return; }
  if (readings.basis === 'stage2-hold') { renderHold(box, readings); return; }
  const basis = readings.basis === 'cycle' ? `Auto cycle C${String(readings.cycle).padStart(2, '0')}` : 'From the layer rows';
  box.append(element('p', 'muted', basis));
  for (const [name, reading] of [['T-before', readings.t_before], ['T-after', readings.t_after]]) {
    const row = element('p', `reading-line ${reading ? (reading.estimate ? 'estimate' : 'measured') : 'missing'}`);
    const notExpected = name === 'T-after' && !reading && readings.last;
    row.append(element('strong', '', `${name}: `));
    row.append(element('span', '', notExpected ? 'Not expected after the last layer' : readingText(reading)));
    box.append(row);
  }
}
const HOLD_ENDED = {no_timeout: 'no timeout reported (B078 = 0)', timeout: 'timed out (B078 = 1)', unknown: 'timeout unknown'};
const BOX_ENDED = {release: 'released by the camera', timeout: 'timed out', unknown: 'release or timeout unknown',
  incomplete: 'not recorded (lines from the box may be missing)'};

function holdEvidenceText(evidence) {
  if (!evidence) return 'Box gate log: not filed yet (the cell agent uploads it; it is filed once the hold and advance are complete).';
  const parts = [`Box gate log${evidence.filed === false ? ' (from the box\'s evidence store; not filed in this run record)' : ''}: hold ${
    BOX_ENDED[evidence.ended_by] || BOX_ENDED.unknown}`];
  if ((evidence.incomplete || []).length) parts.push(`incomplete: ${evidence.incomplete.join('; ')}`);
  if (evidence.hold_write === 'failed') parts.push('B060 write unconfirmed');
  if (evidence.released_at) parts.push(`B060 at ${date(evidence.released_at)}`);
  if (evidence.release_max_c != null) parts.push(`${fixed(evidence.release_max_c, 1)} °C on the last frame`);
  if (evidence.frames != null) parts.push(`${evidence.frames}/${evidence.n_frames ?? '?'} frames at or under ${
    evidence.threshold_c == null ? '?' : fixed(evidence.threshold_c, 0)} °C`);
  if (evidence.script_short) parts.push(`hold script ${evidence.script_short}`);
  if (evidence.camera_prepared) parts.push(`camera prepared at the master WAIT: ${evidence.camera_prepared}${
    evidence.camera_requested_at ? ` (requested ${date(evidence.camera_requested_at)}` +
      (evidence.camera_ready_at ? `, ready ${date(evidence.camera_ready_at)})` : ')') : ''}`);
  parts.push(evidence.advance_at ? `advance B079 ${evidence.advance_write === 'failed' ? 'unconfirmed' : 'at'} ${date(evidence.advance_at)}`
    : 'advance not recorded');
  return parts.join(' · ');
}
function renderHoldEvidence(box, readings) {
  box.append(element('p', 'muted', holdEvidenceText(readings.evidence)));
  for (const rearm of readings.rearms || []) {
    const who = [rearm.requested_by && `asked by ${rearm.requested_by}`,
      rearm.release_confirmed_by && `camera release confirmed by ${rearm.release_confirmed_by}`].filter(Boolean);
    box.append(element('p', 'muted', `Re-armed ${rearm.at ? date(rearm.at) : ''} after ${rearm.cause || 'a retired approval'}${
      rearm.reason ? ` (${rearm.reason})` : ''}${who.length ? ` · ${who.join(' · ')}` : ''}`));
  }
  for (const message of [...(readings.evidence?.warnings || []), ...(readings.disagreements || [])]) {
    const warning = element('p', 'notice error', message); warning.setAttribute('role', 'status'); box.append(warning);
  }
}
function renderHold(box, readings) {
  const hold = readings.hold, cycle = `Stage 2 cycle C${String(readings.cycle).padStart(2, '0')}`;
  if (!hold) {
    box.append(element('p', 'muted', readings.why || `${cycle}: no camera hold readings yet.`));
    renderHoldEvidence(box, readings); return;
  }
  const region = hold.roi === 'interpass' ? 'interpass ROI' : 'whole frame';
  box.append(element('p', 'muted', `${cycle} · camera hold at WAIT B060 (line ${hold.wait_line}) · ${region} hottest pixel`));
  for (const [key, name] of [['entry', 'Hold entry (first valid)'], ['exit', 'Hold exit (last valid)']]) {
    const reading = hold[key], row = element('p', `reading-line ${reading ? 'measured' : 'missing'}`);
    row.append(element('strong', '', `${name}: `));
    row.append(element('span', '', readingText(reading)));
    box.append(row);
  }
  const facts = [`entered ${date(hold.entered_at)}`, hold.exit_observed ? `left ${date(hold.exited_at)}` : 'exit not recorded',
    hold.duration_s == null ? '' : `${fixed(hold.duration_s, 0)} s at the WAIT`, HOLD_ENDED[hold.ended_by] || HOLD_ENDED.unknown];
  box.append(element('p', 'muted', facts.filter(Boolean).join(' · ')));
  if (hold.roi_note) box.append(element('p', 'muted', hold.roi_note));
  renderHoldEvidence(box, readings);
}
function thresholdUnit() { return layerState.preferredUnit === 'C' ? 'C' : 'F'; }
function renderThermal(thermal) {
  const chart = $('thermal-chart'); chart.replaceChildren();
  text($('threshold-label'), `Interpass target (°${thresholdUnit()})`);
  $('threshold-input').max = thresholdUnit() === 'C' ? '1400' : '2552';
  if (!thermal || (!thermal.t.length && !thermal.fit)) {
    status('dwell-readout', 'No camera trace after this arc-off.'); $('thermal-marks').textContent = ''; return;
  }
  const lines = recordView.thresholdC == null ? [] : [{y: recordView.thresholdC, label: 'target', cls: 'threshold'}];
  const series = [{name: 'hottest pixel', t: thermal.t, v: thermal.max_c, cls: 'fb'}];
  if (thermal.fit) series.push({name: `fitted decay τ ${fixed(thermal.fit.tau_s, 0)} s (estimate)`, t: thermal.fit.curve.t,
    v: thermal.fit.curve.c, cls: 'fit'});
  if (thermal.previous) series.push({name: `${thermal.previous.label} (previous)`, t: thermal.previous.t,
    v: thermal.previous.max_c, cls: 'previous'});
  chart.append(lineChart('Camera hottest pixel (°C) after arc-off', '°C', series, lines, 's'));
  const parts = [];
  if (thermal.observed_crossing_s != null) parts.push(`observed crossing: ${fixed(thermal.observed_crossing_s, 0)} s`);
  if (thermal.fitted_crossing_s != null) parts.push(`fitted estimate: ${fixed(thermal.fitted_crossing_s, 0)} s`);
  if (thermal.planned_dwell_s != null) parts.push(`planned ${fixed(thermal.planned_dwell_s, 0)} s`);
  if (recordView.thresholdC == null) parts.push('Type a target to read the dwell off the curve');
  else if (thermal.observed_crossing_s == null && thermal.fitted_crossing_s == null) parts.push('The trace does not reach the target');
  if (!thermal.fit && thermal.fit_reason) parts.push(`no fit: ${thermal.fit_reason}`);
  parts.push(`window ${fixed(thermal.window_s, 0)} s to the ${thermal.until === 'next pass' ? 'next arc-on' : 'end of the window'}`);
  status('dwell-readout', parts.join(' · '));
  const marks = Object.entries(thermal.marks || {}).filter(([, mark]) => mark && finiteNumber(mark.max_c))
    .map(([seconds, mark]) => `${seconds} s ${fixed(mark.max_c, 0)} °C${mark.range ? ` (${mark.range} range)` : ''}`);
  const hold = thermal.hold, notes = marks.length ? [`Box cooling marks: ${marks.join(', ')}`] : [];
  if (hold) notes.push(`Stage 2 hold at WAIT B060: ${hold.entered_s == null ? '?' : fixed(hold.entered_s, 0)} s to ${
    hold.exited_s == null ? '?' : fixed(hold.exited_s, 0)} s after arc-off, ${HOLD_ENDED[hold.ended_by] || HOLD_ENDED.unknown}`);
  $('thermal-marks').textContent = notes.join(' · ');
}
function renderEntries(entries) {
  const box = $('layer-entries'); box.replaceChildren();
  const list = element('ul', 'notes');
  for (const row of entries?.rows || []) {
    const item = element('li');
    const readings = Object.entries(row.readings || {}).map(([seconds, reading]) => `${seconds} s ${reading}`).join(', ');
    item.append(element('small', '', `Layer row${row.pass == null ? '' : `, pass ${row.pass}`} · saved ${date(row.at)}`));
    item.append(element('p', '', [`pre-weld ${temperature(row.pre_weld, row.unit)}`, readings && `cooling ${readings} °${row.unit}`,
      `height ${row.height_mm ?? '—'} mm`, `width ${row.width_mm ?? '—'} mm`].filter(Boolean).join(' · ')));
    if (row.note) item.append(element('p', '', row.note));
    list.append(item);
  }
  for (const entry of entries?.auto || []) {
    const item = element('li');
    item.append(element('small', '', `Auto cycle C${String(entry.cycle).padStart(2, '0')} · ${entry.status}`));
    const parts = [`opened ${date(entry.opened_at)}`];
    if (entry.status === 'recorded') parts.push(`recorded ${date(entry.recorded_at)}`);
    if (entry.hits != null) parts.push(`${entry.hits} of ${entry.touches ?? '?'} touches`);
    if (entry.touch_height?.height_mm != null) parts.push(`touch height ${Number(entry.touch_height.height_mm).toFixed(2)} mm`);
    item.append(element('p', '', parts.join(' · ')));
    if (entry.height_note) item.append(element('p', '', entry.height_note));
    list.append(item);
  }
  for (const reading of entries?.temperatures || []) {
    if (reading.voided) continue;
    const item = element('li');
    item.append(element('small', '', `${reading.stage} · ${reading.source || 'manual'} · ${date(reading.at)}`));
    item.append(element('p', '', `${temperature(reading.value, reading.unit)}${reading.note ? ` · ${reading.note}` : ''}`));
    list.append(item);
  }
  for (const attachment of entries?.attachments || []) {
    const item = element('li'), link = element('a', '', `${attachment.kind}: ${attachment.name}`);
    link.href = url('/api/run-logs/file', {run: activeRun, file: attachment.name}).href;
    item.append(link); list.append(item);
  }
  for (const entry of entries?.notes || []) {
    const item = element('li'); item.append(element('small', '', `Run note · ${date(entry.at)}`));
    item.append(element('p', '', entry.text)); list.append(item);
  }
  box.append(list.children.length ? list : element('p', 'muted', 'Nothing logged for this selection yet.'));
}
const widthState = {busy: false, reasons: new Map()};
const widthForm = $('width-record-form');
function widthRecordings() {
  const data = recordView.data;
  return data?.width_recordings?.length ? data.width_recordings : data?.width_recording ? [data.width_recording] : [];
}
function widthRecording() {
  return widthRecordings().find(item => item.run === $('width-source')?.value);
}
function widthNode(tag, content, attributes) {
  const node = element(tag, '', content);
  for (const [key, value] of Object.entries(attributes)) node.setAttribute(key, value);
  return node;
}
function widthChoices(id, items, label, empty) {
  const select = $(id), previous = select.value;
  select.replaceChildren(widthNode('option', empty, {value: ''}));
  for (const item of items) select.append(widthNode('option', label(item), {value: item.id}));
  if (items.some(item => item.id === previous)) select.value = previous;
  else select.value = '';
}
function renderWidths() {
  const data = recordView.data, box = $('width-surveys'); box.replaceChildren();
  const contexts = widthRecordings(), mayImport = contexts.some(item => item.can_manage === true && item.plans?.length);


  const controls = $('width-record-controls');
  if (controls.firstElementChild !== widthForm) controls.replaceChildren(widthForm);
  widthChoices('width-source', contexts.map(item => ({...item, id: item.run})),
    item => item.run + (item.can_manage ? '' : ' · read only'), 'Choose the source run');


  if (!$('width-source').value && data?.width_recording && contexts.length === 1)
    $('width-source').value = data.width_recording.run;
  const recording = widthRecording();
  const observations = data?.selected?.entries?.width_observations ?? data?.width_observations ?? [];
  for (const observation of observations) {
    const card = element('article', 'notice'), voided = observation.voided;
    const ownContext = contexts.find(item => item.run === (observation.archive?.run || data.run) &&
      (!observation.archive?.workspace || item.workspace === observation.archive.workspace));
    card.append(element('h4', '', `${voided ? 'Voided — excluded' : 'Experimental'} · ${observation.archive?.run || data.run} · Layer index ${observation.layer} · C${String(observation.cycle).padStart(2, '0')}`));
    card.append(element('p', '', `Job ${observation.job_name}`));
    card.append(element('p', 'hint', `${date(observation.recorded_at)} · filed by ${observation.recorded_by} · ${observation.calibration_id ? 'calibration '+observation.calibration_id : 'uncalibrated — raw spans only'}`));
    const table = element('table'), head = element('tr'), body = element('tbody');
    for (const name of ['Station', 'Path (mm)', 'Contacts', 'Raw span (mm)', 'Calibrated width (mm)', 'Z band (mm)', 'State'])
      head.append(widthNode('th', name, {scope: 'col'}));
    const thead = element('thead'); thead.append(head); table.append(thead, body);
    for (const [index, reading] of observation.readings.entries()) {
      const row = element('tr'), band = reading.vertical_band_z_mm;
      const values = [index + 1, fixed(reading.station.arc_mm, 2),
        `left ${reading.left_hit ? 'hit' : 'miss'}; right ${reading.right_hit ? 'hit' : 'miss'}`,
        fixed(reading.raw_span_mm, 3), fixed(reading.width_mm, 3),
        band ? `${fixed(band[0], 3)}–${fixed(band[1], 3)}` : '—',
        voided ? 'Voided — excluded' : `Experimental · ${reading.status}`];
      for (const value of values) row.append(element('td', '', String(value)));
      body.append(row);
    }
    const tableWrap = widthNode('div', null, {tabindex: '0', role: 'region', 'aria-label': 'Width survey station readings'});
    tableWrap.className = 'table-wrap'; tableWrap.append(table); card.append(tableWrap);
    const details = element('details'); details.append(element('summary', '', 'Evidence and source'));
    details.append(element('p', '', `Survey ${observation.id} · execution ${observation.execution_id}`));
    const source = element('a', '', `Evidence: ${observation.source.file}`);
    source.href = url('/api/run-logs/width-file', {run: observation.archive?.run || data.run, file: observation.source.file}).href;
    details.append(source, element('p', 'hint', `SHA256 ${observation.source.sha256}`)); card.append(details);
    if (observation.note) card.append(element('p', '', observation.note));
    if (voided) card.append(element('p', '', `Excluded by ${voided.by} on ${date(voided.at)}: ${voided.reason}`));
    else if (ownContext?.can_manage === true) {
      const form = element('form'), label = element('label', '', 'Reason for voiding this survey');
      const input = widthNode('input', '', {required: '', maxlength: '200', 'aria-label': 'Reason for voiding survey '+observation.id});
      input.value = widthState.reasons.get(observation.id) || '';
      input.addEventListener('input', () => widthState.reasons.set(observation.id, input.value));
      const button = widthNode('button', 'Void survey', {type: 'submit'}); button.className = 'secondary';
      input.disabled = button.disabled = widthState.busy;
      label.append(input); form.append(label, button);
      form.addEventListener('submit', async event => {
        event.preventDefault();
        if (!form.reportValidity() || !input.value.trim()) return;
        await widthAction('width-void', {observation_id: observation.id, reason: input.value.trim()}, ownContext);
      });
      card.append(form);
    }
    box.append(card);
  }
  if (!observations.length) box.append(element('p', 'muted', 'No experimental width survey for this selection.'));
  widthForm.hidden = !mayImport;
  widthChoices('width-plan', recording?.plans || [], item => `${item.job_name} · C${String(item.cycle).padStart(2,'0')} · Layer index ${item.layer}`, 'Choose the filed plan');
  widthChoices('width-calibration', recording?.calibrations || [], item => `${item.calibration_id || item.id} · accepted by ${item.accepted_by}`, 'None — keep raw spans');
  $('width-record-button').disabled = widthState.busy || recording?.can_manage !== true || !recording?.plans?.length;
  $('width-source').disabled = widthState.busy;
  for (const id of ['width-plan', 'width-calibration', 'width-cell-run'])
    $(id).disabled = widthState.busy || recording?.can_manage !== true;
  if (!mayImport) widthForm.remove();
}
async function widthAction(action, values, recording = widthRecording()) {
  if (widthState.busy || recording?.can_manage !== true) return;
  widthState.busy = true; renderWidths();
  try {
    await request('/api/run-logs/'+action, {method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({run: recording.run, revision: recording.revision,
        history_revision: recording.history_revision, ...values})});
    await loadRecordView({...recordView.want});
    status('width-status', action === 'width-void' ? 'Survey voided. Its evidence remains in the history.' : 'Experimental survey filed. Manual widths are unchanged.');
  } catch (error) {
    status('width-status', `Not saved: ${error.message} Your inputs are still here.`, true);
    await loadRecordView({...recordView.want});
  } finally { widthState.busy = false; renderWidths(); }
}
$('width-source').addEventListener('change', () => {
  $('width-plan').value = ''; $('width-calibration').value = ''; renderWidths();
});
$('width-record-form').addEventListener('submit', async event => {
  event.preventDefault();
  if (!$('width-record-form').reportValidity()) return;
  await widthAction('width-record', {plan_id: $('width-plan').value, cell_run_key: $('width-cell-run').value.trim(),
    calibration_id: $('width-calibration').value || null});
});
function renderRecordView() {
  const data = recordView.data;
  $('run-record').hidden = false;
  text($('record-run-name'), data.name || data.run);
  renderWidths();
  const autoNote = $('record-auto-note'); if (autoNote) autoNote.hidden = !(data.auto && data.status === 'open');
  if (!data.layers.length) {
    $('gaps-strip').replaceChildren(); $('layer-list').replaceChildren(element('p', 'muted', 'No layers planned or recorded yet.'));
    status('record-status', data.note || ''); return;
  }
  renderGapsStrip(); renderLayerList(); renderPickers();
  const selected = data.selected;
  if (!selected) return;
  text($('selection-heading'), selected.label[0].toUpperCase() + selected.label.slice(1));
  text($('selection-state'), slotText(selected));
  $('selection-state').className = `slot-state ${selected.status}`;
  renderWeld(selected.weld); renderInterpass(selected.interpass); renderThermal(selected.thermal);
  renderEntries(selected.entries);
  status('record-status', data.note || '');
  showSlotPhysical();
}


function showSlotPhysical() {
  const hint = $('slot-physical'); if (!hint) return;
  const data = recordView.data, match = [];
  for (const layer of data?.layers || []) {
    if (!layer.beads.length && sameSlotEntry(layer.entry)) match.push(layer.label);
    for (const bead of layer.beads) if (sameSlotEntry(bead.entry)) match.push(bead.label);
    if (layer.beads.length && !match.length && sameSlotEntry(layer.entry) && data.bead_set === false) match.push(layer.label);
  }
  hint.hidden = !match.length;
  hint.textContent = match.length ? `This slot is ${match[0]} in What was recorded.` : '';
}
function showWeldLogLinks(record) {


  const buildId = pageParam('build_id');
  const fileCopy = record.status === 'open' ? {file: '1'} : {};
  $('record-weld-log-link').href = url('/api/run-logs/weld-data-log', {run: record.run, units: 'imperial', build_id: buildId, ...fileCopy}).href;
  $('record-weld-log-metric-link').href = url('/api/run-logs/weld-data-log', {run: record.run, units: 'metric', build_id: buildId}).href;
  $('record-reading-tables-link').href = url('/api/run-logs/weld-data-log', {run: record.run, format: 'zip', build_id: buildId}).href;
  $('record-downloads').hidden = false;
}
async function loadRecordView(parameters = {}) {
  if (!activeRun) return;
  const token = ++recordView.token, query = {run: activeRun};
  recordView.want = {...parameters};
  for (const [key, item] of Object.entries(parameters)) if (item != null && item !== '') query[key] = item;
  if (pageParam('build_id')) query.build_id = pageParam('build_id');
  if (recordView.thresholdC != null) query.threshold_c = recordView.thresholdC;
  if (recordView.attempt) query.attempt = recordView.attempt;
  let data;
  try { data = await request('/api/run-logs/record', {}, query); }
  catch (error) {
    if (token !== recordView.token) return;
    $('run-record').hidden = false; status('record-status', `What was recorded couldn't be loaded. ${error.message}`, true);
    return;
  }
  if (token !== recordView.token) return;
  if (!Array.isArray(data.layers)) return;
  recordView.data = data; renderRecordView();
  if (data.selected) recordView.want = {layer: data.selected.layer, bead: data.selected.bead ?? undefined};
  return data;
}
function sameSlotEntry(entry) {
  return entry && Number(entry.layer) === layerState.layer && normalizedPass(entry.pass) === layerState.pass;
}

async function chooseRecordSlot(layer, bead) {
  const data = recordView.data;
  recordView.attempt = null;
  const shown = data?.layers.find(item => item.layer === layer);
  if (!shown) return;
  const entry = bead == null ? shown.entry : shown.beads.find(item => item.key === bead)?.entry;
  if ($('record-page') && state.detail?.record?.status === 'open' && entry && !sameSlotEntry(entry)) {
    recordView.moving = true;
    try { navigateSlot(Number(entry.layer), normalizedPass(entry.pass)); }
    finally { recordView.moving = false; }
    if (!sameSlotEntry(entry)) return;
  } else if (!$('record-page')) setPageParams({ir_layer: entry?.layer, layer: null, pass: entry?.pass});
  else if (entry && sameSlotEntry(entry)) releaseFollow();
  await loadRecordView({layer, bead});
}

function followFormSlot(layer, pass) {
  if (!recordView.data) return;
  showSlotPhysical();
  if (recordView.moving) return;
  const current = selectedItem(), entry = current?.bead ? current.bead.entry : current?.layer?.entry;
  if (entry && Number(entry.layer) === layer && normalizedPass(entry.pass) === pass) return;
  void loadRecordView({ir_layer: layer, pass});
}
function stepRecord(direction, beads) {
  const data = recordView.data, current = selectedItem();
  if (!data?.layers.length || !current?.layer) return;
  if (beads) {
    const options = [null, ...current.layer.beads.map(item => item.key)];
    const index = options.indexOf(current.bead?.key ?? null) + direction;
    if (index >= 0 && index < options.length) void chooseRecordSlot(current.layer.layer, options[index]);
    return;
  }
  const index = data.layers.indexOf(current.layer) + direction;
  if (index >= 0 && index < data.layers.length) void chooseRecordSlot(data.layers[index].layer, null);
}
$('layer-list').addEventListener('keydown', event => {
  const moves = {ArrowDown: [1, false], ArrowUp: [-1, false], ArrowRight: [1, true], ArrowLeft: [-1, true]};
  if (event.key === 'Home' || event.key === 'End') {
    const layers = recordView.data?.layers || [];
    if (layers.length) { event.preventDefault(); recordView.keyboard = true; void chooseRecordSlot(layers[event.key === 'Home' ? 0 : layers.length - 1].layer, null); }
    return;
  }
  if (!moves[event.key]) return;
  event.preventDefault(); recordView.keyboard = true; stepRecord(...moves[event.key]);
});
$('layer-picker').addEventListener('change', () => {
  const layer = Number($('layer-picker').value);
  if (Number.isInteger(layer)) void chooseRecordSlot(layer, null);
});
$('bead-picker').addEventListener('change', () => {
  const current = selectedItem();
  if (current?.layer) void chooseRecordSlot(current.layer.layer, $('bead-picker').value || null);
});
$('threshold-input').addEventListener('change', () => {
  const raw = $('threshold-input').value.trim(), entered = Number(raw);
  if (raw === '' || !Number.isFinite(entered)) recordView.thresholdC = null;
  else recordView.thresholdC = Math.round((thresholdUnit() === 'F' ? (entered - 32) * 5 / 9 : entered) * 10) / 10;
  try { localStore.set(`runlogs:threshold:${activeRun}`, raw); } catch {                          }
  const selected = recordView.data?.selected;
  void loadRecordView(selected ? {layer: selected.layer, bead: selected.bead} : {});
});






function openEntries(data) {
  return (data?.layers || []).filter(item => item.auto?.status === 'open').map(item => item.layer).join(',');
}
function followHeld() { return state.busy || dirty.has('layer-form') || layerState.timer != null || layerState.timed; }
function offerJump(open) {
  recordView.jump = open.layer;
  text($('cell-moved-text'), `The cell moved on to ${open.label}.`);
  text($('cell-moved-jump'), `Jump to ${open.label}`);
  $('cell-moved').hidden = false;
  status('layer-status', '');
}
$('cell-moved-jump').addEventListener('click', () => {
  if (recordView.jump != null) void chooseRecordSlot(recordView.jump, null);
});
function followTheCell() {
  if (!recordView.data?.auto || recordView.data.status !== 'open' || !$('record-follow').checked) return;
  if (document.hidden) return;
  const before = recordView.openKey ?? openEntries(recordView.data);
  void loadRecordView({...recordView.want}).then(data => {
    if (!data) return;
    const now = openEntries(data); recordView.openKey = now;
    if (now === before || !now) return;
    const open = data.layers.find(item => item.auto?.status === 'open');
    if (!open) return;
    if (followHeld()) { if ($('record-page') && !sameSlotEntry(open.entry)) offerJump(open); return; }
    if ($('record-page') && !sameSlotEntry(open.entry)) {
      recordView.moving = true;
      try { openSlot(Number(open.entry.layer), normalizedPass(open.entry.pass)); }
      finally { recordView.moving = false; }
    }
    void loadRecordView({layer: open.layer});
    status('layer-status', `The cell opened ${open.label}.`);
  });
}
async function startRecordView(slot) {
  const saved = localStore.get(`runlogs:threshold:${activeRun}`);
  if (saved != null && saved !== '' && Number.isFinite(Number(saved))) {
    $('threshold-input').value = saved;
    const entered = Number(saved);
    recordView.thresholdC = Math.round((thresholdUnit() === 'F' ? (entered - 32) * 5 / 9 : entered) * 10) / 10;
  }
  const data = await loadRecordView(slot);
  recordView.openKey = openEntries(data);
  recordView.polling = Boolean(data?.auto && data.status === 'open');
  startRecordPoll();
}
const RECORD_POLL_MS = 20000;

function startRecordPoll() {
  if (!recordView.polling || recordView.poll != null || document.hidden) return;
  recordView.poll = window.setInterval(followTheCell, RECORD_POLL_MS);
}
function stopRecordPoll() { if (recordView.poll != null) window.clearInterval(recordView.poll); recordView.poll = null; }
document.addEventListener('visibilitychange', () => {
  if (document.hidden) { stopRecordPoll(); return; }
  if (recordView.polling && recordView.poll == null) { followTheCell(); startRecordPoll(); }
});

async function initialize() {
  try {
    await signIn(); activeRun = pageParam('run');
    if (!activeRun) { showLoadError('Choose a run before recording a layer.'); return; }
    state.busy = true; hooks.locks?.();
    try {
      const detail = await request('/api/run-logs/detail', {}, {run: activeRun}); state.detail = detail;
      if (!canEnter(detail.record)) {
        layerState.preferredUnit = rememberedUnit(); showFinished(detail.record); showWeldLogLinks(detail.record);
        await startRecordView({ir_layer: urlLayer(), pass: validWhole(pageParam('pass'), 1)});
        return;
      }
      layerState.preferredUnit = rememberedUnit();
      $('load-error').hidden = true; $('record-page').hidden = false;
      text($('run-name'), runName(detail.record));
      $('run-page-link').href = pageHref('/run-logs/run', {run: detail.record.run, build_id: pageParam('build_id')});
      showWeldLogLinks(detail.record);
      keepDraft($('note-form'), `note:${activeRun}`); restoreDraft($('note-form'), `note:${activeRun}`);
      const draft = readLayerDraft();
      if (draft) restoreLayerDraft(draft);
      else {
        const requestedLayer = urlLayer();
        const requestedPass = requestedLayer == null ? null : validWhole(pageParam('pass'), 1);
        openSlot(requestedLayer ?? nextLayer(detail.record), requestedPass);
        status('page-status', `Ready to record layer ${layerState.layer}.`);
      }
    } catch (error) { showLoadError(`This run couldn't be loaded. ${error.message}`); }
    finally { state.busy = false; hooks.locks?.(); }
    if (canEnter() && $('record-page')) {
      await loadCellLayers();
      await startRecordView({ir_layer: layerState.layer, pass: layerState.pass});
    }
  } catch (error) { showLoadError(error.message); }
}
void initialize();
'''


def render_record() -> str:
    body = _RECORD_HTML_START + shell.ENTRY_FORMS_HTML() + _RECORD_HTML_END
    from . import human_log_compat
    if human_log_compat.enabled():

        import re
        body = re.sub(r'<input\b(?=[^>]*name="interpass_held")([^>]*)>',
            '<select id="record-interpass-held" name="interpass_held" aria-labelledby="record-interpass-label" '
            'aria-describedby="record-interpass-hint"><option value="">Not recorded</option>'
            '<option value="yes">Yes, maintained</option><option value="no">No, not maintained</option></select>', body)
    return shell.page(
        "record", "Record a layer", "Record a layer", body,
        shell.ENTRY_FORMS_JS + _RECORD_JS,
        intro="Record one layer at a time in the order you work.",
    )
