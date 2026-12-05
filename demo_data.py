#!/usr/bin/env python3
"""示範資料產生器：完全離線、不需要任何憑證。

做法：用固定亂數種子造一個「明顯是假的」世界（範例診所官網 www.example.com、範例衛教部落格
blog.example.com、範例工具站 tools.example.com），再用一個假的 API 物件回答 build_data.py 的每一個查詢，
所以示範資料和正式資料走的是「同一套」計算流程，六個分頁都會有東西可看。

設定檔用的就是專案裡的 config.example.json（只把幾個示範專用的地方覆寫掉，例如不連網檢查 API 規格）。

用法：
    python3 demo_data.py            # 產生 out/demo/dashboard_data_*.json（之後 python3 render.py --demo 會用它）
    python3 render.py --demo        # 直接產生示範資料並組成 out/demo_dashboard.html（一般用這個就好）

這裡的數字、網址、站名、關鍵字全部是編的，和任何真實診所無關。
"""
import bisect
import contextlib
import copy
import datetime
import io
import json
import math
import os
import random
import re
import sys
import tempfile
import zipfile
from collections import defaultdict
from xml.sax.saxutils import escape

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import build_data  # noqa: E402
import csd_api  # noqa: E402

SEED = 20261204
TODAY = datetime.date(2026, 12, 4)          # 示範世界的「今天」：上個月＝2026-11
WORLD_START = datetime.date(2025, 9, 1)
GSC_LAST = TODAY - datetime.timedelta(days=2)   # Search Console 約晚 2 天
GBP_LAST = TODAY - datetime.timedelta(days=3)   # 商家檔案每日資料約晚 2～4 天
BRAND_FIRST = datetime.date(2026, 3, 1)     # 假設 Google 品牌分類從這天起才有資料
D = datetime.timedelta

ORIGIN = {"clinic": "https://www.example.com", "blog": "https://blog.example.com", "tools": "https://tools.example.com"}
START = {"clinic": datetime.date(2026, 2, 15), "blog": WORLD_START, "tools": WORLD_START}   # 診所官網 2026-02-15 改版
CLINIC_GA4_GAP = (datetime.date(2026, 6, 10), datetime.date(2026, 6, 12))   # 示範：追蹤碼暫時遺失

# ───────────────────────── 世界設定 ─────────────────────────
# 頁面：路徑 → (標題, 非搜尋流量的日均基數, 轉換點擊率, 點到姊妹站的比率)
PAGES = {
    "clinic": {
        "/": ("範例診所｜兒科・家醫科門診", 30, 0.060, 0),
        "/clinic-hours/": ("門診時間與掛號方式", 18, 0.090, 0),
        "/doctors/": ("醫師團隊", 6, 0.030, 0),
        "/vaccine/": ("兒童疫苗接種｜自費與公費疫苗", 4, 0.004, 0),
        "/flu-vaccine/": ("流感疫苗接種｜開打時間與注意事項", 3, 0.030, 0),
        "/growth-clinic/": ("兒童生長門診｜身高評估與骨齡", 3, 0.050, 0),
        "/allergy-clinic/": ("過敏氣喘門診", 2, 0.040, 0),
        "/sleep-clinic/": ("兒童睡眠門診｜打呼與睡眠呼吸中止", 1, 0.035, 0),
        "/weight-clinic/": ("兒童體重管理門診", 1, 0.030, 0),
        "/skin-clinic/": ("皮膚科門診｜濕疹與青春痘", 2, 0.006, 0),
        "/qa/": ("常見問答", 3, 0.050, 0),
        "/articles/fever-guide/": ("孩子發燒怎麼辦？居家照顧與就醫時機", 1, 0.010, 0),
        "/news/holiday-hours/": ("連假門診公告", 5, 0.080, 0),
    },
    "blog": {
        "/": ("範例衛教部落格", 12, 0.0, 0.010),
        "/fever-in-kids/": ("孩子發燒幾度要看醫生？", 2, 0.002, 0.004),
        "/cough-at-night/": ("小孩晚上咳不停怎麼辦", 1, 0.0, 0.0),
        "/growth-chart-guide/": ("生長曲線怎麼看", 2, 0.0, 0.030),
        "/height-prediction/": ("孩子身高預測：骨齡與遺傳身高", 1, 0.0, 0.020),
        "/vaccine-schedule/": ("兒童疫苗時程表", 1, 0.0, 0.010),
        "/sleep-training/": ("寶寶睡眠訓練", 2, 0.0, 0.0),
        "/screen-time/": ("孩子看 3C 多久算太久", 2, 0.0, 0.0),
        "/constipation/": ("小孩便秘怎麼辦", 1, 0.0, 0.0),
        "/eczema-care/": ("異位性皮膚炎居家照顧", 1, 0.0, 0.005),
        "/picky-eating/": ("孩子挑食怎麼辦", 1, 0.0, 0.0),
        "/enterovirus/": ("腸病毒症狀與照顧", 1, 0.0, 0.0),
        "/flu-vs-cold/": ("流感和感冒怎麼分", 1, 0.0, 0.0),
        "/rsv-vs-flu/": ("RSV 和流感差在哪", 1, 0.0, 0.0),
        "/archive/2019-travel-notes/": ("2019 親子旅行筆記", 3, 0.0, 0.0),
    },
}
TITLE_SUFFIX = {"clinic": "｜範例診所", "blog": " - 範例衛教部落格"}
NOV = datetime.date(2026, 11, 1)

