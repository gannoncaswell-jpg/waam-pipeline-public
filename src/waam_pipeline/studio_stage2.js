(function(root){
  "use strict";






  const TICK_MS=3000;
  function create(env){
    const get=id=>env.document.getElementById(id);
    const setTimer=env.setTimeout||setTimeout,clearTimer=env.clearTimeout||clearTimeout;
    let run=null,status=null,driving=false,stopped="",busy=false,timer=null,step="",done=false,refusedSince=null,releaseConfirmed=null;
    let observing=false;
    function setDriving(active){
      driving=active;
      env.wake?.setDriving(active);
    }
    const REFUSED_STOP_MS=30000;
    const PAGE_STOPPED="Page automation stopped. An already armed cycle can still start. Use the pendant to stop the robot.";



    const CAMERA_FAULT="camera preparation fault; operator recovery required";
    const GATE_EXPIRED="manifest expired";
    const CAMERA_CLI="sudo -u waam-cell python3 /opt/waam-cell/waam_thermal_prepare.py";


    const EXPIRED=again=>!!again.retired_seen_at;
    const RESUME_ONCE=again=>{
      const steps=[];
      if(again.needs_check)steps.push("asks for the platter check again (the earlier check is not reused)");
      if(!EXPIRED(again))steps.push(`waits until the box retires this approval (about ${again.retire_wait_s} s; the gate `+
        "refuses two live approvals for one job as ambiguous)");
      steps.push("arms the job once more");
      return `Then Resume here: it ${steps.length>1?steps.slice(0,-1).join(", ")+" and "+steps.at(-1):steps[0]}.`;
    };
    const WINDOWS_OR_EXPIRED=again=>EXPIRED(again)?"This approval has already expired on the box, so it can no longer "+
      "start the job.":WINDOWS;
    const PENDANT_WAY="make an interruption at the pendant (a HOLD, say), which the box records and which retires every "+
      "approval; Resume then asks for the platter check again and arms the job anew";


    const WINDOWS="This approval can still start the job only if the camera takes the gate request within 30 s and is "+
      "ready within 40 s of the first request for it; past those windows it never can.";


    function faultText(job,again){
      return (again.preparing_seen?`The camera faulted while it prepared for job ${job}, after the gate asked for its NUC: `+
        "for example the thermal service restarted, valid changing frames did not return after the NUC, or the recorder "+
        "arc state was unavailable for more than 5 s during protection.":
        `The camera reported a fault when the gate asked it to prepare for job ${job}: for example the thermal service `+
        "restarted, a camera write kept failing, or the recorder arc state was unavailable for more than 5 s during "+
        "protection.")+` The box shows which with ${CAMERA_CLI} status. ${WINDOWS_OR_EXPIRED(again)} Recovery `+
        `is the operator at the box (deployment documentation): with the arc off, end the camera interval with ${CAMERA_CLI} `+
        "release; the next preparation performs a new NUC. "+(again.state==="spent"?"This approval was already the one "+
        `re-arm under this platter check, so after the release ${PENDANT_WAY}.`:again.long?`This approval was armed before `+
        `START and stays live on the box until ${when(again.expires_at)}, so after the release ${PENDANT_WAY}.`:RESUME_ONCE(again));
    }

    function spentText(job,again){
      const newest=(again.rearms_issued||[]).at(-1);
      const head=`Job ${job} was already armed again once under this platter check, after the box retired its first approval. `+
        "It is not armed a third time. ";
      if(newest&&["failed","refused","claimed","pending"].includes(newest.state))
        return head+`That re-arm is ${newest.state}${newest.detail?" ("+newest.detail+")":""}. If the box wrote it, it is the `+
          `only live approval and can still start job ${job} until ${when(newest.expires_at)}: treat the job as armed until `+
          "then. If it did not, the job stays unarmed and the master keeps waiting at its WAIT (alarm 8816 after an hour). "+
          `The way on: ${PENDANT_WAY}.`;
      return head+"That approval did not start the job either, so the job stays unarmed and the master keeps waiting at its "+
        `WAIT; it raises alarm 8816 after an hour. The way on: ${PENDANT_WAY}.`;
    }
    function checkText(job,again){
      if(again.cause==="camera")return `The camera refused the approval for job ${job} (${again.reason}). ${WINDOWS_OR_EXPIRED(again)} `+
        (again.fault_unreleased?`If the camera is still faulted, end its interval at the box first with ${CAMERA_CLI} `+
        "release. ":"")+RESUME_ONCE(again);
      return `The approval for job ${job} expired on the box before the master started it. Time has passed since the `+
        "platter check, so Resume asks for it again, then arms the job once more. No interruption at the pendant is needed.";
    }


    function rearmStep(job,again,confirmed){
      const gate=again.gate;
      if(gate?.state==="refused"&&gate.reason===CAMERA_FAULT)return {stop:true,text:faultText(job,again)};
      if(again.state==="spent")return {stop:true,text:spentText(job,again)};
      if(again.needs_check)return {stop:true,text:checkText(job,again)};
      if(again.fault_unreleased&&confirmed!==again.previous_arm)return {stop:true,text:`The camera fault is the newest `+
        `thing Fred saw for the approval of job ${job}, and nothing since shows it released. End the camera interval at the `+
        `box with ${CAMERA_CLI} release, then Resume: it asks you to confirm that before the job is armed again.`};
      if(again.state==="ready")return {arm:true};
      if(again.long)return {stop:true,text:`The earlier approval for job ${job} was armed before START and stays live `+
        `on the box until ${when(again.expires_at)}; the gate refuses two live approvals for one job as ambiguous, so Fred `+
        `cannot arm it again before then. To go on sooner, ${PENDANT_WAY}.`};
      if(again.overdue)return {stop:true,text:`The earlier approval for job ${job} should have expired on the box by now `+
        "(allowing for the measured clock offset), and the box has not reported it retired. Fred does not arm the job "+
        "again without that report. Check the advance gate log on the box (advance/events.jsonl in the recorder state "+
        "directory), then Resume."};
      return {text:`Waiting for the box to retire the earlier approval for job ${job}: about ${again.retire_wait_s} s left. `+
        "Then Fred arms the job once more."};
    }

    let driver=null,lock=null;
    let temperatureRun=null,temperatureRevision=null,temperatureEdit=null;
    function randomId(){
      if(env.randomId)return env.randomId();
      const bytes=new Uint8Array(16);(globalThis.crypto||root.crypto).getRandomValues(bytes);
      return Array.from(bytes,value=>value.toString(16).padStart(2,"0")).join("");
    }
    function mint(){driver=randomId();env.setDriver?.(driver);}
    function withDriver(path){
      if(!driver||/[?&]s2d=/.test(path))return path;
      return path+(path.includes("?")?"&":"?")+new URLSearchParams({s2d:driver}).toString();
    }

    async function json(path,options){
      const response=await env.request(withDriver(path),options);
      const data=await response.json().catch(()=>null);
      if(!response.ok||!data?.ok){
        const error=new Error(data?.error||"Request refused (HTTP "+response.status+").");
        error.status=response.status;error.reason=data?.reason;error.data=data;throw error;
      }
      return data;
    }
    const post=(path,body)=>json(path,{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(body)});
    const selected=()=>get("wbS2On")?.checked===true;
    const number=(plan,cycle)=>plan.first+cycle-1;

    function settings(){
      const unit=get("wbAutoMaxUnit").value,raw=get("wbAutoMax").value.trim(),value=Number(raw);
      if(!raw||!Number.isFinite(value))throw new Error("Stage 2 releases the hold at Maximum interpass temperature: enter it first.");
      const threshold=unit==="F"?(value-32)*5/9:value;
      if(!(threshold>0&&threshold<350))throw new Error("The camera reads 0 to 350 °C: enter Maximum interpass temperature in that range.");
      const frames=Number(get("wbS2Frames").value);
      if(!Number.isInteger(frames)||frames<3||frames>30)throw new Error("Consecutive frames at/below limit: enter 3 to 30.");
      const fallback=Number(get("wbInterpass").value);
      if(!Number.isFinite(fallback)||fallback<10||fallback>655.35||Math.abs(fallback*100-Math.round(fallback*100))>1e-7)
        throw new Error("In Stage 2 the Interpass dwell is the hold fallback: enter 10 to 655.35 s.");

      const minimum=frames+1+5;
      if(fallback<minimum)throw new Error("The hold fallback must be at least "+minimum+" s for "+frames+" frames.");
      return {stage2:"1",s2_threshold:String(threshold),s2_frames:String(frames),s2_fallback:String(fallback),s2_attest:"new"};
    }

    const savedHoldRefusal=value=>(value?.cycles||[]).find(item=>item.hold_refusal)?.hold_refusal||null;

    const when=stamp=>{const moment=new Date(stamp);return Number.isFinite(moment.getTime())?moment.toLocaleString():"an unknown time";};


    const heldElsewhere=()=>!!lock?.held&&(!lock.driving||(!!lock.run&&!!run&&lock.run!==run));
    function holderText(){
      if(lock?.held===null)return lock.error||"The cell Stage 2 lock cannot be read.";
      if(!lock?.held)return "";

      if(lock.in_use)return lock.takeover?.reason||"The cell is in use by a Stage 2 run of another workspace.";
      const what=lock.run?` for run ${lock.run}${lock.master?" ("+lock.master+")":""}`:"";
      const record=lock.record?" "+lock.record:"";
      if(lock.driving&&!heldElsewhere())return `This page drives the cell${what}.${record}`;
      const who=lock.mine?(lock.driving?"This page":"Your account, from another page,"):lock.holder;
      return `${who} holds the cell${what} since ${when(lock.since)}. ${lock.takeover?.reason||""}${record}`.trim();
    }

    function paint(){
      const show=env.auto.enabled()&&env.supported();
      get("stage2Panel").hidden=!show;
      const plan=status?.plan,running=!!run&&!!status?.stage2,other=heldElsewhere();
      get("wbS2On").disabled=running||driving||busy||other;
      get("wbS2Frames").disabled=running||driving||busy||!selected()||other;
      get("wbS2Start").hidden=running||other;get("wbS2Start").disabled=!selected()||busy||driving;
      get("wbS2Resume").hidden=!running||driving||done||other;get("wbS2Resume").disabled=busy;
      get("wbS2Stop").hidden=!driving;
      paintTemperature(running,other);
      const takeover=get("wbS2Takeover"),release=get("wbS2Release"),holder=get("stage2Holder");
      if(holder)holder.textContent=holderText();
      if(takeover){takeover.hidden=!(other&&!lock.driving&&lock.takeover?.allowed);takeover.disabled=busy;}
      if(release){release.hidden=!(lock?.held&&lock.mine&&!driving&&lock.release?.allowed);release.disabled=busy;}
      const force=get("wbS2ForceFree");
      if(force){force.hidden=!(lock?.force?.allowed&&(lock.held===true||lock.held===null)&&!driving);force.disabled=busy;}
      const clear=get("wbS2ForceClear");
      if(clear){clear.hidden=!(lock?.force?.allowed&&lock.held===false&&(lock.frozen||[]).length>0&&!driving);clear.disabled=busy;}
      let text="";
      if(running&&plan){
        text=`Stage 2 run: jobs ${plan.first}-${plan.first+plan.count-1} called by ${status.master||plan.base+"_M"}.`;
        if(stopped||savedHoldRefusal(status))text+=" Stopped: "+(savedHoldRefusal(status)||stopped);
        else if(done)text+=" All cycles ran and the final height is recorded. Finish the run when ready.";
        else if(driving)text+=" "+(step||"Following the cell.");
        else if(other)text+=" This page is not driving the chain.";
        else text+=" This page is not driving the chain. Resume here to continue it.";
      }else if(stopped&&other)text="Stage 2: "+stopped;
      else if(selected()&&!other)text=stopped?"Stopped: "+stopped:
        "Start a Stage 2 run: you check the platter once, Fred files cycle 1 and the master job and sends both.";
      get("stage2State").textContent=text;
      get("stage2State").dataset.state=stopped||savedHoldRefusal(status)?"error":"info";
      const list=get("stage2Cycles");list.replaceChildren();
      for(const item of status?.cycles||[]){
        const row=env.document.createElement("li");
        const send=item.send?` · ${item.send.state}${item.send.qualified===true?" (controller formatting verified)":
          item.send.identical===false?" (read back different)":""}`:"";
        const retired=item.retirement?.state==="written"?" · controller copy removed; archive kept":
          item.retirement?` · cleanup ${item.retirement.state}`:"";
        const cam=item.camera,camera=cam?` · protection left at the hold: ${cam.protection_left_s} s`+
          (cam.shortest_cycle!==item.cycle?` (least: ${cam.shortest_s} s, at cycle ${cam.shortest_cycle})`:"")+
          (cam.warning?". "+cam.warning:""):"";
        const rearms=(item.rearms||[]).map(entry=>` · armed again after the box retired its first approval (${entry.cause==="camera"?
          "camera: "+entry.reason:"it expired"}; check by ${entry.attested_by||"unknown"})`).join("");
        const limit=Number.isFinite(item.threshold_c)?` · limit ${temperatureText(item.threshold_c)}`:"";
        row.textContent=`Cycle ${item.cycle} (job ${item.job}): ${item.status}${limit}${send}${retired}${camera}${rearms}`;
        list.appendChild(row);
      }
      const box=status?.box?.stage2,clock=status?.clock;


      const clockText=!clock?"":clock.offset_s===null||clock.offset_s===undefined?" · box clock: not measured":
        ` · box clock ${clock.offset_s>=0?"+":""}${Number(clock.offset_s).toFixed(1)} s against Fred (at least; allowed ${clock.bound_s} s)`+
        (clock.ok?"":". "+clock.refusal);
      get("stage2Box").textContent=box?
        `Cell: ${box.job||"no job"}${box.line!=null?" line "+box.line:""}${box.counter!=null?" · next "+box.counter:""}`+
        (box.advance?.reason?` · advance: ${box.advance.reason}`:"")+(box.hold_release?.reason?` · hold: ${box.hold_release.reason}`:"")+clockText:
        (running?"The box reports no Stage 2 state."+clockText:"");
      env.auto.chain.lock(other&&!lock.driving?holderText():
        running?"This build runs as Stage 2: the chain exports and imports its cycles.":"");
    }

    function temperatureText(value){
      return `${Number(value.toFixed(2))} °C (${Number((value*9/5+32).toFixed(2))} °F)`;
    }


    const canChangeTemperature=()=>!heldElsewhere()&&(driving||!!driver&&lock?.held===true&&lock.driving===true);
    function paintTemperature(running,other){
      const panel=get("stage2Temperature"),input=get("wbS2Temperature"),unit=get("wbS2TemperatureUnit");
      const view=status?.temperature;
      if(!panel||!input||!unit)return;
      panel.hidden=!running||!view;
      if(!view)return;
      if(temperatureRun!==run){temperatureRun=run;temperatureRevision=null;temperatureEdit=null;}
      if(!temperatureEdit&&temperatureRevision!==view.revision){
        unit.value=get("wbAutoMaxUnit").value==="C"?"C":"F";
        input.value=String(Number((unit.value==="F"?view.threshold_c*9/5+32:view.threshold_c).toFixed(4)));
        temperatureRevision=view.revision;
      }
      input.min=unit.value==="F"?"32":"0";input.max=unit.value==="F"?"572":"300";
      const editable=canChangeTemperature()&&!other&&!done&&view.editable;
      input.disabled=!editable;unit.disabled=!editable;
      const apply=get("wbS2TemperatureApply");
      if(apply){apply.disabled=!editable||busy;apply.textContent=view.editable?
        `Use from cycle ${temperatureEdit?.effective_cycle??view.effective_cycle}`:"All cycle limits are recorded";}
      const reload=get("wbS2TemperatureReload");
      if(reload){reload.hidden=!temperatureEdit;reload.disabled=busy;}
      get("stage2TemperatureHint").textContent=view.editable?
        `Cycle ${view.effective_cycle} onward: ${temperatureText(view.threshold_c)}. `+
        "A change applies only before those cycles are exported. Exported and running cycles keep their recorded limits.":
        "Every cycle has been exported. Their temperature limits cannot change.";
    }
    function editTemperature(){
      const view=status?.temperature;
      if(view&&!temperatureEdit)temperatureEdit={expected_revision:view.revision,effective_cycle:view.effective_cycle};
      paint();
    }
    async function reloadTemperature(){
      if(busy)return;
      busy=true;paint();
      try{
        const latest=await refresh();
        if(!latest?.temperature)throw new Error("The current run limit could not be loaded. Your edit is still retained.");
        temperatureEdit=null;temperatureRevision=null;
        get("stage2TemperatureResult").textContent="Current limit loaded. Review the effective cycle before entering a new limit.";
        get("stage2TemperatureResult").dataset.state="info";
      }catch(error){
        get("stage2TemperatureResult").textContent=error.message;
        get("stage2TemperatureResult").dataset.state="error";
      }finally{busy=false;paint();schedule();}
    }
    async function changeTemperature(){
      if(busy||!canChangeTemperature()||!status?.temperature?.editable)return;
      const input=get("wbS2Temperature"),unit=get("wbS2TemperatureUnit").value,raw=input.value.trim(),value=Number(raw);
      const result=get("stage2TemperatureResult");
      if(!raw||!Number.isFinite(value)){
        result.textContent="Enter a temperature limit first.";result.dataset.state="error";return;
      }
      const reviewed=temperatureEdit||{expected_revision:status.temperature.revision,effective_cycle:status.temperature.effective_cycle};
      busy=true;paint();
      try{
        const answer=await post("/api/stage2/temperature",{run,build_id:env.buildId(),value,unit,...reviewed});
        temperatureEdit=null;temperatureRevision=null;
        await refresh();
        result.textContent=`Saved ${temperatureText(answer.temperature.threshold_c)} from cycle ${answer.temperature.effective_cycle}.`;
        result.dataset.state="info";
      }catch(error){
        result.textContent=error.message+" Use Discard edit and load current limit, then review the effective cycle before editing again.";result.dataset.state="error";
        await refresh();
      }finally{busy=false;paint();schedule();}
    }

    function stop(reason){
      stopped=String(reason||"the chain stopped")+" "+PAGE_STOPPED;setDriving(false);step="";
      if(timer!==null){clearTimer(timer);timer=null;}
      env.outcome?.("Stage 2 stopped: "+stopped,"error");paint();
    }
    function schedule(delay=TICK_MS){
      if(timer!==null)clearTimer(timer);
      timer=driving?setTimer(()=>{timer=null;void tick();},delay):null;
    }
    async function readLock(){
      try{lock=(await json("/api/stage2/lock")).lock||lock;}
      catch(_){                                          }
    }
    async function refresh(){
      const state=env.auto.chain.state();
      run=state.runId||run;
      if(!run){status=null;await readLock();paint();return null;}
      try{
        status=await json("/api/stage2/status?"+new URLSearchParams({run}).toString());
        if(status?.lock&&typeof status.lock==="object")lock=status.lock;
      }
      catch(error){status=null;if(driving)stop(error.message);}
      done=!!status?.stage2&&isDone(status);
      paint();return status;
    }
    async function observe(){
      if(driving||busy||observing)return;
      observing=true;
      try{await refresh();}finally{observing=false;}
    }

    function lockLost(){
      if(!lock||typeof lock!=="object"||lock.held===undefined)return false;
      if(lock.held===null){stop(lock.error||"The cell Stage 2 lock cannot be read.");return true;}
      if(lock.held&&lock.driving&&!heldElsewhere())return false;
      if(!lock.held){stop("The cell Stage 2 lock was released, so this page stopped driving. Resume to hold the cell again.");return true;}
      if(lock.in_use){stop(holderText()+" This page stopped driving.");return true;}
      if(lock.driving){stop(`This page holds the cell for run ${lock.run}, not this run. Release it first.`);return true;}

      if(lock.run&&run&&lock.run!==run){
        stop(`The cell is now held by ${lock.mine?"your account, from another page,":lock.holder} for run ${lock.run}, `+
          `not this run ${run}, so this page stopped driving.`);return true;
      }
      stop(lock.mine?"This Stage 2 run is now being driven from another page of your account, so this page stopped. "+
        "Take over here to drive it from this page.":`${lock.holder} took over this Stage 2 run, so this page stopped driving it.`);
      return true;
    }
    function isDone(value){
      const plan=value.plan,final=(value.cycles||[]).find(item=>item.cycle===plan.count);
      return !savedHoldRefusal(value)&&!!final&&final.status==="imported"&&final.retirement?.state==="written";
    }
    async function send(file,name){
      await post("/api/cell/send",{run:file,name});
    }

    function timedOut(fetched){
      let snapshot;
      try{snapshot=JSON.parse(fetched.text);}catch(_){                   }
      const flags=Array.isArray(snapshot?.b)?snapshot.b.filter(item=>item?.index===78):[];
      if(fetched.source!=="hses"||snapshot?.source!=="hses"||!Array.isArray(snapshot?.b))
        throw new Error("The controller read did not confirm the cycle’s timeout flag (B078). Check the readback, then Resume.");
      if(flags.length!==1||![0,1].includes(flags[0].value))return null;
      return flags[0].value===1;
    }
    function latestArm(cycle){
      return (status.arms||[]).filter(item=>item.cycle===cycle&&!item.retire).at(-1)||null;
    }

    async function act(){
      const plan=status.plan,cycles=status.cycles||[],box=status.box?.stage2;
      if(savedHoldRefusal(status)){stop(savedHoldRefusal(status));return false;}
      if(status.lapsed){stop(status.lapsed);return false;}
      const master=status.master;
      if(!master){
        step="Filing the master job…";paint();
        const filed=await env.programs.makeMaster({folder:env.folder()});
        await send(filed.filename,plan.base+"_M");
        return true;
      }
      if(!status.master_send){await send(status.master_file,master);return true;}
      if(["refused","failed","cancelled"].includes(status.master_send.state)||status.master_send.identical===false){
        stop(`${master} was not uploaded and read back identical (${status.master_send.state}).`);return false;
      }
      const current=cycles.at(-1);
      if(!current){stop("This run has no Stage 2 cycle.");return false;}
      if(current.status==="applied"||(current.status==="imported"&&current.cycle===plan.count)){
        const retired=current.retirement;
        if(!retired){
          step=`Freeing controller memory after cycle ${current.cycle}…`;paint();
          await post("/api/stage2/retire",{run,cycle:current.cycle});return true;
        }
        if(["failed","refused","expired"].includes(retired.state)){
          stop(`Completed job ${current.job} could not be retired: ${retired.detail||retired.state}.`);return false;
        }
        if(retired.state!=="written"){
          step=`Waiting for completed job ${current.job} to be removed from controller memory…`;return false;
        }
      }
      if(current.status==="exported"&&!current.send){await send(current.file,current.job);return true;}
      const sent=current.send;
      if(sent&&(["refused","failed","cancelled"].includes(sent.state)||(sent.identical===false&&sent.qualified!==true))){
        stop(`Job ${current.job} was not uploaded with a verified controller readback (${sent.state}).`);return false;
      }
      const finished=box&&box.job===master&&box.counter===number(plan,current.cycle)+1&&
        (current.cycle<plan.count?box.running===true:box.running===false);
      if(current.status==="exported"&&sent?.state==="uploaded"&&!finished){
        const armed=latestArm(current.cycle);
        const again=status.rearm?.cycle===current.cycle?status.rearm:null;


        if(again?.cause&&armed&&!["pending","claimed"].includes(armed.state)){
          refusedSince=null;
          const next=rearmStep(current.job,again,releaseConfirmed);
          if(next.stop){stop(next.text);return false;}
          if(next.arm){
            step=`Arming job ${current.job} once more: the box retired its earlier approval.`;paint();
            const answer=await post("/api/stage2/arm",{run,cycle:current.cycle,rearm:again.previous_arm,build_id:env.buildId?.()||"",
              ...(again.fault_unreleased?{release_confirmed:true}:{})});
            if(answer.rearm_filed&&answer.rearm_filed!=="written")
              env.outcome?.(`Job ${current.job} was armed again, but the run record did not take the entry (${answer.rearm_filed}); `+
                "the arm record keeps it.","warning");
            return true;
          }
          step=next.text;return false;
        }


        const due=armed?.state==="written"&&box&&box.job===master&&box.counter===number(plan,current.cycle)&&box.running===true;
        if(due&&box.advance?.state==="refused"&&box.advance.reason!==GATE_EXPIRED){
          refusedSince=refusedSince??env.now();
          if(env.now()-refusedSince>=REFUSED_STOP_MS){
            const later=!again||again.cause?"":again.long?` That approval was armed before START and stays live on the `+
              `box until ${when(again.expires_at)}. To go on sooner, ${PENDANT_WAY}.`:` That approval stays live on the box `+
              `for about ${again.retire_wait_s} s more and can still start the job if the refusal clears. Once the box `+
              "retires it, Resume asks for the platter check again and arms the job once more.";
            stop(`The box will not start job ${current.job}: ${box.advance.reason||"no reason given"}.${later}`);return false;
          }
        }else refusedSince=null;
        if(due&&box.advance?.state==="failed"){
          stop(`Job ${current.job} was not released: ${box.advance.reason||"the advance gate failed"}.`);return false;
        }
        if(armed?.state==="refused"){stop(`The box refused to arm job ${current.job}: ${armed.detail||"no reason given"}.`);return false;}

        const stale=armed&&armed.state==="written"&&armed.box_seen!==plan.attestation.box_seen;
        if(!armed||["expired","failed"].includes(armed.state)||stale){
          step=`Arming job ${current.job}…`;paint();
          await post("/api/stage2/arm",{run,cycle:current.cycle});return true;
        }
        step=due&&box.advance?.state==="preparing"?"Preparing the camera; waiting for fresh protected frames…":
          armed.state==="written"?(current.cycle===1&&box?.job!==master?
          `Ready. At the pendant review ${master} and job ${current.job}, select ${master}, then PLAY, servo on and START.`:
          `Job ${current.job} is armed; the cell waits for camera preparation before starting it.`):
          `Waiting for the box to arm job ${current.job}.`;
        return false;
      }
      if(current.status==="exported"&&finished){
        step=`Reading cycle ${current.cycle} touches over HSES…`;paint();
        if(!Number.isInteger(current.touches)||current.touches<1||current.touches>80)
          throw new Error("This cycle has no valid touch count in its filed job.");
        const fetched=await env.cell.fetchFile("VAR.DAT",{hsesOnly:true,touchCount:current.touches});
        const timeout=timedOut(fetched);
        const result=await env.auto.chain.importFetched(fetched);
        if(timeout===null){
          stop(`Cycle ${current.cycle}: touches were preserved, but the saved read does not confirm `+
            "the camera hold timeout flag (B078). Automatic continuation is blocked; review the run before recovery.");return false;
        }
        if(timeout){
          stop(`Cycle ${current.cycle}: the camera never released the hold, so the job went on after the `+
            `${plan.hold.fallback_s} s fallback (B078). Check the camera and the part before continuing.`+
            (result?.state==="warning"||result?.state==="error"?" "+result.text:""));return false;
        }
        if(result?.state==="warning"||result?.state==="error"){stop(result.text);return false;}
        return true;
      }
      if(current.status==="imported"&&current.cycle<plan.count){
        step=`Applying cycle ${current.cycle} touches…`;paint();
        const result=await env.auto.chain.applyImported();
        if(result?.state==="warning"||result?.state==="error"){stop(result.text);return false;}
        return true;
      }
      if(current.status==="applied"&&current.cycle<plan.count){
        step=`Exporting cycle ${current.cycle+1}…`;paint();
        const result=await env.auto.chain.exportNext({stage2:"1",s2_attest:"run"},plan.attestation);
        if(result.state!=="info"){stop(result.text);return false;}
        return true;
      }
      step=current.status==="imported"&&current.cycle===plan.count?"":"Following the cell.";
      return false;
    }

    async function tick(){
      if(!driving||busy)return;
      busy=true;let acted=false;
      try{
        await refresh();
        if(driving&&status?.stage2&&!lockLost()){
          if(isDone(status)){setDriving(false);done=true;step="";env.outcome?.("Stage 2 run complete.","info");}
          else acted=await act();
        }
      }catch(error){if(error.retry)step=error.message;else stop(error.message);}
      finally{busy=false;paint();schedule(acted?300:TICK_MS);}
    }

    async function start(){
      if(busy||driving)return;
      busy=true;stopped="";done=false;paint();
      try{
        const query=settings();
        mint();
        step="Checking the platter and filing cycle 1…";paint();
        const result=await env.auto.chain.exportNext(query,null);
        run=result.runId||env.auto.chain.state().runId;

        if(result.state!=="info")stopped=result.text+" Resume to continue anyway, or fix it and start again.";
        else{setDriving(true);step="Filing the master job…";}
      }catch(error){stopped=error.message;env.outcome?.("Stage 2 did not start: "+error.message,"error");}
      finally{busy=false;paint();}
      if(driving)void tick();
    }



    async function claim(){


      if(lock?.held===false&&lock.retake){
        const retake=lock.retake,reason=retake.reason||"";
        if(!retake.allowed)throw new Error(reason||"This Stage 2 run cannot be taken back here.");
        const body={action:"takeover",run:retake.run};
        if(retake.confirm){
          if(retake.mine){
            if(!await env.confirm?.(`Take the Stage 2 run ${retake.run} back? ${reason}`))throw new Error("Takeover not confirmed.");
            body.confirm_holder=retake.from;
          }else{
            const typed=await env.prompt?.(`Take the Stage 2 run ${retake.run} back from ${retake.from}, who released it? ${reason} `+
              `Type ${retake.from} to confirm.`);
            if(typeof typed!=="string"||!typed.trim())throw new Error("Takeover not confirmed.");
            body.confirm_holder=typed.trim();
          }
        }
        if(retake.pendant){
          const ok=await env.confirm?.(`${reason} Confirm you have checked the pendant and the controller is not running `+
            `${retake.master||"this run master"}.`);
          if(!ok)throw new Error("Pendant check not confirmed.");
          body.pendant_checked=true;
        }

        const changed=async(list,digest)=>{
          if(!await env.confirm?.(`Stage 2 run ${retake.run} changed since it was released: ${list.join("; ")}. `+
            "Take it back as it is now?"))throw new Error("Changes since the release not confirmed.");
          body.changes_seen=digest;
        };
        if(retake.changes?.length)await changed(retake.changes,retake.changes_digest);
        let answer;
        try{answer=await post("/api/stage2/lock",body);}
        catch(error){
          if(error.reason!=="stage2_changed"||!error.data?.changes)throw error;
          await changed(error.data.changes,error.data.changes_digest);
          answer=await post("/api/stage2/lock",body);
        }
        lock=answer.lock||lock;return;
      }
      if(!lock?.held||lock.driving)return;
      if(!lock.takeover?.allowed)throw new Error(lock.takeover?.reason||holderText());
      const body={action:"takeover"},reason=lock.takeover.reason||"";
      if(lock.takeover.confirm){
        if(lock.mine){
          const ok=await env.confirm?.(`Take over the Stage 2 run ${lock.run||""} from your account on another page? ${reason} `+
            "That page stops driving at its next step.");
          if(!ok)throw new Error("Takeover not confirmed.");
          body.confirm_holder=lock.holder;
        }else{
          const typed=await env.prompt?.(`Take over the Stage 2 run ${lock.run||""} from ${lock.holder}? ${reason} `+
            `Their page stops driving at its next step. Type ${lock.holder} to confirm.`);
          if(typeof typed!=="string"||!typed.trim())throw new Error("Takeover not confirmed.");
          body.confirm_holder=typed.trim();
        }
      }
      if(lock.takeover.pendant){

        const unnamed=lock.box&&lock.box.state!=="unknown"&&lock.box.state!=="in_progress";
        const ok=await env.confirm?.(unnamed?reason:`${lock.box?.state==="in_progress"?reason:"The controller state is unknown."} `+
          `Confirm you have checked the pendant and the controller is not running ${lock.master||"this run master"}.`);
        if(!ok)throw new Error("Pendant check not confirmed.");
        body.pendant_checked=true;
      }
      const answer=await post("/api/stage2/lock",body);
      lock=answer.lock||lock;
    }
    async function resume(){
      if(busy||driving)return;
      busy=true;paint();
      try{
        if(!driver)mint();
        await refresh();
        if(!status?.stage2)throw new Error("This run is not a Stage 2 run.");
        if(savedHoldRefusal(status))throw new Error(savedHoldRefusal(status));
        await claim();
        if(heldElsewhere())throw new Error(holderText());


        const again=status.rearm?.cause?status.rearm:null;
        if(again?.gate?.state==="refused"&&again.gate.reason===CAMERA_FAULT)throw new Error(faultText(again.job,again));
        const fresh=!!again&&again.state!=="spent"&&again.needs_check;


        releaseConfirmed=null;
        if(again&&again.state!=="spent"&&again.fault_unreleased){
          if(!await env.confirm?.(`The newest camera refusal Fred saw was the fault for job ${again.job}, and nothing since `+
            `shows it released. Confirm the operator ended the camera interval at the box with ${CAMERA_CLI} release (the next `+
            "preparation performs a new NUC)."))throw new Error(`Camera release not confirmed. ${faultText(again.job,again)}`);
          releaseConfirmed=again.previous_arm;
        }
        if(fresh){
          stopped=(again.cause==="camera"?`The camera refused the approval for job ${again.job}. `:
            `The approval for job ${again.job} expired on the box before the master started it. `)+
            "Check the platter again: the earlier check is not reused for the new approval.";paint();
        }
        if(status.lapsed||fresh){
          const answer=await env.attest();
          if(!answer)throw new Error("Platter check not confirmed.");
          await post("/api/stage2/attest",{run,build_id:env.buildId(),clear:true,block:answer.block,fixture:answer.fixture||null,by:answer.by});
        }
        stopped="";setDriving(true);step="Following the cell.";
      }catch(error){stopped=error.message;}
      finally{busy=false;paint();}
      if(driving)void tick();
    }



    async function takeOver(){
      if(busy||driving)return;
      busy=true;paint();
      try{
        mint();
        await refresh();
        await claim();
        if(lock?.held&&lock.here===false){


          stopped=`You now hold the cell for Stage 2 run ${lock.run||"(starting)"} of workspace ${lock.workspace||"another workspace"}. `+
            "No page can drive it while you hold it, this one included: release the cell here when it is safe.";
          busy=false;paint();return;
        }
        if(lock?.run&&run&&lock.run!==run)
          throw new Error(`You now hold the cell for run ${lock.run}, which this page does not show. Release it here, or open that run build in this workspace to drive it.`);
      }catch(error){stopped=error.message;busy=false;paint();return;}
      busy=false;
      await resume();
    }

    async function forceFree(){
      if(busy||driving||!lock?.force?.allowed)return;
      busy=true;paint();
      try{
        const reason=await env.prompt?.("Force the cell free? Use this only when the lock cannot be released the ordinary way. "+
          "Say why: it is recorded.");
        if(typeof reason!=="string"||!reason.trim())throw new Error("Force free not confirmed.");
        if(!await env.confirm?.(`Confirm you have checked the pendant and the controller is not running ${lock.master||"the held run master"}.`))
          throw new Error("Pendant check not confirmed.");
        const answer=await post("/api/stage2/lock",{action:"force-free",reason:reason.trim(),pendant_checked:true});
        const written=answer.event?.run_record;
        lock=answer.lock||{held:false};
        stopped="The cell was forced free"+(written&&written!=="written"?` (the run record: ${written})`:"")+".";
      }catch(error){stopped=error.message;}
      finally{busy=false;paint();}
    }


    async function forceClear(){
      const frozen=lock?.frozen||[];
      if(busy||driving||!lock?.force?.allowed||lock.held!==false||!frozen.length)return;
      busy=true;paint();
      try{
        let item=frozen[0];
        if(frozen.length>1){
          const named=await env.prompt?.("Which frozen Stage 2 run? "+
            frozen.map(entry=>`${entry.run} (workspace ${entry.workspace}, record ${entry.record})`).join("; "));
          item=frozen.find(entry=>entry.run===(typeof named==="string"?named.trim():""));
          if(!item)throw new Error("No frozen run chosen.");
        }
        const reason=await env.prompt?.(`Clear frozen Stage 2 run ${item.run} (workspace ${item.workspace}, released by ${item.by}, record ${item.record})? `+
          "Use this only when it cannot be taken back. It stays open with no lock on it: its workspace can then finish it "+
          "from its build, and its owner or an administrator from Run Logs. Say why: it is recorded.");
        if(typeof reason!=="string"||!reason.trim())throw new Error("Clear not confirmed.");
        if(!await env.confirm?.(`Confirm you have checked the pendant and the controller is not running run ${item.run}.`))
          throw new Error("Pendant check not confirmed.");
        const answer=await post("/api/stage2/lock",{action:"force-clear",run:item.run,workspace:item.workspace,
          reason:reason.trim(),pendant_checked:true});
        const written=answer.event?.run_record;
        lock=answer.lock||{held:false};
        stopped=`Frozen run ${item.run} was cleared`+(written&&written!=="written"?` (the run record: ${written})`:"")+".";
      }catch(error){stopped=error.message;}
      finally{busy=false;paint();}
    }
    async function releaseCell(){
      if(busy||driving||!lock?.held||!lock.mine)return;
      busy=true;paint();
      try{
        const body={action:"release"};
        if(lock.release?.pendant){

          const ok=await env.confirm?.(lock.release.reason||`${lock.box?.state==="in_progress"?"The controller is held, stopped on an alarm or stopped inside a cycle of this run: a cycle may be part done.":"The controller state is unknown."} `+
            `Confirm you have checked the pendant and the controller is not running ${lock.master||"this run master"}, then release the cell.`);
          if(!ok)throw new Error("Pendant check not confirmed.");
          body.pendant_checked=true;
        }else if(!await env.confirm?.(`Release the cell? The Stage 2 run ${lock.run||""} stays open, but this account stops `+
          "holding the cell and anyone may start a Stage 2 run.")){throw new Error("Release not confirmed.");}
        const answer=await post("/api/stage2/lock",body);
        lock=answer.lock||{held:false};stopped="The cell was released. Resume to hold it again.";
      }catch(error){stopped=error.message;}
      finally{busy=false;paint();}
    }
    function halt(){
      setDriving(false);step="";stopped=PAGE_STOPPED+" Resume restarts this page’s work.";
      if(timer!==null){clearTimer(timer);timer=null;}paint();
    }
    get("wbS2On").addEventListener("change",paint);
    get("wbS2Start").onclick=()=>void start();
    get("wbS2Resume").onclick=()=>void resume();
    get("wbS2Stop").onclick=halt;
    if(get("wbS2Temperature"))get("wbS2Temperature").oninput=editTemperature;
    if(get("wbS2TemperatureUnit"))get("wbS2TemperatureUnit").onchange=()=>{
      const input=get("wbS2Temperature"),value=Number(input.value),unit=get("wbS2TemperatureUnit").value;
      if(input.value.trim()&&Number.isFinite(value))input.value=String(Number((unit==="F"?value*9/5+32:(value-32)*5/9).toFixed(4)));
      editTemperature();paint();
    };
    if(get("wbS2TemperatureApply"))get("wbS2TemperatureApply").onclick=()=>void changeTemperature();
    if(get("wbS2TemperatureReload"))get("wbS2TemperatureReload").onclick=reloadTemperature;
    if(get("wbS2Takeover"))get("wbS2Takeover").onclick=()=>void takeOver();
    if(get("wbS2Release"))get("wbS2Release").onclick=()=>void releaseCell();
    if(get("wbS2ForceFree"))get("wbS2ForceFree").onclick=()=>void forceFree();
    if(get("wbS2ForceClear"))get("wbS2ForceClear").onclick=()=>void forceClear();
    env.events?.on?.("cell-status",()=>{if(driving&&!busy)schedule(0);else if(!driving)void observe();});

    get("autoPanel")?.addEventListener?.("toggle",()=>void observe());
    setTimer(()=>void observe(),1500);
    paint();
    return {paint,refresh,start,resume,halt,takeOver,release:releaseCell,forceFree,forceClear,changeTemperature,driving:()=>driving,
      driver:()=>driver};
  }
  root.WaamStage2={create};
})(typeof module==="object"&&module.exports?module.exports:window);
