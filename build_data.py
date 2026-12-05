#!/usr/bin/env python3
"""搜尋成效儀表板：抓數腳本（全程唯讀，config 裡的每一站一起跑）。

用法（在專案資料夾裡跑）：
    python3 build_data.py                                # 一般更新：上個月＝最近一個已結束的日曆月
    python3 build_data.py --asof 2026-12-04              # 假裝今天是某一天（測試用）
    python3 build_data.py --start 2026-08-01 --end 2026-10-31   # 驗收模式：只算這段期間的對照數字，不產儀表板資料檔
    python3 build_data.py --config 別的設定檔.json --out-dir 別的輸出資料夾 --ai-exports 別的匯出檔資料夾

讀：Search Console、GA4、ai_exports/ 裡所有「生成式 AI 成效報表」xlsx（每日數列接起來、逐頁用期間最接近
    最近三個完整月的一份；只用 zipfile＋xml 解析）、Google 商家檔案（只有 gbp: true 的站；只讀每日成效、
    發現關鍵字、評論彙總，評論只存數字，不存評論者與內文）。
    另外會讀一次 Search Console API 的公開規格文件（不帶任何憑證），偵測 Google 有沒有開放新的資料類型。
寫：out/dashboard_data_<上個月最後一天>_run<執行日>.json、out/run_log_同名.txt（out/ 在 .gitignore 裡）。
所有 Google API 呼叫都經過 csd_api.py（只有讀取端點的白名單）；憑證由 csd_api 從本機讀，本腳本不碰、不印。
"""
import argparse
import datetime
import glob
import json
import math
import os
import re
import shutil
import sys
import tempfile
import urllib.parse
import urllib.request
import zipfile
import xml.etree.ElementTree as ET
from collections import defaultdict
from types import SimpleNamespace

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import csd_api  # noqa: E402

# 所有 Google API 呼叫都經過 API 這個物件（預設＝csd_api，只有讀取端點）；demo_data.py 會換成離線假資料
API = csd_api
GA4_AI_SOURCE_REGEX = csd_api.GA4_AI_SOURCE_REGEX
# 頁面與建議文字的稱呼：customer＝對象、business＝自己、decision_*／timing＝建議文字裡的「下一步判斷」說法（店家可改）
DEFAULT_LABELS = {"customer": "病人", "business": "診所", "decision_hint": "就醫判斷資訊",
                  "decision_example": "什麼情況該看醫師", "timing_hint": "就醫時機"}
DEFAULT_CONVERSION = {
    "name": "LINE",
    "label": "LINE 點擊",
    "description": "導向診所官方 LINE 的點擊",
    "ga4_event_name": "click",
    "link_domain_regex": "line\\.me|lin\\.ee",
    "exclude_link_url_contains": "",
}

GSC_PAGE = 25000
VERBOSE = False   # main() 的 --verbose：詳細紀錄（含數字）也印在終端機；預設只寫進 out/run_log_*.txt
GA4_LIMIT = 100000


class StopError(Exception):
    """資料對不上或 API 出錯：停下來回報，不繞路。訊息本身會印在終端機，不可放網址或資源編號；那些放 detail（只進紀錄檔）。"""

    def __init__(self, message, detail=""):
        super().__init__(message)
        self.detail = detail


def scrub(text):
    return csd_api.scrub(text)


def err_summary(e):
    """終端機預設可以印的一行：ApiError／StopError 的訊息本身（服務、HTTP 狀態碼、處理建議；不含網址、編號、Google 回應內文）。
    其他例外的訊息可能帶出網址或編號，只印種類，細節寫進紀錄檔。"""
    if isinstance(e, (csd_api.ApiError, StopError)):
        return scrub(str(e))
    return f"{type(e).__name__}（程式或資料異常；錯誤訊息可能含網址或編號，只寫進紀錄檔）"


def err_detail(e):
    """寫進本機紀錄檔（或 --verbose 印出）的完整細節：例外訊息＋detail（請求網址、Google 回應內文），一律先遮蔽憑證。"""
    extra = getattr(e, "detail", "")
    return scrub(f"{type(e).__name__}: {e}" + (f"\n{extra}" if extra else ""))


def sp(s):
    """中英文之間補空白：英數開頭前面加空白、英數結尾後面加空白（例：LINE → 「 LINE 」，LINE 點擊 → 「 LINE 點擊」）。"""
    s = s or ""
    return (" " if s[:1].isascii() and s[:1].isalnum() else "") + s + (" " if s[-1:].isascii() and s[-1:].isalnum() else "")


# ───────────────────────── 小工具 ─────────────────────────

def d(s):
    return datetime.date.fromisoformat(s)


def iso(x):
    return x.isoformat()


def pct(a, b, nd=2):
    return round(a / b * 100, nd) if b else None


def chg(cur, prev, nd=1):
    if prev in (None, 0) or cur is None:
        return None
    return round((cur - prev) / prev * 100, nd)


def r1(x):
    return None if x is None else round(x, 1)


class Ctx:
    def __init__(self, cfg, ai_dir=None, out_dir=None):
        self.cfg = cfg
        self.origin = cfg["site_origin"].rstrip("/")
        self.calls = 0
        self.log = []
        self.warnings = []
        self.ai_dir = ai_dir or os.path.join(HERE, "ai_exports")
        self.out_dir = out_dir or os.path.join(HERE, "out")
        self.conv = dict(DEFAULT_CONVERSION, **(cfg.get("conversion") or {}))
        self.labels = dict(DEFAULT_LABELS, **{k: v for k, v in (cfg.get("labels") or {}).items() if not k.startswith("_")})

    def conv_keep(self, link_url):
        """轉換點擊要排除的連結（設定檔 conversion.exclude_link_url_contains；空字串＝不排除）。"""
        exc = (self.conv.get("exclude_link_url_contains") or "").lower()
        return not (exc and exc in (link_url or "").lower())

    def say(self, *a):
        """詳細紀錄（含數字）：只寫進執行紀錄 out/run_log_*.txt；加 --verbose 才同時印在終端機。"""
        line = " ".join(str(x) for x in a)
        self.log.append(line)
        if VERBOSE:
            print(line, flush=True)

    def progress(self, msg):
        """進度（不含任何數字）：一定印在終端機，也寫進紀錄。"""
        self.log.append(f"== {msg}")
        print(f"[{self.cfg.get('id', '')}] {msg}", flush=True)

    def warn(self, summary, detail=""):
        """警告：終端機只印不含數字的摘要（說明是哪一類問題），細節（含數字）寫進執行紀錄。"""
        self.warnings.append(summary)
        self.log.append("！" + summary + (f"：{detail}" if detail else ""))
        print(f"！[{self.cfg.get('id', '')}] {summary}" + ("" if VERBOSE or not detail else "（細節見執行紀錄）")
              + (f"：{detail}" if VERBOSE and detail else ""), flush=True)


def norm(url):
    """回傳 (主網址, 是否為 # 錨點列)。一律先解碼。"""
    u = urllib.parse.unquote(url)
    return u.split("#")[0], ("#" in u)


def disp(ctx, base):
    """顯示用網址：本站只留路徑；其他子網域留主機＋路徑。"""
    if base.startswith(ctx.origin + "/") or base == ctx.origin:
        return base[len(ctx.origin):] or "/"
    return re.sub(r"^https?://", "", base)


# ───────────────────────── 抓數 ─────────────────────────

def retry5xx(fn):
    """Google 偶發的 HTTP 500／502／503 或逾時：等 20 秒原樣重試一次；其他錯誤（含憑證）一律直接丟出去。"""
    try:
        return fn()
    except Exception as e:
        if not re.search(r"HTTP 50[023]|逾時|timed out", str(e)):
            raise
        import time
        time.sleep(20)
        return fn()


def gsc_all(ctx, site, start, end, dims, filters=None):
    out, start_row = [], 0
    while True:
        ctx.calls += 1
        rows = retry5xx(lambda: API.gsc_query(site, iso(start), iso(end), dims=tuple(dims), filters=filters,
                                              row_limit=GSC_PAGE, start_row=start_row))
        out += rows
        if len(rows) < GSC_PAGE:
            return out
        start_row += GSC_PAGE


def S(field, value, mt="EXACT"):
    return {"filter": {"fieldName": field, "stringFilter": {"matchType": mt, "value": value}}}


def AND(*exprs):
    exprs = [e for e in exprs if e]
    return exprs[0] if len(exprs) == 1 else {"andGroup": {"expressions": exprs}}


def ga4(ctx, prop, start, end, dims, metrics, flt):
    ctx.calls += 1
    rep = retry5xx(lambda: API.ga4_report(prop, iso(start), iso(end), dims=tuple(dims), metrics=tuple(metrics),
                                          dim_filter=flt, limit=GA4_LIMIT))
    rows = API.ga4_rows(rep)
    if len(rows) >= GA4_LIMIT:
        raise StopError(f"GA4 回傳列數達上限 {GA4_LIMIT}，資料可能被截斷。", detail=f"{prop} {dims}")
    return rows


def tw_filter(ctx, *extra):
    c = ctx.cfg
    notcn = [{"notExpression": S("country", x)} for x in c.get("ga4_exclude_countries", [])]
    return AND(S("hostName", c["ga4_host"]), *notcn, *extra)


# ───────────────────────── 生成式 AI 成效報表（xlsx）─────────────────────────

NS = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
      "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships"}


def read_xlsx(path):
    """只用 zipfile＋xml.etree 讀值，不執行檔案裡的任何東西。"""
    with zipfile.ZipFile(path) as z:
        names = set(z.namelist())
        shared = []
        if "xl/sharedStrings.xml" in names:
            for si in ET.fromstring(z.read("xl/sharedStrings.xml")).findall("m:si", NS):
                shared.append("".join(t.text or "" for t in si.iter("{%s}t" % NS["m"])))
        wb = ET.fromstring(z.read("xl/workbook.xml"))
        rels = ET.fromstring(z.read("xl/_rels/workbook.xml.rels"))
        relmap = {r.get("Id"): r.get("Target") for r in rels}
        sheets = {}
        for s in wb.find("m:sheets", NS):
            t = relmap[s.get("{%s}id" % NS["r"])].lstrip("/")
            if not t.startswith("xl/"):
                t = "xl/" + t
            rows = []
            for row in ET.fromstring(z.read(t)).findall(".//m:sheetData/m:row", NS):
                vals = [None, None, None]
                for i, c in enumerate(row.findall("m:c", NS)):
                    # 空白儲存格可以從 XML 省略。依 A／B／C 欄位位置讀，避免曝光移到點擊欄。
                    ref = c.get("r")
                    if ref:
                        col = re.fullmatch(r"([ABC])[0-9]+", ref)
                        if not col:
                            continue
                        i = ord(col[1]) - ord("A")
                    if i >= len(vals):
                        continue
                    v = c.find("m:v", NS)
                    if c.get("t") == "s" and v is not None:
                        vals[i] = shared[int(v.text)]
                    elif c.get("t") == "inlineStr":
                        vals[i] = "".join(t.text or "" for t in c.iter("{%s}t" % NS["m"]))
                    else:
                        vals[i] = v.text if v is not None else ""
                rows.append((int(row.get("r") or len(rows) + 1), vals))
            sheets[s.get("name")] = rows
    return sheets


def read_ai_export(path):
    sheets = read_xlsx(path)
    daily, pages = {}, {}
    page_rows = 0
    for name in ("圖表", "網頁"):
        if name not in sheets:
            raise ValueError(f"找不到「{name}」工作表，請使用繁體中文匯出")
        for row_num, (key, clicks, impressions) in sheets[name][1:]:
            if not any((key, clicks, impressions)):
                continue
            try:
                values = float(clicks), float(impressions)
                if not key or not all(math.isfinite(v) and v >= 0 for v in values):
                    raise ValueError
                if name == "圖表":
                    daily[d(key).isoformat()] = values
                else:
                    base, _ = norm(key)
                    totals = pages.setdefault(base, [0.0, 0.0])
                    totals[0] += values[0]
                    totals[1] += values[1]
                    page_rows += 1
            except (TypeError, ValueError) as e:
                raise ValueError(f"「{name}」第 {row_num} 列缺少欄位或格式錯誤") from e
    if not daily:
        raise ValueError("圖表工作表沒有日期列")
    return daily, pages, page_rows


AI_EXPORT_KIND = "Performance-on-Search-Generative-AI"   # 「搜尋」的生成式 AI 成效報表檔名一定有這段（介面語言是中文也一樣）；
#                                                         一般搜尋成效報表沒有 Generative-AI，Discover 的生成式 AI 報表是 Performance-on-Discover-…
AI_EXPORT_PAGE_CAP = 1000          # Search Console 匯出的「網頁」工作表最多 1,000 列：達到上限時，沒列出的頁不能當成 AI 0 次
AI_PAGE_CAP_NOTE = f"匯出表達 {AI_EXPORT_PAGE_CAP:,} 列上限，未列出的頁無法核對"
# 逐頁 AI 匯出檔的期間和本期查詢期間（最近幾個完整月）重疊的天數，至少要有「匯出檔天數與查詢期間天數較短者」的這個比例，
# 才能拿它判斷本期的改寫原因、加強導流（AI 摘要）與 AI 摘要行動卡；不到就只在 AI 搜尋分頁照列、註明只供參考。
# 用較短者當基準：只匯出最近一個月（整段都在本期裡）照樣可用；期間大半落在本期以外的舊檔（例如半年前的）才不用
AI_PAGE_MIN_OVERLAP = 0.5
AI_PAGE_OVERLAP_NOTE = "逐頁 AI 匯出檔期間大半不在本期查詢期間裡，只供參考，不用來判斷本期"
# 重疊足夠，但匯出檔的每日數列（圖表工作表）在本期查詢期間內全站 AI 曝光合計是 0：逐頁佔比是整段匯出檔的合計，
# 數字其實來自其他月份，同樣不用來判斷本期
AI_PAGE_NO_CUR_NOTE = "本期查詢期間內全站沒有 AI 曝光，逐頁佔比來自其他月份，不用來判斷本期"


def load_ai_export(ctx, ref=None):
    """把 ai_exports/ 所有匯出檔的「圖表」依日期接起來（日期重疊以較新的檔為準）。
    只讀檔名開頭符合 ai_export_prefix、而且檔名有 Performance-on-Search-Generative-AI（不分大小寫）的 xlsx（搜尋的生成式 AI 報表）；
    其他的警告後略過：檔名有 Discover 的是 Discover 的生成式 AI 報表，其餘當成一般搜尋成效報表。
    有符合的檔、但全部讀不了時，ctx.ai_unreadable 設成讀不了的份數（驗收模式要判不通過）；其他情況是 0。
    逐頁表只用一份：給了 ref＝(起, 迄)（最近三個完整月）就選期間和它最接近的那一份
    （起日差＋迄日差的天數最小；同分取較新），因為逐頁規則的門檻是照三個月定的；沒給 ref 就用最新一份。"""
    prefix = ctx.cfg.get("ai_export_prefix")
    if not isinstance(prefix, str) or not prefix.strip():
        # 沒填、空字串或 null：這一站不匯入生成式 AI 報表（不會拿到別站的檔案），其他站照常
        ctx.ai_off = True
        ctx.say("這一站沒有設定 ai_export_prefix：不匯入生成式 AI 成效報表")
        return None
    ctx.ai_unreadable = 0
    files = []
    for f in sorted(glob.glob(os.path.join(ctx.ai_dir, "*.xlsx"))):
        name = os.path.basename(f)
        if not name.startswith(prefix):
            continue
        if AI_EXPORT_KIND.lower() not in name.lower():
            # 一般搜尋成效報表、Discover 的生成式 AI 報表也有「圖表」「網頁」工作表，結構一樣，只能靠檔名分辨：
            # 不是「搜尋」的生成式 AI 報表就不讀（Discover 的數字不能算進搜尋的 AI 佔比）
            if "discover" in name.lower():
                ctx.warn("這是 Discover 的生成式 AI 報表，不是搜尋的，已略過（只讀檔名有 " + AI_EXPORT_KIND + " 的檔）", name)
            else:
                ctx.warn("這個檔看起來是一般搜尋成效報表，不是生成式 AI 成效報表（檔名沒有 " + AI_EXPORT_KIND + "），已略過",
                         name)
            continue
        files.append(f)
    if not files:
        ctx.warn("ai_exports/ 沒有這一站的生成式 AI 匯出檔，AI 搜尋那幾張表會留空")
        return None
    loaded = []
    for f in files:
        try:
            daily, pages, page_rows = read_ai_export(f)
            modified = os.path.getmtime(f)
        except Exception as e:  # 檔案壞掉就跳過，但記下來
            ctx.warn("有一份生成式 AI 匯出檔讀不了，已略過", os.path.basename(f) + " " + scrub(e))
            continue
        loaded.append(((max(daily), modified), f, daily, pages, page_rows))
    if not loaded:
        ctx.ai_unreadable = len(files)   # 有提供符合的檔，但一份都讀不了（不是「沒有提供」）
        return None
    loaded.sort(key=lambda x: x[0])          # 舊 → 新；後面的覆蓋前面的
    stitched, files_info = {}, []
    for _, f, daily, _, _ in loaded:
        stitched.update(daily)
        files_info.append({"file": os.path.basename(f), "start": min(daily), "end": max(daily), "days": len(daily)})
    pick = loaded[-1]
    if ref:
        best = None
        for x in loaded:   # 舊 → 新，同分時後面（較新）的覆蓋
            score = abs((d(min(x[2])) - ref[0]).days) + abs((d(max(x[2])) - ref[1]).days)
            if best is None or score <= best[0]:
                best = (score, x)
        pick = best[1]
    latest = loaded[-1]
    _, f, daily, pages, page_rows = pick
    for x in files_info:
        ctx.say(f"AI 匯出檔：{x['file']}，期間 {x['start']}～{x['end']}（{x['days']} 天）")
    how = "期間最接近最近三個完整月的一份" if ref else "最新一份"
    capped = page_rows >= AI_EXPORT_PAGE_CAP
    ctx.say(f"AI 每日數列接起來：{min(stitched)}～{max(stitched)}（{len(stitched)} 天）；逐頁用{how} "
            f"{os.path.basename(f)}（{min(daily)}～{max(daily)}），網頁 {len(pages)} 列"
            + (f"（{AI_PAGE_CAP_NOTE}）" if capped else ""))
    ctx.ai_page_file = (os.path.basename(f), min(daily), max(daily))
    ctx.ai_daily_files = {x["file"]: (x["start"], x["end"]) for x in files_info}
    return {"file": os.path.basename(f), "start": min(daily), "end": max(daily), "days": len(daily),
            "latest_file": os.path.basename(latest[1]), "latest_end": max(latest[2]), "page_pick": how,
            "daily": stitched, "series_start": min(stitched), "series_end": max(stitched),
            "pages": pages, "page_rows": page_rows, "page_capped": capped, "files": files_info}


# ───────────────────────── GSC 整理 ─────────────────────────

def site_totals(date_rows, start, end):
    c = i = pw = 0.0
    for r in date_rows:
        k = r["keys"][0]
        if iso(start) <= k <= iso(end):
            c += r["clicks"]
            i += r["impressions"]
            pw += r["position"] * r["impressions"]
    return {"clicks": int(c), "impr": int(i), "ctr": pct(c, i), "pos": r1(pw / i) if i else None}


def page_table(rows):
    """頁面層級：# 錨點列的曝光排除、點擊併回主網址。"""
    pages = {}
    for r in rows:
        base, anchor = norm(r["keys"][0])
        p = pages.setdefault(base, {"clicks": 0, "impr": 0, "posw": 0.0, "aclicks": 0, "aimpr": 0, "main": False})
        p["clicks"] += r["clicks"]
        if anchor:
            p["aclicks"] += r["clicks"]
            p["aimpr"] += r["impressions"]
        else:
            p["impr"] += r["impressions"]
            p["posw"] += r["position"] * r["impressions"]
            p["main"] = True
    for p in pages.values():
        p["pos"] = p["posw"] / p["impr"] if p["impr"] else None
    return pages


def qp_table(rows):
    """查詢×頁面：錨點列不算曝光，點擊併回同查詢的主網址列。"""
    main, anchor_clicks = {}, defaultdict(int)
    for r in rows:
        q, u = r["keys"]
        base, anchor = norm(u)
        if anchor:
            anchor_clicks[(q, base)] += r["clicks"]
            continue
        a = main.setdefault((q, base), {"q": q, "page": base, "clicks": 0, "impr": 0, "posw": 0.0})
        a["clicks"] += r["clicks"]
        a["impr"] += r["impressions"]
        a["posw"] += r["position"] * r["impressions"]
    for k, n in anchor_clicks.items():
        if k in main:
            main[k]["clicks"] += n
    out = []
    for a in main.values():
        a["pos"] = a["posw"] / a["impr"] if a["impr"] else None
        out.append(a)
    return out


# ───────────────────────── API 開放偵測（公開規格，不帶憑證）─────────────────────────

def api_watch(ctx):
    """讀 Search Console API 的公開規格，看 type／dimensions 有沒有多出新值。抓不到不算錯。"""
    w = ctx.cfg["api_watch"]
    row = {"checked_at": datetime.date.today().isoformat(), "status": "", "revision": "", "new_types": "",
           "new_dimensions": "", "new_values": "", "has_new": "", "message": ""}
    if not w.get("enabled", True):
        row.update(status="沒檢查到", message="設定檔 api_watch.enabled 是 false，這次不檢查")
        return row
    u_ = urllib.parse.urlparse(str(w.get("url", "")))
    if u_.scheme != "https" or not (u_.hostname or "").endswith(".googleapis.com"):
        row.update(status="沒檢查到", message="api_watch.url 只允許 https://…googleapis.com 的公開規格網址，這次不檢查")
        ctx.say("API 開放偵測：這次沒檢查到", row["message"])
        return row
    try:
        req = urllib.request.Request(w["url"], headers={"User-Agent": csd_api.USER_AGENT})
        with urllib.request.urlopen(req, timeout=w["timeout_sec"]) as r:
            spec = json.loads(r.read().decode("utf-8"))
        props = spec["schemas"]["SearchAnalyticsQueryRequest"]["properties"]
        types = props["type"]["enum"]
        dims = props["dimensions"]["items"]["enum"]
        if not isinstance(types, list) or not isinstance(dims, list):
            raise ValueError("規格格式變了")
    except Exception as e:  # 逾時、格式變了：標「這次沒檢查到」，不讓整支腳本失敗
        row.update(status="沒檢查到", message=scrub(f"{type(e).__name__}: {e}")[:200])
        ctx.say("API 開放偵測：這次沒檢查到", row["message"])
        return row
    nt = [t for t in types if t not in w["known_types"]]
    nd = [x for x in dims if x not in w["known_dimensions"]]
    row.update(status="已檢查", revision=str(spec.get("revision", "")), new_types="、".join(nt),
               new_dimensions="、".join(nd), new_values="、".join(nt + nd), has_new="是" if (nt or nd) else "")
    ctx.say(f"API 開放偵測：revision {row['revision']}；新 type {nt or '無'}；新 dimensions {nd or '無'}")
    return row


# ───────────────────────── 驗收模式 ─────────────────────────

def run_check(ctx, start, end, sid, stage_dir=None):
    """驗收一站。stage_dir＝先把對帳檔寫到這個暫存資料夾（多站驗收全部跑完才由 run() 一次搬到 out/）；
    紀錄與終端機照樣寫正式檔名。回傳 (不通過的必要檢查清單, 暫存檔路徑)。"""
    c = ctx.cfg
    site = c["gsc_site"]
    ctx.say(f"== 驗收模式 [{sid}] {start}～{end}（資源 {site}）==")
    ctx.progress(f"驗收模式：{start}～{end}")
    dates = gsc_all(ctx, site, start, end, ["date"])
    tot = site_totals(dates, start, end)
    page_rows = gsc_all(ctx, site, start, end, ["page"])
    pages = page_table(page_rows)
    ai = load_ai_export(ctx, (start, end))   # 逐頁表用期間最接近驗收期間的那一份（和正式模式同一套選檔規則）
    res = {"site": sid, "start": iso(start), "end": iso(end), "gsc_clicks": tot["clicks"], "gsc_impr": tot["impr"],
           "urls_without_anchor": len(pages), "anchor_rows": sum(1 for r in page_rows if "#" in urllib.parse.unquote(r["keys"][0]))}
    sel = {}
    # 逐頁工作表是「整份匯出檔期間」的合計，沒有逐日；只有匯出檔起訖和驗收期間完全相同，逐頁數字才能拿來核對
    page_ok = bool(ai) and (ai["start"], ai["end"]) == (iso(start), iso(end))
    if ai:
        sel = {k: v for k, v in ai["daily"].items() if iso(start) <= k <= iso(end)}
        ac, aimp = sum(x[0] for x in sel.values()), sum(x[1] for x in sel.values())
        # 佔比的分母要和分子同一批日子：匯出檔沒涵蓋整段期間時，Search Console 也只加匯出檔有的那幾天
        g_by = {r["keys"][0]: r for r in dates}
        if all(k in sel for k in g_by) and len(sel) == len(g_by):
            den_c, den_i = tot["clicks"], tot["impr"]
        else:
            both = [k for k in sel if k in g_by]
            den_c = int(sum(g_by[k]["clicks"] for k in both))
            den_i = int(sum(g_by[k]["impressions"] for k in both))
            ac, aimp = sum(sel[k][0] for k in both), sum(sel[k][1] for k in both)
            res["ai_share_basis"] = f"匯出檔和 Search Console 都有資料的 {len(both)} 天（沒涵蓋整段期間）"
        res.update({"ai_file": ai["file"], "ai_period": [ai["start"], ai["end"]], "ai_clicks": int(ac),
                    "ai_impr": int(aimp), "ai_click_share": pct(ac, den_c, 1),
                    "ai_impr_share": pct(aimp, den_i, 1), "ai_ctr": pct(ac, aimp),
                    "rest_ctr": pct(den_c - ac, den_i - aimp), "ai_pages_checkable": page_ok})
        if page_ok:
            if ai["page_capped"]:
                res["ai_pages_capped_note"] = AI_PAGE_CAP_NOTE
            res.update({"ai_pages": ai["page_rows"],
                        "ai_page_sheet_clicks": int(sum(v[0] for v in ai["pages"].values())),
                        "ai_page_sheet_impr": int(sum(v[1] for v in ai["pages"].values()))})
        else:
            res["ai_pages_note"] = (f"逐頁無法核對：逐頁工作表是 {ai['start']}～{ai['end']} 的合計，"
                                    f"和驗收期間 {iso(start)}～{iso(end)} 不同（只保留上面可逐日核對的數字）")
        mon = {}
        for k, v in sel.items():
            m = mon.setdefault(k[:7], [0, 0, 0, 0])
            m[0] += v[0]
            m[1] += v[1]
        for r in dates:
            k = r["keys"][0]
            if k in sel:
                mon[k[:7]][2] += r["clicks"]
                mon[k[:7]][3] += r["impressions"]
        res["ai_monthly_click_share"] = {k: pct(v[0], v[2], 1) for k, v in sorted(mon.items())}
    res["check_pages"] = {}
    for path in c.get("check_pages", []):
        p = pages.get(ctx.origin + path)
        if p:
            row_ = {"clicks_main_row": p["clicks"] - p["aclicks"], "clicks_merged": p["clicks"],
                    "impr": p["impr"], "pos": r1(p["pos"])}
            if page_ok and ctx.origin + path not in ai["pages"] and ai["page_capped"]:
                # 網頁工作表達列數上限：沒列出的頁不知道是 0 還是被截掉，不能記成 0
                row_.update(ai_clicks=None, ai_impr=None, ai_click_share=None, ai="無法核對（" + AI_PAGE_CAP_NOTE + "）")
            elif page_ok:
                aip = ai["pages"].get(ctx.origin + path, [0, 0])
                row_.update(ai_clicks=int(aip[0]), ai_impr=int(aip[1]), ai_click_share=pct(aip[0], p["clicks"], 1))
            elif ai:
                row_["ai"] = "逐頁無法核對"
            res["check_pages"][path] = row_
    prop = c["ga4_property"]
    rx = S("sessionSource", GA4_AI_SOURCE_REGEX, "PARTIAL_REGEXP")
    # 和正式建置同一套站台篩選：只算這一站的主機（ga4_host）。「_all」＝不排除國家；after_country_exclusion＝和現況指標同範圍
    host = S("hostName", c["ga4_host"])
    allr = ga4(ctx, prop, start, end, ["sessionSource"], ["sessions"], AND(host, rx))
    notx = ga4(ctx, prop, start, end, ["sessionSource"], ["sessions"], tw_filter(ctx, rx))
    go = ga4(ctx, prop, start, end, ["sessionSourceMedium"], ["sessions"], AND(host, S("sessionSourceMedium", "google / organic")))
    res["ga4_host"] = c["ga4_host"]
    res["ga4_ai_sessions_all"] = sum(int(m[0]) for _, m in allr)
    res["ga4_ai_by_source_all"] = {dd[0]: int(m[0]) for dd, m in allr}
    res["ga4_ai_sessions_after_country_exclusion"] = sum(int(m[0]) for _, m in notx)
    res["ga4_google_organic_all"] = sum(int(m[0]) for _, m in go)
    out = os.path.join(ctx.out_dir, f"check_{sid}_{start}_{end}.json")
    staged = os.path.join(stage_dir or ctx.out_dir, os.path.basename(out))
    with open(staged, "w", encoding="utf-8") as f:
        json.dump(res, f, ensure_ascii=False, indent=1)
    shown = os.path.relpath(out, HERE) if os.path.abspath(out).startswith(HERE + os.sep) else out
    ctx.say(json.dumps(res, ensure_ascii=False))
    ctx.say("對帳檔", shown, "（全部站跑完才一起更新）；API 呼叫", ctx.calls, "次")
    # 終端機只說通過／不通過（不印數字）；對帳數字在 check_*.json，請使用者自己打開和 Google 介面比對
    # 回傳不通過的必要檢查（空清單＝通過）。「逐頁無法核對」與沒有匯出檔的「略過」不算不通過；
    # 有提供符合檔名的匯出檔、卻全部讀不了，算不通過
    n_days = ndays(start, end)
    failed = []
    gsc_days = len({r["keys"][0] for r in dates if iso(start) <= r["keys"][0] <= iso(end)})
    if gsc_days != n_days:
        failed.append("Search Console 期間內每天都有資料")
    ctx.progress(f"驗收：Search Console 期間內每天都有資料：{'通過' if gsc_days == n_days else '不通過（有些日子沒資料）'}")
    if ai:
        if len(sel) != n_days:
            failed.append("生成式 AI 匯出檔涵蓋整段期間")
        ctx.progress(f"驗收：生成式 AI 匯出檔涵蓋整段期間：{'通過' if len(sel) == n_days else '不通過（匯出檔沒涵蓋整段期間）'}")
        if page_ok:
            ctx.progress("驗收：逐頁 AI 數字：匯出檔期間和驗收期間相同，逐頁數字已寫入對帳檔（請自己和匯出檔的網頁工作表比對）")
        else:
            ctx.progress(f"驗收：逐頁 AI 數字：逐頁無法核對（逐頁工作表是 {ai['start']}～{ai['end']} 的合計，和驗收期間不同；"
                         "只核對逐日數字）")
    elif getattr(ctx, "ai_unreadable", 0):
        # 有提供符合檔名的匯出檔、但一份都讀不了（例如不是繁體中文介面匯出的）：不能當成「沒有提供」而通過
        failed.append("有提供生成式 AI 匯出檔但讀不了")
        ctx.progress("驗收：生成式 AI 匯出檔：不通過（有提供生成式 AI 匯出檔但讀不了，詳見紀錄檔）")
    else:
        ctx.progress("驗收：生成式 AI 匯出檔：沒有匯出檔（略過）")
    ctx.progress(f"驗收：GA4 查詢：通過；對帳數字會寫入 {shown}（全部站跑完才一起更新；請自己打開，和 Search Console／GA4 介面上同一期間的數字比對）")
    return failed, staged


# ───────────────────────── GA4 流量總覽（所有來源）─────────────────────────

COUNTRY_ZH = {"China": "中國"}
CHANNEL_ZH = {
    "Organic Search": "自然搜尋", "Direct": "直接", "Organic Social": "自然社群", "Referral": "推薦連結",
    "Paid Search": "付費搜尋", "Email": "電子郵件", "Unassigned": "未歸類", "Organic Video": "自然影音",
    "Paid Social": "付費社群", "Paid Video": "付費影音", "Display": "多媒體廣告", "Organic Shopping": "自然購物",
    "Paid Shopping": "付費購物", "Paid Other": "其他付費", "Cross-network": "跨聯播網", "Affiliates": "聯盟行銷",
    "SMS": "簡訊", "Mobile Push Notifications": "行動推播通知", "Audio": "音訊",
    "AI Assistant": "AI 助理（GA4 歸類，但來源不在本站清單）",
}
DEVICE_ZH = {"mobile": "手機", "desktop": "桌機", "tablet": "平板", "smart tv": "智慧電視"}
AI_ROW = "AI 助理"


