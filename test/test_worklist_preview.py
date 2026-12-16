"""Synthetic RIS worklist preview: rules, parsing, selection. No RIS, PACS or real data."""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "right-pc"))
from bridge import prior_batch as b
from bridge import worklist_preview as p


# ------------------------------------------------------------- rules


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
