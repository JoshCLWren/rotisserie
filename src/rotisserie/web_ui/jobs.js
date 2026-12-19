const sleep=ms=>new Promise(r=>setTimeout(r,ms));
const secs=v=>{const s=Math.round(Number(v)||0);return s<60?s+" s":Math.floor(s/60)+" min "+String(s%60).padStart(2,"0")+" s"};
function remember(job,kind){try{sessionStorage.setItem(JOB_KEY,JSON.stringify({job,kind}))}catch{}}
function forget(){try{sessionStorage.removeItem(JOB_KEY)}catch{}}
function recalled(){try{const v=JSON.parse(sessionStorage.getItem(JOB_KEY)||"null");return v&&typeof v.job==="string"&&typeof v.kind==="string"?v:null}catch{return null}}
function stepRows(view){const rows=[];for(const s of (view&&view.steps)||[]){const last=rows[rows.length-1];if(last&&s.phase===last.phase&&s.total!=null&&last.total!=null)rows[rows.length-1]=s;else rows.push(s)}return rows}
function renderSteps(view){
 const rows=stepRows(view),running=view.state==="running";
 return '<div class="info">'+(running?"Working for ":"Finished in ")+h(secs(view.elapsed))+(running?". The command keeps running if you leave or reload this page.":"")+'</div>'+(rows.map((s,i)=>'<div class="plan-row'+(s.error?" step-error":"")+'">'+(running&&i===rows.length-1?'<span class="step-live"></span>':"")+h(s.step)+(s.url?" · "+link(s.url,"GitHub run"):"")+'<span class="meta"> · '+h(secs(s.at))+'</span></div>').join("")||'<div class="plan-row"><span class="step-live"></span>Starting the factory command…</div>');
}
function stepLog(){const v=state.lastJob;return v&&(v.steps||[]).length?'<details class="plan-details"><summary>'+h(stepRows(v).length)+' steps in '+h(secs(v.elapsed))+'</summary>'+renderSteps(v)+'</details>':""}
async function send(body,label){const data=await request("/api/command",body);return data.job?track(data,body.operation,label):data}
async function track(view,kind,label){
 const box=/^unstick/.test(kind)?el("unstick-plan"):null,job=view.job;
 let misses=0;
 if(box)state.panel=job;
 if(kind!=="estimate_neon")remember(job,kind);
 try{
  for(;;){
   if(box&&state.panel!==job)return {superseded:true};
   state.lastJob=view;
   const rows=stepRows(view),last=rows[rows.length-1];
   el("operation-status").textContent=label+"… "+secs(view.elapsed)+(last?" · "+last.step:"");
   if(box)box.innerHTML=renderSteps(view);
   if(view.state!=="running")break;
   await sleep(1000);
   try{view=await request("/api/jobs/"+encodeURIComponent(view.job));misses=0}
   catch(err){if(++misses>=3||/no longer known/.test(err.message))throw err}
  }
 }finally{const saved=recalled();if(saved&&saved.job===job)forget()}
 if(view.state==="failed")throw Error((view.result&&view.result.error)||"The factory command failed.");
 return view.result||{};
}
async function resumeJob(){
 const saved=LOCAL&&recalled();if(!saved)return;
 let view;try{view=await request("/api/jobs/"+encodeURIComponent(saved.job))}catch{forget();return}
 if(saved.kind==="unstick-plan")showPlan(el("view-plan"),view);
 else act({operation:saved.kind},saved.kind==="unstick"?el("unstick"):null,view);
}
