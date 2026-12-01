from __future__ import annotations

import html
import json

from . import branding, human_log_compat, workbench_appearance


_BRAND_ROW = (
    '<div class="brand-line"><a class="brand-row" href="/">'
    + branding.logo_img("dark", height=32)
    + branding.logo_img("print", height=32)
    + f'<span class="brand-name">{branding.NAME}</span></a></div>'
)

SETUP_FIELDS = (
    ("specimen_id", "Specimen ID", False, None),
    ("substrate_id", "Plate ID", False, "substrate"),
    ("material", "Plate material", False, None),
    ("wire_material", "Wire material", False, None),
    ("wire_diameter_mm", "Wire diameter (mm)", True, None),
    ("shielding_gas", "Shielding gas", False, None),
    ("gas_flow_l_min", "Gas flow (L/min)", True, None),
    ("travel_mm_min", "Travel speed (mm/min)", True, None),
    ("wire_feed_m_min", "Wire feed speed (m/min)", True, None),
    ("voltage_v", "Voltage set on the welder (V)", True, None),
    ("ctwd_mm", "Wire stick-out: tip to plate (mm)", True,
     "contact tip to work distance, CTWD"),
    ("arc_file", "Arc file (ASF#)", False, "arc start file / schedule"),
)

CSS = r"""
:root { color-scheme: light; font-family: var(--ui-font);
  --bg: #efeee8; --panel: #fbfaf7; --panel2: #e8e7e0; --line: #c9ccc6;
  --ink: #283b45; --dim: #50626a; --accent: #2b6480;
  color: var(--ink); background: var(--bg); }
* { box-sizing: border-box; }
body { margin: 0; }
[hidden] { display: none !important; }
header { border-bottom: 1px solid var(--line); }
header p { margin: 6px 0 0; }
a { color: var(--accent); }
h1 { margin: 12px 0 0; font-size: 1.8rem; }
h2 { margin: 0 0 12px; font-size: 1.25rem; }
h3 { font-size: 1rem; }
p { line-height: 1.5; }
.brand-row { display: inline-flex; align-items: center; gap: 10px; font-weight: 700; font-size: 1.1rem; color: var(--ink); }
.brand-logo { height: 32px; width: auto; display: block; flex: none; }
a.brand-row { text-decoration: none; }
.brand-logo-dark { display: none; }
.top-nav { display: flex; align-items: center; gap: 16px; min-height: 44px; }
.top-nav a { display: inline-flex; min-height: 44px; align-items: center; }
.top-nav a:last-child { margin-left: auto; }
main { width: 100%; max-width: 1120px; margin: auto; padding: 16px 12px 32px; overflow-wrap: anywhere; }
.layout, .grid, .tiles, .filters { display: grid; grid-template-columns: minmax(0, 1fr); gap: 14px; }
.layout > *, .grid > *, .tiles > *, .card, form, label { min-width: 0; }
.card, .step { background: var(--panel); border: 1px solid var(--line); border-radius: var(--ui-radius); padding: 16px; margin-bottom: 20px; }
.help, .muted { color: var(--dim); font-size: .9rem; }
.help { margin: 8px 0 16px; }
.eyebrow { text-transform: uppercase; letter-spacing: .1em; font-size: 12px; font-weight: 700; color: var(--accent); }
.full { grid-column: 1 / -1; }
label { display: grid; grid-template-columns: minmax(0, 1fr); gap: 6px; align-content: start; font-size: .9rem; }
input, select, textarea, button { font: inherit; }
input, select, textarea { width: 100%; min-width: 0; min-height: 44px; border: 1px solid #6d838e; border-radius: var(--ui-radius); padding: 10px; background: var(--panel); color: var(--ink); }
label > input:not([type=checkbox]), label > select, label > textarea { align-self: start; }
textarea { resize: vertical; min-height: 80px; }
input[type=checkbox] { width: 20px; min-height: 20px; margin: 0; }
.check { display: flex; align-items: center; gap: 10px; min-height: 44px; }
button, .button { display: inline-flex; min-height: 44px; align-items: center; justify-content: center; border: 1px solid var(--accent); border-radius: var(--ui-radius); padding: 10px 16px; background: var(--accent); color: var(--on-accent, #fff); font-weight: 600; cursor: pointer; text-decoration: none; }
button.secondary, .button.secondary { background: #fff; color: #09657c; }
button.secondary[aria-pressed="true"] { background: #09657c; color: #fff; font-weight: 700; box-shadow: inset 0 0 0 2px #fff; }
button:disabled { opacity: .55; cursor: default; }
.big { width: 100%; min-height: 56px; padding: 14px 20px; font-size: 1.1rem; }
:focus-visible { outline: 3px solid #007b8a; outline-offset: 3px; }
fieldset { border: 0; padding: 0; margin: 0; min-width: 0; }
.actions, .layer-nav, .pager { display: flex; gap: 12px; align-items: center; flex-wrap: wrap; margin-top: 16px; }
.actions > *, .layer-nav > *, .pager > * { min-width: 0; max-width: 100%; }
.layer-nav, .pager { justify-content: space-between; }
.status { margin: 0; font-size: .9rem; overflow-wrap: anywhere; }
.error { color: var(--bad, #a01f24); }
.success { color: var(--ok, #18613c); }
.notice { padding: 12px 16px; border-radius: var(--ui-radius); background: var(--selected, #e7f3f5); margin: 0 0 20px; }
.tiles { margin: 0 0 20px; gap: 0; border-block: 1px solid var(--line); }
.log-bar { background: var(--panel); border-bottom: 1px solid var(--line); }
.log-bar-inner, .log-heading { max-width: 1120px; margin: auto; padding: 4px 12px; display: flex; align-items: center; flex-wrap: wrap; gap: 4px 16px; }
.log-bar-inner .top-nav { flex: 1 1 auto; gap: 4px; }
.top-nav a { padding: 0 8px; color: var(--ink); text-decoration: none; font-size: .875rem; }
.top-nav a:hover, .top-nav a:focus-visible { background: var(--panel2); }
.top-nav a[aria-current] { box-shadow: inset 0 -2px var(--accent); }
.log-heading { justify-content: space-between; padding-block: 12px; }
.log-heading h1 { margin: 0; font-size: 1.4rem; }
.log-heading .help, .log-heading #account { margin: 4px 0 0; }
.log-heading #account { font-size: .8125rem; overflow-wrap: anywhere; }
.notice.error { border-inline-start: 3px solid var(--bad, #a01f24); }
.tile { display: grid; align-content: center; gap: 3px; min-height: 44px; padding: 10px 12px; background: var(--panel); color: var(--ink); text-decoration: none; }
.tile + .tile { border-top: 1px solid var(--line); }
.tile:hover, .tile:focus-visible { background: var(--panel2); }
.tile strong { color: var(--accent); font-size: .95rem; }
.tile span { color: var(--dim); font-size: .9rem; line-height: 1.4; }
.quiet { display: inline-flex; min-height: 44px; align-items: center; font-size: .9rem; }
.hint { display: block; color: var(--dim); font-size: .78rem; font-weight: 400; }
.step { position: relative; padding-left: 58px; }
.step-number { position: absolute; left: 16px; top: 16px; display: inline-flex; width: 30px; height: 30px; align-items: center; justify-content: center; border-radius: 50%; background: var(--accent); color: var(--on-accent, #fff); font-weight: 700; }
.badge { font-size: .8rem; border-radius: var(--ui-radius); padding: 5px 10px; background: var(--panel2); }
.run-card .badge { justify-self: start; width: fit-content; }
.summary-line { display: flex; gap: 12px; align-items: center; flex-wrap: wrap; margin-bottom: 8px; }
.table-wrap { overflow-x: auto; margin-top: 16px; }
table { font-variant-numeric: tabular-nums; border-collapse: collapse; width: 100%; font-size: .88rem; }
th, td { text-align: left; vertical-align: top; padding: 8px 10px; border-bottom: 1px solid var(--line); overflow-wrap: anywhere; }
th { background: var(--panel2); white-space: nowrap; }
td { min-width: 80px; }
td button { padding: 6px 10px; }
details > summary { cursor: pointer; font-weight: 650; line-height: 1.5; min-height: 44px; padding: 10px 0; }
details[open] > summary { margin-bottom: 16px; }
details > summary > :is(h2, h3) { display: inline; margin: 0; }
dl { display: grid; grid-template-columns: 110px minmax(0, 1fr); margin: 12px 0; gap: 8px 16px; font-size: .9rem; }
dt { color: var(--dim); }
dd { margin: 0; overflow-wrap: anywhere; white-space: pre-wrap; }
.reading { display: grid; grid-template-columns: minmax(0, 1fr); gap: 12px; align-items: end; margin-bottom: 12px; }
.notes { margin: 12px 0; padding: 0; list-style: none; }
.notes li { border-bottom: 1px solid var(--line); padding: 12px 0; }
.notes p { white-space: pre-wrap; overflow-wrap: anywhere; margin: 4px 0; }
.notes small { color: var(--dim); }
.due { outline: 2px solid var(--warning-stroke, #b26a00); border-radius: var(--ui-radius); padding: 8px; background: var(--caution-surface, #fff6e5); }
.empty { padding: 30px 10px; text-align: center; color: var(--dim); }
.run-list { display: grid; gap: 8px; margin-top: 16px; }
.run-item { width: 100%; text-align: left; background: var(--panel); color: var(--ink); border-color: var(--line); overflow-wrap: anywhere; }
.run-item[aria-current=true] { background: var(--selected, #e7f3f5); border-color: var(--accent); box-shadow: inset 3px 0 var(--accent); }
.run-item span { display: block; }
.run-item .muted { font-size: .78rem; font-weight: 400; margin-top: 4px; }
.run-title { overflow-wrap: anywhere; }
.excel-steps { padding-left: 22px; line-height: 1.6; }
.feed-link { display: grid; gap: 6px; }
.feed-link input { font-size: .85rem; }
.setup-empty { display: grid; justify-items: start; gap: 8px; }
.cooling-basis { display: block; margin-bottom: 4px; color: var(--dim); }
.cooling-readings { display: grid; gap: 2px; margin: 0; padding: 0; list-style: none; }
.void-packet { margin-left: 10px; }
.gaps-strip { display: flex; flex-wrap: wrap; gap: 3px; margin: 8px 0; }
.gap-bar { display: inline-grid; grid-template-columns: minmax(14px, max-content); grid-template-rows: repeat(7, 6px) auto; gap: 1px; min-height: 0; min-width: 16px; padding: 2px; border: 1px solid var(--line); border-radius: var(--ui-radius); background: var(--panel); color: var(--ink); font-size: 12px; font-weight: 600; }
.gap-bar[aria-current=true] { border-color: var(--accent); box-shadow: 0 0 0 2px var(--accent); }
.gap-cell { display: block; border-radius: var(--ui-radius); }
.gap-cell.ok, .gap-key.ok::before { background: #2e8a57; }
.gap-cell.partial, .gap-key.partial::before { background: #d99a00; }
.gap-cell.missing, .gap-key.missing::before { background: var(--panel); outline: 1px dashed var(--bad, #a01f24); outline-offset: -1px; }
.gap-cell.na, .gap-key.na::before { background: var(--panel2); }
.gap-key::before { content: ''; display: inline-block; width: 10px; height: 10px; margin-right: 4px; vertical-align: middle; }
.gap-number { text-align: center; }
.record-layout { display: grid; grid-template-columns: minmax(0, 1fr); gap: 16px; }
.layer-list { display: grid; gap: 6px; align-content: start; max-height: 70vh; overflow-y: auto; }
.layer-group { display: grid; gap: 4px; }
.slot { display: grid; justify-content: stretch; justify-items: start; gap: 2px; width: 100%; text-align: left; background: var(--panel); color: var(--ink); border-color: var(--line); font-weight: 400; padding: 8px 10px; }
.slot.bead { margin-left: 18px; width: calc(100% - 18px); }
.slot[aria-current=true] { background: var(--selected, #e7f3f5); border-color: var(--accent); box-shadow: inset 3px 0 var(--accent); }
.slot-state { font-size: .8rem; color: var(--dim); }
.slot.recorded .slot-state, .slot-state.recorded { color: var(--ok, #18613c); }
.slot.partial .slot-state, .slot-state.partial { color: var(--weld, #7a5200); }
.slot.missing .slot-state, .slot-state.missing { color: var(--bad, #a01f24); }
.selection-heading { font-size: 1.1rem; margin: 16px 0 4px; }
dl.figures { grid-template-columns: 100px minmax(0, 1fr); }
.charts { display: grid; grid-template-columns: minmax(0, 1fr); gap: 12px; }
.chart { margin: 0; max-width: 560px; }
.chart figcaption { font-size: .85rem; font-weight: 600; margin-bottom: 4px; }
.line-chart { width: 100%; height: auto; background: var(--plot-bg, #fbfdfd); border: 1px solid var(--line); border-radius: var(--ui-radius); }
.line-chart .axis { stroke: #98aeb8; stroke-width: 1; }
.line-chart .tick { fill: var(--dim); font-size: 12px; }
.line-chart .series { fill: none; stroke-width: 1.6; }
.series.fb, .key.fb::before { stroke: var(--accent); background: var(--accent); }
.series.cmd, .key.cmd::before { stroke: var(--warning-stroke, #b26a00); background: var(--warning-stroke, #b26a00); }
.series.cmd { stroke-dasharray: 5 3; }
.series.fit, .key.fit::before { stroke: var(--fit, #7a3fb0); background: var(--fit, #7a3fb0); }
.series.fit { stroke-dasharray: 6 3; }
.series.previous, .key.previous::before { stroke: #8aa0aa; background: #8aa0aa; }
.series.previous { stroke-dasharray: 2 3; }
.hline.threshold { stroke: var(--bad, #a01f24); stroke-dasharray: 4 2; }
.tick.threshold { fill: var(--bad, #a01f24); }
.key.threshold::before { background: var(--bad, #a01f24); }
.legend { display: flex; flex-wrap: wrap; gap: 4px 14px; margin: 4px 0 0; padding: 0; list-style: none; font-size: .78rem; color: var(--dim); }
.key::before { content: ''; display: inline-block; width: 14px; height: 3px; margin-right: 5px; vertical-align: middle; }
.reading-line { margin: 4px 0; }
.reading-line.estimate span { font-style: italic; }
.reading-line.missing span { color: var(--bad, #a01f24); }
.secret { background: var(--panel2, #f0f7f8); padding: 16px; border-radius: var(--ui-radius); margin-top: 16px; }
.scan-page { border-top: 2px solid var(--line); margin-top: 20px; padding-top: 12px; }
.scan-page h4 { margin: 0 0 8px; font-size: 1.05rem; }
.scan-row { border: 1px solid var(--line); border-radius: var(--ui-radius); padding: 12px; margin-top: 12px; }
.scan-row > p { margin: 0 0 8px; }
.scan-fields { display: grid; grid-template-columns: repeat(auto-fill, minmax(150px, 1fr)); gap: 10px; }
.scan-cell { border: 1px solid var(--line); border-radius: var(--ui-radius); padding: 8px; display: grid; gap: 6px; align-content: start; }
.scan-cell.flagged { border-color: var(--warning-stroke, #b26a00); background: var(--caution-surface, #fff6e5); }
.scan-flag { color: var(--weld, #7a4100); font-size: .8rem; margin: 0; }
.scan-cell img, .scan-notes img { width: 100%; height: auto; background: var(--panel); border: 1px solid var(--line); border-radius: var(--ui-radius); }
.scan-cell input[type=text] { font-variant-numeric: tabular-nums; font-size: 1.1rem; }
.scan-initials { max-width: 160px; }
.scan-saved { background: var(--panel2, #eef4f6); padding: 8px; border-radius: var(--ui-radius); font-size: .88rem; }
.draft-card h2 { margin-bottom: 6px; }
.draft-panel { width: 100%; }
.draft-panel form { display: grid; gap: 12px; margin-top: 8px; }
.cell-run { border-top: 1px solid var(--line); padding-top: 12px; margin-top: 12px; }
.cell-cycle { border-top: 1px solid var(--line); }
.cell-fold-facts { font-weight: 400; color: var(--dim, #4b5b63); }
.cell-flag { margin-left: 8px; font-weight: 400; background: var(--caution-surface, #fdf1d8); }
.cell-run-fold { margin: 0 0 8px 16px; padding-left: 12px; border-left: 3px solid var(--line); }
.cell-run-fold > summary { font-weight: 600; }
.cell-run-fold > .cell-run { border-top: 0; margin-top: 0; padding-top: 0; }
.jump-links { display: flex; flex-wrap: wrap; gap: 6px 16px; margin: 12px 0 0; font-size: .95rem; }
#cell-layer { display: flex; flex-wrap: wrap; gap: 12px; align-items: center; }
#cell-layer p { margin: 0; }

@media (max-width: 1099px) {
  main[data-page=run] .table-wrap:has(> .layer-table) { overflow-x: visible; }
  main[data-page=run] th { white-space: normal; }
  main[data-page=run] td { min-width: 0; }
  .layer-table, .layer-table tbody, .layer-table tr, .layer-table td { display: block; width: 100%; }
  .layer-table thead { position: absolute; width: 1px; height: 1px; padding: 0; margin: -1px; overflow: hidden; clip: rect(0 0 0 0); clip-path: inset(50%); white-space: nowrap; border: 0; }
  .layer-table tbody { display: grid; gap: 12px; }
  .layer-table tr { border: 1px solid var(--line); border-radius: var(--ui-radius); padding: 4px 12px; }
  .layer-table td { display: grid; grid-template-columns: minmax(92px, 32%) minmax(0, 1fr); gap: 10px; padding: 9px 0; }
  .layer-table td::before { content: attr(data-label); color: var(--dim); font-weight: 650; }
  .layer-table td:last-child { border-bottom: 0; }
}

@media (min-width: 761px) {
  main { padding: 24px 20px 40px; }
  .grid { grid-template-columns: repeat(3, minmax(0, 1fr)); }
  .log-bar-inner, .log-heading { padding-inline: 20px; }
  .tile { grid-template-columns: 11rem minmax(0, 1fr); align-items: baseline; gap: 16px; }
  .grid.two { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .filters { grid-template-columns: repeat(4, minmax(0, 1fr)); }
  .layout { grid-template-columns: 285px minmax(0, 1fr); gap: 24px; align-items: start; }
  .card, .step { padding: 20px; }
  .step { padding-left: 62px; }
  .big { width: auto; }
  dl { grid-template-columns: 160px minmax(0, 1fr); }
  .reading { grid-template-columns: minmax(0, 1fr) minmax(0, 1fr) auto; }
  .record-layout { grid-template-columns: 260px minmax(0, 1fr); }
  .charts { grid-template-columns: repeat(auto-fit, minmax(300px, 1fr)); }
}

@media (min-width: 1100px) {
  .layer-table tr > :first-child { position: sticky; left: 0; background: var(--panel); }
  .layer-table thead th:first-child { background: var(--panel2); }
}
"""

