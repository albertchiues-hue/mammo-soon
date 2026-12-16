# RIS 匯入預覽 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 助理選 RIS 匯出的 .xls 後，先在本機預覽每張檢單，依名稱關鍵字／醫令代碼預勾，按「確認匯入」後才用已勾選的檢單查 PACS。

**Architecture:** 新增純邏輯模組 `worklist_preview.py`（讀表、驗證、合併、比對規則、排序、統計，不碰 Tk），和 Tk 對話框 `preview_window.py`。`ImportWindow.start` 改成：選檔 → 讀預覽 → 開預覽視窗 → 確認後把已勾選的 `prior_batch.Row` 交給原本的 `patients()`／`batch.start()`／`ready()` 流程。`prior_batch` 只抽出兩個共用小函式，不改原本的行為。

**Tech Stack:** Python 3、tkinter/ttk、xlrd、pytest。

**Spec:** `docs/superpowers/specs/2026-12-16-ris-assistant-handoff-design.md`，「RIS 匯出與匯入預覽」一節（第 1–4 點及驗收段）。後面的操作流程、交接、RIS 暫存不在本計畫內。

## Global Constraints

- 病歷號、檢單號不得出現在 log、命令列或例外訊息裡（沿用 `prior_batch` 的做法：例外只帶固定中文訊息）。
- 預設名稱關鍵字：「乳」、「篩」、「巡迴」、「mammography」。
- 名稱比對：忽略空白規則、全半形及英文大小寫（NFKC + casefold，關鍵字去頭尾空白，空行丟棄）。醫令代碼「採完整相符」（只去頭尾空白）。
- 名稱欄優先順序：「醫囑名稱」；缺少時才用「檢查名稱」、「檢查項目」或 Study Description。「檢查別」只顯示、不參與預選。
- 不自動全選；沒命中的檢單仍可逐筆勾選。
- 每批最多 300 位病人，只算已勾選的檢單。
- 取消預覽：不啟動 PACS、不寫入本機審核資料、不動既有進度。
- 程式碼有改就要升 `VERSION`，並讓 `workstation/__init__.py`、`right-pc/app/__init__.py`、`right-pc/installer/installer.py` 的 `APP_VERSION` 一致（本計畫：1.4.2 → 1.4.3）。commit 版本變更後執行 `powershell -ExecutionPolicy Bypass -File .\Build-Release.ps1`。

## Review Focus

1. **數字格式的病歷號／檢單號**：舊版會默默略過，使用者不知道少了誰。預覽必須列出這些列並標示原因，而且不能勾選。（Task 2 `test_invalid_rows_are_listed_with_reason`）
2. **全形或大小寫混雜的名稱**：例如「ＭＡＭＭＯＧＲＡＰＨＹ」、「Mammography」、關鍵字前後有空白，都要命中。（Task 1 `test_keyword_normalization`）
3. **改規則後重新比對**：不能把助理手動取消的預勾項目又勾回來，也不能取消手動補勾的項目。（Task 3 `test_manual_decisions_survive_rematch_and_views`）
4. **本機規則檔損毀或被手改壞**：退回預設規則並提示，不可讓匯入失敗。（Task 1 `test_bad_rules_file_falls_back`）
5. **PACS 查詢順序**：依 Excel 原列序，不依預覽的分組排序。（Task 3 `test_chosen_rows_keep_excel_order`）

「進度與月統計」視窗的「比對 Excel 名單」由 Task 5 拿掉（2026-12-16 決定）。理由：打字員完成報告後會在 RIS 手動暫存，醫師和打字員都從 RIS 看得到哪些已完成；改成混合清單後，這個比對反而會把非乳攝檢單一直列為「待處理」。系統尚未上線，沒有既有使用者受影響。月統計只讀 NAS 完成紀錄，保留不動。

---

## File Structure

