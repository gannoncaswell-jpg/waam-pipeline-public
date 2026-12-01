(function(root){
  "use strict";
  const NAMES={"ARCSRT.CND":"asf","ARCEND.CND":"aef","WEAV.CND":"wev"};
  const LIMITS={asf:1000,aef:1000,wev:255};
  const PREFIX={asf:"ASF",aef:"AEF",wev:"WEV"};
  const MAX_BYTES=2*1024*1024;
  const POLL_MS=1000,POLL_LIMIT=660;
  const SEND_WORDS={
    pending:"waiting for the cell box",claimed:"the cell box is writing it",
    pending_pendant:"pending pendant load",verified:"verified by a Fetch from cell",
    refused:"refused",failed:"failed",expired:"expired before the cell box took it",withdrawn:"withdrawn"};
  function create(env){
    const get=id=>env.document.getElementById(id);
    const wait=env.wait||(ms=>new Promise(resolve=>setTimeout(resolve,ms)));
    let latest=null,snapshots=[],cell=null,preview=null,loaded=false,busy=false,message="",cellMessage="";
    const available=()=>loaded&&!busy&&!env.guest();
    function time(value){
      const date=new Date(value);
      return Number.isNaN(date.getTime())?String(value):date.toLocaleString();
    }
    function origin(snapshot){
      const source=snapshot?.source||{kind:"usb"};
      if(source.kind==="cell")
        return `fetched from the cell${source.host?` (${source.host})`:""} at ${time(source.fetched_at||snapshot.created_at)}`;
      return `uploaded from USB ${time(snapshot.created_at)} by ${snapshot.uploaded_by}`;
    }
    function sendLine(send){
      if(!send)return "";
      const files=Object.values(send.files||{}).map(item=>item.name).join(", ");
      const entries=Object.entries(send.entries||{}).map(([kind,numbers])=>`${PREFIX[kind]}#${numbers.join(",")}`).join("; ");
      let line=`Last send (${files}: ${entries}) by ${send.by}, ${time(send.created)}: ${SEND_WORDS[send.state]||send.state}.`;
      if(send.detail)line+=" "+send.detail;
      if(send.run_filed?.files?.length)line+=` Filed into run ${send.run_filed.run}.`;
      if(send.run_filed?.errors?.length)line+=` Not filed into run ${send.run_filed.run}: ${send.run_filed.errors.join("; ")}.`;
      return line;
    }
    function cellLine(){
      if(env.guest()||!cell)return "";
      const parts=[];
      const box=cell.box;
      if(!box)parts.push("The cell box has not reported in the last 45 s.");
      else{
        if(!box.supported)parts.push(`The cell box runs agent ${box.agent_version}; controller files need 1.6.0 or later.`);
        if(box.running===true)parts.push("A job is running on the controller; Send to cell waits until it stops.");
      }
      const fetch=cell.fetch;
      if(fetch&&["pending","claimed"].includes(fetch.state))parts.push("A fetch from the cell is waiting for the box.");
      else if(fetch&&fetch.state==="failed")parts.push("The last fetch failed: "+(fetch.detail||"no detail")+".");
      const line=sendLine(cell.send);
      if(line)parts.push(line);
      return parts.join(" ");
    }
    const pendingSend=()=>!!cell?.send&&["pending","claimed","pending_pendant"].includes(cell.send.state);
    function alertText(){
      if(env.guest()||!cell?.send)return "";
      const send=cell.send,parts=[];
      if(send.warning)parts.push("WARNING: "+send.warning+".");
      if(send.state==="pending_pendant"&&send.mismatch)parts.push("MISMATCH: "+send.mismatch);
      if(send.state==="claimed"&&send.withdrawable)
        parts.push("The cell box took this send more than 10 minutes ago and never answered. Withdraw it, then Fetch from cell to see what the controller holds.");
      return parts.join(" ");
    }
    function paint(){
      const guest=env.guest(),blocked=env.blocked?.()||null;
      get("wbCndUploadBtn").disabled=!available()||!!blocked;
      get("wbCndFiles").disabled=!available()||!!blocked;
      get("wbCndLookupBtn").disabled=!available()||!latest;
      get("wbCndFetchBtn").disabled=!available()||!!blocked;
      get("wbCndSendSnapshot").disabled=!available()||!snapshots.length;
      get("wbCndDiffBtn").disabled=!available()||!snapshots.length||!!blocked;
      const ready=available()&&!blocked&&!!preview?.changed&&!preview.protected.length;
      get("wbCndLookedBy").disabled=!ready;
      get("wbCndConfirm").disabled=!ready;
      get("wbCndSendBtn").disabled=!ready||pendingSend();
      const withdrawable=cell?.send?.withdrawable===true;
      get("wbCndWithdrawBtn").hidden=!withdrawable;
      get("wbCndWithdrawBtn").disabled=!available()||!withdrawable||!!blocked;
      get("cndStatus").textContent=guest?(env.signInOff?.()?"Sign-in is not set up on this server.":"Sign in to use controller files."):latest?
        `Latest snapshot ${latest.id}, ${origin(latest)}`+(latest.note?` · ${latest.note}`:"")+".":
        loaded?"No controller files stored yet.":"Open to load the latest snapshot.";
      get("cndCellStatus").textContent=guest?"":[cellLine(),cellMessage].filter(Boolean).join(" ");
      const alert=get("cndCellAlert"),words=alertText();
      alert.textContent=words;alert.hidden=!words;
      get("cndMessage").textContent=guest?"":blocked||message;
    }
    async function json(path,options){
      const response=await env.request(path,options),data=await response.json().catch(()=>null);
      if((response.status===401||response.status===403)&&env.signInOff?.())throw new Error("Sign-in is not set up on this server.");
      if(!response.ok||!data?.ok)throw new Error(data?.error||`Controller file request failed (HTTP ${response.status}).`);
      return data;
    }
    function fillSnapshots(){
      const select=get("wbCndSendSnapshot"),chosen=select.value;
      select.textContent="";
      for(const snapshot of snapshots){
        const option=env.document.createElement("option");
        option.value=snapshot.id;
        option.textContent=`${snapshot.id} · ${snapshot.source?.kind==="cell"?"cell":"USB"}`+(snapshot.note?` · ${snapshot.note}`:"");
        select.appendChild(option);
      }
      select.value=snapshots.some(s=>s.id===chosen)?chosen:(snapshots[0]?.id||"");
    }
    async function refreshCell(){
      try{cell=await json("/api/controller-files/cell");}
      catch(e){cell=null;cellMessage="Cell link unavailable: "+e.message;}
    }
    async function refresh(){
      if(env.guest()){latest=null;loaded=true;paint();return;}
      try{
        const data=await json("/api/controller-files");
        snapshots=data.snapshots;latest=snapshots[0]||null;loaded=true;
        fillSnapshots();
      }catch(e){message="Controller files unavailable: "+e.message;}
      await refreshCell();
      paint();
    }
    function encode(bytes){
      let text="";
      for(let i=0;i<bytes.length;i+=0x8000)text+=String.fromCharCode.apply(null,bytes.subarray(i,i+0x8000));
      return env.btoa(text);
    }
    async function upload(){
      const input=get("wbCndFiles"),chosen=Array.from(input.files||[]);
      input.value="";
      if(!chosen.length||!available())return;
      const blocked=env.blocked?.();
      if(blocked){message=blocked;paint();return;}
      busy=true;message="Uploading controller files…";paint();
      try{
        const files={};
        for(const file of chosen){
          const kind=NAMES[file.name.toUpperCase()];
          if(!kind)throw new Error(`${file.name} is not ARCSRT.CND, ARCEND.CND or WEAV.CND.`);
          if(files[kind])throw new Error(`${file.name} was chosen twice.`);
          if(file.size>MAX_BYTES)throw new Error(`${file.name} is larger than 2 MB.`);
          files[kind]=encode(new Uint8Array(await file.arrayBuffer()));
        }
        const missing=Object.keys(NAMES).filter(name=>!files[NAMES[name]]);
        if(missing.length)throw new Error("Choose all three files together; missing "+missing.join(", ")+".");
        const data=await json("/api/controller-files",{method:"POST",headers:{"Content-Type":"application/json"},
          body:JSON.stringify({files})});
        latest=data.snapshot;
        if(!snapshots.some(s=>s.id===latest.id))snapshots=[latest,...snapshots];
        fillSnapshots();
        message=data.duplicate?"These files match the latest snapshot; nothing new was stored.":
          `Stored snapshot ${data.snapshot.id}.`;
      }catch(e){message=e.message;}
      finally{busy=false;paint();}
    }
    async function fetchFromCell(){
      if(!available()||env.blocked?.())return;
      busy=true;cellMessage="Asking the cell box to fetch ARCSRT, ARCEND and WEAV.CND…";paint();
      try{
        const queued=await json("/api/controller-files/fetch",{method:"POST",headers:{"Content-Type":"application/json"},body:"{}"});
        const id=queued.fetch.id;
        for(let turn=0;;turn++){
          if(turn>=POLL_LIMIT)throw new Error("The fetch is still waiting for the cell box; check its status later.");
          await wait(POLL_MS);
          const data=await json("/api/controller-files/fetch?"+env.query({id}));
          const state=data.fetch.state;
          if(state==="pending"||state==="claimed")continue;
          if(state==="done"){
            cellMessage=data.fetch.duplicate?`Fetched from the cell: identical to snapshot ${data.snapshot.id}.`:
              `Fetched from the cell as snapshot ${data.snapshot.id}.`;
            break;
          }
          if(state==="expired")throw new Error("The fetch expired before the cell box picked it up. Try again.");
          throw new Error("The cell box couldn't fetch the controller files"+(data.fetch.detail?": "+data.fetch.detail:"")+".");
        }
      }catch(e){cellMessage=e.message;}
      finally{busy=false;}
      await refresh();
    }
    function showDiff(view){
      const box=get("cndDiff");
      box.textContent="";
      for(const file of view.files){
        const head=env.document.createElement("p");head.className="help";
        head.textContent=file.changed?`${file.name}: ${file.entries.length} entr${file.entries.length===1?"y":"ies"} change.`:
          `${file.name}: unchanged, not sent.`;
        box.appendChild(head);
        for(const entry of file.entries){
          const row=env.document.createElement("p");row.className="help";
          const fields=entry.fields.map(f=>`${f.label}${f.col?` (${f.block} row ${f.row} col ${f.col})`:` (${f.block} row ${f.row})`}: ${f.old} → ${f.new}`);
          row.textContent=`${PREFIX[file.kind]}#${entry.number} ${entry.change}`+
            (entry.process_old!==entry.process_new?` (process ${entry.process_old} → ${entry.process_new})`:"")+": "+fields.join("; ");
          box.appendChild(row);
        }
      }
      const phrase=get("cndConfirmPhrase");
      if(!view.changed)phrase.textContent="This snapshot matches what the controller holds; nothing to send.";
      else if(view.protected.length)phrase.textContent=`Refused: the diff changes ${view.protected.join(", ")}, which is protected.`;
      else phrase.textContent=`Compared with the Fetch from cell at ${time(view.base.fetched_at)}.`+
        (view.in_use?.length?` ${view.in_use.join(", ")} ${view.in_use.length===1?"is":"are"} called by a job that is queued for the cell or filed in the open run; the confirmation acknowledges that.`:"")+
        ` To send, type: ${view.confirm_phrase}`;
    }
    async function diff(){
      if(!available())return;
      const snapshot=get("wbCndSendSnapshot").value;
      if(!snapshot)return;
      busy=true;preview=null;cellMessage="Comparing with the controller's files…";paint();
      try{
        const data=await json("/api/controller-files/send?"+env.query({snapshot}));
        preview=data.preview;showDiff(preview);cellMessage="";
        get("wbCndConfirm").value="";
      }catch(e){cellMessage=e.message;get("cndDiff").textContent="";get("cndConfirmPhrase").textContent="";}
      finally{busy=false;paint();}
    }
    async function send(){
      if(!available()||!preview?.changed||env.blocked?.())return;
      const looked=get("wbCndLookedBy").value.trim(),typed=get("wbCndConfirm").value.trim();
      if(!looked){cellMessage="Type who checked the changes.";paint();return;}
      if(typed!==preview.confirm_phrase){cellMessage="The confirmation does not match. Type exactly: "+preview.confirm_phrase;paint();return;}
      busy=true;cellMessage="Queuing the send for the cell box…";paint();
      try{
        const request={snapshot:preview.snapshot.id,base:preview.base.snapshot,diff_sha256:preview.diff_sha256,
          looked_by:looked,typed};
        const build=env.buildId?.();
        if(build)request.build_id=build;
        await json("/api/controller-files/send",{method:"POST",headers:{"Content-Type":"application/json"},
          body:JSON.stringify(request)});
        preview=null;get("wbCndConfirm").value="";get("cndDiff").textContent="";get("cndConfirmPhrase").textContent="";
        for(let turn=0;turn<POLL_LIMIT;turn++){
          await refreshCell();paint();
          if(!cell?.send||!["pending","claimed"].includes(cell.send.state))break;
          await wait(POLL_MS);
        }
        cellMessage="";
      }catch(e){cellMessage=e.message;}
      finally{busy=false;}
      await refresh();
    }
    async function withdraw(){
      const id=cell?.send?.id;
      if(!available()||!id)return;
      if(env.confirm&&!env.confirm("Withdraw this send? It stays on the record as withdrawn."))return;
      busy=true;paint();
      try{
        await json("/api/controller-files/send/withdraw",{method:"POST",headers:{"Content-Type":"application/json"},
          body:JSON.stringify({id})});
        cellMessage="Send withdrawn.";
      }catch(e){cellMessage=e.message;}
      finally{busy=false;}
      await refresh();
    }
    function fieldList(box,items,verified){
      box.textContent="";
      if(!items.length){box.textContent="None for this entry.";return;}
      for(const item of items){
        const row=env.document.createElement("p");row.className="help";
        const where=`${item.block} row ${item.row} col ${item.col}`;
        row.textContent=`${item.label}: ${item.value} ${item.unit}`+(verified?" · verified":" · UNVERIFIED")+` (${where})`;
        row.title=item.evidence;
        box.appendChild(row);
      }
    }
    function show(entry){
      fieldList(get("cndVerified"),entry.verified,true);
      fieldList(get("cndUnverified"),entry.unverified,false);
      get("cndRaw").textContent=entry.rows.map(r=>(r.block==="header"?"":`${r.block} ${r.row}`).padEnd(11)+r.text).join("\n");
    }
    async function lookup(){
      if(!available()||!latest)return;
      const kind=get("wbCndKind").value,number=get("wbCndNumber").value.trim(),limit=LIMITS[kind];
      if(!/^[1-9][0-9]{0,3}$/.test(number)||Number(number)>limit){
        message=`Enter the ${kind.toUpperCase()}# as a whole number from 1 to ${limit}.`;paint();return;
      }
      busy=true;message="Looking up…";paint();
      try{
        const data=await json("/api/controller-files/entry?"+env.query({snapshot:latest.id,kind,n:number}));
        show(data.entry);
        message=`${kind.toUpperCase()}#${number} in snapshot ${data.snapshot.id}`+
          (data.entry.process===null?"":` · process slot ${data.entry.process}`)+".";
      }catch(e){message=e.message;}
      finally{busy=false;paint();}
    }
    get("wbCndUploadBtn").onclick=()=>{if(available()&&!env.blocked?.())get("wbCndFiles").click();};
    get("wbCndFiles").onchange=()=>upload();
    get("wbCndLookupBtn").onclick=()=>lookup();
    get("wbCndFetchBtn").onclick=()=>fetchFromCell();
    get("wbCndDiffBtn").onclick=()=>diff();
    get("wbCndSendBtn").onclick=()=>send();
    get("wbCndWithdrawBtn").onclick=()=>withdraw();
    get("wbCndSendSnapshot").onchange=()=>{preview=null;get("cndDiff").textContent="";get("cndConfirmPhrase").textContent="";paint();};
    get("wbCndNumber").addEventListener("keydown",event=>{if(event.key==="Enter")void lookup();});
    get("controllerFilesPanel").addEventListener("toggle",()=>{if(get("controllerFilesPanel").open&&!busy)void refresh();});
    paint();
    return {paint,refresh,lookup,upload,fetchFromCell,diff,send,withdraw};
  }
  root.WaamControllerFiles={create};
})(typeof module==="object"&&module.exports?module.exports:window);