_CORE_HEAD = r"""
const $ = id => document.getElementById(id);
const SETUP_FIELDS = """

_CORE_TAIL = r""";
const dirty = new Set();
const state = {workspace: null, email: null, detail: null, busy: false};
const hooks = {forbidden: null, locks: null, unsaved: null};

function field(form, name) { return form.elements.namedItem(name); }
function canEnter(record = state.detail?.record) { return !!record && (record.human_log === true || record.status === 'open'); }
function value(form, name) { return field(form, name).value.trim(); }
function number(form, name) { const entry = value(form, name); return entry === '' ? null : Number(entry); }
function text(node, content) { node.textContent = content == null || content === '' ? '—' : String(content); }
function date(value) { if (!value) return '—'; const parsed = new Date(value); return Number.isNaN(parsed.getTime()) ? String(value) : parsed.toLocaleString(); }
function note(node, message, error = false) {
  if (!node) return;
  node.textContent = message;
  node.classList.toggle('error', error);
  node.classList.toggle('success', !error && message.startsWith('Saved'));
}
function status(id, message, error = false) { note($(id), message, error); }
function element(tag, cls = '', content = null) {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  if (content instanceof Node) node.append(content);
  else if (content != null) node.textContent = String(content);
  return node;
}
let generatedControlNumber = 0;
function generatedId(kind) { return `run-log-${kind}-${++generatedControlNumber}`; }
function connectLabel(label, control, kind = 'control') {
  const id = generatedId(kind);
  control.id = id; control.setAttribute('id', id);
  label.htmlFor = id; label.setAttribute('for', id);
  return control;
}
function describeControl(control, hint) {
  const id = generatedId('hint');
  hint.id = id; hint.setAttribute('id', id); control.setAttribute('aria-describedby', id);
}
function appendCells(body, contents, labels = []) {
  const row = document.createElement('tr');
  const explicitRoles = body.getAttribute('role') === 'rowgroup';
  if (explicitRoles) row.setAttribute('role', 'row');
  for (const [index, item] of contents.entries()) {
    const cell = document.createElement('td');
    if (explicitRoles) cell.setAttribute('role', 'cell');
    if (labels[index]) cell.setAttribute('data-label', labels[index]);
    if (item instanceof Node) cell.append(item); else text(cell, item);
    row.append(cell);
  }
  body.append(row);
  return row;
}
function emptyTable(body, count, message, label = '') {
  const row = appendCells(body, [message], label ? [label] : []);
  row.firstChild.colSpan = count;
  row.firstChild.className = 'muted';
  return row;
}
function temperature(entry, unit) { return entry == null ? '—' : `${entry} °${unit}`; }
function markDirty(form) {
  dirty.add(form.id);
  status(form.id.replace('-form', '-status'), 'Unsaved changes');
}
function resetForm(form) {
  form.reset();
  dirty.delete(form.id);
  status(form.id.replace('-form', '-status'), '');
}
function url(path, parameters = {}) {
  const result = new URL(path, window.location.origin);
  if (state.workspace && ['/api/run-logs','/api/logs','/api/builds'].some(prefix=>path.startsWith(prefix))) result.searchParams.set('ws', state.workspace);

  for (const [key, item] of Object.entries(parameters)) if (item != null && !(key === 'build_id' && item === '')) result.searchParams.set(key, item);
  return result;
}
async function request(path, options = {}, parameters = {}) {
  if (!state.workspace && ['/api/run-logs','/api/logs','/api/builds'].some(prefix=>path.startsWith(prefix))) throw new Error("We couldn't verify your sign-in. Reload this page after signing in.");
  const response = await fetch(url(path, parameters), {credentials: 'same-origin', cache: 'no-store', ...options});
  let body;
  try { body = await response.json(); }
  catch { throw new Error("The server didn't return a run record. Check your sign-in and try again."); }
  if (!response.ok || !body.ok) {
    if (response.status === 403 && typeof hooks.forbidden === 'function') hooks.forbidden();
    const error = new Error(body.error || "The request didn't work.");
    error.status = response.status;
    error.reason = body.reason;
    error.saveUncertain = body.save_uncertain;
    throw error;
  }
  return body;
}
function pageParam(name) { return new URL(window.location.href).searchParams.get(name); }
function pageHref(path, parameters = {}) {
  const query = new URLSearchParams();
  for (const [key, item] of Object.entries(parameters)) if (item != null && item !== '') query.set(key, item);
  const encoded = query.toString();
  return path + (encoded ? `?${encoded}` : '');
}
function setPageParams(parameters) {
  const location = new URL(window.location.href);
  for (const [key, item] of Object.entries(parameters)) {
    if (item == null || item === '') location.searchParams.delete(key);
    else location.searchParams.set(key, item);
  }
  window.history.replaceState(null, '', location.pathname + location.search + location.hash);
}
async function signIn() {
  const identity = await request('/api/whoami');
  if (!identity.workspace || !identity.email || identity.guest) throw new Error('Sign in with your team account to use run logs.');
  state.workspace = identity.workspace;
  state.email = identity.email;
  text($('account'), `Signed in as ${identity.email}`);
  return identity;
}
function storage(kind) {
  const target = () => kind === 'session' ? window.sessionStorage : window.localStorage;
  return {
    get(key) { try { return target().getItem(key); } catch { return null; } },
    set(key, entry) { try { target().setItem(key, entry); return true; } catch { return null; } },
    remove(key) { try { target().removeItem(key); return true; } catch { return null; } },
  };
}
function draftStorageKey(key) { return state.workspace && key ? `runlogs:${state.workspace}:${key}` : null; }
function draftControls(form) {
  return [...form.querySelectorAll('input, select, textarea')].filter(control =>
    control.name && control.type !== 'file' && control.type !== 'hidden' &&
    (control.tagName === 'SELECT' || control.tagName === 'TEXTAREA' || ['', 'text', 'number', 'checkbox'].includes(control.type)));
}
function keepDraft(form, key) {
  if (!form || !key || form.dataset.draftKey === key) return;
  form.dataset.draftKey = key;
  const write = () => {
    const storageKey = draftStorageKey(key); if (!storageKey) return;
    const values = {};
    for (const control of draftControls(form)) values[control.name] = control.type === 'checkbox' ? control.checked : control.value;
    storage('session').set(storageKey, JSON.stringify(values));
  };
  form.addEventListener('input', write); form.addEventListener('change', write);
}
function restoreDraft(form, key) {
  const storageKey = draftStorageKey(key), raw = storageKey ? storage('session').get(storageKey) : null;
  if (!form || !raw) return false;
  try {
    const values = JSON.parse(raw);
    if (!values || typeof values !== 'object' || Array.isArray(values)) return false;
    let restored = false;
    for (const control of draftControls(form)) {
      if (!Object.hasOwn(values, control.name)) continue;
      if (control.type === 'checkbox') control.checked = values[control.name] === true;
      else control.value = values[control.name] == null ? '' : values[control.name];
      restored = true;
    }
    if (restored) markDirty(form);
    return restored;
  } catch { return false; }
}
function dropDraft(key) {
  const storageKey = draftStorageKey(key); if (storageKey) storage('session').remove(storageKey);
}
function isMine(run) {
  const owner = run?.operator || run?.owner || '';
  return Boolean(state.email) && String(owner).toLowerCase() === String(state.email).toLowerCase();
}
async function myOpenRun() {
  const data = await request('/api/run-logs', {}, {status: 'open'});
  const mine = (data.runs || []).filter(run => run.status !== 'finished' && run.auto !== true && isMine(run));
  mine.sort((left, right) => String(right.started_at || '').localeCompare(String(left.started_at || '')) ||
    String(right.run || '').localeCompare(String(left.run || '')));
  return mine[0] || null;
}
function nextLayer(record) {
  const layers = (record?.layer_log || []).map(row => Number(row.layer)).filter(Number.isFinite);
  return layers.length ? Math.max(...layers) + 1 : 0;
}
function runName(record) { return record?.name || record?.run || 'Run'; }
function runOwner(record) { return record?.owner_display || record?.operator || record?.owner || ''; }
function hasUnsavedChanges() { return Boolean(dirty.size || hooks.unsaved?.()); }
function confirmDiscard(message = 'Discard your unsaved changes?') { return !hasUnsavedChanges() || window.confirm(message); }
async function save(form, operation, options = {}) {
  if (state.busy) return null;
  const target = form.id.replace('-form', '-status');
  state.busy = true;
  hooks.locks?.();
  status(target, 'Saving…');
  try {
    const detail = await operation();
    state.detail = detail;
    dirty.delete(form.id);
    if (options.reset !== false) form.reset();
    if (typeof options.after === 'function') await options.after(detail);
    const conflict = $('conflict-note');
    if (conflict) conflict.hidden = true;
    status(target, 'Saved to this run.');
    status('page-status', 'Entry saved to the run record.');
    return detail;
  } catch (error) {
    const conflict = $('conflict-note');
    const uncertain = error.saveUncertain || !error.status || error.status >= 500;
    if (conflict && (error.status === 409 || uncertain)) {
      text(conflict.querySelector('p') || conflict, uncertain ?
        'The save wasn\'t confirmed. Load the latest saved record and check it before you try again. Your entries are still here.' :
        'This run changed. Load the latest saved record before you try again. Your entries are still here.');
      conflict.hidden = false;
    }
    if (uncertain) {
      const recovery = form.id === 'start-form' ?
        'Open Find a run and check for this run before you try again.' :
        'Load the latest saved record and check it before you try again.';
      status(target, `Save not confirmed: ${error.message} ${recovery} Your entries are still in the form.`, true);
      status('page-status', `The server may have saved this entry. ${recovery}`, true);
    } else {
      status(target, `Not saved: ${error.message} Your entries are still in the form.`, true);
      status('page-status', error.status === 409 ?
        'This run changed. Load the latest saved record before you try again. Your unsaved entries are still here.' :
        "The entry wasn't saved. See the message beside the form.", true);
    }
    return null;
  } finally {
    state.busy = false;
    hooks.locks?.();
  }
}

for (const form of document.querySelectorAll('form[data-draft]')) {
  form.addEventListener('input', () => markDirty(form));
  form.addEventListener('change', () => markDirty(form));
}
window.addEventListener('beforeunload', event => {
  if (dirty.size || state.busy || hooks.unsaved?.()) {
    event.preventDefault();
    event.returnValue = '';
  }
});
"""

