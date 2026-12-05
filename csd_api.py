"""唯讀 Google API 模組：Search Console、GA4、Google 商家檔案（只有讀取）。

這個檔只做三件事：
1. 從「本機憑證檔」讀 client_id／client_secret／refresh_token，換成短期 access token（只放在記憶體）。
2. 呼叫下面列出的讀取端點，回傳 JSON。
3. 出錯時丟出 ApiError，訊息裡的任何憑證樣式字串都會先遮蔽。

不做、也做不到的事：
- 沒有任何寫入端點（回覆評論、發貼文、修改商家資料、改網站內容、送出網址通知……一律沒有）。
  _request() 只放行下面 ALLOWED 白名單裡的網址與方法，其他一律拒絕。
- 不 print token、secret；錯誤訊息也不帶回應裡的憑證欄位。
- ApiError 的訊息本身不含請求網址、資源／地點編號與 Google 回應內文（那些放在 e.detail，只進本機紀錄檔）。

憑證檔位置：預設 ~/.config/clinic-search-dashboard/credentials.json，
可用環境變數 CSD_CONFIG_DIR 改資料夾。檔案由 auth.py 產生（macOS／Linux：權限 600、資料夾 700；
Windows 沒有權限位元，這裡不檢查，請照 auth.py --check 列出的 icacls 步驟自己確認）。
只用 Python 標準函式庫。
"""
import datetime
import json
import os
import re
import stat
import time
import urllib.error
import urllib.parse
import urllib.request

TOKEN_URL = "https://oauth2.googleapis.com/token"
GSC_API = "https://www.googleapis.com/webmasters/v3"
GA4_DATA = "https://analyticsdata.googleapis.com/v1beta"
GBP_V4 = "https://mybusiness.googleapis.com/v4"
GBP_PERF = "https://businessprofileperformance.googleapis.com/v1"
GA4_ADMIN = "https://analyticsadmin.googleapis.com/v1beta"
GBP_ACCOUNTS = "https://mybusinessaccountmanagement.googleapis.com/v1"
GBP_INFO = "https://mybusinessbusinessinformation.googleapis.com/v1"
TIMEOUT = 90
USER_AGENT = "clinic-search-dashboard/1.0 (read-only)"

SCOPES = {
    "gsc": "https://www.googleapis.com/auth/webmasters.readonly",
    "ga4": "https://www.googleapis.com/auth/analytics.readonly",
    # Google 商家檔案 API 沒有唯讀 scope，只有 business.manage（它本身允許寫入）。
    # 本模組不呼叫任何寫入端點：見下面 ALLOWED 白名單。
    "gbp": "https://www.googleapis.com/auth/business.manage",
}
REQUIRED_KEYS = ("client_id", "client_secret", "refresh_token")

# AI 助理來源（GA4 的 sessionSource 用 PARTIAL_REGEXP 比對，不分大小寫）
GA4_AI_SOURCE_REGEX = (r"chatgpt|openai|perplexity|gemini|copilot|claude|anthropic|"
                       r"you\.com|poe\.com|deepseek|mistral|character\.ai|felo|kagi")

# 放行的（方法, 網址樣式）。網址先去掉查詢字串再比對。這裡沒有的一律拒絕。
ALLOWED = [
    ("POST", re.compile(r"^https://oauth2\.googleapis\.com/token$")),
    # Search Console 成效查詢（searchAnalytics.query 是讀取，只是用 POST 帶查詢條件）
    ("POST", re.compile(r"^https://www\.googleapis\.com/webmasters/v3/sites/[^/]+/searchAnalytics/query$")),
    # GA4 Data API runReport（讀取，用 POST 帶報表條件）
    ("POST", re.compile(r"^https://analyticsdata\.googleapis\.com/v1beta/properties/\d+:runReport$")),
    # 商家檔案：每日成效、每月發現關鍵字、評論清單（都是 GET）
    ("GET", re.compile(r"^https://businessprofileperformance\.googleapis\.com/v1/locations/\d+:fetchMultiDailyMetricsTimeSeries$")),
    ("GET", re.compile(r"^https://businessprofileperformance\.googleapis\.com/v1/locations/\d+/searchkeywords/impressions/monthly$")),
    ("GET", re.compile(r"^https://mybusiness\.googleapis\.com/v4/accounts/\d+/locations/\d+/reviews$")),
    # 只給 auth.py --list 用：列出這個 Google 帳號看得到的資源與編號，方便填 config（都是 GET）
    ("GET", re.compile(r"^https://www\.googleapis\.com/webmasters/v3/sites$")),
    ("GET", re.compile(r"^https://analyticsadmin\.googleapis\.com/v1beta/accountSummaries$")),
    ("GET", re.compile(r"^https://mybusinessaccountmanagement\.googleapis\.com/v1/accounts$")),
    ("GET", re.compile(r"^https://mybusinessbusinessinformation\.googleapis\.com/v1/accounts/\d+/locations$")),
]


