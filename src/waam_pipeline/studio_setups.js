(function(root){
  'use strict';
  const clone=value=>JSON.parse(JSON.stringify(value));
  const stable=value=>JSON.stringify(value,(_key,item)=>item&&typeof item==='object'&&!Array.isArray(item)?
    Object.fromEntries(Object.keys(item).sort().map(key=>[key,item[key]])):item);
  const pin=value=>({workspace:value.record.workspace,kind:'setup',id:value.record.id,
    revision:value.record.revision,sha256:value.sha256});
  const empty=()=>({name:'',status:'draft',cell_profile:'lc50s',fixture_assets:[],controller_snapshot_assets:[],
    measurement_assets:[],inputs:{sub:6.35,wire:1.143,fixture:'1',filler:'er70s6'},registration_inputs:null,pending_text:{}});
  function create(env){
    const get=id=>env.document.getElementById(id);
    let identity=null,epoch=0,busy=false,current=null,rows=[],command=null;
    const uuid=()=>env.uuid?env.uuid():root.crypto.randomUUID();
    const key=()=>identity?'fredSetup:'+JSON.stringify([identity.owner,identity.workspace]):null;
    const allowed=()=>identity&&!env.busy()&&!env.blocked?.();
    const message=text=>{get('setupRecordStatus').textContent=text;};
    function data(){return {...env.capture(),name:get('setupName').value.trim()};}
    function remember(){
      if(!current||!key())return;
      try{
        const value=JSON.stringify({version:1,current,draft:data(),command});
        if(value.length<=131072)env.storage?.setItem(key(),value);
      }catch(_){                                                                     }
    }
    function paint(){
      const disabled=!allowed()||busy;
      for(const id of ['setupNew','setupSave','setupLoad','setupRefresh','setupCheck'])get(id).disabled=disabled;
      get('setupLoad').disabled=disabled||!get('setupList').value;
      get('setupCheck').disabled=disabled||!current?.sha256;
      get('setupResume').disabled=disabled;
      get('setupRevision').textContent=current?.sha256?'Saved revision '+current.record.revision:'Unsaved setup';
    }
    function resetResults(){
      get('setupFit').textContent='Measurement fit: not checked for these edits.';
      get('setupCompatibility').textContent='Part compatibility: check the selected build.';
      get('setupInstallation').textContent='Installation current: unknown. Verify the physical mounting.';
    }
    function changed(){remember();resetResults();paint();}
    function select(value,draft){
      current=clone(value);command=null;
      get('setupName').value=draft.name;
      env.apply(clone(draft));resetResults();remember();paint();
    }
    async function json(path,body){
      const response=await env.request(path,body===undefined?undefined:{method:'POST',
        headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
      const result=await response.json();
      if(!response.ok||!result.ok)throw new Error(result.error||'Setup request failed. Keep your draft and retry.');
      return result;
    }
    async function run(action){
      if(!allowed()||busy)return false;
      const started=epoch;busy=true;paint();
      try{return await action(()=>{if(started!==epoch)throw new Error('Account changed. Reopen the setup in the current account.');});}
      catch(error){if(started===epoch)message(error.message);return false;}
      finally{if(started===epoch){busy=false;paint();}}
    }
    async function refresh(){
      return run(async check=>{
        const result=await json('/api/setups');check();rows=result.records;
        const selected=get('setupList').value;get('setupList').replaceChildren();
        for(const row of rows){
          const option=env.document.createElement('option');option.value=row.record.id;
          option.textContent=row.record.data.name+' · revision '+row.record.revision;
          get('setupList').appendChild(option);
        }
        if(rows.some(row=>row.record.id===selected))get('setupList').value=selected;
        message(rows.length?'Choose a setup, or start a new one.':'No saved setups yet. Start a new setup.');
        return true;
      });
    }
    async function save(){
      return run(async check=>{
        const captured=clone(data());
        if(!captured.name)throw new Error('Enter a setup name.');
        if(!current)current={record:{id:'setup_'+uuid()},sha256:null};
        let payload={kind:'setup',id:current.record.id,expected:current.sha256,data:captured};
        if(command&&stable(command.payload)!==stable(payload)){
          const recovered=await json('/api/records/save',{...command.payload,operation_id:command.operation_id});check();
          current={record:recovered.record,sha256:recovered.sha256};command=null;remember();
          payload={...payload,expected:current.sha256};
        }

        if(!command||stable(command.payload)!==stable(payload))
          command={payload,operation_id:'op_'+uuid()};
        remember();
        const result=await json('/api/records/save',{...command.payload,operation_id:command.operation_id});check();
        current={record:result.record,sha256:result.sha256};command=null;remember();
        message(stable(data())===stable(captured)?'Setup saved. Check measurements when ready.':
          'Setup saved. Your newer edits are still unsaved.');
        env.selected?.(pin(current));return true;
      });
    }
    async function checkMeasurements(){
      return run(async check=>{
        if(!current?.sha256)throw new Error('Save this setup before checking its measurements.');
        const captured=stable(data());
        if(captured!==stable(current.record.data))throw new Error('Save the current edits before checking measurements.');
        const result=await json('/api/setups/check',{id:current.record.id,expected:current.sha256});check();
        if(captured!==stable(data()))throw new Error('Setup changed during checking. Save and check the new edits.');
        const fit=result.measurement_fit;
        get('setupFit').textContent=fit.status==='fit'?
          'Measurement fit: calculated. Maximum residual '+env.format(fit.geometry.max_residual_mm)+'.':
          'Measurement fit: '+fit.status+'. '+(fit.reason||'');
        get('setupCompatibility').textContent='Part compatibility: '+result.part_compatibility.reason;
        get('setupInstallation').textContent='Installation current: '+result.installation_current.reason;
        message('Measurement check complete.');return true;
      });
    }
    function canSwitch(){
      if(current&&(!current.sha256||stable(data())!==stable(current.record.data))){
        message('Save this setup before switching. Incomplete measurements can be saved.');return false;
      }
      return true;
    }
    function fresh(){
      if(!allowed()||busy)return false;
      if(!canSwitch())return false;
      remember();
      select({record:{id:'setup_'+uuid()},sha256:null},empty());
      message('New setup. Enter its name and measurements; incomplete work can be saved.');return true;
    }
    function load(){
      if(!allowed()||busy)return false;
      if(!canSwitch())return false;
      const value=rows.find(row=>row.record.id===get('setupList').value);if(!value)return false;
      remember();select(value,value.record.data);env.selected?.(pin(value));
      message('Setup loaded as draft. Save changes as a new revision; existing builds retain their pinned revision.');return true;
    }
    function resume(){
      if(!allowed()||busy)return false;
      try{
        const text=env.storage?.getItem(key());
        if(!text||text.length>131072)throw new Error('No retained setup draft for this account.');
        const saved=JSON.parse(text);
        if(saved.version!==1||typeof saved.draft?.name!=='string'||!saved.current?.record?.id)
          throw new Error('The retained setup draft cannot be read.');
        select(saved.current,saved.draft);command=saved.command||null;remember();
        message('Retained setup draft restored. Save to detect any changes made in another tab.');return true;
      }catch(error){message(error.message);return false;}
    }
    async function setIdentity(value){
      const previous=identity;remember();
      epoch++;busy=false;current=null;command=null;rows=[];identity=null;
      const started=epoch;
      get('setupList').replaceChildren();
      if(value.ok&&!value.guest&&value.workspace)
        identity={owner:value.email||'workspace:'+value.workspace,workspace:value.workspace};
      if(previous&&stable(previous)!==stable(identity)){
        get('setupName').value='';env.apply(empty());resetResults();
      }
      message(identity?'Loading setups…':'Sign in to save or load setups.');paint();
      if(identity)await refresh();
      if(started!==epoch)return;
      if(identity&&!previous&&env.initial){
        current=clone(env.initial);get('setupName').value=current.record.data.name;
        resetResults();paint();
      }
    }
    get('setupSave').onclick=save;get('setupCheck').onclick=checkMeasurements;
    get('setupNew').onclick=fresh;get('setupLoad').onclick=load;
    get('setupRefresh').onclick=refresh;get('setupResume').onclick=resume;
    get('setupList').addEventListener('change',paint);
    get('setupName').addEventListener('input',changed);
    paint();resetResults();
    return {setIdentity,save,refresh,load,fresh,resume,changed,paint,checkMeasurements,
      selected:()=>current?.sha256?pin(current):null,
      retainedData:()=>current?.record?.data||null};
  }
  const api={create};
  if(typeof module==='object'&&module.exports)module.exports=api;
  root.WaamSetups=api;
})(typeof window==='undefined'?globalThis:window);