CORE_JS = _CORE_HEAD + json.dumps(SETUP_FIELDS, ensure_ascii=False, separators=(",", ":")) + _CORE_TAIL


def ENTRY_FORMS_HTML() -> str:

    return r'''
<div id="entry-forms">
<details class="entry-form"><summary class="quiet">Add a note</summary>
<form id="note-form" data-draft><fieldset><label for="entry-note-text">What happened?<textarea id="entry-note-text" name="text" required maxlength="2000"></textarea></label>
<div class="actions"><button type="submit">Save note</button><button type="button" class="secondary" data-reset>Clear</button><p id="note-status" class="status" role="status" aria-live="polite"></p></div></fieldset></form></details>
<details class="entry-form"><summary class="quiet">Add a photo or file</summary>
<form id="upload-form" data-draft><fieldset><div class="grid two"><label for="entry-file-kind">File type<select id="entry-file-kind" name="kind"><option value="attachment">Photo or other file</option><option value="arcmon">Arc monitor file (ARCMON.DAT or CSV)</option></select></label>
<label for="entry-file">Choose a photo or file<input id="entry-file" name="file" type="file" required></label></div><p class="help">Each file may be up to 25 MB.</p>
<div class="actions"><button type="submit">Upload file</button><button type="button" class="secondary" data-reset>Clear</button><p id="upload-status" class="status" role="status" aria-live="polite"></p></div></fieldset></form></details>
<details class="entry-form"><summary class="quiet">Add a temperature reading</summary>
<form id="temperature-form" data-draft><fieldset><div class="grid"><label for="entry-temperature">Temperature<input id="entry-temperature" name="value" type="number" required min="-40" max="2500" step="any" inputmode="decimal"></label>
<label for="entry-temperature-unit">Unit<select id="entry-temperature-unit" name="unit"><option value="F">°F</option><option value="C">°C</option></select></label>
<label for="entry-temperature-stage"><span id="entry-temperature-stage-label">When</span><select id="entry-temperature-stage" name="stage" aria-labelledby="entry-temperature-stage-label" aria-describedby="entry-temperature-stage-hint"><option value="before-weld">Before welding</option><option value="after-weld">After welding</option><option value="before-interpass">Before interpass</option><option value="after-interpass">After interpass</option><option value="other">Other</option></select><span id="entry-temperature-stage-hint" class="hint">Interpass is the time between one layer and the next.</span></label>
<label class="full" for="entry-temperature-note">Note<input id="entry-temperature-note" name="note" maxlength="200"></label></div>
<div class="actions"><button type="submit">Save temperature</button><button type="button" class="secondary" data-reset>Clear</button><p id="temperature-status" class="status" role="status" aria-live="polite"></p></div></fieldset></form></details>
</div>
'''


