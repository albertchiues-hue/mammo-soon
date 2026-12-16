# Mammo Soon（乳攝結構化報告雙機輔助工具）

專為 **右邊聯網報告電腦（Microsoft Edge）+ Wormhole Switch + 左邊離線 5MP Workstation（2-port / 4-port 閱片）** 設計，並完全對應院內乳攝報告頁 `mammo.html` 的 4 種病灶（Mass、Calcifications、Asymmetry、Architectural Distortion）。

---

## 一、資料夾結構

> 安裝檔都在 `安裝檔\`，只放最新版：`安裝檔\workstation\`（左邊工作站）與 `安裝檔\右邊電腦用\`，`安裝檔\BUILD_INFO.txt` 記錄版本、打包時間與 commit。

- `安裝檔\workstation\MammoSoon-Workstation-v<版本>.zip`（解壓後為 `MammoSoon\`）：**左邊離線 Workstation 專用免安裝執行包**（內含 Python + RapidOCR 離線模型，直接複製整包過去即可執行，不需網路）。
- `安裝檔\Check-MammoOCR.cmd`：離線比較目前 OCR 引擎和 ONNX Runtime。工作站 ZIP 內也有同一份測試檔，解壓後雙擊 `MammoSoon.exe` 旁的測試檔即可。它使用 1400 × 1750 合成圖，包含底部刻度和影像內同為 20 mm 的量測，不截取螢幕。實際 5MP 耗時請用設定中的截圖測試。
- `安裝檔\右邊電腦用\MammoSoon-RightPC-Setup-v<版本>.exe`：**右邊報告電腦一鍵安裝程式**（內附 `RisBridgeAgent.jar` Java 1.4.2 橋接模組、`MammoRisBridge.exe` 本機橋接服務與最新版 Edge 擴充功能）。
- `right-pc\chrome-extension\`：右邊報告電腦的 **Edge / Chrome 擴充功能（MV3 全自動寫入＋多分頁病歷號防呆＋RIS 自動注入版）**。
- `right-pc\bridge\` & `right-pc\ris_bridge\` & `right-pc\installer\`：右邊報告電腦的本地 RIS 橋接服務、Java 1.4.2 `RisBridgeAgent` 與 GUI 安裝程式原始碼（編譯腳本：`right-pc\Build-RightPcInstaller.ps1`）。
- `right-pc\mammo_bridge_v1.ahk` / `right-pc\mammo_bridge_v2.ahk`：（選用備援）AutoHotkey 剪貼簿提示與 `F8` 快速切窗貼上腳本；使用全自動擴充功能時**無需執行 AHK**。
- `workstation\`：左邊離線工作站 Python 原始碼與離線打包腳本。

---

## 版本號

- 版本號只有一個來源：根目錄的 `VERSION` 檔。工作站、右側安裝程式、RIS 橋接與 Edge 擴充功能的版本常數都必須與它相同（測試會檢查）。
- 程式裡看版本：工作站系統匣右鍵選單第一行與滑鼠提示、設定視窗標題；右側安裝程式視窗標題；RIS 橋接系統匣選單；Edge 擴充功能頁；任一 exe 右鍵 → 內容 → 詳細資料。
- 發行：改 `VERSION` 與各版本常數、commit 後執行 `powershell -ExecutionPolicy Bypass -File .\Build-Release.ps1`。已經有 `dist\v<版本>` 或已有同名 tag 時會拒絕打包，**同一個版本號只會有一份檔案**；程式有任何改動就要升版本號。

---

## 二、左邊離線 Workstation 安裝與校正步驟

1. **自包含離線執行（適用 Windows 10 Enterprise / LTSC）**：
   - 左邊離線 Workstation 介面採用自包含的 **PySide6 (Qt 6)** 搭配 **Rad Soon Design System**（免 WebView2 Runtime、免系統管理員權限、免網路，並支援深色/淺色切換與多螢幕混合 DPI 自動縮放）。
2. **透過 Wormhole 複製到左邊電腦**：
   - 將 `安裝檔\workstation\MammoSoon-Workstation-v<版本>.zip` 解壓後的整個 `MammoSoon` 資料夾複製到左邊 Workstation（例如 `C:\Tools\MammoSoon`）。
3. **啟動小工具**：
   - 雙擊執行 `MammoSoon.exe`（常駐於右下角系統匣，無需管理員權限，建議加入開機啟動）。
4. **首次 5MP（2-port / 4-port）校準與實機 OCR 驗證**：
   - 右鍵系統匣圖示 → **「設定與 5MP OCR 測試」**（可於此處切換深色/淺色主題及介面縮放倍率）。
   - 點擊 **「延遲 3 秒測試截圖與 OCR」**，立刻把滑鼠停在左邊 PACS 影像上有 `R-CC`/`L-MLO`、尺標、Study Date、病歷號的區域靜待 3 秒，檢查以下項目：
     - 側別（`Rt` / `Lt`）與 5MP 區域備援
     - 尺標數值（`mm`/`cm` 自動換算）
     - **攝影日期（Study Date）**：自動過濾 `DOB` 出生日期並選取最新攝影日期
     - **病歷號候選（PID）**，確認游標所在視窗的病歷號有被讀取

---

## 三、右邊聯網報告電腦安裝步驟（一鍵安裝程式＋Microsoft Edge）

1. **執行右邊電腦一鍵安裝程式（含自帶 Java RIS 橋接）**：
   - 在右邊報告電腦執行 `安裝檔\右邊電腦用\MammoSoon-RightPC-Setup-v<版本>.exe`（若 Java 報告系統正在執行中，安裝完成後請重新啟動一次 RIS）。
   - 安裝程式會自動將內附的 `RisBridgeAgent.jar` 安裝至 `C:\Program Files (x86)\Java\j2re1.4.2_19`（不影響 `jre6`），註冊 Edge/Chrome Native Messaging 自動喚醒並常駐 `MammoRisBridge.exe`。
   - 若本機同時安裝有 **Rad Soon** 或 **PACS-RIS Guard**，會透過版本檢查與 `risbridge_users` 標記安全共用 `RisBridgeAgent.jar`。
2. **載入 Edge 擴充功能（首次或更新時執行）**：
   - 安裝完成後點擊精靈左下角 **「複製擴充功能路徑並開啟 Edge」**（或手動開啟 `edge://extensions/`）。
   - 開啟 **「開發人員模式（Developer mode）」** → **「載入解壓縮（Load unpacked）」** → 貼上安裝程式複製的擴充功能資料夾路徑（預設為 `%LOCALAPPDATA%\MammoSoonRisBridge\chrome-extension`）。
   - 開啟 `http://xray1101.pohai.org.tw/report/mammo.html?...` 後，右下角面板會顯示 **`自動監聽寫入中`** 與即時 **`RIS 病歷號比對狀態`**。

