/* Live summaries + info / image download / full screen on the chart and table cards. Load after the reports engine. */
(function(){
const E=window.EHSR, root=document.querySelector('.ehs-dash');
if(!root)return;
const monthName=m=>new Date(m+'-01T00:00:00').toLocaleString('en',{month:'short',year:'numeric'});
const sum=list=>list.reduce((a,b)=>a+b,0);
const pc=(n,t)=>t?Math.round(n/t*100):0;
const top=(list,val)=>list.reduce((best,x)=>!best||val(x)>val(best)?x:best,null);
const NONE='No records for the selected filters.';
const largest=(rows,name,val,say)=>{const t=sum(rows.map(val));return t?say(top(rows,val),t,name,val):NONE;};

/* key: [description, summary built from the live data] */
const INFO={
 donut:['Hazard, injury and inspection records matching the filters.',d=>{const r=Object.entries(d.activity_mix),t=sum(r.map(x=>x[1]));if(!t)return NONE;
   const h=top(r,x=>x[1]);return `${h[0]} has the most records: ${h[1]} of ${t} (${pc(h[1],t)}%). ${r.filter(x=>x!==h).map(x=>x.join(' ')).join(', ')}.`;}],
 barsOpenClosed:['Records in each status. Select a module under Activity to see its own statuses.',d=>largest(d.matrix.rows,null,x=>x.total,
   (h,t)=>`${h.label} is the largest status with ${h.total} of ${t} records (${pc(h.total,t)}%).`)],
 trend:['Last 12 months. Hazards and injuries by incident date, inspections by submission date.',d=>{const t=d.trend;
   const m=t.labels.map((l,i)=>({l,n:t.hazards[i]+t.injuries[i]+t.inspections[i]})),total=sum(m.map(x=>x.n));if(!total)return NONE;
   const h=top(m,x=>x.n),now=m[m.length-1];return `${total} records in 12 months. Busiest month: ${monthName(h.l)} (${h.n}). ${monthName(now.l)} so far: ${now.n}.`;}],
 riskDist:['Hazards grouped by severity.',d=>largest(d.risk,null,x=>x.count,(h,t)=>`Most hazards are ${h.label} severity: ${h.count} of ${t} (${pc(h.count,t)}%).`)],
 plantLoad:['Open, In Progress and Overdue items for each plant (top 12).',d=>largest(d.plant_load,null,x=>x.open,
   (h,t)=>`${h.name} has the highest open actions: ${h.open}, of which ${h.overdue} are overdue. All plants shown: ${t} open, ${sum(d.plant_load.map(x=>x.overdue))} overdue.`)],
 deptLoad:['Open, In Progress and Overdue items by department.',d=>largest(d.dept_load,null,x=>x.open,
   (h,t)=>`${h.name} has the most pending actions: ${h.open}, of which ${h.overdue} are overdue. Departments shown: ${t} pending, ${sum(d.dept_load.map(x=>x.overdue))} overdue.`)],
 aging:['Pending items by age, from the incident date (scheduled date for inspections).',d=>largest(d.aging,null,x=>x.count,
   (h,t)=>`Most pending items are ${h.label} old: ${h.count} of ${t} (${pc(h.count,t)}%).`)],
 heatmap:['Closed records as a percentage of records dated in each month, by plant.',d=>{
   const r=d.heatmap.rows.map(p=>{const v=p.values.filter(x=>x!=null);return v.length?{name:p.name,avg:Math.round(sum(v)/v.length)}:null;}).filter(Boolean);
   if(!r.length)return NONE;const hi=top(r,x=>x.avg),lo=top(r,x=>-x.avg);
   return r.length>1?`Average monthly closure is highest at ${hi.name} (${hi.avg}%) and lowest at ${lo.name} (${lo.avg}%).`:`${hi.name} averages ${hi.avg}% monthly closure.`;}],
 actionsTable:['Up to 6 records in each tab.',d=>{const o=d.tables.overdue||[],h=o[0];
   return h?`Oldest overdue item: ${h.ref} at ${h.plant}, ${h.age} days old.`:'No overdue items.';}]
};
const KPI={'Total EHS':'All hazard, injury and inspection records matching the filters.','Open':'Hazards and injuries Reported, inspections Scheduled.',
 'In Progress':'Hazards with action assigned, injuries under investigation, inspections in progress.','Closed':'Hazards Closed Late, injuries and inspections Closed.',
 'Overdue':'Items past their deadline, and injuries in the pending closure stages.','Others':'Records in any other status.'};

root.querySelectorAll('.card:not(.filter-card)').forEach(card=>{
  const key=Object.keys(INFO).find(k=>card.querySelector('#'+k));
  if(!key)return;
  card.dataset.card=key;
  const tools=document.createElement('div');
  tools.className='ehs-tools';
  tools.innerHTML=[['info','About this card'],['dl','Download'],['full','Full screen']]
    .map(([t,n])=>`<button type="button" data-tool="${t}" title="${n}" aria-label="${n}"></button>`).join('');
  card.querySelector('.ehs-charthead, .card-header').appendChild(tools);
  card.insertAdjacentHTML('beforeend','<div class="ehs-insight" aria-live="polite" hidden></div>');
});
E.onData(d=>{if(!d)return;root.querySelectorAll('[data-card]').forEach(c=>{
  try{c.querySelector('.ehs-insight').textContent=INFO[c.dataset.card][1](d);}catch(e){console.error(e);}});});

/* PNG of the card: title, chart and its description */
function downloadImage(card){
  const title=card.querySelector('h3').textContent.trim();
  if(!window.html2canvas)return alert('Image library did not load.');
  html2canvas(card,{scale:2,backgroundColor:'#ffffff',logging:false,onclone:(doc,el)=>{
    el.querySelector('.ehs-insight').hidden=false;
    el.style.animation='none';
    el.querySelectorAll('.ehs-tools,.ehs-badge,#plantViews').forEach(x=>x.remove());
  }}).then(cv=>{const a=document.createElement('a');a.href=cv.toDataURL('image/png');
    a.download=title.replace(/\W+/g,'_')+'_'+E.today()+'.png';document.body.appendChild(a);a.click();a.remove();});
}

root.addEventListener('click',e=>{
  const b=e.target.closest('[data-tool]');if(!b)return;
  const card=b.closest('[data-card]'),tool=b.dataset.tool;
  if(tool==='dl')return downloadImage(card);
  if(tool==='full'){const on=card.classList.toggle('ehs-full');document.body.style.overflow=on?'hidden':'';return;}
  const text=card.querySelector('.ehs-insight');text.hidden=!text.hidden;
});
document.addEventListener('keydown',e=>{
  const c=e.key==='Escape'&&root.querySelector('.ehs-full');
  if(c)c.querySelector('[data-tool=full]').click();
});

/* hover details for the heatmap and KPI cards (charts have their own) */
const tip=document.createElement('div');tip.className='ehs-tip';tip.hidden=true;document.body.appendChild(tip);
function text(t){
  const cell=t.closest('.ehs-heat > div'),d=E.data;
  if(cell&&d){const i=Array.from(cell.parentNode.children).indexOf(cell),cols=d.heatmap.months.length+1,row=Math.floor(i/cols)-1,col=i%cols-1;
    if(row<0||col<0)return '';const r=d.heatmap.rows[row],v=r.values[col];
    return `${r.name}\n${monthName(d.heatmap.months[col])}\n${v==null?'No records':'Closure: '+v+'%'}`;}
  const k=t.closest('.ehs-kpi');
  return k?KPI[k.querySelector('.ehs-kpi-top span').textContent]:'';
}
root.addEventListener('pointermove',e=>{
  const s=text(e.target);tip.hidden=!s;if(!s)return;
  tip.textContent=s;
  tip.style.left=Math.min(e.clientX+14,innerWidth-tip.offsetWidth-8)+'px';
  tip.style.top=Math.min(e.clientY+14,innerHeight-tip.offsetHeight-8)+'px';
});
root.addEventListener('pointerleave',()=>{tip.hidden=true;});
addEventListener('scroll',()=>{tip.hidden=true;},true);
})();