# 查詢：(站, 查詢, 頁面, 平均排名, 日均曝光, 點閱率倍數, 選項)
# 選項：brand＝Google 判為品牌字；regex_brand＝Google 判非品牌、但符合設定檔品牌字樣；season＝季節；
#       nov＝上個月的變化 {"pos": 排名加減, "impr": 曝光倍數, "ctr": 點閱率倍數}；start＝從哪天起才有；
#       bot＝機器查詢（幾乎都不是台灣、香港）；anchor＝頁內錨點也有曝光
Q = [
    ("clinic", "範例診所", "/", 1.0, 25, 1.6, {"brand": 1}),
    ("clinic", "範例診所 門診時間", "/clinic-hours/", 1.0, 12, 1.6, {"brand": 1}),
    ("clinic", "範例診所 評價", "/", 1.3, 4, 1.2, {"brand": 1}),
    ("clinic", "example clinic", "/", 1.1, 2, 1.2, {"regex_brand": 1}),
    ("clinic", "範例市 小兒科", "/", 3.2, 30, 0.9, {}),
    ("clinic", "範例市 兒科 推薦", "/", 4.5, 14, 0.9, {}),
    ("clinic", "範例區 小兒科 夜診", "/clinic-hours/", 2.4, 10, 1.0, {}),
    ("clinic", "兒童疫苗", "/vaccine/", 3.1, 40, 0.3, {}),
    ("clinic", "公費疫苗 時程", "/vaccine/", 4.0, 25, 0.35, {}),
    ("clinic", "自費疫苗 價格", "/vaccine/", 6.5, 15, 0.5, {}),
    ("clinic", "流感疫苗 開打", "/flu-vaccine/", 3.0, 45, 1.0, {"season": "flu"}),
    ("clinic", "流感疫苗 幾歲", "/flu-vaccine/", 4.2, 20, 1.0, {"season": "flu"}),
    ("clinic", "兒童 生長門診", "/growth-clinic/", 5.5, 12, 1.0, {"nov": {"pos": -2.0}}),
    ("clinic", "骨齡 檢查", "/growth-clinic/", 9.5, 10, 1.0, {}),
    ("clinic", "孩子 長不高", "/growth-clinic/", 12.0, 14, 1.0, {}),
    ("clinic", "兒童 過敏 門診", "/allergy-clinic/", 7.0, 8, 1.0, {}),
    ("clinic", "氣喘 小孩 看哪科", "/allergy-clinic/", 11.0, 9, 1.0, {}),
    ("clinic", "小孩 打呼", "/sleep-clinic/", 8.5, 16, 1.0, {}),
    ("clinic", "兒童 減重 門診", "/weight-clinic/", 9.0, 6, 1.0, {"start": datetime.date(2026, 8, 1)}),
    ("clinic", "小孩 濕疹 看皮膚科", "/skin-clinic/", 6.0, 10, 1.0, {}),
    ("clinic", "兒童發燒處理", "/articles/fever-guide/", 6.0, 6, 1.0, {}),
    ("clinic", "範例市 牙科推薦", "/", 15.0, 8, 1.0, {}),
    ("clinic", "疫苗 幾歲打", "/qa/", 5.0, 6, 1.0, {"anchor": "#vaccine"}),
    ("clinic", "兒童疫苗 要打幾劑", "/vaccine/", 1.2, 5, 0.02, {}),
    ("blog", "範例衛教", "/", 1.0, 8, 1.5, {"brand": 1}),
    ("blog", "範例衛教 部落格", "/", 1.0, 3, 1.5, {"brand": 1}),
    ("blog", "孩子發燒幾度要看醫生", "/fever-in-kids/", 1.1, 12, 0.02, {}),
    ("blog", "小孩發燒 39度", "/fever-in-kids/", 2.5, 70, 0.35, {}),
    ("blog", "發燒 退燒藥 間隔", "/fever-in-kids/", 3.0, 40, 0.35, {}),
    ("blog", "兒童發燒處理", "/fever-in-kids/", 4.0, 9, 1.0, {}),
    ("blog", "小孩 晚上咳嗽", "/cough-at-night/", 2.0, 30, 0.03, {}),
    ("blog", "夜咳 怎麼辦", "/cough-at-night/", 3.5, 10, 0.6, {}),
    ("blog", "生長曲線怎麼看", "/growth-chart-guide/", 5.0, 30, 0.9, {}),
    ("blog", "生長曲線怎麼看", "/height-prediction/", 6.0, 12, 0.9, {}),
    ("blog", "生長曲線 百分位", "/growth-chart-guide/", 3.0, 25, 1.0, {}),
    ("blog", "身高預測 公式", "/height-prediction/", 4.0, 35, 1.2, {}),
    ("blog", "疫苗時程表 2026", "/vaccine-schedule/", 2.0, 40, 1.0, {}),
    ("blog", "寶寶 睡眠訓練", "/sleep-training/", 3.0, 30, 1.0, {"nov": {"ctr": 0.45}}),
    ("blog", "3C 幾歲可以看", "/screen-time/", 4.0, 120, 0.4, {}),
    ("blog", "小孩 便秘", "/constipation/", 4.0, 45, 1.0, {"nov": {"pos": 5.0}}),
    ("blog", "異位性皮膚炎 小孩", "/eczema-care/", 9.0, 30, 1.0, {}),
    ("blog", "濕疹 擦什麼", "/eczema-care/", 13.0, 20, 1.0, {}),
    ("blog", "挑食 怎麼辦", "/picky-eating/", 4.5, 20, 1.0, {"nov": {"impr": 1.9}}),
    ("blog", "腸病毒 症狀", "/enterovirus/", 3.0, 50, 1.0, {"season": "summer"}),
    ("blog", "流感 感冒 差別", "/flu-vs-cold/", 3.5, 25, 1.0, {"season": "flu"}),
    ("blog", "rsv 症狀", "/rsv-vs-flu/", 6.0, 30, 1.0, {"start": datetime.date(2026, 11, 1)}),
    ("blog", "親子旅行 2019", "/archive/2019-travel-notes/", 5.0, 15, 1.0, {}),
    ("blog", "pediatric clinic price list", "/", 6.0, 22, 0.0, {"bot": 1}),
]
SEASON = {
    "flu": {9: 0.6, 10: 2.2, 11: 1.2, 12: 1.0, 1: 1.2, 2: 0.8, 3: 0.6, 4: 0.4, 5: 0.4, 6: 0.4, 7: 0.4, 8: 0.4},
    "summer": {1: 0.4, 2: 0.4, 3: 0.6, 4: 1.0, 5: 1.5, 6: 2.0, 7: 1.8, 8: 1.4, 9: 1.2, 10: 1.3, 11: 0.5, 12: 0.4},
    "base": {11: 1.05, 12: 1.1, 1: 1.1, 7: 0.92, 8: 0.92},
}
COUNTRIES = [("twn", 0.93), ("hkg", 0.03), ("usa", 0.02), ("mys", 0.02)]
BOT_COUNTRIES = [("usa", 0.5), ("ind", 0.3), ("twn", 0.1), ("sgp", 0.1)]
CTR_AT = {1: 0.28, 2: 0.15, 3: 0.10, 4: 0.07, 5: 0.05, 6: 0.04, 7: 0.03, 8: 0.025, 9: 0.02, 10: 0.018}