---

## 舊片同步（測試版）

助理與醫師可以共用一個院內資料夾。測試時可在同一台 Windows 上開兩個獨立視窗，選相同的本機空資料夾，輸入虛構資料。手動輸入可離線測試。批次匯入會操作 G3PACS 查詢畫面，結果須經人工審核後發布。左側離線工作站不必連上 NAS。

1. 助理端雙擊 `MammoSoon-Priors.exe`。醫師端可使用相同的獨立版，或在新版右側 Mammo Soon RIS Bridge 系統匣按右鍵，選「舊片同步」。兩端分別按「選擇資料夾」，選同一處。只會在目前 Windows 使用者的本機設定記住路徑。「停用同步」會清除此設定，共用檔案保留。
2. 兩端輸入完整病歷號、本次檢查單號、本次攝影日（YYYYMMDD 或 YYYY-MM-DD），按「載入」。保留前導零和單號大小寫。識別碼不一致時找不到原資料，同一組識別碼但攝影日不符時拒絕載入。換人前按「清空換人」。
3. 助理按實際攝影日新增每筆舊片，選來源和報告狀態，按「加入舊片」。有報告且已核對時才選 BI-RADS，未確認可留空。僅影像不能填分級。也可選「已查無舊片」或「查詢失敗」。核對後按「發布至共用資料夾」。
4. 報告端啟動時在背景讀取索引，系統匣顯示上次掃描筆數。載入個案時會重查資料夾，僅讀取該次最新一版。已開啟的個案按「重新載入」取得更新。未設定、讀取失敗或查不到同步紀錄都不能視為已查無舊片。資料供醫師人工覆核，不會自動套用。
5. 更正時先載入最新版本。每次修改將新版本寫入同一資料夾內的暫存檔，完成後更名，不覆蓋既有版本。若有人先發布，請重新載入、核對後再修改。連線中斷時先確認最新版本再重試。請使用支援同目錄更名且拒絕覆蓋既有檔名的共用檔案系統，不適用延後合併變更的雲端同步資料夾。

