#!/usr/bin/env python3
"""本機授權：用你自己 Google Cloud 專案的「桌面應用程式」OAuth client，取得唯讀用的 refresh token。

用法：
    python3 auth.py --client-secret ~/Downloads/client_secret_xxx.json   # 開瀏覽器授權，存到本機
    python3 auth.py --client-secret <檔案> --no-gbp                       # 不用 Google 商家檔案時
    python3 auth.py --check                                              # 只檢查憑證檔在不在、權限對不對（不印內容）
    python3 auth.py --list                                               # 列出這個帳號看得到的資源與編號（填 config 用）

流程：installed-app loopback（http://127.0.0.1:隨機埠）＋PKCE。授權碼只會送到你這台電腦的 127.0.0.1，
換到的 refresh token 寫進 ~/.config/clinic-search-dashboard/credentials.json（macOS／Linux：資料夾 700、檔案 600；
Windows 沒有這種權限位元，--check 會標「未驗證」並列出用 icacls 自己確認的步驟）；
可用環境變數 CSD_CONFIG_DIR 改位置。目標位置在任何 git 工作樹裡面（例如這個專案資料夾、dotfiles repo）就拒絕寫入。

權限（scope）：
- Search Console：webmasters.readonly（唯讀）
- GA4：analytics.readonly（唯讀）
- Google 商家檔案：business.manage——Google 沒有提供商家檔案的唯讀 scope，這個 scope 本身允許寫入；
  本專案的程式碼不呼叫任何寫入端點（csd_api.py 有白名單擋住）。不需要商家檔案就加 --no-gbp。

同意畫面沒有勾選這次要求的全部權限（例如漏勾 GA4）時：不寫入新的憑證（舊憑證原封不動）、列出缺哪個服務、回傳 2。

本程式不會 print client secret、授權碼或任何 token。只用 Python 標準函式庫。
"""
import argparse
import base64
import hashlib
import html
import http.server
import json
import os
import secrets
import stat
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser

import csd_api

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
IS_POSIX = os.name == "posix"   # macOS／Linux 才有 700／600 權限位元；Windows 用存取控制清單（ACL），程式不自動檢查
HERE = os.path.dirname(os.path.realpath(os.path.abspath(__file__)))


def say(*a):
    print(*a, flush=True)


# ───────────────────────── 位置檢查 ─────────────────────────

def git_worktree_of(path):
    """path（或它的上層）是 git 工作樹的話，回傳工作樹根目錄；不是就回傳 None。"""
    p = os.path.realpath(path)
    while True:
        if os.path.exists(os.path.join(p, ".git")):
            return p
        parent = os.path.dirname(p)
        if parent == p:
            return None
        p = parent


def nearest_existing(path):
    p = os.path.abspath(path)
    while not os.path.exists(p):
        p = os.path.dirname(p)
    return p


def location_problem(target_dir):
    """目標資料夾不安全就回傳原因（中文），安全回傳 None。"""
    real = os.path.realpath(nearest_existing(target_dir))
    tgt = os.path.join(real, os.path.relpath(os.path.abspath(target_dir), nearest_existing(target_dir)))
    tgt, here = os.path.normcase(os.path.normpath(tgt)), os.path.normcase(HERE)   # normcase：Windows 不分大小寫
    if tgt == here or tgt.startswith(here + os.sep):
        return "目標位置在這個專案資料夾裡面"
    wt = git_worktree_of(real)
    if wt:
        return f"目標位置在一個 git 工作樹裡面（{wt}）"
    return None


def mode_of(path):
    return stat.S_IMODE(os.stat(path).st_mode)


# ───────────────────────── --check ─────────────────────────

