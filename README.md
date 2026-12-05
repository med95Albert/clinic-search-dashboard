# 診所搜尋成效儀表板（clinic-search-dashboard）

把 Google Search Console、GA4、Google 商家檔案的數字，在你自己的電腦上整理成一份「這個月哪裡變了、該先做什麼」的儀表板；產出的 HTML 是單一檔案、完全離線。

## 一句話交給你的 AI

> 請讀 https://github.com/med95Albert/clinic-search-dashboard 的 AGENTS.md，一步步幫我建立我的診所（或店家）搜尋儀表板。

AGENTS.md 是寫給 AI（Claude Code、Codex 之類）看的建置指南：每一步要問你什麼、哪些事要你親手做（例如在 Google 的授權頁按同意）、哪些指令 AI 可以代跑、怎麼確認做完了。自己動手的人也可以照著做。這套儀表板的分析邏輯寫在 [docs/方法論.md](docs/方法論.md)。

這個 repo 不含任何資料：沒有資料檔、沒有匯出檔、沒有產出的儀表板。示範資料是執行時由腳本產生的假資料。

## 能看到什麼（六個分頁）

| 分頁 | 內容 |
|---|---|
| 總覽 | 這個月的一句話診斷（紅黃綠）、病人旅程四段（被看見 → 進站 → 投入 → 行動）的健檢燈號、本月優先做的前 5 件事。 |
| 為什麼變了 | 搜尋點擊變化拆解（瀑布圖）、漲最多與跌最多的頁、排名分布、機會矩陣、主題線、週／月趨勢與事件標註。 |
| 行動清單 | 各規則找到的問題合成一張清單，依「預估效益 ÷ 工夫」分成高、中、低、先不動，每項寫問題、證據、做法、需要的把關。 |
| 在地（商家檔案） | Google 商家檔案的曝光、網站點擊、電話、路線、發現關鍵字、評論彙總（只存數字，不存評論者與內文）。 |
| AI 搜尋 | Google AI 摘要與 AI 模式佔搜尋的比例（來自手動匯出的報表）、逐頁型態、排名前面但點閱率特別低的查詢（可能被版面吃掉點擊）、從 ChatGPT 等 AI 助理來的流量。 |
| 明細 | 現況指標、各資料來源的資料日期、月趨勢表、GA4 流量總覽、規則卡片原稿、警示、全部門檻。 |

「病人」「診所」這些稱呼可以在 `config.json` 的 `labels` 改成「顧客」「店」，店家也能用。

## 安全與隱私

