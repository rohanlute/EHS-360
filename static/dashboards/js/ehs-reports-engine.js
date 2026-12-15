/* I-Care EHS reports – shared engine: report cards (full screen / download / info) + XLSX export.
   Needs SheetJS (cdnjs xlsx 0.18.5) loaded before this file; falls back to CSV if missing. */
(function(){
const reg={};
const pct=(a,b)=>b?Math.round(a/b*1000)/10:0;
const safe=n=>String(n).replace(/[\[\]:*?\/\\]/g,' ').slice(0,31);
const today=()=>new Date().toISOString().slice(0,10);
function sum(list){const o={hazard:{total:0,closed:0,overdue:0,critical:0},injury:{total:0,closed:0,pending:0},inspection:{assigned:0,completed:0,findings:0}};
 list.forEach(d=>['hazard','injury','inspection'].forEach(m=>{for(const k in o[m])o[m][k]+=d[m][k]}));return o}
function save(file,sheets){
 if(window.XLSX){const wb=XLSX.utils.book_new(),used={};
  sheets.forEach(s=>{let n=safe(s.name),k=n,i=2;while(used[k])k=n.slice(0,27)+' '+i++;used[k]=1;
   const ws=XLSX.utils.aoa_to_sheet(s.rows);ws['!cols']=s.rows[0].map((_,c)=>({wch:Math.min(60,Math.max(...s.rows.map(r=>String(r[c]??'').length))+2)}));
   XLSX.utils.book_append_sheet(wb,ws,k)});XLSX.writeFile(wb,file+'.xlsx');return}
 const csv=sheets.map(s=>'# '+s.name+'\n'+s.rows.map(r=>r.map(v=>'"'+String(v).replaceAll('"','""')+'"').join(',')).join('\n')).join('\n\n');
 const a=document.createElement('a');a.href=URL.createObjectURL(new Blob([csv],{type:'text/csv'}));a.download=file+'.csv';a.click()}
function entryRows(d){const h=d.hazard,i=d.injury,n=d.inspection;return[['Module','Metric','Value'],
 ['Hazard','Total reported',h.total],['Hazard','Closed (incl. Closed Late)',h.closed],['Hazard','Overdue',h.overdue],['Hazard','Critical',h.critical],['Hazard','Closure rate %',pct(h.closed,h.total)],
 ['Injury','Total reported',i.total],['Injury','Closed',i.closed],['Injury','Pending (action plan / approval / closure)',i.pending],['Injury','Closure rate %',pct(i.closed,i.total)],
 ['Inspection','Assigned schedules',n.assigned],['Inspection','Completed submissions',n.completed],['Inspection','Open findings',n.findings],['Inspection','Execution rate %',pct(n.completed,n.assigned)]]}
function card(id,c){reg[id]=c;
 return `<section class="panel ehsr-card" id="${id}"><div class="ehsr-head"><div><h3>${c.title}</h3><p>${c.sub||''}</p></div>
 <div class="ehsr-tools"><button class="ehsr-btn" data-act="full" data-id="${id}" title="Full screen" aria-label="Full screen">⛶</button>
 <button class="ehsr-btn" data-act="dl" data-id="${id}" title="Download card with description" aria-label="Download card">⤓</button>
 <button class="ehsr-btn" data-act="info" data-id="${id}" title="About this card" aria-label="Card information">ⓘ</button></div></div>
 <div class="ehsr-info" hidden>${c.desc}</div><div>${c.body}</div></section>`}
function moduleCards(p,d,scope){const h=d.hazard,i=d.injury,n=d.inspection;
 const mk=(k,title,sub,val,cls,rows,desc,src)=>card(p+'-'+k,{title,sub,source:src,scope,desc:`<b>${title} – ${scope}.</b> ${desc}`,
  rows:[['Metric','Value'],...rows.map(r=>[r[0],r[1]]),['Rate %',val]],
  body:`<div class="ehsr-big">${val}%</div><div class="bartrack" style="height:12px;margin:10px 0"><div class="barfill ${cls}" style="width:${val}%"></div></div>`+rows.map(r=>`<div class="legendrow"><span>${r[0]}</span><b>${r[1]}</b></div>`).join('')});
 return `<div class="grid3">`+
 mk('hazard','Hazard','Report to closure',pct(h.closed,h.total),'',[['Total reported',h.total],['Closed (incl. Closed Late)',h.closed],['Overdue',h.overdue]],
  'Rate = (Closed + Closed Late) ÷ total hazards reported. Overdue uses the computed effective status (past action deadline, not closed).','Hazard, HazardActionItem')+
 mk('injury','Injury','Report to closure',pct(i.closed,i.total),'amber',[['Total reported',i.total],['Closed',i.closed],['Pending closure chain',i.pending]],
  'Rate = Closed ÷ total injury records. Pending = Action Plan Pending + Pending Approval + Pending Close, matching the Overdue mapping used by the global Status filter.','Incident, IncidentActionItem')+
 mk('inspection','Inspection execution','Schedule to submission',pct(n.completed,n.assigned),'teal',[['Completed submissions',n.completed],['Assigned schedules',n.assigned],['Open findings',n.findings]],
  'Rate = InspectionSubmission count ÷ InspectionSchedule count. A schedule alone is never counted as an inspection conducted. Open findings come from InspectionFinding.','InspectionSchedule, InspectionSubmission, InspectionFinding')+`</div>`}
document.addEventListener('click',e=>{const b=e.target.closest('[data-act]');if(!b)return;
 if(b.dataset.act==='retry'){load(EHSR.params);return}
 const id=b.dataset.id,el=document.getElementById(id),c=reg[id];
 if(b.dataset.act==='info'){const i=el.querySelector('.ehsr-info');i.hidden=!i.hidden;b.classList.toggle('on',!i.hidden)}
 if(b.dataset.act==='full'){const on=el.classList.toggle('ehsr-full');b.textContent=on?'✕':'⛶';document.body.style.overflow=on?'hidden':''}
 if(b.dataset.act==='dl'&&c)save(id+'_'+today(),[{name:'About',rows:[['Card',c.title],['Scope',c.scope||''],['Description',el.querySelector('.ehsr-info').textContent],['Source models',c.source||''],['Generated',today()]]},{name:'Data',rows:c.rows}])});
document.addEventListener('keydown',e=>{if(e.key!=='Escape')return;const f=document.querySelector('.ehsr-full');if(f){f.classList.remove('ehsr-full');f.querySelector('[data-act=full]').textContent='⛶';document.body.style.overflow=''}});
const subs=[];
async function load(params={}){
 EHSR.params=params;const mounts=document.querySelectorAll('.ehsr-mount');mounts.forEach(m=>m.style.opacity='.5');
 try{let d;
  if(window.EHSR_URL){const q=new URLSearchParams();
   for(const k in params)[].concat(params[k]).forEach(v=>{if(v!==''&&v!=null)q.append(k,v)});
   const r=await fetch(window.EHSR_URL+'?'+q,{credentials:'same-origin',headers:{'X-Requested-With':'XMLHttpRequest'}});
   if(!r.ok)throw new Error('HTTP '+r.status);d=await r.json()}
  else d=window.EHSDEMO;
  EHSR.data=d;subs.forEach(f=>f(d))
 }catch(err){mounts.forEach(m=>m.innerHTML=`<div class="note">Could not load report data (${err.message}). <button class="btn" data-act="retry">Retry</button></div>`)}
 mounts.forEach(m=>m.style.opacity='')}
const onData=fn=>{subs.push(fn);if(EHSR.data)fn(EHSR.data)};
const empty='<div class="note">No records found for the selected scope.</div>';
window.EHSR={pct,sum,save,entryRows,card,moduleCards,today,load,onData,empty,params:{}};
document.addEventListener('DOMContentLoaded',()=>load());
})();