# AI 匯出檔「網頁」工作表：頁面 → (AI 曝光佔該頁曝光, AI 點擊佔該頁點擊)
AI_PAGE = {
    "blog": {"/fever-in-kids/": (0.60, 0.10), "/vaccine-schedule/": (0.50, 0.60), "/cough-at-night/": (0.35, 0.30),
             "/growth-chart-guide/": (0.30, 0.25), "/height-prediction/": (0.25, 0.20), "/screen-time/": (0.06, 0.05),
             "/picky-eating/": (0.05, 0.03), "/constipation/": (0.30, 0.20), "/eczema-care/": (0.25, 0.12),
             "/sleep-training/": (0.35, 0.30), "/enterovirus/": (0.40, 0.35), "/flu-vs-cold/": (0.45, 0.55)},
    "clinic": {"/vaccine/": (0.45, 0.08), "/flu-vaccine/": (0.30, 0.25), "/growth-clinic/": (0.05, 0.02),
               "/": (0.08, 0.05), "/articles/fever-guide/": (0.50, 0.55), "/sleep-clinic/": (0.20, 0.30)},
}

# GA4 來源：(sessionSource, sessionMedium, 預設管道, 佔非搜尋流量的比例)
SOURCES = {
    "clinic": [("(direct)", "(none)", "Direct", 0.48), ("facebook.com", "referral", "Organic Social", 0.12),
               ("line", "social", "Organic Social", 0.10), ("blog", "referral", "Referral", 0.10),
               ("chatgpt.com", "referral", "Referral", 0.07), ("gemini.google.com", "referral", "Referral", 0.03),
               ("newsletter", "email", "Email", 0.05), ("bing", "organic", "Organic Search", 0.05)],
    "blog": [("(direct)", "(none)", "Direct", 0.40), ("facebook.com", "referral", "Organic Social", 0.30),
             ("chatgpt.com", "referral", "Referral", 0.10), ("perplexity.ai", "referral", "Referral", 0.04),
             ("news.example.org", "referral", "Referral", 0.10), ("bing", "organic", "Organic Search", 0.06)],
}
DEVICES = [("mobile", 0.70), ("desktop", 0.27), ("tablet", 0.03)]
PROPS = {"properties/1001": "clinic", "properties/1002": "blog", "properties/1003": "tools"}
HOST = {"clinic": "www.example.com", "blog": "blog.example.com", "tools": "tools.example.com"}


