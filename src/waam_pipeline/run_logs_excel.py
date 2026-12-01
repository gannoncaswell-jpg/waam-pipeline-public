from . import run_logs_shell as shell


_EXCEL_HTML = r'''
<section id="excel-panel" class="card"><h2>Connect Excel</h2>
<p>Import your team's saved run records into Excel over HTTPS. Excel access is read-only and uses a separate password for your account.</p>
<ol class="excel-steps"><li>Create an Excel password below.</li><li>In Excel, choose <strong>Data → Get Data → From Web</strong> and paste a feed URL.</li><li>Choose <strong>Basic</strong> authentication. Enter the Excel username and Excel password shown here, then load the table.</li><li>Repeat for the feeds you need. Use <strong>Refresh All</strong> to bring in saved run entries.</li></ol>
<p id="excel-state" class="help">Checking your Excel connection…</p>
<div class="actions"><button id="excel-create" type="button" disabled>Create Excel password</button><button id="excel-revoke" type="button" class="secondary" disabled>Turn off Excel access</button><button id="excel-refresh" type="button" class="secondary" disabled>Refresh connection status</button></div>
<p id="excel-status" class="status" role="status" aria-live="polite"></p>
<div id="excel-credentials" hidden><label for="excel-username">Excel username<input id="excel-username" type="text" readonly autocomplete="off" spellcheck="false"></label>
<div id="excel-secret" class="secret" hidden><label for="excel-password"><span id="excel-password-label">Excel password</span><input id="excel-password" type="text" readonly autocomplete="off" spellcheck="false" aria-labelledby="excel-password-label" aria-describedby="excel-password-hint"><span id="excel-password-hint" class="hint">shown once</span></label><p class="help">Copy this password into Excel before leaving this page. It can't be displayed again; replacing it stops the old password from working.</p><button id="excel-hide" type="button" class="secondary">Clear password from this page</button></div></div>
<div id="excel-feeds" class="grid two"></div></section>
<section id="workbook-sync" class="card"><h2>Excel workbook sync</h2>
<p>The WAAM Excel workbook pulls your team's runs and pushes new measurements itself. It uses your account email and a workbook sync password. Enter that password only in the workbook, never in Power Query. Every download is a new copy registered to your account.</p>
<div class="actions"><button id="sync-create" type="button" hidden disabled>Create workbook sync password</button><button id="sync-revoke" type="button" class="secondary" hidden disabled>Turn off workbook sync</button></div>
<p id="sync-state" class="help"></p>
<div id="sync-secret" class="secret" hidden><label for="sync-password"><span id="sync-password-label">Workbook sync password</span><input id="sync-password" type="text" readonly autocomplete="off" spellcheck="false" aria-labelledby="sync-password-label" aria-describedby="sync-password-hint"><span id="sync-password-hint" class="hint">shown once</span></label><p class="help">Enter this password in the workbook before leaving this page. It can't be displayed again; replacing it stops the old password from working.</p></div>
<div class="actions"><a id="workbook-download" class="button" download hidden>Download Excel workbook</a><p id="workbook-status" class="status" role="status" aria-live="polite"></p></div></section>
<details id="workbook-copies" class="card" hidden><summary>Workbook copies</summary>
<label for="workbook-retire-reason">Reason for retiring a workbook copy<input id="workbook-retire-reason" maxlength="200" autocomplete="off" placeholder="e.g. laptop replaced"></label>
<div class="table-wrap"><table><thead><tr><th>Copy</th><th>Release</th><th>Issued</th><th>Last sync</th><th>Status</th><th>Action</th></tr></thead><tbody id="workbook-rows"></tbody></table></div></details>
'''


