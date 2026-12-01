(function(root){
  "use strict";
  const POLL_MS=100,RETRY_MS=1000;
  const CSS=".cell-thermal-camera{position:fixed;right:min(16px,2vw);bottom:min(16px,2vh);z-index:51;width:400px;"+
    "min-width:min(300px,96vw);box-sizing:border-box;min-height:320px;max-width:96vw;max-height:92vh;overflow:auto;resize:both;"+
    "background:var(--panel,#fff);color:var(--ink,#283b45);border:1px solid var(--field-line,#7c8489);border-radius:var(--ui-radius);"+
    "padding:0 12px 12px;font:14px var(--ui-font)}"+
    ".cell-thermal-camera-pop{position:static;width:auto;height:auto;max-width:none;max-height:none;"+
    "box-shadow:none;border:0;resize:none}"+
    ".cell-thermal-camera-head{display:flex;align-items:center;gap:8px;cursor:move;touch-action:none;padding:8px 0}"+
    ".cell-thermal-camera-head h2{flex:1;margin:0;font-size:16px}"+
    ".cell-thermal-camera button{min-height:44px;min-width:44px;padding:0 12px;font:inherit}"+
    ".cell-thermal-connection{min-height:1.4em;margin:2px 0;color:var(--dim,#50626a)}"+
    ".cell-thermal-panel [hidden]{display:none!important}"+
    ".cell-thermal-control-error{color:var(--bad,#a83d37)}.cell-thermal-panel{border-top:1px solid var(--line,#c9ccc6);padding-top:8px}"+
    ".cell-thermal-panel button{min-height:44px;min-width:44px;padding:0 12px;font:inherit}"+
    ".cell-thermal-control{display:flex;flex-wrap:wrap;align-items:center;gap:8px;margin:0 0 8px}"+
    ".cell-thermal-control-status,.cell-thermal-control-error{margin:0}"+
    ".cell-thermal-panel h3{font-size:15px;margin:0 0 8px}"+
    ".cell-thermal-picture{display:block;width:100%;height:auto;min-height:120px;object-fit:contain;"+
    "background:#000;border-radius:var(--ui-radius)}"+
    ".cell-thermal-viewport{position:relative;aspect-ratio:4/3;overflow:hidden;background:#000;border-radius:var(--ui-radius)}"+
    ".cell-thermal-viewport .cell-thermal-picture{width:100%;height:100%;min-height:0}"+
    ".cell-thermal-markers{position:absolute;inset:0;pointer-events:none;overflow:hidden}"+
    ".cell-thermal-marker{position:absolute;color:#fff;font-size:11px;text-shadow:0 1px 2px #000;"+
    "font-variant-numeric:tabular-nums}"+
    ".cell-thermal-cross{position:absolute;left:-7px;top:-7px;width:14px;height:14px;"+
    "filter:drop-shadow(0 0 1px #000)}"+
    ".cell-thermal-cross:before,.cell-thermal-cross:after{content:\"\";position:absolute;background:currentColor}"+
    ".cell-thermal-cross:before{left:6px;top:0;width:2px;height:14px}"+
    ".cell-thermal-cross:after{left:0;top:6px;width:14px;height:2px}"+
    ".cell-thermal-marker-hot{color:#ff7070}.cell-thermal-marker-cold{color:#7eeaff}"+
    ".cell-thermal-marker-label{position:absolute;white-space:nowrap;background:rgba(0,0,0,.75);"+
    "color:#fff;padding:2px 4px;border-radius:var(--ui-radius);bottom:9px;transform:translateX(-50%);"+
    "max-width:160px;overflow:hidden;text-overflow:ellipsis}"+
    ".cell-thermal-marker-left .cell-thermal-marker-label{transform:none;left:2px}"+
    ".cell-thermal-marker-right .cell-thermal-marker-label{transform:none;right:2px}"+
    ".cell-thermal-marker-below .cell-thermal-marker-label{bottom:auto;top:9px}"+
    ".cell-thermal-quality{color:var(--dim,#50626a);font-size:12px;margin:5px 0}"+
    ".cell-thermal-scale{height:14px;margin-top:6px;background:linear-gradient(to right,#000000 0%,"+
    "rgb(48,0,90) 20%,rgb(150,0,80) 40%,rgb(225,45,20) 60%,rgb(255,180,0) 80%,#ffffff 100%)}"+
    ".cell-thermal-scale-labels{display:flex;justify-content:space-between;font-size:12px}"+
    ".cell-thermal-values{width:100%;border-collapse:collapse;margin:8px 0}"+
    ".cell-thermal-values th{text-align:left;font-weight:500;padding:3px 0}"+
    ".cell-thermal-values td{text-align:right;font-variant-numeric:tabular-nums;padding:3px 0}"+
    ".cell-thermal-range-line,.cell-thermal-recording{margin:5px 0}"+
    ".cell-thermal-range-line{display:flex;flex-wrap:wrap;align-items:baseline;gap:4px 10px}"+
    ".cell-thermal-settling,.cell-thermal-settings,.cell-thermal-stale{"+
    "color:var(--dim,#50626a);font-size:12px}"+
    ".cell-thermal-settings,.cell-thermal-stale{margin:5px 0}"+
    "@media (prefers-reduced-motion:reduce){.cell-thermal-camera,.cell-thermal-camera *{scroll-behavior:auto}}";
  function make(doc,tag,attrs={},text=""){
    const element=doc.createElement(tag);
    for(const [name,value] of Object.entries(attrs))element.setAttribute(name,value);
    if(text)element.textContent=text;
    return element;
  }
  function addStyle(doc,source=doc){
    const host=doc.head||doc.body;
    if(!host||doc.getElementById?.("cellThermalStyle"))return;
    const typography=source.getElementById?.("fred-typography");
    if(typography?.textContent&&!doc.getElementById("fred-typography")){
      host.appendChild(make(doc,"style",{id:"fred-typography"},typography.textContent));
    }
    const style=make(doc,"style",{id:"cellThermalStyle"});
    style.textContent=CSS;host.appendChild(style);
  }
  function finite(value){
    return typeof value==="number"&&Number.isFinite(value);
  }
  function degree(value){
    return finite(value)?value.toFixed(1)+" °C":"—";
  }
  function shortNumber(value,places){
    if(!finite(value))return "—";
    return value.toFixed(places).replace(/(\.\d*?)0+$/g,"$1").replace(/\.$/g,"");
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
  function requestPreview(request,opts){

    const setTimer=opts.setTimeout,clearTimer=opts.clearTimeout;
    const controller=typeof opts.AbortController==="function"?new opts.AbortController():null;
    let settled=false,timer=null,finish;
    const promise=new Promise((resolve,reject)=>{
      finish=(error,value)=>{
        if(settled)return;
        settled=true;if(timer!==null)clearTimer(timer);timer=null;
        if(error)reject(error);else resolve(value);
      };
      timer=setTimer(function previewTimeout(){
        finish(new Error("Camera preview timed out, retrying."));controller?.abort();
      },10000);
      async function readPreviewResponse(){
        try{
          const options={cache:"no-store"};if(controller)options.signal=controller.signal;
          const response=await request(options);
          let data=null;try{data=await response.json();}catch(_){data=null;}
          finish(null,{response,data});
        }catch(error){finish(error);}
      }
      readPreviewResponse();
    });
    return {promise,cancel(){finish(new Error("Camera preview paused."));controller?.abort();}};
  }
  function frame(doc,opts={}){
    addStyle(doc);
    const element=make(doc,"div",{class:"cell-thermal-frame"});
    const viewport=make(doc,"div",{class:"cell-thermal-viewport"});viewport.hidden=true;
    const markers=make(doc,"div",{class:"cell-thermal-markers","aria-label":"Temperature markers"});
    const quality=make(doc,"p",{class:"cell-thermal-quality","aria-live":"off"});
    element.appendChild(viewport);element.appendChild(quality);
    const now=opts.now||(()=>root.performance?.now?.()??Date.now());
    const timerWindow=doc.defaultView;
    const setTimer=opts.setTimeout||timerWindow?.setTimeout?.bind(timerWindow);
    const clearTimer=opts.clearTimeout||timerWindow?.clearTimeout?.bind(timerWindow);
    let generation=0,pendingImage=null,queued=null,displayed=null,paused=false,disposed=false;
    let networkFailed=false,imageFailed=false,suppressed=false,history=[],ageTimer=null;
    function visible(){return doc.visibilityState!=="hidden"&&timerWindow?.closed!==true;}
    function ageTick(){ageTimer=null;if(!visible()){pause();return;}refresh();}
    function watchAge(){
      if(disposed||paused||!visible()||!displayed){
        if(ageTimer!==null)clearTimer(ageTimer);ageTimer=null;
      }else if(ageTimer===null&&setTimer&&clearTimer)ageTimer=setTimer(ageTick,250);
    }
    function cancelImage(){
      if(pendingImage){
        pendingImage.picture.onload=null;pendingImage.picture.onerror=null;
        pendingImage.picture.removeAttribute?.("src");pendingImage=null;
      }
    }
    function refresh(){
      const age=displayed?Math.max(0,Number(displayed.value.age_s)||0)+(now()-displayed.received)/1000:null;
      const stale=displayed&&(displayed.value.stale===true||age>3);
      const settling=displayed?.value.settling===true;
      markers.hidden=!displayed||paused||!visible()||networkFailed||imageFailed||suppressed||stale||settling;
      history=history.filter(item=>now()-item.at<3000);
      const fps=history.length>1&&now()-history.at(-1).at<1500?
        (history.length-1)*1000/Math.max(1,history.at(-1).at-history[0].at):0;
      const state=networkFailed?"Connection lost, retrying":imageFailed?"Picture unavailable, retrying":
        stale?"Picture is out of date":settling?"Camera settling":"";
      quality.textContent=(state?state+" · ":"")+(age===null?"Waiting for a thermal picture":
        "Picture age "+age.toFixed(1)+" s · "+fps.toFixed(1)+" fps");
      watchAge();
    }
    function clear(value){
      generation++;cancelImage();queued=null;displayed=null;history=[];
      viewport.textContent="";viewport.hidden=true;markers.textContent="";markers.hidden=true;
      opts.onFrame?.(Object.assign({},value,{image:null,stats:{}}));refresh();
    }
    function drawMarkers(value){
      markers.textContent="";
      const list=Array.isArray(value.image?.markers)?value.image.markers:[];
      for(const marker of list.slice(0,35)){
        if(!marker||typeof marker.name!=="string"||!finite(marker.x)||!finite(marker.y)||!finite(marker.c)||
          marker.x<0||marker.x>1||marker.y<0||marker.y>1)continue;
        if(marker.name==="centre20")continue;
        const name=marker.name==="hot"&&value.stats?.frame?.range==="above"?"Hot (valid)":
          ({hot:"Hot",cold:"Cold",centre:"Centre"})[marker.name]||marker.name;
        const text=name+" "+degree(marker.c);
        const side=marker.x<0.35?" cell-thermal-marker-left":marker.x>0.65?" cell-thermal-marker-right":"";
        const below=marker.y<0.2?" cell-thermal-marker-below":"";
        const kind=marker.name==="hot"?" cell-thermal-marker-hot":marker.name==="cold"?" cell-thermal-marker-cold":"";
        const point=make(doc,"span",{class:"cell-thermal-marker"+kind+side+below,role:"img","aria-label":text});
        point.style.left=(marker.x*100)+"%";point.style.top=(marker.y*100)+"%";
        point.appendChild(make(doc,"span",{class:"cell-thermal-cross","aria-hidden":"true"}));
        const label=make(doc,"span",{class:"cell-thermal-marker-label"},text);
        const coincident=list.slice(0,list.indexOf(marker)).filter(other=>other&&other.name!=="centre20"&&
          Math.abs(other.x-marker.x)<0.08&&Math.abs(other.y-marker.y)<0.1).length;
        if(coincident)label.style[marker.y<0.2?"top":"bottom"]=(9+coincident*20)+"px";
        point.appendChild(label);markers.appendChild(point);
      }
    }
    function start(){
      if(disposed||paused||pendingImage||!queued)return;
      const pending=queued;queued=null;
      const value=pending.value,image=value.image;
      const source=typeof image.png_b64==="string"&&image.png_b64?
        "data:image/png;base64,"+image.png_b64:opts.imageUrl?.(value.seq);
      if(typeof source!=="string"||!source){imageFailed=true;refresh();return;}
      const picture=make(doc,"img",{class:"cell-thermal-picture",alt:"Thermal camera picture, sequence "+value.seq});
      const token=generation,job={key:frameKey(value),picture};pendingImage=job;
      const current=()=>!disposed&&!paused&&token===generation&&pendingImage===job;
      function finish(failed){
        if(!current())return;
        pendingImage=null;imageFailed=failed;
        if(!failed){
          displayed=pending;viewport.textContent="";viewport.appendChild(picture);viewport.appendChild(markers);viewport.hidden=false;
          drawMarkers(value);opts.onFrame?.(value);
          const identity=value.frame_time||value.seq;
          if(!history.length||history.at(-1).identity!==identity)history.push({identity,at:now()});
        }
        refresh();start();
      }
      picture.onload=async()=>{
        if(!current())return;
        try{if(typeof picture.decode==="function")await picture.decode();finish(false);}catch(_){finish(true);}
      };
      picture.onerror=()=>finish(true);picture.setAttribute("src",source);
    }
    function frameKey(value){return String(value.seq)+"|"+(value.frame_time||"");}
    function update(view){
      if(disposed)return;
      if(!visible()){pause();return;}
      paused=false;networkFailed=false;
      const value=view&&typeof view==="object"?view:{};
      suppressed=value.stale===true||value.settling===true;
      if(!value.image||!finite(value.seq)||value.control?.enabled===false||
        ["off","no_camera","error"].includes(value.state)){clear(value);return;}
      if(displayed&&frameKey(displayed.value)===frameKey(value)){
        const age=Math.max(Number(value.age_s)||0,(Number(displayed.value.age_s)||0)+(now()-displayed.received)/1000);
        displayed={value:Object.assign({},value,{age_s:age}),received:now()};
        opts.onFrame?.(value);
        refresh();return;
      }
      if(pendingImage?.key!==frameKey(value))queued={value,received:now()};
      if(value.stale===true||value.settling===true)markers.hidden=true;
      start();refresh();
    }
    function fail(){networkFailed=true;refresh();}
    function pause(){paused=true;generation++;cancelImage();queued=null;refresh();}
    function resume(){if(!disposed&&visible()){paused=false;refresh();}}
    function visibility(){if(visible())resume();else pause();}
    function dispose(){pause();disposed=true;doc.removeEventListener?.("visibilitychange",visibility);}
    doc.addEventListener?.("visibilitychange",visibility);
    refresh();return {element,update,fail,pause,resume,dispose,refresh};
  }
  function panel(doc,opts={}){
    addStyle(doc);
    const element=make(doc,"section",{class:"cell-thermal-panel","aria-label":"Thermal camera readings"});
    element.appendChild(make(doc,"h3",{},"Thermal"));
    const controls=make(doc,"div",{class:"cell-thermal-control"});
    const toggle=make(doc,"button",{type:"button"},"Turn camera on");
    const position=make(doc,"button",{type:"button"},"Position camera");
    const focus=make(doc,"button",{type:"button"},"Autofocus");
    const controlStatus=make(doc,"p",{class:"cell-thermal-control-status",role:"status","aria-live":"polite"});
    const controlError=make(doc,"p",{class:"cell-thermal-control-error",role:"alert"});
    const positionHint=make(doc,"p",{class:"cell-thermal-settings"},"Choose Position camera to aim it at a cool surface. Autofocus uses the whole image, not the measurement box. Keep the cell stopped and inspect the image afterward.");
    toggle.hidden=typeof opts.onControl!=="function";position.hidden=toggle.hidden;positionHint.hidden=toggle.hidden;
    controls.appendChild(toggle);controls.appendChild(position);controls.appendChild(focus);controls.appendChild(controlStatus);element.appendChild(controls);
    element.appendChild(positionHint);
    element.appendChild(controlError);
    const preview=frame(doc,{imageUrl:opts.imageUrl,now:opts.now,setTimeout:opts.setTimeout,
      clearTimeout:opts.clearTimeout,onFrame:renderReadings});
    element.appendChild(preview.element);
    const scale=make(doc,"div",{class:"cell-thermal-scale","aria-hidden":"true"});
    element.appendChild(scale);
    const scaleLabels=make(doc,"div",{class:"cell-thermal-scale-labels"});
    const scaleLow=make(doc,"span",{},"—"),scaleHigh=make(doc,"span",{},"—");
    scaleLabels.appendChild(scaleLow);scaleLabels.appendChild(scaleHigh);element.appendChild(scaleLabels);
    const table=make(doc,"table",{class:"cell-thermal-values","aria-label":"Latest thermal readings"});
    const readings={};
    for(const [key,label] of [["frame","Hottest point"],["centre20","Centre area"],
      ["interpass","Interpass"],["bead","Bead"]]){
      const row=make(doc,"tr"),heading=make(doc,"th",{scope:"row"},label),value=make(doc,"td");
      row.appendChild(heading);row.appendChild(value);table.appendChild(row);readings[key]={row,value};
    }
    element.appendChild(table);
    const rangeLine=make(doc,"p",{class:"cell-thermal-range-line"});
    const range=make(doc,"span",{class:"cell-thermal-range"});
    const settling=make(doc,"span",{class:"cell-thermal-settling"},"Settling after a range change");
    settling.hidden=true;rangeLine.appendChild(range);rangeLine.appendChild(settling);
    const recording=make(doc,"p",{class:"cell-thermal-recording"},"Not recording");
    const settings=make(doc,"p",{class:"cell-thermal-settings"});
    const stale=make(doc,"p",{class:"cell-thermal-stale",role:"status","aria-live":"polite"});
    element.appendChild(rangeLine);element.appendChild(recording);element.appendChild(settings);element.appendChild(stale);
    let lastValue={},controlBusy=false,controlMessage="";
    toggle.onclick=()=>{
      const control=lastValue.control;
      const retry=control?.error&&control.stale!==true;
      return sendControl(retry?control.enabled:control?.enabled!==true,retry&&control.aiming===true?true:undefined,toggle);
    };
    position.onclick=()=>sendControl(true,lastValue.control?.aiming!==true,position);
    focus.onclick=()=>sendControl(true,true,focus,"autofocus");
    async function sendControl(enabled,aiming,source,action){
      if(controlBusy||source.disabled||typeof opts.onControl!=="function"||lastValue.control?.supported!==true)return;
      controlBusy=true;controlMessage="";update(lastValue);
      try{
        const data=await opts.onControl(enabled,aiming,action);
        if(data?.ok!==true||typeof data.control?.enabled!=="boolean")throw new Error("Camera request was not accepted.");
        lastValue=Object.assign({},lastValue,{control:data.control});
      }catch(error){controlMessage=typeof error?.message==="string"?error.message:"Camera request failed.";
      }finally{controlBusy=false;update(lastValue);}
    }
    function update(view){
      const value=view&&typeof view==="object"?view:{};
      lastValue=value;
      const control=value.control,off=value.state==="off"||control?.enabled===false;
      const retry=typeof control?.error==="string"&&!!control.error&&control.stale!==true;
      const offConfirmed=off&&control?.supported===true&&control.reported_enabled===false&&
        control.enabled===false&&control.pending!==true&&control.stale!==true&&!control.error;
      toggle.textContent=retry?"Try again":control?.enabled===true?"Turn camera off":"Turn camera on";
      toggle.disabled=controlBusy||control?.supported!==true||(control?.pending===true&&!retry);
      toggle.setAttribute("aria-busy",controlBusy?"true":"false");
      position.textContent=control?.aiming===true?"Finish positioning":"Position camera";
      position.disabled=controlBusy||control?.supported!==true||(control?.pending===true&&!retry);
      position.setAttribute("aria-busy",controlBusy?"true":"false");
      focus.hidden=toggle.hidden||control?.aiming!==true||control?.autofocus_supported!==true;
      focus.disabled=controlBusy||control?.autofocus_supported!==true||control?.stale===true||
        (control?.pending===true&&control?.focus?.state!=="failed")||
        control?.reported_aiming!==true||value.state!=="idle"||value.settling===true;
      focus.textContent=control?.focus?.state==="running"?"Focusing…":"Autofocus";
      if(controlBusy)controlStatus.textContent="Sending camera request";
      else if(control?.supported!==true)controlStatus.textContent="Camera controls unavailable";
      else if(control.stale===true)controlStatus.textContent="Waiting for camera · requested "+
        (control.enabled&&control.aiming?"positioning":control.enabled?"on":"off");
      else if(retry)controlStatus.textContent="Camera request failed";
      else if(control.focus?.state==="running")controlStatus.textContent="Focusing · keep the cell stopped";
      else if(control.pending===true)controlStatus.textContent=!control.enabled?"Turning camera off":
        control.aiming===true?"Starting camera positioning":control.reported_aiming===true?"Finishing camera positioning":"Turning camera on";
      else if(offConfirmed)controlStatus.textContent="Camera off";
      else if(value.state==="no_camera"||value.state==="error")controlStatus.textContent="Camera unavailable";
      else if(control.aiming===true&&control.reported_aiming===true)controlStatus.textContent=control.focus?.state==="done"?
        "Focus position settled · inspect the image, then finish positioning":"Positioning camera";
      else controlStatus.textContent="Camera on";
      controls.hidden=toggle.hidden&&!control;
      const error=retry?control.error:controlMessage;
      controlError.textContent=error;controlError.hidden=!error;
      preview.update(value);
    }
    function renderReadings(value){
      const control=value.control,off=value.state==="off"||control?.enabled===false;
      const offConfirmed=off&&control?.supported===true&&control.reported_enabled===false&&
        control.enabled===false&&control.pending!==true&&control.stale!==true&&!control.error;
      const image=off?null:value.image;
      scale.hidden=!image;scaleLabels.hidden=!image;
      if(image){
        scaleLow.textContent=degree(image.min_c);scaleHigh.textContent=degree(image.max_c);
      }else{
        scaleLow.textContent="—";scaleHigh.textContent="—";
      }
      const stats=!off&&value.stats&&typeof value.stats==="object"?value.stats:{};
      table.hidden=off;rangeLine.hidden=off;settings.hidden=off;
      readings.frame.value.textContent=statText(stats.frame,"max");
      readings.frame.row.hidden=false;
      for(const [key,kind] of [["centre20","mean"],["interpass","max"],["bead","max"]]){
        readings[key].row.hidden=!stats[key];
        readings[key].value.textContent=statText(stats[key],kind);
      }
      const line=value.settings_line;
      if(line&&finite(line.low_c)&&finite(line.high_c)&&finite(line.case)){
        range.textContent="Range "+shortNumber(line.low_c,1)+"-"+shortNumber(line.high_c,1)+
          " °C (case "+shortNumber(line.case,0)+")";
      }else range.textContent="Range unavailable";
      settling.hidden=value.settling!==true;
      const active=value.state==="recording"||value.state==="cooling";
      recording.textContent=off?(offConfirmed?"Camera off":""):active?"Recording"+(value.job?" · "+value.job:""):"Not recording";
      if(line&&finite(line.emissivity)){
        let text="Emissivity "+shortNumber(line.emissivity,2)+(value.emissivity_default?" (default)":"");
        if(finite(line.ambient_c))text+=" · ambient "+degree(line.ambient_c);
        if(finite(line.reflected_c)&&(!finite(line.ambient_c)||line.reflected_c!==line.ambient_c)){
          text+=" · reflected "+degree(line.reflected_c);
        }
        settings.textContent=text;
      }else settings.textContent="Settings unavailable";
      if(off)stale.textContent="";
      else if(value.state==="no_camera"||value.state==="error")stale.textContent="Waiting for a thermal camera connection";
      else if(value.stale===true&&finite(value.age_s))stale.textContent="No new picture for "+Math.round(value.age_s)+" s";
      else if(value.seq===null||value.seq===undefined)stale.textContent="Waiting for a thermal picture";
      else stale.textContent="";
    }
    update({});
    return {element,update,fail:preview.fail,pause:preview.pause,resume:preview.resume,dispose:preview.dispose};
  }
  function create(env){
    const doc=env.document,get=id=>doc.getElementById(id);
    const setTimer=env.setTimeout||setTimeout,clearTimer=env.clearTimeout||clearTimeout;
    const now=env.now||(()=>root.performance?.now?.()??Date.now());
    const button=get("wbCellCameraBtn"),note=get("cellCameraNote");
    let timer=null,openState="closed",popup=null,views=[],lastView=null,pendingPreview=null,lastReceived=0;
    let failed=false,denied=false,inFlight=false,controlBusy=false,controlVersion=0,failures=0;
    function buildView(target,popped){
      addStyle(target,doc);
      const dialog=make(target,"section",{class:"cell-thermal-camera"+(popped?" cell-thermal-camera-pop":""),
        role:popped?"region":"dialog","aria-labelledby":"cellThermalCameraTitle"});
      const head=make(target,"div",{class:"cell-thermal-camera-head"});
      head.appendChild(make(target,"h2",{id:"cellThermalCameraTitle"},"Thermal camera"));
      const pop=make(target,"button",{type:"button"},popped?"Back to Fred":"Pop out");
      const close=make(target,"button",{type:"button","aria-label":"Close thermal camera"},"Close");
      head.appendChild(pop);head.appendChild(close);dialog.appendChild(head);
      const connection=make(target,"p",{class:"cell-thermal-connection",role:"status","aria-live":"polite"},
        "Checking the camera");
      dialog.appendChild(connection);
      const thermal=panel(target,{imageUrl:env.imageUrl,now,setTimeout:setTimer,clearTimeout:clearTimer,
        onControl:cameraControl});dialog.appendChild(thermal.element);
      pop.onclick=()=>popped?cameraFloat():cameraPopOut();
      close.onclick=()=>cameraClose();
      if(popped){
        target.addEventListener?.("visibilitychange",cameraVisibility);
        target.defaultView?.addEventListener?.("pagehide",()=>{
          if(openState==="popped"&&popup?.document===target)cameraClose();
        },{once:true});
      }

      dialog.addEventListener?.("keydown",event=>{if(event.key==="Escape"){event.preventDefault?.();cameraClose();}});
      if(!popped)cameraDraggable(dialog,head);
      return {element:dialog,connection,thermal,popped};
    }
    function cameraDraggable(dialog,head){
      let start=null;
      head.addEventListener?.("pointerdown",event=>{
        if(event.target!==head&&event.target?.tagName!=="H2")return;
        const box=dialog.getBoundingClientRect?.();if(!box)return;
        start={x:event.clientX-box.left,y:event.clientY-box.top};head.setPointerCapture?.(event.pointerId);
      });
      head.addEventListener?.("pointermove",event=>{
        if(!start)return;
        dialog.style.left=Math.max(0,event.clientX-start.x)+"px";
        dialog.style.top=Math.max(0,event.clientY-start.y)+"px";
        dialog.style.right="auto";dialog.style.bottom="auto";
      });
      const end=()=>{start=null;};
      head.addEventListener?.("pointerup",end);head.addEventListener?.("pointercancel",end);
    }
    function dropViews(){
      cancelPreview();
      for(const view of views){
        view.thermal.dispose();
        if(!view.popped){view.element.remove?.();view.element.hidden=true;}
      }
      views=[];
    }
    function clearSchedule(){
      if(timer!==null){clearTimer(timer);timer=null;}
    }
    function cancelPreview(){pendingPreview?.cancel();pendingPreview=null;}
    function cameraVisible(){return (openState==="popped"?popup?.document:doc)?.visibilityState!=="hidden";}
    function cameraVisibility(){
      if(openState==="closed"||denied)return;
      if(!cameraVisible()){
        clearSchedule();cancelPreview();for(const view of views)view.thermal.pause();
      }else{for(const view of views)view.thermal.resume();schedule(0);}
    }
    function schedule(delay){
      if(denied||openState==="closed"||!cameraVisible())return;
      clearSchedule();timer=setTimer(cameraTick,delay);
    }
    function cameraOpen(){
      if(env.guest()||denied)return;
      if(openState==="popped"&&popup&&!popup.closed){popup.focus?.();return;}
      dropViews();
      const view=buildView(doc,false);(env.mount||doc.body)?.appendChild(view.element);
      views=[view];openState="floating";button?.setAttribute("aria-expanded","true");
      cameraPaint();schedule(0);
    }
    function cameraClose(){
      clearSchedule();dropViews();
      if(popup&&!popup.closed)popup.close?.();
      popup=null;openState="closed";button?.setAttribute("aria-expanded","false");button?.focus?.();
    }
    function cameraPopOut(){
      const win=env.open?.("","fredCellThermal","popup,width=460,height=720");
      if(!win||!win.document){
        if(views[0])views[0].connection.textContent="The browser blocked the pop-out window. Allow pop-ups for Fred, or keep using this panel.";
        return;
      }
      dropViews();popup=win;openState="popped";win.document.title="Fred thermal camera";
      const view=buildView(win.document,true);
      (win.document.body||win.document.documentElement)?.appendChild(view.element);
      views=[view];cameraPaint();schedule(0);
    }
    function cameraFloat(){
      if(popup&&!popup.closed)popup.close?.();
      popup=null;openState="closed";cameraOpen();
    }
    function cameraStop(message){
      denied=true;clearSchedule();dropViews();
      if(popup&&!popup.closed)popup.close?.();
      popup=null;openState="closed";inFlight=false;
      if(button){button.disabled=true;button.setAttribute("aria-expanded","false");}
      if(note)note.textContent=message;
    }
    async function cameraControl(enabled,aiming,action){
      if(env.guest()||denied){cameraStop("Sign in to use the thermal camera.");throw new Error("Sign in to use the thermal camera.");}
      if(controlBusy)throw new Error("A camera request is already being sent.");
      controlBusy=true;controlVersion++;
      try{
        const payload={enabled};if(typeof aiming==="boolean")payload.aiming=aiming;
        const body=action==="autofocus"?{action}:payload;
        const response=await env.request("/api/cell/thermal/control",{method:"POST",cache:"no-store",
          headers:{"Content-Type":"application/json"},body:JSON.stringify(body)});
        let data=null;try{data=await response.json();}catch(_){data=null;}
        const message=typeof data?.error==="string"?data.error:"Camera request failed ("+response.status+").";
        if(response.status===403){cameraStop(message);throw new Error(message);}
        if(!response.ok||data?.ok!==true||typeof data.control?.enabled!=="boolean")throw new Error(message);
        lastView=Object.assign({},lastView||{},{control:data.control});failed=false;
        cameraPaint();schedule(0);return data;
      }finally{controlBusy=false;}
    }
    async function cameraTick(){
      timer=null;
      if(openState==="popped"&&(!popup||popup.closed)){
        cameraClose();return;
      }
      if(openState==="closed"||denied)return;
      if(env.guest()){cameraStop("Sign in to use the thermal camera.");return;}
      if(!cameraVisible())return;
      if(inFlight){schedule(POLL_MS);return;}
      if(controlBusy){schedule(POLL_MS);return;}
      inFlight=true;const version=controlVersion,started=now();
      const job=requestPreview(options=>env.request("/api/cell/thermal/preview",options),
        {setTimeout:setTimer,clearTimeout:clearTimer,AbortController:env.window?.AbortController});
      pendingPreview=job;
      try{
        const {response,data}=await job.promise;
        if(pendingPreview!==job)return;
        if(response.status===403){
          cameraStop(typeof data?.error==="string"?data.error:"Sign in to use the thermal camera.");return;
        }
        if(!response.ok||data?.ok!==true)throw new Error("thermal view refused");
        if(version===controlVersion){lastView=data;lastReceived=now();failed=false;failures=0;}
      }catch(_){if(pendingPreview!==job)return;failed=true;failures++;
      }finally{if(pendingPreview===job)pendingPreview=null;inFlight=false;}
      cameraPaint();schedule(failed?Math.min(5000,RETRY_MS*2**Math.min(3,failures-1)):
        Math.max(0,POLL_MS-(now()-started)));
    }
    function cameraPaint(){
      if(button&&!denied)button.disabled=!!env.guest();
      if(note&&!denied){
        const signIn="Sign in to use the thermal camera.";
        if(env.guest())note.textContent=signIn;
        else if(note.textContent===signIn)note.textContent="";
      }
      for(const view of views){
        if(!cameraVisible()){view.thermal.pause();continue;}
        view.connection.textContent=failed?"Connection lost, retrying":lastView?"":"Checking the camera";
        view.thermal.update(lastView?Object.assign({},lastView,{age_s:Math.max(0,Number(lastView.age_s)||0)+
          Math.max(0,now()-lastReceived)/1000}):{});
        if(failed)view.thermal.fail();
      }
    }
    if(button){
      button.onclick=()=>openState==="closed"?cameraOpen():cameraClose();
      button.setAttribute("aria-expanded","false");
    }
    cameraPaint();
    env.window?.addEventListener?.("pagehide",()=>{cameraClose();});
    doc.addEventListener?.("visibilitychange",cameraVisibility);
    return {open:cameraOpen,close:cameraClose,popOut:cameraPopOut,tick:cameraTick,paint:cameraPaint,
      state:()=>({open:openState,failed,stopped:denied,inFlight})};
  }
  root.WaamCellThermal={create,panel};
  root.WaamCellThermal.frame=frame;
  root.WaamCellThermal.requestPreview=requestPreview;
})(typeof module==="object"&&module.exports?module.exports:window);
