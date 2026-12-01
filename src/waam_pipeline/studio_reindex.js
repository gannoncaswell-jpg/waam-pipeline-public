(function(root){
  "use strict";
  function create(env){
    const get=id=>env.document.getElementById(id);
    const {offerSend,cellFile}=globalThis.WaamTouchJob.create(env,"reindexSend");
    const setupRange=env.pvar("reindex_setup"),referenceRange=env.pvar("reindex_reference");
    const rangeLabel=range=>range.label.replace("-","–");
    const pvars=(base,count)=>`P${String(base).padStart(3,"0")}–P${String(base+count-1).padStart(3,"0")}`;
    const owner=()=>{if(env.guest?.())throw new Error("Sign in to import VAR.DAT.");};
    const inputs=["wbReindexProfileName","wbReindexProfileList","wbReindexClear","wbReindexTouchName","wbReindexJobName"];
    let profile={version:1,kind:"manpro-reindex",setup:null,clear_mm:50,reference:null,source_job:null};
    let newVarDat="",report=null,setupSummary=null,sourceSummary=null,busy=false,message="";
    const ready=()=>!busy&&!env.busy()&&!env.guest?.();
    const blocked=()=>env.blocked?.()||"";
    const writeReady=()=>ready()&&!blocked();
    const hasSetup=()=>!!profile.setup&&!!setupSummary;
    const canPreview=()=>hasSetup()&&!!profile.reference&&!!profile.source_job;
    const profileName=()=>get("wbReindexProfileName").value.trim()||"MANPRO";
    const jobName=(id,fallback)=>(get(id).value.trim()||fallback).toUpperCase().slice(0,32);
    const defaultJobName=name=>(name.slice(0,29)+"_RX").toUpperCase();
    const fixed=(value,digits=2)=>Number(value).toFixed(digits);
    const units=()=>env.units||root.waamUnits;
    const mm=(value,digits=2)=>units()?.format(value,"length",digits)||fixed(value,digits)+" mm";
    const norm=values=>Math.hypot(...values);
    const calls=value=>value.map(call=>`${call.kind} ${call.job}`).join(", ")||"none";
    const archiveNote=result=>(result.archive==="failed"?" Server copy failed. Keep the downloaded file.":"")+
      (result.run==="failed"?" Run filing failed. Keep the downloaded file.":"");

    const serverNote=result=>result.note?` ${result.note}`:"";
    const saved=result=>result.renamed?`Saved as ${result.job}.JBI (${result.renamed})`:`Downloaded ${result.job}.JBI`;
    const outcome=(text,state)=>{if(text)env.outcome?.(text,state);};
    function actionReason(allowed,unavailable){
      const reason=blocked();
      if(reason)return reason;
      if(env.guest?.())return "Sign in to use re-index.";
      if(env.busy()||busy)return "Wait for the current request to finish.";
      if(!allowed)return unavailable;
      return unavailable;
    }
    function refuse(reason){
      if(!reason)return;
      message=reason;paint();outcome(reason,"error");
    }
    function invalidate(){newVarDat="";report=null;}
    function clearSource(){profile={...profile,source_job:null};sourceSummary=null;get("wbReindexJobName").value="";}
    function clearValue(){
      const error=units()?.error("wbReindexClear");if(error)throw new Error(error);
      const value=Number(get("wbReindexClear").value);
      if(!Number.isFinite(value)||value<20||value>200)throw new Error("Enter a safe height above the block from 20 to 200 mm.");
      return value;
    }
    function pointTable(){
      const table=env.document.createElement("table"),caption=env.document.createElement("caption");
      caption.textContent="Robot points in the re-indexed copy";table.appendChild(caption);
      function row(parent,values,tag){
        const tr=env.document.createElement("tr");
        for(const value of values){
          const cell=env.document.createElement(tag);cell.textContent=value;
          if(tag==="th")cell.scope="col";
          tr.appendChild(cell);
        }
        parent.appendChild(tr);
      }
      const head=env.document.createElement("thead"),body=env.document.createElement("tbody");
      row(head,["Robot record","S1 (°)",`Point move (${units()?.label()||"mm"})`,"Largest joint change (°)"],"th");
      for(const p of report.points)row(body,[String(p.record),fixed(p.station_deg),units()?.number(p.moved_mm,"length",2)||fixed(p.moved_mm),fixed(p.max_joint_change_deg,3)],"td");
      table.appendChild(head);table.appendChild(body);return table;
    }
    function paint(){
      const ok=ready(),writeOk=writeReady();
      const disable=(node,value)=>{if(node&&node.disabled!==value)node.disabled=value;};
      for(const id of inputs)disable(get(id),id==="wbReindexProfileList"?!ok:!writeOk);
      const actions={
        Refresh:!!env.get,Load:!!env.get&&!!get("wbReindexProfileList").value,
        Save:hasSetup()&&!!env.post,Download:hasSetup(),Upload:!!env.post,
        Setup:!!env.importVarDat&&!!env.post,Touch:hasSetup()&&!!env.download,
        Ref:hasSetup()&&!!env.post,Source:!!env.post,New:canPreview()&&!!env.post,
        Emit:canPreview()&&!!report&&!!newVarDat&&!!env.download
      };
      for(const [name,enabled] of Object.entries(actions)){
        const actionReady=name==="Refresh"?ok:writeOk;
        disable(get(`wbReindex${name}Btn`),!actionReady||!enabled);
        if(["Upload","Setup","Ref","Source","New"].includes(name))disable(get(`wbReindex${name}File`),!writeOk||!enabled);
      }
      for(const [name,id,reason] of [["Touch","reindexTouchHint","Import the setup touches first."],
        ["Emit","reindexEmitHint","Preview the after-swap touches first."]]){
        const hint=get(id);
        if(hint){
          hint.textContent=get(`wbReindex${name}Btn`).disabled?
            actionReason(actions[name],!env.download?"Job export is not available on this server.":reason):"";
          hint.hidden=!hint.textContent;
        }
      }
      disable(get("wbReindexSetupCellBtn"),get("wbReindexSetupBtn").disabled||!env.fetchVarDat||!!env.guest?.());
      get("reindexSetupReadout").textContent=setupSummary?
        `Touch depths: ${Object.values(setupSummary.depths_mm).map(v=>mm(v)).join(", ")}; `+
        `face angle ${fixed(setupSummary.face_angle_deg)}°; clear height ${mm(profile.clear_mm)} above the top (Z ${mm(setupSummary.clear_z)}). `+
        (profile.reference?"Reference touches accepted.":"No reference touches accepted."):
        `No setup touches imported. Store T1, T2, T3, T4, S1, S2, E1, E2 in ${rangeLabel(setupRange)}.`;
      get("reindexSourceReadout").textContent=sourceSummary?
        `${sourceSummary.name}: ${sourceSummary.points} points; ${sourceSummary.station_records} station records; job targets: ${calls(sourceSummary.calls)}. `+
        "CLEAN_R1 is cell-fixed. Any CALL or JUMP target taught on the block needs its own re-index.":"No class job uploaded.";
      let result="No new touches previewed.";
      if(report){
        const shift=report.shift,residuals=shift.residuals_mm;
        const worst=residuals.reduce((best,value,i)=>Math.abs(value)>Math.abs(residuals[best])?i:best,0);
        const move=Math.max(0,...report.points.map(p=>p.moved_mm));
        const joint=Math.max(0,...report.points.map(p=>p.max_joint_change_deg));
        result=`Shift at the block: ${mm(norm(shift.center_shift_mm))}; rotation: ${fixed(norm(shift.rotation_deg),3)}°. `+
          `Worst residual: ${shift.labels[worst]} ${mm(Math.abs(residuals[worst]),3)}; largest point move: ${mm(move)}; largest joint change: ${fixed(joint,3)}°.\n`+
          `Residuals: ${residuals.map((r,i)=>`${shift.labels[i]} ${mm(r,3)}`).join("; ")}.`;
      }
      get("reindexReport").textContent=result;
      if(report)get("reindexReport").appendChild(pointTable());
      get("reindexStatus").textContent=blocked()||message;
      units()?.sync();
    }
    async function run(start,step,allowed=()=>true,writing=true,unavailable=""){
      paint();
      const actionReady=writing?writeReady():ready(),allowedNow=actionReady?allowed():false;
      if(!actionReady||!allowedNow){if(unavailable)refuse(actionReason(allowedNow,unavailable));return;}
      busy=true;message=start;
      if(unavailable)outcome(start,"info");
      let state="info";
      try{
        paint();
        const result=await step();
        if(typeof result==="string")message=result;
        else{message=result?.text||"";state=["error","warning","info"].includes(result?.state)?result.state:"info";}
      }
      catch(e){message=e?.message||"Re-index request failed.";state="error";}
      finally{busy=false;paint();env.changed?.();}
      if(unavailable)outcome(message,state);
    }
    async function profiles(){
      const result=await env.get("/api/reindex/profiles"),select=get("wbReindexProfileList");
      const previous=select.value;
      select.textContent="";
      for(const entry of result.profiles){
        const option=env.document.createElement("option");
        option.value=entry.name;option.textContent=entry.name;select.appendChild(option);
      }
      select.value=result.profiles.some(p=>p.name===previous)?previous:(result.profiles[0]?.name||"");
      return result.profiles.length;
    }
    const refresh=()=>run("Refreshing saved profiles…",async()=>`${await profiles()} saved profiles.`,()=>!!env.get,false);
    async function acceptProfile(candidate){
      if(!candidate||candidate.version!==1||candidate.kind!=="manpro-reindex")
        throw new Error("Choose a version 1 ManPro re-index profile.");
      const setup=await env.post("/api/reindex/setup",{profile:candidate});
      const source=candidate.source_job?await env.post("/api/reindex/source",{text:candidate.source_job.text}):null;
      profile=candidate;setupSummary=setup.summary;sourceSummary=source?.summary||null;invalidate();
      get("wbReindexClear").value=String(profile.clear_mm);
      get("wbReindexJobName").value=sourceSummary?defaultJobName(sourceSummary.name):"";
    }
    function fileAction(name,start,allowed,step,unavailable=""){
      const file=get(`wbReindex${name}File`),button=get(`wbReindex${name}Btn`);
      button.onclick=()=>{
        paint();
        if(button.disabled){if(unavailable)refuse(actionReason(allowed(),unavailable));return;}
        file.click();
      };
      file.onchange=()=>{
        const chosen=file.files&&file.files[0];
        if(!chosen){file.value="";return Promise.resolve();}
        if(!writeReady()||!allowed()){
          file.value="";
          if(unavailable)refuse(actionReason(allowed(),unavailable));else paint();
          return Promise.resolve();
        }
        return run(start,async()=>{
          try{return await step(chosen);}
          finally{file.value="";}
        },allowed,true,unavailable);
      };
    }
    get("wbReindexRefreshBtn").onclick=refresh;
    get("wbReindexLoadBtn").onclick=()=>run("Loading the profile…",async()=>{
      const name=get("wbReindexProfileList").value;
      const result=await env.get("/api/reindex/profile?"+new URLSearchParams({name}));
      await acceptProfile(result.profile);get("wbReindexProfileName").value=name;
      return `Loaded ${name}. Run the same touch job after a swap, then import the new ${rangeLabel(referenceRange)} touches.`;
    },()=>!!env.get&&!!get("wbReindexProfileList").value);
    get("wbReindexSaveBtn").onclick=()=>run("Saving the profile…",async()=>{
      const result=await env.post("/api/reindex/profile?"+new URLSearchParams({name:profileName()}),{profile});
      await profiles();get("wbReindexProfileList").value=result.name;
      return `Saved ${result.name}. Download a local copy of the profile too.`;
    },hasSetup);
    get("wbReindexDownloadBtn").onclick=()=>run("Downloading the profile…",async()=>{
      const name=profileName()+".reindex.json";
      const blob=new Blob([JSON.stringify(profile,null,2)],{type:"application/json"});
      const url=URL.createObjectURL(blob),a=env.document.createElement("a");
      try{a.href=url;a.download=name;env.document.body.appendChild(a);a.click();}
      finally{a.remove();URL.revokeObjectURL(url);}
      return `Downloaded ${name}.`;
    },hasSetup,true,"Import the setup touches first.");
    fileAction("Upload","Importing the profile…",()=>!!env.post,async chosen=>{
      await acceptProfile(JSON.parse(await chosen.text()));
      return `Imported ${chosen.name}.`;
    },"Profile import is not available on this server.");
    async function importSetup(chosen,how=""){
      owner();
      const text=await chosen.text();owner();
      const imported=await env.importVarDat(text,setupRange.size,"reindex-setup");owner();
      const candidate={...profile,setup:{records:imported.records},clear_mm:clearValue(),reference:null,source_job:null};
      const result=await env.post("/api/reindex/setup",{profile:candidate});
      owner();
      profile=candidate;setupSummary=result.summary;clearSource();invalidate();
      const note=serverNote(imported);
      return {text:`Setup touches imported${how?` from ${chosen.name}`:""} (${pvars(imported.base,setupRange.size)}).`+
        (how?` ${how}.`:"")+note+
        " Reference cleared: touches from an old plan are not comparable. Download the touch job and record a new reference. Upload the class job exported with the block in THIS position.",
        state:note?"warning":"info"};
    }
    const setupAllowed=()=>!!env.importVarDat&&!!env.post;
    const setupUnavailable="VAR.DAT import is not available on this server.";
    fileAction("Setup","Checking setup touches…",setupAllowed,importSetup,setupUnavailable);
    const setupCell=get("wbReindexSetupCellBtn");
    setupCell.onclick=()=>{
      paint();if(setupCell.disabled){refuse(actionReason(setupAllowed()&&!!env.fetchVarDat,setupUnavailable));return;}
      return run("Fetching VAR.DAT from the cell…",async()=>{
        const fetched=await env.fetchVarDat(),reason=blocked();
        if(reason)throw new Error(reason);
        if(env.guest?.()||env.busy())throw new Error("The workbench changed while fetching from the cell. Fetch again.");
        message="Checking setup touches…";paint();
        return importSetup(cellFile(fetched),fetched.how);
      },setupAllowed,true,setupUnavailable);
    };
    get("wbReindexClear").onchange=()=>run("Checking the safe height…",async()=>{
      const prior=profile.clear_mm;
      if(Number(get("wbReindexClear").value)===prior)return message;
      profile={...profile,reference:null};invalidate();
      const note="Reference cleared: touches from an old plan are not comparable.";
      try{
        const candidate={...profile,clear_mm:clearValue()};
        const result=profile.setup?await env.post("/api/reindex/setup",{profile:candidate}):null;
        profile=candidate;setupSummary=result?.summary||null;
      }catch(e){get("wbReindexClear").value=String(prior);throw new Error(`${e.message} ${note}`);}
      return `Safe height above the block changed. ${note} Download the touch job and record a new reference.`;
    });
    get("wbReindexTouchBtn").onclick=()=>run("Preparing the touch job…",async()=>{
      offerSend();

      const name=jobName("wbReindexTouchName","");
      const result=await env.download("/api/reindex/touch-job?"+new URLSearchParams({name,folder:env.jobFolder()}),{profile});
      offerSend(result);
      const archive=archiveNote(result),note=serverNote(result);
      return {text:`${saved(result)}${result.runId?`, filed in run ${result.runId}`:""}. S1 at 0.0°, TOOL 0, CLEAN_R1; complete the owner’s step-by-step dry run (arc off, slow, hand on the E-stop). Results land in ${rangeLabel(referenceRange)}.${archive}${note}`,
        state:archive||note?"warning":"info"};
    },hasSetup,true,"Import the setup touches first.");
    fileAction("Ref","Checking reference touches…",hasSetup,async chosen=>{
      const result=await env.post("/api/reindex/touches",{profile,var_dat:await chosen.text()});
      profile={...profile,reference:{records:result.records}};clearSource();invalidate();
      const note=serverNote(result);
      return {text:`Reference touches accepted (${rangeLabel(referenceRange)}).`+note+
        " Upload the class job exported with the block in THIS position. Then save the profile and download a local copy.",
        state:note?"warning":"info"};
    },"Import the setup touches first.");
    fileAction("Source","Checking the class job…",()=>!!env.post,async chosen=>{
      const text=await chosen.text(),result=await env.post("/api/reindex/source",{text});
      profile={...profile,source_job:{name:result.summary.name,text}};sourceSummary=result.summary;invalidate();
      get("wbReindexJobName").value=defaultJobName(sourceSummary.name);
      return `Class job ${sourceSummary.name} accepted. The reference must have been recorded with the block where this job was taught. Save the profile and download a local copy.`;
    },"Class job import is not available on this server.");
    fileAction("New","Previewing the block shift…",canPreview,async chosen=>{
      invalidate();
      const text=await chosen.text(),result=await env.post("/api/reindex/preview",{profile,var_dat:text});
      report=result.report;newVarDat=text;
      const note=serverNote(result);
      return {text:"Preview ready."+note+" Review the shift, rotation, residuals and point moves before downloading the re-indexed copy.",
        state:note?"warning":"info"};
    },"Record the reference and upload the class job first.");
    get("wbReindexEmitBtn").onclick=()=>run("Preparing the re-indexed job…",async()=>{
      offerSend();
      const name=jobName("wbReindexJobName",defaultJobName(profile.source_job.name));
      const result=await env.download("/api/reindex/emit?"+new URLSearchParams({name,folder:env.jobFolder()}),{profile,var_dat:newVarDat});
      offerSend(result);
      const archive=archiveNote(result),note=serverNote(result);
      return {text:`${saved(result)}${result.runId?`, filed in run ${result.runId}`:""}. Load it BESIDE the class job; the owner’s step-by-step review and an arc-off dry run before the class welds with it.`+archive+note,
        state:archive||note?"warning":"info"};
    },()=>canPreview()&&!!report&&!!newVarDat,true,"Preview the after-swap touches first.");
    get("wbReindexProfileList").onchange=()=>paint();
    paint();
    return {paint,refresh};
  }
  root.WaamReindex={create};
})(typeof module==="object"&&module.exports?module.exports:window);
