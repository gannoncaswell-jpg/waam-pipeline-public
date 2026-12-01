from . import run_logs_shell as shell


_BODY = r'''
<section id="print" class="card">
<h2>Print a sheet</h2>
<p class="help">Every issued sheet carries its sheet number, run number, page number, and a QR code. A spare sheet saves a run number for later. Print the PDF portrait at actual size (100%).</p>
<form id="packet-form"><fieldset><div class="grid two">
<label for="packet-target-run">Sheet for<select id="packet-target-run" name="target"><option value="">Loading open runs…</option></select></label>
<label for="packet-units">Units<select id="packet-units" name="units"><option value="metric">Metric (°C, mm)</option><option value="imperial">Imperial (°F, in)</option></select></label>
<label for="packet-layers">Layers on the sheet<input id="packet-layers" name="layers" type="number" min="1" max="400" step="1" value="20" required inputmode="numeric"></label>
<details class="full"><summary>More options</summary><label for="packet-first-layer"><span id="packet-first-layer-label">First layer number</span><input id="packet-first-layer" name="first_layer" type="number" min="0" max="9999" step="1" value="0" required inputmode="numeric" aria-labelledby="packet-first-layer-label" aria-describedby="packet-first-layer-hint"><span id="packet-first-layer-hint" class="hint">0 is the first layer.</span></label></details>
</div><p id="packet-target" class="status" role="status" aria-live="polite"></p><p id="packet-plan" class="help"></p>
<div class="actions"><button type="submit" class="big">Make the sheet</button><p id="packet-status" class="status" role="status" aria-live="polite"></p></div></fieldset></form>
<p id="packet-issued" class="notice" hidden></p>
<details id="packet-history"><summary class="quiet">Sheets already made</summary>
<label for="packet-void-reason">Reason for voiding a sheet<input id="packet-void-reason" maxlength="200" autocomplete="off" placeholder="e.g. printed with the wrong units"></label>
<h3>Sheets for the selected run</h3><div class="table-wrap"><table><thead><tr><th>Sheet</th><th>Run / reserved</th><th>Layers</th><th>Units</th><th>Pages</th><th>Status</th><th>Made</th><th>Action</th></tr></thead><tbody id="packet-run-rows"></tbody></table></div>
<h3 id="packet-spare-heading">Your spare sheets</h3><label id="packet-every-label" class="check" for="packet-every" hidden><input id="packet-every" type="checkbox">Show every account's spare sheets (administrator)</label>
<div class="table-wrap"><table><thead><tr><th>Sheet</th><th>Run / reserved</th><th>Layers</th><th>Units</th><th>Pages</th><th>Status</th><th>Made</th><th>Action</th></tr></thead><tbody id="packet-spare-rows"></tbody></table></div>
</details></section>

<section id="scan" class="card">
<h2>Scan one back</h2>
<p class="help">Photograph each page flat with all four corner squares in view, or upload a PDF, JPEG, or PNG. The server reads the boxes; you check every value before anything is saved. Upload one sheet at a time, up to 25 MB and 20 pages. Convert iPhone HEIC photos to JPEG first.</p>
<form id="scan-form"><fieldset><div class="grid two">
<label for="scan-camera">Take a photo<input id="scan-camera" name="camera" type="file" accept="image/*,application/pdf" capture="environment"></label>
<label for="scan-file">Or choose a file<input id="scan-file" name="file" type="file" accept="image/*,application/pdf"></label></div>
<div class="actions"><button type="submit" class="big">Upload and read</button><p id="scan-status" class="status" role="status" aria-live="polite"></p></div></fieldset></form>
<h3>Scans waiting for review</h3><div class="table-wrap"><table><thead><tr><th>Uploaded</th><th>File</th><th>Sheet</th><th>Pages</th><th>Status</th><th>Action</th></tr></thead><tbody id="scan-rows"></tbody></table></div>
<section id="scan-review" hidden></section>
</section>
'''