- **專案裡沒有任何金鑰。** 你的 OAuth 憑證（client_id、client_secret、refresh_token）由 `auth.py` 存在你自己電腦的 `~/.config/clinic-search-dashboard/credentials.json`（可用環境變數 `CSD_CONFIG_DIR` 改位置）。macOS／Linux 上資料夾權限是 700、檔案 600，只有你自己讀得到；Windows 沒有這種權限設定，`auth.py --check` 會把權限標成「未驗證」（不算通過），並列出用 `icacls` 收緊與確認權限的步驟：資料夾和憑證檔各自移除繼承、只授權你自己、移除 Users／Authenticated Users／Everyone 這類多餘的明確授權，最後分別查看兩者，除了你自己只能剩 SYSTEM 與 Administrators。目標位置在這個專案資料夾或任何 git 工作樹裡面時，`auth.py` 會拒絕寫入。程式不會把 token 或 secret 印出來，錯誤訊息也會先遮蔽。
- **絕不能 commit 的檔案**（`.gitignore` 已經擋住）：`config.json`（你的網站、GA4、商家檔案編號）、`out/`（抓下來的資料與產出的儀表板）、`ai_exports/*.xlsx`（手動匯出的報表）、`client_secret*.json`、`credentials*.json`、`token*.json`、`.env`。
- **資料不離開你的電腦。** 程式只呼叫 Google 的讀取 API，資料寫在專案的 `out/`；沒有任何上傳到雲端的步驟。另外，每次 `build_data.py` 會讀一次 Search Console API 的公開規格文件（不帶任何憑證），用來偵測 Google 有沒有開放新的資料類型；不想連這個網址可以在 `config.json` 把 `api_watch.enabled` 設成 `false`。
- **讓 AI 助理代跑指令時要知道的事：** 資料不會被上傳到任何雲端儲存或服務；但如果你讓雲端 AI 助理（Claude Code、Codex 之類）代跑指令，指令印在畫面上的內容會進入那個 AI 的對話。所以本程式預設不在畫面上印數字：`build_data.py` 在終端機只印進度、不含數字的警告與產出檔路徑，流量與轉換數字只寫進 `out/` 裡的執行紀錄；驗收模式只說通過、不通過或「逐頁無法核對」，對帳數字寫進 `out/` 裡的 check 檔；停下來時（「停止：…」）只印是哪個服務（Search Console／GA4／商家檔案）、HTTP 狀態碼與處理建議，請求網址、資源與地點編號、站台網址和 Google 的回應內文（已遮蔽憑證）寫進 `out/` 裡的錯誤紀錄（檔名 error_log 開頭），終端機只告訴你是哪個檔；要在畫面上看細節才加 `--verbose`。`auth.py --list` 會列出你的資源與商家地點清單，建議你自己在終端機執行。
- **產出的 `dashboard.html` 是單一檔案、完全離線，打開時不會發出任何網路請求。** 資料、頁面、畫圖用的程式（`page/mini_d3.js`，本專案內建的 d3 v7 相容精簡版）全部內嵌在這一個檔案裡；檔案裡還有 Content-Security-Policy，瀏覽器也不允許頁面連到任何地方。
- **只用讀取 API。** `csd_api.py` 有一份白名單，只放行讀取用的網址與方法，其他一律拒絕；程式碼裡沒有回覆評論、發貼文、修改商家資料或改網站內容的功能。
- **Google 商家檔案的權限照實說：** Search Console 用 `webmasters.readonly`、GA4 用 `analytics.readonly`，都是唯讀；Google 商家檔案的 API 只有 `https://www.googleapis.com/auth/business.manage` 這一個 scope，它本身允許寫入（Google 沒有提供唯讀版）。本專案的程式碼不呼叫任何寫入端點，但授權時你給出的權限範圍確實包含寫入。不需要商家檔案的話，授權時加 `--no-gbp`，就不會要這個權限。

### 把 dashboard.html 分享給別人

可以直接把 `out/` 裡的 dashboard.html 傳給別人（例如合作的醫師），對方用瀏覽器打開就能看，不需要網路。傳出去之前請先想清楚：

- 檔案裡有這次抓到的全部數字：搜尋點擊與曝光、**搜尋查詢字詞**（大家在 Google 打了什麼字）、頁面路徑與標題、GA4 流量、商家檔案成效與發現關鍵字、評論的彙總數字（不含評論者與內文），以及你在 `config.json` 寫的備註與決議文字。
- 檔案離開這台電腦以後就不受你控制，可能被轉傳。請自行判斷給誰。

## 快速體驗（不需要任何憑證）

需要 Python 3.9 以上（只用標準函式庫，不用安裝任何套件）。

```bash
git clone https://github.com/med95Albert/clinic-search-dashboard.git
cd clinic-search-dashboard
python3 render.py --demo
```

會在 `out/demo/` 產生示範資料，並在 `out/` 裡組成 demo_dashboard.html，用瀏覽器打開（雙擊）就能看到六個分頁。示範資料是用固定亂數種子造的假世界（`www.example.com` 的「範例診所」、`blog.example.com` 的「範例衛教部落格」），和任何真實診所無關；它走的是和正式資料完全相同的計算流程，設定檔就是 `config.example.json`。

示範資料目錄已存在時，程式會在裡面建立新的 `demo-run-…/` 子目錄，保留先前的示範資料檔；`out/` 裡的 demo_dashboard.html 則每次覆寫成最新一次的結果。不需要的 `demo-run-…/` 可以直接刪掉。

想確認這份專案在你的電腦上沒問題，可以跑離線自我測試（不連網、不需要憑證）：

```bash
bash selftest.sh
```

