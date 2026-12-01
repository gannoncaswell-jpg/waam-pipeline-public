(function(root){
  "use strict";
  function create(env){
    const get=id=>env.document.getElementById(id);
    const {offerSend,cellFile}=globalThis.WaamTouchJob.create(env,"autoSend",{emit:true});
    const senseRange=env.pvar("layer_sense");
    const controls=["wbAutoSpacing","wbAutoMax","wbAutoMaxUnit","wbAutoAmbient","wbAutoBefore","wbAutoAfter",
      "wbAutoUnit","wbAutoVarBtn","wbAutoVarFile","wbAutoReading","wbAutoReadingUnit","wbAutoReadingBtn"];
    let busy=false,message="",state="info",hold="",latest=null,pending=null,runId=null,cycleRunId=null,loaded=false,loadError="",refreshVersion=0;
    let cooling="",proposal=null,coolingVersion=0,chainLock="";
    const prefilled={};
    const toUnit=c=>get("wbAutoMaxUnit").value==="F"?c*9/5+32:c;

    const CLEARED="waam.autoMaxCleared";
    const storage=(()=>{try{return env.storage!==undefined?env.storage:root.sessionStorage||null;}catch(e){return null;}})();
    let cleared=false;
    try{cleared=storage?.getItem(CLEARED)==="1";}catch(e){                                          }
    function rememberClear(value){
      cleared=value;
      try{if(value)storage?.setItem(CLEARED,"1");else storage?.removeItem(CLEARED);}catch(e){                     }
    }

    function prefill(id,celsius){
      const field=get(id);
      if(id==="wbAutoMax"&&cleared)return;
      if(field.value.trim()!==""&&field.value!==prefilled[id])return;
      field.value=prefilled[id]=Number.isFinite(celsius)?String(Math.round(toUnit(celsius))):"";
    }
    function prefillAll(){
      const filler=get("wbFiller"),option=filler?.querySelector(`option[value="${filler.value}"]`);
      const raw=option?.getAttribute("data-interpass-c");
      prefill("wbAutoMax",raw==null?NaN:Number(raw));prefill("wbAutoAmbient",25);
    }
    const enabled=()=>get("wbBuildMode").value==="auto";
    const archived=()=>['closed','archived'].includes(env.state().meta.saved_build?.record?.data?.status);
    const supported=()=>!archived()&&env.state().meta.params?.cell_profile==="lc50s"&&
      env.state().meta.clearance_checked===true&&!env.state().meta.cell_profile?.planning_only&&
      env.state().meta.params?.cell!=="0"&&env.state().meta.cell!=="workbench"&&
      !(env.state().meta.shape==="bead"&&!env.state().meta.stl&&Number(env.state().meta.params?.bead_count||1)>1);
    const modeReady=()=>!env.guest()&&!env.busy()&&!busy&&!env.blocked?.();
    const available=()=>supported()&&modeReady();
    const ready=()=>enabled()&&available();
    function unavailable(){
      const meta=env.state().meta,params=meta.params||{};
      if(env.guest())return "Sign in to use Auto cycles.";
      if(archived())return "This build is closed. Saved jobs and run data remain available; copy settings for another build.";
      if(meta.cell_profile?.planning_only||(params.cell_profile&&params.cell_profile!=="lc50s"))
        return "HC builds are planning-only. Auto needs an LC build with the cell model enabled.";
      if(!params.cell_profile||params.cell==="0"||meta.cell==="workbench")
        return "Auto needs an LC build with the cell model enabled.";
      if(meta.shape==="bead"&&!meta.stl&&Number(params.bead_count||1)>1)
        return "Bead sets cannot run Auto: their beads sit side by side.";
      if(meta.clearance_checked!==true)return meta.build_id?"Save and check this build before exporting an Auto cycle.":
        "Slice and check the build before exporting an Auto cycle.";

      const gate=env.emitBlocked?.();
      if(gate)return gate;
      const blocked=env.blocked?.();
      if(blocked)return blocked;
      if(env.busy()||busy)return "Wait for the current workbench request to finish.";
      if(!available())return "Auto is not available for this build.";
      return "";
    }
    const readyReason=()=>!enabled()?"Choose Auto in Build mode first.":chainLock||unavailable();
    function refuse(reason){
      if(!reason)return;
      refreshVersion++;
      message=reason;state="error";paint();env.outcome?.(reason,"error");
    }
    function sets(){
      const raw=get("wbLayerSense").value||"[]",values=JSON.parse(raw);
      if(values?.schema==="fred-layer-history/1"){
        const meta=env.state().meta;
        if(meta.params?.layer_sense!==raw||!Array.isArray(meta.layer_sense_inputs)||
           meta.layer_sense_inputs.length!==values.count)
          throw new Error("Reopen and check this build to load its saved touch history.");
        return meta.layer_sense_inputs;
      }
      if(!Array.isArray(values))throw new Error("The layer touch sets are not a list.");
      return values;
    }
    function next(){
      const auto=env.state().meta.auto;
      if(!auto)return null;
      const n=Number(get("wbInterpassEvery").value);
      if(!Number.isInteger(n)||n<1||n>200)return null;
      return {cycle:auto.cycles_done+1,firstLayer:auto.next_first,lastLayer:Math.min(auto.next_first+n-1,auto.top_layer),
        step:auto.step_mm,complete:auto.next_first>auto.top_layer||!!(latest?.measurement_only&&latest.status==="imported")};
    }
    const units=()=>env.units||root.waamUnits;
    const mm=value=>units()?.format(value)||Number(value).toFixed(2)+" mm";
    function fitText(info){
      if(info.measurement_only)return (Number.isFinite(info.height_mean_mm)?`Final height above the first-layer surface: ${mm(info.height_mean_mm)} (${info.height_count} matched stations). `:"")+`Final touched top Z: ${mm(info.mean_top_z_mm)} average (${mm(info.min_top_z_mm)} to ${mm(info.max_top_z_mm)}), in the part frame; ${info.touched} of ${info.planned} touched. Recorded only; no next-layer correction.`+
        (info.warnings?.length?` Warning: ${info.warnings.join(" ")}`:"");
      const touched=info.touched===undefined?"":`${info.touched} of ${info.planned} touched`+
        (info.missed?.length?` (missed ${info.missed.join(", ")})`:"")+"; ";
      return `Cycle ${info.cycle}: ${touched}top ${mm(info.mean_error_mm)} on average; growth ${mm(info.growth_mm)} per layer `+
        `(raw ${units()?.number(info.growth_raw_mm,"length",2)||Number(info.growth_raw_mm).toFixed(2)}, ${info.clamped?"clamped":"not clamped"}). Next cycle steps ${mm(info.growth_mm)} per layer.`+
        (info.overhang?` Next overhang step: ${mm(info.overhang.step_mm)} sideways (cap ${mm(info.overhang.max_step_mm)}; raw touched growth ${mm(info.overhang.growth_raw_mm)}).`:"")+
        (info.warnings?.length?` Warning: ${info.warnings.join(" ")}`:"");
    }
    function paint(){
      const auto=enabled(),ok=available(),cycle=next();
      get("wbBuildManual").checked=!auto;get("wbBuildAuto").checked=auto;
      get("wbBuildManual").disabled=!modeReady();get("wbBuildAuto").disabled=!ok;
      {const why=unavailable();get("autoModeReason").textContent=ok?"":(why||(loadError?"Auto cycles need run data: "+loadError:""));}
      get("wbJbiName").maxLength=auto?28:32;
      get("wbJbiName").pattern=auto?"[A-Z0-9][A-Z0-9_\\-]{0,27}":"[A-Z0-9][A-Z0-9_\\-]{0,31}";
      get("jobNameHint").textContent=auto?
        "INFORM job name. 1–28 characters: letters, digits, hyphen or underscore. Start with a letter or digit; the cycle suffix is added.":
        "INFORM job name. 1–32 characters: letters, digits, hyphen or underscore. Start with a letter or digit.";
      get("autoOptions").hidden=get("autoPanel").hidden=!auto;
      get("wbManualStages").disabled=auto;
      get("wbPrintLayers").disabled=auto;
      get("autoManualHint").hidden=!auto;
      for(const id of controls)get(id).disabled=!auto||!ok;
      const canImport=auto&&ok&&latest&&(!latest.last_cycle||latest.measurement_only)&&latest.status!=="applied"&&
        !(latest.measurement_only&&latest.status==="imported");
      get("wbAutoBefore").disabled=get("wbAutoAfter").disabled=get("wbAutoUnit").disabled=!canImport||!!pending;
      get("wbAutoVarBtn").disabled=get("wbAutoVarFile").disabled=!canImport;
      get("wbAutoVarCellBtn").disabled=get("wbAutoVarBtn").disabled||!!pending||!env.fetchVarDat||env.guest();
      get("wbAutoVarBtn").textContent=pending?"Apply imported cycle":`Import cycle VAR.DAT (${senseRange.label.replace("-","…")})`;
      for(const id of ["wbAutoBefore","wbAutoAfter"])get(id).max=get("wbAutoUnit").value==="F"?"2500":"1400";
      get("wbAutoMax").max=get("wbAutoMaxUnit").value==="F"?"2500":"1400";
      get("wbAutoAmbient").max=get("wbAutoMaxUnit").value==="F"?"140":"60";
      get("autoCooling").textContent=auto?cooling:"";
      get("wbAutoUseDwell").hidden=!auto||!proposal;get("wbAutoUseDwell").disabled=!ok||!proposal;
      if(proposal)get("wbAutoUseDwell").textContent=`Use proposed dwell (${proposal.seconds} s)`;
      get("wbAutoReading").max=get("wbAutoReadingUnit").value==="F"?"2500":"1400";
      get("emitBtn").textContent=auto?(cycle?(cycle.complete?"All cycles exported":
        `Export cycle ${cycle.cycle} · layers ${cycle.firstLayer}-${cycle.lastLayer}`):"Export Auto cycle"):
        "Export robot job";
      if(auto&&(!ok||!cycle||cycle.complete||chainLock))get("emitBtn").disabled=true;
      if(chainLock){

        get("wbAutoVarBtn").disabled=get("wbAutoVarCellBtn").disabled=get("wbAutoVarFile").disabled=true;

        get("wbAutoMax").disabled=get("wbAutoMaxUnit").disabled=true;
        get("emitBtn").dataset.reason=chainLock;
      }
      if(auto)get("emitRosBtn").disabled=true;
      get("autoNext").textContent=cycle?(cycle.complete?"No cycles left to export. Finish the run after the last cycle has run.":
        `Next cycle ${cycle.cycle}: layers ${cycle.firstLayer}-${cycle.lastLayer}, ${mm(cycle.step)} per layer.`):"Slice and check an LC build to prepare Auto cycles.";
      const h=Number(env.state().meta.params?.lh),n=cycle?cycle.lastLayer-cycle.firstLayer+1:0;
      get("autoWarning").textContent=cycle?.cycle===1&&n>0&&Number.isFinite(h)?
        `Cycle 1 predicts the top from Bead height (layer pitch) (${units()?.format(h)||h+" mm"}). A layer growing more than ${Number((75/n).toFixed(2))} % less than that misses its touches, and three misses in a row stop the job (alarm 8814); more than 50 % more and the wire may drag between touches. Set Bead height (layer pitch) to what your last wall really grew.`:"";
      get("autoSteps").textContent=latest?(latest.last_cycle?
        (latest.measurement_only?(latest.status==="imported"?"Final height recorded. Finish the run when recording is complete.":
          "Final cycle: complete the temperature pauses and touches, then import the final height here."):
          "This older final job has no touches. Its final height is unavailable."):latest.status==="applied"?"":
        `Run ${latest.job}. At each pause read the temperature, then press START. When it ends, save VAR.DAT and import it here.`):"";
      const fits=env.state().meta.layer_sense||[],info=latest?.summary||fits.filter(item=>Number.isFinite(item.growth_mm)).at(-1);
      get("autoFit").textContent=info?fitText(info):"";
      get("autoHold").hidden=!hold;get("autoHoldMessage").textContent=hold;

      const said=message.split("\n").filter(line=>!env.exportOnly?.(line)).join("\n");
      const blocked=env.blocked?.(),loud=!!said&&(state==="error"||state==="warning");
      const status=get("autoStatus");
      status.textContent=blocked?(loud&&said!==blocked?said+"\n"+blocked:blocked):said;
      const shownState=loud?state:blocked?"warning":said?state:"info";
      status.dataset.state=shownState;
      status.setAttribute("role",shownState==="error"?"alert":"status");
      units()?.sync();
      const emit=get("emitBtn"),ros=get("emitRosBtn");
      if(auto){
        if(!ok||!cycle||cycle.complete)emit.dataset.reason=!ok?unavailable():!cycle?
          "Slice and check an LC build to prepare Auto cycles.":"No cycles left to export. Finish the run after the last cycle has run.";
        else delete emit.dataset.reason;
        ros.dataset.reason="Auto cycles export .JBI only. Switch Build mode to Manual for ROS 2.";
      }else{
        delete emit.dataset.reason;delete ros.dataset.reason;
      }
      env.hints?.();
    }
    async function json(path,options){
      const response=await env.request(path,options),data=await response.json().catch(()=>null);
      if(!response.ok||!data?.ok)throw new Error(data?.error||`Auto cycle request failed (HTTP ${response.status}).`);
      return data;
    }
    async function refresh(reset=false){
      if(busy)return;
      if(reset)cycleRunId=null;
      const version=++refreshVersion;
      if(env.guest()){latest=null;pending=null;paint();return;}
      try{
        let data;
        if(cycleRunId){
          try{data=await json("/api/run?"+env.query({run:cycleRunId}));}
          catch{
            if(version!==refreshVersion)return;

            data=await json("/api/run");
            if(version!==refreshVersion)return;
            cycleRunId=null;
          }
        }else data=await json("/api/run");
        if(version!==refreshVersion)return;
        const id=data.active?.run||null;
        if(loaded&&id!==runId){pending=null;hold="";message="";state="info";}
        runId=id;loaded=true;loadError="";latest=data.active?.cycles?.at(-1)||null;
        if(!cycleRunId&&latest)cycleRunId=id;
        pending=!latest?.measurement_only&&latest?.status==="imported"&&Array.isArray(latest.records)?
          {records:latest.records,hits:latest.hits??null,base:latest.sense_base,
            flag_base:latest.flag_base,summary:latest.summary,
            note:latest.summary?.notes?.join(" ")||null}:null;
      }catch(e){if(version===refreshVersion){message=e.message;state="error";loadError=e.message||"the run list could not be loaded";}}
      paint();
      void coolingFit();
    }

    async function coolingFit(){
      const version=++coolingVersion,unit=get("wbAutoMaxUnit").value;
      const setpoint=get("wbAutoMax").value.trim();
      proposal=null;
      if(!enabled()||env.guest()){cooling="";paint();return;}
      if(!runId){cooling=env.state().meta.build_id?"Cooling fit: export cycle 1 to start this build's run.":
        "Cooling fit: start a run to record cooling measurements.";paint();return;}
      if(!setpoint){cooling="Enter Maximum interpass temperature to estimate the cooling pause.";paint();return;}
      try{
        const query=env.query({setpoint,unit,ambient:get("wbAutoAmbient").value.trim(),
          ...(cycleRunId?{run:cycleRunId}:{})});
        const data=await json("/api/run/cooling?"+query);
        if(version!==coolingVersion)return;
        const f=data.fit,p=data.proposal,deg=c=>`${Math.round(toUnit(c))} °${unit}`;
        const sheet=(data.basis||f.basis||p.basis)==="layer_decay",basis=sheet?"sheet cooling readings":"cycle temperature readings";
        const count=sheet?`${f.count} ${f.count===1?"row":"rows"}`:`${f.used.length} cycles`;
        cooling=`Cooling fit (${basis}, ${count}): time constant ${Math.round(f.tau_s)} s, RMS fit error ${(f.rms_c*(unit==="F"?1.8:1)).toFixed(1)} °${unit}`+
          `${f.valid?"":" (readings do not closely follow this cooling model)"}. Estimated cooling pause ${p.seconds} s, `+
          (sheet?"from ":"from a starting temperature like the last pre-cycle reading ")+
          `(${deg(p.start_c)}) to cool to ${deg(p.setpoint_c)}.`+
          (p.hold_s>0?` The ${sheet?"latest reading":"last post-cycle reading"} needs about ${p.hold_s} s more.`:"")+
          (p.notes.length?" Note: "+p.notes.join("; ")+".":"")+
          (sheet?" The next temperature reading must still meet the interpass limit.":
            " Pause times are not included in the fit, so it may underestimate cooling time. "+
            "The next temperature reading must still meet the interpass limit.");
        proposal=p;
      }catch(e){if(version===coolingVersion)cooling="Cooling fit: "+e.message;}
      if(version===coolingVersion)paint();
    }
    function temperature(id,unit){
      const field=get(id),value=Number(field.value),limit=unit==="F"?2500:1400;
      if(!field.value.trim()||!Number.isFinite(value)||value< -40||value>limit)
        throw new Error(`Enter a temperature from -40 to ${limit} °${unit}.`);
      return value;
    }
    function optionalTemperature(id,unit){
      return get(id).value.trim()===""?"":temperature(id,unit);
    }
    function options(){
      const error=units()?.error("wbAutoSpacing");if(error)throw new Error(error);
      const spacing=Number(get("wbAutoSpacing").value);
      if(!Number.isFinite(spacing)||spacing<5||spacing>100)throw new Error("Touch spacing: enter 5 to 100 mm.");
      if(sets().some(item=>item.step!==true))
        throw new Error("Auto cycles re-step every later layer; remove the manual layer touch sets first, or stay in Manual");
      const maximum=get("wbAutoMax").value.trim();
      return {spacing,...(maximum?{max_interpass:temperature("wbAutoMax",get("wbAutoMaxUnit").value),max_unit:get("wbAutoMaxUnit").value}:{})};
    }
    async function perform(start,step){
      if(!ready()){refuse(readyReason());return;}
      refreshVersion++;
      busy=true;message=start;state="info";
      if(start)env.outcome?.(start,"info");
      try{
        paint();
        const result=await step();
        if(typeof result==="string"){message=result;state="info";}
        else{message=result?.text||"";state=["error","warning","info"].includes(result?.state)?result.state:"info";}
      }
      catch(e){message=e.message;state="error";if(message.startsWith("Hold:")){hold=message;get("wbAutoReadingUnit").value=get("wbAutoMaxUnit").value;}}
      finally{busy=false;paint();env.changed?.();}
      if(message)env.outcome?.(message,state);
    }
    async function exportStep(chain){
      if(!chain)offerSend();
      const o={...options(),...(chain?.query||{})},result=await env.exportCycle(o,chain||null);
      const match=typeof result.run==="string"?result.run.match(/^\d{4}-\d{2}-\d{2}_[A-Z0-9](?:[A-Z0-9-]{0,22}[A-Z0-9])?_r(?:0[1-9]|[1-9][0-9]+)/):null;
      cycleRunId=match?.[0]||runId;
      latest={cycle:result.cycle,layers:[result.firstLayer,result.lastLayer],last_cycle:result.last_cycle,
        job:result.job,spacing_mm:o.spacing,status:"exported",measurement_only:result.last_cycle&&result.touches>0};
      pending=null;hold="";
      get("wbAutoBefore").value=get("wbAutoAfter").value="";
      const note=(result.notes?` Note: ${result.notes.replace(/\.+$/,"")}.`:"")+
        (result.archive==="failed"?" Server copy failed. Keep the downloaded file.":"")+
        (result.run==="failed"?" Run filing failed. Keep the downloaded file.":"");
      const layers=result.firstLayer===result.lastLayer?`layer ${result.firstLayer}`:`layers ${result.firstLayer}-${result.lastLayer}`;
      const touches=Number.isInteger(result.touches)?
        `${result.touches} touch${result.touches===1?"":"es"}`:"";
      if(!chain)offerSend(result);
      return {text:`${chain?"Filed":"Downloaded"} ${result.job}.JBI${result.runId?`, filed in run ${result.runId}`:""} as cycle ${result.cycle} `+
        `(${layers}${touches?`, ${touches}`:""}).${result.passes||""}${note}`,state:note?"warning":"info",result};
    }
    async function exportCycle(){
      if(chainLock){refuse(chainLock);return;}
      return perform("Preparing the cycle job…",async()=>{
        const {text,state}=await exportStep(null);
        return {text,state};
      });
    }


    async function chainStep(work){

      if(busy||env.busy()){const wait=new Error("Waiting for the workbench.");wait.retry=true;throw wait;}
      if(!enabled()||!available()){
        const why=new Error(!enabled()?"Choose Auto in Build mode first.":unavailable()||"Auto is not available for this build.");
        why.retry=modeReady()===false&&!env.guest();throw why;
      }
      busy=true;refreshVersion++;
      try{paint();return await work();}
      finally{busy=false;paint();env.changed?.();}
    }
    async function chainExport(query,attestation){
      const out=await exportStep({query,attestation});
      env.outcome?.(out.text,out.state);
      return {text:out.text,state:out.state,runId:out.result.runId,job:out.result.job,file:out.result.run};
    }


    const chainState=out=>{
      if(!Array.isArray(out.stops))return out;
      const unsaid=out.stops.filter(text=>!out.text.includes(text));
      return {...out,text:[out.text,...unsaid].join(" "),state:out.stops.length?"warning":"info"};
    };
    async function chainApply(){
      if(!pending)throw new Error("No imported cycle is waiting to be applied.");
      const out=await applyPending();
      env.outcome?.(out.text,out.state);
      return chainState(out);
    }
    async function chainImport(fetched){
      const out=await importCycle(cellFile(fetched),fetched.how,{deferApply:true});
      env.outcome?.(out.text,out.state);
      return chainState(out);
    }
    const chain={
      state:()=>({latest,pending,runId:cycleRunId||runId}),
      supported:()=>supported(),
      exportNext:(query,attestation)=>chainStep(()=>chainExport(query,attestation)),
      importFetched:fetched=>chainStep(()=>chainImport(fetched)),
      applyImported:()=>chainStep(()=>chainApply()),
      lock:reason=>{if(chainLock!==reason){chainLock=reason||"";paint();}},
      refresh:()=>refresh(),
    };
    async function applyPending(){
      const prior=sets();
      const note=pending.note?` ${pending.note}`:"";
      if(!prior.some(item=>item.step===true&&item.layer===latest.layers[1])){
        env.pause?.();

        const flags=Array.isArray(pending.hits)?
          {base:pending.base,flag_base:pending.flag_base,hits:pending.hits}:{};
        const values=[...prior,{layer:latest.layers[1],spacing:latest.spacing_mm,points:pending.records,step:true,...flags}];
        if(!await env.apply(JSON.stringify(values)))
          throw new Error("Cycle touches were imported but not applied. Review the placement message, then choose Apply imported cycle."+note);
      }
      const applied=await json("/api/run/cycle-applied?"+env.query({cycle:latest.cycle,
        ...(cycleRunId?{run:cycleRunId}:{})}),{method:"POST"});
      latest.status="applied";latest.summary=applied.summary||pending.summary;
      const warnings=latest.summary?.warnings||[],warning=!!pending.note||warnings.length>0;
      pending=null;
      env.refreshRun?.();
      return {text:`Cycle ${latest.cycle} touches applied.${note}`+
        (warnings.length?` Warning: ${warnings.join(" ")}`:"")+" Export the next cycle when the temperature allows it.",
        state:warning?"warning":"info",stops:applied.stage2_stops};
    }
    const file=get("wbAutoVarFile");
    get("wbAutoVarBtn").onclick=()=>{
      if(!ready()||chainLock){refuse(chainLock||readyReason());return;}
      if(!latest){refuse("Export a cycle with touches before importing VAR.DAT.");return;}
      if(latest.last_cycle&&!latest.measurement_only){refuse("The last cycle has no touches to import. When it has run, finish the run.");return;}
      if(latest.status==="applied"){refuse("Cycle "+latest.cycle+"'s touches are already applied. Export the next cycle.");return;}
      if(pending)return perform("Applying imported cycle…",applyPending);
      file.click();
    };
    async function importCycle(chosen,how="",{deferApply=false}={}){
      if(!latest)throw new Error("Export a cycle with touches before importing VAR.DAT.");
      if(latest.last_cycle&&!latest.measurement_only)throw new Error("The last cycle has no touches to import. When it has run, finish the run.");
      if(latest.status==="applied")throw new Error("Cycle "+latest.cycle+"'s touches are already applied. Export the next cycle.");
      if(latest.status!=="exported")throw new Error("Export a cycle with touches before importing VAR.DAT.");
      const unit=get("wbAutoUnit").value,before=optionalTemperature("wbAutoBefore",unit),after=optionalTemperature("wbAutoAfter",unit);
      const query={cycle:latest.cycle,...(before===""?{}:{t_before:before}),...(after===""?{}:{t_after:after}),unit,
        ...(cycleRunId?{run:cycleRunId}:{})};
      const body=await(chosen.arrayBuffer?chosen.arrayBuffer():chosen.text());
      if(env.guest())throw new Error("Sign in to use Auto cycles.");
      const imported=await json("/api/cycle-import?"+env.query(query),{method:"POST",body});
      if(env.guest())throw new Error("Sign in to use Auto cycles.");
      if(imported.measurement_only){
        latest.status="imported";latest.summary=imported.summary;pending=null;env.refreshRun?.();
        return {text:"Final touched height recorded. Finish the run when recording is complete."+(how?` ${how}.`:""),
          state:imported.summary?.warnings?.length?"warning":"info",stops:imported.stage2_stops};
      }
      pending=imported;
      latest.status="imported";latest.summary=pending.summary;

      if(deferApply){
        const warnings=[pending.note,...(pending.summary?.warnings||[])].filter(Boolean);
        env.refreshRun?.();
        return {text:[`Cycle ${latest.cycle} touches imported.`,how,...warnings].filter(Boolean).join(" "),
          state:warnings.length?"warning":"info",stops:imported.stage2_stops};
      }
      const applied=await applyPending();
      return {...applied,text:applied.text+(how?` ${how}.`:"")};
    }
    file.onchange=()=>{
      const chosen=file.files&&file.files[0];
      if(!chosen){file.value="";return Promise.resolve();}
      if(!ready()){file.value="";refuse(readyReason());return Promise.resolve();}
      return perform("Importing cycle touches and temperatures…",async()=>{
        try{return await importCycle(chosen);}
        finally{file.value="";}
      });
    };
    const cellButton=get("wbAutoVarCellBtn");
    cellButton.onclick=()=>{
      if(!ready()||chainLock){refuse(chainLock||readyReason());return;}
      if(!latest){refuse("Export a cycle with touches before importing VAR.DAT.");return;}
      if(latest.last_cycle&&!latest.measurement_only){refuse("The last cycle has no touches to import. When it has run, finish the run.");return;}
      if(latest.status==="applied"){refuse("Cycle "+latest.cycle+"'s touches are already applied. Export the next cycle.");return;}
      if(pending){refuse("Apply the imported cycle first.");return;}
      if(!env.fetchVarDat){refuse("Fetching from the cell is not available on this server.");return;}
      return perform("Fetching VAR.DAT from the cell…",async()=>{
        const fetched=await env.fetchVarDat(),reason=env.blocked?.();
        if(reason)throw new Error(reason);
        if(!enabled()||!supported()||env.guest()||env.busy()||!latest||(latest.last_cycle&&!latest.measurement_only)||latest.status!=="exported"||pending)
          throw new Error("The workbench changed while fetching from the cell. Fetch again.");
        message="Importing cycle touches and temperatures…";state="info";paint();
        return importCycle(cellFile(fetched),fetched.how);
      });
    };
    get("wbAutoReadingBtn").onclick=()=>perform("Recording temperature…",async()=>{
      const unit=get("wbAutoReadingUnit").value,value=temperature("wbAutoReading",unit);
      await json(cycleRunId?"/api/run/temperature?"+env.query({run:cycleRunId}):"/api/run/temperature",
        {method:"POST",headers:{"Content-Type":"application/json"},
        body:JSON.stringify({value,unit,stage:"before-weld",note:""})});
      get("wbAutoReading").value="";hold="";env.refreshRun?.();
      return `Recorded ${value} °${unit}. Export again to check the maximum interpass temperature.`;
    });
    get("wbAutoUseDwell").onclick=()=>{
      if(!proposal||!available())return;
      const field=get("wbInterpass");field.value=String(proposal.seconds);
      if(field.dispatchEvent)field.dispatchEvent(new Event("input"));else field.dispatch?.("input");
      env.changed?.();
      message=`Interpass dwell set to ${proposal.seconds} s for the next cycle export.`;state="info";paint();
    };
    for(const [id,value] of [["wbBuildManual","manual"],["wbBuildAuto","auto"]])get(id).addEventListener("change",()=>{
      if(!modeReady()||(value==="auto"&&!supported()))return;
      get("wbBuildMode").value=value;paint();env.changed?.();
      if(value==="auto")void refresh();
    });
    get("wbAutoMax").addEventListener("input",()=>rememberClear(get("wbAutoMax").value.trim()===""));
    for(const id of ["wbInterpassEvery","wbAutoSpacing","wbAutoMax","wbAutoMaxUnit","wbAutoUnit","wbAutoReadingUnit","wbAutoAmbient"]){
      const edited=()=>{
        if(id==="wbAutoMaxUnit")prefillAll();
        paint();if(id==="wbInterpassEvery")env.changed?.();
        if(["wbAutoMax","wbAutoMaxUnit","wbAutoAmbient"].includes(id))void coolingFit();
      };
      get(id).addEventListener("input",edited);get(id).addEventListener("change",edited);
    }
    get("wbFiller")?.addEventListener("change",()=>{prefillAll();paint();void coolingFit();});
    prefillAll();
    get("autoPanel").addEventListener("toggle",()=>{if(get("autoPanel").open&&!busy&&!env.busy())void refresh();});

    function dropLine(text){
      const lines=message.split("\n");
      if(!lines.includes(text))return;
      message=lines.filter(line=>line!==text).join("\n");
      if(!message)state="info";
      paint();
    }
    paint();
    return {paint,refresh,enabled,exportCycle,chain,dropLine};
  }
  root.WaamAuto={create};
})(typeof module==="object"&&module.exports?module.exports:window);
