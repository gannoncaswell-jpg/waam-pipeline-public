
(function(root){
  "use strict";
  function cellFile(result){

    return new File([result.source==="ftp"?Uint8Array.from(result.text,c=>c.charCodeAt(0)):result.text],
      result.source==="hses"?"the controller's variables":"the cell's VAR.DAT",{type:"text/plain"});
  }

  function create(env,slotId,options){
    const slot=env.document.getElementById(slotId);
    function offerSend(result){
      slot?.replaceChildren();
      if(!result)return;
      env.exported?.(result.run,result.job,options);
      const node=env.sendButton?.(result.run,result.job,options);
      if(slot&&node)slot.appendChild(node);
    }
    return {offerSend,cellFile};
  }
  root.WaamTouchJob={create,cellFile};
})(typeof module==="object"&&module.exports?module.exports:window);