def dates(a, b):
    while a <= b:
        yield a
        a += D(days=1)


def pick(rng, weighted):
    x, acc = rng.random(), 0.0
    for k, w in weighted:
        acc += w
        if x < acc:
            return k
    return weighted[-1][0]


def noisy(rng, lam):
    """近似卜瓦松：λ 小時用伯努利，大時用常態近似。"""
    if lam <= 0:
        return 0
    if lam < 3:
        n = 0
        for _ in range(int(lam) + 1):
            if rng.random() < lam / (int(lam) + 1):
                n += 1
        return n
    return max(0, int(round(lam + rng.gauss(0, math.sqrt(lam)))))


def binom(rng, n, p):
    if n <= 0 or p <= 0:
        return 0
    if n < 20:
        return sum(1 for _ in range(n) if rng.random() < p)
    m = n * p
    return min(n, max(0, int(round(m + rng.gauss(0, math.sqrt(max(m * (1 - p), 1e-9)))))))


def ctr_at(pos):
    if pos < 10.5:
        return CTR_AT[min(10, max(1, round(pos)))]
    return 0.008 if pos < 20.5 else 0.002


def season(kind, day):
    return SEASON.get(kind or "base", SEASON["base"]).get(day.month, 1.0)


# ───────────────────────── 造世界 ─────────────────────────

