#!/usr/bin/env bash
# 離線自我測試：不連網、不需要任何憑證。用法：bash selftest.sh
# 檢查：Python 語法、唯讀白名單、遮蔽、授權指令的位置／權限防護、示範資料產生＋render、
#       產出的 HTML 標記、repo 裡沒有 token 樣式字串／個人絕對路徑／寫入端點關鍵字。
set -u
cd "$(dirname "$0")" || exit 2
# 找 Python：有設 PYTHON 就用它；否則依序試 python3、python、py（Windows 的 Git Bash 常只有 python 或 py；
# Microsoft Store 的 python3 假捷徑執行會失敗，版本檢查過不了就跳過它）
if [ -n "${PYTHON:-}" ]; then
  PY="$PYTHON"
else
  PY=""
  for c in python3 python py; do
    command -v "$c" >/dev/null 2>&1 || continue
    if "$c" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)' >/dev/null 2>&1; then PY="$c"; break; fi
  done
  if [ -z "$PY" ]; then
    echo "找不到 Python 3.9 以上（試過 python3、python、py）。請先安裝 Python，或用 PYTHON=你的 python 路徑 bash selftest.sh"
    exit 2
  fi
fi
export PYTHONDONTWRITEBYTECODE=1
# Windows 的命令列預設編碼可能不是 UTF-8：統一用 UTF-8 讀寫，中文訊息才不會變成編碼錯誤
export PYTHONUTF8=1 PYTHONIOENCODING=utf-8
TMP="$(mktemp -d "${TMPDIR:-/tmp}/csd-selftest.XXXXXX")"
trap 'rm -rf "$TMP"' EXIT
# Windows（Git Bash）：/tmp/... 這種路徑 Windows 版 Python 看不懂，轉成 C:/... 的寫法再交給 Python
if command -v cygpath >/dev/null 2>&1; then TMP="$(cygpath -m "$TMP")"; fi
# 權限檢查要分平台：macOS／Linux 驗 700／600；Windows 沒有這種權限位元，--check 要標「未驗證」。
# CSD_SELFTEST_FORCE_WINDOWS=1 可以在 macOS／Linux 上模擬 Windows 的分支（開發者自己測用）。
IS_WIN=0
if [ "$("$PY" -c 'import os; print(os.name)' 2>/dev/null | tr -d '\r')" = "nt" ] || [ "${CSD_SELFTEST_FORCE_WINDOWS:-0}" = "1" ]; then IS_WIN=1; fi
PASS=0
FAIL=0
ok()  { PASS=$((PASS + 1)); echo "PASS  $1"; }
ng()  { FAIL=$((FAIL + 1)); echo "FAIL  $1"; }
check() { local name="$1"; shift; if "$@" >"$TMP/last.log" 2>&1; then ok "$name"; else ng "$name"; sed 's/^/      /' "$TMP/last.log" | tail -n 15; fi; }

# 所有 Python 檢查都先把網路關掉：任何連網嘗試都會直接失敗
NONET='import socket
def _no(*a, **k): raise OSError("selftest：不允許連網")
socket.socket.connect = _no
socket.create_connection = _no
socket.getaddrinfo = _no
'

echo "== 1. 環境與語法"
check "Python 3.9 以上" "$PY" -c 'import sys; assert sys.version_info >= (3, 9), sys.version'
for f in csd_api.py auth.py build_data.py render.py demo_data.py; do
  check "語法：$f" "$PY" -c "import ast,sys; ast.parse(open(sys.argv[1], encoding='utf-8').read(), sys.argv[1])" "$f"
done
check "config.example.json 是合法 JSON" "$PY" -c 'import json; json.load(open("config.example.json", encoding="utf-8"))'
check "build_data 的設定檢查會擋下範例值，並逐一列出位置" "$PY" -c '
import json, build_data
cfg = json.load(open("config.example.json", encoding="utf-8"))
probs = build_data.check_config(cfg)
paths = {p.split(" ")[0] for p in probs}
need = {"sites[0].gsc_site", "sites[0].ga4_property", "sites[0].ai_export_prefix", "sites[0].brand_regex", "sites[0].local_regex",
        "sites[0].gbp_account", "sites[0].gbp_location", "sites[1].sister_sessions.ga4_property", "sites[1].sister_sessions.host",
        "sites[1].sister_link.link_domain_regex", "actions.kw_allowed_tokens_regex", "events[0].label"}
assert need <= paths, sorted(need - paths)
assert not any("._" in p or p.startswith("_") for p in paths), [p for p in paths if "._" in p]
assert not build_data.check_config(cfg, allow_placeholders=True), build_data.check_config(cfg, allow_placeholders=True)
clean = json.loads(json.dumps(cfg, ensure_ascii=False).replace("example", "clinictest").replace(".com", ".test").replace("範例", "測試甲").replace("示範", "備註")
                   .replace("properties/100", "properties/777").replace("1234567890", "111").replace("9876543210", "222"))
assert not build_data.check_config(clean), build_data.check_config(clean)'

echo "== 2. 唯讀 API 模組"
check "白名單只放行讀取端點" "$PY" -c "$NONET"'
import csd_api as A
good = [("POST", "https://www.googleapis.com/webmasters/v3/sites/sc-domain%3Aexample.com/searchAnalytics/query"),
        ("POST", "https://analyticsdata.googleapis.com/v1beta/properties/123:runReport"),
        ("GET", "https://businessprofileperformance.googleapis.com/v1/locations/1:fetchMultiDailyMetricsTimeSeries?x=1"),
        ("GET", "https://businessprofileperformance.googleapis.com/v1/locations/1/searchkeywords/impressions/monthly?x=1"),
        ("GET", "https://mybusiness.googleapis.com/v4/accounts/1/locations/2/reviews?pageSize=50")]
bad = [("PUT", "https://mybusiness.googleapis.com/v4/accounts/1/locations/2/reviews/abc/reply"),
       ("POST", "https://mybusiness.googleapis.com/v4/accounts/1/locations/2/localPosts"),
       ("PATCH", "https://mybusinessbusinessinformation.googleapis.com/v1/locations/2"),
       ("DELETE", "https://mybusiness.googleapis.com/v4/accounts/1/locations/2/reviews/abc/reply"),
       ("GET", "https://mybusiness.googleapis.com/v4/accounts/1/locations/2/reviews/abc"),
       ("PUT", "https://www.googleapis.com/webmasters/v3/sites/x/sitemaps/y"),
       ("POST", "https://example.com/wp-json/wp/v2/posts"),
       ("POST", "https://searchconsole.googleapis.com/v1/urlTestingTools/mobileFriendlyTest:run"),
       ("GET", "https://mybusinessbusinessinformation.googleapis.com/v1/locations/2"),
       ("POST", "https://analyticsadmin.googleapis.com/v1beta/properties")]
for m, u in good:
    A._check_allowed(m, u)
for m, u in bad:
    try:
        A._check_allowed(m, u)
    except A.ApiError:
        continue
    raise SystemExit("沒擋下：" + m + " " + u)'
check "錯誤訊息會遮蔽憑證樣式字串" "$PY" -c '
import csd_api as A
fake = "ya29.FAKEFAKEFAKE 1//0FAKEREFRESH GOCSPX-FAKESECRET Bearer abc.def \"refresh_token\": \"zzzzzzzzzz\""
out = A.scrub(fake)
for s in ("FAKEFAKEFAKE", "0FAKEREFRESH", "FAKESECRET", "abc.def", "zzzzzzzzzz"):
    assert s not in out, (s, out)'
check "商家檔案／GA4／Search Console 編號格式檢查" "$PY" -c '
import csd_api as A
for f, args in ((A._num_id, ("abc", "地點編號", "locations")), (A._prop, ("properties/abc",)), (A._gsc_site, ("example.com",))):
    try:
        f(*args)
    except A.ApiError:
        continue
    raise SystemExit("沒擋下 %r" % (args,))
assert A._num_id("locations/123", "地點編號", "locations") == "123"'

echo "== 3. 授權指令（只用暫存資料夾，不碰你的 ~/.config）"
CRED="$TMP/cred-home/clinic-search-dashboard"
check "auth.py --check：還沒授權時回報失敗" env CSD_CONFIG_DIR="$CRED" "$PY" -c '
import subprocess, sys
r = subprocess.run([sys.executable, "auth.py", "--check"], capture_output=True, text=True)
assert r.returncode != 0, r.stdout'
if [ "$IS_WIN" -eq 1 ]; then
echo "      （Windows：沒有 700／600 權限位元；改驗 --check 把權限標成「未驗證」、結束碼 2、不印出憑證內容）"
check "Windows：憑證寫入後 --check 標「未驗證」、結束碼 2、列出 icacls 步驟、不印出內容" env CSD_CONFIG_DIR="$CRED" "$PY" -c '
import contextlib, io, os, subprocess, sys, auth, csd_api
auth.IS_POSIX = False   # 真的 Windows 本來就是 False；在 macOS／Linux 模擬時強制走 Windows 分支
d = csd_api.config_dir()
auth.write_credentials(d, {"client_id": "selftest-id", "client_secret": "SELFTEST-SECRET-VALUE",
                           "refresh_token": "SELFTEST-REFRESH-VALUE", "scopes": list(csd_api.SCOPES.values())})
buf = io.StringIO()
with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
    rc = auth.check()
