#!/usr/bin/env python3
"""把 page/index.html＋本機版 dash 物件＋畫圖函式＋資料檔組成單一個 HTML，雙擊就能在瀏覽器打開（不用開伺服器）。

用法：
    python3 render.py                       # 用 out/ 裡最新的 dashboard_data_*.json → out/dashboard.html
    python3 render.py --data 某個資料檔.json --out 某處.html
    python3 render.py --demo                # 離線產生示範資料 → out/demo_dashboard.html（不需要任何憑證）

產出的 HTML 是單一檔案、完全離線：資料、頁面、畫圖函式（page/mini_d3.js）全部內嵌，打開時不會發出任何網路請求。
HTML 裡有 Content-Security-Policy（default-src 'none'、connect-src 'none'），瀏覽器也不允許頁面連到任何地方。
只用 Python 標準函式庫。
"""
import argparse
import datetime
import glob
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "out")   # 預設的資料檔與 HTML 資料夾（selftest 會換成暫存資料夾）
CSP = ("default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
       "img-src data:; connect-src 'none'; base-uri 'none'; form-action 'none'")
MARKER = "clinic-search-dashboard"

LIGHT = """--color-fg:#141413;--color-fg-muted:#6b6a65;--color-bg:#ffffff;--color-panel:#f6f5f1;--color-border-line:#dddbd3;
--color-ok:#2d7d46;--color-warn:#9a6412;--color-bad:#c0392b;--cds-text-secondary:#6b6a65;--cds-surface-popover:#ffffff;
--cds-border:#dddbd3;--cds-shadow-popover:0 4px 16px rgba(0,0,0,.12);--cds-chart-muted:#b9b7ae;--cds-chart-grid:#ebe9e2;
--cds-chart-axis:#c9c7be;--cds-chart-reference:#8a8880;--cds-chart-status-critical:#c0392b;color-scheme:light;"""
DARK = """--color-fg:#f0efea;--color-fg-muted:#a3a199;--color-bg:#1f1e1c;--color-panel:#2a2927;--color-border-line:#3d3c38;
--color-ok:#6fcf8e;--color-warn:#e0b354;--color-bad:#f08a7b;--cds-text-secondary:#a3a199;--cds-surface-popover:#2f2e2b;
--cds-border:#3d3c38;--cds-shadow-popover:0 4px 16px rgba(0,0,0,.5);--cds-chart-muted:#6b6a65;--cds-chart-grid:#34332f;
--cds-chart-axis:#55534d;--cds-chart-reference:#8a8880;--cds-chart-status-critical:#f08a7b;color-scheme:dark;"""