class World:
    def __init__(self):
        rng = random.Random(SEED)
        self.gsc = {"clinic": [], "blog": []}    # (日期, 查詢, 網址, 國家, 品牌, 點擊, 曝光, 排名, 匿名)
        self.page_day = defaultdict(lambda: [0, 0])   # (站, 路徑, 日期) → [點擊, 曝光]
        qs = list(Q)
        for site in ("clinic", "blog"):          # 長尾查詢：查詢層看不到（Google 為保護隱私不列），但算進整站與逐頁
            paths = list(PAGES[site])
            for i in range(30):
                qs.append((site, f"（長尾查詢 {site} {i}）", paths[i % len(paths)], 8 + (i % 20), 0.5, 1.0, {"anon": 1}))
        for site, q, path, pos0, impr0, cm, opt in qs:
            first = max(START[site], opt.get("start") or START[site])
            for day in dates(first, GSC_LAST):
                trend = 1 + 0.015 * ((day - WORLD_START).days / 30.0)
                lam = impr0 * season(opt.get("season"), day) * trend
                pos, ctr_m = pos0, cm
                if day >= NOV and opt.get("nov"):
                    pos += opt["nov"].get("pos", 0)
                    lam *= opt["nov"].get("impr", 1)
                    ctr_m *= opt["nov"].get("ctr", 1)
                impr = noisy(rng, lam)
                if impr == 0:
                    continue
                p = max(1.0, pos + rng.gauss(0, 0.25))
                clicks = 0 if opt.get("bot") else binom(rng, impr, min(0.9, ctr_at(p) * ctr_m))
                country = pick(rng, BOT_COUNTRIES if opt.get("bot") else COUNTRIES)
                brand = bool(opt.get("brand"))
                url = ORIGIN[site] + path
                self.gsc[site].append((day.isoformat(), q, url, country, brand, clicks, impr, p, bool(opt.get("anon"))))
                self.page_day[(site, path, day)][0] += clicks
                self.page_day[(site, path, day)][1] += impr
                if opt.get("anchor") and rng.random() < 0.6:   # 頁內錨點列：曝光不算頁面、點擊併回主網址
                    ai_ = noisy(rng, lam * 0.3)
                    if ai_:
                        self.gsc[site].append((day.isoformat(), q, url + opt["anchor"], country, brand,
                                               binom(rng, ai_, 0.03), ai_, p + 1, False))
        for site in self.gsc:
            self.gsc[site].sort(key=lambda r: (r[0], r[1], r[2]))
        self.gsc_dates = {k: [r[0] for r in v] for k, v in self.gsc.items()}
        self._ga4(rng)
        self._gbp(rng)

    # GA4：工作階段事實表與點擊事件事實表
    def _ga4(self, rng):
        self.sess = {"clinic": [], "blog": [], "tools": []}
        self.events = {"clinic": [], "blog": [], "tools": []}
        for site in ("clinic", "blog"):
            for day in dates(START[site], TODAY - D(days=1)):
                if site == "clinic" and CLINIC_GA4_GAP[0] <= day <= CLINIC_GA4_GAP[1]:
                    continue
                trend = 1 + 0.01 * ((day - WORLD_START).days / 30.0)
                for path, (title, extra, conv, sis) in PAGES[site].items():
                    organic = int(round(self.page_day.get((site, path, day), [0, 0])[0] * 0.95))
                    srcs = [("google", "organic", "Organic Search", organic)]
                    base = extra * trend * season("base", day)
                    for src, med, ch, share in SOURCES[site]:
                        m = share
                        if site == "blog" and src == "facebook.com" and day >= NOV:
                            m *= 0.45          # 示範：社群貼文少發，上個月社群流量掉一半
                        srcs.append((src, med, ch, noisy(rng, base * m * 2.2)))
                    page_sessions = 0
                    for src, med, ch, n in srcs:
                        if n <= 0:
                            continue
                        country = "China" if (site == "blog" and rng.random() < 0.03) else "Taiwan"
                        self.sess[site].append({"d": day.strftime("%Y%m%d"), "pagePath": path, "landingPage": path,
                                                "pageTitle": title + TITLE_SUFFIX[site], "sessionSource": src,
                                                "sessionMedium": med, "sessionDefaultChannelGroup": ch,
                                                "deviceCategory": pick(rng, DEVICES), "country": country,
                                                "hostName": HOST[site], "sessions": n})
                        page_sessions += n
                    c_rate = conv * (0.72 if (site == "clinic" and day >= NOV) else 1.0)
                    for _ in range(binom(rng, page_sessions, c_rate)):
                        dom = "line.me" if rng.random() < 0.8 else "lin.ee"
                        self._event(site, day, path, dom, f"https://{dom}/")
                    for _ in range(binom(rng, page_sessions, sis)):
                        self._event(site, day, path, "www.example.com", "https://www.example.com/growth-clinic/")
                    if site == "blog" and rng.random() < 0.15:   # 新聞連結：網域含 line.me，但設定檔排除 today.line.me
                        self._event(site, day, path, "today.line.me", "https://today.line.me/tw/v2/article/example")
                    if rng.random() < 0.2:
                        self._event(site, day, path, "www.example.org", "https://www.example.org/reference")
        for day in dates(START["tools"], TODAY - D(days=1)):   # 範例工具站：從部落格過去的工作階段
            for src, med, n in (("blog", "referral", noisy(rng, 14 * (0.8 if day >= NOV else 1.0))),
                                ("(direct)", "(none)", noisy(rng, 20))):
                if n:
                    self.sess["tools"].append({"d": day.strftime("%Y%m%d"), "pagePath": "/height-calculator/",
                                               "landingPage": "/height-calculator/", "pageTitle": "身高計算機",
                                               "sessionSource": src, "sessionMedium": med,
                                               "sessionDefaultChannelGroup": "Referral" if src == "blog" else "Direct",
                                               "deviceCategory": "mobile", "country": "Taiwan",
                                               "hostName": HOST["tools"], "sessions": n})
        for k in self.sess:
            self.sess[k].sort(key=lambda r: r["d"])
            self.events[k].sort(key=lambda r: r["d"])
        self.sess_dates = {k: [r["d"] for r in v] for k, v in self.sess.items()}
        self.ev_dates = {k: [r["d"] for r in v] for k, v in self.events.items()}

    def _event(self, site, day, path, dom, url):
        self.events[site].append({"d": day.strftime("%Y%m%d"), "pagePath": path, "linkDomain": dom, "linkUrl": url,
                                  "eventName": "click", "hostName": HOST[site], "country": "Taiwan", "eventCount": 1})

    # Google 商家檔案（只有診所）
    def _gbp(self, rng):
        self.gbp_daily = {}
        for day in dates(WORLD_START, GBP_LAST):
            s = season("flu", day) ** 0.3 * (1 + 0.01 * ((day - WORLD_START).days / 30.0))
            nov = day >= NOV
            self.gbp_daily[day] = {
                "BUSINESS_IMPRESSIONS_MOBILE_SEARCH": noisy(rng, 170 * s), "BUSINESS_IMPRESSIONS_DESKTOP_SEARCH": noisy(rng, 60 * s),
                "BUSINESS_IMPRESSIONS_MOBILE_MAPS": noisy(rng, 95 * s), "BUSINESS_IMPRESSIONS_DESKTOP_MAPS": noisy(rng, 20 * s),
                "WEBSITE_CLICKS": noisy(rng, 9 * s), "CALL_CLICKS": noisy(rng, 6 * s * (0.7 if nov else 1.0)),
                "BUSINESS_DIRECTION_REQUESTS": noisy(rng, 4 * s)}
        kws = [("範例診所", 900, 0), ("範例市 小兒科", 420, -0.32), ("範例市 兒科", 260, -0.05), ("範例區 小兒科", 180, 0.10),
               ("小兒科 推薦", 150, -0.25), ("兒科 診所", 140, 0.02), ("疫苗 範例市", 90, 0.4), ("範例診所 評價", 60, 0)]
        kws += [(f"其他關鍵字 {i}", 0, 0) for i in range(12)]
        self.gbp_kw = {}
        for y, m in ((2026, 9), (2026, 10)):
            rows = []
            for kw, base, chg in kws:
                if base == 0:
                    rows.append({"searchKeyword": kw, "insightsValue": {"threshold": "15"}})
                else:
                    v = base * (1 + chg if m == 10 else 1)
                    rows.append({"searchKeyword": kw, "insightsValue": {"value": str(int(round(v * (31 / 30 if m == 10 else 1))))}})
            self.gbp_kw[(y, m)] = rows
        self.reviews = []
        day = datetime.date(2023, 1, 5)
        i = 0
        while day < TODAY - D(days=3):
            i += 1
            star = pick(rng, [("FIVE", 0.78), ("FOUR", 0.12), ("THREE", 0.04), ("TWO", 0.02), ("ONE", 0.04)])
            recent = (TODAY - day).days < 60
            rv = {"name": f"示範評論 {i}", "starRating": star, "createTime": day.isoformat() + "T02:30:00Z"}
            if rng.random() < 0.6:
                rv["comment"] = "（示範評論內文）"
            if not (recent and i % 3 == 0) and rng.random() < (0.97 if recent else 0.75):
                rv["reviewReply"] = {"comment": "（示範回覆）"}
            self.reviews.append(rv)
            day += D(days=rng.randint(3, 9))


