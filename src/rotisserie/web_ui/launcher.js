function target(){const kind=el("work-kind").value;const number=el("target-number").value;return kind==="next"?"":kind+":"+number}
function preview(){const kind=el("work-kind").value;el("target-field").hidden=kind==="next";el("action-field").hidden=kind!=="pr";el("take-over").disabled=kind==="next";if(kind==="next")el("take-over").checked=false;const args=["rotisserie","factory","run",el("provider").value||"PROVIDER",el("model").value||"auto"];if(kind!=="next")args.push("--target",target()||kind+":NUMBER");if(kind==="pr"&&el("action").value!=="advance")args.push("--action",el("action").value);if(el("force").checked)args.push("--force");if(el("exact").checked&&el("model").value&&el("model").value!=="auto")args.push("--exact");if(el("take-over").checked)args.push("--take-over");if(el("slot").value)args.push("--slot",el("slot").value);args.push("--no-wait");el("command-preview").textContent=args.join(" ");el("force-hint").textContent=el("force").checked?"Override bypasses scheduler pacing and capacity limits, but not another active claim. Takeover is a separate explicit action.":"Normal scheduling respects factory limits and existing leases. Overrides never silently steal another worker's claim."}
async function refresh(fresh=false){
 const page=state.page,lazyLoaded=Object.keys(lazy).filter(id=>seen.has(id)).map(id=>lazy[id]);
 const loads={overview:[loadStatus,loadReport,loadDoctor,loadQueue,...lazyLoaded],queue:[loadQueue,loadIncidents],workers:[loadStatus,loadLeases],outcomes:[loadOutcomes,loadStats],models:[loadCatalog],settings:[loadSettings],health:[loadDoctor]}[page]||[];
 el("refresh").disabled=true;el("refresh").classList.add("is-loading");
 forceFresh=fresh===true;
 try{
  const running=loads.map(load=>load());
  forceFresh=false;
  await Promise.all(running);
 }finally{el("refresh").disabled=false;el("refresh").classList.remove("is-loading")}
}
function go(page){if(!titles[page])return;state.page=page;document.querySelectorAll(".view").forEach(x=>x.classList.toggle("active",x.id===page));document.querySelectorAll(".nav").forEach(x=>x.classList.toggle("active",x.dataset.view===page));setText("page-title",titles[page][0]);setText("page-sub",titles[page][1]);window.scrollTo({top:0,behavior:"smooth"});refresh()}
