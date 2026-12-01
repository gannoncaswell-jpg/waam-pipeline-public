from . import branding


def render_reference_monitor():
    return r"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Camera + thermocouple | Fred</title>
__TYPOGRAPHY__
<style>
:root{color-scheme:dark;--bg:#101318;--panel:#171c24;--line:#303a48;--ink:#e0e7ee;--dim:#a2afbe;--accent:#a4c9e9;--blue:#71baff;--gold:#ffc56b}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.5 var(--ui-font);padding:24px}
main{max-width:1100px;margin:auto}header,.actions,.readings{display:flex;gap:16px;align-items:center;flex-wrap:wrap}
header a{margin-left:auto}h1{font-size:24px}h2{font-size:17px}a{color:var(--accent)}section{background:var(--panel);border:1px solid var(--line);border-radius:var(--ui-radius);padding:16px;margin:16px 0}
.readings{gap:36px}.reading{font-size:32px;font-variant-numeric:tabular-nums}.label,.quiet{color:var(--dim);font-size:13px}.camera{color:var(--accent)}.tc{color:var(--gold)}
.live-grid{display:grid;grid-template-columns:minmax(240px,360px) 1fr;gap:24px;align-items:center}.live-grid img{width:100%;aspect-ratio:4/3;object-fit:contain;background:#000;border-radius:var(--ui-radius)}
button,input,select{font:inherit;padding:10px;border:1px solid var(--line);border-radius:var(--ui-radius);color:var(--ink);background:var(--bg)}button{min-height:44px;cursor:pointer}button.primary{background:var(--accent);color:#142635}button:disabled{opacity:.5;cursor:default}
label{display:flex;flex-direction:column;gap:4px}canvas{display:block;width:100%;height:260px;margin-top:16px}table{width:100%;border-collapse:collapse}td,th{padding:8px;text-align:left;border-bottom:1px solid var(--line)}.scroll{overflow:auto}#message{min-height:24px;color:var(--gold)}[hidden]{display:none!important}
@media(max-width:760px){body{padding:12px}.readings{gap:20px}.reading{font-size:27px}.live-grid{grid-template-columns:1fr}}
:focus-visible{outline:2px solid var(--accent);outline-offset:2px}td{font-variant-numeric:tabular-nums}
</style></head><body><main>
<header><strong>Fred</strong><span>Live instruments</span><a href="/admin/thermal">Camera calibration</a></header>
<h1>Camera + thermocouple</h1><p class="quiet">This window reconnects automatically. A recording continues on the server when you close the window.</p>
<p id="message" role="status" aria-live="polite"></p>
<section><div class="live-grid"><img id="picture" alt="Live thermal camera preview" hidden><div class="readings">
<div><div class="label">Camera · centre area</div><div id="camera" class="reading camera">—</div></div>
<div><div class="label">SAP T4 · Type K</div><div id="tc" class="reading tc">—</div></div>
<div><div class="label">Camera − T4</div><div id="delta" class="reading">—</div></div>
</div></div><p id="quality" class="quiet">Waiting for instrument status</p>
<canvas id="plot" width="1000" height="260" role="img" aria-label="Recent camera and thermocouple temperatures"></canvas>
<p class="quiet"><span class="camera">Blue: camera</span> · <span class="tc">Gold: T4</span>. Gaps and invalid samples are preserved. Provisional readings do not establish tolerance compliance.</p>
<div id="devices" class="quiet"></div></section>
<section><h2>Record a comparison</h2><div class="actions">
<label>Capture name<input id="label" maxlength="100" value="Plate cooling check"></label>
<label>Maximum duration<select id="hours"><option value="1">1 hour</option><option value="2" selected>2 hours</option><option value="4">4 hours</option><option value="12">12 hours</option></select></label>
<button id="start" class="primary" type="button">Start recording</button><button id="stop" type="button" disabled>Stop recording</button>
</div><p id="recording" class="quiet">Checking recordings</p>
<p class="quiet">Records original readings, source quality, timing, settings and exclusions. Starting or stopping a capture does not change the camera calibration or operate the robot.</p>
<div class="scroll"><table><thead><tr><th>Capture</th><th>Started</th><th>Status</th><th>Rows</th><th>Export</th></tr></thead><tbody id="captures"></tbody></table></div></section>
</main><script>
"use strict";
const el=id=>document.getElementById(id);
let active=null;
const value=n=>typeof n==="number"&&Number.isFinite(n)?n.toFixed(2)+" °C":"—";
async function request(url,options){const response=await fetch(url,{cache:"no-store",...options});const data=await response.json();if(!response.ok||data.ok!==true)throw new Error(data.error||"Monitor unavailable");return data;}
function draw(rows){
 const canvas=el("plot"),ctx=canvas.getContext("2d");ctx.clearRect(0,0,canvas.width,canvas.height);
 const samples=rows.filter(r=>r.camera_c!==null||r.t4_c!==null);if(samples.length<2)return;
 const finite=samples.flatMap(r=>[r.camera_c,r.t4_c]).filter(n=>typeof n==="number"&&Number.isFinite(n));if(!finite.length)return;
 const low=Math.floor(Math.min(...finite)-1),high=Math.ceil(Math.max(...finite)+1),left=48,right=980,top=18,bottom=228;
 const first=Date.parse(samples[0].cell_time_utc),last=Date.parse(samples[samples.length-1].cell_time_utc);
 ctx.font='12px "IBM Plex Sans", sans-serif';ctx.fillStyle="#a2afbe";ctx.strokeStyle="#303a48";
 for(let n=0;n<=4;n++){const y=top+(bottom-top)*n/4;ctx.beginPath();ctx.moveTo(left,y);ctx.lineTo(right,y);ctx.stroke();ctx.fillText((high-(high-low)*n/4).toFixed(1),2,y+4);}
 for(const [key,colour] of [["camera_c","#71baff"],["t4_c","#ffc56b"]]){
  ctx.strokeStyle=colour;ctx.lineWidth=2;ctx.beginPath();let previous=null;
  for(const r of samples){const t=Date.parse(r.cell_time_utc),temperature=r[key];const valid=typeof temperature==="number"&&Number.isFinite(temperature)&&(key!=="camera_c"||r.camera_valid===true)&&(key!=="t4_c"||["ok","provisional"].includes(r.reference_quality));
   if(!valid){previous=null;continue;}const x=left+(right-left)*(t-first)/Math.max(1,last-first),y=bottom-(bottom-top)*(temperature-low)/(high-low);
   if(previous===null||t-previous>3000)ctx.moveTo(x,y);else ctx.lineTo(x,y);previous=t;
  }ctx.stroke();
 }
 ctx.fillText(new Date(first).toLocaleTimeString(),left,250);ctx.fillText(new Date(last).toLocaleTimeString(),right-85,250);
}
function render(data){
 active=data.active;const latest=data.latest,row=latest&&latest.row;
 el("camera").textContent=data.stale||!row||!row.camera_valid?"—":value(row.camera_c);
 el("tc").textContent=data.stale||!row||!["ok","provisional"].includes(row.reference_quality)||row.exclusion_reason.includes("reference_unavailable")?"—":value(row.t4_c);
 el("delta").textContent=data.stale?"—":value(row&&row.delta_camera_minus_t4_c);
 el("quality").textContent=data.stale?"Waiting for fresh instrument observations":("Reference: "+row.reference_quality+" · "+(row.exclusion_reason||"Time-matched observation; no tolerance verdict"));
 const preview=data.camera_preview,visible=preview&&!preview.stale&&preview.available&&Number.isInteger(preview.seq);el("picture").hidden=!visible;
 if(visible){const source="/api/cell/thermal/image?seq="+encodeURIComponent(preview.seq);if(el("picture").getAttribute("src")!==source)el("picture").src=source;}
 el("devices").replaceChildren();for(const device of latest?latest.devices:[]){const line=document.createElement("p");line.textContent=device.role+": "+device.state+(device.interface?" · "+device.interface:"")+(device.detail?" · "+device.detail:"");el("devices").append(line);}
 el("start").disabled=Boolean(active);el("stop").disabled=!active;
 el("recording").textContent=active?"Recording "+active.label+" · "+active.rows+" rows · ends "+new Date(active.stop_at_utc).toLocaleString():"No active recording";
 el("captures").replaceChildren();for(const capture of data.captures){const tr=document.createElement("tr");for(const text of [capture.label,new Date(capture.started_utc).toLocaleString(),capture.state,String(capture.rows)]){const td=document.createElement("td");td.textContent=text;tr.append(td);}const td=document.createElement("td"),link=document.createElement("a");link.textContent="Download CSV";link.href="/api/admin/thermal/monitor/csv?id="+encodeURIComponent(capture.id);td.append(link);tr.append(td);el("captures").append(tr);}draw(data.recent);
}
async function poll(){try{render(await request("/api/admin/thermal/monitor"));el("message").textContent="";}catch(error){el("message").textContent=error.message;el("camera").textContent="—";el("tc").textContent="—";el("delta").textContent="—";}finally{setTimeout(poll,1000);}}
async function control(body){try{await request("/api/admin/thermal/monitor",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(body)});}catch(error){el("message").textContent=error.message;}}
el("start").addEventListener("click",()=>control({action:"start",label:el("label").value,hours:Number(el("hours").value)}));
el("stop").addEventListener("click",()=>{if(active)control({action:"stop",id:active.id});});
poll();
</script></body></html>""".replace("__TYPOGRAPHY__", branding.typography_style())