# ───────────────────────── 假的 API（只有讀取，介面和 csd_api 相同）─────────────────────────

def _gsc_scope(site):
    if site == "sc-domain:example.com":
        return ["clinic", "blog"]
    for k, o in ORIGIN.items():
        if site.rstrip("/") == o:
            return [k] if k in ("clinic", "blog") else []
    return []


def _ga4_pred(flt):
    """GA4 dimensionFilter → Python 判斷函式。"""
    if not flt:
        return lambda r: True
    if "andGroup" in flt:
        ps = [_ga4_pred(e) for e in flt["andGroup"]["expressions"]]
        return lambda r: all(p(r) for p in ps)
    if "notExpression" in flt:
        p = _ga4_pred(flt["notExpression"])
        return lambda r: not p(r)
    f = flt["filter"]
    name, sf = f["fieldName"], f["stringFilter"]
    if sf.get("matchType") == "PARTIAL_REGEXP":
        rx = re.compile(sf["value"], re.I)
        return lambda r: bool(rx.search(_ga4_val(r, name)))
    return lambda r: _ga4_val(r, name) == sf["value"]


def _ga4_val(r, name):
    if name == "date":
        return r["d"]
    if name == "yearMonth":
        return r["d"][:6]
    if name == "sessionSourceMedium":
        return f"{r.get('sessionSource', '')} / {r.get('sessionMedium', '')}"
    return str(r.get(name, "(not set)"))


