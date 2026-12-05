# AGENTS.md：給 AI 的建置指南

你（AI 助手）要幫使用者在**他自己的電腦**上建好這套搜尋成效儀表板：抓他自己網站的 Google Search Console、GA4、（選用）Google 商家檔案資料，產生一份單一檔案、完全離線的 `out/dashboard.html`。使用者可能是診所，也可能是一般店家。請照下面的階段一步一步來，每個階段做完再往下。分析邏輯與判讀方式在 `docs/方法論.md`，使用者問「為什麼這樣判斷」時去讀它。

## 鐵律（每一步都適用）

1. **不要求使用者把金鑰、密碼、token、client secret 貼進對話。** 需要憑證的步驟一律讓使用者在自己的瀏覽器與檔案系統完成；你只處理檔案路徑。
2. **不 print token 或 secret。** 不要 `cat` 憑證檔、不要把它讀進對話、不要在指令裡帶出它的內容。要確認憑證，用 `python3 auth.py --check`（只回報有沒有、權限對不對）。
3. **憑證只放 `~/.config/clinic-search-dashboard/`**（或使用者用環境變數 `CSD_CONFIG_DIR` 指定、不在任何 git repo 裡的資料夾）。下載的 client secret JSON 不要搬進專案資料夾。
4. **`config.json`、`out/`、`ai_exports/*.xlsx` 不 commit。** `.gitignore` 已經擋住；不要用 `git add -f` 硬加，也不要改 `.gitignore` 放行。
5. **只用讀取 API。** 不要替程式加任何寫入功能（回覆評論、發商家貼文、修改商家資料、改網站內容、送出網址通知）。`csd_api.py` 的白名單只放行讀取端點，不要繞過或放寬它。
6. **資料不上傳到任何雲端服務。** 不要把 `out/` 裡的檔案或儀表板傳到雲端硬碟、貼到網頁工具或線上服務；使用者自己要分享 `dashboard.html` 時，提醒他檔案裡有什麼（見 README「把 dashboard.html 分享給別人」）。
7. **不要讀 `out/` 裡的資料檔、執行紀錄或驗收檔，也不要讀 `dashboard.html` 的內容，除非使用者要求；要讀之前先告訴使用者：裡面的流量、轉換數字與搜尋查詢字詞會進入這段對話。** `build_data.py` 預設不在終端機印數字（只印進度、不含數字的警告、產出檔路徑），不要自己加 `--verbose` 代跑；`auth.py --list` 會印出使用者的資源與商家地點清單，請使用者自己執行。
8. 使用者要做的事（在 Google Cloud 主控台點選、在授權頁按同意、申請商家檔案 API）讓他親手做；你負責說清楚要點哪裡、做完怎麼確認。

## 階段 1：環境檢查

- **問使用者：** 用的是 macOS、Windows 還是 Linux；專案放在哪個資料夾。
- **使用者親手做：** 沒有 Python 3.9 以上的話，自己安裝（macOS 可用系統內建或 python.org 的安裝檔；Windows 用 python.org 安裝檔）。
- **AI 可以代跑：** 先把專案抓到使用者指定的資料夾：照 README「快速體驗」那兩行 `git clone …` 與 `cd clinic-search-dashboard`（沒有 git 的話，從 GitHub 頁面下載 ZIP 解開也可以，但那就不是 git 工作樹，見下面「repo 衛生」的說明）。之後所有指令都在這個專案資料夾裡執行。
  ```bash
  python3 --version
  bash selftest.sh
  ```
  （Windows 上 Python 的指令可能是 `py` 或 `python` 而不是 `python3`，下面的指令照換。`selftest.sh` 會自己依序找 `python3`、`python`、`py`；都不對時用 `PYTHON=<python 路徑> bash selftest.sh` 指定。）
  Windows 沒有 bash 的話，`selftest.sh` 可以在 Git Bash 或 WSL 跑；或跳過，直接做階段 2。