SERVICE_NAMES = {"gsc": "Search Console", "ga4": "GA4", "gbp": "Google 商家檔案"}
NET_HINT = "。請確認這台電腦連得上網路（公司網路或 VPN 可能擋住 Google），稍後再執行一次"


class ApiError(RuntimeError):
    """API 回非 2xx、連線失敗或憑證有問題。訊息已遮蔽憑證。

    str(e)（訊息本身）只有服務名稱、HTTP 狀態碼與處理建議，不含請求網址、資源／地點編號、站台網址或 Google 回應內文，
    可以印在終端機。網址與回應內文（已遮蔽憑證）放在 e.detail，只寫進 out/ 裡的本機紀錄檔，或加 --verbose 才印出來。"""

    def __init__(self, message, detail="", status=None, service=None):
        super().__init__(message)
        self.detail = detail
        self.status = status
        self.service = service


# ───────────────────────── 遮蔽 ─────────────────────────

_SECRET_JSON = re.compile(r'"(access_token|refresh_token|client_secret|id_token|code|code_verifier)"\s*:\s*"[^"]*"')


def scrub(text):
    """把看起來像憑證的字串塗掉，才允許出現在錯誤訊息或執行紀錄裡。"""
    text = str(text)
    text = _SECRET_JSON.sub(r'"\1":"[已遮蔽]"', text)
    text = re.sub(r"ya29\.[\w\-.]+", "[已遮蔽]", text)
    text = re.sub(r"1//[\w\-.]+", "[已遮蔽]", text)                     # refresh token 常見開頭
    text = re.sub(r"GOCSPX-[\w\-]+", "[已遮蔽]", text)                  # client secret 常見開頭
    text = re.sub(r"(?i)bearer\s+[\w\-.]+", "Bearer [已遮蔽]", text)
    text = re.sub(r"(?i)(access_token|refresh_token|client_secret|id_token)([\"'=: ]+)[A-Za-z0-9_\-./+]{8,}",
                  r"\1\2[已遮蔽]", text)
    return text


# ───────────────────────── 憑證 ─────────────────────────

def config_dir():
    """憑證資料夾：環境變數 CSD_CONFIG_DIR，沒設就用 ~/.config/clinic-search-dashboard。"""
    p = os.environ.get("CSD_CONFIG_DIR") or os.path.join(os.path.expanduser("~"), ".config", "clinic-search-dashboard")
    return os.path.abspath(os.path.expanduser(p))


def credentials_path():
    return os.path.join(config_dir(), "credentials.json")


def _too_open(path, allowed):
    """權限比 allowed 寬（群組或其他人有任何權限）就回傳 True。Windows 不檢查。"""
    if os.name != "posix":
        return False
    mode = stat.S_IMODE(os.stat(path).st_mode)
    return bool(mode & ~allowed)


def _shown(path):
    """給訊息用的路徑：家目錄換成 ~，不把使用者名稱帶進終端機或 AI 對話。"""
    home = os.path.expanduser("~")
    return "~" + path[len(home):] if path == home or path.startswith(home + os.sep) else path


