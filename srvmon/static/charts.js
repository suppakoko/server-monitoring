'use strict';
/* Time-series line chart in plain SVG: hover or arrow keys give the values; null and recording gaps break the line. */
const SVGNS = 'http://www.w3.org/2000/svg';
function svg(tag, attrs, text) {
  const el = document.createElementNS(SVGNS, tag);
  for (const k of Object.keys(attrs || {})) el.setAttribute(k, attrs[k]);
  if (text !== undefined) el.textContent = text;
  return el;
}
/* spec: {title, points, series:[{id,label,color}], from, to, max (fixed), fmt, binary} */
function lineChart(spec) {
  const root = h('figure', { class: 'chart', key: 'chart-' + spec.id });
  const chart = new LineChart(root, spec);
  root._chart = chart;
  return root;
}
class LineChart {
  constructor(root, spec) {
    this.root = root; this.spec = spec; this.index = null; this.width = 0;
    this.caption = h('figcaption');
    this.plot = h('div', { class: 'plot', tabindex: '0', role: 'img' });
    this.tip = h('div', { class: 'chart-tip', role: 'status' });
    this.stats = h('div');
    root.append(this.caption, this.plot, this.stats);
    this.plot.addEventListener('pointermove', (e) => this.point(e));
    this.plot.addEventListener('pointerdown', (e) => this.point(e));
    this.plot.addEventListener('pointerleave', () => this.select(null));
    this.plot.addEventListener('blur', () => this.select(null));
    this.plot.addEventListener('keydown', (e) => {
      const n = this.spec.points.length;
      const step = { ArrowLeft: -1, ArrowRight: 1, PageUp: -20, PageDown: 20 }[e.key];
      if (!step || !n) return;
      e.preventDefault();
      this.select(Math.max(0, Math.min(n - 1, (this.index === null ? (step < 0 ? n : -1) : this.index) + step)));
    });
    new ResizeObserver(() => { if (this.plot.clientWidth && this.plot.clientWidth !== this.width) this.draw(); }).observe(this.plot);
  }
  update(spec) {
    const same = spec.points === this.spec.points && spec.title === this.spec.title && spec.to === this.spec.to;
    if (!same && spec.points !== this.spec.points) this.index = null;
    this.spec = spec;
    if (!same) this.draw(); else this.drawStats();
  }
  draw() {
    const s = this.spec, W = this.width = this.plot.clientWidth, H = 170;
    if (!W) return;
    const pad = { l: s.binary ? 78 : 48, r: 10, t: 8, b: 22 };
    const pts = s.points, vals = [];
    for (const p of pts) for (const q of s.series) if (known(p[q.id])) vals.push(p[q.id]);
    this.caption.textContent = s.title;
    this.plot.replaceChildren(); this.tip.remove();
    this.stats.replaceChildren();
    this.plot.classList.toggle('blank', !vals.length);
    if (!vals.length) {
      this.plot.append(h('p', { class: 'empty' }, t('noHistory')));
      this.marks = null; return;
    }
    const [top, step] = s.max ? [s.max, s.max / 4] : niceScale(Math.max(...vals), s.binary);
    const x = this.x = (v) => pad.l + (v - s.from) / (s.to - s.from) * (W - pad.l - pad.r);
    const y = this.y = (v) => H - pad.b - v / top * (H - pad.t - pad.b);
    const g = svg('svg', { width: W, height: H, viewBox: `0 0 ${W} ${H}`, 'aria-hidden': 'true' });
    for (let v = 0; v <= top * 1.001; v += step) {
      g.append(svg('line', { class: v ? 'grid' : 'axis', x1: pad.l, x2: W - pad.r, y1: y(v), y2: y(v) }),
        svg('text', { class: 'tick', x: pad.l - 6, y: y(v) + 4, 'text-anchor': 'end' }, s.tick(v)));
    }
    const span = s.to - s.from, count = Math.max(2, Math.floor((W - pad.l) / 95));
    const stepT = [300, 600, 900, 1800, 3600, 7200, 10800, 21600, 43200, 86400, 172800, 432000, 604800].find((k) => span / k <= count) || 864000;
    const tz = new Date(s.to * 1000).getTimezoneOffset() * 60;
    for (let v = Math.ceil((s.from - tz) / stepT) * stepT + tz; v <= s.to; v += stepT) {
      const label = clock(v, stepT >= 86400 ? 'md' : span > 90000 ? 'mdhm' : 'hm');
      const px = x(v);
      if (px < pad.l + 14 || px > W - 24) continue;
      g.append(svg('text', { class: 'tick', x: px, y: H - 6, 'text-anchor': 'middle' }, label));
    }
    const gaps = pts.slice(1).map((p, i) => p.t - pts[i].t).sort((a, b) => a - b);
    const gap = Math.max(1, gaps[gaps.length >> 1] || 1) * 3;
    for (const q of s.series) {
      let d = '', pen = false, prev = null, run = 0;
      const dots = [];
      const endRun = () => { if (run === 1) dots.push(prev); run = 0; };
      for (const p of pts) {
        if (!known(p[q.id])) { endRun(); pen = false; continue; }
        if (pen && p.t - prev.t > gap) { endRun(); pen = false; }
        d += (pen ? 'L' : 'M') + x(p.t).toFixed(1) + ' ' + y(Math.min(top, p[q.id])).toFixed(1);
        pen = true; prev = p; run++;
      }
      endRun();
      g.append(svg('path', { class: 'line ' + q.color, d }));
      for (const p of dots) g.append(svg('circle', { class: 'dot ' + q.color, cx: x(p.t), cy: y(Math.min(top, p[q.id])), r: 2 }));
    }
    this.marks = svg('g', {});
    g.append(this.marks);
    this.plot.append(g, this.tip);
    this.drawStats();
    this.plot.setAttribute('aria-label', s.title + '. ' + t('chartHelp'));
    if (this.index !== null) this.select(this.index);
  }
  drawStats() {
    const s = this.spec, pts = s.points;
    if (!this.marks) return;
    const rows = s.series.map((q) => {
      const v = pts.map((p) => p[q.id]).filter(known);
      return [q, s.live ? s.live[q.id] : null, v.length ? v.reduce((a, b) => a + b, 0) / v.length : null, v.length ? Math.max(...v) : null];
    });
    this.stats.replaceChildren(h('table', { class: 'chart-stats' },
      h('thead', null, h('tr', null, [t('series'), t('now'), t('avg'), t('max')].map((c, i) => h('th', { scope: 'col', class: i ? 'num' : null }, c)))),
      h('tbody', null, rows.map(([q, a, b, c]) => h('tr', null, h('td', null, h('span', { class: 'key ' + q.color }), q.label), [a, b, c].map((v) => h('td', { class: 'num' }, s.fmt(v))))))));
  }
  point(e) {
    if (!this.marks) return;
    const px = e.clientX - this.plot.getBoundingClientRect().left;
    let best = null, dist = Infinity;
    this.spec.points.forEach((p, i) => { const d = Math.abs(this.x(p.t) - px); if (d < dist) { dist = d; best = i; } });
    this.select(dist < 40 ? best : null);
  }
  select(i) {
    this.index = i;
    if (!this.marks) return;
    this.marks.replaceChildren();
    if (i === null || !this.spec.points[i]) { this.tip.classList.remove('on'); return; }
    const p = this.spec.points[i], px = this.x(p.t);
    this.marks.append(svg('line', { class: 'cross', x1: px, x2: px, y1: 8, y2: 148 }));
    for (const q of this.spec.series) if (known(p[q.id])) this.marks.append(svg('circle', { class: 'mark ' + q.color, cx: px, cy: this.y(p[q.id]), r: 4 }));
    this.tip.replaceChildren(h('div', { class: 'when' }, clock(p.t)),
      ...this.spec.series.map((q) => h('div', null, h('span', { class: 'key ' + q.color }), h('b', null, this.spec.fmt(p[q.id])), ' ', q.label)));
    this.tip.classList.add('on');
    const w = this.tip.offsetWidth;
    this.tip.style.left = (px + 12 + w > this.width ? Math.max(0, px - w - 12) : px + 12) + 'px';
  }
}
function niceScale(max, binary) {
  if (!(max > 0)) return [1, 1];
  const unit = binary ? Math.pow(1024, Math.floor(Math.log(Math.max(1, max)) / Math.log(1024))) : 1;
  const raw = max / unit / 4, mag = Math.pow(10, Math.floor(Math.log10(raw)));
  const step = [1, 2, 5, 10].map((k) => k * mag).find((k) => k >= raw) * unit;
  return [Math.ceil(max / step) * step, step];
}
