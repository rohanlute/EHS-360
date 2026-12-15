(function(){
const E=window.EHSR;
const HEAD=['Hazards','Hazards closed','Hazards overdue','Injuries','Injuries closed','Injuries pending','Inspections assigned','Inspections done','Open findings'];
const rows=(label,obj)=>[[label,...HEAD],...Object.entries(obj).map(([n,e])=>[n,e.hazard.total,e.hazard.closed,e.hazard.overdue,
  e.injury.total,e.injury.closed,e.injury.pending,e.inspection.assigned,e.inspection.completed,e.inspection.findings])];

E.onData(d=>{if(!d)return;document.getElementById('reportCards').innerHTML=E.moduleCards('ov',d.overall,'Overall');});

document.addEventListener('click',ev=>{
  const b=ev.target.closest('[data-report]'), d=E.data;
  if(!b||!d)return;
  const type=b.dataset.report;
  let sheets;
  if(type==='plant') sheets=Object.entries(d.plants).map(([name,e])=>({name,rows:E.entryRows(e)}));
  else if(type==='dept') sheets=[{name:'Departments',rows:rows('Department',d.depts)}];
  else sheets=[{name:'Overall',rows:E.entryRows(d.overall)}];
  if(sheets.length) E.save(type+'_report_'+E.today(),sheets);
});
})();