Windows 請在 Git Bash 裡跑；它會自己找 `python3`、`python` 或 `py`。授權權限那一項在 Windows 上驗的是「`auth.py --check` 標成未驗證、不算通過」，不是 700／600。

## 正式設定

### 1. 在 Google Cloud 建自己的 OAuth client

1. 到 Google Cloud 主控台建一個專案（或用現有的）。
2. 在「API 和服務 → 程式庫」啟用：
   - Google Search Console API
   - Google Analytics Data API
   - Google Analytics Admin API（只有 `auth.py --list` 列出 GA4 資源時用到，可省略）
   - 用 Google 商家檔案才需要：Business Profile Performance API、Google My Business API（讀評論用的 v4）、My Business Account Management API 與 My Business Business Information API（只有 `auth.py --list` 查帳號與地點編號時用到）。商家檔案的 API 要先向 Google 申請使用權限：Google 的「Prerequisites」說明頁寫的是用「GBP API contact form」選「Application for Basic API Access」申請；配額顯示 0 QPM 代表還沒核准。申請條件包含商家檔案已驗證並經營 60 天以上、有網站。沒申請到也沒關係，`config.json` 把 `gbp` 設成 `false`，其他分頁照常。
3. 設定 OAuth 同意畫面。新版主控台把它放在「Google Auth Platform」底下，分成「品牌」（Branding）、「目標對象」（Audience）、「用戶端」（Clients）等頁；舊版介面叫「OAuth 同意畫面」（OAuth consent screen）。介面名稱會隨版本改變，找不到時在主控台上方搜尋「OAuth」。使用者類型選「外部」，在「目標對象」把你自己的 Google 帳號加進測試使用者。注意：同意畫面停在「測試」狀態時，Google 發的 refresh token 7 天後就失效，到時要重新授權；想避免可以發布成「正式版」（In production）。不論測試或正式版，授權時都可能看到「Google 尚未驗證這個應用程式」的警告（因為沒有經過 Google 審查），自己使用可以按「進階」繼續。
4. 建立 OAuth client（新版在「用戶端」頁），應用程式類型選「**電腦版應用程式**（Desktop app）」，下載 client secret JSON。**不要放進這個專案資料夾。**

### 2. 授權（refresh token 只存在你的電腦）

**二選一：有用 Google 商家檔案的用 A，沒有的用 B，只要執行其中一個。**（兩個都跑的話，後面那次授權會取代前面那次，例如先 A 再 B 就會把商家檔案的權限拿掉。）

A. 有用 Google 商家檔案：

```bash
python3 auth.py --client-secret ~/Downloads/client_secret_xxx.json
```

B. 沒有用 Google 商家檔案：

```bash
python3 auth.py --client-secret ~/Downloads/client_secret_xxx.json --no-gbp
```

會開瀏覽器到 Google 的授權頁，你按同意後，Google 把授權碼送回 `http://127.0.0.1:隨機埠`（只在你這台電腦上），程式用 PKCE 換到 refresh token 並寫進 `~/.config/clinic-search-dashboard/credentials.json`。授權完可以把下載的 client secret 檔刪掉或收好。

- **同意畫面要把列出的權限全部勾選。** 少勾任何一個這次要求的權限（例如只勾 Search Console、漏勾 GA4），程式會停下、列出缺哪個服務、回傳結束碼 2，**不寫入新的憑證**（原本的憑證檔原封不動）；重跑同一個指令、全部勾選即可。
- **程式最多等 300 秒**（5 分鐘）讓你在瀏覽器登入、按同意；超過時間，接收授權碼的本機埠就關掉，要重新執行。
- **建議在你自己的終端機執行這一步。** 若交給 AI 工具代跑，請它用背景執行，或把指令逾時設到 5 分鐘以上；很多 AI 工具的指令預設 2 分鐘就逾時，指令被中斷時本機埠也跟著關掉，Google 送回的授權碼就收不到。
- `--no-browser`：不自動開瀏覽器，只把授權網址印出來，讓你自己複製到瀏覽器打開。適合自動開瀏覽器失敗、或想用另一個瀏覽器（例如已登入正確 Google 帳號的那一個）的情況。瀏覽器必須在**同一台電腦**上，因為授權碼是送回這台電腦的 127.0.0.1。

