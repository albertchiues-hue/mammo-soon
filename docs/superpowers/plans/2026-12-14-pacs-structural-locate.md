# G3PACS 結構定位 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 讓 PacsTrial 與 PacsColumns 只靠元件結構定位 G3PACS 的清單、病例號輸入框、欄位與報告區。

**Architecture:** 新增共用的 C# 定位類別 `PacsLocate`，兩支 exe 編譯時一起帶入。Python 只負責找出可見、未最小化的 G3PACS 頂層視窗，再把視窗代碼交給 exe。

**Tech Stack:** C# 5（.NET Framework 4.x 內建 csc）、System.Windows.Automation、Python 3.11 unittest。

**Spec:** `docs/superpowers/specs/2026-12-14-pacs-structural-locate-design.md`

## Global Constraints

- 不得用 BoundingRectangle 或任何座標、位移來判斷是哪個元件。只能用 IsOffscreen 確認可見。
- 不得用第幾欄、第幾組，或代表格子位置的 AutomationId（263–272）。
- 必要欄名：「病例號」、「流水單號」、「檢查日期」。PacsColumns 另外需要「儀器」、「檢查描述」、「檢查名稱」。
- 找不到目標，或有多個無法分辨的候選時，一律停止。不退回其他判斷方式。
- 輸出不得含病歷號、單號或報告內文。

## Review Focus

- 有多組查詢欄都選了「病例號」：採用第一組，之後靠逐列核對病例號來保護。由 Task 3 的實測驗證。
- 作用中的 MDI 子視窗不是查詢畫面（例如看影像的畫面）：找不到清單 → 停止。由 Task 3 實測（切到別的畫面）驗證。
- 欄位在測試途中被拖動換位：每次 Snapshot 都重新比對欄名 → 停止。
- 同一個子視窗裡出現第二個 RICHEDIT（預覽窗格）→ 報告區不唯一 → 停止。
- PACS 視窗被最小化 → Python 找不到頂層視窗 → 顯示固定訊息，不啟動 exe。由 Task 2 的單元測試驗證。

---

### Task 1: PacsLocate.cs，以及 PacsTrial／PacsColumns 改用它

**Files:**
- Create: `tools/ris-probe/PacsLocate.cs`
- Modify: `tools/ris-probe/PacsTrial.cs`（`Field()`、`Snapshot()`、`Document()`、建構子、`Main`）
- Modify: `tools/ris-probe/PacsColumns.cs`（`Columns()`、`Report()`、`Main`）
- Modify: `tools/ris-probe/Build-Trial.ps1`、`tools/ris-probe/Build-Probe.ps1`：csc 加入 `PacsLocate.cs`

**Interfaces:**
- Produces:
  - `static class PacsLocate`
  - `AutomationElement ActiveChild(IntPtr top)`：找出唯一的 `MDIClient` 後代視窗（Win32 `EnumChildWindows`，用類別名稱比對），用 `SendMessageTimeout(WM_MDIGETACTIVE=0x0229)` 取得作用中的子視窗。拿不到就 throw。
  - `AutomationElement List(AutomationElement child, params string[] names)`：在子視窗內找可見的 `SysListView32`，其欄名（`TablePattern` 的欄位標題，Trim 後）包含 `names` 裡的每個名稱。必須剛好一個。
  - `int[] Columns(AutomationElement list, params string[] names)`：依欄名回傳各欄位置。欄名重複或缺少時 throw。
  - `AutomationElement PatientField(AutomationElement list)`：在 RawView 的父容器子元件中，找沒有 Edit 子元件、而且目前選項 `TrimStart('*') == "病例號"` 的 ComboBox。取第一個，它的下一個兄弟元件必須是含可用 Edit 的 ComboBox，回傳那個 Edit。
  - `AutomationElement Report(AutomationElement child)`：子視窗內可見的 `RICHEDIT50W` Document，必須剛好一個。
  - 所有失敗都 throw `InvalidOperationException("LOCATE_<what>")`，訊息只含類別，不含任何內容。