- Create `right-pc/bridge/worklist_preview.py`：規則、讀表、驗證、合併、排序、統計（純邏輯）。
- Create `right-pc/bridge/preview_window.py`：預覽對話框（Tk）。
- Modify `right-pc/bridge/prior_batch.py`：抽出 `read_sheet()`、`study_key_of()`，`worklist()`／`rows_from_sheet()` 改用它們。
- Modify `right-pc/bridge/prior_review_window.py`：`ImportWindow.start` 改走預覽。
- Modify `right-pc/bridge/prior_progress.py`：拿掉「比對 Excel 名單」（Task 5），之後 `prior_batch.worklist()`／`rows_from_sheet()` 沒人用，一併刪除。
- Create `test/test_worklist_preview.py`、Modify `README.md`、`VERSION` 及三個版本常數。

---

### Task 1: 規則與比對

**Files:**
- Create: `right-pc/bridge/worklist_preview.py`
- Test: `test/test_worklist_preview.py`

**Interfaces:**
- Produces:
  - `DEFAULT_KEYWORDS = ("乳", "篩", "巡迴", "mammography")`
  - `@dataclass(frozen=True) class Rules: keywords: tuple[str, ...] = DEFAULT_KEYWORDS; codes: tuple[str, ...] = ()`
  - `parse_lines(text: str) -> tuple[str, ...]`：逐行，去頭尾空白，丟空行，保留順序並去重。
  - `hit(name: str, code: str, rules: Rules, use_name: bool = True, use_code: bool = True) -> str`：回傳命中原因，沒命中回 `""`。名稱命中寫 `名稱含「<規則原文>」`（取第一個命中的關鍵字）；代碼命中寫 `醫令代碼相符`；兩者都中用 `；` 連接。
  - `rules_path() -> Path`：`%LOCALAPPDATA%\MammoSoonRisBridge\worklist-rules.json`
  - `load_rules(path: Path | None = None) -> tuple[Rules, str]`：檔案不存在 → `(Rules(), "")`；格式錯誤 → `(Rules(), "本機篩選規則無法讀取，已改用預設關鍵字。")`。格式：`{"keywords": [str...], "codes": [str...]}`。
  - `save_rules(rules: Rules, path: Path | None = None) -> None`：建立上層資料夾，用 `prior_sync._publish(target, data, replace=True)` 原子寫入（同 `prior_sync.configure`）。

- [ ] **Step 1: Write the failing tests**

```python
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "right-pc"))
from bridge import prior_batch as b
from bridge import worklist_preview as p

def test_keyword_normalization():
    rules = p.Rules(keywords=p.parse_lines("  Mammography \n\n乳\n"))
    assert rules.keywords == ("Mammography", "乳")
    assert p.hit("ＭＡＭＭＯＧＲＡＰＨＹ　(B)", "", rules) == "名稱含「Mammography」"
    assert p.hit("雙側乳房攝影", "", rules) == "名稱含「乳」"
    assert p.hit("下肢血管攝影", "", rules) == ""

def test_codes_are_exact_and_both_reasons_join():
    rules = p.Rules(codes=("33001B",))
    assert p.hit("血管攝影", "33001b", rules) == ""
    assert p.hit("血管攝影", " 33001B ", rules) == "醫令代碼相符"
    assert p.hit("乳房攝影", "33001B", rules) == "名稱含「乳」；醫令代碼相符"
    assert p.hit("乳房攝影", "33001B", rules, use_name=False) == "醫令代碼相符"

def test_rules_round_trip(tmp_path):
    path = tmp_path / "rules.json"
    assert p.load_rules(path) == (p.Rules(), "")
    p.save_rules(p.Rules(("巡迴",), ("A1",)), path)
    assert p.load_rules(path) == (p.Rules(("巡迴",), ("A1",)), "")

def test_bad_rules_file_falls_back(tmp_path):
    path = tmp_path / "rules.json"
    for raw in ("{", '["乳"]', '{"keywords": [1]}'):
        path.write_text(raw, encoding="utf-8")
        rules, notice = p.load_rules(path)
        assert rules == p.Rules() and "預設" in notice
```

- [ ] **Step 2: Run them and confirm they fail**

Run: `python -m pytest test/test_worklist_preview.py -v`
Expected: FAIL（`worklist_preview` 不存在）

