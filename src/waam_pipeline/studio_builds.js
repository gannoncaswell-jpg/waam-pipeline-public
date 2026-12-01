(function(root){
  'use strict';
  const clone=value=>JSON.parse(JSON.stringify(value));
  const stable=value=>JSON.stringify(value,(_key,item)=>item&&typeof item==='object'&&!Array.isArray(item)?
    Object.fromEntries(Object.keys(item).sort().map(key=>[key,item[key]])):item);
  const fingerprint=value=>{const copy=clone(value);if(copy.draft?.editor)delete copy.draft.editor.base;return stable(copy);};
  function createExitGuard(env){
    let final=false,autoFinal=false,open=true;
    const text='This build has reached its final export, but its run is still open. Leaving it open may interfere with other runs. Finish it when recording is complete.';
    const pending=()=>(final||autoFinal)&&open;
    function paint(){if(env.warning){env.warning.hidden=!pending();env.warning.textContent=pending()?text:'';}}
    env.window?.addEventListener('beforeunload',event=>{
      if(!pending())return;
      event.preventDefault();event.returnValue='';
    });
    return {
      finalExport:(value,{filed=false}={})=>{final=value===true;if(final&&filed)open=true;paint();},
      run:(value,known)=>{if(known){open=!!value;autoFinal=!!value?.cycles?.some(item=>item.last_cycle);}paint();},
      canLeave:()=>!pending()||env.confirm(text+' Leave this build open and continue?'),pending
    };
  }
  function create(env){
    const get=id=>env.document.getElementById(id),uuid=()=>env.uuid?env.uuid():root.crypto.randomUUID();
    let identity=null,epoch=0,busy=false,current=env.initial?clone(env.initial):null,command=null,rows=[],access='unknown',listError='',listed=false,failure=null;
    const scope=env.initial?.record.id||'new';
    const key=()=>identity?'fredBuild:'+JSON.stringify([identity.owner,identity.workspace,scope]):null;
    const allowed=()=>identity&&!busy&&!env.busy()&&!env.blocked?.();
    const closed=()=>['closed','archived'].includes(current?.record.data.status);
    const message=(value,error=false,idle=false)=>{get('buildRecordStatus').textContent=value;if(!idle)env.feedback?.(value,error);};
    function snapshot(){return clone(env.capture());}
    function remember(){
      if(!key())return;
      try{
        const value=JSON.stringify({version:1,current,command,draft:snapshot(),name:get('buildRecordName').value});
        if(value.length<=2097152)env.storage?.setItem(key(),value);
      }catch(_){                                                                 }
    }
    const changed=()=>{try{env.changed?.();}catch(_){                                }};
    function paint(){
      for(const id of ['buildRecordSave','buildRecordOpen','buildRecordRefresh','buildRecordResume','buildRecordCheck'])
        get(id).disabled=!allowed();
      get('buildRecordOpen').disabled=!allowed()||!get('buildRecordList').value;
      get('buildRecordCheck').disabled=!allowed()||!current?.sha256;
      for(const id of ['buildRecordSave','buildRecordCheck','buildRecordResume'])
        if(closed())get(id).disabled=true;
      if(get('buildRecordCopy'))get('buildRecordCopy').disabled=!allowed()||!current;

      const copyFold=get('buildCopyPanel');
      if(copyFold&&current&&(closed()||command?.path==='/api/builds/copy'))copyFold.open=true;
      if(get('buildSheetAdd'))get('buildSheetAdd').disabled=!allowed()||!current||closed()||!!current.record.data.active_log_ref;
      if(get('buildSheetRefresh'))get('buildSheetRefresh').disabled=!allowed()||!current?.record.data.active_log_ref;
      get('buildRecordName').disabled=!!current;
      get('buildRecordRevision').textContent=closed()?'Closed setup · measurements and saved files remain available':
        current?.sha256?'Saved revision '+current.record.revision:'New independent build';
      changed();
    }
    async function json(path,body){
      const response=await env.request(path,body===undefined?undefined:{method:'POST',
        headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
      const result=await response.json();
      if(!response.ok||!result.ok){
        const error=new Error(result.error||'Build request failed. Keep your draft and retry.');error.status=response.status;
        error.registrationOk=result.registration_ok===true;throw error;
      }
      return result;
    }
    async function execute(guard){
      try{const result=await json(command.path,command.body);guard();return result;}
      catch(error){
        guard();


        if(command.path==='/api/builds/check'&&error.status===400){command=null;remember();}




        if(['/api/builds/create','/api/builds/save','/api/builds/copy','/api/builds/sheet'].includes(command?.path)&&
            [400,404,409,507].includes(error.status)){
          command=null;remember();
          if(error.status===409)error.message+=' Open the latest saved build to reconcile it. Your retained draft is kept.';
        }
        throw error;
      }
    }

    function paintList(){
      const list=get('buildRecordList'),selected=list.value;list.replaceChildren();
      for(const row of rows){
        const option=env.document.createElement('option');option.value=row.record.id;
        option.textContent=row.record.data.name+' \u00b7 revision '+row.record.revision;
        list.appendChild(option);
      }

      const keep=rows.some(row=>row.record.id===selected)?selected:current?.record.id;
      if(rows.some(row=>row.record.id===keep))list.value=keep;
    }
    function adopt(result){
      current={record:result.record,sha256:result.sha256};command=null;remember();
      const at=rows.findIndex(row=>row.record.id===result.record.id);
      const row={record:clone(result.record),sha256:result.sha256};
      if(at>=0){rows[at]=row;paintList();}
      else if(listed){rows.push(row);paintList();}
      env.saved?.(clone(current));
    }
    const refusal=()=>env.blocked?.()||(busy||env.busy()?'Wait for the current build request to finish.':
      'Sign in to the build account to save or check it.');
    async function run(action,checking=false){
      if(!allowed()){message(refusal(),true);return false;}
      busy=true;failure=null;const started=epoch;paint();
      let workbenchStarted=false;
      const guard=()=>{if(started!==epoch)throw new Error('Account changed. Reopen this build in its account.');};
      try{
        if(checking){
          const error=env.checkError?.();if(error)throw new Error(error);
          if(env.beginCheck){
            if(!env.beginCheck())throw new Error('Wait for the current workbench request to finish.');
            workbenchStarted=true;
          }
        }
        return await action(guard);
      }
      catch(error){
        if(started===epoch){message(error.message,true);failure={message:error.message,registrationOk:error.registrationOk===true};}
        return false;
      }
      finally{
        if(started===epoch)busy=false;
        if(workbenchStarted)env.endCheck();
        paint();
      }
    }
    async function pending(guard){
      if(!command)return;
      if(command.path==='/api/builds/copy')throw new Error('Retry Copy settings to finish opening the new build.');
      const result=await execute(guard);adopt(result);
    }
    async function saveDraft(guard){
      if(closed())throw new Error('This build is closed. Copy settings to a new build.');
      const captured=snapshot(),file=env.file?.();


      await pending(guard);guard();
      if(!current){
        const name=get('buildRecordName').value.trim();
        if(!name)throw new Error('Enter a build name.');
        command={path:'/api/builds/create',body:{id:'build_'+uuid(),operation_id:'op_'+uuid(),name}};
        remember();await pending(guard);
      }
      const prepared=await env.prepare(clone(current),clone(captured),file,guard);guard();
      command={path:'/api/builds/save',body:{id:current.record.id,expected:current.sha256,
        operation_id:'op_'+uuid(),...prepared}};
      remember();await pending(guard);
      const unchanged=fingerprint(snapshot())===fingerprint(captured)&&env.file?.()===file;
      if(unchanged)env.sourceSaved?.(clone(current));
      message(unchanged?'Build saved. Check these inputs before making a program.':'Build saved. Your newer edits are still unsaved.');
      return unchanged;
    }
    async function save(){return run(async guard=>{await saveDraft(guard);return true;});}


    async function plate(){
      if(!current?.sha256)throw new Error('Save this build before registering its plate.');
      return await json('/api/builds/plate',{id:current.record.id,expected:current.sha256});
    }
    async function check(options={}){
      return run(async guard=>{
        if(!await saveDraft(guard))throw new Error('Inputs changed while saving. Save and check the newer edits.');
        if(options.correct===true){
          const before=fingerprint(snapshot());
          const proposed=await json('/api/builds/correct',{id:current.record.id,expected:current.sha256});guard();
          if(fingerprint(snapshot())!==before)throw new Error('Inputs changed during placement search. Your edits are retained.');
          env.corrected(proposed);remember();
          if(!await saveDraft(guard))throw new Error('Inputs changed while saving the placement. Check your newer edits.');
        }


        await json('/api/builds/fit',{id:current.record.id,expected:current.sha256});guard();
        const captured=fingerprint(snapshot());
        command={path:'/api/builds/check',body:{id:current.record.id,expected:current.sha256,operation_id:'op_'+uuid()}};
        remember();
        const result=await execute(guard);adopt(result);
        const unchanged=()=>{
          guard();
          if(fingerprint(snapshot())!==captured)throw new Error('Inputs changed during checking. Your edits are retained; check them again.');
        };
        unchanged();await env.checked(result,unchanged);guard();
        message('Build checked. Confirm placement, then review clearance.');return true;
      },true);
    }



    async function replay(){
      return run(async guard=>{
        if(!current?.sha256)throw new Error('This build has no checked version yet.');
        const result=await json('/api/builds/replay',{id:current.record.id,expected:current.sha256});guard();
        adopt(result);await env.checked(result,guard);guard();
        message('Opened the last checked version.');return true;
      },true);
    }

    async function revert(){
      return run(async guard=>{
        if(!current?.sha256)throw new Error('This build has no checked version yet.');
        const result=await json('/api/builds/revert',{operation_id:'op_'+uuid(),id:current.record.id,expected:current.sha256});guard();


        adopt(result);env.discard?.();env.open(result.record.id);return true;
      });
    }
    async function refresh(){

      if(!allowed()){if(identity){listError=refusal();listed=false;}message(refusal(),true);paint();return false;}
      return listRows();
    }
    async function listRows(){return run(async guard=>{
      let result;
      try{result=await json('/api/builds');guard();}
      catch(error){if(!/Account changed/.test(error.message)){listError=error.message;listed=true;}throw error;}
      rows=result.records;listError='';listed=true;paintList();
      return true;
    });}
    function open(){
      if(!allowed())return false;
      const row=rows.find(item=>item.record.id===get('buildRecordList').value);if(!row)return false;
      remember();env.open(row.record.id);return true;
    }


    function openId(id){
      if(!rows.some(item=>item.record.id===id))return false;
      get('buildRecordList').value=id;paint();return open();
    }


    async function newBuild(name){return run(async guard=>{
      const clean=String(name||'').trim();if(!clean)throw new Error('Enter a build name.');

      if(!command?.home){
        await pending(guard);guard();
        command={home:true,path:'/api/builds/create',body:{id:'build_'+uuid(),operation_id:'op_'+uuid(),name:clean}};
        remember();
      }
      const result=await execute(guard);command=null;remember();
      rows=rows.concat([result]);message('Build created.');env.open(result.record.id);return result.record.id;
    });}
    async function copySettings(){return run(async guard=>{
      if(!current)throw new Error('Open a saved build first.');
      const name=get('buildCopyName').value.trim();
      if(!name&&!command)throw new Error('Enter the new build name.');
      if(command&&command.path!=='/api/builds/copy')
        throw new Error('Finish the pending save before copying settings.');
      if(!command){
        command={path:'/api/builds/copy',body:{id:'build_'+uuid(),operation_id:'op_'+uuid(),
          source_id:current.record.id,expected:current.sha256,name}};remember();
      }
      const result=await execute(guard);command=null;remember();
      message('Settings copied. Review the setup and check the new build.');env.open(result.record.id);return true;
    });}
    async function sheetStatus(guard){
      const ref=current?.record.data.active_log_ref;
      if(!get('buildSheetStatus')||!ref)return;
      const result=await json('/api/logs/detail?id='+encodeURIComponent(ref.id));guard();
      const data=result.record.data,sheet=data.build_sheet,report=data.report;
      const suffix='?ws='+encodeURIComponent(identity.workspace);
      const link=(id,url)=>{const node=get(id);node.hidden=!url;if(url)node.href=url;else node.removeAttribute('href');};
      link('buildSheetRecord','/run-logs/run'+suffix+'&run='+encodeURIComponent(ref.id));
      link('buildSheetPaper',sheet?.packet?'/api/run-logs/packets/pdf'+suffix+'&serial='+encodeURIComponent(sheet.packet):null);
      link('buildSheetFilled',report?.ready?'/api/logs/report'+suffix+'&id='+encodeURIComponent(ref.id)+'&file=WeldDataLog.pdf':null);
      if(sheet){get('buildSheetLayers').value=String(sheet.layers);get('buildSheetUnits').value=sheet.units;}
      get('buildSheetStatus').textContent=report?.error?'Sheet preparation will retry: '+report.error:
        report?.request?'Updating the filled sheet. The prior version remains available.':
        report?.ready?'Filled sheet updated '+report.ready.generated_at+'. Missing readings stay blank.':
        'Preparing your sheet in the background. Refresh shortly; exports can continue.';
    }
    async function refreshSheet(){return run(async guard=>{await sheetStatus(guard);return true;});}
    async function addSheet(){return run(async guard=>{
      if(!current||closed())throw new Error('Save an open build before adding its sheet.');
      if(command&&command.path!=='/api/builds/sheet')throw new Error('Finish the pending save before adding a sheet.');
      if(!command){
        command={path:'/api/builds/sheet',body:{id:current.record.id,expected:current.sha256,
          operation_id:'op_'+uuid(),layers:Number(get('buildSheetLayers').value),units:get('buildSheetUnits').value}};
        remember();
      }
      adopt(await execute(guard));
      await sheetStatus(guard);
      message('Sheet requested. Save and check before making the next program.');return true;
    });}
    async function reloadCurrent(){
      if(!current)return;
      const started=epoch,id=current.record.id;
      try{
        const result=await json('/api/builds/detail?id='+encodeURIComponent(id));
        if(epoch===started&&current?.record.id===id){adopt(result);paint();}
      }catch(error){if(epoch===started)message('Reload the build to see its current state: '+error.message,true);}
    }
    function resume(){
      if(!allowed()||closed())return false;
      try{
        const raw=env.storage?.getItem(key());if(!raw||raw.length>2097152)throw new Error('No retained draft for this build and account.');
        const value=JSON.parse(raw);
        if(value.version!==1||!value.draft||typeof value.name!=='string'||
            (scope!=='new'&&value.current?.record.id!==scope))throw new Error('The retained build draft cannot be read.');
        env.restore(value.draft);current=value.current;command=value.command;get('buildRecordName').value=value.name;
        message('Retained draft restored. Save to detect changes made in another tab.');paint();return true;
      }catch(error){message(error.message);return false;}
    }
    async function setIdentity(value){
      const previous=identity;remember();epoch++;busy=false;identity=null;command=null;rows=[];
      if(value.ok&&!value.guest&&value.workspace)identity={owner:value.email||'workspace:'+value.workspace,workspace:value.workspace};
      if(env.owner&&identity?.owner!==env.owner)identity=null;
      if(identity&&current){
        try{
          const raw=env.storage?.getItem(key());
          const retained=raw&&raw.length<=2097152?JSON.parse(raw).command:null;
          if(retained?.path==='/api/builds/copy'&&retained.body?.source_id===current.record.id){
            command=retained;
            if(get('buildCopyName'))get('buildCopyName').value=retained.body.name;
          }
        }catch(_){                                                               }
      }
      access=identity?'ok':value.guest?'guest':'unavailable';listError='';listed=false;
      if(previous&&stable(previous)!==stable(identity)){current=null;env.lock?.('Account changed. Reopen the build in its account.');}
      get('buildRecordList').replaceChildren();paint();
      message(identity?'Save incomplete work here, then check when ready.':'Sign in to the build account to save or check it.',false,true);
      for(const id of ['buildSheetPaper','buildSheetFilled','buildSheetRecord'])if(get(id)){
        get(id).hidden=true;get(id).removeAttribute('href');
      }
      if(identity){await refresh();if(get('buildSheetStatus')&&current?.record.data.active_log_ref)await refreshSheet();}
    }
    get('buildRecordName').value=current?.record.data.name||'';
    get('buildRecordSave').onclick=save;get('buildRecordCheck').onclick=()=>check();
    if(get('buildRecordCopy'))get('buildRecordCopy').onclick=copySettings;
    if(get('buildSheetAdd'))get('buildSheetAdd').onclick=addSheet;
    if(get('buildSheetRefresh'))get('buildSheetRefresh').onclick=refreshSheet;
    get('buildRecordOpen').onclick=open;get('buildRecordRefresh').onclick=refresh;get('buildRecordResume').onclick=resume;
    get('buildRecordList').addEventListener('change',paint);
    get('buildRecordName').addEventListener('input',remember);paint();
    const state=()=>({ready:allowed(),identity:identity?clone(identity):null,access,listError,listed,busy:busy||!!env.busy(),rows:clone(rows),current:current?clone(current):null});
    return {setIdentity,save,plate,check,refresh,open,openId,newBuild,copySettings,addSheet,refreshSheet,reloadCurrent,resume,remember,paint,state,
      current:()=>current?clone(current):null,replay,revert,

      account:()=>!!identity,

      saving:()=>busy,

      failure:()=>failure?{...failure}:null};
  }
  const api={create,createExitGuard};if(typeof module==='object'&&module.exports)module.exports=api;root.WaamBuilds=api;
})(typeof window==='undefined'?globalThis:window);
