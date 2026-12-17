(function () {
'use strict';

const DATA_URL = window.DASHBOARD_DATA_URL;
const state = {
  filters: {
    plants: [], zones: [], locations: [], sublocations: [],
    departments: [], roles: [], users: [],
    activity: 'All', status: [],
    hazard_types: [], risks: [],
    templates: [], categories: [], incident_types: [],
    date_from: '', date_to: '',
  },
  options: null,
  data: null,
};

const $ = (s, r = document) => r.querySelector(s);
const $$ = (s, r = document) => Array.from(r.querySelectorAll(s));
const fmt = n => (n == null ? '—' : Number(n).toLocaleString());
const esc = v => String(v ?? '').replace(/[&<>"]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));

async function getJSON(mode) {
  const q = new URLSearchParams({ mode });
  for (const k in state.filters) {
    const v = state.filters[k];
    if (Array.isArray(v)) v.forEach(x => x !== '' && x != null && q.append(k, x));
    else if (v !== '' && v != null) q.set(k, v);
  }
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
  departments: 'All Departments', roles: 'All Roles', users: 'All Users', hazard_types: 'All Hazard Types',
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
  const snapshot = () => selected().sort().join();
  let before = snapshot();
  const visible = () => list.filter(o => String(o.name).toLowerCase().includes(search.value.trim().toLowerCase()));

  function render() {
    const sel = selected();
    const allRow = search.value.trim() ? '' :
      `<label class="opt"><input type="checkbox" data-all ${sel.length ? '' : 'checked'}><span>${ALL_LABELS[key]}</span></label>`;
    opts.innerHTML = allRow + visible().map(o =>
      `<label class="opt"><input type="checkbox" value="${esc(o.id)}" ${sel.includes(String(o.id)) ? 'checked' : ''}><span>${esc(o.name)}</span></label>`
    ).join('') || '<div class="text-muted small p-2">No matches</div>';
  }
  function sync() {
    const sel = selected(), one = list.find(o => String(o.id) === sel[0]);
    q('.lbl').textContent = !sel.length ? ALL_LABELS[key] : sel.length === 1 && one ? one.name : `${sel.length} selected`;
    q('.cnt').textContent = sel.length;
    q('.cnt').hidden = !sel.length;
  }
  function open() { msOpen = key; render(); pop.classList.add('show'); }

  // Closing/Apply only saves the selection into state.filters.
  // Actual filtering/reloading happens when the Filter button is clicked.
  pop.closeMs = () => {
    pop.classList.remove('show');
    msOpen = null;
    before = snapshot();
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
  q('[data-act=done]').addEventListener('click', () => pop.closeMs());

  sync();
  if (msOpen === key) open();
}

/* ---------- RENDER FILTERS ---------- */
function rebuildGlobalGrid() {
  const grid = $('#globalFilters');
  if (!grid || !state.options) return;
  grid.innerHTML = '';
  const o = state.options;

  [['plants', 'Plant'], ['zones', 'Zone'], ['locations', 'Location'], ['sublocations', 'Sublocation'],
   ['departments', 'Department'], ['roles', 'Role'], ['users', 'Users']]
    .forEach(([key, label]) => msc(key, label, o[key] || [], grid));

  const act = document.createElement('div');
  act.className = 'ehs-field';
  act.innerHTML = `<label>Activity</label>
    <select class="form-control" id="fActivity"><option value="All">All Activities</option><option>Hazard</option><option>Injury</option><option>Inspection</option></select>`;
  grid.appendChild(act);

  // date range: From date / To date
  [['date_from', 'From date'], ['date_to', 'To date']].forEach(([key, label]) => {
    const f = document.createElement('div');
    f.className = 'ehs-field';
    f.innerHTML = `<label>${label}</label><input type="date" class="form-control" id="f_${key}" value="${esc(state.filters[key])}">`;
    grid.appendChild(f);
    f.querySelector('input').addEventListener('change', e => {
      state.filters[key] = e.target.value;
      const { date_from: a, date_to: b } = state.filters;
      if (a && b && a > b) { // keep the range valid
        const other = key === 'date_from' ? 'date_to' : 'date_from';
        state.filters[other] = e.target.value;
        const el = $('#f_' + other);
        if (el) el.value = e.target.value;
      }
      // applied when the Filter button is pressed
    });
  });

  // module filters (Status, Hazard type, ...) continue in this same row, right after To date
  const holder = document.createElement('div');
  holder.id = 'activityFilters';
  holder.style.display = 'contents';
  grid.appendChild(holder);

  // Filter + Reset buttons: last items in the row, right of the last dropdown
  const btns = document.createElement('div');
  btns.className = 'ehs-field ehs-btnfield';
  btns.innerHTML = `
    <button type="button" class="btn btn-primary" id="btnFilter"><i class="fas fa-filter mr-1"></i>Filter</button>
    <button type="button" class="btn btn-secondary" id="btnReset"><i class="fas fa-redo mr-1"></i>Reset</button>`;
  grid.appendChild(btns);

  const sel = act.querySelector('select');
  sel.value = state.filters.activity;
  sel.addEventListener('change', e => {
    state.filters.activity = e.target.value;
    ['status', 'hazard_types', 'risks', 'templates', 'categories', 'incident_types']
      .forEach(k => { state.filters[k] = []; });
    refresh();
  });

  renderActivityFilters(); // the grid was just rebuilt, so refill the module filters
}

function renderActivityFilters() {
  const box = $('#activityFilters');
  if (!box) return;
  box.innerHTML = '';

  // module dropdowns: [filter key, label, option list]; none when Activity is All
  const extra = {
    Hazard: [['hazard_types', 'Hazard type'], ['risks', 'Risk']],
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
  reloadOptions().then(refresh);
}

/* ---------- RENDER DATA ---------- */
function renderKPIs(d) {
  const k = d.kpis || {};
  const cells = [
    ['Total EHS', k.total, 'Activities', 'blue', 'fa-layer-group'],
    ['Open', k.open, 'Reported / Scheduled', 'blue', 'fa-folder-open'],
    ['In Progress', k.in_progress, 'Action assigned', 'teal', 'fa-spinner'],
    ['Closed', k.closed, 'Closed Late / Closed', 'green', 'fa-check-circle'],
    ['Overdue', k.overdue, 'Past deadline', 'red', 'fa-exclamation-circle'],
    ['Others', k.others, 'Remaining statuses', 'gray', 'fa-ellipsis-h'],
  ];
  $('#kpis').innerHTML = cells.map(([t, v, s, tone, icon]) => `
    <div class="ehs-kpi tone-${tone}">
      <div class="ehs-kpi-top"><span>${t}</span><i class="fas ${icon} text-muted"></i></div>
      <strong>${fmt(v || 0)}</strong><small>${s}</small>
    </div>`).join('');
  $('#genAt').textContent = 'Updated ' + new Date(d.generated_at || Date.now()).toLocaleTimeString();
}

/* ---------- CHARTS (ECharts) ---------- */
const FONT = 13; // one text size for every chart
const RED = '#dc3545', AMBER = '#f0ad4e', BLUE = '#007bff', GREEN = '#28a745', TEAL = '#17a2b8';

// chart sizes live here too, so a stale CSS file can never leave the boxes 0px high
const CHART_IDS = ':is(#donut,#barsOpenClosed,#trend,#riskDist,#plantLoad,#deptLoad,#aging)';
document.head.insertAdjacentHTML('beforeend', `<style>.ehs-dash ${CHART_IDS}{width:100%;height:300px}.ehs-dash #deptLoad{height:720px}.ehs-dash .ehs-full ${CHART_IDS}{height:70vh}.ehs-dash .ehs-field>input[type=date]{height:36px;background:#fff}.ehs-dash .ehs-btnfield{display:flex;gap:8px;align-items:flex-end}.ehs-dash .ehs-btnfield .btn{height:36px}</style>`);

function draw(id, option, values) {
  const el = $('#' + id);
  if (!window.echarts) { el.textContent = 'Chart library did not load'; return null; }
  let chart = echarts.getInstanceByDom(el);
  if (!chart) {
    el.innerHTML = '';
    chart = echarts.init(el);
    new ResizeObserver(() => chart.resize()).observe(el); // also handles full screen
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
    title: {
      text: String(total), subtext: unit, left: '31%', top: '41%', textAlign: 'center', itemGap: 2,
      textStyle: { fontSize: 24 }, subtextStyle: { fontSize: FONT },
    },
    legend: {
      orient: 'vertical', right: 8, top: 'middle', itemGap: 16, textStyle: { fontSize: FONT, rich: { l: { fontSize: FONT, width: 76 }, n: { fontWeight: 'bold', width: 40, align: 'right' } } },
      formatter: name => `{l|${name}}{n|${value(name)}}`,
    },
    series: [{
      type: 'pie', radius: ['48%', '74%'], center: ['32%', '50%'], avoidLabelOverlap: true,
      itemStyle: { borderRadius: 6, borderColor: '#fff', borderWidth: 2 },
      label: { show: true, position: 'inside', formatter: p => p.value ? p.value : '', color: '#fff', fontSize: FONT, fontWeight: 'bold' },
      emphasis: { scaleSize: 8 },
      data,
    }],
  };
}

function setActivity(name) {
  state.filters.activity = state.filters.activity === name ? 'All' : name;
  ['status', 'hazard_types', 'risks', 'templates', 'categories', 'incident_types'].forEach(k => { state.filters[k] = []; });
  rebuildGlobalGrid();
  refresh();
}

/* ---------- EHS activity mix: Donut (default) or Treemap ---------- */
let donutView = 'donut';

function donutTreemapOption(data, colors) {
  return {
    tooltip: tip({ trigger: 'item', formatter: '{b}: {c}' }),
    series: [{
      name: 'Activities', type: 'treemap', roam: false, nodeClick: false,
      breadcrumb: { show: false }, width: '100%', height: '100%',
      itemStyle: { gapWidth: 3, borderRadius: 6 },
      label: { show: true, fontSize: FONT, color: '#fff', formatter: '{b}\n{c}' },
      data: data.filter(x => x.value > 0).map((x, i) => ({ ...x, itemStyle: { color: colors[i % colors.length] } })),
    }],
  };
}

function renderDonut(d) {
  const data = Object.entries(d.activity_mix || {}).map(([name, value]) => ({ name, value }));
  const colors = ['#2875d0', '#0d9488', '#e59a28'];
  const el = $('#donut');
  let bar = $('#donutViews');
  if (!bar) {
    el.insertAdjacentHTML('beforebegin', '<div id="donutViews" class="btn-group btn-group-sm mb-2">' +
      [['donut', 'Donut'], ['treemap', 'Treemap']]
        .map(([k, l]) => `<button type="button" class="btn btn-outline-primary" data-view="${k}">${l}</button>`).join('') + '</div>');
    bar = $('#donutViews');
    bar.addEventListener('click', e => {
      const b = e.target.closest('[data-view]');
      if (b) { donutView = b.dataset.view; renderDonut(state.data); }
    });
  }
  $$('[data-view]', bar).forEach(b => b.classList.toggle('active', b.dataset.view === donutView));

  const option = donutView === 'treemap'
    ? donutTreemapOption(data, colors)
    : donutOption(data, colors, 'activities');
  const c = draw('donut', option, data.map(x => x.value));
  c?.on('click', p => setActivity(p.name));
}

function renderAging(d) {
  const data = (d.aging || []).map(a => ({ name: a.label, value: a.count }));
  draw('aging', donutOption(data, [GREEN, BLUE, AMBER, RED], 'pending'), data.map(x => x.value));
}

function renderOpenClosed(d) {
  const colors = { Open: BLUE, REPORTED: BLUE, 'In Progress': TEAL, Closed: GREEN, CLOSED: GREEN, Overdue: RED, OVERDUE: RED };
  const rows = d.matrix?.rows || [];
  const c = draw('barsOpenClosed', {
    tooltip: axisTip(), grid,
    xAxis: { type: 'value', minInterval: 1, axisLabel: text },
    yAxis: { type: 'category', inverse: true, data: rows.map(r => r.label), axisLabel: text },
    series: [{
      name: 'Records', type: 'bar', barWidth: '60%', label: { show: true, position: 'right', fontSize: FONT },
      data: rows.map(r => ({ value: r.total, itemStyle: { color: colors[r.key] || '#6c757d', borderRadius: [0, 4, 4, 0] } })),
    }],
  }, rows.map(r => r.total));
  c?.on('click', p => { // click a bar to filter, click again to clear
    const key = rows[p.dataIndex].key;
    state.filters.status = state.filters.status[0] === key ? [] : [key];
    refresh();
  });
}

function barOption(name, labels, values, color) {
  return {
    tooltip: axisTip(), grid,
    xAxis: [{ type: 'category', data: labels, axisTick: { alignWithLabel: true }, axisLabel: { interval: 0, rotate: labels.length > 6 ? 35 : 0, fontSize: FONT } }],
    yAxis: [{ type: 'value', minInterval: 1, axisLabel: text }],
    series: [{ name, type: 'bar', barWidth: '60%', data: values, label: { show: true, position: 'top', fontSize: FONT },
      itemStyle: { color, borderRadius: [4, 4, 0, 0] }, emphasis: { focus: 'series', itemStyle: { shadowBlur: 10, shadowColor: 'rgba(0,0,0,.25)' } } }],
  };
}

function renderRisk(d) {
  const r = d.risk || [], values = r.map(x => x.count);
  draw('riskDist', barOption('Hazards', r.map(x => x.label), values, RED), values);
}

/* ---------- Plant-wise open actions: Stacked bar or Rose (no treemap) ---------- */
let plantView = 'stacked';

function plantOption(rows, view = plantView) {
  const names = rows.map(r => r.name), totals = rows.map(r => r.open);
  if (view === 'stacked') {
    const part = (name, color, data, extra) => ({ name, type: 'bar', stack: 'open', barMaxWidth: 34, data, itemStyle: { color }, emphasis: { focus: 'series' },
      label: { show: true, fontSize: FONT, color: '#fff', formatter: p => p.value || '' }, ...extra });
    return {
      tooltip: axisTip(), legend: { top: 0, data: ['Overdue', 'Open / in progress'], textStyle: text }, grid: { ...grid, top: 34, right: '9%' },
      xAxis: { type: 'value', minInterval: 1, axisLabel: text },
      yAxis: { type: 'category', inverse: true, data: names, axisLabel: text },
      dataZoom: rows.length > 8 ? [{ type: 'slider', yAxisIndex: 0, startValue: 0, endValue: 7, width: 14 }] : [],
      series: [
        part('Overdue', RED, rows.map(r => r.overdue)),
        part('Open / in progress', BLUE, rows.map(r => r.open - r.overdue)),
        // invisible layer that prints each plant's total after its bar
        { name: 'Total', type: 'bar', stack: 'open', data: rows.map(() => 0), tooltip: { show: false },
          label: { show: true, position: 'right', fontSize: FONT, fontWeight: 'bold', formatter: p => totals[p.dataIndex] } },
      ],
    };
  }
  const data = rows.map(r => ({ name: r.name, value: r.open }));
  return {
    color: ['#5470c6', '#91cc75', '#fac858', '#ee6666', '#73c0de', '#3ba272', '#fc8452', '#9a60b4'],
    tooltip: tip({ trigger: 'item', formatter: '{b}: {c} open actions' }),
    series: [{
      name: 'Open actions', type: 'pie', roseType: 'area', radius: [25, '72%'],
      itemStyle: { borderRadius: 6 }, data,
      label: { show: true, fontSize: FONT, formatter: '{b}\n{c}' },
    }],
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
  c?.on('click', p => { // click a plant to filter, click again to clear
    const plant = state.options?.plants.find(o => o.name === p.name);
    if (!plant) return;
    state.filters.plants = String(state.filters.plants[0]) === String(plant.id) ? [] : [String(plant.id)];
    onFilterChange('plants');
  });
}

function renderDeptLoad(d) {
  const rows = d.dept_load || [];
  const colors = ['#5470c6', '#91cc75', '#fac858', '#ee6666', '#73c0de', '#3ba272', '#fc8452', '#9a60b4', '#3ba2b8', '#c47fd5', '#7a8b99', '#e07b91'];
  const totalOpen = rows.reduce((s, r) => s + r.open, 0);
  const totalOverdue = rows.reduce((s, r) => s + r.overdue, 0);
  const picked = state.filters.departments.map(String);
  const deptId = name => state.options?.departments.find(o => o.name === name)?.id;
  const center = ['50%', '42%']; // moved up so the bottom legend does not touch the labels

  const c = draw('deptLoad', {
    tooltip: tip({
      trigger: 'item',
      formatter: p => p.seriesIndex === 1
        ? `${echarts.format.encodeHTML(p.name)}<br>Pending: ${p.value} (${p.percent}%)<br>Overdue: ${rows[p.dataIndex].overdue}`
        : `All departments<br>${echarts.format.encodeHTML(p.name)}: ${p.value} (${p.percent}%)`,
    }),
    legend: { type: 'scroll', bottom: 0, data: rows.map(r => r.name), textStyle: text },
    series: [
      { // inner pie: pending split into overdue and on track, all departments together
        name: 'Status', type: 'pie', radius: [0, '30%'], center,
        label: { position: 'inner', fontSize: FONT, color: '#fff', formatter: p => p.value ? `${p.name}\n${p.value}` : '' },
        labelLine: { show: false },
        data: [
          { value: totalOpen - totalOverdue, name: 'On track', itemStyle: { color: BLUE } },
          { value: totalOverdue, name: 'Overdue', itemStyle: { color: RED } },
        ],
      },
      { // outer ring: pending actions per department (click to filter)
        name: 'Pending actions', type: 'pie', selectedMode: 'single', radius: ['45%', '60%'], center,
        labelLine: { length: 30 },
        label: {
          formatter: '{a|{a}}{abg|}\n{hr|}\n  {b|{b}：}{c}  {per|{d}%}  ',
          backgroundColor: '#F6F8FC', borderColor: '#8C8D8E', borderWidth: 1, borderRadius: 4,
          rich: {
            a: { color: '#6E7079', lineHeight: 22, align: 'center', fontSize: FONT },
            hr: { borderColor: '#8C8D8E', width: '100%', borderWidth: 1, height: 0 },
            b: { color: '#4C5058', fontSize: FONT, fontWeight: 'bold', lineHeight: 30 },
            per: { color: '#fff', backgroundColor: '#4C5058', padding: [3, 4], borderRadius: 4, fontSize: FONT },
          },
        },
        data: rows.map((r, i) => ({
          value: r.open, name: r.name,
          itemStyle: { color: colors[i % colors.length] },
          selected: picked.includes(String(deptId(r.name))), // highlights the active department filter
        })),
      },
    ],
  }, rows.map(r => r.open));

  c?.on('click', p => { // click a department to filter, click again to clear
    if (p.seriesIndex !== 1) return;
    const dept = state.options?.departments.find(o => o.name === p.name);
    if (!dept) return;
    state.filters.departments = String(state.filters.departments[0]) === String(dept.id) ? [] : [String(dept.id)];
    onFilterChange('departments');
  });
}

function renderTrend(d) {
  const t = d.trend || {};
  const series = [['Hazards', t.hazards || []], ['Injuries', t.injuries || []], ['Inspections', t.inspections || []]];
  draw('trend', {
    color: ['#2875d0', '#0d9488', '#e59a28'],
    tooltip: tip({ trigger: 'axis', axisPointer: { type: 'cross' } }),
    legend: { data: series.map(s => s[0]), left: 0, textStyle: text },
    grid: { ...grid, top: 45 },
    xAxis: { type: 'category', boundaryGap: false, axisLabel: text,
      data: (t.labels || []).map(m => new Date(m + '-01T00:00:00').toLocaleString('en', { month: 'short' }) + ' ' + m.slice(2, 4)) },
    yAxis: { type: 'value', minInterval: 1, axisLabel: text },
    series: series.map(([name, data]) => ({ name, type: 'line', stack: 'Total', smooth: true, areaStyle: { opacity: 0.35 }, emphasis: { focus: 'series' }, data })),
  }, series.flatMap(s => s[1]));
}

function renderHeatmap(d) {
  const hm = d.heatmap || { months: [], rows: [] };
  if (!hm.months.length || !hm.rows.length) { $('#heatmap').innerHTML = '<div class="ehs-muted">No data</div>'; return; }
  const tone = v => v == null ? 'h0' : v >= 90 ? 'h1' : v >= 85 ? 'h2' : v >= 80 ? 'h3' : 'h4';
  const month = m => new Date(m + '-01T00:00:00').toLocaleString('en', { month: 'short' }) + ' ' + m.slice(2, 4);
  $('#heatmap').innerHTML = `
    <div class="ehs-heat" style="grid-template-columns:90px repeat(${hm.months.length},minmax(46px,1fr))">
      <div></div>${hm.months.map(m => `<div class="head">${month(m)}</div>`).join('')}
      ${hm.rows.map(r => `<div class="rowname">${esc(r.name)}</div>${r.values.map(v => `<div class="${tone(v)}">${v == null ? '—' : v + '%'}</div>`).join('')}`).join('')}
    </div>`;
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

/* ---------- MAIN LOOP ---------- */
async function refresh() {
  try {
    const d = state.data = await getJSON('data');
    if (!$('#kpis')) return;

    // one failing widget must not blank the others
    [renderKPIs, renderDonut, renderOpenClosed, renderTrend, renderRisk, renderPlantLoad, renderDeptLoad, renderAging,
     renderHeatmap, renderTables, renderActivityFilters].forEach(fn => { try { fn(d); } catch (e) { console.error(fn.name, e); } });

    if ($('#appliedSummary')) {
      const { date_from: a, date_to: b } = state.filters;
      $('#appliedSummary').textContent = `${state.filters.activity} · ${state.filters.plants.length || 'all'} plant(s)` +
        (a || b ? ` · ${a || '…'} → ${b || '…'}` : '');
    }
    left = 60; // restart the live countdown after every load
    paintLive();
    if (window.EHSR && window.EHSR.load) { window.EHSDEMO = d; window.EHSR.load(); } // report cards follow every filter
  } catch (err) {
    console.error('Failed to load dashboard data', err);
    if ($('#kpis')) $('#kpis').innerHTML = '<div class="text-danger p-3">Could not load dashboard data. Reload the page to try again.</div>';
  }
}

/* ---------- LIVE REFRESH: every card, 60 second countdown ---------- */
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
  if (left === 0 && !$('.mspop.show')) { left = 60; refresh(); } // waits while a dropdown is open
  paintLive();
}, 1000);
document.addEventListener('click', e => {
  if (!e.target.closest('#liveBtn')) return;
  live = !live; left = 60;
  try { localStorage.setItem('ehsLive', live ? '1' : '0'); } catch (err) {}
  paintLive();
});
document.addEventListener('DOMContentLoaded', paintLive);

// no icon buttons on the Hazard / Injury / Inspection cards; summary line under each chart
document.head.insertAdjacentHTML('beforeend', '<style>.ehs-dash .ehsr-tools{display:none!important}.ehs-dash .ehs-insight{margin:0 16px 14px;padding:10px 12px;border-left:3px solid #007bff;background:#f4f8fc;border-radius:6px;font-weight:600}.ehs-dash .ehs-insight:empty{display:none}</style>');

/* ---------- WIRING ---------- */
document.addEventListener('DOMContentLoaded', () => {
  $$('.ehs-tab').forEach(t => t.addEventListener('click', () => { currentTab = t.dataset.tab; renderTables(state.data || {}); }));

  // the buttons are rebuilt with the filter grid, so listen on the document
  document.addEventListener('click', e => {
    if (e.target.closest('#btnFilter')) {
      reloadOptions().then(refresh);
      return;
    }
    if (e.target.closest('#btnReset')) {
      for (const k in state.filters) state.filters[k] = k === 'activity' ? 'All' : k.startsWith('date_') ? '' : [];
      msOpen = null;
      reloadOptions().then(refresh);
    }
  });

  reloadOptions();
  refresh();
});
})();