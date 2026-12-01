

function stepOrder(){return ["setup","prepare","place","review","export"];}

function gateOrder(){return [...stepOrder(),"emit"];}







function stepGateBaseline(){
  const basis=S.meta.step_gate_basis;if(!basis)return;
  const ids=Object.values(basis.setup_fields||{}).flat();
  UI.gateBaseline={basis,values:Object.fromEntries(ids.map(id=>[id,document.getElementById(id)?.value]))};
}
function liveSetupFact(fact){
  const get=id=>document.getElementById(id);
  if(fact==="cell_chosen")return ["lc50s","hc10"].includes(get("wbCellProfile")?.value);
  if(fact==="platter_answered")return ["0","1"].includes(get("wbFixture")?.value);
  const filler=get("wbFiller"),wire=get("wbWire");
  const invalid=window.waamUnits?.invalidValue?.("wbWire"),n=Number(wire?.value);
  return !!String(filler?.value||"").trim()&&!!String(wire?.value||"").trim()&&Number.isFinite(n)&&n>0&&
    (invalid===null||invalid===undefined);
}
function stepGateFacts(){
  const basis=S.meta.step_gate_basis;if(!basis)return null;
  if(UI.gateBaseline?.basis!==basis)stepGateBaseline();
  const facts={...basis.facts},get=id=>document.getElementById(id),known=new Set(basis.facts.known||[]);
  const changed=ids=>ids.some(id=>get(id)&&get(id).value!==UI.gateBaseline.values[id]);
  for(const [fact,ids] of Object.entries(basis.setup_fields||{})){
    if(known.has(fact)&&!changed(ids))continue;
    facts[fact]=liveSetupFact(fact);
    if(fact==="cell_chosen")facts.cell=get("wbCellProfile")?.value||"";
  }

  const shape=get("wbShape"),file=get("stlFile");
  if(String(shape?.value||"").trim()||file?.files?.length)facts.part_source=true;
  facts.started_unsaved=!!UI.startedUnsaved;
  if(window.waamSubstrate?.pending?.()===true){facts.plate_registered=false;facts.registration_settled=false;}

  const plate=window.waamSubstrate?.plateState?.();
  if(plate==="registered"){facts.plate_registered=true;facts.plate_applied=false;}
  else if(plate==="cleared")facts.plate_registered=false;
  const draft=window.waamDraft;
  if(draft?.changesPending){facts.part_current=!draft.changesPending("part");facts.all_current=!draft.changesPending();}
  facts.verdict_ok=["clear","caution"].includes(clearanceState().state);
  return facts;
}
function evaluateStepGates(facts,mode,rules){
  const gates={};let earlier=null;
  for(const step of gateOrder()){
    const missing=[];
    for(const [target,fact,label,modes,cells] of rules){
      if(target!==step||(modes&&!modes.includes(mode))||(cells&&!cells.includes(facts.cell||"")))continue;
      if(!facts[fact]&&!missing.includes(label))missing.push(label);
    }
    gates[step]={ok:!missing.length&&earlier===null,missing,after:earlier};
    if(missing.length&&earlier===null)earlier=step;
  }
  return gates;
}
function fieldLabel(field){
  const ids=[field.id,field.id+"Display"];
  for(const label of document.querySelectorAll("label[for]"))if(ids.includes(label.getAttribute("for")))return label.textContent.trim();
  return field.getAttribute?.("aria-label")||field.id;
}





function checkFailureFields(){
  const text=String(UI.checkFailure||"").toLowerCase(),basis=S.meta.step_gate_basis;
  if(!text||!basis)return [];
  const ids=[];
  for(const [pattern,fields] of basis.error_fields||[])
    if(new RegExp(pattern,"i").test(text))for(const id of fields)if(!ids.includes(id))ids.push(id);
  for(const label of document.querySelectorAll(".step-panel label[for]")){
    const name=label.textContent.trim().toLowerCase(),target=label.getAttribute("for");
    const id=document.getElementById(target)?.getAttribute?.("data-unit-entry")||target;
    if(name.length>=6&&text.includes(name+":")&&!ids.includes(id))ids.push(id);
  }
  return ids.map(id=>document.getElementById(id)).filter(field=>field?.closest?.(".step-panel"));
}
function stepGates(){
  const basis=S.meta.step_gate_basis;
  if(!basis||!S.meta.workbench)return null;
  const gates=evaluateStepGates(stepGateFacts(),basis.mode,basis.rules);
  const fields=checkFailureFields();
  for(const field of fields){
    const gate=gates[field.closest(".step-panel").id.replace("step-","")];
    if(!gate)continue;
    gate.ok=true;gate.fix=[...(gate.fix||[]),fieldLabel(field)].filter((v,i,a)=>a.indexOf(v)===i);
  }

  const fallback=gates[basis.unmatched_step];
  if(UI.checkFailure&&!fields.length&&fallback&&!fallback.ok){fallback.ok=true;fallback.fix=["the last check's message"];}
  return gates;
}
function stepLabel(step){return S.meta.step_gate_basis?.labels?.[step]||step;}

