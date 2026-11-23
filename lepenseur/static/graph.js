/* The knowledge graph: a force-directed layout drawn on a canvas.
 *
 * Concepts of the same area are pulled together and labelled, so clusters form by themselves as
 * topics are added. Nodes that are the user's own are solid; neighbours they have not learned yet
 * are drawn as rings. The loop only runs while something is moving. */
'use strict';
(function () {
  const reduceMotion = window.matchMedia && matchMedia('(prefers-reduced-motion: reduce)').matches;
  const BG = '#111315';
  const INK = '#e5e7eb', MUTED = '#a3aab4', FAINT = '#7d858f';

  const hexToRgb = h => { const n = parseInt(h.slice(1), 16); return [(n >> 16) & 255, (n >> 8) & 255, n & 255]; };
  const rgba = (h, a) => { const c = hexToRgb(h); return `rgba(${c[0]},${c[1]},${c[2]},${a})`; };
  const clamp = (v, lo, hi) => Math.max(lo, Math.min(hi, v));

  class KnowledgeGraph {
    constructor(canvas, handlers = {}) {
      this.cv = canvas;
      this.ctx = canvas.getContext('2d');
      this.on = handlers;
      this.nodes = new Map();
      this.edges = [];
      this.areas = {};
      this.anchors = {};
      this.view = { x: 0, y: 0, k: 1 };
      this.target = null;
      this.alpha = 0;
      this.hover = null;
      this.sel = null;
      this.filter = null;
      this.query = '';
      this.running = false;
      this.pulsing = false;
      this.w = 0; this.h = 0; this.dpr = 1;
      this._raf = 0;
      this.autoFit = true;          // keep the whole graph in view until the user moves the camera
      this._font = getComputedStyle(document.body).fontFamily || 'monospace';
      this._bind();
      this.resize();
    }

    /* ---- data ---------------------------------------------------------- */

    setData(g) {
      this.areas = Object.fromEntries(g.areas.map(a => [a.key, a]));
      this.order = g.areas.map(a => a.key);
      const seen = new Set(), fresh = [];
      for (const n of g.nodes) {
        seen.add(n.id);
        let o = this.nodes.get(n.id);
        if (!o) { o = { id: n.id, x: 0, y: 0, vx: 0, vy: 0, placed: false, born: performance.now() }; this.nodes.set(n.id, o); fresh.push(o); }
        Object.assign(o, n);
      }
      for (const id of [...this.nodes.keys()]) if (!seen.has(id)) this.nodes.delete(id);
      this.edges = g.edges.map(e => ({ a: this.nodes.get(e.src), b: this.nodes.get(e.dst), kind: e.kind, reason: e.reason })).filter(e => e.a && e.b);
      this._layoutAnchors();
      fresh.forEach(o => this._place(o));
      this.pulsing = [...this.nodes.values()].some(n => n.state === 'building');
      this.alpha = Math.max(this.alpha, fresh.length ? 0.9 : 0.12);
      if (fresh.length) {                       // lay new nodes out before the first frame, so they do not fly in from one spot
        const warm = Math.min(140, Math.floor(40000 / Math.max(1, this.nodes.size)));
        for (let i = 0; i < warm; i++) this._tick();
        this.alpha = Math.max(this.alpha, 0.25);
        if (this.autoFit && !this._framed && this.w > 50) { this._framed = true; this.fit(false); }
      }
      if (this.sel != null && !this.nodes.has(this.sel)) this.sel = null;
      if (reduceMotion && fresh.length) { for (let i = 0; i < 260; i++) this._tick(); this.alpha = 0; }
      if (this.autoFit && this.nodes.size) this._fitAfter = performance.now() + (reduceMotion ? 0 : 700);
      this._kick();
    }

    _layoutAnchors() {
      const present = this.order.filter(k => [...this.nodes.values()].some(n => n.area === k));
      const R = present.length > 1 ? 150 + 20 * Math.sqrt(this.nodes.size) : 0;
      this.anchors = {};
      present.forEach((k, i) => {
        const ang = (i / present.length) * Math.PI * 2 - Math.PI / 2;
        this.anchors[k] = { x: Math.cos(ang) * R, y: Math.sin(ang) * R };
      });
    }

    _place(o) {
      const near = [];
      for (const e of this.edges) {
        const other = e.a === o ? e.b : e.b === o ? e.a : null;
        if (other && other.placed) near.push(other);
      }
      let x, y;
      if (near.length) { x = near.reduce((s, n) => s + n.x, 0) / near.length; y = near.reduce((s, n) => s + n.y, 0) / near.length; }
      else { const a = this.anchors[o.area] || { x: 0, y: 0 }; x = a.x; y = a.y; }
      const ang = Math.random() * Math.PI * 2, d = 26 + Math.random() * 20;
      o.x = x + Math.cos(ang) * d; o.y = y + Math.sin(ang) * d; o.placed = true;
    }

    setFilter(area) { this.filter = area || null; this._kick(); }
    setQuery(q) { this.query = (q || '').trim().toLowerCase(); this._kick(); }
    select(id) { this.sel = id; this._kick(); }

    /* ---- simulation ---------------------------------------------------- */

    _tick() {
      const nodes = [...this.nodes.values()], n = nodes.length, a = this.alpha;
      if (!n) { this.alpha = 0; return; }
      for (let i = 0; i < n; i++) {
        const p = nodes[i];
        p.fx = 0; p.fy = 0;
      }
      for (let i = 0; i < n; i++) {
        const p = nodes[i];
        for (let j = i + 1; j < n; j++) {
          const q = nodes[j];
          let dx = p.x - q.x, dy = p.y - q.y, d2 = dx * dx + dy * dy;
          if (d2 > 90000) continue;
          if (d2 < 16) { dx = Math.random() - 0.5; dy = Math.random() - 0.5; d2 = 16; }
          const d = Math.sqrt(d2), f = (1100 / d2) * a;
          p.fx += (dx / d) * f; p.fy += (dy / d) * f; q.fx -= (dx / d) * f; q.fy -= (dy / d) * f;
        }
      }
      for (const e of this.edges) {
        const dx = e.b.x - e.a.x, dy = e.b.y - e.a.y, d = Math.sqrt(dx * dx + dy * dy) || 1;
        const rest = e.kind === 'prerequisite' ? 64 : 92, f = (d - rest) * 0.04 * a;
        e.a.fx += (dx / d) * f; e.a.fy += (dy / d) * f; e.b.fx -= (dx / d) * f; e.b.fy -= (dy / d) * f;
      }
      for (const p of nodes) {
        const an = this.anchors[p.area];
        if (an) { p.fx += (an.x - p.x) * 0.016 * a; p.fy += (an.y - p.y) * 0.016 * a; }
        p.fx -= p.x * 0.0025 * a; p.fy -= p.y * 0.0025 * a;
        if (p === this.drag) continue;
        p.vx = (p.vx + p.fx) * 0.76; p.vy = (p.vy + p.fy) * 0.76;
        p.x += p.vx; p.y += p.vy;
      }
      this.alpha = a * 0.985 < 0.012 ? 0 : a * 0.985;
      if (this.alpha === 0 && this.autoFit) this._fitAfter = performance.now() + 40;     // settled: frame it
    }

    /* ---- camera -------------------------------------------------------- */

    get pad() { return { l: 28, r: 28, t: 28, b: this.w < 700 ? 100 : 116 }; }
    _centre() { const p = this.pad; return { x: (p.l + this.w - p.r) / 2, y: (p.t + this.h - p.b) / 2 }; }

    resize() {
      const r = this.cv.getBoundingClientRect();
      this.dpr = Math.min(window.devicePixelRatio || 1, 2);
      this.w = Math.max(1, Math.round(r.width)); this.h = Math.max(1, Math.round(r.height));
      this.cv.width = this.w * this.dpr; this.cv.height = this.h * this.dpr;
      if (!this._framed && !this.target && this.w > 50) { const c = this._centre(); this.view.x = c.x; this.view.y = c.y; }
      this._kick();
    }

    fit(animate = true) {
      const vis = [...this.nodes.values()];
      if (!vis.length || this.w < 50 || this.h < 50) return;
      let x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity;
      vis.forEach(n => { x0 = Math.min(x0, n.x); y0 = Math.min(y0, n.y); x1 = Math.max(x1, n.x); y1 = Math.max(y1, n.y); });
      const p = this.pad, c = this._centre();
      const k = clamp(Math.min((this.w - p.l - p.r) / (x1 - x0 + 200), (this.h - p.t - p.b) / (y1 - y0 + 160)), 0.3, 1.5);
      const t = { k, x: c.x - ((x0 + x1) / 2) * k, y: c.y - ((y0 + y1) / 2) * k };
      if (animate && !reduceMotion) this.target = t; else { this.view = t; this.target = null; }
      this._kick();
    }

    focus(id) {
      const n = this.nodes.get(id);
      if (!n) return;
      this.autoFit = false;
      const k = clamp(Math.max(this.view.k, 1.15), 0.3, 2.4);
      const c = this._centre(), t = { k, x: c.x - n.x * k, y: c.y - n.y * k };
      if (reduceMotion) this.view = t; else this.target = t;
      this._kick();
    }

    zoomBy(f, cx = this.w / 2, cy = this.h / 2) {
      const k = clamp(this.view.k * f, 0.25, 4);
      this.view.x = cx - ((cx - this.view.x) / this.view.k) * k;
      this.view.y = cy - ((cy - this.view.y) / this.view.k) * k;
      this.view.k = k; this.target = null; this.autoFit = false; this._kick();
    }

    _toWorld(sx, sy) { return { x: (sx - this.view.x) / this.view.k, y: (sy - this.view.y) / this.view.k }; }

    _radius(n) { return (n.mine ? 6 : 4.5) + Math.min(9, Math.sqrt(n.degree || 0) * 2.1); }

    _dim(n) {
      if (this.filter && n.area !== this.filter) return true;
      if (this.query && !n.title.toLowerCase().includes(this.query)) return true;
      return false;
    }

    nodeAt(sx, sy) {
      const w = this._toWorld(sx, sy);
      let best = null, bd = Infinity;
      for (const n of this.nodes.values()) {
        const d = Math.hypot(n.x - w.x, n.y - w.y);
        if (d < this._radius(n) + 9 / this.view.k && d < bd) { best = n; bd = d; }
      }
      return best;
    }

    /* ---- drawing ------------------------------------------------------- */

    _kick() {
      if (!this.running || this._raf) return;
      this._raf = requestAnimationFrame(t => this._frame(t));
    }

    start() { this.running = true; this.resize(); this._kick(); }
    stop() { this.running = false; if (this._raf) cancelAnimationFrame(this._raf); this._raf = 0; }

    _frame(t) {
      this._raf = 0;
      let active = false;
      if (this.alpha > 0) { for (let i = 0; i < (reduceMotion ? 6 : 1); i++) this._tick(); active = true; }
      if (this._fitAfter && performance.now() > this._fitAfter) { this._fitAfter = 0; this.fit(true); }
      else if (this._fitAfter) active = true;
      if (this.target) {
        const v = this.view, g = this.target;
        v.x += (g.x - v.x) * 0.18; v.y += (g.y - v.y) * 0.18; v.k += (g.k - v.k) * 0.18;
        if (Math.abs(g.x - v.x) < 0.4 && Math.abs(g.y - v.y) < 0.4 && Math.abs(g.k - v.k) < 0.002) { this.view = g; this.target = null; }
        active = true;
      }
      this._draw(t);
      if (active || (this.pulsing && !reduceMotion)) {
        if (!active) { setTimeout(() => this._kick(), 45); return; }       // only pulsing: about 20 frames a second
        this._kick();
      }
    }

    _draw(now) {
      const ctx = this.ctx, v = this.view, dpr = this.dpr;
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      ctx.fillStyle = BG; ctx.fillRect(0, 0, this.w, this.h);
      const nodes = [...this.nodes.values()];
      if (!nodes.length) return;
      const focus = this.hover || (this.sel != null ? this.nodes.get(this.sel) : null);
      const linked = new Set();
      if (focus) { linked.add(focus.id); this.edges.forEach(e => { if (e.a === focus) linked.add(e.b.id); if (e.b === focus) linked.add(e.a.id); }); }

      ctx.save(); ctx.translate(v.x, v.y); ctx.scale(v.k, v.k);

      // where each category sits (its heading is placed above this)
      const groups = {};
      for (const n of nodes) (groups[n.area] = groups[n.area] || []).push(n);
      const centres = [];
      for (const [key, list] of Object.entries(groups)) {
        const col = (this.areas[key] || {}).color || '#8e8a80';
        const cx = list.reduce((s, n) => s + n.x, 0) / list.length, cy = list.reduce((s, n) => s + n.y, 0) / list.length;
        const rad = Math.max(...list.map(n => Math.hypot(n.x - cx, n.y - cy))) + 70;
        centres.push({ key, cx, cy, rad, col, count: list.length, top: Math.min(...list.map(n => n.y - this._radius(n))), dimmed: this.filter && this.filter !== key });
      }

      // connections
      for (const e of this.edges) {
        const lit = focus && (e.a === focus || e.b === focus);
        const dim = this._dim(e.a) || this._dim(e.b);
        const from = e.kind === 'prerequisite' ? e.b : e.a, to = e.kind === 'prerequisite' ? e.a : e.b;   // a prerequisite points at what needs it
        ctx.strokeStyle = lit ? 'rgba(229,231,235,0.9)' : `rgba(146,153,163,${dim ? 0.07 : 0.4})`;
        ctx.lineWidth = (lit ? 1.6 : 1) / Math.sqrt(v.k);
        ctx.setLineDash([]);
        ctx.beginPath(); ctx.moveTo(from.x, from.y); ctx.lineTo(to.x, to.y); ctx.stroke();
        if (e.kind === 'prerequisite' && !dim) {
          const ang = Math.atan2(to.y - from.y, to.x - from.x), r = this._radius(to) + 2, s = 5 / Math.sqrt(v.k);
          const tx = to.x - Math.cos(ang) * r, ty = to.y - Math.sin(ang) * r;
          ctx.setLineDash([]); ctx.fillStyle = ctx.strokeStyle;
          ctx.beginPath(); ctx.moveTo(tx, ty);
          ctx.lineTo(tx - Math.cos(ang - 0.45) * s * 1.6, ty - Math.sin(ang - 0.45) * s * 1.6);
          ctx.lineTo(tx - Math.cos(ang + 0.45) * s * 1.6, ty - Math.sin(ang + 0.45) * s * 1.6); ctx.closePath(); ctx.fill();
        }
      }
      ctx.setLineDash([]);

      // concepts
      const pulse = reduceMotion ? 0 : 0.5 + 0.5 * Math.sin(now / 320);
      for (const n of nodes) {
        const col = (this.areas[n.area] || {}).color || '#8e8a80', r = this._radius(n);
        const dim = this._dim(n) || (focus && !linked.has(n.id) && this.hover);
        const alpha = dim ? 0.22 : 1;
        if (n.mine) {
          ctx.fillStyle = rgba(col, alpha); ctx.beginPath(); ctx.arc(n.x, n.y, r, 0, Math.PI * 2); ctx.fill();
        } else {
          ctx.fillStyle = rgba(col, alpha * 0.1); ctx.strokeStyle = rgba(col, alpha * 0.85); ctx.lineWidth = 1.4 / Math.sqrt(v.k);
          ctx.setLineDash([]);
          ctx.beginPath(); ctx.arc(n.x, n.y, r, 0, Math.PI * 2); ctx.fill(); ctx.stroke(); ctx.setLineDash([]);
        }
        if (n.state === 'building') {
          ctx.strokeStyle = rgba(col, 0.25 + 0.5 * pulse); ctx.lineWidth = 2 / Math.sqrt(v.k);
          ctx.beginPath(); ctx.arc(n.x, n.y, r + 4 + pulse * 4, 0, Math.PI * 2); ctx.stroke();
        } else if (n.state === 'stalled') {
          ctx.strokeStyle = 'rgba(201,107,96,0.9)'; ctx.lineWidth = 2 / Math.sqrt(v.k);
          ctx.beginPath(); ctx.arc(n.x, n.y, r + 3, 0, Math.PI * 2); ctx.stroke();
        }
        if (n.id === this.sel) {
          ctx.strokeStyle = INK; ctx.lineWidth = 1.6 / Math.sqrt(v.k);
          ctx.beginPath(); ctx.arc(n.x, n.y, r + 4.5, 0, Math.PI * 2); ctx.stroke();
        } else if (n === this.hover) {
          ctx.strokeStyle = rgba(col, 0.55); ctx.lineWidth = 1.6 / Math.sqrt(v.k);
          ctx.beginPath(); ctx.arc(n.x, n.y, r + 4, 0, Math.PI * 2); ctx.stroke();
        }
        const born = (performance.now() - n.born) / 700;
        if (born < 1 && !reduceMotion) {
          ctx.strokeStyle = rgba(col, 1 - born); ctx.lineWidth = 2 / Math.sqrt(v.k);
          ctx.beginPath(); ctx.arc(n.x, n.y, r + born * 40, 0, Math.PI * 2); ctx.stroke(); this._kick();
        }
      }
      ctx.restore();

      // labels, in screen space so that they stay sharp
      ctx.textBaseline = 'middle';
      const fade = clamp(1.4 - v.k * 0.35, 0.35, 1), taken = [];
      for (const c of centres) {
        const size = 16;
        const lab = (this.areas[c.key] || {}).label || c.key, sx = c.cx * v.k + v.x, sy = c.top * v.k + v.y - 24;   // above the cluster, clear of its nodes
        ctx.font = `600 ${size}px ${this._font}`; ctx.textAlign = 'center';
        ctx.lineWidth = 4; ctx.lineJoin = 'round'; ctx.strokeStyle = BG; ctx.globalAlpha = c.dimmed ? 0.3 : 1;
        ctx.strokeText(lab, sx, sy); ctx.fillStyle = c.col; ctx.fillText(lab, sx, sy); ctx.globalAlpha = 1;
        const lw = ctx.measureText(lab).width;
        taken.push({ x: sx - lw / 2 - 3, y: sy - size / 2 - 3, w: lw + 6, h: size + 6 });       // node labels keep clear of it
      }
      ctx.font = `12px ${this._font}`; ctx.textAlign = 'left';
      const cand = nodes.map(n => ({
        n, p: n.id === this.sel ? 100 : n === this.hover ? 99 : linked.has(n.id) && focus ? 60 : (this.query && !this._dim(n)) ? 55 : n.mine ? 30 + (n.degree || 0) : 10 + (n.degree || 0) / 4 })).sort((a, b) => b.p - a.p);
      for (const { n, p } of cand) {
        if (!(p >= 55 || (n.mine && v.k >= 0.65) || nodes.length <= 45 || v.k >= 1.5)) continue;
        if (this._dim(n) && p < 55) continue;
        const text = n.title.length > 46 ? n.title.slice(0, 45) + '…' : n.title;     // the tooltip carries the full name
        const sx = n.x * v.k + v.x + this._radius(n) * v.k + 5, sy = n.y * v.k + v.y, tw = ctx.measureText(text).width;
        if (sx + tw > this.w - 6 || sx < 6 || sy < 10 || sy > this.h - 10) continue;       // never clipped by the edge
        const box = { x: sx - 3, y: sy - 9, w: tw + 6, h: 18 };
        if (p < 99 && taken.some(b => box.x < b.x + b.w && box.x + box.w > b.x && box.y < b.y + b.h && box.y + box.h > b.y)) continue;
        taken.push(box);
        ctx.lineWidth = 3; ctx.strokeStyle = BG; ctx.strokeText(text, sx, sy);
        ctx.fillStyle = n.id === this.sel || n === this.hover ? INK : n.mine ? MUTED : FAINT; ctx.fillText(text, sx, sy);
      }
    }

    /* ---- input --------------------------------------------------------- */

    _bind() {
      const cv = this.cv, pts = new Map();
      let pan = null, moved = 0, pinch = null;
      const pos = e => { const r = cv.getBoundingClientRect(); return { x: e.clientX - r.left, y: e.clientY - r.top }; };
      cv.addEventListener('pointerdown', e => {
        cv.setPointerCapture(e.pointerId); pts.set(e.pointerId, pos(e)); moved = 0;
        if (pts.size === 2) { const [a, b] = [...pts.values()]; pinch = { d: Math.hypot(a.x - b.x, a.y - b.y), k: this.view.k }; pan = null; return; }
        const p = pos(e), hit = this.nodeAt(p.x, p.y);
        this.drag = hit && e.pointerType !== 'touch' ? hit : null;
        pan = { x: p.x, y: p.y, vx: this.view.x, vy: this.view.y, hit };
        this.target = null;
      });
      cv.addEventListener('pointermove', e => {
        const p = pos(e);
        if (pts.has(e.pointerId)) pts.set(e.pointerId, p);
        if (pinch && pts.size === 2) {
          const [a, b] = [...pts.values()], d = Math.hypot(a.x - b.x, a.y - b.y);
          this.zoomBy(clamp(pinch.k * d / pinch.d, 0.25, 4) / this.view.k, (a.x + b.x) / 2, (a.y + b.y) / 2); return;
        }
        if (pan) {
          moved = Math.max(moved, Math.hypot(p.x - pan.x, p.y - pan.y));
          if (this.drag && moved > 4) {
            const w = this._toWorld(p.x, p.y); this.drag.x = w.x; this.drag.y = w.y; this.drag.vx = this.drag.vy = 0; this.alpha = Math.max(this.alpha, 0.25);
          } else if (!this.drag) { this.view.x = pan.vx + p.x - pan.x; this.view.y = pan.vy + p.y - pan.y; if (moved > 4) this.autoFit = false; }
          this._kick(); return;
        }
        const hit = this.nodeAt(p.x, p.y);
        if (hit !== this.hover) { this.hover = hit; cv.style.cursor = hit ? 'pointer' : 'grab'; this._kick(); }
        if (this.on.hover) this.on.hover(hit, e.clientX, e.clientY);
      });
      const up = e => {
        pts.delete(e.pointerId);
        if (pts.size < 2) pinch = null;
        if (pan && pts.size === 0) {
          if (moved < 5) {
            const p = pos(e), hit = this.nodeAt(p.x, p.y);
            this.sel = hit ? hit.id : null; if (this.on.select) this.on.select(hit);
          }
          pan = null; this.drag = null; this._kick();
        }
      };
      cv.addEventListener('pointerup', up);
      cv.addEventListener('pointercancel', up);
      cv.addEventListener('pointerleave', () => { if (this.hover) { this.hover = null; if (this.on.hover) this.on.hover(null); this._kick(); } });
      cv.addEventListener('wheel', e => { e.preventDefault(); const p = pos(e); this.zoomBy(Math.exp(-e.deltaY * 0.0016), p.x, p.y); }, { passive: false });
      cv.addEventListener('dblclick', e => { const p = pos(e), hit = this.nodeAt(p.x, p.y); if (hit && this.on.open) this.on.open(hit); });
      cv.addEventListener('keydown', e => {
        const sel = this.sel != null ? this.nodes.get(this.sel) : null;
        if (e.key === 'Enter' && sel && this.on.open) this.on.open(sel);
        else if (e.key === 'Escape') { this.sel = null; if (this.on.select) this.on.select(null); this._kick(); }
        else if (e.key === '+' || e.key === '=') this.zoomBy(1.2);
        else if (e.key === '-') this.zoomBy(1 / 1.2);
        else if (e.key.startsWith('Arrow')) { const s = 40; this.view.x += e.key === 'ArrowLeft' ? s : e.key === 'ArrowRight' ? -s : 0; this.view.y += e.key === 'ArrowUp' ? s : e.key === 'ArrowDown' ? -s : 0; this._kick(); }
        else return;
        e.preventDefault();
      });
      if (window.ResizeObserver) new ResizeObserver(() => this.resize()).observe(cv);
      cv.style.cursor = 'grab';
    }
  }

  window.KnowledgeGraph = KnowledgeGraph;
})();