out = buf.getvalue()
if os.name == "nt":   # 真的 Windows：也用命令列跑一次，結束碼要是 2
    r = subprocess.run([sys.executable, "auth.py", "--check"], capture_output=True, text=True, encoding="utf-8", errors="replace")
    assert r.returncode == 2, (r.returncode, r.stdout[-500:])
    out += r.stdout + r.stderr
assert rc == 2, rc
assert "未驗證" in out and "icacls" in out and "結果：通過" not in out, out[-800:]
assert "SELFTEST-SECRET-VALUE" not in out and "SELFTEST-REFRESH-VALUE" not in out
assert csd_api.default_loader("gsc")["client_id"] == "selftest-id"'
else
check "憑證寫入：資料夾 700、檔案 600，--check 不印出內容" env CSD_CONFIG_DIR="$CRED" "$PY" -c '
import os, stat, subprocess, sys, auth, csd_api
d = csd_api.config_dir()
p = auth.write_credentials(d, {"client_id": "selftest-id", "client_secret": "SELFTEST-SECRET-VALUE",
                               "refresh_token": "SELFTEST-REFRESH-VALUE", "scopes": list(csd_api.SCOPES.values())})
assert stat.S_IMODE(os.stat(d).st_mode) == 0o700, oct(os.stat(d).st_mode)
assert stat.S_IMODE(os.stat(p).st_mode) == 0o600, oct(os.stat(p).st_mode)
r = subprocess.run([sys.executable, "auth.py", "--check"], capture_output=True, text=True)
assert r.returncode == 0, r.stdout + r.stderr
assert "SELFTEST-SECRET-VALUE" not in r.stdout + r.stderr and "SELFTEST-REFRESH-VALUE" not in r.stdout + r.stderr
assert csd_api.default_loader("gsc")["client_id"] == "selftest-id"'
check "憑證權限太寬時拒絕使用" env CSD_CONFIG_DIR="$CRED" "$PY" -c '
import os, csd_api
p = csd_api.credentials_path()
os.chmod(p, 0o644)
try:
    csd_api.default_loader("gsc")
except csd_api.ApiError:
    pass
else:
    raise SystemExit("權限 644 卻沒有擋下")
finally:
    os.chmod(p, 0o600)'
fi
check "目標在專案資料夾或 git 工作樹裡時拒絕寫入" "$PY" -c '
import os, sys, tempfile, auth
assert auth.location_problem(os.path.join(auth.HERE, "creds")), "專案資料夾裡應該被拒絕"
t = tempfile.mkdtemp()
os.makedirs(os.path.join(t, "repo", ".git"))
assert auth.location_problem(os.path.join(t, "repo", "sub", "creds")), "git 工作樹裡應該被拒絕"
try:
    auth.write_credentials(os.path.join(t, "repo", "creds"), {"x": 1})
except SystemExit:
    pass
else:
    raise SystemExit("沒有拒絕寫入")
assert not os.path.exists(os.path.join(t, "repo", "creds"))'
check "PKCE：S256 challenge 與 verifier 對得上" "$PY" -c '
import base64, hashlib, auth
v, c = auth.pkce_pair()
assert 43 <= len(v) <= 128
assert c == base64.urlsafe_b64encode(hashlib.sha256(v.encode()).digest()).rstrip(b"=").decode()'

echo "== 4. 示範資料與 render（離線）"
check "示範資料產生（離線、走完整 build 流程）" "$PY" -c "$NONET"'
import sys, demo_data, render
p = demo_data.generate(out_dir=sys.argv[1] + "/demo")
render.render(p, sys.argv[1] + "/demo.html")' "$TMP"
check "render.py --demo 指令（離線，輸出到暫存資料夾）" "$PY" -c "$NONET"'
import runpy, sys
sys.argv = ["render.py", "--demo", "--out", sys.argv[1] + "/cli/demo_dashboard.html"]
try:
    runpy.run_path("render.py", run_name="__main__")
except SystemExit as e:
    assert not e.code, e.code' "$TMP"
check "render.py --demo 產生了 HTML 與示範資料" test -s "$TMP/cli/demo_dashboard.html" -a -d "$TMP/cli/demo"
check "示範資料每個分頁都有內容" "$PY" -c '
import glob, json, sys
d = json.load(open(glob.glob(sys.argv[1] + "/demo/dashboard_data_*.json")[0], encoding="utf-8"))
T = d["tables"]
assert len(d["sites"]) >= 2, d["sites"]
need = {"總覽": ["diagnosis", "health", "actions", "overview", "notes"],
        "為什麼變了": ["click_bridge", "movers", "pos_dist", "opportunity", "topics", "weekly", "monthly", "events"],
        "行動清單": ["actions"],
        "在地": ["gbp_monthly", "gbp_kpi", "gbp_keywords", "gbp_reviews", "gbp_reviews_monthly"],
        "AI 搜尋": ["ai_summary", "ai_monthly", "ai_pages", "rec_traffic_ai", "alert_aicited", "ai_sources", "ai_files"],
        "明細": ["kpi", "sources", "ga_monthly", "ga_channels", "ga_landing", "ga_devices", "rec_rewrite", "rec_impr",
                 "rec_traffic", "line_pages", "alert_decline", "alert_cannibal", "alert_bot", "bucket_ctr", "thresholds",
                 "rule_counts", "inbound", "line_monthly", "site_info"]}
empty = [f"{tab}:{t}" for tab, ts in need.items() for t in ts if not T.get(t, {}).get("rows")]
assert not empty, empty
prio = {r["priority"] for r in T["actions"]["rows"]}
assert {"高", "中", "低", "先不動"} <= prio, prio' "$TMP"
check "HTML 含預期標記" "$PY" -c '
import json, re, sys
h = open(sys.argv[1] + "/demo.html", encoding="utf-8").read()
for m in ("<meta name=\"generator\" content=\"clinic-search-dashboard\">", "id=\"dash-data\"",
          "mini_d3.js：本專案內建", "Content-Security-Policy", "connect-src '"'"'none'"'"'",
          "prefers-color-scheme: dark", "id=\"csd-theme\""):
    assert m in h, m
for t in ("summary", "why", "actions", "local", "ai", "detail"):
    assert "data-tab=\"%s\"" % t in h, t
blob = re.search(r"<script type=\"application/json\" id=\"dash-data\">(.*?)</script>", h, re.S).group(1)
assert "<" not in blob, "內嵌資料裡不該有未跳脫的 <"
data = json.loads(blob)
assert "site_info" in data["tables"] and len(data["tables"]) >= 48, len(data["tables"])
ext = sorted(set(re.findall(r"(?:src|href)=\"(https?://[^\"]+)\"", h)))
assert not ext, ext' "$TMP"
check "HTML 完全離線：沒有任何外部資源參照（script／link／img／font／fetch）" "$PY" -c '
import re, sys
h = open(sys.argv[1] + "/demo.html", encoding="utf-8").read()
bad = []
bad += re.findall(r"<script[^>]*\bsrc\s*=", h, re.I)
bad += re.findall(r"<link\b[^>]*>", h, re.I)
bad += re.findall(r"<(?:img|iframe|audio|video|source|embed|object)\b[^>]*\b(?:src|data)\s*=\s*[\"\x27]?https?:", h, re.I)
bad += re.findall(r"url\(\s*[\"\x27]?https?:", h, re.I)
bad += re.findall(r"@import|@font-face", h, re.I)
bad += re.findall(r"\bfetch\s*\(|XMLHttpRequest|navigator\.sendBeacon|new\s+WebSocket|new\s+EventSource", h)
csp = re.search(r"Content-Security-Policy\" content=\"([^\"]+)\"", h).group(1)
if "http" in csp: bad.append("CSP 允許外部來源")
assert not bad, bad[:5]' "$TMP"
check "示範資料不含真實網域（只有 example.com／example.org）" "$PY" -c '
import re, sys
h = open(sys.argv[1] + "/demo.html", encoding="utf-8").read()
hosts = set(re.findall(r"https?://([A-Za-z0-9.\-]+)", h))
bad = sorted(x for x in hosts if not re.search(r"(^|\.)example\.(com|org)$", x)
             and x not in ("www.w3.org", "line.me", "lin.ee", "today.line.me", "searchconsole.googleapis.com"))
assert not bad, bad' "$TMP"

echo "== 4b. 邊界情況（離線重現：小網站、尚未發生的轉換、GA4 估算差異與停測、分站資源、曝光歸零、轉換率分母、驗收期間、單日匯出檔）"
cat > "$TMP/cases.py" <<'CASES'
import contextlib, copy, io, json, os, re, socket, sys
def _no(*a, **k): raise OSError("selftest：不允許連網")
socket.socket.connect = _no; socket.create_connection = _no; socket.getaddrinfo = _no
sys.path.insert(0, os.getcwd())
import build_data, demo_data, csd_api
case, tmp = sys.argv[1], sys.argv[2]

def build(cfg=None, api_cls=demo_data.FakeApi, world=None, today=None, sub="", ai_hook=None):
    cfg = cfg or demo_data.demo_config()
    world = world or demo_data.World()
    out = os.path.join(tmp, case + sub)
    prefixes = {s["id"]: s["ai_export_prefix"] for s in demo_data.demo_config()["sites"]}   # 匯出檔照範本檔名產生
    demo_data.write_ai_exports(world, os.path.join(out, "ai"), prefixes)
    if ai_hook:   # 換成特定情況的匯出檔
        ai_hook(os.path.join(out, "ai"), prefixes)
    build_data.API, build_data.api_watch = api_cls(world), demo_data._api_watch_stub
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        path = build_data.run(cfg, today or demo_data.TODAY, out, os.path.join(out, "ai"))
    log = open(path.replace("dashboard_data_", "run_log_").replace(".json", ".txt"), encoding="utf-8").read()
    return json.load(open(path, encoding="utf-8"))["tables"], log, buf.getvalue(), world