ENTRY_FORMS_JS = r'''
function bindEntryForms(onSaved, options = {}) {
  function noteDraftKey() {
    return typeof options.noteDraftKey === 'function' ? options.noteDraftKey() : options.noteDraftKey;
  }
  function saveOptions(formId) {
    return {after: async detail => {
      if (formId === 'note-form') { const key = noteDraftKey(); if (key) dropDraft(key); }
      if (typeof onSaved === 'function') await onSaved(detail);
    }};
  }
  function canSave(form) {
    if (canEnter()) return true;
    status(form.id.replace('-form', '-status'), "This run isn't open. Nothing was saved.", true);
    return false;
  }
  function updateEntry(action, data) {
    return request('/api/run-logs/update', {method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({revision: state.detail.revision, action, data})}, {run: state.detail.record.run});
  }
  function bind(formId, operation) {
    const form = $(formId);
    if (!form || form.dataset.entryBound === 'true') return;
    form.dataset.entryBound = 'true';
    form.addEventListener('submit', async event => {
      event.preventDefault();
      if (!form.reportValidity() || !canSave(form)) return;
      try { await operation(form); }
      catch (error) { status(form.id.replace('-form', '-status'), `Not saved: ${error.message} Your entries are still in the form.`, true); }
    });
    const clear = form.querySelector('[data-reset]');
    if (clear) clear.addEventListener('click', () => {
      if (state.busy) return;
      if (dirty.has(form.id) && !window.confirm('Discard what you typed in this form?')) return;
      resetForm(form);
      if (form.id === 'note-form') { const key = noteDraftKey(); if (key) dropDraft(key); }
    });
  }
  bind('temperature-form', form => {
    const data = {value: number(form, 'value'), unit: value(form, 'unit'), stage: value(form, 'stage'), note: value(form, 'note')};
    return save(form, () => updateEntry('temperature', data), saveOptions('temperature-form'));
  });
  bind('note-form', form => {
    const data = {text: value(form, 'text')};
    if (!data.text) throw new Error('Enter a note before saving.');
    return save(form, () => updateEntry('note', data), saveOptions('note-form'));
  });
  bind('upload-form', form => {
    const file = field(form, 'file').files[0];
    if (!file) throw new Error('Choose a file to upload.');
    if (file.size > 25 * 1024 * 1024) throw new Error('Choose a file no larger than 25 MB.');
    const parameters = {run: state.detail.record.run, revision: state.detail.revision,
      kind: value(form, 'kind'), name: file.name};
    return save(form, () => request('/api/run-logs/add', {method: 'POST',
      headers: {'Content-Type': 'application/octet-stream'}, body: file}, parameters), saveOptions('upload-form'));
  });
}
'''