class FakeApi:
    """回答 build_data.py 的查詢。介面和 csd_api 的讀取函式一樣；資料全部來自上面的假世界。"""
    GA4_AI_SOURCE_REGEX = csd_api.GA4_AI_SOURCE_REGEX
    ga4_rows = staticmethod(csd_api.ga4_rows)
    scrub = staticmethod(csd_api.scrub)

    def __init__(self, world):
        self.w = world

    def gsc_query(self, site, start, end, dims=("query",), filters=None, row_limit=25000, start_row=0, **_):
        dims = list(dims)
        qf = [f["expression"] for f in (filters or []) if f.get("dimension") == "query" and f.get("operator") == "equals"]
        agg = {}
        for k in _gsc_scope(site):
            facts, ds = self.w.gsc[k], self.w.gsc_dates[k]
            for r in facts[bisect.bisect_left(ds, str(start)):bisect.bisect_right(ds, str(end))]:
                day, q, url, country, brand, clicks, impr, pos, anon = r
                if ("query" in dims or qf) and anon:
                    continue
                if qf and q not in qf:
                    continue
                if "brandedClassification" in dims and day < BRAND_FIRST.isoformat():
                    continue
                key = tuple({"date": day, "query": q, "page": url, "country": country,
                             "brandedClassification": "BRANDED" if brand else "NON_BRANDED"}[x] for x in dims)
                a = agg.setdefault(key, [0, 0, 0.0])
                a[0] += clicks
                a[1] += impr
                a[2] += pos * impr
        rows = [{"keys": list(k), "clicks": v[0], "impressions": v[1], "ctr": v[0] / v[1] if v[1] else 0,
                 "position": v[2] / v[1] if v[1] else 0} for k, v in agg.items()]
        rows.sort(key=lambda r: (-r["clicks"], -r["impressions"], r["keys"]))
        return rows[start_row:start_row + row_limit]

    def ga4_report(self, prop, start, end, dims=("date",), metrics=("sessions",), dim_filter=None, order_bys=None, limit=1000):
        site = PROPS.get(prop)
        if site is None:
            raise csd_api.ApiError("GA4 回應 HTTP 403：示範世界沒有這個 GA4 資源", detail=f"資源：{prop}", status=403,
                                   service="ga4")
        use_ev = "eventCount" in metrics
        facts = self.w.events[site] if use_ev else self.w.sess[site]
        ds = self.w.ev_dates[site] if use_ev else self.w.sess_dates[site]
        s0, e0 = str(start).replace("-", ""), str(end).replace("-", "")
        pred = _ga4_pred(dim_filter)
        agg = defaultdict(lambda: [0.0] * len(metrics))
        for r in facts[bisect.bisect_left(ds, s0):bisect.bisect_right(ds, e0)]:
            if not pred(r):
                continue
            key = tuple(_ga4_val(r, x) for x in dims)
            a = agg[key]
            n = r.get("sessions", 0)
            for i, m in enumerate(metrics):
                a[i] += {"sessions": n, "totalUsers": n * 0.8, "newUsers": n * 0.62, "engagedSessions": n * 0.58,
                         "userEngagementDuration": n * 52, "screenPageViews": n * 1.5,
                         "eventCount": r.get("eventCount", 0)}[m]
        rows = [{"dimensionValues": [{"value": v} for v in k],
                 "metricValues": [{"value": str(int(round(x)))} for x in a]} for k, a in agg.items()]
        rows.sort(key=lambda r: [-float(m["value"]) for m in r["metricValues"]])
        return {"rows": rows[:limit], "rowCount": len(rows)}

    def gbp_performance_daily(self, location, start, end, metrics=csd_api.GBP_DAILY_METRICS):
        s, e = datetime.date.fromisoformat(str(start)), datetime.date.fromisoformat(str(end))
        series = []
        for m in metrics:
            dv = []
            for day in dates(s, e):
                x = {"date": {"year": day.year, "month": day.month, "day": day.day}}
                v = self.w.gbp_daily.get(day, {}).get(m)
                if v:   # 和真的 API 一樣：沒有值（或 0）就不給 value
                    x["value"] = str(v)
                dv.append(x)
            series.append({"dailyMetric": m, "timeSeries": {"datedValues": dv}})
        return {"multiDailyMetricTimeSeries": [{"dailyMetricTimeSeries": series}]}

    def gbp_keywords_monthly(self, location, year, month, page_size=100):
        return copy.deepcopy(self.w.gbp_kw.get((year, month), []))

    def gbp_reviews(self, account, location, page_size=50):
        stars = {"ONE": 1, "TWO": 2, "THREE": 3, "FOUR": 4, "FIVE": 5}
        avg = sum(stars[r["starRating"]] for r in self.w.reviews) / len(self.w.reviews)
        return {"total": len(self.w.reviews), "average": round(avg, 1)}, copy.deepcopy(self.w.reviews)


# ───────────────────────── 生成式 AI 成效報表（假的 xlsx）─────────────────────────

def _sheet_xml(rows):
    out = ['<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
           '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>']
    for i, row in enumerate(rows, 1):
        cells = []
        for v in row:
            if isinstance(v, (int, float)):
                cells.append(f"<c><v>{v}</v></c>")
            else:
                cells.append(f'<c t="inlineStr"><is><t>{escape(str(v))}</t></is></c>')
        out.append(f'<row r="{i}">' + "".join(cells) + "</row>")
    out.append("</sheetData></worksheet>")
    return "".join(out)


def write_xlsx(path, sheets):
    """只用 zipfile 寫一個最小的 xlsx（工作表名稱 → 列）。"""
    names = list(sheets)
    ct = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
          '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
          '<Default Extension="xml" ContentType="application/xml"/>'
          '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>' +
          "".join(f'<Override PartName="/xl/worksheets/sheet{i}.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
                  for i in range(1, len(names) + 1)) + "</Types>")
    rels = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/></Relationships>')
    wb = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?><workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
          'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets>' +
          "".join(f'<sheet name="{escape(n)}" sheetId="{i}" r:id="rId{i}"/>' for i, n in enumerate(names, 1)) + "</sheets></workbook>")
    wbrels = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">' +
              "".join(f'<Relationship Id="rId{i}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet{i}.xml"/>'
                      for i in range(1, len(names) + 1)) + "</Relationships>")
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", ct)
        z.writestr("_rels/.rels", rels)
        z.writestr("xl/workbook.xml", wb)
        z.writestr("xl/_rels/workbook.xml.rels", wbrels)
        for i, n in enumerate(names, 1):
            z.writestr(f"xl/worksheets/sheet{i}.xml", _sheet_xml(sheets[n]))