def kpi(T, site, id_):
    return next(r for r in T["kpi"]["rows"] if r["site"] == site and r["id"] == id_)

def lm(T, site):
    return next(r for r in T["monthly"]["rows"] if r["site"] == site and r["month"] == "2026-11")

if case == "brand_zero":      # Google 對沒達品牌分類門檻的網站回傳零列：建置要完成，品牌拆分留空
    class F(demo_data.FakeApi):
        def gsc_query(self, site, start, end, dims=("query",), *a, **k):
            return [] if "brandedClassification" in dims else super().gsc_query(site, start, end, dims, *a, **k)
    T, log, term, _ = build(api_cls=F)
    for s in ("clinic", "blog"):
        for id_ in ("nb_clicks", "nb_impr", "b_clicks"):
            r = kpi(T, s, id_)
            assert r["cur"] is None and r["prev"] is None, (s, id_, r)
        assert lm(T, s)["nb_clicks"] is None and lm(T, s)["b_clicks"] is None
        assert kpi(T, s, "clicks")["cur"] is not None
    assert "品牌分類" in log and T["actions"]["rows"]
elif case == "conv_never":    # 主要轉換事件從沒發生過：無法量測（None），不是 0；逐頁規則也不能說「沒有人點」
    for sub, sister in (("a", True), ("b", False)):
        cfg = demo_data.demo_config()
        cfg["conversion"]["ga4_event_name"] = "booking_submit"
        if not sister:
            cfg["sites"][1]["sister_link"] = None
        T, log, term, _ = build(cfg, sub=sub)
        for s in ("clinic", "blog"):
            r = kpi(T, s, "line")
            assert r["cur"] is None and r["prev"] is None, r
            assert lm(T, s)["line_clicks"] is None
        assert "booking_submit" in log and T["health"]["rows"] and T["actions"]["rows"]
        assert not T["rec_traffic"]["rows"], ("量不到轉換卻產生加強導流", len(T["rec_traffic"]["rows"]))
        assert not any("沒有人點" in (r["problem"] or "") for r in T["actions"]["rows"])
        assert all(r["line_clicks"] is None for r in T["topics"]["rows"] + T["ga_landing"]["rows"])
    if True:   # 姊妹站點擊用自己的 click 事件，主要轉換量不到時仍量得到
        assert kpi(T, "blog", "sister_sessions")["cur"] is not None
elif case == "brand_half":    # Google 只分類到月中：缺日的月份品牌拆分留空，不能把剩下的點擊算成品牌
    class F(demo_data.FakeApi):
        def gsc_query(self, site, start, end, dims=("query",), *a, **k):
            if "brandedClassification" in dims and str(end) > "2026-11-15":
                end = min(str(end), "2026-11-15") if str(start) <= "2026-11-15" else str(start)
                if str(start) > "2026-11-15":
                    return []
            return super().gsc_query(site, start, end, dims, *a, **k)
    T, log, term, _ = build(api_cls=F)
    for s in ("clinic", "blog"):
        for id_ in ("nb_clicks", "b_clicks"):
            r = kpi(T, s, id_)
            assert r["cur"] is None and r["prev"] is not None, (s, id_, r)
        assert lm(T, s)["b_clicks"] is None and lm(T, s)["nb_clicks"] is None
        oct_ = next(r for r in T["monthly"]["rows"] if r["site"] == s and r["month"] == "2026-10")
        assert oct_["nb_clicks"] is not None
elif case == "ai_prefix":     # 某站不匯入 AI 報表（沒填、空字串、null）：直接略過，不拿別站的檔，其他站照常
    for sub, how in (("a", "missing"), ("b", ""), ("c", None)):
        cfg = demo_data.demo_config()
        if how == "missing":
            del cfg["sites"][0]["ai_export_prefix"]
        else:
            cfg["sites"][0]["ai_export_prefix"] = how
        T, log, term, _ = build(cfg, sub=sub)
        cs = next(r for r in T["ai_summary"]["rows"] if r["site"] == "clinic")
        bs = next(r for r in T["ai_summary"]["rows"] if r["site"] == "blog")
        assert cs["enabled"] == "" and cs["file"] is None and cs["stale"] == "", cs
        assert bs["enabled"] == "是" and bs["file"], bs
        assert not [r for r in T["ai_monthly"]["rows"] if r["site"] == "clinic"]
        assert not [r for r in T["ai_files"]["rows"] if r["site"] == "clinic"]
elif case == "gbp_zero":      # 商家檔案：已發布的日子「有日期、沒 value」＝0；還沒發布完整的最近幾天不算
    import datetime as dt
    w = demo_data.World()
    late = ("BUSINESS_IMPRESSIONS_MOBILE_SEARCH", "BUSINESS_IMPRESSIONS_DESKTOP_SEARCH", "WEBSITE_CLICKS", "CALL_CLICKS")
    for k in late:                       # 實測樣態：最近一天地圖曝光、路線先發布，搜尋曝光、網站點擊、電話晚一天
        w.gbp_daily[dt.date(2026, 12, 1)][k] = 0
    for day, v in w.gbp_daily.items():   # 整個 11 月沒有人打電話
        if day.month == 11 and day.year == 2026:
            v["CALL_CLICKS"] = 0
    T, log, term, _ = build(world=w, sub="a")
    g = next(r for r in T["gbp_monthly"]["rows"] if r["month"] == "2026-11")
    assert g["gbp_days"] == 30 and g["calls"] == 0 and g["messaging_clicks"] == 0 and g["bookings"] == 0, g
    src = next(r for r in T["sources"]["rows"] if r["id"] == "gbp")
    assert src["end"] == "2026-11-30", src
    w2 = demo_data.World()               # 11/29、11/30 全部曝光都是 0、12/01 還沒發布：12/04 看不出是 0 還是沒發布
    for day in (dt.date(2026, 11, 29), dt.date(2026, 11, 30), dt.date(2026, 12, 1)):
        for k in w2.gbp_daily[day]:
            w2.gbp_daily[day][k] = 0
    T, log, term, _ = build(world=w2, sub="b")
    g = next(r for r in T["gbp_monthly"]["rows"] if r["month"] == "2026-11")
    assert g["gbp_days"] == 28, g
    T, log, term, _ = build(world=w2, today=dt.date(2026, 12, 10), sub="c")   # 一週後再看：一定已發布，算 0
    g = next(r for r in T["gbp_monthly"]["rows"] if r["month"] == "2026-11")
    assert g["gbp_days"] == 30, g
elif case == "new_resource":  # 新建的 Search Console 資源（10/25 才有資料）：日均除以有資料的天數；前一個月太短就不比
    import datetime as dt
    for sub, start, comparable in (("a", "2026-10-25", False), ("b", "2026-10-10", True)):
        w = demo_data.World()
        w.gsc["clinic"] = [r for r in w.gsc["clinic"] if r[0] >= start]
        w.gsc_dates = {k: [r[0] for r in v] for k, v in w.gsc.items()}
        T, log, term, _ = build(world=w, sub=sub)
        k = kpi(T, "clinic", "clicks")
        days = (dt.date(2026, 10, 31) - dt.date.fromisoformat(start)).days + 1
        assert k["prev_daily"] == round(k["prev"] / days, 2), (k, days)
        h = next(r for r in T["health"]["rows"] if r["site"] == "clinic" and r["id"] == "clicks")
        br = [r for r in T["click_bridge"]["rows"] if r["site"] == "clinic"]
        mv = [r for r in T["movers"]["rows"] if r["site"] == "clinic"]
        if comparable:
            assert k["change"] is not None and any(r["kind"] == "delta" for r in br) and mv
        else:
            assert k["change"] is None and h["light"] == "gray" and "不完整" in h["light_reason"], (k, h)
            assert not any(r["kind"] == "delta" for r in br) and not mv
            assert not [r for r in T["alert_decline"]["rows"] if r["site"] == "clinic"]
            assert any("不做月對月比較" in r["headline"] for r in T["diagnosis"]["rows"] if r["site"] == "clinic")
            assert "不做月對月比較" in term
elif case == "windows_check": # Windows：權限沒辦法自動檢查，--check 要標「未驗證」、不算通過，並給 icacls 步驟
    import auth
    os.environ["CSD_CONFIG_DIR"] = os.path.join(tmp, "win-cred")
    auth.IS_POSIX = False
    auth.write_credentials(os.environ["CSD_CONFIG_DIR"], {"client_id": "x", "client_secret": "WIN-SECRET-VALUE",
                                                          "refresh_token": "WIN-REFRESH-VALUE", "scopes": list(csd_api.SCOPES.values())})
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = auth.check()
    out = buf.getvalue()
    assert rc != 0 and "未驗證" in out and "icacls" in out and "結果：通過" not in out, out
    assert "WIN-SECRET-VALUE" not in out and "WIN-REFRESH-VALUE" not in out
