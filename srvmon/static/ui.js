'use strict';
/* DOM helpers. Text always goes in through text nodes, so server data can never become markup. */
const HANDLERS = ['onclick', 'oninput', 'onchange', 'onsubmit', 'onkeydown'];

function h(tag, props, ...children) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(props || {})) {
    if (v === undefined || v === null || v === false) continue;
    if (HANDLERS.includes(k)) el[k] = v;
    else if (k === 'style') Object.assign(el.style, v);
    else if (k === 'checked') { el.checked = true; }
    else if (k === 'value' && tag !== 'option') el._value = v;
    else if (k === 'key') el.dataset.key = v;
    else if (k === 'tip') el.dataset.tip = v;
    else el.setAttribute(k, v === true ? '' : v);
  }
  append(el, children);
  if (el._value !== undefined) el.value = el._value;
  return el;
}
function append(el, children) {
  for (const c of children) {
    if (c === null || c === undefined || c === false) continue;
    if (Array.isArray(c)) append(el, c);
    else el.appendChild(c instanceof Node ? c : document.createTextNode(String(c)));
  }
}

/* Update `parent` to contain `nodes`, reusing existing elements so focus, scroll and selection survive a refresh. */
function patch(parent, ...nodes) {
  const focused = document.activeElement;
  const holder = document.createDocumentFragment();
  append(holder, nodes);
  patchChildren(parent, holder);
  if (focused && focused !== document.activeElement && focused.isConnected) focused.focus({ preventScroll: true });
}
function patchChildren(oldParent, newParent) {
  const keyed = new Map(); const loose = [];
  for (const c of [...oldParent.childNodes]) {
    if (c.dataset && c.dataset.key && !keyed.has(c.dataset.key)) keyed.set(c.dataset.key, c); else loose.push(c);
  }
  let li = 0;
  const result = [...newParent.childNodes].map((n) => {
    let o;
    const key = n.dataset && n.dataset.key;
    if (key) { o = keyed.get(key); if (o && o.tagName === n.tagName) keyed.delete(key); else o = undefined; }
    else if (li < loose.length && loose[li].nodeName === n.nodeName && !(loose[li].dataset && loose[li].dataset.key)) o = loose[li++];
    if (!o) return n;
    morph(o, n);
    return o;
  });
  const keep = new Set(result);
  for (const c of [...oldParent.childNodes]) if (!keep.has(c)) c.remove();
  result.forEach((n, i) => { if (oldParent.childNodes[i] !== n) oldParent.insertBefore(n, oldParent.childNodes[i] || null); });
}
function morph(o, n) {
  if (o.nodeType !== 1) { if (o.nodeValue !== n.nodeValue) o.nodeValue = n.nodeValue; return; }
  if (o._chart && n._chart) { o._chart.update(n._chart.spec); return; }
  for (const a of [...o.attributes]) if (a.name !== 'style' && a.name !== 'open' && !n.hasAttribute(a.name)) o.removeAttribute(a.name);
  for (const a of [...n.attributes]) if (a.name !== 'style' && a.name !== 'open' && o.getAttribute(a.name) !== a.value) o.setAttribute(a.name, a.value);
  if (o.style.cssText !== n.style.cssText) o.style.cssText = n.style.cssText;
  for (const k of HANDLERS) if (o[k] !== n[k]) o[k] = n[k];
  patchChildren(o, n);
  if (o.type === 'checkbox' || o.type === 'radio') o.checked = n.checked;
  else if (n._value !== undefined && o.value !== n._value && (o !== document.activeElement || o.tagName === 'SELECT')) o.value = n._value;
}

/* ---- formatting: null is always "–" ---- */
const DASH = '–';
const known = (v) => v !== null && v !== undefined && !(typeof v === 'number' && !isFinite(v));
const pct = (v, digits) => (known(v) ? v.toFixed(digits === undefined ? (v > 0 && v < 10 ? 1 : 0) : digits) + '%' : DASH);
const num = (v, digits) => (known(v) ? Number(v).toLocaleString('en-US', { minimumFractionDigits: digits || 0, maximumFractionDigits: digits || 0 }) : DASH);
const deg = (v) => (known(v) ? Math.round(v) + '°C' : DASH);
function bytes(v, suffix) {
  if (!known(v)) return DASH;
  const units = ['B', 'KB', 'MB', 'GB', 'TB', 'PB'] /* steps of 1024, as df -h and Windows count */;
  let i = 0;
  while (v >= 1024 && i < units.length - 1) { v /= 1024; i++; }
  return (i === 0 || v >= 100 ? Math.round(v) : v.toFixed(1).replace(/\.0$/, '')) + ' ' + units[i] + (suffix || '');
}
const rate = (v) => bytes(v, '/s');
const two = (n) => String(n).padStart(2, '0');
function clock(epoch, mode) {
  if (!known(epoch)) return DASH;
  const d = new Date(epoch * 1000);
  const hm = two(d.getHours()) + ':' + two(d.getMinutes());
  const md = two(d.getMonth() + 1) + '-' + two(d.getDate());
  if (mode === 'time') return hm + ':' + two(d.getSeconds());
  if (mode === 'hm') return hm;
  if (mode === 'md') return md;
  if (mode === 'mdhm') return md + ' ' + hm;
  return d.getFullYear() + '-' + md + ' ' + hm + ':' + two(d.getSeconds());
}
function duration(sec) {
  if (!known(sec)) return DASH;
  if (typeof sec === 'string') return sec;
  const d = Math.floor(sec / 86400), hh = Math.floor(sec / 3600) % 24, m = Math.floor(sec / 60) % 60;
  const u = (n, k) => n + (lang === 'ko' ? '' : ' ') + t(k);
  if (d) return u(d, 'd') + ' ' + u(hh, 'h');
  if (hh) return u(hh, 'h') + ' ' + u(m, 'm');
  return m ? u(m, 'm') : u(Math.floor(sec), 's');
}