- [ ] **Step 3: Implement the Interfaces above**

正規化用 `unicodedata.normalize("NFKC", s).casefold()`。名稱和關鍵字都要正規化，`hit` 的回傳值保留關鍵字原文。

- [ ] **Step 4: Run the tests and confirm they pass**

Run: `python -m pytest test/test_worklist_preview.py -v`
Expected: 4 passed

- [ ] **Step 5: Commit**

```bash
git add right-pc/bridge/worklist_preview.py test/test_worklist_preview.py
git commit -m "Add worklist preview keyword and order-code rules"
```

---

### Task 2: 讀表、驗證、合併

**Files:**
- Modify: `right-pc/bridge/prior_batch.py`（`worklist`、`rows_from_sheet`）
- Modify: `right-pc/bridge/worklist_preview.py`
- Test: `test/test_worklist_preview.py`（`Sheet` 假物件照 `test/test_prior_batch.py:17-27` 複製）

**Interfaces:**
- Consumes: Task 1 的 `Rules`、`hit`；`prior_batch.Row`、`HEADERS`、`_norm`、`_exam_day`、`PATIENT_ID`、`ACCESSION`。
- Produces in `prior_batch`:
  - `read_sheet(path: Path, parse: Callable[[Sheet], T]) -> T`：把 `worklist()` 裡的大小上限、xlrd 開檔、單一工作表檢查搬過來，錯誤訊息不變；`worklist(path)` 改成 `read_sheet(path, rows_from_sheet)`。
  - `study_key_of(cells, keys: list[int]) -> str`：搬出 `rows_from_sheet` 裡 Study Key 那段，行為不變。
- Produces in `worklist_preview`:
  - `@dataclass(frozen=True) class Entry: line: int; row: Row | None; name: str; modality: str; code: str; error: str = ""; conflict: str = ""; hit: str = ""`
    - `line` 是 Excel 顯示的列號（sheet index + 1）。`row is None` 若且唯若 `error` 非空。
    - `key` property：`(row.pid, row.acc)`，無效列用 `("#", str(line))`。
  - `@dataclass(frozen=True) class Preview: entries: tuple[Entry, ...]; name_header: str; use_name: bool; use_code: bool; notices: tuple[str, ...] = ()`
    - `entries` 依 Excel 列序，重複檢單已合併為第一次出現的那列。
  - `preview_sheet(sheet, rules: Rules) -> Preview` = `apply_rules(_parse(sheet), rules)`
  - `apply_rules(preview: Preview, rules: Rules) -> Preview`：重算每筆 `hit`（`error` 或 `conflict` 非空的不算命中）和 `notices`，不重讀檔案。
  - `read_preview(path: Path, rules: Rules) -> Preview` = `prior_batch.read_sheet(path, lambda s: preview_sheet(s, rules))`

規則（測試要涵蓋每一條）：
- 標題列：前 20 列中第一個同時有病歷號、檢單號、檢查日的列；這三欄任一重複 → `ValueError("名單需有唯一的病歷號、檢單號、檢查日欄位。")`（同舊訊息）。
- 名稱欄：「醫囑名稱」剛好一欄就用它；重複 → `use_name=False`；缺少才找 `("檢查名稱", "檢查項目", "Study Description")`，剛好一欄才用。`name_header` 記實際用的欄名，`""` 表示不可用。醫令代碼欄 `("醫令代碼",)`、檢查別欄 `("檢查別", "Modality")`，代碼欄缺少或重複 → `use_code=False`。
- 全部儲存格空白的列直接略過，不列出。
- 無效原因（固定文字，依此順序判斷，第一個成立的就是原因）：
  - `缺少欄位`：列長度不到三個必要欄
  - `病歷號或檢單號不是文字格式（可能遺失前導零）`
  - `病歷號格式不符`：不符 `PATIENT_ID` 或全為 0
  - `檢單號格式不符`
  - `檢查日無法辨識`