elif case == "check_host":    # 驗收模式的 GA4 要和正式建置同一套站台篩選（同一個 GA4 資源裡的別站流量不算）
    import datetime as dt
    w = demo_data.World()
    w.sess["clinic"].append({"d": "20261115", "pagePath": "/", "landingPage": "/", "pageTitle": "別站", "sessionSource": "chatgpt.com",
                             "sessionMedium": "referral", "sessionDefaultChannelGroup": "Referral", "deviceCategory": "mobile",
                             "country": "Taiwan", "hostName": "other.example.com", "sessions": 2000})
    w.sess["clinic"].sort(key=lambda r: r["d"])
    w.sess_dates = {k: [r["d"] for r in v] for k, v in w.sess.items()}
    cfg = demo_data.demo_config()
    out = os.path.join(tmp, case)
    build_data.API, build_data.api_watch = demo_data.FakeApi(w), demo_data._api_watch_stub
    demo_data.write_ai_exports(w, os.path.join(out, "ai"), {s["id"]: s["ai_export_prefix"] for s in cfg["sites"]})
    with contextlib.redirect_stdout(io.StringIO()):
        build_data.run(cfg, demo_data.TODAY, out, os.path.join(out, "ai"), dt.date(2026, 11, 1), dt.date(2026, 11, 30), "clinic")
    res = json.load(open(os.path.join(out, "check_clinic_2026-11-01_2026-11-30.json"), encoding="utf-8"))
    want = sum(r["sessions"] for r in w.sess["clinic"] if "20261101" <= r["d"] <= "20261130" and r["hostName"] == "www.example.com"
               and re.search(csd_api.GA4_AI_SOURCE_REGEX, r["sessionSource"], re.I))
    assert res["ga4_ai_sessions_all"] == want == res["ga4_ai_sessions_after_country_exclusion"], (res["ga4_ai_sessions_all"], want)
elif case == "query_months":  # query_months 改成 6：每月效益、分數、期間說明都照 6 個月算
    cfg = demo_data.demo_config()
    cfg["periods"]["query_months"] = 6
    T, log, term, _ = build(cfg)
    q3 = next(r for r in T["periods"]["rows"] if r["site"] == "blog" and r["id"] == "q3")
    assert q3["label"] == "最近 6 個完整月" and q3["start"] == "2026-06-01", q3
    rw = {r["page"]: r for r in T["rec_rewrite"]["rows"] if r["site"] == "blog"}
    acts = [a for a in T["actions"]["rows"] if a["site"] == "blog" and a["type"] == "提高點閱"]
    assert acts, "應該有提高點閱的行動"
    for a in acts:
        assert a["est_gain"] == round(rw[a["target"]]["missing"] / 6, 1), (a["est_gain"], rw[a["target"]]["missing"])
        assert "÷ 6 個月" in a["est_basis"], a["est_basis"]
    for a in [a for a in T["actions"]["rows"] if a["type"] == "提高曝光"]:
        assert "÷ 6" in a["est_basis"] or "沒有點閱率資料" in a["est_basis"], a["est_basis"]
elif case == "ga4_estimate":  # 不同維度的 GA4 估算差 1：只警告，月報照常產出
    class F(demo_data.FakeApi):
        def ga4_report(self, prop, start, end, dims=("date",), *a, **k):
            rep = super().ga4_report(prop, start, end, dims, *a, **k)
            if list(dims) == ["yearMonth", "sessionDefaultChannelGroup", "sessionSource"]:
                for r in rep["rows"]:
                    if re.search(csd_api.GA4_AI_SOURCE_REGEX, r["dimensionValues"][2]["value"], re.I):
                        r["metricValues"][0]["value"] = str(int(r["metricValues"][0]["value"]) + 1)
                        break
            return rep
    T, log, term, _ = build(api_cls=F)
    assert "流量管道的 AI 助理列" in log and T["ga_channels"]["rows"] and T["actions"]["rows"]
    assert not re.search(r"\d{3,}", "\n".join(l for l in term.splitlines() if l.startswith("！"))), "終端機的警告不該有數字"
elif case == "split_sites":   # 分站：共用或涵蓋另一站的資源要擋下；預設設定的分站數字只算自己那一站
    cfg = demo_data.demo_config()
    c1 = copy.deepcopy(cfg); c1["sites"][0]["gsc_site"] = "sc-domain:example.com"
    assert any("涵蓋了另一站" in p for p in build_data.check_config(c1, allow_placeholders=True))
    c2 = copy.deepcopy(cfg); c2["sites"][1]["gsc_site"] = c2["sites"][0]["gsc_site"]
    assert any("是同一個資源" in p for p in build_data.check_config(c2, allow_placeholders=True))
    assert not build_data.check_config(cfg, allow_placeholders=True)
    T, log, term, world = build(cfg)
    for s in ("clinic", "blog"):
        want = sum(r[5] for r in world.gsc[s] if "2026-11-01" <= r[0] <= "2026-11-30")
        assert kpi(T, s, "clicks")["cur"] == want, (s, kpi(T, s, "clicks")["cur"], want)
elif case == "zero_impr":     # 重要頁面上個月曝光歸零：判「原因待查」，要先查索引與網址異動，不能「先不動」
    world = demo_data.World()
    url = demo_data.ORIGIN["blog"] + "/vaccine-schedule/"
    world.gsc["blog"] = [r for r in world.gsc["blog"] if not (r[2].startswith(url) and r[0] >= "2026-11-01")]
    world.gsc_dates = {k: [r[0] for r in v] for k, v in world.gsc.items()}
    cfg = demo_data.demo_config()
    cfg["sites"][1]["page_notes"]["/vaccine-schedule/"] = {"status": "觀察中", "note": "selftest：有既有備註也要先查"}
    T, log, term, _ = build(cfg, world=world)
    dec = [r for r in T["alert_decline"]["rows"] if r["site"] == "blog" and r["page"] == "/vaccine-schedule/"]
    assert dec and dec[0]["cause"].startswith("曝光歸零"), dec
    act = [r for r in T["actions"]["rows"] if r["site"] == "blog" and r["page"] == "/vaccine-schedule/"]
    assert act and act[0]["priority"] != "先不動" and "noindex" in act[0]["steps"], act[:1]
    mv = [r for r in T["movers"]["rows"] if r["site"] == "blog" and r["page"] == "/vaccine-schedule/"]
    assert mv and mv[0]["cause"].startswith("曝光歸零"), mv
elif case == "ga4_gap":       # 設定檔列的 GA4 停測日子要從可觀測天數扣掉：11/8～11/30 停測 → 上個月只剩 7 天，不做月對月比較
    w = demo_data.World()
    for k in ("sess", "events"):   # 假世界也真的少了這段資料（追蹤碼遺失）
        getattr(w, k)["clinic"] = [r for r in getattr(w, k)["clinic"] if not ("20261108" <= r["d"] <= "20261130")]
    w.sess_dates = {k: [r["d"] for r in v] for k, v in w.sess.items()}
    w.ev_dates = {k: [r["d"] for r in v] for k, v in w.events.items()}
    cfg = demo_data.demo_config()
    cfg["sites"][0]["ga4_gaps"] = cfg["sites"][0]["ga4_gaps"] + [
        {"start": "2026-11-08", "end": "2026-11-30", "note": "selftest：追蹤碼遺失"}]
    T, log, term, _ = build(cfg, world=w)
    gm = next(r for r in T["ga_monthly"]["rows"] if r["site"] == "clinic" and r["month"] == "2026-11")
    assert gm["ga_days"] == 7 and gm["daily_sessions"] == round(gm["sessions"] / 7, 2), gm
    lmn = next(r for r in T["line_monthly"]["rows"] if r["site"] == "clinic" and r["month"] == "2026-11")
    assert lmn["days"] == 7 and lmn["daily"] == round(lmn["line_clicks"] / 7, 2), lmn
    H = {r["id"]: r for r in T["health"]["rows"] if r["site"] == "clinic"}
    for id_ in ("sessions", "engaged_rate", "line", "line_rate"):
        assert H[id_]["light"] == "gray" and H[id_]["change"] is None, (id_, H[id_])
        assert "7／31 天" in H[id_]["light_reason"] and "停測 23／0 天" in H[id_]["light_reason"], (id_, H[id_]["light_reason"])
    for id_ in ("ai_sessions", "line"):
        r = kpi(T, "clinic", id_)
        assert r["change"] is None and r["cur_daily"] == round(r["cur"] / 7, 2), r
    assert all(r["daily_change"] is None for r in T["ga_channels"]["rows"] if r["site"] == "clinic")
    bad = [r["title"] for r in T["actions"]["rows"] if r["site"] == "clinic" and (r["type"] == "流量管道" or (r["source"] == "health" and not r["title"].startswith("商家檔案")))]
    assert not bad, ("GA4 只剩 7 天卻出了下滑建議", bad)
    assert any(r["daily_change"] is not None for r in T["ga_channels"]["rows"] if r["site"] == "blog")   # 另一站照常比較
    assert "停測" in log