function gateItems(step,gates=stepGates()){
  const gate=gates?.[step];if(!gate||gate.ok)return [];
  const order=gateOrder(),items=[];
  for(const name of order.slice(order.indexOf(gate.after||step),order.indexOf(step)+1))
    for(const item of gates[name].missing)if(!items.includes(item))items.push(item);
  return items;
}

function gateAction(item){
  const text=S.meta.step_gate_basis?.actions?.[item];
  return text||String(item).charAt(0).toUpperCase()+String(item).slice(1)+" is needed first.";
}
function stepGateText(step,gates=stepGates()){
  const gate=gates?.[step];if(!gate)return "";
  if(gate.ok)return gate.fix?stepLabel(step)+": fix "+gate.fix.join(", "):"";
  const items=gateItems(step,gates);return items.length?gateAction(items[0]):"";
}


function emitGateReason(){
  const gates=stepGates();
  if(!gates||gates.emit.ok)return "";
  if(S.meta.cell_profile?.planning_only)return S.meta.cell_profile.export_reason||"HC builds are planning-only.";
  return stepGateText("emit",gates);
}

function announce(node,text){
  if(!text){node.textContent="";node.hidden=true;return;}
  const same=node.textContent.replace(/ $/,"")===text;
  node.textContent=same&&!node.textContent.endsWith(" ")?text+" ":text;node.hidden=false;
}

function paintNeeded(){
  const section=document.querySelector('[data-section="needed"]');if(!section)return;
  const basis=S.meta.step_gate_basis,facts=basis?stepGateFacts():null,build=basis?.mode==="build";
  section.setAttribute("data-chips",build&&facts?"on":"off");
  for(const row of section.querySelectorAll("[data-needed]")){
    const fact=row.getAttribute("data-needed"),chip=row.querySelector(".needed-chip");

    if(fact==="plate_registered")row.hidden=!(build&&facts?.cell==="lc50s");

    if(fact==="platter_answered")row.hidden=!!document.getElementById("trainingBlockRow")?.hidden;
    const ready=!!facts?.[fact],show=build&&!!facts;
    if(chip){chip.textContent=show?(ready?"Ready":"Missing"):"";chip.setAttribute("data-state",show?(ready?"ready":"missing"):"");}
  }
  const plate=document.getElementById("neededPlateOpen");
  if(plate)plate.onclick=openPlateSetup;
}

function openPlateSetup(){
  if(!window.waamSections?.choose?.("substrate",true))return false;

  const panel=document.getElementById("substratePanel"),active=document.activeElement;
  if(panel&&!panel.contains(active)&&active?.id!=="dock-tab-substrate")panel.querySelector("summary")?.focus();
  return true;
}
function paintStepGates(){
  const gates=stepGates(),at=Math.max(0,stepOrder().indexOf(UI.step));
  for(const tab of document.querySelectorAll("[data-step]")){
    const step=tab.dataset.step,gate=gates?.[step],text=gate?stepGateText(step,gates):"";
    const locked=!!gate&&!gate.ok&&stepOrder().indexOf(step)>at;
    if(locked)tab.setAttribute("aria-disabled","true");else tab.removeAttribute("aria-disabled");
    if(gates||tab.title)tab.title=text;
    let mark=tab.querySelector(".step-gate"),why=tab.querySelector(".step-gate-why");
    if(!gate){mark?.remove?.();why?.remove?.();tab.removeAttribute("aria-describedby");continue;}
    if(!mark){mark=document.createElement("span");mark.setAttribute("class","step-gate");mark.setAttribute("aria-hidden","true");tab.appendChild(mark);}
    if(!why){why=document.createElement("span");why.setAttribute("class","step-gate-why");why.setAttribute("id","stepGateWhy-"+step);tab.appendChild(why);}
    const items=gateItems(step,gates);

    const stale=items.includes("Changes need checking")&&!items.includes("a successful Slice & check");
    const markState=gate.ok?(gate.fix?"fix":"ok"):stale?"stale":"locked";
    mark.setAttribute("data-state",markState);mark.textContent=markState==="ok"?"✓":markState==="locked"?"🔒︎":"⚠";
    why.textContent=text;why.hidden=!text;
    if(text)tab.setAttribute("aria-describedby","stepGateWhy-"+step);else tab.removeAttribute("aria-describedby");
  }
  for(const button of document.querySelectorAll("[data-next]")){
    const target=button.dataset.next,gate=gates?.[target],text=gate&&!gate.ok?stepGateText(target,gates):"";
    if(text)button.setAttribute("aria-disabled","true");else button.removeAttribute("aria-disabled");
  }

  for(const hint of document.querySelectorAll("[data-gate-for]")){
    const target=hint.getAttribute("data-gate-for"),gate=gates?.[target],text=gate?stepGateText(target,gates):"";
    hint.textContent=text;hint.hidden=!text;
  }

  const reason=document.getElementById("stepGateReason");

  if(UI.gateRefusal&&UI.gateRefused&&gates?.[UI.gateRefused]){
    if(gates[UI.gateRefused].ok){UI.gateRefusal="";UI.gateRefused="";}
    else UI.gateRefusal=stepGateText(UI.gateRefused,gates);
  }
  if(reason){
    const here=gates?.[UI.step],text=UI.gateRefusal||(here&&!here.ok?stepGateText(UI.step,gates):"");
    if(UI.gateRefusal&&UI.gateAnnounce){UI.gateAnnounce=false;announce(reason,text);}
    else if(reason.textContent.replace(/ $/,"")!==text){reason.textContent=text;reason.hidden=!text;}
    else reason.hidden=!text;
  }

  const shown=reason&&!reason.hidden?reason.textContent.replace(/ $/,""):"";
  if(shown)for(const hint of document.querySelectorAll("[data-gate-for]"))if(hint.textContent===shown)hint.hidden=true;

  const plateAction=gateAction("plate registration"),placeHint=document.querySelector('[data-gate-for="place"]');
  const partSays=!!placeHint&&!placeHint.hidden&&placeHint.textContent===plateAction;

  const facts=gates?stepGateFacts():null;
  const early=S.meta.step_gate_basis?.mode==="build"&&facts?.cell==="lc50s"&&!facts.plate_registered&&shown!==plateAction&&!partSays;
  const notice=document.getElementById("partPlateNotice");
  if(notice)notice.hidden=!early;
  for(const [id,visible] of [["stepGateJump",shown===plateAction],["placeGateJump",partSays],["partPlateJump",early]]){
    const jump=document.getElementById(id);
    if(jump){jump.hidden=!visible;jump.onclick=openPlateSetup;}
  }

  const bar=document.getElementById("stepGateBar"),barJump=document.getElementById("stepGateJump");
  if(bar)bar.hidden=(!reason||reason.hidden)&&(!barJump||barJump.hidden);
  paintNeeded();
  return gates;
}



