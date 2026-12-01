(function(root){
  'use strict';
  const clone=value=>JSON.parse(JSON.stringify(value));
  const stable=value=>JSON.stringify(value,(_key,item)=>item&&typeof item==='object'&&!Array.isArray(item)?
    Object.fromEntries(Object.keys(item).sort().map(key=>[key,item[key]])):item);
  function create(env){
    const get=id=>env.document.getElementById(id),uuid=()=>env.uuid?env.uuid():root.crypto.randomUUID();
    let identity=null,epoch=0,busy=false,command=null,rows=[];
    const buildId=env.build().id;
    const key=()=>identity?'fredProgram:'+JSON.stringify([identity.owner,identity.workspace,buildId]):null;
    const message=(text,error=false)=>{get('programRecordStatus').textContent=text;env.feedback?.(text,error);};
    function remember(){
      if(!key())return;
      try{if(command)env.storage?.setItem(key(),JSON.stringify(command));else env.storage?.removeItem(key());}
      catch(_){                                                          }
    }
    function paint(){
      const disabled=!identity||busy||env.busy();
      for(const id of ['programRecordRefresh','programRecordDownload','programRecordRecover','programRecordNew'])get(id).disabled=disabled;
      get('programRecordDownload').disabled=disabled||!rows.some(row=>row.record.id===get('programRecordList').value&&row.record.data.state==='filed');
      get('programRecordRecover').disabled=disabled||(!command&&!get('programRecordList').value);
    }
    async function json(path,body){
      const response=await env.request(path,body===undefined?undefined:{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
      const value=await response.json();
      if(!response.ok||!value.ok){
        const error=new Error(value.error||'Program could not be retrieved. Keep this page and retry.');
        error.status=response.status;error.reason=value.reason;throw error;
      }
      return value;
    }
    async function run(action,{duringExport=false}={}){
      if(!identity||busy||(!duringExport&&env.busy()))return false;
      const started=epoch;busy=true;paint();
      const guard=()=>{if(started!==epoch)throw new Error('Account changed. Reopen the program in its account.');};
      try{return await action(guard);}
      catch(error){if(started===epoch)message(error.message,true);return false;}
      finally{if(started===epoch){busy=false;paint();}}
    }
    function list(records){
      rows=records;const selected=get('programRecordList').value;get('programRecordList').replaceChildren();
      env.finalExports?.(rows.some(row=>row.record.data.filing?.final_export===true));
      if(!rows.length){
        const none=env.document.createElement('option');none.value='';none.disabled=true;none.selected=true;none.textContent='No programs yet';
        get('programRecordList').appendChild(none);
      }
      get('programRecordEmpty').hidden=rows.length>0;
      for(const row of rows){
        const option=env.document.createElement('option'),data=row.record.data;option.value=row.record.id;
        const state={reserved:'unfinished',materialized:'filing interrupted',filed:'filed'}[data.state]||'unavailable';
        const extension={'GCODE':'.gcode','ROS2-JOB':'.ros2.json'}[data.request.kind]||'.JBI';
        option.textContent=(data.request.intent?.query?.name||data.request.detail)+extension+' · build revision '+data.build_ref.revision+' · '+state;
        get('programRecordList').appendChild(option);
      }
      if(rows.some(row=>row.record.id===selected))get('programRecordList').value=selected;
      paint();
    }
    async function refresh(){return run(async guard=>{
      const value=await json('/api/programs?build_id='+encodeURIComponent(buildId));guard();list(value.records);return true;
    });}
    async function downloadRecord(value,guard){
      const response=await env.request('/api/programs/download?id='+encodeURIComponent(value.record.id));guard();
      if(!response.ok){const error=await response.json();guard();throw new Error(error.error||'Program download failed.');}
      const job=response.headers.get('X-Waam-Job');
      if(!/^[A-Z0-9][A-Z0-9_-]{0,31}$/.test(job||''))throw new Error('The filed program has no verified controller name.');
      const body=await response.blob();guard();
      const extension=response.headers.get('X-Waam-Extension')||'.JBI';
      if(!['.JBI','.gcode','.ros2.json'].includes(extension))throw new Error('Unknown filed program format.');
      await env.download(body,job+extension);guard();
      const data=value.record.data;
      message('Downloaded the filed '+job+extension+'. Program '+data.token+
        '. This is the saved file; review its build revision before use.');
      if(extension==='.JBI')env.exported?.(response.headers.get('X-Waam-Run'),job,
        {emit:['WELD-JOB','CYCLE-JOB'].includes(data.request.kind)});
      env.filed?.(value);return true;
    }


    async function file(path,query,guard,quiet){
      const build=env.build();
      if(build.id!==buildId||!build.expected||!Number.isInteger(build.generation)||build.generation<1)
        throw new Error('Save and check this build before making a program.');
      const intent={build_id:build.id,expected:build.expected,generation:build.generation,setup_ref:build.setup_ref,query,path};
      if(command){
        const {id:_id,operation_id:_op,...previous}=command;
        if(stable(intent)!==stable({path:'/api/programs/emit',...previous}))
          throw new Error('A previous program is unfinished. Recover it, or choose New program before changing its inputs.');
      }else{
        command={id:'artifact_'+uuid(),operation_id:'op_'+uuid(),...clone(intent)};remember();
      }
      const {path:_path,...body}=command;
      let value;
      try{value=await json(path,body);}
      catch(error){


        if(path==='/api/programs/cycle'&&error.status>=400&&error.status<500){command=null;remember();}
        throw error;
      }
      guard();
      if(value.record.data.filing?.final_export)env.finalExports?.(true,{filed:true});



      if(quiet)env.filed?.(value);else await downloadRecord(value,guard);
      command=null;remember();
      list(rows.filter(row=>row.record.id!==value.record.id).concat([value]));
      return value;
    }
    async function make(query,format='emit'){return run(async guard=>{
      if(!['emit','gcode','ros2'].includes(format))throw new Error('Unknown program format.');
      if(get('buildFinalExport')?.checked)query={...query,final_export:'1'};
      await file('/api/programs/'+format,query,guard);return true;
    },{duringExport:true});}
    async function makeSupport(query,format){
      let failure=null;
      const value=await run(async guard=>{
        if(!['sense','layer-touch','reindex-touch','reindex'].includes(format))throw new Error('Unknown support program format.');
        try{return await file('/api/programs/'+format,query,guard);}catch(error){failure=error;throw error;}
      },{duringExport:true});
      if(!value)throw failure||new Error('Support program could not be filed.');
      return value.support;
    }
    async function layerPlan(query){
      const build=env.build();
      return json('/api/builds/layer-plan',{id:build.id,expected:build.expected,generation:build.generation,
        layer:query.layer,spacing:query.spacing});
    }


    async function makeCycle(query,options){
      let failure=null;
      const value=await run(async guard=>{
        try{return await file('/api/programs/cycle',query,guard,options?.quiet===true);}catch(error){failure=error;throw error;}
      },{duringExport:true});
      if(failure)throw failure;
      if(!value)throw new Error('Wait for the current program request to finish, then export again.');
      return {...value.cycle,filename:value.record.data.filing.filename,token:value.record.data.token};
    }


    async function makeMaster(query){
      let failure=null;
      const value=await run(async guard=>{
        try{return await file('/api/programs/stage2-master',query,guard,true);}catch(error){failure=error;throw error;}
      },{duringExport:true});
      if(failure)throw failure;
      if(!value)throw new Error('Wait for the current program request to finish, then try again.');
      return {filename:value.record.data.filing.filename,run:value.record.data.run_ref.id};
    }
    async function recover(){return run(async guard=>{
      const id=command?.id||get('programRecordList').value;
      if(!id)throw new Error('Choose a saved program to recover.');
      const value=await json('/api/programs/recover',{id});guard();
      if(value.record.data.filing?.final_export)env.finalExports?.(true,{filed:true});
      await downloadRecord(value,guard);if(command?.id===id){command=null;remember();}
      list(rows.filter(row=>row.record.id!==id).concat([value]));return true;
    });}
    async function download(){return run(async guard=>{
      const selected=rows.find(row=>row.record.id===get('programRecordList').value);
      if(!selected||selected.record.data.state!=='filed')throw new Error('Choose a filed program.');
      return downloadRecord(selected,guard);
    });}
    function fresh(){
      if(!identity||busy||env.busy())return false;
      command=null;remember();message('The next export will create a separate program. Earlier programs remain in the list.');paint();return true;
    }
    async function setIdentity(value){
      epoch++;busy=false;identity=null;command=null;rows=[];get('programRecordList').replaceChildren();get('programRecordEmpty').hidden=true;
      const owner=value.email||'workspace:'+value.workspace;
      if(value.ok&&!value.guest&&value.workspace&&(!env.owner||env.owner===owner))identity={owner,workspace:value.workspace};
      try{
        const raw=identity?env.storage?.getItem(key()):null;
        if(raw&&raw.length<=262144){const retained=JSON.parse(raw);if(retained.build_id===buildId)command=retained;}
      }catch(_){                                                                  }
      paint();if(identity)await refresh();
      if(command)message('An unfinished program is retained. Recover it before starting another.');
    }
    get('programRecordRefresh').onclick=refresh;get('programRecordDownload').onclick=download;
    get('programRecordRecover').onclick=recover;get('programRecordNew').onclick=fresh;
    get('programRecordList').addEventListener('change',paint);paint();
    for(const id of ['buildFinalExportRow','buildFinalExportHint'])if(get(id))get(id).hidden=false;
    return {setIdentity,make,makeSupport,layerPlan,makeCycle,makeMaster,recover,download,refresh,fresh,paint};
  }
  const api={create};if(typeof module==='object'&&module.exports)module.exports=api;root.WaamPrograms=api;
})(typeof window==='undefined'?globalThis:window);
