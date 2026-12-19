function renderFollow(d){
 if(!d.target)return raw(d);
 const rows=[["State",d.state],["Stage",d.stage],["Owner",d.owner],["Checks",d.checks],["Claim labels",(d.claim_labels||[]).join(", ")||"none"],["Merged",d.merged===undefined?"":d.merged?"yes":"no"],["Head",short(d.head)]];
 let html='<div class="item"><div class="item-head"><div class="item-title">'+gh(d.target)+'</div>'+badge(d.finished?"Finished: "+d.reason:"Not finished",d.finished?"good":"")+'</div>'+rows.filter(r=>r[1]!=null&&r[1]!=="").map(r=>'<div class="meta">'+h(r[0])+': '+h(r[1])+'</div>').join("")+'</div>';
 if(d.issue&&d.issue.target)html+='<div class="item"><div class="item-title">Linked issue '+gh(d.issue.target)+'</div><div class="meta">'+h(d.issue.state)+(d.issue.stage?" · "+h(d.issue.stage):"")+(d.issue.done?" · done":"")+'</div></div>';
 return html;
}
function renderRuns(d){
 if(!Array.isArray(d.runs))return raw(d);
 const rows=d.runs.map(r=>{const o=r.result&&typeof r.result==="object"?r.result:{};const verdict=String(o.status||o.result||r.conclusion||r.status||"unknown");return '<div class="item"><div class="item-head"><div><div class="item-title">'+h(fmtDate(r.created_at))+' · '+h(r.event)+' by '+h(r.actor||"?")+'</div><div class="meta">'+h(o.reason||o.error||"")+'</div></div>'+runBadge(verdict)+'</div><div class="item-actions">'+(r.url?link(r.url,"View run"):"")+'</div></div>'}).join("")||empty("No controller run for this item in the last 50 runs.");
 return rows+(d.status_comment?'<details class="plan-details"><summary>Status comment on the item</summary><pre class="raw">'+h(d.status_comment)+'</pre></details>':"");
}
function renderHistory(d){
 if(!Array.isArray(d.events))return raw(d);
 let html='<div class="hint">'+h(d.target)+' is '+h(d.state)+'.</div>'+(d.events.map(e=>'<div class="plan-row">'+h(fmtDate(e.at))+' · '+h(e.actor||"?")+': '+h(e.detail)+'</div>').join("")||empty("No recorded events."));
 const runs=Array.isArray(d.controller_runs)?d.controller_runs:[];
 if(runs.length)html+='<h3 class="spaced">Label claim controller runs</h3>'+runs.map(r=>'<div class="plan-row">'+h(fmtDate(r.created_at))+' · '+h(r.event)+' by '+h(r.actor||"?")+': '+h(r.conclusion||r.status)+' '+(r.url?link(r.url,"View run"):"")+'</div>').join("");
 for(const note of Array.isArray(d.notes)?d.notes:[])html+='<div class="info spaced">'+h(note)+'</div>';
 return html;
}
function renderEstimate(d){
 if(!d.source||!d.similar)return raw(d);
 const s=d.so_far||{},src=d.source,sim=d.similar,num=x=>Math.round(x*10)/10,hrs=x=>num(x)+" h";
 const range=(r,f)=>r?"median "+f(r.median)+", middle 80% "+f(r.low)+" to "+f(r.high)+" (from "+r.n+" merged items)":"not enough similar merged items";
 const rows=[["Attempts from",src.label],["So far",s.attempts+" attempt(s)"+(s.refusals!=null?", "+s.capacity_runs+" run(s) where no model worked, "+s.refusals+" catalog refusal(s)":"")],["Similar items",sim.count?sim.count+" ("+sim.tier+")":"too few for an estimate"]];
 if(sim.count){rows.push(["Attempts to merge",range(d.attempts,num)],["Time to merge",range(d.hours,hrs)]);if(d.unattended)rows.push(["Without a human",Math.round(d.unattended.probability*100)+"% ("+d.unattended.unattended+" of "+d.unattended.n+")"])}
 if(src.attempts==="neon")rows.push(["Store history",src.rows_read+" events over "+src.window_days+" days; "+src.items_from_neon+" item(s) from the store, "+src.items_from_github+" from GitHub"]);
 let html='<div class="item"><div class="item-head"><div class="item-title">Estimate for '+gh(d.target)+'</div>'+badge(src.attempts==="neon"?"The factory store":"GitHub",src.attempts==="neon"?"good":"")+'</div>'+rows.map(r=>'<div class="meta">'+h(r[0])+': '+h(r[1])+'</div>').join("")+(src.bridge&&src.bridge.url?'<div class="item-actions">'+link(src.bridge.url,"store history run")+'</div>':"")+'</div>';
 for(const note of Array.isArray(d.notes)?d.notes:[])html+='<div class="info spaced">'+h(note)+'</div>';
 return html;
}
async function estimateNeon(){
 const t=itemTarget(),box=el("item-content");if(!t){notice("Enter an issue or PR number.",true);return}
 box.innerHTML=empty("Starting the store history run for "+t+"…");
 try{
  const started=ok(await send({operation:"estimate_neon",target:t},"Starting the store history run").finally(()=>{el("operation-status").textContent=""}));
  const run=started.bridge&&started.bridge.run_id;
  if(!run){box.innerHTML=empty("The run was requested. This page cannot read its result here; use the local control room or the CLI with --run.");return}
  for(let i=0;i<60;i++){
   box.innerHTML=empty("Waiting for the store history run")+(started.bridge.url?'<div class="hint">'+link(started.bridge.url,"Open the GitHub run")+'</div>':"");
   await new Promise(r=>setTimeout(r,15000));
   const d=await get("estimate",{target:t,run:String(run)});
   if(d.result==="pending")continue;
   box.innerHTML=renderEstimate(ok(d));return;
  }
  box.innerHTML=empty("The store history run did not finish in 15 minutes.");
 }catch(err){box.innerHTML=empty(err.message)}
}
function itemTarget(){const number=el("item-number").value;return /^[1-9][0-9]*$/.test(number)?el("item-kind").value+":"+number:""}
async function itemRead(which){const t=itemTarget();if(!t){notice("Enter an issue or PR number.",true);return}el("item-content").innerHTML=empty("Reading "+which+" for "+t+"…");try{const d=ok(await get(which,{target:t}));el("item-content").innerHTML=sourceNote(d)+({follow:renderFollow,runs:renderRuns,history:renderHistory,estimate:renderEstimate,labels:renderItemLabels})[which](d)}catch(err){el("item-content").innerHTML=empty(err.message)}}
function itemWrite(operation,question){const t=itemTarget();if(!t){notice("Enter an issue or PR number.",true);return}if(window.confirm(question+" "+t+"?"))act({operation,target:t},el(operation==="claim"?"item-claim":"item-finish"))}
