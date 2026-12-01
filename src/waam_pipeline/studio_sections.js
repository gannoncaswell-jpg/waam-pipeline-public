
(function(root){
  "use strict";
  const PREFIX="waamStudioSections:v1:";
  function create(env){
    const doc=env.document, inspector=doc.getElementById("buildInspector");
    const records=new Map(), scroll=Object.create(null), storage=()=>env.storage===undefined?root.localStorage:env.storage;
    let key=null, restoring=false, layout="panel", expanded=false, pendingLayout=null, scrollPending=false;
    const selected=Object.create(null), slots=new Map(), tabbars=new Map(), scrollers=new Map(), dockHelp=[];
    const tabResize=root.ResizeObserver?new root.ResizeObserver(entries=>{for(const {target} of entries)tabsOverflow(target);}):null;

    function syncHelp(){
      const dock=layout==="dock";
      for(const {paragraph,button,host,field,status} of dockHelp){
        button.hidden=!dock;
        if(dock)paragraph.setAttribute("popover","auto");
        else{
          if(paragraph.matches?.(":popover-open"))paragraph.hidePopover();
          paragraph.removeAttribute("popover");
        }


        if(status&&host&&field){
          if(dock)host.appendChild(status);else paragraph.appendChild(status);
          const ids=(field.getAttribute("aria-describedby")||"").split(/\s+/).filter(id=>id&&id!==status.id);
          if(dock)ids.push(status.id);
          field.setAttribute("aria-describedby",ids.join(" "));
        }
      }


      for(const card of doc.querySelectorAll("details[data-dock-fold]")){
        card.open=!dock;
        const fold=card.querySelector("summary");if(fold)fold.tabIndex=dock?0:-1;
      }
    }
    const rail=doc.querySelector(".workflow"), tree=doc.createElement("div");
    tree.className="work-tree";

    const summaries=[];
    for(const node of doc.querySelectorAll("[data-summary-fields]")){
      const heading=node.tagName==="DETAILS"?Array.from(node.children).find(child=>child.tagName==="SUMMARY"):null;let text=null;
      if(heading&&node.dataset.summaryTreeOnly===undefined){text=doc.createElement("span");text.className="section-summary";heading.appendChild(text);}
      summaries.push({id:node.dataset.section,node,text,fields:node.dataset.summaryFields.split(",")});
    }
    for(const node of doc.querySelectorAll("[data-section]")){
      const id=node.dataset.section;
      if(!/^[a-z][a-z0-9-]{0,63}$/.test(id)||records.has(id))throw new Error("Invalid or duplicate workbench section: "+id);
      const siblings=Array.from(node.parentNode.childNodes||node.parentNode.children);
      const record={node,parent:node.parentNode,following:siblings.slice(siblings.indexOf(node)+1),open:node.open===true,
        step:node.closest(".step-panel")?.id.replace("step-","")};
      records.set(id,record);
      if(node.tagName==="DETAILS")node.addEventListener("toggle",save);
    }
    function save(){
      if(!key||restoring)return;
      const opened={};
      for(const [id,{node}] of records)if(node.tagName==="DETAILS")opened[id]=node.open===true;
      try{storage()?.setItem(key,JSON.stringify({version:1,opened,scroll,selected,expanded}));}catch(_){                             }
      scrollPending=false;
    }
    function captureStep(step,persist=true){
      if(!inspector||!step)return;
      scroll[step]=Math.max(0,Math.min(1000000,Number(inspector.scrollTop)||0));
      scrollPending=true;if(persist)save();
    }
    function restoreStep(step){if(inspector)inspector.scrollTop=scroll[step]||0;}
    function scope({owner,workspace,build}){
      const next=owner?PREFIX+JSON.stringify([owner,workspace||"offline",build||"legacy"]):null;
      if(next===key)return;
      if(scrollPending)save();
      key=next;restoring=true;
      scrollPending=false;
      expanded=false;for(const step of Object.keys(selected))delete selected[step];
      for(const step of Object.keys(scroll))delete scroll[step];
      for(const {node,open} of records.values())if(node.tagName==="DETAILS")node.open=open;
      try{
        const raw=key?storage()?.getItem(key):null;
        const saved=raw&&raw.length<=16384?JSON.parse(raw):null;
        if(saved?.version===1){
          expanded=saved.expanded===true;
          for(const [step,id] of Object.entries(saved.selected||{}))if(records.get(id)?.step===step)selected[step]=id;
          for(const [id,{node}] of records){
            if(node.tagName==="DETAILS"&&typeof saved.opened?.[id]==="boolean")node.open=saved.opened[id];
          }
          for(const [step,value] of Object.entries(saved.scroll||{})){
            if(/^[a-z-]{1,32}$/.test(step)&&Number.isFinite(value)&&value>=0)scroll[step]=Math.min(1000000,value);
          }
        }
      }catch(_){                                                            }
      restoring=false;stepChanged();restoreStep(env.step?.());
    }
    function move(id,slot,before=null){
      const record=records.get(id);
      if(!record||!slot||record.node.contains(slot))throw new Error("Invalid workbench section destination");
      if(env.busy?.())return false;
      const active=doc.activeElement, selection=active&&typeof active.selectionStart==="number"?
        [active.selectionStart,active.selectionEnd]:null;
      const focused=active&&record.node.contains(active);
      slot.insertBefore(record.node,before);
      if(focused){active.focus({preventScroll:true});if(selection)active.setSelectionRange?.(...selection);}
      env.mounted?.(id,record.node);env.resize?.();return true;
    }
    function home(id){
      const record=records.get(id);
      if(!record||env.busy?.())return false;
      const {parent,following}=record;
      return move(id,parent,following.find(node=>node.parentNode===parent)||null);
    }
    function reveal(field){
      const panel=field.closest(".step-panel");

      if(panel)(env.revealStep||env.openStep)?.(panel.id.replace("step-",""));
      if(layout==="dock"){
        const section=field.closest("[data-section]");
        if(section&&!(records.has(section.dataset.section)&&dockGone(records.get(section.dataset.section).node)))choose(section.dataset.section);
      }
      for(let node=field.parentElement;node;node=node.parentElement){
        if(node.tagName==="DETAILS")node.open=true;
      }
    }
    function label(node,id){
      if(id==="source")return "Part source";
      const heading=Array.from(node.children).find(child=>["SUMMARY","H3"].includes(child.tagName));
      let text=heading?.textContent||id.replace(/-/g," ");
      for(const child of heading?.querySelectorAll("span")||[])text=text.replace(child.textContent,"");
      return text.trim().slice(0,90);
    }
    function choose(id,focus=false){
      const record=records.get(id);if(!record||env.busy?.())return false;
      if(dockGone(record.node)){if(env.step?.()!==record.step)env.openStep?.(record.step);return false;}

      if(env.step?.()!==record.step&&env.openStep?.(record.step)===false)return false;
      selected[record.step]=id;
      if(record.node.tagName==="DETAILS")record.node.open=true;
      stepChanged();save();
      scrollTabIntoView(slots.get(id)?.button);
      if(focus)slots.get(id)?.button.focus();
      return true;
    }

    function dockGone(node){
      const rule=node.dataset.dockHide;
      return layout==="dock"&&(rule==="always"||(rule==="build-session"&&doc.body.dataset.buildSession==="1"));
    }
    function stepChanged(){
      if(!env.workbench?.())return;
      if(pendingLayout&&!env.busy?.()){const next=pendingLayout;pendingLayout=null;setLayout(next);return;}
      const step=env.step?.()||"prepare";
      doc.body.dataset.workbenchStep=step;
      railOrientation();
      doc.body.dataset.railExpanded=String(expanded);
      const expand=doc.getElementById("railExpand");
      if(expand){expand.setAttribute("aria-expanded",String(expanded));expand.setAttribute("aria-label",expanded?"Collapse work tree":"Expand work tree");}


      const parent=doc.getElementById("tab-"+step);
      if(parent&&parent.nextSibling!==tree)parent.parentElement.insertBefore(tree,parent.nextSibling);
      tree.setAttribute("role","group");tree.setAttribute("aria-label",(parent?.querySelector("span")?.textContent||step)+" sections");
      if(step!==lastRailStep){lastRailStep=step;scrollRail(parent);}
      if(layout!=="dock")return;
      const available=[...slots].filter(([id])=>records.get(id).step===step&&!records.get(id).node.hidden&&records.get(id).node.style.display!=="none"&&!dockGone(records.get(id).node));
      if(!available.some(([id])=>id===selected[step]))selected[step]=available[0]?.[0];
      for(const [id,slot] of slots){
        const record=records.get(id), active=id===selected[record.step];
        slot.wrapper.hidden=!active;slot.button.setAttribute("aria-selected",String(active));slot.button.tabIndex=active?0:-1;
        slot.button.hidden=record.node.hidden||record.node.style.display==="none"||dockGone(record.node);
        slot.treeButton.hidden=record.step!==step||slot.button.hidden;
        slot.treeButton.setAttribute("aria-current",String(active));
      }
      for(const {bar} of scrollers.values())tabsOverflow(bar);
      env.resize?.();
    }

    const stepsList=doc.querySelector(".workflow-steps"), narrow=root.matchMedia?root.matchMedia("(max-width:860px)"):null;
    function railOrientation(){
      stepsList?.setAttribute("aria-orientation",layout==="dock"&&!narrow?.matches?"vertical":"horizontal");
    }
    narrow?.addEventListener?.("change",railOrientation);

    let lastRailStep=null;
    function scrollRail(parent){
      parent?.scrollIntoView?.({block:"nearest"});
      if(expanded)for(const slot of slots.values())if(slot.treeButton.getAttribute("aria-current")==="true"&&!slot.treeButton.hidden)slot.treeButton.scrollIntoView?.({block:"nearest"});
    }

    function tabsOverflow(bar){
      const max=(bar.scrollWidth||0)-(bar.clientWidth||0), at=bar.scrollLeft||0;
      const left=max>2&&at>2, right=max>2&&at<max-2, value=left&&right?"both":left?"left":right?"right":"";
      if(value){if(bar.dataset.overflow!==value)bar.dataset.overflow=value;}else if(bar.dataset.overflow!==undefined)delete bar.dataset.overflow;
    }
    function scrollTabIntoView(button){button?.scrollIntoView?.({inline:"nearest",block:"nearest"});}
    function setLayout(next){
      if(!["dock","panel","forms"].includes(next)||!env.workbench?.())return false;
      if(env.busy?.()){pendingLayout=next;return false;}
      pendingLayout=null;
      captureStep(env.step?.());
      if(next===layout){stepChanged();return true;}

      for(const id of records.keys())home(id);
      for(const slot of slots.values()){slot.wrapper.remove();slot.treeButton.remove();}
      for(const bar of tabbars.values()){tabResize?.unobserve(bar);bar.remove();}
      slots.clear();tabbars.clear();scrollers.clear();
      layout=next;doc.body.dataset.workbenchLayout=layout;
      doc.body.dataset.previewExpanded="false";
      const preview=doc.getElementById("previewExpand");
      if(preview){preview.setAttribute("aria-expanded","false");preview.textContent="Expand preview";}
      if(layout==="dock"){
        for(const [id,record] of records){
          if(!record.step)continue;
          const panel=doc.getElementById("step-"+record.step);
          if(!tabbars.has(record.step)){
            const bar=doc.createElement("div");bar.className="dock-tabs";bar.setAttribute("role","tablist");

            bar.setAttribute("aria-label",(doc.getElementById("tab-"+record.step)?.querySelector("span")?.textContent||record.step)+" sections");

            const more={bar};
            for(const [name,glyph,sign] of [["prev","\u2039",-1],["next","\u203A",1]]){
              const arrow=doc.createElement("button");arrow.type="button";arrow.className="dock-tabs-scroll";arrow.dataset.dir=name;
              arrow.textContent=glyph;arrow.tabIndex=-1;arrow.setAttribute("aria-hidden","true");
              arrow.onclick=()=>bar.scrollBy?.({left:sign*Math.max(120,(bar.clientWidth||0)*.6),behavior:"smooth"});
              bar.appendChild(arrow);more[name]=arrow;
            }
            bar.addEventListener?.("scroll",()=>tabsOverflow(bar),{passive:true});tabResize?.observe(bar);
            panel.insertBefore(bar,panel.firstChild);tabbars.set(record.step,bar);scrollers.set(record.step,more);
          }
          const wrapper=doc.createElement("div");wrapper.className="dock-section";wrapper.id="dock-section-"+id;
          wrapper.setAttribute("role","tabpanel");wrapper.setAttribute("aria-labelledby","dock-tab-"+id);
          panel.insertBefore(wrapper,panel.querySelector(".panel-action"));
          const button=doc.createElement("button");button.type="button";button.id="dock-tab-"+id;
          button.textContent=label(record.node,id);button.setAttribute("role","tab");button.setAttribute("aria-controls",wrapper.id);
          button.onclick=()=>choose(id);tabbars.get(record.step).insertBefore(button,scrollers.get(record.step).next);
          button.onkeydown=event=>{
            if(!["ArrowLeft","ArrowRight","Home","End"].includes(event.key))return;
            event.preventDefault();
            const ids=[...slots].filter(([,slot])=>slot.button.parentNode===button.parentNode&&!slot.button.hidden).map(([key])=>key);
            const at=ids.indexOf(id),index=event.key==="Home"?0:event.key==="End"?ids.length-1:(at+(event.key==="ArrowRight"?1:-1)+ids.length)%ids.length;
            choose(ids[index],true);
          };
          const treeButton=doc.createElement("button");treeButton.type="button";treeButton.textContent=button.textContent;treeButton.onclick=()=>choose(id);tree.appendChild(treeButton);

          let state=null;
          if(summaries.some(item=>item.id===id)){
            const name=doc.createElement("span");name.className="work-tree-name";name.textContent=treeButton.textContent;
            treeButton.textContent="";treeButton.className="work-tree-stateful";treeButton.appendChild(name);
            state=doc.createElement("span");state.className="work-tree-state";state.setAttribute("aria-hidden","true");treeButton.appendChild(state);}
          slots.set(id,{wrapper,button,treeButton,state});move(id,wrapper);
        }
      }
      syncHelp();refreshSummaries();railOrientation();stepChanged();restoreStep(env.step?.());
      if(layout==="dock")scrollTabIntoView(slots.get(selected[env.step?.()])?.button);
      env.resize?.();return true;
    }
    if(env.workbench?.()){
      rail?.appendChild(tree);
      const expand=doc.getElementById("railExpand");if(expand)expand.onclick=()=>{expanded=!expanded;stepChanged();save();};
      const preview=doc.getElementById("previewExpand");if(preview)preview.onclick=()=>{
        const expanded=doc.body.dataset.previewExpanded!=="true";
        doc.body.dataset.previewExpanded=String(expanded);preview.setAttribute("aria-expanded",String(expanded));
        preview.textContent=expanded?"Back to forms":"Expand preview";env.resize?.();
      };
      if(root.MutationObserver){
        let seen="";
        const observer=new root.MutationObserver(()=>{
          const visible=[...records.values()].map(({node})=>node.hidden||node.style.display==="none"?"0":"1").join("");
          if(visible!==seen){seen=visible;stepChanged();}
        });
        for(const {node} of records.values())observer.observe(node,{attributes:true,attributeFilter:["hidden","style"]});
      }
      setLayout("dock");
    }

    function focusSettings(){
      const step=env.step?.()||"prepare";
      const tab=layout==="dock"?slots.get(selected[step])?.button:null;
      if(tab){tab.focus();return;}
      const panel=doc.getElementById("step-"+step);
      const first=[...panel?.querySelectorAll?.("input, select, textarea, button, summary")||[]].find(node=>!node.disabled&&!node.hidden&&node.type!=="hidden");
      if(first){first.focus();return;}
      if(inspector){inspector.tabIndex=-1;inspector.focus();}
    }
    const stage=env.workbench?.()?doc.querySelector("main"):null;
    if(stage){
      const skip=doc.createElement("a");skip.className="skip-link";skip.id="skipToSettings";skip.href="#buildInspector";skip.textContent="Skip to settings";
      skip.onclick=event=>{event.preventDefault();focusSettings();};
      stage.insertBefore(skip,stage.firstChild);
    }
    const onScroll=()=>captureStep(env.step?.(),false);
    inspector?.addEventListener("scroll",onScroll,{passive:true});
    root.addEventListener?.("pagehide",save);


    function placePopover(paragraph,button){
      const edge=8, gap=6, box=button.getBoundingClientRect?.(), vw=root.innerWidth||0, vh=root.innerHeight||0;
      if(!box||!vw||!vh)return;
      const zoom=Number(paragraph.currentCSSZoom)>0?Number(paragraph.currentCSSZoom):1;
      const style=paragraph.style;style.inset="auto";style.margin="0";
      const size=paragraph.getBoundingClientRect?.()||{}, width=size.width||paragraph.offsetWidth*zoom||0, height=size.height||paragraph.offsetHeight*zoom||0;
      const left=Math.max(edge,Math.min(box.left,vw-width-edge));
      let top=box.bottom+gap;
      if(top+height>vh-edge)top=box.top-gap-height>=edge?box.top-gap-height:Math.max(edge,vh-height-edge);
      style.left=Math.round(left/zoom)+"px";style.top=Math.round(top/zoom)+"px";
    }

    const openHelp=new Set();
    function replaceOpen(){for(const entry of [...openHelp]){if(entry.paragraph.matches?.(":popover-open"))placePopover(entry.paragraph,entry.button);else openHelp.delete(entry);}}
    root.addEventListener?.("resize",replaceOpen);
    doc.addEventListener?.("scroll",replaceOpen,true);
    for(const paragraph of doc.querySelectorAll("p[data-help]")){
      if(typeof paragraph.togglePopover!=="function")continue;
      const dockOnly=paragraph.hasAttribute("data-help-dock");
      if(!dockOnly)paragraph.setAttribute("popover","auto");
      const button=doc.createElement("button");button.type="button";button.className="section-help-button";
      button.textContent="?";button.setAttribute("aria-label","Help: "+paragraph.dataset.help);
      button.setAttribute("aria-controls",paragraph.id);
      const entry={paragraph,button};
      button.onclick=()=>{paragraph.togglePopover();if(paragraph.matches?.(":popover-open")){placePopover(paragraph,button);openHelp.add(entry);}else openHelp.delete(entry);};

      const named=dockOnly&&paragraph.dataset.helpFor?doc.getElementById(paragraph.dataset.helpFor)?.closest?.(".row"):null;
      const above=named||paragraph.previousElementSibling;
      if(dockOnly&&above&&/\brow\b/.test(above.getAttribute("class")||""))above.appendChild(button);
      else paragraph.parentNode.insertBefore(button,paragraph);
      if(dockOnly){
        const field=paragraph.dataset.helpFor?doc.getElementById(paragraph.dataset.helpFor):null;
        dockHelp.push({paragraph,button,host:named,field,status:paragraph.querySelector("[role=\"status\"]")});
      }
    }
    syncHelp();
    function isField(node){return /^(INPUT|SELECT|TEXTAREA)$/.test(node.tagName);}
    function summaryText(fields,section){
      return fields.map(id=>{
        const input=doc.getElementById(id),display=doc.getElementById(id+"Display")||input;
        if(!input||!display)return "";

        for(let up=input.parentElement;up&&up!==section;up=up.parentElement)if(up.hidden)return "";
        if(input.tagName==="SELECT")return input.options[input.selectedIndex]?.textContent||"";
        if(input.type==="checkbox")return input.checked?"On":"Off";

        if(!isField(display)){const text=(display.textContent||"").trim().split(/\.\s/)[0].replace(/\.$/,"");return text||"";}
        const wrap=display.parentElement,unit=/\bnumber-unit\b/.test(wrap?.getAttribute("class")||"")?wrap.querySelector("span")?.textContent||"":"";
        return display.value?display.value+(unit?" "+unit:""):"Not set";
      }).filter(Boolean).join(" · ");
    }
    function refreshSummaries(){
      for(const {id,node,text,fields} of summaries){
        const value=summaryText(fields,node);
        if(text&&text.textContent!==value)text.textContent=value;
        const slot=slots.get(id);if(slot?.state&&slot.state.textContent!==value){slot.state.textContent=value;slot.treeButton.title=value;}
      }
    }
    doc.addEventListener("input",refreshSummaries);doc.addEventListener("change",refreshSummaries);

    if(root.MutationObserver){
      const watcher=new root.MutationObserver(refreshSummaries);
      for(const {fields} of summaries)for(const id of fields){
        const node=doc.getElementById(id);
        if(node&&!isField(node))watcher.observe(node,{childList:true,characterData:true,subtree:true});
      }
    }
    refreshSummaries();
    return {scope,save,captureStep,restoreStep,move,home,reveal,setLayout,stepChanged,choose,layout:()=>layout,
      refreshSummaries,
      ids:()=>[...records.keys()],node:id=>records.get(id)?.node||null};
  }
  const api={create};
  root.WaamSections=api;
  if(typeof module!=="undefined"&&module.exports)module.exports=api;
})(typeof window!=="undefined"?window:globalThis);