共用檔使用病歷號與本次檢查單號的 SHA-256 雜湊值比對。檔案含版本、日期、來源、查詢與報告狀態、分級，不含原始識別碼、姓名、影像或報告全文。**雜湊沒有加密資料，也無法防止具寫入權限的人變更內容。** 正式使用前須依院內規範設定存取權、傳輸與儲存保護、保留期限及備份，包含所有歷史版本。不要把共用資料夾放進程式碼儲存庫。

### 從 RIS 名單批次查舊片

1. 在助理電腦開啟一個 G3PACS 查詢畫面，將兩組查詢欄位分別設為「病例號」和「儀器」。在舊片同步視窗按「匯入名單查舊片…」，選取 RIS 匯出的單張工作表 `.xls`。名單需有完整文字格式的病歷號、檢單號及西元檢查日。每批最多 300 位病人，數字型識別碼、缺值及無效日期會略過，開始前請核對筆數。
2. 確認後，程式清空其他查詢欄位，按病例號查 MG。執行時請勿操作 PACS。完成時 PACS 停在最後查詢的病人。若清單原本就是該病人且無法確認已更新，該筆會列為查詢失敗。
3. 每人查詢一次，從最近的檢查開始，最多讀取三筆可辨識的報告。各檢單分別保留早於本次攝影日的日期。同日多筆或未讀到報告的日期請人工核對。
4. 在「舊片審核」選個案與舊片，對照 Impression 和預填分級，調整來源、報告狀態及 BI-RADS。核對後按「確認並發布至共用資料夾」。若已有版本，請確認是否取代。其他人於確認期間發布新版時，請重新載入再核對。
5. 本機 `%LOCALAPPDATA%\\MammoSoonRisBridge\\prior-review` 的 JSON 檔含病歷號、單號、日期、原始自動結果及 Impression 摘錄。開啟或重新整理審核視窗時清理已發布逾 7 天或待審核逾 14 天的紀錄。重新匯入相同個案會更新本機審核資料。共用資料夾只接收經確認的結構化結果。

打包需要 Windows .NET Framework 4.x 編譯器與虛擬環境中的 `xlrd`。兩個建置腳本會一併編譯及打包 `PacsBatch.exe`。開發時可用 `.venv\Scripts\python.exe right-pc\prior_app.py` 執行。建置獨立版使用 `.\right-pc\Build-Priors.ps1`，輸出於 `build\priors\preview\MammoSoon-Priors.exe`。新版報告端也支援 `MammoRisBridge.exe --prior-sync` 單獨開啟此視窗。

## 三之二、由 `mammo.html` 結構化報告自動注入 Java RIS 報告系統

- **觸發時機**：在 `mammo.html` 點擊 **`Copy, Save & Close`** 完成複製與儲存後（或在右下角工具列點擊 **`注入 RIS`**），系統會自動透過 `MammoRisBridge` 注入 Pohai Java 1.4.2 RIS 的 `Exam` 欄。
- **僅限指定放射科醫師（共用電腦保護）**：依 `mammo.html` 的 **`放射科醫師`**（`#radiologist`，由 RIS 連結的 `doctor=`／`d_name=` 帶入）判斷；只有 `content.js` 中 `RIS_ALLOWED_RADIOLOGISTS`（目前為 `邱則誠`）的報告頁會自動注入、可按 `注入 RIS`、並喚醒 RIS 橋接。其他醫師的報告頁按 `Copy, Save & Close` 只複製與儲存，完全不碰 RIS。符合者仍可在面板取消勾選 **`複製報告後自動注入 RIS`**，僅對該頁有效。
- **只在院內報告頁運作**：擴充功能只在 `http(s)://xray1101.pohai.org.tw/report/mammo.html`（及本機 `file:///…/mammo.html`）載入，其他網站即使網址含 `mammo.html` 也收不到工作站病灶、無法讀取 RIS 病歷號或注入 RIS；且只接受使用者真實點擊觸發注入。若報告頁網址變更，需同步修改 `manifest.json` 與 `background.js` 的網址清單。
- **寫入前強制確認病歷號**：
  - 寫入前於 Python 橋接與 Java RIS Swing EDT 雙重核對網頁 `#patientId` 與 RIS 目前畫面的病歷號（自動忽略純數字前導零差異，例如 `0291880` 與 `291880`）；**不相符或缺少病歷號時絕不寫入**。
