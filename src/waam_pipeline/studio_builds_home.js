(function(root){
  'use strict';
  const STEPS=['setup','prepare','place','review','export'];
  const LABELS={setup:'Setup',prepare:'Part',place:'Place',review:'Review',export:'Program'};
  const STORE='fredBuildHome:v1';
  const clip=value=>String(value==null?'':value).slice(0,160);
  function stamp(text){
    const match=/^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2})/.exec(String(text||''));
    return match?match[1]+' '+match[2]:clip(text);
  }
  function chipFor(data){
    if(data.status==='archived')return 'Archived';
    if(data.status==='closed')return 'Closed';
    if(data.accepted_input_revision)return 'Checked';
    return data.draft?'Draft':'Saved';
  }
  function create(env){
    const doc=env.document,get=id=>doc.getElementById(id);
    let retrying=false,setups=new Map(),setupsAsked=false,started=false,applied=false,note=String(env.notice?.()||'');
    let runCounts=null,runsAt=-Infinity,runsBusy=false;

    const RUN_COUNTS_MS=5000,clock=()=>typeof env.now==='function'?env.now():Date.now();
    const store=()=>{try{return typeof env.storage==='function'?env.storage():env.storage;}catch(_){return null;}};

    function key(){
      const who=env.builds.state().identity;
      return who?STORE+':'+JSON.stringify([who.owner,who.workspace]):null;
    }
    function steps(){
      try{
        const name=key(),value=name?JSON.parse(store()?.getItem(name)||'{}'):{};
        return value&&typeof value==='object'&&!Array.isArray(value)?value:{};
      }catch(_){return {};}
    }
    const fresh=new Map(),sent=new Map();


    function served(id){
      const open=env.builds.state().current?.record.id===id?env.view?.():null;
      const row=env.builds.state().rows.find(item=>item.record.id===id);
      const step=sent.get(id)||open?.last_step||row?.view?.last_step;
      return STEPS.includes(step)?step:null;
    }
    function local(id){const step=steps()[id];return STEPS.includes(step)?step:null;}
    function lastStep(id){return fresh.get(id)||served(id)||local(id);}

    let timer=null,wanted=null;
    function touch(id,step){
      if(!env.touch||id!==env.builds.state().current?.record.id)return;
      if(served(id)===step){clearTimeout(timer);wanted=null;return;}
      wanted={id,step};clearTimeout(timer);timer=setTimeout(flush,800);
    }
    async function flush(){
      const job=wanted;wanted=null;if(!job||job.id!==env.builds.state().current?.record.id)return;
      try{if(await env.touch(job.id,job.step))sent.set(job.id,job.step);}catch(_){                                            }
    }
    const win=env.window||root;
    if(win.addEventListener)win.addEventListener('pagehide',()=>{clearTimeout(timer);flush();});

    function remember(id,step){
      if(!id||!STEPS.includes(step))return;
      if(id===openId())fresh.set(id,step);
      touch(id,step);
      if(!key())return;
      try{
        const all=steps();delete all[id];all[id]=step;
        const keys=Object.keys(all);for(const old of keys.slice(0,Math.max(0,keys.length-200)))delete all[old];
        store()?.setItem(key(),JSON.stringify(all));
      }catch(_){                                                            }
    }
    const openId=()=>env.builds.state().current?.record.id||null;
    function setOpen(open){
      doc.body.dataset.buildsHome=open?'open':'closed';
      const back=get('buildsHomeOpen');if(back)back.setAttribute('aria-expanded',String(open));
    }
    async function loadSetups(){
      if(setupsAsked||!env.request)return;
      setupsAsked=true;
      try{
        const response=await env.request('/api/setups'),result=await response.json();
        if(response.ok&&result.ok){setups=new Map(result.records.map(row=>[row.record.id,row.record]));render();}
      }catch(_){                                                    }
    }

    async function loadRunCounts(){
      if(runsBusy||!env.request||clock()-runsAt<RUN_COUNTS_MS)return;
      runsBusy=true;runsAt=clock();
      try{
        const response=await env.request('/api/run-logs/build-runs'),result=await response.json();
        if(response.ok&&result.ok&&result.counts&&typeof result.counts==='object'){
          const changed=JSON.stringify(result.counts)!==JSON.stringify(runCounts);
          runCounts=result.counts;runsBusy=false;if(changed)render();
        }
      }catch(_){                                                         }
      finally{runsBusy=false;}
    }
    function make(tag,className,text){
      const node=doc.createElement(tag);if(className)node.className=className;if(text!==undefined)node.textContent=text;return node;
    }
    function card(row){
      const data=row.record.data,id=row.record.id,node=make('article','build-card');node.setAttribute('data-build-id',id);
      const head=make('div','build-card-head');head.appendChild(make('h3','',clip(data.name)));
      head.appendChild(make('span','chip build-chip',chipFor(data)));node.appendChild(head);
      const meta=['Updated '+stamp(row.record.updated_at)],step=lastStep(id);
      if(step)meta.push('Last step: '+LABELS[step]);
      node.appendChild(make('p','build-meta',meta.join(' · ')));
      const pin=data.setup_ref;
      if(pin){
        const setup=setups.get(pin.id);
        node.appendChild(make('p','build-meta','Setup: '+(setup?clip(setup.data.name)+' · '+stamp(setup.updated_at).slice(0,10):'pinned, revision '+pin.revision)));
      }else node.appendChild(make('p','build-meta','No Setup pinned yet'));
      if(runCounts){
        const count=Number(runCounts[id])||0;
        if(count){
          const link=make('a','build-runs','Runs: '+count+' \u203a');link.href='/run-logs/runs?build_id='+encodeURIComponent(id);
          link.setAttribute('aria-label',count+(count===1?' run':' runs')+' of '+clip(data.name)+' in Run logs');
          link.target='_blank';link.rel='noopener';node.appendChild(link);
        }else node.appendChild(make('p','build-meta','No runs yet'));
      }
      const label=data.status==='draft'?'Resume':'View / copy settings';
      const button=make('button','primary',label);button.type='button';
      button.setAttribute('aria-label',label+' '+clip(data.name));
      button.onclick=()=>resume(id);node.appendChild(button);
      return node;
    }
    function render(){
      const holder=get('buildsHomeCards');if(!holder)return;
      const state=env.builds.state(),ok=state.access==='ok';
      if(ok){
        loadSetups();loadRunCounts();
        const id=state.current?.record.id;
        if(id&&!applied){applied=true;const step=lastStep(id);if(step)env.openStep?.(step);}

        if(!state.listed&&state.listError&&!state.busy&&state.ready&&!retrying){
          retrying=true;Promise.resolve(env.builds.refresh()).finally(()=>{retrying=false;});
        }
      }
      for(const node of [...holder.querySelectorAll('[data-build-id]')])node.remove();
      const notice=get('buildsHomeNotice'),line=get('buildsHomeLine');
      let text='';
      if(note)text=note;
      else if(state.access==='guest')text='Guests cannot save builds. Sign in to keep them.';
      else if(state.access==='unavailable')text='Saved builds are unavailable right now.';
      else if(ok&&state.listError)text='The build list could not be loaded. '+state.listError;
      else if(state.access==='unknown'||ok&&!state.listed)text='Checking your builds…';
      if(!note&&state.access==='guest'){

        notice.textContent='Guests cannot save builds. ';
        const link=make('a','','Sign in');link.href=env.signInUrl?.()||'/signin';link.id='buildsHomeSignIn';
        notice.appendChild(link);notice.appendChild(make('span','','to keep them.'));
      }else notice.textContent=text;

      const empty=ok&&state.listed&&!state.listError&&!state.rows.length;
      const skipHidden=state.access==='unknown'||ok&&!state.listError&&!note&&!empty;
      get('buildsHomeSkip').hidden=skipHidden;
      get('buildsHomeNoticeRow').hidden=!text&&skipHidden;
      holder.hidden=!ok;
      get('buildsHomeCreate').disabled=!ok||state.busy;get('buildsHomeName').disabled=!ok;
      line.textContent=ok&&state.listed&&!state.listError?(state.rows.length?'Pick up where you left off, or start a new build.':'No saved builds yet. Start your first one.'):'';
      if(ok){
        const rows=[...state.rows].sort((a,b)=>String(b.record.updated_at).localeCompare(String(a.record.updated_at)));
        for(const row of rows)holder.appendChild(card(row));
      }
    }
    async function resume(id){
      const step=lastStep(id)||'setup';
      note='';remember(id,step);
      if(openId()===id){setOpen(false);env.openStep?.(step);return true;}
      if(env.builds.openId(id))return true;
      note=env.builds.state().ready?'This build could not be opened. Refresh and try again.':'Wait for the current build request to finish, then try again.';
      render();return false;
    }
    async function createBuild(){
      const name=get('buildsHomeName').value.trim()||('Build '+new Date().toISOString().slice(0,16).replace('T',' '));
      note='';
      const id=await env.builds.newBuild(name);
      if(id)remember(id,'setup');
      else{note=get('buildRecordStatus')?.textContent||'The build could not be created.';render();}
      return id||false;
    }
    async function show(){
      if(env.canLeave?.()===false)return false;
      note='';setOpen(true);render();
      await env.builds.refresh();render();
    }

    function skip(event){
      event?.preventDefault?.();note='';setOpen(false);
      env.startUnsaved?.();
      if(env.builds.state().access==='guest')env.openStep?.('prepare');
    }
    function start(){
      if(started)return;started=true;
      get('buildsHomeOpen').onclick=()=>show();
      get('buildsHomeCreate').onclick=()=>createBuild();
      get('buildsHomeName').addEventListener('keydown',event=>{if(event.key==='Enter'){event.preventDefault();createBuild();}});
      get('buildsHomeSkip').onclick=skip;
      setOpen(!openId());
      if(root.MutationObserver&&doc.body){
        new root.MutationObserver(()=>{
          const current=openId();
          if(current&&applied&&doc.body.dataset.buildsHome==='closed')remember(current,doc.body.dataset.workbenchStep);
        }).observe(doc.body,{attributes:true,attributeFilter:['data-workbench-step']});
      }
      render();
    }
    return {start,render,show,resume,createBuild,skip,lastStep,remember};
  }
  const api={create,chipFor};if(typeof module==='object'&&module.exports)module.exports=api;root.WaamBuildsHome=api;
})(typeof window==='undefined'?globalThis:window);