- 同 `(病歷號, 檢單號)` 再次出現：
  - 檢查日不同 → 第一筆改成無效，原因 `同一檢單有不同檢查日，請先更正`，之後同 key 的列都略過。
  - 名稱、檢查別或代碼不同 → 第一筆設 `conflict`，例如 `第 3、7 列重複，醫囑名稱不同`（列出所有重複列號和不同的欄位名稱），之後略過。
  - 完全相同 → 直接略過。
- notices（`apply_rules` 產生，依序）：
  - 用了替代欄：`未找到「醫囑名稱」，改用「<欄名>」比對。`
  - 名稱欄不可用：`醫囑名稱欄缺少或重複，名稱關鍵字預選已停用。`
  - 名稱欄可用但沒有關鍵字：`未設定名稱關鍵字，名稱預選已停用。`
  - 有代碼規則但代碼欄不可用：`醫令代碼欄缺少或重複，代碼預選已停用。`
  - 有重複衝突或日期矛盾時，各加一行筆數提示。

- [ ] **Step 1: Write the failing tests**

```python
HEAD = ["列", "檢查日", "病歷號", "檢單號", "醫囑名稱", "檢查別", "醫令代碼"]

def sheet():
    return Sheet(
        HEAD,
        ["", "20261216", "0012345", "MG-000001", "乳房攝影", "MG", "A1"],      # 2
        ["", "20261216", "0012345", "AG-000002", "下肢血管攝影", "XA", "B9"],  # 3 same patient, other order
        ["", "20261216", 12346.0, "MG-000003", "乳房攝影", "MG", "A1"],        # 4 numeric ID
        ["", "", "", "", "", "", ""],                                       # 5 blank: skipped
        ["", "20261216", "0012347", "MG-000004", "巡迴乳攝", "MG", "A1"],      # 6
        ["", "20261216", "0012347", "MG-000004", "巡迴乳攝", "CR", "A1"],      # 7 dup, modality differs
        ["", "20261216", "0012348", "MG-000005", "篩檢", "MG", "A1"],          # 8
        ["", "20261215", "0012348", "MG-000005", "篩檢", "MG", "A1"],          # 9 dup, date differs
        ["", "2026-12-16", "0012349", "MG-000006", "Mammography", "MG", "A1"],  # 10
        ["", "2026-12-16", "0012349", "MG-000006", "Mammography", "MG", "A1"],  # 11 identical dup
    )

def test_entries_merge_and_hits():
    pv = p.preview_sheet(sheet(), p.Rules())
    assert [e.line for e in pv.entries] == [2, 3, 4, 6, 8, 10]
    by = {e.line: e for e in pv.entries}
    assert by[2].hit == "名稱含「乳」" and by[3].hit == ""
    assert by[6].conflict == "第 6、7 列重複，檢查別不同" and by[6].hit == ""
    assert by[8].row is None and by[8].error == "同一檢單有不同檢查日，請先更正"
    assert by[10].row == b.Row("0012349", "MG-000006", "20261216")

def test_invalid_rows_are_listed_with_reason():
    by = {e.line: e for e in p.preview_sheet(sheet(), p.Rules()).entries}
    assert by[4].row is None
    assert by[4].error == "病歷號或檢單號不是文字格式（可能遺失前導零）"

def test_name_column_fallback_and_missing():
    pv = p.preview_sheet(Sheet(["檢查日", "病歷號", "檢單號", "檢查名稱"],
                               ["20261216", "0012345", "MG-000001", "乳房攝影"]), p.Rules())
    assert pv.name_header == "檢查名稱" and pv.entries[0].hit == "名稱含「乳」"
    assert pv.notices == ("未找到「醫囑名稱」，改用「檢查名稱」比對。",)
    pv = p.preview_sheet(Sheet(["檢查日", "病歷號", "檢單號", "醫囑名稱", "醫囑名稱"],
                               ["20261216", "0012345", "MG-000001", "乳", "乳"]), p.Rules())
    assert not pv.use_name and pv.entries[0].hit == ""
    assert "名稱關鍵字預選已停用" in pv.notices[0]

def test_no_rules_and_missing_code_column():
    pv = p.preview_sheet(Sheet(["檢查日", "病歷號", "檢單號", "醫囑名稱"],
                               ["20261216", "0012345", "MG-000001", "乳房攝影"]),
                         p.Rules(keywords=(), codes=("A1",)))
    assert pv.entries[0].hit == ""
    assert pv.notices == ("未設定名稱關鍵字，名稱預選已停用。", "醫令代碼欄缺少或重複，代碼預選已停用。")

def test_study_key_carried_into_rows():
    pv = p.preview_sheet(Sheet(["檢查日", "病歷號", "檢單號", "Study Key"],
                               ["20261215", "00001", "SYN-001", 9876.0],
                               ["20261215", "00001", "SYN-002", "9877"]), p.Rules())
    assert [e.row.study_key for e in pv.entries] == ["9876", "9877"]
```

