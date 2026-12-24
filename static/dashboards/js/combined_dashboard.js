(function () {
'use strict';

const DATA_URL = window.DASHBOARD_DATA_URL;
const ACTIVITIES = ['Hazard', 'Injury', 'Inspection'];
const state = {
  filters: {
    plants: [], zones: [], locations: [], sublocations: [],
    departments: [], roles: [], users: [],
    activity: 'Hazard', status: [],
    hazard_types: [], hazard_categories: [], risks: [],
    templates: [], categories: [], incident_types: [],
    date_from: '', date_to: '',
  },
  filtersOn: false,   // filters are sent to the server only while the toggle is ON
  year: null,
  options: null,
  data: null,
};

const $ = (s, r = document) => r.querySelector(s);
const $$ = (s, r = document) => Array.from(r.querySelectorAll(s));
const fmt = n => (n == null ? '—' : Number(n).toLocaleString());
const esc = v => String(v ?? '').replace(/[&<>"]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));
const go = u => { if (u) window.location.href = u; };   // redirect to a list page

async function getJSON(mode) {
  const q = new URLSearchParams({ mode });
  const gated = mode !== 'options' && !state.filtersOn;      // toggle OFF: only activity (+ year)
  for (const k in state.filters) {
    if (gated && k !== 'activity') continue;
    const v = state.filters[k];
    if (Array.isArray(v)) v.forEach(x => x !== '' && x != null && q.append(k, x));
    else if (v !== '' && v != null) q.set(k, v);
  }
  if (state.year) q.set('year', state.year);
  const r = await fetch(DATA_URL + '?' + q, { credentials: 'same-origin', headers: { 'X-Requested-With': 'XMLHttpRequest' } });
  if (!r.ok) throw new Error('HTTP ' + r.status);
  return r.json();
}

/* ---------- MULTI-SELECT COMPONENT ---------- */
let msOpen = null; // key of the open dropdown, survives grid rebuilds
const closeOpen = () => $$('.mspop.show').forEach(p => p.closeMs());
document.addEventListener('click', e => { if (!e.target.closest('.mspop, .msbtn')) closeOpen(); });
document.addEventListener('keydown', e => { if (e.key === 'Escape') closeOpen(); });

const ALL_LABELS = {
  plants: 'All Plants', zones: 'All Zones', locations: 'All Locations', sublocations: 'All Sublocations',
  departments: 'All Departments', roles: 'All Roles', users: 'All Users', hazard_types: 'All Hazard Types', hazard_categories: 'All Hazard Categories',
  risks: 'All Risks', incident_types: 'All Injury Types', templates: 'All Templates', categories: 'All Categories',
};

function msc(key, label, list, parentEl) {
  const field = document.createElement('div');
  field.className = 'ehs-field';
  field.innerHTML = `
    <label>${label}</label>
    <button type="button" class="form-control msbtn">
      <span class="lbl"></span><span class="badge badge-primary cnt"></span>
    </button>
    <div class="mspop">
      <input type="text" class="form-control form-control-sm search" placeholder="Search ${label.toLowerCase()}">
      <div class="opts"></div>
      <div class="foot">
        <button type="button" class="btn btn-sm btn-light" data-act="clear">Clear</button>
        <button type="button" class="btn btn-sm btn-light" data-act="all">Select all</button>
        <button type="button" class="btn btn-sm btn-primary primary" data-act="done">Apply</button>
      </div>
    </div>`;
  parentEl.appendChild(field);

  const q = s => field.querySelector(s);
  const pop = q('.mspop'), search = q('.search'), opts = q('.opts');
  const selected = () => state.filters[key].map(String);
  const visible = () => list.filter(o => String(o.name).toLowerCase().includes(search.value.trim().toLowerCase()));
  const counts = state.data?.filter_counts?.[key];
  const labelOf = o => counts ? `${o.name} (${counts[o.id] || 0})` : o.name;
  function render() {
    const sel = selected();
    const allRow = search.value.trim() ? '' :
      `<label class="opt"><input type="checkbox" data-all ${sel.length ? '' : 'checked'}><span>${ALL_LABELS[key]}</span></label>`;
    opts.innerHTML = allRow + visible().map(o =>
      `<label class="opt"><input type="checkbox" value="${esc(o.id)}" ${sel.includes(String(o.id)) ? 'checked' : ''}><span>${esc(labelOf(o))}</span></label>`
    ).join('') || '<div class="text-muted small p-2">No matches</div>';
  }
  function sync() {
    const sel = selected(), one = list.find(o => String(o.id) === sel[0]);
    q('.lbl').textContent = !sel.length ? ALL_LABELS[key] : sel.length === 1 && one ? labelOf(one) : `${sel.length} selected`;
    q('.cnt').textContent = sel.length;
    q('.cnt').hidden = !sel.length;
  }

  let snap = [];
  function open() { snap = state.filters[key].slice(); msOpen = key; render(); pop.classList.add('show'); }

  // Closing without Apply (outside click, Esc, another dropdown) discards the pending selection.
  pop.closeMs = () => {
    if (pop.classList.contains('show')) { state.filters[key] = snap; sync(); }
    pop.classList.remove('show'); msOpen = null;
  };

  q('.msbtn').addEventListener('click', () => {
    const wasOpen = pop.classList.contains('show');
    closeOpen();
    if (!wasOpen) { open(); search.focus(); }
  });
  search.addEventListener('input', render);
  opts.addEventListener('change', e => {
    if ('all' in e.target.dataset) { state.filters[key] = []; render(); sync(); return; }
    const v = e.target.value;
    state.filters[key] = state.filters[key].filter(x => String(x) !== v);
    if (e.target.checked) state.filters[key].push(v);
    sync();
    const allBox = opts.querySelector('[data-all]');
    if (allBox) allBox.checked = !state.filters[key].length;
  });
  q('[data-act=clear]').addEventListener('click', () => { state.filters[key] = []; render(); sync(); });
  q('[data-act=all]').addEventListener('click', () => {
    state.filters[key] = [...new Set([...selected(), ...visible().map(o => String(o.id))])];
    render(); sync();
  });
  // Apply: save the selection and reload the data right away.
  q('[data-act=done]').addEventListener('click', () => {
    const changed = JSON.stringify([...selected()].sort()) !== JSON.stringify([...snap].map(String).sort());
    pop.classList.remove('show'); msOpen = null;
    if (changed) onFilterChange(key);   // reloads options + data, and resets dependent dropdowns
  });

  sync();
  if (msOpen === key) open();
}

/* ---------- RENDER FILTERS ---------- */
function rebuildGlobalGrid() {
  const grid = $('#globalFilters');
  if (!grid || !state.options) return;
  grid.innerHTML = '';
  const o = state.options;

  // ---- Activity dropdown (first field, default: Hazard) ----
  const actField = document.createElement('div');
  actField.className = 'ehs-field';
  actField.innerHTML = `
    <label for="activitySelect">Activity</label>
    <select id="activitySelect" class="form-control">
      ${ACTIVITIES.map(a =>
        `<option value="${a}" ${state.filters.activity === a ? 'selected' : ''}>${a}</option>`
      ).join('')}
    </select>`;
  grid.appendChild(actField);
  actField.querySelector('#activitySelect').addEventListener('change', e => {
    setActivity(e.target.value);
  });

  [['plants', 'Plant'], ['zones', 'Zone'], ['locations', 'Location'], ['sublocations', 'Sublocation'],
   ['departments', 'Department'], ['roles', 'Role'], ['users', 'Users']]
    .forEach(([key, label]) => msc(key, label, o[key] || [], grid));

  // date range: From date / To date (applies as soon as it changes)
  [['date_from', 'From date'], ['date_to', 'To date']].forEach(([key, label]) => {
    const f = document.createElement('div');
    f.className = 'ehs-field';
    f.innerHTML = `<label>${label}</label><input type="date" class="form-control" id="f_${key}" value="${esc(state.filters[key])}">`;
    grid.appendChild(f);
    f.querySelector('input').addEventListener('change', e => {
      state.filters[key] = e.target.value;
      const { date_from: a, date_to: b } = state.filters;
      if (a && b && a > b) {
        const other = key === 'date_from' ? 'date_to' : 'date_from';
        state.filters[other] = e.target.value;
        const el = $('#f_' + other);
        if (el) el.value = e.target.value;
      }
      refresh();
    });
  });

  const holder = document.createElement('div');
  holder.id = 'activityFilters';
  holder.style.display = 'contents';
  grid.appendChild(holder);

  const btns = document.createElement('div');
  btns.className = 'ehs-field ehs-btnfield';
  btns.innerHTML = `
    <button type="button" class="btn btn-secondary" id="btnReset"><i class="fas fa-redo mr-1"></i>Reset</button>`;
  grid.appendChild(btns);

  renderActivityFilters();
}

function renderActivityFilters() {
  const box = $('#activityFilters');
  if (!box) return;
  box.innerHTML = '';

  const extra = {
    Hazard: [['hazard_types', 'Hazard type'], ['hazard_categories', 'Hazard category'], ['risks', 'Risk']],
    Injury: [['incident_types', 'Injury type']],
    Inspection: [['templates', 'Inspection template'], ['categories', 'Inspection category'], ['risks', 'Risk', 'finding_risks']],
  }[state.filters.activity] || [];
  extra.forEach(([key, label, source]) => {
    const list = state.options?.[source || key] || [];
    if (list.length) msc(key, label, list, box);
  });

  const f = document.createElement('div');
  f.className = 'ehs-field';
  f.innerHTML = `<label>Status</label><select class="form-control" id="fStatus"><option value="">All Statuses</option></select>`;
  box.appendChild(f);
  const sel = f.querySelector('select');

  (state.data?.status_options || []).forEach(o => {
    const opt = document.createElement('option');
    opt.value = o.value;
    opt.textContent = `${o.label} (${o.count})`;
    opt.selected = state.filters.status.includes(o.value);
    sel.appendChild(opt);
  });

  sel.addEventListener('change', e => {
    state.filters.status = e.target.value ? [e.target.value] : [];
    refresh();
  });
}

function reloadOptions() {
  return getJSON('options').then(opt => {
    state.options = opt;
    rebuildGlobalGrid();
  }).catch(e => console.error('Options error', e));
}

function onFilterChange(changedKey) {
  if (changedKey === 'plants') { state.filters.zones = []; state.filters.locations = []; state.filters.sublocations = []; }
  if (changedKey === 'zones') { state.filters.locations = []; state.filters.sublocations = []; }
  if (changedKey === 'locations') { state.filters.sublocations = []; }
  if (['departments', 'roles', 'plants'].includes(changedKey)) state.filters.users = [];
  setFiltersOn(true);          // applying a filter means filters must be on
  reloadOptions().then(refresh);
}

/* ---------- FILTER TOGGLE / YEAR / ACTIVITY ---------- */
function setFiltersOn(on, reload) {
  if (state.filtersOn === on) return;
  state.filtersOn = on;
  const box = $('#filterToggle');
  if (box) { box.checked = on; box.setAttribute('aria-checked', on); }
  const grid = $('#globalFilters');
  if (grid) grid.style.display = on ? '' : 'none';
  $('#filterCard')?.classList.toggle('ehsx-off', !on);
  if ($('#filterToggleText')) $('#filterToggleText').textContent = on ? 'Filters: On' : 'Filters: Off';
  if (reload) refresh();
}

function setActivity(name) {
  if (!ACTIVITIES.includes(name) || state.filters.activity === name) return;
  state.filters.activity = name;
  ['status', 'hazard_types', 'hazard_categories', 'risks', 'templates', 'categories', 'incident_types'].forEach(k => { state.filters[k] = []; });
  const sel = $('#activitySelect');
  if (sel) sel.value = name;
  refresh();
}

function setYear(y) {
  if (String(state.year) === String(y)) return;
  state.year = String(y);
  refresh();
}

// The year dropdown was removed from the page; this is a no-op when #yearSelect is missing.
function renderYears(d) {
  const s = $('#yearSelect');
  if (!s || !d.years) return;
  const sig = d.years.join(',');
  if (s.dataset.sig !== sig) {
    s.innerHTML = d.years.map(y => `<option value="${y}">${y}</option>`).join('');
    s.dataset.sig = sig;
  }
  s.value = String(d.year);
  state.year = String(d.year);
}

/* ---------- STAT CARDS ---------- */
const norm = k => String(k).toUpperCase().replace(/\s+/g, '_');
function colorFor(key) {
  const k = norm(key);
  if (k === 'TOTAL') return '#1e88e5';
  if (k.includes('OVERDUE')) return '#dc2626';
  if (k.includes('CLOSED')) return '#16a34a';
  if (k.includes('PROGRESS') || k.includes('ASSIGNED') || k.includes('INVESTIGATION')) return '#14b8a6';
  if (['OPEN', 'REPORTED', 'SCHEDULED'].includes(k)) return '#1e88e5';
  return '#6b7280';
}
function iconFor(key) {
  const k = norm(key);
  if (k === 'TOTAL') return 'fa-layer-group';
  if (k.includes('OVERDUE')) return 'fa-exclamation-circle';
  if (k.includes('CLOSED')) return 'fa-check-circle';
  if (k.includes('PROGRESS') || k.includes('ASSIGNED') || k.includes('INVESTIGATION')) return 'fa-spinner';
  if (['OPEN', 'REPORTED', 'SCHEDULED'].includes(k)) return 'fa-folder-open';
  return 'fa-ellipsis-h';
}
const MOD_META = {
  Hazard: { icon: 'fa-exclamation-triangle', color: '#ff9800' },
  Injury: { icon: 'fa-file-medical', color: '#dc3545' },
  Inspection: { icon: 'fa-clipboard-check', color: '#1e90ff' },
};

function cardHtml(o) {
  const inner = `<div class="ehsx-head"><span class="ehsx-label">${esc(o.label)}</span><i class="fas ${o.icon} ehsx-ico"></i></div>
    <div class="ehsx-value">${fmt(o.count)}</div><div class="ehsx-sub">${esc(o.sub)}</div>`;
  const style = ` style="border-top-color:${o.color}"`, cls = 'ehsx-kpi' + (o.active ? ' is-active' : '');
  return o.url ? `<a class="${cls}" href="${esc(o.url)}"${style}>${inner}</a>` : `<div class="${cls}"${style}>${inner}</div>`;
}

function renderStatCards(d) {
  const act = state.filters.activity;
  $('#totalCards').innerHTML = (d.totals || []).map(t => {
    const m = MOD_META[t.module] || { icon: 'fa-layer-group', color: '#6b7280' };
    return cardHtml({ label: t.label, count: t.count, sub: 'Sum of all statuses', icon: m.icon, color: m.color, url: t.url, active: t.module === act });
  }).join('');
  $('#kpis').innerHTML = (d.status_cards || []).map(c => cardHtml({
    label: c.label, count: c.count, icon: iconFor(c.key), color: colorFor(c.key), url: c.url,
    sub: norm(c.key) === 'TOTAL' ? act + ' records' : 'Status',
  })).join('');
  $('#genAt').textContent = 'Updated ' + new Date(d.generated_at || Date.now()).toLocaleTimeString();
}

/* ---------- CHARTS (ECharts) ---------- */
const FONT = 13;
const RED = '#dc3545', AMBER = '#f0ad4e', BLUE = '#007bff', GREEN = '#28a745', TEAL = '#17a2b8';
const MN = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
const monLabel = m => { const p = m.split('-'); return MN[+p[1] - 1] + ' ' + p[0]; };

const CHART_IDS = ':is(#donut,#barsOpenClosed,#trend,#riskDist,#plantLoad,#deptLoad,#aging,#hazardCategory)';
document.head.insertAdjacentHTML('beforeend', `<style>.ehs-dash ${CHART_IDS}{width:100%;height:300px}.ehs-dash #deptLoad{height:420px}.ehs-dash .ehs-full ${CHART_IDS}{height:70vh}.ehs-dash .ehs-field>input[type=date]{height:36px;background:#fff}.ehs-dash .ehs-btnfield{display:flex;gap:8px;align-items:flex-end}.ehs-dash .ehs-btnfield .btn{height:36px}</style>`);

function draw(id, option, values) {
  const el = $('#' + id);
  if (!window.echarts) { el.textContent = 'Chart library did not load'; return null; }
  let chart = echarts.getInstanceByDom(el);
  if (!chart) {
    el.innerHTML = '';
    chart = echarts.init(el);
    new ResizeObserver(() => chart.resize()).observe(el);
  }
  const empty = !values.some(v => v > 0);
  chart.setOption({
    textStyle: { fontSize: FONT, fontFamily: getComputedStyle(document.body).fontFamily },
    animationDuration: 900,
    graphic: empty ? [{ type: 'text', left: 'center', top: 'middle', style: { text: 'No data', fill: '#6c757d', fontSize: FONT } }] : [],
    ...option,
  }, true);
  chart.off('click');
  return chart;
}

const tip = extra => ({ confine: true, textStyle: { fontSize: FONT }, ...extra });
const axisTip = () => tip({ trigger: 'axis', axisPointer: { type: 'shadow' } });
const grid = { left: '3%', right: '6%', top: 30, bottom: '3%', containLabel: true };
const text = { fontSize: FONT };

function donutOption(data, colors, unit) {
  const total = data.reduce((sum, x) => sum + x.value, 0);
  const value = name => data.find(x => x.name === name)?.value ?? 0;
  return {
    color: colors,
    tooltip: tip({ trigger: 'item', formatter: '{b}: {c} ({d}%)' }),
    title: { text: String(total), subtext: unit, left: '31%', top: '41%', textAlign: 'center', itemGap: 2,
      textStyle: { fontSize: 24 }, subtextStyle: { fontSize: FONT } },
    legend: { orient: 'vertical', right: 8, top: 'middle', itemGap: 16,
      textStyle: { fontSize: FONT, rich: { l: { fontSize: FONT, width: 76 }, n: { fontWeight: 'bold', width: 40, align: 'right' } } },
      formatter: name => `{l|${name}}{n|${value(name)}}` },
    series: [{
      type: 'pie', radius: ['48%', '74%'], center: ['32%', '50%'], avoidLabelOverlap: true,
      itemStyle: { borderRadius: 6, borderColor: '#fff', borderWidth: 2 },
      label: { show: true, position: 'inside', formatter: p => p.value ? p.value : '', color: '#fff', fontSize: FONT, fontWeight: 'bold' },
      emphasis: { scaleSize: 8 }, data,
    }],
  };
}

/* ---------- Inspection "No" answers -> converted to hazard (overall donut, click opens the No-answers page) ---------- */
function renderDonut(d) {
  const card = $('#naCard'), act = state.filters.activity;
  const show = act === 'Hazard' || act === 'Inspection';
  card.style.display = show ? '' : 'none';
  if (!show) return;

  const el = $('#donut'), n = d.no_answer_conv;
  if (!n) {
    echarts.getInstanceByDom(el)?.dispose();
    el.innerHTML = '<div class="text-danger p-3">Server did not send no_answer_conv. Check dashboard_service.py and restart Django.</div>';
    return;
  }

  const grad = (a, b) => ({ type: 'linear', x: 0, y: 0, x2: 1, y2: 1, colorStops: [{ offset: 0, color: a }, { offset: 1, color: b }] });
  const parts = [
    { name: 'Converted to hazard', value: n.converted, c1: '#34d399', c2: '#16a34a' },
    { name: 'Remaining', value: n.pending, c1: '#fbbf24', c2: '#f59e0b' },
  ];
  const pct = v => (n.total ? Math.round(v * 100 / n.total) : 0);

  $('#naLegend').innerHTML = parts.map(p => `
    <div class="ehsna-item">
      <span class="ehsna-dot" style="background:${p.c2}"></span>
      <div class="ehsna-meta">
        <div class="ehsna-nm">${p.name}</div>
        <div class="ehsna-bar"><i style="width:${pct(p.value)}%;background:${p.c2}"></i></div>
      </div>
      <div class="ehsna-val"><b>${fmt(p.value)}</b><small>${pct(p.value)}%</small></div>
    </div>`).join('') + `
    <div class="ehsna-item" style="background:#fff">
      <div class="ehsna-meta"><div class="ehsna-nm">Total “No” items</div></div>
      <div class="ehsna-val"><b>${fmt(n.total)}</b></div>
    </div>`;

  const c = draw('donut', {
    tooltip: tip({ trigger: 'item', formatter: '{b}: {c} ({d}%)' }),
    title: { text: String(n.total), subtext: 'Total “No” items', left: '50%', top: '41%', textAlign: 'center', itemGap: 4,
      textStyle: { fontSize: 32, fontWeight: 800, color: '#111827' }, subtextStyle: { fontSize: 12, color: '#6b7280' } },
    series: [{
      type: 'pie', radius: ['58%', '80%'], center: ['50%', '50%'], startAngle: 90, avoidLabelOverlap: false,
      itemStyle: { borderRadius: 8, borderColor: '#fff', borderWidth: 3 },
      label: { show: true, position: 'inside', color: '#fff', fontSize: 16, fontWeight: 800,
        formatter: p => (p.value ? p.value : '') },
      labelLine: { show: false },
      emphasis: { scaleSize: 6 },
      data: parts.map(p => ({ name: p.name, value: p.value, itemStyle: { color: grad(p.c1, p.c2) } })),
    }],
  }, [n.total]);
  c?.on('click', () => go(n.url));
  $('#donut').style.cursor = 'pointer';
  $('#naLegend').onclick = () => go(n.url);
  $('#naLegend').style.cursor = 'pointer';
}

function renderAging(d) {
  const data = (d.aging || []).map(a => ({ name: a.label, value: a.count }));
  const c = draw('aging', donutOption(data, [GREEN, BLUE, AMBER, RED], 'pending'), data.map(x => x.value));
  c?.on('click', p => go((d.aging || [])[p.dataIndex]?.url));
  $('#aging').style.cursor = 'pointer';
}

/* ---------- Observation status: click a bar -> that activity's list page, filtered by status ---------- */
function renderOpenClosed(d) {
  const rows = d.matrix?.rows || [], act = state.filters.activity;
  const goRow = i => { const u = rows[i]?.urls?.[act]; if (u) window.location.href = u; };
  const c = draw('barsOpenClosed', {
    tooltip: axisTip(), grid,
    xAxis: { type: 'value', minInterval: 1, axisLabel: text },
    yAxis: { type: 'category', inverse: true, triggerEvent: true, data: rows.map(r => r.label), axisLabel: text },
    series: [{
      name: 'Records', type: 'bar', barWidth: '60%', label: { show: true, position: 'right', fontSize: FONT },
      data: rows.map(r => ({ value: r.total, itemStyle: { color: colorFor(r.key), borderRadius: [0, 4, 4, 0] } })),
    }],
  }, rows.map(r => r.total));
  c?.on('click', p => {
    if (p.componentType === 'yAxis') goRow(rows.findIndex(r => r.label === p.value));
    else goRow(p.dataIndex);
  });
  $('#barsOpenClosed').style.cursor = 'pointer';
}

function barOption(name, labels, values, color) {
  return {
    tooltip: axisTip(), grid,
    xAxis: [{ type: 'category', triggerEvent: true, data: labels, axisTick: { alignWithLabel: true }, axisLabel: { interval: 0, rotate: labels.length > 6 ? 35 : 0, fontSize: FONT } }],
    yAxis: [{ type: 'value', minInterval: 1, axisLabel: text }],
    series: [{ name, type: 'bar', barWidth: '60%', data: values, label: { show: true, position: 'top', fontSize: FONT },
      itemStyle: { color, borderRadius: [4, 4, 0, 0] }, emphasis: { focus: 'series', itemStyle: { shadowBlur: 10, shadowColor: 'rgba(0,0,0,.25)' } } }],
  };
}

/* ---------- Risk distribution: Hazard only. Click a bar -> hazard list for that risk ---------- */
function renderRisk(d) {
  const act = state.filters.activity, show = act === 'Hazard';
  // the whole second row (No-answers + Risk) is hidden for Injury
  const row = $('#riskCard')?.parentElement;
  if (row) row.style.display = (act === 'Hazard' || act === 'Inspection') ? '' : 'none';
  $('#riskCard').style.display = show ? '' : 'none';
  $('#naCard').style.gridColumn = show ? '' : '1 / -1';   // Inspection: No-answers card takes the full row
  if (!show) return;
  const r = d.risk || [], values = r.map(x => x.count);
  const c = draw('riskDist', barOption('Hazards', r.map(x => x.label), values, RED), values);
  c?.on('click', p => {
    const i = p.componentType === 'xAxis' ? r.findIndex(x => x.label === p.value) : p.dataIndex;
    go(r[i]?.url);
  });
  $('#riskDist').style.cursor = 'pointer';
}

/* ---------- Hazard category: Hazard only. Click a bar -> hazard list ---------- */
const HC_ABOUT = 'About: shows the number of hazards in each category for the selected filters.';

function hazardCategoryLines(d) {
  const rows = d.hazard_category || [];
  const f = d.filters || {};
  const period = f.date_from || f.date_to ? `${f.date_from || 'start'} to ${f.date_to || 'today'}` : 'All dates';
  const updated = 'Updated: ' + new Date(d.generated_at || Date.now()).toLocaleString();
  if (!rows.length) return ['No hazards found for the current filters.', 'Period: ' + period, updated];

  const total = rows.reduce((s, r) => s + r.count, 0);
  const pct = n => Math.round(n * 100 / total);
  return [
    `Total: ${fmt(total)} hazards across ${rows.length} categories.`,
    'Top categories: ' + rows.slice(0, 3).map(r => `${r.label} ${r.count} (${pct(r.count)}%)`).join(', ') + '.',
    'Period: ' + period,
    updated,
  ];
}

function downloadHazardCategory(chart) {
  const rows = state.data.hazard_category || [];
  const width = Math.max(900, rows.length * 110);
  chart.setOption({ animation: false, dataZoom: rows.length > 8 ? [{ start: 0, end: 100 }, { start: 0, end: 100 }] : [] });
  chart.resize({ width, height: 420 });

  const img = new Image();
  img.onload = () => {
    const canvas = document.createElement('canvas'), ctx = canvas.getContext('2d');
    const font = '15px Arial';
    ctx.font = font;
    const lines = [];
    [HC_ABOUT, ...hazardCategoryLines(state.data)].forEach(t => {
      let line = '';
      t.split(' ').forEach(word => {
        if (line && ctx.measureText(line + ' ' + word).width > width - 40) { lines.push(line); line = word; }
        else line = line ? line + ' ' + word : word;
      });
      lines.push(line);
    });

    const top = 60 + lines.length * 23;
    canvas.width = width;
    canvas.height = top + 430;
    ctx.fillStyle = '#fff';
    ctx.fillRect(0, 0, canvas.width, canvas.height);
    ctx.fillStyle = '#111827';
    ctx.font = 'bold 22px Arial';
    ctx.fillText('Hazard category', 20, 34);
    ctx.font = font;
    lines.forEach((l, i) => ctx.fillText(l, 20, 64 + i * 23));
    ctx.drawImage(img, 0, top, width, 420);

    const a = document.createElement('a');
    a.href = canvas.toDataURL('image/png');
    a.download = 'hazard-category.png';
    a.click();
  };
  img.src = chart.getDataURL({ type: 'png', pixelRatio: 2, backgroundColor: '#fff', excludeComponents: ['dataZoom'] });

  chart.resize({ width: 'auto', height: 'auto' });
  renderHazardCategory(state.data);
}

function renderHazardCategory(d) {
  const card = $('#hazardCategoryCard');
  if (!card) return;
  const show = state.filters.activity === 'Hazard';
  card.style.display = show ? '' : 'none';
  if (!show) return;

  const rows = d.hazard_category || [], values = rows.map(r => r.count), scroll = rows.length > 8;
  const c = draw('hazardCategory', {
    tooltip: axisTip(),
    grid: { left: '3%', right: '3%', top: 30, bottom: scroll ? 40 : 10, containLabel: true },
    xAxis: { type: 'category', triggerEvent: true, data: rows.map(r => r.label),
      axisLabel: { interval: 0, fontSize: FONT, width: 90, overflow: 'break' } },
    yAxis: { type: 'value', minInterval: 1, axisLabel: text },
    dataZoom: scroll ? [
      { type: 'slider', xAxisIndex: 0, startValue: 0, endValue: 7, height: 16, bottom: 8, zoomLock: true, brushSelect: false, showDetail: false },
      { type: 'inside', xAxisIndex: 0, zoomLock: true, zoomOnMouseWheel: false, moveOnMouseWheel: true },
    ] : [],
    series: [{ name: 'Hazards', type: 'bar', barMaxWidth: 42, data: values,
      label: { show: true, position: 'top', fontSize: FONT },
      itemStyle: { color: '#ff9800', borderRadius: [4, 4, 0, 0] } }],
  }, values);

  c?.on('click', p => {
    const i = p.componentType === 'xAxis' ? rows.findIndex(r => r.label === p.value) : p.dataIndex;
    go(rows[i]?.url);
  });
  $('#hazardCategory').style.cursor = 'pointer';
}

document.head.insertAdjacentHTML('beforeend', '<style>.hc-tools{display:flex;gap:6px}.hc-tools button{width:30px;height:30px;border-radius:8px;border:1px solid #e9edf4;background:#fff;color:#6b7280}.hc-tools button:hover{background:#eef4ff;color:#2563eb}#hazardCategoryCard:fullscreen{overflow:auto}.ehs-dash #hazardCategoryCard:fullscreen #hazardCategory{height:70vh}.ehs-dash #hazardCategory{height:340px}</style>');

/* ---------- Plant-wise open actions: Stacked bar or Rose. Click -> list for that plant ---------- */
let plantView = 'stacked';

function plantOption(rows, view = plantView) {
  const names = rows.map(r => r.name), totals = rows.map(r => r.open);
  if (view === 'stacked') {
    const part = (name, color, data, extra) => ({ name, type: 'bar', stack: 'open', barMaxWidth: 34, data, itemStyle: { color }, emphasis: { focus: 'series' },
      label: { show: true, fontSize: FONT, color: '#fff', formatter: p => p.value || '' }, ...extra });
    return {
      tooltip: axisTip(), legend: { top: 0, data: ['Overdue', 'Open / in progress'], textStyle: text }, grid: { ...grid, top: 34, right: '9%' },
      xAxis: { type: 'value', minInterval: 1, axisLabel: text },
      yAxis: { type: 'category', inverse: true, triggerEvent: true, data: names, axisLabel: text },
      dataZoom: rows.length > 8 ? [{ type: 'slider', yAxisIndex: 0, startValue: 0, endValue: 7, width: 14 }] : [],
      series: [
        part('Overdue', RED, rows.map(r => r.overdue)),
        part('Open / in progress', BLUE, rows.map(r => r.open - r.overdue)),
        { name: 'Total', type: 'bar', stack: 'open', data: rows.map(() => 0), tooltip: { show: false },
          label: { show: true, position: 'right', fontSize: FONT, fontWeight: 'bold', formatter: p => totals[p.dataIndex] } },
      ],
    };
  }
  return {
    color: ['#5470c6', '#91cc75', '#fac858', '#ee6666', '#73c0de', '#3ba272', '#fc8452', '#9a60b4'],
    tooltip: tip({ trigger: 'item', formatter: '{b}: {c} open actions' }),
    series: [{ name: 'Open actions', type: 'pie', roseType: 'area', radius: [25, '72%'], itemStyle: { borderRadius: 6 },
      data: rows.map(r => ({ name: r.name, value: r.open })), label: { show: true, fontSize: FONT, formatter: '{b}\n{c}' } }],
  };
}

function renderPlantLoad(d) {
  const rows = d.plant_load || [], el = $('#plantLoad');
  let bar = $('#plantViews');
  if (!bar) {
    el.insertAdjacentHTML('beforebegin', '<div id="plantViews" class="btn-group btn-group-sm mb-2">' +
      [['stacked', 'Stacked bar'], ['rose', 'Rose']]
        .map(([k, l]) => `<button type="button" class="btn btn-outline-primary" data-view="${k}">${l}</button>`).join('') + '</div>');
    bar = $('#plantViews');
    bar.addEventListener('click', e => {
      const b = e.target.closest('[data-view]');
      if (b) { plantView = b.dataset.view; renderPlantLoad(state.data); }
    });
  }
  $$('[data-view]', bar).forEach(b => b.classList.toggle('active', b.dataset.view === plantView));
  const c = draw('plantLoad', plantOption(rows), rows.map(r => r.open));
  c?.on('click', p => {
    const i = p.componentType === 'yAxis' ? rows.findIndex(r => r.name === p.value) : p.dataIndex;
    const r = rows[i]; if (!r) return;
    go(p.seriesName === 'Overdue' ? r.url_overdue
      : p.seriesName === 'Open / in progress' ? r.url_active : r.url);
  });
  el.style.cursor = 'pointer';
}

/* ---------- Department-wise pending: Rose (default) or Stacked bar. Click -> list for that department ---------- */
let deptView = 'rose';

function renderDeptLoad(d) {
  const rows = d.dept_load || [];
  const colors = ['#5470c6', '#91cc75', '#fac858', '#ee6666', '#73c0de', '#3ba272', '#fc8452', '#9a60b4', '#3ba2b8', '#c47fd5', '#7a8b99', '#e07b91'];
  let option;
  if (deptView === 'stack') {
    option = {
      tooltip: axisTip(), legend: { bottom: 0, textStyle: text },
      grid: { left: 10, right: 24, top: 16, bottom: 38, containLabel: true },
      xAxis: { type: 'value', minInterval: 1, axisLabel: text },
      yAxis: { type: 'category', inverse: true, triggerEvent: true, data: rows.map(r => r.name), axisLabel: text },
      series: [
        { name: 'Open / In progress', type: 'bar', stack: 't', itemStyle: { color: TEAL }, data: rows.map(r => r.open - r.overdue),
          label: { show: true, fontSize: FONT, formatter: p => p.value || '' } },
        { name: 'Overdue', type: 'bar', stack: 't', itemStyle: { color: RED }, data: rows.map(r => r.overdue),
          label: { show: true, fontSize: FONT, color: '#fff', formatter: p => p.value || '' } },
      ],
    };
  } else {
    option = {
      color: colors,
      tooltip: tip({ trigger: 'item', formatter: p => `${echarts.format.encodeHTML(p.name)}<br>Pending: ${p.value} (${p.data.overdue} overdue)` }),
      legend: { type: 'scroll', bottom: 0, textStyle: text },
      series: [{ type: 'pie', roseType: 'area', radius: ['14%', '66%'], center: ['50%', '45%'],
        itemStyle: { borderRadius: 6, borderColor: '#fff', borderWidth: 2 },
        label: { fontSize: FONT, formatter: '{b}\n{c}' },
        data: rows.map(r => ({ name: r.name, value: r.open, overdue: r.overdue })) }],
    };
  }

  // Draw only — no click handler, no pointer cursor
  draw('deptLoad', option, rows.map(r => r.open));
  $('#deptLoad').style.cursor = 'default';
}

/* ---------- Monthly trend: only the selected activity. Click a month -> list for 1st..last day of that month ---------- */
function renderTrend(d) {
  const t = d.trend || {}, act = state.filters.activity;
  const m = { Hazard: ['hazards', '#ff9800'], Injury: ['injuries', '#dc3545'], Inspection: ['inspections', '#1e90ff'] }[act];
  $('#trendTitle').textContent = 'Monthly ' + act + ' trend';
  const data = t[m[0]] || [];
  const lbl = (t.labels || []).map(x => MN[+x.split('-')[1] - 1] + ' ' + x.slice(2, 4));
  const c = draw('trend', {
    color: [m[1]],
    tooltip: tip({ trigger: 'axis', axisPointer: { type: 'cross' } }),
    grid: { ...grid, top: 40 },
    xAxis: { type: 'category', boundaryGap: false, triggerEvent: true, axisLabel: text, data: lbl },
    yAxis: { type: 'value', minInterval: 1, axisLabel: text },
    series: [{ name: act, type: 'line', smooth: true, symbol: 'circle', symbolSize: 8, data,
      lineStyle: { width: 3 }, areaStyle: { opacity: 0.15 }, emphasis: { focus: 'series' },
      label: { show: true, position: 'top', fontSize: FONT, fontWeight: 600 } }],
  }, data);
  c?.on('click', p => {
    const i = p.componentType === 'xAxis' ? lbl.indexOf(p.value) : p.dataIndex;
    go(t.urls?.[i]);
  });
  $('#trend').style.cursor = 'pointer';
}

/* ---------- Plant performance: closure % grid (plants x months). Click a cell -> that plant + month ---------- */
function renderHeatmap(d) {
  const el = $('#heatmap');
  if (!el) return;
  const old = window.echarts && echarts.getInstanceByDom(el);
  if (old) old.dispose();
  el.style.height = 'auto';

  const hm = d.heatmap || { months: [], rows: [] };
  if (!hm.months.length || !hm.rows.length) { el.innerHTML = '<div class="ehs-muted p-3">No data</div>'; return; }
  const tone = v => v == null ? 'h0' : v >= 90 ? 'h1' : v >= 85 ? 'h2' : v >= 80 ? 'h3' : 'h4';
  const month = m => MN[+m.split('-')[1] - 1] + ' ' + m.slice(2, 4);
  const cur = 'style="cursor:pointer"';
  el.innerHTML = `
    <div class="ehs-heat" style="grid-template-columns:90px repeat(${hm.months.length},minmax(46px,1fr))">
      <div></div>${hm.months.map(m => `<div class="head">${month(m)}</div>`).join('')}
      ${hm.rows.map(r => `<div class="rowname" ${cur} data-href="${esc(r.url || '')}">${esc(r.name)}</div>${
        r.values.map((v, i) => `<div class="${tone(v)}" ${cur} data-href="${esc((r.urls || [])[i] || '')}">${v == null ? '—' : v + '%'}</div>`).join('')}`).join('')}
    </div>`;
  el.onclick = e => { const c = e.target.closest('[data-href]'); if (c) go(c.dataset.href); };
}

let currentTab = 'pending';
function renderTables(d) {
  const rows = ((d.tables && d.tables[currentTab]) || []).slice(0, 6);
  const head = '<tr><th>Ref</th><th>Source</th><th>Plant</th><th>Dept</th><th>Description</th><th>Owner</th><th>Age</th><th>Status</th></tr>';
  $('#actionsTable').innerHTML = head + (rows.length ? rows.map(r => `
    <tr>
      <td><a href="${esc(r.url)}" target="_blank">${esc(r.ref)}</a></td>
      <td>${esc(r.source)}</td><td>${esc(r.plant)}</td><td>${esc(r.dept)}</td>
      <td>${esc(r.desc)}</td><td>${esc(r.owner)}</td><td>${r.age}d</td>
      <td><span class="ehs-status">${esc(r.status)}</span></td>
    </tr>`).join('') : '<tr><td colspan="8" class="text-center text-muted p-4">No records found</td></tr>');
  $$('.ehs-tab').forEach(t => t.classList.toggle('active', t.dataset.tab === currentTab));
}
/* ---------- TYPE CARDS: Inspection template + Injury type ---------- */
const typeView = {};

const TYPE_CARDS = {
  template: {
    activity: 'Inspection', card: 'templateCard', chart: 'templateChart', data: 'inspection_template',
    color: '#1e90ff', title: 'Inspection template', subtitle: 'Inspections by template',
    about: 'Inspections grouped by template. Click a bar to open the list.',
    one: 'template', many: 'templates', records: 'inspections', file: 'inspection-template',
  },
  injury: {
    activity: 'Injury', card: 'injuryTypeCard', chart: 'injuryTypeChart', data: 'injury_type',
    color: '#dc3545', title: 'Injury type', subtitle: 'Injuries by type',
    about: 'Injuries grouped by type. Click a bar to open the list.',
    one: 'injury type', many: 'injury types', records: 'injuries', file: 'injury-type',
  },
};

/* Live description of the card (used by the info panel and the downloaded image) */
function typeSummary(cfg, rows) {
  if (!rows.length) return `No ${cfg.records} found for the selected filters.`;
  const total = rows.reduce((s, r) => s + r.count, 0);
  const top = rows[0];
  const pct = total ? Math.round(top.count * 100 / total) : 0;
  return `${top.name} is the top ${cfg.one} with ${fmt(top.count)} of ${fmt(total)} ${cfg.records} (${pct}%). ` +
    `All ${cfg.many}: ${rows.map(r => `${r.name} ${fmt(r.count)}`).join(', ')}.`;
}

/* "Activity: Injury · Plant: A, B · From: ..." built from what the server actually applied */
function typeFilterText(d) {
  const f = d.filters || {}, o = state.options || {};
  const parts = ['Activity: ' + (f.activity || state.filters.activity)];
  const risks = f.activity === 'Inspection' ? 'finding_risks' : 'risks';
  [['plants', 'Plant'], ['zones', 'Zone'], ['locations', 'Location'], ['sublocations', 'Sublocation'],
   ['departments', 'Department'], ['roles', 'Role'], ['users', 'User'],
   ['templates', 'Template'], ['categories', 'Category'], ['incident_types', 'Injury type'], ['risks', 'Risk', risks]]
    .forEach(([key, label, source]) => {
      const ids = (f[key] || []).map(String);
      if (!ids.length) return;
      const list = o[source || key] || [];
      parts.push(`${label}: ${ids.map(id => list.find(x => String(x.id) === id)?.name ?? id).join(', ')}`);
    });
  if (f.status?.length) {
    parts.push('Status: ' + f.status.map(v => d.status_options?.find(s => s.value === v)?.label ?? v).join(', '));
  }
  if (f.date_from) parts.push('From: ' + f.date_from);
  if (f.date_to) parts.push('To: ' + f.date_to);
  return parts.join(' · ');
}

function typeOption(cfg, rows, view, forImage) {
  if (view === 'donut') {
    return {
      tooltip: tip({ trigger: 'item', formatter: '{b}: {c} ({d}%)' }),
      legend: { type: forImage ? 'plain' : 'scroll', bottom: 0, textStyle: text },
      series: [{
        type: 'pie', radius: forImage ? ['35%', '58%'] : ['45%', '70%'], center: ['50%', forImage ? '40%' : '45%'],
        itemStyle: { borderRadius: 6, borderColor: '#fff', borderWidth: 2 },
        label: { formatter: '{c}', fontSize: FONT },
        data: rows.map(r => ({ name: r.name, value: r.count })),
      }],
    };
  }
  const scroll = !forImage && rows.length > 8;   // the image always shows every bar
  return {
    tooltip: axisTip(),
    grid: { left: forImage ? 40 : '3%', right: '3%', top: 30, bottom: scroll ? 40 : 10, containLabel: true },
    xAxis: {
      type: 'category', triggerEvent: true, data: rows.map(r => r.name),
      axisLabel: { interval: 0, fontSize: FONT, overflow: 'break', width: 110,
        rotate: forImage && rows.length > 6 ? 35 : 0 },
    },
    yAxis: { type: 'value', minInterval: 1, axisLabel: text },
    dataZoom: scroll ? [{ type: 'slider', startValue: 0, endValue: 7, height: 16, bottom: 8, zoomLock: true }] : [],
    series: [{ type: 'bar', data: rows.map(r => r.count), barMaxWidth: 50,
      itemStyle: { color: cfg.color, borderRadius: [4, 4, 0, 0] },
      label: { show: true, position: 'top', fontSize: FONT } }],
  };
}

/* Download: header bar + card with chart + About / Summary / Filters */
function downloadTypeCard(cfg) {
  const d = state.data;
  const rows = d?.[cfg.data] || [];
  if (!window.echarts || !rows.length) return;

  const view = typeView[cfg.chart] || 'bar';
  const W = Math.max(1060, view === 'bar' ? rows.length * 55 : 0);
  const H = view === 'donut' ? 420 : 340;

  // draw the chart off screen, so the card on the page does not flicker
  const holder = document.createElement('div');
  holder.style.cssText = `position:fixed;left:-10000px;top:0;width:${W - 16}px;height:${H}px`;
  document.body.appendChild(holder);
  const chart = echarts.init(holder, null, { width: W - 16, height: H });
  const family = getComputedStyle(document.body).fontFamily || 'Arial, sans-serif';
  chart.setOption({ ...typeOption(cfg, rows, view, true), animation: false,
    textStyle: { fontSize: FONT, fontFamily: family } });
  const url = chart.getDataURL({ type: 'png', pixelRatio: 2, backgroundColor: '#fff' });
  chart.dispose();
  holder.remove();

  const img = new Image();
  img.onload = () => {
    const canvas = document.createElement('canvas');
    const ctx = canvas.getContext('2d');
    const font = (size, weight = 400) => `${weight} ${size}px ${family}`;
    const wrap = str => {
      ctx.font = font(15);
      const out = [];
      let line = '';
      str.split(' ').forEach(word => {
        const next = line ? line + ' ' + word : word;
        if (line && ctx.measureText(next).width > W - 44) { out.push(line); line = word; }
        else line = next;
      });
      out.push(line);
      return out;
    };

    const generated = new Date(d.generated_at || Date.now()).toLocaleString();
    const about = wrap(cfg.about);
    const summary = wrap(typeSummary(cfg, rows));
    const filters = wrap(`Filters: ${typeFilterText(d)} · Generated: ${generated}`);

    const cardBottom = 130 + H + 8;
    const panelTop = cardBottom + 18;
    const total = panelTop + 100 + (about.length + summary.length + filters.length) * 25 + 20;

    canvas.width = W * 2;
    canvas.height = total * 2;
    ctx.scale(2, 2);
    ctx.fillStyle = '#fff';
    ctx.fillRect(0, 0, W, total);

    // header bar
    const grad = ctx.createLinearGradient(0, 0, W, 0);
    grad.addColorStop(0, '#007bff');
    grad.addColorStop(1, '#17a2b8');
    ctx.fillStyle = grad;
    ctx.fillRect(4, 6, W - 8, 48);
    ctx.fillStyle = '#fff';
    ctx.font = font(15, 700);
    ctx.fillText('Combined EHS Dashboard', 22, 36);
    ctx.textAlign = 'right';
    ctx.fillText(generated, W - 22, 36);
    ctx.textAlign = 'left';

    // chart card
    ctx.strokeStyle = '#e9edf4';
    ctx.strokeRect(4.5, 54.5, W - 9, cardBottom - 54);
    ctx.fillStyle = '#111827';
    ctx.font = font(15, 700);
    ctx.fillText(cfg.title, 22, 85);
    ctx.fillStyle = '#6b7280';
    ctx.font = font(15);
    ctx.fillText(cfg.subtitle, 22, 109);
    ctx.drawImage(img, 8, 130, W - 16, H);

    // description panel
    ctx.fillStyle = '#f8f9fa';
    ctx.fillRect(4, panelTop, W - 8, total - panelTop - 4);
    ctx.fillStyle = '#007bff';
    ctx.fillRect(4, panelTop, W - 8, 3);

    let y = panelTop + 31;
    const block = (heading, lines) => {
      ctx.fillStyle = '#007bff';
      ctx.font = font(11, 700);
      ctx.fillText(heading, 22, y);
      ctx.fillStyle = '#212529';
      ctx.font = font(15);
      lines.forEach(l => { y += 25; ctx.fillText(l, 22, y); });
      y += 30;
    };
    block('ABOUT', about);
    block('SUMMARY', summary);
    ctx.fillStyle = '#6b7280';
    ctx.font = font(15);
    filters.forEach(l => { ctx.fillText(l, 22, y); y += 25; });

    const a = document.createElement('a');
    a.href = canvas.toDataURL('image/png');
    a.download = cfg.file + '.png';
    a.click();
  };
  img.src = url;
}

function renderTypeCard(d, cfg) {
  const card = $('#' + cfg.card);
  if (!card) return;
  const show = state.filters.activity === cfg.activity;
  card.style.display = show ? '' : 'none';
  if (!show) return;

  const rows = d[cfg.data] || [];
  const view = typeView[cfg.chart] || 'bar';
  const el = $('#' + cfg.chart), info = $('.tc-info', card);
  const full = document.fullscreenElement === card;
  el.style.width = '100%';
  el.style.height = full ? '70vh' : '360px';

  $$('[data-view]', card).forEach(b => {
    b.classList.toggle('btn-primary', b.dataset.view === view);
    b.classList.toggle('btn-outline-primary', b.dataset.view !== view);
    b.onclick = () => { typeView[cfg.chart] = b.dataset.view; renderTypeCard(state.data, cfg); };
  });

  const c = draw(cfg.chart, typeOption(cfg, rows, view, false), rows.map(r => r.count));
  c?.on('click', p => {
    const i = p.componentType === 'xAxis' ? rows.findIndex(r => r.name === p.value) : p.dataIndex;
    go(rows[i]?.url);
  });
  el.style.cursor = 'pointer';

  // info panel: refreshed on every render, so it always matches the live data
  info.innerHTML = `
    <div class="small font-weight-bold text-primary">ABOUT</div>
    <div class="mb-2">${esc(cfg.about)}</div>
    <div class="small font-weight-bold text-primary">SUMMARY</div>
    <div class="mb-2">${esc(typeSummary(cfg, rows))}</div>
    <div class="small text-muted">Filters: ${esc(typeFilterText(d))} · Updated: ${esc(new Date(d.generated_at || Date.now()).toLocaleString())}</div>`;

  // stopPropagation: keeps another script's page-wide handler from toggling the same button twice
  const bind = (name, fn) => {
    const b = $(`[data-tc=${name}]`, card);
    b.onclick = e => { e.stopPropagation(); fn(); };
  };
  bind('info', () => { info.hidden = !info.hidden; });
  bind('download', () => downloadTypeCard(cfg));
  bind('full', () => document.fullscreenElement ? document.exitFullscreen() : card.requestFullscreen());

  $('[data-tc=full] i', card).className = full ? 'fas fa-compress' : 'fas fa-expand';
  card.onfullscreenchange = () => renderTypeCard(state.data, cfg);
}

const renderTemplateCard = d => renderTypeCard(d, TYPE_CARDS.template);
const renderInjuryTypeCard = d => renderTypeCard(d, TYPE_CARDS.injury);
/* ---------- MAIN LOOP ---------- */
async function refresh() {
  try {
    const d = state.data = await getJSON('data');
    if (!$('#kpis')) return;
    state.filters.activity = (d.filters && d.filters.activity) || state.filters.activity;

    [renderYears, renderStatCards, renderDonut, renderOpenClosed, renderTrend, renderRisk, renderHazardCategory,renderHazardCategory, renderTemplateCard, renderInjuryTypeCard, renderPlantLoad, renderPlantLoad,
     renderDeptLoad, renderAging, renderHeatmap, renderTables, renderActivityFilters].forEach(fn => { try { fn(d); } catch (e) { console.error(fn.name, e); } });

    // keep the Activity dropdown in sync with the server's activity
    const sel = $('#activitySelect');
    if (sel) sel.value = state.filters.activity;

    if ($('#appliedSummary')) {
      const { date_from: a, date_to: b } = state.filters;
      $('#appliedSummary').textContent = `${state.filters.activity} · ${state.filters.plants.length || 'all'} plant(s)` +
        (a || b ? ` · ${a || '…'} → ${b || '…'}` : '');
    }
    left = 60;
    paintLive();
    if (window.EHSR && window.EHSR.load) { window.EHSDEMO = d; window.EHSR.load(); }
  } catch (err) {
    console.error('Failed to load dashboard data', err);
    if ($('#kpis')) $('#kpis').innerHTML = '<div class="text-danger p-3">Could not load dashboard data. Reload the page to try again.</div>';
  }
}

/* ---------- LIVE REFRESH ---------- */
let live = true, left = 60;
try { live = localStorage.getItem('ehsLive') !== '0'; } catch (e) {}
function paintLive() {
  if (!$('#liveBtn')) return;
  $('#liveAt').textContent = live ? `Live · refresh in ${left}s` : 'Auto refresh off';
  $('#liveBtn i').classList.toggle('text-success', live);
  $('#liveBtn i').classList.toggle('text-muted', !live);
}
setInterval(() => {
  if (!live || document.hidden) return;
  if (left > 0) left -= 1;
  if (left === 0 && !$('.mspop.show')) { left = 60; refresh(); }
  paintLive();
}, 1000);
document.addEventListener('click', e => {
  if (!e.target.closest('#liveBtn')) return;
  live = !live; left = 60;
  try { localStorage.setItem('ehsLive', live ? '1' : '0'); } catch (err) {}
  paintLive();
});
document.addEventListener('DOMContentLoaded', paintLive);

document.head.insertAdjacentHTML('beforeend', '<style>.ehs-dash .ehsr-tools{display:none!important}.ehs-dash .ehs-insight{margin:0 16px 14px;padding:10px 12px;border-left:3px solid #007bff;background:#f4f8fc;border-radius:6px;font-weight:600}.ehs-dash .ehs-insight:empty{display:none}</style>');

/* ---------- WIRING ---------- */
document.addEventListener('DOMContentLoaded', () => {
  $$('.ehs-tab').forEach(t => t.addEventListener('click', () => { currentTab = t.dataset.tab; renderTables(state.data || {}); }));

  $('#filterToggle')?.addEventListener('change', e => setFiltersOn(e.target.checked, true));
  $('#yearSelect')?.addEventListener('change', e => setYear(e.target.value));
  $$('#deptToggle button').forEach(b => b.addEventListener('click', () => {
    deptView = b.dataset.v;
    $$('#deptToggle button').forEach(x => {
      x.classList.toggle('btn-primary', x === b);
      x.classList.toggle('btn-outline-primary', x !== b);
    });
    renderDeptLoad(state.data || {});
  }));

  document.addEventListener('click', e => {
    if (e.target.closest('#btnReset')) {
      for (const k in state.filters) state.filters[k] = k === 'activity' ? state.filters.activity : k.startsWith('date_') ? '' : [];
      msOpen = null;
      reloadOptions().then(refresh);
    }
  });

  reloadOptions();
  refresh();
});
})();