function switchStep(step, focus=false, how="user"){
  if(!stepOrder().includes(step)) step="prepare";
  if(!S.meta.workbench) step="review";
  const gates=how==="reveal"?null:stepGates();
  UI.gateRefusal="";UI.gateRefused="";
  if(gates){
    const from=Math.max(0,stepOrder().indexOf(UI.step)),to=stepOrder().indexOf(step);
    if(to>from&&!gates[step].ok){
      UI.gateRefusal=stepGateText(step,gates);UI.gateRefused=step;
      if(how!=="advance"){UI.gateAnnounce=true;paintStepGates();return false;}
      let best=from;
      for(let i=from+1;i<=to&&gates[stepOrder()[i]].ok;i++)best=i;
      step=stepOrder()[best];
    }
  }
  if(UI.step==="place" && step!=="place") window.waamPlacement?.cancel();
  if(UI.step!==step)window.waamSections?.captureStep(UI.step);
  UI.step=step;
  for(const tab of document.querySelectorAll("[data-step]")){
    const selected=tab.dataset.step===step;
    tab.setAttribute("aria-selected",String(selected));
    tab.tabIndex=selected?0:-1;
    if(selected && focus) tab.focus();
  }
  for(const panel of document.querySelectorAll(".step-panel")) panel.hidden=panel.id!=="step-"+step;
  window.waamSections?.stepChanged();
  if(window.waamSections)window.waamSections.restoreStep(step);
  else document.querySelector("aside").scrollTop=0;
  if(step!=="place") document.getElementById("movePart").checked=false;
  window.waamPlacement?.update();
  rememberView();
  paintStepGates();
  draw();
  return true;
}

function openStep(step, focus=false, how="user"){
  window.waamWindow?.showInspector();
  return switchStep(step,focus,how);
}

function startUnsaved(){UI.startedUnsaved=true;rememberView();paintStepGates();}

function stepGateCheckFailed(message){
  UI.checkFailure=String(message||"");
  const fields=checkFailureFields(),field=fields[0];


  const owner=field?field.closest(".step-panel").id.replace("step-",""):S.meta.step_gate_basis?.unmatched_step;
  const status=document.getElementById("placementStatus");

  if(status&&status.textContent!==UI.placeFailure)UI.placeFailure="";
  if(status&&UI.checkFailure&&owner==="place")status.textContent=UI.placeFailure=fieldNotePointer(fields)||UI.checkFailure;
  else if(status&&UI.placeFailure){status.textContent="";UI.placeFailure="";}
  paintStepGates();
  return field||null;
}

function fieldNotePointer(fields){
  const noted=[];
  for(const line of UI.checkFailure.split("\n")){
    const field=fields.find(candidate=>{
      const note=document.getElementById(candidate.id+"Error");
      return !!line&&!!note&&!note.hidden&&note.textContent===line;
    });
    if(!field)return "";
    if(!noted.includes(field))noted.push(field);
  }
  return "Fix "+noted.map(fieldLabel).join(" and ")+(noted.length>1?" (see the notes under them).":" (see the note under it).");
}