/* ---- small components ---- */
/* A visible "?" that explains a word by hover, tap or keyboard. */
const q = (label, tip) => h('button', { type: 'button', class: 'q', tip, 'aria-label': L(label + ' 설명', 'About ' + label), onclick: (e) => { e.stopPropagation(); showTip(e.currentTarget); } }, '?');
const level = (v, warn, crit) => (!known(v) ? '' : v >= crit ? ' crit' : v >= warn ? ' warn' : '');
function meter(v, cls) {
  return h('span', { class: 'meter' + (cls || '') + (known(v) ? '' : ' none'), 'aria-hidden': 'true' }, known(v) && h('i', { style: { width: Math.max(0, Math.min(100, v)) + '%' } }));
}
const meterCell = (v, cls) => h('span', { class: 'mcell' }, meter(v, cls), h('b', null, pct(v, 0)));
const badge = (kind, text) => h('span', { class: 'badge ' + kind }, text);
const empty = (text) => h('p', { class: 'empty' }, text);
const notice = (kind, ...c) => h('div', { class: 'notice ' + kind, role: kind === 'bad' ? 'alert' : 'status' }, ...c);
const button = (text, onclick, cls, more) => h('button', Object.assign({ type: 'button', class: cls || null, onclick }, more || {}), text);
const fold = (key, title, ...body) => h('details', { key: 'fold-' + key, class: 'fold' }, h('summary', null, title), h('div', { class: 'fold-body' }, ...body));
function segmented(label, options, value, onpick) {
  return h('div', { class: 'seg', role: 'group', 'aria-label': label },
    options.map(([v, text]) => h('button', { type: 'button', key: 'seg-' + v, 'aria-pressed': String(v === value), onclick: () => onpick(v) }, text)));
}
/* Copy text; the old way is the fallback for browsers that refuse the clipboard on this address. */
async function copyText(text, from) {
  let ok = false;
  try { await navigator.clipboard.writeText(text); ok = true; } catch (e) {
    const box = h('textarea', { class: 'sr', 'aria-hidden': 'true' });
    box.value = text;
    (from.closest('dialog') || document.body).appendChild(box);
    box.select();
    try { ok = document.execCommand('copy'); } catch (e2) { /* refused */ }
    box.remove(); from.focus();
  }
  const word = ok ? L('복사했습니다', 'Copied') : L('복사하지 못했습니다. 글자를 직접 선택해 복사하세요', 'Could not copy. Select the text and copy it by hand');
  from.dataset.tip = word; tipFor = null; showTip(from); document.getElementById('live').textContent = word;
  setTimeout(() => { delete from.dataset.tip; hideTip(); }, 2500);
}
const copyButton = (text, label) => button(label || L('내용 복사', 'Copy this text'), (e) => copyText(typeof text === 'function' ? text() : text, e.currentTarget));

/* Sortable table. cols: {id, label, tip, num, val(row), cell(row), nosort, cls} */
const sorts = {};
function table(id, cols, rows, opts) {
  opts = opts || {};
  const s = sorts[id] || opts.sort;
  const col = s && cols.find((c) => c.id === s.col);
  if (col) {
    const val = (r) => (col.val ? col.val(r) : r[col.id]);
    rows = rows.slice().sort((a, b) => {
      const x = val(a), y = val(b);
      if (!known(x) || !known(y)) return known(x) ? -1 : known(y) ? 1 : 0;
      return (typeof x === 'number' && typeof y === 'number' ? x - y : String(x).localeCompare(String(y), undefined, { numeric: true })) * s.dir;
    });
  }
  const total = rows.length;
  if (opts.limit) rows = rows.slice(0, opts.limit);
  const head = cols.map((c) => {
    const on = s && s.col === c.id;
    if (c.nosort) return h('th', { class: c.num ? 'num' : null, scope: 'col', key: 'h-' + c.id }, c.label);
    return h('th', { class: c.num ? 'num' : null, scope: 'col', key: 'h-' + c.id, 'aria-sort': on ? (s.dir > 0 ? 'ascending' : 'descending') : 'none' },
      h('button', { type: 'button', class: 'sort', onclick: () => { sorts[id] = { col: c.id, dir: on ? -s.dir : c.num ? -1 : 1 }; render(); } },
        c.label, h('span', { class: 'arrow', 'aria-hidden': 'true' }, on ? (s.dir > 0 ? '▲' : '▼') : '')), c.tip && q(c.label, c.tip));
  });
  const el = h('div', { class: (opts.wide ? 'scroll ' : 'stack ') + (opts.cls || ''), key: 'tbl-' + id, tabindex: opts.wide ? '0' : null, role: 'region', 'aria-label': opts.label || id },
    h('table', null, h('thead', null, h('tr', null, head)),
      h('tbody', null, rows.map((r, i) => h('tr', { key: opts.key ? 'r-' + opts.key(r) : 'r-' + i, class: opts.rowClass && opts.rowClass(r) },
        cols.map((c) => h('td', { 'data-label': c.label || null, class: [c.num && 'num', c.cls].filter(Boolean).join(' ') || null }, c.cell ? c.cell(r) : known(r[c.id]) ? r[c.id] : DASH)))))));
  el.total = total;
  return el;
}

