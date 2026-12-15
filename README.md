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
  - 「本圖」指游標所在的影像：4-up 為游標象限；2-up（同一欄只有上半部有攝影角度標示）為整欄。只讀到下半部標示或完全沒有標示時，仍以象限判斷。
  - **Mass**：本圖有 **2 個以上**量測值時，較小值填入 `Size`、較大值填入 `Distance from nipple`；只有 1 個時填入 `Size`。
  - **Calcifications / Asymmetry / Arch. Distortion**：本圖第 1 個量測值填入 **`Distance from nipple`**。
  - **兩個讀數自動配對**：本圖只有兩個讀數時，點選其中一個作為 `Size`，另一個自動填入 `Distance`（反之亦然）。其他影像的數值不會被自動配對，需要時直接點選。手動輸入、點選或按「互換」（兩個欄位都算）指定過的欄位不會再被自動改動。`自動` 模式下第一次點選為 `Size`，下一次為 `Distance`。
- **同畫面多病灶依序套用**：點選 **`加入暫存`** 後，該病灶用過的尺標會標記為「已用」，下一筆病灶會**自動改用尚未輸入的剩餘量測值**（亦可點「重置已用」恢復）。