def write_ai_exports(world, folder, prefixes):
    os.makedirs(folder, exist_ok=True)
    rng = random.Random(SEED + 1)
    plan = {"clinic": [(datetime.date(2026, 9, 1), datetime.date(2026, 11, 30), "2026-12-02")],
            "blog": [(datetime.date(2025, 12, 1), datetime.date(2026, 11, 30), "2026-12-01"),
                     (datetime.date(2026, 9, 1), datetime.date(2026, 11, 30), "2026-12-02")]}
    share = {"clinic": (0.20, 0.17), "blog": (0.45, 0.38)}
    for site, files in plan.items():
        for s, e, stamp in files:
            daily = defaultdict(lambda: [0, 0])
            pages = defaultdict(lambda: [0, 0])
            for r in world.gsc[site]:
                if s.isoformat() <= r[0] <= e.isoformat():
                    daily[r[0]][0] += r[5]
                    daily[r[0]][1] += r[6]
                    if "#" not in r[2]:
                        pages[r[2]][0] += r[5]
                        pages[r[2]][1] += r[6]
            chart = [["日期", "點擊", "曝光"]]
            for day in dates(s, e):
                c, i = daily.get(day.isoformat(), [0, 0])
                chart.append([day.isoformat(), int(c * share[site][1] * rng.uniform(0.85, 1.15)),
                              int(i * share[site][0] * rng.uniform(0.9, 1.1))])
            web = [["熱門網頁", "點擊", "曝光"]]
            for url, (c, i) in sorted(pages.items()):
                path = url[len(ORIGIN[site]):]
                si, sc = AI_PAGE[site].get(path, (0.15, 0.12))
                web.append([url, int(c * sc), int(i * si)])
            name = f"{prefixes[site]}Performance-on-Search-Generative-AI-Features-{stamp}.xlsx"
            write_xlsx(os.path.join(folder, name), {"圖表": chart, "網頁": web})


# ───────────────────────── 示範設定與執行 ─────────────────────────

def demo_config():
    """用 config.example.json，只覆寫示範專用的地方（不連網檢查 API 規格）。"""
    with open(os.path.join(HERE, "config.example.json"), encoding="utf-8") as f:
        cfg = json.load(f)
    cfg["api_watch"]["enabled"] = False
    cfg["update_schedule_text"] = "示範資料（不是真的網站數字）"
    return cfg


def _api_watch_stub(ctx):
    return {"checked_at": TODAY.isoformat(), "status": "已檢查", "revision": "示範", "new_types": "", "new_dimensions": "",
            "new_values": "", "has_new": "", "message": "示範資料：沒有真的連網檢查"}


def generate(out_dir=None, quiet=True):
    """產生示範資料檔，回傳路徑。完全離線。"""
    out_dir = out_dir or os.path.join(HERE, "out", "demo")
    if os.path.realpath(out_dir) == os.path.realpath(os.path.join(HERE, "out")):
        out_dir = os.path.join(out_dir, "demo")
    # 只在本次新建的目錄寫入，包含 AI 匯出檔。既有資料夾即使放了同名檔也能安全重跑。
    try:
        os.makedirs(out_dir)
    except FileExistsError:
        out_dir = tempfile.mkdtemp(prefix="demo-run-", dir=out_dir)
    cfg = demo_config()
    world = World()
    prefixes = {s["id"]: s["ai_export_prefix"] for s in cfg["sites"]}
    ai_dir = os.path.join(out_dir, "ai_exports")
    write_ai_exports(world, ai_dir, prefixes)
    old_api, old_watch = build_data.API, build_data.api_watch
    build_data.API, build_data.api_watch = FakeApi(world), _api_watch_stub
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf) if quiet else contextlib.nullcontext():
            path = build_data.run(cfg, TODAY, out_dir, ai_dir)
    finally:
        build_data.API, build_data.api_watch = old_api, old_watch
        with open(os.path.join(out_dir, "demo_build_log.txt"), "w", encoding="utf-8") as f:
            f.write(buf.getvalue())
    return path


def main(argv=None):
    import argparse
    ap = argparse.ArgumentParser(description="離線產生示範資料（假的範例診所與範例部落格，不需要任何憑證）。"
                                             "一般直接用 python3 render.py --demo 就好。")
    ap.add_argument("--out-dir", help="示範資料要放的資料夾（預設：out/demo/）")
    ap.add_argument("--verbose", action="store_true", help="把計算過程的紀錄印在畫面上（預設只寫進 demo_build_log.txt）")
    a = ap.parse_args(argv)
    path = generate(out_dir=a.out_dir, quiet=not a.verbose)
    print("已產生示範資料：", os.path.relpath(path, HERE) if os.path.abspath(path).startswith(HERE + os.sep) else path)
    print("下一步：python3 render.py --demo（組成 out/demo_dashboard.html）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
