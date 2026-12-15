# Mammo Soon（乳攝結構化報告雙機輔助工具）

專為 **右邊聯網報告電腦（原生彩色 Rad Soon 桌面 App `MammoSoonRight.exe`）+ Wormhole Switch + 左邊離線 5MP Workstation（2-port / 4-port 閱片）** 設計，完全取代舊版 Edge 擴充功能，並與院內乳攝結構化報告伺服器（`report_api.php` / `mammo_docx/`）及 Java RIS 報告系統整合。

---

## 一、資料夾結構

> 安裝檔都在 `安裝檔\`，只放最新版：`安裝檔\workstation\`（左邊工作站）與 `安裝檔\右邊電腦用\`，`安裝檔\BUILD_INFO.txt` 記錄版本、打包時間與 commit。

- `安裝檔\workstation\MammoSoon-Workstation-v<版本>.zip`（解壓後為 `MammoSoon\`）：**左邊離線 Workstation 專用免安裝執行包**（內含 Python + RapidOCR 離線模型，直接複製整包過去即可執行，不需網路）。
- `安裝檔\Check-MammoOCR.cmd`：離線比較目前 OCR 引擎和 ONNX Runtime。工作站 ZIP 內也有同一份測試檔，解壓後雙擊 `MammoSoon.exe` 旁的測試檔即可。它使用 1400 × 1750 合成圖，包含底部刻度和影像內同為 20 mm 的量測，不截取螢幕。實際 5MP 耗時請用設定中的截圖測試。
- `安裝檔\右邊電腦用\MammoSoon-RightPC-Setup-v<版本>.exe`：**右邊報告電腦一鍵安裝程式**（內附 `RisBridgeAgent.jar` Java 1.4.2 橋接模組與原生桌面 App `MammoSoonRight.exe`，升級安裝時會自動清理舊版 Edge 擴充功能與 Native Messaging 登錄檔）。
- `right-pc\app\`：右邊報告電腦的 **原生彩色 Rad Soon PySide6 桌面 App**（監聽剪貼簿 `MAMMO_HELPER_V1:`、向 RIS 讀取完整 9 項病人資料、生成與 `mammo.html` 100% 相同句型與 ODT 檔案、上傳至 `report_api.php` 的 `mammo_docx/` / `mammo_json/`、提供「另存 ODT」與依病歷號去重之統計查詢）。
- `right-pc\assets\mammo_report_template.odt`：與院內 `mammo.html` 一致之 ODT 報告範本。
- `right-pc\bridge\` & `right-pc\ris_bridge\` & `right-pc\installer\`：右邊報告電腦的 Java 1.4.2 `RisBridgeAgent`、RIS 寫入與病人資料讀取模組及 GUI 安裝程式原始碼（編譯腳本：`right-pc\Build-RightPcInstaller.ps1`）。
- `right-pc\mammo_bridge_v1.ahk` / `right-pc\mammo_bridge_v2.ahk`：（選用備援）AutoHotkey 剪貼簿提示與 `F8` 快速切窗貼上腳本；使用右側原生 App 時**無需執行 AHK**。
- `workstation\`：左邊離線工作站 Python 原始碼與離線打包腳本。

---

## 版本號

- 版本號只有一個來源：根目錄的 `VERSION` 檔。工作站、右側桌面 App 與右側安裝程式的版本常數都必須與它相同（測試會檢查）。
- 程式裡看版本：工作站系統匣右鍵選單第一行與滑鼠提示、設定視窗標題；右側桌面 App 系統匣選單、視窗標題列徽章；右側安裝程式視窗標題；任一 exe 右鍵 → 內容 → 詳細資料。
- 發行：改 `VERSION` 與各版本常數、commit 後執行 `powershell -ExecutionPolicy Bypass -File .\Build-Release.ps1`。已經有 `dist\v<版本>` 或同名 tag 指向別的 commit 時會拒絕打包，**同一個版本號只會有一份檔案**；程式有任何改動就要升版本號。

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

## 三、右邊聯網報告電腦安裝與工作流程（`MammoSoonRight.exe` 原生 App）

1. **執行右邊電腦一鍵安裝程式（含自帶 Java RIS 橋接）**：
   - 在右邊報告電腦執行 `安裝檔\右邊電腦用\MammoSoon-RightPC-Setup-v<版本>.exe`（若 Java 報告系統正在執行中，安裝完成後請重新啟動一次 RIS）。
   - 安裝程式會自動安裝 `MammoSoonRight.exe` 並將內附的 `RisBridgeAgent.jar`（v7）安裝至 `C:\Program Files (x86)\Java\j2re1.4.2_19`（不影響 `jre6`），無須再於 Edge 安裝或更新任何擴充功能。
   - 若本機同時安裝有 **Rad Soon** 或 **PACS-RIS Guard**，會透過版本檢查與 `risbridge_users` 標記安全共用 `RisBridgeAgent.jar`。

2. **自動抓取 RIS 完整病人資料與防呆核對**：
   - 左側工作站送出病灶後，`MammoSoonRight.exe` 會自動偵測剪貼簿並跳出結構化報告視窗，同步透過 `RisBridgeAgent`（v7）直接從 RIS 讀取 **病歷號、檢查單號、姓名、身分證字號、生日、攝影日期、醫令代碼、報告醫師**（含 `HMAMM041A21001` 自動清空醫院名稱規則），並與左側 PACS 病歷號交叉核對；不符時立即顯示紅色攔截條。

3. **ODT 輸出、上傳 `mammo_docx/` 與統計計數**：
   - **「另存 ODT」**：可隨時於本機指定位置另存 `.odt` 檢視排版（`MMReport_{病歷號}_{攝影日期}.odt`），不影響伺服器統計。
   - **「儲存上傳並注入 RIS」**：複製英文報告至剪貼簿、生成 `.odt` 並上傳至 `http://xray1101.pohai.org.tw/report/report_api.php`（`examname="mammo"`，存於 `mammo_docx/` 與 `mammo_json/`），同時自動注入 Java RIS `Exam` 欄。
   - **依病人去重計數與統計查詢**：標題列即時顯示 `今日已儲存：X 人（本次：Y 人）`，同一位病人多病灶或重複修改僅計為 1 人；點擊即可查詢任意區間的總人數、異常人數與陽性率（資料存於 `%LOCALAPPDATA%\MammoSoon\mammo_stats.db`，不含姓名／身分證／生日等個資）。

