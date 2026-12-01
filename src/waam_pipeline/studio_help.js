
(function(root){
  "use strict";
  function steps(state, guest=false){
    const hc=state.meta.params?.cell_profile==="hc10";
    const slice=hc?"Slice & preview":"Slice & check";
    return [
      {title:"Choose the cell", step:"setup", target:"wbCellProfile", lines:[
        "In Setup, select the cell you are planning to use.",
        hc?"Set the plate thickness to match the setup.":
          "In Setup → Measured surface setup, enter four corner pulse records and contact-tip gaps, then calculate the surface. X follows corners 1 to 2. A saved LC50S build needs this measured surface before Place; in a saved build, Calculate & apply surface saves your other edits and registers the plate. It does not check the part: click Slice & check in Part next. Without a saved build, the substrate thickness in Setup is enough.",
        "In Setup → Needed to start, answer whether the training block is on the platter.",
        "Confirm the equipment shown in Cell view.",
        "Steps unlock in order as their requirements are met. A locked step names what it still needs; going back is always allowed. Program opens with Review; making a robot job needs a clear Review verdict."
      ]},
      {title:"Load a part", step:"prepare", target:"stlFile", lines:[
        "Choose a Demo shape or one of your saved parts, or select Upload STL.",
        "Compare the displayed dimensions with your CAD model. Change STL units if needed."
      ]},
      {title:"Configure slicing", step:"prepare", target:"wbSlicer", lines:[
        "Set Bead height (layer pitch) from a Bead preset or a wall's measured layer pitch, about 2/3 of a single bead's measured crown height. Enter the measured Bead width and Travel speed. For beads on plate, set Bead count and Bead pitch. For a wall, set Wall length, Wall layers, and Wall thickness.",
        "Use Built-in for thin-wall contours, or ORNL for contours and infill in a closed solid STL.",
        "Select "+slice+" to generate the toolpath."
      ]},
      {title:"Position the part", step:"place", target:"wbOx", lines:[
        "In Place, drag the placement handles, or enter X offset, Y offset, and Z rotation.",
        "Set the Lift-off gap above the substrate. Substrate thickness and measured surface inputs are in Setup.",
        hc?"Select Apply placement. The part is positioned on the nominal table.":
          "Select Place & check to update the clearance result."
      ]},
      {title:"Review the build", step:"review", target:"reviewVerdict", lines:[
        "In Review, play or scrub the timeline to inspect each layer and travel move.",
        hc?"The HC10DTP arm follows the toolpath using nominal cell geometry. Clearance is not checked.":
          "Select clearance findings to inspect their locations. Resolve blocking findings before exporting.",
        "Use Layers to show or hide the part, torch, and collision volumes."
      ]},
      {title:"Save or export", step:"export", target:"wbJbiName", lines:[
        guest?"Sign in to save builds and export files.":
          "In Program, name the controller job. Build records are saved from Setup.",
        hc?"HC10DTP robot exports are unavailable until the cell, tool, and controller profiles are calibrated.":
          "For a JBI job, enter a Controller job name and the Arc schedule file (ASF#) from the pendant. Set Interpass dwell (up to 3600 s) and Layers per interpass. Add Check temperature every N layers or a Between-bead dwell if needed. Confirm the physical platter setup when prompted.",
        hc?"You can save the build or download its G-code for further planning.":
          "ROS 2 export provides arc-off motion. Downloaded G-code requires conversion before robot use.",
        "Quick run log, Live and Camera are buttons in the step rail: record temperatures, notes and the run's finish from any step."
      ]}
    ];
  }
  function create(env){
    const doc=env.document, el=id=>doc.getElementById(id);
    const dialog=el("helpDlg"), trigger=el("helpBtn");
    const tabs=Array.from(doc.querySelectorAll("[data-help-topic]"));
    let index=0, topic="start", previousFocus=null, restoreFocus=true;
    function refresh(){
      const state=env.state(), guide=steps(state,!!env.guest());
      index=Math.max(0,Math.min(index,guide.length-1));
      const current=guide[index];
      el("helpProgress").textContent="Step "+(index+1)+" of "+guide.length;
      el("helpStepTitle").textContent=current.title;
      el("helpSteps").replaceChildren();
      for(const text of current.lines){
        const item=doc.createElement("li");item.textContent=text;el("helpSteps").appendChild(item);
      }
      const hc=state.meta.params?.cell_profile==="hc10";
      el("helpContext").textContent=!state.meta.workbench?
        "This file is a saved preview. Open the workbench to upload, slice, or save a build.":
        hc?"HC10DTP supports motion preview. Clearance checks and robot exports are unavailable.":
        "Use measured process settings. A preview or torch clearance result does not qualify a weld.";
      el("helpBack").disabled=index===0;
      el("helpNext").textContent=index===guide.length-1?"Done":"Next";
      el("helpGo").textContent="Open "+({prepare:"Part",export:"Program"}[current.step]||current.step[0].toUpperCase()+current.step.slice(1));
      el("helpGo").disabled=!!env.busy() || (!state.meta.workbench && current.step!=="review");
      el("helpGo").title=env.busy()?"Wait for the current update to finish.":"";
      el("helpWalkActions").hidden=topic!=="start";
    }
    function chooseTopic(value, focus=false){
      if(!["start","controls","troubleshoot"].includes(value))return;
      topic=value;
      for(const tab of tabs){
        const selected=tab.dataset.helpTopic===topic;
        tab.setAttribute("aria-selected",String(selected));tab.tabIndex=selected?0:-1;
        el("help-"+tab.dataset.helpTopic).hidden=!selected;
        if(selected && focus)tab.focus();
      }
      refresh();
    }
    function open(){
      if(dialog.open)return;
      previousFocus=doc.activeElement;
      restoreFocus=true;refresh();env.pause();
      dialog.showModal();el("helpClose").focus();
    }
    function close(restore=true){restoreFocus=restore;dialog.close();}
    function next(){
      if(index===steps(env.state()).length-1){close();return;}
      index++;refresh();el("helpStepTitle").focus();
    }
    function back(){index=Math.max(0,index-1);refresh();el("helpStepTitle").focus();}
    function go(){
      refresh();if(el("helpGo").disabled)return;
      const current=steps(env.state(),!!env.guest())[index];

      if(env.showStep(current.step)===false){
        el("helpContext").textContent=env.stepReason?.()||"Finish the earlier steps first.";return;
      }
      close(false);
      const target=el(current.target);
      if(target){
        env.reveal?.(target);
        if(current.target==="reviewVerdict")target.setAttribute("tabindex","-1");
        const visible=el(current.target+"Display")||target;
        visible.scrollIntoView({block:"center"});visible.focus({preventScroll:true});
      }
    }
    trigger.onclick=open;el("helpClose").onclick=()=>close();
    el("helpNext").onclick=next;el("helpBack").onclick=back;el("helpGo").onclick=go;
    dialog.addEventListener("close",()=>{
      if(restoreFocus)(previousFocus?.isConnected?previousFocus:trigger).focus();
      restoreFocus=true;
    });

    dialog.addEventListener("keydown",event=>event.stopPropagation());
    for(const tab of tabs){
      tab.onclick=()=>chooseTopic(tab.dataset.helpTopic);
      tab.onkeydown=event=>{
        if(!["ArrowLeft","ArrowRight","Home","End"].includes(event.key))return;
        event.preventDefault();
        const at=tabs.indexOf(tab), length=tabs.length;
        const n=event.key==="Home"?0:event.key==="End"?length-1:
          (at+(event.key==="ArrowRight"?1:-1)+length)%length;
        chooseTopic(tabs[n].dataset.helpTopic,true);
      };
    }
    return {open,close,refresh,next,back,go,chooseTopic};
  }
  const api={create,steps};
  if(typeof module==="object" && module.exports)module.exports=api;
  root.WaamHelp=api;
})(typeof window==="undefined"?globalThis:window);
