# Mammo Soon（乳攝結構化報告雙機輔助工具）

專為 **右邊聯網報告電腦（Microsoft Edge）+ Wormhole Switch + 左邊離線 5MP Workstation（2-port / 4-port 閱片）** 設計，並完全對應院內乳攝報告頁 `mammo.html` 的 4 種病灶（Mass、Calcifications、Asymmetry、Architectural Distortion）。

---

## 一、資料夾結構

- `dist\MammoSoon\`：**左邊離線 Workstation 專用免安裝執行包**（內含 Python + RapidOCR 離線模型，直接複製整包過去即可執行，不需網路）。
- `right-pc\chrome-extension\`：右邊報告電腦的 **Edge / Chrome 擴充功能（MV3 全自動寫入＋多分頁病歷號防呆版）**。
- `right-pc\mammo_bridge_v1.ahk` / `right-pc\mammo_bridge_v2.ahk`：（選用備援）AutoHotkey 剪貼簿提示與 `F8` 快速切窗貼上腳本；使用全自動擴充功能時**無需執行 AHK**。
- `workstation\`：原始 Python 原始碼與離線打包腳本。

---

## 二、左邊離線 Workstation 安裝與校正步驟

1. **自包含離線執行（適用 Windows 10 Enterprise / LTSC）**：
   - 左邊離線 Workstation 介面採用自包含的 **PySide6 (Qt 6)** 搭配 **Rad Soon Design System**（免 WebView2 Runtime、免系統管理員權限、免網路，並支援深色/淺色切換與多螢幕混合 DPI 自動縮放）。
2. **透過 Wormhole 複製到左邊電腦**：
   - 將整個 `dist\MammoSoon` 資料夾複製到左邊 Workstation（例如 `C:\Tools\MammoSoon`）。
3. **啟動小工具**：
   - 雙擊執行 `MammoSoon.exe`（常駐於右下角系統匣，無需管理員權限，建議加入開機啟動）。
4. **首次 5MP（2-port / 4-port）校準與實機 OCR 驗證**：
   - 右鍵系統匣圖示 → **「設定與 5MP OCR 測試」**（可於此處切換深色/淺色主題及介面縮放倍率）。
   - 點擊 **「延遲 3 秒測試截圖與 OCR」**，立刻把滑鼠停在左邊 PACS 影像上有 `R-CC`/`L-MLO`、尺標、Study Date、病歷號的區域靜待 3 秒，檢查以下項目：
     - 側別（`Rt` / `Lt`）與 5MP 區域備援
     - 尺標數值（`mm`/`cm` 自動換算）
     - **攝影日期（Study Date）**：自動過濾 `DOB` 出生日期並選取最新攝影日期
     - **病歷號候選（PID）**：供右邊多分頁自動比對使用

---

## 三、右邊聯網報告電腦安裝步驟（Microsoft Edge）

1. 在 **Edge** 網址列輸入 `edge://extensions/`。
2. 開啟 **「開發人員模式（Developer mode）」**。
3. 點擊 **「載入解壓縮（Load unpacked）」**，選擇本專案的：
   `c:\Users\test\Desktop\mammo helper\right-pc\chrome-extension`
   （若先前已載入舊版，請按該擴充功能卡片上的 **「重新載入（↻）」** 後重新整理 `mammo.html` 分頁）。
4. 開啟 `http://xray1101.pohai.org.tw/report/mammo.html?...` 後，頁面右下角會顯示 **`🟢 自動監聽寫入中`**。

---

## 四、雙向病歷號核對、多分頁安全機制與攝影日期自動帶入

- **左邊工作站即時病歷號辨識與編輯**：
  - 彈出輸入視窗會在頂部標頭直接顯示目前辨識到的 `PID`，並於下方提供可編輯的 **`病歷號 (PID)`** 欄位（若 OCR 漏抓或須修正，可直接於欄位內輸入或修改後送出）。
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
- **單位自動換算（`mm → cm`）**：SecurView 畫面上的 `xx mm(Act)` 尺標會自動除以 `10` 四捨五入到小數第 1 位（例如 `12 mm → 1.2 cm`、`45.5 mm → 4.6 cm`），與 `mammo.html` 的 `cm` 欄位完全對應。
- **Mass / 非 Mass 自動填入規則**：
  - **Mass**：偵測到 **2 個以上**量測值時，較小值自動填入 `Size`、**較大值自動填入 `Distance from nipple`**；若只有 **1 個**量測值則**不預設大小**，可於尺標膠囊旁一鍵點選 **`大小`** 或 **`距離`**（或按 **`互換`**）。
  - **Calcifications / Asymmetry / Arch. Distortion**：第 1 個未使用的量測值直接自動填入 **`Distance from nipple`**。
- **同畫面多病灶依序套用**：點選 **`加入暫存`** 後，該病灶用過的尺標會標記為「已用」，下一筆病灶會**自動改用尚未輸入的剩餘量測值**（亦可點「重置已用」恢復）。