def check():
    d, p = csd_api.config_dir(), csd_api.credentials_path()
    ok = True

    def line(good, text):
        nonlocal ok
        ok = ok and good
        say(("OK  " if good else "NG  ") + text)
    say(f"憑證資料夾：{d}")
    prob = location_problem(d)
    line(prob is None, "位置不在任何 git 工作樹裡" if prob is None else f"位置不安全：{prob}")
    nxt = ("下一步：python3 auth.py --client-secret <從 Google Cloud 下載的 client secret JSON 路徑>"
           "（Google Cloud 的設定見 README「正式設定」或 AGENTS.md 階段 4～5）")
    if not os.path.isdir(d):
        line(False, "資料夾不存在（還沒執行過授權）")
        say("結果：還沒授權。" + nxt)
        return 1
    if IS_POSIX:
        m = mode_of(d)
        line(m & 0o077 == 0, f"資料夾權限 {m:03o}（要 700）")
    if not os.path.isfile(p):
        line(False, "credentials.json 不存在（還沒執行過授權）")
        say("結果：還沒授權。" + nxt)
        return 1
    if IS_POSIX:
        m = mode_of(p)
        line(m & 0o077 == 0, f"credentials.json 權限 {m:03o}（要 600）")
    else:
        say("--  資料夾與 credentials.json 的存取權限：未驗證（Windows 沒有 700／600 這種權限位元，程式無法自動檢查）")
    try:
        with open(p, encoding="utf-8") as f:
            tok = json.load(f)
        good_json = isinstance(tok, dict)
    except (OSError, ValueError):
        tok, good_json = {}, False
    line(good_json, "credentials.json 是合法 JSON")
    if not good_json:
        tok = {}
    for k in csd_api.REQUIRED_KEYS:
        line(bool(tok.get(k)), f"有 {k}（內容不顯示）")
    granted = tok.get("scopes") or []
    if isinstance(granted, str):
        granted = granted.split()
    elif not isinstance(granted, list):
        granted = []
    for svc, sc in csd_api.SCOPES.items():
        if sc in granted:
            say(f"OK  已授權 {svc}（{sc}）")
        elif svc == "gbp":
            say(f"--  沒有授權 gbp（{sc}）；config 若有設 gbp: true 會失敗")
        else:
            line(False, f"缺少必要的 {svc} 權限（{sc}），請重新授權")
    if ok and not IS_POSIX:
        say("結果：其他項目通過，但存取權限未驗證（Windows），還不算通過。請照下面步驟自己確認：")
        for t in windows_acl_steps(d, p):
            say("  " + t)
        return 2
    say("結果：" + ("通過" if ok else "有問題，請看上面標 NG 的項目"))
    return 0 if ok else 1


def windows_acl_steps(d, p):
    """Windows：用 icacls 收緊憑證資料夾與憑證檔的存取權限，再自己確認（程式無法自動驗證）。
    資料夾與檔案各自處理：只拿掉繼承、只授權自己，原本就明確授權給 Users 等群組的項目還會留著，所以要另外移除。"""
    return [
        "在「命令提示字元」（不是 PowerShell）依序執行下面的指令，資料夾和憑證檔各有一行：",
        "1. 移除繼承來的權限（資料夾、憑證檔各一次）：",
        f'   icacls "{d}" /inheritance:r',
        f'   icacls "{p}" /inheritance:r',
        "2. 只授權你自己完整控制（取代原本給你的明確授權；資料夾加 (OI)(CI) 讓裡面的檔案也套用）：",
        f'   icacls "{d}" /grant:r "%USERNAME%:(OI)(CI)F"',
        f'   icacls "{p}" /grant:r "%USERNAME%:F"',
        "3. 移除常見的多餘主體（資料夾、憑證檔各一次；不存在的主體會顯示沒有對應，可以忽略）：",
        f'   icacls "{d}" /remove:g *S-1-5-32-545 *S-1-5-11 *S-1-1-0',
        f'   icacls "{p}" /remove:g *S-1-5-32-545 *S-1-5-11 *S-1-1-0',
        '   （這三個 *S-… 依序是 Users、Authenticated Users、Everyone 的系統代號；用代號寫，中文或其他語言介面都對得上）',
        "4. 分別查看兩者，確認結果：",
        f'   icacls "{d}"',
        f'   icacls "{p}"',
        "   輸出裡除了你自己的帳號（例如 電腦名稱\\你的帳號:(F)），只能有 SYSTEM 與 Administrators"
        "（這兩個是 Windows 系統帳號，可以接受）。出現其他任何使用者或群組"
        "（例如 Everyone、Users、Authenticated Users，中文介面可能顯示「使用者」「已驗證的使用者」），"
        '就對那個資料夾或檔案執行 icacls "<路徑>" /remove:g <名稱>（名稱有空格要加引號）移除，再查看一次。',
        "確認兩者都只剩你自己、SYSTEM、Administrators，這個資料夾就只有你自己讀得到。",
    ]


