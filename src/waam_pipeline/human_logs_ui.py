HTML = r'''
<section id="human-sources" class="card" hidden><h2>Sources</h2>
<p id="human-report-status" role="status"></p><div id="human-report-files" class="actions"></div>
<div id="human-report-draft" class="actions"></div>
<p class="help">Contributing runs supply this log's evidence. References are for comparison and do not count in its totals.</p>
<ul id="human-source-list"></ul>
<form id="human-source-form" hidden><fieldset><div class="grid two">
<label for="human-archive">Archive run<select id="human-archive" required></select></label>
<label for="human-role">Use as<select id="human-role"><option value="contributes">Contributing evidence</option><option value="references">Reference only</option></select></label>
<label for="human-source-reason" class="full">Reason for this link or correction<input id="human-source-reason" required maxlength="2000"></label>
</div><button type="submit">Link run</button></fieldset></form>
<form id="human-build-form"><fieldset><div class="grid two">
<label for="human-build">Build for future entries<select id="human-build" required></select></label>
<div><p class="help">Future notes and layer entries use this log. Temperatures used by Auto remain with the archive run, and existing contributions stay where they are.</p><button type="submit">Use this log</button></div>
</div></fieldset></form>
<p id="human-source-status" role="status"></p></section>
'''

JS = r'''
let humanSourceGeneration = 0, humanSourceLogs = [], humanBuilds = [], humanCommand = null;
async function humanCommandSend(path, command) {
  const fingerprint = JSON.stringify([path,command]);
  if (!humanCommand || humanCommand.fingerprint !== fingerprint)
    humanCommand = {fingerprint, command: {...command,operation_id:'op_'+crypto.randomUUID()}};
  const response = await request(path,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(humanCommand.command)});
  humanCommand = null;
  return response;
}
async function loadHumanSources(record) {
  const panel = $('human-sources'); if (!panel) return;
  if (!record?.human_log) { panel.remove(); return; }
  panel.hidden = false;
  const report=record.report, ready=report?.ready, draft=report?.draft;
  text($('human-report-status'), report?.error ? 'Report generation will retry: '+report.error :
    report?.request ? 'A new report is being prepared. The prior published version remains available.' :
    draft ? 'An amendment is ready for review. The last issued report remains current.' :
    record.amendment?.length ? 'Changes are awaiting an amendment. The last issued report remains current.' :
    ready ? `${ready.state==='provisional'?'Provisional':'Issued'} report generated ${ready.generated_at}.` : 'The report is waiting to be prepared.');
  $('human-report-files').replaceChildren();
  if (ready) for (const [file,label] of [['WeldDataLog.pdf','Read PDF'],['WeldDataLog.csv','Download CSV'],['package.zip','Download all evidence']]) {
    const link=element('a','button secondary',label); link.href=url('/api/logs/report',{id:record.log_id,file});
    $('human-report-files').append(link);
  }
  const draftHost=$('human-report-draft'); draftHost.replaceChildren();
  if (draft) {
    for (const [file,label] of [['WeldDataLog.pdf','Review amendment PDF'],['package.zip','Review amendment evidence']]) {
      const link=element('a','button secondary',label); link.href=url('/api/logs/report',{id:record.log_id,file,draft:'1'});
      draftHost.append(link);
    }
  }
  const generation = ++humanSourceGeneration;
  try {
    const [logs,archives,builds] = await Promise.all([
      request('/api/logs'), request('/api/logs/archives'), request('/api/builds')]);
    if (generation !== humanSourceGeneration || record.log_id !== state.detail?.record?.log_id) return;
    humanSourceLogs = logs.logs || []; humanBuilds = builds.records || [];
    const current = humanSourceLogs.find(item=>item.record.id===record.log_id);
    if (draft && current?.can_manage) {
      const issue=element('button','secondary','Issue reviewed amendment'); issue.type='button';
      issue.disabled=Boolean(report.request);
      issue.addEventListener('click',async()=>{
        issue.disabled=true;
        try {
          await humanCommandSend('/api/logs/issue-amendment',{id:record.log_id,expected:current.sha256,generation:draft.fingerprint});
          renderDetail(await request('/api/run-logs/detail',{}, {run:record.run}));
        } catch(error) { status('human-source-status',error.message,true); }
        finally { issue.disabled=Boolean(report.request); }
      }); draftHost.append(issue);
    }
    const list = $('human-source-list'); list.replaceChildren();
    for (const link of current?.record.data.links || []) {
      if (!link.active) continue;
      const archived = archives.archives.find(item=>item.run===link.archive.run);
      const row = element('li','',`${archived?.name || link.archive.run} · ${link.role==='contributes'?'Contributing':'Reference only'}`);
      if (current.can_manage) {
        const remove = element('button','secondary','Remove link'); remove.type='button';
        remove.addEventListener('click',async()=>{
          const reason=$('human-source-reason').value.trim();
          if (!reason) { status('human-source-status','Enter a reason before removing the link.',true); return; }
          remove.disabled=true;
          try {
            await humanCommandSend('/api/logs/unlink',{id:record.log_id,expected:current.sha256,link_id:link.id,reason});
            renderDetail(await request('/api/run-logs/detail',{}, {run:record.run}));
          } catch(error) { status('human-source-status',error.message,true); }
          finally { remove.disabled=false; }
        }); row.append(remove);
      }
      list.append(row);
    }
    if (!list.children.length) list.append(element('li','muted','No runs linked yet.'));
    $('human-source-form').hidden=!current?.can_manage;
    const archiveSelect=$('human-archive'); archiveSelect.replaceChildren();
    for (const item of archives.archives) {
      const option=element('option','',`${item.name || item.run} · ${item.operator}`);
      option.value=JSON.stringify({workspace:item.workspace,run:item.run}); archiveSelect.append(option);
    }
    const buildSelect=$('human-build'); buildSelect.replaceChildren();
    for (const item of humanBuilds) {
      const option=element('option','',item.record.data.name); option.value=item.record.id; buildSelect.append(option);
    }
    $('human-build-form').hidden=!humanBuilds.length;
  } catch(error) { status('human-source-status',error.message,true); }
}
$('human-source-form')?.addEventListener('submit',async event=>{
  event.preventDefault(); const form=event.currentTarget; if (!form.reportValidity() || state.busy) return;
  const current=humanSourceLogs.find(item=>item.record.id===state.detail.record.log_id);
  if (!current) return;
  const archive=JSON.parse($('human-archive').value), role=$('human-role').value, reason=$('human-source-reason').value.trim();
  let previous=null;
  if (role==='contributes') {
    const holder=humanSourceLogs.find(item=>item.record.data.links.some(link=>link.active&&link.role==='contributes'&&
      link.archive.run===archive.run&&link.archive.workspace===archive.workspace));
    if (holder && holder.record.id!==current.record.id) {
      if (!window.confirm(`Move this run's contribution from ${holder.record.data.name} to ${current.record.data.name}? Prior report revisions remain preserved.`)) return;
      previous={ref:{workspace:holder.record.workspace,kind:'log',id:holder.record.id},expected:holder.sha256};
    }
  }
  state.busy=true; form.querySelector('fieldset').disabled=true;
  try {
    await humanCommandSend('/api/logs/link',{id:current.record.id,expected:current.sha256,archive,role,reason,previous});
    renderDetail(await request('/api/run-logs/detail',{}, {run:state.detail.record.run}));
    status('human-source-status','Saved source link.');
  } catch(error) { status('human-source-status',error.message,true); }
  finally { state.busy=false; form.querySelector('fieldset').disabled=false; updateLocks(); }
});
$('human-build-form')?.addEventListener('submit',async event=>{
  event.preventDefault(); const form=event.currentTarget; if (!form.reportValidity() || state.busy) return;
  const build=humanBuilds.find(item=>item.record.id===$('human-build').value); if (!build) return;
  form.querySelector('fieldset').disabled=true;
  try {
    await humanCommandSend('/api/logs/build-target',{build_id:build.record.id,expected:build.sha256,log_id:state.detail.record.log_id});
    status('human-source-status',`Saved. Future notes and layer entries from ${build.record.data.name} use this log.`);
    await loadHumanSources(state.detail.record);
  } catch(error) { status('human-source-status',error.message,true); }
  finally { form.querySelector('fieldset').disabled=false; }
});
'''
