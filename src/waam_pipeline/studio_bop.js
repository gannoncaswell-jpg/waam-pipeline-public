

(function(root){
  "use strict";
  const label=(r,j)=>String.fromCharCode(65+r)+(j+1);
  function canonical(v){
    if(Array.isArray(v))return v.map(canonical);
    if(v&&typeof v==="object")return Object.fromEntries(Object.keys(v).sort().map(k=>[k,canonical(v[k])]));
    return v;
  }

  const toJSON=layout=>JSON.stringify(canonical(layout));
  function beads(layout){
    const g=layout.grid,out=[];let previous=null,k=0;
    for(let r=0;r<g.rows;r++){
      const cx=(r-(g.rows-1)/2)*g.row_spacing_mm,vertical=(g.angles[r]??g.angles[g.angles.length-1])===90;
      for(let j=0;j<g.per_row;j++){
        const name=label(r,j),o=layout.beads[name]||{};
        const across=(j-(g.per_row-1)/2)*g.pitch_mm,half=(o.length_mm??g.length_mm)/2;
        const [x,y]=vertical?[cx+across,0]:[cx,across];
        let a=vertical?[x,y-half]:[x-half,y],b=vertical?[x,y+half]:[x+half,y];
        if(!o.skip){
          const d=p=>Math.hypot(previous[0]-p[0],previous[1]-p[1]);
          if(layout.start==="alternate"&&k%2)[a,b]=[b,a];
          else if(layout.start==="nearest"&&previous&&d(b)<d(a)-1e-9)[a,b]=[b,a];
          previous=b;k++;
        }
        out.push({label:name,start:a,end:b,length_mm:2*half,preset:o.preset??null,asf:o.asf??null,skip:!!o.skip});
      }
    }
    return out;
  }
  function pivot(list){
    const pts=list.filter(b=>!b.skip).flatMap(b=>[b.start,b.end]);
    if(!pts.length)return [0,0];
    const xs=pts.map(p=>p[0]),ys=pts.map(p=>p[1]);
    return [(Math.min(...xs)+Math.max(...xs))/2,(Math.min(...ys)+Math.max(...ys))/2];
  }


  function arcSchedule(rows,fallback){
    if(!rows?.some(r=>r.asf!==null&&r.asf!==undefined))return "";
    const def=/^\d{1,4}$/.test(String(fallback??"").trim())?Number(fallback):null;
    const n=rows.map(r=>r.asf??def);
    if(n.some(v=>v===null||v<1||v>1000))return "";
    const parts=[];let first=0;
    for(let i=1;i<=n.length;i++)if(i===n.length||n[i]!==n[first]){
      parts.push((i-1===first?String(first):first+"-"+(i-1))+":"+n[first]);first=i;
    }
    return parts.join(";");
  }
  function draw(ctx,w,h,layout,list,corners,width){
    const p=layout.plate,pad=16,s=Math.min((w-2*pad)/p.length_mm,(h-2*pad)/p.width_mm);
    const X=x=>w/2+x*s,Y=y=>h/2-y*s,m=layout.grid.margin_mm;
    ctx.clearRect(0,0,w,h);ctx.font='11px "IBM Plex Sans", sans-serif';ctx.fillStyle=ctx.strokeStyle="#8a8f98";ctx.lineWidth=1;
    ctx.setLineDash([]);ctx.strokeRect(X(-p.length_mm/2),Y(p.width_mm/2),p.length_mm*s,p.width_mm*s);
    ctx.setLineDash([3,3]);ctx.strokeRect(X(-p.length_mm/2+m),Y(p.width_mm/2-m),(p.length_mm-2*m)*s,(p.width_mm-2*m)*s);
    ctx.setLineDash([]);
    (corners||[]).forEach((c,i)=>{
      ctx.beginPath();ctx.arc(X(c[0]),Y(c[1]),4,0,2*Math.PI);ctx.stroke();ctx.fillText("C"+(i+1),X(c[0])+5,Y(c[1])-5);
    });
    let welded=0;
    for(const b of list){
      const [x0,y0,x1,y1]=[X(b.start[0]),Y(b.start[1]),X(b.end[0]),Y(b.end[1])];
      ctx.strokeStyle=b.skip?"#8a8f98":"#d97a2b";ctx.setLineDash(b.skip?[4,4]:[]);
      ctx.lineWidth=Math.max(2,width(b)*s);
      ctx.beginPath();ctx.moveTo(x0,y0);ctx.lineTo(x1,y1);ctx.stroke();
      ctx.setLineDash([]);ctx.lineWidth=1;
      if(!b.skip){

        const len=Math.hypot(x1-x0,y1-y0)||1,ux=(x1-x0)/len,uy=(y1-y0)/len,tipX=x0+ux*9,tipY=y0+uy*9;
        ctx.fillStyle="#2b7bd9";ctx.beginPath();ctx.moveTo(tipX,tipY);
        ctx.lineTo(tipX-ux*7-uy*4,tipY-uy*7+ux*4);ctx.lineTo(tipX-ux*7+uy*4,tipY-uy*7-ux*4);ctx.fill();
        welded++;
      }
      ctx.fillStyle="#8a8f98";ctx.fillText(b.label,(x0+x1)/2+4,(y0+y1)/2-4);
    }
    return welded;
  }
  const FIELDS={wbBopLength:["plate","length_mm"],wbBopWidth:["plate","width_mm"],wbBopRows:["grid","rows"],
    wbBopPerRow:["grid","per_row"],wbBopBeadLength:["grid","length_mm"],wbBopPitch:["grid","pitch_mm"],
    wbBopRowSpacing:["grid","row_spacing_mm"],wbBopMargin:["grid","margin_mm"]};
  function create(env){
    const doc=env.document,get=id=>doc.getElementById(id);
    const hidden=get("wbBopLayout"),tbody=get("bopBeadRows"),sketchCanvas=get("bopSketch"),status=get("bopStatus");
    let layout=null,shown=null,labels="",presetCount=-1;
    const active=()=>env.active();
    function readTable(){
      const out={};
      for(const tr of tbody.querySelectorAll("tr")){
        const name=tr.dataset.bead,o={},cell=f=>tr.querySelector('[data-field="'+f+'"]');
        const len=cell("length").value.trim(),sched=cell("schedule").value.trim();
        if(len)o.length_mm=Number(len);
        if(/^#?\d{1,4}$/.test(sched))o.asf=Number(sched.replace("#",""));else if(sched)o.preset=sched;
        if(cell("skip").checked)o.skip=true;
        if(Object.keys(o).length)out[name]=o;
      }
      return out;
    }
    function fromFields(){
      const next={version:1,plate:{thickness_mm:Number(env.thickness())},grid:{},start:get("wbBopStart").value,beads:{}};
      for(const [id,[part,key]] of Object.entries(FIELDS))next[part][key]=Number(get(id).value);
      const angles=get("wbBopAngles").value.split(/[\s,]+/).filter(Boolean).map(Number);
      next.grid.angles=(angles.length?angles:[0]).slice(0,Math.max(1,next.grid.rows||1));
      const kept=Object.entries(readTable()).filter(([name])=>
        name.charCodeAt(0)-65<next.grid.rows&&Number(name.slice(1))<=next.grid.per_row);
      next.beads=Object.fromEntries(kept);
      return next;
    }
    function cellInput(type,field,value,aria){
      const input=doc.createElement("input");
      input.setAttribute("type",type);input.type=type;input.dataset.field=field;input.setAttribute("data-field",field);
      input.setAttribute("aria-label",aria);
      if(type==="checkbox")input.checked=!!value;else{input.value=value;input.setAttribute("autocomplete","off");}
      input.addEventListener(type==="checkbox"?"change":"input",update);
      return input;
    }
    function paintTable(list){
      const key=list.map(b=>b.label).join();
      if(key===labels)return;
      labels=key;tbody.replaceChildren();
      for(const b of list){
        const o=layout.beads[b.label]||{},tr=doc.createElement("tr");
        tr.dataset.bead=b.label;tr.setAttribute("data-bead",b.label);
        const th=doc.createElement("th");th.textContent=b.label;th.setAttribute("scope","row");tr.appendChild(th);
        const cells=[cellInput("text","length",o.length_mm??"",b.label+" length in mm, blank for the grid length"),
          cellInput("text","schedule",o.preset??(o.asf??""),b.label+" bead preset or ASF#, blank for the page default"),
          cellInput("checkbox","skip",o.skip,"Skip "+b.label)];
        cells[0].setAttribute("inputmode","decimal");cells[1].setAttribute("list","bopPresetList");
        for(const input of cells){const td=doc.createElement("td");td.appendChild(input);tr.appendChild(td);}
        tbody.appendChild(tr);
      }
    }
    function sketch(list){
      const ctx=sketchCanvas?.getContext?.("2d");
      if(!ctx)return 0;
      const meta=env.state().meta,sub=meta.substrate,checked=meta.slicing?.bop;
      const widths=Object.fromEntries((checked?.beads||[]).map(r=>[r.label,r.width_mm]));
      const [ox,oy]=env.offset(),[px,py]=pivot(list);
      const corners=sub?.corners_uv_mm?.map(c=>[c[0]+px-ox,c[1]+py-oy]);
      return draw(ctx,sketchCanvas.width,sketchCanvas.height,layout,list,corners,b=>widths[b.label]??env.beadWidth());
    }
    function describe(list){
      const welded=list.filter(b=>!b.skip).length,checked=env.state().meta.slicing?.bop;
      const warnings=checked&&env.state().meta.params?.bop_layout===hidden.value?checked.warnings||[]:[];
      status.textContent=welded+" beads welded"+(welded<list.length?", "+(list.length-welded)+" skipped":"")+
        ". Numbers weld in order; arrows mark each start."+(warnings.length?" "+warnings.join(". ")+".":"");
    }
    function render(){
      const list=beads(layout);
      paintTable(list);describe(list);sketch(list);
      const presets=env.presets();
      if(presets.length!==presetCount){
        presetCount=presets.length;const listEl=get("bopPresetList");listEl.replaceChildren();
        for(const p of presets){const o=doc.createElement("option");o.value=p.id;o.textContent=p.label;listEl.appendChild(o);}
      }
      return list;
    }
    function update(){
      if(!active())return;
      layout=fromFields();
      const g=layout.grid;
      if(!(g.rows>=1&&g.rows<=8&&g.per_row>=1&&g.per_row<=20&&g.rows*g.per_row<=60)||
         !Object.values(FIELDS).every(([part,key])=>Number.isFinite(layout[part][key]))){
        status.textContent="Enter 1 to 8 rows of 1 to 20 beads (at most 60) and every size in mm.";return;
      }
      const list=render();
      hidden.value=shown=toJSON(layout);
      if(env.state().meta.substrate)env.place(pivot(list));
      env.changed();
    }
    function load(text){
      let next;
      try{next=JSON.parse(text);}catch(e){return false;}
      if(!next?.plate||!next?.grid)return false;
      for(const [id,[part,key]] of Object.entries(FIELDS))get(id).value=String(next[part][key]);
      get("wbBopAngles").value=next.grid.angles.join(",");get("wbBopStart").value=next.start;
      layout={...next,beads:next.beads||{}};labels="";shown=text;render();
      return true;
    }
    function paint(){
      if(!active())return;
      if(hidden.value&&hidden.value!==shown&&load(hidden.value))return;
      if(!hidden.value){
        const size=env.state().meta.substrate?.size_mm;
        if(size){get("wbBopLength").value=String(+size[0].toFixed(1));get("wbBopWidth").value=String(+size[1].toFixed(1));}
        update();return;
      }
      if(layout)render();
    }
    for(const id of [...Object.keys(FIELDS),"wbBopAngles"])get(id).addEventListener("input",update);
    get("wbBopStart").addEventListener("change",update);
    return {paint,update,layout:()=>layout};
  }
  root.WaamBop={create,beads,pivot,arcSchedule,draw,toJSON};
})(typeof module==="object"&&module.exports?module.exports:window);