def ga_overview(ctx, tables, prop, m_first, lm_s, lm_e, pm_s, pm_e, d_lm, d_pm, ga4_first, ga, lpg, titles,
                cover=None, month_end=None, gap_notes=None, prelim=None, gap_days=None, by_month=None, ok=(True, True),
                obs_days=None):
    """四張表：ga_monthly（每月整體）、ga_channels（流量管道）、ga_landing（到達頁）、ga_devices（裝置）。
    篩選與其他 GA4 數字相同：只算本站主機、排除設定檔 ga4_exclude_countries 的國家。共 4 次 GA4 呼叫。"""
    c = ctx.cfg
    TD = datetime.timedelta
    gcfg = c.get("ga_overview", {})
    lm_k, pm_k = lm_s.strftime("%Y%m"), pm_s.strftime("%Y%m")

    # 1. 每月整體流量（yearMonth 一次查完）
    mrows = []
    if m_first:
        if by_month is None:
            by_month = {dd[0]: [float(x) for x in m] for dd, m in ga4(
                ctx, prop, m_first, lm_e, ["yearMonth"],
                ["sessions", "totalUsers", "newUsers", "engagedSessions", "userEngagementDuration"], tw_filter(ctx))}
        mm = m_first
        while mm <= lm_s:
            me = month_end(mm)
            a_s, anote = cover(mm, me, ga4_first, "GA4")
            notes_ = ([anote] if anote else []) + gap_notes(mm, me)
            if mm == lm_s and prelim:
                notes_.append("最後幾天是初步數字")
            if a_s and obs_days:   # 實際有資料的天數（扣掉已知停測），和現況指標的可觀測天數同一套
                gd = obs_days(mm, me)
            else:
                gd = (ndays(a_s, me) - (gap_days(a_s, me) if gap_days else 0)) if a_s else 0   # 有資料的天數（扣掉已知停測）
            row = {"month": mm.strftime("%Y-%m"), "start": iso(mm), "end": iso(me), "days": ndays(mm, me),
                   "ga_days": max(0, gd)}
            if a_s:
                s_, u, nu, es, dur = by_month.get(mm.strftime("%Y%m"), [0, 0, 0, 0, 0])
                s_ = int(s_)
                row.update(sessions=s_, users=int(u), new_users=int(nu), engaged_rate=pct(es, s_, 1),
                           avg_engage_sec=round(dur / s_) if s_ else None,
                           daily_sessions=round(s_ / gd, 2) if gd > 0 else None)
            else:
                row.update(sessions=None, users=None, new_users=None, engaged_rate=None, avg_engage_sec=None,
                           daily_sessions=None)
            row["note"] = "；".join(notes_)
            mrows.append(row)
            mm = me + TD(days=1)
    tables["ga_monthly"] = table(["month", "start", "end", "days", "ga_days", "sessions", "users", "new_users",
                                  "engaged_rate", "avg_engage_sec", "daily_sessions", "note"], mrows)

    # 2. 流量管道（上個月對前一個月）：AI 助理來源單獨一列，從原本的管道扣掉
    airx = re.compile(GA4_AI_SOURCE_REGEX, re.I)   # GA4 的 PARTIAL_REGEXP 預設不分大小寫
    agg = defaultdict(lambda: [0, 0])
    ai_from = defaultdict(int)
    for dd, m in ga4(ctx, prop, pm_s, lm_e, ["yearMonth", "sessionDefaultChannelGroup", "sessionSource"],
                     ["sessions"], tw_filter(ctx)):
        i = 0 if dd[0] == lm_k else 1 if dd[0] == pm_k else None
        if i is None:
            continue
        s_ = int(m[0])
        if airx.search(dd[2] or ""):
            agg[AI_ROW][i] += s_
            if i == 0:
                ai_from["GA4 的 AI 助理管道" if dd[1] == "AI Assistant" else CHANNEL_ZH.get(dd[1], dd[1])] += s_
        else:
            agg[dd[1]][i] += s_
    agg[AI_ROW]   # 沒有 AI 流量也留一列（0）
    if agg[AI_ROW][0] != ga["cur"]["ai"] or agg[AI_ROW][1] != ga["prev"]["ai"]:
        # 兩份不同維度的 GA4 查詢（按來源、按來源＋管道），工作階段是估算值，偶爾差幾個是正常的：只警告，不停
        ctx.warn("流量管道的 AI 助理列和現況指標的 AI 工作階段不完全相同（GA4 不同維度的估算差異），兩邊各自照算",
                 f"流量管道 {agg[AI_ROW][0]}／{agg[AI_ROW][1]}；現況指標 {ga['cur']['ai']}／{ga['prev']['ai']}（上個月／前一個月）")
    tot_c, tot_p = sum(v[0] for v in agg.values()), sum(v[1] for v in agg.values())
    # GA4 的工作階段是估算值（HyperLogLog），按不同維度拆開再加總，和不拆的總數會差幾 %（通常相差幾個百分點）。
    # 差超過 5% 只在執行紀錄標「！」，不停。
    for k, tot in ((lm_k, tot_c), (pm_k, tot_p)):
        mr = next((r for r in mrows if r["month"] == f"{k[:4]}-{k[4:]}"), None)
        if mr and mr["sessions"]:
            diff = (tot - mr["sessions"]) / mr["sessions"]
            if abs(diff) > 0.05:   # 不停（估算差偶爾會變大，不該讓整次更新失敗），但要在紀錄裡醒目標出
                ctx.warn("流量管道的合計和每月整體流量差超過 5%（GA4 估算值的差異偏大，數字只當參考）",
                         f"{k} 流量管道合計 {tot}、每月整體 {mr['sessions']}，差 {diff:.1%}")
            ctx.say(f"流量管道 {k} 合計 {tot}；每月整體流量 {mr['sessions']}（GA4 估算差 {diff:+.1%}）")
    ch = []
    for k, (cs, ps) in agg.items():
        if cs == 0 and ps == 0 and k != AI_ROW:
            continue
        ch.append({"channel": AI_ROW if k == AI_ROW else CHANNEL_ZH.get(k, k),
                   "channel_en": "AI assistants (source list)" if k == AI_ROW else k,
                   # 那個月 GA4 量不到（例如整月停測）：數量留空（無法量測），不顯示 0
                   "sessions_cur": cs if ok[0] else None, "share_cur": pct(cs, tot_c, 1) if ok[0] else None,
                   "sessions_prev": ps if ok[1] else None, "share_prev": pct(ps, tot_p, 1) if ok[1] else None,
                   "daily_change": chg(cs / d_lm, ps / d_pm) if d_lm and d_pm and all(ok) else None,
                   "note": ("上個月原本歸在：" + "、".join(f"{n} {v}" for n, v in sorted(ai_from.items(), key=lambda x: -x[1])))
                   if k == AI_ROW and ai_from else ""})
    ch.sort(key=lambda r: (-(r["sessions_cur"] or 0), -(r["sessions_prev"] or 0)))
    tables["ga_channels"] = table(["channel", "channel_en", "sessions_cur", "share_cur", "sessions_prev", "share_prev",
                                   "daily_change", "note"], ch)

    # 3. 到達頁排行（上個月）：去掉查詢字串與 #、解碼後合併
    lp = defaultdict(lambda: [0, 0])
    for dd, m in ga4(ctx, prop, lm_s, lm_e, ["landingPage"], ["sessions", "engagedSessions"], tw_filter(ctx)):
        raw = dd[0] or ""
        path = urllib.parse.unquote(raw.split("?")[0].split("#")[0]) or raw
        # GA4 的 landingPage 可能去掉結尾斜線（/xxx），pagePath 不會（/xxx/）：對得到標題或轉換點擊時補回斜線
        if path.startswith("/") and not path.endswith("/") and (path + "/" in titles or path + "/" in (lpg or {})):
            path += "/"
        lp[path][0] += int(m[0])
        lp[path][1] += int(m[1])
    tot_l = sum(v[0] for v in lp.values())
    top = sorted(lp.items(), key=lambda x: -x[1][0])[: gcfg.get("landing_rows", 20)]
    tables["ga_landing"] = table(["rank", "page", "title", "sessions", "share", "engaged_rate", "line_clicks"], [
        {"rank": i, "page": p, "title": titles.get(p, "") if p.startswith("/") else "（GA4 沒記錄到達頁）",
         "sessions": v[0], "share": pct(v[0], tot_l, 1), "engaged_rate": pct(v[1], v[0], 1),
         "line_clicks": lpg.get(p, 0) if lpg is not None else None}
        for i, (p, v) in enumerate(top, 1)])

    # 4. 裝置（上個月）
    dv = defaultdict(int)
    for dd, m in ga4(ctx, prop, lm_s, lm_e, ["deviceCategory"], ["sessions"], tw_filter(ctx)):
        dv[dd[0]] += int(m[0])
    tot_d = sum(dv.values())
    tables["ga_devices"] = table(["device", "device_en", "sessions", "share"], sorted(
        [{"device": DEVICE_ZH.get(k, k), "device_en": k, "sessions": v, "share": pct(v, tot_d, 1)} for k, v in dv.items()],
        key=lambda r: -r["sessions"]))
    ctx.say(f"GA4 流量總覽：每月 {len(mrows)} 列；上個月工作階段（管道合計）{tot_c}、到達頁合計 {tot_l}、裝置合計 {tot_d}；"
            f"AI 助理列 {agg[AI_ROW][0]}／{agg[AI_ROW][1]} 與 KPI 相同")


# ───────────────────────── Google 商家檔案（唯讀）─────────────────────────

GBP_COLS = {
    "monthly": ["month", "start", "end", "days", "gbp_days", "impr_search", "impr_maps", "impr_total", "website",
                "calls", "directions", "messaging_clicks", "bookings", "actions", "daily_impr", "note"],
    "kpi": ["id", "label", "cur", "prev", "cur_daily", "prev_daily", "change", "unit", "better"],
    "keywords": ["rank", "keyword", "impr_text", "impr_sort", "prev_text", "prev_sort", "change", "brand",
                 "kw_month", "prev_month"],
    "reviews": ["as_of", "total", "fetched", "avg_rating", "avg_calc", "unreplied", "unreplied_text",
                "recent_months", "recent_since", "recent_total", "unreplied_recent", "unreplied_recent_text",
                "star1", "star2", "star3", "star4", "star5", "monthly_sum", "note"],
    "reviews_monthly": ["month", "new_reviews", "avg_star", "unreplied", "note"],
}
GBP_METRICS = {
    "impr_search": ("BUSINESS_IMPRESSIONS_DESKTOP_SEARCH", "BUSINESS_IMPRESSIONS_MOBILE_SEARCH"),
    "impr_maps": ("BUSINESS_IMPRESSIONS_DESKTOP_MAPS", "BUSINESS_IMPRESSIONS_MOBILE_MAPS"),
    "website": ("WEBSITE_CLICKS",), "calls": ("CALL_CLICKS",), "directions": ("BUSINESS_DIRECTION_REQUESTS",),
    "messaging_clicks": ("MESSAGING_CLICKS",), "bookings": ("BUSINESS_BOOKINGS",),
}
GBP_LABELS = {"impr_search": "搜尋上的曝光", "impr_maps": "地圖上的曝光", "website": "網站點擊", "calls": "撥打電話",
              "directions": "規劃路線", "messaging_clicks": "訊息按鈕點擊", "bookings": "預約"}
STARS = {"ONE": 1, "TWO": 2, "THREE": 3, "FOUR": 4, "FIVE": 5}
GBP_SETTLE_DAYS = 7   # 離「今天」超過這麼多天的日子一律視為已發布（gbp_options.settle_days 可改）


def gbp_parse(perf, req_end, today, settle_days=GBP_SETTLE_DAYS):
    """解析 fetchMultiDailyMetricsTimeSeries。回傳 (vals, first, pub_end)。
    vals＝指標 → {日期: 值}，只含 first～pub_end 的日子；這段期間內「有日期、沒有 value」＝0（Google 的定義）。
    Google 的實際回應：會回傳查詢範圍內的每一天，連還沒發布、甚至還沒到的日子也有日期、
    只是沒有 value；而且各組指標發布時間不同（地圖曝光、路線比搜尋曝光、網站點擊、電話早約一天）。
    所以「沒有 value＝0」只用在已發布的日子：已發布到＝搜尋曝光、地圖曝光兩組「最後有 value 的日子」取較早的一個；
    離今天超過 settle_days 天的日子一律視為已發布。first＝最早有曝光數字的日子（之前視為商家檔案還沒有資料）。"""
    raw = defaultdict(dict)
    for s_ in perf.get("multiDailyMetricTimeSeries", []):
        for t in s_.get("dailyMetricTimeSeries", []):
            for x in t.get("timeSeries", {}).get("datedValues", []):
                dt = datetime.date(x["date"]["year"], x["date"]["month"], x["date"]["day"])
                raw[t["dailyMetric"]][dt] = int(x["value"]) if "value" in x else None
    lasts, firsts = [], []
    for grp in ("impr_search", "impr_maps"):
        ds = [dt for m in GBP_METRICS[grp] for dt, v in raw.get(m, {}).items() if v is not None]
        if ds:
            lasts.append(max(ds))
            firsts.append(min(ds))
    if not lasts:
        return {}, None, None
    first, pub_end = min(firsts), min(lasts)
    settled = today - datetime.timedelta(days=settle_days)
    pub_end = max(pub_end, min(settled, req_end))
    pub_end = min(pub_end, req_end, today - datetime.timedelta(days=1))
    vals = {m: {dt: (v or 0) for dt, v in dd.items() if first <= dt <= pub_end} for m, dd in raw.items()}
    return vals, first, pub_end


