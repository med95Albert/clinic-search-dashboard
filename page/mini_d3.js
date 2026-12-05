/* mini_d3.js：本專案內建的精簡繪圖函式（MIT，見 LICENSE）。
 * 只實作 page/index.html 用到的 d3 v7 相容介面，讓儀表板不必從網路載入 d3、整個 HTML 可以完全離線：
 *   d3.select、selection.append／attr／style／text／on／selectAll／data／join／datum／node／remove
 *   d3.scaleLinear（domain／range／nice／ticks）、d3.scaleLog、d3.scaleSqrt、d3.scalePoint（padding）
 *   d3.line（x／y）、d3.max、d3.sum、d3.extent
 * 刻度與 nice() 的算法照 d3-array／d3-scale 的公開算法實作，畫出來的座標與 d3 相同。
 */
(function (global) {
  'use strict';
  const SVG_NS = 'http://www.w3.org/2000/svg';

  // ───── 陣列 ─────
  function each(values, f, cb) {
    let i = -1;
    for (const v of values) { i++; cb(f ? f(v, i, values) : v); }
  }
  function max(values, f) {
    let m;
    each(values, f, (v) => { if (v != null && (m < v || (m === undefined && v >= v))) m = v; });
    return m;
  }
  function min(values, f) {
    let m;
    each(values, f, (v) => { if (v != null && (m > v || (m === undefined && v >= v))) m = v; });
    return m;
  }
  function extent(values, f) { return [min(values, f), max(values, f)]; }
  function sum(values, f) {
    let s = 0;
    each(values, f, (v) => { v = +v; if (v) s += v; });
    return s;
  }

  // ───── 刻度（d3-array 的 ticks／tickIncrement）─────
  const e10 = Math.sqrt(50), e5 = Math.sqrt(10), e2 = Math.sqrt(2);
  function tickSpec(start, stop, count) {
    const step = (stop - start) / Math.max(0, count), power = Math.floor(Math.log10(step)),
      error = step / Math.pow(10, power), factor = error >= e10 ? 10 : error >= e5 ? 5 : error >= e2 ? 2 : 1;
    let i1, i2, inc;
    if (power < 0) {
      inc = Math.pow(10, -power) / factor;
      i1 = Math.round(start * inc); i2 = Math.round(stop * inc);
      if (i1 / inc < start) ++i1;
      if (i2 / inc > stop) --i2;
      inc = -inc;
    } else {
      inc = Math.pow(10, power) * factor;
      i1 = Math.round(start / inc); i2 = Math.round(stop / inc);
      if (i1 * inc < start) ++i1;
      if (i2 * inc > stop) --i2;
    }
    if (i2 < i1 && 0.5 <= count && count < 2) return tickSpec(start, stop, count * 2);
    return [i1, i2, inc];
  }
  function ticks(start, stop, count) {
    stop = +stop; start = +start; count = +count;
    if (!(count > 0)) return [];
    if (start === stop) return [start];
    const reverse = stop < start, [i1, i2, inc] = reverse ? tickSpec(stop, start, count) : tickSpec(start, stop, count);
    if (!(i2 >= i1)) return [];
    const n = i2 - i1 + 1, out = new Array(n);
    for (let i = 0; i < n; ++i) {
      const k = reverse ? i2 - i : i1 + i;
      out[i] = inc < 0 ? k / -inc : k * inc;
    }
    return out;
  }
  function tickIncrement(start, stop, count) { return tickSpec(+start, +stop, +count)[2]; }

  // ───── 比例尺 ─────
  function continuous(fwd) {
    let d = [0, 1], r = [0, 1];
    function scale(x) {
      const a = fwd(d[0]), b = fwd(d[d.length - 1]) - a;
      const t = b ? (fwd(+x) - a) / b : (isNaN(b) ? NaN : 0.5);
      return r[0] + t * (r[r.length - 1] - r[0]);
    }
    scale.domain = function (v) { if (!arguments.length) return d.slice(); d = Array.from(v, Number); return scale; };
    scale.range = function (v) { if (!arguments.length) return r.slice(); r = Array.from(v, Number); return scale; };
    return scale;
  }
  function scaleLinear() {
    const s = continuous((x) => x);
    s.ticks = (count) => { const d = s.domain(); return ticks(d[0], d[d.length - 1], count == null ? 10 : count); };
    s.nice = function (count) {
      if (count == null) count = 10;
      const d = s.domain();
      let i0 = 0, i1 = d.length - 1, start = d[i0], stop = d[i1], prestep, step, maxIter = 10;
      if (stop < start) { step = start; start = stop; stop = step; step = i0; i0 = i1; i1 = step; }
      while (maxIter-- > 0) {
        step = tickIncrement(start, stop, count);
        if (step === prestep) { d[i0] = start; d[i1] = stop; return s.domain(d); }
        else if (step > 0) { start = Math.floor(start / step) * step; stop = Math.ceil(stop / step) * step; }
        else if (step < 0) { start = Math.ceil(start * step) / step; stop = Math.floor(stop * step) / step; }
        else break;
        prestep = step;
      }
      return s;
    };
    return s;
  }
  function scaleLog() { return continuous((x) => Math.log(x)); }
  function scaleSqrt() { return continuous((x) => (x < 0 ? -Math.sqrt(-x) : Math.sqrt(x))); }
  function scalePoint() {
    let dom = [], r = [0, 1], pad = 0;
    const index = new Map();
    function scale(v) { const i = index.get(String(v)); return i === undefined ? undefined : pos(i); }
    function pos(i) {
      const n = dom.length, rev = r[1] < r[0], start0 = rev ? r[1] : r[0], stop = rev ? r[0] : r[1];
      const step = (stop - start0) / Math.max(1, n - 1 + pad * 2);
      const start = start0 + (stop - start0 - step * (n - 1)) * 0.5;
      const vals = Array.from({length: n}, (_, k) => start + step * k);
      if (rev) vals.reverse();
      return vals[i];
    }
    scale.domain = function (v) {
      if (!arguments.length) return dom.slice();
      dom = []; index.clear();
      for (const x of v) { const k = String(x); if (!index.has(k)) { index.set(k, dom.length); dom.push(x); } }
      return scale;
    };
    scale.range = function (v) { if (!arguments.length) return r.slice(); r = Array.from(v, Number); return scale; };
    scale.padding = function (p) { if (!arguments.length) return pad; pad = +p; return scale; };
    return scale;
  }

  // ───── 折線 ─────
  function line() {
    let fx = (d) => d[0], fy = (d) => d[1];
    function gen(data) {
      const pts = Array.from(data || []);
      if (!pts.length) return null;
      const r3 = (v) => Math.round(v * 1000) / 1000;   // 和 d3-shape 一樣，路徑座標取到小數 3 位
      return pts.map((d, i) => (i ? 'L' : 'M') + r3(+fx(d, i, pts)) + ',' + r3(+fy(d, i, pts))).join('');
    }
    gen.x = function (f) { if (!arguments.length) return fx; fx = typeof f === 'function' ? f : () => f; return gen; };
    gen.y = function (f) { if (!arguments.length) return fy; fy = typeof f === 'function' ? f : () => f; return gen; };
    return gen;
  }

  // ───── 選取 ─────
  function create(parent, tag) {
    const svg = tag === 'svg' || (parent.namespaceURI === SVG_NS && parent.localName !== 'foreignObject');
    return svg ? document.createElementNS(SVG_NS, tag) : document.createElement(tag);
  }
  class Selection {
    constructor(nodes, parents) { this._nodes = nodes; this._parents = parents || []; this._data = null; }
    _each(cb) { this._nodes.forEach((n, i) => cb(n, n.__data__, i)); return this; }
    _val(v, n, d, i) { return typeof v === 'function' ? v.call(n, d, i) : v; }
    append(tag) {
      return new Selection(this._nodes.map((n) => { const c = create(n, tag); if ('__data__' in n) c.__data__ = n.__data__; n.appendChild(c); return c; }));
    }
    attr(name, v) {
      return this._each((n, d, i) => { const x = this._val(v, n, d, i); if (x == null) n.removeAttribute(name); else n.setAttribute(name, x); });
    }
    style(name, v) {
      return this._each((n, d, i) => { const x = this._val(v, n, d, i); if (x == null) n.style.removeProperty(name); else n.style.setProperty(name, String(x)); });
    }
    text(v) { return this._each((n, d, i) => { const x = this._val(v, n, d, i); n.textContent = x == null ? '' : x; }); }
    on(types, h) {
      return this._each((n) => String(types).split(/\s+/).filter(Boolean).forEach((t) => n.addEventListener(t, (ev) => h.call(n, ev, n.__data__))));
    }
    datum(v) { return this._each((n) => { n.__data__ = v; }); }
    node() { return this._nodes[0] || null; }
    remove() { return this._each((n) => { if (n.parentNode) n.parentNode.removeChild(n); }); }
    selectAll(sel) {
      const kids = [];
      this._nodes.forEach((p) => p.querySelectorAll(sel).forEach((k) => kids.push(k)));
      return new Selection(kids, this._nodes.slice());
    }
    data(arr) { const s = new Selection(this._nodes.slice(), this._parents); s._data = Array.from(arr); return s; }
    join(tag) {
      const data = this._data || [], parent = this._parents[0], out = [];
      data.forEach((d, i) => {
        let n = this._nodes[i];
        if (!n) { n = create(parent, tag); parent.appendChild(n); }
        n.__data__ = d;
        out.push(n);
      });
      this._nodes.slice(data.length).forEach((n) => n.parentNode && n.parentNode.removeChild(n));
      return new Selection(out);
    }
  }
  function select(x) { return new Selection([typeof x === 'string' ? document.querySelector(x) : x].filter(Boolean)); }

  global.d3 = {select, scaleLinear, scaleLog, scaleSqrt, scalePoint, line, max, min, sum, extent, ticks, tickIncrement,
    version: 'mini-0.1（本專案內建的 d3 v7 相容子集）'};
})(window);