- **完成的標準：** Python 3.9 以上；`selftest.sh` 最後一行是「selftest：通過 N 項，失敗 0 項」。不需要安裝任何套件（只用標準函式庫）。selftest 的授權檢查會依平台分開驗：macOS／Linux 驗資料夾 700、檔案 600；Windows（Git Bash）沒有這種權限位元，改驗 `auth.py --check` 把權限標成「未驗證」、結束碼 2、不印出憑證內容，這一項通過就算數（真正的權限要到階段 5 照 `icacls` 步驟自己確認）。WSL 裡跑的是 Linux，照 macOS／Linux 那套驗。
- **關於 selftest 的「repo 衛生」檢查：** 專案是 `git clone` 下來的（git 工作樹）時，`config.json`、`out/`、`ai_exports/*.xlsx` 存在沒關係，selftest 只檢查它們沒有被 git 追蹤、而且被 `.gitignore` 擋住。專案不是 git 工作樹（例如下載壓縮檔解開的）時，selftest 會要求這些檔不存在；之後階段 6 建了 `config.json`，那兩項就會失敗，這只是提醒「這個資料夾不要整包分享出去」，不代表程式壞了，**不要因此刪掉或移走 `config.json`**。

## 階段 2：先用示範資料看成品

- **問使用者：** 要不要先看一下成品長什麼樣子（建議要）。
- **使用者親手做：** 用瀏覽器打開產生的 HTML，點過六個分頁。
- **AI 可以代跑：**
  ```bash
  python3 render.py --demo
  ```
  打開檔案：macOS 用 `open out/demo_dashboard.html`，Windows 用 `start out\demo_dashboard.html`，Linux 用 `xdg-open out/demo_dashboard.html`；也可以請使用者在檔案總管裡雙擊。
- **完成的標準：** 產生 `out/demo_dashboard.html`；使用者看得到總覽、為什麼變了、行動清單、在地（商家檔案）、AI 搜尋、明細六個分頁，頁面下方沒有紅框錯誤訊息。示範資料是假的（`example.com`、範例診所），設定檔就是 `config.example.json`，可以當填設定時的參考。

## 階段 3：盤點使用者有哪些資料來源

- **問使用者：**
  1. 有幾個網站要看（官網、部落格各算一站）？每站的網址？
  2. 每站有沒有 Search Console？是「網域」資源還是「網址前置字元」資源？
  3. 每站有沒有 GA4？
  4. 有沒有 Google 商家檔案（Google 地圖上的店家卡片）？是不是擁有者或管理員？
  5. 最希望訪客做的一個動作是什麼（點 LINE、線上預約、打電話…）？GA4 有沒有記錄到它？
  6. 有沒有自家的其他網站互相導流（例如部落格把人帶到官網）？
- **依程式實際支援的範圍說明：**
  - **必要：** 每站都要有 Search Console 與 GA4（`build_data.py` 兩個都會抓；缺一個這站就跑不起來）。
  - **可省略：** Google 商家檔案（`gbp: false`，在地分頁顯示「沒有設定」）、生成式 AI 成效報表（`ai_exports/` 沒檔案時 AI 那幾張表留空並提醒）、姊妹站導流（`sister_sessions`、`sister_link`、`inbound` 填 `null`）、主題線（`topic_groups` 空陣列時全部歸「其他」）、事件標註（`events` 空陣列）。
  - 主要轉換事件預設是 GA4 加強型評估的外連點擊（`click` 事件，連結網域符合 `line.me` 或 `lin.ee`）。要算別的動作，就改 `conversion.ga4_event_name` 與 `conversion.link_domain_regex`（連結網域留空字串＝這個事件全部都算）。
- **完成的標準：** 你和使用者都清楚每一站要填哪些欄位、哪些選用功能要關掉。

## 階段 4：Google Cloud 專案、啟用 API、建桌面版 OAuth client

