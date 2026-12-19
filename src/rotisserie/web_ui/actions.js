function decisionText(d){const s=d.scheduler||{},a=d.assignment||s.assignment;if(a)return "Scheduler decision: "+(a.kind==="pr"?"PR":"issue")+" #"+a.number+" assigned to worker "+a.worker+" ("+a.provider+", "+(a.model==="auto"?"model chosen at start":a.model)+").";return "Scheduler decision: "+({deferred:"no work assigned",busy:"#"+s.busy_number+" is already being worked on",failed:"the scheduler failed"}[s.status]||"unknown")+(s.reason?". "+s.reason:"")+(d.error?". "+d.error:"")+"."}
async function followDecision(run){const box=document.createElement("div");box.className="hint";box.id="scheduler-decision";box.textContent="Waiting for the scheduler's decision…";el("message").append(box);try{box.textContent=decisionText(await get("watch",{run:String(run)}))}catch(err){box.textContent="Could not read the scheduler's decision: "+err.message}}
async function act(body,source,resumed){
 if(state.mutating)return;
 state.mutating=true;state.lastJob=null;
 const button=source&&source.tagName==="BUTTON"?source:null;
 const operation=({claim:"Requesting claim",finish:"Finishing claim",labels:"Starting label doctor",incident_start:"Starting incident",incident_stop:"Ending incident",provider_switch:"Switching provider",model_switch:"Switching model",run:"Submitting worker request",unstick:"Unblocking work",cancel:"Stopping worker",sync:"Synchronizing PR",doctor_fix:"Applying safe repairs",release_expired:"Releasing expired leases",settings:"Saving setting",close:"Closing pull request",reopen:"Reopening pull request",approve:"Approving pull request",allow_self_review:"Allowing self-review",backoffs_reset:"Resetting quota backoffs",assign:"Assigning to agent",health_reset:"Resetting one model",store_migrate:"Starting store migration",schema_apply:"Applying the store schema",prioritize:"Setting priority"})[body.operation]||"Applying change";
 if(button){button.disabled=true;button.classList.add("is-loading");}
 el("operation-status").textContent=operation+"…";
 el("message").className="message";
 try{
  let data=resumed?await track(resumed,body.operation,operation):await send(body,operation);
  if(data.superseded)return;
  const unstuck=body.operation==="unstick"&&data.plan;
  if(unstuck)el("unstick-plan").innerHTML=renderUnstick(data);
  else if(data.exit_code!==0)throw Error(data.error||(data.status?data.target+": "+data.status+(data.reason?" ("+data.reason+")":""):"")||"Rotisserie returned "+(data.result||"an error")+" (exit "+data.exit_code+")");
  const message=el("message");
  if(unstuck)notice(unstickHeadline(data),data.exit_code!==0&&data.exit_code!==3);
  else if(data.scheduler_url){
   message.className="message visible";
   message.innerHTML="Request submitted. Worker start is not yet confirmed. "+link(data.scheduler_url,"Track GitHub run");
   if(data.scheduler_run_id)void followDecision(data.scheduler_run_id);
  }else if(data.bridge&&data.bridge.url){
   message.className="message visible";
   message.innerHTML="Label doctor "+h(body.mode||"dry-run")+" started. "+link(data.bridge.url,"Open the GitHub run");
  }else if(body.operation==="claim"||body.operation==="finish"){
   notice(data.target+": "+(data.status||data.result)+(data.status==="requested"?". The label changed; the controller answers on the item. Use Claim runs or Follow to see its answer.":"."));
  }else if(/_switch$/.test(body.operation)){
   notice((data.kind==="model"?"Model "+data.model:"Provider "+data.provider)+(data.changed?" turned ":" was already ")+(data.enabled?"on.":"off."));
   modelCache.clear();await loadProviders();
  }else notice("Rotisserie reports: "+(data.result||"completed")+".");
  if(data.operator&&data.operator.run_url)el("message").insertAdjacentHTML("beforeend"," "+link(data.operator.run_url,"GitHub operator run: "+(data.operator.conclusion||"completed")));
  el("operation-status").textContent="Refreshing factory state…";
  drop(AFFECTS[body.operation]||null);
  await refresh();
 }catch(err){drop(AFFECTS[body.operation]||null);notice(err.message||String(err),true)}
 finally{state.mutating=false;el("operation-status").textContent="";if(button){button.disabled=false;button.classList.remove("is-loading")}}
}
function fmtDate(value){if(!value)return "Not recorded";const d=new Date(value);return Number.isNaN(d.getTime())?"Not recorded":d.toLocaleString()}
function setText(id,value){el(id).textContent=String(value)}