def default_loader(service):
    """讀本機憑證檔（三個服務共用同一組；scope 在授權時一次取得）。不回傳也不印出任何值以外的東西。"""
    p = credentials_path()
    if not os.path.exists(p):
        raise ApiError(f"找不到憑證檔 {_shown(p)}。請先執行：python3 auth.py --client-secret <下載的 client secret JSON>")
    if _too_open(os.path.dirname(p), 0o700) or _too_open(p, 0o600):
        raise ApiError(f"憑證檔或它的資料夾權限太寬（資料夾要 700、檔案要 600）。請執行 python3 auth.py --check 看哪裡不對。")
    try:
        with open(p, encoding="utf-8") as f:
            tok = json.load(f)
    except (OSError, ValueError) as e:
        raise ApiError(f"憑證檔讀不起來或不是合法 JSON（{type(e).__name__}）。請重新執行 auth.py。")
    missing = [k for k in REQUIRED_KEYS if not tok.get(k)]
    if missing:
        raise ApiError(f"憑證檔缺欄位 {missing}。請重新執行 auth.py。")
    granted = tok.get("scopes") or []
    if granted and SCOPES[service] not in granted:
        raise ApiError(f"授權時沒有勾選 {service} 需要的權限（{SCOPES[service]}）。請重新執行 auth.py 並全部勾選。")
    return tok


# 取得憑證的函式（service → dict）。測試或特殊環境可以換掉它；預設讀上面的本機檔。
CREDENTIAL_LOADER = default_loader
_TOKEN_CACHE = {}


def access_token(service):
    """用 refresh token 換短期 access token。回傳值只能拿去當請求標頭，絕不可 print 或寫檔。"""
    if service not in SCOPES:
        raise ApiError(f"不認得的服務「{service}」")
    now = time.monotonic()
    cached = _TOKEN_CACHE.get(service)
    if cached and now < cached[1]:
        return cached[0]
    tok = CREDENTIAL_LOADER(service)
    data = urllib.parse.urlencode({"client_id": tok["client_id"], "client_secret": tok["client_secret"],
                                   "refresh_token": tok["refresh_token"], "grant_type": "refresh_token"}).encode()
    try:
        _check_allowed("POST", TOKEN_URL)
        req = urllib.request.Request(TOKEN_URL, data=data, method="POST", headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=40) as r:
            body = json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        # 刻意不顯示回應內容，避免帶出憑證片段
        raise ApiError(f"HTTP {e.code}：{SERVICE_NAMES.get(service, service)} 換 access token 失敗。常見原因：refresh token 被撤銷、過期，"
                       f"或 OAuth 同意畫面還在「測試」狀態（測試狀態的 refresh token 7 天就失效）。請重新執行 auth.py。")
    except urllib.error.URLError as e:
        raise ApiError(f"{SERVICE_NAMES.get(service, service)} 換 token 時連不上網路（{scrub(e.reason)}）{NET_HINT}")
    at = body.get("access_token")
    if not at:
        raise ApiError(f"{SERVICE_NAMES.get(service, service)} 的回應裡沒有 access token。請重新執行 auth.py。")
    lifetime = int(body.get("expires_in") or 0)
    if lifetime > 0:
        renew_at = now + lifetime - min(60, lifetime / 10)
        _TOKEN_CACHE[service] = (at, renew_at)
    return at


# ───────────────────────── 請求 ─────────────────────────

def _check_allowed(method, url):
    base = url.split("?", 1)[0]
    if not any(m == method and rx.match(base) for m, rx in ALLOWED):
        raise ApiError("拒絕：這個請求不在唯讀白名單裡（本模組只允許讀取端點）", detail=f"{method} {scrub(base)}")


def _request(service, method, url, payload=None):
    _check_allowed(method, url)
    headers = {"Authorization": "Bearer " + access_token(service), "User-Agent": USER_AGENT}
    data = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    svc, where = SERVICE_NAMES.get(service, service), scrub(url.split("?")[0])
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            body = resp.read()
            return json.loads(body.decode("utf-8", "replace")) if body else {}
    except urllib.error.HTTPError as e:
        raw = scrub(e.read().decode("utf-8", "replace"))[:600]
        hint = ""
        if e.code in (401, 403):
            hint = ("（憑證或權限問題：確認 config 填的網站／資源／地點是這個 Google 帳號有權限的、"
                    "對應的 API 已在 Google Cloud 專案啟用；商家檔案 API 需要先向 Google 申請使用權限）")
        elif e.code == 429:
            hint = "（配額用完，晚點再試）"
        # 訊息只放服務、狀態碼、處理建議；網址（含資源／地點編號、站台網址）與 Google 回應內文只放 detail
        raise ApiError(f"{svc} 回應 HTTP {e.code}{hint}", detail=f"請求：{method} {where}\n回應：{raw}",
                       status=e.code, service=service)
    except urllib.error.URLError as e:
        # 原因（例如 timed out、Connection refused）不含網址或編號，留在訊息裡：retry5xx 要靠它判斷逾時重試
        raise ApiError(f"{svc} 連線失敗（{scrub(e.reason)}）{NET_HINT}", detail=f"請求：{method} {where}", service=service)
    except TimeoutError:
        raise ApiError(f"{svc} 逾時（{TIMEOUT} 秒內沒回應）", detail=f"請求：{method} {where}", service=service)


