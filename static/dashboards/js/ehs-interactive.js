/* Combined EHS Dashboard: info, download and full screen on every card,
   working the same way as the other dashboards. Replaces the old ehs-interactive.js.
   Load after the reports engine. */
(function () {
'use strict';
const E = window.EHSR, root = document.querySelector('.ehs-dash');
if (!root) return;

const $ = (s, r = document) => r.querySelector(s);
const $$ = (s, r = document) => Array.from(r.querySelectorAll(s));
const clean = s => String(s || '').replace(/\s+/g, ' ').trim();
const slug = s => s.toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-|-$/g, '');
const num = el => parseInt(String(el ? el.textContent : '').replace(/\D/g, ''), 10) || 0;
const monthName = m => new Date(m + '-01T00:00:00').toLocaleString('en', { month: 'short', year: 'numeric' });
const sum = list => list.reduce((a, b) => a + b, 0);
const pc = (n, t) => (t ? Math.round(n / t * 100) : 0);
const top = (list, val) => list.reduce((best, x) => (!best || val(x) > val(best) ? x : best), null);
const NONE = 'No records for the selected filters.';
const DASH_TITLE = 'Combined EHS Dashboard';
const CHART_IDS = ['donut', 'barsOpenClosed', 'trend', 'riskDist', 'plantLoad', 'deptLoad', 'aging', 'hazardCategory'];
const D = () => window.EHSDEMO || (E && E.data) || null; // latest dashboard data

const largest = (rows, val, say) => { const t = sum(rows.map(val)); return t ? say(top(rows, val), t) : NONE; };

/* key: [description, summary built from the live data] */
const INFO = {
  donut: ['Hazard, injury and inspection records matching the filters. Click a slice to filter by activity.', d => {
    const r = Object.entries(d.activity_mix), t = sum(r.map(x => x[1]));
    if (!t) return NONE;
    const h = top(r, x => x[1]);
    return `${h[0]} has the most records: ${h[1]} of ${t} (${pc(h[1], t)}%). ${r.filter(x => x !== h).map(x => x.join(' ')).join(', ')}.`;
  }],
  barsOpenClosed: ['Records in each status. Select a module under Activity to see its own statuses. Click a bar to filter.',
    d => largest(d.matrix.rows, x => x.total,
      (h, t) => `${h.label} is the largest status with ${h.total} of ${t} records (${pc(h.total, t)}%).`)],
  trend: ['Monthly records for the selected dates, or the last 12 months. Hazards and injuries by incident date, inspections by submission date.', d => {
    const t = d.trend;
    const m = t.labels.map((l, i) => ({ l, n: t.hazards[i] + t.injuries[i] + t.inspections[i] })), total = sum(m.map(x => x.n));
    if (!total) return NONE;
    const h = top(m, x => x.n), now = m[m.length - 1];
    return `${total} records over ${m.length} month(s). Busiest month: ${monthName(h.l)} (${h.n}). Latest month, ${monthName(now.l)}: ${now.n}.`;
  }],
  riskDist: ['Hazards grouped by severity.',
    d => largest(d.risk, x => x.count, (h, t) => `Most hazards are ${h.label} severity: ${h.count} of ${t} (${pc(h.count, t)}%).`)],
  hazardCategory: ['Hazards grouped by category. Click a bar to open the list.',
    d => largest(d.hazard_category || [], x => x.count,
      (h, t) => `${h.label} is the top category with ${h.count} of ${t} hazards (${pc(h.count, t)}%). All categories: ${d.hazard_category.map(x => `${x.label} ${x.count}`).join(', ')}.`)],
  plantLoad: ['Open, In Progress and Overdue items for each plant (top 12). Click a plant to filter.',
    d => largest(d.plant_load, x => x.open,
      (h, t) => `${h.name} has the highest open actions: ${h.open}, of which ${h.overdue} are overdue. All plants shown: ${t} open, ${sum(d.plant_load.map(x => x.overdue))} overdue.`)],
  deptLoad: ['Open, In Progress and Overdue items by department. Click a department to filter.',
    d => largest(d.dept_load, x => x.open,
      (h, t) => `${h.name} has the most pending actions: ${h.open}, of which ${h.overdue} are overdue. Departments shown: ${t} pending, ${sum(d.dept_load.map(x => x.overdue))} overdue.`)],
  aging: ['Pending items by age, from the incident date (scheduled date for inspections).',
    d => largest(d.aging, x => x.count, (h, t) => `Most pending items are ${h.label} old: ${h.count} of ${t} (${pc(h.count, t)}%).`)],
  heatmap: ['Closed records as a percentage of records dated in each month, by plant.', d => {
    const r = d.heatmap.rows.map(p => { const v = p.values.filter(x => x != null); return v.length ? { name: p.name, avg: Math.round(sum(v) / v.length) } : null; }).filter(Boolean);
    if (!r.length) return NONE;
    const hi = top(r, x => x.avg), lo = top(r, x => -x.avg);
    return r.length > 1
      ? `Average monthly closure is highest at ${hi.name} (${hi.avg}%) and lowest at ${lo.name} (${lo.avg}%).`
      : `${hi.name} averages ${hi.avg}% monthly closure.`;
  }],
  actionsTable: ['Up to 6 records in each tab: Pending, Overdue and Recent.', d => {
    const o = d.tables.overdue || [], h = o[0];
    return h ? `Oldest overdue item: ${h.ref} at ${h.plant}, ${h.age} days old.` : 'No overdue items.';
  }],
};

const KPI = {
  'Total EHS': 'All hazard, injury and inspection records matching the filters.',
  'Open': 'Hazards and injuries Reported, inspections Scheduled.',
  'In Progress': 'Hazards with action assigned, injuries under investigation, inspections in progress.',
  'Closed': 'Hazards Closed Late, injuries and inspections Closed.',
  'Overdue': 'Items past their deadline, and injuries in the pending closure stages.',
  'Others': 'Records in any other status.',
};

function kpiSummary(label, n, d) {
  if (!d) return NONE;
  if (label === 'Total EHS') {
    const m = d.activity_mix || {};
    return `${n} records in total: ${Object.entries(m).map(x => x.join(' ')).join(', ')}.`;
  }
  const t = (d.kpis || {}).total || 0;
  return `${n} of ${t} records (${pc(n, t)}%).`;
}

/* ---------- styles ---------- */
document.head.insertAdjacentHTML('beforeend', `<style>
.ehs-dash .ehs-tools button.on{background:#007bff;border-color:#007bff;color:#fff}
.ehs-dash .ehs-kpi{position:relative}
.ehs-dash .ehs-kpi .ehs-tools{position:absolute;right:8px;bottom:8px;margin:0;opacity:0;transition:opacity .15s;z-index:3}
.ehs-dash .ehs-kpi .ehs-tools button{width:28px;height:28px}
.ehs-dash .ehs-kpi:hover .ehs-tools,.ehs-dash .ehs-kpi:focus-within .ehs-tools,.ehs-dash .ehs-kpi.ehs-full .ehs-tools{opacity:1}
@media(hover:none){.ehs-dash .ehs-kpi .ehs-tools{opacity:1}}
.ehs-dash .ehs-insight{font-weight:500;color:#212529}
.ehs-dash .ehs-insight[hidden]{display:none}
.ehs-dash .ehs-insight .a{color:#6c757d;font-weight:400;margin-bottom:4px}
.ehs-dash .ehs-insight .s{font-weight:600}
.ehs-dash .ehs-kpi .ehs-insight{margin:8px 0 0;padding:8px 10px}
.ehs-back{position:fixed;inset:0;background:rgba(0,0,0,.5);z-index:1990}
.ehs-dash .ehs-full{inset:5vh 5vw;padding:20px 24px}
.ehs-dash .ehs-full :is(#donut,#barsOpenClosed,#trend,#riskDist,#plantLoad,#deptLoad,#aging,#hazardCategory){height:58vh!important}
.ehs-dash .ehs-kpi.ehs-full{inset:25vh 20vw;display:flex;flex-direction:column;justify-content:center}
.ehs-dash .ehs-kpi.ehs-full strong{font-size:64px!important}
.ehs-dlwrap{position:fixed;left:-10000px;top:0;background:#fff}
.ehs-dlhead{padding:12px 18px;background:linear-gradient(135deg,#007bff,#17a2b8);color:#fff;font-weight:700;display:flex;justify-content:space-between;gap:16px}
.ehs-dlfoot{padding:14px 18px 16px;background:#f8f9fa;border-top:3px solid #007bff;color:#212529}
.ehs-dlfoot b{display:block;font-size:12px;letter-spacing:.05em;text-transform:uppercase;color:#007bff;margin-top:8px}
.ehs-dlfoot b:first-child{margin-top:0}
.ehs-dlfoot p{margin:3px 0 0;line-height:1.55}
.ehs-dlfoot small{display:block;margin-top:10px;color:#6c757d}
.ehs-toast{position:fixed;bottom:22px;left:50%;transform:translateX(-50%);background:#343a40;color:#fff;padding:10px 18px;border-radius:6px;font-weight:600;z-index:3500}
.ehs-dash #hazardCategoryCard.ehs-full{display:flex;flex-direction:column;overflow-y:auto}
.ehs-dash #hazardCategoryCard.ehs-full>.ehs-charthead{flex:0 0 auto}
.ehs-dash #hazardCategoryCard.ehs-full>.card-body{flex:1 0 260px;display:flex;flex-direction:column;min-height:260px}
.ehs-dash #hazardCategoryCard.ehs-full #hazardCategory{flex:1 1 0;height:auto!important;min-height:0;overflow:hidden}
.ehs-dash #hazardCategoryCard.ehs-full>.ehs-insight{flex:0 0 auto;max-height:22vh;overflow-y:auto;margin:8px 0 0}
</style>`);

/* ---------- helpers ---------- */
function toast(msg) {
  const t = document.createElement('div');
  t.className = 'ehs-toast';
  t.textContent = msg;
  document.body.appendChild(t);
  setTimeout(() => t.remove(), 2200);
}

// the filters currently chosen on the page, skipping the ones left on "All"
function filtersText() {
  const out = [];
  $$('#globalFilters .ehs-field').forEach(f => {
    const lab = f.querySelector(':scope > label');
    const lbl = $('.lbl', f), sel = $('select', f), inp = $('input[type=date]', f);
    let v = '';
    if (lbl) v = clean(lbl.textContent);
    else if (sel) v = clean((sel.options[sel.selectedIndex] || {}).text);
    else if (inp) v = inp.value;
    v = v.replace(/\s*\(\d+\)$/, '');
    if (!lab || !v || /^All\b/i.test(v)) return;
    out.push(`${clean(lab.textContent)}: ${v}`);
  });
  return out.length ? out.join('; ') : 'None (all data)';
}

const TOOLS = '<div class="ehs-tools">' +
  [['info', 'About this card'], ['dl', 'Download'], ['full', 'Full screen']]
    .map(([t, n]) => `<button type="button" data-tool="${t}" title="${n}" aria-label="${n}"></button>`).join('') + '</div>';
const INSIGHT = '<div class="ehs-insight" aria-live="polite" hidden><div class="a"></div><div class="s"></div></div>';

const box = card => $('.ehs-insight', card);

function fill(card) {
  const cfg = card._ehs, b = box(card);
  let s;
  try { s = cfg.summary(); } catch (e) { console.error(e); s = NONE; }
  $('.a', b).textContent = cfg.about;
  $('.s', b).textContent = s;
}

function info(card, force) {
  const b = box(card), show = force != null ? force : b.hidden;
  if (show) fill(card);
  b.hidden = !show;
  const btn = $('[data-tool=info]', card);
  if (btn) btn.classList.toggle('on', show);
}

/* ---------- attach tools to the chart and table cards ---------- */
root.querySelectorAll('.card:not(.filter-card)').forEach(card => {
  const key = Object.keys(INFO).find(k => card.querySelector('#' + k));
  if (!key) return;
  card.dataset.card = key;
  card._ehs = {
    title: clean(card.querySelector('h3').textContent),
    about: INFO[key][0],
    summary: () => { const d = D(); return d ? INFO[key][1](d) : NONE; },
  };
  card.querySelector('.ehs-charthead, .card-header').insertAdjacentHTML('beforeend', TOOLS);
  card.insertAdjacentHTML('beforeend', INSIGHT);
});

/* ---------- number cards are redrawn on every refresh, so decorate them again each time ---------- */
let back = null;
const kp = $('#kpis');
function decorateKPIs() {
  $$('.ehs-kpi', kp).forEach(card => {
    if (card._ehs) return;
    const label = clean($('.ehs-kpi-top span', card).textContent);
    card.dataset.card = 'kpi';
    card._ehs = {
      title: label,
      about: KPI[label] || '',
      summary: () => kpiSummary(label, num($('strong', card)), D()),
    };
    card.insertAdjacentHTML('beforeend', TOOLS + INSIGHT);
  });
  if (back && !$('.ehs-full', root)) { back.remove(); back = null; document.body.style.overflow = ''; }
}
if (kp) {
  new MutationObserver(decorateKPIs).observe(kp, { childList: true });
  decorateKPIs();
}

// keep an open description up to date after each refresh
if (E && E.onData) {
  E.onData(d => {
    if (!d) return;
    $$('[data-card]', root).forEach(c => { const b = box(c); if (c._ehs && b && !b.hidden) fill(c); });
  });
}

/* ---------- full screen ---------- */
function full(card, on) {
  const b = box(card);
  card.classList.toggle('ehs-full', on);
  document.body.style.overflow = on ? 'hidden' : '';
  if (on) {
    card.dataset.infoWas = b.hidden ? '0' : '1';
    back = document.createElement('div');
    back.className = 'ehs-back';
    back.addEventListener('click', () => full(card, false));
    document.body.appendChild(back);
    info(card, true);
  } else {
    if (back) { back.remove(); back = null; }
    info(card, card.dataset.infoWas === '1');
  }
}

/* ---------- download: card image + description footer ---------- */
// chart picture; a scrollable chart is zoomed out first so every bar is included
function chartImage(inst) {
  const zoom = (inst.getOption().dataZoom || [])[0];
  if (zoom) {
    inst.setOption({ animation: false, xAxis: { axisLabel: { rotate: 35 } } });
    inst.dispatchAction({ type: 'dataZoom', start: 0, end: 100 });
  }
  const url = inst.getDataURL({ type: 'png', pixelRatio: 2, backgroundColor: '#ffffff', excludeComponents: ['dataZoom'] });
  if (zoom) {
    inst.dispatchAction({ type: 'dataZoom', start: zoom.start, end: zoom.end });
    inst.setOption({ animation: true, xAxis: { axisLabel: { rotate: 0 } } });
  }
  return url;
}

function download(card) {
  const cfg = card._ehs;
  if (!window.html2canvas) return toast('Image library did not load.');
  toast('Preparing image…');

  const clone = card.cloneNode(true);
  clone.classList.remove('ehs-full');
  clone.style.cssText = 'margin:0;animation:none;transform:none;box-shadow:none;position:static;inset:auto;overflow:visible;border-radius:0;min-height:0';
  CHART_IDS.forEach(id => {
    const src = $('#' + id, card), dst = $('#' + id, clone);
    if (!src || !dst || !window.echarts) return;
    const inst = echarts.getInstanceByDom(src);
    if (!inst) return;
    const img = new Image();
    img.src = chartImage(inst);
    img.style.cssText = `display:block;width:${src.clientWidth}px;height:${src.clientHeight}px`;
    dst.parentNode.replaceChild(img, dst);
  });
  $$('.ehs-tools,.ehs-insight,.ehs-badge,#plantViews,#donutViews', clone).forEach(e => e.remove());

  const stamp = new Date().toLocaleString();
  const wrap = document.createElement('div');
  wrap.className = 'ehs-dash ehs-dlwrap';
  wrap.style.width = Math.max(card.offsetWidth, 420) + 'px';
  wrap.innerHTML = '<div class="ehs-dlhead"><span></span><span></span></div>';
  wrap.firstChild.children[0].textContent = DASH_TITLE;
  wrap.firstChild.children[1].textContent = stamp;
  wrap.appendChild(clone);

  let summary;
  try { summary = cfg.summary(); } catch (e) { summary = NONE; }
  const foot = document.createElement('div');
  foot.className = 'ehs-dlfoot';
  foot.innerHTML = '<b>About</b><p></p><b>Summary</b><p></p><small></small>';
  const p = foot.querySelectorAll('p');
  p[0].textContent = cfg.about;
  p[1].textContent = summary;
  foot.querySelector('small').textContent = 'Filters: ' + filtersText() + '  ·  Generated: ' + stamp;
  wrap.appendChild(foot);
  document.body.appendChild(wrap);

  html2canvas(wrap, { scale: 2, backgroundColor: '#ffffff', useCORS: true, logging: false })
    .then(cv => new Promise(res => cv.toBlob(blob => {
      const a = document.createElement('a');
      a.href = URL.createObjectURL(blob);
      a.download = slug(cfg.title) + '-' + new Date().toISOString().slice(0, 10) + '.png';
      document.body.appendChild(a);
      a.click();
      a.remove();
      setTimeout(() => { URL.revokeObjectURL(a.href); res(); }, 400);
    }, 'image/png')))
    .catch(() => toast('Could not create the image.'))
    .finally(() => wrap.remove());
}

/* ---------- wiring ---------- */
root.addEventListener('click', e => {
  const b = e.target.closest('[data-tool]');
  if (!b) return;
  const card = b.closest('[data-card]');
  if (!card || !card._ehs) return;
  e.stopPropagation();
  const t = b.dataset.tool;
  if (t === 'dl') download(card);
  else if (t === 'full') full(card, !card.classList.contains('ehs-full'));
  else info(card);
});

document.addEventListener('keydown', e => {
  if (e.key !== 'Escape') return;
  const c = $('.ehs-full', root);
  if (c && c._ehs) full(c, false);
});

/* ---------- hover details for the heatmap and number cards (charts have their own) ---------- */
const tip = document.createElement('div');
tip.className = 'ehs-tip';
tip.hidden = true;
document.body.appendChild(tip);

function tipText(t) {
  const cell = t.closest('.ehs-heat > div'), d = D();
  if (cell && d) {
    const i = Array.from(cell.parentNode.children).indexOf(cell), cols = d.heatmap.months.length + 1,
      row = Math.floor(i / cols) - 1, col = i % cols - 1;
    if (row < 0 || col < 0) return '';
    const r = d.heatmap.rows[row], v = r.values[col];
    return `${r.name}\n${monthName(d.heatmap.months[col])}\n${v == null ? 'No records' : 'Closure: ' + v + '%'}`;
  }
  const k = t.closest('.ehs-kpi');
  return k && !t.closest('.ehs-tools') ? KPI[clean($('.ehs-kpi-top span', k).textContent)] || '' : '';
}
root.addEventListener('pointermove', e => {
  const s = tipText(e.target);
  tip.hidden = !s;
  if (!s) return;
  tip.textContent = s;
  tip.style.left = Math.min(e.clientX + 14, innerWidth - tip.offsetWidth - 8) + 'px';
  tip.style.top = Math.min(e.clientY + 14, innerHeight - tip.offsetHeight - 8) + 'px';
});
root.addEventListener('pointerleave', () => { tip.hidden = true; });
addEventListener('scroll', () => { tip.hidden = true; }, true);
})();