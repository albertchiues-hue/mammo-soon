# G3PACS 自動換病歷號 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 從 RIS 待報告 XLS 取一位病人，讓 PACS 自動換過去、核對、讀報告，再換回原本的病人。

**Architecture:** Python 讀 XLS 並找到 MDIClient，把候選病人經由 stdin 交給 `PacsSwitch.exe`。C# 的 session 邏輯從 `PacsTrial` 抽成 `PacsSession`，兩支 exe 共用。

**Tech Stack:** C# 5 + System.Windows.Automation；Python 3.11 + xlrd 2.0.2 + unittest。

**Spec:** `docs/superpowers/specs/2026-12-14-pacs-switch-patient-design.md`

## Global Constraints

- 輸出不得含病歷號、單號或報告內文。
- 定位只能用 `PacsLocate`，不得用座標，也不得用第幾組、第幾欄。
- 病歷號格式 `\A[0-9]{4,16}\z`，而且不能全是 0。檢單號長度至少 5。
- 候選病人經由 stdin 傳遞，不放在 argv。
- `RUN` 必須是大寫，並在 180 秒內輸入。

## Review Focus

- XLS 的病歷號是數字格式（xlrd 讀成 float），例如 `291880.0`，必須轉成 `291880`；如果因此遺失前導零，就跳過該列。
- 名單第一位就是 PACS 目前的病人：改用第二位。
- 新病人只有一筆、也就是待報告那筆檢查：回報 `none_other=true`，流程仍算完成。
- SetValue 後 PACS 沒有更新清單（還停在原病人）：輪詢 8 秒後停止，再嘗試換回。
- 中途失敗：一定要嘗試換回原病人，並明確回報是否換回成功。

---

### Task 1: worklist_xls.candidates

**Files:** Modify `tools/ris-probe/worklist_xls.py`；Test `tools/ris-probe/test_worklist_xls.py`

**Interfaces:** Produces `candidates(sheet, limit=2) -> list[tuple[str, str]]`，內容是依名單順序、病歷號不重複的 (病歷號, 檢單號)。欄位不唯一或找不到時 raise `ValueError("columns")`。

- [ ] Step 1: 測試 `test_candidates_order_and_dedupe`：以 Sheet(["病歷號","檢單號"], ["0291880","A12345"], ["0291880","A12346"], ["0300001","B22222"]) 呼叫 candidates，預期得到 `[("0291880","A12345"),("0300001","B22222")]`。
- [ ] Step 2: 測試 `test_candidates_skip_invalid`：數字格式 291880.0 轉成 "291880"；"abc"、空白，或檢單號短於 5 的列都跳過。
- [ ] Step 3: 測試 `test_candidates_requires_unique_columns`：有兩欄「病歷號」時 raise ValueError。
- [ ] Step 4: 執行測試，預期 FAIL；實作；再執行，預期 PASS。

### Task 2: PacsSession.cs 抽出，PacsTrial 改用

**Files:** Create `tools/ris-probe/PacsSession.cs`；Modify `PacsTrial.cs`、`Build-Trial.ps1`

**Interfaces:** `class PacsSession`（ctor(IntPtr mdiClient)），提供：
- 成員：`Field()`、`static Id(edit)`、`Snapshot(string who, int min, int max)`（回傳 `Dictionary<string,AutomationElement>`）、`Selected(map)`、`Select(acc, who)`、`ReadStable(acc, who)`
- 欄位：`Check()`、`list`、`hwnd`、`changes`

PacsTrial 的行為不變。

- [ ] Step 1: 抽出程式並編譯，預期 0 errors；22 個測試仍然通過。
- [ ] Step 2: 在 PACS 實測 PacsTrial 一次，預期 READY + RUN 全部 True。

### Task 3: PacsSwitch.cs + pacs_switch.py + Build-Switch.ps1

**Files:** Create 這三個檔案；Test `tools/ris-probe/test_pacs_switch.py`

**Interfaces:**
- `pacs_switch.main(argv)`：argv[1] 是 XLS 路徑。讀 candidates，找到唯一的 MDIClient，以 `PacsSwitch.exe <mdi>` 啟動，stdin 先寫入 `CAND <id> <acc>`（最多 2 行），之後把使用者輸入的那一行轉送過去。
- exe 的輸出行固定為 `READY …`、`SWITCH …`、`REPORT …`、`RESTORE …` 和 `STOP …`。

- [ ] Step 1: 測試 `test_switch_never_puts_ids_on_argv`：mock `subprocess.Popen`，確認 args 裡沒有病歷號，而且 stdin 寫入的是 CAND 行。
- [ ] Step 2: 測試 `test_switch_stops_without_unique_area`：找到 0 或 2 個 MDIClient 時印出 STOP，不啟動 exe。
- [ ] Step 3: FAIL → 實作 → PASS；編譯 exe。
- [ ] Step 4: 守門測試 `test_pacs_layout_rules.py` 的 SOURCES 加入 PacsSession.cs 和 PacsSwitch.cs，執行後預期 PASS。

### Task 4: PACS 實測

- [ ] Step 1: 使用者提供 XLS 路徑，PACS 停在原病人並選好一筆有報告的檢查。執行 `py -3.11 -B tools/ris-probe/pacs_switch.py <xls>`，預期 READY；使用者輸入 RUN 後，SWITCH、REPORT、RESTORE 全部成功。