HEAD = """<!doctype html>
<html lang="zh-Hant"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="%(csp)s">
<meta name="referrer" content="no-referrer">
<meta name="generator" content="%(marker)s">
<title>%(title)s</title>
<style>
:root{--font-anthropic-sans:system-ui,-apple-system,"PingFang TC","Noto Sans TC","Microsoft JhengHei",sans-serif;
--font-anthropic-serif:Georgia,"Songti TC",serif;
%(light)s
--cds-font-size-title:28px;--cds-font-size-heading:20px;--cds-font-size-body:15px;--cds-font-size-caption:13px;
--cds-font-weight-medium:600;--cds-gap-xs:4px;--cds-gap-sm:8px;--cds-gap-md:12px;--cds-gap-lg:16px;--cds-gap-xl:28px;
--cds-pad-xs:4px;--cds-pad-sm:8px;--cds-pad-md:10px;--cds-pad-lg:14px;--cds-pad-xl:20px;--cds-radius:8px;
--cds-dur-slow:300ms;--cds-ease-out:ease-out}
@media (prefers-color-scheme: dark){:root:not([data-theme="light"]){%(dark)s}}
:root[data-theme="dark"]{%(dark)s}
html,body{background:var(--color-bg);color:var(--color-fg)}
body{margin:0;font-family:var(--font-anthropic-sans);font-size:var(--cds-font-size-body)}
#dash-root{padding:16px;max-width:1200px;margin:0 auto;box-sizing:border-box}
.dash-select{font:inherit;padding:4px 28px 4px 8px;border:1px solid var(--color-border-line);border-radius:6px;background-color:var(--color-bg);color:var(--color-fg)}
.dash-skeleton{background:var(--color-panel);color:transparent!important;border-radius:4px;min-height:1em}
#csd-bar{display:flex;flex-wrap:wrap;gap:8px 16px;justify-content:space-between;align-items:center;max-width:1200px;margin:0 auto;
padding:8px 16px 0;box-sizing:border-box;font-size:13px;color:var(--color-fg-muted)}
#csd-bar label{display:inline-flex;gap:6px;align-items:center}
#csd-msg{max-width:1200px;margin:0 auto 24px;padding:0 16px;box-sizing:border-box;font-size:13px}
#csd-msg p{border:1px solid var(--color-bad);color:var(--color-bad);border-radius:8px;padding:8px 12px;margin:8px 0}
@media print{#csd-bar{display:none}}
</style>
<script>
%(d3)s
</script>
<script>
window.__errors = [];
window.addEventListener('error', (e) => { if (e && e.message) __errors.push('window: ' + String(e.message)); });
window.addEventListener('unhandledrejection', (e) => __errors.push('promise: ' + String(e.reason)));
// 外觀：跟隨系統／淺色／深色（選擇記在這台電腦的瀏覽器裡，讀不到就跟隨系統）
(function () {
  let t = '';
  try { t = localStorage.getItem('csd-theme') || ''; } catch (e) { t = ''; }
  if (t === 'light' || t === 'dark') document.documentElement.setAttribute('data-theme', t);
})();
// 本機版 dash 物件：loader／data／calc／draw（函式或 {mount, update, unmount}）／onData／colors／setLink
window.dash = (function () {
  const loaders = {}, calcs = {}, drawers = {}, store = {}, cbs = [], made = new WeakMap(), params = {};
  let booted = false, answer = null;
  const LIGHT_COLORS = ['#3266ad', '#d97757', '#2d7d46', '#b7791f', '#7b5ea7', '#4a9aa5'];
  const DARK_COLORS = ['#6f9ee0', '#e8916f', '#6fcf8e', '#e0b354', '#b39ddb', '#7cc4cc'];
  function isDark() {
    const t = document.documentElement.getAttribute('data-theme');
    if (t) return t === 'dark';
    return !!(window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches);
  }
  function visible(el) { return !el.closest('[hidden]'); }
  function nested(el) { const p = el.parentElement && el.parentElement.closest('[data-draw]'); return !!p; }
  function runOne(name, el) {
    const d = drawers[name]; if (!d) return;
    if (!visible(el) || nested(el)) return;
    try {
      if (typeof d === 'function') d(el);
      else {
        if (!made.has(el)) { el.replaceChildren(); made.set(el, d.mount ? d.mount(el) : undefined); }
        if (d.update) d.update(el, made.get(el));
      }
    } catch (e) { __errors.push('draw ' + name + ': ' + e.message); made.delete(el); }
  }
  function runDraw(name) {
    if (!drawers[name]) return;
    document.querySelectorAll('[data-draw="' + name + '"]').forEach((el) => runOne(name, el));
  }
  // 只重畫某個容器裡的區塊（頁面上的收合段落剛打開時用：裡面的圖要照實際寬度重畫）
  function drawIn(box) {
    box.querySelectorAll('[data-draw]').forEach((el) => runOne(el.getAttribute('data-draw'), el));
  }
  function all() {
    if (!booted) return;
    cbs.forEach((cb) => { try { cb(); } catch (e) { __errors.push('onData: ' + e.message); } });
    Object.keys(drawers).forEach(runDraw);
  }
  const api = {
    get colors() { return isDark() ? DARK_COLORS : LIGHT_COLORS; },
    loader(id, o) { loaders[id] = o; },
    calc(id, o) { calcs[id] = o; },
    data(id) {
      if (!booted) return {status: 'loading', data: calcs[id] ? null : [], columns: []};
      if (store[id]) return store[id];
      if (calcs[id]) {
        try {
          const ins = (calcs[id].inputs || []).map((i) => api.data(i).data);
          store[id] = {status: 'ok', data: calcs[id].fn(...ins)};
        } catch (e) { __errors.push('calc ' + id + ': ' + e.message); store[id] = {status: 'error', data: null, message: e.message}; }
        return store[id];
      }
      if (loaders[id]) {
        try { const r = loaders[id].fn({answer}); store[id] = {status: 'ok', data: r.data, columns: r.columns}; }
        catch (e) { __errors.push('loader ' + id + ': ' + e.message); store[id] = {status: 'error', data: [], message: e.message}; }
        return store[id];
      }
      __errors.push('讀了沒有宣告的資料集：' + id);
      return {status: 'missing', data: []};
    },
    draw(name, fn) { if (fn) { drawers[name] = fn; if (booted) runDraw(name); return; } runDraw(name); },
    onData(cb) { cbs.push(cb); try { cb(); } catch (e) { __errors.push('onData(first): ' + e.message); } },
    params() { return Object.assign({}, params); },
    setParams(o) { Object.assign(params, o); all(); },
    resetParams() { for (const k in params) delete params[k]; all(); },
    setLink(name) { try { history.replaceState(null, '', '#' + name); } catch (e) { /* file:// 偶爾不允許，略過 */ } },
    refresh() {},
    redraw: all,
    _boot(a) {
      answer = a; booted = true; all(); window.__booted = true;
      // 切換分頁（hidden 改變）才整頁重畫。收合段落（details）打開或收起不整頁重畫，否則剛展開的
      // 「數字細節」「判定依據」「證據」會被換成新的收合節點；只有頁面本身的收合段落被打開時，重畫它裡面的圖。
      new MutationObserver((ms) => {
        if (ms.some((m) => m.attributeName === 'hidden')) { all(); return; }
        ms.forEach((m) => {
          const d = m.target;
          if (m.attributeName !== 'open' || !d.open || d.closest('[data-draw]')) return;
          drawIn(d);
        });
      }).observe(document.getElementById('dash-root'), {attributes: true, subtree: true, attributeFilter: ['hidden', 'open']});
      let t; window.addEventListener('resize', () => { clearTimeout(t); t = setTimeout(all, 80); });
      if (window.matchMedia) {
        const mq = window.matchMedia('(prefers-color-scheme: dark)');
        const h = () => all();
        if (mq.addEventListener) mq.addEventListener('change', h); else if (mq.addListener) mq.addListener(h);
      }
    },
  };
  return api;
})();
</script></head><body>
<div id="csd-bar"><span>本機檔案：資料內嵌在這個 HTML 裡，不會上傳到任何地方。</span>
<label>外觀 <select class="dash-select" id="csd-theme" aria-label="外觀"><option value="">跟隨系統</option><option value="light">淺色</option><option value="dark">深色</option></select></label></div>
<div id="dash-root">
"""

