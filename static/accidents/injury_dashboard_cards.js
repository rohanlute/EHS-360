/* Injury Management Dashboard: info, download and full screen on every card.
   Load after the page's own chart script, with html2canvas loaded before it. */
(function () {
'use strict';

const $ = (s, r = document) => r.querySelector(s);
const $$ = (s, r = document) => Array.from(r.querySelectorAll(s));
const sum = a => a.reduce((x, y) => x + (+y || 0), 0);
const pct = (n, t) => (t ? Math.round(n * 100 / t) : 0);
const topIdx = a => a.reduce((b, v, i) => (v > a[b] ? i : b), 0);
const num = el => parseInt(String(el ? el.textContent : '').replace(/\D/g, ''), 10) || 0;
const slug = s => s.toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-|-$/g, '');
const NONE = 'No records for the selected filters.';
const DASH_TITLE = 'Injury Management Dashboard';

/* ---------- live summaries, built from the charts on the page ---------- */
function series(id) {
  const c = window.Chart && Chart.getChart(id);
  if (!c) return null;
  return { labels: (c.data.labels || []).map(String), data: ((c.data.datasets[0] || {}).data || []).map(Number) };
}

function leader(id, noun) {
  const s = series(id);
  if (!s || !sum(s.data)) return NONE;
  const t = sum(s.data), i = topIdx(s.data);
  const rest = s.labels.map((l, j) => (j !== i && s.data[j] ? `${l} ${s.data[j]}` : null)).filter(Boolean);
  return `${s.labels[i]} is the largest ${noun}: ${s.data[i]} of ${t} injuries (${pct(s.data[i], t)}%).` +
    (rest.length ? ` Others: ${rest.join(', ')}.` : '');
}

const CHARTS = {
  incidentTypeChart: ['Share of injuries by injury type for the selected filters.',
    () => leader('incidentTypeChart', 'injury type')],
  monthlyTrendChart: ['Injuries per month over the last 6 months, for the selected filters.', () => {
    const s = series('monthlyTrendChart');
    if (!s || !sum(s.data)) return NONE;
    const t = sum(s.data), i = topIdx(s.data), n = s.data.length - 1;
    return `${t} injuries over ${s.labels.length} month(s). Busiest month: ${s.labels[i]} (${s.data[i]}). ` +
      `Latest month, ${s.labels[n]}: ${s.data[n]}.`;
  }],
  severityChart: ['Injuries counted by injury type code, for example LTI, MTC or FA.',
    () => leader('severityChart', 'type code')],
  statusChart: ['Injuries by current status. Click a bar to open the list for that status.',
    () => leader('statusChart', 'status')],
};

const totalInjuries = () => num($('.stat-card.primary .stat-number'));
const KPIS = {
  primary: ['All injury reports matching the selected filters.',
    n => `${n} injuries in total.`],
  success: ['Injuries whose status is Closed.',
    n => `${n} of ${totalInjuries()} injuries are closed (${pct(n, totalInjuries())}%).`],
  warning: ['Injuries in the current month, or in the months chosen in the Month filter.',
    (n, label) => `${n} injuries in ${label.toLowerCase()}, ${pct(n, totalInjuries())}% of the total shown.`],
  danger: ['Injury reports that were rejected during approval.',
    n => `${n} rejected report(s), ${pct(n, totalInjuries())}% of all injuries shown.`],
};

/* ---------- styles ---------- */
document.head.insertAdjacentHTML('beforeend', `<style>
.dashboard-card{position:relative}
.section-header{display:flex;justify-content:space-between;align-items:center;gap:10px}
.inj-tools{display:inline-flex;gap:8px;flex-shrink:0}
.inj-tools button{width:33px;height:33px;padding:0;border:1px solid #e4e6ea;border-radius:50%;background:#f0f1f3;color:#222;display:inline-flex;align-items:center;justify-content:center;cursor:pointer;font-size:13px}
.inj-tools button:hover{background:#e2e5e9;color:#007bff}
.inj-tools button.on{background:#007bff;border-color:#007bff;color:#fff}
.inj-tools.kpi{position:absolute;right:10px;bottom:10px;opacity:0;transition:opacity .15s;z-index:3}
.inj-tools.kpi button{width:28px;height:28px;font-size:12px}
.dashboard-card:hover .inj-tools.kpi,.dashboard-card:focus-within .inj-tools.kpi,.inj-full .inj-tools.kpi{opacity:1}
@media(hover:none){.inj-tools.kpi{opacity:1}}
.inj-insight{margin:12px 0 0;padding:10px 12px;border-left:3px solid #007bff;background:#f4f8fc;border-radius:6px;font-size:.85rem;color:#212529;text-align:left;font-weight:500;text-transform:none;letter-spacing:0}
.inj-insight[hidden]{display:none}
.inj-insight .a{color:#6c757d;font-weight:400;margin-bottom:4px}
.inj-insight .s{font-weight:600}
.inj-back{position:fixed;inset:0;background:rgba(0,0,0,.5);z-index:1040}
.dashboard-card.inj-full{position:fixed!important;inset:5vh 5vw;z-index:1050;margin:0;overflow:auto;background:#fff;transform:none!important}
.dashboard-card.inj-kpi.inj-full{inset:25vh 20vw}
.inj-full .chart-container{height:62vh}
.inj-full .chart-container canvas{max-height:none}
.inj-full .stat-card .stat-number{font-size:5rem}
.inj-full .stat-card .stat-label{font-size:1.2rem}
.inj-dlwrap{position:fixed;left:-10000px;top:0;background:#fff}
.inj-dlhead{padding:12px 18px;background:linear-gradient(135deg,#007bff,#17a2b8);color:#fff;font-weight:700;font-size:13px;display:flex;justify-content:space-between;gap:16px}
.inj-dlfoot{padding:14px 18px 16px;background:#f8f9fa;border-top:3px solid #007bff;color:#212529}
.inj-dlfoot b{display:block;font-size:12px;letter-spacing:.05em;text-transform:uppercase;color:#007bff;margin-top:8px}
.inj-dlfoot b:first-child{margin-top:0}
.inj-dlfoot p{margin:3px 0 0;font-size:14px;line-height:1.55}
.inj-dlfoot small{display:block;margin-top:10px;color:#6c757d;font-size:11.5px}
.inj-toast{position:fixed;bottom:22px;left:50%;transform:translateX(-50%);background:#343a40;color:#fff;padding:10px 18px;border-radius:6px;font-size:13px;font-weight:600;z-index:2000}
</style>`);

/* ---------- helpers ---------- */
function toast(msg) {
  const t = document.createElement('div');
  t.className = 'inj-toast';
  t.textContent = msg;
  document.body.appendChild(t);
  setTimeout(() => t.remove(), 2200);
}

const filtersText = () => {
  const f = $$('.active-filter-badge').map(b => b.textContent.replace(/\s+/g, ' ').trim()).filter(Boolean);
  return f.length ? f.join('; ') : 'None (all data)';
};

function toolsHTML(kpi) {
  return `<span class="inj-tools${kpi ? ' kpi' : ''}">` +
    [['info', 'fa-info-circle', 'About this card'], ['dl', 'fa-download', 'Download image'], ['full', 'fa-expand', 'Full screen']]
      .map(([t, i, n]) => `<button type="button" data-tool="${t}" title="${n}" aria-label="${n}"><i class="fas ${i}"></i></button>`).join('') +
    '</span>';
}

/* ---------- attach tools to every card ---------- */
function setup() {
  $$('.dashboard-card').forEach(card => {
    const stat = $('.stat-card', card);
    const canvas = $('canvas', card);
    const head = $('.section-header h5', card);
    let cfg = null, host = null;

    if (stat) {
      const kind = ['primary', 'success', 'warning', 'danger'].find(k => stat.classList.contains(k));
      if (!kind) return;
      const label = () => ($('.stat-label', stat).textContent || '').replace(/\s+/g, ' ').trim();
      cfg = {
        title: label(), about: KPIS[kind][0],
        summary: () => KPIS[kind][1](num($('.stat-number', stat)), label()),
      };
      card.classList.add('inj-kpi');
      card.insertAdjacentHTML('beforeend', toolsHTML(true));
      host = stat;
    } else if (canvas && CHARTS[canvas.id]) {
      cfg = { title: head.textContent.trim(), about: CHARTS[canvas.id][0], summary: CHARTS[canvas.id][1] };
    } else if (head && /Overdue/i.test(head.textContent)) {
      cfg = {
        title: head.textContent.trim(),
        about: 'Investigations that are past their deadline and still not completed (up to 5 shown).',
        summary: () => {
          const items = $$('.alert-card', card);
          if (!items.length) return 'No overdue investigations.';
          const first = $('h6', items[0]);
          return `${items.length} overdue investigation(s) shown. Most urgent: ${first ? first.textContent.trim() : '—'}.`;
        },
      };
    } else if (head && /Recent Incidents/i.test(head.textContent)) {
      cfg = {
        title: head.textContent.trim(),
        about: 'The latest injury reports for the selected filters.',
        summary: () => {
          const rows = $$('tbody tr', card).filter(r => !r.querySelector('td[colspan]'));
          if (!rows.length) return 'No recent incidents found.';
          const c = $$('td', rows[0]).map(td => td.textContent.replace(/\s+/g, ' ').trim());
          return `${rows.length} recent incident(s) listed. Latest: ${c[0]} (${c[1]}) on ${c[2]}, status ${c[3]}.`;
        },
      };
    }
    if (!cfg) return;

    if (!stat) {
      const sh = head.closest('.section-header');
      sh.insertAdjacentHTML('beforeend', toolsHTML(false));
      host = $('.card-body', card) || card;
    }
    host.insertAdjacentHTML('beforeend', '<div class="inj-insight" aria-live="polite" hidden><div class="a"></div><div class="s"></div></div>');
    card._inj = cfg;
  });
}

/* ---------- info ---------- */
function info(card, cfg, force) {
  const box = $('.inj-insight', card), btn = $('[data-tool=info]', card);
  const show = force != null ? force : box.hidden;
  if (show) {
    $('.a', box).textContent = cfg.about;
    $('.s', box).textContent = cfg.summary();
  }
  box.hidden = !show;
  btn.classList.toggle('on', show);
}

/* ---------- full screen ---------- */
let back = null;
function full(card, cfg, on) {
  const box = $('.inj-insight', card);
  card.classList.toggle('inj-full', on);
  document.body.style.overflow = on ? 'hidden' : '';
  $('[data-tool=full] i', card).className = on ? 'fas fa-compress' : 'fas fa-expand';
  if (on) {
    card.dataset.infoWas = box.hidden ? '0' : '1';
    back = document.createElement('div');
    back.className = 'inj-back';
    back.addEventListener('click', () => full(card, cfg, false));
    document.body.appendChild(back);
    info(card, cfg, true);
  } else {
    if (back) { back.remove(); back = null; }
    info(card, cfg, card.dataset.infoWas === '1');
  }
  setTimeout(() => $$('canvas', card).forEach(cv => { const ch = window.Chart && Chart.getChart(cv); if (ch) ch.resize(); }), 60);
}

/* ---------- download: card image + description footer ---------- */
function download(card, cfg) {
  if (!window.html2canvas) return toast('Image library did not load.');
  toast('Preparing image…');

  const clone = card.cloneNode(true);
  clone.classList.remove('inj-full', 'inj-kpi');
  clone.style.cssText = 'margin:0;transform:none;box-shadow:none;position:static;inset:auto;overflow:visible;border-radius:0';
  const src = card.querySelectorAll('canvas'), dst = clone.querySelectorAll('canvas');
  src.forEach((c, i) => {
    const img = new Image();
    img.src = c.toDataURL('image/png');
    img.style.cssText = `display:block;width:${c.clientWidth}px;height:${c.clientHeight}px`;
    dst[i].parentNode.replaceChild(img, dst[i]);
  });
  $$('.inj-tools,.inj-insight', clone).forEach(e => e.remove());

  const stamp = new Date().toLocaleString();
  const wrap = document.createElement('div');
  wrap.className = 'inj-dlwrap';
  wrap.style.width = Math.max(card.offsetWidth, 420) + 'px';
  wrap.innerHTML = '<div class="inj-dlhead"><span></span><span></span></div>';
  wrap.firstChild.children[0].textContent = DASH_TITLE;
  wrap.firstChild.children[1].textContent = stamp;
  wrap.appendChild(clone);

  const foot = document.createElement('div');
  foot.className = 'inj-dlfoot';
  foot.innerHTML = '<b>About</b><p></p><b>Summary</b><p></p><small></small>';
  const p = foot.querySelectorAll('p');
  p[0].textContent = cfg.about;
  p[1].textContent = cfg.summary();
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
document.addEventListener('click', e => {
  const b = e.target.closest('.inj-tools button');
  if (!b) return;
  e.preventDefault(); // KPI cards sit inside links
  e.stopPropagation();
  const card = b.closest('.dashboard-card'), cfg = card && card._inj;
  if (!cfg) return;
  const t = b.dataset.tool;
  if (t === 'dl') download(card, cfg);
  else if (t === 'full') full(card, cfg, !card.classList.contains('inj-full'));
  else info(card, cfg);
}, true);

document.addEventListener('keydown', e => {
  if (e.key !== 'Escape') return;
  const c = $('.dashboard-card.inj-full');
  if (c && c._inj) full(c, c._inj, false);
});

if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', setup);
else setup();
})();