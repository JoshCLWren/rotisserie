function renderWorkers(items,large=false){
 if(!items?.length)return empty("No active workers or claims.");
 const groups=new Map();
 for(const item of items){
  const key=item.run_url||("worker:"+item.worker+":"+(item.running_since||""));
  if(!groups.has(key))groups.set(key,{...item,refs:[]});
  if(item.ref&&!groups.get(key).refs.includes(item.ref))groups.get(key).refs.push(item.ref);
 }
 const rows=[...groups.values()];
 const visible=large?rows:rows.slice(0,3);
 return visible.map(item=>'<div class="item"><div class="item-head"><div><div class="item-title">'+h(item.title||"Worker activity")+'</div><div class="meta">'+item.refs.map(gh).join(" · ")+'</div><div class="meta">'+h(item.provider||"Provider unknown")+' · '+h(item.model&&item.model!=="auto"?item.model:"Automatic model selection")+'</div></div>'+badge(item.coding_since?"Working":item.run_url?"Assigned":"Claim held",item.coding_since?"good":"")+'</div><div class="meta">Started '+h(fmtDate(item.coding_since||item.running_since))+'</div>'+(large?'<div class="item-actions">'+(item.run_url?link(item.run_url,"View run"):"")+' <button class="button small danger" data-cancel="'+h(item.ref)+'">Stop worker</button></div>':"")+'</div>').join("")+(rows.length>visible.length?'<div class="hint">'+h(rows.length-visible.length)+' more active runs. Open Workers to see all.</div>':"");
}
function loadStatus(){
 if(statusRequest)return statusRequest;
 statusRequest=(async()=>{
  try{
   const d=await get("status");
   if(d.exit_code!==0)throw Error(d.error||d.result);
   state.status=d;
   const owners=new Set((d.working||[]).map(x=>x.worker||x.ref));
   setText("k-workers",owners.size);
   el("overview-workers").innerHTML=asOf(d)+renderWorkers(d.working||[]);
   el("workers-content").innerHTML=asOf(d)+renderWorkers(d.working||[],true);
  }catch(err){
   el("overview-workers").innerHTML=empty(err.message);
   el("workers-content").innerHTML=empty(err.message);
   setText("k-workers","?");
  }finally{statusRequest=null}
 })();
 return statusRequest;
}
async function loadLeases(){try{const d=ok(await get("leases"));el("leases-content").innerHTML=sourceNote(d)+'<div class="hint" style="margin-bottom:12px">Source: '+h(d.source==="neon"?"factory store":d.source==="labels"?"owner labels (the factory store was not read)":"unavailable")+(d.note?' · '+h(d.note):"")+(d.bridge&&d.bridge.url?' · '+link(d.bridge.url,"store read run"):"")+'</div>'+(d.rows||[]).map(x=>'<div class="item"><div class="item-head"><div><div class="item-title">'+h(x.target)+' · '+h(x.holder)+'</div><div class="meta">Expires '+h(x.expires_at?fmtDate(x.expires_at):"not recorded")+(x.owner_run?' · '+h(x.owner_run):"")+'</div></div>'+badge(x.active?"Active":"Expired",x.active?"good":"")+'</div></div>').join("")||empty("No lease rows found.")}catch(err){el("leases-content").innerHTML=empty(err.message)}}