_EXCEL_JS = r'''
const excelState = {access: null, sync: null, busy: false, secretGeneration: 0};
const workbookState = {busy: false, request: 0, release: null, canRetire: new Set()};
const WORKBOOK_ID = /^WB-[A-Z2-7]{26}$/;
const ACCESS_WORDS = {
  feeds: {replace: 'Replace your Excel password? Workbooks using the old password will stop refreshing until their credentials are updated.',
    revoke: 'Turn off Excel access? Workbooks using this password will stop refreshing.', creating: 'Creating your Excel password…',
    revoking: 'Turning off Excel access…', created: 'Excel password created. Copy it below before leaving this page.',
    closed: 'Excel password created after this page was left. Replace it to display a new password.',
    revoked: 'Excel access is off. The previous password no longer works.'},
  sync: {replace: 'Replace your workbook sync password? Workbooks using the old password will stop syncing until it is entered again.',
    revoke: 'Turn off workbook sync? Workbooks using this password will stop syncing.', creating: 'Creating your workbook sync password…',
    revoking: 'Turning off workbook sync…', created: 'Workbook sync password created. Enter it in the workbook before leaving this page.',
    closed: 'Workbook sync password created after this page was left. Replace it to display a new password.',
    revoked: 'Workbook sync is off. The previous sync password no longer works.'},
};

function clearExcelSecret() {
  $('excel-password').value = ''; $('excel-secret').hidden = true;
  $('sync-password').value = ''; $('sync-secret').hidden = true;
  excelState.secretGeneration++;
}
function updateExcelLocks() {
  const blocked = !state.workspace || excelState.busy;
  $('excel-refresh').disabled = blocked;
  $('excel-create').disabled = blocked || !excelState.access;
  $('excel-revoke').disabled = blocked || !excelState.access?.enabled;
  text($('excel-create'), excelState.access?.enabled ? 'Replace Excel password' : 'Create Excel password');
  const release = Boolean(workbookState.release), syncOn = Boolean(excelState.sync?.enabled);
  $('sync-create').hidden = !release;
  $('sync-create').disabled = blocked || !excelState.access || !release;
  $('sync-revoke').hidden = !release && !syncOn;
  $('sync-revoke').disabled = blocked || !excelState.access || !syncOn;
  text($('sync-create'), syncOn ? 'Replace workbook sync password' : 'Create workbook sync password');
  for (const button of document.querySelectorAll('.retire-workbook')) button.disabled = workbookState.busy;
}
function renderSyncAccess(sync, reveal = false, error = '') {
  excelState.sync = sync ? {enabled: Boolean(sync.enabled), created_at: sync.created_at} : null;
  text($('sync-state'), !sync ? (error || "Workbook sync status isn't available.") : sync.enabled ?
    'Workbook sync is on' + (sync.created_at ? ' · Created ' + date(sync.created_at) : '') + '.' :
    'Workbook sync is off. Create a workbook sync password when you are ready to use the workbook.');
  if (sync?.enabled && reveal && typeof sync.password === 'string' && sync.password) {
    $('sync-password').value = sync.password; $('sync-secret').hidden = false;
  }
  updateExcelLocks();
}
function renderExcelAccess(data, reveal = false) {
  clearExcelSecret();
  const links = [];
  for (const [key, label] of [['runs', 'Runs and setup'], ['layers', 'Layer and pass measurements'],
    ['cooling', 'Cooling readings'], ['temperatures', 'Temperature readings']]) {
    if (!data.feeds?.[key]) continue;
    const address = new URL(data.feeds[key], window.location.origin);
    if (address.protocol !== 'https:' || address.origin !== window.location.origin || address.username || address.password) {
      throw new Error('Excel feed URLs must use HTTPS on this WAAM site. Open the public HTTPS site and refresh connection status.');
    }
    links.push({label, address: address.href});
  }
  excelState.access = {enabled: Boolean(data.enabled), created_at: data.created_at,
    username: data.username, feeds: data.feeds};
  $('excel-credentials').hidden = !data.enabled; $('excel-username').value = data.username || '';
  text($('excel-state'), data.feeds_error ? data.feeds_error : data.enabled ?
    'Excel access is on' + (data.created_at ? ' · Created ' + date(data.created_at) : '') + ". Each feed contains your team's runs." :
    'Excel access is off. Create an Excel password when you are ready to connect.');
  const feeds = $('excel-feeds'); feeds.replaceChildren();
  if (data.enabled) for (const item of links) {
    const container = document.createElement('div'); container.className = 'feed-link';
    const link = document.createElement('a'); text(link, item.label); link.href = item.address;
    link.target = '_blank'; link.rel = 'noopener noreferrer';
    const input = document.createElement('input'); input.type = 'text'; input.readOnly = true; input.value = item.address;
    const id = generatedId('excel-feed'); input.id = id; input.setAttribute('id', id);
    input.setAttribute('aria-label', item.label + ' feed URL'); container.append(link, input); feeds.append(container);
  }
  if (data.enabled && reveal && typeof data.password === 'string' && data.password) {
    $('excel-password').value = data.password; $('excel-secret').hidden = false;
  }
  renderSyncAccess(data.sync || null, false, data.sync_error || '');
}
async function loadExcelAccess() {
  if (excelState.busy || !state.workspace) return;
  clearExcelSecret(); excelState.busy = true; updateExcelLocks(); status('excel-status', 'Checking Excel access…');
  try {
    renderExcelAccess(await request('/api/run-logs/excel-access'));
    status('excel-status', 'Connection status loaded.');
  } catch (error) {
    excelState.access = null; excelState.sync = null;
    $('excel-credentials').hidden = true; $('excel-feeds').replaceChildren();
    status('excel-status', error.message, true);
  } finally { excelState.busy = false; updateExcelLocks(); }
}
async function changeExcelAccess(action, kind = 'feeds') {
  if (excelState.busy || !state.workspace || !excelState.access) return;
  if (kind === 'sync' && action === 'create' && !workbookState.release) return;
  const words = ACCESS_WORDS[kind], enabled = kind === 'sync' ? excelState.sync?.enabled : excelState.access.enabled;
  if (action === 'create' && enabled && !window.confirm(words.replace)) return;
  if (action === 'revoke' && !window.confirm(words.revoke)) return;
  clearExcelSecret(); excelState.busy = true; updateExcelLocks();
  const generation = excelState.secretGeneration;
  status('excel-status', action === 'create' ? words.creating : words.revoking);
  try {
    const body = kind === 'sync' ? {action, kind} : {action};
    const data = await request('/api/run-logs/excel-access', {method: 'POST',
      headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)});
    const reveal = action === 'create' && generation === excelState.secretGeneration;
    renderExcelAccess(data, reveal && kind === 'feeds');
    if (kind === 'sync') renderSyncAccess(data.sync || null, reveal, data.sync_error || '');
    status('excel-status', action === 'create' ? reveal ? words.created : words.closed : words.revoked);
  } catch (error) {
    const uncertain = !error.status || error.status >= 500;
    if (uncertain) { excelState.access = null; excelState.sync = null; }
    status('excel-status', uncertain ?
      'Change not confirmed: ' + error.message + ' Refresh connection status before trying again.' : error.message, true);
  } finally { excelState.busy = false; updateExcelLocks(); }
}
function renderWorkbooks(data) {
  const release = /^\d+\.\d+\.\d+$/.test(String(data.release?.version)) ? data.release : null;
  workbookState.release = release; workbookState.canRetire.clear();
  $('workbook-download').hidden = !release;
  if (release) $('workbook-download').href = url('/api/run-logs/workbook').href;
  status('workbook-status', release ?
    'Current workbook release ' + release.version + '. Each download is a new copy registered to your account.' :
    "There's no Excel workbook to download right now.");
  const body = $('workbook-rows'); body.replaceChildren();
  for (const copy of data.copies || []) {
    if (!WORKBOOK_ID.test(String(copy.workbook_id))) continue;
    const action = document.createElement('span');
    if (copy.can_retire === true) {
      workbookState.canRetire.add(copy.workbook_id);
      const button = element('button', 'secondary retire-workbook', 'Retire'); button.type = 'button';
      button.setAttribute('aria-label', 'Retire workbook copy ' + copy.workbook_id);
      button.addEventListener('click', () => { void retireWorkbook(copy.workbook_id); }); action.append(button);
    }
    appendCells(body, ['…' + copy.workbook_id.slice(-6), copy.release, date(copy.issued_at), date(copy.last_sync_at),
      copy.retired_at ? 'retired · ' + (copy.retired_reason || '') : 'active', action]);
  }
  $('workbook-copies').hidden = !body.children.length;
  updateExcelLocks();
}
async function loadWorkbooks() {
  if (!state.workspace) return;
  const token = ++workbookState.request;
  try {
    const data = await request('/api/run-logs/workbooks');
    if (token === workbookState.request) renderWorkbooks(data);
  } catch (error) {
    if (token === workbookState.request) {
      workbookState.release = null; $('workbook-download').hidden = true;
      status('workbook-status', error.message, true); updateExcelLocks();
    }
  }
}
async function retireWorkbook(workbookId) {
  if (workbookState.busy || !state.workspace || !WORKBOOK_ID.test(String(workbookId)) || !workbookState.canRetire.has(workbookId)) return;
  const reason = $('workbook-retire-reason').value.trim();
  if (!reason) { status('workbook-status', 'Enter a reason for retiring, then select Retire again.', true); return; }
  if (!window.confirm('Retire workbook copy …' + workbookId.slice(-6) + "? It can't sync afterwards.")) return;
  workbookState.busy = true; updateExcelLocks();
  try {
    await request('/api/run-logs/workbooks/retire', {method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({workbook_id: workbookId, reason})});
    $('workbook-retire-reason').value = ''; status('workbook-status', 'Workbook copy …' + workbookId.slice(-6) + ' retired.');
  } catch (error) { status('workbook-status', 'Not retired: ' + error.message, true); }
  finally { workbookState.busy = false; updateExcelLocks(); void loadWorkbooks(); }
}

hooks.forbidden = clearExcelSecret;
hooks.unsaved = () => excelState.busy || workbookState.busy;
$('excel-create').addEventListener('click', () => { void changeExcelAccess('create'); });
$('excel-revoke').addEventListener('click', () => { void changeExcelAccess('revoke'); });
$('sync-create').addEventListener('click', () => { void changeExcelAccess('create', 'sync'); });
$('sync-revoke').addEventListener('click', () => { void changeExcelAccess('revoke', 'sync'); });
$('excel-refresh').addEventListener('click', () => { void loadExcelAccess(); void loadWorkbooks(); });
$('workbook-download').addEventListener('click', () => { window.setTimeout(() => { void loadWorkbooks(); }, 2000); });
$('excel-hide').addEventListener('click', clearExcelSecret);
window.addEventListener('pagehide', clearExcelSecret);
updateExcelLocks();

async function initialize() {
  try {
    await signIn(); updateExcelLocks();
    await Promise.all([loadExcelAccess(), loadWorkbooks()]);
    if (window.location.hash === '#workbook-sync') $('workbook-sync').scrollIntoView();
    status('page-status', 'Excel options loaded.');
  } catch (error) { status('page-status', error.message, true); }
}
void initialize();
'''


def render_excel() -> str:
    return shell.page(
        "excel", "Excel", "Excel", _EXCEL_HTML, _EXCEL_JS,
        intro="Refresh saved run records in Excel or download the team's workbook.",
    )