重構 `prior_batch` 後，`test/test_prior_batch.py` 原有的 worklist 測試不改，必須照樣通過（Step 4 一起跑）。

- [ ] **Step 2: Run them and confirm they fail**

Run: `python -m pytest test/test_worklist_preview.py -v`
Expected: 新測試 FAIL（`preview_sheet` 不存在）

- [ ] **Step 3: Refactor `prior_batch` (`read_sheet`, `study_key_of`) and implement `_parse`, `apply_rules`, `preview_sheet`, `read_preview`**

- [ ] **Step 4: Run both test files**

Run: `python -m pytest test/test_worklist_preview.py test/test_prior_batch.py -v`
Expected: 全部 PASS

- [ ] **Step 5: Commit**

```bash
git add right-pc/bridge/prior_batch.py right-pc/bridge/worklist_preview.py test/test_worklist_preview.py
git commit -m "Read every worklist order into a preview with reasons, merges and rule hits"
```

---

### Task 3: 勾選、排序、檢視、統計

**Files:**
- Modify: `right-pc/bridge/worklist_preview.py`
- Test: `test/test_worklist_preview.py`

**Interfaces:**
- Consumes: Task 2 的 `Preview`、`Entry`、`apply_rules`。
- Produces:
  - `VIEWS = ("全部", "已勾選", "未勾選")`
  - `class Selection:`
    - `__init__(self, preview: Preview)`；屬性 `preview`、`manual: dict[tuple[str, str], bool]`
    - `checked(self, entry: Entry) -> bool`：無效列永遠 False；有手動決定用手動；否則 `bool(entry.hit)`。
    - `toggle(self, entry: Entry) -> None`：無效列不動作；否則把 `manual[key]` 設為 `not checked(entry)`。
    - `rematch(self, rules: Rules) -> None`：`self.preview = apply_rules(self.preview, rules)`，`manual` 保留。
    - `visible(self, view: str) -> list[Entry]`：`display_order` 後依檢視過濾。
    - `counts(self) -> tuple[int, int, int]`：(已勾選檢單數, 已勾選的不同病人數, 未勾選的有效檢單數)
    - `chosen(self) -> list[Row]`：已勾選的 `Row`，依 Excel 列序。
  - `display_order(entries: Iterable[Entry]) -> list[Entry]`：同名稱（以正規化後比較）連續排列；各名稱依第一次出現順序；同名內依 Excel 列序；空白名稱排最後。

- [ ] **Step 1: Write the failing tests**