- **問使用者：** 有沒有現成的 Google Cloud 專案；要不要用商家檔案。
- **使用者親手做（你在旁邊說明要點哪裡）：**
  1. 在 Google Cloud 主控台建立或選一個專案。
  2. 「API 和服務 → 程式庫」啟用：Google Search Console API、Google Analytics Data API；建議也啟用 Google Analytics Admin API（階段 5 的 `--list` 用來列出 GA4 資源）。用商家檔案的話再啟用 Business Profile Performance API、Google My Business API（評論用的 v4），以及 My Business Account Management API、My Business Business Information API（`--list` 查帳號與地點編號用）。
  3. 商家檔案的 API 要先向 Google 申請使用權限。Google 的「Prerequisites」說明頁（Google Business Profile APIs 文件）寫的是：用「GBP API contact form」選「Application for Basic API Access」申請；Google Cloud 主控台裡這些 API 的配額顯示 0 QPM 代表還沒核准；申請條件包含商家檔案已驗證並經營 60 天以上、有網站。審核需要時間，可以先把 `gbp` 設成 `false` 往下做，核准後再打開。
  4. 設定 OAuth 同意畫面。新版主控台放在「Google Auth Platform」底下，分成「品牌」（Branding）、「目標對象」（Audience）、「用戶端」（Clients）等頁；舊版介面叫「OAuth 同意畫面」（OAuth consent screen）。介面名稱會隨版本改變，請以使用者畫面上看到的為準，找不到時在主控台上方搜尋「OAuth」。使用者類型「外部」，在「目標對象」把自己的 Google 帳號加進測試使用者。提醒使用者：停在「測試」狀態時 refresh token 7 天後失效（要重新授權），發布成「正式版」（In production）可避免；不論測試或正式版，授權時都可能看到「Google 尚未驗證這個應用程式」的警告，自己使用可按「進階」繼續。
  5. 建立 OAuth client（新版在「用戶端」頁），類型選「電腦版應用程式」（Desktop app），下載 client secret JSON，**放在專案資料夾以外**（例如「下載」資料夾）。
- **AI 可以代跑：** 這一階段沒有指令；只確認檔案存在，不讀內容：
  ```bash
  ls -l ~/Downloads/client_secret_*.json
  ```
- **完成的標準：** 使用者手上有一個 client secret JSON 檔的路徑，而且 OAuth client 類型是「電腦版應用程式」（類型錯了，`auth.py` 會停下來說明）。

## 階段 5：授權與 `--check`

- **問使用者：** client secret 檔的路徑；要不要包含商家檔案的權限。
- **使用者親手做：** 瀏覽器跳出 Google 授權頁時，用有權限的 Google 帳號登入、勾選全部權限、按同意。商家檔案的 scope 是 `business.manage`，Google 沒有唯讀版，授權畫面會寫可以管理商家檔案；本專案程式碼只呼叫讀取端點（`csd_api.py` 有白名單）。
- **AI 可以代跑：** 授權指令**二選一：有用 Google 商家檔案的用 A，沒有的用 B，只要執行其中一個**（兩個都跑的話後面那次會取代前面那次，例如先 A 再 B 會把商家檔案權限拿掉）。
  A. 有用 Google 商家檔案：
  ```bash
  python3 auth.py --client-secret <client secret 檔路徑>
  ```
  B. 沒有用 Google 商家檔案：
  ```bash
  python3 auth.py --client-secret <client secret 檔路徑> --no-gbp
  ```
  授權完再檢查：
  ```bash
  python3 auth.py --check
  ```
  同意畫面少勾任何一個這次要求的權限時，`auth.py` 會列出缺哪個服務、回傳結束碼 2、**不寫入新的憑證**（舊憑證原封不動）：請使用者重跑同一個指令並全部勾選。
  `--list` 會列出使用者的 Search Console 資源、GA4 資源、商家檔案帳號與地點，**請使用者自己在終端機執行** `python3 auth.py --list`，再把需要的編號填進 `config.json`（或只告訴你要填的那幾個編號）。若使用者要你代跑，先告訴他清單會進入這段對話。
  `auth.py` 會印出授權網址，並在 `http://127.0.0.1:隨機埠` 等 Google 把授權碼送回來，**最多等 300 秒（5 分鐘）**，超過就關掉那個埠、要重新執行。
  - **建議請使用者在自己的終端機執行** `python3 auth.py --client-secret …`：使用者要在瀏覽器登入、看權限、按同意，常常超過 2 分鐘。
  - **若由你（AI）代跑：** 用背景執行，或把這個指令的逾時設到 5 分鐘以上。很多 AI 工具的指令預設 2 分鐘就逾時；指令被中斷時本機埠也跟著關掉，Google 送回的授權碼就收不到，使用者會看到瀏覽器連不上 127.0.0.1。
  - `--no-browser`：不自動開瀏覽器，只印出授權網址。適合你的執行環境開不了瀏覽器、或使用者想用另一個瀏覽器（例如已登入正確 Google 帳號的那一個）；請使用者把網址貼到**同一台電腦**的瀏覽器（授權碼是送回這台電腦的 127.0.0.1）。
  - 不要讀 `~/.config/clinic-search-dashboard/credentials.json` 的內容。`--check` 很快、不印憑證內容（只列資料夾位置與每一項是否正常），可以直接代跑。