function railToolKey(){return "waamTool:"+UI.storage;}
function rememberTool(name){
  try{if(name)localStorage.setItem(railToolKey(),name);else localStorage.removeItem(railToolKey());}catch(e){              }
}
function openRunLog(focus=true){
  const drawer=document.getElementById("toolDrawer"),panel=document.getElementById("runPanel");
  if(!drawer)return false;
  drawer.hidden=false;if(document.body)document.body.dataset.toolOpen="run-log";
  document.getElementById("toolRunLog")?.setAttribute("aria-expanded","true");

  if(panel&&!panel.open)panel.open=true;
  rememberTool("run-log");
  if(focus)document.getElementById("toolDrawerClose")?.focus();
  return true;
}
function closeRunLog(focus=true){
  const drawer=document.getElementById("toolDrawer"),panel=document.getElementById("runPanel");
  if(!drawer||drawer.hidden)return false;
  drawer.hidden=true;if(document.body)delete document.body.dataset.toolOpen;
  document.getElementById("toolRunLog")?.setAttribute("aria-expanded","false");
  if(panel)panel.open=false;
  rememberTool(null);
  if(focus)document.getElementById("toolRunLog")?.focus();
  return true;
}
function initializeRailTools(){
  const button=document.getElementById("toolRunLog");
  if(!button)return;
  if(!S.meta.workbench){document.getElementById("railTools").hidden=true;return;}
  button.onclick=()=>{if(document.getElementById("toolDrawer").hidden)openRunLog();else closeRunLog();};
  document.getElementById("toolDrawerClose").onclick=()=>closeRunLog();


  document.addEventListener("keydown",event=>{
    if(event.key!=="Escape"||event.defaultPrevented)return;
    const dialog=event.target?.closest?.('dialog,[role="dialog"]');
    if(dialog&&dialog.id!=="toolDrawer")return;
    try{if(document.querySelector?.("dialog[open]:modal"))return;}catch(e){                       }
    if(closeRunLog())event.preventDefault?.();
  });
  for(const [id,name] of [["wbCellLiveBtn","live"],["wbCellCameraBtn","camera"]]){
    const tool=document.getElementById(id),note=document.getElementById(id==="wbCellLiveBtn"?"cellLiveNote":"cellCameraNote");
    if(!tool)continue;
    tool.addEventListener("click",()=>rememberTool(name));

    const mirror=()=>{tool.title=note?.textContent||"";};
    if(note&&window.MutationObserver)new window.MutationObserver(mirror).observe(note,{childList:true,characterData:true,subtree:true});
  }
  let saved=null;
  try{saved=localStorage.getItem(railToolKey());}catch(e){              }
  if(saved==="run-log")openRunLog(false);
  else if(saved==="live"||saved==="camera"){

    const tool=document.getElementById(saved==="live"?"wbCellLiveBtn":"wbCellCameraBtn");
    if(tool&&!tool.disabled)tool.click();
    else if(tool&&window.MutationObserver){
      const once=new window.MutationObserver(()=>{if(!tool.disabled){once.disconnect();tool.click();}});
      once.observe(tool,{attributes:true,attributeFilter:["disabled"]});
    }
  }
}
function rememberView(nextStep){
  if(nextStep) UI.step=nextStep;
  try{
    const flags={};
    for(const el of document.querySelectorAll(".layers-body input")) flags[el.id]=el.checked;
    sessionStorage.setItem(UI.storage,JSON.stringify({step:nextStep||UI.step,view:UI.view,title:S.meta.title,owner:UI.viewOwner||null,
      preferencesPending:!!UI.preferencesPending,unsaved:!!UI.startedUnsaved,
      ...camera(),panX:panX/(canvas.width||1),panY:panY/(canvas.height||1),
      cursor,style:renderStyle.value,speed:document.getElementById("speed").value,flags}));
  }catch(e){                                                              }
}
function camera(){
  return {center:[cx,cy,cz],span,yaw,pitch,zoom,panX,panY,perspective,dolly};
}
function restoreCamera(v){
  [cx,cy,cz]=v.center;
  ({span,yaw,pitch,zoom,panX,panY}=v);
  perspective=v.perspective===true;
  dolly=Number.isFinite(v.dolly)?v.dolly:0;
  updateProjectionControl();rememberView();
}
function panCamera(dx,dy){
  let scale=cameraScale();
  if(perspective){
    const eyeDist=cameraEyeDistance();

    scale*=eyeDist/Math.max(Math.abs(eyeDist-dolly),eyeDist*.02);
  }
  const sy=Math.sin(yaw),cyaw=Math.cos(yaw),sp=Math.sin(pitch),cp=Math.cos(pitch);
  cx+=(-cyaw*dx+sy*sp*dy)/scale;
  cy+=(sy*dx+cyaw*sp*dy)/scale;
  cz+=cp*dy/scale;
}
function updateProjectionControl(){
  const button=document.getElementById("projectionToggle");
  button.textContent=perspective?"Persp":"Ortho";
  button.setAttribute("aria-pressed",String(perspective));
  button.title=perspective?"Switch to orthographic projection":"Switch to perspective projection for free travel";
  document.getElementById("hud").textContent=(gpu && gpu.active?"":"Basic preview · ")+
    "Drag to orbit · Shift / middle-drag to pan · "+
    (perspective?"Scroll to travel · Shift-scroll for fine travel":"Scroll to zoom");
}
function togglePerspective(){
  if(UI.busy) return;
  window.waamPlacement?.cancel();drag=null;
  perspective=!perspective;
  updateProjectionControl();draw();rememberView();
}
function frameView(view){
  window.waamPlacement?.cancel();
  UI.view=view;
  panX=panY=dolly=0;
  zoom=view==="part"?partZoom:1.45;
  [cx,cy,cz]=view==="part"?[pcx,pcy,pcz]:cellCenter;
  document.getElementById("cellView").setAttribute("aria-pressed",String(view==="cell"));
  document.getElementById("partView").setAttribute("aria-pressed",String(view==="part"));
  draw();rememberView();
}
function setBusy(message){
  UI.busy=!!message;
  document.getElementById("busy").hidden=!message;
  document.getElementById("wb").setAttribute("aria-busy",String(!!message));
  for(const el of document.querySelectorAll("#cellView, #partView, #fitView, #showCompleted, #projectionToggle, [data-camera]")) el.disabled=!!message;
  if(message){
    setPlaying(false);
    document.getElementById("busyText").textContent=message;
  }
  window.waamPlacement?.update();
  window.waamLibrary?.update();
  window.waamHelp?.refresh();
  window.waamSections?.stepChanged();
}