- `PacsTrial.exe <top hwnd>` 與 `PacsColumns.exe <top hwnd> [report]`：參數從清單代碼改為 G3PACS 頂層視窗代碼。PacsColumns 定位失敗時，清單問題回 3，報告區問題回 8。

- [ ] **Step 1:** 寫 `PacsLocate.cs`（照上面的介面）。
- [ ] **Step 2:** PacsTrial 改用 PacsLocate。`Snapshot()` 改用 `Columns(list,"病例號","流水單號","檢查日期")`，並與 Prepare 時記下的位置比對，不同就停止。`LVM_GETITEMCOUNT` 改送到 `list.Current.NativeWindowHandle`。刪掉所有 BoundingRectangle 與 16 欄判斷。
- [ ] **Step 3:** PacsColumns 改用 PacsLocate，刪掉 `!= 16` 與 BoundingRectangle 判斷。
- [ ] **Step 4:** 執行 `.\tools\ris-probe\Build-Trial.ps1`，再用 csc 單獨編譯 PacsColumns（指令同 Build-Probe.ps1 的第一段）。預期 0 errors。
- [ ] **Step 5:** `grep -n "BoundingRectangle\|!= 16\|== 16\|headers\[" tools/ris-probe/*.cs` 應該沒有任何結果。
- [ ] **Step 6:** 等 Task 2 完成後一起 commit。

### Task 2: pacs_probe.py 交出頂層視窗

**Files:**
- Modify: `tools/ris-probe/pacs_probe.py`（`g3_window_classes` 的 `targets`、`inspect_columns` 訊息）
- Modify: `tools/ris-probe/pacs_trial.py`（訊息）
- Test: `tools/ris-probe/test_pacs_probe.py`

**Interfaces:**
- Produces: `g3_window_classes(targets)` 改為把**可見、未最小化的 G3PACS 頂層視窗代碼**加入 `targets`，不再依 16 欄挑清單。回傳值（給 summarize_pacs 用）不變。

- [ ] **Step 1:** 新增測試 `test_column_error_messages_are_structural`：`inspect_columns()` 在 returncode 3 時的訊息包含「找不到作用中的 PACS 查詢清單」，而且所有訊息都不再出現「16 欄」。
- [ ] **Step 2:** 執行 `PYTHONPATH=build/ris-probe/deps py -3.11 -B -m unittest discover -s tools/ris-probe`，預期新測試 FAIL。
- [ ] **Step 3:** 改 `g3_window_classes`：在 `top` callback 裡記下頂層視窗代碼，`targets.extend(tops)`。更新 `inspect_columns` 的「請只開啟…」訊息（保留「請只開啟」字樣）和 returncode 3 的訊息，以及 `pacs_trial.py` 的 STOP 訊息。
- [ ] **Step 4:** 再跑同一個指令，預期全部 PASS。
- [ ] **Step 5:** 更新 README 裡「16 欄」與「第二組病例號」的說明，改寫成結構定位的說法。
- [ ] **Step 6:** Commit Task 1＋2：`git add tools/ris-probe docs/superpowers && git commit`（message：Locate G3PACS controls by structure, not coordinates）。

### Task 3: 在本機 G3PACS 實測

- [ ] **Step 1:** 用同一位測試病人（15 筆）跑 `py -3.11 -B tools/ris-probe/pacs_trial.py`，預期出現 `READY rows=15 …`。使用者輸入 `RUN` 後，四個步驟全部 True。
- [ ] **Step 2:** 請使用者把病例號換到另一組查詢欄，重新查詢後再跑一次，預期仍出現 READY。
- [ ] **Step 3:** 請使用者切到 PACS 的另一個畫面後再跑，預期出現 STOP，PACS 不被操作。
- [ ] **Step 4:** 跑一次 PacsColumns：`build\ris-probe\PacsColumns.exe <top hwnd>`，預期輸出 7 個數字；加上 `report` 預期輸出 2 個旗標。