/* ---- tooltip: any element with data-tip, on hover, focus or tap ---- */
const tipBox = document.createElement('div');
tipBox.className = 'tip'; tipBox.setAttribute('role', 'tooltip'); tipBox.id = 'tip';
let tipFor = null;
function showTip(el) {
  if (el === tipFor) return;
  hideTip();
  if (!el || !el.dataset.tip) return;
  tipFor = el;
  tipBox.textContent = el.dataset.tip;
  (el.closest('dialog') || document.body).appendChild(tipBox); // modal dialogs sit above body
  el.setAttribute('aria-describedby', 'tip');
  const r = el.getBoundingClientRect(), b = tipBox.getBoundingClientRect();
  tipBox.style.left = Math.max(6, Math.min(innerWidth - b.width - 6, r.left + r.width / 2 - b.width / 2)) + 'px';
  tipBox.style.top = (r.bottom + b.height + 10 < innerHeight ? r.bottom + 6 : Math.max(6, r.top - b.height - 6)) + 'px';
  tipBox.classList.add('on');
}
function hideTip() {
  if (tipFor) tipFor.removeAttribute('aria-describedby');
  tipFor = null; tipBox.classList.remove('on'); tipBox.remove();
}
document.addEventListener('pointerover', (e) => { if (e.target.closest) showTip(e.target.closest('[data-tip]')); });
document.addEventListener('focusin', (e) => { if (e.target.matches('[data-tip]') && e.target.matches(':focus-visible')) showTip(e.target); });
document.addEventListener('focusout', hideTip);
document.addEventListener('scroll', hideTip, true);

/* ---- modal dialog: native <dialog> makes the page behind inert and handles Esc ---- */
const modal = {
  busy: false, returnTo: null,
  el() { return document.getElementById('modal'); },
  open(...content) {
    const el = this.el();
    this.busy = false;
    el.replaceChildren(); append(el, content);
    const title = el.querySelector('h2');
    if (title) { title.id = 'modal-title'; el.setAttribute('aria-labelledby', 'modal-title'); }
    if (!el.open) { this.returnTo = document.activeElement; el.showModal(); }
    const first = el.querySelector('[data-first]') || el.querySelector('input,button');
    if (first) first.focus();
  },
  close(force) {
    const el = this.el();
    if (this.busy && !force) return;
    this.busy = false;
    if (el.open) el.close();
    el.replaceChildren();
    if (this.returnTo && this.returnTo.isConnected) this.returnTo.focus({ preventScroll: true });
  },
};
/* Keep Tab inside the dialog instead of letting it wander into the browser chrome. */
function trapFocus(dialog) {
  dialog.addEventListener('keydown', (e) => {
    if (e.key !== 'Tab') return;
    const items = [...dialog.querySelectorAll('button,input,select,a[href],[tabindex="0"]')].filter((x) => !x.disabled && x.offsetParent !== null);
    if (!items.length) { e.preventDefault(); return; }
    const first = items[0], last = items[items.length - 1];
    if (e.shiftKey && (document.activeElement === first || document.activeElement === dialog)) { e.preventDefault(); last.focus(); }
    else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
  });
}

/* ---- CSV: BOM for Korean Excel; cells that a spreadsheet would run as a formula are neutralised ---- */
function csvCell(v) {
  let s = known(v) ? String(v) : '';
  if (/^\s*[=+\-@]/.test(s) || /^[\t\r\n]/.test(s)) s = "'" + s;
  return /[",\r\n]/.test(s) ? '"' + s.replace(/"/g, '""') + '"' : s;
}
function downloadCsv(filename, rows) {
  const text = '\ufeff' + rows.map((r) => r.map(csvCell).join(',')).join('\r\n') + '\r\n';
  const url = URL.createObjectURL(new Blob([text], { type: 'text/csv;charset=utf-8' }));
  const a = h('a', { href: url, download: filename });
  document.body.appendChild(a); a.click(); a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 10000);
}
