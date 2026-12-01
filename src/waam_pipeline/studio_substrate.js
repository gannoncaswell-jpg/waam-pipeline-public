(function(root){
  "use strict";
  function record(rows, ctwd, options){
    const corners=rows.map((row,i)=>{
      const tokens=row.pulses.trim().split(/[\s,;]+/);
      if(tokens.length!==6 || tokens.some(v=>!/^[-+]?\d+$/.test(v) || !Number.isSafeInteger(Number(v))))
        throw new Error(`Corner ${i+1}: enter six whole PULSE values in S, L, U, R, B, T order.`);
      const distance=Number(row.distance);
      if(!row.distance.trim() || !Number.isFinite(distance) || distance<0 || distance>100)
        throw new Error(`Corner ${i+1}: enter a contact-tip gap from 0 to 100 mm.`);
      return {pulses:tokens.map(Number),tip_distance_mm:distance};
    });
    if(!Number.isFinite(ctwd)||ctwd<=0) throw new Error("The cell profile's contact-tip distance is unavailable.");
    const result={version:1,frame:"lc50s_tool0_pulse",weld_ctwd_mm:ctwd,corners};
    if(options){
      if(!["normal","vertical","torch"].includes(options.gap_direction))
        throw new Error("Choose the direction in which the contact-tip gap was measured.");
      const offset=Number(options.tool0_tip_offset_mm);
      if(String(options.tool0_tip_offset_mm??"").trim()==="" || !Number.isFinite(offset) || offset< -100 || offset>100){
        const error=new Error("Tool setup required: enter the verified contact-tip to TOOL 0 distance from -100 to 100 mm. If it is unknown, have the calibration owner measure it before applying the surface.");
        error.field="wbTool0TipOffset";throw error;
      }
      Object.assign(result,{version:2,gap_direction:options.gap_direction,tool0_tip_offset_mm:offset});
    }
    return result;
  }
  function create(env){
    const get=id=>env.document.getElementById(id);
    const {offerSend,cellFile}=globalThis.WaamTouchJob.create(env,"senseSend");
    const cornerRange=env.pvar("plate_corners"),senseRange=env.pvar("plate_sense");
    const units=()=>env.units||root.waamUnits;
    const mm=(value,digits=2)=>Number.isFinite(value)?(units()?.format(value,"length",digits)||`${value.toFixed(digits)} mm`):"—";
    const number=(value,digits=2)=>units()?.number(value,"length",digits)||value.toFixed(digits);
    const label=()=>units()?.label()||"mm";


    const cornerOffsetText=fit=>{
      const offsets=fit?.corner_offsets_mm,mean=fit?.corner_offset_mean_mm;
      if(!Array.isArray(offsets)||offsets.length!==4||!offsets.every(Number.isFinite)||!Number.isFinite(mean))return "";
      const signed=value=>(value>0?"+":"")+mm(value,2);
      return ` Corners vs touch fit: ${signed(mean)} on average (${signed(Math.min(...offsets))} to ${signed(Math.max(...offsets))}). `+
        "Corner heights are not used for Z. If this moves from its usual value, every touch moved together: check the search speed and stick-out.";
    };
    const fileBody=file=>file.arrayBuffer?file.arrayBuffer():file.text();
    const fields=["wbSubstrateGapDirection","wbTool0TipOffset",...Array.from({length:4},(_,i)=>["wbCorner"+(i+1),"wbTipGap"+(i+1)]).flat()];
    const senseFields=["wbSenseLayout","wbSenseFit","wbSenseSpacing","wbSenseInset","wbSensePoints","wbSenseName"];
    const touch=get("wbTouchCorners");
    let restoredRecord=null,restoredValues=null;


    let applying=false,registeredRaw=null,plateData=null,accepted=null,registration=null,dirty=false,message="",cornerBusy=false,cornerFetchMessage="",senseBusy=false,senseMessage="",senseJob=null;
    const blocked=()=>env.blocked?.()||"";

    function resetNote(ok){
      const reset=Array.isArray(ok?.reset)?ok.reset:[],xy=["x","y"].filter(key=>reset.includes(key));
      const names=[xy.length===2?"X/Y offsets":xy.length?xy[0].toUpperCase()+" offset":"",
        reset.includes("yaw")?"rotation":"",reset.includes("z")?"Lift-off gap":""].filter(Boolean);
      if(!names.length)return "";
      const list=names.length>1?names.slice(0,-1).join(", ")+" and "+names.at(-1):names[0];
      return ` ${list[0].toUpperCase()+list.slice(1)} ${names.length>1||xy.length===2?"were":"was"} reset to 0 for the new plate.`;
    }
    function cellCheck(){
      const gen=env.state().meta.gen,raw=env.state().meta.params?.substrate_registration;
      return ()=>{
        if(env.guest?.()||blocked()||gen!==env.state().meta.gen||raw!==env.state().meta.params?.substrate_registration)
          throw new Error("The workbench changed while fetching from the cell. Fetch again.");
      };
    }
    function cornerCheck(check=()=>{}){
      const entries=()=>JSON.stringify([...fields.map(id=>get(id).value),touching()]);
      const before=entries();
      return ()=>{
        check();
        if(entries()!==before)
          throw new Error("Corner entries changed during import. Your edits were kept; fetch or choose the file again.");
      };
    }


    function pending(){return dirty||(!!env.state().meta.registration_pending&&registeredRaw===null);}
    function error(){return pending()?"Substrate registration is pending. In 1 Setup › Measured surface setup, click Calculate & apply surface with the corner entries, or Clear measured surface, before checking or exporting the build. Save setup can retain unfinished entries.":"";}
    function touching(){return !!touch?.checked;}
    function surfaceRecord(){
      if(!registration)return null;
      const {sensed,...base}=registration;
      return {...base,version:2};
    }
    function surfaceKey(){return JSON.stringify(surfaceRecord());}

    function stable(value){
      return JSON.stringify(value,(_key,item)=>item&&typeof item==="object"&&!Array.isArray(item)?
        Object.fromEntries(Object.keys(item).sort().map(key=>[key,item[key]])):item);
    }




    function registeredOnly(raw,plate=null){
      registration=null;
      try{registration=raw?JSON.parse(raw):null;}catch(_){                                                    }
      registeredRaw=accepted=raw;plateData=raw?plate:null;
    }

    function onCheckedSurface(){
      return registeredRaw===null&&!!accepted&&sameRecord(accepted,env.state().meta.params?.substrate_registration||"");
    }

    function plateState(){return pending()||registeredRaw===null?null:registeredRaw?"registered":"cleared";}
    function sameRecord(a,b){
      try{return stable(JSON.parse(a))===stable(JSON.parse(b));}catch(_){return a===b;}
    }


    function holdAttempted(attempted){
      if(attempted&&env.state().meta.build_id&&String(env.savedRegistration?.()||"")===attempted)accepted=attempted;
    }
    function keepSaved(built){
      return built&&registration&&stable(built)===stable(surfaceRecord())?structuredClone(registration):built;
    }
    function cornerAvailable(){return !env.busy()&&!senseBusy&&!blocked()&&!!env.importVarDat;}
    function senseAvailable(){
      return !!env.state().meta.substrate?.gap_direction&&[2,3].includes(registration?.version)&&onCheckedSurface()&&
        !pending()&&!env.busy()&&!env.guest?.()&&!blocked();
    }
    function senseReady(){return senseAvailable()&&!senseBusy;}
    function outcome(text,state){if(text)env.outcome?.(text,state);}
    function cornerOutcome(text,state){
      const status=get("substrateImportStatus");
      if(status){status.textContent=text;status.hidden=!text;}
      outcome(text,state);
    }
    function senseReason(importing=false,cell=false){
      const reason=blocked();
      if(reason)return reason;
      if(pending())return error();
      if(env.busy())return "Wait for the current workbench request to finish.";
      if(env.guest?.())return "Sign in to export robot programs.";
      if(!env.state().meta.substrate?.gap_direction||![2,3].includes(registration?.version))
        return "Calculate & apply the surface from its corners first.";
      if(!onCheckedSurface())return "Slice & check with this surface before sensing it.";
      if(senseBusy)return "A sense request is still running.";
      if(importing&&!env.importVarDat)return "VAR.DAT import is not available on this server.";
      if(cell&&!env.fetchVarDat)return "Fetching from the cell is not available on this server.";
      if(!importing&&!env.senseJob)return "Sense job export is not available on this server.";
      return "Sense is not available.";
    }
    function cornerReason(cell=false){
      const reason=blocked();
      if(reason)return reason;
      if(env.busy())return "Wait for the current workbench request to finish.";
      if(cell&&env.guest?.())return "Sign in to fetch VAR.DAT from the cell.";
      if(senseBusy)return "Wait for the current sense request to finish.";
      if(cornerBusy)return "A plate-corner import is still running.";
      if(!env.importVarDat)return "VAR.DAT import is not available on this server.";
      if(cell&&!env.fetchVarDat)return "Fetching from the cell is not available on this server.";
      return "Plate-corner import is not available.";
    }
    function refuseSense(reason){
      if(!reason)return;
      senseMessage=reason;paint();outcome(reason,"error");
    }
    function refuseCorner(reason){
      if(!reason)return;
      message=reason;paint();cornerOutcome(reason,"error");
    }
    function senseCount(value){
      const count=Number(value);
      if(!Number.isInteger(count)||count<2||count>senseRange.size)
        throw new Error(`Enter a sensed touch count from 2 to ${senseRange.size}.`);
      return count;
    }
    const pvars=(base,count)=>`P${String(base).padStart(3,"0")}–P${String(base+count-1).padStart(3,"0")}`;


    function syncTouch(){
      const on=touching();
      if(on)get("wbSubstrateGapDirection").value="torch";
      for(let i=1;i<=4;i++){
        const gap=get("wbTipGap"+i);gap.readOnly=on;
        if(on)gap.value=get("wbTool0TipOffset").value.trim();
      }
    }
    function remember(){
      try{env.storage?.setItem(env.storageKey,JSON.stringify({gen:env.state().meta.gen,pending:dirty,message,touch:touching(),values:Object.fromEntries(fields.map(id=>[id,get(id).value])),
        senseJob,senseRegistration:surfaceKey(),senseValues:Object.fromEntries(senseFields.map(id=>[id,get(id).value]))}));}catch(e){}
    }
    function changed(){remember();paint();env.changed?.();}
    function paint(){
      const state=env.state(), params=state.meta.params||{};




      const cell=Object.keys(params).length||!state.meta.build_id?params.cell_profile:get("wbCellProfile")?.value;
      const allowed=cell==="lc50s";
      const checkedRaw=params.substrate_registration||"";


      const holds=env.savedRegistration?.()??null;
      const savedRaw=typeof holds==="string"&&holds&&!sameRecord(holds,checkedRaw)?holds:"";
      const savedCleared=holds===""&&!!checkedRaw;


      if(registeredRaw!==null&&(registeredRaw?!!checkedRaw&&sameRecord(checkedRaw,registeredRaw):!checkedRaw)){
        if(registeredRaw)message="";
        registeredRaw=null;plateData=null;
      }
      const raw=registeredRaw??(savedCleared?"":savedRaw||checkedRaw);

      const data=registeredRaw!==null?plateData:raw&&sameRecord(raw,checkedRaw)?state.meta.substrate:null;
      const seated=!!data&&data===state.meta.substrate;
      const active=!!raw;

      const checkRegistered=!!savedRaw&&registeredRaw===null&&env.registeredByCheck?.()===true;
      const writeBlocked=!!blocked();
      get("registerSubstrate").disabled=env.busy()||senseBusy||applying||writeBlocked||!allowed;
      get("clearSubstrate").disabled=env.busy()||senseBusy||applying||writeBlocked||(!active&&!pending());
      get("wbVarDatBtn").disabled=get("wbVarDatFile").disabled=
        env.busy()||senseBusy||cornerBusy||writeBlocked||!env.importVarDat;
      get("wbVarDatCellBtn").disabled=get("wbVarDatBtn").disabled||!env.fetchVarDat||!!env.guest?.();
      get("registrationCtwd").textContent=Number.isFinite(state.meta.registration_ctwd_mm)?mm(state.meta.registration_ctwd_mm):"Unavailable";

      if(raw!==accepted&&!applying){
        const previous=surfaceKey();
        accepted=raw;dirty=false;message="";
        cornerOutcome("","info");
        get("wbTool0TipOffset").removeAttribute("aria-invalid");get("substrateToolOffsetError").hidden=true;
        registration=null;
        try{registration=JSON.parse(raw);}catch(e){}
        get("wbSenseFit").value=registration?.sensed?.fit||"smooth";
        if(previous!==surfaceKey()){senseJob=null;senseMessage="";}
        get("wbSubstrateGapDirection").value=registration?(registration.gap_direction||"vertical"):"normal";
        get("wbTool0TipOffset").value=registration?.tool0_tip_offset_mm===undefined?"":String(registration.tool0_tip_offset_mm);
        for(let i=1;i<=4;i++){
          const row=registration?.corners[i-1];
          get("wbCorner"+i).value=row?row.pulses.join(", "):"";
          get("wbTipGap"+i).value=row?String(row.tip_distance_mm):"";
        }
        if(touch)touch.checked=registration?.gap_direction==="torch"&&
          registration.corners.every(row=>row.tip_distance_mm===registration.tool0_tip_offset_mm);
        syncTouch();
      }
      const sensed=seated&&registration?.version===3;
      const fit=registration?.version===3?data?.sensed||null:null;
      get("substrateIntro").textContent=sensed?"The part is seated on the sensed surface. Review the fit and footprint below.":allowed?"Enter four PULSE readings and ruler gaps. Calculate the surface height and footprint, then seat the part automatically.":"Select the LC50S cell, then record four corners.";
      const tilts=data?.torch_tilt_deg;
      const tiltText=tilts?.length?` Recorded torch tilt ${Math.min(...tilts).toFixed(2)}–${Math.max(...tilts).toFixed(2)}° from vertical.`:"";
      const needsSetup=!get("wbTool0TipOffset").value.trim();
      get("substrateToolSetupStatus").textContent=needsSetup?"One-time tool setup required: add the verified TOOL 0 tip distance in Measurement & tool setup.":"Tool distance entered. Confirm it belongs to the current TOOL 0 calibration.";
      const direction=get("wbSubstrateGapDirection").value;
      get("substrateGapHint").textContent=touching()?"The wire tip touched each corner, so each gap is the TOOL 0 distance along the wire axis.":direction==="normal"?"Measure each gap perpendicular to the substrate, from the metal contact tip to the top surface.":direction==="vertical"?"Measure each gap straight down vertically, from the metal contact tip to the top surface.":"Measure each gap along the wire axis, from the metal contact tip to the top surface.";
      const setup=data?.surface_setup;
      const range=values=>Array.isArray(values)&&values.length===2&&values.every(Number.isFinite)?`${number(values[0])} to ${number(values[1])} ${label()}`:"—";
      const bounds=setup?.bounds_xy_from_platter_center_mm;
      get("substrateReadout").dataset.state=pending()?"pending":data?"ready":"empty";
      get("substrateReadoutState").textContent=pending()?(data?"Previous surface · changes not applied":"Changes not applied · surface pending"):
        registeredRaw===""||savedCleared?"Surface cleared · not checked with the part yet":
        registeredRaw!==null||savedRaw&&!state.meta.build_id?"Plate registered · not checked with the part yet":
        checkRegistered?"Plate registered · the part still needs a placement that fits":
        savedRaw?"Saved surface · not checked with the part yet":
        sensed?"Part seated on sensed surface":data?"Surface ready":"Surface not calculated";
      get("substrateHeight").textContent=mm(setup?.center_height_above_platter_mm);
      get("substrateHeightRange").textContent=range(setup?.height_range_above_platter_mm);
      get("substrateCoverageX").textContent=range(bounds?[bounds.min[0],bounds.max[0]]:null);
      get("substrateCoverageY").textContent=range(bounds?[bounds.min[1],bounds.max[1]]:null);
      get("substrateFootprint").textContent=data?`${data.size_mm.map(v=>number(v,1)).join(" × ")} ${label()}`:"—";
      const banded=data?.surface_fit?.model==="sensed"?null:data?.surface_fit;
      get("substrateFitDetails").textContent=data?
        `${pending()?"Previous surface. ":""}Tilt ${data.tilt_deg.toFixed(2)}°. ${fit?.fit==="interpolated"?"Largest deviation from smooth fit":"Maximum fit error"} ${mm(data.max_residual_mm,3)}${banded?` (band ${mm(banded.band_mm,1)})`:""}. `+
        (banded?.model==="bilinear"?`Every layer follows the measured surface; CTWD held within ±${mm(banded.chord_tol_mm??.05)}. `:
          banded?"Flat within the surface tolerance; seated on the fitted plane. ":"")+
        `Thickness ${mm(data.thickness_mm)}.`+tiltText:"Available after calculation.";
      get("substrateStatus").textContent=blocked()||cornerFetchMessage||message||(pending()?error():
        registeredRaw===""||savedCleared?"Surface cleared. Slice & check checks the part without it.":
        registeredRaw!==null||savedRaw&&!state.meta.build_id?"Plate registered. Slice & check seats the part on it.":
        checkRegistered?"Plate registered. The last check stopped at the part: fix it in Place.":
        savedRaw&&registeredRaw===null?"This build holds the surface above. Slice & check seats the part on it.":data?
        (sensed?"Surface ready. The part is seated on the sensed surface. Review its height and footprint below.":"Surface ready. The part is seated on the measured surface. Review its height and footprint below."):"Enter the four corners to calculate the surface.");

      const next=get("substrateNextSlice");
      if(next)next.hidden=!(state.meta.build_id&&plateState()==="registered"&&!writeBlocked&&!cornerFetchMessage);
      const ready=senseReady();


      const editSense=allowed&&!env.guest?.()&&!writeBlocked&&!env.busy()&&!senseBusy&&!cornerBusy&&!applying;
      for(const id of senseFields)get(id).disabled=!editSense;
      get("wbSenseJobBtn").disabled=!ready||!env.senseJob;
      const reason=get("wbSenseJobBtn").disabled?senseReason():"";
      for(const id of ["senseJobHint","senseSetupHint"]){
        const hint=get(id);if(hint){hint.textContent=reason;hint.hidden=!reason;}
      }
      get("wbSenseVarDatBtn").disabled=get("wbSenseVarDatFile").disabled=!ready||!env.importVarDat;
      get("wbSenseVarDatCellBtn").disabled=get("wbSenseVarDatBtn").disabled||!env.fetchVarDat||!!env.guest?.();
      get("wbSenseClearBtn").disabled=!ready||!sensed;
      const precise=value=>mm(value,3);
      get("senseReadout").textContent=fit?
        `${fit.points} points · ${fit.fit} fit. `+(fit.fit==="interpolated"?
          `Maximum facet slope ${fit.max_facet_slope_deg.toFixed(2)}°. RMS deviation from smooth fit ${precise(fit.rms_residual_mm)}. Largest deviation from smooth fit ${precise(fit.max_residual_mm)}. `:
          `RMS residual ${precise(fit.rms_residual_mm)}. Maximum residual ${precise(fit.max_residual_mm)}. `)+
        `Worst point: ${fit.worst}. Height range: ${fit.height_range_mm.map(v=>number(v,3)).join(" to ")} ${label()}.`+
        cornerOffsetText(fit):"Not sensed";
      get("senseStatus").textContent=blocked()||senseMessage||(registration?.version===3&&data?`Sensed touches: ${pvars(registration.sensed.base,registration.sensed.points.length)}.`:"Not sensed");
      units()?.sync();
    }
    async function apply(clear=false){
      if(blocked()){paint();return false;}
      if(env.busy()||senseBusy||applying)return false;
      dirty=true;message="Substrate registration is pending.";changed();
      let attempted=null;applying=true;
      try{
        if(!clear)for(const id of ["wbTool0TipOffset",...Array.from({length:4},(_,i)=>"wbTipGap"+(i+1))]){
          const message=units()?.error(id);
          if(message){const failure=new Error(message);failure.field=id;throw failure;}
        }
        if(!clear&&touching()&&!get("wbTool0TipOffset").value.trim()){
          const error=new Error("Wire tip touching uses the TOOL 0 distance as every gap. Tool setup required: enter the verified contact-tip to TOOL 0 distance.");
          error.field="wbTool0TipOffset";throw error;
        }
        const raw=clear?"":JSON.stringify(keepSaved(record(Array.from({length:4},(_,i)=>({pulses:get("wbCorner"+(i+1)).value,distance:get("wbTipGap"+(i+1)).value})),env.state().meta.registration_ctwd_mm,
          {gap_direction:get("wbSubstrateGapDirection").value,tool0_tip_offset_mm:get("wbTool0TipOffset").value})));
        attempted=raw;


        let applied=null;try{applied=JSON.parse(env.state().meta.params?.substrate_registration||"null");}catch(_){          }
        const same=!clear&&!!applied?.sensed&&stable(JSON.parse(raw))===stable(applied);

        const ok=await env.apply(raw,same?{preservePlacement:true}:undefined);
        if(ok){

          const resolved=typeof ok.raw==="string"?ok.raw:raw;
          dirty=false;registeredOnly(resolved,ok.plate||null);

          if(clear||!sameRecord(resolved,raw))accepted=null;
          applying=false;changed();
          message=(!resolved?"Surface cleared. Slice & check checks the part without it.":
            clear?"This build's setup supplies the surface, so it stays registered. Slice & check seats the part on it.":
            "Plate registered. Slice & check seats the part on it.")+resetNote(ok);
          changed();
          return ok;
        }
        dirty=true;holdAttempted(raw);message="Registration was not applied. Saving and export are blocked.";
        applying=false;
        changed();
        return ok;
      }catch(error){
        applying=false;holdAttempted(attempted);dirty=true;message=error.message;changed();
        if(error.field==="wbTool0TipOffset"){
          get("substrateToolSetup").open=true;
          get("substrateToolOffsetError").hidden=false;
          get("substrateToolOffsetError").textContent=error.message;
          get(error.field).setAttribute("aria-invalid","true");
        }
        if(error.field){units()?.feedback(get(error.field),error.message);if(units())units().focus(get(error.field));else get(error.field).focus();}
        return false;
      }
    }
    get("registerSubstrate").onclick=()=>apply();
    get("clearSubstrate").onclick=()=>apply(true);
    const nextSlice=get("substrateNextSlice");
    if(nextSlice)nextSlice.onclick=()=>env.openSlice?.();
    for(const id of fields)get(id).addEventListener("input",()=>{
      env.pause();dirty=true;message="Measurements changed. Save setup can retain them now. Calculate & apply surface before using them with the build.";
      if(id==="wbTool0TipOffset"){
        get(id).removeAttribute("aria-invalid");get("substrateToolOffsetError").hidden=true;
      }

      if(id==="wbSubstrateGapDirection"&&touching()&&get(id).value!=="torch")touch.checked=false;
      syncTouch();
      changed();
    });
    touch?.addEventListener("change",()=>{
      env.pause();dirty=true;syncTouch();
      message=touching()?"Each gap is the TOOL 0 distance along the wire. Save setup can retain it; Calculate & apply surface before using it with the build.":
        "Enter each ruler gap, then Calculate & apply surface. Save setup can retain unfinished entries.";
      changed();
    });
    const varDatBtn=get("wbVarDatBtn"),varDatFile=get("wbVarDatFile"),varDatCellBtn=get("wbVarDatCellBtn");
    async function importCorners(file,check=()=>{},how=""){
      if(!file){varDatFile.value="";paint();return false;}
      if(!cornerAvailable()||cornerBusy){varDatFile.value="";refuseCorner(cornerReason());return false;}
      cornerBusy=true;
      cornerOutcome("Importing plate corners…","info");
      try{
        paint();
        check=cornerCheck(check);
        const body=await fileBody(file);check();
        const result=await env.importVarDat(body,cornerRange.size,"plate-corners");check();
        for(let i=0;i<cornerRange.size;i++) get("wbCorner"+(i+1)).value=result.records[i].join(", ");
        env.pause();dirty=true;
        message=`Corners filled from ${file.name} (${pvars(result.base,cornerRange.size)}).`+
          (how?` ${how}.`:"")+(result.note?` ${result.note}`:"")+
          " Enter the four ruler gaps, then Calculate & apply surface.";
        changed();cornerOutcome(message,result.note?"warning":"info");return true;
      }catch(e){message="VAR.DAT import: "+(e?.message||"Import failed.");changed();cornerOutcome(message,"error");return false;}
      finally{cornerBusy=false;varDatFile.value="";paint();}
    }
    if(varDatBtn && varDatFile && varDatCellBtn && env.importVarDat){
      varDatBtn.onclick=()=>{paint();if(varDatBtn.disabled){refuseCorner(cornerReason());return;}varDatFile.click();};
      varDatFile.onchange=()=>importCorners(varDatFile.files&&varDatFile.files[0]);
      varDatCellBtn.onclick=async()=>{
        if(cornerBusy){refuseCorner(cornerReason(true));return false;}
        try{
          paint();if(varDatCellBtn.disabled){refuseCorner(cornerReason(true));return false;}
          const check=cornerCheck(cellCheck());
          cornerBusy=true;cornerFetchMessage="Fetching VAR.DAT from the cell…";
          paint();cornerOutcome(cornerFetchMessage,"info");
          const fetched=await env.fetchVarDat();
          if(blocked()){const reason=blocked();message="";cornerOutcome(reason,"error");return false;}
          if(!cornerAvailable()||env.guest?.()){
            message="The workbench changed while fetching from the cell. Fetch again.";cornerOutcome(message,"error");return false;
          }
          check();cornerBusy=false;cornerFetchMessage="";
          return await importCorners(cellFile(fetched),check,fetched.how);
        }catch(e){message="VAR.DAT import: "+(e?.message||"Import failed.");cornerOutcome(message,"error");return false;}
        finally{cornerBusy=false;cornerFetchMessage="";paint();}
      };
    }
    for(const id of senseFields)get(id).addEventListener("input",()=>{remember();paint();});
    get("wbSenseJobBtn").onclick=async()=>{
      paint();if(!senseReady()||!env.senseJob){refuseSense(senseReason());return;}
      offerSend();
      senseBusy=true;senseMessage="Preparing the sense job…";outcome(senseMessage,"info");paint();
      let state="info";
      try{
        for(const id of ["wbSenseSpacing","wbSenseInset"]){const error=units()?.error(id);if(error)throw new Error(error);}
        const options={...env.senseParams?.(),layout:get("wbSenseLayout").value,spacing:get("wbSenseSpacing").value,inset:get("wbSenseInset").value,
          points:senseCount(get("wbSensePoints").value),name:get("wbSenseName").value.trim()};
        const key=surfaceKey(),result=await env.senseJob(key,options);
        const count=senseCount(result.count);
        if(result.base!==senseRange.first)
          throw new Error(`The sense job did not report results in ${senseRange.label.replace("-","–")}.`);
        if(key!==surfaceKey())throw new Error("The registered surface changed. Download a new sense job.");
        senseJob={count,base:result.base,layout:options.layout};
        const saved=result.note?`Saved as ${result.job}.JBI (${result.note})`:`Downloaded ${result.job}.JBI`;
        senseMessage=`${saved}${result.runId?`, filed in run ${result.runId}`:""} · ${count} touches (${pvars(result.base,count)}). Complete the owner’s step-by-step dry-run review before running it.`;
        if(result.archive==="failed")senseMessage+=" Server copy failed. Keep the downloaded file.";
        if(result.run==="failed")senseMessage+=" Run filing failed. Keep the downloaded file.";
        if(result.archive==="failed"||result.run==="failed")state="warning";
        offerSend(result);
      }catch(e){senseMessage=e?.message||"Sense job request failed.";state="error";}
      finally{senseBusy=false;changed();}
      outcome(senseMessage,state);
    };
    const senseFile=get("wbSenseVarDatFile"),senseCellBtn=get("wbSenseVarDatCellBtn");
    get("wbSenseVarDatBtn").onclick=()=>{
      paint();
      if(!senseReady()||!env.importVarDat){refuseSense(senseReason(true));return;}
      senseFile.click();
    };
    async function importSense(file,check=()=>{},how=""){
      paint();
      if(!file){senseFile.value="";return;}
      if(!senseReady()||!env.importVarDat){senseFile.value="";refuseSense(senseReason(true));return;}
      const prior=accepted,base=surfaceRecord(),fit=get("wbSenseFit").value;
      const preservePlacement=(senseJob?.layout??get("wbSenseLayout").value)==="path";
      senseBusy=true;senseMessage="Importing sensed touches…";
      outcome(senseMessage,"info");
      let state="info";
      try{
        paint();
        const count=senseCount(senseJob?.count??get("wbSensePoints").value);
        const body=await fileBody(file);check();
        const result=await env.importVarDat(body,count,"plate-sense");check();
        if(prior!==env.state().meta.params?.substrate_registration||pending()||env.busy()||env.guest?.())
          throw new Error("The surface changed during import. Review it, then import the sensed touches again.");
        env.pause();
        const sensedRaw=JSON.stringify({...base,version:3,sensed:{base:result.base,points:result.records,fit,height_source:"touches"}});
        const ok=await env.apply(sensedRaw,{preservePlacement});
        if(!ok)throw new Error("Sensed touches were not applied.");
        registeredOnly(sensedRaw,ok.plate||null);
        senseMessage=`Sensed touches imported from ${file.name} (${pvars(result.base,count)}).`+
          (how?` ${how}.`:"")+(result.note?` ${result.note}`:"")+
          " Sensed surface registered. Slice & check seats the part on it."+resetNote(ok);
        if(result.note)state="warning";
      }catch(e){senseMessage=e?.message||"Sensed-touch import failed.";state="error";}
      finally{senseBusy=false;senseFile.value="";changed();}
      outcome(senseMessage,state);
    }
    senseFile.onchange=()=>importSense(senseFile.files&&senseFile.files[0]);
    senseCellBtn.onclick=async()=>{
      if(senseBusy){refuseSense(senseReason(true,true));return false;}
      try{
        paint();if(senseCellBtn.disabled){refuseSense(senseReason(true,true));return false;}
        const check=cellCheck();
        senseBusy=true;senseMessage="Fetching VAR.DAT from the cell…";
        paint();outcome(senseMessage,"info");
        const fetched=await env.fetchVarDat();
        if(blocked()){const reason=blocked();senseMessage="";outcome(reason,"error");return false;}
        if(!senseAvailable()||!env.importVarDat){
          senseMessage="The workbench changed while fetching from the cell. Fetch again.";outcome(senseMessage,"error");return false;
        }
        check();senseBusy=false;senseMessage="";
        return await importSense(cellFile(fetched),check,fetched.how);
      }catch(e){senseMessage=e?.message||"Sensed-touch import failed.";outcome(senseMessage,"error");return false;}
      finally{senseBusy=false;paint();}
    };
    get("wbSenseClearBtn").onclick=async()=>{
      paint();if(!senseReady()||registration.version!==3)return;
      senseBusy=true;senseMessage="Removing sensed touches…";paint();
      try{
        env.pause();
        const raw=JSON.stringify(surfaceRecord()),ok=await env.apply(raw);
        if(!ok)throw new Error("Sensed touches were not removed.");
        registeredOnly(raw,ok.plate||null);
        senseMessage="Sensed touches removed. Slice & check seats the part on the four-corner surface."+resetNote(ok);
      }catch(e){senseMessage=e.message;}
      finally{senseBusy=false;changed();}
    };
    paint();
    try{
      const saved=JSON.parse(env.storage?.getItem(env.storageKey)||"{}");
      if(saved.senseRegistration===surfaceKey()){
        if(saved.senseJob?.base===senseRange.first)senseJob={base:senseRange.first,count:senseCount(saved.senseJob.count),layout:saved.senseJob.layout==="path"?"path":"grid"};
        for(const id of senseFields)if(saved.senseValues?.[id]!==undefined)get(id).value=saved.senseValues[id];
      }
      if(saved.pending && saved.gen===env.state().meta.gen){
        for(const id of fields)if(saved.values?.[id]!==undefined)get(id).value=saved.values[id];
        if(touch)touch.checked=!!saved.touch;
        syncTouch();
        dirty=true;message=saved.message||"";paint();
      }
    }catch(e){}
    paint();
    function snapshot(){
      const values=Object.fromEntries(fields.map(id=>[id,units()?.invalidValue(id)??get(id).value]));
      if(restoredRecord&&JSON.stringify(values)===restoredValues)return structuredClone(restoredRecord);
      if(!dirty&&registration)return {registration_inputs:structuredClone(registration),pending_text:{}};
      if(!fields.filter(id=>id!=='wbSubstrateGapDirection').some(id=>values[id].trim()))
        return {registration_inputs:null,pending_text:{}};
      try{
        if(fields.some(id=>units()?.error(id)))throw new Error('Pending measurement');
        const raw=record(Array.from({length:4},(_,i)=>({pulses:values['wbCorner'+(i+1)],distance:values['wbTipGap'+(i+1)]})),
          env.state().meta.registration_ctwd_mm,{gap_direction:values.wbSubstrateGapDirection,tool0_tip_offset_mm:values.wbTool0TipOffset});

        return {registration_inputs:keepSaved(raw),pending_text:{}};
      }catch(_){return {registration_inputs:null,pending_text:values};}
    }
    function restoreRecord(data){
      registration=data.registration_inputs?structuredClone(data.registration_inputs):null;
      accepted=env.state().meta.params?.substrate_registration||'';
      for(let i=1;i<=4;i++){
        const row=registration?.corners?.[i-1];
        get('wbCorner'+i).value=Array.isArray(row?.pulses)?row.pulses.join(', '):'';
        get('wbTipGap'+i).value=typeof row?.tip_distance_mm==='number'?String(row.tip_distance_mm):'';
      }
      get('wbSubstrateGapDirection').value=registration?.gap_direction||'normal';
      get('wbTool0TipOffset').value=registration?.tool0_tip_offset_mm===undefined?'':String(registration.tool0_tip_offset_mm);
      const restored={};
      for(const id of fields)if(typeof data.pending_text?.[id]==='string')get(id).value=data.pending_text[id];
      for(const id of fields)restored[id]=data.pending_text?.[id]??get(id).value;
      if(touch)touch.checked=false;
      units()?.restore(restored);
      restoredRecord={registration_inputs:structuredClone(data.registration_inputs),
        pending_text:Object.fromEntries(fields.filter(id=>typeof data.pending_text?.[id]==='string').map(id=>[id,data.pending_text[id]]))};
      restoredValues=JSON.stringify(Object.fromEntries(fields.map(id=>[id,units()?.invalidValue(id)??get(id).value])));
      senseJob=null;senseMessage='';dirty=!!registration||Object.keys(restoredRecord.pending_text).length>0||!!accepted;
      message='Setup loaded as draft. Calculate & apply the surface before using it with the part.';
      changed();
    }
    return {paint,apply,pending,error,snapshot,restoreRecord,plateState};
  }
  root.WaamSubstrate={create,record};
})(typeof module==="object"&&module.exports?module.exports:window);
