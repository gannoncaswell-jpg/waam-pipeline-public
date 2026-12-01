from __future__ import annotations

from pathlib import Path

from . import branding


_PAGE = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Thermal camera calibration | Fred</title>
__TYPOGRAPHY__
<style>
  :root { --bg:#161b21; --panel:#1b2229; --panel2:#0c0f14; --line:#35404c;
          --ink:#dde3ec; --dim:#9aa4b4; --accent:#a4c9e9; --bad:#ff6b61; --ok:#4bd08b; }
  * { box-sizing:border-box; }
  [hidden] { display:none!important; }
  body { margin:0; background:var(--bg); color:var(--ink); min-height:100vh; padding:20px;
         font:14px/1.5 var(--ui-font); }
  main { max-width:1100px; margin:0 auto; }
  header { display:flex; align-items:center; gap:14px; margin-bottom:8px; }
  header strong { color:var(--accent); letter-spacing:.05em; }
  header a { margin-left:auto; color:var(--dim); }
  h1 { font-size:21px; margin:8px 0; }
  h2 { font-size:16px; margin:0 0 12px; }
  h3 { font-size:14px; margin:14px 0 8px; }
  .intro { color:var(--dim); max-width:78ch; margin:0 0 16px; }
  .message { min-height:22px; margin:0 0 10px; color:var(--ok); }
  .message.bad { color:var(--bad); }
  .grid { display:grid; grid-template-columns:minmax(300px,1fr) minmax(320px,1fr); gap:16px; }
  .grid > section { align-self:start; position:sticky; top:16px; }
  section { background:var(--panel); border:1px solid var(--line); border-radius:var(--ui-radius);
            padding:16px; margin-bottom:16px; }
  .live-picture { display:block; width:100%; min-height:180px; object-fit:contain; background:#000;
                  border-radius:var(--ui-radius); }
  .colour { height:16px; margin-top:7px; background:linear-gradient(to right,#000000 0%,
            rgb(48,0,90) 20%,rgb(150,0,80) 40%,rgb(225,45,20) 60%,rgb(255,180,0) 80%,#ffffff 100%); }
  .colour-labels { display:flex; justify-content:space-between; color:var(--dim); font-size:12px; }
  table { width:100%; border-collapse:collapse; }
  th { text-align:left; color:var(--dim); font-weight:500; }
  td,th { padding:5px 7px; border-bottom:1px solid var(--line); vertical-align:top; }
  .live-values td { text-align:right; font-variant-numeric:tabular-nums; }
  .quiet { color:var(--dim); font-size:12px; margin:7px 0; }
  .range-line { display:flex; flex-wrap:wrap; align-items:baseline; gap:4px 10px; margin:7px 0; }
  .range-line .quiet { margin:0; }
  label { display:block; margin:9px 0; color:var(--dim); }
  input,select { display:block; width:100%; margin-top:4px; padding:9px; border-radius:var(--ui-radius);
                 border:1px solid var(--line); background:var(--panel2); color:var(--ink); font:inherit; }
  .pair { display:grid; grid-template-columns:1fr 1fr; gap:10px; }
  input[type=checkbox] { display:inline; width:auto; margin-right:8px; }
  ol { padding-left:22px; } li { margin:8px 0; } a { color:var(--accent); }
  button { min-height:44px; min-width:44px; padding:8px 14px; border-radius:var(--ui-radius);
           border:1px solid var(--accent); background:var(--accent); color:#06121f;
           font:inherit; font-weight:650; cursor:pointer; }
  button.secondary { background:transparent; color:var(--ink); border-color:var(--line); }
  button:disabled { opacity:.55; cursor:default; }
  .pending { margin-top:14px; padding-top:12px; border-top:1px solid var(--line); }
  .scroll { overflow-x:auto; max-width:100%; }
  .grid > * { min-width:0; }
  td, .range-line { font-variant-numeric:tabular-nums; }
  .history { font-size:12px; min-width:780px; }
  .empty { color:var(--dim); }
  @media (max-width:760px) { .grid { grid-template-columns:minmax(0,1fr); } .grid > section { position:static; } .pair { grid-template-columns:1fr; } }
  :focus-visible { outline:2px solid var(--accent); outline-offset:2px; }
</style></head><body><main>
<header><strong>Fred</strong><span>Administrator tools</span><a href="/admin">Access console</a></header>
<h1>Thermal camera calibration</h1>
<p><a href="/admin/thermal/monitor" target="fred-reference-monitor" rel="noopener">Open camera + thermocouple monitor</a></p>
<p class="intro">Record camera and reference observations, test surface emissivity and retain a documented verification procedure.</p>
<p><button id="calibrateButton" type="button" aria-expanded="false" aria-controls="referenceProcedure">Calibrate</button>
  <span class="quiet">Guided plate check with live SAP T4 thermocouple readings</span></p>
<p id="message" class="message" role="alert" aria-live="polite"></p>
<div class="grid">
  <section aria-labelledby="liveHeading">
    <h2 id="liveHeading">Live camera</h2>
    <button id="cameraToggle" type="button" disabled>Turn camera on</button>
    <button id="cameraPosition" type="button" disabled>Position camera</button>
    <button id="cameraFocus" type="button" disabled hidden>Autofocus</button>
    <p class="quiet">Choose Position camera to aim it at a cool surface. Autofocus uses the whole image, not the measurement box. Keep the cell stopped and inspect the image afterward.</p>
    <p id="cameraControlStatus" class="quiet" role="status" aria-live="polite">Camera controls unavailable</p>
    <p id="cameraControlError" class="message bad" role="alert" hidden></p>
    <p id="liveStatus" class="quiet" role="status" aria-live="polite">Checking the camera</p>
    <div id="livePreview"></div>
    <div id="colourBar" class="colour" aria-hidden="true" hidden></div>
    <div id="colourLabels" class="colour-labels" hidden><span id="colourLow">—</span><span id="colourHigh">—</span></div>
    <table class="live-values" aria-label="Latest thermal readings"><tbody>
      <tr><th scope="row">Hottest point</th><td id="frameValue">—</td></tr>
      <tr id="centreRow" hidden><th scope="row">Centre area</th><td id="centreValue">—</td></tr>
      <tr id="interpassRow" hidden><th scope="row">Interpass</th><td id="interpassValue">—</td></tr>
      <tr id="beadRow" hidden><th scope="row">Bead</th><td id="beadValue">—</td></tr>
    </tbody></table>
    <p class="range-line"><span id="rangeLine"></span>
      <span id="settlingLine" class="quiet" hidden>Settling after a range change</span></p>
    <p id="recordingLine">Not recording</p><p id="settingsLine" class="quiet"></p>
  </section>
  <div>
    <section id="referenceProcedure" aria-labelledby="referenceHeading" hidden>
      <h2 id="referenceHeading">Calibrate · reference check</h2>
      <ol>
        <li>Confirm the plate junction is connected to SAP T4 with a Type K probe. Check the live reference, source identity and quality below.
          Stay within the probe temperature rating. A separate trusted meter can be entered manually when needed.</li>
        <li>Attach the junction firmly to the plate. Aim the camera so the junction is in the centre 20 × 20 pixels.
          The surrounding patch must have the same temperature. Check focus, surface emissivity, reflected temperature and distance.
          A shiny plate can reflect its surroundings.</li>
        <li>Use a stable plate with no welding or open recording. Finish positioning, then allow the camera to warm up per its manual.
          Wait for both readings to remain steady for at least 60 seconds. Wait again after a shutter/NUC or range change.</li>
        <li>Record the live T4 reading while the plate remains steady. Fred pairs it with the displayed camera frame on the cell clock.
          Repeat three times at each stable temperature, covering room temperature and the temperatures you intend to measure.
          Keep every point inside the displayed camera range and the probe rating; case 1 clips at 350 °C.</li>
        <li>Review validated camera minus reference points against the nominal ±2 °C or ±2% limit, whichever is larger.
          Include meter, probe and contact uncertainty when known. This plate check is a screening result, not a calibration certificate.
          Recording points preserves the current camera settings and accepted correction.</li>
      </ol>
      <p class="quiet">Provisional readings can be saved as observations; they cannot establish a tolerance result.
        · <a href="https://www.flir.com/products/a325sc/" target="_blank" rel="noopener">FLIR A325sc specifications</a></p>
      <form id="referenceForm">
        <label>Reference source<select id="referenceSource"><option value="sap_t4" selected>SAP T4 · Type K · live</option>
          <option value="manual">Trusted meter · manual entry</option></select></label>
        <p id="thermocoupleReading" role="status">Waiting for the SAP T4 feed</p>
        <label>Check name<input id="referenceSeries" maxlength="200" required></label>
        <label>Point / plateau<input id="referenceLabel" placeholder="Room temperature · repeat 1" maxlength="200" required></label>
        <label>Probe identification / attachment<input id="referenceProbe" value="Plate junction T4" maxlength="200" required></label>
        <div id="manualReferenceFields" hidden>
        <div class="pair">
          <label>Reference meter<input id="referenceMeter" placeholder="Trusted reference meter" maxlength="200"></label>
          <label>Meter input<select id="referenceChannel"><option>T1</option><option>T2</option></select></label>
        </div>
        <div class="pair">
          <label>Thermocouple type<select id="referenceType" required><option value="">Select actual type</option>
            <option>J</option><option>K</option><option>T</option><option>E</option></select></label>
        </div>
        <div class="pair">
          <label>Meter reading (°C)<input id="pointReferenceC" type="number" min="-100" max="2500" step="0.1"></label>
          <label>Total reference uncertainty (±°C, if known)<input id="pointUncertaintyC" type="number" min="0" max="100" step="any"></label>
        </div>
        </div>
        <p class="quiet">Leave uncertainty blank when unknown; it is never treated as zero. Include the probe and contact contribution, not just meter accuracy.</p>
        <label>Point note<input id="referenceNote" maxlength="200" placeholder="Surface, stability, probe limit or certificate details"></label>
        <label><input id="referenceStable" type="checkbox" required>I confirm a connected probe, a valid current °C reading and the same stable plate patch for at least 60 seconds.</label>
        <p id="referenceReady" class="quiet" role="status">Waiting for a camera frame</p>
        <button id="recordPoint" type="submit" disabled>Record point</button>
        <p id="referenceResult" role="status" aria-live="polite"></p>
        <p class="quiet">Live points retain both cell-clock timestamps, source quality and the acquisition counters.
          A manually entered meter has no independently synchronized meter timestamp. Camera values are before Fred range correction.</p>
      </form>
    </section>
    <section aria-labelledby="tuneHeading">
      <h2 id="tuneHeading">Tune emissivity</h2>
      <form id="tuneForm">
        <div class="pair">
          <label>Region<select id="tuneRoi" required></select></label>
          <label>Statistic<select id="tuneStat"><option value="max">Maximum</option><option value="mean">Mean</option></select></label>
        </div>
        <label>Thermocouple reading (°C)<input id="targetC" type="number" min="0" max="1500" step="0.1" required></label>
        <label>Time read<input id="tcTime" type="datetime-local" step="0.001" required></label>
        <div class="pair">
          <label>Reflected temperature (°C)<input id="reflectedC" type="number" min="-40" max="100" step="0.1" value="24.8" required></label>
          <label>Ambient (°C)<input id="ambientC" type="number" min="-40" max="100" step="0.1" value="24.8" required></label>
        </div>
        <button id="startButton" type="submit">Start</button>
      </form>
      <div id="pending" class="pending" hidden>
        <h3>Pending request</h3><p id="pendingSummary"></p>
        <table aria-label="Emissivity search steps"><thead><tr><th>Step</th><th>Emissivity</th><th>Reading</th></tr></thead>
          <tbody id="stepRows"></tbody></table>
        <p><button id="cancelButton" class="secondary" type="button">Cancel</button></p>
      </div>
    </section>
    <section aria-labelledby="unitsHeading">
      <h2 id="unitsHeading">Check units</h2>
      <form id="unitsForm">
        <div class="pair">
          <label>Region<select id="unitsRoi" required></select></label>
          <label>Statistic<select id="unitsStat"><option value="max">Maximum</option><option value="mean">Mean</option></select></label>
        </div>
        <label>Reference (°C)<input id="referenceC" type="number" step="0.1" required></label>
        <label>Note<input id="unitsNote" type="text" maxlength="200"></label>
        <button id="unitsButton" type="submit">Record check</button>
      </form>
      <p id="unitsResult" class="quiet" role="status" aria-live="polite"></p>
    </section>
  </div>
</div>
<section aria-labelledby="referencePointsHeading">
  <h2 id="referencePointsHeading">Recorded reference points</h2>
  <p id="referenceSummary" class="quiet">No reference points recorded.</p>
  <button id="exportPoints" class="secondary" type="button" disabled>Download points CSV</button>
  <div class="scroll"><table class="history" aria-label="Recorded reference points"><thead><tr>
    <th>Check / point</th><th>Camera time (UTC)</th><th>Reference</th><th>Camera centre mean</th>
    <th>Camera − reference</th><th>Nominal limit</th><th>Review</th></tr></thead><tbody id="referenceRows"></tbody></table></div>
  <p class="quiet">Shows reference points among the latest 200 history entries. Every saved point remains in calibration history.</p>
</section>
<section aria-labelledby="historyHeading"><h2 id="historyHeading">History</h2>
  <p id="historyEmpty" class="empty">No records yet.</p>
  <div class="scroll"><table id="historyTable" class="history" hidden>
    <thead><tr><th>Kind</th><th>When</th><th>Who</th><th>Region</th><th>Readings</th><th>Result</th></tr></thead>
    <tbody id="historyRows"></tbody></table></div>
</section>
</main><script>
(function(){
  "use strict";
  const get=id=>document.getElementById(id);
  const message=get("message"),colourBar=get("colourBar");
  const colourLabels=get("colourLabels"),tuneRoi=get("tuneRoi"),unitsRoi=get("unitsRoi");
  let timer=null,inFlight=false,actionBusy=false,pendingId=null;
  let currentLive={},cameraBusy=false,cameraError="",controlVersion=0;
  let referenceBusy=false,referencePoints=[],referenceFrame={},referenceFrameAt=0;
  let previewTimer=null,previewInFlight=false,previewStopped=false,previewFailures=0,pendingPreview=null;
  const previewNow=()=>window.performance?.now?.()??Date.now();
  const preview=window.WaamCellThermal.frame(document,{now:previewNow,
    setTimeout:window.setTimeout.bind(window),clearTimeout:window.clearTimeout.bind(window),
    imageUrl:seq=>"/api/cell/thermal/image?seq="+encodeURIComponent(seq),onFrame:renderReadings});
  get("livePreview").appendChild(preview.element);
  function finite(value){return typeof value==="number"&&Number.isFinite(value);}
  function degree(value){return finite(value)?value.toFixed(1)+" °C":"—";}
  function shortNumber(value,places){
    return finite(value)?value.toFixed(places).replace(/(\.\d*?)0+$/g,"$1").replace(/\.$/g,""):"—";
  }
  function rangeText(line){
    return line&&finite(line.low_c)&&finite(line.high_c)&&finite(line.case)?
      "Range "+shortNumber(line.low_c,1)+"-"+shortNumber(line.high_c,1)+" °C (case "+shortNumber(line.case,0)+")":
      "Range unavailable";
  }
  function settlingText(live){return live.settling===true?"Settling after a range change":"";}
  function staleText(live){
    const control=live.control;
    if(control?.supported===true&&control.enabled===false&&control.reported_enabled===false&&
       control.pending!==true&&control.stale!==true&&!control.error)return "Camera off";
    if(live.state==="off"||control?.enabled===false)return "";
    if(live.state==="no_camera"||live.state==="error")return "Waiting for a thermal camera connection";
    if(live.stale===true&&finite(live.age_s))return "No new picture for "+Math.round(live.age_s)+" s";
    return live.seq===null||live.seq===undefined?"Waiting for a thermal picture":"Live picture";
  }
  function stepLabel(index){return index===0?"start":"write "+index;}
  function otherReading(record){
    const format=typeof record.other_format==="string"?record.other_format:"other format";
    return "In "+format+" it would read "+degree(record.as_other_c);
  }
  function statText(stat,kind){
    if(!stat||typeof stat!=="object")return "—";
    const value=stat[kind+"_c"];
    if(!finite(value)){
      if(stat.range==="below")return "below range";
      if(stat.range==="above")return "clipped (above range)";
      return "—";
    }
    return degree(value)+(kind==="max"&&stat.range==="above"?" · hotter pixels clipped":"");
  }
  function showMessage(text,bad){message.textContent=text||"";message.className="message"+(bad?" bad":"");}
  function cell(text){const td=document.createElement("td");td.textContent=text;return td;}
  function setRegions(select,names){
    const selected=select.value;select.textContent="";
    names.forEach(name=>{
      const option=document.createElement("option");option.value=name;option.textContent=name;
      select.appendChild(option);
    });
    if(names.includes(selected))select.value=selected;
  }
  function regionNames(live){
    const names=["frame"];
    if(Array.isArray(live.rois))live.rois.forEach(roi=>{
      if(roi&&typeof roi.name==="string"&&!names.includes(roi.name))names.push(roi.name);
    });
    return names;
  }
  function renderControl(live){
    const control=live.control,toggle=get("cameraToggle");
    const retry=typeof control?.error==="string"&&!!control.error&&control.stale!==true;
    toggle.textContent=retry?"Try again":control?.enabled===true?"Turn camera off":"Turn camera on";
    toggle.disabled=previewStopped||cameraBusy||control?.supported!==true||(control?.pending===true&&!retry);
    toggle.setAttribute("aria-busy",cameraBusy?"true":"false");
    const position=get("cameraPosition");
    position.textContent=control?.aiming===true?"Finish positioning":"Position camera";
    position.disabled=previewStopped||cameraBusy||control?.supported!==true||(control?.pending===true&&!retry);
    position.setAttribute("aria-busy",cameraBusy?"true":"false");
    const focus=get("cameraFocus");
    focus.hidden=control?.aiming!==true||control?.autofocus_supported!==true;
    focus.disabled=previewStopped||cameraBusy||control?.autofocus_supported!==true||control?.stale===true||
      (control?.pending===true&&control?.focus?.state!=="failed")||
      control?.reported_aiming!==true||live.state!=="idle"||live.settling===true;
    focus.textContent=control?.focus?.state==="running"?"Focusing…":"Autofocus";
    let text;
    if(cameraBusy)text="Sending camera request";
    else if(control?.supported!==true)text="Camera controls unavailable";
    else if(control.stale===true)text="Waiting for camera · requested "+
      (control.enabled&&control.aiming?"positioning":control.enabled?"on":"off");
    else if(retry)text="Camera request failed";
    else if(control.focus?.state==="running")text="Focusing · keep the cell stopped";
    else if(control.pending===true)text=!control.enabled?"Turning camera off":
      control.aiming===true?"Starting camera positioning":control.reported_aiming===true?"Finishing camera positioning":"Turning camera on";
    else if(live.state==="off"||control.enabled===false)text="Camera off";
    else if(live.state==="no_camera"||live.state==="error")text="Camera unavailable";
    else if(control.aiming===true&&control.reported_aiming===true)text=control.focus?.state==="done"?
      "Focus position settled · inspect the image, then finish positioning":"Positioning camera";
    else text="Camera on";
    get("cameraControlStatus").textContent=text;
    const error=retry?control.error:cameraError;
    get("cameraControlError").textContent=error;get("cameraControlError").hidden=!error;
  }
  function renderLive(live){
    live=live&&typeof live==="object"?live:{};
    currentLive=live;renderControl(live);
    preview.update(live);
  }
  function renderReadings(live){
    referenceFrame=live;referenceFrameAt=previewNow();renderReferenceReady();
    const off=live.state==="off"||live.control?.enabled===false;
    if(!off&&live.image){
      colourBar.hidden=false;colourLabels.hidden=false;
      get("colourLow").textContent=degree(live.image.min_c);get("colourHigh").textContent=degree(live.image.max_c);
    }else{
      colourBar.hidden=true;colourLabels.hidden=true;
      get("colourLow").textContent="—";get("colourHigh").textContent="—";
    }
    const stats=!off&&live.stats&&typeof live.stats==="object"?live.stats:{};
    get("frameValue").textContent=statText(stats.frame,"max");
    [["centre",stats.centre20,"mean"],["interpass",stats.interpass,"max"],["bead",stats.bead,"max"]]
      .forEach(item=>{get(item[0]+"Row").hidden=!item[1];get(item[0]+"Value").textContent=statText(item[1],item[2]);});
    const line=off?null:live.settings_line;
    get("rangeLine").textContent=off?"":rangeText(line);
    const settling=off?"":settlingText(live);get("settlingLine").textContent=settling;get("settlingLine").hidden=!settling;
    const recording=live.state==="recording"||live.state==="cooling";
    get("recordingLine").textContent=off?staleText(live):recording?"Recording"+(live.job?" · "+live.job:""):"Not recording";
    if(line&&finite(line.emissivity)){
      let settings="Emissivity "+shortNumber(line.emissivity,2)+(live.emissivity_default?" (default)":"");
      if(finite(line.ambient_c))settings+=" · ambient "+degree(line.ambient_c);
      if(finite(line.reflected_c)&&(!finite(line.ambient_c)||line.reflected_c!==line.ambient_c)){
        settings+=" · reflected "+degree(line.reflected_c);
      }
      get("settingsLine").textContent=settings;
    }else get("settingsLine").textContent=off?"":"Settings unavailable";
    get("liveStatus").textContent=staleText(live);
    const names=regionNames(live);setRegions(tuneRoi,names);setRegions(unitsRoi,names);
  }
  function renderPending(pending){
    const box=get("pending");pendingId=pending&&typeof pending.id==="string"?pending.id:null;
    box.hidden=!pendingId;if(!pendingId)return;
    const state=typeof pending.state==="string"?pending.state:"waiting for camera";
    get("pendingSummary").textContent=pending.roi+" "+pending.stat+" · target "+degree(pending.thermocouple_c)+" · "+state+
      (pending.error?" · "+pending.error:"");
    const body=get("stepRows");body.textContent="";
    const steps=Array.isArray(pending.steps)?pending.steps:[];
    steps.forEach((step,index)=>{
      const row=document.createElement("tr");row.appendChild(cell(stepLabel(index)));
      row.appendChild(cell(shortNumber(step.emissivity,3)));
      row.appendChild(cell(degree(step.reading_c)));body.appendChild(row);
    });
    if(!steps.length){const row=document.createElement("tr"),item=cell("Waiting for the first reading");
      item.colSpan=3;row.appendChild(item);body.appendChild(row);}
  }
  function readings(record){
    if(record.kind==="units")return "Reference "+degree(record.reference_c)+" · camera "+degree(record.reading_c)+
      (record.ir_format?" in "+record.ir_format:"")+" · "+otherReading(record);
    return "Thermocouple "+degree(record.thermocouple_c)+" · camera "+degree(record.reading_c);
  }
  function result(record){
    if(record.kind==="units")return (record.within_3c?"Within 3 °C":"Outside 3 °C")+
      (record.note?" · "+record.note:"");
    let text=record.state||"recorded";
    if(finite(record.emissivity))text+=" · emissivity "+shortNumber(record.emissivity,3);
    if(record.error)text+=" · "+record.error;
    return text;
  }
  function renderHistory(history){
    referencePoints=Array.isArray(history)?history.filter(row=>row.kind==="reference"):[];
    renderReferencePoints();
    const rows=Array.isArray(history)?history.filter(row=>row.kind!=="reference"&&row.kind!=="procedure"):[];
    rows.sort((a,b)=>(Date.parse(b.at)||0)-(Date.parse(a.at)||0));
    const body=get("historyRows");body.textContent="";
    rows.forEach(record=>{
      const row=document.createElement("tr");
      const values=[record.kind==="units"?"Units check":"Emissivity tune",
        record.at?new Date(record.at).toLocaleString():"—",record.by||"—",
        (record.roi||"—")+(record.stat?" · "+record.stat:""),readings(record),result(record)];
      values.forEach(value=>row.appendChild(cell(value)));body.appendChild(row);
    });
    get("historyEmpty").hidden=rows.length>0;get("historyTable").hidden=rows.length===0;
  }
  function referenceReady(){
    const live=referenceFrame,centre=live.stats?.centre20,control=currentLive.control;
    const age=(live.age_s??Infinity)+(previewNow()-referenceFrameAt)/1000;
    const cameraReady=live.state==="idle"&&currentLive.state==="idle"&&live.run_key===null&&
      live.settling===false&&currentLive.settling===false&&live.stale!==true&&age<3&&
      !!live.frame_time&&finite(live.seq)&&!!live.settings?.serial&&!!live.image&&
      finite(centre?.mean_c)&&centre.range===null&&!pendingId&&
      control?.aiming!==true&&control?.pending!==true&&control?.enabled!==false&&!control?.error;
    if(get("referenceSource").value!=="sap_t4")return cameraReady;
    const tc=live.thermocouple,skew=Math.abs(Date.parse(tc?.sample_time)-Date.parse(live.frame_time))/1000;
    return cameraReady&&tc?.recordable===true&&tc.stale===false&&finite(tc.temperature_c)&&
      (tc.age_s??Infinity)+(previewNow()-referenceFrameAt)/1000<3&&skew<=1.5;
  }
  function renderReferenceReady(){
    const automatic=get("referenceSource").value==="sap_t4",tc=referenceFrame.thermocouple;
    get("manualReferenceFields").hidden=automatic;get("thermocoupleReading").hidden=!automatic;
    for(const id of ["referenceMeter","referenceChannel","referenceType","pointReferenceC","pointUncertaintyC"]){
      get(id).disabled=automatic;get(id).required=!automatic&&id!=="pointUncertaintyC";
    }
    get("thermocoupleReading").textContent=tc?.available?"SAP "+tc.device?.model+" · serial "+tc.device?.serial+
      " · T4 Type K · "+degree(tc.temperature_c)+" · "+tc.quality+" · "+tc.sample_time+
      (tc.stale?" · stale":"")+" · "+tc.detail:"Waiting for the SAP T4 feed";
    const ready=referenceReady();get("recordPoint").disabled=referenceBusy||actionBusy||!ready;
    get("recordPoint").textContent=automatic&&tc?.quality!=="ok"?"Record observation":"Record point";
    get("referenceReady").textContent=ready?"Centre mean "+degree(referenceFrame.stats.centre20.mean_c)+
      " · frame "+referenceFrame.frame_time+(automatic?" · paired with live T4":" · read the meter now"):
      "Recording needs a fresh, idle camera and reference. Live T4 must advance and be within 1.5 seconds of the frame.";
  }
  function referenceReview(record){
    const nominal=record.within_nominal===null?"No tolerance decision":record.within_nominal?"Within nominal limit":"Outside nominal limit";
    const review={uncertainty_unknown:"uncertainty unknown; no conformance conclusion",
      within_with_uncertainty:"within limit including stated uncertainty",
      outside_with_uncertainty:"outside limit including stated uncertainty",
      overlaps_limit:"uncertainty overlaps limit; inconclusive",
      reference_outside_range:"reference outside camera range; no conformance conclusion",
      reference_provisional:"provisional reference observation; verification required"};
    return nominal+" · "+(review[record.assessment]||"review required");
  }
  function renderReferencePoints(){
    const body=get("referenceRows");body.textContent="";
    for(const record of referencePoints){
      const row=document.createElement("tr");
      [record.series+" / "+record.label,record.frame_time,
        degree(record.reference_c)+(finite(record.uncertainty_c)?" ± "+degree(record.uncertainty_c):" · uncertainty unknown"),
        degree(record.reading_c),degree(record.error_c),"± "+degree(record.tolerance_c)]
        .forEach(value=>row.appendChild(cell(value)));
      const review=cell(referenceReview(record)),details=document.createElement("details");
      const summary=document.createElement("summary");summary.textContent="Point details";details.appendChild(summary);
      const text=document.createElement("p");text.textContent=record.meter+" · "+record.meter_channel+" · type "+record.tc_type+
        " · "+record.probe+" · camera "+record.settings?.serial+" · "+record.by+" · "+record.note;
      details.appendChild(text);
      const settings=document.createElement("p");settings.textContent="Captured settings: "+JSON.stringify(record.settings)+
        " · frame age "+record.frame_age_s+" s · saved "+record.at+" · "+record.reading_basis+
        (record.source==="sap_t4"?" · T4 time "+record.thermocouple_time+" · skew "+record.pair_skew_s+
          " s · "+record.source_quality+" · source "+JSON.stringify(record.reference_source):"");
      details.appendChild(settings);review.appendChild(details);row.appendChild(review);body.appendChild(row);
    }
    get("referenceSummary").textContent=referencePoints.length?referencePoints.length+
      " recorded points shown · signed difference is camera minus reference":"No reference points recorded.";
    get("exportPoints").disabled=!referencePoints.length;
  }
  function referenceCsv(points){
    const columns=["id","series","label","frame_time","cell_time","at","received_at","reference_timing",
      "reference_c","uncertainty_c","units","reading_c","error_c","tolerance_c","within_nominal","assessment",
      "meter","meter_channel","tc_type","probe","stable_attested","by","note","roi","stat","seq","frame_age_s",
      "settings","camera_stats","rois","image_sha256","reading_basis","settling","state","nuc","quality_basis",
      "source","thermocouple_time","pair_skew_s","source_quality","reference_source","procedure"];
    const quoted=value=>{
      let text=value===null||value===undefined?"":typeof value==="object"?JSON.stringify(value):String(value);
      if(typeof value==="string"&&/^[\s]*[=+@-]/.test(text))text=String.fromCharCode(39)+text;
      return "\""+text.replace(/"/g,"\"\"")+"\"";
    };
    return [columns,...points.map(point=>columns.map(key=>point[key]))].map(row=>row.map(quoted).join(",")).join("\r\n")+"\r\n";
  }
  async function recordReference(event){
    event.preventDefault();if(referenceBusy||actionBusy)return;
    if(!referenceReady()){get("referenceResult").textContent="Wait for fresh camera and reference readings.";renderReferenceReady();return;}
    const automatic=get("referenceSource").value==="sap_t4";
    const text=get("pointReferenceC").value.trim(),uncertainty=get("pointUncertaintyC").value.trim();
    if((!automatic&&(!text||!finite(Number(text))))||!get("referenceStable").checked){
      get("referenceResult").textContent="Enter a valid °C reading and confirm plate stability.";return;
    }
    const payload={seq:referenceFrame.seq,frame_time:referenceFrame.frame_time,series:get("referenceSeries").value,
      label:get("referenceLabel").value,probe:get("referenceProbe").value,stable:true,note:get("referenceNote").value};
    if(automatic)Object.assign(payload,{source:"sap_t4",sample_id:referenceFrame.thermocouple.id});
    else Object.assign(payload,{reference_c:Number(text),uncertainty_c:uncertainty===""?null:Number(uncertainty),
      meter:get("referenceMeter").value,channel:get("referenceChannel").value,tc_type:get("referenceType").value});
    try{
      const context=window.WaamThermalProcedure?.context();if(context)payload.procedure=context;
    }catch(error){get("referenceResult").textContent=error.message;return;}
    referenceBusy=true;renderReferenceReady();get("referenceResult").textContent="Saving point…";
    try{
      const data=await request("/api/admin/thermal/reference",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(payload)});
      get("referenceResult").textContent="Saved "+data.record.label+" · "+degree(data.record.error_c)+" · "+referenceReview(data.record);
      referencePoints=[data.record,...referencePoints.filter(p=>p.id!==data.record.id)];renderReferencePoints();
      window.WaamThermalProcedure?.saved();
      get("pointReferenceC").value="";get("referenceStable").checked=false;
    }catch(error){get("referenceResult").textContent=error.message;get("referenceStable").checked=false;
    }finally{referenceBusy=false;renderReferenceReady();}
  }
  async function request(path,options){
    const response=await fetch(path,Object.assign({cache:"no-store"},options||{}));
    const data=await response.json().catch(()=>({}));
    if(!response.ok||data.ok!==true){
      const error=new Error(typeof data.error==="string"?data.error:"Request failed ("+response.status+")");
      error.status=response.status;throw error;
    }
    return data;
  }
  function clearTimer(){if(timer!==null){window.clearTimeout(timer);timer=null;}}
  function schedule(){clearTimer();if(document.visibilityState!=="hidden")timer=window.setTimeout(load,2000);}
  async function load(){
    clearTimer();if(inFlight||document.visibilityState==="hidden")return;
    if(cameraBusy){schedule();return;}
    inFlight=true;
    try{
      const data=await request("/api/admin/thermal");
      renderPending(data.pending);renderHistory(data.history);showMessage("",false);
    }catch(error){showMessage(error.message,true);
    }finally{inFlight=false;renderReferenceReady();schedule();}
  }
  function clearPreviewTimer(){if(previewTimer!==null){window.clearTimeout(previewTimer);previewTimer=null;}}
  function cancelPreview(){pendingPreview?.cancel();pendingPreview=null;}
  function schedulePreview(delay){
    clearPreviewTimer();
    if(!previewStopped&&document.visibilityState!=="hidden")previewTimer=window.setTimeout(loadPreview,delay);
  }
  async function loadPreview(){
    clearPreviewTimer();
    if(previewStopped||previewInFlight||document.visibilityState==="hidden")return;
    if(cameraBusy){schedulePreview(100);return;}
    previewInFlight=true;const started=previewNow(),version=controlVersion;
    const job=window.WaamCellThermal.requestPreview(options=>fetch("/api/cell/thermal/preview",options),
      {setTimeout:window.setTimeout.bind(window),clearTimeout:window.clearTimeout.bind(window),
        AbortController:window.AbortController});
    pendingPreview=job;
    try{
      const {response,data}=await job.promise;
      if(pendingPreview!==job)return;
      if(!response.ok||data?.ok!==true){
        const error=new Error(typeof data?.error==="string"?data.error:"Request failed ("+response.status+")");
        error.status=response.status;throw error;
      }
      if(version===controlVersion&&document.visibilityState!=="hidden"){renderLive(data);previewFailures=0;}
    }catch(error){
      if(pendingPreview!==job)return;
      preview.fail();previewFailures++;
      if(error.status===401||error.status===403){
        previewStopped=true;renderControl(currentLive);preview.pause();
      }
      showMessage(error.message,true);
    }finally{
      const active=pendingPreview===job;
      if(active)pendingPreview=null;
      previewInFlight=false;
      if(active)schedulePreview(previewFailures?Math.min(5000,1000*2**Math.min(3,previewFailures-1)):
        Math.max(0,100-(previewNow()-started)));
    }
  }
  async function toggleCamera(){
    const control=currentLive.control;
    const retry=control?.error&&control.stale!==true;
    const payload={enabled:retry?control.enabled:control?.enabled!==true};
    if(retry&&control.aiming===true)payload.aiming=true;
    return sendCameraControl(payload,get("cameraToggle"));
  }
  async function positionCamera(){
    return sendCameraControl({enabled:true,aiming:currentLive.control?.aiming!==true},get("cameraPosition"));
  }
  async function sendCameraControl(payload,source){
    if(cameraBusy||source.disabled||currentLive.control?.supported!==true)return;
    cameraBusy=true;cameraError="";controlVersion++;renderControl(currentLive);
    try{
      const data=await request("/api/cell/thermal/control",{method:"POST",headers:{"Content-Type":"application/json"},
        body:JSON.stringify(payload)});
      if(typeof data.control?.enabled!=="boolean")throw new Error("Camera request was not accepted.");
      renderLive(Object.assign({},currentLive,{control:data.control}));
    }catch(error){cameraError=typeof error?.message==="string"?error.message:"Camera request failed.";
    }finally{cameraBusy=false;renderControl(currentLive);schedulePreview(0);}
  }
  function numberValue(id){return Number(get(id).value);}
  function pad(value,size){return String(value).padStart(size,"0");}
  function localIso(value){
    const date=new Date(value);if(!value||Number.isNaN(date.getTime()))throw new Error("Enter when the thermocouple was read.");
    const offset=-date.getTimezoneOffset(),sign=offset>=0?"+":"-",absolute=Math.abs(offset);
    const milliseconds=date.getMilliseconds(),fraction=milliseconds?"."+pad(milliseconds,3):"";
    return pad(date.getFullYear(),4)+"-"+pad(date.getMonth()+1,2)+"-"+pad(date.getDate(),2)+"T"+
      pad(date.getHours(),2)+":"+pad(date.getMinutes(),2)+":"+pad(date.getSeconds(),2)+
      fraction+sign+pad(Math.floor(absolute/60),2)+":"+pad(absolute%60,2);
  }
  function localInput(date){
    return pad(date.getFullYear(),4)+"-"+pad(date.getMonth()+1,2)+"-"+pad(date.getDate(),2)+"T"+
      pad(date.getHours(),2)+":"+pad(date.getMinutes(),2);
  }
  async function action(path,payload,success){
    if(actionBusy||referenceBusy)return null;actionBusy=true;
    renderReferenceReady();
    get("startButton").disabled=true;get("unitsButton").disabled=true;get("cancelButton").disabled=true;
    try{
      const data=await request(path,{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(payload)});
      showMessage(success,false);return data;
    }catch(error){showMessage(error.message,true);return null;
    }finally{
      actionBusy=false;get("startButton").disabled=false;get("unitsButton").disabled=false;
      renderReferenceReady();
      get("cancelButton").disabled=false;
    }
  }
  get("tuneForm").addEventListener("submit",async event=>{
    event.preventDefault();
    let measured;
    try{measured=localIso(get("tcTime").value);}catch(error){showMessage(error.message,true);return;}
    const data=await action("/api/admin/thermal/calibrate",{roi:tuneRoi.value,stat:get("tuneStat").value,
      target_c:numberValue("targetC"),thermocouple_time:measured,reflected_c:numberValue("reflectedC"),
      ambient_c:numberValue("ambientC")},"Emissivity tuning requested.");
    if(data){renderPending(data.pending);load();}
  });
  get("unitsForm").addEventListener("submit",async event=>{
    event.preventDefault();
    const data=await action("/api/admin/thermal/units",{roi:unitsRoi.value,stat:get("unitsStat").value,
      reference_c:numberValue("referenceC"),note:get("unitsNote").value},"Units check recorded.");
    if(data){const record=data.record;get("unitsResult").textContent="Recorded "+degree(record.reading_c)+
      (record.ir_format?" in "+record.ir_format:"")+" · "+otherReading(record)+
      " · within 3 °C: "+(record.within_3c?"yes":"no");load();}
  });
  get("cancelButton").addEventListener("click",async()=>{
    if(!pendingId)return;
    const data=await action("/api/admin/thermal/cancel",{id:pendingId},"Pending tuning cancelled.");
    if(data){renderPending(null);load();}
  });
  get("cameraToggle").addEventListener("click",toggleCamera);
  get("cameraPosition").addEventListener("click",positionCamera);
  get("cameraFocus").addEventListener("click",()=>sendCameraControl({action:"autofocus"},get("cameraFocus")));
  get("calibrateButton").addEventListener("click",()=>{
    const panel=get("referenceProcedure");panel.hidden=!panel.hidden;
    get("calibrateButton").setAttribute("aria-expanded",String(!panel.hidden));
    get("calibrateButton").textContent=panel.hidden?"Calibrate":"Close procedure";
  });
  get("referenceForm").addEventListener("submit",recordReference);
  get("referenceSource").addEventListener("change",()=>{get("referenceStable").checked=false;renderReferenceReady();});
  get("exportPoints").addEventListener("click",()=>{
    const url=URL.createObjectURL(new Blob([referenceCsv(referencePoints)],{type:"text/csv;charset=utf-8"}));
    const link=document.createElement("a");link.href=url;link.download="camera-reference-points.csv";link.click();
    window.setTimeout(()=>URL.revokeObjectURL(url),1000);
  });
  document.addEventListener("visibilitychange",()=>{
    if(document.visibilityState==="hidden"){clearTimer();clearPreviewTimer();cancelPreview();preview.pause();}
    else{preview.resume();load();schedulePreview(0);}
  });
  window.addEventListener?.("pagehide",()=>{clearTimer();clearPreviewTimer();cancelPreview();preview.dispose();});
  get("tcTime").value=localInput(new Date());setRegions(tuneRoi,["frame"]);setRegions(unitsRoi,["frame"]);
  get("referenceSeries").value="Plate check "+new Date().toISOString().slice(0,10);
  load();loadPreview();
})();
</script></body></html>"""


def render_admin_thermal() -> str:

    thermal = Path(__file__).with_name("studio_cell_thermal.js").read_text(encoding="utf-8")
    from .thermal_procedure_page import HTML, JS
    section = ('<section><h2>Range calibration</h2><p><a href="/admin/thermal/range-calibration">'
               'Open range calibration review</a></p><iframe title="Range calibration review" '
               'src="/admin/thermal/range-calibration" loading="lazy" '
               'style="width:100%;height:700px;border:0"></iframe></section>')
    page = _PAGE.replace("__TYPOGRAPHY__", branding.typography_style())
    return page.replace("</main><script>", HTML + section + "</main><script>" + JS + "</script><script>" + thermal + "</script><script>")