```python
def entry(line, pid, acc, name, hit=""):
    return p.Entry(line, b.Row(pid, acc, "20261216"), name, "", "", hit=hit)

def test_display_groups_names_without_changing_import_order():
    es = [entry(2, "01001", "A-00001", "乳房攝影", "x"), entry(3, "01002", "A-00002", "血管攝影"),
          entry(4, "01003", "A-00003", ""), entry(5, "01004", "A-00004", "乳房攝影")]
    assert [e.line for e in p.display_order(es)] == [2, 5, 3, 4]

def test_chosen_rows_keep_excel_order():
    sel = p.Selection(p.Preview(tuple([entry(2, "01001", "A-00001", "乳", "x"),
                                       entry(3, "01002", "A-00002", "血管"),
                                       entry(4, "01001", "A-00003", "乳", "x")]), "醫囑名稱", True, True))
    sel.toggle(sel.preview.entries[1])
    assert [r.acc for r in sel.chosen()] == ["A-00001", "A-00002", "A-00003"]
    assert sel.counts() == (3, 2, 0)

def test_manual_decisions_survive_rematch_and_views():
    sel = p.Selection(p.preview_sheet(sheet(), p.Rules()))
    by = {e.line: e for e in sel.preview.entries}
    sel.toggle(by[2])        # uncheck a keyword hit
    sel.toggle(by[3])        # add the vessel order by hand
    sel.toggle(by[4])        # invalid: no effect
    sel.rematch(p.Rules(keywords=("血管",)))
    lines = lambda view: [e.line for e in sel.visible(view)]
    assert 2 not in lines("已勾選") and 3 in lines("已勾選") and 4 in lines("未勾選")
    assert lines("全部") == [e.line for e in p.display_order(sel.preview.entries)]

def test_nothing_checked_without_hits():
    sel = p.Selection(p.preview_sheet(sheet(), p.Rules(keywords=())))
    assert sel.counts()[0] == 0 and sel.chosen() == []
```

- [ ] **Step 2: Run and confirm failure**

Run: `python -m pytest test/test_worklist_preview.py -v`
Expected: 新測試 FAIL

- [ ] **Step 3: Implement `Selection`, `display_order`, `VIEWS`**

- [ ] **Step 4: Run and confirm pass**

Run: `python -m pytest test/test_worklist_preview.py -v`
Expected: 全部 PASS

- [ ] **Step 5: Commit**

```bash
git add right-pc/bridge/worklist_preview.py test/test_worklist_preview.py
git commit -m "Track per-order checks, grouped display order and selection counts"
```

---

### Task 4: 預覽視窗並接上匯入流程

**Files:**
- Create: `right-pc/bridge/preview_window.py`
- Modify: `right-pc/bridge/prior_review_window.py:90-108`（`ImportWindow.start`）
- Modify: `README.md`（舊片同步／匯入名單那段，補預覽、關鍵字設定、規則檔位置）
- Test: `test/test_worklist_preview.py`（Tk 測試，加 `@pytest.mark.skipif(sys.platform != "win32", reason="Windows Tk")`，照 `test/test_prior_workflow.py:104-130` 的 `root.withdraw()` / `root.update()` 寫法）

**Interfaces:**
- Consumes: Task 1–3 全部；`prior_batch.patients`、`prior_batch.start`；`ImportWindow.ready`、`ImportWindow.fail`、`Busy`。
- Produces:
  - `class PreviewWindow` in `preview_window.py`：`__init__(self, master: tk.Misc, preview: Preview, rules: Rules, notice: str, confirm: Callable[[list[Row]], None], cancel: Callable[[], None])`
    - 屬性：`win`（Toplevel）、`selection`、`tree`、`view`（StringVar）、`summary`（StringVar）、`confirm_btn`、`keywords`（tk.Text）、`codes`（tk.Text）。
    - 方法：`toggle(self, iid: str)`（iid = `str(entry.line)`）、`redraw(self)`、`rematch(self)`、`ok(self)`、`close(self)`。
  - 版面：
    - 上方：notices（含 `notice`）。
    - 中間：Treeview，欄位依序為 `勾選`（☑／☐，無效列顯示「—」）、`列號`、`病歷號`、`檢單號`、`檢查日`、`醫囑名稱`（標題用 `preview.name_header` 或「醫囑名稱」）、`檢查別`、`醫令代碼`、`命中／原因`（依序顯示 error、conflict、hit）。點擊或空白鍵切換勾選。
    - 檢視下拉：`VIEWS`。
    - 右側：關鍵字（逐行）和醫令代碼（逐行）兩個 Text，以及「重新比對」按鈕。
    - 底部：`summary` 文字為 `已選 {n} 張檢單、{m} 位病人；未選 {k} 張。`，另有「確認匯入」和「取消」。
  - `rematch()`：`Rules(parse_lines(keywords), parse_lines(codes))` → `save_rules`（OSError 時提示「規則無法儲存，本次仍套用。」）→ `selection.rematch` → `redraw`。
  - `confirm_btn` 在 `counts()[0] == 0` 時 disabled。`ok()` 會關閉視窗並呼叫 `confirm(selection.chosen())`。`close()` 與視窗 X 都會關閉並呼叫 `cancel()`。
  - `ImportWindow.start` 新流程：
    1. 選檔後 `busy.run(lambda: (*load_rules(), read_preview(path, rules)), ...)`。`load_rules` 回傳 `(rules, notice)`，先載入 rules 再讀預覽。
    2. 開 `PreviewWindow`。
    3. `confirm(rows)` 時 `busy.run(prepare)`：`people = batch.patients(rows)`，超過 300 → `ValueError("一次最多查詢 300 位病人，請分批匯出。")`，接著 `batch.start(people, rows)`，完成後進入原本的 `self.ready`。
    4. `cancel()` 呼叫 `self.fail("已取消，PACS 未動作，名單未匯入。")`。

