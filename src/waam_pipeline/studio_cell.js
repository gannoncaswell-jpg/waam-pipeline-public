(function(root){
  "use strict";
  function create(env){
    const get=id=>env.document.getElementById(id);
    const setTimer=env.setTimeout||setTimeout,clearTimer=env.clearTimeout||clearTimeout;
    let status=null,jobs=[],candidate=null,busy=false,message="",messageSource="";
    let sendingName="",lastSendName="",sendPrecheck=false,inlineEntries=[],inlineCounter=0;
    let timer=null,pollDeadline=null,pollExpired=false,generation=0,guestMode=false,denied=false,refreshNeeded=false;
    let fetchRunning=false,fetchPosting=false,fetchSequence=0,fetchChange=null,abandonedFetch=null;
    let freshSequence=0,otherOpen=false;
    const sent=new Set();
    const fetchTimeout={},fetchAccount={},fetchWaited={};

    const signIn=text=>env.signInOff?.()?"Sign-in is not set up on this server.":text;

    const HSES_STALE_S=25,STATUS_WATCH_MS=15000;

    const denial=(data,fallback)=>env.signInOff?.()?signIn(fallback):typeof data?.error==="string"?data.error:fallback;
    const normalized=value=>typeof value==="string"?value.trim().toUpperCase():"";
    const cellText=value=>typeof value==="string"?value:typeof value==="number"?String(value):"";
    const activeJobs=()=>jobs.some(job=>job.state==="pending"||job.state==="claimed");
    function cellStopPolling(){
      if(timer!==null){clearTimer(timer);timer=null;}
      pollDeadline=null;
    }
    function cellClearAccount(){

      generation++;status=null;jobs=[];candidate=null;sent.clear();message="";messageSource="";
      sendingName="";lastSendName="";sendPrecheck=false;
      abandonedFetch=null;if(fetchChange)fetchChange();
      refreshNeeded=false;pollExpired=false;freshSequence++;cellHideFresh();cellStopPolling();
    }
    function cellGuest(){
      const guest=!!env.guest();
      if(guest&&!guestMode){cellClearAccount();denied=false;}
      if(!guest&&guestMode){
        refreshNeeded=true;
        if(sendPrecheck){message="";messageSource="";lastSendName="";sendPrecheck=false;}
      }
      guestMode=guest;return guest;
    }
    function cellExpirePolling(){
      pollExpired=true;cellStopPolling();
      message="Stopped checking after 10 minutes. Reload the page to check again.";messageSource="poll";
    }
    function cellSchedulePoll(){
      if(cellGuest()||pollExpired||pollDeadline===null||timer!==null)return;
      const remaining=pollDeadline-Date.now();
      if(remaining<=0){cellExpirePolling();return;}

      timer=setTimer(cellPollTick,Math.min(env.events?.connected?.()?20000:5000,remaining));
    }
    function cellPollTick(){
      timer=null;
      if(cellGuest()){cellPaint();return;}
      if(pollDeadline===null||pollExpired)return;
      if(Date.now()>=pollDeadline){cellExpirePolling();cellPaint();return;}

      cellSchedulePoll();
      if(!busy)void cellRefresh();
    }
    function cellStartPolling(fresh=false){
      if(fresh){cellStopPolling();pollExpired=false;}
      if(pollExpired)return;
      if(pollDeadline===null)pollDeadline=Date.now()+600000;
      cellSchedulePoll();
    }
    function cellReconcilePolling(){
      if(activeJobs())cellStartPolling();else cellStopPolling();
    }
    function cellTime(value){
      const text=cellText(value);
      if(!text)return "";
      const date=new Date(text);return Number.isNaN(date.getTime())?text:date.toLocaleString();
    }
    function cellHideFresh(){
      for(const line of env.document.querySelectorAll("[data-var-range]")){
        line.textContent="";line.hidden=true;
      }
    }
    function cellFreshTime(value){
      const text=cellText(value);
      if(!text)return null;
      const date=new Date(text);
      if(Number.isNaN(date.getTime()))return null;
      const now=new Date(),time=date.toLocaleTimeString([], {hour:"numeric",minute:"2-digit"});
      const today=date.getFullYear()===now.getFullYear()&&date.getMonth()===now.getMonth()&&date.getDate()===now.getDate();
      return {date,text:today?time:date.toLocaleDateString([], {month:"short",day:"numeric"})+", "+time};
    }
    function cellFreshText(entry){
      if(!entry||typeof entry!=="object"||Array.isArray(entry))return "";
      if(entry.pendant===true){
        if(entry.changed!==true&&entry.changed!==false)return "";
        const seen=cellFreshTime(entry.changed?entry.seen_at:(entry.imported_at||entry.seen_at));
        if(!seen)return "";
        return entry.changed?`New: recorded at the pendant, seen at ${seen.text}`:`Nothing new since ${seen.text}`;
      }

      const lacking=entry.unavailable&&typeof entry.unavailable==="object"?entry.unavailable:null;
      if(lacking){
        const when=cellFreshTime(lacking.at);
        return `Not read at the end of ${cellText(lacking.job).slice(0,32)||"the last run"}${when?" ("+when.text+")":""}: `+
          `${cellText(lacking.reason).slice(0,200)||"the controller refused it"}. Fetch or import it before relying on it.`;
      }
      const written=entry.written&&typeof entry.written==="object"&&!Array.isArray(entry.written)?entry.written:null;
      const importedValue=cellText(entry.imported_at),imported=importedValue?cellFreshTime(importedValue):null;
      if(importedValue&&!imported)return "";
      const writtenAt=written?cellFreshTime(written.at):null;
      if(written&&!writtenAt)return "";
      if(written&&(!imported||writtenAt.date.getTime()>imported.date.getTime()))
        return `New: written by ${cellText(written.job).slice(0,32)} at ${writtenAt.text}`;
      if(imported)return `Nothing new since ${imported.text}`;
      if(writtenAt)return `Nothing new since ${writtenAt.text}`;
      return "";
    }
    function cellPaintFresh(ranges){
      for(const line of env.document.querySelectorAll("[data-var-range]")){
        const text=cellFreshText(ranges[line.getAttribute("data-var-range")]);
        line.textContent=text;line.hidden=!text;
      }
    }
    async function cellFresh(){
      const token=++freshSequence,turn=generation;
      if(cellGuest()||denied||(typeof env.signedIn==="function"&&env.signedIn()!==true)){
        cellHideFresh();return false;
      }
      try{
        const {response,data}=await cellFetchRaw("/api/cell/var-fresh",{method:"GET"});
        if(token!==freshSequence||turn!==generation||cellGuest()||denied)return false;
        if(response?.ok!==true||data?.ok!==true||!data.ranges||typeof data.ranges!=="object"||Array.isArray(data.ranges)){
          cellHideFresh();return false;
        }
        cellPaintFresh(data.ranges);return true;
      }catch(_){
        if(token===freshSequence&&turn===generation)cellHideFresh();
        return false;
      }
    }

    function cellClock(value){
      const date=new Date(cellText(value));
      if(!cellText(value)||Number.isNaN(date.getTime()))return "";
      return date.toDateString()===new Date(Date.now()).toDateString()?date.toLocaleTimeString():date.toLocaleString();
    }
    function cellStatusText(){
      if(!status)return messageSource==="status"?"Cell link status unavailable.":"Checking the cell link…";
      if(status.configured!==true)return "Cell link not set up on this server.";
      const box=status.box||{};
      if(box.online!==true){
        const seen=cellTime(box.last_seen);
        return "Cell box offline"+(seen?", last seen "+seen:"")+".";
      }
      const link=box.controller?.link;


      const answered=cellClock(box.controller?.listed_at),answeredNote=answered?` (last answered ${answered})`:"";



      const hses=box.controller?.hses;
      const hsesAge=hses&&typeof hses.age_s==="number"?hses.age_s+(typeof box.last_seen_age_s==="number"?box.last_seen_age_s:0):null;

      const fresh=hsesAge!==null&&hsesAge<=HSES_STALE_S;
      const answering=fresh?hses.connected===true:null;
      const mode=answering&&typeof hses.play==="boolean"?(hses.play?", play mode":", teach mode"):"";
      const controller=box.controller;
      const tail=(controller&&Array.isArray(controller.job_names)?` · ${controller.job_names.length} jobs on it`:"")+
        (controller?.ftp_any_password===true?" · its FTP takes any password, so the LAN3 cable is the only barrier":"");
      if(link?.state==="no_login")return cellControllerStuck(link);
      if(link?.state==="off")return answering?"The controller answers, but its file link is down"+answeredNote+".":
        "Can't reach the controller"+answeredNote+". Is it on?";
      if(box.hardened?.ftp_password_changed!==true||box.hardened?.acl_confirmed!==true)
        return "Cell box online, uploads paused until it is secured.";
      if(!controller||controller.ftp_reachable!==true)return answering?"Cell box online · controller answering"+mode+
        ", file link not reachable"+answeredNote:"Cell box online · controller not reachable"+answeredNote;


      if(answering===false)return "Cell box online · controller not answering its status reads"+answeredNote+tail;
      return "Cell box online · controller reachable"+(answering?mode:answeredNote)+tail;
    }
    function cellBoxReady(){
      return status?.configured===true&&status.box?.online===true&&
        status.box?.hardened?.ftp_password_changed===true&&status.box?.hardened?.acl_confirmed===true;
    }

    const emitHeld=item=>item?.emit?env.emitBlocked?.()||"":"";
    function cellCndWarning(){
      return typeof status?.controller_files_warning==="string"&&status.controller_files_warning?
        status.controller_files_warning:"";
    }
    function cellEnabled(item=candidate){
      if(cellGuest()||denied||busy||!item||!cellBoxReady()||emitHeld(item)||cellCndWarning())return false;
      return !sent.has(item.name)&&!jobs.some(job=>normalized(job.name)===item.name);
    }
    function cellSendReason(item=candidate){
      if(cellGuest()||denied)return signIn("Sign in to send jobs to the cell.");
      if(busy)return "Wait for the cell link request to finish.";
      if(!item)return "Export a job first, then send it.";
      if(emitHeld(item))return emitHeld(item);
      if(!cellBoxReady())return cellStatusText();
      if(cellCndWarning())return cellCndWarning()+".";
      if(sent.has(item.name)||jobs.some(job=>normalized(job.name)===item.name))
        return `${item.name}.JBI is already queued for the cell box.`;
      return "The job cannot be sent to the cell right now.";
    }
    function cellDetail(job){
      const name=cellText(job.name),result=job.result||{};
      const extra=typeof result.detail==="string"?result.detail:"";
      let text;
      switch(job.state){
        case "pending":text=status?.box?.online===true&&status.box.controller?.ftp_reachable!==true?
          "Waiting for a controller connection. The upload will start when it reconnects.":
          "Waiting for the cell box to pick it up.";break;
        case "claimed":text="The cell box is uploading it.";break;
        case "uploaded":
          text=`On the controller as ${name}.JBI. Check it at the pendant as you would a USB load.`;
          break;
        case "refused":text="Refused by the cell box.";break;
        case "failed":

          if(extra.startsWith("failed after STOR completed:")||
            extra.startsWith("failed verification; STOR completed;")){
            text=result.listed_after===true?
              `On the controller as ${name}.JBI. Verification is incomplete. Check the job at the pendant before running it.`:
              "File transfer completed, but verification is unconfirmed. Check the job at the pendant before running it or uploading again.";
          }else if(extra.startsWith("failed before STOR completed: TimeoutError:")){
            text="Delivery is unconfirmed. The file may already be on the controller. Check the pendant before another upload.";
          }else text="Upload failed.";
          break;
        case "cancelled":text="Cancelled.";break;
        default:text="Unknown status"+(cellText(job.state)?": "+cellText(job.state):"")+".";
      }
      if((job.state==="uploaded"||job.state==="failed")&&result.readback_identical===false)
        text+=job.qualified_readback===true?
          " Controller formatting verified. Original and controller copies are preserved separately.":
          " The controller's copy differs from Fred's (it may have re-saved it); check the job at the pendant. This job-file comparison does not block importing VAR.DAT.";
      return text+(extra?" "+extra:"");
    }
    function cellJobItem(job){
      const item=env.document.createElement("li"),text=env.document.createElement("span");
      text.textContent=`${cellText(job.name)}.JBI — ${cellDetail(job)}`+(job.state==="pending"?" ":"");
      item.appendChild(text);
      if(job.state==="pending"&&typeof job.id==="string"&&job.id){
        const button=env.document.createElement("button");
        button.type="button";button.textContent="Cancel";button.disabled=busy;
        button.onclick=()=>cellCancel(job.id);item.appendChild(button);
      }
      return item;
    }
    function cellRenderJobs(guest){
      const list=get("cellJobs");list.replaceChildren();
      if(guest)return;



      const build=env.buildId?.()||null,split=!!build&&jobs.every(job=>Object.hasOwn(job,"build"));
      const own=split?jobs.filter(job=>job.build===build):jobs,other=split?jobs.filter(job=>job.build!==build):[];
      for(const job of own.slice(0,8))list.appendChild(cellJobItem(job));
      if(split&&!own.length&&jobs.length){
        const none=env.document.createElement("li");none.textContent="Nothing sent from this build yet.";list.appendChild(none);
      }
      if(!other.length)return;
      const item=env.document.createElement("li"),fold=env.document.createElement("details");
      const summary=env.document.createElement("summary"),inner=env.document.createElement("ul");
      summary.textContent=`${other.length} ${other.length===1?"job":"jobs"} from other builds or unsaved work`;
      fold.open=otherOpen;fold.ontoggle=()=>{otherOpen=fold.open;};
      fold.appendChild(summary);
      for(const job of other.slice(0,8))inner.appendChild(cellJobItem(job));
      fold.appendChild(inner);item.appendChild(fold);list.appendChild(item);
    }
    function cellPaintInline(entry,guest){
      const {item,button,note}=entry;
      button.disabled=guest||!cellEnabled(item);
      const queued=sent.has(item.name),job=jobs.find(row=>normalized(row.name)===item.name);
      let text="";
      if(guest)text=signIn("Sign in to send jobs to the cell.");
      else if(busy&&sendingName===item.name)text=`Sending ${item.name}.JBI to the cell box…`;
      else if(queued||job)text=[queued?`Queued ${item.name}.JBI for the cell box.`:"",job?cellDetail(job):""].filter(Boolean).join(" ");
      else if(lastSendName===item.name&&messageSource==="send")text=message;
      else if(emitHeld(item))text=emitHeld(item);
      else if(!cellBoxReady())text=cellStatusText();
      if(note.textContent!==text)note.textContent=text;
    }
    function cellPaint(){
      const guest=cellGuest()||denied;
      get("cellStatus").textContent=guest?signIn("Sign in to send jobs to the cell."):cellStatusText();
      const banner=get("cellCndWarning"),warning=guest?"":cellCndWarning();
      if(banner){banner.textContent=warning?"WARNING: "+warning+". Job sends are paused until a Fetch from cell matches.":"";banner.hidden=!warning;}
      get("wbCellSendBtn").disabled=guest||!cellEnabled();

      get("wbCellSendBtn").textContent=!guest&&candidate?`Send ${candidate.name}.JBI to cell`:"Send to cell";
      inlineEntries=inlineEntries.filter(entry=>entry.wrapper.isConnected!==false);
      for(const entry of inlineEntries)cellPaintInline(entry,guest);
      cellRenderJobs(guest);get("cellMessage").textContent=guestMode?"":message;
      if(!guestMode&&!busy&&refreshNeeded){refreshNeeded=false;void cellRefresh();}
    }
    function cellExported(run,name,options={}){
      try{
        if(cellGuest()||denied){cellPaint();return;}
        const filed=typeof run==="string"?run.trim():"",job=normalized(name);
        candidate=filed&&filed!=="failed"&&filed!=="none"&&job?{run:filed,name:job,emit:options?.emit===true}:null;
        cellPaint();



        if(candidate&&!busy&&!cellBoxReady())void cellRefresh();
      }catch(_){candidate=null;}
    }
    function cellSendButton(run,name,options={}){
      let entry=null;
      try{
        if(cellGuest()||denied)return null;
        const filed=typeof run==="string"?run.trim():"",job=normalized(name);
        if(!filed||filed==="failed"||filed==="none"||!job)return null;
        const wrapper=env.document.createElement("div"),button=env.document.createElement("button");
        const note=env.document.createElement("p"),noteId=`cellSendNote-${++inlineCounter}`;
        wrapper.setAttribute("class","cell-send-inline");
        button.type="button";button.textContent=`Send ${job}.JBI to cell`;
        note.setAttribute("class","help");note.setAttribute("role","status");
        note.setAttribute("aria-live","polite");note.setAttribute("id",noteId);
        button.setAttribute("aria-describedby",noteId);
        entry={item:{run:filed,name:job,emit:options?.emit===true},wrapper,button,note};
        button.onclick=()=>cellSend(entry.item);
        wrapper.appendChild(button);wrapper.appendChild(note);
        inlineEntries.push(entry);cellPaintInline(entry,false);return wrapper;
      }catch(_){
        if(entry)inlineEntries=inlineEntries.filter(item=>item!==entry);
        return null;
      }
    }
    async function cellRequest(path,options,source,accept,fetchContext=null){
      if(cellGuest()){cellPaint();return false;}
      if(busy)return false;
      if(source==="status")refreshNeeded=false;
      busy=true;const turn=generation;
      try{
        cellPaint();
        const request=cellFetchRaw(path,options);
        const {response,data}=await (fetchContext?cellFetchBounded(fetchContext,request):request);
        if(cellGuest()||turn!==generation)return false;
        if(response.status===403){
          cellClearAccount();denied=true;
          if(source!=="status"){
            message=denial(data,"Sign in to use the cell link.");messageSource=source;
          }
          return false;
        }
        if(!response.ok||data?.ok!==true){
          if(source==="status")status=null;
          const fallback=source==="status"?"Cell status unavailable":source==="send"?"Send refused":"Cancel refused";
          message=typeof data?.error==="string"?data.error:`${fallback} (HTTP ${response.status}).`;
          messageSource=source;return false;
        }
        accept(data);return true;
      }catch(error){
        if(fetchContext&&(error===fetchTimeout||error===fetchAccount))throw error;
        if(!cellGuest()&&turn===generation){
          if(source==="status")status=null;
          const fallback=source==="status"?"Cell status unavailable":source==="send"?"Send failed":"Cancel failed";
          message=fallback+": "+(cellText(error?.message)||cellText(error)||"Unexpected response.");
          messageSource=source;
        }
        return false;
      }finally{busy=false;cellPaint();}
    }
    async function cellRefresh(fetchContext=null){
      const refreshFresh=!cellGuest()&&!busy;
      const refreshed=await cellRequest("/api/cell/status",{},"status",data=>{
        status=data;denied=false;
        jobs=Array.isArray(data.jobs)?data.jobs.filter(job=>job&&typeof job==="object"&&!Array.isArray(job)):[];
        if(messageSource==="status"){message="";messageSource="";}
        if(sendPrecheck&&candidate&&cellBoxReady()&&!sent.has(candidate.name)&&!jobs.some(job=>normalized(job.name)===candidate.name)){
          message="";messageSource="";lastSendName="";sendPrecheck=false;
        }
        cellReconcilePolling();
      },fetchContext);
      if(refreshFresh)void cellFresh();
      return refreshed;
    }
    async function cellSend(target=candidate){
      cellPaint();
      if(!cellEnabled(target)){
        const reason=cellSendReason(target);
        message=reason;messageSource="send";lastSendName=target?.name||"";
        sendPrecheck=true;
        cellPaint();env.outcome?.(reason,"error");return;
      }
      const item={...target},turn=generation;
      sendingName=item.name;lastSendName=item.name;sendPrecheck=false;
      env.outcome?.(`Sending ${item.name}.JBI to the cell box…`,"info");
      let success=false;
      try{
        success=await cellRequest("/api/cell/send",{method:"POST",headers:{"Content-Type":"application/json"},
          body:JSON.stringify({run:item.run,name:item.name})},"send",()=>{
          sent.add(item.name);message=`Queued ${item.name}.JBI for the cell box.`;messageSource="send";
          cellStartPolling(true);
        });
      }finally{
        if(sendingName===item.name)sendingName="";
        cellPaint();
      }
      env.outcome?.(message||(success?`Queued ${item.name}.JBI for the cell box.`:signIn("Sign in to send jobs to the cell.")),success?"info":"error");
      if(success&&!cellGuest()&&turn===generation)await cellRefresh();
    }
    async function cellCancel(id){
      cellPaint();
      if(cellGuest()||denied||busy||typeof id!=="string"||!jobs.some(job=>job.id===id&&job.state==="pending"))return;
      const turn=generation;
      const success=await cellRequest("/api/cell/cancel",{method:"POST",headers:{"Content-Type":"application/json"},
        body:JSON.stringify({id})},"cancel",()=>{
        message="";messageSource="";
      });
      if(success&&!cellGuest()&&turn===generation)await cellRefresh();
    }
    function cellFetchCheck(context){
      if(cellGuest()||context.turn!==generation||context.token!==fetchSequence)throw fetchAccount;
      if(Date.now()>=context.deadline)throw fetchTimeout;
    }
    async function cellFetchDelay(context,delay){
      cellFetchCheck(context);
      const remaining=context.deadline-Date.now();
      if(remaining<=0)throw fetchTimeout;
      let delayTimer=null;
      const waited=new Promise(resolve=>{
        delayTimer=setTimer(()=>{delayTimer=null;resolve(fetchWaited);},Math.min(delay,remaining));
      });
      let result;
      try{result=await Promise.race([waited,context.changed]);}
      finally{if(delayTimer!==null)clearTimer(delayTimer);}
      if(result===fetchAccount)throw fetchAccount;
      cellFetchCheck(context);
      if(Date.now()>=context.deadline)throw fetchTimeout;
    }
    async function cellFetchBounded(context,promise){
      cellFetchCheck(context);
      const remaining=context.deadline-Date.now();
      if(remaining<=0)throw fetchTimeout;
      let deadlineTimer=null;
      const deadline=new Promise(resolve=>{
        deadlineTimer=setTimer(()=>{deadlineTimer=null;resolve(fetchTimeout);},remaining);
      });
      const operation=Promise.resolve(promise).then(
        value=>({value}),error=>({error,failed:true}));
      let result;
      try{result=await Promise.race([operation,context.changed,deadline]);}
      finally{if(deadlineTimer!==null)clearTimer(deadlineTimer);}
      if(result===fetchTimeout)throw fetchTimeout;
      if(result===fetchAccount)throw fetchAccount;
      if(result.failed)throw result.error;
      cellFetchCheck(context);
      if(Date.now()>=context.deadline)throw fetchTimeout;
      return result.value;
    }
    async function cellFetchRaw(path,options){
      const response=await env.request(path,{...options,cache:"no-store"});
      let data=null;
      try{data=await response?.json();}catch(_){}
      return {response,data};
    }
    function cellFetchRefusal(result){
      return new Error(typeof result.data?.error==="string"?result.data.error:
        `The cell box fetch was refused (HTTP ${result.response?.status}).`);
    }
    function cellFetchDenied(result){
      if(result.response?.status!==403)return;
      const text=denial(result.data,"Sign in to use the cell link.");
      cellClearAccount();denied=true;message=text;messageSource="fetch";cellPaint();
      throw new Error(text);
    }
    function cellFetchAccepted(result){
      return result.response?.ok===true&&result.data?.ok===true;
    }
    function cellFetchOnline(){
      return status?.configured===true&&status.box?.online===true&&status.box?.controller?.ftp_reachable===true;
    }
    function cellControllerStuck(link){
      const detail=typeof link?.detail==="string"?link.detail:"";

      const pattern=/^The controller\x27s file link is stuck: it answers but won\x27t log in \(since \d{1,2}:\d{2} (?:AM|PM)\)\. If no other computer is using the controller\x27s FTP, turn the controller off and on\.$/;
      if(pattern.test(detail))return detail;
      const match=typeof link?.since==="string"?link.since.match(/T(\d{2}):(\d{2})/):null;
      let clockText="an unknown time";
      if(match){
        const value=Number(match[1]);
        clockText=`${value%12||12}:${match[2]} ${value<12?"AM":"PM"}`;
      }
      return "The controller's file link is stuck: it answers but won't log in (since "+clockText+
        "). If no other computer is using the controller's FTP, turn the controller off and on.";
    }
    async function cellFetchPrecheck(context){
      if(!cellFetchOnline()){
        if(busy){while(busy)await cellFetchDelay(context,50);}
        else await cellRefresh(context);
        cellFetchCheck(context);
      }
      if(status===null)throw new Error("Could not check the cell box. Try again.");
      if(status.configured!==true)throw new Error("The cell link is not set up on this server.");
      const box=status.box||{};
      if(box.online!==true){
        const seen=cellTime(box.last_seen);
        throw new Error("The cell box is offline"+(seen?", last seen "+seen:"")+
          ". Use a USB stick, or switch the box on and try again.");
      }
      const link=box.controller?.link;
      if(link?.state==="no_login")throw new Error(cellControllerStuck(link));
      if(link?.state==="off")throw new Error("Can't reach the controller. Is it on?");
      if(box.controller?.ftp_reachable!==true)
        throw new Error("The cell box can't reach the controller. Is the controller on?");
    }
    async function cellFetchRemembered(context,name){
      cellFetchCheck(context);
      const remembered=abandonedFetch;
      if(!remembered)return null;
      context.id=remembered.id;
      let result;
      try{
        result=await cellFetchBounded(context,cellFetchRaw(
          "/api/cell/fetch?id="+encodeURIComponent(remembered.id),{method:"GET"}));
      }catch(error){
        if(error===fetchTimeout||error===fetchAccount)throw error;
        abandonedFetch=null;context.id=null;return null;
      }
      cellFetchDenied(result);
      if(!cellFetchAccepted(result)){
        abandonedFetch=null;context.id=null;return null;
      }
      const item=result.data.fetch;
      if(item?.state==="pending"&&item.id===remembered.id&&item.file===name){
        abandonedFetch=null;return remembered.id;
      }
      abandonedFetch=null;context.id=null;return null;
    }
    async function cellFetchPost(context,name){
      cellFetchCheck(context);
      let result;
      try{
        result=await cellFetchBounded(context,cellFetchPosting(context,name));
      }catch(error){
        if(error===fetchTimeout||error===fetchAccount)throw error;
        const text=cellText(error?.message)||cellText(error)||"Unexpected response.";
        throw new Error("Could not reach Fred to fetch from the cell: "+text);
      }
      cellFetchDenied(result);
      if(!cellFetchAccepted(result))throw cellFetchRefusal(result);
      const item=result.data.fetch,id=item?.id;
      if(typeof id!=="string"||!id||item.file!==name)
        throw new Error("Unexpected reply from Fred.");
      context.id=id;return id;
    }
    async function cellFetchPosting(context,name){
      fetchPosting=true;
      try{
        const result=await cellFetchRaw("/api/cell/fetch",{
          method:"POST",headers:{"Content-Type":"application/json"},
          body:JSON.stringify(context.hsesOnly?{file:name,hses_only:true,touch_count:context.touchCount}:{file:name})});
        const item=result.data?.fetch;
        if(cellFetchAccepted(result)&&typeof item?.id==="string"&&item.id&&item.file===name){
          context.id=item.id;
          if(context.timedOut&&context.turn===generation&&!cellGuest())
            abandonedFetch={id:item.id,file:name};
        }
        return result;
      }finally{fetchPosting=false;}
    }
    async function cellFetchPoll(context,id,name){
      const path="/api/cell/fetch?id="+encodeURIComponent(id);
      for(;;){
        await cellFetchDelay(context,1000);
        let result;
        try{result=await cellFetchBounded(context,cellFetchRaw(path,{method:"GET"}));}
        catch(error){
          if(error===fetchTimeout||error===fetchAccount)throw error;
          continue;
        }
        cellFetchDenied(result);
        if(!cellFetchAccepted(result))throw cellFetchRefusal(result);
        const item=result.data.fetch;
        switch(item?.state){
          case "pending":case "claimed":break;
          case "done":
            if(item.id!==id||item.file!==name)
              throw new Error("Unexpected reply from Fred.");
            if(item.source===undefined||item.source==="ftp"){
              if(typeof item.text!=="string")throw new Error("Unexpected reply from Fred.");
              return {text:item.text,source:"ftp",how:"Read from VAR.DAT (FTP)"};
            }
            if(item.source==="hses"&&item.vars&&typeof item.vars==="object"&&!Array.isArray(item.vars)&&
              typeof item.elapsed_ms==="number"&&Number.isFinite(item.elapsed_ms)&&item.elapsed_ms>=0){
              let text;
              try{text=JSON.stringify(item.vars);}catch(_){throw new Error("Unexpected reply from Fred.");}
              if(typeof text!=="string")throw new Error("Unexpected reply from Fred.");
              return {text,source:"hses",how:`Read directly from the controller (${(item.elapsed_ms/1000).toFixed(2)} s)`};
            }
            throw new Error("Unexpected reply from Fred.");
          case "failed":
            if(cellText(item.detail).startsWith("The controller's file link is stuck:")||
               item.detail==="Can't reach the controller. Is it on?")throw new Error(item.detail);
            throw new Error("The cell box couldn't fetch "+name+
              (cellText(item.detail).trim()?": "+cellText(item.detail).trim():"")+".");
          case "expired":
            throw new Error("The fetch request expired before the cell box picked it up. Try again.");
          default:throw new Error("Unexpected reply from Fred.");
        }
      }
    }
    async function cellFetchRun(name,options){
      if(cellGuest()||denied){cellPaint();throw new Error(signIn("Sign in to fetch files from the cell."));}
      if(fetchRunning||fetchPosting)throw new Error("A fetch from the cell is already running. Wait for it to finish.");
      if(name!=="VAR.DAT")throw new Error("Only VAR.DAT can be fetched from the cell.");
      fetchRunning=true;
      const token=++fetchSequence,turn=generation,deadline=Date.now()+90000;
      let changeFetch;
      const changed=new Promise(resolve=>{changeFetch=()=>resolve(fetchAccount);});
      const context={token,turn,deadline,changed,id:null,hsesOnly:options?.hsesOnly===true,touchCount:options?.touchCount};fetchChange=changeFetch;
      try{
        await cellFetchPrecheck(context);

        const remembered=context.hsesOnly?null:await cellFetchRemembered(context,name);
        const id=remembered||await cellFetchPost(context,name);
        const result=await cellFetchPoll(context,id,name);
        if(context.hsesOnly&&result.source!=="hses")throw new Error("The touches did not come over HSES.");
        cellFetchCheck(context);return result;
      }catch(error){
        if(error===fetchTimeout){
          if(!cellGuest()&&context.turn===generation){
            context.timedOut=true;
            if(context.id)abandonedFetch={id:context.id,file:name};
          }
          throw new Error("The cell box didn't fetch it in time. Is the controller on?");
        }
        if(error===fetchAccount)throw new Error("The account changed while fetching. Fetch again.");
        throw error;
      }finally{
        if(token===fetchSequence){fetchRunning=false;if(fetchChange===changeFetch)fetchChange=null;}
      }
    }

    function cellFetchFile(name,options){return cellFetchRun(name,options);}




    let watchTimer=null;
    function cellWatchStatus(){
      if(watchTimer!==null||typeof env.watching!=="function")return;
      watchTimer=setTimer(function statusWatch(){
        watchTimer=null;
        if(!cellGuest()&&!busy&&timer===null&&env.watching())void cellRefresh();
        cellWatchStatus();
      },STATUS_WATCH_MS);
    }


    const cellPushed=()=>{if(pollDeadline!==null&&!pollExpired&&!busy&&!cellGuest())void cellRefresh();};
    env.events?.on?.("cell-status",cellPushed);
    env.events?.on?.("connection",cellPushed);
    get("wbCellSendBtn").onclick=()=>cellSend();cellPaint();void cellRefresh();cellWatchStatus();

    return {paint:cellPaint,refresh:()=>cellRefresh(),fresh:()=>cellFresh(),exported:cellExported,
      send:()=>cellSend(),sendButton:cellSendButton,cancel:cellCancel,fetchFile:cellFetchFile};
  }
  root.WaamCell={create};
})(typeof module==="object"&&module.exports?module.exports:window);
