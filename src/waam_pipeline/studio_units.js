

(function(root){
  "use strict";
  const LENGTH_FIELDS=("wbBeadLength wbBeadPitch wbWallLength wbWallThickness wbOverhangLength wbOverhangDiameter wbCopySpacing wbLh wbBead "+
    "wbCtwd wbTravelLift wbWire wbMargin wbSubstrateMargin wbSenseSpacing wbSenseInset wbOx wbOy wbSub wbOz "+
    "wbLayerSpacing wbAutoSpacing wbReindexClear wbTool0TipOffset wbTipGap1 wbTipGap2 wbTipGap3 wbTipGap4 "+
    "wbRunHeight wbRunWidth wbReseam wbStopStagger wbStartOffset wbCraterLength").split(" ");
  const TEMPERATURE_FIELDS=Object.freeze({
    wbThermalTarget:"wbThermalUnit",wbThermalPeak:"wbThermalUnit",wbThermalAmbient:"wbThermalUnit",
    wbAutoMax:"wbAutoMaxUnit",wbAutoAmbient:"wbAutoMaxUnit",wbAutoBefore:"wbAutoUnit",wbAutoAfter:"wbAutoUnit",
    wbAutoReading:"wbAutoReadingUnit",wbRunTemperature:"wbRunUnit"
  });
  const FIELDS=Object.freeze(Object.fromEntries([
    ...LENGTH_FIELDS.map(id=>[id,"length"]),["wbTravel","speed"],["wbWfs","wirefeed"],
    ...Object.keys(TEMPERATURE_FIELDS).map(id=>[id,"temperature"])
  ]));
  const system=value=>value==="imperial"?"imperial":"metric";
  function factor(kind,units){
    if(kind==="temperature")return 1;
    if(kind==="wirefeed")return units==="imperial"?1:1000/25.4;
    if(kind==="heat")return units==="imperial"?1/25.4:1;
    if(kind==="massrate")return units==="imperial"?1/2.2046226218487757:1;
    if(kind==="area")return units==="imperial"?25.4**2:1;
    return units==="imperial"?25.4:1;
  }
  function label(kind,units){
    const imperial=units==="imperial";
    return kind==="temperature"?(imperial?"°F":"°C"):
      kind==="speed"?(imperial?"in/min":"mm/min"):
      kind==="wirefeed"?(imperial?"in/min":"m/min"):
      kind==="area"?(imperial?"in²":"mm²"):
      kind==="massrate"?(imperial?"lb/h":"kg/h"):
      kind==="heat"?(imperial?"kJ/in":"kJ/mm"):(imperial?"in":"mm");
  }
  function decimal(value){
    const text=String(value).trim();
    return /^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:e[+-]?\d+)?$/i.test(text)?Number(text):NaN;
  }
  function parse(text,fractions=false){
    const value=String(text).trim();
    if(!value)return null;
    if(value.length>64)throw new Error("Enter a finite number.");
    let number=decimal(value);
    if(!Number.isFinite(number) && fractions){
      const match=/^([+-]?)(?:(\d+)\s+)?(\d+)\s*\/\s*(\d+)$/.exec(value);
      if(match){
        const whole=Number(match[2]||0),top=Number(match[3]),bottom=Number(match[4]);
        if(Number.isSafeInteger(whole)&&Number.isSafeInteger(top)&&Number.isSafeInteger(bottom)&&bottom>0)
          number=(match[1]==="-"?-1:1)*(whole+top/bottom);
      }
    }
    if(!Number.isFinite(number))throw new Error(fractions?
      "Enter a decimal or fraction, such as 0.375, 3/8 or 1 1/2.":"Enter a finite decimal number.");
    return number;
  }
  function canonical(value,kind,units){
    const result=kind==="temperature"&&system(units)==="imperial"?(value-32)*5/9:value*factor(kind,system(units));
    if(!Number.isFinite(result))throw new Error("Enter a finite number.");

    return Number(result.toPrecision(15));
  }
  function number(value,kind="length",units="metric",digits){
    const result=kind==="temperature"&&system(units)==="imperial"?Number(value)*9/5+32:Number(value)/factor(kind,system(units));
    if(!Number.isFinite(result))return "—";
    if(digits!==undefined){
      const extra=kind==="area"?3:kind==="length"||kind==="speed"?2:0;
      const places=system(units)==="imperial"&&kind!=="wirefeed"?Math.max(3,digits+extra):digits;
      const rounded=Number(result.toFixed(places));
      return (Object.is(rounded,-0)?0:rounded).toFixed(places);
    }
    return String(Number(result.toPrecision(12)));
  }
  function format(value,kind="length",units="metric",digits=2){
    return number(value,kind,units,digits)+" "+label(kind,system(units));
  }
  function create(env){
    const doc=env.document,get=id=>doc.getElementById(id);
    let units=system(env.units),syncing=false;
    const records=new Map();
    const emit=(node,type)=>node.dispatchEvent(new (env.Event||root.Event)(type,{bubbles:true}));
    const basis=record=>record.sourceUnit?.value||"C";
    const display=(record,value)=>number(record.kind==="temperature"&&basis(record)==="F"?
      (Number(value)-32)*5/9:value,record.kind,units);
    function error(id){
      const record=records.get(typeof id==="string"?id:id.id);
      if(!record)return "";
      const {input,view,kind}=record;
      const prefix=record.name+": ";
      let message=record.parseError;
      const raw=view.value.trim(),value=Number(input.value);
      const low=input.min!==""?Number(input.min):null,high=input.max!==""?Number(input.max):null;
      if(!message && !raw && (input.required||input.getAttribute("required")!==null))message="Enter a value.";
      if(!message && raw && ((low!==null&&value<low)||(high!==null&&value>high))){
        const range=low!==null&&high!==null?
          display(record,low)+" to "+display(record,high):
          low!==null?"at least "+display(record,low):"at most "+display(record,high);
        message="Enter "+range+" "+label(kind,units)+".";
      }
      return message?prefix+message:"";
    }
    function feedback(input,message){
      const record=records.get(input.id);if(!record)return;
      const {view}=record;
      view.setCustomValidity(message||"");
      view.setAttribute("aria-invalid",message?"true":"false");
      const described=input.getAttribute("aria-describedby");
      if(described)view.setAttribute("aria-describedby",described);
    }
    function syncRecord(record,force=false){
      const {input,view,kind}=record;
      if(!record.inlineUnit&&record.labels[0])record.name=record.labels[0].textContent.trim();
      view.disabled=input.disabled;view.readOnly=input.readOnly;view.required=input.required;
      if(force || input.value!==record.lastCanonical || basis(record)!==record.lastBasis){
        record.parseError="";
        const value=input.value.trim()?display(record,input.value):"";

        const places=units==="imperial"?(kind==="length"?3:2):null;
        view.value=!value?value:places!==null?String(Number(Number(value).toFixed(places))):
          kind==="wirefeed"?String(Number(Number(value).toPrecision(6))):value;
        record.lastCanonical=input.value;
        record.lastBasis=basis(record);
        record.lastRendered=view.value;
      }
      view.placeholder=Number.isFinite(decimal(input.placeholder))?display(record,input.placeholder):input.placeholder;
      view.setAttribute("aria-label",record.name+" ("+label(kind,units)+")");
      view.setAttribute("title",units==="imperial"&&kind==="length"?
        "Enter decimal inches or fractions, such as 3/8 or 1 1/2.":"Enter "+label(kind,units)+".");
      if(record.unitNode)record.unitNode.textContent=label(kind,units);
      if(record.inlineUnit)record.inlineUnit.textContent=record.name+" ("+label(kind,units)+")";
      const invalid=record.parseError || input.getAttribute("aria-invalid")==="true";
      view.setAttribute("aria-invalid",invalid?"true":"false");
      view.setCustomValidity(invalid?(error(input.id)||input.validationMessage||""):"");
    }
    function sync(){
      if(syncing)return;
      syncing=true;
      try{for(const record of records.values())syncRecord(record);}
      finally{syncing=false;}
    }
    function register(id,kind,{blocksBuild=true}={}){
      if(!["length","speed","wirefeed","temperature"].includes(kind))throw new Error("Unknown measurement kind");
      const input=get(id);if(!input||records.has(id))return;
      const view=doc.createElement("input");view.id=id+"Display";view.type="text";
      view.className=input.className;
      view.inputMode=kind==="length"?"text":"decimal";
      view.autocomplete="off";view.spellcheck=false;
      view.setAttribute("data-unit-entry",id);
      const labels=Array.from(doc.querySelectorAll('label[for="'+id+'"]'));
      const name=(labels[0]?.textContent||input.getAttribute("aria-label")||id)
        .replace(/\s*\(mm\)/g,"").replace(/ in millimetres.*| in inches per minute.*/,"").trim();
      for(const entry of labels)entry.setAttribute("for",view.id);
      const described=input.getAttribute("aria-describedby");if(described)view.setAttribute("aria-describedby",described);
      const group=input.closest(".number-unit");let unitNode=group?.querySelector("span");
      input.hidden=true;input.setAttribute("aria-hidden","true");input.tabIndex=-1;
      input.after(view);
      const sourceUnit=get(TEMPERATURE_FIELDS[id]);
      if(kind==="temperature"){
        if(!unitNode){unitNode=doc.createElement("span");unitNode.className="temperature-unit";view.after(unitNode);}
        if(sourceUnit){sourceUnit.hidden=true;sourceUnit.setAttribute("aria-hidden","true");sourceUnit.tabIndex=-1;
          sourceUnit.addEventListener("change",sync);}
      }
      const record={input,view,kind,name,labels,unitNode,sourceUnit,blocksBuild,inlineUnit:!unitNode&&id.startsWith("wbTipGap")?labels[0]:null,
        parseError:"",lastCanonical:null,lastRendered:null,lastBasis:null};

      if(id.startsWith("wbTipGap")){input.min="0";input.max="100";}
      if(id==="wbTool0TipOffset"){input.min="-100";input.max="100";}
      if(id==="wbRunHeight"||id==="wbRunWidth")input.min="0";
      records.set(id,record);syncRecord(record,true);
      function entered(type){
        if(view.disabled||view.readOnly)return;


        if(view.value!==record.lastRendered){
          try{
            const value=parse(view.value,units==="imperial"&&kind==="length");
            const converted=value===null?null:kind==="temperature"&&basis(record)==="F"?
              (units==="imperial"?value:Number((value*9/5+32).toPrecision(15))):canonical(value,kind,units);
            input.value=converted===null?"":String(converted);
            record.parseError="";
          }catch(failure){input.value="";record.parseError=failure.message;}
          record.lastCanonical=input.value;record.lastRendered=view.value;
        }
        feedback(input,error(id));emit(input,type);
      }
      view.addEventListener("input",()=>entered("input"));
      view.addEventListener("change",()=>entered("change"));
      input.addEventListener("input",sync);input.addEventListener("change",sync);

      if(root.MutationObserver)new root.MutationObserver(sync).observe(input,{
        attributes:true,attributeFilter:["disabled","readonly","required","min","max","placeholder","aria-invalid","aria-describedby"]});
    }
    for(const [id,kind] of Object.entries(FIELDS))register(id,kind);
    function increments(){
      for(const id of ["placeStep","placeSnap"]){
        const select=get(id);if(!select)continue;

        const selected=select.value;
        const values=units==="imperial"?[.254,1.5875,3.175,6.35,25.4]:[.1,1,5,10];
        if(id==="placeSnap")values.unshift(0);
        if(Number.isFinite(Number(selected))&&!values.includes(Number(selected)))values.push(Number(selected));
        select.replaceChildren();
        for(const value of values.sort((a,b)=>a-b)){
          const option=doc.createElement("option");option.value=String(value);
          const inches={"0.254":"0.01","1.5875":"1/16","3.175":"1/8","6.35":"1/4","25.4":"1"};
          const text=units==="imperial"?(inches[value]||String(Number((value/25.4).toPrecision(6)))):String(value);
          option.textContent=value===0&&id==="placeSnap"?"Free":text+" "+label("length",units);
          select.appendChild(option);
        }
        select.value=selected;
      }
    }
    function setSystem(value){
      const next=system(value);
      if(next!==units){

        units=next;
        for(const record of records.values())syncRecord(record,!record.parseError);
        increments();
      }else sync();
      if(doc.body)doc.body.dataset.measurementUnits=units;
      return true;
    }
    function firstError(){return [...records.values()].find(record=>record.blocksBuild&&record.parseError)?.view||null;}
    function focus(input){const view=records.get(input.id)?.view||input;view.focus();view.reportValidity();}
    function syncFromCanonical(ids){for(const record of records.values())if(!ids||ids.includes(record.input.id))syncRecord(record,true);}
    function restore(fields){
      syncFromCanonical(Object.keys(fields));
      for(const [id,saved] of Object.entries(fields)){
        const record=records.get(id);
        if(!record||typeof saved!=="string"||!saved.startsWith("invalid:"))continue;
        record.input.value="";record.view.value=saved.slice("invalid:".length);
        record.parseError="Review and re-enter this invalid measurement.";
        record.lastCanonical="";record.lastRendered=record.view.value;
        feedback(record.input,error(id));
      }
    }
    increments();setSystem(units);
    return {register,sync,syncFromCanonical,restore,error,feedback,focus,setSystem,firstError,system:()=>units,
      invalidValue:id=>records.get(id)?.parseError?"invalid:"+records.get(id).view.value:null,
      number:(v,kind="length",digits)=>number(v,kind,units,digits),
      format:(v,kind="length",digits=2)=>format(v,kind,units,digits),
      label:(kind="length")=>label(kind,units)};
  }
  const api={create,parse,canonical,number,format,label,fields:FIELDS};
  if(typeof module==="object"&&module.exports)module.exports=api;
  root.WaamUnits=api;
})(typeof window==="undefined"?globalThis:window);
