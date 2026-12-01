



(function(root){
  "use strict";
  const DEFAULTS={travel_order:"slicer",copy_order:"fixed",reseam:"0",stop_stagger:"0",stagger_period:"3",
    start_offset:"0",crater_length:"0",crater_speed:"60",bead_order:"serpentine",stepover_target:""};

  const ROWS={travel_order:["travelOrderRow","travelOrderHelp"],copy_order:["copyOrderRow","copyOrderHelp"],
    stagger_period:["staggerPeriodRow"],crater_speed:["craterSpeedRow"],
    bead_order:["beadOrderRow","beadOrderHelp"],stepover_target:["stepoverTargetRow","stepoverTargetHelp"]};

  const QUALIFIERS=new Set(["stagger_period","crater_speed"]);

  function isDefault(key,value){
    const text=String(value).trim(),fallback=DEFAULTS[key];
    if(!/^\d/.test(fallback))return text===fallback;
    return text===""||Number(text)===Number(fallback);
  }

  function create(env){
    const doc=env.document,get=id=>doc.getElementById(id);
    const value=key=>String(get(env.fields[key])?.value??DEFAULTS[key]).trim();
    const units=()=>env.units?.()||null;
    const mm=v=>units()?units().format(v,"length",1):Number(v).toFixed(1)+" mm";
    const pct=v=>Math.round(v*100)+"%";
    const numbered=list=>list.map(i=>i+1).join(", ");

    function applicable(){
      const stl=env.stl(),shape=get("wbShape")?.value;
      const thickWall=!stl&&shape==="wall"&&Number(get("wbWallThickness")?.value)>0;

      return {travel_order:stl&&get("wbSlicer")?.value==="builtin"&&get("wbFill")?.value!=="on",
        copy_order:!stl&&["wall","bead"].includes(shape)&&Number(get("wbCopies")?.value)>1,
        reseam:true,stop_stagger:true,start_offset:true,crater_length:true,
        stagger_period:Number(value("stop_stagger"))>0,crater_speed:Number(value("crater_length"))>0,
        bead_order:thickWall,stepover_target:thickWall};
    }
    function params(){
      const shown=applicable();
      return Object.fromEntries(Object.keys(DEFAULTS).filter(key=>shown[key]&&!isDefault(key,value(key)))
        .map(key=>[key,value(key)]));
    }
    function paint(){
      const shown=applicable();
      for(const [key,ids] of Object.entries(ROWS))
        for(const id of ids){const node=get(id);if(node)node.hidden=!shown[key];}
      const on=Object.keys(params()).filter(key=>!QUALIFIERS.has(key)).length;
      const summary=get("toolpathSummary");
      if(summary)summary.textContent=on?` · ${on} on`:"";
    }

    function travelLine({before,after}){
      const failed=before.error||after.error;
      if(failed)return `Travel before and after: not estimated (${failed}).`;
      const speed=units()?units().format(after.travel_mm_min,"speed",0):Math.round(after.travel_mm_min)+" mm/min";
      return `Travel between welds: ${mm(before.job_travel_mm)} (${before.job_travel_s.toFixed(1)} s) with today's path, `+
        `${mm(after.job_travel_mm)} (${after.job_travel_s.toFixed(1)} s) with these options, at the ${speed} air speed. `+
        "A lower bound: no acceleration, measured before Travel clearance correction.";
    }
    function wallLines(w){
      const [lo,hi]=w.window,inside=w.stepover_fraction>=lo&&w.stepover_fraction<=hi;
      const [even,odd]=w.orders;
      return [`Thick wall: ${w.count} beads ${mm(w.spacing_mm)} apart, stepover ${pct(w.stepover_fraction)} of the bead width `+
        `(overlap ${pct(w.overlap_fraction)}, ${mm(w.overlap_mm)}), ${inside?"inside":"outside"} Hu et al.'s `+
        `${Math.round(lo*100)}–${Math.round(hi*100)}% window; model optimum ${pct(w.optimum)}`+
        (w.target===null?".":`, target ${pct(w.target)}.`),
        `Bead order, ${w.bead_order} (beads numbered across the wall): `+
        (odd?`even layers ${numbered(even)}; odd layers ${numbered(odd)}.`:`${numbered(even)}.`)];
    }
    function reviewLines(){
      const r=env.state?.()?.meta?.toolpath_opt;
      if(!r)return [];
      const lines=[];
      if(r.settings?.travel_order==="2opt")
        lines.push("Contour order: least travel (nearest-first, then 2-opt); loops start where the torch arrives, not at Seam rotation per layer.");
      if(r.copy_order)lines.push(`Copy order: ${numbered(r.copy_order)} every layer, for least travel (copies numbered along the row).`);
      if(r.reseam)lines.push(`Seam shift: each closed loop starts ${mm(r.reseam.min_shift_mm)} past the last stop; ${r.reseam.passes} loops moved.`);
      if(r.stop_stagger)lines.push(`Stop stagger: ${r.stop_stagger.offsets_mm.map(mm).join(", ")} by layer; ${r.stop_stagger.passes} stops moved. `+
        "Stagger costs travel: a hop over each moved stop.");
      if(r.start_stagger)lines.push(`Start offset: ${r.start_stagger.passes} passes strike ${mm(r.start_stagger.offset_mm)} along and weld back `+
        `over the start, about ${mm(r.start_stagger.passes*r.start_stagger.offset_mm)} more weld.`);
      if(r.crater)lines.push(`Crater slow-down: the last ${mm(r.crater.length_mm)} of every pass at ${pct(r.crater.feed_scale)} of the travel speed `+
        `(${r.crater.moves} moves), laying more metal into each stop.`);
      if(r.wall_beads)lines.push(...wallLines(r.wall_beads));
      if(r.travel)lines.push(travelLine(r.travel));
      return lines;
    }


    function duration(s){
      if(!(s>0))return "0 min";
      const m=Math.round(s/60);
      if(m<1)return "under 1 min";
      return m<60?`${m} min`:`${Math.floor(m/60)} h ${m%60} min`;
    }
    function span(lo,hi){const a=duration(lo),b=duration(hi);return a===b?a:`${a} to ${b}`;}
    function field(id){const node=get(id);if(!node||String(node.value).trim()==="")return null;const n=Number(node.value);return Number.isFinite(n)?n:null;}
    function cooling(e){

      const seconds=field("wbInterpass"),every=field("wbInterpassEvery")??(get("wbInterpassEvery")?null:1),bead=field("wbBeadDwell")??0;
      if(bead<0)return null;
      const dwell=seconds!==null,beads=e.counts.bead_breaks*bead;
      if(dwell&&(seconds<0||!Number.isInteger(every)||every<1))return null;
      if(!dwell&&!beads)return null;
      const count=dwell?Math.floor(e.counts.hovers/every):0,low=count*(seconds??0)+beads;
      return {low,high:low*(1+e.allowance_fraction),count,seconds,bead,dwell};
    }
    function coolingParts(e,c){
      const parts=[];
      if(c.dwell)parts.push(`${c.count} interpass dwell${c.count===1?"":"s"} of ${c.seconds} s`);
      if(e.counts.bead_breaks&&c.bead)parts.push(`${e.counts.bead_breaks} between-bead dwell${e.counts.bead_breaks===1?"":"s"} of ${c.bead} s`);
      return parts.join(", ");
    }
    function timeLines(){
      const stored=env.state?.()?.meta?.print_time;
      if(!stored)return [];

      const smooth=get("wbSmooth")?.checked&&stored.smooth&&!stored.smooth.error,e=smooth?stored.smooth:stored;
      if(e.error||!e.counts||!Array.isArray(e.assumptions)||
         ![e.arc_s,e.motion_s,e.travel_s,e.overhead_s,e.weld_mm,e.air_mm_min].every(Number.isFinite))return ["Estimate: print time unavailable."];
      const c=cooling(e),base=e.arc_s+e.motion_s;
      const check=field("wbTempCheckEvery");
      const pauses=e.pauses+(Number.isInteger(check)&&check>0?Math.floor(e.counts.layer_changes/check):0);
      const speed=units()?units().format(e.air_mm_min,"speed",0):Math.round(e.air_mm_min)+" mm/min";
      const lines=[`Estimate: about ${c?span(base+c.low,base+c.high):duration(base)} for the whole build`+
        (c?".":", cooling not included.")+(pauses?` Plus ${pauses} operator pause${pauses===1?"":"s"}.`:""),
        `Estimate, arc on: ${duration(e.arc_s)} (${mm(e.weld_mm)} of weld).`,
        `Estimate, robot moves and stops: ${duration(e.motion_s)} (travel ${duration(e.travel_s)} at the ${speed} air speed; `+
          `joint moves, arc starts and ends and stops ${duration(e.overhead_s)}).`,
        c?`Estimate, cooling: ${span(c.low,c.high)} (${coolingParts(e,c)}).`:
          "Estimate, cooling: not included; enter an interpass dwell in Program."];
      if(pauses)lines.push(`Estimate, operator pauses: ${pauses}, not timed.`);
      const notes=[...e.assumptions,!c?"Cooling not included: no interpass dwell entered.":
        c.low>0?`Cooling low end: the programmed dwells. High end: plus ${Math.round(e.allowance_fraction*100)}% for waits beyond them (a guess).`:
        "Cooling: the programmed dwells add no time to this build."];
      if(get("wbBuildMode")?.value==="auto")notes.push("Auto build cycles (readings, touches, holds) are not timed.");
      lines.push("Estimate assumptions: "+notes.join(" "));
      return lines;
    }
    paint();
    return {paint,params,reviewLines,timeLines};
  }
  root.WaamPath={create,DEFAULTS,isDefault};
})(typeof module==="object"&&module.exports?module.exports:window);