elif case == "site_rate":     # 全站轉換率用按站計算的工作階段（和健檢同一個數）；各頁工作階段加總會重複計算，不能當分母
    class F(demo_data.FakeApi):   # 模擬 GA4：同一次造訪看了好幾頁，依網頁路徑拆開時每頁各算一次（加總比全站多）
        def ga4_report(self, prop, start, end, dims=("date",), metrics=("sessions",), *a, **k):
            r = super().ga4_report(prop, start, end, dims, metrics, *a, **k)
            if "pagePath" in dims and "sessions" in metrics:
                i = list(metrics).index("sessions")
                for row in r["rows"]:
                    row["metricValues"][i]["value"] = str(int(round(float(row["metricValues"][i]["value"]) * 1.6)))
            return r
    T, log, term, _ = build(api_cls=F)
    gm = next(r for r in T["ga_monthly"]["rows"] if r["site"] == "clinic" and r["month"] == "2026-11")
    L = kpi(T, "clinic", "line")["cur"]
    want = round(L / gm["sessions"] * 100, 2)
    H = next(r for r in T["health"]["rows"] if r["site"] == "clinic" and r["id"] == "line_rate")
    assert H["cur"] == want, (H["cur"], want)
    rt = [r for r in T["rec_traffic"]["rows"] if r["site"] == "clinic"]
    assert rt and all(r["site_line_rate"] == want for r in rt), (want, sorted({r["site_line_rate"] for r in rt}))
    acts = [r for r in T["actions"]["rows"] if r["site"] == "clinic" and r["source"] == "rec_traffic"]
    assert acts and all(f"{L / gm['sessions'] * 100:.2f}%" in r["est_basis"] for r in acts), [r["est_basis"] for r in acts][:2]
elif case == "check_period":  # 驗收模式的逐頁 AI：匯出檔起訖和驗收期間不同就「逐頁無法核對」，不顯示通過；相同才算逐頁
    import datetime as dt
    w, cfg = demo_data.World(), demo_data.demo_config()
    out = os.path.join(tmp, case)
    demo_data.write_ai_exports(w, os.path.join(out, "ai"), {s["id"]: s["ai_export_prefix"] for s in cfg["sites"]})
    build_data.API, build_data.api_watch = demo_data.FakeApi(w), demo_data._api_watch_stub
    for s0, e0, same in (("2026-11-01", "2026-11-30", False), ("2026-09-01", "2026-11-30", True)):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            build_data.run(cfg, demo_data.TODAY, out, os.path.join(out, "ai"), dt.date.fromisoformat(s0),
                           dt.date.fromisoformat(e0), "clinic")
        res = json.load(open(os.path.join(out, f"check_clinic_{s0}_{e0}.json"), encoding="utf-8"))
        lines = [l for l in buf.getvalue().splitlines() if "逐頁" in l]
        assert len(lines) == 1, buf.getvalue()
        assert res["check_pages"] and res["ai_clicks"] > 0   # 逐日數字照常保留
        if same:
            assert res["ai_pages_checkable"] is True and "ai_page_sheet_clicks" in res and res["ai_pages"]
            assert all("ai_clicks" in v for v in res["check_pages"].values()), res["check_pages"]
            assert "通過" not in lines[0] and "請自己" in lines[0], lines   # 期間相同也只寫入對帳檔，由人比對
        else:
            assert res["ai_pages_checkable"] is False and not ({"ai_pages", "ai_page_sheet_clicks", "ai_page_sheet_impr"} & set(res))
            assert "逐頁無法核對" in res["ai_pages_note"]
            assert all(v.get("ai") == "逐頁無法核對" and "ai_clicks" not in v for v in res["check_pages"].values()), res["check_pages"]
            assert "逐頁無法核對" in lines[0] and "通過" not in lines[0], lines
elif case == "ai_single_day": # 匯出檔只有一天：月數不能先四捨五入（0.03 個月會變 0、除以 0 讓九張表全空）；照實際天數換算並註明
    def one_day(folder, prefixes):
        for f in os.listdir(folder):
            if f.startswith(prefixes["clinic"]):
                os.unlink(os.path.join(folder, f))
        url = demo_data.ORIGIN["clinic"] + "/vaccine/"
        demo_data.write_xlsx(os.path.join(folder, prefixes["clinic"] + "Performance-on-Search-Generative-AI-Features-2026-12-03.xlsx"),
                             {"圖表": [["日期", "點擊", "曝光"], ["2026-11-30", 0, 600]],
                              "網頁": [["熱門網頁", "點擊", "曝光"], [url, 0, 600]]})
    T, log, term, _ = build(ai_hook=one_day)
    for t in ("actions", "click_bridge", "diagnosis", "events", "health", "movers", "opportunity", "pos_dist", "topics"):
        assert [r for r in T[t]["rows"] if r["site"] == "clinic"], ("這張表變空了", t)
    sm = next(r for r in T["ai_summary"]["rows"] if r["site"] == "clinic")
    assert sm["file_start"] == sm["file_end"] == "2026-11-30", sm
    # 一天的匯出檔整段都在本期查詢期間裡（重疊以較短的匯出檔天數為基準）：照樣用來判斷本期，效益照實際天數換算並註明
    assert sm["page_overlap_short"] == "", sm
    a = [r for r in T["actions"]["rows"] if r["site"] == "clinic" and r["type"] == "AI 摘要" and r["page"] == "/vaccine/"]
    assert a and a[0]["est_gain"] is not None and "只有 1 天" in a[0]["est_basis"] and "0.03 個月" in a[0]["est_basis"], a[:1]
    assert "計算失敗" not in log and "Traceback" not in log
    # 另一種短匯出檔（查詢期間 1 個月、匯出檔 16 天）：月數照實際天數換算、不先四捨五入，並註明天數
    w = demo_data.World()
    cfg = demo_data.demo_config()
    cfg["periods"]["query_months"] = 1
    def short(folder, prefixes):   # 只有 AI 匯出表有這頁（沒有其他規則命中），AI 摘要卡就是這頁的主要類別
        for f in os.listdir(folder):
            if f.startswith(prefixes["clinic"]):
                os.unlink(os.path.join(folder, f))
        demo_data.write_xlsx(os.path.join(folder, prefixes["clinic"] + "Performance-on-Search-Generative-AI-Features-2026-12-03.xlsx"),
                             {"圖表": [["日期", "點擊", "曝光"]] + [[f"2026-11-{d:02}", 0, 100] for d in range(15, 31)],
                              "網頁": [["熱門網頁", "點擊", "曝光"], [demo_data.ORIGIN["clinic"] + "/ai-short/", 0, 600]]})
    T, log, term, _ = build(cfg, world=w, sub="_16d", ai_hook=short)
    sm = next(r for r in T["ai_summary"]["rows"] if r["site"] == "clinic")
    assert sm["page_overlap_short"] == "" and (sm["file_start"], sm["file_end"]) == ("2026-11-15", "2026-11-30"), sm
    a = [r for r in T["actions"]["rows"] if r["site"] == "clinic" and r["type"] == "AI 摘要" and r["page"] == "/ai-short/"]
    assert a and a[0]["est_gain"] is not None and "只有 16 天" in a[0]["est_basis"] and "0.53 個月" in a[0]["est_basis"], a[:1]
    assert "計算失敗" not in log and "Traceback" not in log
elif case == "bad_numbers":   # 會當分母或天數的設定值不能是 0 或負數：設定檔檢查直接擋下並說出位置
    cfg = demo_data.demo_config()
    cfg["periods"].update(query_months=0, min_compare_days=0, lag_days=-1)
    cfg["actions"]["effort_weight"]["中"] = 0
    cfg["sites"][0]["gbp_options"]["settle_days"] = -2
    cfg["sites"][0]["ga4_gaps"] = [{"start": "2026-11-30", "end": "2026-11-01", "note": "selftest"}]
    probs = build_data.check_config(cfg, allow_placeholders=True)
    for need in ("periods.query_months", "periods.min_compare_days", "periods.lag_days", "actions.effort_weight.中",
                 "gbp_options.settle_days", "ga4_gaps[0]"):
        assert any(need in p for p in probs), (need, probs)
