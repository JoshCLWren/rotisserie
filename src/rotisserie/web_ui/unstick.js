function unstickHeadline(d){
 const s=(d.started||[]).length,y=(d.synced||[]).filter(x=>x.ok).length,f=(d.failed||[]).length+(d.not_attempted||[]).length;
 if(!s&&!y&&!f)return d.error||((d.plan&&d.plan.problems)||[])[0]||"Nothing was started.";
 return "Unblock work: "+[s?s+" worker"+(s===1?"":"s")+" started":"",y?y+" pull request"+(y===1?"":"s")+" synced with main":"",f?f+" not started because of errors":""].filter(Boolean).join(", ")+".";
}
function renderUnstick(d){
 const p=d.plan||{},by=new Map((p.assignments||[]).map(a=>[a.task&&a.task.target,a]));
 const row=(title,meta,cls)=>'<div class="plan-row'+(cls?" "+cls:"")+'">'+title+(meta?'<div class="meta">'+meta+'</div>':"")+'</div>';
 const part=(t,rows)=>rows.length?'<h3 class="recap-h">'+h(t)+'</h3>'+rows.join(""):"";
 const started=(d.started||[]).map(x=>{const a=by.get(x.target)||{};return row('<strong>'+h(String((a.task&&a.task.action)||"work").replace(/-/g," "))+' '+gh(x.target)+'</strong> · '+(x.url?link(x.url,"GitHub run"):"run not found yet"),h(a.model||""))});
 const synced=(d.synced||[]).map(x=>row(h(x.text),"",x.ok?"":"step-error"));
 const errors=[...(d.failed||[]).map(x=>row('<strong>'+gh(x.target)+' not started</strong>',h(x.error),"step-error")),...(d.not_attempted||[]).map(t=>row(gh(t)+" not attempted",h(d.stopped||""),"step-error"))];
 const skipped=[...(p.no_model||[]),...(p.held||[]),...(p.needs_person||[]),...(p.waiting_on_main||[]),...(p.obsolete||[])].map(x=>row(h(x.text)));
 if(p.left_out)skipped.push(row(h(p.left_out+" more could start; the worker limit left them out.")));
 if(!(d.started||[]).length&&!(d.synced||[]).length)for(const x of p.problems||[])skipped.push(row(h(x)));
 return '<div class="info">'+h(unstickHeadline(d))+'</div>'+part("Started",started)+part("Synced with main",synced)+part("Errors",errors)+part("Not started, and why",skipped)+stepLog();
}
function renderPlan(plan){
 const p=plan||{}, assignments=p.assignments||[], syncs=p.syncs||[],held=p.held||[],problems=p.problems||[],diagnosis=p.diagnosis||[];
 const total=assignments.length+syncs.length;
 let html='<div class="info">'+total+' proposed action'+(total===1?"":"s")+(p.needed_to_reopen_intake?" · "+p.needed_to_reopen_intake+" review slots need clearing":"")+'. The plan will be recalculated on execution.</div>';
 if(assignments.length)html+='<div class="spaced">'+assignments.map(a=>'<div class="plan-row"><strong>'+h((a.task?.action||"advance").replace(/-/g," "))+' '+gh(a.task?.target||"issue:0")+'</strong> · '+h(a.task?.title||"")+'<div class="meta">'+h(a.provider||"")+" · "+h(a.model||"Auto")+(a.task?.why?" · "+h(a.task.why):"")+'</div></div>').join("")+'</div>';
 if(syncs.length)html+='<div class="spaced">'+syncs.map(x=>'<div class="plan-row"><strong>Sync '+gh("pr:"+x.pr)+'</strong><div class="meta">'+h(x.why||"Update branch against main")+'</div></div>').join("")+'</div>';
 if(!total)html+='<div class="empty">No safe immediate actions. Existing claims remain protected.</div>';
 const details=[...(p.no_model||[]).map(x=>x.text),...(p.skipped_models||[]).map(x=>"Skipped "+x),...diagnosis.map(x=>x.text),...held.map(x=>x.text),...problems.map(x=>typeof x==="string"?x:x.text||x.message||"Unclassified diagnostic")].filter(Boolean);
 if(details.length)html+='<details class="plan-details"><summary>'+details.length+' waiting conditions and other diagnostics</summary>'+details.map(x=>'<div class="plan-row">'+h(x)+'</div>').join("")+'</details>';
 return html;
}
async function showPlan(source,resumed){
 if(state.mutating){notice("Wait for the running change to finish.",true);return}
 const button=source||el("view-plan");
 button.disabled=true;button.classList.add("is-loading");
 state.lastJob=null;
 el("unstick-plan").innerHTML=empty("Calculating safe actions and checking current claims…");
 try{let d=resumed||await get("unstick",LOCAL?{background:"1"}:{});if(d.job)d=await track(d,"unstick-plan","Reading the factory");if(d.superseded)return;if(!d.plan)throw Error(d.error||"Rotisserie returned "+(d.result||"no plan"));el("unstick-plan").innerHTML=renderPlan(d.plan)+stepLog();}
 catch(err){el("unstick-plan").innerHTML=empty("Could not prepare recovery plan: "+err.message)+stepLog();}
 finally{button.disabled=false;button.classList.remove("is-loading");el("operation-status").textContent="";}
}