- [ ] **Step 1: Write the failing Tk test**

```python
@pytest.mark.skipif(sys.platform != "win32", reason="Windows Tk")
def test_preview_window_confirm_and_cancel(tmp_path, monkeypatch):
    from bridge import preview_window as ui
    monkeypatch.setattr(p, "rules_path", lambda: tmp_path / "rules.json")
    root = ui.tk.Tk(); root.withdraw()
    got, cancelled = [], []
    try:
        w = ui.PreviewWindow(root, p.preview_sheet(sheet(), p.Rules(keywords=())), p.Rules(keywords=()),
                             "", got.append, lambda: cancelled.append(True))
        root.update()
        assert str(w.confirm_btn.cget("state")) == "disabled"
        w.toggle("3"); w.toggle("4")             # 4 is invalid
        w.view.set("已勾選"); w.redraw()
        assert w.tree.get_children() == ("3",)
        assert w.summary.get() == "已選 1 張檢單、1 位病人；未選 3 張。"   # valid: lines 2, 3, 6, 10
        w.keywords.insert("1.0", "乳\n"); w.rematch()
        assert p.load_rules(tmp_path / "rules.json")[0].keywords == ("乳",)
        w.ok()   # line 2 hits 乳; line 3 kept by hand; line 6 has a conflict; line 10 has no 乳
        assert [r.acc for r in got[0]] == ["MG-000001", "AG-000002"] and not cancelled
        w2 = ui.PreviewWindow(root, p.preview_sheet(sheet(), p.Rules()), p.Rules(), "", got.append,
                              lambda: cancelled.append(True))
        w2.close()
        assert cancelled == [True] and len(got) == 1
    finally:
        root.destroy()
```

- [ ] **Step 2: Run and confirm failure**

Run: `python -m pytest test/test_worklist_preview.py -v -k window`
Expected: FAIL（`preview_window` 不存在）

- [ ] **Step 3: Implement `PreviewWindow` and rewire `ImportWindow.start`; update README**

- [ ] **Step 4: Run the full suite**

Run: `python -m pytest -q`
Expected: 全部 PASS（Windows 上包含 Tk 測試）

- [ ] **Step 5: Manual check with a synthetic XLS**

照 spec 驗收段建一份合成名單（乳攝混血管攝影；同名稱分散多列、同名只勾部分、四個預設關鍵字和大小寫變化、同人跨類別、重複列、缺欄），跑 `python -m bridge.prior_window` 或對應入口，開「匯入名單查舊片…」。確認：預覽正確；取消後沒有啟動 PACS；本機審核資料夾 `%LOCALAPPDATA%\MammoSoonRisBridge\prior-review` 沒有新增檔案。

- [ ] **Step 6: Commit**

```bash
git add right-pc/bridge/preview_window.py right-pc/bridge/prior_review_window.py README.md test/test_worklist_preview.py
git commit -m "Preview RIS worklist orders before the PACS batch and import only checked ones"
```

---

### Task 5: 拿掉「比對 Excel 名單」和舊的名單讀取