def page(page_id: str, title: str, heading: str, body_html: str, script_js: str,
         *, intro: str = "") -> str:

    title_text = html.escape(title)
    current = "page" if page_id == "home" else "location"
    heading_text = html.escape(heading)
    page_name = html.escape(page_id, quote=True)
    intro_html = f'<p class="help">{html.escape(intro)}</p>' if intro else ""
    return f'''<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
{branding.favicon_link()}
{branding.typography_style()}
<title>{title_text} | Run logs | Fred</title>
<style>{CSS}
{workbench_appearance.record_styles()}</style></head><body data-look="graphite">
<header><div class="log-bar"><div class="log-bar-inner">{_BRAND_ROW}<nav class="top-nav" aria-label="Run logs"><a href="/">Workbench</a><a href="/run-logs" aria-current="{current}">Run logs</a><a href="/auth/logout">Sign out</a></nav></div></div>
<div class="log-heading"><div><h1>{heading_text}</h1>{intro_html}</div><p id="account" class="muted"></p></div></header>
<main data-page="{page_name}"><noscript><p class="notice">JavaScript is required to use run logs.</p></noscript>
<p id="page-status" class="status notice" role="status" aria-live="polite">Loading…</p>
{body_html}
</main><script>
'use strict';
const independentLogs = {str(human_log_compat.enabled()).lower()};
{CORE_JS}
{script_js}
{workbench_appearance.record_script()}
</script></body></html>'''