- **完成的標準：** `--check` 每一項是 OK（或 `--`＝沒有授權那個服務、而使用者本來就不用它），最後一行「結果：通過」。Windows 上權限那一項會是「未驗證」、結果不算通過：請使用者照畫面列出的 `icacls` 步驟自己執行與確認（資料夾和憑證檔都要做：移除繼承、只授權自己、移除 Users／Authenticated Users／Everyone 等多餘的明確授權；最後分別查看兩者，只有自己的帳號、SYSTEM、Administrators 有權限，出現其他使用者或群組就照步驟移除），確認後就算這一階段完成。使用者自己跑 `--list` 時列得出 Search Console 資源與 GA4 資源（商家檔案沒核准時那段會寫「查不到」，可以先略過）。授權完可以請使用者把下載的 client secret 檔刪掉或收好。

## 階段 6：填 `config.json`

- **AI 可以代跑：** `cp config.example.json config.json`，然後依使用者的回答修改。每個欄位的說明在旁邊以 `_` 開頭的鍵；`_` 開頭的鍵程式不讀，可以留著。
- **逐項問使用者並填入：**
  - **網站與資源：** `id`（英數短代號）、`short_label`、`site_label`、`site_origin`（例：`https://www.example.com`，不含結尾斜線）、`gsc_site`（照 `--list` 列出的寫法：網域資源 `sc-domain:example.com`、網址前置字元資源 `https://www.example.com/`）、`gsc_domain_site`（看自家網址互搶用，建議網域資源）、`ga4_property`（`--list` 的 `properties/數字`，或 GA4「管理 → 資源設定」的資源 ID）、`ga4_host`（這站的主機名稱，例：`www.example.com`）。
  - **一站一個資源：** 同一個網域底下有好幾站（例如 www 官網和 blog 部落格）時，每站的 `gsc_site` 要用各自的網址前置字元資源（例如 `https://www.example.com/`、`https://blog.example.com/`），不能共用、也不能用涵蓋其他站的網域資源（`sc-domain:`）：搜尋數字是整個資源一起算的，共用會讓分站數字混在一起，`build_data.py` 碰到會停下來說明。父網域資源可以留給 `gsc_domain_site` 看跨站互搶。只有一站、而且這個網域底下沒有其他有流量的主機（例如沒有 blog 之類的子網域）時，`gsc_site` 才可以用網域資源；否則一律用這一站自己的網址前置字元資源（網域資源會把父網域底下所有主機的搜尋數字一起算進來，GA4 卻只算 `ga4_host`，旅程圖的兩段會來自不同範圍）。使用者 Search Console 裡只有網域資源的話，請他在 Search Console 另外新增各站的網址前置字元資源（新資源要從新增那天起才有資料）。
  - **商家檔案：** `gbp`、`gbp_account`、`gbp_location`（`--list` 列出的 `accounts/數字`、`locations/數字` 的數字部分）。
  - **品牌字：** `brand_regex`（店名、網站名、主要人名，用 `|` 分隔）。Google 本身也會判斷品牌字，這裡是補充。
  - **主要轉換事件：** `conversion`（`name`、`label`、`description`、`ga4_event_name`、`link_domain_regex`、`exclude_link_url_contains`）。
  - **網站類型：** `traffic_mode`：官網（希望訪客直接聯絡）填 `destination`；內容站／部落格填 `source`。`group_by`：大多數網站用 `page`；頁面少、一頁承接很多搜尋詞的官網可以用 `theme`，再寫 `theme_sets`（主題名稱 → 正規表示式）。
  - **主題線：** `topic_groups`（依路徑或標題比對，把頁面分成幾個主題）。
  - **事件標註：** `events`（網站改版、重要文章改寫上線的日期，畫在週趨勢圖上）。
  - **人工備註：** `page_notes`（某頁「觀察中」「季節性」「承接頁」…，行動清單會把它排到「先不動」；曝光歸零、曝光轉到其他網址這兩種要先查的除外）、`site_notes`（顯示在總覽「既有決議」）。
  - **在地字：** `local_regex`（地名，判斷在地題材用）；`actions.kw_allowed_tokens_regex` 也要把你的地名換進去（範例是「範例市｜範例區」）。
  - **生成式 AI 報表檔名：** `ai_export_prefix`（網域資源匯出檔開頭是 `example.com-`；網址前置字元資源是 `https___www.example.com_-`）。程式只讀「搜尋」的生成式 AI 報表：檔名開頭符合、而且檔名有 `Performance-on-Search-Generative-AI`（不分大小寫）的 xlsx，例如 `https___www.example.com_-Performance-on-Search-Generative-AI-Features-2026-12-02.xlsx`；開頭符合的其他 xlsx 會被略過並警告，包括一般搜尋成效報表（例如 `https___www.example.com_-Performance-on-Search-2026-12-02.xlsx`）和 Discover 的生成式 AI 報表（例如 `https___www.example.com_-Performance-on-Discover-Generative-AI-Features-2026-12-02.xlsx`）。某一站不匯入 AI 報表，就把它設成空字串 `""`、`null` 或刪掉這個鍵：程式會直接略過那一站（不會拿到別站的匯出檔），AI 搜尋分頁會說明這一站沒有匯入，其他站照常。
  - 用不到的範例站整組刪掉；用不到的選用功能填 `null` 或空陣列。