function standardView(name){
  if(UI.busy) return;
  window.waamPlacement?.cancel();
  const views={iso:[-.85,.60],top:[0,Math.PI/2],front:[0,0],right:[-Math.PI/2,0]};
  const next=views[name];if(!next) return;
  yaw=next[0];pitch=next[1];frameView("part");
}
function revealField(field){
  if(window.waamSections)window.waamSections.reveal(field);
  else{
    const panel=field.closest(".step-panel");
    if(panel) openStep(panel.id.replace("step-",""),false,"reveal");
    for(let detail=field.parentElement;detail;detail=detail.parentElement){
      if(detail.tagName==="DETAILS"||detail.tag==="details")detail.open=true;
    }
  }
  if(window.waamUnits)window.waamUnits.focus(field);
  else{field.focus();field.reportValidity();}
}


function sourceSelection(name,pending=false){
  const loaded=name!==null;
  document.getElementById("stlUnitsRow").hidden=!loaded;
  const info=document.getElementById("sourceInfo");
  if(pending) info.textContent=name+" · ready to slice";
  else if(loaded && S.meta.stl){
    const dims=S.meta.stl.size_mm.map(v=>window.waamUnits?.number(v,"length",1)||Number(v).toFixed(1)).join(" × ");
    const units={mm:"millimetres",in:"inches",m:"metres"}[S.meta.stl.resolved_units]||S.meta.stl.resolved_units;
    info.textContent=name+" · "+dims+" "+(window.waamUnits?.label()||"mm")+" ("+units+")";
  }else if(loaded) info.textContent=name+" · loaded STL";
  else{
    const shape=document.getElementById("wbShape"),params=S.meta.params||{};
    const sliced=!S.meta.stl&&!params.library&&params.shape===shape.value;
    info.textContent=sliced?"Demo shape: "+shape.options[shape.selectedIndex].text+" · sliced":
      "Demo shape selected. Slice to update the preview.";
  }
}
function updateCorrectionControls(){
  const crashes=S.violations.filter(v=>v.blocking);
  const beadOnly=crashes.length>0 && crashes.every(v=>/^bead(?:\b|[_#:\d])/i.test(String(v.obstacle)));
  const correct=document.getElementById("correctBtn");
  const preview=S.meta.cell_profile && S.meta.cell_profile.planning_only;
  correct.disabled=UI.busy || beadOnly || !!preview || !!S.meta.substrate || !S.meta.placement;
  correct.title=S.meta.substrate?"Move the bead within the measured substrate using Place.":preview?S.meta.cell_profile.export_reason:
    beadOnly?"Change the part geometry or slice settings to resolve deposited-bead collisions.":"";
}
function substrateRegistrationError(){
  return window.waamSubstrate?.error() || (S.meta.registration_pending?
    "Substrate registration is pending. In 1 Setup › Measured surface setup, click Calculate & apply surface with the corner entries, or Clear measured surface, before saving or exporting.":"");
}
function buildDraftError(){return window.waamDraft?.error()||"";}

function clearanceState(){
  const registrationError=substrateRegistrationError() || buildDraftError();
  const checked=S.meta.clearance_checked!==false;
  const crashes=S.violations.filter(v=>v.blocking);
  const proximity=S.violations.length-crashes.length;

  const unreach=Number(S.robot?.unreachable)||0;
  const reachUnknown=!registrationError&&checked&&!crashes.length&&(!S.robot||S.robot.ik_checked===false||S.robot.unreachable==null||unreach>0);
  const state=registrationError?"pending":!checked?"pending":crashes.length?"blocked":reachUnknown?"caution":"clear";
  return {registrationError,checked,crashes,proximity,unreach,reachUnknown,state};
}
function renderClearance(){
  try{renderClearanceBody();}finally{paintStepGates();}
}









function reopenChoice(){
  const state=S.meta.build_reopen;
  if(!state||window.waamDraft?.unchecked?.()!=="reopened"||S.toolpath?.moves?.length>0)return null;
  return state.current===true?"open":"choose";
}
function reopenWhen(){
  const at=new Date(S.meta.build_reopen?.saved_at||"");
  return Number.isNaN(at.getTime())?"":at.toDateString()===new Date().toDateString()?at.toLocaleTimeString():at.toLocaleString();
}


function restoredWhen(){
  const restored=window.waamDraft?.restored?.();
  if(!restored)return null;
  if(!restored.at)return "";
  const time=new Date(restored.at);
  return time.toDateString()===new Date().toDateString()?time.toLocaleTimeString():time.toLocaleString();
}
function paintReopenOverlay(){
  const overlay=document.getElementById("reopenOverlay");if(!overlay)return;
  const restored=S.meta.saved_build?.record?.data?.status==="draft"?restoredWhen():null;
  const show=(restored!==null||window.waamDraft?.unchecked?.()==="reopened")&&!(S.toolpath?.moves?.length>0);
  overlay.hidden=!show;
  const discard=document.getElementById("reopenDiscard");
  if(discard&&(restored===null||!show))discard.hidden=true;
  if(!show)return;
  const get=id=>document.getElementById(id),slice=get("sliceBtn"),button=get("reopenRecheck"),why=get("reopenWhy");
  if(restored!==null){
    const part=stepGates()?.prepare,held=!!part&&!part.ok;
    const reason=held?"Finish Setup first. "+stepGateText("prepare"):!slice||slice.disabled?"Checking is not available right now.":"";
    get("reopenTitle").textContent="Your latest changes were restored";
    get("reopenText").textContent="Fred kept the changes made after this build was last saved"+(restored?" (autosaved "+restored+")":"")+
      ". Check them now, or discard them to go back to the saved build.";

    const shown=reason||UI.discardError||"";
    get("reopenText").hidden=false;why.textContent=shown;why.hidden=!shown;
    button.textContent="Check these changes";button.hidden=false;button.disabled=!!reason;
    get("reopenRevert").hidden=true;
    if(discard){discard.hidden=false;discard.disabled=!!UI.busy;}
    return;
  }
  const revert=get("reopenRevert"),choice=reopenChoice(),when=reopenWhen();
  const closed=["closed","archived"].includes(S.meta.saved_build?.record?.data?.status);
  const part=stepGates()?.prepare,held=!!part&&!part.ok;
  const reason=closed?"This build is closed. Copy its settings to a new build to work on it again.":
    held?"Finish Setup first. "+stepGateText("prepare"):
    !slice||slice.disabled?"Re-checking is not available right now.":"";
  const opening=!closed&&!held&&choice==="open"&&UI.reopen==="running";
  const failed=choice==="open"&&typeof UI.reopen==="string"&&UI.reopen!=="running"?UI.reopen:"";
  get("reopenTitle").textContent=closed?"Closed build: nothing to show":
    opening?"Opening the last checked version…":
    failed?"Could not open the last checked version":
    choice==="choose"?"This build changed after its last check":"Saved build: re-check to see it";
  get("reopenText").textContent=opening?"Fred is slicing it again from its saved inputs. Nothing in the build changes.":
    choice==="choose"?"The last checked version"+(when?" was saved "+when:" is still saved")+". Open the latest changes (Fred checks them now), or go back to that version, which replaces them.":
    "Your settings are saved. Re-checking slices them again; jobs you already exported keep their own check.";
  get("reopenText").hidden=closed;
  const cycles=choice==="choose"&&S.meta.build_reopen?.cycles_changed===true;

  const shown=opening?"":reason||failed||(cycles?"Auto cycles were applied after that check, so only the latest changes can be opened.":"");
  why.textContent=shown;why.hidden=!shown;
  button.textContent=choice==="choose"?"Open latest changes":"Re-check now";
  button.hidden=closed||opening;button.disabled=!!reason;
  revert.hidden=closed||choice!=="choose"||cycles;revert.disabled=!!reason||!!UI.busy;
}

async function openLastChecked(){
  if(reopenChoice()!=="open"||UI.reopen!==undefined)return;
  const part=stepGates()?.prepare;
  if((part&&!part.ok)||["closed","archived"].includes(S.meta.saved_build?.record?.data?.status))return;
  UI.reopen="running";paintReopenOverlay();
  const ok=await window.waamBuilds?.replay?.();
  UI.reopen=ok?null:(document.getElementById("buildRecordStatus")?.textContent||"Re-check to open it.");
  paintReopenOverlay();
  if(ok)renderClearance();
}
function renderClearanceBody(){
  const {registrationError,checked,crashes,proximity,unreach,reachUnknown,state}=clearanceState();
  updateCorrectionControls();
  const title=registrationError?(substrateRegistrationError()?"Substrate registration pending":{new:"Not checked yet",reopened:"Re-check saved build"}[window.waamDraft?.unchecked?.()]||"Changes need checking"):!checked?"Clearance not checked":crashes.length?crashes.length+" blocking findings":reachUnknown?(unreach>0?unreach+" unreachable poses":"Torch clearance passed"):"Torch clearance passed";

  const allowed=proximity?`${proximity} expected close ${proximity===1?"pass":"passes"} along the plate or earlier beads (allowed).`:"";
  const detail=registrationError || (!checked?(S.meta.cell_profile?S.meta.cell_profile.export_reason:
    "Slice and check the build before making the program."):
    crashes.length?"Making the program is blocked. Inspect the findings and adjust the part or placement.":
    reachUnknown?(unreach>0?(proximity?proximity+" proximity findings, including permitted support contact. ":"")+"Review the toolpath before making the program. Making the program runs its own checks.":
      "The robot's reach is checked when you export the program."+(allowed?" "+allowed:"")):
    (allowed?allowed+" ":"")+"Review the toolpath before making the program.");
  const reachPending=state==="caution"&&!unreach;
  const badge=document.getElementById("clearanceBadge");
  badge.dataset.state=state;badge.textContent=reachPending?"Torch clearance passed · reach checked at export":title;
  paintReopenOverlay();
  for(const id of ["reviewVerdict","exportVerdict"]){
    const panel=document.getElementById(id);panel.dataset.state=state;
    if(reachPending)panel.dataset.reach="pending";else delete panel.dataset.reach;
    const strong=panel.querySelector("strong");
    strong.textContent=title;
    let pill=panel.querySelector(".verdict-pill");
    if(!pill){
      pill=document.createElement("span");
      pill.setAttribute("class","verdict-pill");
      strong.after(pill);
    }
    pill.textContent="Reach checked at export";
    pill.hidden=!reachPending;
    panel.querySelector("p").textContent=detail;
  }
  const box=document.getElementById("viol");box.replaceChildren();
  if(buildDraftError()){
    const line=document.createElement("p");line.className="help";
    line.textContent="The preview and findings describe the last checked build. Check your current settings to update them.";
    box.appendChild(line);return;
  }
  if(!S.violations.length){
    const line=document.createElement("p");line.className=checked?"clean":"help";
    line.textContent=checked?"No findings at the required margin.":"Clearance has not been evaluated.";
    box.appendChild(line);return;
  }
  const groups=new Map();
  for(const finding of [...crashes,...S.violations.filter(v=>!v.blocking)]){
    const raw=String(finding.obstacle);
    const obstacle=raw==="bead_test_coupon"?"Test substrate":/^bead(?:\b|[_#:\d])/i.test(raw)?"Deposited bead":raw.replace(/_/g," ");
    const key=(finding.blocking?"blocked:":"near:")+obstacle;
    if(!groups.has(key)) groups.set(key,{obstacle,blocking:finding.blocking,items:[]});
    groups.get(key).items.push(finding);
  }
  let index=0;
  for(const group of groups.values()){
    const details=document.createElement("details");details.className="violation-group";details.open=index++===0;
    const summary=document.createElement("summary");
    summary.textContent=group.items.length+" × "+group.obstacle+(group.blocking?" · blocking":" · proximity");
    details.appendChild(summary);
    const hint=document.createElement("p");
    const worst=group.items.reduce((a,b)=>a.clearance<b.clearance?a:b);
    hint.textContent="Minimum clearance "+(window.waamUnits?.format(worst.clearance,"length",1)||worst.clearance.toFixed(1)+" mm")+". "+
      (group.blocking?(group.obstacle==="Deposited bead"?"Change the part geometry or slice settings, then check again.":"Move the part away from this obstacle and check again."):"Inspect the location and confirm the modeled setup.");
    details.appendChild(hint);
    const moves=[...new Map([worst,...group.items].map(v=>[v.move,v])).values()];
    for(const finding of moves.slice(0,6)){
      const button=document.createElement("button");button.type="button";
      button.textContent="Inspect move "+finding.move+" · "+(window.waamUnits?.format(finding.clearance,"length",1)||finding.clearance.toFixed(1)+" mm");
      button.onclick=()=>{setPlaying(false);cursor=Math.min(N-1,Math.max(0,finding.move));slider.value=cursor;frameView("part");};
      details.appendChild(button);
    }
    if(moves.length>6){const more=document.createElement("p");more.textContent=(moves.length-6)+" more affected moves in this group.";details.appendChild(more);}
    box.appendChild(details);
  }
}
function readyForRobotExport(){
  if(UI.busy) return false;
  if(buildDraftError()){
    document.getElementById("wbMsg").textContent=buildDraftError();return false;
  }
  if(substrateRegistrationError()){
    switchStep("setup");window.waamSections?.choose("substrate");
    document.getElementById("wbMsg").textContent=substrateRegistrationError();return false;
  }
  if(S.meta.cell_profile && S.meta.cell_profile.planning_only){
    switchStep("review");
    document.getElementById("wbMsg").textContent=S.meta.cell_profile.export_reason;
    return false;
  }
  if(S.meta.clearance_checked===false || S.violations.some(v=>v.blocking)){
    switchStep("review");
    document.getElementById("wbMsg").textContent="Resolve the clearance findings and check the build before exporting a robot job.";
    return false;
  }
  return true;
}
function initializeStudioUI(){
  const view=document.getElementById("view"), dpr=window.devicePixelRatio||1;
  canvas.width=view.clientWidth*dpr;canvas.height=view.clientHeight*dpr;
  let saved={};
  try{saved=JSON.parse(sessionStorage.getItem(UI.storage)||"{}");}catch(e){}
  if(!location.hash){
    if(Number.isFinite(saved.yaw)) yaw=saved.yaw;
    if(Number.isFinite(saved.pitch)) pitch=Math.max(-1.55,Math.min(1.55,saved.pitch));
    if(Number.isFinite(saved.zoom)) zoom=Math.max(.15,Math.min(200,saved.zoom));
    perspective=saved.perspective===true;
    dolly=saved.title===S.meta.title && Number.isFinite(saved.dolly)?saved.dolly:0;
    if(saved.title===S.meta.title){
      if(Array.isArray(saved.center) && saved.center.length===3 && saved.center.every(Number.isFinite))
        [cx,cy,cz]=saved.center;

      panCamera(Number.isFinite(saved.panX)?saved.panX*canvas.width:0,
                Number.isFinite(saved.panY)?saved.panY*canvas.height:0);
    }
    panX=panY=0;
    if(Number.isFinite(saved.cursor)) cursor=Math.max(0,Math.min(N-1,saved.cursor));
    slider.value=Math.floor(cursor);
  }
  UI.view=saved.view==="part"?"part":"cell";
  if(["solid","wire"].includes(saved.style)) renderStyle.value=saved.style;
  if(["60","180","600","2400"].includes(saved.speed)) document.getElementById("speed").value=saved.speed;
  for(const el of document.querySelectorAll(".layers-body input")){
    if(saved.flags && typeof saved.flags[el.id]==="boolean") el.checked=saved.flags[el.id];
    el.addEventListener("change",()=>rememberView());
  }
  document.getElementById("cellView").setAttribute("aria-pressed",String(UI.view==="cell"));
  document.getElementById("partView").setAttribute("aria-pressed",String(UI.view==="part"));
  document.getElementById("cellView").onclick=()=>frameView("cell");
  document.getElementById("partView").onclick=()=>frameView("part");
  document.getElementById("fitView").onclick=()=>frameView(UI.view);
  document.getElementById("showCompleted").onclick=()=>{
    if(UI.busy)return;
    if(buildDraftError()&&window.waamDraft?.blocked()===null){document.getElementById("wbMsg").textContent=buildDraftError();return;}
    setPlaying(false);cursor=Math.max(0,N-1);slider.value=cursor;frameView("part");
  };
  document.getElementById("projectionToggle").onclick=togglePerspective;
  updateProjectionControl();
  for(const button of document.querySelectorAll("[data-camera]")) button.onclick=()=>standardView(button.dataset.camera);
  for(const tab of document.querySelectorAll("[data-step]")){
    tab.onclick=()=>openStep(tab.dataset.step);
    if(!S.meta.workbench && tab.dataset.step!=="review") tab.disabled=true;
    tab.onkeydown=e=>{

      const vertical=tab.parentElement?.getAttribute?.("aria-orientation")==="vertical";
      if(!["ArrowRight","ArrowLeft","Home","End",...(vertical?["ArrowDown","ArrowUp"]:[])].includes(e.key)) return;
      e.preventDefault();

      const tabs=[...document.querySelectorAll('[data-step]:not(:disabled)')].filter(t=>t===tab||t.getAttribute("aria-disabled")!=="true"), at=tabs.indexOf(tab);
      const forward=e.key==="ArrowRight"||e.key==="ArrowDown";
      const next=e.key==="Home"?0:e.key==="End"?tabs.length-1:(at+(forward?1:-1)+tabs.length)%tabs.length;
      openStep(tabs[next].dataset.step,true);
    };
  }
  for(const button of document.querySelectorAll("[data-next]")) button.onclick=()=>switchStep(button.dataset.next);
  for(const detail of document.querySelectorAll(".accordion")) detail.addEventListener("toggle",()=>{if(detail.open) draw();});
  for(const section of document.querySelectorAll(".workbench-only")) section.hidden=!S.meta.workbench;
  document.getElementById("clearanceBadge").onclick=()=>openStep("review");
  const recheck=document.getElementById("reopenRecheck");

  if(recheck)recheck.onclick=()=>{paintReopenOverlay();if(recheck.disabled||recheck.hidden)return;document.getElementById("sliceBtn").onclick?.();};
  const revertButton=document.getElementById("reopenRevert");
  if(revertButton)revertButton.onclick=()=>{paintReopenOverlay();if(revertButton.disabled||revertButton.hidden)return;void window.waamBuilds?.revert?.();};
  const discardButton=document.getElementById("reopenDiscard");
  if(discardButton)discardButton.onclick=async()=>{
    paintReopenOverlay();if(discardButton.disabled||discardButton.hidden)return;
    discardButton.disabled=true;UI.discardError="";
    const result=await window.waamDraft?.discardRestored?.();
    if(!result?.ok){UI.discardError=result?.error||"Could not discard the changes. Try again.";paintReopenOverlay();}
  };
  document.addEventListener("pointerdown",e=>{
    for(const id of ["layersMenu","layoutMenu","runLogsMenu"]){const menu=document.getElementById(id);if(menu && !menu.contains(e.target)) menu.open=false;}
  });
  window.addEventListener("pagehide",()=>rememberView());
  initializeRailTools();
  UI.startedUnsaved=saved.unsaved===true;

  if(UI.gateBaseline?.basis!==S.meta.step_gate_basis)stepGateBaseline();

  renderClearance();switchStep(saved.step||"setup",false,"advance");
  if(saved.title!==S.meta.title){cursor=0;slider.value=0;frameView(UI.view);}
}
function resizeStudioView(){
  window.waamPlacement?.cancel();
  const view=document.getElementById("view"), dpr=window.devicePixelRatio||1;
  canvas.width=view.clientWidth*dpr;canvas.height=view.clientHeight*dpr;
  draw();rememberView();
}
