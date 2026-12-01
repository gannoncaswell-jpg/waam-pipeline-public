(function(root){
  "use strict";
  function runOf(filed){
    const match=/^(\d{4}-\d{2}-\d{2}_[A-Z0-9](?:[A-Z0-9-]{0,22}[A-Z0-9])?_r(?:0[1-9]|[1-9][0-9]+))(?:_|$)/.exec(String(filed||""));
    return match?.[1]||"";
  }
  function create(env){
    const get=id=>env.document.getElementById(id);
    const units=()=>env.units||root.waamUnits;
    const controls=["wbRunAddBtn","wbRunFiles","wbRunTemperature","wbRunUnit","wbRunStage",
      "wbRunTemperatureNote","wbRunTemperatureBtn","wbRunNote","wbRunNoteBtn","wbRunOutcome","wbRunDataClass",
      "wbRunHeight","wbRunWidth","wbRunNotes","wbRunArcmon","wbRunWaiver","wbRunFinishBtn"];
    let current=null,recent=[],pinned=null,loaded=false,busy=false,message="",refreshVersion=0;
    let activeLog=null,humanLogs=false,entryCommand=null,buildScoped=false;
    const jobConflict=()=>loaded&&buildScoped&&!!current?.job&&!!env.job?.()&&current.job!==env.job();
    const available=()=>loaded&&!busy&&!env.busy()&&!env.guest()&&!env.blocked?.();
    const hasArcmon=()=>!!current?.arc_monitor?.files?.length;
    const canFinish=()=>available()&&!!current&&(hasArcmon()||get("wbRunWaiver").checked||get("wbRunOutcome").value==="not-run");
    function resetInputs(){
      for(const id of ["wbRunHeight","wbRunWidth","wbRunNotes","wbRunTemperature","wbRunTemperatureNote","wbRunNote"])get(id).value="";
      get("wbRunWaiver").checked=false;get("wbRunOutcome").value="completed";get("wbRunDataClass").value="preliminary";
      units()?.syncFromCanonical(["wbRunHeight","wbRunWidth"]);
    }
    function time(value,short=false){
      const date=new Date(value);
      return Number.isNaN(date.getTime())?String(value):short?
        date.toLocaleTimeString([],{hour:"2-digit",minute:"2-digit",hour12:false}):date.toLocaleString();
    }
    function paint(){
      const guest=env.guest(),ready=available();
      for(const id of controls)get(id).disabled=!ready||!current;
      get("wbRunFinishBtn").disabled=!canFinish();
      const conflict=!guest&&jobConflict(),warning=get("runJobConflict"),review=get("wbRunReviewBtn");
      warning.hidden=!conflict;review.hidden=!conflict;review.disabled=!conflict||!ready;
      warning.textContent=conflict?
        `This build has an open run for ${current.job} (${current.run}), but the export job name is ${env.job()}. `+
        "Restore that job name to continue the same run, or copy settings to a new build for a different job. " +
        "If it was only used for registration and never ran, choose Not run. Your corner files and registration are kept.":"";
      const pinVisible=!guest&&!!pinned,pinStatus=get("runPinStatus"),unpin=get("wbRunUnpinBtn");
      pinStatus.hidden=!pinVisible;unpin.hidden=!pinVisible;unpin.disabled=!ready||!pinned;
      pinStatus.textContent=pinVisible?
        `Exports are saved to ${pinned.name||pinned.run}, pinned by ${pinned.by} in Run logs.`:"";
      if(pinVisible)unpin.setAttribute("aria-label",`Unpin run ${pinned.run}`);
      else unpin.removeAttribute("aria-label");
      get("wbRunTemperature").max=get("wbRunUnit").value==="F"?"2500":"1400";
      const job=current?.job||env.job?.()||"";
      get("runStatus").textContent=guest?"Sign in to keep a run log.":current?
        `Run ${current.run}${job?" · job "+job:""} · open since ${time(current.started_at,true)} · ${current.files.length} files`:
        loaded?`No run for ${env.job?.()||"this job"} yet. Its first export starts one.`:"Loading run log…";
      get("runMessage").textContent=guest?"":env.blocked?.()||message;
      if(humanLogs)get("runMessage").textContent+=(activeLog?` Notes and layer entries go to ${activeLog.name}. Temperatures remain with this run for Auto checks.`:
        " Choose a human log for this build in Run Logs before entering measurements.");
      get("runArcmonStatus").textContent=current?
        `${current.arc_monitor.files.length} arc monitor file${current.arc_monitor.files.length===1?"":"s"} in this run.`:"";
      paintPasses();
      const list=get("runRecent");list.textContent="";
      if(!guest){
        for(const run of recent){
          const row=env.document.createElement("p");row.className="help";
          row.textContent=`${run.run} · ${run.outcome} · `+(run.ack?`In archive mirror since ${time(run.ack.at)}`:"Waiting to copy to archive mirror");
          list.appendChild(row);
        }
        if(loaded&&!recent.length)list.textContent="No finished runs yet.";
      }
      units()?.sync();
    }

    function paintPasses(){
      const box=get("runArcmonPasses");box.textContent="";
      const joined=[...(current?.arc_monitor?.summaries||[])].reverse().find(s=>s?.passes)?.passes;
      if(!joined)return;
      const line=text=>{const row=env.document.createElement("p");row.className="help";row.textContent=text;box.appendChild(row);};
      if(joined.error){line("Could not match the arc monitor data to passes: "+joined.error);return;}
      const num=(v,d)=>v===null||v===undefined?"not available":Number(v).toFixed(d);
      line(`Per pass (${joined.mode==="step"?"by step number":"in order"}) · ${joined.file}`);
      for(const w of joined.warnings||[])line("Warning: "+w);
      const rows=joined.rows||[];
      for(const r of rows.slice(0,40)){
        const welding=r.current_mean_a===null||r.current_mean_a===undefined
          ?"Welding: not available"
          :`Welding: ${num(r.current_mean_a,0)} A · ${num(r.voltage_mean_v,1)} V · `+
           `${num(r.weld_s,1)} s · ${r.energy_kj_mm===null||r.energy_kj_mm===undefined?"not available":units()?.format(r.energy_kj_mm,"heat",3)||num(r.energy_kj_mm,3)+" kJ/mm"}`;
        const arc=`Total arc: ${num(r.arc_current_mean_a,0)} A · ${num(r.arc_voltage_mean_v,1)} V · `+
                  `${num(r.arc_on_s,1)} s`;
        line(`Pass ${r.pass}${r.asf?" · ASF#"+r.asf:""} · ${welding} · ${arc}`+
             (r.flags?" · "+r.flags:""));
      }
      const total=joined.rows_total||rows.length;
      if(total>40)line(`${total-40} more passes in ${joined.file}.`);
    }
    async function json(path,options){
      const response=await env.request(path,options),data=await response.json().catch(()=>null);
      if(!response.ok||!data?.ok){
        const error=new Error(data?.error||`Run request failed (HTTP ${response.status}).`);
        error.reason=data?.reason;throw error;
      }
      return data;
    }
    async function refresh(){
      const version=++refreshVersion;
      if(env.guest()){current=null;recent=[];pinned=null;loaded=true;env.runChanged?.(current);paint();return;}
      try{
        const data=await json("/api/run");
        if(version!==refreshVersion)return;
        if(current?.run!==data.active?.run)resetInputs();
        current=data.active;recent=data.recent;pinned=data.pinned||null;loaded=true;
        activeLog=data.active_log||null;humanLogs=data.human_logs===true;buildScoped=data.build_scoped===true;
      }catch(e){if(version!==refreshVersion)return;loaded=false;message="Run log unavailable: "+e.message;}
      env.runChanged?.(current,loaded);
      paint();
    }
    function response(result){
      const filed=result.headers.get("X-Waam-Run");
      message=filed==="failed"?"Run filing failed. Keep the downloaded or imported file.":"";
      paint();
      void refresh();
      return filed;
    }
    const post=async(path,body,run,extra)=>{
      const params={...(run?{run}:{}),...(extra||{})};
      const entry=humanLogs&&["/api/run/note","/api/run/layer-row"].includes(path);
      if(entry){
        if(!activeLog)throw new Error("Choose this build's human log in Run Logs first.");
        const fingerprint=JSON.stringify([path,body,run]);
        if(!entryCommand||entryCommand.fingerprint!==fingerprint)
          entryCommand={fingerprint,operation_id:"op_"+root.crypto.randomUUID(),log_id:activeLog.id};
        Object.assign(params,{operation_id:entryCommand.operation_id,log_id:entryCommand.log_id});
      }
      const result=await json(path+(Object.keys(params).length?"?"+env.query(params):""),
        {method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(body)});
      if(entry)entryCommand=null;
      return result;
    };
    async function perform(start,step,selected=current?.run){
      if(!available()||!current||!selected)return;
      if(!env.begin(start))return;
      busy=true;message=start;paint();
      try{message=await step(selected);}
      catch(e){message=e.message;}
      finally{await refresh();busy=false;env.end();paint();}
    }
    async function upload(input,kind){
      const files=Array.from(input.files||[]);
      if(!files.length)return;
      try{
        await perform("Adding files to the run…",async run=>{
          const failures=[];let count=0;
          for(const file of files){
            try{
              await json("/api/run/add?"+env.query({kind,name:file.name,run}),{method:"POST",body:await file.arrayBuffer()});
              count++;
            }catch(e){failures.push(`${file.name}: ${e.message}`);}
          }
          return `Added ${count} file${count===1?"":"s"}.`+(failures.length?" "+failures.join(" "):"");
        });
      }finally{input.value="";}
    }
    get("wbRunAddBtn").onclick=()=>{if(available()&&current)get("wbRunFiles").click();};
    get("wbRunReviewBtn").onclick=()=>{
      if(!available()||!jobConflict())return;
      env.openRunLog?.();
      get("wbRunOutcome").focus();
    };
    get("wbRunFiles").onchange=()=>upload(get("wbRunFiles"),"attachment");
    get("wbRunArcmon").onchange=()=>upload(get("wbRunArcmon"),"arcmon");
    get("wbRunUnpinBtn").onclick=async()=>{
      if(!available()||!pinned||!env.begin("Unpinning the run…"))return;
      const run=pinned.run;busy=true;message="Unpinning the run…";paint();
      try{await post("/api/run-logs/unpin",{run});message=`Run ${run} unpinned.`;}
      catch(e){message=e.message;}
      finally{await refresh();busy=false;env.end();paint();}
    };
    get("wbRunTemperatureBtn").onclick=()=>perform("Recording temperature…",async run=>{
      const field=get("wbRunTemperature"),value=Number(field.value),unit=get("wbRunUnit").value;
      if(!field.value.trim()||!Number.isFinite(value)||value< -40||value>(unit==="F"?2500:1400))
        throw new Error(`Enter a temperature from -40 to ${unit==="F"?2500:1400} °${unit}.`);
      await post("/api/run/temperature",{value,unit,stage:get("wbRunStage").value,note:get("wbRunTemperatureNote").value.trim()},run);
      field.value="";get("wbRunTemperatureNote").value="";
      return `Recorded ${value} °${unit}.`;
    });
    get("wbRunNoteBtn").onclick=()=>perform("Adding note…",async run=>{
      const field=get("wbRunNote"),text=field.value.trim();
      if(!text)throw new Error("Type a note to add.");
      await post("/api/run/note",{text},run);
      field.value="";
      return "Note added to the run.";
    });
    get("wbRunFinishBtn").onclick=()=>{
      if(!canFinish())return;
      const id=current.run;
      if(!env.confirm(`Finish and seal run ${id}? Files can no longer be added.`+
        (buildScoped?' This also closes the build settings. Copy settings to start another job.':'')))return;
      return perform("Finishing and sealing the run…",async run=>{
        const measurement=id=>{
          const error=units()?.error(id);if(error)throw new Error(error);
          const value=get(id).value.trim();
          if(!value)return null;
          if(!Number.isFinite(Number(value))||Number(value)<0)throw new Error("Measurements must be nonnegative numbers in "+(units()?.label()||"mm")+".");
          return Number(value);
        };
        const fields={outcome:get("wbRunOutcome").value,data_class:get("wbRunDataClass").value,
          height_mm:measurement("wbRunHeight"),width_mm:measurement("wbRunWidth"),notes:get("wbRunNotes").value.trim(),
          arcmon_waiver:get("wbRunWaiver").checked};
        try{await post("/api/run/finish",fields,run);}
        catch(error){

          if(error.reason!=="stage2_pendant"||!env.confirm(error.message+" Have you checked the pendant?"))throw error;
          await post("/api/run/finish",fields,run,{s2_pendant:"1"});
        }
        resetInputs();
        return `Run ${id} finished and sealed.`;
      },id);
    };
    for(const id of ["wbRunOutcome","wbRunWaiver","wbRunUnit"])get(id).addEventListener("change",paint);
    get("runPanel").addEventListener("toggle",()=>{if(get("runPanel").open&&!busy&&!env.busy())void refresh();});
    paint();
    return {paint,refresh,response};
  }
  root.WaamRuns={create,runOf};
})(typeof module==="object"&&module.exports?module.exports:window);