# ───────────────────────── 授權流程 ─────────────────────────

def load_client(path):
    if not os.path.exists(path):
        raise SystemExit(f"停止：找不到 client secret 檔：{path}\n"
                         "      請確認路徑（從 Google Cloud 下載的檔名通常是 client_secret_….json，多半在「下載」資料夾）。")
    if os.path.isdir(path):
        raise SystemExit(f"停止：{path} 是資料夾，請給 client secret JSON 檔本身的路徑。")
    try:
        with open(path, encoding="utf-8") as f:
            j = json.load(f)
    except (OSError, UnicodeDecodeError, ValueError):
        raise SystemExit("停止：這個檔讀不起來或不是 JSON。請給從 Google Cloud「用戶端（Clients）」頁下載的 client secret JSON 檔。")
    if not isinstance(j, dict):
        raise SystemExit("停止：看不懂這個 client secret 檔（不是 JSON 物件）。請確認是從 Google Cloud 下載的 JSON。")
    if j.get("type") == "service_account":
        raise SystemExit("停止：這是「服務帳戶」金鑰，不是 OAuth client。請在 Google Cloud 建立「電腦版應用程式（Desktop app）」類型的 OAuth client 並下載它的 JSON。")
    c = j.get("installed")
    if not c:
        if j.get("web"):
            raise SystemExit("停止：這個 client secret 是「網頁應用程式」類型。請在 Google Cloud 建立「電腦版應用程式（Desktop app）」類型的 OAuth client。")
        raise SystemExit("停止：看不懂這個 client secret 檔（找不到 installed 區塊）。請確認是從 Google Cloud 下載的 JSON。")
    if not c.get("client_id") or not c.get("client_secret"):
        raise SystemExit("停止：client secret 檔缺 client_id 或 client_secret。")
    return c["client_id"], c["client_secret"]


class _Handler(http.server.BaseHTTPRequestHandler):
    result = None
    expected_state = None

    def do_GET(self):
        q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        if "code" in q or "error" in q:
            type(self).result = {k: v[0] for k, v in q.items()}
            state_ok = secrets.compare_digest(q.get("state", [""])[0], type(self).expected_state or "")
            if "error" in q:
                msg = "授權沒有完成（" + html.escape(q.get("error", ["?"])[0]) + "），請回到終端機看說明。"
            elif not state_ok:
                msg = "授權沒有完成：回傳的 state 對不上（可能不是這次發出的授權），這個授權碼不會被使用。請回到終端機重新執行。"
            else:
                msg = "已收到 Google 的授權。請回到終端機確認結果：出現「已寫入」才算完成，可以關閉這個分頁。"
        else:
            msg = "等待 Google 授權中……"
        body = ("<!doctype html><meta charset='utf-8'><title>clinic-search-dashboard</title>"
                f"<p style='font:16px system-ui;margin:2em'>{msg}</p>").encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):   # 不把請求網址（含授權碼）印到終端機
        pass


def pkce_pair():
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(48)).rstrip(b"=").decode("ascii")
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
    return verifier, challenge


def exchange_code(client_id, client_secret, code, verifier, redirect_uri):
    data = urllib.parse.urlencode({"code": code, "client_id": client_id, "client_secret": client_secret,
                                   "redirect_uri": redirect_uri, "grant_type": "authorization_code",
                                   "code_verifier": verifier}).encode()
    req = urllib.request.Request(csd_api.TOKEN_URL, data=data, method="POST",
                                 headers={"User-Agent": csd_api.USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=40) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raise SystemExit(f"停止：用授權碼換 token 失敗（HTTP {e.code}）。內容不顯示以免帶出憑證；請重新執行一次。")
    except urllib.error.URLError as e:
        raise SystemExit(f"停止：連不上 Google（{csd_api.scrub(e.reason)}）。")


def write_credentials(target_dir, payload):
    """原子寫入：資料夾 700、檔案 600；位置不安全就拒絕。"""
    prob = location_problem(target_dir)
    if prob:
        raise SystemExit(f"停止：{prob}，拒絕把憑證寫在這裡（避免不小心 commit）。"
                         f"請把環境變數 CSD_CONFIG_DIR 設到不在任何 git repo 裡的資料夾，或不要設（用預設位置）。")
    if os.path.isdir(target_dir):
        if IS_POSIX and mode_of(target_dir) & 0o077:
            raise SystemExit(f"停止：{target_dir} 已存在且權限是 {mode_of(target_dir):03o}，比 700 寬。"
                             f"請先執行 chmod 700 \"{target_dir}\"，或換一個新資料夾。")
    else:
        os.makedirs(target_dir, mode=0o700)
        if IS_POSIX:
            os.chmod(target_dir, 0o700)
    fd, tmp = tempfile.mkstemp(prefix=".credentials-", suffix=".tmp", dir=target_dir)
    try:
        if IS_POSIX:
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=1)
        dest = os.path.join(target_dir, "credentials.json")
        os.replace(tmp, dest)
        if IS_POSIX:
            os.chmod(dest, 0o600)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise
    return dest