檢查（不連網、不印憑證內容；只列出憑證資料夾位置與每一項是否正常）：

```bash
python3 auth.py --check
```

列出你的帳號看得到的 Search Console 資源、GA4 資源、商家檔案帳號與地點編號（只讀，填設定檔用；建議你自己在終端機執行，再把需要的編號填進 `config.json`）：

```bash
python3 auth.py --list
```

### 3. 填設定檔

```bash
cp config.example.json config.json
```

每一站一組：Search Console 資源（`gsc_site`、`gsc_domain_site`）、網站開頭（`site_origin`）、GA4 資源（`ga4_property`，在 GA4「管理 → 資源設定」可以看到資源 ID，或用 `auth.py --list`）、GA4 主機名稱（`ga4_host`）、品牌字（`brand_regex`）、主要轉換事件（`conversion`，預設是點到 LINE 的連結）、主題線（`topic_groups`）、事件標註（`events`）、商家檔案編號（`gbp_account`、`gbp_location`）。每個欄位的說明寫在旁邊以 `_` 開頭的鍵裡。設定檔還是範例值（例如 `example.com`、「範例」字樣、範例編號）時，`build_data.py` 會停下來逐一列出位置（例如 `sites[1].sister_sessions.ga4_property`）；以 `_` 開頭的說明鍵不算，可以留著。

**一站一個資源：** 同一個網域底下有好幾站（例如 www 官網和 blog 部落格）時，每站的 `gsc_site` 要用各自的**網址前置字元資源**（例如 `https://www.example.com/`、`https://blog.example.com/`），不能共用、也不能用涵蓋其他站的網域資源（`sc-domain:`）；搜尋數字是整個資源一起算的，共用會讓分站數字混在一起（`build_data.py` 碰到會停下來說明）。父網域資源可以留給 `gsc_domain_site`，用來看跨站互搶，以及查證點擊衰退的頁是不是被同站其他網址或姊妹站接走曝光。只有一站、**而且這個網域底下沒有其他有流量的主機**（例如沒有 blog 之類的子網域）時，`gsc_site` 才可以用網域資源；否則一律用這一站自己的網址前置字元資源。原因：網域資源（`sc-domain:`）會把父網域底下所有主機的搜尋數字一起算進來，GA4 卻只算 `ga4_host` 這個主機，同一張旅程圖的搜尋段和網站段就會來自不同範圍。

### 4. 抓數與產生儀表板

```bash
python3 build_data.py && python3 render.py
```

`build_data.py` 抓上個月（最近一個已結束的日曆月）與前一個月的資料，存進 `out/`（檔名 dashboard_data 開頭）；`render.py` 用 `out/` 裡最新的資料檔組成 dashboard.html（也在 `out/` 裡）。中間用 `&&` 連起來：抓數失敗（例如憑證過期）就不會接著 render，整串指令的結果也是失敗，不會拿舊資料重做一份看起來像成功的頁面。單獨執行 `render.py` 時，若 `out/` 裡最新的資料檔不是上個月的，會印一行提醒（不會失敗）。

終端機只印進度、不含數字的警告（開頭是「！」，說明是哪一類問題）與產出檔路徑；數字與細節都寫在 `out/` 裡的執行紀錄（檔名 run_log 開頭），要在畫面上看才加 `--verbose`。

**錯誤怎麼看：** 抓數失敗時最後一行是「停止：…」，只寫是哪個服務、HTTP 狀態碼（例如 403）與處理建議，下一行告訴你細節寫在 `out/` 的哪個錯誤紀錄（例如 `out/error_log_20261205-090000.txt`：遮蔽憑證後的請求網址、Google 的回應內文與到停下為止的執行紀錄）；加 `--verbose` 會把同樣的細節直接印在終端機。

