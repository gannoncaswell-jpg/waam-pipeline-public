


(function(root){
  "use strict";
  const FAMILIES=["STT","CV","Pulse","Rapid X"];
  const WATCHED=["wbWire","wbWfs","wbTravel","wbCtwd","wbFiller","wbBead","wbLh","wbWallThickness",
    "wbStepover","wbSlicer","wbFill","wbShape","wbBeadPresetSelect"];

  const ESCAPED=new RegExp("[&<>"+String.fromCharCode(34,39)+"]","g");
  const esc=text=>String(text).replace(ESCAPED,c=>"&#"+c.charCodeAt(0)+";");
  const SVG_STYLE="<style>.bp-plate{fill:var(--panel2,#202a34);stroke:var(--line,#36434f)}"+
    ".bp-bead{fill:var(--weld,#ffc86a);fill-opacity:.55;stroke:var(--weld,#ffc86a)}"+
    ".bp-next{fill:var(--dim,#aebbc9);fill-opacity:.15;stroke:var(--dim,#aebbc9);stroke-dasharray:4 3}"+
    ".bp-overlap{fill:var(--accent,#31b1f4);fill-opacity:.6}"+
    ".bp-band{fill:none;stroke:var(--ink,#eef3f8);stroke-opacity:.55;stroke-dasharray:2 3}"+
    ".bp-dim{stroke:var(--ink,#eef3f8);fill:none}.bp-text{fill:var(--ink,#eef3f8);font:10px var(--ui-font)}</style>";


  function crossSection(p,f){
    const w=p&&p.width_mm,h=p&&p.crown_mm,outline=p&&p.outline;
    if(!w||!h||!outline||!outline.length)return "";
    const n=p.neighbour||null,spacing=n?n.spacing_mm:0;
    const wHi=Math.max(w.high,w.value),hHi=Math.max(h.high,h.value);
    const xmin=-wHi/2,xmax=Math.max(wHi/2,spacing+w.value/2);
    const W=320,pad=12,top=34,k=Math.min((W-2*pad)/(xmax-xmin),140/hHi);
    const base=top+hHi*k,H=Math.ceil(base+40);
    const X=s=>(pad+(s-xmin)*k).toFixed(1),Y=t=>(base-t*k).toFixed(1);
    const path=(pts,close,dx=0,sx=1,sy=1)=>"M"+pts.map(([s,t])=>X(s*sx+dx)+","+Y(t*sy)).join(" L")+(close?" Z":"");
    const out=[`<rect class="bp-plate" x="0" y="${base.toFixed(1)}" width="${W}" height="10"/>`];
    if(n)out.push(`<path class="bp-next" d="${path(outline,true,spacing)}"/>`);
    out.push(`<path class="bp-bead" d="${path(outline,true)}"/>`);
    if(n&&n.overlap_outline&&n.overlap_outline.length)out.push(`<path class="bp-overlap" d="${path(n.overlap_outline,true)}"/>`);
    for(const [sw,sh] of [[w.low/w.value,h.low/h.value],[w.high/w.value,h.high/h.value]])
      out.push(`<path class="bp-band" d="${path(outline,false,0,sw,sh)}"/>`);
    const left=X(-w.value/2),right=X(w.value/2),dim=(base+20).toFixed(1);
    out.push(`<path class="bp-dim" d="M${left},${dim} L${right},${dim} M${left},${(base+15).toFixed(1)} L${left},${(base+25).toFixed(1)} `+
      `M${right},${(base+15).toFixed(1)} L${right},${(base+25).toFixed(1)}"/>`);
    const text=(x,y,value,anchor="start")=>`<text class="bp-text" x="${x}" y="${y}" text-anchor="${anchor}">${esc(value)}</text>`;
    out.push(text(X(0),(base+34).toFixed(1),"width "+f.length(w.value),"middle"));
    out.push(text(pad,12,`crown ${f.length(h.value)} · area ${f.area(p.area_mm2.value)} · dashed: ±band`));
    if(n)out.push(text(pad,25,`next bead ${f.length(spacing)} over (${Math.round(n.fraction*100)}% of width), overlap shaded`));
    const label=`Predicted bead cross-section: ${f.length(w.value)} wide, ${f.length(h.value)} crown`+
      (n?`, neighbour ${f.length(spacing)} over`:"");
    return `<svg viewBox="0 0 ${W} ${H}" role="img" aria-label="${esc(label)}">`+
      `<title>${esc(label)}</title>${SVG_STYLE}${out.join("")}</svg>`;
  }

  function create(env){
    const doc=env.document,help=doc.getElementById("beadSettingsHelp");
    if(!help)return null;
    const get=id=>doc.getElementById(id);
    const units=()=>env.units?.()||null;
    const make=(tag,attrs={},text)=>{
      const node=doc.createElement(tag);
      for(const [k,v] of Object.entries(attrs)){if(k==="id")node.id=v;else node.setAttribute(k,v);}
      if(text!==undefined)node.textContent=text;
      return node;
    };
    const f={
      length:v=>units()?units().format(v,"length",2):Number(v).toFixed(2)+" mm",
      area:v=>units()?units().format(v,"area",1):Number(v).toFixed(1)+" mm²",
      speed:v=>units()?units().format(v,"speed",0):Math.round(v)+" mm/min",
      feed:v=>units()?units().format(v,"wirefeed",units().system()==="imperial"?0:2):Math.round(v)+" in/min"
    };

    const card=make("details",{id:"beadPredict",class:"bead-predict",role:"group","aria-labelledby":"bpTitle","data-dock-fold":""});
    if(doc.body?.dataset?.workbenchLayout!=="dock")card.open=true;
    const title=make("h4",{id:"bpTitle"},"Predicted bead");
    const fold=make("summary",{class:"bp-summary"});fold.appendChild(title);

    fold.onclick=e=>{if(doc.body?.dataset?.workbenchLayout!=="dock")e.preventDefault();};
    if(doc.body?.dataset?.workbenchLayout!=="dock")fold.tabIndex=-1;
    const process=make("select",{id:"bpProcess"});
    for(const [value,text] of [["","From the preset"],...FAMILIES.map(x=>[x,x])])process.appendChild(make("option",{value},text));
    process.value="";
    const interpass=make("input",{id:"bpInterpass",type:"number",step:"any","aria-describedby":"bpInterpassHelp"});
    const drawing=make("div",{id:"bpDrawing",class:"bp-drawing"});
    const numbers=make("p",{id:"bpNumbers",class:"help",role:"status","aria-live":"polite"});
    const source=make("p",{id:"bpSource",class:"help"});
    const notes=make("ul",{id:"bpNotes",class:"help"});
    const caveat=make("p",{id:"bpCaveat",class:"help"});
    const targetWidth=make("input",{id:"bpTargetWidth",type:"text",inputmode:"decimal",autocomplete:"off"});
    const targetHeight=make("input",{id:"bpTargetHeight",type:"text",inputmode:"decimal",autocomplete:"off"});
    const status=make("p",{id:"bpSuggestStatus",class:"help",role:"status","aria-live":"polite"});
    const list=make("ol",{id:"bpSuggestions",class:"bp-suggestions"});
    const lengthUnits=[];
    const row=(id,text,control,unit,title)=>{
      const r=make("div",{class:"row"});r.appendChild(make("label",title?{for:id,title}:{for:id},text));
      if(unit){
        const box=make("div",{class:"number-unit"}),span=make("span",{},unit);
        box.appendChild(control);box.appendChild(span);r.appendChild(box);
        if(unit!=="°C")lengthUnits.push(span);
      }
      else r.appendChild(control);
      return r;
    };
    card.appendChild(fold);
    card.appendChild(row("bpProcess","Weld process",process,null,"Process"));
    card.appendChild(row("bpInterpass","Interpass temperature (optional)",interpass,"°C","Interpass temperature"));
    card.appendChild(make("p",{id:"bpInterpassHelp",class:"help"},
      "Blank uses the heat simulation's hottest temperature before welding, when one has run."));
    for(const node of [drawing,numbers,source,notes,caveat])card.appendChild(node);
    card.appendChild(make("h4",{},"Target bead dimensions"));
    card.appendChild(row("bpTargetWidth","Target bead width",targetWidth,units()?.label()||"mm","Bead width"));
    card.appendChild(row("bpTargetHeight","Target bead height (layer pitch)",targetHeight,units()?.label()||"mm","Bead height (layer pitch)"));
    card.appendChild(status);card.appendChild(list);
    help.after(card);
    units()?.register?.("bpInterpass","temperature",{blocksBuild:false});
    for(const id of ["bpTargetWidth","bpTargetHeight"])units()?.register?.(id,"length",{blocksBuild:false});

    let timer=null,seq=0,lastReply=null,applied="";
    const value=id=>{const node=get(id);return node?String(node.value).trim():"";};
    const visible=id=>{const node=get(id);return !!node&&!node.hidden;};
    function simulatedInterpass(){
      const passes=env.state?.()?.thermal?.passes||[];
      const temps=passes.map(r=>r&&r.peak_interpass_c).filter(Number.isFinite);
      return temps.length?Math.max(...temps):null;
    }
    function target(node){
      if(units()?.register){
        const error=units().error(node.id);if(error)throw new Error(error);
        if(!node.value.trim())return null;
        const value=Number(node.value);if(!Number.isFinite(value)||value<=0)throw new Error("Enter a positive target size.");
        return value;
      }
      const text=node.value.trim();
      if(!text)return null;
      const W=env.unitsApi||root.WaamUnits,system=units()?.system()||"metric";
      const parsed=W?W.parse(text,system==="imperial"):Number(text);
      if(!Number.isFinite(parsed)||parsed<=0)throw new Error("Enter a positive target size.");
      return W?W.canonical(parsed,"length",system):parsed;
    }
    function query(){
      const q=new URLSearchParams();
      for(const [key,id] of [["wire","wbWire"],["wfs","wbWfs"],["travel","wbTravel"],["ctwd","wbCtwd"],
        ["filler","wbFiller"],["bead","wbBead"],["lh","wbLh"]])if(value(id))q.set(key,value(id));
      if(!q.get("wire")||!q.get("travel"))throw new Error("Enter a wire diameter and travel speed to predict the bead.");
      const preset=env.activePreset?.()||null;
      if(preset)q.set("preset",preset.id);
      const family=process.value||(preset?preset.process:"");
      if(family)q.set("process",family);
      const temperatureError=units()?.error?.("bpInterpass");
      if(temperatureError)throw new Error(temperatureError);
      const heat=interpass.value.trim()||(simulatedInterpass()??"");
      if(heat!=="")q.set("interpass",String(heat));
      if(visible("wallThicknessRow")&&Number(value("wbWallThickness"))>0)q.set("wall_thickness",value("wbWallThickness"));
      if(visible("ornlOptions")&&value("wbStepover")){
        q.set("stepover",value("wbStepover"));
        if(value("wbSlicer")==="builtin")q.set("fill","on");
      }
      const tw=target(targetWidth),th=target(targetHeight);
      if(tw!==null)q.set("target_width",String(tw));
      if(th!==null)q.set("target_height",String(th));
      return q.toString();
    }
    function fail(message){
      lastReply=null;drawing.innerHTML="";numbers.textContent=message;source.textContent="";
      notes.replaceChildren();list.replaceChildren();status.textContent="";
    }
    function paint(reply){
      const p=reply.prediction,s=p.settings;
      for(const span of lengthUnits)span.textContent=units()?.label()||"mm";
      drawing.innerHTML=crossSection(p,f);
      numbers.textContent=p.width_mm?
        `Width ${f.length(p.width_mm.value)} (${f.length(p.width_mm.low)}–${f.length(p.width_mm.high)}), `+
        `crown ${f.length(p.crown_mm.value)}, layer pitch ${f.length(p.pitch_mm.value)}, area ${f.area(p.area_mm2.value)}.`:
        `Area ${f.area(p.area_mm2.value)}; no bead shape for this wire.`;
      source.textContent=`${p.split.provenance}: ${p.split.basis}. Area ${p.area_mm2.provenance}: ${p.area_mm2.basis}.`+
        (p.profile?` Crown: ${p.profile.name}, ${p.profile.reason}.`:"")+
        ` At ${f.feed(s.wfs_ipm)} (${p.wfs_basis||"the entered Wire feed speed"}) and ${f.speed(s.travel_mm_min)}.`;
      notes.replaceChildren();
      for(const text of [...p.warnings,p.wet_out&&p.wet_out.note,p.ctwd_note].filter(Boolean))
        notes.appendChild(make("li",{},text));
      caveat.textContent=p.caveat;
      list.replaceChildren();
      const asked=targetWidth.value.trim()||targetHeight.value.trim();
      status.textContent=applied||(reply.suggest_error||(!asked?"Enter a target width or height for settings that lay it.":
        reply.suggestions.length?"Nearest your current settings first. Apply fills Wire feed speed and Travel speed only.":""));
      for(const item of reply.suggestions){
        const li=make("li");
        li.appendChild(make("span",{},`${f.feed(item.wfs_ipm)} at ${f.speed(item.travel_mm_min)}: ${f.length(item.width_mm)} wide, `+
          `${f.length(item.height_mm)} layer pitch (${item.provenance})`+
          (item.nearest_preset_label?`. Nearest preset: ${item.nearest_preset_label}`:"")+(item.note?". "+item.note:"")));
        const button=make("button",{type:"button","aria-label":`Apply ${f.feed(item.wfs_ipm)} at ${f.speed(item.travel_mm_min)}`},"Apply");
        button.onclick=()=>apply(item);
        li.appendChild(button);list.appendChild(li);
      }
    }
    async function refresh(){
      const id=++seq;
      let q;
      try{q=query();}catch(e){fail(e.message);return;}
      try{
        const response=await env.request("/api/bead-predict?"+q),reply=await response.json();
        if(id!==seq)return;
        if(!response.ok||!reply.ok){fail(reply.error||"Bead prediction unavailable.");return;}
        lastReply=reply;paint(reply);
      }catch(e){if(id===seq)fail("Bead prediction unavailable: the page has no server.");}
    }
    function update(){
      const clear=env.clearTimeout||root.clearTimeout,later=env.setTimeout||root.setTimeout;
      if(timer!==null)clear(timer);
      timer=later(()=>{timer=null;refresh();},env.delay??250);
    }
    function apply(item){
      const Event=env.Event||root.Event;
      for(const [id,v] of [["wbWfs",item.wfs_ipm],["wbTravel",item.travel_mm_min]]){
        const input=get(id);
        if(!input||input.disabled)continue;
        input.value=String(v);
        for(const type of ["input","change"])input.dispatchEvent(new Event(type,{bubbles:true}));
      }
      applied=`Applied ${f.feed(item.wfs_ipm)} at ${f.speed(item.travel_mm_min)}. Nothing is sent until Slice.`;
      status.textContent=applied;
      env.changed?.();
    }
    function reviewLine(){
      const p=env.state?.()?.meta?.bead_predict;
      if(!p)return "";
      if(!p.ok||!p.width_mm)return "Predicted bead: "+(p.error||"no bead shape for this wire")+".";
      let text=`Predicted bead ${f.length(p.width_mm.value)} wide, ${f.length(p.crown_mm.value)} crown, `+
        `${f.length(p.pitch_mm.value)} layer pitch (${p.split.provenance}, from ${p.wfs_basis||"the entered Wire speed"})`;
      const s=p.slab;
      if(s){
        const dw=s.width_delta_mm,dt=s.top_delta_mm;
        const wide=Math.abs(dw)<0.05?"as wide as":`${f.length(Math.abs(dw))} ${dw>0?"wider":"narrower"} than`;
        const tall=Math.abs(dt)<0.05?"level with":`${f.length(Math.abs(dt))} ${dt>0?"above":"below"}`;
        text+=` vs the sliced ${f.length(s.width_mm)} × ${f.length(s.height_mm)} bead. The clearance bead slab is ${wide} `+
          `the prediction, and its top sits ${tall} the predicted crown`;
      }
      return text+". Display only; clearance and export use the bead fields.";
    }
    for(const id of WATCHED){const node=get(id);if(node)for(const type of ["input","change"])node.addEventListener(type,update);}
    for(const node of [process,interpass])for(const type of ["input","change"])node.addEventListener(type,update);
    for(const node of [targetWidth,targetHeight])node.addEventListener("input",()=>{applied="";update();});
    get("showBeadProfile")?.addEventListener("change",()=>env.draw?.());
    update();
    return {update,refresh,reviewLine,apply,reply:()=>lastReply};
  }
  root.WaamBead={create,crossSection};
})(typeof module==="object"&&module.exports?module.exports:window);
