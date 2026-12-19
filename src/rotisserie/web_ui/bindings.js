el("repository").textContent=REPO;el("all-merges").href="https://github.com/"+REPO+"/pulls?q=is%3Apr+is%3Amerged";el("nav").addEventListener("click",e=>{const b=e.target.closest("[data-view]");if(b)go(b.dataset.view)});
document.body.addEventListener("click",e=>{const b=e.target.closest("button");if(!b)return;
 if(b.dataset.goto)go(b.dataset.goto);
 if(b.dataset.cancel)act({operation:"cancel",target:b.dataset.cancel},b);
 if(b.dataset.explain)explain(b.dataset.explain);
 if(b.dataset.prioritize){
  const item=b.closest(".item");if(!item)return;
  const existing=item.querySelector(".priority-inline");if(existing){existing.remove();return;}
  item.insertAdjacentHTML("beforeend",'<div class="priority-inline"><label for="priority-'+h(b.dataset.prioritize)+'">Priority</label><select id="priority-'+h(b.dataset.prioritize)+'"><option value="critical">Critical</option><option value="high" selected>High</option><option value="medium">Medium</option><option value="low">Low</option><option value="none">None</option></select><button class="button small" data-priority-apply="'+h(b.dataset.prioritize)+'">Save priority</button></div>');
 }
 if(b.dataset.priorityApply){
  const select=el("priority-"+b.dataset.priorityApply);
  if(select)act({operation:"prioritize",target:"issue:"+b.dataset.priorityApply,level:select.value},b);
 }
 if(b.dataset.incidentStop&&window.confirm("End the incident on #"+b.dataset.incidentStop+"? Normal intake resumes."))act({operation:"incident_stop",issue:"issue:"+b.dataset.incidentStop},b);
 if(b.dataset.prInspect)inspectPr(b.dataset.prInspect);
 if(b.dataset.itemRead)itemRead(b.dataset.itemRead);
 if(b.dataset.switchOn)act(switchBody(b,true,""),b);
 if(b.dataset.switchOff){
  const box=b.parentElement,open=box.querySelector(".switch-form");if(open){open.remove();return;}
  box.insertAdjacentHTML("beforeend",'<div class="priority-inline switch-form"><input aria-label="Reason for turning off" maxlength="180" placeholder="Reason (required)"><button class="button small danger"'+switchAttrs(b.dataset.provider,b.dataset.model)+' data-switch-apply="1">Confirm turn off</button></div>');
 }
 if(b.dataset.switchApply){
  const reason=b.parentElement.querySelector("input").value.trim();
  if(!reason){notice("Give a reason before turning it off.",true);return}
  if(window.confirm("Turn off "+(b.dataset.model?"model "+b.dataset.model:"provider "+b.dataset.provider)+"? The next dispatcher tick skips it. Running work continues.\nReason: "+reason))act(switchBody(b,false,reason),b);
 }
 if(b.dataset.choose){go("overview");el("work-kind").value="issue";el("target-number").value=b.dataset.choose;preview();}
 if(b.dataset.useModel){const selected=b.dataset.useModel;el("provider").value=el("catalog-provider").value;go("overview");loadModelOptions().then(()=>{if([...el("model").options].some(o=>o.value===selected&&!o.disabled))el("model").value=selected;preview()});}
 if(b.dataset.saveSetting){const x=document.querySelector('[data-setting-name="'+b.dataset.saveSetting+'"]');if(x)act({operation:"settings",name:b.dataset.saveSetting,value:x.value},b)}
});
el("launcher").addEventListener("submit",e=>{e.preventDefault();if(state.mutating||el("model").disabled)return;const kind=el("work-kind").value;const number=el("target-number").value;if(kind!=="next"&&(!/^[1-9][0-9]*$/.test(number))){notice("Enter a valid issue or PR number.",true);return}const data={operation:"run",provider:el("provider").value,model:el("model").value||"auto",target:kind==="next"?"":target(),action:kind==="pr"?el("action").value:"advance",force:el("force").checked,exact:el("exact").checked&&!!el("model").value&&el("model").value!=="auto",take_over:el("take-over").checked};if(el("slot").value)data.slot=Number(el("slot").value);const refused=refusedModel(data);if(refused){notice(refused,true);return}act(data,el("launch"))});
["provider","model","work-kind","target-number","action","slot","force","exact","take-over"].forEach(id=>el(id).addEventListener("change",()=>{preview();if(id==="provider")loadModelOptions()}));
el("model").addEventListener("input",preview);el("target-number").addEventListener("input",preview);
const fresh=fn=>()=>{forceFresh=true;try{return fn()}finally{forceFresh=false}};
el("refresh").onclick=()=>refresh(true);el("recap-refresh").onclick=fresh(loadRecap);el("turning-refresh").onclick=fresh(loadTurning);el("heal-refresh").onclick=fresh(loadHeal);el("queue-refresh").onclick=fresh(loadQueue);el("workers-refresh").onclick=fresh(loadStatus);el("leases-refresh").onclick=fresh(loadLeases);el("outcomes-refresh").onclick=fresh(loadOutcomes);el("models-refresh").onclick=fresh(()=>{modelCache.clear();drop(["providers","models"]);return loadProviders()});el("doctor-refresh").onclick=fresh(loadDoctor);el("queue-filter").oninput=renderQueue;el("queue-state").onchange=renderQueue;el("stats-window").onchange=loadStats;el("catalog-provider").onchange=loadCatalog;el("model-search").oninput=renderCatalog;el("view-plan").onclick=()=>showPlan(el("view-plan"));
el("pr-select").onclick=()=>{const number=el("pr-number").value;if(!/^[1-9][0-9]*$/.test(number)){notice("Enter a valid PR number.",true);return}go("overview");el("work-kind").value="pr";el("target-number").value=number;preview()};
el("pr-sync").onclick=()=>{const number=el("pr-number").value;if(!/^[1-9][0-9]*$/.test(number)){notice("Enter a valid PR number.",true);return}act({operation:"sync",target:"pr:"+number},el("pr-sync"))};
el("main-checks").onclick=async()=>{el("pr-inspector").innerHTML=empty("Reading checks on main…");try{el("pr-inspector").innerHTML=renderChecks(ok(await get("checks",{target:"main"})))}catch(err){el("pr-inspector").innerHTML=empty(err.message)}};
el("incidents-refresh").onclick=fresh(loadIncidents);
el("pr-allow-self-review").onclick=()=>{const number=el("pr-number").value;if(!/^[1-9][0-9]*$/.test(number)){notice("Enter a valid PR number.",true);return}if(window.confirm("Let the model that wrote PR #"+number+"'s current head review it?\nThis adds factory:allow-self-review as you, for this head only. Every other merge gate still applies."))act({operation:"allow_self_review",target:"pr:"+number},el("pr-allow-self-review"))};
el("pr-approve").onclick=()=>{const number=el("pr-number").value;if(!/^[1-9][0-9]*$/.test(number)){notice("Enter a valid PR number.",true);return}const model=(window.prompt("Reviewer model id (must differ from the head author):","opencode-go/subq-savant-1.4-free")||"").trim();if(!model){notice("Give a reviewer model id.",true);return}const note=(window.prompt("Review note (optional). The head SHA is added automatically.")||"").trim();act({operation:"approve",target:"pr:"+number,model,note},el("pr-approve"))};
el("pr-close").onclick=()=>{const number=el("pr-number").value;if(!/^[1-9][0-9]*$/.test(number)){notice("Enter a valid PR number.",true);return}const reason=(window.prompt("Why close PR #"+number+"? The reason is posted as the closing comment, and the issue it delivers closes as not planned.")||"").trim();if(!reason){notice("Give a reason before closing.",true);return}if(window.confirm("Close PR #"+number+" and the issue it delivers?\nReason: "+reason))act({operation:"close",target:"pr:"+number,reason},el("pr-close"))};el("pr-reopen").onclick=()=>{const number=el("pr-number").value;if(!/^[1-9][0-9]*$/.test(number)){notice("Enter a valid PR number.",true);return}if(window.confirm("Reopen PR #"+number+"?\nThis releases its self-heal park, resets its no-progress attempts, reopens the pull request and returns its labels to factory/factory:review/factory:unowned."))act({operation:"reopen",target:"pr:"+number},el("pr-reopen"))};