**結束碼：** `0`＝完成（驗收模式：全部通過）；`1`＝驗收模式有站的必要檢查不通過（Search Console 期間內有日子沒資料、有放生成式 AI 匯出檔但沒涵蓋整段期間，或有放符合檔名的生成式 AI 匯出檔但讀不了；「逐頁無法核對」與沒有匯出檔的「略過」不算）；`2`＝停止（設定檔、參數或 API 錯誤，沒有產出；API 或憑證錯誤另會在 `out/` 留一份錯誤紀錄，設定檔與參數錯誤只在終端機說明，不寫紀錄檔）。驗收模式是整批更新：全部站都跑完，各站的 `check_*.json` 與整體紀錄 `check_log_*.txt` 才一起換成這次的版本；中途有一站停下（例如第二站 HTTP 403），終端機會說明「這次驗收中途停止，沒有更新對帳檔」，`out/` 裡維持上一次完整跑完的那一組，不會新舊混在一起。

其他用法：

```bash
python3 build_data.py --asof 2026-12-04                         # 假裝今天是某一天（測試用）；輸出放 out/asof-2026-12-04/
python3 build_data.py --start 2026-08-01 --end 2026-10-31       # 驗收模式：終端機只說通過或不通過，對帳數字寫進 out/check_*.json
```

`--asof` 是測試用：沒有另外給 `--out-dir` 時，輸出寫進 `out/asof-<日期>/`，不放在 `out/` 頂層。`render.py` 預設只看 `out/` 頂層，所以未來月份的測試檔不會蓋過之後正常產生的正式月報；要看測試輸出，照終端機印的指令執行 `python3 render.py --data out/asof-<日期>/dashboard_data_….json --out out/asof-<日期>/dashboard.html`。單獨執行 `render.py` 時，若 `out/` 裡最新的資料檔比上個月還晚（多半是測試檔被放進了 `out/` 頂層），也會印一行提醒。

## 每月更新

每個月初（上個月結束後過幾天，Google 的最後幾天數字比較穩定）：

1. （可選）匯出 Search Console 的「生成式 AI 成效報表」：Search Console → 成效 → 生成式 AI → 期間選 3 個月 → 匯出 → 下載 Excel，放進專案的 `ai_exports/`。這份報表只能在介面手動匯出，沒有 API；沒有新檔時儀表板沿用舊檔，舊檔太久沒更新會在頁面上提醒。程式讀的是介面語言設為繁體中文時匯出的工作表名稱（「圖表」「網頁」）。檔名開頭要符合設定檔的 `ai_export_prefix`，而且只收「搜尋」的生成式 AI 報表：檔名裡要有 `Performance-on-Search-Generative-AI`（不分大小寫；介面語言是中文時匯出的檔名也是這個英文樣式），例如 `https___www.example.com_-Performance-on-Search-Generative-AI-Features-2026-12-02.xlsx`。一般搜尋成效報表（檔名像 `https___www.example.com_-Performance-on-Search-2026-12-02.xlsx`）和 Discover 的生成式 AI 報表（檔名像 `https___www.example.com_-Performance-on-Discover-Generative-AI-Features-2026-12-02.xlsx`）的工作表結構看起來一樣，但不是搜尋的 AI 報表：放錯也不會被讀進來，程式會略過並在執行紀錄寫一行警告。
2. `python3 build_data.py && python3 render.py`（抓數成功才會產生新的頁面）

想自動跑，可以用作業系統內建的排程（macOS 的 launchd 或 cron、Windows 的工作排程器）在每月固定一天執行第 2 步這一整行（一定要用 `&&` 連起來，抓數失敗時排程才會顯示失敗，不會用舊資料回報成功）；電腦要開著，憑證也要還有效。排程裡的指令要寫絕對路徑（`python3` 也要寫完整路徑，可以用 `which python3` 查），因為排程執行時的環境變數和你的終端機不同。macOS 上若專案放在「桌面」「文件」「下載」這類受保護的資料夾，排程可能讀不到檔案，需要在「系統設定 → 隱私權與安全性 → 完整磁碟取用權限」給執行排程的程式（例如 cron）權限，或把專案移到這些資料夾以外。

## 門檻怎麼調

所有門檻都在 `config.json`，不用改程式：