- **完成的標準：** 執行 `python3 build_data.py` 時，不再出現「停止：設定檔有問題」。它會掃整份設定檔（以 `_` 開頭的說明鍵不算，那些可以留著），只要還有範例值（`example.com`、「範例」「示範」字樣、`properties/1001` 這類範例編號），就停下來逐一列出位置（例如 `sites[1].sister_sessions.ga4_property`）；照著改到一個都不剩為止。用不到的欄位可以刪掉、清空或填 `null`。

## 階段 7：第一次 build＋render、看懂輸出的警告

- **問使用者：** 要不要先放一份生成式 AI 成效報表到 `ai_exports/`（可選，見 README「每月更新」）。
- **AI 可以代跑：**
  ```bash
  python3 build_data.py && python3 render.py
  ```
  （一定要用 `&&` 連起來：抓數失敗就不 render，不會拿 `out/` 裡的舊資料重做一份頁面。）
- **看輸出：**
  - 「停止：…」：整次沒產生資料檔，結束碼 2。訊息只有服務、HTTP 狀態碼與處理建議，照它處理（見下面「常見錯誤」）。請求網址、資源與地點編號、Google 回應內文寫在下一行指出的 `out/error_log_*.txt`；依鐵律 7，要讀之前先告訴使用者，也不要自己加 `--verbose` 代跑。
  - 終端機只有進度（`[站] 讀 Search Console` 這類）、開頭「！」的警告摘要（不含數字）、最後的「完成：…」「執行紀錄（含數字與細節）：…」「警告 N 則」。數字都在執行紀錄裡，不在畫面上。
  - 常見警告：沒有生成式 AI 匯出檔（AI 那幾張表留空）、Google 商家檔案讀取失敗（那幾張表留空，其他照常）、Google 沒有回傳品牌分類資料（小網站沒達門檻，品牌拆分留空）、GA4 從沒記錄到主要轉換事件（轉換點擊顯示無法量測）、流量管道合計和整體流量差超過 5%（GA4 估算差異，數字只當參考）、月趨勢和現況指標有欄位對不上（那個月只當參考）、健檢等 9 張表產生失敗（請回報到 repo 的 issue）。這些都會照常產出其他報表。
  - 要看細節的數字，請使用者自己打開執行紀錄；你要讀之前先依鐵律 7 告知。
  - `--asof <日期>`（假裝今天是某天）只用來測試：沒給 `--out-dir` 時輸出寫進 `out/asof-<日期>/`，`render.py` 預設不讀那裡，不會蓋過正式月報；要看就照終端機印的 `python3 render.py --data … --out …` 指令。不要用 `--asof` 產出正式月報。