def gbp_overview(ctx, tables, m_first, lm_s, lm_e, pm_s, pm_e, d_lm, d_pm, month_end, brand_rx):
    """五張表（只有 gbp: true 的站有列）：gbp_monthly、gbp_kpi、gbp_keywords、gbp_reviews、gbp_reviews_monthly。
    評論只存彙總數字：不存評論者、內文、reviewId。任何一支失敗：該部分留空並記在 sources，其他資料集照常。"""
    c = ctx.cfg
    TD = datetime.timedelta
    for k, cols in GBP_COLS.items():
        tables["gbp_" + k] = table(cols, [])
    if not c.get("gbp"):
        return
    gc = c.get("gbp_options", {})
    errs, src_notes = [], []
    pub_end = None

    def fail(what, e):
        msg = err_summary(e)[:300]   # 這段會進儀表板資料與 HTML：只放摘要（服務、狀態碼、建議），不放網址、編號或原始例外訊息
        errs.append(f"{what}失敗：{msg}")
        code = re.search(r"HTTP \d{3}", msg)
        ctx.warn(f"Google 商家檔案{what}讀取失敗{'（' + code.group(0) + '）' if code else ''}，那幾張表留空，其他照常",
                 err_detail(e)[:900])   # 細節（含請求網址與 Google 回應）只進執行紀錄
        if re.search(r"HTTP 40[13]", str(e)):
            ctx.gbp_auth_error = msg

    # 1＋2. 每日指標 → 每月成效、上個月對前一個月
    try:
        start = m_first or pm_s
        ctx.calls += 1
        ctx.gbp_calls = getattr(ctx, "gbp_calls", 0) + 1
        perf = retry5xx(lambda: API.gbp_performance_daily(c["gbp_location"], start, lm_e))
        today_ = getattr(ctx, "today", None) or datetime.date.today()
        vals, first, pub_end = gbp_parse(perf, lm_e, today_, int(gc.get("settle_days", GBP_SETTLE_DAYS)))
        zero_all = [k for k, ms in GBP_METRICS.items() if any(vals.get(m) for m in ms)
                    and not any(v for m in ms for v in vals.get(m, {}).values())]
        if pub_end and zero_all:
            src_notes.append("、".join(GBP_LABELS[k] for k in zero_all) + "：整段期間都是 0（Google 沒有回傳任何數字，可能沒有開啟這些功能）")
        if pub_end and pub_end < lm_e:
            src_notes.append(f"每日指標目前發布完整到 {pub_end}（Google 約延遲 2～4 天，各指標發布時間不同），之後的日子不計")
        mrows = []
        mm = start.replace(day=1)
        while mm <= lm_s:
            me = month_end(mm)
            notes_ = []
            if not pub_end or mm > pub_end or (first and me < first):
                row = {k: None for k in GBP_COLS["monthly"]}
                row.update(month=mm.strftime("%Y-%m"), start=iso(mm), end=iso(me), days=ndays(mm, me), gbp_days=0,
                           note="商家檔案這個月還沒有資料")
                mrows.append(row)
                mm = me + TD(days=1)
                continue
            s0, e0 = max(mm, first), min(me, pub_end)
            if s0 > mm:
                notes_.append(f"商家檔案自 {s0} 起才有資料")
            if e0 < me:
                notes_.append(f"Google 只發布到 {e0}，本月只算 {ndays(s0, e0)} 天")
            row = {"month": mm.strftime("%Y-%m"), "start": iso(mm), "end": iso(me), "days": ndays(mm, me),
                   "gbp_days": ndays(s0, e0)}
            for k, ms in GBP_METRICS.items():
                values = [v for m in ms for dt, v in vals.get(m, {}).items() if s0 <= dt <= e0]
                row[k] = sum(values) if values or k != "messaging_clicks" else None
            row["impr_total"] = None if row["impr_search"] is None or row["impr_maps"] is None \
                else row["impr_search"] + row["impr_maps"]
            row["actions"] = sum(row[k] for k in ("website", "calls", "directions") if row[k] is not None)
            row["daily_impr"] = (round(row["impr_total"] / row["gbp_days"], 2)
                                if row["impr_total"] is not None and row["gbp_days"] > 0 else None)
            row["note"] = "；".join(notes_)
            mrows.append(row)
            mm = me + TD(days=1)
        tables["gbp_monthly"] = table(GBP_COLS["monthly"], mrows)
        cur = next((r for r in mrows if r["month"] == lm_s.strftime("%Y-%m")), None)
        prev = next((r for r in mrows if r["month"] == pm_s.strftime("%Y-%m")), None)
        kp = []
        for id_, label in (("impr_total", "曝光合計（搜尋＋地圖）"), ("impr_search", "搜尋上的曝光"),
                           ("impr_maps", "地圖上的曝光"), ("website", "網站點擊"), ("calls", "撥打電話"),
                           ("directions", "規劃路線"), ("actions", "互動合計（網站＋電話＋路線）")):
            cv = cur[id_] if cur else None
            pv = prev[id_] if prev else None
            cd = round(cv / cur["gbp_days"], 2) if cv is not None and cur["gbp_days"] else None
            pd = round(pv / prev["gbp_days"], 2) if pv is not None and prev["gbp_days"] else None
            mc = getattr(ctx, "min_cmp", 14)
            ok_ = bool(cur and prev and (cur["gbp_days"] or 0) >= mc and (prev["gbp_days"] or 0) >= mc)
            kp.append({"id": id_, "label": label, "cur": cv, "prev": pv, "cur_daily": cd, "prev_daily": pd,
                       "change": chg(cd, pd) if ok_ else None, "unit": "%", "better": "up"})
        tables["gbp_kpi"] = table(GBP_COLS["kpi"], kp)
        ctx.say(f"GBP 每日指標：發布到 {pub_end}；{lm_s.strftime('%Y-%m')} 曝光 {cur and cur['impr_total']}")
    except Exception as e:
        fail("每日指標", e)

    # 3. 發現關鍵字：從上個月往回找最新有資料的月份
    try:
        def kw(y, m):
            n_ = [0]

            def call():
                r = API.gbp_keywords_monthly(c["gbp_location"], y, m)
                n_[0] = max(1, -(-len(r) // 100))
                return r
            r = retry5xx(call)
            ctx.calls += n_[0]
            ctx.gbp_calls = getattr(ctx, "gbp_calls", 0) + n_[0]
            out = {}
            for x in r:
                iv = x.get("insightsValue", {})
                out[x.get("searchKeyword", "")] = ("v", int(iv["value"])) if "value" in iv else ("t", int(iv.get("threshold", 15)))
            return out
        km, kdata = None, {}
        mm = lm_s
        for _ in range(gc.get("keyword_months_back", 3)):
            kdata = kw(mm.year, mm.month)
            if kdata:
                km = mm
                break
            mm = (mm - TD(days=1)).replace(day=1)
        rows_ = []
        if km:
            pk = (km - TD(days=1)).replace(day=1)
            pdata = kw(pk.year, pk.month)
            dk, dp = ndays(km, month_end(km)), ndays(pk, month_end(pk))

            def txt(v):
                return None if v is None else (f"{v[1]:,}" if v[0] == "v" else f"少於 {v[1]}")

            def srt(v):
                return v[1] if v and v[0] == "v" else 0
            order = sorted(kdata.items(), key=lambda x: (0 if x[1][0] == "v" else 1, -x[1][1], x[0]))
            for i, (q, v) in enumerate(order[: gc.get("keyword_rows", 30)], 1):
                p = pdata.get(q)
                rows_.append({"rank": i, "keyword": q, "impr_text": txt(v), "impr_sort": srt(v), "prev_text": txt(p) or "（沒出現）",
                              "prev_sort": srt(p), "change": chg(v[1] / dk, p[1] / dp) if v[0] == "v" and p and p[0] == "v" else None,
                              "brand": "是" if brand_rx.search(q) else "", "kw_month": km.strftime("%Y-%m"),
                              "prev_month": pk.strftime("%Y-%m")})
            if km < lm_s:
                src_notes.append(f"發現關鍵字最新有資料的月份是 {km.strftime('%Y-%m')}（Google 月資料約延遲一個月）")
            ctx.say(f"GBP 發現關鍵字：{km.strftime('%Y-%m')} 共 {len(kdata)} 詞，前一個月 {len(pdata)} 詞")
        else:
            src_notes.append("最近幾個月都還沒有發現關鍵字資料")
        tables["gbp_keywords"] = table(GBP_COLS["keywords"], rows_)
    except Exception as e:
        fail("發現關鍵字", e)

    # 4. 評論彙總（只存數字）
    try:
        n_ = [0]

        def call():
            s_, lst_ = API.gbp_reviews(c["gbp_account"], c["gbp_location"])
            n_[0] = max(1, -(-len(lst_) // 50))
            return s_, lst_
        summ, lst = retry5xx(call)
        ctx.calls += n_[0]
        ctx.gbp_calls = getattr(ctx, "gbp_calls", 0) + n_[0]
        stars = [STARS.get(x.get("starRating")) for x in lst]
        cnt = {i: sum(1 for s_ in stars if s_ == i) for i in range(1, 6)}
        rated = [s_ for s_ in stars if s_]
        bym = defaultdict(list)
        for x, s_ in zip(lst, stars):
            bym[(x.get("createTime") or "")[:7]].append((s_, bool(x.get("reviewReply"))))
        rm = []
        mm = (m_first or pm_s).replace(day=1)
        while mm <= lm_s:
            k = mm.strftime("%Y-%m")
            xs = bym.get(k, [])
            sv = [s_ for s_, _ in xs if s_]
            rm.append({"month": k, "new_reviews": len(xs), "avg_star": round(sum(sv) / len(sv), 2) if sv else None,
                       "unreplied": sum(1 for _, rp in xs if not rp),
                       "note": "依評論建立時間（createTime）分月；評論者事後修改不會換月份"})
            mm = month_end(mm) + TD(days=1)
        # 只有近 N 個月內留下的評論需要回覆（設定檔 gbp_options.review_reply_window_months；更早的不列為待辦）。
        # 起算日＝讀取日往前 N 個月的同一天（當月沒有那一天就取月底）；評論建立時間換成台灣時間的日期再比。
        as_of = getattr(ctx, "today", None) or datetime.date.today()   # 讀取日＝這次更新的「今天」（--asof 也跟著）
        win_m = int(gc.get("review_reply_window_months", 2))
        y_, m_ = as_of.year, as_of.month - win_m
        while m_ <= 0:
            y_, m_ = y_ - 1, m_ + 12
        since = datetime.date(y_, m_, min(as_of.day, month_end(datetime.date(y_, m_, 1)).day))

        def tw_date(x):
            t_ = (x.get("createTime") or "")[:19]
            try:
                return (datetime.datetime.strptime(t_, "%Y-%m-%dT%H:%M:%S") + TD(hours=8)).date()
            except ValueError:
                return None
        recent = [x for x in lst if (tw_date(x) or datetime.date.min) >= since]
        notes_ = []
        no_time = sum(1 for x in lst if tw_date(x) is None)
        if no_time:
            notes_.append(f"{no_time} 則評論沒有建立時間，沒有算進近 {win_m} 個月")
        if summ.get("total") is not None and summ["total"] != len(lst):
            notes_.append(f"API 說總共 {summ['total']} 則，實際讀到 {len(lst)} 則")
        tables["gbp_reviews"] = table(GBP_COLS["reviews"], [{
            "as_of": as_of.isoformat(), "total": summ.get("total"), "fetched": len(lst),
            "avg_rating": round(summ["average"], 2) if summ.get("average") is not None else None,
            "avg_calc": round(sum(rated) / len(rated), 3) if rated else None,
            "unreplied": sum(1 for x in lst if not x.get("reviewReply")),
            "unreplied_text": sum(1 for x in lst if not x.get("reviewReply") and (x.get("comment") or "").strip()),
            "recent_months": win_m, "recent_since": since.isoformat(), "recent_total": len(recent),
            "unreplied_recent": sum(1 for x in recent if not x.get("reviewReply")),
            "unreplied_recent_text": sum(1 for x in recent
                                         if not x.get("reviewReply") and (x.get("comment") or "").strip()),
            **{f"star{i}": cnt[i] for i in range(1, 6)}, "monthly_sum": sum(r["new_reviews"] for r in rm),
            "note": "；".join(notes_)}])
        tables["gbp_reviews_monthly"] = table(GBP_COLS["reviews_monthly"], rm)
        ctx.say(f"GBP 評論：共 {summ.get('total')} 則、平均 {summ.get('average')}、讀到 {len(lst)} 則")
    except Exception as e:
        fail("評論", e)

    ctx.gbp_src = {"id": "gbp", "label": f"Google 商家檔案（{c.get('site_label') or c.get('short_label') or c.get('id', '')}）",
                   "start": iso(m_first or pm_s), "end": iso(pub_end) if pub_end else None,
                   "note": "；".join(["唯讀：每日成效、發現關鍵字、評論彙總（不存評論者與內文）"] + src_notes + errs)}


# ───────────────────────── 改版第一階段：健檢、診斷、拆解、行動清單（9 張新表）─────────────────────────

INSIGHT_COLS = {
    "health": ["stage", "stage_order", "id", "label", "cur", "prev", "cur_daily", "prev_daily", "change", "unit",
               "better", "light", "light_reason", "yoy_change", "yoy_note", "kind"],
    "diagnosis": ["rank", "severity", "topic", "headline", "detail", "anchor"],
    "click_bridge": ["step", "label", "value", "kind", "note"],
    "movers": ["direction", "rank", "page", "title", "clicks_prev", "clicks_cur", "daily_prev", "daily_cur",
               "daily_delta", "impr_change", "pos_prev", "pos_cur", "cause", "status", "note"],
    "pos_dist": ["period", "bucket", "bucket_order", "queries", "impr", "clicks", "impr_share", "coverage", "note"],
    "opportunity": ["page", "title", "impr", "clicks", "ctr", "pos", "exp_ctr", "gap_clicks", "quadrant", "status"],
    "topics": ["topic", "pages", "clicks_cur", "clicks_prev", "daily_change", "impr_cur", "click_share", "sessions",
               "line_clicks", "line_rate", "top_page", "top_title"],
    "actions": ["rank", "priority", "type", "target", "title", "problem", "evidence", "steps", "est_gain", "est_unit",
                "est_basis", "gain_share", "effort", "effort_basis", "score", "status", "gate", "source", "page"],
    "events": ["date", "label", "kind"],
}
INSIGHT_GROUPS = {"health_lights": "健檢燈號", "yoy": "去年同月比", "opportunity": "機會矩陣", "actions": "優先行動清單"}
LIGHT_ZH = {"green": "綠燈", "amber": "黃燈", "red": "紅燈", "gray": "灰燈"}
DOWNGRADE = {"red": "amber", "amber": "green"}
GATE_CONTENT_DEFAULT = "動手前請人工確認；醫療內容要先查證"
ZERO_IMPR_CAUSE = "曝光歸零（原因待查：先查索引狀態與網址異動）"
# 逐頁（按頁）查詢沒有這頁，但同月「查詢×頁面」這頁仍有曝光：Google 按頁查詢可能省略資料，不能當成曝光歸零
LISTING_GAP_CAUSE = "逐頁資料漏列（同月查詢資料仍有曝光，原因待查）"
TRANSFER_CAUSE = "曝光轉到其他網址（先查互搶與網址異動）"
UNSURE_CAUSE = "曝光下降、原因待查"
# 「需求變少」只是推定：自家網址合計曝光一起減少，也可能是本站在部分搜尋結果版面消失，要人工用搜尋趨勢確認
DEMAND_CAUSE = "可能是需求變少（推定：自家網址合計曝光一起減少、排名沒退）"
MOVER_DEMAND_DOWN = "可能是需求變少（推定：曝光減少、排名沒退）"   # 漲跌表查證前的暫定判因，查證後換成上面四種之一
MOVER_DEMAND_UP = "可能是需求變多（推定：曝光增加、排名沒退）"


def qlist_(qs):
    """查詢清單的顯示：「a」、「b」。"""
    return "、".join(f"「{q}」" for q in qs)

GATE_TITLE_DEFAULT = "動手前請人工確認"


def icfg(c, grp):
    """新設定群組＝上層預設＋站台 insights_override 逐條覆寫（一層字典也逐條覆寫）。"""
    import copy
    base = copy.deepcopy(c.get(grp) or {})
    for k, v in ((c.get("insights_override") or {}).get(grp) or {}).items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            base[k].update(v)
        else:
            base[k] = copy.deepcopy(v)
    return base


def fnum(x, nd=0):
    """千分位；None 顯示「—」。"""
    if x is None:
        return "—"
    return f"{x:,.{nd}f}"


def fpc(x, missing="—"):
    """百分比文字；None 顯示「—」（或指定的文字，例如「無法核對」），不會變成「None%」。"""
    return missing if x is None else f"{x}%"


def fsg(x, nd=1):
    """帶正負號（負號用全形減號 −）。"""
    if x is None:
        return "—"
    s = f"{x:+,.{nd}f}"
    return s.replace("-", "−")


def insight_thresholds(c):
    """新門檻攤平成 thresholds 表的列（加在既有列之後）。"""
    rows = []
    for grp, label in INSIGHT_GROUPS.items():
        for k, v in icfg(c, grp).items():
            if k.startswith("_"):
                continue
            items = v.items() if isinstance(v, dict) else [(None, v)]
            for kk, vv in items:
                name = k if kk is None else f"{k}.{kk}"
                vals = [("", vv)] if not (isinstance(vv, list) and vv and all(isinstance(x, (int, float)) for x in vv)) \
                    else list(zip(("黃燈", "紅燈"), vv))
                for tag, x in vals:
                    nm = name + (f".{tag}" if tag else "")
                    unit = "百分點" if k == "rate_pp" else "%" if (k.endswith("_pct") or k.startswith("volume_")) else ""
                    if isinstance(x, list):
                        x = "、".join(str(y) for y in x)
                    rows.append({"key": f"{grp}.{nm}", "group": label, "name": nm, "value": x, "unit": unit})
    return rows


def insights(ctx, tables, X):
    """九張新表：health、diagnosis、click_bridge、movers、pos_dist、opportunity、topics、actions、events。
    只用唯讀查詢；新增的 API 呼叫：每站上個月／前一個月的查詢層與查詢×頁面（4 次）、去年同月（Search Console、GA4、
    商家檔案；資料來源去年同月還沒開始記錄的就不查）。"""
    c = ctx.cfg
    sid = c.get("id", "")
    TD = datetime.timedelta
    GATE_CONTENT = (c.get("gate_text") or {}).get("content") or GATE_CONTENT_DEFAULT
    GATE_TITLE = (c.get("gate_text") or {}).get("title") or GATE_TITLE_DEFAULT
    conv = ctx.conv
    CN, CL = conv["name"], conv["label"]          # 例：LINE、LINE 點擊
    CUST, BIZ = ctx.labels["customer"], ctx.labels["business"]   # 例：病人、診所（店家可改顧客、店）
    SS, SL = c.get("sister_sessions"), c.get("sister_link")   # 姊妹站：工作階段（姊妹站 GA4）、出站點擊
    HL, OP, AC, YY = icfg(c, "health_lights"), icfg(c, "opportunity"), icfg(c, "actions"), icfg(c, "yoy")
    site, d_lm, d_pm = X.site, X.d_lm, X.d_pm
    nq = X.nq                       # 查詢層規則用的月數（periods.query_months）
    gl, gp = X.od["gsc"]            # Search Console 上個月、前一個月的可觀測天數
    g_cmp = X.cmp_ok["gsc"]         # 兩個月都夠完整才做月對月比較
    al, ap = X.od["ga4"]
    ll, lp = X.od["line"]
    origin = ctx.origin
    lm_lab, pm_lab = X.lm_s.strftime("%Y-%m"), X.pm_s.strftime("%Y-%m")
    out = {}

    def explicit_note(path):
        return c["page_notes"].get(path)

    # ════════ 0. 新增的唯讀查詢 ════════
    q_per = {"lm": gsc_all(ctx, site, X.lm_s, X.lm_e, ["query"]),
             "pm": gsc_all(ctx, site, X.pm_s, X.pm_e, ["query"])}
    qp_per = X.qp_per   # 上個月、前一個月的查詢×頁面（建置時查證「可能是需求變少」已經抓過，不重抓）

    # 去年同月
    yoy_s = X.lm_s.replace(year=X.lm_s.year - 1)
    yoy_e = X.month_end(yoy_s)
    yd = ndays(yoy_s, yoy_e)
    yoy_lab = yoy_s.strftime("%Y-%m")
    yoy, ynote = {}, {}
    if X.gsc_first and X.gsc_first > X.d_from and X.gsc_first > yoy_s:
        ynote["gsc"] = f"Search Console 這個資源自 {X.gsc_first} 起才有資料，沒有去年同月"
    elif yoy_s < X.today - TD(days=int(YY.get("gsc_keep_days", 480))):
        ynote["gsc"] = "去年同月已超過 Search Console 的保留期間"
    else:
        yr = gsc_all(ctx, site, yoy_s, yoy_e, ["date"])
        n_ = len({r["keys"][0] for r in yr})
        if n_ < yd:
            ynote["gsc"] = (f"去年同月 Search Console 這個資源沒有任何資料（資源比 {yoy_lab} 晚才開始記錄）" if n_ == 0
                            else f"去年同月 Search Console 只有 {n_} 天資料（不滿整月），不比")
        else:
            t = site_totals(yr, yoy_s, yoy_e)
            yoy.update(impr=t["impr"] / yd, clicks=t["clicks"] / yd, ctr=t["ctr"])
    m0 = X.m_first or X.pm_s
    yoy_sessions = None
    y_gap = X.gap_days(yoy_s, yoy_e)
    if X.ga4_first is None or (X.ga4_first > m0 and X.ga4_first > yoy_s):
        ynote["ga4"] = f"GA4 自 {X.ga4_first} 起才有資料，沒有去年同月" if X.ga4_first else "GA4 沒有資料"
    elif y_gap:
        ynote["ga4"] = f"去年同月有 {y_gap} 天是設定檔 ga4_gaps 列的 GA4 停測日子（不滿整月），不比"
    else:
        rows_ = ga4(ctx, X.tw, yoy_s, yoy_e, ["date"], ["sessions", "engagedSessions", "userEngagementDuration"],
                    tw_filter(ctx))
        days_ = sum(1 for _, m in rows_ if float(m[0]) > 0)
        if days_ < yd:
            ynote["ga4"] = (f"去年同月 GA4 沒有任何工作階段（比 {yoy_lab} 晚才開始記錄）" if days_ == 0
                            else f"去年同月 GA4 只有 {days_} 天有工作階段（不滿整月），不比")
        else:
            s_ = sum(float(m[0]) for _, m in rows_)
            es = sum(float(m[1]) for _, m in rows_)
            du = sum(float(m[2]) for _, m in rows_)
            yoy_sessions = s_
            yoy.update(sessions=s_ / yd, engaged_rate=pct(es, s_, 1), avg_engage_sec=round(du / s_) if s_ else None)
            ynote["ga4_ok"] = "去年同月的工作階段是逐日加總（GA4 估算值，和整月查詢可能差 1～3%）"
    if "ga4" in ynote:
        ynote["click"] = ynote["ga4"]
    else:
        rows_d = ga4(ctx, X.tw, yoy_s, yoy_e, ["date", "linkDomain", "linkUrl"], ["eventCount"], tw_filter(ctx, X.click))
        c_days = sorted(dd[0] for dd, m in rows_d if int(m[0]) > 0)
        agg_ = defaultdict(int)
        for dd, m in rows_d:
            agg_[(dd[1], dd[2])] += int(m[0])
        rows_ = [((k[0], k[1]), [str(v)]) for k, v in agg_.items()]
        if not c_days:
            ynote["click"] = "去年同月 GA4 沒有記錄到任何點擊事件，點擊類不比"
        elif c_days[0] > yoy_s.strftime("%Y%m%d"):
            # 和本期同一套規則：事件那天才開始有紀錄＝之前量不到；不滿整月的轉換率、日均會被稀釋，不比
            ynote["click"] = (f"去年同月 GA4 的 {conv['ga4_event_name']} 事件自 "
                              f"{c_days[0][:4]}-{c_days[0][4:6]}-{c_days[0][6:]} 起才有紀錄（不滿整月），點擊類不比")
        else:
            lrx = re.compile(conv["link_domain_regex"], re.I) if conv.get("link_domain_regex") else None
            lv = sum(int(m[0]) for dd, m in rows_ if (lrx is None or lrx.search(dd[0] or ""))
                     and ctx.conv_keep(dd[1]))
            yoy["line"] = lv / yd
            yoy["line_rate"] = pct(lv, yoy_sessions, 2)
            if SL:
                drx = re.compile(SL["link_domain_regex"], re.I)
                srows = rows_ if (SL.get("ga4_event_name") or "click") == conv["ga4_event_name"] else \
                    ga4(ctx, X.tw, yoy_s, yoy_e, ["linkDomain", "linkUrl"], ["eventCount"], tw_filter(ctx, X.sclick))
                yoy["sister_clicks"] = sum(int(m[0]) for dd, m in srows if drx.search(dd[0] or "")) / yd
    if X.sister_prop:
        # 和本站 GA4 年比同一套判定：姊妹站的 GA4 要整個去年同月都在量測（每天都有工作階段、沒有 ga4_gaps 停測），
        # 才能拿去年同月的導流比；量測不滿整月（例如去年月底才裝 GA4），日均會被整月天數稀釋，算出假的大幅成長
        if X.sister_h0 <= yoy_s:   # 建置時查過的姊妹站逐日工作階段已涵蓋去年同月：直接用，不重查
            s_days = sum(1 for x in X.sister_dayset if yoy_s <= x <= yoy_e)
        else:
            s_days = sum(1 for _, m in ga4(ctx, X.sister_prop, yoy_s, yoy_e, ["date"], ["sessions"],
                                           S("hostName", SS["host"])) if float(m[0]) > 0)
        if s_days < yd:
            ynote["sister"] = (f"去年同月{sp(SS['label'])}的 GA4 沒有任何資料（量測比 {yoy_lab} 晚才開始），不比" if s_days == 0
                               else f"去年同月{sp(SS['label'])}的 GA4 只有 {s_days} 天有資料（量測不滿整月），不比")
        elif y_gap:
            ynote["sister"] = f"去年同月有 {y_gap} 天是設定檔 ga4_gaps 列的 GA4 停測日子（不滿整月），不比"
        else:
            rows_ = ga4(ctx, X.sister_prop, yoy_s, yoy_e, ["date"], ["sessions"], X.gsrc)
            v_ = sum(int(m[0]) for _, m in rows_)
            if v_ == 0:
                ynote["sister"] = f"去年同月{sp(SS['label'])}沒有任何從本站過去的工作階段紀錄（可能當時還沒有這個導流），不比"
            else:
                yoy["sister_sessions"] = v_ / yd
    if c.get("gbp"):
        try:
            ctx.calls += 1
            ctx.gbp_calls = getattr(ctx, "gbp_calls", 0) + 1
            perf = retry5xx(lambda: API.gbp_performance_daily(c["gbp_location"], yoy_s, yoy_e))
            vals, gfirst, gend = gbp_parse(perf, yoy_e, X.today,
                                           int((c.get("gbp_options") or {}).get("settle_days", GBP_SETTLE_DAYS)))
            days_ = ndays(max(yoy_s, gfirst), min(yoy_e, gend)) if gend and gfirst and gfirst <= min(yoy_e, gend) else 0
            if days_ < yd:
                ynote["gbp"] = f"去年同月商家檔案只有 {days_} 天有資料（不滿整月），不比"
            else:
                def gsum(k):
                    return sum(v for m in GBP_METRICS[k] for v in vals.get(m, {}).values())
                imp = gsum("impr_search") + gsum("impr_maps")
                act = gsum("website") + gsum("calls") + gsum("directions")
                yoy.update(gbp_impr=imp / yd, gbp_website=gsum("website") / yd, gbp_calls=gsum("calls") / yd,
                           gbp_directions=gsum("directions") / yd, gbp_rate=pct(act, imp, 2))
        except Exception as e:   # 商家檔案失敗不讓整支停：去年同月那幾格留空並寫原因
            msg = err_summary(e)[:160]   # 進儀表板的備註只放摘要；細節只進執行紀錄
            ynote["gbp"] = f"去年同月商家檔案查不到：{msg}"
            ctx.warn("Google 商家檔案的去年同月查不到，那幾格留空", err_detail(e)[:900])
            if re.search(r"HTTP 40[13]", str(e)):
                ctx.gbp_auth_error = msg
    ctx.say(f"去年同月（{yoy_lab}）有資料的指標：{sorted(yoy) or '無'}；沒有的原因：{ {k: v for k, v in ynote.items() if k != 'ga4_ok'} }")

    # 註：姊妹站的工作階段只能在姊妹站的 GA4 看到「從本站來」，記不到是本站哪一頁帶過去的（瀏覽器通常只送網域），
    # 所以內容站（traffic_mode＝source）的加強導流不估逐頁效益。

    # ════════ 1. health：健檢計分卡＋旅程漏斗（被看見 → 進站 → 投入 → 行動）════════
    kpi = {r["id"]: r for r in tables["kpi"]["rows"]}
    gm = {r["month"]: r for r in tables["ga_monthly"]["rows"]}
    gml, gmp = gm.get(lm_lab) or {}, gm.get(pm_lab) or {}
    gk = {r["id"]: r for r in tables["gbp_kpi"]["rows"]}
    gmon = {r["month"]: r for r in tables["gbp_monthly"]["rows"]}
    STAGES = {"被看見": 1, "進站": 2, "投入": 3, "行動": 4}
    specs = []   # (stage, id, label, kind, cur, prev, cur_daily, prev_daily, base_cur, base_prev, yoy_key, yoy_src)

    def vol_from(r):
        return (r["cur"], r["prev"], r["cur_daily"], r["prev_daily"]) if r else (None, None, None, None)

    def sess_daily(r):
        return round(r["sessions"] / r["ga_days"], 2) if r and r.get("sessions") is not None and r.get("ga_days") else None
    specs.append(("被看見", "impr", "搜尋曝光（在 Google 搜尋結果裡出現的次數）", "volume", *vol_from(kpi.get("impr")),
                  None, None, "gsc"))
    if c.get("gbp"):
        specs.append(("被看見", "gbp_impr", f"商家檔案曝光合計（Google 搜尋＋地圖上的{BIZ}資訊卡被看到的次數）", "volume",
                      *vol_from(gk.get("impr_total")), None, None, "gbp"))
    specs.append(("進站", "clicks", "搜尋點擊（從 Google 搜尋結果點進網站的次數）", "volume", *vol_from(kpi.get("clicks")),
                  None, None, "gsc"))
    specs.append(("進站", "sessions", "工作階段（GA4 記錄的造訪次數，所有來源）", "volume", gml.get("sessions"),
                  gmp.get("sessions"), sess_daily(gml), sess_daily(gmp), None, None, "ga4"))
    specs.append(("進站", "ctr", "點閱率（搜尋點擊 ÷ 搜尋曝光）", "rate", X.cur_t["ctr"], X.prev_t["ctr"], None, None,
                  X.cur_t["impr"], X.prev_t["impr"], "gsc"))
    if c.get("gbp"):
        specs.append(("進站", "gbp_website", f"商家檔案網站點擊（從{BIZ}資訊卡點進網站）", "volume",
                      *vol_from(gk.get("website")), None, None, "gbp"))
    specs.append(("投入", "engaged_rate", "互動工作階段比率（停留 10 秒以上、看了 2 頁以上或有轉換的造訪佔比）", "rate",
                  gml.get("engaged_rate"), gmp.get("engaged_rate"), None, None, gml.get("sessions"),
                  gmp.get("sessions"), "ga4"))
    if X.mode == "source":
        specs.append(("投入", "avg_engage_sec", "平均互動秒數（每次造訪實際在看頁面的秒數）", "volume",
                      gml.get("avg_engage_sec"), gmp.get("avg_engage_sec"), None, None, gml.get("sessions"),
                      gmp.get("sessions"), "ga4"))
    if SS:
        specs.append(("行動", "sister_sessions", f"進到{sp(SS['label'])}的工作階段（從本站過去）", "volume",
                      *vol_from(kpi.get("sister_sessions")), None, None, "sister"))
    if SL:
        specs.append(("行動", "sister_clicks", f"點到{sp(SL['label'])}的次數", "volume", *vol_from(kpi.get("sister_clicks")),
                      None, None, "click"))
    specs.append(("行動", "line", conv["description"], "volume", *vol_from(kpi.get("line")), None, None, "click"))
    if X.mode != "source":
        lc, lp_ = (kpi.get("line") or {}).get("cur"), (kpi.get("line") or {}).get("prev")
        # 分母＝轉換事件量得到的日子裡的工作階段（月中才開始記錄的月份不用整月工作階段，免得算出假的成長）
        ls_c, ls_p = X.line_sess["cur"], X.line_sess["prev"]
        specs.append(("行動", "line_rate", f"{CL}率（{CL} ÷ 工作階段）", "rate",
                      pct(lc, ls_c, 2) if lc is not None else None,
                      pct(lp_, ls_p, 2) if lp_ is not None else None, None, None,
                      ls_c, ls_p, "click"))
    if c.get("gbp"):
        specs.append(("行動", "gbp_calls", "商家檔案撥打電話", "volume", *vol_from(gk.get("calls")), None, None, "gbp"))
        specs.append(("行動", "gbp_directions", "商家檔案規劃路線", "volume", *vol_from(gk.get("directions")), None,
                      None, "gbp"))
        ac_, im_ = gk.get("actions") or {}, gk.get("impr_total") or {}
        specs.append(("行動", "gbp_rate", "商家檔案互動率（網站＋電話＋路線 ÷ 曝光合計）", "rate",
                      pct(ac_.get("cur"), im_.get("cur"), 2) if ac_.get("cur") is not None else None,
                      pct(ac_.get("prev"), im_.get("prev"), 2) if ac_.get("prev") is not None else None, None, None,
                      im_.get("cur"), im_.get("prev"), "gbp"))
    health = []
    mv, va, vr = HL["min_volume"], HL["volume_amber_below"], HL["volume_red_below"]
    same_src = {k: kpi[k] for k in ("impr", "clicks", "sister_sessions", "sister_clicks", "line") if k in kpi}
    same_src.update({h_: gk[g_] for h_, g_ in (("gbp_impr", "impr_total"), ("gbp_website", "website"),
                                                ("gbp_calls", "calls"), ("gbp_directions", "directions")) if g_ in gk})
    # 每個指標的資料來源（判斷這個來源兩個月是否都夠完整、能不能比）
    def incomplete_reason(src_):
        g_ = X.od_gap.get(src_) or (0, 0)
        gtxt = f"，已扣掉設定檔列的 GA4 停測 {g_[0]}／{g_[1]} 天" if any(g_) else ""
        return (f"上個月或前一個月資料不完整（可觀測天數 {X.od[src_][0]}／{X.od[src_][1]} 天{gtxt}，"
                f"少於 {X.min_cmp} 天），不做月對月比較")

    SRC_OF = {"impr": "gsc", "clicks": "gsc", "ctr": "gsc", "sessions": "ga4", "engaged_rate": "ga4",
              "avg_engage_sec": "ga4", "line": "line", "line_rate": "line", "sister_clicks": "sister"}
    if "sister_sess" in X.od:   # 從本站進到姊妹站：看姊妹站自己的 GA4 量到哪一天
        SRC_OF["sister_sessions"] = "sister_sess"
    for stage, id_, label, kind, cur, prev, cd, pd, bc_, bp_, src in specs:
        is_avg = id_ == "avg_engage_sec"
        osrc = SRC_OF.get(id_)
        incomplete = bool(osrc) and not X.cmp_ok[osrc] and any(X.od_raw.get(osrc, X.od[osrc]))
        if id_.startswith("gbp_"):   # 商家檔案用它自己的「有資料天數」
            gdl, gdp = (gmon.get(lm_lab) or {}).get("gbp_days") or 0, (gmon.get(pm_lab) or {}).get("gbp_days") or 0
            if (gdl or gdp) and (gdl < X.min_cmp or gdp < X.min_cmp):
                incomplete, osrc = True, "gbp"
                X.od["gbp"] = (gdl, gdp)
        yv = yoy.get(id_)
        ynt = ynote.get(src) or ""
        if kind == "rate":
            unit = "百分點"
            change = round(cur - prev, 2) if cur is not None and prev is not None else None
            if id_ == "ctr" and "ctr" in kpi:   # 和現況指標的點閱率同一個數，直接沿用
                cur, prev, change = kpi["ctr"]["cur"], kpi["ctr"]["prev"], kpi["ctr"]["change"]
            amber_pp, red_pp = HL["rate_pp"].get(id_, [1, 3])
            if incomplete:
                change = None
                light, reason = "gray", incomplete_reason(osrc)
            elif (bc_ or 0) < HL["rate_min_base"] and (bp_ or 0) < HL["rate_min_base"]:
                light, reason = "gray", f"分母兩個月都小於 {HL['rate_min_base']}，數字太小不判斷"
            elif change is None:
                light, reason = "gray", "前一個月沒有數字，無法比較"
            else:
                drop = -change
                light = "green" if drop < amber_pp else "amber" if drop < red_pp else "red"
                reason = (f"{prev}% → {cur}%（{fsg(change, 2)} 個百分點）；" +
                          {"green": f"沒有跌到 {amber_pp} 個百分點", "amber": f"跌了 {amber_pp}～{red_pp} 個百分點",
                           "red": f"跌超過 {red_pp} 個百分點"}[light])
            yc = round(cur - yv, 2) if yv is not None and cur is not None else None
            y_ok = yc is not None and yc > -amber_pp
        else:
            unit = "%"
            change = chg(cur, prev) if is_avg else chg(cd, pd)
            same_ = same_src.get(id_)
            if same_:   # 和現況指標同一個數：數字與變化率直接沿用 kpi／gbp_kpi，不另算（避免四捨五入後算出不同的變化率）
                cur, prev, cd, pd, change = same_["cur"], same_["prev"], same_["cur_daily"], same_["prev_daily"], same_["change"]
            if incomplete:
                change = None
                light, reason = "gray", incomplete_reason(osrc)
            elif (cur or 0) < mv and (prev or 0) < mv:
                light, reason = "gray", f"上個月 {fnum(cur)}、前一個月 {fnum(prev)}，都小於 {mv}，數字太小不判斷"
            elif change is None:
                light, reason = "gray", "前一個月沒有數字，無法比較"
            else:
                light = "green" if change >= va else "amber" if change >= vr else "red"
                lead = f"平均 {fnum(prev)} → {fnum(cur)} 秒" if is_avg else f"日均 {fnum(pd, 1)} → {fnum(cd, 1)}"
                reason = (f"{lead}（{fsg(change)}%）；" +
                          {"green": f"沒有跌超過 {abs(va)}%", "amber": f"跌了 {abs(va)}%～{abs(vr)}%",
                           "red": f"跌超過 {abs(vr)}%"}[light])
            yc = chg(cur, yv) if is_avg else chg(cd, yv)
            y_ok = yc is not None and yc >= HL["seasonal_yoy_ok_pct"]
        if light != "gray":
            reason += f"，{LIGHT_ZH[light]}"
        if HL.get("seasonal_check") and light in DOWNGRADE and y_ok:
            new = DOWNGRADE[light]
            reason += (f"；但和去年同月（{yoy_lab}）比 {fsg(yc, 2 if kind == 'rate' else 1)}"
                       f"{' 個百分點' if kind == 'rate' else '%'}，沒有退，可能是季節性，燈號降一級（{LIGHT_ZH[light]}→{LIGHT_ZH[new]}）")
            light = new
        if yv is not None:
            yshow = f"{yv}%" if kind == "rate" else (f"{fnum(yv)} 秒" if is_avg else f"日均 {fnum(yv, 1)}")
            ynote_ = f"去年同月（{yoy_lab}）{yshow}" + (f"；{ynote['ga4_ok']}" if src == "ga4" and "ga4_ok" in ynote else "")
        else:
            ynote_ = ynt or f"去年同月（{yoy_lab}）沒有資料"
        health.append({"stage": stage, "stage_order": STAGES[stage], "id": id_, "label": label, "cur": cur, "prev": prev,
                       "cur_daily": cd, "prev_daily": pd, "change": change, "unit": unit, "better": "up", "light": light,
                       "light_reason": reason, "yoy_change": yc, "yoy_note": ynote_, "kind": kind})
    out["health"] = health
    hby = {r["id"]: r for r in health}

    # ════════ 2. click_bridge：搜尋點擊變化拆解（日均）════════
    def brand_by_page(qpl):
        o = defaultdict(int)
        for a in qpl:
            if X.is_brand(a["q"]):
                o[a["page"]] += a["clicks"]
        return o
    bpc, bpp = brand_by_page(qp_per["lm"]), brand_by_page(qp_per["pm"])
    start_v = round(X.prev_t["clicks"] / gp, 2) if gp else 0.0
    end_v = round(X.cur_t["clicks"] / gl, 2) if gl else 0.0
    bc, bp = X.bclk("cur", "BRANDED", "clicks"), X.bclk("prev", "BRANDED", "clicks")
    if bc is not None and bp is not None:
        bnote = (f"全站品牌字點擊（Google 品牌分類＋設定檔品牌字樣，和現況指標相同）：前一個月 {fnum(bp)}、上個月 {fnum(bc)}；"
                 f"品牌字只有全站數字，所以下面各頁的變化都先扣掉該頁的品牌查詢點擊")
    else:
        bc, bp = sum(bpc.values()), sum(bpp.values())
        bnote = "Google 品牌分類查不到，改用看得到的查詢裡符合品牌字樣的點擊加總"
    groups = {k: [] for k in ("season", "noted", "down", "up", "new", "gap")}

    def listing_gap(base):
        """上個月逐頁結果沒有這頁、但同月「查詢×頁面」這頁仍有曝光＝逐頁資料漏列（和點擊衰退同一套判定）：
        這頁上個月的逐頁數字不存在（不是 0），算出來的「下跌」無法核對。"""
        return X.pages_cur.get(base, {}).get("impr", 0) == 0 and X.zero_impr_cause(base) == LISTING_GAP_CAUSE
    for base in set(X.pages_cur) | set(X.pages_prev):
        cc = max(0, X.pages_cur.get(base, {}).get("clicks", 0) - bpc.get(base, 0))
        pc = max(0, X.pages_prev.get(base, {}).get("clicks", 0) - bpp.get(base, 0))
        if cc == 0 and pc == 0:
            continue
        if not g_cmp:
            continue
        dv = cc / gl - pc / gp
        path = X.disp(base)
        n = explicit_note(path) if base.startswith(origin) else None
        if listing_gap(base):
            g = "gap"   # 不算進任何一組（含有備註的頁）：只另列一項說明，實際變化落在「無法歸到頁的差額」
        elif n and n.get("status") == "季節性":
            g = "season"
        elif n:
            g = "noted"
        elif pc == 0:
            g = "new"
        elif dv < 0:
            g = "down"
        elif dv > 0:
            g = "up"
        else:
            continue
        groups[g].append((path, dv))
    bridge = [{"step": 0, "label": f"前一個月（{pm_lab}）日均搜尋點擊", "value": start_v, "kind": "start",
               "note": f"{fnum(X.prev_t['clicks'])} 次 ÷ {gp} 天（有資料的天數）"}]
    if g_cmp:
        bdel = round(bc / gl - bp / gp, 2)
        bridge.append({"step": 1, "label": "品牌字", "value": bdel, "kind": "delta", "note": bnote})
    glabels = [("season", "季節性頁（設定檔備註為季節性）"), ("noted", "觀察中、承接頁等有備註的頁"),
               ("down", "其餘下跌的頁合計"), ("up", "其餘上漲的頁合計"), ("new", "新出現的頁（前一個月沒有點擊）")]
    for g, lab in (glabels if g_cmp else []):
        lst = sorted(groups[g], key=lambda x: (-abs(x[1]), x[0]))   # 變化一樣大時依路徑排，結果固定
        v = round(sum(x[1] for x in lst), 2)
        nt = (f"{len(lst)} 頁（非品牌點擊）；變化最大：" + "、".join(f"{p} {fsg(dv_, 2)}" for p, dv_ in lst[:3])) if lst \
            else "沒有這類頁"
        bridge.append({"step": len(bridge), "label": lab, "value": v, "kind": "delta", "note": nt})
    if g_cmp and groups["gap"]:
        # 逐頁資料漏列的頁：上個月逐頁數字不存在，算出來的變化是假的（例如兩個月都每天 10 次，逐頁卻變成 0）。
        # 不算進任何一組，只列說明；整站點擊仍含這些頁的真實點擊，它們的實際變化落在「無法歸到頁的差額」，拆解照樣守恆
        lst = sorted(p for p, _ in groups["gap"])
        bridge.append({"step": len(bridge), "label": "逐頁資料漏列（無法核對）", "value": 0.0, "kind": "info",
                       "note": f"{len(lst)} 頁上個月的逐頁結果沒有列出，但同月「查詢×頁面」仍有曝光（Google 按頁查詢有時會省略資料）："
                               + "、".join(lst[:3]) + ("等" if len(lst) > 3 else "")
                               + "；這些頁上個月的逐頁點擊無法核對，不算進下跌或任何一組，"
                                 "它們實際的變化算在「無法歸到頁的差額」（差額是 0 時不列）"})
    resid = round(end_v - start_v - sum(r["value"] for r in bridge if r["kind"] == "delta"), 2)
    if not g_cmp:
        bridge.append({"step": len(bridge), "label": "前一個月或上個月資料不完整，不做拆解", "value": 0.0, "kind": "info",
                       "note": f"Search Console 可觀測天數：上個月 {gl} 天、前一個月 {gp} 天，少於 {X.min_cmp} 天就不做月對月比較"})
    elif resid != 0:
        bridge.append({"step": len(bridge), "label": "無法歸到頁的差額", "value": resid, "kind": "delta",
                       "note": "Google 依頁面加總和依整站計算的點擊算法不同（同一次搜尋出現多頁時整站只算一次），"
                               "加上逐頁扣品牌字只能用看得到的查詢，兩者的差照實列出，不硬湊"})
    bridge.append({"step": len(bridge), "label": f"上個月（{lm_lab}）日均搜尋點擊", "value": end_v, "kind": "end",
                   "note": f"{fnum(X.cur_t['clicks'])} 次 ÷ {gl} 天（有資料的天數）"})
    out["click_bridge"] = bridge
    bsum = round(sum(r["value"] for r in bridge if r["kind"] == "delta"), 2)
    if g_cmp and round(start_v + bsum, 2) != end_v:   # 差額列已補足，理論上不會發生；發生就醒目標出，不讓整次更新停下
        ctx.warn("搜尋點擊變化拆解的加總對不上（理論上不會發生，請回報這個問題）", f"{start_v} + {bsum} ≠ {end_v}")

    # ════════ 3. movers：漲跌最多的頁 ════════
    td_ = X.th["decline"]
    mv_rows = []
    for base in set(X.pages_cur) | set(X.pages_prev):
        pc_ = X.pages_cur.get(base, {"clicks": 0, "impr": 0, "pos": None})
        pp_ = X.pages_prev.get(base, {"clicks": 0, "impr": 0, "pos": None})
        if not g_cmp:
            break   # Search Console 資料不完整：不列漲跌
        cd_, pd_ = pc_["clicks"] / gl, pp_["clicks"] / gp
        if cd_ == pd_:
            continue
        cid, pid = pc_["impr"] / gl, pp_["impr"] / gp
        up = cd_ > pd_
        if pp_["clicks"] == 0 and pid == 0:
            cause = "新出現（前一個月沒有曝光）"
        elif pc_["impr"] == 0 and not up:
            cause = X.zero_impr_cause(base)   # 和點擊衰退同一套：同月查詢×頁面仍有曝光＝逐頁資料漏列，不是歸零
            if cause == LISTING_GAP_CAUSE:
                continue   # 逐頁資料漏列：上個月的逐頁數字不存在，跌幅無法核對，不列入漲跌排名
        elif pc_["pos"] is not None and pp_["pos"] is not None and abs(pc_["pos"] - pp_["pos"]) >= td_["rank_worse"] \
                and ((pc_["pos"] > pp_["pos"]) != up):
            cause = "排名進步" if up else "排名退"
        elif pid and abs(cid - pid) / pid >= td_["impr_drop_pct"] and ((cid > pid) == up):
            cause = MOVER_DEMAND_UP if up else MOVER_DEMAND_DOWN
        else:
            cause = "點閱率進步（排名、曝光都沒明顯變）" if up else "點閱率退（排名、曝光都沒明顯退）"
        n = X.note(base)
        mv_rows.append({"_base": base, "direction": "up" if up else "down", "page": X.disp(base), "title": X.title(base),
                        "clicks_prev": pp_["clicks"], "clicks_cur": pc_["clicks"], "daily_prev": round(pd_, 2),
                        "daily_cur": round(cd_, 2), "daily_delta": round(cd_ - pd_, 2), "impr_change": chg(cid, pid),
                        "pos_prev": r1(pp_["pos"]), "pos_cur": r1(pc_["pos"]), "cause": cause,
                        "status": n["status"] if n else "", "note": n["note"] if n else ""})
    movers = []
    for dirn, key in (("up", lambda r: -r["daily_delta"]), ("down", lambda r: r["daily_delta"])):
        lst = sorted([r for r in mv_rows if r["direction"] == dirn], key=lambda r: (key(r), r["page"]))[:10]
        for i, r in enumerate(lst, 1):
            r["rank"] = i
            b_ = r.pop("_base")
            if r["cause"] == MOVER_DEMAND_DOWN:   # 和點擊衰退同一套查證：轉到別的網址、證據不足都不能推定是需求變少
                r["cause"] = X.demand_verdict(b_, X.pages_cur.get(b_, {"clicks": 0, "impr": 0, "pos": None}),
                                              X.pages_prev[b_])[0]
            movers.append(r)
    out["movers"] = movers

    # ════════ 4. pos_dist：排名分布（查詢層）════════
    BUCKETS = [("第 1～3 名", 3.5), ("第 4～10 名", 10.5), ("第 11～20 名", 20.5), ("第 21 名以後", 1e9)]
    pdist = []
    for per, tot in (("lm", X.cur_t), ("pm", X.prev_t)):
        agg = [[0, 0, 0] for _ in BUCKETS]
        for r in q_per[per]:
            if r["keys"][0] in X.bot_q:
                continue
            i = next(j for j, (_, mx) in enumerate(BUCKETS) if r["position"] < mx)
            agg[i][0] += 1
            agg[i][1] += r["impressions"]
            agg[i][2] += r["clicks"]
        ti = sum(a[1] for a in agg)
        cov = pct(ti, tot["impr"], 1)
        for j, ((lab, _), a) in enumerate(zip(BUCKETS, agg), 1):
            pdist.append({"period": per, "bucket": lab, "bucket_order": j, "queries": a[0], "impr": int(a[1]),
                          "clicks": int(a[2]), "impr_share": pct(a[1], ti, 1), "coverage": cov,
                          "note": f"{lm_lab if per == 'lm' else pm_lab}；查詢層資料涵蓋全站曝光 {cov}%（其餘是 Google 為保護隱私"
                                  f"沒有列出的查詢）；已排除疑似機器查詢"})
    out["pos_dist"] = pdist

    # ════════ 5. opportunity：機會矩陣（三個月）════════
    ext = defaultdict(lambda: [0, 0])
    for a in X.qp:
        if a["q"] in X.bot_q or a["q"] in X.base_excl or a["pos"] is None or X.is_brand(a["q"]):
            continue
        p = a["pos"]
        k = min(10, max(1, round(p))) if p < 10.5 else ("11-20" if p < 20.5 else "21+")
        ext[k][0] += a["clicks"]
        ext[k][1] += a["impr"]

    def exp_of(pos):
        if pos is None:
            return None
        k = min(10, max(1, round(pos))) if pos < 10.5 else ("11-20" if pos < 20.5 else "21+")
        v = ext.get(k)
        return v[0] / v[1] if v and v[1] else None
    opp = []
    for base, p in sorted(X.pages_q.items(), key=lambda x: -x[1]["impr"])[: OP["top_pages"]]:
        if not p["impr"]:
            continue
        ctr = p["clicks"] / p["impr"]
        e = exp_of(p["pos"])
        gap = round(p["impr"] * (e - ctr)) if e is not None else None
        pos = p["pos"]
        if pos is not None and pos <= OP["good_pos_max"] and gap is not None and gap >= OP["good_gap_min_clicks"] \
                and ctr < e * OP["good_ctr_ratio_max"]:
            quad = "排名好、點閱率偏低"
        elif pos is not None and OP["near_pos_min"] <= pos <= OP["near_pos_max"] and p["impr"] >= OP["near_min_impr"]:
            quad = "差一點上第一頁"
        elif p["impr"] < OP["longtail_max_impr"] or pos is None or pos > OP["near_pos_max"]:
            quad = "長尾"
        else:
            quad = "表現正常"
        n = X.note(base)
        opp.append({"page": X.disp(base), "title": X.title(base), "impr": p["impr"], "clicks": p["clicks"],
                    "ctr": pct(p["clicks"], p["impr"]), "pos": r1(pos), "exp_ctr": round(e * 100, 2) if e is not None else None,
                    "gap_clicks": gap, "quadrant": quad, "status": n["status"] if n else ""})
    out["opportunity"] = opp

    # ════════ 6. topics：主題線 ════════
    tg = [(g["topic"], [re.compile(p) for p in g["patterns"]]) for g in c.get("topic_groups", [])]

    def topic_of(path, ttl):
        for name, pats in tg:
            if any(rx.search(path) or (ttl and rx.search(ttl)) for rx in pats):
                return name
        return "其他"
    pinfo = {}   # path → dict
    for base in set(X.pages_cur) | set(X.pages_prev):
        path = X.disp(base)
        pi = pinfo.setdefault(path, {"cc": 0, "cp": 0, "ic": 0})
        pi["cc"] += X.pages_cur.get(base, {}).get("clicks", 0)
        pi["cp"] += X.pages_prev.get(base, {}).get("clicks", 0)
        pi["ic"] += X.pages_cur.get(base, {}).get("impr", 0)
    for path in set(X.sess) | set(X.lpg):
        pinfo.setdefault(path, {"cc": 0, "cp": 0, "ic": 0})
    tot_cc = sum(v["cc"] for v in pinfo.values())
    page_topic = {}
    tagg = defaultdict(lambda: {"pages": 0, "cc": 0, "cp": 0, "ic": 0, "s": 0, "conv_sessions": 0, "l": 0, "top": None})
    for path, v in pinfo.items():
        ttl = X.titles.get(path, "")
        t = topic_of(path, ttl)
        page_topic[path] = t
        a = tagg[t]
        if v["cc"] > 0:
            a["pages"] += 1
        a["cc"] += v["cc"]
        a["cp"] += v["cp"]
        a["ic"] += v["ic"]
        a["s"] += X.sess.get(path, 0)
        a["conv_sessions"] += X.conv_page_sessions.get(path, 0)
        a["l"] += X.lpg.get(path, 0)
        if v["cc"] > 0 and (a["top"] is None or v["cc"] > pinfo[a["top"]]["cc"]):
            a["top"] = path
    order = [g[0] for g in tg] + ["其他"]
    topics = []
    for t in sorted(tagg, key=lambda k: -tagg[k]["cc"]):
        a = tagg[t]
        if a["cc"] == 0 and a["cp"] == 0 and a["s"] == 0:
            continue
        topics.append({"topic": t, "pages": a["pages"], "clicks_cur": a["cc"], "clicks_prev": a["cp"],
                       "daily_change": chg(a["cc"] / gl, a["cp"] / gp) if g_cmp else None, "impr_cur": a["ic"],
                       "click_share": pct(a["cc"], tot_cc, 1), "sessions": a["s"] if X.ga4_ok["cur"] else None, "line_clicks": a["l"] if X.conv_ok else None,
                       "line_rate": pct(a["l"], a["conv_sessions"], 2) if X.conv_ok else None, "top_page": a["top"] or "",
                       "top_title": X.titles.get(a["top"], "") if a["top"] else ""})
    out["topics"] = topics
    oth = [(p, v["cc"]) for p, v in pinfo.items() if page_topic[p] == "其他" and v["cc"] > 0]
    ctx.topic_report = {"topics": [(r["topic"], r["pages"], r["clicks_cur"], r["click_share"]) for r in topics],
                        "other_top": sorted(oth, key=lambda x: -x[1])[:10], "order": order}

    def related(path, n=None):
        """同主題、上個月工作階段最多的幾篇（排除自己、先不動與降級的頁）。"""
        n = n or AC.get("related_links", 3)
        t = page_topic.get(path)
        if not t or t == "其他" or t in AC.get("related_exclude_topics", []):
            return []
        cand = []
        for p, v in pinfo.items():
            if p == path or page_topic.get(p) != t or not X.titles.get(p) or p == "/" \
                    or re.search(r"/(category|tag)/", p):
                continue
            nn = X.note_path(p)
            if nn and (nn.get("demote") or nn.get("status") in AC["hold_statuses"]):
                continue
            cand.append((X.sess.get(p, 0), v["cc"], p))
        cand.sort(reverse=True)
        return [(p, X.titles.get(p, "")) for _, _, p in cand[:n]]

    def rel_text(path):
        r = related(path)
        if not r:
            return "（這頁的主題沒有其他高流量文章，請人工挑 2～3 篇相關文章）"
        return "、".join(f"《{t}》（{p}）" for p, t in r)

    # ════════ 7. actions：統一的優先行動清單 ════════
    unit_tot = {"搜尋點擊／月": X.cur_t["clicks"], f"{CL}／月": (kpi.get("line") or {}).get("cur"),
                "工作階段／月": gml.get("sessions")}
    to_sister = (kpi.get("sister_sessions") or {}).get("cur")
    nav_parts = []
    if SS:
        nav_parts.append(f"進到{sp(SS['label'])}的工作階段（上個月 {fnum(to_sister)}）只記得到「從本站來」、"
                         f"記不到是從哪一頁來（瀏覽器通常只送網域）")
    if X.conv_ok:
        nav_parts.append(f"點{sp(CN)}" + (f"與{sp(SL['label'])}" if SL else "") + f"的逐頁次數又太少（上個月 {sum(X.lpg.values())}"
                         + (f"＋{sum(X.spg.values())}" if SL else "") + " 次）")
    else:
        nav_parts.append(f"上個月的{sp(CL)}量不到（GA4 還沒記錄到這個事件）")
    nav_basis = "內容站的導流：" + "；".join(nav_parts) + "，逐頁效益算不出來，不估"
    W = AC["effort_weight"]
    qp_by_page = defaultdict(list)
    for a in X.qp:
        if not X.is_brand(a["q"]) and a["q"] not in X.bot_q:
            qp_by_page[a["page"]].append(a)
    for v in qp_by_page.values():
        v.sort(key=lambda a: -a["impr"])

    risk_rx = re.compile(AC["query_name_risk_regex"])
    tok_rx = re.compile(AC["kw_allowed_tokens_regex"])
    med_rx = re.compile("[" + AC["query_medical_chars"] + "]")

    def safe_q(q, ttl):
        """建議文字只放「不像人名或別家診所」的查詢：頁面標題本來就有的照用；含診所／醫師等字的，
        拿掉一般字（地名、科別、推薦…，設定檔 kw_allowed_tokens_regex）後不能剩字；只有 2～3 個中文字的，
        要含醫療用字（科、病、症…）。"""
        qq, tt = q.replace(" ", ""), (ttl or "").replace(" ", "")
        if tt and qq in tt:
            return True
        if risk_rx.search(q) and tok_rx.sub("", risk_rx.sub("", q)).strip():
            return False
        if re.fullmatch(r"[\u4e00-\u9fff]{2,3}", qq) and not med_rx.search(qq):
            return False
        return True

    def page_queries(path, n=3):
        ttl = X.titles.get(path, "")
        return [a for a in qp_by_page.get(origin + path, []) if safe_q(a["q"], ttl)][:n]

    def parse_q(s, ttl, n=3):
        return [q for q in (x.split("（排名")[0] for x in (s or "").split("；") if x) if safe_q(q, ttl)][:n]

    def qlist(qs):
        return "、".join(f"「{q}」" for q in qs) if qs else f"（{nq} 個月內沒有看得到的非品牌查詢）"
    cands = []

    def add(key, type_, target, title_, problem, evidence, steps, est, unit, basis, effort, ebasis, status, hold,
            gate, source, page="", base=None, demand=False, urgent=False):
        """base＝算不出效益時用設定檔 actions.base_priority 的哪一類；demand＝止跌裡判因推定「可能是需求變少」的列；
        urgent＝曝光歸零、原因待查的列（一定要先查，不會被既有備註排到「先不動」）。"""
        cands.append({"key": key, "type": type_, "target": target, "title": title_, "problem": problem,
                      "evidence": evidence, "steps": steps, "est_gain": None if est is None else round(est, 1),
                      "est_unit": unit, "est_basis": basis, "effort": effort, "effort_basis": ebasis,
                      "status": status, "hold": None if urgent else hold, "gate": gate, "source": source, "page": page,
                      "base": base, "demand": demand, "urgent": urgent})

    def hold_info(row, main_page=None):
        """（狀態文字, 先不動的說明或 None）。表上的 status／demote，加上主題列主要頁面的備註。"""
        st = row.get("status") or ""
        nt = row.get("note") or ""
        hold = None
        if row.get("demote"):
            hold = f"{st}：{nt}"
        elif st in AC["hold_statuses"]:
            hold = f"{st}：{nt}" if nt else st
        if hold is None and main_page:
            nn = X.note_path(main_page)
            if nn and (nn.get("demote") or nn.get("status") in AC["hold_statuses"]):
                st = st or nn["status"]
                hold = f"主要頁面 {main_page} {nn['status']}：{nn['note']}"
        return st, hold

    def is_theme():
        return c.get("group_by") == "theme"

    # 7a. 提高點閱（rec_rewrite）
    for r in tables["rec_rewrite"]["rows"]:
        mp = r["main_page"] or r["page"]
        key = ("theme:" + r["page"]) if is_theme() else ("page:" + r["page"])
        st, hold = hold_info(r, r["main_page"] if is_theme() else None)
        cur_title = X.titles.get(mp, "")
        qs = parse_q(r["queries"], cur_title)
        est = r["missing"] / nq if r["missing"] is not None else None
        basis = (f"{nq} 個月估計少掉 {fnum(r['missing'])} 次點擊（各查詢曝光 × 本站同排名點閱率 − 實際點擊），÷ {nq} 個月 ≈ 每月 {fnum(est, 1)} 次；"
                 f"若點閱率回到同排名水準約可多這麼多")
        target = f"{r['page']}（主要頁面 {mp}）" if is_theme() else r["page"]
        problem = f"排名 {r['pos']} 卻只有 {r['act_ctr']}% 點閱率，低於本站同排名的 {r['exp_ctr']}%"
        if "可能是版面" in (r["queries"] or ""):
            problem += "（部分查詢排名前面但點閱率特別低，可能是搜尋結果版面因素，先實際搜尋確認）"
        evidence = (f"{nq} 個月曝光 {fnum(r['impr'])}、點擊 {fnum(r['clicks'])}、排名 {r['pos']}；有排名資料的查詢點閱率 {r['act_ctr']}%"
                    f"（同排名本站平均 {r['exp_ctr']}%）；判因：{r['reason']}" +
                    (f"；AI 摘要佔這頁曝光 {fpc(r['ai_impr_share'])}、AI 摘要點閱率 {fpc(r['ai_ctr'])}" if r.get("ai_impr_share") is not None else "") +
                    (f"（{r['ai_period_note']}）" if r.get("ai_period_note") else ""))
        if r["reason"] == "AI 摘要已回答":
            steps = (f"①不用改標題：曝光最大的查詢 {qlist(qs)} 多半已在 AI 摘要裡被回答"
                     f"②首屏三行內直接給結論，回答「{qs[0] if qs else r['title']}」"
                     f"③結論下方放下一步入口：延伸閱讀 {rel_text(mp)}")
            effort, ebasis, gate = "小", "首屏加結論與入口＝小", GATE_CONTENT
        elif r["reason"].startswith("要看搜尋結果頁"):
            steps = (f"①先人工搜尋並截圖搜尋結果頁：{qlist(qs)}"
                     f"②看這些詞的結果頁前面是否有 AI 摘要、影片、地圖或其他版位把點擊吃掉"
                     f"③確認之後再決定要不要動標題（目前標題「{cur_title or r['title']}」）")
            effort, ebasis, gate = "小", "人工截圖檢查＋改標題描述＝小", "先人工看搜尋結果頁，不動網站；之後若要改標題描述，" + GATE_TITLE
        else:
            steps = (f"①標題與描述改成直接回答曝光最大的查詢：{qlist(qs)}"
                     f"②目前標題是「{cur_title or '（GA4 沒記到標題）'}」，把「{qs[0] if qs else ''}」的說法放進標題前段，描述第一句直接回答"
                     f"③描述補一句{ctx.labels['decision_hint']}（{ctx.labels['decision_example']}）"
                     f"④改完 4 週後回來看點閱率是否接近 {r['exp_ctr']}%")
            effort, ebasis, gate = "小", "改標題描述＝小", GATE_TITLE
        add(key, "提高點閱", target, cur_title if not is_theme() else r["title"], problem, evidence, steps, est,
            "搜尋點擊／月", basis, effort, ebasis, st, hold, gate, "rec_rewrite", mp)

    # 7b. 提高曝光（rec_impr）
    b46 = [x for x in tables["bucket_ctr"]["rows"] if x["bucket"] in (4, 5, 6)]
    c46 = sum(x["clicks"] for x in b46) / sum(x["impr"] for x in b46) if sum(x["impr"] for x in b46) else None
    for r in tables["rec_impr"]["rows"]:
        mp = r["main_page"] or r["page"]
        key = ("theme:" + r["page"]) if is_theme() else ("page:" + r["page"])
        st, hold = hold_info(r, r["main_page"] if is_theme() else None)
        qs = parse_q(r["queries"], X.titles.get(mp, ""))
        if c46 is not None:
            est = max(0.0, r["impr"] / nq * c46 - r["clicks"] / nq)
            basis = (f"{nq} 個月這些查詢曝光 {fnum(r['impr'])} ÷ {nq} ≈ 每月 {fnum(r['impr'] / nq)}；若排名進到第 4～6 名，"
                     f"以本站第 4～6 名實際點閱率 {c46 * 100:.2f}% 估計約 {fnum(r['impr'] / nq * c46, 1)} 次，"
                     f"減掉現有每月 {fnum(r['clicks'] / nq, 1)} 次 ≈ {fnum(est, 1)}")
        else:
            est, basis = None, "本站第 4～6 名沒有點閱率資料，算不出來"
        target = f"{r['page']}（主要頁面 {mp}）" if is_theme() else r["page"]
        problem = f"{r['n_queries']} 個查詢排在第 8～20 名，差一點上第一頁"
        evidence = (f"{nq} 個月排在第 8～20 名的查詢 {r['n_queries']} 個（例如 {qlist(qs)}）；"
                    f"合計曝光 {fnum(r['impr'])}、點擊 {fnum(r['clicks'])}")
        steps = (f"①加一個直接回答「{qs[0] if qs else ''}」的小標題段落（小標題就用搜尋者的說法）" +
                 (f"②同一段或常見問題補答其他查詢：{qlist(qs[1:])}" if len(qs) > 1 else f"②段落裡補上這個問題的判斷重點與{ctx.labels['timing_hint']}") +
                 f"③從同主題高流量文章加內部連結到 {mp}：{rel_text(mp)}，連結文字用「{qs[0] if qs else ''}」")
        add(key, "提高曝光", target, X.titles.get(mp, "") if not is_theme() else r["title"], problem, evidence, steps,
            est, "搜尋點擊／月", basis, "中", "補段落＋內部連結＝中", st, hold, GATE_CONTENT, "rec_impr", mp)

    # 7c. 加強導流（rec_traffic、rec_traffic_ai）
    site_line_rate = X.site_rate   # 按站計算（和健檢的轉換點擊率相同），量不到時是 None
    local_rx = re.compile(c["local_regex"]) if c.get("local_regex") else None

    def local_step(title_):
        if local_rx is None:
            return f"③在地題材的頁才放{BIZ}{sp(CN)}入口（設定檔沒有 local_regex，請人工判斷這頁是不是在地題材）"
        if local_rx.search(title_ or ""):
            return f"③這頁是在地題材，可以放{BIZ}{sp(CN)}入口"
        return f"③這頁不是在地題材，不放{BIZ}{sp(CN)}入口"
    for r in tables["rec_traffic"]["rows"]:
        path = r["page"]
        st, hold = hold_info(r)
        if X.mode == "destination":
            est = max(0.0, r["sessions"] * site_line_rate - r["line_clicks"]) if site_line_rate is not None else None
            basis = (f"轉換可量測期間的工作階段 {fnum(r['sessions'])} × 全站{sp(CL)}率 {site_line_rate * 100:.2f}% ≈ "
                     f"{fnum(r['sessions'] * site_line_rate, 1)}，減掉現有 {r['line_clicks']} 次 ≈ {fnum(est, 1)}；"
                     f"若這頁{sp(CL)}率回到全站平均約可多這麼多") if est is not None else "全站沒有工作階段資料，算不出來"
            problem = (f"轉換可量測期間有 {fnum(r['sessions'])} 個工作階段，{CL}率 {r['line_rate']}%，"
                       f"低於設定門檻（全站 {fpc(r['site_line_rate'])} × {c['thresholds']['traffic'].get('line_rate_ratio_max', 0.5):g}）")
            evidence = f"工作階段 {fnum(r['sessions'])}、{CL} {r['line_clicks']}（{r['line_rate']}%）；全站{sp(CL)}率 {fpc(r['site_line_rate'])}"
            steps = (f"①檢查首屏有沒有清楚的{sp(CN)}入口；沒有就在首屏放一個明顯的{sp(CN)}按鈕（例如「{CN}預約／詢問」）"
                     "②文末（頁尾前）再放一次同樣的入口"
                     "③入口旁加一句說明可以問什麼（例如看診時間、預約方式）")
            add("page:" + path, "加強導流", path, r["title"], problem, evidence, steps, est, f"{CL}／月", basis, "小",
                "版面入口＝小", st, hold, GATE_TITLE, "rec_traffic", path)
        else:
            est, basis = None, nav_basis
            nav_page = page_topic.get(path) in AC.get("related_exclude_topics", [])
            problem = f"轉換可量測期間有 {fnum(r['sessions'])} 個工作階段，沒有人點{sp(CN)}" + (f"或{sp(SL['label'])}" if SL else "")
            evidence = (f"工作階段 {fnum(r['sessions'])}；{CL} {r['line_clicks']}" +
                        (f"、點到{sp(SL['label']).rstrip()} {r['sister_clicks']}" if SL else "") +
                        (f"（進到{sp(SS['label'])}的逐頁數字量不到）" if SS else ""))
            if nav_page:   # 首頁、關於我這類導覽頁：沒有「結論」可寫，改成放入口
                steps = ("①首屏放 2～3 個最常被找的下一步入口（相關工具、熱門主題文章）"
                         "②入口文字寫清楚能解決什麼問題（用讀者會問的句子當入口文字）"
                         + local_step(r["title"]))
            else:
                steps = ("①首屏三行內給這頁的結論"
                         f"②結論下方放下一步入口（相關工具或延伸閱讀）：{rel_text(path)}"
                         + local_step(r["title"]))
            add("page:" + path, "加強導流", path, r["title"], problem, evidence, steps, est, "導流點擊／月", basis, "小",
                "首屏加結論與入口＝小", st, hold, GATE_CONTENT, "rec_traffic", path)
    for r in tables["rec_traffic_ai"]["rows"]:
        path = r["page"]
        st, hold = hold_info(r)
        s_ = X.conv_page_sessions.get(path, 0)
        if X.mode == "source":
            est, basis, unit = None, nav_basis, "導流點擊／月"
        elif site_line_rate is not None and s_:
            est = max(0.0, s_ * site_line_rate - X.lpg.get(path, 0))
            basis = (f"轉換可量測期間的工作階段 {fnum(s_)} × 全站{sp(CL)}率 {site_line_rate * 100:.2f}% − 現有 {X.lpg.get(path, 0)} ≈ {fnum(est, 1)}")
            unit = f"{CL}／月"
        else:
            est, basis = None, ("GA4 上個月沒有這頁的工作階段資料，算不出來" if X.conv_ok
                                else f"上個月的{sp(CL)}量不到（GA4 還沒記錄到這個事件），算不出來")
            unit = "導流點擊／月" if X.mode == "source" else f"{CL}／月"
        qs = [a["q"] for a in page_queries(path)]
        problem = f"這頁的搜尋點擊有 {fpc(r['ai_click_share'])} 來自 AI 摘要，讀者多半先在摘要看過答案"
        evidence = f"匯出檔期間搜尋點擊 {fnum(r['page_clicks'])}，其中 AI 摘要 {fnum(r['ai_clicks'])}（{fpc(r['ai_click_share'])}）；轉換可量測期間的工作階段 {fnum(s_)}"
        steps = (f"①首屏三行內給結論，回答 {qlist(qs[:2])}"
                 f"②結論下方放下一步入口（工具或延伸閱讀）：{rel_text(path)}"
                 "③不用改標題")
        add("page:" + path, "加強導流", path, r["title"], problem, evidence, steps, est, unit, basis, "小",
            "首屏加結論與入口＝小", st, hold, GATE_CONTENT, "rec_traffic_ai", path)

    # 7d. 止跌（alert_decline）
    for r in tables["alert_decline"]["rows"]:
        path = r["page"]
        st, hold = hold_info(r)
        qs = [a["q"] for a in page_queries(path)]
        gap_ = r["cause"] == LISTING_GAP_CAUSE   # 逐頁資料漏列：上個月的數字無法核對（None），不算跌幅、不估損失
        problem = "" if gap_ else \
            (f"日均點擊 {r['daily_prev']} → {r['daily_cur']}（{fsg(r['click_change'])}%），換算整月少 {fnum(r['month_loss'])} 次")
        evidence = ((f"前一個月點擊 {fnum(r['clicks_prev'])}、上個月逐頁數字無法核對；" if gap_ else
                     f"點擊 {fnum(r['clicks_prev'])} → {fnum(r['clicks_cur'])}；曝光日均 {fsg(r['impr_change'])}%；"
                     f"排名 {r['pos_prev']} → {r['pos_cur']}；")
                    + f"判因：{r['cause']}" + (f"（{r['cause_evidence']}）" if r.get("cause_evidence") else ""))
        est, unit = r["month_loss"], "搜尋點擊／月"
        basis = "" if gap_ else \
            f"上個月比前一個月日均少 {fnum(r['daily_prev'] - r['daily_cur'], 2)} 次 × {d_lm} 天 ≈ {fnum(r['month_loss'])} 次；若回到前一個月水準約可拿回這麼多"
        if r["cause"] == ZERO_IMPR_CAUSE:
            problem = (f"上個月完全沒有搜尋曝光（前一個月點擊 {fnum(r['clicks_prev'])}、曝光 {fnum(r['impr_prev'])}），"
                       f"排名無從比較，原因待查")
            steps = ("①到 Search Console 用「網址審查」檢查這頁：還在不在索引、有沒有被設成 noindex、有沒有被 robots.txt 擋住"
                     "②確認網址有沒有改過、有沒有轉址到新網址（改過網址的話，新網址的數字會在別的列）"
                     "③確認頁面還在、沒有回 404 或被刪掉；查到原因並修正後，下個月更新時再看曝光有沒有回來")
            basis = (f"前一個月日均點擊 {fnum(r['daily_prev'], 2)} × {d_lm} 天 ≈ {fnum(r['month_loss'])} 次；"
                     f"若查到原因修正後回到前一個月水準，約可拿回這麼多")
            effort, ebasis = "小", "檢查索引狀態與網址異動＝小"
            gate = "先人工檢查，不動網站；查到原因要修正時，" + GATE_TITLE
        elif r["cause"] == LISTING_GAP_CAUSE:
            problem = (f"上個月的逐頁結果沒有這頁（前一個月點擊 {fnum(r['clicks_prev'])}、曝光 {fnum(r['impr_prev'])}），"
                       f"但同月的查詢資料裡這頁仍有曝光，可能只是逐頁資料漏列，原因待查")
            steps = ("①先到 Search Console 介面確認這頁上個月的曝光（成效報表加「網頁」篩選），Google 按頁查詢有時會省略資料"
                     "②介面也是 0 才當成曝光歸零：用「網址審查」查索引狀態、noindex、robots.txt，並確認網址與轉址有沒有異動"
                     "③介面有曝光＝只是資料漏列，照既有安排；下個月更新時再看")
            est, basis = None, "逐頁資料漏列：點擊不一定真的減少，不估"
            effort, ebasis = "小", "到 Search Console 介面確認＝小"
            gate = "先人工確認，不動網站；確認真的歸零、要修正時，" + GATE_TITLE
        elif r["cause"] == DEMAND_CAUSE:
            # 只是推定：自家網址合計曝光一起減少，分不出是搜尋的人變少，還是本站在部分搜尋結果版面消失
            problem = (f"{problem}；曝光日均 {fsg(r['impr_change'])}%、排名沒退（{r['pos_prev']} → {r['pos_cur']}），"
                       "推定可能是需求變少，要人工用搜尋趨勢確認")
            steps = ("①到 Google 搜尋趨勢（Google Trends）或關鍵字規劃工具，查判因依據裡流失最多的那幾個查詢最近幾個月的熱度"
                     "②熱度持平或上升＝不是需求變少，改當成「曝光下降、原因待查」：用「網址審查」查這頁的索引狀態、"
                     "查網址或轉址有沒有異動、人工搜尋看搜尋結果版面有沒有變（本站是不是在某些版位消失）"
                     "③熱度確實下降才可以先不動，下個月更新時再看是否回穩")
            est, basis = None, ("推定可能是需求變少：自家網址合計曝光一起減少，不能和「本站在部分搜尋結果版面消失」區分，"
                                "要人工用搜尋趨勢確認，所以不估效益")
            effort, ebasis = "小", "人工查搜尋趨勢＝小"
            gate = "先人工用搜尋趨勢確認，不動網站；熱度沒降而查到原因要修正時，" + GATE_TITLE
        elif r["cause"] == TRANSFER_CAUSE:
            problem = f"搜尋曝光轉到其他網址：{r['cause_evidence']}"
            steps = ("①到 Search Console 比較這頁和接手網址在這些查詢的曝光，確認是不是同站互搶（兩頁回答同一件事）"
                     "②確認這頁或接手網址最近有沒有改過網址、轉址或 canonical 設定（改過網址的話舊頁數字自然掉）"
                     "③若兩頁內容重複，決定一個主頁：另一頁改寫成補充角度並加連結回主頁，或合併後轉址到主頁")
            est, basis = None, "曝光轉到其他網址：點擊可能只是換到別頁，整體不一定少，不估"
            effort, ebasis = "中", "比對兩頁、決定主頁＝中"
            gate = "先人工檢查，不動網站；要改寫、合併或轉址時，" + GATE_CONTENT
        elif r["cause"] == UNSURE_CAUSE:
            problem = f"{problem}；曝光也下降、排名沒退，但查不到足夠證據說是需求變少"
            steps = (f"①到 Search Console 比較這頁前後兩個月的查詢（{qlist(qs[:3])}），看曝光是整體變少，還是被別的網址接走"
                     "②用「網址審查」確認這頁還在索引、網址與 canonical 沒有異動"
                     "③查到原因再決定要不要改；查不出來就下個月更新時再看")
            effort, ebasis = "小", "人工查證＝小"
            gate = "先人工檢查，不動網站；查到原因要修正時，" + GATE_TITLE
        elif r["cause"] == "排名退":
            steps = (f"①人工搜尋 {qlist(qs[:2])}，看排在前面的頁回答了什麼、我們沒有"
                     f"②更新內容：補上缺的段落，並確認資料與指引是最新的"
                     f"③更新後從同主題文章加內部連結：{rel_text(path)}")
            effort, ebasis, gate = "中", "更新內容＋內部連結＝中", GATE_CONTENT
        else:
            steps = (f"①人工搜尋 {qlist(qs[:2])} 並截圖，檢查搜尋結果頁是否多了 AI 摘要、影片或其他版位"
                     "②若是 AI 摘要把點擊吃掉，改成首屏三行結論＋下一步入口，不用改標題"
                     "③若沒有新版位，再考慮把標題描述改得更直接回答查詢")
            effort, ebasis, gate = "小", "人工截圖檢查＝小", "先人工看搜尋結果頁，不動網站；之後要改，" + GATE_TITLE
        add("page:" + path, "止跌", path, r["title"], problem, evidence, steps, est, unit, basis, effort, ebasis, st,
            hold, gate, "alert_decline", path, demand=r["cause"] == DEMAND_CAUSE,
            urgent=r["cause"] in (ZERO_IMPR_CAUSE, TRANSFER_CAUSE))   # 曝光轉走：要先查，不會被備註排到「先不動」

    # 7e. 整理互搶（alert_cannibal，只取同站）
    host = origin.split("://")[1]
    for r in tables["alert_cannibal"]["rows"]:
        if r["kind"] != "同站":
            continue
        urls = [u.split("（曝光")[0] for u in r["urls"].split("；")]
        if not all(u.startswith(host + "/") for u in urls + [r["best_url"]]):
            continue   # 保險：改寫、合併、轉址只針對這一站自己的頁面（依網址主機判斷）
        others = [u for u in urls if u != r["best_url"]]
        hold = None
        st = ""
        for u in urls:
            if u.startswith(host + "/"):
                nn = X.note_path(u[len(host):])
                if nn and (nn.get("demote") or nn.get("status") in AC["hold_statuses"]):
                    st, hold = nn["status"], f"{u[len(host):]} {nn['status']}：{nn['note']}"
                    break
        problem = f"「{r['query']}」同時有 {r['n_urls']} 個自家網址在搶，沒有明顯贏家"
        evidence = (f"{nq} 個月曝光 {fnum(r['impr'])}、點擊 {fnum(r['clicks'])}；排名最好的是 {r['best_url']}（第 {r['best_pos']} 名，"
                    f"拿到 {r['best_click_share'] if r['best_click_share'] is not None else '—'}% 點擊）；{r['urls']}")
        steps = (f"①主頁定為 {r['best_url']}（排名最好）"
                 f"②{'、'.join(others)} 改寫成補充角度，不再正面回答「{r['query']}」，段落中加連結回主頁"
                 "③若兩頁內容高度重複，改成合併後轉址到主頁")
        add("q:" + r["query"], "整理互搶", f"查詢「{r['query']}」", r["query"], problem, evidence, steps, None,
            "搜尋點擊／月", "互搶整理後點擊會怎麼移動無法用固定公式估，不估", "中", "整理互搶＝中", st, hold,
            GATE_CONTENT, "alert_cannibal", r["best_url"], base="cannibal")

    # 7f. AI 摘要（ai_pages：被 AI 引用幾乎沒人點、傳統曝光大但 AI 很少帶到）
    poor = X.th["ai_pages"]["poor_ctr"]
    for r in tables["ai_pages"]["rows"] if X.ai_cur else []:   # 匯出檔期間大半不在本期：AI 逐頁型態不出本期行動卡
        if r["kind"] not in ("被 AI 引用，幾乎沒人點", "傳統曝光大，但 AI 很少帶到"):
            continue
        path = r["page"]
        st, hold = hold_info(r)
        qs = [a["q"] for a in page_queries(path)]
        if r["kind"] == "被 AI 引用，幾乎沒人點":
            if X.ai_months > 0:
                est = max(0.0, (r["ai_impr"] * poor - r["ai_clicks"]) / X.ai_months)
                plen = (f"約 {fnum(X.ai_months, 1)} 個月" if X.ai_days >= 28
                        else f"只有 {X.ai_days} 天，換算成每月的誤差大")
                basis = (f"匯出檔期間（{plen}）AI 摘要曝光 {fnum(r['ai_impr'])} × {poor * 100:.0f}%（本站「幾乎沒人點」的分界）"
                         f" − 現有 AI 點擊 {r['ai_clicks']}，÷ {fnum(X.ai_months, 1 if X.ai_days >= 28 else 2)} 個月 ≈ 每月 {fnum(est, 1)}；"
                         f"若 AI 摘要點閱率提高到 {poor * 100:.0f}% 約可多這麼多")
            else:
                est, basis = None, "匯出檔沒有可用的期間天數，無法換算成每月，不估"
            problem = f"出現在 AI 摘要 {fnum(r['ai_impr'])} 次，只被點 {r['ai_clicks']} 次（{fpc(r['ai_ctr'])}）"
            steps = ("①不用改標題"
                     f"②首屏三行內給結論，回答 {qlist(qs[:2])}，讓摘要引用的段落後面接著有「下一步」"
                     f"③結論下方放下一步入口：{rel_text(path)}")
            effort, ebasis = "小", "首屏加結論與入口＝小"
        else:
            est, basis = None, "AI 摘要會不會引用這頁無法事先估，不估"
            problem = f"搜尋曝光 {fnum(r['page_impr'])}，AI 摘要只佔 {fpc(r['ai_impr_share'], '無法核對')}"
            steps = (f"①首段補一段 2～3 句、可以直接被引用的摘要，回答 {qlist(qs[:1])}"
                     "②把重點整理成條列或表格（AI 摘要較常引用結構清楚的段落）"
                     "③確認頁面有作者、審稿與更新日期")
            effort, ebasis = "中", "補段落＝中"
        evidence = (f"匯出檔期間 AI 摘要曝光 {fnum(r['ai_impr'])}、點擊 {r['ai_clicks']}（{fpc(r['ai_ctr'])}）；" +
                    (f"全頁曝光 {fnum(r['page_impr'])}，AI 佔 {fpc(r['ai_impr_share'])}" if r["page_impr"] is not None
                     else "全頁曝光與 AI 佔比無法核對（同期間 Search Console 逐頁結果沒有這頁）") + f"；型態：{r['kind']}")
        add("page:" + path, "AI 摘要", path, r["title"], problem, evidence, steps, est, "搜尋點擊／月", basis, effort,
            ebasis, st, hold, GATE_CONTENT, "ai_pages", path,
            base="ai_low_share" if r["kind"] == "傳統曝光大，但 AI 很少帶到" else None)

    # 7g. 商家檔案：評論待回覆、非品牌發現關鍵字下滑
    if c.get("gbp"):
        rv = (tables["gbp_reviews"]["rows"] or [None])[0]
        if rv and rv.get("unreplied_recent"):
            n_, m_ = rv["unreplied_recent"], rv["unreplied_recent_text"]
            add("gbp:reviews", "商家檔案", "商家檔案評論", "近期評論待回覆",
                f"近 {rv['recent_months']} 個月有 {n_} 則評論還沒回覆；設定檔規定只回 {rv['recent_months']} 個月內的評論"
                f"（gbp_options.review_reply_window_months），超過就不回，所以這幾則有時效，要在 {rv['recent_months']} 個月內回完",
                f"{rv['recent_since']} 起共 {rv['recent_total']} 則評論，{n_} 則還沒回覆（其中 {m_} 則有文字）；"
                f"累計未回覆 {fnum(rv['unreplied'])} 則只是參考，超過 {rv['recent_months']} 個月的不用回",
                f"①近 {rv['recent_months']} 個月有 {n_} 則還沒回覆（{m_} 則有文字），照評論回覆流程擬稿"
                "②有文字的先擬，只有星等的用簡短致謝"
                "③擬稿經人工確認後才回覆",
                None, "—", f"回覆評論的效益無法換算成點擊，不估；因為只回 {rv['recent_months']} 個月內的評論、有時效", "小", "回覆評論＝小", "", None,
                "不動網站：擬稿經人工確認後才回覆", "gbp_reviews", base="gbp_reviews")
        svc = re.compile(AC["kw_service_regex"])
        allow = re.compile(AC["kw_allowed_tokens_regex"])
        kws = []
        for r in tables["gbp_keywords"]["rows"]:
            k = r["keyword"]
            if r["brand"] or r["change"] is None or not svc.search(k) or allow.sub("", k).strip():
                continue
            if r["change"] <= AC["kw_drop_pct"] and r["prev_sort"] >= AC["kw_min_prev_impr"]:
                kws.append(r)
        if kws:
            names = [r["keyword"] for r in kws[:3]]
            km = kws[0]["kw_month"]
            add("gbp:keywords", "商家檔案", "商家檔案發現關鍵字", "非品牌發現關鍵字曝光下滑",
                f"{len(kws)} 個和本{BIZ}服務有關的非品牌關鍵字，商家檔案曝光日均跌超過 {abs(AC['kw_drop_pct'])}%",
                "；".join(f"「{r['keyword']}」{r['prev_text']} → {r['impr_text']}（日均 {fsg(r['change'])}%）" for r in kws[:5]) +
                f"（{kws[0]['prev_month']} → {km}，Google 月資料約延遲一個月）",
                f"①發一則和 {qlist(names[:2])} 相關的商家貼文"
                f"②檢查商家檔案的服務項目有沒有涵蓋 {qlist(names)}"
                "③下個月再看這幾個詞的曝光",
                None, "—", "商家貼文與服務項目對曝光的影響無法用固定公式估，不估", "小", "發貼文、檢查服務項目＝小", "",
                None, "不動網站：商家貼文與服務項目先擬稿，經人工確認後才發", "gbp_keywords",
                base="gbp_keywords")

    # 7h. 流量管道（GA4）
    chs = []
    for r in tables["ga_channels"]["rows"]:
        if r["channel"] in AC["channel_exclude"] or r["daily_change"] is None:
            continue
        if max(r["sessions_cur"], r["sessions_prev"]) >= AC["channel_min_sessions"] and r["daily_change"] <= AC["channel_drop_pct"]:
            chs.append(r)
    chs.sort(key=lambda r: (r["sessions_cur"] / al - r["sessions_prev"] / ap))   # daily_change 有值＝GA4 兩個月都可比
    for r in chs[:2]:
        loss = (r["sessions_prev"] / ap - r["sessions_cur"] / al) * d_lm
        tips = {"自然社群": "①確認上個月社群貼文（臉書、IG、Threads 等）有沒有附文章連結、貼文數有沒有變少"
                            "②看前一個月帶最多流量的是哪幾則貼文，這個月有沒有類似題材"
                            "③之後的社群貼文固定附上對應文章的連結",
                "推薦連結": "①確認前一個月帶流量的外部網站連結是否還在"
                            "②看是哪幾個外部來源減少（GA4 流量管道依來源細看）"
                            "③有合作或轉貼的網站，確認連結網址沒有因改版失效",
                "直接": "①確認書籤、QR code、電子報或 LINE 訊息裡的連結有沒有改版失效"
                        "②看上個月有沒有少發電子報或少了線下宣傳"
                        "③下個月再看是否回穩"}
        steps = tips.get(r["channel"], f"①確認「{r['channel']}」這個管道上個月有沒有少發或連結失效②看前一個月帶流量的來源③下個月再看")
        add("ch:" + r["channel"], "流量管道", f"流量管道：{r['channel']}", f"{r['channel']}的工作階段下滑",
            f"{r['channel']}的工作階段日均 {fsg(r['daily_change'])}%（{fnum(r['sessions_prev'])} → {fnum(r['sessions_cur'])}）",
            f"前一個月 {fnum(r['sessions_prev'])}（佔 {fpc(r['share_prev'])}）、上個月 {fnum(r['sessions_cur'])}（佔 {fpc(r['share_cur'])}）",
            steps, loss, "工作階段／月",
            f"前一個月日均 {fnum(r['sessions_prev'] / ap, 1)} − 上個月日均 {fnum(r['sessions_cur'] / al, 1)}，× {d_lm} 天 ≈ {fnum(loss, 1)}；"
            f"若回到前一個月水準約可多這麼多", "小", "確認社群貼文或外部連結＝小", "", None,
            "不動網站：先確認社群貼文與外部連結", "ga_channels")

    # 7i. health 亮紅燈的行動端指標
    lpg_prev = defaultdict(int)   # 前一個月逐頁轉換點擊（既有那次 GA4 查詢的結果，不多打 API）
    for dd, m in X.ga["prev"]["line_rows"]:
        lpg_prev[urllib.parse.unquote(dd[0])] += int(m[0])
    for r in health:
        if r["stage"] != "行動" or r["light"] != "red":
            continue
        nm = r["label"].split("（")[0]
        problem = f"{nm}{r['light_reason'].split('；')[0]}"
        evidence = r["light_reason"] + (f"；{r['yoy_note']}" if r.get("yoy_note") else "")
        if r["id"].startswith("gbp_"):
            gk_tot = hby.get("gbp_impr")
            steps = ("①確認商家檔案上的電話、營業時間（含假日與看診時段）、地址都正確"
                     f"②對照商家檔案曝光合計的變化（日均 {fsg(gk_tot['change']) if gk_tot else '—'}%）：曝光同步下滑是需求面，曝光沒掉才是轉換問題"
                     "③發一則近期門診資訊的商家貼文，下個月再看")
            type_, gate = "商家檔案", "不動網站：商家檔案資料與貼文先擬稿，經人工確認後才改或發"
        elif r["id"] == "line" and hby.get("line_rate") and hby.get("sessions"):
            lr, hs = hby["line_rate"], hby["sessions"]
            # 轉換點擊掉最多的 3 頁（日均比，月份天數不同）
            drops = []
            for pth in set(X.lpg) | set(lpg_prev):
                dv = X.lpg.get(pth, 0) / ll - lpg_prev.get(pth, 0) / lp
                if dv < 0:
                    drops.append((dv, pth))
            drops.sort()
            top3 = drops[:3]

            def pinfo_txt(pth):
                s_ = X.conv_page_sessions.get(pth, 0)
                return (f"{pth}（{CL} {lpg_prev.get(pth, 0)} → {X.lpg.get(pth, 0)}，"
                        f"上個月{sp(CL)}率 {pct(X.lpg.get(pth, 0), s_, 1) if s_ else '—'}%）")
            rate_up = lr["change"] is not None and lr["change"] >= 0
            sess_down = hs["change"] is not None and hs["change"] < 0
            if rate_up and sess_down:
                judge = (f"全站{sp(CL)}率其實上升（{fpc(lr['prev'])} → {fpc(lr['cur'])}），但工作階段日均 {fsg(hs['change'])}%"
                         f"（{fnum(hs['prev'])} → {fnum(hs['cur'])}）：點的人變少是因為進站的人變少，不是入口變差")
            else:
                judge = (f"全站{sp(CL)}率 {fpc(lr['prev'])} → {fpc(lr['cur'])}（{fsg(lr['change'], 2)} 個百分點），"
                         f"工作階段日均 {fsg(hs['change'])}%：點擊率也在退，入口本身可能有問題")
            problem += "；" + judge
            evidence = (f"{evidence}；{judge}；{CL}掉最多的頁（前一個月 → 上個月）：" +
                        ("、".join(pinfo_txt(p_) for _, p_ in top3) if top3 else "沒有逐頁下滑的頁"))
            if top3:
                st1 = f"①{CL}掉最多的 3 頁：" + "、".join(pinfo_txt(p_) for _, p_ in top3) + \
                      "，先對照這幾頁的搜尋點擊是否同步下滑（見漲跌最多的頁）"
            else:
                st1 = f"①沒有逐頁{sp(CL)}下滑的頁，先看全站工作階段的變化"
            if rate_up and sess_down:
                steps = (st1 + f"②入口不用大改：全站{sp(CL)}率是上升的，先把力氣放在把進站的人找回來（見搜尋點擊變化拆解與優先行動的其他項）"
                         f"③下個月更新時再看工作階段回來後，{CL}是否跟著回來")
            else:
                steps = (st1 + f"②這幾頁的{sp(CN)}入口確認在首屏與文末都看得到、按鈕文字清楚"
                         f"③下個月更新時再看{sp(CL)}率是否回到前一個月水準")
            type_, gate = "加強導流", "先看數字，不動網站；之後要改版面入口，" + GATE_TITLE
        else:
            steps = ("①先看搜尋點擊與工作階段是否同步下滑（見點擊變化拆解）：同步下滑是流量問題，不是入口問題"
                     "②看導流點擊最多的幾頁（有導流點擊的頁）上個月是否掉最多"
                     "③這幾頁的入口確認在首屏與文末都看得到")
            type_, gate = "加強導流", "先看數字，不動網站；之後要改版面入口，" + GATE_TITLE
        add("health:" + r["id"], type_, f"整站指標：{nm}", nm + "亮紅燈", problem, evidence, steps, None, "—",
            "整站指標沒有固定公式可估效益，不估", "小", "先看數字、確認入口＝小", "", None,
            gate, "health", base="health_red")

    # 合併：同一個目標被多類命中時合成一列（主要那類＝分數最高的；都算不出來時依類別順序）
    TYPE_ORDER = ["止跌", "提高點閱", "提高曝光", "加強導流", "AI 摘要", "整理互搶", "商家檔案", "流量管道"]
    for cnd in cands:
        tot = unit_tot.get(cnd["est_unit"])
        cnd["gain_share"] = round(cnd["est_gain"] / tot * 100, 2) if cnd["est_gain"] is not None and tot else None
        cnd["score"] = (round(cnd["gain_share"] / (W.get(cnd["effort"]) or 1), 3)   # 權重缺或是 0 時當 1（設定檔檢查也會擋）
                        if cnd["gain_share"] is not None else None)
    bykey = defaultdict(list)
    for cnd in cands:
        bykey[cnd["key"]].append(cnd)
    BP = AC.get("base_priority", {})
    merged = []
    for key, lst in bykey.items():
        # 止跌裡推定「可能是需求變少」的列不當主要類別（要先人工確認）；同一頁有別類命中就用別類
        lst.sort(key=lambda x: (not x["urgent"], x["demand"], x["score"] is None, -(x["score"] or 0), TYPE_ORDER.index(x["type"])))
        main = dict(lst[0])
        others = lst[1:]
        if others:
            main["evidence"] += "；另命中：" + "、".join(f"{o['type']}（{o['source']}：{o['problem']}）" for o in others)
            main["source"] = "＋".join(dict.fromkeys([main["source"]] + [o["source"] for o in others]))
        holds = [x["hold"] for x in lst if x["hold"]]
        main["hold"] = None if main["urgent"] else (holds[0] if holds else None)   # 曝光歸零一定要先查
        main["status"] = next((x["status"] for x in lst if x["status"]), "")
        merged.append(main)
    act = [m for m in merged if not m["hold"]]
    held = [m for m in merged if m["hold"]]
    PRI = {"高": 0, "中": 1, "低": 2}
    for m in act:
        s_ = m["score"]
        if m["demand"]:   # 只命中推定「可能是需求變少」：不自動先不動，固定排「低」，先人工用搜尋趨勢確認
            m["priority"] = "低"
            m["by_base"] = True
        elif s_ is not None:
            m["priority"] = "高" if s_ >= AC["high_min_score"] else "中" if s_ >= AC["mid_min_score"] else "低"
            m["by_base"] = False
        else:
            m["priority"] = BP.get(m["base"] or "", BP.get("default", "低"))
            m["by_base"] = True
            if m["base"] in BP:
                m["est_basis"] += f"（優先級「{m['priority']}」由設定檔 base_priority.{m['base']} 給）"
    # 排序：高 → 中 → 低；同一級裡有分數的依分數高到低在前，固定給的在後
    act.sort(key=lambda x: (PRI[x["priority"]], x["by_base"], -(x["score"] or 0), TYPE_ORDER.index(x["type"]), x["target"]))
    n_high = 0
    for m in act:   # 每站「高」最多 max_high 項，多的改「中」
        if m["priority"] == "高":
            n_high += 1
            if n_high > AC["max_high"]:
                m["priority"] = "中"
    act.sort(key=lambda x: (PRI[x["priority"]], x["by_base"], -(x["score"] or 0), TYPE_ORDER.index(x["type"]), x["target"]))
    held.sort(key=lambda x: (x["score"] is None, -(x["score"] or 0), x["target"]))
    for m in held:
        m["priority"] = "先不動"
        nn = None
        if m["page"]:
            pth = m["page"].split(host, 1)[1] if m["page"].startswith(host) else m["page"]
            nn = X.note_path(pth)
        until = (nn or {}).get("hold_until")
        m["steps"] = (f"①先不動：{m['hold']}"
                      f"②原本命中的建議（{m['type']}）等狀態解除再做：{m['problem']}"
                      f"③複查時間：{until + ' 複查' if until else '下次更新時再看狀態有沒有改變'}")
        m["gate"] = "先不動（既有決議）；狀態解除後照原類別的流程"
    actions = []
    for i, m in enumerate(act + held, 1):
        m["rank"] = i
        actions.append(m)
    out["actions"] = actions

    # ════════ 8. diagnosis：一句話診斷 ════════
    SEV = {"red": 0, "amber": 1, "green": 2, "info": 3}
    diag = []
    h_clk = hby.get("clicks")
    deltas = [r for r in bridge if r["kind"] == "delta"]
    net = end_v - start_v
    same = [r for r in deltas if r["value"] * net > 0] or deltas
    main_d = max(same, key=lambda r: abs(r["value"])) if same else None
    opp_d = max([r for r in deltas if r["value"] * net < 0], key=lambda r: abs(r["value"]), default=None)
    if not g_cmp and any(X.od["gsc"]):
        diag.append({"severity": "info", "topic": "搜尋點擊",
                     "headline": f"Search Console 上個月或前一個月的資料不完整（少於 {X.min_cmp} 天），這個月不做月對月比較",
                     "detail": f"可觀測天數：上個月 {gl} 天、前一個月 {gp} 天（新建立的資源，或 Google 月底之後沒有回傳資料時會這樣）。日均一律除以實際有資料的天數；"
                               f"下個月兩個月都完整後就會恢復比較。",
                     "anchor": "detail"})
    if h_clk and main_d:
        head = (f"搜尋點擊日均 {fsg(h_clk['change'])}%（{fnum(h_clk['prev'])} → {fnum(h_clk['cur'])} 次），"
                f"主要來自「{main_d['label']}」（日均 {fsg(main_d['value'], 2)}）")
        if opp_d and abs(opp_d["value"]) >= abs(main_d["value"]) * 0.5:
            head += f"，但「{opp_d['label']}」（日均 {fsg(opp_d['value'], 2)}）抵掉了一大部分"
        diag.append({"severity": h_clk["light"] if h_clk["light"] != "gray" else "info", "topic": "搜尋點擊",
                     "headline": head,
                     "detail": f"前一個月日均 {start_v} → 上個月日均 {end_v}；" +
                               "；".join(f"{r['label']} {fsg(r['value'], 2)}" for r in deltas) + f"。{h_clk['light_reason']}",
                     "anchor": "why"})
    act_rows = [r for r in health if r["stage"] == "行動"]
    if act_rows:
        rank_l = {"red": 0, "amber": 1, "green": 2, "gray": 3}
        worst = min(act_rows, key=lambda r: rank_l[r["light"]])
        parts = []
        for r in sorted(act_rows, key=lambda r: rank_l[r["light"]]):   # 標題先講最嚴重的兩項
            nm = r["label"].split("（")[0]
            if r["light"] == "gray":
                parts.append(f"{nm} {fnum(r['prev'])} → {fnum(r['cur'])}（數字太小不判斷）")
            elif r["kind"] == "rate":
                parts.append(f"{nm} {fpc(r['prev'])} → {fpc(r['cur'])}（{fsg(r['change'], 2)} 個百分點）")
            else:
                parts.append(f"{nm}日均 {fsg(r['change'])}%（{fnum(r['prev'])} → {fnum(r['cur'])}）")
        diag.append({"severity": worst["light"] if worst["light"] != "gray" else "info", "topic": "行動端",
                     "headline": "行動端：" + "；".join(parts[:2]),
                     "detail": "；".join(f"{r['label'].split('（')[0]}：{r['light_reason']}" for r in act_rows),
                     "anchor": "local" if (worst["id"].startswith("gbp_") and worst["light"] in ("red", "amber")) else "summary"})
    kb, kn = kpi.get("b_clicks"), kpi.get("nb_clicks")
    if kb and kn and kn["change"] is not None:
        sv = "green" if kn["change"] >= va else "amber" if kn["change"] >= vr else "red"
        diag.append({"severity": sv, "topic": "品牌字與非品牌字",
                     "headline": f"非品牌字（搜尋時沒打{BIZ}或作者名字）點擊日均 {fsg(kn['change'])}%（{fnum(kn['prev'])} → {fnum(kn['cur'])}），"
                                 f"品牌字日均 {fsg(kb['change'])}%（{fnum(kb['prev'])} → {fnum(kb['cur'])}）",
                     "detail": f"非品牌字代表新讀者或新{CUST}找到我們；品牌字代表本來就知道我們的人。上個月品牌字佔搜尋點擊 "
                               f"{fpc(pct(kb['cur'], X.cur_t['clicks'], 1))}（前一個月 {fpc(pct(kb['prev'], X.prev_t['clicks'], 1))}）",
                     "anchor": "why"})
    chl = [r for r in tables["ga_channels"]["rows"] if r["daily_change"] is not None
           and max(r["sessions_cur"], r["sessions_prev"]) >= AC["channel_min_sessions"]]
    if chl:
        bigc = max(chl, key=lambda r: abs(r["daily_change"]))
        ch_ = bigc["daily_change"]
        sv = "green" if ch_ >= va else "amber" if ch_ >= vr else "red"
        diag.append({"severity": sv, "topic": "流量管道",
                     "headline": f"流量管道裡變化最大的是「{bigc['channel']}」：工作階段日均 {fsg(ch_)}%"
                                 f"（{fnum(bigc['sessions_prev'])} → {fnum(bigc['sessions_cur'])}）",
                     "detail": "只看兩個月較大的一個有 " + str(AC["channel_min_sessions"]) + " 個工作階段以上的管道；" +
                               "；".join(f"{r['channel']} {fnum(r['sessions_prev'])} → {fnum(r['sessions_cur'])}（{fsg(r['daily_change'])}%）"
                                        for r in tables["ga_channels"]["rows"]),
                     "anchor": "detail"})
    if X.lm_row:
        pmr = next((r for r in X.monthly if r["month"] == pm_lab), None)
        diag.append({"severity": "info", "topic": "AI 摘要",
                     "headline": f"上個月 AI 摘要（Google 搜尋結果最上面的 AI 回答）佔搜尋點擊 {fpc(X.lm_row['ai_click_share'])}"
                                 + (f"（前一個月 {fpc(pmr['ai_click_share'])}）" if pmr else "")
                                 + f"、佔曝光 {fpc(X.lm_row['ai_impr_share'])}",
                     "detail": f"AI 摘要點擊 {fnum(X.lm_row['ai_clicks'])}、曝光 {fnum(X.lm_row['ai_impr'])}，AI 摘要點閱率 {fpc(X.lm_row['ai_ctr'])}"
                               f"（全部搜尋 {fpc(pct(X.lm_row['total_clicks'], X.lm_row['total_impr']))}）；資料來自每月手動匯出的報表",
                     "anchor": "ai"})
    if c.get("gbp"):
        rv = (tables["gbp_reviews"]["rows"] or [None])[0]
        if rv:
            n_ = rv.get("unreplied_recent") or 0
            diag.append({"severity": "amber" if n_ else "green", "topic": "商家檔案評論",
                         "headline": f"近 {rv['recent_months']} 個月有 {n_} 則評論還沒回覆（其中 {rv['unreplied_recent_text']} 則有文字）"
                         if n_ else f"近 {rv['recent_months']} 個月的評論都已回覆",
                         "detail": f"{rv['recent_since']} 起共 {rv['recent_total']} 則評論；全部 {fnum(rv['total'])} 則、平均 {rv['avg_rating']} 星",
                         "anchor": "local"})
    top_a = [a for a in actions if a["priority"] == "高"]
    if actions:
        a0 = top_a[0] if top_a else actions[0]
        diag.append({"severity": "info", "topic": "優先行動",
                     "headline": f"優先行動清單共 {len(actions)} 項（高 {len(top_a)}、中 {sum(1 for a in actions if a['priority'] == '中')}、"
                                 f"低 {sum(1 for a in actions if a['priority'] == '低')}、先不動 {sum(1 for a in actions if a['priority'] == '先不動')}），"
                                 f"第一項：{a0['type']}－{a0['target']}",
                     "detail": f"{a0['problem']}；預估效益：{a0['est_basis']}",
                     "anchor": "actions"})
    diag.sort(key=lambda r: SEV[r["severity"]])
    for i, r in enumerate(diag, 1):
        r["rank"] = i
    out["diagnosis"] = diag

    # ════════ 9. events：趨勢圖標註 ════════
    out["events"] = sorted([{"date": e["date"], "label": e["label"], "kind": e.get("kind", "")}
                            for e in c.get("events", []) if e.get("site") == sid], key=lambda e: e["date"])

    for name, cols in INSIGHT_COLS.items():
        tables[name] = table(cols, out.get(name, []))
    ctx.say(f"改版新表：" + "、".join(f"{k} {len(tables[k]['rows'])}" for k in INSIGHT_COLS) +
            f"；click_bridge 起 {start_v}＋變化 {bsum}＝迄 {end_v}")


# ───────────────────────── 主流程 ─────────────────────────

def table(columns, rows):
    return {"columns": columns, "rows": [{k: r.get(k) for k in columns} for r in rows]}


def month_start_back(m, n):
    """m 是某月 1 日；往前 n 個月的 1 日。"""
    for _ in range(n):
        m = (m - datetime.timedelta(days=1)).replace(day=1)
    return m


def ndays(a, b):
    return (b - a).days + 1


def build(ctx, today):
    c, th = ctx.cfg, ctx.cfg["thresholds"]
    ctx.today = today
    P = c["periods"]
    site, dsite = c["gsc_site"], c["gsc_domain_site"]
    TD = datetime.timedelta
    # 完整日曆月：上個月＝最近一個已結束的月份
    lm_e = today.replace(day=1) - TD(days=1)
    lm_s = lm_e.replace(day=1)
    pm_e = lm_s - TD(days=1)
    pm_s = pm_e.replace(day=1)
    q_s, q_e = month_start_back(lm_s, P["query_months"] - 1), lm_e
    w_e = today - TD(days=P["lag_days"])
    # 歷史起點：有 history_start 就從那天起（月趨勢從所在月、週趨勢從之後第一個完整週）；沒有就退回固定 trend_weeks
    hist_s = d(P["history_start"]) if P.get("history_start") else None
    m_first = hist_s.replace(day=1) if hist_s else None
    n_weeks = ndays(hist_s, w_e) // 7 if hist_s else P["trend_weeks"]
    w_s = w_e - TD(days=n_weeks * 7 - 1)
    prelim = (today - lm_e).days < P["lag_days"]
    d_lm, d_pm = ndays(lm_s, lm_e), ndays(pm_s, pm_e)
    lm_label, pm_label = lm_s.strftime("%Y-%m"), pm_s.strftime("%Y-%m")
    ctx.say(f"執行日 {today}｜上個月 {lm_s}～{lm_e}（{d_lm} 天）｜前一個月 {pm_s}～{pm_e}（{d_pm} 天）｜"
            f"三個月 {q_s}～{q_e}｜週趨勢 {w_s}～{w_e}（{n_weeks} 週）｜"
            f"月趨勢 {m_first.strftime('%Y-%m') + '～' + lm_label if m_first else '無'}｜"
            f"上個月最後幾天是初步數字：{'是' if prelim else '否'}")

    ctx.progress(f"開始：上個月 {lm_label}（和 {pm_label} 比）")
    ai = load_ai_export(ctx, (q_s, q_e))
    # 逐頁 AI 匯出檔和本期查詢期間重疊的天數：不到「匯出檔天數與查詢期間天數較短者」的一半（例如只有半年前的匯出檔），
    # 逐頁 AI 數字不用來判斷本期；只匯出最近一個月或一天的檔，整段都在本期裡，照樣可用
    ai_overlap = max(0, (min(d(ai["end"]), q_e) - max(d(ai["start"]), q_s)).days + 1) if ai else 0
    ai_overlap_ok = bool(ai) and \
        ai_overlap >= AI_PAGE_MIN_OVERLAP * min(ndays(d(ai["start"]), d(ai["end"])), ndays(q_s, q_e))
    # 重疊夠之外，匯出檔的每日數列在本期查詢期間內也要有 AI 曝光：全是 0 時逐頁佔比其實來自其他月份，不用來判斷本期
    ai_q_impr = sum(v[1] for k, v in ai["daily"].items() if iso(q_s) <= k <= iso(q_e)) if ai else 0
    ai_cur = ai_overlap_ok and ai_q_impr > 0
    ai_skip_note = "" if ai_cur or not ai else (AI_PAGE_OVERLAP_NOTE if not ai_overlap_ok else AI_PAGE_NO_CUR_NOTE)
    # 逐頁佔比可用、但匯出檔期間延伸到本期查詢期間以外：卡片證據要註明佔比是匯出檔整段期間的數字
    ai_period_note = (f"逐頁佔比是匯出檔整段期間（{ai['start']}～{ai['end']}）的數字"
                      if ai_cur and (d(ai["start"]) < q_s or d(ai["end"]) > q_e) else "")
    if ai and not ai_cur:
        ctx.warn(f"{ai_skip_note}：改寫原因、加強導流（AI 摘要）與 AI 摘要行動卡都不用它",
                 f"逐頁匯出檔 {ai['file']}（{ai['start']}～{ai['end']}）和查詢期間 {q_s}～{q_e} 重疊 {ai_overlap} 天；"
                 f"每日數列在查詢期間內的全站 AI 曝光 {int(ai_q_impr)}")

    # ---------- GSC ----------
    ctx.progress("讀 Search Console")
    d_from = min(w_s, pm_s, d(ai["series_start"]) if ai else pm_s, m_first or pm_s)
    d_to = max(w_e, lm_e, d(ai["series_end"]) if ai else lm_e)
    dates = gsc_all(ctx, site, d_from, d_to, ["date"])
    by_date = {r["keys"][0]: r for r in dates}
    # Search Console 這個資源最早有資料的日期（晚於 d_from 代表資源較晚才建立／驗證）
    gsc_first = d(min(by_date)) if by_date else None
    if gsc_first and gsc_first > d_from:
        ctx.say(f"Search Console（{site}）在 {d_from}～{d_to} 之間最早有資料的日期是 {gsc_first}")
    cur_t, prev_t = site_totals(dates, lm_s, lm_e), site_totals(dates, pm_s, pm_e)
    ctx.say("GSC 上個月", cur_t, "前一個月", prev_t)
    pages_cur = page_table(gsc_all(ctx, site, lm_s, lm_e, ["page"]))
    pages_prev = page_table(gsc_all(ctx, site, pm_s, pm_e, ["page"]))
    pages_q = page_table(gsc_all(ctx, site, q_s, q_e, ["page"]))
    qp = qp_table(gsc_all(ctx, site, q_s, q_e, ["query", "page"]))
    qrows = gsc_all(ctx, site, q_s, q_e, ["query"])
    # 品牌字：優先用 GSC 的 brandedClassification；查詢層級拿不到的退回設定檔正則
    brand_api = {}
    try:
        for r in gsc_all(ctx, site, q_s, q_e, ["query", "brandedClassification"]):
            # 同一查詢偶爾兩種分類都有列：任一列判為品牌就算品牌
            brand_api[r["keys"][0]] = brand_api.get(r["keys"][0], False) or (r["keys"][1] == "BRANDED")
        bsplit = {tag: {r["keys"][0]: r for r in gsc_all(ctx, site, s0, e0, ["brandedClassification"])}
                  for tag, (s0, e0) in {"cur": (lm_s, lm_e), "prev": (pm_s, pm_e)}.items()}
    except Exception as e:  # 這個維度若被拒，不擋整支腳本；品牌拆分只用正則
        ctx.warn("Google 品牌分類（brandedClassification）查不到，品牌字只用設定檔 brand_regex 判斷", scrub(e)[:200])
        brand_api, bsplit = {}, None
    # Google 品牌分類最早有資料的日期（較晚才提供；網站沒達到 Google 的門檻時整段都是零列）。
    # KPI 與月趨勢共用：品牌分類要涵蓋這個月所有有搜尋資料的日子、而且這個月有回傳資料，才算「量得到」
    brand_first = None
    brand_days = set()   # 有品牌分類資料的日子（逐日比對用）
    if bsplit is not None:
        try:
            bd = [r["keys"][0] for r in gsc_all(ctx, site, m_first or pm_s, lm_e, ["date", "brandedClassification"])]
            brand_days = set(bd)
            brand_first = d(min(bd)) if bd else None
        except Exception as e:
            if re.search(r"HTTP 40[13]|憑證|credential|token", str(e), re.I):
                raise
            ctx.warn("Google 品牌分類的日期範圍查不到，品牌與非品牌拆分留空", scrub(e)[:200])
        ctx.say(f"Google 品牌分類最早有資料的日期：{brand_first}")
        if brand_first is None:
            ctx.warn("Google 沒有回傳品牌分類資料（網站可能還沒達到 Google 的門檻），品牌與非品牌拆分留空，其他照常")
    brand_rx = re.compile(c.get("brand_regex") or r"(?!x)x")

    def is_brand(q):
        """品牌字＝Google 判 BRANDED，或符合該站 brand_regex（聯集）。"""
        return bool(brand_api.get(q)) or bool(brand_rx.search(q))
    # 每月：Google 判非品牌、但符合品牌正則的查詢（要從非品牌合計扣掉）
    extra_brand = {"cur": [0, 0, set()], "prev": [0, 0, set()]}
    if c.get("brand_regex") and bsplit is not None:
        for tag, (s0, e0) in {"cur": (lm_s, lm_e), "prev": (pm_s, pm_e)}.items():
            # API 不允許品牌分類配查詢篩選，所以整月抓回來再在本機比對正則
            for r in gsc_all(ctx, site, s0, e0, ["query", "brandedClassification"]):
                if r["keys"][1] == "NON_BRANDED" and brand_rx.search(r["keys"][0]):
                    extra_brand[tag][0] += r["clicks"]
                    extra_brand[tag][1] += r["impressions"]
                    extra_brand[tag][2].add(r["keys"][0])
    # 主題分組（只有 group_by＝theme 的站）：設定檔 theme_sets，每組一個「詞家族」字典（主題名稱 → 正規表示式）
    themes = []
    if c.get("group_by") == "theme":
        for i, ts in enumerate(c.get("theme_sets") or []):
            fams = [(n, re.compile(pat)) for n, pat in (ts.get("families") or {}).items()]
            themes.append((str(i), ts.get("label") or f"主題組 {i + 1}", fams, ts.get("family_precedence") or []))
    modifiers = set(c.get("theme_modifier_families", []))

    def theme_of(q):
        """回傳 (主題名稱, 來源設定檔)。第一個非修飾詞家族為主；都沒有就（其他）。"""
        for fname, cname, fams, prec in themes:
            hit = [n for n, rx in fams if rx.search(q)]
            for pair in prec:
                if len(pair) == 2 and pair[0] in hit and pair[1] in hit:
                    hit.remove(pair[1])
            main = [h for h in hit if h not in modifiers]
            if main:
                return main[0], fname
        return "（其他）", ""
    dqp = qp_table(gsc_all(ctx, dsite, q_s, q_e, ["query", "page"]))
    ctx.say(f"GSC 三個月：頁面 {len(pages_q)}、查詢×頁面 {len(qp)}、查詢 {len(qrows)}；網域資源查詢×頁面 {len(dqp)}")

    # ---------- GA4 ----------
    ctx.progress("讀 GA4")
    conv = ctx.conv
    CN, CL = conv["name"], conv["label"]
    SS, SL, INB = c.get("sister_sessions"), c.get("sister_link"), c.get("inbound")
    tw = c["ga4_property"]
    sister_prop = (SS or {}).get("ga4_property")
    titles = {}
    # 標題：先用三個月，再用上個月覆蓋（改寫過的頁才會是新標題）
    for s0 in (q_s, lm_s):
        tv = defaultdict(int)
        for dd, m in ga4(ctx, tw, s0, lm_e, ["pagePath", "pageTitle"], ["screenPageViews"], tw_filter(ctx)):
            path = urllib.parse.unquote(dd[0])
            t = dd[1] or ""
            for suf in c.get("title_strip_suffixes", []):
                if t.endswith(suf):
                    t = t[: -len(suf)]
            if int(m[0]) > tv[path]:
                tv[path], titles[path] = int(m[0]), t.strip()

    def title(base):
        return titles.get(disp(ctx, base), "") if base.startswith(ctx.origin) else ""

    rx_ai = S("sessionSource", GA4_AI_SOURCE_REGEX, "PARTIAL_REGEXP")
    # 主要轉換事件（設定檔 conversion）：GA4 事件名稱＋連結網域（空字串＝這個事件全部都算）
    click = S("eventName", conv["ga4_event_name"])
    line = S("linkDomain", conv["link_domain_regex"], "PARTIAL_REGEXP") if conv.get("link_domain_regex") else None
    mode = c.get("traffic_mode", "destination")
    sfl = S("linkDomain", SL["link_domain_regex"], "PARTIAL_REGEXP") if SL else None
    sclick = S("eventName", (SL or {}).get("ga4_event_name") or "click")   # 點到姊妹站：預設用 GA4 的外連點擊 click
    gsrc = AND(S("hostName", SS["host"]), S("sessionSource", SS["source"]),
               S("sessionMedium", SS["medium"])) if sister_prop else None
    ga = {}
    for tag, (s0, e0) in {"cur": (lm_s, lm_e), "prev": (pm_s, pm_e)}.items():
        ai_rows = ga4(ctx, tw, s0, e0, ["sessionSource"], ["sessions"], tw_filter(ctx, rx_ai))
        line_rows = ga4(ctx, tw, s0, e0, ["pagePath", "linkUrl"], ["eventCount"], tw_filter(ctx, click, line))
        line_rows = [(dd, m) for dd, m in line_rows if ctx.conv_keep(dd[1])]
        s_rows = ga4(ctx, tw, s0, e0, ["pagePath"], ["eventCount"], tw_filter(ctx, sclick, sfl)) if sfl else []
        ss_rows = ga4(ctx, sister_prop, s0, e0, ["sessionSource"], ["sessions"], gsrc) if sister_prop else []
        inb_rows = ga4(ctx, tw, s0, e0, ["sessionSource", "sessionMedium"], ["sessions"],
                       tw_filter(ctx, S("sessionSource", INB["source_regex"], "PARTIAL_REGEXP"))) if INB else []
        ga[tag] = {"ai": sum(int(m[0]) for _, m in ai_rows), "ai_src": {dd[0]: int(m[0]) for dd, m in ai_rows},
                   "inbound": sum(int(m[0]) for _, m in inb_rows), "inb_rows": inb_rows,
                   "line": sum(int(m[0]) for _, m in line_rows), "line_rows": line_rows,
                   "sister": sum(int(m[0]) for _, m in s_rows), "sister_rows": s_rows,
                   "sister_sess": sum(int(m[0]) for _, m in ss_rows)}
    ctx.say("GA4 上個月", {k: v for k, v in ga["cur"].items() if not k.endswith("_rows")},
            "前一個月", {k: v for k, v in ga["prev"].items() if not k.endswith("_rows")})

    # ---------- GA4 歷史（history_start 起）：最早有資料的日期、逐月 AI 工作階段與轉換點擊 ----------
    def ymd(s):
        return datetime.date(int(s[:4]), int(s[4:6]), int(s[6:8]))

    def first_date(rows_):
        ds_ = sorted(dd[0] for dd, m in rows_ if int(m[0]) > 0)
        return ymd(ds_[0]) if ds_ else None
    ga4_first = click_first = line_first = line_start = None
    line_what = "GA4"
    hist_ai, hist_line = defaultdict(int), defaultdict(int)
    h0 = m_first or pm_s   # 沒有 history_start 時只看前一個月起（KPI 判斷量不量得到用）
    sess_date_rows = ga4(ctx, tw, h0, lm_e, ["date"], ["sessions"], tw_filter(ctx))
    ga4_first = first_date(sess_date_rows)
    sess_by_date = {ymd(dd[0]): int(m[0]) for dd, m in sess_date_rows}   # 逐日工作階段（月中才開始記錄轉換時當分母用）
    # 姊妹站自己的 GA4 逐日工作階段（只篩主機，和姊妹站年比的量測查詢同一種做法）：判斷姊妹站每個月量到哪一天，
    # 「從本站進到姊妹站」的日均除以姊妹站自己的可觀測天數（姊妹站只回傳到月中時，不能用整月天數稀釋）
    sister_dayset, sister_first = set(), None
    if sister_prop:
        s_date_rows = ga4(ctx, sister_prop, h0, lm_e, ["date"], ["sessions"], S("hostName", SS["host"]))
        sister_dayset = {ymd(dd[0]) for dd, m in s_date_rows if float(m[0]) > 0}
        sister_first = min(sister_dayset) if sister_dayset else None
    click_first = first_date(ga4(ctx, tw, h0, lm_e, ["date"], ["eventCount"], tw_filter(ctx, click)))
    for dd, m in ga4(ctx, tw, h0, lm_e, ["date", "linkUrl"], ["eventCount"], tw_filter(ctx, click, line)):
        if ctx.conv_keep(dd[1]) and int(m[0]) > 0:
            hist_line[dd[0][:6]] += int(m[0])
            line_first = min(line_first, ymd(dd[0])) if line_first else ymd(dd[0])
    if hist_s:
        for dd, m in ga4(ctx, tw, m_first, lm_e, ["yearMonth", "sessionSource"], ["sessions"], tw_filter(ctx, rx_ai)):
            hist_ai[dd[0]] += int(m[0])
    # 轉換點擊要「這個事件已在記錄」才算量得到；之前的月份是空值（無法量測），不是 0
    line_start = max(ga4_first, click_first) if ga4_first and click_first else None
    line_what = "GA4" if line_start == ga4_first else f"GA4 的 {conv['ga4_event_name']} 事件"
    ctx.say(f"GA4 歷史：{h0} 起最早有工作階段 {ga4_first}、最早有 {conv['ga4_event_name']} 事件 {click_first}、"
            f"最早有{sp(CL)} {line_first}")
    if ga4_first and not click_first:
        ctx.warn(f"GA4 從沒記錄到「{conv['ga4_event_name']}」事件（主要轉換可能還沒設定好或還沒發生），轉換點擊顯示為無法量測，其他照常")

    def cover(mm, me, start, what):
        """這個月 GA4（或某事件）量不量得到：回傳 (起算日或 None, 備註)。start 是 history 起最早有資料的日期。"""
        sp = " " if what[-1].isascii() else ""
        if start is None:
            return None, f"{what}{sp}沒有資料"
        if start > me:
            return None, f"{what}{sp}自 {start} 起才有資料"
        if start > mm:
            return start, f"{what}{sp}自 {start} 起才有資料，本月不滿整月（只有 {ndays(start, me)} 天）"
        return mm, ""

    def month_end(mm):
        return (mm.replace(day=28) + TD(days=4)).replace(day=1) - TD(days=1)

    # ── 「量得到」的共用判定（現況指標 KPI 與月趨勢都用這一套）：資料來源還沒開始記錄＝無法量測（None），不是 0 ──
    def brand_covered(mm, me):
        """品牌分類有沒有涵蓋這段期間「每一個」有搜尋資料的日子（逐日比對）。回傳 (是否涵蓋, 備註)。
        有任何一天有搜尋資料、卻沒有品牌分類資料（例如 Google 只分類到月中），這個月的品牌拆分就留空。"""
        gdays = {k for k in by_date if iso(mm) <= k <= iso(me)}
        if not gdays:
            return False, "這段期間沒有搜尋資料"
        missing = gdays - brand_days
        if missing:
            return False, f"Google 品牌分類缺 {len(missing)} 天（有搜尋資料的 {len(gdays)} 天裡）"
        return True, ""

    gap_rng = [(d(g["start"]), d(g["end"])) for g in c.get("ga4_gaps", []) if g.get("start") and g.get("end")]

    def gap_set(mm_, me_):
        """這段期間裡，設定檔 ga4_gaps 列為 GA4 停測的日子（重疊的只算一次；部分日子也算一整天）。"""
        days_ = set()
        for g0, g1 in gap_rng:
            a_, b_ = max(mm_, g0), min(me_, g1)
            days_.update(a_ + TD(days=i) for i in range((b_ - a_).days + 1)) if a_ <= b_ else None
        return days_

    def gap_days(mm_, me_):
        """這段期間裡，設定檔 ga4_gaps 列為 GA4 停測的天數。"""
        return len(gap_set(mm_, me_))

    def ga_cover(mm, me, start, what):
        """GA4 類的 cover：扣掉 ga4_gaps 的停測日子後一天都不剩，也算量不到（無法量測，不是 0）。"""
        s0, note_ = cover(mm, me, start, what)
        if s0 is not None and ndays(s0, me) - gap_days(s0, me) <= 0:
            return None, "整段都在設定檔 ga4_gaps 列的 GA4 停測期間，無法量測"
        return s0, note_

    def measured(start, mm, me, ga=False):
        return (ga_cover if ga else cover)(mm, me, start, "x")[0] is not None
    per = {"cur": (lm_s, lm_e), "prev": (pm_s, pm_e)}
    gsc_ok = {t: measured(gsc_first, *per[t]) for t in per}
    ga4_ok = {t: measured(ga4_first, *per[t], ga=True) for t in per}
    line_ok = {t: measured(line_start, *per[t], ga=True) for t in per}
    if SL and ((SL.get("ga4_event_name") or "click") != conv["ga4_event_name"]):
        s_first = first_date(ga4(ctx, tw, h0, lm_e, ["date"], ["eventCount"], tw_filter(ctx, sclick)))
        s_start = max(ga4_first, s_first) if ga4_first and s_first else None
    else:
        s_start = line_start
    sister_ok = {t: measured(s_start, *per[t], ga=True) for t in per}
    conv_ok = line_ok["cur"]   # 逐頁規則（加強導流、主題線、到達頁）用上個月量不量得到

    # ── 可觀測天數：日均一律除以「這個來源在那個月實際有資料的天數」（新建的資源不會被整月天數稀釋）。
    #    上個月或前一個月可觀測天數少於 periods.min_compare_days（預設 14），這個來源就不做月對月比較 ──
    min_cmp = max(1, int(P.get("min_compare_days", 14)))   # 至少 1，分母才不會是 0
    ctx.min_cmp = min_cmp

    od_raw, od_gap = {}, {}
    # 實際有資料的日子：Search Console 用按日期查詢的結果；GA4 類（工作階段、轉換點擊、點到姊妹站）用本站 GA4 逐日工作階段。
    # 月底缺資料（例如 Google 只回傳到 8 日）時，可觀測天數只算到最後有資料的那天，不用整月天數；中間零流量的日子照算
    gsc_dayset = {d(k) for k in by_date}
    ga4_dayset = {k for k, v in sess_by_date.items() if v > 0}

    def data_days(start, mm_, me_, ga=False, dayset=None, gaps=True):
        """這段期間裡、從最早有資料那天起到這個月最後一個有資料的日子為止的天數（GA4 類扣掉設定檔 ga4_gaps 列的停測日子）。
        中間沒有回傳的日子算量得到的 0（Google 不回傳零流量的日子）。回傳 (可觀測天數, 涵蓋天數, 停測天數)。
        dayset＝改用這組「有資料的日子」（例如姊妹站自己的 GA4）；gaps=False＝不扣本站設定檔的 ga4_gaps。"""
        s0_ = cover(mm_, me_, start, "x")[0]
        if s0_ is None:
            return 0, 0, 0
        days_src = dayset if dayset is not None else (ga4_dayset if ga else gsc_dayset)
        have = {x for x in days_src if s0_ <= x <= me_}
        if not have:
            return 0, 0, 0
        # 算「從起點到這個月最後一個有資料的日子」這整段，而不是有資料的日子數：
        # Google 不回傳沒有曝光／工作階段的日子，小網站中間的零流量日子仍是量得到的 0，不能從分母扣掉；
        # 只有月底之後完全沒回傳的那段（例如只回傳到 8 日）才當成資料不完整
        # 設定檔 ga4_gaps 列的停測日子是「已知量不到」，不是 Google 沒回傳：只有停測日「緊接著」最後有資料的日子
        # 連續往後時，範圍才延伸過這段連續的停測日（再整段扣掉）；中間隔著沒資料的日子就不延伸
        # （例如只回傳到 8 日、停測只列 30 日：9～29 日是缺資料的尾段，不能算成可觀測）
        known_gaps = gap_set(s0_, me_) if ga and gaps else set()
        last_ = max(have)
        while last_ + TD(days=1) in known_gaps:
            last_ += TD(days=1)
        span_ = {s0_ + TD(days=i) for i in range((last_ - s0_).days + 1)}
        gaps_ = known_gaps & span_
        return len(span_ - gaps_), len(span_), len(gaps_)

    def obs_pair(key, start, ga=False, **kw):
        """(上個月, 前一個月) 的可觀測天數＝從最早有資料的那天起、到這個來源在那個月最後一個有資料的日子為止的天數；
        GA4 類還要扣掉設定檔 ga4_gaps 列的停測日子。"""
        out_, raw_, gap_ = [], [], []
        for mm_, me_ in ((lm_s, lm_e), (pm_s, pm_e)):
            n_, r_, g_ = data_days(start, mm_, me_, ga, **kw)
            raw_.append(r_)
            gap_.append(g_)
            out_.append(n_)
        od_raw[key], od_gap[key] = tuple(raw_), tuple(gap_)
        return tuple(out_)
    od = {"gsc": obs_pair("gsc", gsc_first), "ga4": obs_pair("ga4", ga4_first, True),
          "line": obs_pair("line", line_start, True), "sister": obs_pair("sister", s_start, True), "cal": (d_lm, d_pm)}
    if sister_prop:   # 從本站進到姊妹站：用姊妹站自己的 GA4 量到哪一天（姊妹站沒有自己的 ga4_gaps，不扣停測）
        od["sister_sess"] = obs_pair("sister_sess", sister_first, dayset=sister_dayset, gaps=False)
    cmp_ok = {k: v[0] >= min_cmp and v[1] >= min_cmp for k, v in od.items()}
    for k_, name_ in (("gsc", "Search Console"), ("ga4", "GA4")) + ((("sister_sess", f"{sp(SS['label'])}的 GA4"),)
                                                                    if "sister_sess" in od else ()):
        if any(od_raw.get(k_, od[k_])) and not cmp_ok[k_]:
            gtxt = (f"（已扣掉設定檔 ga4_gaps 列的停測 {od_gap[k_][0]}／{od_gap[k_][1]} 天）"
                    if any(od_gap.get(k_, (0, 0))) else "")
            ctx.warn(f"{name_} 上個月或前一個月的資料不完整（少於 {min_cmp} 天），這個來源不做月對月比較",
                     f"可觀測天數 上個月 {od[k_][0]}、前一個月 {od[k_][1]}{gtxt}")

    def gap_notes(mm, me):
        return [g["note"] for g in c.get("ga4_gaps", []) if d(g["start"]) <= me and d(g["end"]) >= mm]

    # ---------- AI 匯出檔：最新一份的期間（逐頁對照用）----------
    ai_period_pages = None
    if ai:
        ai_period_pages = page_table(gsc_all(ctx, site, d(ai["start"]), d(ai["end"]), ["page"]))

    def ai_of(base):
        """這頁在匯出檔期間的 AI 數字。網頁工作表沒列出的頁：表沒達列數上限＝0（整份都列出來了）；
        達到上限＝None（無法核對，可能只是被截掉），依賴這些值的判斷不能當 0 用。
        匯出表有 AI 曝光、同期間 Search Console 逐頁結果卻沒有這頁（或曝光 0）：AI 曝光是搜尋曝光的一部分，
        所以是逐頁資料缺漏（Google 按頁查詢可能省略資料），不是真 0：保留 AI 數字，該頁整體數字與 AI 佔比＝None（無法核對）。"""
        if not ai:
            return None
        p = ai_period_pages.get(base, {"clicks": 0, "impr": 0})
        if base not in ai["pages"] and ai["page_capped"]:
            return {"ai_clicks": None, "ai_impr": None, "page_clicks": p["clicks"], "page_impr": p["impr"],
                    "ai_ctr": None, "ai_impr_share": None, "ai_click_share": None, "unlisted": True}
        ac, aimp = ai["pages"].get(base, [0.0, 0.0])
        if aimp > 0 and (base not in ai_period_pages or p["impr"] <= 0):
            return {"ai_clicks": int(ac), "ai_impr": int(aimp), "page_clicks": None, "page_impr": None,
                    "ai_ctr": pct(ac, aimp), "ai_impr_share": None, "ai_click_share": None, "gsc_missing": True}
        return {"ai_clicks": int(ac), "ai_impr": int(aimp), "page_clicks": p["clicks"], "page_impr": p["impr"],
                "ai_ctr": pct(ac, aimp), "ai_impr_share": pct(aimp, p["impr"], 1),
                "ai_click_share": pct(ac, p["clicks"], 1)}

    pats = [(re.compile(x["regex"]), x) for x in c.get("page_note_patterns", [])]

    def note_path(path):
        """明確列在 page_notes 的頁優先；其次比對 page_note_patterns（解碼後的路徑）。"""
        if path in c.get("page_notes", {}):
            return c["page_notes"][path]
        for rx, x in pats:
            if rx.search(path):
                return x
        return None

    def note(base):
        return note_path(disp(ctx, base)) if base.startswith(ctx.origin) else None

    def nfields(n):
        return {"status": n["status"] if n else "", "note": n["note"] if n else "",
                "demote": "是" if n and n.get("demote") else ""}

    def demote_sort(rows_):
        rows_.sort(key=lambda r: 1 if r.get("demote") else 0)   # 穩定排序：降級的移到最後
        return rows_

    def ndemoted(rows_):
        return sum(1 for r in rows_ if r.get("demote"))

    tables, counts = {}, []

    # ---------- 機器查詢（三個月）----------
    tb = th["bot"]
    known = set(c.get("known_bot_queries", []))
    home = set(x.lower() for x in (c.get("bot_home_countries") or ["twn", "hkg"]))
    cand = sorted([r for r in qrows if r["impressions"] >= tb["min_impr"] and r["clicks"] <= tb["max_clicks"]],
                  key=lambda r: -r["impressions"])[: tb["max_candidates"]]
    bots = []
    for r in cand:
        q = r["keys"][0]
        cr = gsc_all(ctx, site, q_s, q_e, ["country"],
                     filters=[{"dimension": "query", "operator": "equals", "expression": q}])
        tot = sum(x["impressions"] for x in cr) or 1
        twhk = sum(x["impressions"] for x in cr if x["keys"][0] in home)
        top = sorted(cr, key=lambda x: -x["impressions"])[:4]
        share = twhk / tot
        if share < tb["tw_hk_share_max"] or q in known:
            bots.append({"query": q, "impr": int(r["impressions"]), "clicks": int(r["clicks"]),
                         "tw_hk_share": round(share * 100, 1),
                         "top_countries": "、".join(f"{x['keys'][0].upper()} {x['impressions']:,}" for x in top),
                         "known": "是" if q in known else ""})
    bot_q = {b["query"] for b in bots} | known
    tables["alert_bot"] = table(["query", "impr", "clicks", "tw_hk_share", "top_countries", "known"], bots)
    counts.append(("alert_bot", "疑似機器查詢", len(bots), 0))

    # ---------- 排名前面但點閱率特別低的查詢（查詢期間）----------
    # 排名、曝光、點閱率都來自一般搜尋，分辨不出是 AI 摘要、精選摘要、地圖包還是其他版面吃掉點擊，所以只是「待查的版面訊號」。
    # 這些詞是離群值：預設不算進「本站同排名點閱率」的基準（thresholds.ai_cited.exclude_from_baseline 可關掉），
    # 但不會因此把頁面從改寫候選拿掉，只在候選卡上標註。
    ta = th["ai_cited"]
    top_page = {}
    for a in sorted(qp, key=lambda a: -a["impr"]):
        top_page.setdefault(a["q"], a["page"])
    cited = []
    for r in qrows:
        q = r["keys"][0]
        if q in bot_q:
            continue
        if r["position"] <= ta["max_pos"] and r["ctr"] < ta["max_ctr"] and r["impressions"] >= ta["min_impr"]:
            tp = top_page.get(q)
            cited.append({"query": q, "impr": int(r["impressions"]), "clicks": int(r["clicks"]),
                          "ctr": pct(r["clicks"], r["impressions"]), "pos": r1(r["position"]),
                          "page": disp(ctx, tp) if tp else ""})
    cited.sort(key=lambda x: -x["impr"])
    cited_q = {x["query"] for x in cited}
    base_excl = cited_q if ta.get("exclude_from_baseline", True) else set()   # 從同排名點閱率基準排除的詞
    tables["alert_aicited"] = table(["query", "impr", "clicks", "ctr", "pos", "page"], cited[: ta["max_rows"]])
    counts.append(("alert_aicited", "排名前面但點閱率特別低（可能被搜尋結果版面吃掉點擊）", len(cited), 0))

    # ---------- 本站同排名點閱率 ----------
    bucket = defaultdict(lambda: [0, 0])
    for a in qp:
        if a["q"] in bot_q or a["q"] in base_excl or a["pos"] is None or a["pos"] > 10.5 or is_brand(a["q"]):
            continue
        b = min(10, max(1, round(a["pos"])))
        bucket[b][0] += a["clicks"]
        bucket[b][1] += a["impr"]
    bctr = {b: (v[0] / v[1] if v[1] else 0.0) for b, v in bucket.items()}
    tables["bucket_ctr"] = table(["bucket", "clicks", "impr", "ctr"],
                                 [{"bucket": b, "clicks": bucket[b][0], "impr": bucket[b][1],
                                   "ctr": pct(bucket[b][0], bucket[b][1])} for b in range(1, 11)])

    # ---------- 分組：group_by＝page 以頁面、theme 以主題（theme_sets）；只看非品牌查詢 ----------
    group_by = c.get("group_by", "page")
    theme_notes = {str(i): ts["note"] for i, ts in enumerate(c.get("theme_sets") or []) if ts.get("note")}
    other_rx = re.compile(c["other_specialty_regex"]) if c.get("other_specialty_regex") else None
    camp_label = {}
    for fname, cname, _, _ in themes:
        camp_label[fname] = cname
    nb = [a for a in qp if not is_brand(a["q"]) and a["q"] not in bot_q]

    def gkey(a):
        if group_by == "theme" and other_rx and other_rx.search(a["q"]):
            return "其他科別大詞"
        if group_by == "theme":
            t, f = theme_of(a["q"])
            return f"{t}〔{camp_label[f]}〕" if f else t
        return a["page"]

    def gnote(key, rows_):
        """頁面備註，或主題組的備註（theme_sets[].note）；其他科別大詞改成交給負責人決定。"""
        if group_by == "theme" and key == "其他科別大詞":
            return {"status": "其他科別", "note": "查詢含其他科別的大詞（設定檔 other_specialty_regex）。",
                    "direction_override": c.get("other_specialty_direction") or "是否經營由負責人決定"}
        if group_by == "theme":
            fname = next((theme_of(a["q"])[1] for a in rows_ if theme_of(a["q"])[1]), "")
            n = theme_notes.get(fname)
            if n:
                return n
            return None
        return note(key)

    def gdisp(key):
        return key if group_by == "theme" else disp(ctx, key)

    def gtitle(key, rows_):
        return key if group_by == "theme" else title(key)

    def gmain(key, rows_):
        if group_by == "theme" and rows_:
            return disp(ctx, max(rows_, key=lambda a: a["impr"])["page"])
        return ""

    def qtext(a, with_page):
        return (f"{a['q']}（排名 {a['pos']:.1f}、曝光 {a['impr']:,}、點擊 {a['clicks']}"
                f"{'、排名前面但點閱率特別低（可能是版面）' if a['q'] in cited_q else ''}{'、頁面 ' + disp(ctx, a['page']) if with_page else ''}）")

    # ---------- 改寫候選（三個月）----------
    tr = th["rewrite"]
    groups = defaultdict(list)
    for a in nb:
        groups[gkey(a)].append(a)
    rewrite = []
    for key, allrows in groups.items():
        g_impr = sum(a["impr"] for a in allrows)
        g_pos = sum(a["posw"] for a in allrows) / g_impr if g_impr else None
        if group_by == "page":   # 頁面層級的曝光與排名用頁面報表（不含查詢匿名化的落差）
            pg = pages_q.get(key)
            if pg:
                g_impr, g_pos = pg["impr"], pg["pos"]
        if g_impr < tr["min_page_impr"] or g_pos is None or g_pos > tr["max_page_position"]:
            continue
        rows = [a for a in allrows if a["pos"] is not None and a["pos"] <= 10.5]   # 排名前面點閱率特低的詞也算（不拿掉頁面）
        own = defaultdict(lambda: [0, 0])
        for a in rows:
            if a["q"] in base_excl:   # 只扣掉有算進基準的詞，留一（leave-one-out）才對得上
                continue
            b = min(10, max(1, round(a["pos"])))
            own[b][0] += a["clicks"]
            own[b][1] += a["impr"]

        def loo(b):
            ci, ii = bucket[b][0] - own[b][0], bucket[b][1] - own[b][1]
            return ci / ii if ii > 0 else bctr.get(b, 0)
        exp_c = sum(a["impr"] * loo(min(10, max(1, round(a["pos"])))) for a in rows)
        act_c = sum(a["clicks"] for a in rows)
        cov_i = sum(a["impr"] for a in rows)
        if exp_c <= 0:
            continue
        ratio, missing = act_c / exp_c, exp_c - act_c
        if ratio > tr["ctr_ratio_max"] or missing < tr["min_missing_clicks"]:
            continue
        tq = sorted(allrows, key=lambda a: -a["impr"])
        main_page = key if group_by == "page" else tq[0]["page"]
        aiinfo = ai_of(main_page) if ai_cur else None   # 匯出檔期間大半不在本期：不用它判斷本期的改寫原因
        if aiinfo and aiinfo["ai_impr_share"] is not None and aiinfo["ai_impr_share"] >= tr["ai_impr_share_min"] * 100 \
                and (aiinfo["ai_ctr"] or 0) < tr["ai_ctr_max"] * 100:
            reason, direction = "AI 摘要已回答", "首屏加結論與下一步入口；不是標題問題，先別改標題"
        elif tq and tq[0]["pos"] <= tr["serp_check_max_pos"] and tq[0]["impr"] >= tr["serp_check_min_impr"] \
                and tq[0]["impr"] > 0 and tq[0]["clicks"] / tq[0]["impr"] < tr["serp_check_max_ctr"]:
            reason, direction = "要看搜尋結果頁版面（需人工截圖）", "先截圖看該詞的搜尋結果頁，再決定要不要動標題"
        else:
            reason, direction = "標題／描述可能不合搜尋意圖", f"檢查標題是否符合搜尋意圖；補{ctx.labels['decision_hint']}"
        n = gnote(key, allrows)
        rewrite.append({
            "page": gdisp(key), "title": gtitle(key, allrows), "main_page": gmain(key, allrows), "impr": g_impr,
            "clicks": sum(a["clicks"] for a in allrows) if group_by == "theme" else pages_q[key]["clicks"],
            "ctr": None, "pos": r1(g_pos),
            "exp_ctr": pct(exp_c, cov_i), "act_ctr": pct(act_c, cov_i), "missing": round(missing),
            "covered_share": pct(cov_i, g_impr, 0),
            "ai_impr_share": aiinfo["ai_impr_share"] if aiinfo else None,
            "ai_ctr": aiinfo["ai_ctr"] if aiinfo else None,
            "reason": reason,
            "direction": (n["direction_override"] if n and n.get("direction_override") else direction) +
                         ("；部分查詢排名前面但點閱率特別低，可能是搜尋結果版面因素（AI 摘要、精選摘要、地圖包等），先實際搜尋確認"
                          if any(a["q"] in cited_q for a in tq[: tr["top_queries"]]) else "") +
                         (f"；AI 摘要佔比無法核對（{AI_PAGE_CAP_NOTE}），沒有排除 AI 摘要的影響"
                          if aiinfo and aiinfo.get("unlisted") else "") +
                         ("；AI 摘要佔比無法核對（同期間 Search Console 逐頁結果沒有這頁的曝光），沒有排除 AI 摘要的影響"
                          if aiinfo and aiinfo.get("gsc_missing") else "") +
                         (f"；{ai_skip_note}，沒有排除 AI 摘要的影響" if ai and not ai_cur else ""),
            "ai_period_note": ai_period_note if aiinfo and aiinfo["ai_impr_share"] is not None else "",
            **nfields(n),
            "queries": "；".join(qtext(a, group_by == "theme") for a in tq[: tr["top_queries"]])})
    for r in rewrite:
        r["ctr"] = pct(r["clicks"], r["impr"])
    rewrite.sort(key=lambda x: -x["missing"])
    demote_sort(rewrite)
    tables["rec_rewrite"] = table(["page", "title", "main_page", "impr", "clicks", "ctr", "pos", "exp_ctr", "act_ctr", "missing",
                                   "covered_share", "ai_impr_share", "ai_ctr", "ai_period_note", "reason", "direction",
                                   "status", "note", "queries", "demote"], rewrite)
    counts.append(("rec_rewrite", "改寫候選（提高點閱）", len(rewrite), ndemoted(rewrite)))

    # ---------- 提高曝光（三個月，非品牌）----------
    ti = th["raise_impr"]
    grp = defaultdict(list)
    for a in nb:
        if a["pos"] is not None and ti["pos_min"] <= a["pos"] <= ti["pos_max"] and a["impr"] >= ti["min_impr"]:
            grp[gkey(a)].append(a)
    raise_rows = []
    for key, lst in grp.items():
        lst.sort(key=lambda a: -a["impr"])
        n = gnote(key, lst)
        raise_rows.append({
            "page": gdisp(key), "title": gtitle(key, lst), "main_page": gmain(key, lst), "n_queries": len(lst),
            "impr": sum(a["impr"] for a in lst), "clicks": sum(a["clicks"] for a in lst),
            "queries": "；".join(qtext(a, group_by == "theme") for a in lst[: ti["top_queries"]]),
            "direction": n["direction_override"] if n and n.get("direction_override") else "補強內容與內部連結",
            **nfields(n)})
    raise_rows.sort(key=lambda x: -x["impr"])
    demote_sort(raise_rows)
    counts.append(("rec_impr", "提高曝光", len(raise_rows), ndemoted(raise_rows)))
    tables["rec_impr"] = table(["page", "title", "main_page", "n_queries", "impr", "clicks", "queries", "direction", "status",
                                "note", "demote"], raise_rows[: ti["max_rows"]])

    # ---------- 全站工作階段（按站計算，和 GA4 流量總覽同一份查詢）----------
    by_month_ga = {dd[0]: [float(x) for x in m] for dd, m in ga4(
        ctx, tw, m_first or pm_s, lm_e, ["yearMonth"],
        ["sessions", "totalUsers", "newUsers", "engagedSessions", "userEngagementDuration"], tw_filter(ctx))}

    def conv_sessions(mm, me):
        """轉換率的分母＝轉換事件量得到的日子裡的工作階段。整月都量得到：整月工作階段（和 GA4 流量總覽同一個數）；
        月中才開始記錄：只加開始記錄那天起的逐日工作階段（不然開始前的工作階段會把轉換率稀釋）。量不到回傳 None。"""
        s0 = ga_cover(mm, me, line_start, "x")[0]
        if s0 is None:
            return None
        if s0 == mm:
            return int(by_month_ga.get(mm.strftime("%Y%m"), [0])[0])
        return sum(v for k, v in sess_by_date.items() if s0 <= k <= me)
    line_sess = {"cur": conv_sessions(lm_s, lm_e), "prev": conv_sessions(pm_s, pm_e)}
    # 全站轉換率＝上個月轉換點擊 ÷ 轉換量得到的日子裡、按站計算的工作階段（和健檢的轉換點擊率相同）。
    # 不能用各頁工作階段加總當分母：同一次造訪看了兩頁會被算兩次，全站率會被低估。
    site_rate = (ga["cur"]["line"] / line_sess["cur"]) if conv_ok and line_sess["cur"] else None

    # ---------- 加強導流（GA4 上個月）----------
    tt = th["traffic"]

    def page_sessions(start):
        sessions = defaultdict(int)
        for dd, m in ga4(ctx, tw, start, lm_e, ["pagePath"], ["sessions"], tw_filter(ctx)):
            sessions[urllib.parse.unquote(dd[0])] += int(m[0])
        return sessions

    sess = page_sessions(lm_s)
    conv_page_sessions = {}
    if conv_ok:
        conv_page_sessions = page_sessions(line_start) if line_start > lm_s else sess
    lpg, spg = defaultdict(int), defaultdict(int)   # 逐頁：轉換點擊、點到姊妹站
    for dd, m in ga["cur"]["line_rows"]:
        lpg[urllib.parse.unquote(dd[0])] += int(m[0])
    for dd, m in ga["cur"]["sister_rows"]:
        spg[urllib.parse.unquote(dd[0])] += int(m[0])
    traffic = []
    traffic_ok = conv_ok and (not SL or mode != "source" or sister_ok["cur"]) and (mode == "source" or site_rate is not None)
    if not traffic_ok:
        ctx.say("加強導流（逐頁）不產生：上個月的轉換點擊（或姊妹站點擊）量不到，無法確認是零")
    for path, s_ in conv_page_sessions.items():
        if s_ < tt["min_sessions"] or s_ <= 0 or not traffic_ok:
            continue
        rate = lpg[path] / s_
        if mode == "source":
            hit = lpg[path] + spg[path] == 0
            direction = c.get("traffic_direction_text") or "首屏加結論與下一步入口"
        else:
            hit = rate < site_rate * tt.get("line_rate_ratio_max", 0.5)
            direction = c.get("traffic_direction_text") or f"確認首屏與頁尾都有清楚的{sp(CN)}入口"
        if hit:
            n = note_path(path)
            if n and n.get("direction_override"):
                direction = n["direction_override"]
            traffic.append({"page": path, "title": titles.get(path, ""), "sessions": s_, "line_clicks": lpg[path],
                            "line_rate": round(rate * 100, 2) if mode == "destination" else None,
                            "site_line_rate": round(site_rate * 100, 2) if mode == "destination" else None,
                            "sister_clicks": spg[path], "direction": direction, **nfields(n)})
    traffic.sort(key=lambda x: -x["sessions"])
    demote_sort(traffic)
    counts.append(("rec_traffic", (f"加強導流：有人看、沒人點{sp(CN).rstrip()}" + (f"／{SL['label']}" if SL else ""))
                   if mode == "source" else f"加強導流：工作階段多、{CL}率偏低", len(traffic), ndemoted(traffic)))
    tables["rec_traffic"] = table(["page", "title", "sessions", "line_clicks", "line_rate", "site_line_rate",
                                   "sister_clicks", "direction", "status", "note", "demote"], traffic[: tt["max_rows"]])
    tables["line_pages"] = table(["page", "title", "line_clicks", "sister_clicks", "sessions"], sorted(
        [{"page": p, "title": titles.get(p, ""), "line_clicks": lpg[p] if conv_ok else None,
          "sister_clicks": spg[p] if sister_ok["cur"] else None, "sessions": sess.get(p, 0)}
         for p in set(lpg) | set(spg)],
        key=lambda x: (-((x["line_clicks"] or 0) + (x["sister_clicks"] or 0)), -(x["line_clicks"] or 0), -x["sessions"], x["page"]))[:15])
    # 從姊妹站轉入（設定檔 inbound）與逐月轉換點擊（traffic_mode＝destination）
    inbound = defaultdict(lambda: [0, 0])
    for tag, i in (("cur", 0), ("prev", 1)):
        for dd, m in ga[tag]["inb_rows"]:
            inbound[f"{dd[0]} / {dd[1]}"][i] += int(m[0])
    tables["inbound"] = table(["source", "sessions_cur", "sessions_prev"],
                              sorted([{"source": k, "sessions_cur": v[0], "sessions_prev": v[1]} for k, v in inbound.items()],
                                     key=lambda x: -x["sessions_cur"]))
    lm_rows = []
    if mode == "destination":
        # 天數和現況指標同一套 data_days()：轉換類從轉換事件開始記錄那天（line_start）起，GA4 類規則
        # （算到這個月最後一個有資料的日子，中間沒回傳的日子是量得到的 0；停測日只在緊接最後有資料日時延伸並扣除）
        l_start, l_days = line_start, None
        if hist_s:   # 從 history_start 所在月起；用上面 GA4 歷史那次查詢（日期×連結）按月加總
            m0, bym = m_first, hist_line
        else:        # 沒有 history_start：退回 line_months_back 個月
            m0 = month_start_back(lm_s, c.get("line_months_back", 6) - 1)
            rows_ = ga4(ctx, tw, m0, lm_e, ["yearMonth", "linkUrl"], ["eventCount"], tw_filter(ctx, click, line))
            bym = defaultdict(int)
            for dd, m in rows_:
                if ctx.conv_keep(dd[1]):
                    bym[dd[0]] += int(m[0])
            if m0 < h0:   # 前一個月以前的月份：上面的逐日工作階段只從前一個月起，另外抓這幾個月的逐日資料判斷量到哪一天
                b_rows = ga4(ctx, tw, m0, lm_e, ["date"], ["sessions"], tw_filter(ctx))
                b_first = first_date(b_rows)
                c_first = first_date(ga4(ctx, tw, m0, lm_e, ["date"], ["eventCount"], tw_filter(ctx, click)))
                l_start = max(b_first, c_first) if b_first and c_first else None
                l_days = {ymd(dd[0]) for dd, m in b_rows if int(m[0]) > 0}
        mm = m0
        while mm <= lm_s:
            k = mm.strftime("%Y%m")
            me = month_end(mm)
            # 前一個月起和現況指標完全相同（line_start＋本站逐日工作階段）；更早的月份（沒有 history_start 時）用上面另抓的逐日資料
            old_ = l_days is not None and mm < h0
            st_ = l_start if old_ else line_start
            cs, cnote = ga_cover(mm, me, st_, line_what)
            gap = ([cnote] if cnote else []) + gap_notes(mm, me)
            n_ = data_days(st_, mm, me, True, dayset=l_days if old_ else None)[0] if cs else 0
            v_ = bym.get(k, 0) if cs and n_ > 0 else None   # 一天都量不到＝無法量測（不是 0）
            if cs and n_ == 0:
                gap.append("這個月 GA4 沒有回傳任何一天的資料，無法量測")
            elif cs and n_ < ndays(cs, me):
                gap.append(f"這個月只有 {n_} 天有資料（不完整）")
            lm_rows.append({"month": mm.strftime("%Y-%m"), "line_clicks": v_, "days": n_,
                            "daily": round(v_ / n_, 2) if v_ is not None and n_ > 0 else None, "gap_note": "；".join(gap)})
            mm = month_end(mm) + TD(days=1)
    tables["line_monthly"] = table(["month", "line_clicks", "days", "daily", "gap_note"], lm_rows)
    ai_heavy = []
    if ai_cur:   # 匯出檔期間大半不在本期：不出本期的「加強導流（AI 摘要）」建議
        for base, (ac, aimp) in ai["pages"].items():
            inf = ai_of(base)
            # 逐頁搜尋點擊缺資料（page_clicks 是 None）：AI 佔點擊無法核對，不列
            if (inf["page_clicks"] or 0) > 0 and inf["page_clicks"] >= tt["min_gsc_clicks"] \
                    and ac / inf["page_clicks"] >= tt["ai_click_share_min"]:
                ai_heavy.append({"page": disp(ctx, base), "title": title(base), "page_clicks": inf["page_clicks"],
                                 "ai_clicks": int(ac), "ai_click_share": inf["ai_click_share"],
                                 "direction": (note(base) or {}).get("direction_override") or
                                 c.get("traffic_ai_direction_text") or "首屏先給結論，接著放下一步入口", **nfields(note(base))})
    ai_heavy.sort(key=lambda x: -x["ai_clicks"])
    demote_sort(ai_heavy)
    counts.append(("rec_traffic_ai", "加強導流：搜尋點擊一半以上來自 AI 摘要", len(ai_heavy), ndemoted(ai_heavy)))
    tables["rec_traffic_ai"] = table(["page", "title", "page_clicks", "ai_clicks", "ai_click_share", "direction",
                                      "status", "note", "demote"], ai_heavy[: tt["max_rows"]])

    # ---------- 推定「可能是需求變少」前要先查證：流失的主要查詢有沒有轉到別的網址、這些查詢的自家合計曝光有沒有一起變少 ----------
    td = th["decline"]
    qp_m = {"lm": qp_table(gsc_all(ctx, site, lm_s, lm_e, ["query", "page"])),   # insights 也用這兩份（不重抓）
            "pm": qp_table(gsc_all(ctx, site, pm_s, pm_e, ["query", "page"]))}
    page_q = {"lm": defaultdict(dict), "pm": defaultdict(dict)}
    qp_impr = {"lm": defaultdict(int), "pm": defaultdict(int)}   # 同月「查詢×頁面」裡這頁的曝光合計（判斷逐頁結果是不是漏列）
    for tag_ in ("lm", "pm"):
        for a in qp_m[tag_]:
            page_q[tag_][a["page"]][a["q"]] = a["impr"]
            qp_impr[tag_][a["page"]] += a["impr"]

    def zero_impr_cause(base):
        """上個月逐頁結果沒有這頁的曝光時的判因：同月「查詢×頁面」這頁仍有曝光＝逐頁資料漏列（不是歸零）；
        兩邊都沒有曝光才是曝光歸零。只用已經抓到的資料，不新增查詢。"""
        return LISTING_GAP_CAUSE if qp_impr["lm"].get(base, 0) > 0 else ZERO_IMPR_CAUSE
    q_cache, v_cache = {}, {}
    v_top = int(td.get("verify_top_queries", 5))
    v_max = int(td.get("verify_max_queries", 100))

    def q_by_url(q):
        """這個查詢在 gsc_domain_site（含同站其他網址與姊妹站）各網址的日均曝光：{網址: [上個月, 前一個月]}。"""
        if q not in q_cache:
            agg_ = defaultdict(lambda: [0, 0])
            for r in gsc_all(ctx, dsite, pm_s, lm_e, ["date", "page"],
                             filters=[{"dimension": "query", "operator": "equals", "expression": q}]):
                b_, anc = norm(r["keys"][1])
                if anc:
                    continue   # 錨點列不算曝光（和查詢層同一套）
                agg_[b_][0 if r["keys"][0] >= iso(lm_s) else 1] += r["impressions"]
            q_cache[q] = {u: (v[0] / od["gsc"][0], v[1] / od["gsc"][1]) for u, v in agg_.items()}
        return q_cache[q]

    def demand_verdict(base, pc, pp):
        """這頁「曝光減少、排名沒退」：要有證據才推定「可能是需求變少」。回傳 (判因, 判斷依據)。
        ①流失最多的幾個查詢（Search Console 有列出的），在同站其他網址或姊妹站（gsc_domain_site）的曝光增加了
          ＝曝光轉到其他網址；②這些查詢在所有自家網址合計的曝光也確實減少，而且看得到的查詢足以說明這頁的曝光減少
          ＝推定可能是需求變少（只是推定：也可能是本站在部分搜尋結果版面消失，要人工用搜尋趨勢確認）；
        ③其他（證據不足）＝曝光下降、原因待查，不自動擱置。"""
        if base in v_cache:
            return v_cache[base]
        ol, op_ = od["gsc"]
        lost = []
        for q in set(page_q["pm"].get(base, {})) | set(page_q["lm"].get(base, {})):
            dq = page_q["pm"].get(base, {}).get(q, 0) / op_ - page_q["lm"].get(base, {}).get(q, 0) / ol
            if dq > 0:
                lost.append((dq, q))
        lost.sort(key=lambda x: (-x[0], x[1]))
        top = lost[:v_top]
        page_drop = pp["impr"] / op_ - pc["impr"] / ol
        vis = sum(x for x, _ in top)            # 拿來查證的幾個查詢流失的曝光
        vis_all = sum(x for x, _ in lost)       # 所有看得到的查詢流失的曝光（其餘在 Google 沒列出的查詢裡）
        qtxt = qlist_(q for _, q in top[:3])
        if not top:
            res = (UNSURE_CAUSE, "這頁減少的曝光都在 Google 沒有列出的查詢（隱私保護），無法確認是搜尋需求變少還是轉到別的網址")
        elif len(q_cache) + sum(1 for _, q in top if q not in q_cache) > v_max:
            res = (UNSURE_CAUSE, f"這次要查證的查詢太多（超過 decline.verify_max_queries＝{v_max}），這頁沒有查證")
        else:
            moved, tl, tp_ = 0.0, 0.0, 0.0
            recv = defaultdict(float)
            for lq, q in top:
                gain = 0.0
                for u, (l_, p_) in q_by_url(q).items():
                    tl += l_
                    tp_ += p_
                    if u != base and l_ > p_:
                        gain += l_ - p_
                        recv[u] += min(l_ - p_, lq)
                moved += min(lq, gain)
            cov = min(1.0, vis_all / page_drop) if page_drop > 0 else 0.0   # 看得到的查詢說明了多少曝光減少
            ev_min = float(td.get("evidence_min_share", 0.3))
            moved_share = moved / page_drop if page_drop > 0 else 1.0   # 接手的曝光說明了這頁整體流失的多少
            rl = sorted(recv.items(), key=lambda x: -x[1])[:3]
            to_txt = "、".join(f"{re.sub(r'^https?://', '', u)}（日均 +{g:.1f}）" for u, g in rl)
            if moved > 0 and moved >= float(td.get("transfer_min_share", 0.3)) * vis and moved >= ev_min * page_drop:
                res = (TRANSFER_CAUSE,
                       f"流失最多的查詢（{qtxt}）日均少了約 {vis:.1f} 次曝光，其中約 {moved:.1f} 次出現在其他網址："
                       + to_txt + f"；接手的曝光說明了這頁流失的 {min(1.0, moved_share) * 100:.0f}%")
            elif moved > 0 and moved >= float(td.get("transfer_min_share", 0.3)) * vis:
                # 抽查的查詢確實有被接走，但接走的量和整頁流失比起來太小：不能說這頁的曝光是轉到其他網址（不標成要先查的轉移）
                res = (UNSURE_CAUSE,
                       f"流失最多的查詢（{qtxt}）有約 {moved:.1f} 次日均曝光出現在其他網址（{to_txt}），"
                       f"但接手的曝光只說明這頁流失的 {moved_share * 100:.0f}%"
                       f"（這頁日均曝光少了約 {page_drop:.1f} 次），其餘原因待查")
            elif cov >= float(td.get("evidence_min_share", 0.3)) and tp_ > 0 \
                    and (tp_ - tl) / tp_ >= td["impr_drop_pct"]:
                res = (DEMAND_CAUSE,
                       f"流失最多的查詢（{qtxt}）在所有自家網址合計的日均曝光也從 {tp_:.1f} 降到 {tl:.1f}"
                       f"（{fsg(chg(tl, tp_))}%），沒有轉到別的網址；看得到的查詢說明了這頁曝光減少的 {cov * 100:.0f}%")
            elif cov < float(td.get("evidence_min_share", 0.3)):
                res = (UNSURE_CAUSE, f"看得到的查詢（{qtxt}）只說明了這頁曝光減少的 {cov * 100:.0f}%，"
                                     "其餘在 Google 沒有列出的查詢，證據不足")
            else:
                res = (UNSURE_CAUSE, f"流失最多的查詢（{qtxt}）在所有自家網址合計的曝光沒有明顯減少"
                                     f"（{fsg(chg(tl, tp_))}%），也沒有明顯轉到別的網址")
        v_cache[base] = res
        return res

    # ---------- 點擊衰退（上個月對前一個月，用日均比）----------
    dec = []
    for base, pp in pages_prev.items():
        pc = pages_cur.get(base, {"clicks": 0, "impr": 0, "pos": None})
        if not cmp_ok["gsc"]:
            continue   # 上個月或前一個月 Search Console 資料不完整：不比
        cd, pd = pc["clicks"] / od["gsc"][0], pp["clicks"] / od["gsc"][1]
        if not pd:
            continue
        loss = (pd - cd) * d_lm
        if (pd - cd) / pd >= td["drop_pct"] and loss >= td["min_drop"]:
            cid, pid = pc["impr"] / od["gsc"][0], pp["impr"] / od["gsc"][1]
            if not pc["impr"]:
                # 上個月逐頁結果沒有搜尋曝光：先看同月「查詢×頁面」，那裡仍有曝光＝逐頁資料漏列（原因待查、不急、不估損失）；
                # 兩邊都沒有才是真的歸零（可能是誤設 noindex、網址改過或轉址、頁面被刪），不能推定是需求變少
                cause = zero_impr_cause(base)
            elif pc["pos"] is not None and pp["pos"] is not None and pc["pos"] - pp["pos"] >= td["rank_worse"]:
                cause = "排名退"
            elif pid and (pid - cid) / pid >= td["impr_drop_pct"]:
                cause, why = demand_verdict(base, pc, pp)   # 推定「可能是需求變少」前先查證
            else:
                cause = "點閱率退（排名、曝光都沒明顯退）"
            if cause in (ZERO_IMPR_CAUSE, "排名退", "點閱率退（排名、曝光都沒明顯退）"):
                why = ""
            elif cause == LISTING_GAP_CAUSE:
                why = (f"上個月逐頁結果沒有這頁，但同月「查詢×頁面」這頁仍有 {fnum(qp_impr['lm'][base])} 次曝光；"
                       "Google 按頁查詢有時會省略資料，上個月的點擊、跌幅與少掉的點擊都無法核對")
            row_ = {"page": disp(ctx, base), "title": title(base), "cause_evidence": why,
                    "clicks_prev": pp["clicks"], "clicks_cur": pc["clicks"],
                    "daily_prev": round(pd, 2), "daily_cur": round(cd, 2), "click_change": chg(cd, pd),
                    "month_loss": round(loss), "impr_prev": pp["impr"], "impr_cur": pc["impr"],
                    "impr_change": chg(cid, pid), "pos_prev": r1(pp["pos"]), "pos_cur": r1(pc["pos"]),
                    "cause": cause, **nfields(note(base))}
            if cause == LISTING_GAP_CAUSE:
                # 逐頁資料漏列：上個月這頁的逐頁數字不存在（不是 0），跌幅、少掉的點擊、上個月點擊與曝光都無法核對，
                # 只留一列提示（原因待查），數值留空；排序放在算得出損失的列後面
                row_.update(clicks_cur=None, daily_cur=None, click_change=None, month_loss=None, impr_cur=None,
                            impr_change=None, pos_cur=None)
            dec.append(row_)
    dec.sort(key=lambda x: (x["month_loss"] is None, -(x["month_loss"] or 0)))
    demote_sort(dec)
    counts.append(("alert_decline", "點擊衰退", len(dec), ndemoted(dec)))
    tables["alert_decline"] = table(["page", "title", "clicks_prev", "clicks_cur", "daily_prev", "daily_cur",
                                     "click_change", "month_loss", "impr_prev", "impr_cur", "impr_change", "pos_prev",
                                     "pos_cur", "cause", "cause_evidence", "status", "note", "demote"], dec[: td["max_rows"]])

    # ---------- 同一查詢出現多個自家網址（三個月）----------
    tc = th["cannibal"]
    cx = re.compile(c.get("cannibal_exclude_regex") or r"(?!x)x")
    byq = defaultdict(list)
    for a in dqp:
        if a["q"] in bot_q or is_brand(a["q"]) or cx.search(a["q"]):
            continue
        if a["impr"] >= tc["min_impr_each"]:
            byq[a["q"]].append(a)
    can = []
    own_host = (urllib.parse.urlparse(ctx.origin).hostname or "").lower()
    for q, lst in byq.items():
        if len(lst) < tc["min_urls"]:
            continue
        lst.sort(key=lambda a: -a["impr"])
        hosts = {(urllib.parse.urlparse(a["page"]).hostname or "").lower() for a in lst}
        # 跨站＝網址分屬不同主機；同站＝全部是這一站的網址；別站內部＝全部是另一個主機的網址（父網域資源才看得到）。
        # 改寫、合併、轉址的待辦只交給擁有那些頁面的站：別站內部只留在明細，不進這一站的行動清單
        kind = "跨站" if len(hosts) > 1 else ("同站" if hosts == {own_host} else "別站內部")
        best = min(lst, key=lambda a: a["pos"] if a["pos"] is not None else 999)
        tot_c = sum(a["clicks"] for a in lst)
        share = best["clicks"] / tot_c if tot_c else None
        if kind != "跨站" and not (best["pos"] > tc["winner_max_pos"] or share is None
                                   or share < tc["winner_min_click_share"]):
            continue   # 同一個網站裡有明顯贏家（排第一、拿走大部分點擊）＝正常，不列
        urls = [re.sub(r"^https?://", "", a["page"]) for a in lst]
        noted = [u for u in urls if u.startswith(ctx.origin.split("://")[1] + "/")
                 and u[len(ctx.origin.split("://")[1]):] in c["page_notes"]]
        can.append({"query": q, "kind": kind, "n_urls": len(lst), "impr": sum(a["impr"] for a in lst), "clicks": tot_c,
                    "best_url": re.sub(r"^https?://", "", best["page"]), "best_pos": r1(best["pos"]),
                    "best_click_share": round(share * 100, 1) if share is not None else None,
                    "urls": "；".join(f"{u}（曝光 {a['impr']:,}、點擊 {a['clicks']}、排名 {a['pos']:.1f}）"
                                     for u, a in zip(urls, lst)),
                    "note": (c["page_notes"][noted[0][len(ctx.origin.split("://")[1]):]]["note"] if noted else
                             f"這組網址都在 {next(iter(hosts))}，不是這一站的頁面；整理交給擁有這些頁面的那一站"
                             if kind == "別站內部" else "")})
    can.sort(key=lambda x: ({"跨站": 0, "同站": 1}.get(x["kind"], 2), -x["impr"]))
    counts.append(("alert_cannibal_cross", "同一查詢出現多個自家網址：跨站", sum(1 for x in can if x["kind"] == "跨站"), 0))
    counts.append(("alert_cannibal_same", "同一查詢出現多個自家網址：同站、沒有明顯贏家",
                   sum(1 for x in can if x["kind"] == "同站"), 0))
    counts.append(("alert_cannibal_other", "同一查詢出現多個自家網址：別站內部（只列在明細，交給那一站處理）",
                   sum(1 for x in can if x["kind"] == "別站內部"), 0))
    tables["alert_cannibal"] = table(["query", "kind", "n_urls", "impr", "clicks", "best_url", "best_pos",
                                      "best_click_share", "urls", "note"], can[: tc["max_rows"]])

    # ---------- AI 功能（匯出檔）----------
    tp = th["ai_pages"]
    stale_days = c.get("ai_export_stale_days", 35)
    monthly, lm_row = [], None
    if ai:
        bym = defaultdict(list)
        for k in sorted(ai["daily"]):
            bym[k[:7]].append(k)
        for mon, ks in sorted(bym.items()):
            y, mo = int(mon[:4]), int(mon[5:])
            m_s = datetime.date(y, mo, 1)
            m_e = (m_s.replace(day=28) + TD(days=4)).replace(day=1) - TD(days=1)
            ac = sum(ai["daily"][k][0] for k in ks)
            aimp = sum(ai["daily"][k][1] for k in ks)
            have = [k for k in ks if k in by_date]
            tcl = sum(by_date[k]["clicks"] for k in have)
            tim = sum(by_date[k]["impressions"] for k in have)
            # 佔比的分子分母要同一批日子：AI 也只算 Search Console 有資料的那幾天
            ac_h = sum(ai["daily"][k][0] for k in have)
            aimp_h = sum(ai["daily"][k][1] for k in have)
            row = {"month": mon, "start": ks[0], "end": ks[-1], "days_covered": len(ks),
                   "days_missing": ndays(m_s, m_e) - len(ks), "gsc_days_missing": len(ks) - len(have),
                   "ai_clicks": int(ac), "ai_impr": int(aimp), "ai_ctr": pct(ac, aimp),
                   "total_clicks": int(tcl), "total_impr": int(tim),
                   "ai_click_share": pct(ac_h, tcl, 1), "ai_impr_share": pct(aimp_h, tim, 1)}
            monthly.append(row)
            if mon == lm_label:
                lm_row = row
        age = (today - d(ai["series_end"])).days
        summ = {"month": lm_label, "has_lm": "是" if lm_row else "",
                "cover_start": lm_row["start"] if lm_row else None, "cover_end": lm_row["end"] if lm_row else None,
                "days_covered": lm_row["days_covered"] if lm_row else 0,
                "days_missing": lm_row["days_missing"] if lm_row else d_lm,
                "ai_clicks": lm_row["ai_clicks"] if lm_row else None, "ai_impr": lm_row["ai_impr"] if lm_row else None,
                "ai_ctr": lm_row["ai_ctr"] if lm_row else None,
                "total_clicks": lm_row["total_clicks"] if lm_row else None,
                "total_impr": lm_row["total_impr"] if lm_row else None,
                "total_ctr": pct(lm_row["total_clicks"], lm_row["total_impr"]) if lm_row else None,
                "ai_click_share": lm_row["ai_click_share"] if lm_row else None,
                "ai_impr_share": lm_row["ai_impr_share"] if lm_row else None,
                "file": ai["file"], "file_start": ai["start"], "file_end": ai["end"], "n_files": len(ai["files"]),
                "latest_file": ai["latest_file"], "latest_end": ai["latest_end"],
                "series_start": ai["series_start"], "series_end": ai["series_end"],
                "age_days": age, "stale": "是" if age > stale_days else "", "stale_days": stale_days,
                "pages_with_ai": len(ai["pages"]), "page_rows": ai["page_rows"],
                "page_capped": "是" if ai["page_capped"] else "",
                "page_cap_note": AI_PAGE_CAP_NOTE if ai["page_capped"] else "", "enabled": "是",
                "page_overlap_days": ai_overlap, "page_overlap_short": "" if ai_overlap_ok else "是",
                "page_no_cur_ai": "是" if ai_overlap_ok and not ai_cur else "",
                "page_overlap_note": ai_skip_note}
        aip = []
        for base, (pc_, pi_) in ai["pages"].items():
            if pi_ < tp["min_ai_impr"] or pi_ <= 0:
                continue
            inf = ai_of(base)
            share = (inf["ai_impr_share"] or 0) / 100
            ctr = pc_ / pi_
            # 逐頁搜尋曝光缺資料（gsc_missing）：AI 佔比無法核對，不能判「AI 很少帶到」；只照 AI 點閱率分型
            if share < tp["low_ai_share"] and not inf.get("gsc_missing"):
                kind = "傳統曝光大，但 AI 很少帶到"
            elif ctr >= tp["good_ctr"]:
                kind = "被 AI 引用，也有人點"
            elif ctr < tp["poor_ctr"]:
                kind = "被 AI 引用，幾乎沒人點"
            else:
                kind = "介於中間"
            aip.append({"page": disp(ctx, base), "title": title(base), "ai_impr": int(pi_), "ai_clicks": int(pc_),
                        "ai_ctr": inf["ai_ctr"], "page_impr": inf["page_impr"], "ai_impr_share": inf["ai_impr_share"],
                        "page_clicks": inf["page_clicks"], "ai_click_share": inf["ai_click_share"], "kind": kind,
                        **nfields(note(base))})
        aip.sort(key=lambda x: -x["ai_impr"])
        demote_sort(aip)
        for kid, k in (("ai_good", "被 AI 引用，也有人點"), ("ai_poor", "被 AI 引用，幾乎沒人點"),
                       ("ai_low", "傳統曝光大，但 AI 很少帶到")):
            counts.append((kid, k, sum(1 for x in aip if x["kind"] == k),
                           sum(1 for x in aip if x["kind"] == k and x.get("demote"))))
    else:
        off = getattr(ctx, "ai_off", False)   # 設定成不匯入：不提醒「該匯出了」
        summ, aip = {"month": lm_label, "has_lm": "", "stale": "" if off else "是", "stale_days": stale_days,
                     "enabled": "" if off else "是"}, []
    tables["ai_summary"] = table(
        ["month", "has_lm", "cover_start", "cover_end", "days_covered", "days_missing", "ai_clicks", "ai_impr", "ai_ctr",
         "total_clicks", "total_impr", "total_ctr", "ai_click_share", "ai_impr_share", "file", "file_start",
         "file_end", "n_files", "latest_file", "latest_end", "series_start", "series_end", "age_days", "stale", "stale_days", "pages_with_ai",
         "page_rows", "page_capped", "page_cap_note", "enabled", "page_overlap_days", "page_overlap_short",
         "page_no_cur_ai", "page_overlap_note"],
        [summ])
    tables["ai_monthly"] = table(["month", "start", "end", "days_covered", "days_missing", "gsc_days_missing",
                                  "ai_clicks", "ai_impr", "ai_ctr", "total_clicks", "total_impr", "ai_click_share",
                                  "ai_impr_share"], monthly)
    tables["ai_pages"] = table(["page", "title", "kind", "ai_impr", "ai_clicks", "ai_ctr", "page_impr",
                                "ai_impr_share", "page_clicks", "ai_click_share", "status", "note", "demote"], aip)

    aw = api_watch(ctx)
    tables["api_watch"] = table(["checked_at", "status", "revision", "new_types", "new_dimensions", "new_values",
                                 "has_new", "message"], [aw])

    # ---------- 現況 KPI（上個月對前一個月；漲跌用日均）----------
    tot_by = {"cur": cur_t, "prev": prev_t}

    def bclk(tag, cls, field):
        """非品牌＝Google 非品牌合計 − 符合品牌正則的那些查詢；品牌＝總數 − 非品牌。
        量不到（Google 沒回傳品牌分類、或沒涵蓋整個月）回傳 None，和月趨勢同一套判定。"""
        s0, e0 = (lm_s, lm_e) if tag == "cur" else (pm_s, pm_e)
        if not bsplit or not bsplit.get(tag) or not brand_covered(s0, e0)[0] or not gsc_ok[tag]:
            return None
        r = bsplit[tag].get("NON_BRANDED")
        nbv = (int(r[field]) if r else 0) - int(extra_brand[tag][0 if field == "clicks" else 1])
        if cls == "NON_BRANDED":
            return nbv
        return tot_by[tag]["clicks" if field == "clicks" else "impr"] - nbv

    def mv(tag, v, ok):
        """量得到才給數字（含 0）；量不到給 None。"""
        return v if ok[tag] else None

    def kp(id_, label, cur, prev, unit, better, src="gsc"):
        """日均＝數量 ÷ 這個來源在那個月的可觀測天數；兩個月有一個不完整（少於 min_compare_days）就不算變化。"""
        dl, dp = od[src]
        cd = round(cur / dl, 2) if cur is not None and unit == "%" and dl else None
        pd = round(prev / dp, 2) if prev is not None and unit == "%" and dp else None
        if not cmp_ok[src] or cur is None or prev is None:
            ch = None
        elif unit == "%":
            ch = chg(cur / dl, prev / dp) if prev else None
        else:
            ch = round(cur - prev, 2 if unit == "百分點" else 1)
        return {"id": id_, "label": label, "cur": cur, "prev": prev, "cur_daily": cd, "prev_daily": pd,
                "change": ch, "unit": unit, "better": better}
    tables["kpi"] = table(["id", "label", "cur", "prev", "cur_daily", "prev_daily", "change", "unit", "better"], [
        kp("clicks", "搜尋點擊", mv("cur", cur_t["clicks"], gsc_ok), mv("prev", prev_t["clicks"], gsc_ok), "%", "up"),
        kp("impr", "搜尋曝光", mv("cur", cur_t["impr"], gsc_ok), mv("prev", prev_t["impr"], gsc_ok), "%", "up"),
        kp("ctr", "點閱率（%）", mv("cur", cur_t["ctr"], gsc_ok), mv("prev", prev_t["ctr"], gsc_ok), "百分點", "up"),
        kp("pos", "平均排名", mv("cur", cur_t["pos"], gsc_ok), mv("prev", prev_t["pos"], gsc_ok), "名", "down"),
        kp("nb_clicks", "非品牌字的搜尋點擊", bclk("cur", "NON_BRANDED", "clicks"), bclk("prev", "NON_BRANDED", "clicks"), "%", "up"),
        kp("nb_impr", "非品牌字的搜尋曝光", bclk("cur", "NON_BRANDED", "impressions"), bclk("prev", "NON_BRANDED", "impressions"), "%", "up"),
        kp("b_clicks", "品牌字的搜尋點擊", bclk("cur", "BRANDED", "clicks"), bclk("prev", "BRANDED", "clicks"), "%", "up"),
        kp("ai_sessions", "AI 助理帶來的工作階段", mv("cur", ga["cur"]["ai"], ga4_ok), mv("prev", ga["prev"]["ai"], ga4_ok), "%", "up", "ga4"),
        kp("line", conv["description"], mv("cur", ga["cur"]["line"], line_ok), mv("prev", ga["prev"]["line"], line_ok), "%", "up", "line"),
    ] + ([kp("sister_sessions", f"從本站進到{sp(SS['label'])}的工作階段", ga["cur"]["sister_sess"], ga["prev"]["sister_sess"],
             "%", "up", "sister_sess" if "sister_sess" in od else "cal")] if SS else [])
      + ([kp("sister_clicks", f"從本站點到{sp(SL['label'])}的次數", mv("cur", ga["cur"]["sister"], sister_ok),
              mv("prev", ga["prev"]["sister"], sister_ok), "%", "up", "sister")]
         if SL else [])
      + ([kp("inbound", f"從{sp(INB['label'])}轉入的工作階段", mv("cur", ga["cur"]["inbound"], ga4_ok),
              mv("prev", ga["prev"]["inbound"], ga4_ok), "%", "up", "ga4")]
         if INB else []))
    tables["overview"] = table(["label", "clicks", "nb_clicks", "ai_click_share", "ai_month", "ai_sessions", "line"], [{
        "label": c.get("short_label", ""), "clicks": mv("cur", cur_t["clicks"], gsc_ok), "nb_clicks": bclk("cur", "NON_BRANDED", "clicks"),
        "ai_click_share": lm_row["ai_click_share"] if lm_row else None, "ai_month": lm_label if lm_row else "",
        "ai_sessions": mv("cur", ga["cur"]["ai"], ga4_ok), "line": mv("cur", ga["cur"]["line"], line_ok)}])
    uq = {a["q"] for a in qp}
    added = {q for q in uq if not brand_api.get(q) and brand_rx.search(q)}
    tables["brand_method"] = table(["queries", "api_branded", "regex_added", "regex"], [{
        "queries": len(uq), "api_branded": sum(1 for q in uq if brand_api.get(q)),
        "regex_added": len(added), "regex": c.get("brand_regex", "")}])
    tables["ai_sources"] = table(["source", "sessions"], sorted(
        [{"source": k, "sessions": v} for k, v in ga["cur"]["ai_src"].items()], key=lambda x: -x["sessions"]))

    # ---------- 月趨勢（history_start 所在月 → 上個月；算法與 KPI 完全相同）----------
    mon_rows = []
    if hist_s:
        mm = m_first
        while mm <= lm_s:
            me = month_end(mm)
            notes_, row = [], {"month": mm.strftime("%Y-%m"), "start": iso(mm), "end": iso(me), "days": ndays(mm, me)}
            gs, gnote = cover(mm, me, gsc_first, "Search Console")
            if gnote:
                notes_.append(gnote)
            if gs:
                t = site_totals(dates, mm, me)
                gdays_ = data_days(gsc_first, mm, me)[0]   # 和現況指標同一套：算到這個月最後有資料的那天
                if gdays_ < ndays(gs, me):
                    notes_.append(f"Search Console 這個月只有 {gdays_} 天有資料（不完整）")
                row.update(gsc_days=gdays_, clicks=t["clicks"], impr=t["impr"], ctr=t["ctr"], pos=t["pos"],
                           daily_clicks=round(t["clicks"] / gdays_, 2) if gdays_ else None)
                # 品牌拆分：與 KPI 的 bclk 同一算法（Google 非品牌合計 − 符合品牌正則的非品牌查詢；品牌＝總數 − 非品牌）
                nbc = nbi = None
                b_ok, bnote = brand_covered(mm, me)
                if bsplit is not None and not b_ok:   # 品牌分類沒涵蓋到這個月所有有搜尋資料的日子
                    notes_.append((bnote.split("，")[0] if bnote else "Google 品牌分類查不到") + "，本月非品牌／品牌點擊留空")
                elif bsplit is not None:
                    try:
                        bs = {r["keys"][0]: r for r in gsc_all(ctx, site, mm, me, ["brandedClassification"])}
                        exc = exi = 0
                        if c.get("brand_regex"):
                            for r in gsc_all(ctx, site, mm, me, ["query", "brandedClassification"]):
                                if r["keys"][1] == "NON_BRANDED" and brand_rx.search(r["keys"][0]):
                                    exc += r["clicks"]
                                    exi += r["impressions"]
                    except Exception as e:
                        if re.search(r"HTTP 40[13]|憑證|credential|token", str(e), re.I):
                            raise
                        bs = None
                        notes_.append("Google 品牌分類這個月查不到：" + scrub(e)[:80])
                    if bs == {}:
                        notes_.append("Google 品牌分類這個月沒有資料")
                    elif bs:
                        r = bs.get("NON_BRANDED")
                        nbc = (int(r["clicks"]) if r else 0) - int(exc)
                        nbi = (int(r["impressions"]) if r else 0) - int(exi)
                else:
                    notes_.append("品牌分類查不到，非品牌／品牌點擊留空")
                row.update(nb_clicks=nbc, nb_impr=nbi, b_clicks=(t["clicks"] - nbc) if nbc is not None else None)
            else:
                row.update(gsc_days=0, clicks=None, impr=None, ctr=None, pos=None, daily_clicks=None,
                           nb_clicks=None, nb_impr=None, b_clicks=None)
            a_s, anote = ga_cover(mm, me, ga4_first, "GA4")
            l_s, lnote = ga_cover(mm, me, line_start, line_what)
            row["ai_sessions"] = hist_ai.get(mm.strftime("%Y%m"), 0) if a_s else None
            row["line_clicks"] = hist_line.get(mm.strftime("%Y%m"), 0) if l_s else None
            for n_ in (anote, lnote):
                if n_ and n_ not in notes_:
                    notes_.append(n_)
            notes_ += gap_notes(mm, me)
            if mm == lm_s and prelim:
                notes_.append("最後幾天是初步數字")
            row["note"] = "；".join(notes_)
            mon_rows.append(row)
            mm = me + TD(days=1)
        # 自我檢查：上個月、前一個月要和 KPI 相同（兩邊用同一套「量不量得到」判定）；對不上只警告，不停
        kpi_by = {r["id"]: r for r in tables["kpi"]["rows"]}
        for mrow, fld in ((next((x for x in mon_rows if x["month"] == lm_label), None), "cur"),
                          (next((x for x in mon_rows if x["month"] == pm_label), None), "prev")):
            if not mrow:
                continue
            pairs = [("clicks", "clicks"), ("impr", "impr"), ("ctr", "ctr"), ("pos", "pos"), ("nb_clicks", "nb_clicks"),
                     ("nb_impr", "nb_impr"), ("b_clicks", "b_clicks"), ("ai_sessions", "ai_sessions"),
                     ("line_clicks", "line")]
            bad = [(a, mrow[a], kpi_by[b][fld]) for a, b in pairs if mrow[a] != kpi_by[b][fld]]
            # 日均：月趨勢用「有資料的天數」，現況指標用整月天數；只有整月都有資料時才比
            if fld == "cur" and mrow.get("gsc_days") == mrow["days"] and mrow["daily_clicks"] != kpi_by["clicks"]["cur_daily"]:
                bad.append(("daily_clicks", mrow["daily_clicks"], kpi_by["clicks"]["cur_daily"]))
            if bad:
                ctx.warn(f"月趨勢 {mrow['month']} 有 {len(bad)} 個欄位和現況指標對不上（{'、'.join(x[0] for x in bad)}），月趨勢那個月只當參考",
                         f"（欄位, 月趨勢, 現況指標）：{bad}")
                ctx.mismatch = getattr(ctx, "mismatch", []) + [x[0] for x in bad]
        ctx.say(f"月趨勢 {len(mon_rows)} 個月；{lm_label}、{pm_label} 與現況指標的自我檢查完成")
    tables["monthly"] = table(["month", "start", "end", "days", "gsc_days", "clicks", "impr", "ctr", "pos", "daily_clicks",
                               "nb_clicks", "nb_impr", "b_clicks", "ai_sessions", "line_clicks", "note"], mon_rows)

    # ---------- GA4 流量總覽：所有來源（不只 Google 搜尋）----------
    ga_overview(ctx, tables, tw, m_first or pm_s, lm_s, lm_e, pm_s, pm_e, od["ga4"][0], od["ga4"][1] if cmp_ok["ga4"] else 0, ga4_first, ga,
                lpg if conv_ok else None, titles, ga_cover, month_end, gap_notes, prelim,
                gap_days=gap_days, by_month=by_month_ga, ok=(ga4_ok["cur"], ga4_ok["prev"]),
                obs_days=lambda mm_, me_: data_days(ga4_first, mm_, me_, True)[0])

    # ---------- Google 商家檔案（只有設定 gbp: true 的站）----------
    if c.get("gbp"):
        ctx.progress("讀 Google 商家檔案")
    gbp_overview(ctx, tables, m_first, lm_s, lm_e, pm_s, pm_e, d_lm, d_pm, month_end, brand_rx)

    # ---------- 週趨勢（history_start 之後第一個完整週起；Search Console 還沒有資料的週留空）----------
    wk = []
    for i in range(n_weeks):
        s0 = w_s + TD(days=7 * i)
        e0 = s0 + TD(days=6)
        t = site_totals(dates, s0, e0)
        ok = gsc_first is not None and s0 >= gsc_first
        wk.append({"week_start": iso(s0), "week_end": iso(e0), "clicks": t["clicks"] if ok else None,
                   "impr": t["impr"] if ok else None, "ctr": t["ctr"] if ok else None})
    tables["weekly"] = table(["week_start", "week_end", "clicks", "impr", "ctr"], wk)

    # ---------- 改版第一階段：健檢、診斷、拆解、行動清單等 9 張新表（既有表一律不動）----------
    ctx.progress("計算健檢燈號、診斷與行動清單")
    try:
        insights(ctx, tables, SimpleNamespace(
            today=today, site=site, lm_s=lm_s, lm_e=lm_e, pm_s=pm_s, pm_e=pm_e, d_lm=d_lm, d_pm=d_pm, d_from=d_from,
            m_first=m_first, month_end=month_end, cur_t=cur_t, prev_t=prev_t, pages_cur=pages_cur, pages_prev=pages_prev,
            pages_q=pages_q, qp=qp, is_brand=is_brand, bot_q=bot_q, cited_q=cited_q, base_excl=base_excl, bclk=bclk, gsc_first=gsc_first,
            ga4_first=ga4_first, tw=tw, sister_prop=sister_prop, sister_dayset=sister_dayset, sister_h0=h0, gsrc=gsrc, click=click, mode=mode, sess=sess, lpg=lpg, spg=spg,
            conv_ok=conv_ok, ga4_ok=ga4_ok, sclick=sclick, od=od, od_raw=od_raw, od_gap=od_gap, gap_days=gap_days, cmp_ok=cmp_ok, min_cmp=min_cmp, nq=max(1, int(P["query_months"])),
            site_rate=site_rate, line_sess=line_sess, conv_page_sessions=conv_page_sessions,
            qp_per=qp_m, demand_verdict=demand_verdict, ai_cur=ai_cur, zero_impr_cause=zero_impr_cause,
            # 匯出檔期間的天數與月數：計算用不四捨五入的值（單日匯出約 0.03 個月，四捨五入會變 0）；只在顯示時取位數
            ai_days=(ndays(d(ai["start"]), d(ai["end"])) if ai else 0),
            ai_months=(ndays(d(ai["start"]), d(ai["end"])) / (365.25 / 12) if ai else 0.0),
            titles=titles, title=title, note=note, note_path=note_path, disp=lambda b: disp(ctx, b), th=th,
            lm_row=lm_row, monthly=monthly, ga=ga))
    except Exception as e:
        # 憑證類與 Google 暫時性錯誤（5xx、逾時）照舊停下（照更新步驟處理）；其他錯誤不擋既有 38 張表：9 張新表留空，輸出最後多印一行「！改版新表…」
        if isinstance(e, StopError) or re.search(r"HTTP 40[13]|HTTP 50[023]|逾時|timed out|憑證|credential|token",
                                                 str(e), re.I):
            raise
        msg = scrub(f"{type(e).__name__}: {e}")[:300]
        ctx.warn("健檢、診斷、行動清單等 9 張表產生失敗（留空，其他照常；請回報這個問題）", msg)
        ctx.insight_error = msg
        for name_, cols_ in INSIGHT_COLS.items():
            tables[name_] = table(cols_, [])

    # ---------- 期間、資料日期、門檻、命中數 ----------
    gen = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
    tables["run_info"] = table(["id", "run_date", "generated", "schedule_text", "export_text", "month", "prev_month",
                                "prelim"], [{
        "id": "run", "run_date": iso(today), "generated": gen, "schedule_text": c.get("update_schedule_text", ""),
        "export_text": c.get("ai_export_text", ""), "month": lm_label, "prev_month": pm_label,
        "prelim": "是" if prelim else ""}])
    per = [{"id": "lm", "label": "上個月", "start": iso(lm_s), "end": iso(lm_e), "days": d_lm},
           {"id": "pm", "label": "前一個月", "start": iso(pm_s), "end": iso(pm_e), "days": d_pm},
           {"id": "q3", "label": "最近三個完整月" if P["query_months"] == 3 else f"最近 {P['query_months']} 個完整月",
            "start": iso(q_s), "end": iso(q_e), "days": ndays(q_s, q_e)},
           {"id": "weeks", "label": f"週趨勢 {n_weeks} 週", "start": iso(w_s), "end": iso(w_e), "days": ndays(w_s, w_e)}]
    if hist_s:
        per.append({"id": "months", "label": f"{m_first.strftime('%Y-%m')} 起", "start": iso(m_first), "end": iso(lm_e),
                    "days": ndays(m_first, lm_e)})
    if ai:
        per.append({"id": "ai_file", "label": "逐頁表用的匯出檔期間", "start": ai["start"], "end": ai["end"],
                    "days": ndays(d(ai["start"]), d(ai["end"]))})
    tables["periods"] = table(["id", "label", "start", "end", "days"], per)
    src = [
        {"id": "gsc", "label": f"Search Console（{site}）",
         "start": iso(max(d_from, gsc_first)) if gsc_first else iso(d_from), "end": iso(d_to),
         "note": f"月份、三個月、{n_weeks} 週週趨勢{'、月趨勢' if hist_s else ''}都從這裡取；日期是太平洋時間" +
                 (f"；這個資源自 {gsc_first} 起才有資料，之前的月份與週留空" if gsc_first and gsc_first > d_from else "")},
        {"id": "gsc_domain", "label": f"Search Console 網域資源（{dsite}）", "start": iso(q_s), "end": iso(q_e),
         "note": "用來看自家網址互搶（含子網域）"},
        {"id": "ga4", "label": "GA4",
         "start": iso(max(m_first, ga4_first) if ga4_first else m_first) if hist_s else iso(pm_s), "end": iso(lm_e),
         "note": "；".join([f"只算 {c['ga4_host']} 主機"] +
                          ([f"排除來自{'、'.join(COUNTRY_ZH.get(x, x) for x in c['ga4_exclude_countries'])}的流量（多為機器流量）"] if c.get("ga4_exclude_countries") else ["不排除任何國家"]) +
                          ([f"自 {ga4_first} 起才有資料，之前的月份留空"] if hist_s and ga4_first and ga4_first > m_first else []) +
                          ([f"{CL}第一次出現在 {line_first}；之前 {conv['ga4_event_name']} 事件已在記錄（自 {click_first if click_first > m_first else m_first} 起），所以之前的 0 是真的 0、不是缺資料"]
                           if hist_s and line_first and line_start and (line_first - line_start).days > 7 else []) +
                          [g["note"] for g in c.get("ga4_gaps", []) if d(g["start"]) <= lm_e and d(g["end"]) >= (m_first if hist_s else pm_s)])},
        {"id": "ai_export", "label": "生成式 AI 成效報表（手動匯出）",
         "start": ai["series_start"] if ai else None, "end": ai["series_end"] if ai else None,
         "note": (f"每日數列：{len(ai['files'])} 份匯出檔接起來（{'、'.join(x['file'] + '（' + x['start'] + '～' + x['end'] + '）' for x in ai['files'])}）；"
                  f"逐頁表只用{ai['page_pick']} {ai['file']}（{ai['start']}～{ai['end']}）"
                  if ai else "還沒有匯出檔")},
        {"id": "generated", "label": "這次更新的產生時間", "start": None, "end": gen, "note": "台灣時間"},
    ]
    if getattr(ctx, "gbp_src", None):   # 有商家檔案的站：放在「產生時間」之前
        src.insert(len(src) - 1, ctx.gbp_src)
    tables["sources"] = table(["id", "label", "start", "end", "note"], src)
    thr = []
    labels = {"rewrite": "改寫候選", "raise_impr": "提高曝光", "traffic": "加強導流", "decline": "點擊衰退",
              "cannibal": "疑似互搶", "bot": "疑似機器查詢", "ai_cited": "排名前面但點閱率特別低", "ai_pages": "AI 逐頁型態"}
    ratio_keys = {"ctr_ratio_max", "ai_impr_share_min", "ai_ctr_max", "serp_check_max_ctr", "ai_click_share_min",
                  "drop_pct", "impr_drop_pct", "tw_hk_share_max", "max_ctr", "good_ctr", "poor_ctr", "low_ai_share",
                  "transfer_min_share", "evidence_min_share"}
    for grp_, vals in th.items():
        if grp_.startswith("_") or not isinstance(vals, dict):
            continue
        for k, v in vals.items():
            if k.startswith("_"):
                continue
            is_ratio = k in ratio_keys
            thr.append({"key": f"{grp_}.{k}", "group": labels.get(grp_, grp_), "name": k,
                        "value": round(v * 100, 2) if is_ratio else v, "unit": "%" if is_ratio else ""})
    thr += insight_thresholds(c)   # 改版新增的門檻：只加在既有列之後
    tables["thresholds"] = table(["key", "group", "name", "value", "unit"], thr)
    tables["rule_counts"] = table(["key", "category", "hits", "demoted"],
                                  [{"key": x[0], "category": x[1], "hits": x[2], "demoted": x[3] if len(x) > 3 else 0}
                                   for x in counts])
    tables["notes"] = table(["id", "text"],
                            [{"id": f"site{i}", "text": t} for i, t in enumerate(c.get("site_notes", []), 1)] +
                            [{"id": p, "text": f"{p}（{v['status']}）：{v['note']}"} for p, v in c.get("page_notes", {}).items()])
    meta = [
        {"label": "產生方式", "value": "本機腳本 build_data.py 唯讀抓 Search Console、GA4（與設定了的 Google 商家檔案），並讀手動匯出的生成式 AI 成效報表；建議由固定規則產生，門檻見「門檻」表。"},
        {"label": "期間", "value": f"上個月 {lm_s}～{lm_e}；前一個月 {pm_s}～{pm_e}；三個月 {q_s}～{q_e}；"
                                   f"週趨勢 {w_s}～{w_e}（{n_weeks} 週）" + (f"；月趨勢 {m_first}～{lm_e}" if hist_s else "")},
    ]
    tables["site_info"] = table(SITE_INFO_COLS, [site_info_row(ctx)])
    return {"schema": "clinic-search-dashboard-site-v1", "generated_at": datetime.datetime.now().isoformat(timespec="seconds"),
            "end": iso(lm_e), "run_date": iso(today), "tables": tables, "meta": meta}


SITE_INFO_COLS = ["label", "short_label", "conversion_name", "conversion_label", "conversion_desc", "traffic_mode",
                  "mode_source", "mode_destination", "group_theme", "has_gbp", "has_sister_sessions", "sister_sessions_label",
                  "has_sister_link", "sister_link_label", "has_inbound", "inbound_label", "exclude_countries", "ga4_host",
                  "customer_label", "business_label"]


def site_info_row(ctx):
    """給頁面用的站台資訊（站名、轉換事件名稱、有哪些選用功能）；頁面依這張表決定哪些段落要顯示。"""
    c, conv = ctx.cfg, ctx.conv
    ss, sl, inb = c.get("sister_sessions") or {}, c.get("sister_link") or {}, c.get("inbound") or {}
    yes = lambda b: "是" if b else ""   # noqa: E731
    mode = c.get("traffic_mode", "destination")
    return {"label": c.get("site_label") or c.get("id", ""), "short_label": c.get("short_label") or c.get("id", ""),
            "conversion_name": conv["name"], "conversion_label": conv["label"], "conversion_desc": conv["description"],
            "traffic_mode": mode, "mode_source": yes(mode == "source"), "mode_destination": yes(mode != "source"),
            "group_theme": yes(c.get("group_by") == "theme"), "has_gbp": yes(c.get("gbp")),
            "has_sister_sessions": yes(ss), "sister_sessions_label": ss.get("label", ""),
            "has_sister_link": yes(sl), "sister_link_label": sl.get("label", ""),
            "has_inbound": yes(inb), "inbound_label": inb.get("label", ""),
            "exclude_countries": "、".join(c.get("ga4_exclude_countries") or []), "ga4_host": c.get("ga4_host", ""),
            "customer_label": ctx.labels["customer"], "business_label": ctx.labels["business"]}


REQUIRED_SITE_KEYS = ("id", "gsc_site", "gsc_domain_site", "site_origin", "ga4_property", "ga4_host")
# 範例值：config.example.json 用的假網域、假編號與示範文字。整份設定檔（不以 _ 開頭的鍵）都會掃。
PLACEHOLDER_TEXT_RX = re.compile(r"example\\?\.(com|org|net)|範例|示範|你的|YOUR_", re.I)   # 也抓正規表示式寫法 example\.com
PLACEHOLDER_ID_RX = re.compile(r"(^|/)(properties/(0+|100[1-3])|accounts/(1234567890|0+)|locations/(9876543210|0+))$"
                               r"|^(0+|1234567890|9876543210)$")


def placeholder_paths(x, path=""):
    """回傳設定檔裡還是範例值的位置（例：sites[1].sister_sessions.ga4_property）。以 _ 開頭的說明鍵整段略過。"""
    out = []
    if isinstance(x, dict):
        for k, v in x.items():
            if isinstance(k, str) and k.startswith("_"):
                continue
            seg = str(k) if str(k).isidentifier() else json.dumps(str(k), ensure_ascii=False).join("[]")
            out += placeholder_paths(v, (f"{path}.{seg}" if not seg.startswith("[") else f"{path}{seg}") if path else seg)
    elif isinstance(x, list):
        for i, v in enumerate(x):
            out += placeholder_paths(v, f"{path}[{i}]")
    elif isinstance(x, str) and x.strip():
        if PLACEHOLDER_TEXT_RX.search(x) or PLACEHOLDER_ID_RX.search(x.strip()):
            out.append(path)
    return out


def number_probs(c):
    """數字設定的範圍檢查：會當分母或天數用的值不能是 0 或負數（否則會除以 0 或比較期間錯亂）。"""
    out = []

    def want_int(path, v, lo):
        if isinstance(v, bool) or not isinstance(v, int) or v < lo:
            out.append(f"{path} 要是 ≥ {lo} 的整數（現在是 {v!r}）")
    P = c.get("periods") or {}
    want_int("periods.query_months", P.get("query_months"), 1)
    want_int("periods.lag_days", P.get("lag_days"), 0)
    if "min_compare_days" in P:
        want_int("periods.min_compare_days", P.get("min_compare_days"), 1)
    if "settle_days" in (c.get("gbp_options") or {}):
        want_int("gbp_options.settle_days", c["gbp_options"]["settle_days"], 0)
    for k, v in (icfg(c, "actions").get("effort_weight") or {}).items():
        if isinstance(v, bool) or not isinstance(v, (int, float)) or v <= 0:
            out.append(f"actions.effort_weight.{k} 要是大於 0 的數字（現在是 {v!r}；效益會除以它）")
    for i, g in enumerate(c.get("ga4_gaps") or []):
        try:
            g0, g1 = datetime.date.fromisoformat(str(g.get("start"))), datetime.date.fromisoformat(str(g.get("end")))
            if g0 > g1:
                out.append(f"ga4_gaps[{i}] 的 start 晚於 end")
        except (ValueError, AttributeError):
            out.append(f"ga4_gaps[{i}] 的 start／end 要是 YYYY-MM-DD 日期")
    return out


def check_config(cfg, allow_placeholders=False):
    """設定檔基本檢查：缺欄位、商家檔案沒填編號、還是範例值（逐一列出位置）。回傳問題清單（中文）。"""
    probs = []
    sites = cfg.get("sites") or []
    if not sites:
        probs.append("沒有 sites（至少要一站）")
    ids = [s_.get("id") for s_ in sites]
    if len(set(ids)) != len(ids):
        probs.append("sites 裡有重複的 id")
    for i, s_ in enumerate(sites):
        sid = s_.get("id") or f"sites[{i}]"
        for k in REQUIRED_SITE_KEYS:
            if not s_.get(k):
                probs.append(f"[{sid}] 缺 {k}")
        if s_.get("gbp") and not (s_.get("gbp_account") and s_.get("gbp_location")):
            probs.append(f"[{sid}] gbp 是 true，但 gbp_account／gbp_location 沒填")
        if s_.get("group_by") == "theme" and not s_.get("theme_sets"):
            probs.append(f"[{sid}] group_by 是 theme，但沒有 theme_sets")
        try:
            probs += [f"[{sid}] {t}" for t in number_probs(site_cfg(cfg, s_))]
        except (KeyError, TypeError, AttributeError):
            probs.append(f"[{sid}] 設定檔結構不完整（periods／thresholds 等群組缺少或格式不對），請對照 config.example.json")
    # 分站的 gsc_site 不能共用、也不能涵蓋另一站：搜尋總數直接讀整個資源，數字會混在一起（GA4 才有依主機篩選）
    def host_of(s_):
        return (urllib.parse.urlparse(str(s_.get("site_origin") or "")).hostname or str(s_.get("ga4_host") or "")).lower()

    def name_of(i, s_):
        return s_.get("id") or f"sites[{i}]"
    fix = "分站請用各自的網址前置字元資源（例如 https://www.example.com/）；父網域資源（sc-domain:）可以留給 gsc_domain_site 做跨站互搶分析"
    seen = {}
    for i, s_ in enumerate(sites):
        g = str(s_.get("gsc_site") or "").strip().lower()
        if g:
            seen.setdefault(g, []).append(name_of(i, s_))
    for g, names in seen.items():
        if len(names) > 1:
            probs.append(f"[{'、'.join(names)}] 的 gsc_site 是同一個資源，分站的搜尋數字會混在一起。{fix}")
    for i, s_ in enumerate(sites):
        g = str(s_.get("gsc_site") or "").strip().lower()
        for j, t in enumerate(sites):
            if j == i or not g:
                continue
            h, tg = host_of(t), str(t.get("gsc_site") or "").strip().lower()
            if tg == g:
                continue   # 完全相同的已經在上面列過
            covers = False
            if g.startswith("sc-domain:"):
                dom = g.split(":", 1)[1].strip().strip("/")
                covers = bool(h) and (h == dom or h.endswith("." + dom))
            elif g.startswith(("http://", "https://")):
                to = str(t.get("site_origin") or "").strip().lower().rstrip("/") + "/"
                covers = to.startswith(g if g.endswith("/") else g + "/")
            if covers:
                probs.append(f"[{name_of(i, s_)}] 的 gsc_site 涵蓋了另一站 [{name_of(j, t)}]（{h or '同一個網址底下'}），"
                             f"分站的搜尋數字會混在一起。{fix}")
    if not allow_placeholders:
        probs += [f"{p} 還是範例值（example.com、「範例」「示範」字樣或範例編號），請改成你自己的，用不到就刪掉或清空"
                  for p in placeholder_paths(cfg)]
    return probs


def run(cfg, today, out_dir, ai_dir, start=None, end=None, only_site=None):
    """跑一次（給 main() 與 demo_data.py 共用）。一般模式回傳資料檔路徑；驗收模式回傳不通過的必要檢查清單
    （[(站, 檢查名稱), …]；空清單＝全部通過）。出錯丟例外。"""
    sites = cfg.get("sites") or []
    if only_site is not None:
        if not (start and end):
            raise StopError("--site 需要搭配驗收期間 --start 與 --end")
        site_ids = [site["id"] for site in sites]
        if only_site not in site_ids:
            raise StopError("找不到指定的站台。可用的 --site：" + "、".join(site_ids))
    os.makedirs(out_dir, exist_ok=True)
    prefixes = {s_["id"]: (s_.get("ai_export_prefix") if isinstance(s_.get("ai_export_prefix"), str) else "")
                for s_ in sites}
    if start or end:
        if not (start and end):
            raise StopError("驗收模式要同時給 --start 與 --end")
        clog, failed, staged = [], [], []
        # 整批發布：各站的對帳檔與整體紀錄先寫進 out/ 底下的暫存資料夾，全部站跑完、紀錄也寫好，才一次搬到正式檔名；
        # 任一站停下就刪掉這次的暫存，out/ 裡維持上一次完整的那一組，不會留下新舊混合的對帳檔
        stage = tempfile.mkdtemp(prefix=".check-staging-", dir=out_dir)
        try:
            for s_ in sites:
                if only_site and s_["id"] != only_site:
                    continue
                cctx = Ctx(site_cfg(cfg, s_), ai_dir, out_dir)
                try:
                    f_, p_ = run_check(cctx, start, end, s_["id"], stage)
                    failed += [(s_["id"], x) for x in f_]
                    staged.append(p_)
                except Exception as e:
                    e.csd_log = clog + cctx.log   # 停下時 main() 把到目前為止的紀錄一起寫進 error_log
                    e.csd_check_aborted = True     # main() 會說明這次沒有更新對帳檔
                    raise
                finally:
                    clog += cctx.log
            lp = os.path.join(out_dir, f"check_log_{start}_{end}.txt")
            lp_stage = os.path.join(stage, os.path.basename(lp))
            with open(lp_stage, "w", encoding="utf-8") as f:
                f.write("\n".join(clog) + "\n")
            for p_ in staged + [lp_stage]:
                os.replace(p_, os.path.join(out_dir, os.path.basename(p_)))
        finally:
            shutil.rmtree(stage, ignore_errors=True)
        print(f"驗收紀錄（含數字）：{os.path.relpath(lp, HERE) if os.path.abspath(lp).startswith(HERE + os.sep) else lp}")
        if failed:
            print("驗收結果：不通過（" + "；".join(f"[{sid}] {x}" for sid, x in failed) + "），結束碼 1")
        else:
            print("驗收結果：通過")
        return failed
    results, logs, calls, ai_use = [], [], 0, {}
    gbp_calls, gbp_auth, ins_err, warn_all = 0, [], [], []
    for s_ in sites:
        ctx = Ctx(site_cfg(cfg, s_), ai_dir, out_dir)
        ctx.say(f"===== 站台 {s_['id']} =====")
        try:
            results.append((s_["id"], build(ctx, today)))
        except Exception as e:
            e.csd_log = logs + ctx.log   # 停下時 main() 把到目前為止的紀錄一起寫進 error_log
            raise
        logs += ctx.log
        warn_all.append(ctx.warnings)
        calls += ctx.calls
        gbp_calls += getattr(ctx, "gbp_calls", 0)
        if getattr(ctx, "gbp_auth_error", None):
            gbp_auth.append(f"[{s_['id']}] {ctx.gbp_auth_error}")
        if getattr(ctx, "insight_error", None):
            ins_err.append(f"[{s_['id']}] {ctx.insight_error}")
        ai_use[s_["id"]] = (getattr(ctx, "ai_daily_files", {}), getattr(ctx, "ai_page_file", None))
    # 合併：每張表每一列都帶 site 欄（頁面依站切換）
    tables = {}
    for sid, data in results:
        for name, t in data["tables"].items():
            m = tables.setdefault(name, {"columns": ["site"] + t["columns"], "rows": []})
            m["rows"] += [{"site": sid, **r} for r in t["rows"]]
    files_rows = []
    for f in sorted(glob.glob(os.path.join(ai_dir, "*.xlsx"))):
        b = os.path.basename(f)
        sid = next((k for k, p in prefixes.items() if p and b.startswith(p)), None)
        if not sid:
            st = "略過：檔名前綴不認得"
        else:
            daily_f, page_f = ai_use.get(sid, ({}, None))
            if b not in daily_f:
                st = "略過：讀不了（見執行紀錄）"
            else:
                st = f"使用：每日數列（{daily_f[b][0]}～{daily_f[b][1]}）"
                if page_f and page_f[0] == b:
                    st += f"＋逐頁表（期間 {page_f[1]}～{page_f[2]}，最接近最近三個完整月）"
                else:
                    st += "；逐頁表不用這份"
        files_rows.append({"site": sid or "", "file": b, "status": st})
    tables["ai_files"] = {"columns": ["site", "file", "status"], "rows": files_rows}
    first = results[0][1]
    data = {"schema": "clinic-search-dashboard-v1", "generated_at": first["generated_at"], "sites": [s_["id"] for s_ in sites],
            "end": first["end"], "run_date": first["run_date"], "tables": tables, "meta": first["meta"]}
    tag = f"{data['end']}_run{data['run_date']}"
    out = os.path.join(out_dir, f"dashboard_data_{tag}.json")
    shown = os.path.relpath(out, HERE) if os.path.abspath(out).startswith(HERE + os.sep) else out   # 紀錄裡不寫家目錄路徑
    with open(out, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
    # 細節（命中數、匯出檔、商家檔案錯誤）只寫進執行紀錄；終端機只印產出檔路徑與警告則數（加 --verbose 才印細節）
    for line in ["各類命中數："] + [f"  [{r['site']}] {r['category']}：{r['hits']}" for r in tables["rule_counts"]["rows"]] + \
            [f"  匯出檔 {r['file']}：{r['status']}" for r in files_rows] + \
            [f"！Google 商家檔案憑證錯誤（商家檔案那幾張表留空，其他照常）：{x}" for x in gbp_auth] + \
            [f"！改版新表產生失敗（health 等 9 張表留空，其他照常）：{x}" for x in ins_err] + \
            [f"已寫入 {shown}（{os.path.getsize(out):,} bytes）；API 呼叫 {calls} 次（其中商家檔案 {gbp_calls} 次）"]:
        if VERBOSE:
            print(line)
        logs.append(line)
    lp = os.path.join(out_dir, f"run_log_{tag}.txt")
    with open(lp, "w", encoding="utf-8") as f:
        f.write("\n".join(logs) + "\n")
    n_warn = sum(len(w) for w in warn_all)
    print(f"完成：{shown}")
    print(f"執行紀錄（含數字與細節）：{os.path.relpath(lp, HERE) if os.path.abspath(lp).startswith(HERE + os.sep) else lp}")
    print(f"警告 {n_warn} 則" + ("（見上方開頭是「！」的行；細節在執行紀錄）" if n_warn else ""))
    print("下一步：python3 render.py（在 out/ 裡組成 dashboard.html）")
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description="搜尋成效儀表板抓數（唯讀；config 裡的每一站一起跑）")
    ap.add_argument("--config", default=os.path.join(HERE, "config.json"), help="設定檔（預設：專案裡的 config.json）")
    ap.add_argument("--out-dir", help="輸出資料夾（預設：專案裡的 out/；有 --asof 時預設是 out/asof-<日期>/）")
    ap.add_argument("--ai-exports", default=os.path.join(HERE, "ai_exports"),
                    help="生成式 AI 成效報表 xlsx 的資料夾（預設：專案裡的 ai_exports/）")
    ap.add_argument("--start", help="驗收模式起日 YYYY-MM-DD（要和 --end 一起給；只算對照數字，不產儀表板資料檔）")
    ap.add_argument("--end", help="驗收模式迄日 YYYY-MM-DD")
    ap.add_argument("--asof", help="假裝今天是這一天（測試用；預設＝今天）。沒給 --out-dir 時輸出放 out/asof-<日期>/，"
                                   "render.py 預設不會讀，不會蓋過正式月報")
    ap.add_argument("--site", help="驗收模式只跑這一站（填 sites[].id）；預設全部")
    ap.add_argument("--verbose", action="store_true",
                    help="把詳細紀錄（含流量與轉換數字）也印在終端機；預設只寫進 out/ 裡的執行紀錄，避免數字跑進 AI 助理的對話")
    a = ap.parse_args(argv)
    global VERBOSE
    VERBOSE = a.verbose
    if not os.path.exists(a.config):
        shown_ = os.path.relpath(a.config, HERE) if os.path.abspath(a.config).startswith(HERE + os.sep) else ("~" + a.config[len(os.path.expanduser("~")):] if a.config.startswith(os.path.expanduser("~") + os.sep) else a.config)
        print(f"停止：找不到設定檔 {shown_}。第一次使用請先：cp config.example.json config.json，再填入你自己的網站資料。",
              file=sys.stderr)
        return 2
    try:
        with open(a.config, encoding="utf-8") as f:
            cfg = json.load(f)
    except ValueError as e:
        print(f"停止：設定檔不是合法 JSON（{e}）", file=sys.stderr)
        return 2
    probs = check_config(cfg)
    if probs:
        print("停止：設定檔有問題：\n  " + "\n  ".join(probs), file=sys.stderr)
        return 2
    dates = {}
    for k in ("asof", "start", "end"):
        v = getattr(a, k)
        try:
            dates[k] = d(v) if v else None
        except ValueError:
            print(f"停止：--{k} 的日期格式要是 YYYY-MM-DD", file=sys.stderr)
            return 2
    today = dates["asof"] or today_date()
    out_dir = a.out_dir
    if not out_dir:
        # --asof 是測試：輸出放子資料夾，render.py 預設只看 out/ 頂層，未來月份的測試檔不會蓋過之後正常產生的正式月報
        out_dir = os.path.join(HERE, "out", f"asof-{today.isoformat()}") if a.asof else os.path.join(HERE, "out")
    try:
        res = run(cfg, today, out_dir, a.ai_exports, dates["start"], dates["end"], a.site)
    except Exception as e:  # API 錯誤或資料異常：停下來。終端機只印服務、狀態碼、處理建議與紀錄檔位置
        print("停止：" + err_summary(e), file=sys.stderr)
        if getattr(e, "csd_check_aborted", False):
            print("這次驗收中途停止，沒有更新對帳檔：out/ 裡的 check_*.json 與 check_log 維持上一次完整跑完的版本。", file=sys.stderr)
        if isinstance(e, StopError) and not e.detail and not getattr(e, "csd_log", None):
            return 2   # 參數檢查這類停止：訊息本身就是全部，不另外寫紀錄檔
        lp = write_error_log(out_dir, e)
        if lp:
            print(f"細節（遮蔽憑證後的請求網址、Google 回應與到停下為止的執行紀錄）寫在 {shown_path(lp)}，這個檔只在你的電腦上"
                  + ("。" if VERBOSE else "；要直接印在終端機請加 --verbose。"), file=sys.stderr)
        else:
            print("細節沒辦法寫進 out/ 的紀錄檔（資料夾無法寫入）；要看細節請加 --verbose 再跑一次。", file=sys.stderr)
        if VERBOSE:
            print("細節：" + err_detail(e), file=sys.stderr)
        return 2
    if a.asof and not a.out_dir and isinstance(res, str):
        print(f"注意：這是 --asof 測試輸出，放在 {shown_path(out_dir)}（render.py 預設不會讀這個資料夾，上面那行「下一步」不適用）。要看就執行："
              f"python3 render.py --data {shown_path(res)} --out {shown_path(os.path.join(out_dir, 'dashboard.html'))}")
    if isinstance(res, list) and res:   # 驗收模式：有站的必要檢查不通過
        return 1
    return 0


def today_date():
    """沒給 --asof 時的「今天」（測試可以換掉）。"""
    return datetime.date.today()


def shown_path(p):
    """終端機與紀錄裡顯示的路徑：在專案裡就寫相對路徑（不寫出家目錄）。"""
    return os.path.relpath(p, HERE) if os.path.abspath(p).startswith(HERE + os.sep) else p


def write_error_log(out_dir, e):
    """停下時把細節寫進 out/error_log_<時間>.txt（只在本機）：遮蔽憑證後的例外訊息、請求網址、Google 回應，
    以及到停下為止的執行紀錄。寫不進去回傳 None。"""
    try:
        os.makedirs(out_dir, exist_ok=True)
        lp = os.path.join(out_dir, f"error_log_{datetime.datetime.now().strftime('%Y%m%d-%H%M%S')}.txt")
        lines = [f"停止時間：{datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}", "停止：" + err_summary(e),
                 "細節：" + err_detail(e), "", "== 到停下為止的執行紀錄"] + list(getattr(e, "csd_log", []) or ["（沒有）"])
        with open(lp, "w", encoding="utf-8") as f:
            f.write(scrub("\n".join(lines)) + "\n")
        return lp
    except OSError:
        return None


def site_cfg(cfg, site):
    """站台設定＝上層預設＋站台覆寫；thresholds_override 逐條覆寫。選用的清單／字典補上空值。"""
    import copy
    c = copy.deepcopy({k: v for k, v in cfg.items() if k != "sites"})
    for k, v in site.items():
        if k != "thresholds_override":
            c[k] = copy.deepcopy(v)
    for grp, vals in (site.get("thresholds_override") or {}).items():
        c["thresholds"].setdefault(grp, {}).update(vals)
    for k, v in (("page_notes", {}), ("site_notes", []), ("known_bot_queries", []), ("title_strip_suffixes", []),
                 ("ga4_exclude_countries", []), ("check_pages", []), ("page_note_patterns", []), ("topic_groups", []),
                 ("events", []), ("ga4_gaps", [])):
        if c.get(k) is None:
            c[k] = copy.deepcopy(v)
    return c


if __name__ == "__main__":
    sys.exit(main())