- `thresholds`：各規則的門檻（改寫候選、提高曝光、加強導流、點擊衰退、互搶、機器查詢、排名前面但點閱率特別低、AI 逐頁型態）。流量小的網站可以用 `sites[].thresholds_override` 只調那一站。
- `health_lights`：健檢燈號的黃燈、紅燈界線，以及「去年同月沒有退步就降一級」的季節性判斷。
- `opportunity`：機會矩陣的分區界線。
- `actions`：行動清單的分數門檻、工夫權重、哪些備註狀態「先不動」。
- `sites[].page_notes`：人工備註某頁「觀察中」「季節性」「承接頁」等，行動清單會把它排到「先不動」（曝光歸零、曝光轉到其他網址這兩種要先查的除外）。

儀表板「明細」分頁最下面列出這次實際用的全部門檻。

## 已知限制

- GA4 的工作階段是估算值，同一個月按管道、裝置或到達頁拆開再加總，和不拆的總數會差 1～4%。
- Google 商家檔案的每日資料約延遲 2～4 天才發布；發現關鍵字是月資料，約延遲一個月；曝光太少的關鍵字 Google 只給「少於 15」。
- Search Console 的日期是太平洋時間，最後 2～3 天是初步數字；查詢層的資料不含 Google 為保護隱私沒有列出的查詢，所以查詢層的合計比整站少。
- 去年同月比要那個資料來源在去年同月已經有完整一個月的資料才會算；Search Console 只保留約 16 個月。
- 行動清單的「預估每月效益」是粗估（用本站同排名的點閱率、全站轉換率等推算），只用來排順序，不是承諾的成效。
- 生成式 AI 成效報表只能手動匯出，只算 Google 搜尋的 AI 摘要與 AI 模式，沒有查詢字詞，也不能和整體成效相加。
- 「主要轉換事件」靠 GA4 的事件（預設是加強型評估的外連點擊 `click` 加連結網域）；GA4 沒記錄到的點擊算不到。
- 姊妹站的導流（例如部落格把人帶到官網）只能看到總數，記不到是從哪一頁帶過去的，所以這類建議不估逐頁效益。
- Google 的品牌字分類（brandedClassification）較晚才有資料；更早的月份品牌與非品牌拆分留空。
- 小網站沒達到 Google 品牌分類的門檻時，Google 不回傳品牌分類資料，品牌與非品牌拆分整段留空（顯示「—」）；主要轉換事件從沒被 GA4 記錄過（例如新設的預約事件）時，轉換點擊顯示為無法量測（「—」），不是 0。這兩種情況其他指標照常產出。
- Google 商家檔案 API 需要另外申請使用權限，而且只有允許寫入的 `business.manage` scope（見上面「安全與隱私」）。
- 建議文字是固定規則產生的方向，不是改寫內文；任何改動都要人工確認，醫療內容要先查證。

## 檔案

| 檔案 | 用途 |
|---|---|
| `AGENTS.md`、`CLAUDE.md` | 給 AI 讀的建置指南（`CLAUDE.md` 只是指向 `AGENTS.md`） |
| `docs/方法論.md` | 分析邏輯與判讀方式 |
| `csd_api.py` | 唯讀 Google API 模組（白名單、遮蔽） |
| `auth.py` | 本機授權（loopback＋PKCE）、`--check`、`--list` |
| `build_data.py` | 抓數與計算，輸出 `out/dashboard_data_*.json` |
| `render.py` | 組成單一離線 HTML |
| `demo_data.py` | 離線產生示範資料 |
| `page/index.html`、`page/mini_d3.js` | 儀表板頁面與內建畫圖函式 |
| `config.example.json` | 設定檔範本 |
| `selftest.sh` | 離線自我測試 |
| `docs/index.html` | GitHub Pages 說明頁 |
| `ai_exports/` | 放手動匯出的生成式 AI 報表（內容不進 git） |

## 授權

MIT，見 [LICENSE](LICENSE)。

<!-- cross-model-reviewed: 2026-12-04T15:32:07Z rounds=5 verdict=arbitrated reviewer=codex:gpt-6.2-astra sha=7e8ce7a4a7688068 -->

<!-- cross-model-reviewed: 2026-12-05T12:46:10Z rounds=5 verdict=arbitrated reviewer=codex:gpt-6.2-astra sha=01677c3d7538b049 -->
