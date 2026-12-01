HTML = r"""
<section aria-labelledby="procedurePlanHeading">
<h2 id="procedurePlanHeading">Documented calibration procedure</h2>
<p>Obtain the approved calibration procedure and evidence worksheet from your deployment administrator.</p>
<p>WAAM TC 01 · Revision A draft for faculty review. Verify the reference chain, record an as-found baseline,
then test emissivity on a uniform warm plate and collect independent verification. The plate method checks the
installed surface measurement. Use a calibrated blackbody to assess camera accuracy independently.</p>
<details><summary>Method and proposed controls</summary>
<ol><li>Warm the camera in the measurement environment for at least 30 minutes. Identify the plate finish,
probe, reference calibration and uncertainty. Verify Type K conversion, cold junction and acquisition timing.</li>
<li>Measure reflected apparent temperature separately from air temperature. FLIR describes a foil reflector method;
a thermocouple cannot measure reflected apparent temperature. Record distance, optics and humidity.</li>
<li>Plan at least three plateaus spanning the intended interval, below all equipment ratings. At each plateau,
record three re-established baseline observations with unchanged settings.</li>
<li>For an emissivity trial use a uniform surface at least 20 °C above ambient with a verified reference or a
known-emissivity patch at the same temperature. Tune emissivity writes camera settings; it is not a preview.</li>
<li>Freeze the chosen setting, then repeat all plateaus with a new thermal sequence. Exclude NUC, settling,
clipping, stale samples and sensor faults. Preserve their original records.</li>
<li>Proposed project controls: 60-second window, camera and reference spans ≤0.5 °C, absolute slopes ≤0.2 °C/min,
patch uniformity ≤0.5 °C and actual reference within 1 °C of its planned plateau. The faculty advisor should review these limits.</li>
<li>Review every plateau with a complete comparison uncertainty budget and signed disposition. For error e,
expanded uncertainty U and nominal limit L, |e|+U≤L is the proposed conservative within-limit rule.
Provisional references or unknown U support observations only. No control here accepts a correction.</li></ol>
<p><a href="https://www.flir.com/products/a325sc/" target="_blank" rel="noopener">A325sc specifications</a> ·
<a href="https://flir.custhelp.com/app/answers/detail/a_id/4217/kw/thermal%20studio/related/1" target="_blank" rel="noopener">FLIR accuracy verification</a> ·
<a href="https://support.flir.com/docdownload/assets/web/2p5q/en-us/T505000.xml.html" target="_blank" rel="noopener">FLIR emissivity method</a> ·
<a href="https://doi.org/10.6028/NIST.IR.8098" target="_blank" rel="noopener">NIST thermography framework</a></p>
</details>
<details><summary>Save a new procedure plan</summary>
<form id="procedurePlanForm">
<label>Check name<input id="procedureName" maxlength="200" required></label>
<label>Plate material, finish and geometry<input id="procedureSurface" maxlength="200" required></label>
<label>Reference chain evidence or unresolved limitations<input id="procedureReference" maxlength="200" required></label>
<label>Uncertainty budget file and coverage basis or unknown<input id="procedureUncertainty" maxlength="200" required></label>
<label>Reflected temperature method and evidence<input id="procedureReflection" maxlength="200" required></label>
<div class="pair"><label>Measured ambient (°C)<input id="procedureAmbient" type="number" min="-40" max="100" step="any" required></label>
<label>Measured reflected apparent temperature (°C)<input id="procedureReflected" type="number" min="-40" max="100" step="any" required></label></div>
<div class="pair"><label>Distance (m)<input id="procedureDistance" type="number" min="0.01" max="100" step="any" required></label>
<label>Probe rating upper limit (°C)<input id="procedureRating" type="number" min="0" max="2500" step="any" required></label></div>
<label>Three to eight increasing targets (°C, comma separated)<input id="procedureTargets" placeholder="25, 50, 80" maxlength="200" required></label>
<label><input id="procedureIdle" type="checkbox" required>I confirm the cell is idle and the bench is safe.</label>
<label><input id="procedureWarmup" type="checkbox" required>The camera has warmed up for at least 30 minutes.</label>
<label><input id="procedureGeometry" type="checkbox" required>I checked probe contact, focus, surface and geometry.</label>
<button id="saveProcedure" type="submit">Save plan</button>
</form></details>
<label>Procedure for the next point<select id="procedureSelect"><option value="">Unassigned observation</option></select></label>
<div id="procedurePointFields" hidden>
<p id="procedurePlanSummary" class="quiet"></p>
<div class="pair"><label>Phase<select id="procedurePhase"><option value="baseline">As-found baseline</option>
<option value="emissivity_trial">Emissivity trial observation</option><option value="verification">Independent verification</option></select></label>
<label>Planned plateau<select id="procedurePlateau"></select></label></div>
<label>Repeat<select id="procedureRepeat"><option>1</option><option>2</option><option>3</option></select></label>
<p class="quiet">Enter metrics from the surrounding recording. These are operator-reported evidence,
not automatic measurements. Blank means unknown. The saved point remains an individual raw observation.</p>
<label>Recording ID and stability window evidence<input id="procedureWindowEvidence" maxlength="200"></label>
<div class="pair"><label>Window duration (s)<input id="procedureWindow" type="number" min="0" max="3600" step="any"></label>
<label>Patch variation (°C)<input id="procedureUniformity" type="number" min="0" max="100" step="any"></label></div>
<div class="pair"><label>Camera span (°C)<input id="procedureCameraSpan" type="number" min="0" max="100" step="any"></label>
<label>Reference span (°C)<input id="procedureReferenceSpan" type="number" min="0" max="100" step="any"></label></div>
<div class="pair"><label>Camera slope (°C/min)<input id="procedureCameraSlope" type="number" min="-100" max="100" step="any"></label>
<label>Reference slope (°C/min)<input id="procedureReferenceSlope" type="number" min="-100" max="100" step="any"></label></div>
<p>Use Record point above to bind these fields to the exact camera and reference observation.</p>
<button id="refreshProcedure" type="button" class="secondary">Review coverage</button>
<button id="exportProcedure" type="button" class="secondary" disabled>Download procedure evidence JSON</button>
<p id="procedureCoverage"></p><ul id="procedureIssues"></ul>
<div class="scroll"><table class="history"><thead><tr><th>Phase</th><th>Target °C</th><th>Points</th>
<th>Mean error °C</th><th>Spread °C</th><th>Worst absolute error °C</th></tr></thead><tbody id="procedureGroups"></tbody></table></div>
<p class="quiet">This review uses all retained points for the selected plan, including points older than the 200-row page history.
The report preserves original quality and never certifies calibration. The point assessment uses reference uncertainty only;
a full comparison uncertainty budget and signed review are still required.</p>
</div><p id="procedureMessage" role="status" aria-live="polite"></p>
</section>
"""