TAIL = """
</div>
<div id="csd-msg" aria-live="polite"></div>
<script type="application/json" id="dash-data">%(data)s</script>
<script>
(function () {
  const sel = document.getElementById('csd-theme');
  sel.value = document.documentElement.getAttribute('data-theme') || '';
  sel.addEventListener('change', () => {
    if (sel.value) document.documentElement.setAttribute('data-theme', sel.value);
    else document.documentElement.removeAttribute('data-theme');
    try { if (sel.value) localStorage.setItem('csd-theme', sel.value); else localStorage.removeItem('csd-theme'); } catch (e) { /* 略過 */ }
    dash.redraw();
  });
  const msg = document.getElementById('csd-msg');
  function note(text) { const p = document.createElement('p'); p.textContent = text; msg.append(p); }
  try {
    dash._boot(JSON.parse(document.getElementById('dash-data').textContent));
  } catch (e) { __errors.push('boot: ' + e.message); }
  setTimeout(() => {
    const errs = window.__errors;
    if (errs.length) note('頁面有 ' + errs.length + ' 個錯誤（第一個：' + errs[0] + '）。資料檔可能和頁面版本不合，請重新執行 build_data.py 與 render.py。');
  }, 0);
})();
</script></body></html>
"""


def newest_data(out_dir):
    # 只看 out/ 頂層（不遞迴）：build_data.py --asof 的測試輸出放在 out/asof-<日期>/，不會被當成正式月報
    files = glob.glob(os.path.join(out_dir, "dashboard_data_*.json"))
    if not files:
        return None

    def key(f):
        m = re.search(r"dashboard_data_(\d{4}-\d{2}-\d{2})_run(\d{4}-\d{2}-\d{2})", os.path.basename(f))
        return (m.group(1), m.group(2), os.path.getmtime(f)) if m else ("", "", os.path.getmtime(f))
    return max(files, key=key)


