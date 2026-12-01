(function(root){
  "use strict";



  function create(env){
    const get=id=>env.document.getElementById(id);
    const {offerSend,cellFile}=globalThis.WaamTouchJob.create(env,"layerSenseSend");
    const owner=()=>{if(env.guest?.())throw new Error("Sign in to import VAR.DAT.");};
    const fileBody=async file=>{const body=await (file.arrayBuffer?file.arrayBuffer():file.text());owner();return body;};
    const inputs=["wbSenseLayer","wbLayerSpacing","wbLayerSenseName"];
    const BASE=env.pvar("layer_sense").first,FLAG_BASE=env.pvar("layer_sense_flags").first;
    let busy=false,message="";
    function sets(){
      try{
        const raw=get("wbLayerSense").value||"[]",value=JSON.parse(raw),meta=env.state().meta;
        if(value?.schema==="fred-layer-history/1"){
          if(meta.params?.layer_sense===raw&&Array.isArray(meta.layer_sense_inputs)&&
             meta.layer_sense_inputs.length===value.count)return meta.layer_sense_inputs;
          return null;
        }
        return Array.isArray(value)?value:null;
      }
      catch(e){return null;}
    }
    function available(){
      const state=env.state();
      return sets()!==null&&state.meta.params?.cell_profile==="lc50s"&&state.meta.clearance_checked===true&&
        !env.busy()&&!env.guest?.()&&!env.draftError?.();
    }
    function ready(){return available()&&!busy;}
    function readyReason(){
      const meta=env.state().meta;
      if(env.guest?.())return "Sign in to touch layers.";
      const draft=env.draftError?.();
      if(draft)return draft;
      if(sets()===null)return "Reopen and check this build to load its saved touch history.";
      if(meta.params?.cell_profile!=="lc50s")return "Layer touches need an LC build with the cell on.";
      if(meta.clearance_checked!==true)return "Slice and check the build first.";
      if(env.busy())return "Wait for the current workbench request to finish. In Auto, layers are touched by the cycles.";
      if(busy)return "A layer touch request is still running.";
      return "Layer touches are not available for this build.";
    }
    const units=()=>env.units||root.waamUnits;
    const mm=value=>Number.isFinite(value)?`${value>=0?"+":""}${units()?.format(value)||value.toFixed(2)+" mm"}`:"—";
    const pvars=(base,count)=>`P${String(base).padStart(3,"0")}–P${String(base+count-1).padStart(3,"0")}`;
    function paint(){
      const ok=ready(),done=env.state().meta.layer_sense||[];
      for(const id of inputs)get(id).disabled=!ok;
      get("wbLayerSenseJobBtn").disabled=!ok||!env.layerSenseJob;
      const hint=get("layerSenseJobHint");
      if(hint){
        hint.textContent=!ok?readyReason():!env.layerSenseJob?"Layer touch export is not available on this server.":"";
        hint.hidden=!hint.textContent;
      }
      get("wbLayerVarDatBtn").disabled=get("wbLayerVarDatFile").disabled=!ok||!env.importVarDat||!env.layerSensePlan;
      get("wbLayerVarDatCellBtn").disabled=get("wbLayerVarDatBtn").disabled||!env.fetchVarDat||!!env.guest?.();
      get("wbLayerSenseClearBtn").disabled=!ok||!sets()?.length;
      get("layerSenseReadout").textContent=done.length?done.map(m=>
        `Layer ${m.layer}: ${m.touched??m.points} of ${m.planned??m.points} touched`+
        (m.missed?.length?` (missed ${m.missed.join(", ")})`:"")+`, top ${mm(m.mean_error_mm)} on average (${mm(m.error_range_mm[0])} to ${mm(m.error_range_mm[1])}), largest at ${m.worst}.`+
        (m.warnings?.length?` Warning: ${m.warnings.join(" ")}`:"")).join(" "):
        "No layer touched. Every layer is seated on the model.";
      get("layerSenseStatus").textContent=env.draftError?.()||message;
      units()?.sync();
    }
    function options(){
      const error=units()?.error("wbLayerSpacing");if(error)throw new Error(error);
      const layer=Number(get("wbSenseLayer").value),spacing=Number(get("wbLayerSpacing").value);
      if(!Number.isInteger(layer)||layer<0)throw new Error("Enter the layer to touch as a whole number from 0.");
      if(!Number.isFinite(spacing))throw new Error("Enter the space between touches in mm.");

      return {layer,spacing,name:get("wbLayerSenseName").value.trim()};
    }
    function refuse(reason){
      if(!reason)return;
      message=reason;paint();env.outcome?.(reason,"error");
    }
    function importReason(cell=false){
      if(!ready())return readyReason();
      if(!env.importVarDat)return "VAR.DAT import is not available on this server.";
      if(!env.layerSensePlan)return "Layer touch planning is not available on this server.";
      if(cell&&!env.fetchVarDat)return "Fetching from the cell is not available on this server.";
      return "Layer touch import is not available.";
    }
    async function run(start,step){
      paint();if(!ready()){refuse(readyReason());return;}
      busy=true;message=start;
      if(start)env.outcome?.(start,"info");
      let state="info";
      try{
        paint();
        const result=await step();
        if(typeof result==="string")message=result;
        else{message=result?.text||"";state=["error","warning","info"].includes(result?.state)?result.state:"info";}
      }
      catch(e){message=e?.message||"Layer touch request failed.";state="error";}
      finally{busy=false;paint();env.changed?.();}
      if(message)env.outcome?.(message,state);
    }
    get("wbLayerSenseJobBtn").onclick=()=>run("Preparing the layer touch job…",async()=>{
      offerSend();
      const o=options(),result=await env.layerSenseJob(o);
      if(result.base!==BASE||result.flag_base!==FLAG_BASE||result.layer!==o.layer)
        throw new Error("The touch job did not match the requested layer and registers.");
      const note=(result.archive==="failed"?" Server copy failed. Keep the downloaded file.":"")+
        (result.run==="failed"?" Run filing failed. Keep the downloaded file.":"");
      const saved=result.note?`Saved as ${result.job}.JBI (${result.note})`:`Downloaded ${result.job}.JBI`;
      offerSend(result);
      return {text:`${saved}${result.runId?`, filed in run ${result.runId}`:""} · ${result.count} touches on layer ${o.layer} (${pvars(BASE,result.count)}). `+
        `The job keeps going past a miss; 3 misses in a row stop it. Print through layer ${o.layer} first, and complete the owner’s step-by-step dry-run review before running it.${note}`,
        state:note?"warning":"info"};
    });
    async function importLayer(chosen,how=""){
      owner();
      const o=options(),prior=sets(),newest=prior[prior.length-1];
      if(newest&&o.layer<=newest.layer)throw new Error(`Touch sets must go up the part: the last one is layer ${newest.layer}.`);
      const plan=await env.layerSensePlan(o);
      owner();
      if(plan.base!==BASE||plan.flag_base!==FLAG_BASE)throw new Error("The touch plan did not match the expected registers.");
      const read=await env.importVarDat(await fileBody(chosen),plan.count,"layer-touch",plan.flag_base);
      owner();
      if(read.base!==BASE)throw new Error("The VAR.DAT import did not read the expected layer touch registers.");
      env.pause?.();
      const next=[...prior,{layer:o.layer,spacing:o.spacing,points:read.records,
        base:read.base,flag_base:plan.flag_base,hits:read.hits}];
      if(!await env.apply(JSON.stringify(next)))
        throw new Error("Layer touches were not applied. The previous build is unchanged. Review the placement message below.");
      const touched=read.hits.filter(Boolean).length;
      const warnings=env.state().meta.layer_sense?.at(-1)?.warnings;
      const warningList=Array.isArray(warnings)?warnings.filter(value=>typeof value==="string"&&value):[];
      const text=`Layer ${o.layer} touches imported from ${chosen.name} (${pvars(read.base,plan.count)}): ${touched} of ${plan.count} touched.`+
        (how?` ${how}.`:"")+(read.note?` ${read.note}`:"")+" "+
        "Every later layer is seated on the measured top; misses are left out."+
        (warningList.length?` Warning: ${warningList.join(" ")}`:"");
      return {text,state:read.note||warningList.length?"warning":"info"};
    }
    const file=get("wbLayerVarDatFile"),cellBtn=get("wbLayerVarDatCellBtn");
    get("wbLayerVarDatBtn").onclick=()=>{
      paint();
      if(get("wbLayerVarDatBtn").disabled){refuse(importReason());return;}
      file.click();
    };
    file.onchange=()=>{
      const chosen=file.files&&file.files[0];
      if(!chosen){file.value="";return Promise.resolve();}
      if(!ready()||!env.importVarDat||!env.layerSensePlan){file.value="";refuse(importReason());return Promise.resolve();}
      return run("Importing layer touches…",async()=>{
        try{return await importLayer(chosen);}
        finally{file.value="";}
      });
    };
    cellBtn.onclick=()=>{
      paint();if(cellBtn.disabled){refuse(importReason(true));return Promise.resolve();}
      return run("Fetching VAR.DAT from the cell…",async()=>{
        const fetched=await env.fetchVarDat();
        const blocking=env.draftError?.();
        if(blocking)throw new Error(blocking);
        if(!available()||!env.importVarDat||!env.layerSensePlan)
          throw new Error("The workbench changed while fetching from the cell. Fetch again.");
        message="Importing layer touches…";paint();
        return await importLayer(cellFile(fetched),fetched.how);
      });
    };
    get("wbLayerSenseClearBtn").onclick=()=>run("Removing the last layer touch set…",async()=>{
      const prior=sets(),removed=prior[prior.length-1];
      if(!removed)return "";
      const rest=prior.slice(0,-1);
      if(!await env.apply(rest.length?JSON.stringify(rest):""))
        throw new Error("The touch set was not removed. The previous build is unchanged.");
      return `Removed the layer ${removed.layer} touch set.`;
    });
    for(const id of inputs)get(id).addEventListener("input",()=>{message="";paint();});
    paint();
    return {paint,sets};
  }
  root.WaamLayerSense={create};
})(typeof module==="object"&&module.exports?module.exports:window);