def authorize(client_secret_path, with_gbp=True, open_browser=True, timeout=300):
    target = csd_api.config_dir()
    prob = location_problem(target)   # 先檢查，免得授權完才發現不能寫
    if prob:
        raise SystemExit(f"停止：{prob}，拒絕把憑證寫在這裡。請把 CSD_CONFIG_DIR 設到不在任何 git repo 裡的資料夾。")
    csp = os.path.realpath(os.path.expanduser(client_secret_path))
    if csp.startswith(HERE + os.sep):
        say("提醒：client secret 檔放在專案資料夾裡。授權完請把它移出這個資料夾（.gitignore 雖然有擋，但最好別放這裡）。")
    client_id, client_secret = load_client(csp)
    scopes = [csd_api.SCOPES["gsc"], csd_api.SCOPES["ga4"]] + ([csd_api.SCOPES["gbp"]] if with_gbp else [])
    verifier, challenge = pkce_pair()
    state = secrets.token_urlsafe(24)
    _Handler.result = None
    _Handler.expected_state = state
    srv = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
    port = srv.server_address[1]
    redirect_uri = f"http://127.0.0.1:{port}"
    url = AUTH_URL + "?" + urllib.parse.urlencode({
        "client_id": client_id, "redirect_uri": redirect_uri, "response_type": "code", "scope": " ".join(scopes),
        "code_challenge": challenge, "code_challenge_method": "S256", "state": state,
        "access_type": "offline", "prompt": "consent"})
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    say("要求的權限：")
    for s in scopes:
        say("  " + s + ("（Google 商家檔案沒有唯讀 scope；本專案程式碼不呼叫寫入端點）" if s == csd_api.SCOPES["gbp"] else "（唯讀）"))
    say(f"正在等 Google 把授權結果送回 {redirect_uri}（只在這台電腦上）……")
    if open_browser:
        say("已嘗試開啟瀏覽器。如果沒有自動開，請把下面網址貼到瀏覽器：")
    else:
        say("請把下面網址貼到這台電腦的瀏覽器：")
    say(url)
    if open_browser:
        try:
            webbrowser.open(url)
        except Exception:
            pass
    t0 = time.time()
    try:
        while _Handler.result is None and time.time() - t0 < timeout:
            time.sleep(0.2)
    finally:
        srv.shutdown()
        srv.server_close()
    res = _Handler.result
    if res is None:
        raise SystemExit(f"停止：{timeout} 秒內沒有收到授權結果。請重新執行。")
    if "error" in res:
        raise SystemExit(f"停止：Google 回傳授權失敗（{res['error']}）。")
    if not secrets.compare_digest(res.get("state", ""), state):
        raise SystemExit("停止：回傳的 state 對不上（可能不是這次發出的授權），不使用這個授權碼。")
    return finish_authorization(target, client_id, client_secret, res["code"], verifier, redirect_uri, scopes)


SCOPE_NAMES = {"gsc": "Search Console", "ga4": "GA4", "gbp": "Google 商家檔案"}


