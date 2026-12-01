from . import branding


def render_range_calibration(*, admin=False):
    page = _PAGE.replace("__TYPOGRAPHY__", branding.typography_style())
    return page.replace("__ADMIN__", "true" if admin else "false")


_PAGE = r'''<!doctype html>
<html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Range calibration | Fred</title>
__TYPOGRAPHY__
<style>
:root{color-scheme:dark;--bg:#161b21;--panel:#1b2229;--line:#35404c;--ink:#e8edf2;--accent:#a4c9e9}
body{background:var(--bg);color:var(--ink);font:14px/1.5 var(--ui-font);margin:20px}main{max-width:1050px;margin:auto}
section{background:var(--panel);border:1px solid var(--line);padding:14px;margin:12px 0;border-radius:var(--ui-radius)}h1{font-size:22px}h2{font-size:17px}
button,input{font:inherit;color:inherit;background:#232e40;border:1px solid #54647c;padding:8px;border-radius:var(--ui-radius);margin:4px}
input{width:230px;max-width:100%;box-sizing:border-box;margin-inline:0}table{border-collapse:collapse;width:100%}th,td{text-align:left;padding:5px;border-bottom:1px solid #394455}
svg{width:100%;height:260px;background:#0c0f14}p,td{overflow-wrap:anywhere}.quiet{color:#9aa4b4}.error{color:#ff9b89}
.table-wrap{max-width:100%;overflow-x:auto}.table-wrap table{min-width:30rem;font-variant-numeric:tabular-nums}
:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
</style><main><h1>Range calibration</h1>
<p>Case-2 readings below 200 °C need a reviewed range calibration. Fits are automatic; only an administrator can accept one. Acceptance refreshes estimates in open records; measured and sealed records are preserved.</p>
<p class="quiet">All values below are °C. Counts are pixels; ± is twice the robust residual spread, with at least ±15 °C below 145 °C. Missing coverage stays unavailable.</p>
<div id="actions" hidden><label>Recording IDs or build IDs <input id="runs" placeholder="93 110 or a saved run ID"></label><button id="refit">Refit from runs</button></div>
<p id="message" role="status"></p><div id="curves"></div><section><h2>Switch evidence</h2><div id="switches"></div></section>
<script>
"use strict";
const admin=__ADMIN__,get=id=>document.getElementById(id),ns="http://www.w3.org/2000/svg";
const colours=["#e9af68","#b99be8","#6dc9a7","#e6869c"];
function node(tag,text){const n=document.createElement(tag);if(text!==undefined)n.textContent=text;return n;}
function number(v){return typeof v==="number"&&Number.isFinite(v)?v.toFixed(2):"—";}
function button(text,body){const b=node("button",text);b.addEventListener("click",()=>mutate(body));return b;}
async function mutate(body){
  get("message").textContent="Working…";
  try{const response=await fetch("/api/admin/thermal/range-calibration",{method:"POST",credentials:"same-origin",
    headers:{"Content-Type":"application/json"},body:JSON.stringify(body)});
    const data=await response.json();if(!response.ok)throw new Error(data.error||"Calibration action failed");
    await load();if(data.refresh?.errors?.length){get("message").textContent="Accepted, but some records could not refresh: "+data.refresh.errors.map(e=>e.run+": "+e.error).join("; ");return;}
    get("message").textContent=data.diagnostics?.length?"Fit finished with exclusions; see details below.":"Saved.";
  }catch(e){get("message").textContent=e.message;}
}
function plot(curve){
  const svg=document.createElementNS(ns,"svg");svg.setAttribute("viewBox","0 0 600 260");
  svg.setAttribute("role","img");svg.setAttribute("aria-label","Reported case-2 temperature versus corrected temperature; blue pooled curve, individually coloured switches");
  function line(bins,colour){let points=[];let last=null;
    function flush(){if(!points.length)return;const p=document.createElementNS(ns,"polyline");p.setAttribute("points",points.join(" "));
      p.setAttribute("fill","none");p.setAttribute("stroke",colour);p.setAttribute("stroke-width","2");svg.appendChild(p);points=[];}
    for(const b of bins){if(b.count<50){flush();last=null;continue;}if(last!==null&&last!==b.low_c)flush();
      points.push((40+(b.reported_c-100)*5.2)+","+(225-b.estimate_c*.6));last=b.high_c;}flush();}
  (curve.switches||[]).forEach((s,i)=>line(s.bins,colours[i%colours.length]));line(curve.bins,"#63b9ff");
  for(const [x,y,text] of [[40,250,"100 °C reported"],[450,250,"200 °C reported"],[5,18,"350 °C corrected"],[5,225,"0 °C"]]){
    const label=document.createElementNS(ns,"text");label.setAttribute("x",x);label.setAttribute("y",y);label.setAttribute("fill","#aab8cd");label.textContent=text;svg.appendChild(label);}
  return svg;
}
function card(curve,accepted){
  const section=node("section");section.appendChild(node("h2",(accepted?"Current accepted curve":"Candidate for review")+" · "+curve.serial+" · emissivity "+curve.emissivity));
  section.appendChild(node("p",accepted?"Accepted by "+curve.accepted_by+" at "+curve.accepted_at:"Not used for readings until accepted."));
  section.appendChild(node("p","Record "+curve.id));section.appendChild(plot(curve));
  (curve.switches||[]).forEach((s,i)=>{const label=node("p","Switch "+new Date(s.switch_at*1000).toISOString());label.style.color=colours[i%colours.length];section.appendChild(label);});
  if(curve.recording_identities?.length){const details=node("details");details.appendChild(node("summary","Historical camera identity: "+curve.recording_identities.length+" original recordings"));
    for(const r of curve.recording_identities)details.appendChild(node("p",r.recording+" · camera "+r.serial+" · recording "+r.run_key+" · settings SHA-256 "+r.settings_sha256));section.appendChild(details);}
  const table=node("table"),head=node("tr");for(const title of ["Reported bin","Estimate","±","Pixels","Coverage"])head.appendChild(node("th",title));table.appendChild(head);
  for(const b of curve.bins){const row=node("tr");for(const text of [b.low_c+"–"+b.high_c,number(b.estimate_c),number(b.plus_minus_c),b.count,b.count>=50?"Available":"Insufficient pixels"])row.appendChild(node("td",text));table.appendChild(row);}
  const wrap=node("div");wrap.className="table-wrap";wrap.appendChild(table);section.appendChild(wrap);
  if(admin&&!accepted)section.appendChild(button("Accept this curve",{action:"accept",id:curve.id}));return section;
}
async function load(){
  const response=await fetch("/api/cell/thermal/range-calibration",{credentials:"same-origin",cache:"no-store"});
  const data=await response.json();if(!response.ok)throw new Error(data.error||"Cannot read calibration history");
  get("curves").replaceChildren();
  if(!data.current.length&&!data.candidates.length)get("curves").appendChild(node("p","No fitted range calibration yet."));
  for(const c of data.current)get("curves").appendChild(card(c,true));
  for(const c of data.candidates)get("curves").appendChild(card(c,false));
  get("switches").replaceChildren();
  for(const s of data.switches){const row=node("p",s.serial+" · "+new Date(s.switch_at*1000).toISOString()+" · "+s.decision+
      (s.conflicting_bins.length?" · conflicting bins: "+s.conflicting_bins.join(", "):""));
    if(admin&&s.decision==="flagged"){row.appendChild(button("Include switch",{action:"switch",id:s.id,decision:"accepted"}));
      row.appendChild(button("Reject switch",{action:"switch",id:s.id,decision:"rejected"}));}get("switches").appendChild(row);}
  for(const d of data.diagnostics)get("switches").appendChild(node("p","Excluded: "+(d.run_id||"")+" "+d.switch_at+" — "+d.reason));
}
get("actions").hidden=!admin;
get("refit").addEventListener("click",()=>mutate({action:"refit",runs:get("runs").value.trim().split(/[\s,]+/).filter(Boolean)}));
load().catch(e=>{get("message").textContent=e.message;});
</script></main></html>'''