_SCRIPT = r'''
const packetState = {busy: false, request: 0, plan: null, openRuns: [], targetNotice: '', permissions: new Map()};
const PACKET_SERIAL = /^RL-\d{6,9}$/;
const scanState = {busy: false, request: 0, draft: null, pages: [], foreign: [], dirty: false,
  timer: null, polls: 0, sections: [], reviewIndex: 0};
const SCAN_ID = /^[0-9a-f]{32}$/;
const SCAN_CROP = /^p\d{1,2}-(?:r\d{2}-[a-z0-9_]{1,20}|notes|page)\.png$/;
const SCAN_STATUS = {reading: 'Reading…', ready: 'Ready for review', failed: "Couldn't be read"};
const SCAN_FLAGS = {unread: "Ink here couldn't be read", several: 'A box read as more than one digit',
  'low-confidence': 'Low confidence', faint: 'Faint or light writing: check every digit against the image',
  alignment: 'Digits not where the boxes expect them', implausible: 'Outside the expected range',
  'out-of-range': 'More than Run Logs accepts: correct it', cooling: 'Warmer than the reading before',
  marked: 'The box is marked: confirm the plate was kept hot between layers'};

function packetRun() {
  const target = value($('packet-form'), 'target');
  return target && target !== 'spare' ? target : null;
}
function packetLink(serial) { return url('/api/run-logs/packets/pdf', {serial}).href; }
function announcePacketTarget(message = '') {
  const run = packetRun();
  text($('packet-target'), message || (run ? `This sheet will be for ${run}.` : 'This sheet will be a spare.'));
  const plan = packetState.plan;
  text($('packet-plan'), run
    ? `Pre-printed for ${run}: its recorded setup, and layer and pass rows from its exported weld pass tables` +
      (plan ? ` (planned layers ${plan.first_layer}–${plan.last_layer}, ${plan.rows} rows)` : ' (none yet, so one pass per layer)') + '.'
    : 'A spare saves the next run number. Its rows start at the first layer, with one pass per layer.');
}
function updatePacketLocks() {
  $('packet-form').querySelector('fieldset').disabled = !state.workspace || packetState.busy;
  for (const button of document.querySelectorAll('.void-packet')) button.disabled = packetState.busy;
}
function renderPackets(body, packets, empty) {
  body.replaceChildren();
  packetState.permissions.set(body, new Set(packets.filter(packet => packet.can_void === true).map(packet => packet.serial)));
  for (const packet of packets) {
    if (!PACKET_SERIAL.test(String(packet.serial))) continue;
    const action = document.createElement('span');
    if (packet.status !== 'void') {
      const link = element('a', '', 'Download PDF');
      link.href = packetLink(packet.serial); link.setAttribute('download', `${packet.serial}.pdf`); action.append(link);
    }
    if (packet.can_void === true) {
      const button = element('button', 'secondary void-packet', 'Void');
      button.type = 'button'; button.setAttribute('aria-label', `Void packet ${packet.serial}`);
      button.addEventListener('click', () => { void voidPacket(packet.serial); }); action.append(button);
    }
    appendCells(body, [packet.serial, packet.bound_run || packet.run || packet.reserved,
      `${packet.first_layer}–${packet.last_layer} · ${packet.row_count} rows`, packet.units, packet.pages,
      packet.status === 'void' ? `void · ${packet.void_reason || ''}` : packet.status,
      `${date(packet.issued_at)} · ${packet.issued_by}`, action]);
  }
  if (!body.children.length) emptyTable(body, 8, empty);
}
async function loadOpenRuns() {
  const target = field($('packet-form'), 'target'), requested = pageParam('run');
  try {
    const data = await request('/api/run-logs', {}, {status: 'open'});
    packetState.openRuns = (Array.isArray(data.runs) ? data.runs : [])
      .filter(run => run?.run && run.status !== 'finished');
    target.replaceChildren();
    for (const run of packetState.openRuns) {
      const option = element('option', '', `${run.name || run.run} · ${run.run} · Owner: ${runOwner(run) || 'Not recorded'}`);
      option.value = run.run; target.append(option);
    }
    const spare = element('option', '', 'A spare sheet (saves a run number for later)');
    spare.value = 'spare'; target.append(spare);
    if (requested && packetState.openRuns.some(run => run?.run === requested)) {
      target.value = requested;
      packetState.targetNotice = `This sheet will be for ${requested}.`;
    } else {
      target.value = 'spare';
      packetState.targetNotice = requested
        ? "That run isn't open, so it can't get a new sheet. Pick an open run or a spare."
        : packetState.openRuns.length
          ? 'No run was selected, so this sheet will be a spare. Pick an open run if needed.'
          : "There's no open run, so this sheet will be a spare.";
    }
    announcePacketTarget(packetState.targetNotice);
  } catch (error) {
    target.replaceChildren();
    const spare = element('option', '', 'A spare sheet (saves a run number for later)');
    spare.value = 'spare'; target.append(spare); target.value = 'spare';
    packetState.targetNotice = "Open runs couldn't be loaded, so this sheet is set to a spare.";
    announcePacketTarget(packetState.targetNotice); status('packet-status', error.message, true);
  } finally { updatePacketLocks(); }
}
async function loadPackets() {
  if (!state.workspace) return;
  const token = ++packetState.request, run = packetRun();
  try {
    const spares = await request('/api/run-logs/packets', {}, $('packet-every').checked ? {all: '1'} : {});
    const own = run ? await request('/api/run-logs/packets', {}, {run}) : null;
    if (token !== packetState.request) return;
    packetState.plan = own?.plan || null;
    $('packet-every-label').hidden = spares.can_list_every !== true;
    text($('packet-spare-heading'), spares.every_spare === true ? "Every account's spare sheets" : 'Your spare sheets');
    renderPackets($('packet-spare-rows'), spares.packets || [],
      spares.every_spare === true ? 'No spare sheets from any account.' : 'No spare sheets made by your account.');
    renderPackets($('packet-run-rows'), own?.packets || [], run ? 'No sheets made for this run yet.' : 'Pick an open run to see its sheets.');
    announcePacketTarget(packetState.targetNotice);
  } catch (error) { if (token === packetState.request) status('packet-status', error.message, true); }
  finally { updatePacketLocks(); }
}
async function issuePacket(form) {
  if (packetState.busy) return;
  const target = value(form, 'target'), run = target === 'spare' ? null : target || null;
  if (!target) throw new Error('Pick an open run, or choose a spare sheet.');
  const data = {run, layers: number(form, 'layers'), first_layer: number(form, 'first_layer'), units: value(form, 'units')};
  if (!Number.isInteger(data.layers) || data.layers < 1 || data.layers > 400) throw new Error('Choose 1 to 400 layers.');
  if (!Number.isInteger(data.first_layer) || data.first_layer < 0) throw new Error('The first layer is a whole number from 0.');
  packetState.busy = true; $('packet-issued').hidden = true; updatePacketLocks(); status('packet-status', 'Making the sheet…');
  try {
    const packet = (await request('/api/run-logs/packets', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(data)})).packet;
    if (!PACKET_SERIAL.test(String(packet?.serial))) throw new Error("The server didn't return a packet serial.");
    const words = element('span', '', `Sheet ${packet.serial} is ready: ${packet.pages} page${packet.pages === 1 ? '' : 's'}. `);
    const link = element('a', '', `Download ${packet.serial}.pdf`);
    link.href = packetLink(packet.serial); link.setAttribute('download', `${packet.serial}.pdf`);
    $('packet-issued').replaceChildren(words, link); $('packet-issued').hidden = false;
    status('packet-status', 'Print it portrait at actual size (100%).');
  } catch (error) {
    const uncertain = error.saveUncertain || !error.status || (error.status >= 500 && error.status !== 503);
    status('packet-status', uncertain
      ? `Not confirmed: ${error.message} Check the sheet lists below before making another one.`
      : `Not issued: ${error.message}`, true);
  } finally { packetState.busy = false; updatePacketLocks(); void loadPackets(); }
}
async function voidPacket(serial) {
  if (packetState.busy || !state.workspace || !PACKET_SERIAL.test(String(serial)) ||
      ![...packetState.permissions.values()].some(serials => serials.has(serial))) return;
  const reason = $('packet-void-reason').value.trim();
  if (!reason) { status('packet-status', 'Enter a reason for voiding, then select Void again.', true); return; }
  if (!window.confirm(`Void packet ${serial}? Its pages can no longer be used or uploaded.`)) return;
  packetState.busy = true; updatePacketLocks(); status('packet-status', `Voiding ${serial}…`);
  try {
    await request('/api/run-logs/packets/void', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({serial, reason})});
    $('packet-void-reason').value = ''; status('packet-status', `Sheet ${serial} is void.`);
  } catch (error) { status('packet-status', `Not voided: ${error.message}`, true); }
  finally { packetState.busy = false; updatePacketLocks(); void loadPackets(); }
}

function scanCrop(id, name) {
  return SCAN_ID.test(String(id)) && SCAN_CROP.test(String(name)) ? url('/api/run-logs/scans/crop', {id, name}).href : '';
}
function scanImage(id, name, alt) {
  const image = document.createElement('img'), source = scanCrop(id, name);
  if (source) image.src = source;
  image.alt = alt; image.loading = 'lazy'; return image;
}
function updateScanPager() {
  const previous = $('scan-previous-page'), next = $('scan-next-page');
  if (!previous || !next) return;
  previous.disabled = scanState.busy || scanState.reviewIndex <= 0;
  next.disabled = scanState.busy || scanState.reviewIndex >= scanState.sections.length - 1;
}
function showScanPage(index) {
  if (!scanState.sections.length) return;
  scanState.reviewIndex = Math.max(0, Math.min(index, scanState.sections.length - 1));
  scanState.sections.forEach((item, position) => { item.section.hidden = position !== scanState.reviewIndex; });
  text($('scan-page-position'), `Page ${scanState.reviewIndex + 1} of ${scanState.sections.length}`);
  updateScanPager();
}
function updateScanLocks() {
  $('scan-form').querySelector('fieldset').disabled = !state.workspace || scanState.busy;
  for (const button of document.querySelectorAll('.scan-action')) button.disabled = scanState.busy;
  for (const entry of scanState.pages) if (entry) {
    for (const inputs of Object.values(entry.inputs)) for (const input of Object.values(inputs)) input.disabled = scanState.busy;
    for (const box of [...Object.values(entry.checks), ...Object.values(entry.replaceRows)]) box.disabled = scanState.busy;
    if (entry.note) entry.note.disabled = scanState.busy;
    if (entry.select) entry.select.disabled = scanState.busy;
    updateScanPage(entry);
  }
  updateScanPager();
}
async function loadScans() {
  if (!state.workspace) return;
  const token = ++scanState.request;
  try {
    const data = await request('/api/run-logs/scans');
    if (token !== scanState.request) return;
    renderScanList(Array.isArray(data.drafts) ? data.drafts : []);
    if (data.unavailable) status('scan-status', data.unavailable, true);
  } catch (error) { if (token === scanState.request) status('scan-status', error.message, true); }
  finally { updateScanLocks(); }
}
function renderScanList(drafts) {
  const body = $('scan-rows'); body.replaceChildren();
  for (const draft of drafts) {
    if (!SCAN_ID.test(String(draft.id))) continue;
    const action = document.createElement('span');
    const review = element('button', 'secondary scan-action', 'Review'); review.type = 'button';
    review.addEventListener('click', () => { void openScan(draft.id); });
    const remove = element('button', 'secondary scan-action void-packet', 'Discard'); remove.type = 'button';
    remove.setAttribute('aria-label', `Discard scan ${draft.source?.name || ''}`);
    remove.addEventListener('click', () => { void discardScan(draft.id); }); action.append(review, remove);
    appendCells(body, [`${date(draft.uploaded_at)} · ${draft.uploaded_by}`, draft.source?.name, draft.packet,
      `${draft.pending ?? 0} to review of ${draft.pages ?? 0}`, SCAN_STATUS[draft.status] || draft.status, action]);
  }
  if (!body.children.length) emptyTable(body, 6, 'No scans waiting for review.');
}
async function uploadScan(form) {
  if (scanState.busy) return;
  const file = field(form, 'camera').files[0] || field(form, 'file').files[0];
  if (!file) throw new Error('Take a photo or choose a scan to upload.');
  if (/\.(heic|heif)$/i.test(file.name || '') || /image\/hei[cf]/i.test(file.type || '')) {
    throw new Error('This photo is HEIC/HEIF. Convert it to JPEG (iPhone: Settings > Camera > Formats > Most Compatible) and upload again.');
  }
  if (file.size > 25 * 1024 * 1024) throw new Error('Choose a file no larger than 25 MB.');
  if (scanState.dirty && !window.confirm('Discard the unsaved review below and upload another scan?')) return;
  scanState.busy = true; updateScanLocks(); status('scan-status', 'Uploading…');
  try {
    const body = await request('/api/run-logs/scans', {method: 'POST', headers: {'Content-Type': 'application/octet-stream'}, body: file}, {name: file.name || 'upload'});
    form.reset(); scanState.polls = 0; status('scan-status', 'Uploaded. Reading the page…'); renderScan(body.draft);
  } catch (error) { status('scan-status', `Not uploaded: ${error.message}`, true); }
  finally { scanState.busy = false; updateScanLocks(); void loadScans(); }
}
function pollScan(id) {
  if (scanState.timer) window.clearTimeout(scanState.timer);
  if (scanState.polls++ >= 180) { status('scan-status', 'Still reading after six minutes. Open it from the list later.', true); return; }
  scanState.timer = window.setTimeout(() => { scanState.timer = null; void openScan(id, true); }, 2000);
}
async function openScan(id, polling = false) {
  if (scanState.busy || !SCAN_ID.test(String(id))) return;
  if (polling && (scanState.draft?.id !== id || scanState.draft?.status !== 'reading')) return;
  if (!polling && scanState.dirty && !window.confirm('Discard the unsaved review and open another scan?')) return;
  if (!polling) scanState.polls = 0;
  if (scanState.timer) window.clearTimeout(scanState.timer);
  scanState.timer = null;
  scanState.busy = true; updateScanLocks();
  try {
    const body = await request('/api/run-logs/scans/detail', {}, {id}); renderScan(body.draft);
    if (body.draft?.status !== 'reading') void loadScans();
  } catch (error) { status('scan-status', error.message, true); }
  finally { scanState.busy = false; updateScanLocks(); }
}
function markScanDirty(entry) { entry.dirty = true; scanState.dirty = true; }
function scanEdits(savedIndex) {
  const edits = new Map();
  for (const entry of scanState.pages) {
    if (!entry || entry.index === savedIndex) continue;
    edits.set(entry.index, {run: entry.run, dirty: entry.dirty,
      values: Object.fromEntries(Object.entries(entry.inputs).map(([slot, inputs]) =>
        [slot, Object.fromEntries(Object.entries(inputs).map(([name, input]) => [name, input.value]))])),
      checks: Object.fromEntries(Object.entries(entry.checks).map(([name, box]) => [name, box.checked])),
      replace: Boolean(entry.replace?.checked), note: entry.note?.value || '',
      replacements: Object.fromEntries(Object.entries(entry.replaceRows).filter(([, box]) => box.checked)
        .map(([key]) => [key, JSON.stringify(entry.saved[key]?.existing)]))});
  }
  return edits;
}
function renderScan(draft, savedIndex = null) {
  if (!draft || !SCAN_ID.test(String(draft.id))) return;
  const edits = savedIndex !== null && draft.id === scanState.draft?.id ? scanEdits(savedIndex) : new Map();
  if (scanState.timer) window.clearTimeout(scanState.timer);
  scanState.timer = null;
  scanState.draft = draft; scanState.pages = []; scanState.sections = []; scanState.dirty = false;
  scanState.foreign = (draft.pages_detail || []).filter(page => page.status === 'refused' && page.error?.code !== 'duplicate').map(page => page.index + 1);
  const box = $('scan-review'); box.replaceChildren(); box.hidden = false;
  box.append(element('h3', '', `Review ${draft.source?.name || 'scan'}`),
    element('p', 'help', `Uploaded ${date(draft.uploaded_at)} by ${draft.uploaded_by} · ${SCAN_STATUS[draft.status] || draft.status} · kept until ${date(draft.expires_at)} unless confirmed`));
  if (draft.status === 'reading') {
    box.append(element('p', 'notice', 'The server is reading the scan. This takes a few seconds a page.'));
    pollScan(draft.id); return;
  }
  if (draft.error) box.append(element('p', 'error', draft.error.message));
  if (scanState.foreign.length && (draft.pages_detail || []).some(page => page.status === 'pending')) {
    box.append(element('p', 'notice', `Page ${scanState.foreign.join(', ')} of this upload isn't a readable page of this packet. Confirming attaches the whole file to the run, so upload again with only this packet's readable pages.`));
  }
  const navigation = element('div', 'pager');
  const previous = element('button', 'secondary', 'Previous page'); previous.id = 'scan-previous-page'; previous.type = 'button';
  const position = element('p', 'status'); position.id = 'scan-page-position';
  const next = element('button', 'secondary', 'Next page'); next.id = 'scan-next-page'; next.type = 'button';
  previous.addEventListener('click', () => showScanPage(scanState.reviewIndex - 1));
  next.addEventListener('click', () => showScanPage(scanState.reviewIndex + 1));
  navigation.append(previous, position, next); box.append(navigation);
  for (const page of draft.pages_detail || []) {
    const section = renderScanPage(draft, page), entry = scanState.pages[page.index], previous = edits.get(page.index);
    if (entry && previous) {
      for (const [slot, inputs] of Object.entries(entry.inputs)) for (const [name, input] of Object.entries(inputs)) {
        if (Object.hasOwn(previous.values[slot] || {}, name)) input.value = previous.values[slot][name];
      }
      for (const [name, checked] of Object.entries(previous.checks)) if (entry.checks[name]) entry.checks[name].checked = checked;
      if (entry.select && !page.run) entry.run = previous.run;
      if (entry.replace) entry.replace.checked = previous.replace;
      entry.note.value = previous.note; entry.restoredReplacements = previous.replacements;
      if (previous.dirty) markScanDirty(entry);
    }
    scanState.sections.push({page, section}); box.append(section);
  }
  if (scanState.sections.length) {
    const firstPending = scanState.sections.findIndex(item => item.page.status === 'pending');
    showScanPage(firstPending < 0 ? 0 : firstPending);
  } else {
    navigation.hidden = true; box.append(element('p', 'notice', 'This scan has no pages to review.'));
  }
  void loadScanTargets();
}
function renderScanPage(draft, page) {
  const section = element('section', 'scan-page');
  if (page.status === 'refused') {
    section.append(element('h4', '', `Page ${page.index + 1} of the upload couldn't be used`),
      element('p', 'error', page.error?.message || 'Unreadable.')); return section;
  }
  section.append(element('h4', '', `Packet ${page.serial} · page ${page.page} of ${page.pages} · ${page.units === 'imperial' ? 'imperial (°F, in)' : 'metric (°C, mm)'}`));
  if (page.status === 'confirmed') {
    section.append(element('p', 'notice', `Confirmed ${date(page.confirmed?.at)} by ${page.confirmed?.by}.`)); return section;
  }
  const entry = {index: page.index, page, draft: draft.id, run: page.run || null, detail: null,
    inputs: {}, original: {}, checks: {}, flagged: [], saved: {}, replaceRows: {}, replace: null,
    note: null, button: null, hint: null, status: null, select: null, target: null, dirty: false};
  scanState.pages[page.index] = entry;
  const target = element('p', 'help'); entry.target = target; section.append(target);
  if (page.void) text(target, "This packet was voided after it was uploaded, so this page can't be confirmed.");
  else if (page.run) text(target, `These rows go to run ${page.run}.`);
  else if (page.run_hidden) text(target, "This packet's run wasn't found in Run Logs, so this page can't be confirmed here. Ask an administrator for help.");
  else if (page.spare) {
    text(target, `Spare packet ${page.serial} (reserved ${page.reserved || 'run number'}): confirming binds it to the run you choose, permanently.`);
    const label = element('label', '', 'Run this spare packet was used for'), select = document.createElement('select');
    select.append(Object.assign(element('option', '', 'Choose an open run'), {value: ''}));
    select.addEventListener('change', () => { markScanDirty(entry); entry.run = select.value || null; entry.detail = null; void loadScanTarget(entry); });
    connectLabel(label, select, 'scan-run'); entry.select = select; label.append(select); section.append(label);
  }
  if (page.conflict) {
    section.append(element('p', 'notice', `This page was already confirmed on ${date(page.conflict.confirmed_at)} by ${page.conflict.confirmed_by}. Confirming again replaces those rows; only the run's owner or an administrator can, and the old values stay in the record history.`));
    const label = element('label', 'check'), box = document.createElement('input'); box.type = 'checkbox';
    box.addEventListener('change', () => { markScanDirty(entry); updateScanPage(entry); });
    connectLabel(label, box, 'scan-replace-page');
    label.append(box, element('span', '', 'Replace the earlier confirmation')); entry.replace = box; section.append(label);
  }
  section.append(element('p', 'help', 'Check each value against its image. Highlighted values need a look: correct them, or tick Checked when they are right. Blank means not measured. Lengths are converted to mm when saved; temperatures keep the unit printed on the page.'),
    element('p', 'help', 'A crossed-out or overwritten digit can be read as the digit underneath, without a highlight. The writer should cross out and write the correction in the page notes; you must correct that row here by hand.'));
  for (const row of page.rows || []) section.append(renderScanRow(entry, page, row));
  const notes = element('div', 'scan-notes');
  notes.append(element('p', 'help', page.notes_label || 'Notes area of this page (not read automatically):'),
    scanImage(draft.id, page.notes_crop, `Notes area of page ${page.page}`));
  const noteLabel = element('label', '', 'Type the page notes to save them as a run note (optional)'), area = document.createElement('textarea');
  area.maxLength = 1900; area.addEventListener('input', () => { markScanDirty(entry); });
  connectLabel(noteLabel, area, 'scan-note'); noteLabel.append(area); entry.note = area; notes.append(noteLabel); section.append(notes);
  const preview = element('a', '', 'Open the straightened page image');
  preview.href = scanCrop(draft.id, page.preview); preview.target = '_blank'; preview.rel = 'noopener noreferrer';
  const actions = element('div', 'actions'), button = element('button', 'scan-action', `Confirm page ${page.page}`);
  button.type = 'button'; button.addEventListener('click', () => { void confirmScan(entry); });
  entry.button = button; entry.hint = element('p', 'status'); entry.status = element('p', 'status');
  entry.status.setAttribute('role', 'status'); actions.append(button, entry.hint); section.append(preview, actions, entry.status);
  updateScanPage(entry); return section;
}
function scanFieldLabel(meta, page) {
  if (meta.kind === 'mark') return 'Plate kept hot between layers';
  if (meta.name === 'pre_weld') return `Plate temperature before welding (${meta.unit})`;
  const seconds = meta.name === 't_end' ? '0' : /^t(\d+)$/.exec(meta.name)?.[1];
  if (seconds !== undefined) {
    const words = page.layout >= 3
      ? seconds === '0' ? 'Right when the arc stops' : `${seconds} s after the arc stops`
      : `${seconds} s after park (old sheet)`;
    return `${words} (${meta.unit})`;
  }
  return `${meta.label} (${meta.unit})`;
}
function renderScanRow(entry, page, row) {
  const card = element('div', 'scan-row'), key = `${row.layer}:${row.pass ?? ''}`;
  card.append(element('p', '', `Layer ${row.layer} · pass ${row.pass ?? 'all'}`));
  const saved = element('div', 'scan-saved'); saved.hidden = true; entry.saved[key] = {node: saved, row}; card.append(saved);
  const grid = element('div', 'scan-fields');
  for (const meta of page.fields || []) {
    const item = row.fields?.[meta.name] || {value: '', flags: []}, name = `${row.slot}:${meta.name}`;
    const mark = meta.kind === 'mark', caption = scanFieldLabel(meta, page);
    const cell = element('div', 'scan-cell'), label = element('label', '', caption); let input;
    if (mark) {
      input = document.createElement('select');
      for (const [optionValue, optionLabel] of [['', 'Not marked'], ['1', 'Marked (kept hot)']]) {
        const option = element('option', '', optionLabel); option.value = optionValue; input.append(option);
      }
    } else {
      input = document.createElement('input'); input.type = 'text'; input.inputMode = 'decimal';
      input.maxLength = 12; input.autocomplete = 'off';
    }
    input.value = item.value || ''; input.setAttribute('aria-label', `Layer ${row.layer} pass ${row.pass ?? 'all'} ${caption}`);
    connectLabel(label, input, 'scan-value');
    input.addEventListener(mark ? 'change' : 'input', () => { markScanDirty(entry); updateScanPage(entry); });
    (entry.inputs[row.slot] ||= {})[meta.name] = input; entry.original[name] = item.value || '';
    cell.append(scanImage(entry.draft, item.crop, `${caption} as written, layer ${row.layer}`), label); label.append(input);
    if ((item.flags || []).length) {
      cell.className = 'scan-cell flagged';
      cell.append(element('p', 'scan-flag', item.flags.map(flag => SCAN_FLAGS[flag] || flag).join('; ')));
      const check = element('label', 'check'), box = document.createElement('input'); box.type = 'checkbox';
      box.addEventListener('change', () => { markScanDirty(entry); updateScanPage(entry); });
      connectLabel(check, box, 'scan-check'); check.append(box, element('span', '', 'Checked'));
      cell.append(check); entry.checks[name] = box; entry.flagged.push(name);
    }
    grid.append(cell);
  }
  card.append(grid);
  if (row.initials_crop) {
    const initials = element('div', 'scan-initials');
    initials.append(element('p', 'help', 'Initials'), scanImage(entry.draft, row.initials_crop, `Initials, layer ${row.layer}`));
    card.append(initials);
  }
  return card;
}
function scanSame(one, other) {
  const a = String(one).trim(), b = String(other).trim(), shape = /^[0-9]*\.?[0-9]*$/;
  if (!a || !b || !shape.test(a) || !shape.test(b) || !/[0-9]/.test(a) || !/[0-9]/.test(b)) return a === b;
  return Number(a) === Number(b);
}
function scanPending(entry) {
  return entry.flagged.filter(name => {
    const [slot, item] = name.split(':');
    return !entry.checks[name].checked && scanSame(entry.inputs[slot][item].value, entry.original[name]);
  });
}
function scanFilled(entry, row) { return Object.values(entry.inputs[row.slot] || {}).some(input => input.value.trim() !== ''); }
function scanClashes(entry) {
  return Object.entries(entry.saved).filter(([key, item]) => item.existing && !item.ours &&
    scanFilled(entry, item.row) && !entry.replaceRows[key]?.checked).map(([key]) => key);
}
function updateScanPage(entry) {
  if (!entry.button) return;
  const pending = scanPending(entry), clashes = scanClashes(entry), open = entry.detail?.record.status === 'open';
  const needsReplace = Boolean(entry.page.conflict) && !entry.replace?.checked;
  const replacementRefused = Boolean(entry.page.conflict) && entry.detail?.can_manage !== true;
  if (entry.replace) {
    entry.replace.disabled = scanState.busy || !open || replacementRefused;
    entry.replace.parentNode.hidden = !open || replacementRefused;
  }
  entry.button.disabled = scanState.busy || entry.page.void || scanState.foreign.length > 0 || !open ||
    pending.length > 0 || clashes.length > 0 || needsReplace || replacementRefused;
  text(entry.hint, entry.page.void ? 'Void packet.' : scanState.foreign.length ? "Upload only this packet's readable pages to confirm." :
    !entry.run ? (entry.page.run_hidden ? "This packet's run wasn't found in Run Logs, so this page can't be confirmed here. Ask an administrator for help." : 'Choose the run first.') :
      !entry.detail ? 'Loading the run…' : !open ? "That run is finished; it can't gain rows." :
        replacementRefused ? 'Only the run owner or an administrator can replace a confirmed page.' :
          pending.length ? `${pending.length} highlighted value${pending.length === 1 ? '' : 's'} still to check.` :
            clashes.length ? "Choose to replace the saved rows marked above, or clear them on this page." :
              needsReplace ? 'Tick Replace the earlier confirmation to confirm this page again.' : 'Ready to confirm.');
}
function describeSaved(row) {
  const parts = [];
  if (row.pre_weld != null) parts.push(`plate temperature before welding ${row.pre_weld} °${row.unit}`);
  const readingBasis = row.readings_basis === 'arc_off' ? 'arc off' : 'park';
  for (const [seconds, entry] of Object.entries(row.readings || {})) parts.push(`${seconds} s after ${readingBasis} ${entry} °${row.unit}`);
  if (row.height_mm != null) parts.push(`height ${row.height_mm} mm`);
  if (row.width_mm != null) parts.push(`width ${row.width_mm} mm`);
  if (row.current_a != null) parts.push(`${row.current_a} A`);
  if (row.voltage_v != null) parts.push(`${row.voltage_v} V`);
  if (row.arc_time_s != null) parts.push(`arc ${row.arc_time_s} s`);
  if (row.interpass_held === true) parts.push('plate kept hot between layers');
  return parts.join(', ') || 'no values';
}
async function loadScanTarget(entry) {
  if (!entry.run) { updateScanPage(entry); return; }
  const run = entry.run;
  try {
    const detail = await request('/api/run-logs/detail', {}, {run});
    if (entry.run !== run) return;
    if (!detail.record || typeof detail.revision !== 'string') throw new Error("The server didn't return the run record.");
    entry.detail = detail; entry.replaceRows = {};
    for (const [key, item] of Object.entries(entry.saved)) {
      const existing = (detail.record.layer_log || []).find(saved => saved.layer === item.row.layer &&
        (saved.pass ?? null) === (item.row.pass ?? null));
      item.existing = existing || null;
      item.ours = Boolean(existing?.provenance?.packet === entry.page.serial && existing?.provenance?.page === entry.page.page);
      item.node.replaceChildren(); item.node.hidden = !existing;
      if (!existing) continue;
      item.node.append(element('p', 'help', `Saved in ${run}: ${describeSaved(existing)}${item.ours ? " (from this page's earlier confirmation)" : ''}.`));
      if (!item.ours) {
        const label = element('label', 'check'), box = document.createElement('input'); box.type = 'checkbox';
        box.addEventListener('change', () => { markScanDirty(entry); updateScanPage(entry); });
        connectLabel(label, box, 'scan-replace-row');
        label.append(box, element('span', '', "Replace the saved row with this page's values"));
        box.checked = entry.restoredReplacements?.[key] === JSON.stringify(existing);
        entry.replaceRows[key] = box; item.node.append(label);
      }
    }
  } catch (error) { note(entry.status, error.message, true); }
  finally { updateScanPage(entry); }
}
async function loadScanTargets() {
  const spares = scanState.pages.filter(entry => entry?.select);
  if (spares.length) {
    try {
      const data = await request('/api/run-logs', {}, {status: 'open'});
      for (const entry of spares) {
        for (const run of data.runs || []) {
          const option = element('option', '', `${run.name || run.run} · ${run.run}${runOwner(run) ? ` · Owner: ${runOwner(run)}` : ''}`);
          option.value = run.run; entry.select.append(option);
        }
        entry.select.value = entry.run || '';
      }
    } catch (error) { for (const entry of spares) note(entry.status, error.message, true); }
  }
  for (const entry of scanState.pages) if (entry && entry.run) void loadScanTarget(entry);
}
async function confirmScan(entry) {
  updateScanPage(entry);
  if (!entry.detail || entry.button.disabled) return;
  const values = {};
  for (const [slot, inputs] of Object.entries(entry.inputs)) {
    values[slot] = {};
    for (const [name, input] of Object.entries(inputs)) values[slot][name] = input.value.trim();
  }
  const rows = (entry.page.rows || []).filter(row => scanFilled(entry, row)).length;
  const payload = {id: entry.draft, page: entry.index, run: entry.run, revision: entry.detail.revision, values,
    acknowledged: entry.flagged.filter(name => entry.checks[name].checked), replace: Boolean(entry.replace?.checked),
    replace_rows: Object.entries(entry.replaceRows).filter(([, box]) => box.checked).map(([key]) => key),
    note: entry.note ? entry.note.value.trim() : ''};
  if (!window.confirm(`Save ${rows} row${rows === 1 ? '' : 's'} from page ${entry.page.page} of ${entry.page.serial} to run ${entry.run}?${entry.page.spare && !entry.page.run ? ' This binds the spare packet to that run permanently.' : ''}`)) return;
  scanState.busy = true; updateScanLocks(); note(entry.status, 'Saving…');
  try {
    const body = await request('/api/run-logs/scans/confirm', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(payload)});
    if (body.draft) { renderScan(body.draft, entry.index); status('scan-status', `Saved ${rows} rows to ${entry.run}.`); }
    else {
      $('scan-review').hidden = true; scanState.draft = null; scanState.pages = []; scanState.sections = []; scanState.dirty = false;
      status('scan-status', `Saved ${rows} rows to ${entry.run}. Every page of that scan is in the run, so its draft was removed.`);
    }
  } catch (error) {
    const uncertain = error.saveUncertain || !error.status || (error.status >= 500 && error.status !== 503);
    note(entry.status, uncertain ? `Save not confirmed: ${error.message} Open the run and check before confirming again.` : `Not saved: ${error.message}`, true);
    if (error.status === 409) { entry.detail = null; void loadScanTarget(entry); }
  } finally { scanState.busy = false; updateScanLocks(); void loadScans(); }
}
async function discardScan(id) {
  if (scanState.busy || !SCAN_ID.test(String(id))) return;
  if (!window.confirm('Discard this scan and everything read from it? Pages already confirmed stay in their run.')) return;
  scanState.busy = true; updateScanLocks(); status('scan-status', 'Discarding…');
  try {
    await request('/api/run-logs/scans/discard', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({id})});
    if (scanState.draft?.id === id) {
      $('scan-review').hidden = true; scanState.draft = null; scanState.pages = []; scanState.sections = []; scanState.dirty = false;
    }
    status('scan-status', 'Scan discarded.');
  } catch (error) { status('scan-status', `Not discarded: ${error.message}`, true); }
  finally { scanState.busy = false; updateScanLocks(); void loadScans(); }
}

$('packet-form').addEventListener('submit', async event => {
  event.preventDefault(); const form = event.currentTarget;
  if (!form.reportValidity()) return;
  try { await issuePacket(form); }
  catch (error) { status('packet-status', error.message, true); }
});
field($('packet-form'), 'target').addEventListener('change', () => {
  packetState.targetNotice = ''; packetState.plan = null; announcePacketTarget(); void loadPackets();
});
$('packet-every').addEventListener('change', () => { void loadPackets(); });
$('scan-form').addEventListener('submit', async event => {
  event.preventDefault(); const form = event.currentTarget;
  if (!form.reportValidity()) return;
  try { await uploadScan(form); }
  catch (error) { status('scan-status', error.message, true); }
});
hooks.unsaved = () => packetState.busy || scanState.busy || scanState.dirty;
window.addEventListener('pagehide', () => { if (scanState.timer) window.clearTimeout(scanState.timer); });

async function initialize() {
  try {
    await signIn();
    await loadOpenRuns(); await loadPackets(); await loadScans();
    status('page-status', 'Paper sheet tools are ready.');
    if (window.location.hash === '#print') $('print').scrollIntoView();
    if (window.location.hash === '#scan') $('scan').scrollIntoView();
  } catch (error) { status('page-status', error.message, true); }
}
updatePacketLocks(); updateScanLocks();
void initialize();
'''


def render_paper() -> str:
    return shell.page(
        "paper",
        "Paper sheets",
        "Paper sheets",
        _BODY,
        _SCRIPT,
        intro="Make a paper sheet or review one you've scanned.",
    )