- **使用者親手做：** 打開 `out/dashboard.html` 看過，告訴你哪裡看起來不對。
- **完成的標準：** 有 `out/dashboard_data_*.json` 與 `out/dashboard.html`；頁面下方沒有紅框錯誤；「明細 → 現況指標」的上個月搜尋點擊、曝光，和使用者在 Search Console 介面選同一個月看到的數字一致（月底最後幾天是初步數字時可能小幅不同）。想更嚴格對帳，可以用驗收模式：`python3 build_data.py --start YYYY-MM-DD --end YYYY-MM-DD`，終端機只說每一站「通過」或「不通過」（期間內每天都有 Search Console 資料、匯出檔涵蓋整段期間；有放符合檔名的匯出檔但讀不了也算不通過，沒放匯出檔只是略過），有任何一項不通過時結束碼是 1（0＝全部通過、2＝停止）；AI 匯出檔的逐頁數字是整份匯出檔期間的合計，只有匯出檔起訖和驗收期間完全相同時才寫進對帳檔，不同就標「逐頁無法核對」（不是失敗，用匯出檔的起訖日當驗收期間再跑一次就能逐頁對），對帳數字寫進 `out/check_<站>_<起>_<迄>.json`，請使用者自己打開和介面上同一段期間的數字比。

## 階段 8：調門檻

- **問使用者：** 哪些建議太多、太少，或明顯不合理。
- **AI 可以代跑：** 改 `config.json` 後重跑 `python3 build_data.py && python3 render.py`。
  - 流量小的站，命中太少：用 `sites[].thresholds_override` 只調低那一站（範例的 `clinic` 站就是這樣做）。
  - 燈號太敏感或太遲鈍：`health_lights`（數量看日均變化％，比率看百分點；`seasonal_check` 開著時，去年同月沒有退步就降一級）。
  - 行動清單排序：`actions.effort_weight`、`high_min_score`、`mid_min_score`、`max_high`；哪些備註狀態「先不動」：`actions.hold_statuses`。
  - 機會矩陣分區：`opportunity`。
- **完成的標準：** 使用者看得懂每一項建議為什麼出現（每張卡片都有證據與算法），而且覺得數量合理。全部門檻列在儀表板「明細」分頁最下面。

## 階段 9：每月更新（可選排程）