# ───────────────────────── 參數檢查 ─────────────────────────

def _prop(prop):
    p = str(prop).strip()
    p = p if p.startswith("properties/") else "properties/" + p
    if not re.fullmatch(r"properties/\d+", p):
        raise ApiError("GA4 資源編號格式不對（要是 properties/ 後面接數字，或只有數字）")
    return p


def _num_id(value, kind, prefix):
    v = str(value or "").strip()
    if v.startswith(prefix + "/"):
        v = v[len(prefix) + 1:]
    if not re.fullmatch(r"\d+", v):
        raise ApiError(f"商家檔案的{kind}格式不對（要是數字，或 {prefix}/數字）")
    return v


def _gsc_site(site):
    s = str(site or "").strip()
    if not (s.startswith("sc-domain:") or re.match(r"^https?://", s)):
        raise ApiError("Search Console 資源格式不對（要是 sc-domain:網域 或 https://網址/）")
    return s


def _date(x):
    return x if isinstance(x, datetime.date) else datetime.date.fromisoformat(str(x))


# ───────────────────────── Search Console ─────────────────────────

def gsc_query(site, start, end, dims=("query",), filters=None, row_limit=25000, start_row=0,
              data_state="all", search_type="web"):
    """成效查詢（searchAnalytics.query）。回傳 rows 清單。
    filters 例：[{"dimension": "query", "operator": "equals", "expression": "某查詢"}]"""
    body = {"startDate": str(start), "endDate": str(end), "dimensions": list(dims),
            "rowLimit": row_limit, "dataState": data_state, "type": search_type}
    if start_row:
        body["startRow"] = start_row
    if filters:
        body["dimensionFilterGroups"] = [{"filters": filters}]
    url = f"{GSC_API}/sites/{urllib.parse.quote(_gsc_site(site), safe='')}/searchAnalytics/query"
    return _request("gsc", "POST", url, body).get("rows", [])


# ───────────────────────── GA4 ─────────────────────────

def ga4_report(prop, start, end, dims=("date",), metrics=("sessions",), dim_filter=None, order_bys=None, limit=1000):
    """GA4 runReport。dim_filter 直接給 GA4 的 dimensionFilter 物件。"""
    body = {"dateRanges": [{"startDate": str(start), "endDate": str(end)}],
            "dimensions": [{"name": d} for d in dims], "metrics": [{"name": m} for m in metrics], "limit": limit}
    if dim_filter:
        body["dimensionFilter"] = dim_filter
    if order_bys:
        body["orderBys"] = order_bys
    return _request("ga4", "POST", f"{GA4_DATA}/{_prop(prop)}:runReport", body)


def ga4_rows(report):
    """把 runReport 回應攤成 [(維度值 list, 指標值 list)]。"""
    return [([d.get("value") for d in r.get("dimensionValues", [])], [m.get("value") for m in r.get("metricValues", [])])
            for r in report.get("rows", [])]


# ───────────────────────── Google 商家檔案（唯讀）─────────────────────────

GBP_DAILY_METRICS = (
    "BUSINESS_IMPRESSIONS_DESKTOP_SEARCH", "BUSINESS_IMPRESSIONS_MOBILE_SEARCH",
    "BUSINESS_IMPRESSIONS_DESKTOP_MAPS", "BUSINESS_IMPRESSIONS_MOBILE_MAPS",
    "WEBSITE_CLICKS", "CALL_CLICKS", "BUSINESS_DIRECTION_REQUESTS",
    "MESSAGING_CLICKS", "BUSINESS_BOOKINGS",
)