def stale_note(data_path, today=None):
    """不帶 --data 時用：out/ 裡最新的資料檔不是「上個月」的，回傳一行提醒；否則回傳 None。
    比上個月舊：例如這次 build_data.py 失敗、留著舊的。比上個月晚：多半是 --asof 測試輸出被放進 out/ 頂層（例如自己給了
    --out-dir out），會蓋過正式月報。只提醒、不讓 render 失敗；提醒裡只有月份，沒有任何數字。"""
    m = re.search(r"dashboard_data_(\d{4}-\d{2})-\d{2}_run", os.path.basename(data_path))
    if not m:
        return None
    today = today or datetime.date.today()
    want = (today.replace(day=1) - datetime.timedelta(days=1)).strftime("%Y-%m")
    if m.group(1) == want:
        return None
    if m.group(1) > want:
        return (f"提醒：out/ 裡最新的資料檔是 {m.group(1)} 的，比上個月（{want}）還晚，多半是 build_data.py --asof 的測試輸出。"
                f"頁面照樣用它產生；要用正式月報，請把那個測試檔移出 out/，或用 --data 指定要用的資料檔。")
    return (f"提醒：out/ 裡最新的資料檔是 {m.group(1)} 的，不是上個月（{want}）的。這次的 build_data.py 可能沒有成功；"
            f"頁面照樣產生，但內容是舊資料。請先確認 python3 build_data.py 有跑完、最後沒有「停止」訊息。")


def render(data_path, out_path, title=None):
    with open(data_path, encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict) or "tables" not in data:
        raise SystemExit(f"停止：{data_path} 不是 build_data.py 產生的資料檔（找不到 tables）")
    if "site_info" not in data["tables"]:
        raise SystemExit(f"停止：{data_path} 沒有 site_info 表，可能是舊版資料檔。請重新執行 build_data.py。")
    with open(os.path.join(HERE, "page", "index.html"), encoding="utf-8") as f:
        page = f.read()
    with open(os.path.join(HERE, "page", "mini_d3.js"), encoding="utf-8") as f:
        d3js = f.read()
    if "</script" in d3js.lower():
        raise SystemExit("停止：page/mini_d3.js 裡不該有 </script")
    # 內嵌資料：把 < 改成 \\u003c，避免資料裡的文字提早結束 <script>
    blob = json.dumps(data, ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c")
    month = (data.get("end") or "")[:7]
    title = title or (f"搜尋成效儀表板 {month}" if month else "搜尋成效儀表板")
    html = (HEAD % {"csp": CSP, "marker": MARKER, "title": title.replace("<", "&lt;"), "light": LIGHT, "dark": DARK,
                    "d3": d3js}) + page + (TAIL % {"data": blob})
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as f:
        f.write(html)
    return out_path


def main(argv=None):
    ap = argparse.ArgumentParser(description="把資料檔組成單一個可以雙擊打開的 HTML 儀表板")
    ap.add_argument("--data", help="資料檔（預設：out/ 裡最新的 dashboard_data_*.json）")
    ap.add_argument("--out", help="輸出的 HTML（預設：out/dashboard.html；--demo 時是 out/demo_dashboard.html）")
    ap.add_argument("--demo", action="store_true", help="離線產生示範資料再組成 HTML（不需要任何憑證）")
    a = ap.parse_args(argv)
    if a.demo:
        import demo_data
        out = a.out or os.path.join(HERE, "out", "demo_dashboard.html")
        # 示範資料每次執行時才產生，放在輸出 HTML 旁邊的 demo/ 資料夾（預設 out/demo/，不進 git）
        data_path = a.data or demo_data.generate(out_dir=os.path.join(os.path.dirname(os.path.abspath(out)), "demo"))
        title = "搜尋成效儀表板（示範資料）"
    else:
        data_path = a.data or newest_data(OUT)
        if not data_path:
            print("停止：out/ 裡沒有 dashboard_data_*.json。先執行 python3 build_data.py；"
                  "只想先看看長什麼樣子，可以執行 python3 render.py --demo。", file=sys.stderr)
            return 2
        note = None if a.data else stale_note(data_path)
        if note:
            print(note, file=sys.stderr)
        out = a.out or os.path.join(OUT, "dashboard.html")
        title = None
    path = render(data_path, out, title)
    print(f"資料檔：{os.path.relpath(data_path, HERE) if os.path.abspath(data_path).startswith(HERE) else data_path}")
    print(f"已產生：{os.path.relpath(path, HERE) if os.path.abspath(path).startswith(HERE) else path}"
          f"（{os.path.getsize(path):,} bytes）— 用瀏覽器打開這個檔案就能看（雙擊即可）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