**Files:**
- Modify: `right-pc/bridge/prior_progress.py`
- Modify: `right-pc/bridge/prior_batch.py`（刪除 `worklist`、`rows_from_sheet`；保留 `read_sheet`、`study_key_of`、`patients` 等）
- Modify: `test/test_prior_workflow.py:185-189`、`test/test_prior_batch.py`
- Modify: `README.md:90`

**Interfaces:**
- Consumes: Task 2 的 `read_preview`（已取代 `worklist` 在匯入的用途）。
- Produces: `ProgressWindow` 下方固定顯示本機審核名單，不再有 `xls` 屬性、`choose()`、`local()`。

- [ ] **Step 1: 先改測試，描述新行為**
  - `test/test_prior_workflow.py`：刪除 185–189 行（monkeypatch `batch.worklist`、設定 `stats.xls`、比對 Excel 的斷言），改為 `assert not hasattr(stats, "choose")`。
  - `test/test_prior_batch.py`：
    - `test_worklist_rows_and_patients` 改成直接用 `b.Row` 清單測 `b.patients`，期望值不變。
    - `test_optional_study_key` 只留 `stdin_lines` 的斷言，改用 `b.Row(..., study_key=...)` 建資料；Study Key 讀取已由 Task 2 的 `test_study_key_carried_into_rows` 涵蓋。
    - 刪除 `test_worklist_needs_columns`（Task 2 已涵蓋）。
    - 刪除 295–297 行的 `rows_from_sheet` 日期衝突斷言（Task 2 的 `test_entries_merge_and_hits` 第 8 列已涵蓋）。

- [ ] **Step 2: Run and confirm the progress test fails**

Run: `python -m pytest test/test_prior_workflow.py -v`
Expected: FAIL（`stats` 仍有 `choose`）

- [ ] **Step 3: 改程式**
  - `prior_progress.py`：
    - 刪除「比對 Excel 名單…」和「本機名單」兩個按鈕，以及 `choose()`、`local()`、`self.xls`。
    - `reload()` 一律用 `review.load_all()`；`source` 標籤固定為「本機審核名單」。
    - 底部說明改為「未署名代表 NAS 有資料，但沒有打字員完成紀錄。」。
    - 移除用不到的 `filedialog`、`prior_batch` import。
  - `prior_batch.py`：刪除 `worklist`、`rows_from_sheet`，並更新模組說明中提到它們的地方。
  - `README.md:90`：刪除「在醫師端按『比對 Excel 名單』載入同一批匯出檔」那句，改成「下方列出本機審核名單；整體完成進度以 RIS 暫存狀態為準。」，其餘篩選說明保留。

- [ ] **Step 4: Run the full suite**

Run: `python -m pytest -q`
Expected: 全部 PASS；`git grep -n "worklist(\|rows_from_sheet\|比對 Excel"` 在 `right-pc/` 和 `test/` 沒有結果

- [ ] **Step 5: Commit**

```bash
git add right-pc/bridge/prior_progress.py right-pc/bridge/prior_batch.py test/test_prior_workflow.py test/test_prior_batch.py README.md
git commit -m "Drop the Excel comparison from the progress window; RIS temp saves show what is done"
```

---

### Task 6: 版本與發行

**Files:**
- Modify: `VERSION`、`workstation/__init__.py`、`right-pc/app/__init__.py`、`right-pc/installer/installer.py`（`APP_VERSION`）

- [ ] **Step 1: 將四處從 `1.4.2` 改為 `1.4.3`**

- [ ] **Step 2: Run the full suite**

Run: `python -m pytest -q`
Expected: 全部 PASS

- [ ] **Step 3: Commit**

```bash
git add VERSION workstation/__init__.py right-pc/app/__init__.py right-pc/installer/installer.py
git commit -m "Bump version to 1.4.3 for RIS import preview"
```

- [ ] **Step 4: Build release**

Run: `powershell -ExecutionPolicy Bypass -File .\Build-Release.ps1`
Expected: 成功結束，產出 1.4.3 的安裝檔