def gbp_performance_daily(location, start, end, metrics=GBP_DAILY_METRICS):
    """每日成效（fetchMultiDailyMetricsTimeSeries）。location＝設定檔的地點編號。"""
    loc = _num_id(location, "地點編號", "locations")
    s, e = _date(start), _date(end)
    q = "&".join(f"dailyMetrics={m}" for m in metrics)
    q += (f"&dailyRange.start_date.year={s.year}&dailyRange.start_date.month={s.month}&dailyRange.start_date.day={s.day}"
          f"&dailyRange.end_date.year={e.year}&dailyRange.end_date.month={e.month}&dailyRange.end_date.day={e.day}")
    return _request("gbp", "GET", f"{GBP_PERF}/locations/{loc}:fetchMultiDailyMetricsTimeSeries?{q}")


def gbp_keywords_monthly(location, year, month, page_size=100):
    """某個月的「發現關鍵字」曝光。值是 insightsValue.value（精確）或 insightsValue.threshold（只給門檻）。"""
    loc = _num_id(location, "地點編號", "locations")
    out, token = [], None
    while True:
        url = (f"{GBP_PERF}/locations/{loc}/searchkeywords/impressions/monthly"
               f"?monthlyRange.startMonth.year={year}&monthlyRange.startMonth.month={month}"
               f"&monthlyRange.endMonth.year={year}&monthlyRange.endMonth.month={month}&pageSize={page_size}")
        if token:
            url += "&pageToken=" + urllib.parse.quote(token, safe="")
        r = _request("gbp", "GET", url)
        out += r.get("searchKeywordsCounts", [])
        token = r.get("nextPageToken")
        if not token:
            return out


def gbp_reviews(account, location, page_size=50):
    """讀全部評論（唯讀）。回傳 (摘要, 評論清單)。摘要＝{"total": 總則數, "average": 平均星等}。"""
    acc = _num_id(account, "帳號編號", "accounts")
    loc = _num_id(location, "地點編號", "locations")
    reviews, token, first = [], None, None
    while True:
        url = f"{GBP_V4}/accounts/{acc}/locations/{loc}/reviews?pageSize={page_size}"
        if token:
            url += "&pageToken=" + urllib.parse.quote(token, safe="")
        r = _request("gbp", "GET", url)
        first = first or r
        reviews += r.get("reviews", [])
        token = r.get("nextPageToken")
        if not token:
            break
    return {"total": (first or {}).get("totalReviewCount"), "average": (first or {}).get("averageRating")}, reviews


# ───────────────────────── 查編號用（auth.py --list）：只列出名稱與編號 ─────────────────────────

def _pages(service, url, key):
    out, token = [], None
    while True:
        u = url + (("&" if "?" in url else "?") + "pageToken=" + urllib.parse.quote(token, safe="") if token else "")
        r = _request(service, "GET", u)
        out += r.get(key, [])
        token = r.get("nextPageToken")
        if not token:
            return out


def gsc_sites():
    """這個帳號在 Search Console 有權限的資源（siteUrl 就是 config 的 gsc_site／gsc_domain_site）。"""
    return _request("gsc", "GET", f"{GSC_API}/sites").get("siteEntry", [])


def ga4_account_summaries():
    """GA4 帳戶與資源清單（property 就是 config 的 ga4_property）。需要在 Google Cloud 啟用 Google Analytics Admin API。"""
    return _pages("ga4", f"{GA4_ADMIN}/accountSummaries?pageSize=200", "accountSummaries")


def gbp_accounts():
    """商家檔案帳號清單（name＝accounts/數字）。"""
    return _pages("gbp", f"{GBP_ACCOUNTS}/accounts?pageSize=20", "accounts")


def gbp_locations(account):
    """某個商家檔案帳號底下的地點（name＝locations/數字、title＝商家名稱）。"""
    acc = _num_id(account, "帳號編號", "accounts")
    return _pages("gbp", f"{GBP_INFO}/accounts/{acc}/locations?readMask=name,title&pageSize=100", "locations")