elif case == "decline_verify": # 推定需求變少前要先查證：曝光被別頁接走＝轉移（不會先不動）；自家合計曝光也減少＝推定可能是需求變少（排「低」、不自動先不動）；證據不足＝原因待查
    import datetime as dt
    w = demo_data.World()
    B = demo_data.ORIGIN["blog"]
    def add_rows(url, q, start, end, impr, clicks, pos=3.0, anon=False):
        d0 = dt.date.fromisoformat(start)
        while d0 <= dt.date.fromisoformat(end):
            w.gsc["blog"].append((d0.isoformat(), q, B + url, "twn", False, clicks, impr, pos, anon))
            d0 += dt.timedelta(days=1)
    # A：同一查詢每天 90 次曝光，11 月起改由新頁接手；舊頁剩下的查詢排名仍是第 3 名，日均點擊 10 → 1
    add_rows("/st-old-page/", "selftest 作息表", "2026-10-01", "2026-10-31", 90, 9)
    add_rows("/st-new-page/", "selftest 作息表", "2026-11-01", "2026-11-30", 90, 9)
    add_rows("/st-old-page/", "selftest 作息表 範本", "2026-10-01", "2026-11-30", 10, 1)
    # B：查詢在所有網址合計的曝光真的變少（沒有別頁接手）
    add_rows("/st-demand/", "selftest 季節查詢", "2026-10-01", "2026-10-31", 90, 9)
    add_rows("/st-demand/", "selftest 季節查詢", "2026-11-01", "2026-11-30", 20, 1)
    add_rows("/st-demand/", "selftest 季節查詢 其他", "2026-10-01", "2026-11-30", 10, 1)
    # C：減少的曝光都在 Google 沒列出的查詢（隱私保護）：證據不足
    add_rows("/st-anon/", "（selftest 隱私查詢）", "2026-10-01", "2026-10-31", 90, 9, anon=True)
    add_rows("/st-anon/", "（selftest 隱私查詢）", "2026-11-01", "2026-11-30", 20, 1, anon=True)
    add_rows("/st-anon/", "selftest 看得到的查詢", "2026-10-01", "2026-11-30", 10, 1)
    w.gsc["blog"].sort(key=lambda r: r[0])
    w.gsc_dates = {k: [r[0] for r in v] for k, v in w.gsc.items()}
    cfg = demo_data.demo_config()
    cfg["sites"][1]["page_notes"]["/st-old-page/"] = {"status": "觀察中", "note": "selftest"}   # 轉移要先查：既有備註也不能排到先不動
    T, log, term, _ = build(cfg, world=w)
    dec = {r["page"]: r for r in T["alert_decline"]["rows"] if r["site"] == "blog"}
    assert dec["/st-old-page/"]["cause"] == build_data.TRANSFER_CAUSE, dec.get("/st-old-page/")
    assert "blog.example.com/st-new-page/" in dec["/st-old-page/"]["cause_evidence"], dec["/st-old-page/"]
    assert dec["/st-demand/"]["cause"] == build_data.DEMAND_CAUSE, dec.get("/st-demand/")
    assert dec["/st-anon/"]["cause"] == build_data.UNSURE_CAUSE and "沒有列出的查詢" in dec["/st-anon/"]["cause_evidence"], dec.get("/st-anon/")
    act = {r["page"]: r for r in T["actions"]["rows"] if r["site"] == "blog" and r["type"] == "止跌"}
    a = act.get("blog.example.com/st-old-page/") or act["/st-old-page/"]
    assert a["priority"] != "先不動" and "blog.example.com/st-new-page/" in a["problem"] and "轉址" in a["steps"], a
    d_ = act.get("blog.example.com/st-demand/") or act.get("/st-demand/")
    assert d_ and d_["priority"] == "低" and "Google 搜尋趨勢" in d_["steps"], d_   # 推定不自動先不動，要人工查搜尋趨勢
    u_ = act.get("blog.example.com/st-anon/") or act.get("/st-anon/")
    assert u_ and "原因待查" in u_["evidence"] and u_["priority"] != "先不動" and build_data.DEMAND_CAUSE not in u_["evidence"], u_
    mv = {r["page"]: r["cause"] for r in T["movers"]["rows"] if r["site"] == "blog" and r["direction"] == "down"}
    assert mv.get("/st-old-page/") in (None, build_data.TRANSFER_CAUSE), mv
    assert not any(c_ in (build_data.DEMAND_CAUSE, build_data.MOVER_DEMAND_DOWN) and p_ in ("/st-old-page/", "/st-anon/") for p_, c_ in mv.items()), mv
elif case == "conv_midmonth": # 10/17 才開始記錄轉換：轉換點擊率的分母只算量得到的日子，不會報出假的成長
    w = demo_data.World()
    keep = []
    for r in w.events["clinic"]:
        if r["linkDomain"] in ("line.me", "lin.ee") and r["d"] >= "20261017":
            keep.append(dict(r, eventName="booking"))
    w.events["clinic"] = sorted(w.events["clinic"] + keep, key=lambda r: r["d"])
    w.ev_dates = {k: [r["d"] for r in v] for k, v in w.events.items()}
    cfg = demo_data.demo_config()
    cfg["conversion"]["ga4_event_name"] = "booking"
    cfg["sites"][1]["sister_link"]["ga4_event_name"] = "click"
    T, log, term, _ = build(cfg, world=w)
    def sess(a, b):
        return sum(r["sessions"] for r in w.sess["clinic"] if a <= r["d"] <= b and r["hostName"] == demo_data.HOST["clinic"])
    lp = sum(1 for r in keep if r["d"] <= "20261031")
    lc = sum(1 for r in keep if "20261101" <= r["d"] <= "20261130")
    H = next(r for r in T["health"]["rows"] if r["site"] == "clinic" and r["id"] == "line_rate")
    want_p = round(lp / sess("20261017", "20261031") * 100, 2)
    want_c = round(lc / sess("20261101", "20261130") * 100, 2)
    assert H["prev"] == want_p and H["cur"] == want_c, (H["prev"], want_p, H["cur"], want_c)
    assert H["prev"] != round(lp / sess("20261001", "20261031") * 100, 2)   # 不是除以整月工作階段
    assert kpi(T, "clinic", "line")["prev"] == lp
elif case == "cannibal_owner": # 雙站示範設定原封不動：官網的行動清單不會出現改寫、轉址部落格頁面的待辦；交給部落格並套用它自己的備註
    T, log, term, _ = build()
    for r in T["actions"]["rows"]:
        if r["site"] == "clinic":
            assert "blog.example.com" not in (r["page"] or "") and not (r["type"] == "整理互搶" and "blog.example.com" in r["steps"]), r
    ca = [r for r in T["alert_cannibal"]["rows"] if r["site"] == "clinic" and r["kind"] == "別站內部"]
    assert ca and all("blog.example.com" in r["best_url"] for r in ca), T["alert_cannibal"]["rows"]
    bl = [r for r in T["actions"]["rows"] if r["site"] == "blog" and r["type"] == "整理互搶"]
    assert bl and any(r["page"].startswith("blog.example.com/") for r in bl), bl
    notes = demo_data.demo_config()["sites"][1]["page_notes"]
    held = [r for r in bl if r["priority"] == "先不動"]
    assert all(any(p_ in r["steps"] for p_ in notes) for r in held), held   # 先不動的理由來自部落格自己的頁面備註
elif case == "ga4_full_gap":  # GA4 整月停測：總覽、KPI、月趨勢、各表的數量一律「無法量測」（None），不是 0
    w = demo_data.World()
    for k in ("sess", "events"):
        getattr(w, k)["clinic"] = [r for r in getattr(w, k)["clinic"] if not ("20261101" <= r["d"] <= "20261130")]
    w.sess_dates = {k: [r["d"] for r in v] for k, v in w.sess.items()}
    w.ev_dates = {k: [r["d"] for r in v] for k, v in w.events.items()}
    cfg = demo_data.demo_config()
    cfg["sites"][0]["ga4_gaps"] = cfg["sites"][0]["ga4_gaps"] + [{"start": "2026-11-01", "end": "2026-11-30", "note": "selftest"}]
    T, log, term, _ = build(cfg, world=w)
    ov = next(r for r in T["overview"]["rows"] if r["site"] == "clinic")
    assert ov["ai_sessions"] is None and ov["line"] is None, ov
    for id_ in ("ai_sessions", "line"):
        assert kpi(T, "clinic", id_)["cur"] is None, kpi(T, "clinic", id_)
    assert lm(T, "clinic")["ai_sessions"] is None and lm(T, "clinic")["line_clicks"] is None, lm(T, "clinic")
    gm = next(r for r in T["ga_monthly"]["rows"] if r["site"] == "clinic" and r["month"] == "2026-11")
    assert gm["sessions"] is None and gm["ga_days"] == 0, gm
    lmn = next(r for r in T["line_monthly"]["rows"] if r["site"] == "clinic" and r["month"] == "2026-11")
    assert lmn["line_clicks"] is None and lmn["daily"] is None, lmn
    assert all(r["sessions_cur"] is None for r in T["ga_channels"]["rows"] if r["site"] == "clinic")
    assert all(r["sessions"] is None for r in T["topics"]["rows"] if r["site"] == "clinic")
    H = {r["id"]: r for r in T["health"]["rows"] if r["site"] == "clinic"}
    assert H["sessions"]["cur"] is None and H["line"]["cur"] is None and H["line_rate"]["cur"] is None, H["line"]
    assert kpi(T, "blog", "line")["cur"] is not None   # 另一站照常
elif case == "render_stale":  # render 不帶 --data：最新資料檔不是上個月的就印一行提醒（只有月份、沒有數字），不會失敗
    import datetime as dt, glob, shutil, render
    src = glob.glob(os.path.join(tmp, "demo", "dashboard_data_*.json"))[0]
    proj = os.path.join(tmp, case)
    os.makedirs(os.path.join(proj, "out"), exist_ok=True)
    old = os.path.join(proj, "out", "dashboard_data_2020-01-31_run2020-02-04.json")
    shutil.copy(src, old)
    assert render.stale_note(old, dt.date(2020, 2, 4)) is None
    note = render.stale_note(old, dt.date(2020, 4, 3))
    assert note and "2020-01" in note and "2020-03" in note and not re.search(r"\d{3,}(?!-)", note.replace("2020-01", "").replace("2020-03", "")), note
    render.OUT = os.path.join(proj, "out")
    err = io.StringIO()
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
        rc = render.main([])
    assert rc == 0 and "提醒：out/ 裡最新的資料檔是 2020-01 的" in err.getvalue(), (rc, err.getvalue())
    assert os.path.exists(os.path.join(proj, "out", "dashboard.html"))
    err = io.StringIO()
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
        rc = render.main(["--data", old, "--out", os.path.join(proj, "x.html")])
    assert rc == 0 and "提醒" not in err.getvalue()   # 自己指定 --data 時不提醒
else:
    raise SystemExit("不認得的情況：" + case)
