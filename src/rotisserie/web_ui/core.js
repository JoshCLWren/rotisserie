const el=id=>document.getElementById(id);
const h=x=>String(x==null?"":x).replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const link=(url,label)=>{try{const u=new URL(url);if(u.protocol!=="https:"||u.hostname!=="github.com")return h(label);return '<a href="'+h(u.href)+'" target="_blank" rel="noopener noreferrer">'+h(label)+'</a>'}catch{return h(label)}};
const gh=(ref)=>link("https://github.com/"+REPO+(String(ref).startsWith("pr:")?"/pull/":"/issues/")+String(ref).split(":")[1],ref);
const badge=(text,kind)=>'<span class="pill '+h(kind||"")+'"><span class="dot"></span>'+h(text)+'</span>';
const empty=(txt)=>'<div class="empty">'+h(txt)+'</div>';
const raw=(obj)=>'<pre class="raw">'+h(JSON.stringify(obj,null,2))+'</pre>';
const state={page:"overview",providers:[],queue:null,status:null,report:null,recap:null,doctor:null,catalogModels:[],mutating:false};
const modelCache=new Map();
const LOCAL=TOKEN!==null,JOB_KEY="rotisserie-web-job";
let modelRequestSeq=0;
let statusRequest=null;
const titles={overview:["Control room","Start work and monitor the factory."],queue:["Work queue","Which issues are ready and why others are waiting."],workers:["Workers","Real runs and active lease ownership."],outcomes:["Run history","What work was attempted, delivered or failed."],models:["Models","Browse real, provider-discovered model IDs."],settings:["Settings","Factory limits and priorities."],health:["Diagnostics","Find problems before assigning more workers."]};
function notice(message,error=false){const box=el("message");box.className="message visible"+(error?" error":"");box.textContent=message;}
async function request(path,body){const opt={headers:{"X-Rotisserie-Token":TOKEN}};if(body){opt.method="POST";opt.headers["Content-Type"]="application/json";opt.body=JSON.stringify(body)}const res=await fetch(path,opt);let data;try{data=await res.json()}catch{throw Error("The console did not return JSON.")}if(!res.ok)throw Error(data.error||"Request rejected");return data}
