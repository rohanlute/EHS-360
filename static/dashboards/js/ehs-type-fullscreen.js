/* Full screen popup with description for the Inspection template and Injury type cards.
   Load after combined_dashboard.js. */
(function () {
'use strict';

document.head.insertAdjacentHTML('beforeend', `<style>
.ehs-dash #templateCard.ehs-full,.ehs-dash #injuryTypeCard.ehs-full{overflow-y:auto}
.ehs-dash .ehs-full #templateChart,.ehs-dash .ehs-full #injuryTypeChart{height:55vh!important}
.ehs-dash .ehs-full [data-tc=full] i:before{content:"\\f066"}
.ehs-dash #templateCard.ehs-full>.tc-info,.ehs-dash #injuryTypeCard.ehs-full>.tc-info{margin:8px 0 0;padding:10px 12px;border-left:3px solid #007bff;border-radius:6px;background:#f4f8fc}
.ehs-dash .ehs-full>.tc-info .small{display:none}
.ehs-dash .ehs-full>.tc-info>div{margin:0!important}
.ehs-dash .ehs-full>.tc-info>div:nth-child(2){color:#6c757d;margin-bottom:4px!important}
.ehs-dash .ehs-full>.tc-info>div:nth-child(4){font-weight:600}
</style>`);

let open = null;   // { card, info, back, wasHidden, next }

function close() {
  if (!open) return;
  const { card, info, back, wasHidden, next } = open;
  card.classList.remove('ehs-full');
  card.insertBefore(info, next);   // description goes back to its old place
  info.hidden = wasHidden;
  back.remove();
  document.body.style.overflow = '';
  open = null;
}

function show(card) {
  const info = card.querySelector('.tc-info');
  const back = document.createElement('div');
  back.className = 'ehs-back';
  back.addEventListener('click', close);
  open = { card, info, back, wasHidden: info.hidden, next: info.nextElementSibling };
  document.body.appendChild(back);
  document.body.style.overflow = 'hidden';
  card.appendChild(info);          // below the chart, like Observation status
  info.hidden = false;
  card.classList.add('ehs-full');
}

// capture phase: runs instead of the old browser full screen handler
document.addEventListener('click', e => {
  const btn = e.target.closest('#templateCard [data-tc=full], #injuryTypeCard [data-tc=full]');
  if (!btn) return;
  e.preventDefault();
  e.stopPropagation();
  const card = btn.closest('.card');
  if (open) close(); else show(card);
}, true);

document.addEventListener('keydown', e => { if (e.key === 'Escape') close(); });
})();