CASES
check "小網站：Google 不回傳品牌分類時建置照常完成，品牌拆分留空" "$PY" "$TMP/cases.py" brand_zero "$TMP"
check "主要轉換事件還沒發生過：顯示無法量測（不是 0），逐頁也不產生「沒人點」的導流建議" "$PY" "$TMP/cases.py" conv_never "$TMP"
check "品牌分類只涵蓋半個月：那個月的品牌拆分留空，不會把剩下的點擊算成品牌" "$PY" "$TMP/cases.py" brand_half "$TMP"
check "某站不匯入 AI 報表（沒填、空字串、null）：直接略過，不拿別站的檔，其他站照常" "$PY" "$TMP/cases.py" ai_prefix "$TMP"
check "商家檔案：已發布的日子沒有 value 算 0；還沒發布完整的最近幾天不算" "$PY" "$TMP/cases.py" gbp_zero "$TMP"
check "GA4 不同維度估算差異：只警告（終端機不印數字），月報照常產出" "$PY" "$TMP/cases.py" ga4_estimate "$TMP"
check "新建的 Search Console 資源：日均除以有資料的天數；前一個月太短就不做月對月比較" "$PY" "$TMP/cases.py" new_resource "$TMP"
check "Windows：--check 把權限標成「未驗證」、不算通過，並列出 icacls 步驟" "$PY" "$TMP/cases.py" windows_check "$TMP"
check "驗收模式的 GA4 只算本站主機（同一個資源裡的別站流量不算）" "$PY" "$TMP/cases.py" check_host "$TMP"
check "query_months 改成 6：每月效益與期間說明都照 6 個月算" "$PY" "$TMP/cases.py" query_months "$TMP"
check "分站：共用或涵蓋另一站的 Search Console 資源會被擋下；分站數字只算自己那一站" "$PY" "$TMP/cases.py" split_sites "$TMP"
check "頁面曝光歸零：判「原因待查」、要先查索引與網址異動，不會「先不動」" "$PY" "$TMP/cases.py" zero_impr "$TMP"
check "GA4 已知停測（11/8～11/30）：從可觀測天數扣掉，只剩 7 天就灰燈、不出下滑建議" "$PY" "$TMP/cases.py" ga4_gap "$TMP"
check "全站轉換率用按站計算的工作階段（和健檢同一個數），不被各頁加總的重複計算拉低" "$PY" "$TMP/cases.py" site_rate "$TMP"
check "驗收模式：匯出檔期間和驗收期間不同時逐頁 AI「無法核對」、不顯示通過；相同才算逐頁" "$PY" "$TMP/cases.py" check_period "$TMP"
check "只有一天的 AI 匯出檔：不會除以 0，九張分析表照常產出，效益照實際天數換算並註明；16 天的短匯出檔同樣照實際天數換算" "$PY" "$TMP/cases.py" ai_single_day "$TMP"
check "設定檔裡會當分母或天數的值是 0 或負數：設定檔檢查擋下並說出位置" "$PY" "$TMP/cases.py" bad_numbers "$TMP"
check "點擊衰退先查證：曝光被別頁接走判「轉到其他網址」（不先不動）；自家合計曝光也少才推定可能是需求變少（排低、不先不動）；證據不足判原因待查" "$PY" "$TMP/cases.py" decline_verify "$TMP"
check "月中才開始記錄轉換：轉換點擊率的分母只算量得到的日子，不會報出假的成長" "$PY" "$TMP/cases.py" conv_midmonth "$TMP"
check "雙站示範設定：官網的行動清單沒有改寫、轉址部落格頁面的待辦；交給部落格並套用它自己的備註" "$PY" "$TMP/cases.py" cannibal_owner "$TMP"
check "GA4 整月停測：總覽、KPI、月趨勢、各表的數量都顯示無法量測（不是 0）" "$PY" "$TMP/cases.py" ga4_full_gap "$TMP"
check "render 不帶 --data：最新資料檔不是上個月的就提醒（不含數字、不失敗）" "$PY" "$TMP/cases.py" render_stale "$TMP"
check "README 與 AGENTS 的建置、每月更新都寫成 build_data.py && render.py；抓數失敗時 build_data.py 回傳非 0" "$PY" -c '
import contextlib, io, re, build_data
chain = "python3 build_data.py && python3 render.py"
rd = open("README.md", encoding="utf-8").read()
ag = open("AGENTS.md", encoding="utf-8").read()
for sec in ("### 4. 抓數與產生儀表板", "## 每月更新"):
    body = rd.split(sec, 1)[1].split("\n## ", 1)[0]
    assert chain in body, sec
    assert not re.search(r"^\s*(\d+\.\s*)?`?python3 render\.py`?\s*$", body, re.M), sec
for sec in ("## 階段 7", "## 階段 9"):
    assert chain in ag.split(sec, 1)[1].split("\n## ", 1)[0], sec
with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
    rc = build_data.main(["--config", "沒有這個設定檔.json"])
assert rc not in (0, None), rc'

check "示範輸出保留既有資料與同名檔" "$PY" -m unittest -q test_dashboard.DashboardTests.test_demo_preserves_existing_files
check "逐頁轉換率與效益只算可量測的日期" "$PY" -m unittest -q test_dashboard.DashboardTests.test_page_conversion_window
check "省略歷史起點仍產生兩個月的 GA4 健檢" "$PY" -m unittest -q test_dashboard.DashboardTests.test_optional_history_start
check "損壞的 AI 匯出檔不影響其他來源與可讀檔案" "$PY" -m unittest -q test_dashboard.DashboardTests.test_malformed_ai_workbook
check "商家訊息按鈕點擊區分缺值與零次" "$PY" -m unittest -q test_dashboard.DashboardTests.test_messaging_clicks
check "授權檢查要求 GSC 和 GA4 權限" "$PY" -m unittest -q test_dashboard.DashboardTests.test_required_scopes
check "短期授權在有效期內重用、接近到期時更新" "$PY" -m unittest -q test_dashboard.DashboardTests.test_token_renewal
check "無效驗收站台回報失敗並列出選項" "$PY" -m unittest -q test_dashboard.DashboardTests.test_unknown_site
check "點擊衰退只能推定「可能是需求變少」：排「低」不自動先不動，做法要人工查 Google 搜尋趨勢" "$PY" -m unittest -q test_dashboard.DashboardTests.test_demand_decline_is_presumed
check "生成式 AI 匯出檔要核對報表種類：檔名沒有 Generative-AI 的一般搜尋成效報表略過並警告" "$PY" -m unittest -q test_dashboard.DashboardTests.test_ai_export_skips_search_report
check "停止時終端機預設不印網址、資源編號與 Google 回應內文（細節寫進 out/ 的錯誤紀錄；--verbose 才印）" "$PY" -m unittest -q test_dashboard.DashboardTests.test_error_output_hides_resource_ids
check "「曝光轉到其他網址」要能說明整頁流失的一定比例；接手太少改判原因待查、不覆蓋「觀察中」" "$PY" -m unittest -q test_dashboard.DashboardTests.test_transfer_must_explain_page_drop
check "生成式 AI 網頁工作表達 1,000 列上限：表外的頁 AI 數字是無法核對（不是 0）；999 列時表外仍是 0" "$PY" -m unittest -q test_dashboard.DashboardTests.test_ai_export_page_cap
check "--asof 的測試輸出放 out/asof-<日期>/，render 預設選正常產生的月報" "$PY" -m unittest -q test_dashboard.DashboardTests.test_asof_output_not_picked_by_render
check "驗收模式：必要檢查不通過回傳結束碼 1，通過回傳 0" "$PY" -m unittest -q test_dashboard.DashboardTests.test_check_exit_code
check "月中斷資料：可觀測天數只算實際有資料的日子，少於 min_compare_days 就不做月對月比較、不亮紅燈並寫明資料不完整" "$PY" -m unittest -q test_dashboard.DashboardTests.test_partial_month_skips_compare
check "小網站月中零流量的日子仍算量得到的天數，照常比較" "$PY" -m unittest -q test_dashboard.DashboardTests.test_zero_traffic_days_inside_month_still_count
check "生成式 AI 匯出檔只收「搜尋」的報表：Discover 的生成式 AI 報表略過並警告、不被選為逐頁表" "$PY" -m unittest -q test_dashboard.DashboardTests.test_ai_export_skips_discover_report
check "驗收模式：有提供生成式 AI 匯出檔但讀不了算不通過（結束碼 1）；沒有提供仍是略過" "$PY" -m unittest -q test_dashboard.DashboardTests.test_check_unreadable_ai_export
check "姊妹站年比要去年同月整月都在量測；不滿整月不做年比、不觸發季節性降燈" "$PY" -m unittest -q test_dashboard.DashboardTests.test_sister_yoy_needs_full_month
check "逐頁搜尋曝光缺資料時 AI 佔比是無法核對：不判 AI 很少帶到、不出改寫行動卡、頁面沒有 None%" "$PY" -m unittest -q test_dashboard.DashboardTests.test_ai_share_needs_page_denominator
check "GA4 停測日和最後有資料的日子不相連（只回傳到 8 日、停測列 30 日）：不延伸範圍，可觀測 8 天、灰燈、不比較；相連的停測照舊延伸" "$PY" -m unittest -q test_dashboard.DashboardTests.test_ga4_gap_after_missing_tail_not_observable
check "Windows 收緊權限步驟：資料夾與憑證檔各自移除繼承、只授權自己、移除 Users 等多餘授權，並分別驗證" "$PY" -m unittest -q test_dashboard.DashboardTests.test_windows_acl_steps_cover_folder_and_file
check "逐頁結果漏列、同月查詢×頁面仍有曝光：判逐頁資料漏列（不急、不估、照常先不動）；兩邊都沒曝光才是曝光歸零" "$PY" -m unittest -q test_dashboard.DashboardTests.test_page_listing_gap_is_not_zero_impressions
check "逐頁 AI 匯出檔期間大半不在本期查詢期間裡（例如半年前的檔）：不用來判斷本期改寫原因與 AI 建議，AI 分頁照列並註明；重疊足夠照舊" "$PY" -m unittest -q test_dashboard.DashboardTests.test_ai_export_without_overlap_not_used_for_current_period
check "姊妹站導流日均除以姊妹站自己的可觀測天數：只回傳到 8 日就不比較、灰燈；完整月份照常" "$PY" -m unittest -q test_dashboard.DashboardTests.test_sister_sessions_use_sister_observed_days
check "逐頁資料漏列的頁：衰退明細只留提示、跌幅與少掉的點擊留空，不進漲跌排名，點擊變化拆解另列「逐頁資料漏列（無法核對）」不算下跌" "$PY" -m unittest -q test_dashboard.DashboardTests.test_listing_gap_not_ranked_as_decline
check "本期查詢期間內全站 AI 曝光為零：不用跨期逐頁佔比判「AI 摘要已回答」；本期有 AI 曝光照舊，並註明佔比是匯出檔整段期間的數字" "$PY" -m unittest -q test_dashboard.DashboardTests.test_ai_export_zero_ai_in_current_period
check "逐月轉換點擊表和現況指標共用可觀測天數：只回傳 8 天＝8 天並註明不完整；整月沒資料＝無法量測（不是 0）" "$PY" -m unittest -q test_dashboard.DashboardTests.test_line_monthly_uses_observed_days
check "重新授權漏勾這次要求的權限：不寫檔、舊憑證原封不動、回傳 2；全部勾選才寫入" "$PY" -m unittest -q test_dashboard.DashboardTests.test_reauth_missing_scope_keeps_old_credentials
check "多站驗收中途停止（第二站 HTTP 403）：兩站對帳檔與整體紀錄都維持上一次完整的版本，不留暫存" "$PY" -m unittest -q test_dashboard.DashboardTests.test_check_multi_site_stop_keeps_previous_files