- **問使用者：** 要手動每月跑，還是排程自動跑；電腦是否固定開著。
- **使用者親手做（可選）：** 每月初從 Search Console 匯出生成式 AI 成效報表（期間選 3 個月）放進 `ai_exports/`。檔名要像 `https___www.example.com_-Performance-on-Search-Generative-AI-Features-2026-12-02.xlsx`（有 `Performance-on-Search-Generative-AI`）；一般搜尋成效報表和 Discover 的生成式 AI 報表會被略過，請使用者確認匯出的是「搜尋」的「生成式 AI」那一頁。
- **AI 可以代跑：** 每月初執行 `python3 build_data.py && python3 render.py`（排程裡也要是這一整行、用 `&&` 連起來：抓數失敗時整串回傳失敗，不會接著 render 舊資料而回報成功）。要排程的話，用作業系統內建的排程（macOS 的 launchd 或 cron、Linux 的 cron、Windows 的工作排程器），或使用者的 AI 工具本身提供的排程功能。注意：
  - 指令裡的專案路徑與 `python3` 都要寫**絕對路徑**（用 `which python3` 查；Windows 用 `where python`），因為排程執行時的 PATH 和終端機不同。先 `cd` 到專案資料夾再執行，輸出導到一個本機紀錄檔。
  - macOS 上，專案若放在「桌面」「文件」「下載」這類受保護的資料夾，排程可能讀不到檔案；需要請使用者在「系統設定 → 隱私權與安全性 → 完整磁碟取用權限」給執行排程的程式（例如 cron）權限，或把專案移到這些資料夾以外。這一步讓使用者自己決定、自己操作。
  - 不要把憑證寫進排程設定。
  - 可以照抄的 cron 範例（每月 4 日 09:00；用 `crontab -e` 加這一行，兩個 `<…>` 換成實際的絕對路徑）：
    ```
    0 9 4 * * cd "<專案的絕對路徑>" && mkdir -p out && { "<python3 的絕對路徑>" build_data.py && "<python3 的絕對路徑>" render.py; } >> out/schedule.log 2>&1; rc=$?; echo "$(date) 結束碼 $rc" >> "<專案的絕對路徑>/out/schedule.log"; exit "$rc"
    ```
    大括號讓 `build_data.py` 與 `render.py` 兩支的輸出（包括抓數失敗時的「停止：…」）都記進 `out/schedule.log`，最後一行記下整串的結束碼，最後用 `exit` 把原本的結束碼傳回去（不然記完紀錄的 `echo` 成功，cron 看到的結束碼永遠是 0）；這一行沒有 `%`，可以直接放進 crontab。launchd 或 Windows 工作排程器的寫法不同，但原則一樣：整串用 `&&` 連起來、兩支的輸出都記下來、留下結束碼。
- **完成的標準：** 下個月初 `out/` 出現新月份的資料檔與更新後的 `dashboard.html`，排程紀錄裡整串指令的結束碼是 0。單獨執行 `render.py` 時若印出「提醒：out/ 裡最新的資料檔是 … 的，不是上個月」，代表這次抓數沒有成功，要回頭看 `build_data.py` 的訊息。如果 OAuth 同意畫面還在「測試」狀態，refresh token 7 天後失效，排程會失敗，要重跑階段 5（或把同意畫面改成正式版）。

## 店家（非診所）怎麼改

這套規則對任何「有網站＋Google 商家檔案」的在地店家都適用，但預設文字是寫給診所的。要改的地方：

1. `config.json` 的 `labels`：`customer`（預設「病人」，可改「顧客」「學員」…）、`business`（預設「診所」，可改「店」「工作室」…）、`decision_hint`／`decision_example`／`timing_hint`（建議文字裡要補的下一步判斷，預設「就醫判斷資訊」「什麼情況該看醫師」「就醫時機」，可改成「購買前要知道的重點」「什麼情況適合來店」「適合的時機」）。頁面的旅程標題、商家檔案說明、診斷與部分建議文字會跟著換。
2. `gate_text`：行動清單「需要的把關」欄位的文字（預設含「醫療內容要先查證」）。
3. `actions.kw_service_regex`、`actions.kw_allowed_tokens_regex`、`actions.query_medical_chars`、`actions.query_name_risk_regex`：判斷商家檔案發現關鍵字與建議文字的醫療用字，改成你的服務項目、地名與行業用字。
4. `conversion`：主要轉換事件（例如線上訂位、加入會員的事件）。
5. `topic_groups`、`theme_sets`、`other_specialty_regex`：主題分組換成你的商品或服務類別；`other_specialty_regex` 不需要就留空字串。
6. 還有少數固定文字寫在 `build_data.py` 的 `insights()`（行動清單各類建議的「具體做法」）與 `page/index.html`（頁面說明文字）。想全部換成店家的說法，在這兩個檔搜尋「醫療」「就醫」「門診」修改；改完跑 `bash selftest.sh` 確認沒壞（專案不是 git 工作樹時，`config.json` 存在會讓兩項 repo 衛生檢查失敗，見階段 1 的說明，那和你改的程式無關）。