---

## 三之二、由 `MammoSoonRight.exe` 自動注入 Java RIS 報告系統

- **觸發時機**：點擊 **`儲存上傳並注入 RIS`** 後，系統會自動透過 `RisBridgeAgent` 注入 Pohai Java 1.4.2 RIS 的 `Exam` 欄。
- **僅限指定放射科醫師（共用電腦保護）**：依目前選取之 **`放射科醫師`** 判斷；只有 `right-pc/app/config.py` 中 `RIS_ALLOWED_RADIOLOGISTS`（目前為 `邱則誠`）的報告會啟用自動注入。其他醫師僅複製、上傳 ODT 與記錄統計，完全不碰 RIS。
- **寫入前強制確認病歷號與陰性範本智慧替換**：寫入前於 Python 與 Java Swing EDT 雙重核對病歷號與檢查單號；若 `Exam` 欄包含預設兩句陰性範本則保留上方臨床文字並替換範本以下內容；若已有其他文字則彈出確認視窗由醫師選擇替換或附加。

---

## 四、雙向病歷號核對、多分頁安全機制與攝影日期自動帶入

- **左邊工作站即時病歷號辨識與編輯**：
  - **PID 辨識範圍為整個螢幕**：工作站一次只能開一位病人的影像，所以螢幕上任何位置讀到的病歷號都會自動帶入，游標所在視窗的優先。其餘讀到的號碼列在「其他 PID 候選」，可點選替換或直接輸入。
  - 按下熱鍵時會**先擷取 PACS 畫面再顯示輸入面板**，面板本身的文字（例如病歷號欄位的範例 `0291880`）不會被讀成病歷號，也不會擋住游標附近的病歷號與尺標。
  - 畫面有明確病歷號標籤時，系統會排除無標籤數字。右側分頁比對只使用欄位中的病歷號。整個畫面均未讀到候選且欄位留白時，需先確認報告頁病人正確才能傳送。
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
- **底部校正尺標** 隨縮放改變，程式依位置排除：螢幕高度最下方 12% 內的 mm/cm 數值一律視為尺標（不論左右位置）。若下排有攝影角度標示，也會檢查上排視窗底部。設定中的 OCR 測試會列出每個文字的座標，方便確認尺標位置。若實際量測文字恰好落在尺標區而被略過，可用手動框選辨識。
- **單位自動換算（`mm → cm`）**：SecurView 畫面上的 `xx mm(Act)` 尺標會自動除以 `10` 四捨五入到小數第 1 位（例如 `12 mm → 1.2 cm`、`45.5 mm → 4.6 cm`），與 `mammo.html` 的 `cm` 欄位完全對應。
- **Mass / 非 Mass 自動填入規則**（只自動帶入標示「本圖」的量測值；其他位置的數值只列為候選膠囊）：
  - 「本圖」指游標所在的影像：4-up 為游標象限；2-up（游標這一欄上半部有攝影角度標示，且整個螢幕下半部都沒有）為整欄。螢幕下半部任何一欄有標示（代表有第二排），或游標這一欄讀不到上方標示時，仍以象限判斷。
  - **Mass**：本圖有 **2 個以上**量測值時，較小值填入 `Size`、較大值填入 `Distance from nipple`；只有 1 個時填入 `Size`。
  - **Calcifications / Asymmetry / Arch. Distortion**：本圖第 1 個量測值填入 **`Distance from nipple`**。
  - **兩個讀數自動配對**：本圖只有兩個讀數時，點選其中一個作為 `Size`，另一個自動填入 `Distance`（反之亦然）。其他影像的數值不會被自動配對，需要時直接點選。手動輸入、點選或按「互換」（兩個欄位都算）指定過的欄位不會再被自動改動。`自動` 模式下第一次點選為 `Size`，下一次為 `Distance`。
- **同畫面多病灶依序套用**：點選 **`加入暫存`** 後，該病灶用過的尺標會標記為「已用」，下一筆病灶會**自動改用尚未輸入的剩餘量測值**（亦可點「重置已用」恢復）。

