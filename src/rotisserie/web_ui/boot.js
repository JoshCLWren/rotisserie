setInterval(()=>{if(!document.hidden&&!state.mutating&&(state.page==="overview"||state.page==="workers"))loadStatus()},30000);
setInterval(()=>{for(const x of document.querySelectorAll(".asof"))x.textContent=ago(Number(x.dataset.at))},15000);
document.addEventListener("visibilitychange",()=>{if(!document.hidden&&!state.mutating)refresh()});
const watcher=window.IntersectionObserver?new IntersectionObserver(rows=>{for(const r of rows)if(r.isIntersecting&&!seen.has(r.target.id)){seen.add(r.target.id);lazy[r.target.id]()}}):null;
for(const id in lazy)if(watcher)watcher.observe(el(id));else{seen.add(id);lazy[id]()}
resumeJob();loadProviders();refresh();preview();
