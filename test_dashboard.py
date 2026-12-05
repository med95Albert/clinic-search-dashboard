"""儀表板離線回歸測試，全部資料來自假 API 與暫存目錄。"""
import contextlib
import datetime
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
import urllib.error
from unittest.mock import patch

import auth
import csd_api
import build_data
import demo_data
import render


class DashboardTests(unittest.TestCase):
    def setUp(self):
        offline = patch("socket.create_connection", side_effect=AssertionError("離線測試不可連網"))
        offline.start()
        self.addCleanup(offline.stop)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.cfg = demo_data.demo_config()
        self.cfg["sites"] = self.cfg["sites"][:1]
        self.site = self.cfg["sites"][0]
        self.site.update(gbp=False, ai_export_prefix="")
        verbose = patch.object(build_data, "VERBOSE", False)   # main(["--verbose"]) 會改全域；測完還原
        verbose.start()
        self.addCleanup(verbose.stop)

    def main(self, args, world=None, api=None):
        """走 CLI 同一個 main()：示範設定含範例值，略過設定檔的範例值檢查；資料來自假 API。回傳 (結束碼, stdout, stderr)。"""
        config = self.folder / "config.json"
        config.write_text(json.dumps(self.cfg, ensure_ascii=False), encoding="utf-8")
        (self.folder / "ai").mkdir(exist_ok=True)
        out, err = io.StringIO(), io.StringIO()
        with patch.object(build_data, "API", api or demo_data.FakeApi(world or demo_data.World())), \
             patch.object(build_data, "api_watch", demo_data._api_watch_stub), \
             patch.object(build_data, "check_config", lambda cfg, **k: []), \
             contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = build_data.main(["--config", str(config), "--ai-exports", str(self.folder / "ai")] + args)
        return rc, out.getvalue(), err.getvalue()

    def build(self, world):
        ctx = build_data.Ctx(build_data.site_cfg(self.cfg, self.site), str(self.folder), str(self.folder))
        with patch.object(build_data, "API", demo_data.FakeApi(world)), contextlib.redirect_stdout(io.StringIO()):
            tables = build_data.build(ctx, demo_data.TODAY)["tables"]
        self.assertFalse(getattr(ctx, "insight_error", None))
        return {name: table["rows"] for name, table in tables.items()}

    def test_demo_preserves_existing_files(self):
        exports = self.folder / "ai_exports"
        exports.mkdir()
        tag = "2026-11-30_run2026-12-04"
        files = [self.folder / ("dashboard_data_" + tag + ".json"),
                 self.folder / ("run_log_" + tag + ".txt"), self.folder / "demo_build_log.txt",
                 exports / "manual.xlsx", exports / "example.com-Performance-on-Search-Generative-AI-Features-2026-12-02.xlsx"]
        for path in files:
            path.write_bytes(b"keep original")
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(demo_data.main(["--out-dir", str(self.folder)]), 0)
        self.assertTrue(list(self.folder.glob("demo-run-*/dashboard_data_*.json")))
        for path in files:
            self.assertEqual(path.read_bytes(), b"keep original")

    def test_page_conversion_window(self):
        world = demo_data.World()
        self.cfg["conversion"].update(ga4_event_name="booking", link_domain_regex="", exclude_link_url_contains="")
        self.site["topic_groups"] = [{"topic": "測試頁", "patterns": ["^/review-"]}]
        sessions = [r for r in world.sess["clinic"] if not r["d"].startswith("202611")]
        events = world.events["clinic"]
        sample = dict(hostName=demo_data.HOST["clinic"], country="Taiwan", sessionSource="google",
                      sessionMedium="organic", sessionDefaultChannelGroup="Organic Search", deviceCategory="mobile")
        for day in range(1, 31):
            date = f"202611{day:02}"
            for path in ("/review-a/", "/review-b/"):
                sessions.append(dict(sample, d=date, pagePath=path, landingPage=path, pageTitle=path, sessions=100))
                if day >= 25:
                    events.append(dict(sample, d=date, pagePath=path, eventName="booking", eventCount=10))
        for records, index, rows in ((world.sess, world.sess_dates, sessions), (world.events, world.ev_dates, events)):
            records["clinic"] = sorted(rows, key=lambda r: r["d"])
            index["clinic"] = [r["d"] for r in records["clinic"]]
        tables = self.build(world)
        rate = next(r for r in tables["health"] if r["id"] == "line_rate")
        topic = next(r for r in tables["topics"] if r["topic"] == "測試頁")
        self.assertEqual((rate["cur"], topic["sessions"], topic["line_rate"]), (10, 6000, 10))
        self.assertFalse(any(r["page"].startswith("/review-") for r in tables["rec_traffic"]))
        self.assertFalse(any((r["page"] or "").startswith("/review-") for r in tables["actions"]))

        # 其中一頁確實沒有轉換時，效益只估可量測的 600 次工作階段。
        world.events["clinic"] = [r for r in world.events["clinic"] if r["pagePath"] != "/review-b/"]
        world.ev_dates["clinic"] = [r["d"] for r in world.events["clinic"]]
        tables = self.build(world)
        row = next(r for r in tables["rec_traffic"] if r["page"] == "/review-b/")
        self.assertEqual((row["sessions"], row["site_line_rate"]), (600, 5))
        action = next(r for r in tables["actions"] if r["page"] == "/review-b/" and r["source"] == "rec_traffic")
        self.assertEqual(action["est_gain"], 30)

    def test_optional_history_start(self):
        world = demo_data.World()
        del self.cfg["periods"]["history_start"]
        tables = self.build(world)
        rows = tables["ga_monthly"]
        self.assertEqual([r["month"] for r in rows], ["2026-10", "2026-11"])
        for r in rows:
            month = r["month"].replace("-", "")
            expected = sum(s["sessions"] for s in world.sess["clinic"] if s["d"].startswith(month)
                           and s["hostName"] == self.site["ga4_host"] and s["country"] not in self.site["ga4_exclude_countries"])
            self.assertGreater(expected, 0)
            self.assertEqual(r["sessions"], expected)
        health = next(r for r in tables["health"] if r["id"] == "sessions")
        self.assertEqual((health["prev"], health["cur"]), tuple(r["sessions"] for r in rows))

    def test_malformed_ai_workbook(self):
        self.site["ai_export_prefix"] = "test-"
        world = demo_data.World()
        sheets = {"圖表": [["日期", "點擊", "曝光"], ["2026-11-30", 2, 8]],
                  "網頁": [["網頁", "點擊", "曝光"], ["https://www.example.com/", 1, 4]]}
        demo_data.write_xlsx(self.folder / "test-Performance-on-Search-Generative-AI-good.xlsx", sheets)
        bad = self.folder / "test-Performance-on-Search-Generative-AI-bad.xlsx"
        demo_data.write_xlsx(bad, dict(sheets, 網頁=sheets["網頁"] + [["/incomplete/"]]))
        invalid = self.folder / "test-Performance-on-Search-Generative-AI-bad-date.xlsx"
        demo_data.write_xlsx(invalid, dict(sheets, 圖表=sheets["圖表"] + [["2026-11-31", 1, 10]]))
        ctx = build_data.Ctx(self.site, str(self.folder))
        with contextlib.redirect_stdout(io.StringIO()):
            result = build_data.load_ai_export(ctx)
        self.assertEqual([f["file"] for f in result["files"]], ["test-Performance-on-Search-Generative-AI-good.xlsx"])
        self.assertEqual(result["daily"], {"2026-11-30": (2, 8)})
        self.assertTrue(any("test-Performance-on-Search-Generative-AI-bad.xlsx" in msg and "「網頁」第 3 列" in msg for msg in ctx.log))
        self.assertTrue(any("test-Performance-on-Search-Generative-AI-bad-date.xlsx" in msg and "「圖表」第 3 列" in msg for msg in ctx.log))
        self.assertEqual(self.build(world)["ai_summary"][0]["file"], "test-Performance-on-Search-Generative-AI-good.xlsx")
        (self.folder / "test-Performance-on-Search-Generative-AI-good.xlsx").unlink()
        tables = self.build(world)
        self.assertFalse(tables["ai_pages"])
        self.assertTrue(tables["health"])

    def test_ai_export_skips_search_report(self):
        # 一般搜尋成效報表也有「圖表」「網頁」，檔名開頭也符合：只能靠檔名的 Generative-AI 分辨，不能讀進 AI 表。
        prefix = "https___www.example.com_-"
        self.site["ai_export_prefix"] = prefix
        sheets = {"圖表": [["日期", "點擊", "曝光"], ["2026-11-30", 50, 900]],
                  "網頁": [["網頁", "點擊", "曝光"], ["https://www.example.com/", 50, 900]]}
        search = prefix + "Performance-on-Search-2026-12-02.xlsx"
        demo_data.write_xlsx(self.folder / search, sheets)
        ctx = build_data.Ctx(self.site, str(self.folder))
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertIsNone(build_data.load_ai_export(ctx))
        skipped = [m for m in ctx.log if search in m and "一般搜尋成效報表" in m and "已略過" in m]
        self.assertTrue(skipped, ctx.log)
        self.assertTrue(any("一般搜尋成效報表" in w for w in ctx.warnings))

        ai_sheets = {"圖表": [["日期", "點擊", "曝光"], ["2026-11-30", 2, 8]],
                     "網頁": [["網頁", "點擊", "曝光"], ["https://www.example.com/", 1, 4]]}
        good = prefix + "Performance-on-Search-Generative-AI-Features-2026-12-02.xlsx"
        demo_data.write_xlsx(self.folder / good, ai_sheets)
        ctx = build_data.Ctx(self.site, str(self.folder))
        with contextlib.redirect_stdout(io.StringIO()):
            result = build_data.load_ai_export(ctx)
        self.assertEqual([f["file"] for f in result["files"]], [good])
        self.assertEqual(result["daily"], {"2026-11-30": (2, 8)})
        self.assertTrue(any(search in m and "已略過" in m for m in ctx.log))
        self.assertEqual(self.build(demo_data.World())["ai_summary"][0]["file"], good)

    def test_demand_decline_is_presumed(self):
        # 曝光日均大降、排名沒退、沒有別的自家網址接手、自家合計曝光也降：只能推定「可能是需求變少」，
        # 不能自動排「先不動」，要給人用 Google 搜尋趨勢確認的做法。
        world = demo_data.World()
        origin = demo_data.ORIGIN["clinic"]
        path = "/presumed-demand/"
        rows = []
        for day in range(1, 32):
            rows.append((f"2026-10-{day:02}", "example 季節查詢", origin + path, "twn", False, 9, 90, 3.0, False))
            rows.append((f"2026-10-{day:02}", "example 季節查詢 其他", origin + path, "twn", False, 1, 10, 3.0, False))
        for day in range(1, 31):
            rows.append((f"2026-11-{day:02}", "example 季節查詢", origin + path, "twn", False, 1, 20, 3.0, False))
            rows.append((f"2026-11-{day:02}", "example 季節查詢 其他", origin + path, "twn", False, 1, 10, 3.0, False))
        world.gsc["clinic"] = sorted(world.gsc["clinic"] + rows, key=lambda r: r[0])
        world.gsc_dates["clinic"] = [r[0] for r in world.gsc["clinic"]]
        tables = self.build(world)
        decline = next(r for r in tables["alert_decline"] if r["page"] == path)
        self.assertEqual(decline["cause"], build_data.DEMAND_CAUSE)
        self.assertTrue(decline["cause"].startswith("可能是需求變少（推定"), decline["cause"])
        self.assertLess(decline["impr_change"], -50)
        self.assertEqual(decline["pos_prev"], decline["pos_cur"])
        action = next(r for r in tables["actions"] if r["type"] == "止跌" and (r["page"] or "").endswith(path))
        self.assertEqual(action["priority"], "低")
        self.assertNotEqual(action["priority"], "先不動")
        self.assertIsNone(action["est_gain"])
        self.assertIn("Google 搜尋趨勢", action["steps"])
        self.assertIn(build_data.DEMAND_CAUSE, action["evidence"])

    def test_messaging_clicks(self):
        self.site["gbp"] = True
        world = demo_data.World()
        self.assertIn("MESSAGING_CLICKS", csd_api.GBP_DAILY_METRICS)
        self.assertNotIn("BUSINESS_CONVERSATIONS", csd_api.GBP_DAILY_METRICS)
        for day, values in world.gbp_daily.items():
            values["MESSAGING_CLICKS"] = 4 if day.isoformat() == "2026-11-21" else 0
        rows = self.build(world)["gbp_monthly"]
        self.assertEqual(next(r["messaging_clicks"] for r in rows if r["month"] == "2026-11"), 4)
        self.assertEqual(next(r["messaging_clicks"] for r in rows if r["month"] == "2026-10"), 0)
        original = demo_data.FakeApi.gbp_performance_daily

        def without_messages(api, location, start, end):
            metrics = [m for m in csd_api.GBP_DAILY_METRICS if m != "MESSAGING_CLICKS"]
            return original(api, location, start, end, metrics)

        with patch.object(demo_data.FakeApi, "gbp_performance_daily", without_messages):
            rows = self.build(world)["gbp_monthly"]
        self.assertIsNone(next(r["messaging_clicks"] for r in rows if r["month"] == "2026-11"))

    def test_required_scopes(self):
        with patch.dict(os.environ, {"CSD_CONFIG_DIR": str(self.folder)}):
            credentials = dict.fromkeys(csd_api.REQUIRED_KEYS, "fixture")
            for services in [[], ["gsc"], ["ga4"], ["gbp"], ["gsc", "ga4"]]:
                with self.subTest(services=services):
                    credentials["scopes"] = [csd_api.SCOPES[k] for k in services]
                    auth.write_credentials(str(self.folder), credentials)
                    with contextlib.redirect_stdout(io.StringIO()):
                        rc = auth.check()
                    expected = (0 if auth.IS_POSIX else 2) if services == ["gsc", "ga4"] else 1
                    self.assertEqual(rc, expected)
            for invalid in (123, {csd_api.SCOPES["gsc"]: True}, csd_api.SCOPES["gsc"] + "-extra"):
                with self.subTest(invalid=invalid):
                    credentials["scopes"] = invalid
                    auth.write_credentials(str(self.folder), credentials)
                    with contextlib.redirect_stdout(io.StringIO()):
                        self.assertEqual(auth.check(), 1)

    def test_token_renewal(self):
        def response(n):
            return io.BytesIO(json.dumps(dict(access_token=str(n), expires_in=100)).encode())

        dummy = dict.fromkeys(csd_api.REQUIRED_KEYS, "fixture")
        with patch.dict(csd_api._TOKEN_CACHE, clear=True), patch.object(csd_api, "CREDENTIAL_LOADER", return_value=dummy), \
             patch.object(csd_api.urllib.request, "urlopen", side_effect=[response(i) for i in range(3)]) as exchange, \
             patch.object(csd_api.time, "monotonic", return_value=100) as clock:
            self.assertEqual(csd_api.access_token("gsc"), "0")
            clock.return_value = 170
            self.assertEqual(csd_api.access_token("gsc"), "0")
            self.assertEqual(exchange.call_count, 1)
            clock.return_value = 195
            self.assertEqual(csd_api.access_token("gsc"), "1")
            clock.return_value = 300
            self.assertEqual(csd_api.access_token("gsc"), "2")

    def test_unknown_site(self):
        # 保留正式設定檢查，僅代換範本資料，走 CLI 同一個 main()。
        sample = json.dumps(self.cfg, ensure_ascii=False).replace("example", "sample").replace("範例", "測試")
        sample = sample.replace("示範", "測試").replace("properties/100", "properties/777")
        sample = sample.replace("1234567890", "111").replace("9876543210", "222")
        config = self.folder / "sample.json"
        config.write_text(sample, encoding="utf-8")
        self.assertEqual(build_data.check_config(json.loads(sample)), [])
        out = self.folder / "reports"
        args = ["--config", str(config), "--out-dir", str(out), "--site", "clinic-typo"]
        with contextlib.redirect_stderr(io.StringIO()) as err:
            rc = build_data.main(args + ["--start", "2026-11-01", "--end", "2026-11-30"])
        self.assertNotEqual(rc, 0)
        self.assertIn("可用的 --site：clinic", err.getvalue())
        self.assertFalse(out.exists())
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertNotEqual(build_data.main(args), 0)
        self.assertIn("--start", err.getvalue())
        self.assertFalse(out.exists())


    def test_error_output_hides_resource_ids(self):
        # Google 回 HTTP 403：終端機預設只印服務、狀態碼、處理建議與紀錄檔位置；網址、資源編號、回應內文只進 out/ 的紀錄檔
        # 回應裡夾一段憑證樣式字串（分段組出來，免得 repo 掃描把測試檔當成外洩）：紀錄檔與 --verbose 也要遮蔽
        body = json.dumps({"error": {"code": 403, "message": "User lacks permission on properties/123456789 (fixture-response-text)"},
                           "access" + "_token": "ya" + "29.FIXTURESECRET"}).encode()

        def forbidden(req, timeout=None):
            raise urllib.error.HTTPError(req.full_url, 403, "Forbidden", {}, io.BytesIO(body))

        class Api(demo_data.FakeApi):
            def ga4_report(self, prop, *a, **k):   # GA4 走真正的 csd_api 請求流程
                return csd_api.ga4_report("properties/123456789", *a, **k)

        for verbose in (False, True):
            with self.subTest(verbose=verbose):
                out = self.folder / ("verbose" if verbose else "default")
                with patch.object(csd_api, "access_token", return_value="fixture-token"), \
                     patch.object(csd_api.urllib.request, "urlopen", side_effect=forbidden):
                    rc, stdout, err = self.main(["--out-dir", str(out)] + (["--verbose"] if verbose else []),
                                                api=Api(demo_data.World()))
                self.assertEqual(rc, 2)
                self.assertIn("停止：GA4 回應 HTTP 403", err)
                logs = list(out.glob("error_log_*.txt"))
                self.assertEqual(len(logs), 1, list(out.iterdir()))
                self.assertIn(logs[0].name, err)
                log = logs[0].read_text(encoding="utf-8")
                self.assertIn("properties/123456789", log)
                self.assertIn("fixture-response-text", log)
                self.assertIn("analyticsdata.googleapis.com", log)
                for text in (err, stdout, log):
                    self.assertNotIn("FIXTURESECRET", text)
                    self.assertNotIn("fixture-token", text)
                if verbose:
                    self.assertIn("properties/123456789", err)
                    self.assertIn("fixture-response-text", err)
                else:
                    for text in (err, stdout):
                        self.assertNotIn("properties/", text)
                        self.assertNotIn("fixture-response-text", text)
                        self.assertNotIn("googleapis.com", text)
                        self.assertNotIn("example.com", text)
                    self.assertIn("請加 --verbose", err)

    def gsc_rows(self, world, url, query, start, end, impr, clicks, anon=False):
        day = datetime.date.fromisoformat(start)
        while day <= datetime.date.fromisoformat(end):
            world.gsc["clinic"].append((day.isoformat(), query, demo_data.ORIGIN["clinic"] + url, "twn", False,
                                        clicks, impr, 3.0, anon))
            day += datetime.timedelta(days=1)

    def test_transfer_must_explain_page_drop(self):
        # 審查者的反例：整頁日均曝光約 1,000 → 100，看得到的查詢只少 1 次、被別的網址接走 1 次：不能判「轉到其他網址」
        world = demo_data.World()
        self.gsc_rows(world, "/transfer-small/", "（example 隱私查詢）", "2026-10-01", "2026-10-31", 990, 99, anon=True)
        self.gsc_rows(world, "/transfer-small/", "（example 隱私查詢）", "2026-11-01", "2026-11-30", 90, 9, anon=True)
        self.gsc_rows(world, "/transfer-small/", "example 小查詢", "2026-10-01", "2026-10-31", 10, 1)
        self.gsc_rows(world, "/transfer-small/", "example 小查詢", "2026-11-01", "2026-11-30", 9, 1)
        self.gsc_rows(world, "/transfer-small-other/", "example 小查詢", "2026-11-01", "2026-11-30", 1, 0)
        # 足量轉移：流失的曝光幾乎全由新網址接手，仍判「轉到其他網址」、不被備註排到先不動
        self.gsc_rows(world, "/transfer-big/", "example 大查詢", "2026-10-01", "2026-10-31", 90, 9)
        self.gsc_rows(world, "/transfer-big-new/", "example 大查詢", "2026-11-01", "2026-11-30", 90, 9)
        self.gsc_rows(world, "/transfer-big/", "example 大查詢 其他", "2026-10-01", "2026-11-30", 10, 1)
        world.gsc["clinic"].sort(key=lambda r: r[0])
        world.gsc_dates["clinic"] = [r[0] for r in world.gsc["clinic"]]
        for path in ("/transfer-small/", "/transfer-big/"):
            self.site["page_notes"][path] = {"status": "觀察中", "note": "測試備註"}
        tables = self.build(world)
        decline = {r["page"]: r for r in tables["alert_decline"]}
        small, big = decline["/transfer-small/"], decline["/transfer-big/"]
        self.assertEqual(small["cause"], build_data.UNSURE_CAUSE, small)
        self.assertIn("接手的曝光只說明這頁流失的 0%", small["cause_evidence"])
        self.assertEqual(big["cause"], build_data.TRANSFER_CAUSE, big)
        self.assertIn("/transfer-big-new/", big["cause_evidence"])
        actions = {r["page"]: r for r in tables["actions"] if r["type"] == "止跌" or r["priority"] == "先不動"}
        held = [r for p, r in actions.items() if (p or "").endswith("/transfer-small/")]
        self.assertTrue(held and held[0]["priority"] == "先不動", held)   # 「觀察中」照常生效
        moved = [r for p, r in actions.items() if (p or "").endswith("/transfer-big/")]
        self.assertTrue(moved and moved[0]["priority"] != "先不動", moved)
        movers = {r["page"]: r["cause"] for r in tables["movers"] if r["direction"] == "down"}
        self.assertNotEqual(movers.get("/transfer-small/"), build_data.TRANSFER_CAUSE)

    def ai_cap_export(self, n_rows, listed_zero):
        """網頁工作表 n_rows 列（都是測試用網址），另外明列一頁 0 次；期間 2026-09-01～11-30（和本期查詢期間相同）。"""
        days = [["日期", "點擊", "曝光"]]
        day = datetime.date(2026, 9, 1)
        while day <= datetime.date(2026, 11, 30):
            days.append([day.isoformat(), 1, 10])
            day += datetime.timedelta(days=1)
        origin = demo_data.ORIGIN["clinic"]
        web = [["熱門網頁", "點擊", "曝光"], [origin + listed_zero, 0, 0]]
        web += [[f"{origin}/ai-cap-{i}/", 1, 10] for i in range(n_rows - 1)]
        for old in self.folder.glob("test-*.xlsx"):
            old.unlink()
        demo_data.write_xlsx(self.folder / "test-Performance-on-Search-Generative-AI-Features-2026-12-02.xlsx",
                             {"圖表": days, "網頁": web})

    def test_ai_export_page_cap(self):
        # 網頁工作表達 1,000 列上限：表外的頁 AI 數字是 None（無法核對），不是 0；表內明列的 0 仍是 0；999 列時表外仍是 0
        self.site.update(ai_export_prefix="test-", check_pages=["/vaccine/", "/doctors/"])
        world = demo_data.World()
        for n_rows, capped in ((build_data.AI_EXPORT_PAGE_CAP, True), (build_data.AI_EXPORT_PAGE_CAP - 1, False)):
            with self.subTest(rows=n_rows):
                self.ai_cap_export(n_rows, "/doctors/")
                tables = self.build(world)
                summary = tables["ai_summary"][0]
                self.assertEqual(summary["page_rows"], n_rows)
                self.assertEqual(summary["page_capped"], "是" if capped else "")
                self.assertEqual(bool(summary["page_cap_note"]), capped)
                rewrite = [r for r in tables["rec_rewrite"] if not r["main_page"].startswith("/ai-cap-")
                           and r["main_page"] != "/doctors/"]
                self.assertTrue(rewrite, "示範資料應該有改寫候選")
                for r in rewrite:
                    if capped:
                        self.assertIsNone(r["ai_impr_share"], r)
                        self.assertIsNone(r["ai_ctr"], r)
                        self.assertIn(build_data.AI_PAGE_CAP_NOTE, r["direction"])
                    else:
                        self.assertEqual(r["ai_impr_share"], 0, r)
                        self.assertNotIn(build_data.AI_PAGE_CAP_NOTE, r["direction"])
                # 驗收模式（對帳）：同一份匯出檔、同一段期間
                with patch.object(build_data, "API", demo_data.FakeApi(world)), \
                     patch.object(build_data, "api_watch", demo_data._api_watch_stub), \
                     contextlib.redirect_stdout(io.StringIO()):
                    build_data.run(self.cfg, demo_data.TODAY, str(self.folder), str(self.folder),
                                   datetime.date(2026, 9, 1), datetime.date(2026, 11, 30), "clinic")
                res = json.loads((self.folder / "check_clinic_2026-09-01_2026-11-30.json").read_text(encoding="utf-8"))
                self.assertTrue(res["ai_pages_checkable"])
                unlisted, zero = res["check_pages"]["/vaccine/"], res["check_pages"]["/doctors/"]
                self.assertGreater(unlisted["impr"], 0)
                self.assertEqual((zero["ai_clicks"], zero["ai_impr"]), (0, 0))   # 表內明列的 0 是真 0
                if capped:
                    self.assertEqual((unlisted["ai_clicks"], unlisted["ai_impr"], unlisted["ai_click_share"]), (None, None, None))
                    self.assertIn("無法核對", unlisted["ai"])
                    self.assertEqual(res["ai_pages_capped_note"], build_data.AI_PAGE_CAP_NOTE)
                else:
                    self.assertEqual((unlisted["ai_clicks"], unlisted["ai_impr"]), (0, 0))
                    self.assertNotIn("ai_pages_capped_note", res)

    def test_asof_output_not_picked_by_render(self):
        # --asof 產生較晚月份（2026-11）的測試輸出、之後正常產生 2026-10：render 預設選正常那份，測試檔在 out/asof-<日期>/
        with patch.object(build_data, "HERE", str(self.folder)):
            rc, stdout, _ = self.main(["--asof", "2026-12-04"])
            self.assertEqual(rc, 0)
            test_files = list((self.folder / "out" / "asof-2026-12-04").glob("dashboard_data_2026-11-30_*.json"))
            self.assertEqual(len(test_files), 1)
            self.assertIn("out/asof-2026-12-04", stdout)
            self.assertIn("render.py --data out/asof-2026-12-04/dashboard_data_2026-11-30_", stdout)
            with patch.object(build_data, "today_date", return_value=datetime.date(2026, 11, 4)):
                rc, stdout, _ = self.main([])
            self.assertEqual(rc, 0)
            self.assertNotIn("asof", stdout)
        out = self.folder / "out"
        self.assertEqual([p.name[:25] for p in out.glob("dashboard_data_*.json")], ["dashboard_data_2026-10-31"])
        picked = render.newest_data(str(out))
        self.assertIn("dashboard_data_2026-10-31_", picked)
        self.assertIsNone(render.stale_note(picked, datetime.date(2026, 11, 4)))
        # 測試檔若被放進 out/ 頂層（例如自己給了 --out-dir out）：render 會提醒它比上個月還晚
        note = render.stale_note(str(test_files[0]), datetime.date(2026, 11, 4))
        self.assertIn("比上個月（2026-10）還晚", note)
        with patch.object(render, "OUT", str(out)), contextlib.redirect_stdout(io.StringIO()), \
             contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(render.main(["--out", str(self.folder / "dashboard.html")]), 0)
        html = (self.folder / "dashboard.html").read_text(encoding="utf-8")
        self.assertIn("搜尋成效儀表板 2026-10", html)

    def test_check_exit_code(self):
        # 驗收模式：必要檢查不通過回傳 1（和停止的 2 區分）；通過回傳 0
        args = ["--out-dir", str(self.folder / "check"), "--start", "2026-11-01", "--end", "2026-11-30"]
        rc, stdout, _ = self.main(args)
        self.assertEqual(rc, 0, stdout)
        self.assertIn("驗收結果：通過", stdout)
        world = demo_data.World()
        world.gsc["clinic"] = [r for r in world.gsc["clinic"] if not "2026-11-01" <= r[0] <= "2026-11-30"]
        world.gsc_dates["clinic"] = [r[0] for r in world.gsc["clinic"]]
        rc, stdout, _ = self.main(args, world=world)
        self.assertEqual(rc, 1, stdout)
        self.assertIn("Search Console 期間內每天都有資料：不通過", stdout)
        self.assertIn("驗收結果：不通過", stdout)

    def test_partial_month_skips_compare(self):
        # Search Console 上個月（2026-11）只回傳到 8 日：可觀測天數＝實際有資料的 8 天，少於 min_compare_days，
        # 搜尋類不做月對月比較、燈號不是紅燈、頁面寫明資料不完整；完整月份照常比較
        world = demo_data.World()
        full = self.build(world)
        kpi = {r["id"]: r for r in full["kpi"]}
        self.assertIsNotNone(kpi["clicks"]["change"])
        health = {r["id"]: r for r in full["health"]}
        self.assertNotIn("資料不完整", health["clicks"]["light_reason"])
        self.assertEqual(next(r for r in full["monthly"] if r["month"] == "2026-11")["gsc_days"], 30)

        world.gsc["clinic"] = [r for r in world.gsc["clinic"] if not "2026-11-09" <= r[0] <= "2026-11-30"]
        world.gsc_dates["clinic"] = [r[0] for r in world.gsc["clinic"]]
        tables = self.build(world)
        kpi = {r["id"]: r for r in tables["kpi"]}
        for k in ("clicks", "impr", "ctr", "pos"):
            self.assertIsNone(kpi[k]["change"], kpi[k])
        self.assertEqual(kpi["clicks"]["cur_daily"], round(kpi["clicks"]["cur"] / 8, 2))
        health = {r["id"]: r for r in tables["health"]}
        for k in ("clicks", "impr", "ctr"):
            self.assertNotEqual(health[k]["light"], "red", health[k])
            self.assertEqual(health[k]["light"], "gray", health[k])
            self.assertIn("資料不完整", health[k]["light_reason"])
            self.assertIn("8／", health[k]["light_reason"])
        self.assertTrue(any("資料不完整" in r["headline"] for r in tables["diagnosis"]))
        self.assertTrue(any(r["kind"] == "info" and "不完整" in r["label"] for r in tables["click_bridge"]))
        self.assertFalse(tables["alert_decline"])
        self.assertFalse(tables["movers"])
        nov = next(r for r in tables["monthly"] if r["month"] == "2026-11")
        self.assertEqual(nov["gsc_days"], 8)
        self.assertIn("不完整", nov["note"])

    def test_zero_traffic_days_inside_month_still_count(self):
        # 小網站：Google 不回傳零流量的日子。月中零星沒有回傳的日子是量得到的 0，可觀測天數仍算整月、照常比較；
        # 只有月底之後完全沒回傳才算資料不完整（見 test_partial_month_skips_compare）
        world = demo_data.World()
        skip = {"2026-11-%02d" % n for n in (3, 4, 10, 11, 17, 18, 24, 25)}
        world.gsc["clinic"] = [r for r in world.gsc["clinic"] if r[0] not in skip]
        world.gsc_dates["clinic"] = [r[0] for r in world.gsc["clinic"]]
        tables = self.build(world)
        kpi = {r["id"]: r for r in tables["kpi"]}
        self.assertIsNotNone(kpi["clicks"]["change"])
        self.assertEqual(kpi["clicks"]["cur_daily"], round(kpi["clicks"]["cur"] / 30, 2))
        health = {r["id"]: r for r in tables["health"]}
        self.assertNotIn("資料不完整", health["clicks"]["light_reason"])
        self.assertEqual(next(r for r in tables["monthly"] if r["month"] == "2026-11")["gsc_days"], 30)

    def test_ai_export_skips_discover_report(self):
        # Discover 的生成式 AI 報表檔名也有 Generative-AI、工作表結構一樣：不能算進搜尋的 AI 佔比，也不能被選為逐頁表
        prefix = "https___www.example.com_-"
        self.site["ai_export_prefix"] = prefix
        search = prefix + "Performance-on-Search-Generative-AI-Features-2026-12-02.xlsx"
        discover = prefix + "Performance-on-Discover-Generative-AI-Features-2026-12-03.xlsx"
        demo_data.write_xlsx(self.folder / search, {"圖表": [["日期", "點擊", "曝光"], ["2026-11-30", 1, 10]],
                                                    "網頁": [["網頁", "點擊", "曝光"], ["https://www.example.com/", 1, 10]]})
        demo_data.write_xlsx(self.folder / discover, {"圖表": [["日期", "點擊", "曝光"], ["2026-11-30", 9, 90]],
                                                      "網頁": [["網頁", "點擊", "曝光"], ["https://www.example.com/", 9, 90]]})
        os.utime(self.folder / discover, (2_000_000_000, 2_000_000_000))   # Discover 那份比較新
        ctx = build_data.Ctx(self.site, str(self.folder))
        with contextlib.redirect_stdout(io.StringIO()):
            result = build_data.load_ai_export(ctx)
        self.assertEqual([f["file"] for f in result["files"]], [search])
        self.assertEqual(result["file"], search)
        self.assertEqual(result["daily"], {"2026-11-30": (1, 10)})
        self.assertEqual(result["pages"], {"https://www.example.com/": [1, 10]})
        self.assertTrue(any(discover in m and "Discover 的生成式 AI 報表" in m and "已略過" in m for m in ctx.log), ctx.log)
        self.assertTrue(any("Discover 的生成式 AI 報表，不是搜尋的，已略過" in w for w in ctx.warnings))
        self.assertFalse(any("一般搜尋成效報表" in w for w in ctx.warnings))
        self.assertEqual(self.build(demo_data.World())["ai_summary"][0]["file"], search)

    def test_check_unreadable_ai_export(self):
        # 驗收模式：有提供符合檔名的生成式 AI 匯出檔、但讀不了（工作表是英文）＝必要檢查不通過、結束碼 1；
        # 真的沒有提供仍是「略過」、結束碼 0
        self.site["ai_export_prefix"] = "test-"
        args = ["--out-dir", str(self.folder / "check"), "--start", "2026-11-01", "--end", "2026-11-30"]
        rc, stdout, _ = self.main(args)
        self.assertEqual(rc, 0, stdout)
        self.assertIn("沒有匯出檔（略過）", stdout)
        name = "test-Performance-on-Search-Generative-AI-Features-2026-12-02.xlsx"
        demo_data.write_xlsx(self.folder / "ai" / name, {"Chart": [["Date", "Clicks", "Impressions"], ["2026-11-30", 1, 10]],
                                                         "Pages": [["Top pages", "Clicks", "Impressions"]]})
        rc, stdout, _ = self.main(args)
        self.assertEqual(rc, 1, stdout)
        self.assertIn("有提供生成式 AI 匯出檔但讀不了，詳見紀錄檔", stdout)
        self.assertIn("驗收結果：不通過", stdout)
        self.assertNotIn("沒有匯出檔（略過）", stdout)
        log = next((self.folder / "check").glob("check_log_*.txt")).read_text(encoding="utf-8")
        self.assertIn(name, log)
        # 正式模式照舊：警告後留空，不停
        ctx = build_data.Ctx(build_data.site_cfg(self.cfg, self.site), str(self.folder / "ai"), str(self.folder))
        with patch.object(build_data, "API", demo_data.FakeApi(demo_data.World())), contextlib.redirect_stdout(io.StringIO()):
            tables = build_data.build(ctx, demo_data.TODAY)["tables"]
        self.assertFalse(tables["ai_pages"]["rows"])
        self.assertTrue(any("讀不了" in w for w in ctx.warnings))

    def test_sister_yoy_needs_full_month(self):
        # 審查者的例子：姊妹站 GA4 去年 11/30 才開始記錄、當天 30 次；今年 11 月導流日均 8（前一個月約 14）＝紅燈。
        # 去年同月量測不滿整月：不做年比（不能算出年增 900% 再把紅燈降成黃燈）
        blog = next(s for s in demo_data.demo_config()["sites"] if s["id"] == "blog")
        self.cfg["sites"] = [blog]
        self.site = blog
        self.site.update(gbp=False, ai_export_prefix="")
        world = demo_data.World()
        host = demo_data.HOST["tools"]
        base = dict(pagePath="/height-calculator/", landingPage="/height-calculator/", pageTitle="身高計算機",
                    deviceCategory="mobile", country="Taiwan", hostName=host)
        ref = dict(base, sessionSource="blog", sessionMedium="referral", sessionDefaultChannelGroup="Referral")
        rows = [r for r in world.sess["tools"] if r["d"] > "20251130" and not r["d"].startswith("202611")]
        rows.append(dict(ref, d="20251130", sessions=30))
        for day in range(1, 31):
            rows.append(dict(ref, d=f"202611{day:02}", sessions=8))
        world.sess["tools"] = sorted(rows, key=lambda r: r["d"])
        world.sess_dates["tools"] = [r["d"] for r in world.sess["tools"]]
        tables = self.build(world)
        row = next(r for r in tables["health"] if r["id"] == "sister_sessions")
        self.assertEqual(row["light"], "red", row)
        self.assertIsNone(row["yoy_change"], row)
        self.assertNotIn("季節性", row["light_reason"])
        self.assertIn("只有 1 天有資料", row["yoy_note"])

    def test_ai_share_needs_page_denominator(self):
        # AI 匯出表有這頁（600 曝光），同期間 Search Console 逐頁結果卻沒有這個網址（Google 按頁查詢可能省略資料）：
        # AI 佔比是「無法核對」，不能判「AI 很少帶到」、不能出「搜尋曝光 0，AI 摘要只佔 None%」的行動卡
        self.site["ai_export_prefix"] = "test-"
        origin = demo_data.ORIGIN["clinic"]
        days = [["日期", "點擊", "曝光"]]
        day = datetime.date(2026, 9, 1)
        while day <= datetime.date(2026, 11, 30):
            days.append([day.isoformat(), 5, 100])
            day += datetime.timedelta(days=1)
        # /vaccine/ 不在匯出表（表沒達上限＝AI 0 次，AI 點閱率沒有分母）：改寫卡片的 AI 點閱率也不能印成 None%
        web = [["熱門網頁", "點擊", "曝光"], [origin + "/ai-missing/", 30, 600], [origin + "/ai-missing-poor/", 2, 600],
               [origin + "/doctors/", 10, 900]]
        demo_data.write_xlsx(self.folder / "test-Performance-on-Search-Generative-AI-Features-2026-12-02.xlsx",
                             {"圖表": days, "網頁": web})
        tables = self.build(demo_data.World())
        pages = {r["page"]: r for r in tables["ai_pages"]}
        for path in ("/ai-missing/", "/ai-missing-poor/"):
            r = pages[path]
            self.assertIsNone(r["ai_impr_share"], r)
            self.assertIsNone(r["ai_click_share"], r)
            self.assertIsNone(r["page_impr"], r)
            self.assertNotEqual(r["kind"], "傳統曝光大，但 AI 很少帶到", r)
        self.assertEqual((pages["/ai-missing/"]["ai_impr"], pages["/ai-missing/"]["ai_clicks"]), (600, 30))
        self.assertEqual(pages["/ai-missing-poor/"]["kind"], "被 AI 引用，幾乎沒人點")
        self.assertIsNotNone(pages["/doctors/"]["ai_impr_share"])   # 有分母的頁照常
        cards = [r for r in tables["actions"] if (r["page"] or "").endswith("/ai-missing/")]
        self.assertFalse(cards, cards)
        poor = [r for r in tables["actions"] if (r["page"] or "").endswith("/ai-missing-poor/")]
        self.assertTrue(poor and "無法核對" in poor[0]["evidence"], poor)
        self.assertFalse(any("AI 摘要只佔" in (r["problem"] or "") and (r["page"] or "").endswith(("/ai-missing/", "/ai-missing-poor/"))
                             for r in tables["actions"]))
        self.assertNotIn("None%", json.dumps(tables, ensure_ascii=False))

    def test_ga4_gap_after_missing_tail_not_observable(self):
        # 審查者的反例：GA4 只回傳 11/1～8，設定檔把 11/30 列為停測。中間 9～29 日沒資料、和停測日不相連：
        # 範圍不能延伸到 30 日（不能算成 29 天、亮紅燈），可觀測天數＝8 天、灰燈、不比較
        world = demo_data.World()
        for k in ("sess", "events"):
            getattr(world, k)["clinic"] = [r for r in getattr(world, k)["clinic"] if not "20261109" <= r["d"] <= "20261130"]
        world.sess_dates["clinic"] = [r["d"] for r in world.sess["clinic"]]
        world.ev_dates["clinic"] = [r["d"] for r in world.events["clinic"]]
        self.site["ga4_gaps"] = list(self.site.get("ga4_gaps") or []) + [
            {"start": "2026-11-30", "end": "2026-11-30", "note": "測試：月底一天停測"}]
        tables = self.build(world)
        nov = next(r for r in tables["ga_monthly"] if r["month"] == "2026-11")
        self.assertEqual(nov["ga_days"], 8, nov)
        health = {r["id"]: r for r in tables["health"]}
        for id_ in ("sessions", "engaged_rate", "line"):
            self.assertEqual(health[id_]["light"], "gray", health[id_])
            self.assertIsNone(health[id_]["change"], health[id_])
            self.assertIn("資料不完整", health[id_]["light_reason"])
            self.assertIn("8／", health[id_]["light_reason"])
        kpi = {r["id"]: r for r in tables["kpi"]}
        self.assertIsNone(kpi["ai_sessions"]["change"], kpi["ai_sessions"])
        self.assertEqual(kpi["ai_sessions"]["cur_daily"], round(kpi["ai_sessions"]["cur"] / 8, 2))

        # 停測緊接在最後有資料的日子之後（11/21～30 連續停測）：範圍照舊延伸過停測再扣掉＝20 天，照常比較
        world = demo_data.World()
        for k in ("sess", "events"):
            getattr(world, k)["clinic"] = [r for r in getattr(world, k)["clinic"] if not "20261121" <= r["d"] <= "20261130"]
        world.sess_dates["clinic"] = [r["d"] for r in world.sess["clinic"]]
        world.ev_dates["clinic"] = [r["d"] for r in world.events["clinic"]]
        self.site["ga4_gaps"][-1] = {"start": "2026-11-21", "end": "2026-11-30", "note": "測試：月底連續停測"}
        tables = self.build(world)
        nov = next(r for r in tables["ga_monthly"] if r["month"] == "2026-11")
        self.assertEqual(nov["ga_days"], 20, nov)
        health = {r["id"]: r for r in tables["health"]}
        self.assertIsNotNone(health["sessions"]["change"], health["sessions"])
        self.assertNotIn("資料不完整", health["sessions"]["light_reason"])

    def test_windows_acl_steps_cover_folder_and_file(self):
        # Windows 收緊權限：資料夾與憑證檔各自移除繼承、只授權自己、移除常見的多餘主體（Users 等明確授權），最後兩者都要驗證
        folder = r"C:\Users\someone\.config\clinic-search-dashboard"
        cred = folder + r"\credentials.json"
        steps = auth.windows_acl_steps(folder, cred)
        text = "\n".join(steps)
        for target in (folder, cred):
            self.assertIn(f'icacls "{target}" /inheritance:r', text)
            self.assertIn(f'icacls "{target}" /remove:g *S-1-5-32-545 *S-1-5-11 *S-1-1-0', text)
            self.assertTrue(any(s.rstrip().endswith(f'icacls "{target}"') for s in steps), (target, steps))   # 單獨查看＝驗證
        self.assertIn(f'icacls "{folder}" /grant:r "%USERNAME%:(OI)(CI)F"', text)
        self.assertIn(f'icacls "{cred}" /grant:r "%USERNAME%:F"', text)
        self.assertIn("/remove:g <", text)   # 出現其他主體時要怎麼移除
        for name in ("SYSTEM", "Administrators"):
            self.assertIn(name, text)

    def test_page_listing_gap_is_not_zero_impressions(self):
        # 審查者的反例：上個月逐頁（按頁）回應漏了這頁，但同月「查詢×頁面」這頁仍有 300 點擊、3,000 曝光：
        # 不能判「曝光歸零」（不解除「觀察中」、不估損失）；兩邊都沒有曝光才是曝光歸零
        world = demo_data.World()
        self.gsc_rows(world, "/listing-gap/", "example 漏列查詢", "2026-10-01", "2026-10-31", 100, 10)
        self.gsc_rows(world, "/listing-gap/", "example 漏列查詢", "2026-11-01", "2026-11-30", 100, 10)
        self.gsc_rows(world, "/listing-zero/", "example 歸零查詢", "2026-10-01", "2026-10-31", 100, 10)
        world.gsc["clinic"].sort(key=lambda r: r[0])
        world.gsc_dates["clinic"] = [r[0] for r in world.gsc["clinic"]]
        for path in ("/listing-gap/", "/listing-zero/"):
            self.site["page_notes"][path] = {"status": "觀察中", "note": "測試備註"}
        gap_url = demo_data.ORIGIN["clinic"] + "/listing-gap/"

        class Api(demo_data.FakeApi):
            def gsc_query(self, site, start, end, dims=("query",), *a, **k):
                rows = super().gsc_query(site, start, end, dims, *a, **k)
                if list(dims) == ["page"] and str(start) == "2026-11-01" and str(end) == "2026-11-30":
                    rows = [r for r in rows if r["keys"][0] != gap_url]   # 按頁查詢省略了這頁
                return rows
        ctx = build_data.Ctx(build_data.site_cfg(self.cfg, self.site), str(self.folder), str(self.folder))
        with patch.object(build_data, "API", Api(world)), contextlib.redirect_stdout(io.StringIO()):
            tables = {k: t["rows"] for k, t in build_data.build(ctx, demo_data.TODAY)["tables"].items()}
        self.assertFalse(getattr(ctx, "insight_error", None))
        decline = {r["page"]: r for r in tables["alert_decline"]}
        gap, zero = decline["/listing-gap/"], decline["/listing-zero/"]
        self.assertNotEqual(gap["cause"], build_data.ZERO_IMPR_CAUSE, gap)
        self.assertEqual(gap["cause"], build_data.LISTING_GAP_CAUSE, gap)
        self.assertEqual(zero["cause"], build_data.ZERO_IMPR_CAUSE, zero)
        acts = {r["page"]: r for r in tables["actions"] if r["source"] == "alert_decline"}
        g_act = next(r for p, r in acts.items() if (p or "").endswith("/listing-gap/"))
        z_act = next(r for p, r in acts.items() if (p or "").endswith("/listing-zero/"))
        self.assertEqual(g_act["priority"], "先不動", g_act)   # 「觀察中」照常生效
        self.assertIsNone(g_act["est_gain"], g_act)
        self.assertIn("逐頁資料漏列", g_act["problem"])
        self.assertIn("按頁查詢有時會省略資料", gap["cause_evidence"])
        self.assertNotEqual(z_act["priority"], "先不動", z_act)   # 真的曝光歸零：要先查
        movers = {r["page"]: r["cause"] for r in tables["movers"]}
        self.assertNotEqual(movers.get("/listing-gap/"), build_data.ZERO_IMPR_CAUSE)

    def ai_rewrite_export(self, start, end, page_impr, share):
        """逐頁 AI 匯出檔：期間 start～end，每頁 AI 曝光＝該頁同期間曝光 × share、AI 點擊 0。"""
        for old in self.folder.glob("test-*.xlsx"):
            old.unlink()
        days = [["日期", "點擊", "曝光"]]
        day = datetime.date.fromisoformat(start)
        while day <= datetime.date.fromisoformat(end):
            days.append([day.isoformat(), 0, 100])
            day += datetime.timedelta(days=1)
        web = [["熱門網頁", "點擊", "曝光"]] + [[u, 0, int(v * share)] for u, v in page_impr.items() if int(v * share) > 0]
        demo_data.write_xlsx(self.folder / "test-Performance-on-Search-Generative-AI-Features-2026-12-02.xlsx",
                             {"圖表": days, "網頁": web})

    def test_ai_export_without_overlap_not_used_for_current_period(self):
        # 審查者的反例：本期查詢期間 9～11 月，只有 5～7 月的逐頁 AI 匯出檔（AI 佔 60%）：
        # 和本期不重疊，不能用來判「AI 摘要已回答」，改寫原因維持「標題／描述可能不合搜尋意圖」；重疊足夠時照舊
        self.site["ai_export_prefix"] = "test-"
        world = demo_data.World()
        base = {r["main_page"]: r for r in self.build(world)["rec_rewrite"]}
        target = next(p for p, r in base.items() if r["reason"] == "標題／描述可能不合搜尋意圖")
        api = demo_data.FakeApi(world)
        site = self.site["gsc_site"]

        def impr(start, end):
            return {r["keys"][0]: r["impressions"] for r in api.gsc_query(site, start, end, ["page"])}
        self.ai_rewrite_export("2026-05-01", "2026-07-31", impr("2026-05-01", "2026-07-31"), 0.6)
        tables = self.build(world)
        row = next(r for r in tables["rec_rewrite"] if r["main_page"] == target)
        self.assertEqual(row["reason"], "標題／描述可能不合搜尋意圖", row)
        self.assertIn("大半不在本期", row["direction"])
        self.assertFalse(tables["rec_traffic_ai"])
        self.assertTrue(tables["ai_pages"])   # AI 搜尋分頁照列
        self.assertFalse([r for r in tables["actions"] if r["source"] in ("ai_pages", "rec_traffic_ai")])
        summary = tables["ai_summary"][0]
        self.assertEqual(summary["page_overlap_short"], "是", summary)
        self.assertIn("大半不在本期", summary["page_overlap_note"])
        self.assertNotIn("None%", json.dumps(tables, ensure_ascii=False))

        self.ai_rewrite_export("2026-09-01", "2026-11-30", impr("2026-09-01", "2026-11-30"), 0.6)
        tables = self.build(world)
        row = next(r for r in tables["rec_rewrite"] if r["main_page"] == target)
        self.assertEqual(row["reason"], "AI 摘要已回答", row)
        self.assertNotIn("大半不在本期", row["direction"])
        self.assertEqual(tables["ai_summary"][0]["page_overlap_short"], "")

    def test_sister_sessions_use_sister_observed_days(self):
        # 審查者的反例：姊妹站 10 月每天 15 次、11 月只回傳前 8 天每天 15 次：
        # 不能用整月 30 天算出日均 4、跌 73.3%、紅燈；姊妹站的可觀測天數不足就不比較、灰燈、寫明資料不完整
        blog = next(s for s in demo_data.demo_config()["sites"] if s["id"] == "blog")
        self.cfg["sites"] = [blog]
        self.site = blog
        self.site.update(gbp=False, ai_export_prefix="")
        world = demo_data.World()
        full = self.build(world)
        self.assertIsNotNone(next(r for r in full["kpi"] if r["id"] == "sister_sessions")["change"])
        self.assertNotEqual(next(r for r in full["health"] if r["id"] == "sister_sessions")["light"], "gray")

        ref = dict(pagePath="/height-calculator/", landingPage="/height-calculator/", pageTitle="身高計算機",
                   deviceCategory="mobile", country="Taiwan", hostName=demo_data.HOST["tools"],
                   sessionSource="blog", sessionMedium="referral", sessionDefaultChannelGroup="Referral")
        rows = [r for r in world.sess["tools"] if r["d"] < "20261001"]
        rows += [dict(ref, d=f"202610{day:02}", sessions=15) for day in range(1, 32)]
        rows += [dict(ref, d=f"202611{day:02}", sessions=15) for day in range(1, 9)]
        world.sess["tools"] = sorted(rows, key=lambda r: r["d"])
        world.sess_dates["tools"] = [r["d"] for r in world.sess["tools"]]
        tables = self.build(world)
        kpi = next(r for r in tables["kpi"] if r["id"] == "sister_sessions")
        self.assertIsNone(kpi["change"], kpi)
        self.assertEqual((kpi["cur_daily"], kpi["prev_daily"]), (15, 15))
        row = next(r for r in tables["health"] if r["id"] == "sister_sessions")
        self.assertEqual(row["light"], "gray", row)
        self.assertIsNone(row["change"], row)
        self.assertIn("資料不完整", row["light_reason"])
        self.assertIn("8／31", row["light_reason"])

    def listing_gap_tables(self):
        """第 4 輪反例：/listing-gap/ 兩個月都是每天 10 次點擊，但上個月按頁查詢漏列這頁（查詢×頁面仍有曝光）。"""
        world = demo_data.World()
        self.gsc_rows(world, "/listing-gap/", "example 漏列查詢", "2026-10-01", "2026-10-31", 100, 10)
        self.gsc_rows(world, "/listing-gap/", "example 漏列查詢", "2026-11-01", "2026-11-30", 100, 10)
        world.gsc["clinic"].sort(key=lambda r: r[0])
        world.gsc_dates["clinic"] = [r[0] for r in world.gsc["clinic"]]
        gap_url = demo_data.ORIGIN["clinic"] + "/listing-gap/"

        class Api(demo_data.FakeApi):
            def gsc_query(self, site, start, end, dims=("query",), *a, **k):
                rows = super().gsc_query(site, start, end, dims, *a, **k)
                if list(dims) == ["page"] and str(start) == "2026-11-01" and str(end) == "2026-11-30":
                    rows = [r for r in rows if r["keys"][0] != gap_url]
                return rows
        ctx = build_data.Ctx(build_data.site_cfg(self.cfg, self.site), str(self.folder), str(self.folder))
        with patch.object(build_data, "API", Api(world)), contextlib.redirect_stdout(io.StringIO()):
            tables = {k: t["rows"] for k, t in build_data.build(ctx, demo_data.TODAY)["tables"].items()}
        self.assertFalse(getattr(ctx, "insight_error", None))
        return tables

    def test_listing_gap_not_ranked_as_decline(self):
        # 審查者第 5 輪：逐頁資料漏列的頁，衰退明細只留提示，跌幅、少掉的點擊、本期點擊無法核對（None）；
        # 不進漲跌排名，點擊變化拆解不算成「其餘下跌」，差額另列「逐頁資料漏列（無法核對）」
        tables = self.listing_gap_tables()
        gap = next(r for r in tables["alert_decline"] if r["page"] == "/listing-gap/")
        self.assertEqual(gap["cause"], build_data.LISTING_GAP_CAUSE, gap)
        for k in ("click_change", "month_loss", "clicks_cur", "daily_cur", "impr_cur", "impr_change"):
            self.assertIsNone(gap[k], (k, gap))
        self.assertEqual(gap["clicks_prev"], 310)
        self.assertNotIn("/listing-gap/", [r["page"] for r in tables["movers"]])
        bridge = tables["click_bridge"]
        for r in bridge:
            if r["kind"] == "delta" and "逐頁資料漏列" not in r["label"]:
                self.assertNotIn("/listing-gap/", r["note"], r)
        gap_rows = [r for r in bridge if "逐頁資料漏列" in r["label"]]
        self.assertEqual(len(gap_rows), 1, bridge)
        self.assertEqual((gap_rows[0]["kind"], gap_rows[0]["value"]), ("info", 0.0), gap_rows)   # 不算成任何下跌
        self.assertIn("/listing-gap/", gap_rows[0]["note"])
        diag = " ".join(r["headline"] + r["detail"] for r in tables["diagnosis"])
        self.assertNotIn("逐頁資料漏列（無法核對）", diag)
        start = next(r["value"] for r in bridge if r["kind"] == "start")
        end = next(r["value"] for r in bridge if r["kind"] == "end")
        self.assertEqual(round(start + sum(r["value"] for r in bridge if r["kind"] == "delta"), 2), end)
        act = next(r for r in tables["actions"] if r["source"] == "alert_decline" and (r["page"] or "").endswith("/listing-gap/"))
        self.assertIsNone(act["est_gain"], act)
        self.assertNotIn("None", json.dumps(act, ensure_ascii=False))
        self.assertNotIn("None%", json.dumps(tables, ensure_ascii=False))

    def test_ai_export_zero_ai_in_current_period(self):
        # 審查者第 5 輪：query_months＝1（本期＝11 月），匯出檔 9～11 月、重疊判定通過，逐頁 AI 佔 60% 但 11 月全站 AI 曝光為零：
        # 不能用跨期的逐頁佔比判「AI 摘要已回答」；本期有 AI 曝光時照舊，並註明佔比是匯出檔整段期間的數字
        self.site["ai_export_prefix"] = "test-"
        self.cfg["periods"]["query_months"] = 1
        world = demo_data.World()
        base = {r["main_page"]: r for r in self.build(world)["rec_rewrite"]}
        target = next(p for p, r in base.items() if r["reason"] == "標題／描述可能不合搜尋意圖")
        api = demo_data.FakeApi(world)
        impr = {r["keys"][0]: r["impressions"] for r in api.gsc_query(self.site["gsc_site"], "2026-09-01", "2026-11-30", ["page"])}
        for nov_ai, expect in ((0, "標題／描述可能不合搜尋意圖"), (100, "AI 摘要已回答")):
            with self.subTest(nov_ai=nov_ai):
                self.ai_rewrite_export("2026-09-01", "2026-11-30", impr, 0.6)
                path = self.folder / "test-Performance-on-Search-Generative-AI-Features-2026-12-02.xlsx"
                days = [["日期", "點擊", "曝光"]]
                day = datetime.date(2026, 9, 1)
                while day <= datetime.date(2026, 11, 30):
                    days.append([day.isoformat(), 0, nov_ai if day.month == 11 else 100])
                    day += datetime.timedelta(days=1)
                web = [["熱門網頁", "點擊", "曝光"]] + [[u, 0, int(v * 0.6)] for u, v in impr.items() if int(v * 0.6) > 0]
                demo_data.write_xlsx(path, {"圖表": days, "網頁": web})
                tables = self.build(world)
                row = next(r for r in tables["rec_rewrite"] if r["main_page"] == target)
                self.assertEqual(row["reason"], expect, row)
                act = next(r for r in tables["actions"] if r["source"] == "rec_rewrite" and r["page"] == target)
                summary = tables["ai_summary"][0]
                if nov_ai == 0:
                    self.assertFalse(tables["rec_traffic_ai"])
                    self.assertFalse([r for r in tables["actions"] if r["source"] in ("ai_pages", "rec_traffic_ai")])
                    self.assertTrue(tables["ai_pages"])
                    self.assertIn("本期查詢期間內全站沒有 AI 曝光", summary["page_overlap_note"])
                    self.assertIn("本期查詢期間內全站沒有 AI 曝光", row["direction"])
                else:
                    self.assertEqual(summary["page_overlap_note"], "")
                    self.assertIn("逐頁佔比是匯出檔整段期間（2026-09-01～2026-11-30）的數字", act["evidence"])
                self.assertNotIn("None%", json.dumps(tables, ensure_ascii=False))

    def test_line_monthly_uses_observed_days(self):
        # 審查者第 5 輪：逐月轉換點擊表要和現況指標用同一套可觀測天數。
        # ① GA4 11 月只回傳前 8 天：天數 8、日均＝現況指標的日均，備註寫不完整；② 11 月整月沒資料：數量與日均是 None，不是 30 天 0 次
        world = demo_data.World()
        for k in ("sess", "events"):
            getattr(world, k)["clinic"] = [r for r in getattr(world, k)["clinic"] if not "20261109" <= r["d"] <= "20261130"]
        world.sess_dates["clinic"] = [r["d"] for r in world.sess["clinic"]]
        world.ev_dates["clinic"] = [r["d"] for r in world.events["clinic"]]
        tables = self.build(world)
        nov = next(r for r in tables["line_monthly"] if r["month"] == "2026-11")
        kpi = next(r for r in tables["kpi"] if r["id"] == "line")
        self.assertGreater(nov["line_clicks"], 0)
        self.assertEqual(nov["days"], 8, nov)
        self.assertEqual(nov["daily"], kpi["cur_daily"], (nov, kpi))
        self.assertIn("這個月只有 8 天有資料（不完整）", nov["gap_note"])
        oct_ = next(r for r in tables["line_monthly"] if r["month"] == "2026-10")
        self.assertEqual(oct_["days"], 31)
        self.assertNotIn("不完整", oct_["gap_note"])

        world = demo_data.World()
        for k in ("sess", "events"):
            getattr(world, k)["clinic"] = [r for r in getattr(world, k)["clinic"] if not r["d"].startswith("202611")]
        world.sess_dates["clinic"] = [r["d"] for r in world.sess["clinic"]]
        world.ev_dates["clinic"] = [r["d"] for r in world.events["clinic"]]
        tables = self.build(world)
        nov = next(r for r in tables["line_monthly"] if r["month"] == "2026-11")
        self.assertIsNone(nov["line_clicks"], nov)
        self.assertIsNone(nov["daily"], nov)
        self.assertEqual(nov["days"], 0, nov)

    def test_reauth_missing_scope_keeps_old_credentials(self):
        # 審查者第 5 輪：重新授權時漏勾 GA4（或這次有要求的商家檔案）：不寫檔、舊憑證原封不動、回傳 2；全部勾選才寫入
        gsc, ga4, gbp = (csd_api.SCOPES[k] for k in ("gsc", "ga4", "gbp"))
        target = self.folder / "cred"
        with patch.dict(os.environ, {"CSD_CONFIG_DIR": str(target)}):
            auth.write_credentials(str(target), dict(client_id="old", client_secret="old", refresh_token="old-refresh",
                                                     scopes=[gsc, ga4, gbp]))
            path = target / "credentials.json"
            before = path.read_bytes()
            cases = [([gsc, ga4, gbp], [gsc, gbp], "GA4"), ([gsc, ga4, gbp], [gsc, ga4], "商家檔案"),
                     ([gsc, ga4], [ga4], "Search Console")]
            for requested, granted, name in cases:
                with self.subTest(requested=requested, granted=granted):
                    tok = dict(refresh_token="new-refresh", scope=" ".join(granted), access_token="fixture-access")
                    out = io.StringIO()
                    with patch.object(auth, "exchange_code", return_value=tok), contextlib.redirect_stdout(out):
                        rc = auth.finish_authorization(str(target), "cid", "csecret", "code", "verifier",
                                                       "http://127.0.0.1:1", requested)
                    self.assertEqual(rc, 2)
                    self.assertEqual(path.read_bytes(), before)
                    self.assertIn(name, out.getvalue())
                    for secret in ("new-refresh", "fixture-access", "csecret"):
                        self.assertNotIn(secret, out.getvalue())
            for requested in ([gsc, ga4, gbp], [gsc, ga4]):
                with self.subTest(requested=requested, granted="all"):
                    tok = dict(refresh_token="new-refresh", scope=" ".join(requested))
                    with patch.object(auth, "exchange_code", return_value=tok), contextlib.redirect_stdout(io.StringIO()):
                        rc = auth.finish_authorization(str(target), "cid", "csecret", "code", "verifier",
                                                       "http://127.0.0.1:1", requested)
                    self.assertEqual(rc, 0)
                    saved = json.loads(path.read_text(encoding="utf-8"))
                    self.assertEqual((saved["refresh_token"], saved["scopes"]), ("new-refresh", requested))

    def test_check_multi_site_stop_keeps_previous_files(self):
        # 審查者第 5 輪：多站驗收中途停止（第二站 HTTP 403，結束碼 2）不能留下新舊混合的對帳檔：
        # 兩站的 check 檔與整體紀錄都維持上一次完整的版本，也不留下暫存
        self.cfg["sites"] = demo_data.demo_config()["sites"][:2]
        for s_ in self.cfg["sites"]:
            s_.update(gbp=False, ai_export_prefix="")
        out = self.folder / "check"
        args = ["--out-dir", str(out), "--start", "2026-11-01", "--end", "2026-11-30"]
        rc, stdout, err = self.main(args)
        self.assertIn(rc, (0, 1), stdout + err)
        first = {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in out.iterdir()}
        names = sorted(first)
        self.assertEqual(len([n for n in names if n.startswith("check_") and n.endswith(".json")]), 2, names)
        self.assertTrue(any(n.startswith("check_log_") for n in names), names)
        second_prop = self.cfg["sites"][1]["ga4_property"]
        body = json.dumps({"error": {"code": 403, "message": "fixture"}}).encode()

        def forbidden(req, timeout=None):
            raise urllib.error.HTTPError(req.full_url, 403, "Forbidden", {}, io.BytesIO(body))

        class Api(demo_data.FakeApi):
            def ga4_report(self, prop, *a, **k):
                if prop == second_prop:
                    return csd_api.ga4_report(prop, *a, **k)
                return super().ga4_report(prop, *a, **k)
        world = demo_data.World()   # 第一站這次的數字不一樣：如果寫進去了，內容會不同
        world.gsc["clinic"] = [r for r in world.gsc["clinic"] if r[0] != "2026-11-15"]
        world.gsc_dates["clinic"] = [r[0] for r in world.gsc["clinic"]]
        with patch.object(csd_api, "access_token", return_value="fixture-token"), \
             patch.object(csd_api.urllib.request, "urlopen", side_effect=forbidden):
            rc, stdout, err = self.main(args, api=Api(world))
        self.assertEqual(rc, 2, stdout + err)
        self.assertIn("這次驗收中途停止，沒有更新對帳檔", stdout + err)
        for name, (data, mtime) in first.items():
            p = out / name
            self.assertEqual(p.read_bytes(), data, name)
            self.assertEqual(p.stat().st_mtime_ns, mtime, name)
        left = sorted(p.name for p in out.iterdir() if p.name not in first)
        self.assertEqual([n for n in left if not n.startswith("error_log_")], [], left)