def finish_authorization(target, client_id, client_secret, code, verifier, redirect_uri, scopes):
    """用授權碼換 token（exchange_code，測試可替換），確認 Google 回傳的已授權 scope 包含「這次要求」的全部 scope 才寫檔。
    缺任何一個（例如同意畫面只勾了 Search Console、漏勾 GA4）：不寫檔，舊憑證原封不動，回傳 2。不印任何 token。"""
    tok = exchange_code(client_id, client_secret, code, verifier, redirect_uri)
    if not tok.get("refresh_token"):
        raise SystemExit("停止：Google 沒有給 refresh token。請到 Google 帳戶的「第三方存取權」移除這個應用程式後再執行一次。")
    granted = (tok.get("scope") or "").split()
    missing = [s for s in scopes if s not in granted]
    if missing:
        names = [next((SCOPE_NAMES[k] for k, v in csd_api.SCOPES.items() if v == s), s) for s in missing]
        say("停止：同意畫面沒有勾選這次要求的全部權限，缺少：" + "、".join(names) + "。")
        for s in missing:
            say("  " + s)
        say("沒有寫入新的憑證：原本的憑證檔（如果有）原封不動。")
        say("請重新執行同一個授權指令，在 Google 同意畫面把列出的權限全部勾選後再按「繼續」。")
        return 2
    dest = write_credentials(target, {
        "client_id": client_id, "client_secret": client_secret, "refresh_token": tok["refresh_token"],
        "scopes": granted, "created": time.strftime("%Y-%m-%d %H:%M:%S")})
    say(f"已寫入 {dest}（" + ("權限 600" if IS_POSIX else "Windows：權限要自己確認，請執行 python auth.py --check 看步驟") + "；內容不顯示）")
    say("下一步：python3 auth.py --check，然後照 README 設定 config.json 再執行 build_data.py。")
    return 0


def list_resources():
    """列出 Search Console 資源、GA4 資源、商家檔案帳號與地點的編號（只讀；不印任何憑證）。各段獨立，失敗只印原因。
    建議使用者自己在終端機執行：如果是雲端 AI 助理代跑，這份清單會進入 AI 的對話。"""
    say("（這份清單只印在你的終端機；如果是 AI 助理代跑這個指令，內容會進入 AI 的對話）")
    say("== Search Console 資源（填 gsc_site／gsc_domain_site）")
    try:
        for s in sorted(csd_api.gsc_sites(), key=lambda x: x.get("siteUrl", "")):
            say(f"  {s.get('siteUrl')}（權限：{s.get('permissionLevel')}）")
    except csd_api.ApiError as e:
        say("  查不到：" + csd_api.scrub(e).split("\n")[0])
    say("== GA4 資源（填 ga4_property）")
    try:
        for a in csd_api.ga4_account_summaries():
            for p in a.get("propertySummaries", []):
                say(f"  {p.get('property')}　{p.get('displayName')}（帳戶：{a.get('displayName')}）")
    except csd_api.ApiError as e:
        say("  查不到：" + csd_api.scrub(e).split("\n")[0] + "（需要在 Google Cloud 啟用 Google Analytics Admin API）")
    say("== Google 商家檔案（填 gbp_account／gbp_location）")
    try:
        for a in csd_api.gbp_accounts():
            acc = a.get("name", "")
            say(f"  帳號 {acc}　{a.get('accountName', '')}")
            for loc in csd_api.gbp_locations(acc):
                say(f"    地點 {loc.get('name')}　{loc.get('title', '')}")
    except csd_api.ApiError as e:
        say("  查不到：" + csd_api.scrub(e).split("\n")[0] +
            "（商家檔案 API 要先向 Google 申請使用權限，並啟用 My Business Account Management API、"
            "My Business Business Information API；沒有商家檔案可以略過，config 設 gbp: false）")
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description="本機授權（唯讀用途），refresh token 只存在這台電腦")
    ap.add_argument("--client-secret", help="從 Google Cloud 下載的「桌面應用程式」client secret JSON 檔路徑")
    ap.add_argument("--no-gbp", action="store_true", help="不要求 Google 商家檔案的權限")
    ap.add_argument("--no-browser", action="store_true", help="不要自動開瀏覽器，只印出網址")
    ap.add_argument("--check", action="store_true", help="只檢查本機憑證檔在不在、權限對不對（不印內容、不連網）")
    ap.add_argument("--list", action="store_true", help="列出這個 Google 帳號看得到的資源與編號（只讀），方便填 config.json")
    a = ap.parse_args(argv)
    if a.check:
        return check()
    if a.list:
        return list_resources()
    if not a.client_secret:
        ap.error("要給 --client-secret（或用 --check 只做檢查）")
    return authorize(a.client_secret, with_gbp=not a.no_gbp, open_browser=not a.no_browser)


if __name__ == "__main__":
    sys.exit(main())