- **乳攝預設陰性範本智慧替換**：
  - 若 RIS `Exam` 欄包含以下兩句預設陰性範本（以及其下方既有文字）：
    ```
    > No evident mass lesion, suspicious calcification, architectural distortion are identified.
    > Small lymph nodes in the bilateral axilla, benign finding is considered.
    ```
    系統會**保留這兩句上方原有的臨床／比較文字**，並將這兩句及其下方文字替換為 `mammo.html` 的結構化報告內容。
  - 若 `Exam` 欄為空白則直接填入；若既有內容非空且未偵測到上述兩句範本，系統會**暫停寫入並彈出確認視窗**（可選擇從第一句往下替換、整欄取代、接在後面或取消），**仍需醫師於 RIS 確認無誤後自行存檔／送出**。

---

## 四、雙向病歷號核對、多分頁安全機制與攝影日期自動帶入

- **左邊工作站即時病歷號辨識與編輯**：
  - **PID 辨識範圍** 預設為「自動」。游標象限沒有病歷號時，若全畫面只有一個有標籤的病歷號，且同欄側別一致或無側別標記但設定為左右分割，會採用同欄病歷號。也可固定為 4-up（四象限）或 2-up（左右）。
  - 畫面有明確病歷號標籤時，系統會排除無標籤數字。若只讀到其他視窗的病歷號，請從「其他視窗 PID」選取或直接輸入後送出。右側分頁比對只使用欄位中的病歷號。整個畫面均未讀到候選且欄位留白時，需先確認報告頁病人正確才能傳送。
- **右邊報告電腦寫入前病歷號核對（單分頁與多分頁皆受保護）**：
  1. 擴充功能預設勾選 **「寫入前核對病歷號（不符時攔截確認）」**，並於右下角工具列即時顯示本頁 `#patientId` 與核對狀態。
  2. **單一報告分頁且病歷號不符**：系統會**立即攔截寫入**，改在右下角顯示紅色警示條：**「病歷號不符，已攔截寫入！工作站 PACS：XXXX ／ 目前報告頁：YYYY」**，需人工點選 **`仍強制寫入此頁`** 才寫入（支援自動寫入、立即讀取、貼上框與 `Ctrl+V`）。
  3. **同時開啟多個報告分頁**：
     - **唯一比對成功**：直接寫入病歷號相符的正確分頁，並顯示 `病歷號核對相符 XXXXXXX`。
     - **無法自動比對或皆不相符**：系統**絕不會盲寫**，而是在分頁右下角顯示確認條要求人工確認後才寫入。
- **攝影日期（Study Date）**：
  - 左邊小工具會自動辨識 PACS 上的攝影日期（格式統一轉為 `YYYY-MM-DD`，亦可於彈出視窗內微調），右邊擴充功能預設勾選 **「自動帶入攝影日期 (Study Date)」** 並直接寫入網頁的 `#examDate` 欄位。

---

## 五、快速操作與多病灶量測規則

- **啟動熱鍵**：預設 **`Ctrl+S`**（可在設定改成 `F2`、滑鼠側鍵等）；完成選取後直接按 **`Enter`** 送出並複製到剪貼簿，Edge 擴充功能會在背景自動寫入 `mammo.html`。
- **底部校正尺標** 隨縮放改變，程式依畫面底部的位置排除不同刻度，包含 10、20 mm 及小數值。若下排有攝影角度標示，也會檢查上排視窗底部。若實際量測文字恰好落在尺標區而被略過，可用手動框選辨識。
- **單位自動換算（`mm → cm`）**：SecurView 畫面上的 `xx mm(Act)` 尺標會自動除以 `10` 四捨五入到小數第 1 位（例如 `12 mm → 1.2 cm`、`45.5 mm → 4.6 cm`），與 `mammo.html` 的 `cm` 欄位完全對應。
- **Mass / 非 Mass 自動填入規則**：
  - **Mass**：偵測到 **2 個以上**量測值時，較小值自動填入 `Size`、**較大值自動填入 `Distance from nipple`**；若只有 **1 個**量測值則**不預設大小**，可於尺標膠囊旁一鍵點選 **`大小`** 或 **`距離`**（或按 **`互換`**）。
  - **Calcifications / Asymmetry / Arch. Distortion**：第 1 個未使用的量測值直接自動填入 **`Distance from nipple`**。
- **同畫面多病灶依序套用**：點選 **`加入暫存`** 後，該病灶用過的尺標會標記為「已用」，下一筆病灶會**自動改用尚未輸入的剩餘量測值**（亦可點「重置已用」恢復）。

