async function loadProviders(){
 const selected=el("provider").value;
 const catalogSelected=el("catalog-provider").value;
 el("provider").disabled=true;
 try{
  const d=await get("providers");
  if(d.exit_code!==0)throw Error(d.error||d.result);
  state.providers=d.providers||[];
  renderSwitches();el("provider-switches").insertAdjacentHTML("afterbegin",asOf(d));
  const options=state.providers.map(p=>'<option value="'+h(p.provider)+'">'+h(p.name)+' · '+h(p.setup)+'</option>').join("");
  el("provider").innerHTML=options||'<option value="">No providers found</option>';
  const preferred=state.providers.find(p=>p.provider===selected)||state.providers.find(p=>p.setup==="ready")||state.providers[0];
  if(preferred)el("provider").value=preferred.provider;
  el("provider").disabled=!preferred;
  el("catalog-provider").innerHTML=options||'<option value="">No providers found</option>';
  if(catalogSelected&&state.providers.some(p=>p.provider===catalogSelected))el("catalog-provider").value=catalogSelected;
  else if(preferred)el("catalog-provider").value=preferred.provider;
  await loadModelOptions();
  if(state.page==="models")await loadCatalog();
  preview();
 }catch(err){
  el("provider").innerHTML='<option value="">Provider discovery failed</option>';
  el("provider-switches").innerHTML=empty(err.message);
  el("catalog-summary").textContent=err.message;
  el("model").innerHTML='<option value="auto">Automatic selection</option>';
  el("model").disabled=false;
 }
}
async function fetchModels(provider){
 if(!modelCache.has(provider))modelCache.set(provider,get("models",{provider}).then(d=>{
  if(d.exit_code!==undefined&&d.exit_code!==0)throw Error(d.error||"Could not discover models.");
  return d.models||[];
 }).catch(err=>{modelCache.delete(provider);throw err}));
 return modelCache.get(provider);
}
const refusal=m=>!m?"":m.excluded?"is excluded by the worker right now ("+m.excluded+")":m.disabled?"is turned off"+(m.disabled_reason?" ("+m.disabled_reason+")":""):m.offered===false?"is not offered by the provider now":"";
function refusedModel(data){const p=state.picker,m=data.model!=="auto"&&p&&p.provider===data.provider&&p.models.find(x=>x.model===data.model),why=m&&refusal(m);return why?"Model "+data.model+" "+why+". Choose another model or Automatic selection.":""}
async function loadModelOptions(){
 const provider=el("provider").value;
 const seq=++modelRequestSeq;
 const old=el("model").value;
 el("model").disabled=true;
 el("model").innerHTML='<option value="auto">Loading models…</option>';
 if(!provider){el("launch").disabled=true;return;}
 try{
  const models=await fetchModels(provider);
  if(seq!==modelRequestSeq||el("provider").value!==provider)return;
  state.picker={provider,models};
  const selectable=models.filter(m=>!refusal(m));
  el("model").innerHTML='<option value="auto">Automatic selection (recommended)</option>'+models.map(m=>'<option value="'+h(m.model)+'"'+(refusal(m)?" disabled":"")+'>'+h(m.model)+(m.historical?" (history only)":m.excluded?" (excluded now)":m.disabled?" (turned off)":m.offered===false?" (unavailable)":m.offered!==true?" (unverified)":"")+'</option>').join("");
  if(selectable.some(m=>m.model===old))el("model").value=old;
 }catch(err){
  if(seq!==modelRequestSeq)return;
  el("model").innerHTML='<option value="auto">Automatic selection (catalog unavailable)</option>';
  el("catalog-summary").textContent="Model discovery failed: "+err.message;
 }finally{
  if(seq===modelRequestSeq){el("model").disabled=false;el("launch").disabled=false;preview();}
 }
}
function renderCatalog(){
 const list=state.catalogModels||[],provider=el("catalog-provider").value;
 const q=el("model-search").value.trim().toLowerCase();
 const filtered=list.filter(m=>m.model.toLowerCase().includes(q));
 const displayed=filtered.slice(0,40);
 el("catalog-summary").textContent=filtered.length+" model"+(filtered.length===1?"":"s")+" found · "+(displayed.length<filtered.length?"showing first 40 · ":"")+"Model listing does not guarantee quota.";
 el("model-catalog").innerHTML=displayed.map(m=>'<div class="mini"><div class="item-head"><div class="item-title">'+h(m.model)+'</div>'+badge(m.excluded?"Excluded now":m.offered===false?"Unavailable":m.offered===true?"Listed":"Unverified",m.offered===true&&!m.excluded?"good":m.offered===false||m.excluded?"bad":"")+'</div><div class="meta">'+h(m.track_record||"No recorded deliveries")+(m.excluded?" · The worker refuses it: "+h(m.excluded):"")+'</div><div class="meta">Switch: '+h(switchText(m.disabled,m.disabled_reason))+'</div><div class="item-actions"><button class="button small" data-use-model="'+h(m.model)+'"'+(refusal(m)?" disabled":"")+'>Select model</button>'+switchButton(m.disabled,provider,m.model)+'</div></div>').join("")||empty("No models match this provider or search.");
}
async function loadCatalog(){
 const provider=el("catalog-provider").value;
 if(!provider)return;
 el("model-catalog").innerHTML=empty("Discovering models…");
 el("catalog-summary").textContent="Loading model catalog…";
 try{
  const models=await fetchModels(provider);
  if(el("catalog-provider").value!==provider)return;
  state.catalogModels=models;renderCatalog();
 }catch(err){if(el("catalog-provider").value===provider){el("catalog-summary").textContent="";el("model-catalog").innerHTML=empty("Could not discover models: "+err.message)}}
}
