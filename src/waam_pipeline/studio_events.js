(function(root){
  "use strict";






  const TOPICS=["cell-live","cell-status","build"];

  const HELLO_MS=10000,HIDDEN_CLOSE_MS=30000,RETRY_MS=5000,REFUSED_RETRY_MS=30000;
  function create(env){
    const setTimer=env.setTimeout||setTimeout,clearTimer=env.clearTimeout||clearTimeout;
    const doc=env.document,handlers=new Map();
    let source=null,live=false,wanted=false,helloTimer=null,retryTimer=null,hiddenTimer=null;
    function on(topic,handler){
      if(!handlers.has(topic))handlers.set(topic,new Set());
      handlers.get(topic).add(handler);
      return ()=>handlers.get(topic)?.delete(handler);
    }
    function emit(topic,data){
      for(const handler of [...(handlers.get(topic)||[])]){
        try{handler(data);}catch(_){                                            }
      }
    }
    function setLive(value){
      if(live===value)return;
      live=value;

      emit("connection",{live});
    }
    function clear(timer){if(timer!==null)clearTimer(timer);return null;}
    function close(){
      helloTimer=clear(helloTimer);
      if(source){source.close();source=null;}
      setLive(false);
    }
    function retry(delay){
      close();retryTimer=clear(retryTimer);
      if(wanted)retryTimer=setTimer(()=>{retryTimer=null;open();},delay);
    }
    function open(){
      if(source||!wanted||doc.visibilityState==="hidden")return;
      const url=env.url?.(),EventSourceClass=env.EventSource;
      if(!url||typeof EventSourceClass!=="function")return;
      let stream;
      try{stream=new EventSourceClass(url);}catch(_){retry(REFUSED_RETRY_MS);return;}
      source=stream;

      helloTimer=setTimer(()=>{helloTimer=null;if(source===stream)retry(REFUSED_RETRY_MS);},HELLO_MS);
      stream.addEventListener("hello",()=>{if(source!==stream)return;helloTimer=clear(helloTimer);setLive(true);});

      stream.addEventListener("bye",()=>{if(source===stream)retry(0);});
      for(const topic of TOPICS){
        stream.addEventListener(topic,event=>{
          if(source!==stream)return;
          let data={};
          try{data=JSON.parse(event.data)||{};}catch(_){data={};}
          emit(topic,data&&typeof data==="object"?data:{});
        });
      }
      stream.onerror=()=>{
        if(source!==stream)return;


        if(stream.readyState===2)retry(live?RETRY_MS:REFUSED_RETRY_MS);
        else setLive(false);
      };
    }
    function visibility(){
      hiddenTimer=clear(hiddenTimer);
      if(doc.visibilityState==="hidden"){
        if(source)hiddenTimer=setTimer(()=>{hiddenTimer=null;if(doc.visibilityState==="hidden")close();},HIDDEN_CLOSE_MS);
      }else if(!source&&wanted&&retryTimer===null)open();
    }
    function start(){wanted=true;open();}
    function stop(){wanted=false;retryTimer=clear(retryTimer);hiddenTimer=clear(hiddenTimer);close();}
    doc.addEventListener?.("visibilitychange",visibility);
    return {on,start,stop,connected:()=>live};
  }
  root.WaamEvents={create,TOPICS};
})(typeof module==="object"&&module.exports?module.exports:window);
