from . import run_logs_shell as shell
from .run_logs_drafts import render_drafts
from .run_logs_excel import render_excel
from .run_logs_paper import render_paper
from .run_logs_record import render_record
from .run_logs_runs import render_run, render_runs
from .run_logs_start import render_finish, render_start


_HOME_HTML = r'''
<section id="open-run-card" class="card" hidden>
<h2>Your open run</h2>
<p id="open-run-name" class="run-title"></p>
<div class="actions"><a id="record-layer" class="button big"></a><a id="see-run" class="quiet">See the run</a></div>
</section>
<section id="no-open-run" class="card" hidden>
<h2>You don't have an open run.</h2>
<a class="button big" href="/run-logs/start">Start a run</a>
</section>
<div id="home-pin-note" class="actions" hidden><p id="home-pin-text" class="muted"></p><button id="home-unpin" type="button" class="secondary" hidden>Unpin</button></div>
<nav class="tiles" aria-label="Run log tasks">
<a id="drafts-tile" class="tile" href="/run-logs/drafts"><strong id="drafts-tile-title">Unfiled work</strong><span>Older exports and cell recordings without a run. Saved builds keep their own run.</span></a>
<a class="tile" href="/run-logs/start"><strong>Start a run</strong><span>Set up a new part and plate.</span></a>
<a class="tile" href="/run-logs/runs"><strong>Find a run</strong><span>Open a saved run or see what your team recorded.</span></a>
<a class="tile" href="/run-logs/paper"><strong>Paper sheets</strong><span>Print a run sheet or scan one back in.</span></a>
<a class="tile" href="/run-logs/excel"><strong>Excel</strong><span>Connect Excel to your team's run records.</span></a>
</nav>
'''

_HOME_JS = r'''
const oldPanel = {
  '#scan-panel': '/run-logs/paper#scan',
  '#packet-panel': '/run-logs/paper#print',
  '#workbook-sync': '/run-logs/excel#workbook-sync',
}[window.location.hash];
const oldRun = pageParam('run');
let homePinned = null;

function showNoOpenRun() {
  $('open-run-card').hidden = true;
  $('no-open-run').hidden = false;
  status('page-status', 'Choose what you want to do.');
}
async function showOpenRun() {
  const run = await myOpenRun();
  if (!run) { showNoOpenRun(); return; }
  const detail = await request('/api/run-logs/detail', {}, {run: run.run});
  const record = detail.record || run;
  if (!isMine(record) || record.status !== 'open') { showNoOpenRun(); return; }
  state.detail = detail;
  const layer = nextLayer(record);
  text($('open-run-name'), runName(record));
  text($('record-layer'), `Record layer ${layer}`);
  $('record-layer').href = pageHref('/run-logs/record', {run: record.run});
  $('see-run').href = pageHref('/run-logs/run', {run: record.run});
  $('no-open-run').hidden = true;
  $('open-run-card').hidden = false;
  status('page-status', 'Your run is ready.');
}
async function showDraftCount() {
  try {
    const data = await request('/api/run-logs/drafts', {}, {summary: '1'});
    if (Number.isInteger(data.count)) text($('drafts-tile-title'), `Unfiled work (${data.count})`);
  } catch {                                      }
}
async function showPinned() {
  $('home-pin-note').hidden = true; $('home-unpin').hidden = true;
  try {
    const data = await request('/api/run-logs/pinned'); homePinned = data.pinned || null;
    if (!homePinned) return;
    text($('home-pin-text'), `Your exports file into ${homePinned.name || homePinned.run} (pinned).`);
    $('home-unpin').setAttribute('aria-label', `Unpin run ${homePinned.run}`);
    $('home-unpin').hidden = false; $('home-pin-note').hidden = false;
  } catch { homePinned = null; }
}
$('home-unpin').addEventListener('click', async () => {
  if (!homePinned || $('home-unpin').disabled) return;
  const run = homePinned.run; $('home-unpin').disabled = true;
  try {
    await request('/api/run-logs/unpin', {method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({run})});
    await showPinned(); status('page-status', 'This run is no longer pinned.');
  } catch (error) { status('page-status', error.message, true); }
  finally { $('home-unpin').disabled = false; }
});
async function initialize() {
  try {
    await signIn();
  } catch (error) {
    status('page-status', error.message, true);
    return;
  }
  try { await showOpenRun(); }
  catch (error) { status('page-status', error.message, true); }
  await showDraftCount();
  await showPinned();
}

if (oldPanel) {
  const [path, fragment] = oldPanel.split('#');
  window.location.replace(pageHref(path, path === '/run-logs/paper' ? {run: oldRun} : {}) + '#' + fragment);
}
else if (oldRun) window.location.replace(pageHref('/run-logs/run', {run: oldRun}));
else void initialize();
'''


def _render_home() -> str:
    return shell.page(
        "home", "Home", "Run logs", _HOME_HTML, _HOME_JS,
        intro="Record a layer or choose another run-log task.",
    )


PAGES = {
    "home": _render_home,
    "start": render_start,
    "finish": render_finish,
    "record": render_record,
    "runs": render_runs,
    "run": render_run,
    "paper": render_paper,
    "excel": render_excel,
    "drafts": render_drafts,
}

PATHS = {
    "/run-logs": "home",
    "/run-logs/start": "start",
    "/run-logs/finish": "finish",
    "/run-logs/record": "record",
    "/run-logs/runs": "runs",
    "/run-logs/run": "run",
    "/run-logs/paper": "paper",
    "/run-logs/excel": "excel",
    "/run-logs/drafts": "drafts",
}


def page_for_path(path: str) -> str | None:

    return PATHS.get(path)


def render_run_logs(page: str = "home") -> str:

    try:
        renderer = PAGES[page]
    except KeyError as exc:
        raise ValueError(f"Unknown run-log page: {page}") from exc
    return renderer()