## 常見錯誤與處理

- **「停止：找不到設定檔」**：還沒 `cp config.example.json config.json`。
- **「停止：設定檔有問題：… 還是範例值」**：照提示把那一欄換成使用者自己的值。
- **「停止：設定檔有問題：… 的 gsc_site 是同一個資源」或「涵蓋了另一站」**：照階段 6「一站一個資源」改：各站用自己的網址前置字元資源，父網域資源只放在 `gsc_domain_site`。
- **「找不到憑證檔」「憑證檔缺欄位」「權限太寬」**：重跑階段 5；權限問題照 `python3 auth.py --check` 的 NG 項目處理（macOS／Linux：資料夾 700、檔案 600；Windows：`--check` 會標「未驗證」並列出 `icacls` 步驟，請使用者自己執行確認）。
- **HTTP 401**：refresh token 失效或被撤銷（常見原因：OAuth 同意畫面在「測試」狀態超過 7 天、使用者在 Google 帳戶移除了這個應用程式的存取權）。重跑 `python3 auth.py --client-secret …`。
- **HTTP 403**：
  - API 沒啟用：回到階段 4 在「API 和服務 → 程式庫」啟用對應的 API（剛啟用要等幾分鐘生效）。
  - 帳號沒有權限：`gsc_site`、`ga4_property` 必須是授權時登入的那個 Google 帳號看得到的；用 `python3 auth.py --list` 確認，`gsc_site` 要和列出的寫法完全一樣。
  - 授權時沒有勾選某個權限：`auth.py --check` 會顯示哪個服務沒有授權；重新授權並全部勾選。
  - 商家檔案：多半是還沒通過 Google 的 API 使用權限申請（配額 0 QPM），或沒有啟用 Business Profile Performance API／Google My Business API。這種情況 `build_data.py` 只會讓商家檔案那幾張表留空，其他照常；也可以先把 `gbp` 設成 `false`。
- **HTTP 429**：配額用完，晚點再跑。
- **HTTP 500／502／503 或逾時**：Google 偶發錯誤，程式會等 20 秒自動重試一次；還是失敗就晚點再跑。
- **「授權沒有完成」「state 對不上」「沒有給 refresh token」**：重跑授權；沒有 refresh token 時，請使用者到 Google 帳戶的「第三方存取權」移除這個應用程式後再授權一次。
- **「讀不了匯出檔」**：檔案不是 Search Console 生成式 AI 成效報表的 xlsx，或不是繁體中文介面匯出的（工作表名稱不是「圖表」「網頁」）。檔名開頭也要符合 `ai_export_prefix`。
- **「這個檔看起來是一般搜尋成效報表，不是生成式 AI 成效報表，已略過」**：`ai_exports/` 裡有檔名開頭符合、但檔名沒有 `Generative-AI` 的 xlsx（多半是從「成效 → 搜尋結果」匯出的一般報表）。請使用者改從「成效 → 生成式 AI」匯出；略過的檔名寫在 `out/run_log_*.txt`。
- **「這是 Discover 的生成式 AI 報表，不是搜尋的，已略過」**：`ai_exports/` 裡有檔名開頭符合、檔名有 `Discover` 的生成式 AI 報表。儀表板只算 Google 搜尋的 AI 佔比，Discover 的數字不能混進來；請使用者改匯出搜尋的生成式 AI 報表（檔名有 `Performance-on-Search-Generative-AI`）。
- **頁面下方出現紅框「頁面有 N 個錯誤」**：資料檔和頁面版本不合，重跑 `python3 build_data.py && python3 render.py`。
