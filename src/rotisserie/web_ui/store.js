/* Panel reads persist in localStorage, keyed by repository, viewer and arguments. Seconds until each kind is stale: */
const TTL={status:90,leases:90,incident:120,why:120,heal:600,doctor:600,report:900,recap:900,outcomes:900,stats:60,settings:1800,providers:1800,models:3600};
const PANELS={status:()=>loadStatus(),leases:()=>loadLeases(),incident:()=>loadIncidents(),why:()=>loadQueue(),heal:()=>loadHeal(),doctor:()=>loadDoctor(),report:()=>loadReport(),recap:()=>loadRecap(),outcomes:()=>loadOutcomes(),stats:()=>loadStats(),settings:()=>loadSettings(),providers:()=>loadProviders()};
const KEEP="rotisserie:v1:",KEEP_ENTRY=400000,KEEP_TOTAL=2000000,pending=new Set();
let forceFresh=false,epoch=0;
const seen=new Set(),lazy={"overview-turning":()=>loadTurning(),"overview-recap":()=>loadRecap(),"overview-heal":()=>loadHeal()};
const viewer=()=>LOCAL?"local":window.hostedViewer?window.hostedViewer():"public";
const keyOf=(name,params)=>KEEP+REPO+":"+viewer()+":"+name+"?"+new URLSearchParams(Object.entries(params).sort());
const keyName=k=>k.slice(k.lastIndexOf(":")+1).split("?")[0];
function ours(){try{return Object.keys(localStorage).filter(k=>k.startsWith(KEEP+REPO+":"))}catch{return[]}}
function kept(key){try{const v=JSON.parse(localStorage.getItem(key)||"null");return v&&typeof v.got==="number"&&typeof v.at==="number"&&v.data&&typeof v.data==="object"?v:null}catch{return null}}
function keep(key,data){try{const blob=JSON.stringify({got:Date.now(),at:dataTime(data),data});if(blob.length>KEEP_ENTRY)return;const rows=ours().filter(k=>k!==key).map(k=>({k,got:(kept(k)||{got:0}).got,n:(localStorage.getItem(k)||"").length})).sort((a,b)=>a.got-b.got);let total=blob.length+rows.reduce((t,r)=>t+r.n,0);while(rows.length&&total>KEEP_TOTAL){const r=rows.shift();localStorage.removeItem(r.k);total-=r.n}localStorage.setItem(key,blob)}catch{}}
function drop(names,who){epoch++;for(const k of ours())if((!names||names.includes(keyName(k)))&&(!who||who(k.split(":")[3])))try{localStorage.removeItem(k)}catch{}}
window.rotisserieForget=()=>drop(null,v=>v!=="public"&&v!=="local");
function dataTime(d){const t=Date.parse(d.read_at||(d._source&&d._source.observed_at)||d.generated_at||d.published_at||"");return Number.isNaN(t)?Date.now():Math.min(t,Date.now())}
const asOf=d=>d&&d._at?'<div class="hint asof" data-at="'+d._at+'">'+h(ago(d._at))+'</div>':"";
function ago(at){const s=Math.max(0,Math.round((Date.now()-at)/1000)),n=s<60?[s,"second"]:s<7200?[Math.round(s/60),"minute"]:[Math.round(s/3600),"hour"];return "As of "+n[0]+" "+n[1]+(n[0]===1?"":"s")+" ago"}
const loading=(id,text,name,params={})=>{if(forceFresh||!viewer()||!kept(keyOf(name,params)))el(id).innerHTML=empty(text)};
const storable=d=>d&&!d.job&&!d.error&&typeof d.exit_code==="number"&&!/^(github_unavailable|invalid|timeout|unavailable|interrupted)$/.test(d.result||"");
async function fetchRead(name,params,fresh){const qs=new URLSearchParams(fresh?{...params,fresh:"1"}:params);return request("/api/"+name+(qs.size?"?"+qs:""))}
async function get(name,params={}){
 const fresh=forceFresh,since=epoch,stored=TTL[name]&&viewer()&&!("target" in params)&&!("background" in params),key=stored&&keyOf(name,params),hit=key&&!fresh&&kept(key);
 if(hit&&Date.now()-hit.got<TTL[name]*1000)return {...hit.data,_at:hit.at};
 if(hit&&PANELS[name]&&!pending.has(key)){pending.add(key);fetchRead(name,params,false).then(d=>{if(storable(d)&&since===epoch){keep(key,d);PANELS[name]()}}).catch(()=>{}).finally(()=>pending.delete(key));return {...hit.data,_at:hit.at}}
 const d=await fetchRead(name,params,fresh);
 if(key&&storable(d)&&since===epoch)keep(key,d);
 return {...d,_at:dataTime(d)};
}
const SWITCHED=["providers","models","why","doctor","stats"],AFFECTS={settings:["settings","why"],prioritize:["why","settings"],provider_switch:SWITCHED,model_switch:SWITCHED,backoffs_reset:SWITCHED,incident_start:["incident","why","status"],incident_stop:["incident","why","status"],estimate_neon:[],store_selftest:[],store_export:[]};
