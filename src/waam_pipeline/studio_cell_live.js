(function(root){
  "use strict";






  const OPEN_MS=1000,CLOSED_MS=10000,OPEN_PUSHED_MS=5000,CLOSED_PUSHED_MS=60000,THERMAL_MS=100,WINDOW_S=60;
  const ROWS=[
    ["Voltage","V",row=>row.cmd_volts/10,row=>row.fb_volts/10,1],
    ["Current","A",null,row=>row.fb_amps,0],
    ["Wire speed","in/min",row=>row.cmd_wfs,row=>row.fb_wfs,0],
    ["Feeder amps","",null,row=>row.fb_motor_amps,0],
    ["Robot speed","",null,row=>row.robot_speed,0],
  ];
  const POSITION=[["S","r1_s"],["L","r1_l"],["U","r1_u"],["R","r1_r"],["B","r1_b"],["T","r1_t"]];
  const TRACES=[
    ["Volts (V)","#1f6fb5",row=>row.fb_volts/10],
    ["Amps (A)","#c0392b",row=>row.fb_amps],
    ["Wire speed (in/min)","#1e8449",row=>row.fb_wfs],
  ];
  const CSS=".cell-live{position:fixed;right:min(16px,2vw);bottom:min(16px,2vh);z-index:50;width:380px;min-width:min(300px,96vw);box-sizing:border-box;"+
    "min-height:300px;max-width:96vw;max-height:92vh;overflow:auto;resize:both;background:var(--panel,#fff);"+
    "color:var(--ink,#283b45);border:1px solid var(--field-line,#7c8489);border-radius:var(--ui-radius);"+
    "padding:0 12px 12px;font:14px var(--ui-font)}"+
    ".cell-live[hidden]{display:none}.cell-live-pop{position:static;width:auto;height:auto;max-width:none;"+
    "max-height:none;box-shadow:none;border:0;resize:none}"+
    ".cell-live-head{display:flex;align-items:center;gap:8px;cursor:move;touch-action:none;padding:8px 0}"+
    ".cell-live-head h2{flex:1;margin:0;font-size:16px}"+
    ".cell-live button{min-height:44px;min-width:44px;padding:0 12px;font:inherit}"+
    ".cell-live-status{font-weight:600;margin:4px 0}.cell-live-stale .cell-live-big{color:var(--dim,#50626a)}"+
    ".cell-live table{width:100%;border-collapse:collapse;margin:6px 0}"+
    ".cell-live th{text-align:left;font-weight:500}.cell-live td{text-align:right}"+
    ".cell-live-position th,.cell-live-position td{padding-top:6px;font-size:12px;vertical-align:top}"+
    ".cell-live-big{font-size:24px;font-variant-numeric:tabular-nums;font-weight:600}"+
    ".cell-live canvas{background:#f8f7f2;border-radius:var(--ui-radius);width:100%;height:180px;display:block}"+
    "@keyframes cellLivePulse{0%,100%{box-shadow:0 0 0 0 rgba(192,57,43,.6)}50%{box-shadow:0 0 0 8px rgba(192,57,43,0)}}"+
    ".cell-live-going{animation:cellLivePulse 1.4s ease-in-out infinite;border-color:#c0392b}"+
    "@media (prefers-reduced-motion:reduce){.cell-live-going{animation:none;outline:3px solid #c0392b}}";
  function number(value,places){
    return typeof value==="number"&&Number.isFinite(value)?value.toFixed(places):"—";
  }

  const ENDED={"stopped":"the job stopped","controller lost":"the cell box lost the controller connection",
    "recorder stopped":"the recorder stopped","interrupted":"cut off by a power loss or a recorder restart"};
  function endedText(ended,moment){
    if(!ended||typeof ended!=="object")return "";
    const when=new Date(typeof ended.ended_at==="string"?ended.ended_at:"");
    const job=typeof ended.job==="string"&&ended.job?ended.job:"The previous run";
    if(ended.pending===true)return "Last run "+job+(ended.ended===false?" stopped reporting before it ended":" ended")+
      ". Its record has not reached Fred yet";
    const reason=typeof ended.end_reason==="string"?(ENDED[ended.end_reason]||ended.end_reason):"";

    const today=!Number.isNaN(when.getTime())&&when.toDateString()===new Date(moment).toDateString();
    const stamp=Number.isNaN(when.getTime())?"":today?when.toLocaleTimeString():when.toLocaleString();
    return "Last run "+job+(stamp?" ended "+stamp:" ended")+(reason?": "+reason:"");
  }
  function elapsedText(seconds){
    if(typeof seconds!=="number"||!Number.isFinite(seconds)||seconds<0)return "";
    const whole=Math.floor(seconds),minutes=Math.floor(whole/60),rest=String(whole%60).padStart(2,"0");
    return minutes?`${minutes} min ${rest} s`:`${whole} s`;
  }
  function create(env){
    const doc=env.document,get=id=>doc.getElementById(id);
    const setTimer=env.setTimeout||setTimeout,clearTimer=env.clearTimeout||clearTimeout;
    const button=get("wbCellLiveBtn"),note=get("cellLiveNote");
    const thermal=root.WaamCellThermal||env.thermal||null,now=env.now||(()=>Date.now());
    let timer=null,openState="closed",popup=null,views=[],rows=[],runKey=null,after=-1;
    let lastView=null,failed=false,denied=false,inFlight=false,stopped=false,pushedWhileAsking=false;
    let lastThermal=null,thermalTimer=null,thermalInFlight=false,thermalFailed=false,thermalFailures=0,thermalGeneration=0;
    let pendingThermal=null,thermalReceived=0;
    function el(target,tag,attrs={},text=""){
      const node=target.createElement(tag);
      for(const [key,value] of Object.entries(attrs))node.setAttribute(key,value);
      if(text)node.textContent=text;
      return node;
    }
    function addStyle(target){
      const host=target.head||target.body;
      if(!host||target.getElementById?.("cellLiveStyle"))return;
      const typography=doc.getElementById("fred-typography");
      if(typography?.textContent&&!target.getElementById("fred-typography")){
        host.appendChild(el(target,"style",{id:"fred-typography"},typography.textContent));
      }
      const style=el(target,"style",{id:"cellLiveStyle"});style.textContent=CSS;host.appendChild(style);
    }
    function buildView(target,popped){
      addStyle(target);
      const panel=el(target,"section",{class:"cell-live"+(popped?" cell-live-pop":""),role:popped?"region":"dialog",
        "aria-labelledby":"cellLiveTitle"});
      const head=el(target,"div",{class:"cell-live-head"});
      head.appendChild(el(target,"h2",{id:"cellLiveTitle"},"Live arc readings"));
      const pop=el(target,"button",{type:"button"},popped?"Back to Fred":"Pop out");
      const close=el(target,"button",{type:"button","aria-label":"Close live arc readings"},"Close");
      head.appendChild(pop);head.appendChild(close);panel.appendChild(head);
      const status=el(target,"p",{class:"cell-live-status",role:"status","aria-live":"polite"},"Checking the cell");
      const run=el(target,"p",{class:"cell-live-run"});
      panel.appendChild(status);panel.appendChild(run);
      const table=el(target,"table",{"aria-label":"Set and actual arc readings"});
      const header=el(target,"tr");
      for(const text of ["","Set","Actual"])header.appendChild(el(target,"th",{scope:"col"},text));
      table.appendChild(header);
      const cells=ROWS.map(([label])=>{
        const line=el(target,"tr");line.appendChild(el(target,"th",{scope:"row"},label));
        const set=el(target,"td",{class:"cell-live-big"}),actual=el(target,"td",{class:"cell-live-big"});
        line.appendChild(set);line.appendChild(actual);table.appendChild(line);return [set,actual];
      });
      const positionLine=el(target,"tr",{class:"cell-live-position"});
      positionLine.appendChild(el(target,"th",{scope:"row"},"Position"));
      const position=el(target,"td",{colspan:"2"});positionLine.appendChild(position);table.appendChild(positionLine);
      panel.appendChild(table);
      const chart=el(target,"canvas",{width:"360",height:"180",role:"img",
        "aria-label":"Strip chart of volts, amps and wire speed over the last 60 seconds"});
      panel.appendChild(chart);
      let thermalPanel=null;
      if(thermal&&typeof thermal.panel==="function"){
        thermalPanel=thermal.panel(target,{imageUrl:env.imageUrl,now,setTimeout:setTimer,clearTimeout:clearTimer});
        panel.appendChild(thermalPanel.element);
      }
      if(popped){
        target.addEventListener?.("visibilitychange",liveVisibility);
        target.defaultView?.addEventListener?.("pagehide",()=>{
          if(openState==="popped"&&popup?.document===target)liveClose();
        },{once:true});
      }
      pop.onclick=()=>popped?liveFloat():livePopOut();
      close.onclick=()=>liveClose();

      panel.addEventListener?.("keydown",event=>{if(event.key==="Escape"){event.preventDefault?.();liveClose();}});
      if(!popped)liveDraggable(target,panel,head);
      return {panel,status,run,cells,position,chart,thermal:thermalPanel,popped};
    }
    function liveDraggable(target,panel,head){
      let start=null;
      head.addEventListener?.("pointerdown",event=>{
        if(event.target!==head&&event.target?.tagName!=="H2")return;
        const box=panel.getBoundingClientRect?.();if(!box)return;
        start={x:event.clientX-box.left,y:event.clientY-box.top};head.setPointerCapture?.(event.pointerId);
      });
      head.addEventListener?.("pointermove",event=>{
        if(!start)return;
        panel.style.left=Math.max(0,event.clientX-start.x)+"px";panel.style.top=Math.max(0,event.clientY-start.y)+"px";
        panel.style.right="auto";panel.style.bottom="auto";
      });
      const end=()=>{start=null;};
      head.addEventListener?.("pointerup",end);head.addEventListener?.("pointercancel",end);
    }
    function liveMount(){
      return env.mount||doc.body;
    }
    function liveOpen(){
      if(env.guest()||denied)return;
      if(openState==="popped"&&popup&&!popup.closed){popup.focus?.();return;}
      liveDropViews();
      const view=buildView(doc,false);liveMount()?.appendChild(view.panel);views=[view];openState="floating";
      button?.setAttribute("aria-expanded","true");
      livePaint();liveSchedule(0);thermalSchedule(0);
    }
    function liveDropViews(){
      thermalGeneration++;
      thermalCancel();
      for(const view of views){
        view.thermal?.dispose?.();
        if(!view.popped){view.panel.remove?.();view.panel.hidden=true;}
      }
      views=[];
    }
    function liveClose(){
      thermalClearTimer();
      liveDropViews();
      if(popup&&!popup.closed)popup.close?.();
      popup=null;openState="closed";button?.setAttribute("aria-expanded","false");
      button?.focus?.();liveSchedule(CLOSED_MS);
    }
    function livePopOut(){
      const win=env.open?.("","fredCellLive","popup,width=440,height=680");
      if(!win||!win.document){
        if(views[0])views[0].status.textContent="The browser blocked the pop-out window. Allow pop-ups for Fred, or keep using this panel.";
        return;
      }
      liveDropViews();popup=win;openState="popped";
      win.document.title="Fred live arc readings";
      const view=buildView(win.document,true);(win.document.body||win.document.documentElement)?.appendChild(view.panel);
      views=[view];livePaint();liveSchedule(0);thermalSchedule(0);
    }
    function liveFloat(){
      if(popup&&!popup.closed)popup.close?.();
      popup=null;openState="closed";liveOpen();
    }
    function liveSchedule(delay){
      if(stopped)return;
      if(timer!==null)clearTimer(timer);
      timer=setTimer(liveTick,delay);
    }
    function liveInterval(){
      const pushed=!!env.events?.connected?.();
      return openState==="closed"?(pushed?CLOSED_PUSHED_MS:CLOSED_MS):(pushed?OPEN_PUSHED_MS:OPEN_MS);
    }


    function livePushed(notice){
      if(stopped||env.guest())return;
      const same=notice&&notice.run&&notice.run===runKey&&notice.final!==true&&notice.ended!==true&&
        lastView?.state==="running";
      if(openState==="closed"&&same)return;
      if(inFlight){pushedWhileAsking=true;return;}
      liveSchedule(0);
    }
    async function liveTick(){
      timer=null;
      if(openState==="popped"&&(!popup||popup.closed)){
        popup=null;openState="closed";views=[];button?.setAttribute("aria-expanded","false");
      }
      if(env.guest()){liveStop("Sign in to watch the cell live.");return;}
      if(inFlight||(doc.visibilityState==="hidden"&&openState!=="popped")){liveSchedule(liveInterval());return;}
      inFlight=true;
      let again=liveInterval();
      try{
        const response=await env.request("/api/cell/live?after="+after,{cache:"no-store"});
        let data=null;
        try{data=await response.json();}catch(_){data=null;}
        if(response.status===403){liveStop(typeof data?.error==="string"?data.error:"Sign in to watch the cell live.");return;}
        if(!response.ok||data?.ok!==true)throw new Error("live view refused");
        const key=data.run?.run_key||null;
        if(key!==runKey){
          rows=[];runKey=key;

          if(after!==-1&&key){after=-1;again=0;}
        }
        if(Array.isArray(data.rows)&&again!==0){
          for(const row of data.rows)if(row&&typeof row.seq==="number"&&(!rows.length||row.seq>rows[rows.length-1].seq))rows.push(row);
          const newest=rows.length?rows[rows.length-1].t_s:0;
          rows=rows.filter(row=>row.t_s>=newest-WINDOW_S);
        }
        if(again!==0)after=typeof data.last_seq==="number"?data.last_seq:(key?after:-1);
        lastView=data;failed=false;
      }catch(_){
        failed=true;
      }finally{
        inFlight=false;
      }
      livePaint();
      liveSchedule(pushedWhileAsking?0:again);pushedWhileAsking=false;
    }
    function thermalClearTimer(){if(thermalTimer!==null){clearTimer(thermalTimer);thermalTimer=null;}}
    function thermalCancel(){pendingThermal?.cancel();pendingThermal=null;}
    function thermalVisible(){return (openState==="popped"?popup?.document:doc)?.visibilityState!=="hidden";}
    function liveVisibility(){
      if(doc.visibilityState==="visible"&&!stopped)liveSchedule(0);
      if(thermalVisible()&&!stopped){
        for(const view of views)view.thermal?.resume?.();thermalSchedule(0);
      }else{
        thermalClearTimer();thermalCancel();for(const view of views)view.thermal?.pause?.();
      }
    }
    function thermalValue(){
      return lastThermal?Object.assign({},lastThermal,{age_s:Math.max(0,Number(lastThermal.age_s)||0)+
        Math.max(0,now()-thermalReceived)/1000}):{};
    }
    function thermalSchedule(delay){
      thermalClearTimer();
      if(thermal&&openState!=="closed"&&!stopped&&thermalVisible())thermalTimer=setTimer(liveThermal,delay);
    }
    async function liveThermal(){
      thermalTimer=null;
      if(!thermal||openState==="closed"||stopped)return;
      if(openState==="popped"&&(!popup||popup.closed)){liveClose();return;}
      if(!thermalVisible())return;
      if(env.guest()){liveStop("Sign in to watch the cell live.");return;}
      if(thermalInFlight){thermalSchedule(THERMAL_MS);return;}
      const started=now(),version=thermalGeneration;thermalInFlight=true;
      const job=thermal.requestPreview(options=>env.request("/api/cell/thermal/preview",options),
        {setTimeout:setTimer,clearTimeout:clearTimer,AbortController:env.window?.AbortController});
      pendingThermal=job;
      try{
        const {response,data}=await job.promise;
        if(pendingThermal!==job)return;
        if(response.status===403){
          liveStop(typeof data?.error==="string"?data.error:"Sign in to watch the cell live.");return;
        }
        if(!response.ok||data?.ok!==true)throw new Error("thermal view refused");
        if(version===thermalGeneration){lastThermal=data;thermalReceived=now();thermalFailed=false;thermalFailures=0;}
      }catch(_){
        if(pendingThermal!==job)return;
        thermalFailed=true;thermalFailures++;
      }finally{
        if(pendingThermal===job)pendingThermal=null;
        thermalInFlight=false;
      }
      for(const view of views)if(view.thermal){
        if(!thermalVisible()){view.thermal.pause();continue;}
        view.thermal.update(thermalValue());if(thermalFailed)view.thermal.fail();
      }
      thermalSchedule(thermalFailed?Math.min(5000,1000*2**Math.min(3,thermalFailures-1)):
        Math.max(0,THERMAL_MS-(now()-started)));
    }
    function liveStop(message){
      stopped=true;denied=true;
      thermalClearTimer();
      if(timer!==null){clearTimer(timer);timer=null;}
      liveDropViews();if(popup&&!popup.closed)popup.close?.();popup=null;openState="closed";
      inFlight=false;
      if(button){
        button.disabled=true;button.textContent="Live";
        button.setAttribute("class",(button.getAttribute("class")||"").replace(/\s*cell-live-going/g,""));
      }
      if(note)note.textContent=message;
    }
    function liveStatusText(){
      if(failed)return "Connection lost, retrying";
      const state=lastView?.state;
      if(state==="running")return "Run going";

      if(state==="quiet"){
        const age=lastView?.run?.pushed_age_s;
        return typeof age==="number"&&Number.isFinite(age)?"No new readings for "+Math.round(age)+" s":"No new readings";
      }
      if(state==="idle")return lastView?.last_run?.end_reason==="controller lost"?"Last run cut off: controller connection lost":"Waiting for the next run";
      return "Checking the cell";
    }
    function liveNoteText(){
      const box=lastView?.box||{},parts=[];
      const disk=box.disk;
      if(disk?.low===true){
        const free=typeof disk.free_bytes==="number"?` only ${(disk.free_bytes/1e9).toFixed(1)} GB free`:" low on disk";
        parts.push(`The cell box has${free}. Free some space on the box; nothing is deleted automatically.`);
      }
      if(box.watch?.slow===true&&typeof box.watch.detail==="string")parts.push(box.watch.detail);
      return parts.join(" ");
    }
    function livePaint(){
      const going=!failed&&lastView?.state==="running";
      if(button&&!denied){
        button.disabled=!!env.guest();
        button.textContent=going?"Live: run going":"Live";
        const base=(button.getAttribute("class")||"").replace(/\s*cell-live-going/g,"");
        button.setAttribute("class",going?(base+" cell-live-going").trim():base);
      }
      if(note&&!denied){
        const text=liveNoteText();if(note.textContent!==text)note.textContent=text;
      }
      const latest=rows.length?rows[rows.length-1]:null,run=lastView?.run;
      for(const view of views){
        const status=liveStatusText();
        if(view.status.textContent!==status)view.status.textContent=status;
        view.panel.setAttribute("class",(view.popped?"cell-live cell-live-pop":"cell-live")+(going?"":" cell-live-stale"));
        const parts=[];
        if(run&&!failed&&lastView?.state!=="idle"){
          const currentJob=run.current_job||run.job;
          if(currentJob)parts.push("Job "+currentJob);
          if(typeof run.line==="number")parts.push("line "+run.line);
          const elapsed=elapsedText(run.elapsed_s);if(elapsed)parts.push(elapsed);
          if(typeof run.arc_on==="boolean")parts.push(run.arc_on?"Arc ON":"Arc OFF");
          if(run.job&&currentJob&&run.job.toUpperCase()!==currentJob.toUpperCase()){
            parts.push("First observed job: "+run.job);
          }
        }
        if(!failed&&lastView?.state==="idle"){const ended=endedText(lastView.last_run,now());if(ended)parts.push(ended);}
        view.run.textContent=parts.join(" · ");
        ROWS.forEach(([,unit,setValue,actualValue,places],index)=>{
          const [set,actual]=view.cells[index];
          const show=(read,value)=>read&&latest?number(read(latest),places)+(unit?" "+unit:""):"—";
          set.textContent=show(setValue);actual.textContent=show(actualValue);
        });
        const pulse=value=>typeof value==="number"&&Number.isInteger(value)?String(value):"—";
        view.position.textContent="controller-reported position (pulses): R1 "+
          POSITION.map(([label,key])=>label+" "+pulse(latest?.[key])).join("  ")+" · S1 "+pulse(latest?.s1);
        liveChart(view.chart);
        if(view.thermal){
          if(!thermalVisible())view.thermal.pause();
          else{view.thermal.update(thermalValue());if(thermalFailed)view.thermal.fail();}
        }
      }
    }
    function liveChart(chart){
      const context=chart.getContext?.("2d");
      if(!context)return;
      const width=Number(chart.getAttribute("width"))||360,height=Number(chart.getAttribute("height"))||180;
      context.clearRect(0,0,width,height);
      const band=height/TRACES.length,newest=rows.length?rows[rows.length-1].t_s:0;
      TRACES.forEach(([label,color,read],index)=>{
        const top=index*band,values=rows.map(read).filter(Number.isFinite);
        context.fillStyle="#666";context.font="11px IBM Plex Sans, sans-serif";context.fillText(label,4,top+12);
        if(rows.length<2||!values.length)return;
        let low=Math.min(...values),high=Math.max(...values);
        if(high-low<1){low-=0.5;high+=0.5;}
        context.strokeStyle=color;context.lineWidth=2;context.beginPath();
        rows.forEach((row,step)=>{
          const x=width*(1-(newest-row.t_s)/WINDOW_S),y=top+band-4-(band-18)*(read(row)-low)/(high-low);
          if(step)context.lineTo(x,y);else context.moveTo(x,y);
        });
        context.stroke();
        context.fillStyle=color;context.fillText(number(high,0)+" max",width-60,top+12);
      });
    }
    if(button){
      button.onclick=()=>openState==="closed"?liveOpen():liveClose();
      button.setAttribute("aria-expanded","false");
      button.disabled=!!env.guest();
    }

    env.window?.addEventListener?.("pagehide",()=>{
      if(popup&&!popup.closed)popup.close?.();thermalClearTimer();liveDropViews();
      if(timer!==null){clearTimer(timer);timer=null;}
    });
    doc.addEventListener?.("visibilitychange",liveVisibility);
    env.events?.on?.("cell-live",livePushed);

    env.events?.on?.("connection",()=>{if(!stopped&&!env.guest())liveSchedule(0);});
    if(!env.guest())liveSchedule(0);
    return {open:liveOpen,close:liveClose,popOut:livePopOut,tick:liveTick,thermalTick:liveThermal,
      state:()=>({open:openState,failed,rows:rows.length,after,runKey,stopped})};
  }
  root.WaamCellLive={create};
})(typeof module==="object"&&module.exports?module.exports:window);