echo "== 5. repo 掃描（不該出現的東西）"
# 在 git 工作樹裡（你自己的工作副本）：只看「會被 commit 的檔」＝已追蹤＋沒被 .gitignore 擋住的新檔；
#   config.json、out/、ai_exports/*.xlsx 存在沒關係，但不得被追蹤，而且必須被 .gitignore 擋住。
# 不在 git 工作樹裡（例如剛下載的壓縮檔）：這些檔一律不該存在。
# 本檔自己含樣式字串，不掃。
IN_GIT=0
if command -v git >/dev/null 2>&1 && git rev-parse --is-inside-work-tree >/dev/null 2>&1; then IN_GIT=1; fi
FILES="$TMP/files.txt"
if [ "$IN_GIT" -eq 1 ]; then
  echo "      （在 git 工作樹裡：只看會被 commit 的檔）"
  { git -c core.quotePath=false ls-files -z -- . ; git -c core.quotePath=false ls-files -z --others --exclude-standard -- . ; } \
    | tr '\0' '\n' | sed 's#^#./#' | grep -v -E '(^|/)selftest\.sh$|(^|/)\.DS_Store$' \
    | while IFS= read -r f; do [ -f "$f" ] && printf '%s\n' "$f"; done | sort -u > "$FILES"
else
  echo "      （不在 git 工作樹裡：專案資料夾內的檔全部檢查）"
  find . -type f ! -path './out/*' ! -path './.git/*' ! -path '*/__pycache__/*' ! -name '*.xlsx' ! -name 'selftest.sh' ! -name '.DS_Store' > "$FILES"
fi
scan() {  # $1=說明 $2=正規表示式（grep -E）
  local hits
  hits="$(tr '\n' '\0' < "$FILES" | xargs -0 grep -I -n -E -- "$2" 2>/dev/null | cut -d: -f1,2 | head -n 20)"
  if [ -z "$hits" ]; then ok "掃描：$1"; else ng "掃描：$1"; echo "$hits" | sed 's/^/      /'; fi
}
scan "Google access token（ya29.）" 'ya29\.[A-Za-z0-9_-]{10,}'
scan "Google refresh token（1//0…）" '1//0[A-Za-z0-9_-]{10,}'
scan "OAuth client secret（GOCSPX-）" 'GOCSPX-[A-Za-z0-9_-]{8,}'
scan "Google API key（AIza…）" 'AIza[0-9A-Za-z_-]{30,}'
scan "私鑰區塊" 'BEGIN [A-Z ]*PRIVATE KEY'
scan "其他常見金鑰（sk-、ghp_、AKIA）" 'sk-[A-Za-z0-9]{20,}|ghp_[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16}'
scan "JSON 裡有值的憑證欄位" '"(refresh_token|client_secret|access_token)"[[:space:]]*:[[:space:]]*"[^"]{6,}"'
scan "個人絕對路徑（macOS 與 Linux 的家目錄）" '/U[s]ers/|/home/[a-z]'
scan "寫入端點關鍵字" 'localPosts|/reply|wp-json|wp/v2|indexnow|urlInspection|updateMask|method="(PUT|PATCH|DELETE)"|"(PUT|PATCH|DELETE)",'
DATA_CHECK='
import os, sys
allowed = {"./config.example.json", "./page/index.html", "./docs/index.html"}  # docs/index.html＝GitHub Pages 說明頁，不是資料
ext = (".json", ".xlsx", ".xls", ".csv", ".html", ".htm", ".sqlite", ".db", ".parquet")
files = [l.strip().replace("\\", "/") for l in open(sys.argv[1], encoding="utf-8") if l.strip()]
if sys.argv[2] == "0":   # 不在 git 工作樹裡：連 .xlsx 也要看（清單沒列，另外找）
    for dp, dn, fn in os.walk("."):
        dn[:] = [d for d in dn if d not in (".git", "out", "__pycache__")]
        files += [os.path.join(dp, f).replace("\\", "/") for f in fn if f.lower().endswith((".xlsx", ".xls"))]
bad = sorted({p for p in files if p not in allowed and p.lower().endswith(ext)})
assert not bad, bad'
SECRET_CHECK='
import fnmatch, os, sys
pats = ["./config.json", "./client_secret*.json", "./credentials*.json", "./token*.json", "./ai_exports/*.xlsx",
        "./ai_exports/*.csv", "./out/*", "./.env", "./.env.*"]
files = [l.strip().replace("\\", "/") for l in open(sys.argv[1], encoding="utf-8") if l.strip()]
if sys.argv[2] == "0":   # 不在 git 工作樹裡：這些檔一律不該存在（Windows 的 glob 會回傳反斜線，統一成 /）
    import glob
    files = [p.replace("\\", "/") for p in ["./config.json", "./.env"] + glob.glob("./client_secret*.json")
             + glob.glob("./credentials*.json") + glob.glob("./token*.json") + glob.glob("./ai_exports/*.xlsx")
             + glob.glob("./ai_exports/*.csv") if os.path.exists(p)]
bad = sorted(p for p in files if any(fnmatch.fnmatch(p, x) for x in pats))
assert not bad, ("這些檔不該被 commit（git 工作樹裡：不得被追蹤、要被 .gitignore 擋住）" if sys.argv[2] == "1" else
                 "這些檔不該出現在要發佈的資料夾（這個資料夾不是 git 工作樹，所以一律檢查；用 git clone 的工作副本只會檢查有沒有被追蹤）") + "：" + str(bad)'
if [ "$IN_GIT" -eq 1 ]; then
  check "config.json、憑證、匯出檔、out/ 都沒有被 git 追蹤或待加入" "$PY" -c "$SECRET_CHECK" "$FILES" 1
  ignored_ok() {
    local p
    for p in config.json out/dashboard.html out/demo/x.json ai_exports/x.xlsx client_secret_x.json credentials.json token.json .env; do
      git check-ignore -q -- "$p" || { echo "沒有被 .gitignore 擋住（或已被追蹤）：$p"; return 1; }
    done
  }
  check "這些檔確實被 .gitignore 擋住（git check-ignore）" ignored_ok
  check "會被 commit 的檔裡沒有資料檔（資料 JSON、xlsx、csv、產出的 HTML）" "$PY" -c "$DATA_CHECK" "$FILES" 1
else
  check "沒有 config.json、憑證或 xlsx 被放進專案" "$PY" -c "$SECRET_CHECK" "$FILES" 0
  check "repo 裡沒有資料檔（資料 JSON、xlsx、csv、產出的 HTML；out/ 以外）" "$PY" -c "$DATA_CHECK" "$FILES" 0
fi
check ".gitignore 擋住 out/、config.json、ai_exports/*.xlsx 與憑證檔" "$PY" -c '
lines = [l.strip() for l in open(".gitignore", encoding="utf-8")]
for need in ("out/", "config.json", "ai_exports/*.xlsx", "client_secret*.json", "credentials*.json", "token*.json", ".env"):
    assert need in lines, need'

echo "selftest：通過 $PASS 項，失敗 $FAIL 項"
[ "$FAIL" -eq 0 ]