JS = r"""
(function(){
  "use strict";
  const get=id=>document.getElementById(id),endpoint="/api/admin/thermal/procedure";
  let evidence=null,busy=false,version=0;
  let nonce=crypto.randomUUID().replace(/-/g,"");
  const metrics={window_s:"procedureWindow",uniformity_c:"procedureUniformity",camera_span_c:"procedureCameraSpan",
    reference_span_c:"procedureReferenceSpan",camera_slope_c_min:"procedureCameraSlope",reference_slope_c_min:"procedureReferenceSlope"};
  const say=text=>{get("procedureMessage").textContent=text;};
  const number=id=>get(id).value.trim()===""?null:Number(get(id).value);
  async function request(url,options){
    const response=await fetch(url,{cache:"no-store",...options});
    const data=await response.json();
    if(!response.ok||data.ok!==true)throw new Error(data.error||"Procedure request failed");
    return data;
  }
  function context(){
    const id=get("procedureSelect").value;
    if(!id)return null;
    if(busy||!evidence||evidence.plan.id!==id)throw new Error("Wait for the selected procedure plan.");
    return {id,phase:get("procedurePhase").value,plateau:Number(get("procedurePlateau").value),
      repeat:Number(get("procedureRepeat").value),window_evidence:get("procedureWindowEvidence").value,
      ...Object.fromEntries(Object.entries(metrics).map(([key,id])=>[key,number(id)]))};
  }
  function render(data){
    evidence=data;get("exportProcedure").disabled=false;
    get("procedureCoverage").textContent=data.point_count+" points saved · observations only · no automatic conformance verdict";
    get("procedurePlanSummary").textContent=data.plan.method+" · "+data.plan.surface+" · reference: "+data.plan.reference_evidence;
    const issues=get("procedureIssues");issues.textContent="";
    data.review_issues.forEach(text=>{const li=document.createElement("li");li.textContent=text;issues.appendChild(li);});
    const groups=get("procedureGroups");groups.textContent="";
    for(const group of data.groups){
      const row=document.createElement("tr");
      for(const value of [group.phase,group.target_c,group.count,group.mean_error_c,group.stdev_error_c,group.worst_absolute_error_c]){
        const cell=document.createElement("td");cell.textContent=value===null?"—":typeof value==="number"?String(Math.round(value*1000)/1000):value;row.appendChild(cell);
      }
      groups.appendChild(row);
    }
  }
  async function selected(){
    const id=get("procedureSelect").value,token=++version;
    evidence=null;get("exportProcedure").disabled=true;get("procedurePointFields").hidden=!id;
    for(const element of Object.values(metrics))get(element).value="";
    get("procedureWindowEvidence").value="";
    if(!id)return;
    try{
      const data=await request(endpoint+"?id="+encodeURIComponent(id));
      if(token!==version)return;
      const select=get("procedurePlateau");select.textContent="";
      data.plan.plateaus_c.forEach((value,index)=>{const option=document.createElement("option");option.value=String(index);option.textContent=value+" °C";select.appendChild(option);});
      render(data);say("Plan loaded. Choose phase, target and repeat before recording.");
    }catch(error){if(token===version)say(error.message);}
  }
  async function refresh(){
    const id=get("procedureSelect").value,token=version;
    if(!id)return;
    try{const data=await request(endpoint+"?id="+encodeURIComponent(id));if(token===version)render(data);}catch(error){say(error.message);}
  }
  async function list(selectId=""){
    const data=await request(endpoint),select=get("procedureSelect"),old=selectId||select.value;
    select.textContent="";const empty=document.createElement("option");empty.value="";empty.textContent="Unassigned observation";select.appendChild(empty);
    for(const plan of data.plans){const option=document.createElement("option");option.value=plan.id;option.textContent=plan.name+" · "+plan.at;select.appendChild(option);}
    if(data.plans.some(p=>p.id===old)){select.value=old;await selected();}
  }
  get("procedurePlanForm").addEventListener("submit",async event=>{
    event.preventDefault();if(busy)return;busy=true;get("saveProcedure").disabled=true;
    const payload={nonce,name:get("procedureName").value,surface:get("procedureSurface").value,
      reference_evidence:get("procedureReference").value,uncertainty_basis:get("procedureUncertainty").value,
      reflected_method:get("procedureReflection").value,ambient_c:number("procedureAmbient"),reflected_c:number("procedureReflected"),
      distance_m:number("procedureDistance"),probe_limit_c:number("procedureRating"),
      plateaus_c:get("procedureTargets").value.split(",").map(text=>text.trim()===""?null:Number(text)),
      cell_idle:get("procedureIdle").checked,warmup_complete:get("procedureWarmup").checked,geometry_checked:get("procedureGeometry").checked};
    try{const data=await request(endpoint,{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(payload)});
      nonce=crypto.randomUUID().replace(/-/g,"");await list(data.plan.id);say("Plan saved. No hardware settings changed.");
    }catch(error){say(error.message);}finally{busy=false;get("saveProcedure").disabled=false;}
  });
  get("procedureSelect").addEventListener("change",selected);
  get("refreshProcedure").addEventListener("click",refresh);
  get("exportProcedure").addEventListener("click",()=>{
    if(!evidence)return;
    const url=URL.createObjectURL(new Blob([JSON.stringify(evidence,null,2)+"\n"],{type:"application/json"}));
    const link=document.createElement("a");link.href=url;link.download="thermal-procedure-"+evidence.plan.id+".json";link.click();
    window.setTimeout(()=>URL.revokeObjectURL(url),1000);
  });
  window.WaamThermalProcedure={context,saved:refresh};
  list().catch(error=>say(error.message));
})();
"""
