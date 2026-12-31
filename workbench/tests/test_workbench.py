"""工作台核心逻辑测试：JSON/校验/单元格/规则/离线模板/复核/提示词/LLM 接入。"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from workbench.core import cells as cells_mod
from workbench.core import llm as llm_mod
from workbench.core import offline, prompt_mode, review, rules
from workbench.core.corpus import Corpus
from workbench.core.util import (
    JsonExtractError,
    chinese_upper_amount_to_number,
    extract_json_value,
    normalize_bbox,
    parse_date_like,
    parse_number,
    safe_filename,
)
from workbench.core.validator import (
    infer_schema_from_example,
    schema_required_paths,
    validate_instance,
)
from workbench.plan import compute_parse_deviations

# ---------------------------------------------------------------------------
# 通用工具与校验
# ---------------------------------------------------------------------------


def test_extract_json_value_handles_fences_noise_and_trailing_commas() -> None:
    assert extract_json_value('```json\n{"a": 1,}\n```') == {"a": 1}
    assert extract_json_value('前面有解释 {"a": [1, 2,], "b": "x}y"} 后面还有') == {"a": [1, 2], "b": "x}y"}
    with pytest.raises(JsonExtractError):
        extract_json_value("没有 JSON")
    with pytest.raises(JsonExtractError):
        extract_json_value("")


def test_number_date_and_bbox_parsing() -> None:
    assert parse_number("USD 1,234.50") == 1234.5
    assert parse_number("¥ 0.00") == 0.0
    assert parse_number("(1,200.00)") == -1200.0
    assert parse_number("abc") is None
    assert parse_date_like("2026年3月19日") == (2026, 3, 19)
    assert parse_date_like("2026/3/19") == (2026, 3, 19)
    assert parse_date_like("2026-03-19") == (2026, 3, 19)
    assert parse_date_like("not a date") is None
    assert normalize_bbox({"x0": 0.1, "y0": 0.2, "x1": 0.3, "y1": 0.4}) == [0.1, 0.2, 0.3, 0.4]
    assert normalize_bbox([[10, 20], [50, 20], [50, 60], [10, 60]]) is None  # 像素坐标（量纲非 [0,1]）被拒绝
    assert normalize_bbox([0.1, 0.2, 0.3, 0.4]) == [0.1, 0.2, 0.3, 0.4]
    assert normalize_bbox([0.5, 0.1, 0.4, 0.2]) == [0.4, 0.1, 0.5, 0.2]
    assert normalize_bbox("bad") is None


def test_chinese_upper_amount() -> None:
    assert chinese_upper_amount_to_number("壹拾万零伍佰捌拾元陆角") == 100580.6
    assert chinese_upper_amount_to_number("人民币壹佰零伍万捌仟零贰元陆角整") == 1058002.6
    assert chinese_upper_amount_to_number("贰仟玖佰元整") == 2900.0
    assert chinese_upper_amount_to_number("拾万元整") == 100000.0
    assert chinese_upper_amount_to_number("随便写写") is None
    assert chinese_upper_amount_to_number("") is None


def test_safe_filename_strips_paths_and_reserved_names() -> None:
    assert safe_filename("../../evil.pdf") == "evil.pdf"
    assert safe_filename('a<b>c:"d".pdf') == "a_b_c__d_.pdf"
    assert safe_filename("CON.pdf") == "_CON.pdf"
    assert safe_filename("") == "upload.bin"


def test_lenient_example_schema_validation() -> None:
    example = {"invoice_number": "发票号码", "amount": 0, "line_items": [{"name": "x", "amount": 0}]}
    schema = infer_schema_from_example(example)
    # 示例推断的 schema 允许 null 与数字字符串（OCR/离线模板常见），顶层示例键必填
    assert validate_instance({"invoice_number": "A1", "amount": "105,802.60", "line_items": [{"foo": 1}]}, schema) == []
    missing = validate_instance({"invoice_number": "A1"}, schema)
    assert {e["path"] for e in missing} >= {"amount", "line_items"}
    assert schema_required_paths(schema) == ["invoice_number", "amount", "line_items"]


def test_explicit_schema_is_strict() -> None:
    schema = {
        "type": "object",
        "properties": {"total": {"type": "number", "minimum": 0}, "date": {"type": "string", "pattern": r"^\d{4}-\d{2}-\d{2}$"}},
        "required": ["total"],
        "additionalProperties": False,
    }
    assert validate_instance({"total": 12.5, "date": "2026-03-19"}, schema) == []
    errors = validate_instance({"total": "12.5", "date": "2026/3/19", "extra": 1}, schema)
    messages = [e["message"] for e in errors]
    assert any("类型应为" in m for m in messages)
    assert any("不匹配模式" in m for m in messages)
    assert any("不允许的额外字段" in m for m in messages)


# ---------------------------------------------------------------------------
# 单元格与表格
# ---------------------------------------------------------------------------


def test_parse_html_table_respects_spans() -> None:
    html = '<table><tr><td colspan="2">A</td><td rowspan="2">B</td></tr><tr><td>C</td><td>D</td></tr></table>'
    grid = cells_mod.parse_html_table(html)
    assert (grid["rows"], grid["cols"]) == (2, 3)
    by_pos = {(c["row"], c["col"]): c for c in grid["cells"]}
    assert by_pos[(0, 0)]["text"] == "A" and by_pos[(0, 0)]["col_span"] == 2
    assert by_pos[(0, 2)]["text"] == "B" and by_pos[(0, 2)]["row_span"] == 2
    assert by_pos[(1, 0)]["text"] == "C" and by_pos[(1, 1)]["text"] == "D"
    assert (1, 2) not in by_pos


def test_plain_text_table_grid() -> None:
    grid = cells_mod._grid_from_plain_text("A    B    C\n1    2    3\n")
    assert (grid["rows"], grid["cols"]) == (2, 3)
    assert [c["text"] for c in grid["cells"]] == ["A", "B", "C", "1", "2", "3"]


def test_normalize_cell_record_aliases_and_confidence() -> None:
    raw = {"page": 2, "table": "4", "r": 1, "c": 0, "rowspan": 1, "colspan": 2, "box": {"x0": 0.1, "y0": 0.2, "x1": 0.3, "y1": 0.4}, "content": " 甲 ", "score": 87}
    rec = cells_mod.normalize_cell_record(raw, origin="sidecar")
    assert rec is not None
    assert (rec["page_idx"], rec["table_index"], rec["row"], rec["col"], rec["col_span"]) == (2, 4, 1, 0, 2)
    assert rec["text"] == "甲" and rec["bbox"] == [0.1, 0.2, 0.3, 0.4]
    assert rec["confidence"] == pytest.approx(0.87)
    assert cells_mod.normalize_cell_record({"page": 0, "row": 0, "col": 0}) is None  # 缺 bbox


def test_extract_cells_from_nested_payload() -> None:
    payload = {
        "pages": [
            {"page_idx": 0, "tables": [{"table_index": 3, "cells": [{"row": 0, "col": 1, "bbox": [0.1, 0.1, 0.2, 0.2], "text": "x"}]}]},
            {"page_idx": 1, "cells": [{"row": 2, "col": 0, "bbox": [0.1, 0.1, 0.2, 0.2], "html": "<eq>y</eq>"}]},
        ]
    }
    found, skipped = cells_mod.extract_cells_from_payload(payload, origin="sidecar:x.json")
    assert skipped == 0 and len(found) == 2
    assert (found[0]["page_idx"], found[0]["table_index"], found[0]["row"], found[0]["col"]) == (0, 3, 0, 1)
    assert found[1]["text"] == "$y$"


def test_load_cells_prefers_extension_then_sidecar(tmp_path: Path) -> None:
    output = tmp_path / "output"
    output.mkdir()
    middle = {"pages": [{"page_idx": 0, "blocks": []}], "extensions": {"mineru_table_cells": [{"page_idx": 0, "table_index": 1, "row": 0, "col": 0, "bbox": [0.1, 0.1, 0.2, 0.2], "text": "ext"}]}}
    payload = cells_mod.load_cells(tmp_path, middle)
    assert payload["source"] == "middle_json" and payload["cells"][0]["text"] == "ext"
    # 没有扩展时读取附加 *table_cells*.json
    sidecar = {"cells": [{"page_idx": 0, "table_index": 2, "row": 1, "col": 1, "bbox": [0.3, 0.3, 0.4, 0.4], "text": "side"}]}
    (output / "vlm_table_cells.json").write_text(json.dumps(sidecar), encoding="utf-8")
    payload2 = cells_mod.load_cells(tmp_path, {"pages": [], "extensions": {}})
    assert payload2["source"] == "sidecar"
    assert payload2["source_files"] == ["output/vlm_table_cells.json"]
    assert payload2["cells"][0]["text"] == "side"
    # 损坏的附加文件只给告警不崩
    (output / "broken_table_cells.json").write_text("{bad", encoding="utf-8")
    payload3 = cells_mod.load_cells(tmp_path, {"pages": [], "extensions": {}})
    assert payload3["source"] == "sidecar" and any("解析失败" in w for w in payload3["warnings"])


def test_interpolate_grid_bbox() -> None:
    bb = cells_mod.interpolate_grid_bbox([0.0, 0.0, 1.0, 1.0], 2, 4, 1, 2, 1, 1)
    assert bb == [0.5, 0.5, 0.75, 1.0]


# ---------------------------------------------------------------------------
# 规则
# ---------------------------------------------------------------------------


def test_invoice_rules_pass_fail_and_skipped() -> None:
    config = rules.load_rules_config()
    data = {"发票号码": "CTUS26030003", "开票日期": "2026/3/19", "金额": "24,358.225", "税额": "0.00", "价税合计": "24,358.225", "大写": "贰万肆仟叁佰伍拾捌元贰角贰分"}
    result = rules.evaluate_rules(data, config, "invoice")
    status = {r["rule_id"]: r["status"] for r in result["results"]}
    assert status["pattern:invoice_number"] == "pass"
    assert status["date:invoice_date"] == "pass"
    assert status["amount_plus_tax_equals_total"] == "pass"
    assert status["uppercase_equals_total"] == "pass"
    assert status["line_items_sum_equals_amount"] == "skipped"

    bad = {"invoice_number": "!!", "invoice_date": "去年", "amount": 100, "tax": 13, "total": 120}
    result_bad = rules.evaluate_rules(bad, config, "invoice")
    status_bad = {r["rule_id"]: r["status"] for r in result_bad["results"]}
    assert status_bad["pattern:invoice_number"] == "fail"
    assert status_bad["date:invoice_date"] == "fail"
    assert status_bad["amount_plus_tax_equals_total"] == "fail"


def test_sum_field_equals_and_container_pattern() -> None:
    config = rules.load_rules_config()
    data = {
        "line_items": [{"amount": "10.00"}, {"金额": "5.50"}],
        "amount": 15.5,
        "container_number": "CICU8733994",
    }
    res = rules.evaluate_rules(data, config, "invoice")
    status = {r["rule_id"]: r["status"] for r in res["results"]}
    assert status["line_items_sum_equals_amount"] == "pass"
    wb = rules.evaluate_rules({"container_number": "CICU8733994"}, config, "waybill")
    assert {r["rule_id"]: r["status"] for r in wb["results"]}["container:container_number"] == "pass"
    wb_bad = rules.evaluate_rules({"container_number": "12345"}, config, "waybill")
    assert {r["rule_id"]: r["status"] for r in wb_bad["results"]}["container:container_number"] == "fail"


def test_select_profile_and_rule_config_validation() -> None:
    config = rules.load_rules_config()
    assert rules.select_profile(config, "价税合计 税额 发票", "auto") == "invoice"
    assert rules.select_profile(config, "运单号 箱号 накладная", "auto") == "waybill"
    assert rules.select_profile(config, "普通说明文本", "auto") == "generic"
    assert rules.select_profile(config, "价税", "waybill") == "waybill"
    assert rules.validate_rules_config(config) == []
    assert rules.validate_rules_config({"profiles": {"x": {"relations": [{"id": "r", "type": "unknown"}]}}})
    override = rules.load_rules_config({"thresholds": {"min_independent_sources_for_green": 2}})
    assert override["thresholds"]["min_independent_sources_for_green"] == 2
    assert override["thresholds"]["cell_agree_similarity"] == 0.8


# ---------------------------------------------------------------------------
# 语料接地、离线模板、复核
# ---------------------------------------------------------------------------


def make_corpus(
    *,
    task_id: str = "t1",
    tier: str = "standard",
    parse_mode: str = "ocr",
    cells: list[dict[str, Any]] | None = None,
    tables: list[dict[str, Any]] | None = None,
    markdown: str = "",
    blocks: list[dict[str, Any]] | None = None,
    text_layer: dict[int, str] | None = None,
) -> Corpus:
    cells = cells or []
    tables = tables or []
    middle = {
        "pages": [{"page_idx": 0, "blocks": blocks or []}],
        "extensions": {"mineru": {"tier": tier, "parse_mode": parse_mode}},
    }
    payload = {"cells": cells, "tables": tables, "source": "middle_json" if cells else None, "stats": {"cell_count": len(cells)}}
    return Corpus(
        task_id=task_id,
        tier=tier,
        parse_mode=parse_mode,
        file_suffix="pdf",
        cells_payload=payload,
        middle_json=middle,
        markdown=markdown,
        text_layer_pages=text_layer or {},
    )


def sample_cells() -> list[dict[str, Any]]:
    return [
        {"id": "p0-t1-r0c0", "page_idx": 0, "table_index": 1, "row": 0, "col": 0, "row_span": 1, "col_span": 1, "bbox": [0.1, 0.1, 0.3, 0.15], "source_bbox": [0.1, 0.1, 0.3, 0.15], "text": "发票号", "html": "发票号"},
        {"id": "p0-t1-r0c1", "page_idx": 0, "table_index": 1, "row": 0, "col": 1, "row_span": 1, "col_span": 1, "bbox": [0.3, 0.1, 0.5, 0.15], "source_bbox": [0.3, 0.1, 0.5, 0.15], "text": "2026/3/19", "html": "2026/3/19"},
        {"id": "p0-t1-r1c0", "page_idx": 0, "table_index": 1, "row": 1, "col": 0, "row_span": 1, "col_span": 1, "bbox": [0.1, 0.2, 0.3, 0.25], "source_bbox": [0.1, 0.2, 0.3, 0.25], "text": "CTUS26030003", "html": "CTUS26030003"},
        {"id": "p0-t1-r1c1", "page_idx": 0, "table_index": 1, "row": 1, "col": 1, "row_span": 1, "col_span": 1, "bbox": [0.3, 0.2, 0.5, 0.25], "source_bbox": [0.3, 0.2, 0.5, 0.25], "text": "105,802.60", "html": "105,802.60"},
    ]


def sample_table() -> dict[str, Any]:
    html = '<table><tr><td>发票号</td><td>2026/3/19</td></tr><tr><td>CTUS26030003</td><td>105,802.60</td></tr></table>'
    grid = cells_mod.parse_html_table(html)
    return {
        "page_idx": 0, "table_index": 1, "bbox": [0.1, 0.1, 0.5, 0.25], "html": html, "format": "html",
        "rows": 2, "cols": 2,
        "cells": sample_cells(),
        "html_cells": grid["cells"], "html_rows": 2, "html_cols": 2,
        "has_cells": True, "cell_ids": [c["id"] for c in sample_cells()], "source": "middle_json",
    }


def test_corpus_grounding_cell_and_text_layer() -> None:
    corpus = make_corpus(cells=sample_cells(), tables=[sample_table()], text_layer={0: "Invoice No CTUS26030003 Total 105802.60"})
    g = corpus.ground_value("CTUS26030003")
    assert g["grounded"] and g["cell_matches"][0]["cell_id"] == "p0-t1-r1c0"
    g_num = corpus.ground_value(105802.6)
    assert g_num["grounded"] and any(m["origin"] == "cell" for m in g_num["matches"])
    g_date = corpus.ground_value("2026/3/19")
    assert g_date["grounded"] and g_date["kind"] == "date"
    assert corpus.ground_value("不存在的内容XYZ")["grounded"] is False
    # OCR 模式下文本层是独立来源；文本型解析不是
    assert corpus.pdf_text_layer_independent is True
    txt_corpus = make_corpus(parse_mode="txt", cells=sample_cells(), tables=[sample_table()], text_layer={0: "CTUS26030003"})
    assert txt_corpus.pdf_text_layer_independent is False


def _labeled_cells() -> list[dict[str, Any]]:
    headers = [("发票号", "CTUS26030003"), ("开票日期", "2026/3/19"), ("价税合计", "105,802.60")]
    out: list[dict[str, Any]] = []
    for col, (label, value) in enumerate(headers):
        x0, x1 = 0.1 + col * 0.2, 0.1 + col * 0.2 + 0.18
        out.append({"id": f"p0-t1-r0c{col}", "page_idx": 0, "table_index": 1, "row": 0, "col": col, "row_span": 1, "col_span": 1, "bbox": [x0, 0.1, x1, 0.15], "source_bbox": [x0, 0.1, x1, 0.15], "text": label, "html": label})
        out.append({"id": f"p0-t1-r1c{col}", "page_idx": 0, "table_index": 1, "row": 1, "col": col, "row_span": 1, "col_span": 1, "bbox": [x0, 0.2, x1, 0.25], "source_bbox": [x0, 0.2, x1, 0.25], "text": value, "html": value})
    return out


def _labeled_table(cells: list[dict[str, Any]]) -> dict[str, Any]:
    html = "<table><tr><td>发票号</td><td>开票日期</td><td>价税合计</td></tr><tr><td>CTUS26030003</td><td>2026/3/19</td><td>105,802.60</td></tr></table>"
    grid = cells_mod.parse_html_table(html)
    return {"page_idx": 0, "table_index": 1, "bbox": [0.1, 0.1, 0.7, 0.25], "html": html, "format": "html", "rows": 2, "cols": 3, "cells": cells, "html_cells": grid["cells"], "html_rows": 2, "html_cols": 3, "has_cells": True, "cell_ids": [c["id"] for c in cells], "source": "middle_json"}


def test_offline_template_build_and_evaluate() -> None:
    cells = _labeled_cells()
    corpus = make_corpus(cells=cells, tables=[_labeled_table(cells)], markdown="发票号 CTUS26030003")
    config = rules.load_rules_config()
    example = {"invoice_number": "发票号码", "invoice_date": "开票日期", "total": 0, "line_items": [{"name": "", "amount": 0}]}
    template, notes = offline.build_offline_template(example, config, "invoice")
    assert template["invoice_number"].startswith("{{label:") and "table_rows" in template["line_items"]
    assert isinstance(notes, list)
    result = offline.evaluate_template(template, corpus, config, "invoice")
    assert result["data"]["invoice_number"] == "CTUS26030003"
    assert result["data"]["invoice_date"] == "2026/3/19"
    assert result["data"]["total"] == "105,802.60"
    assert isinstance(result["data"]["line_items"], list) and result["data"]["line_items"][0]["发票号"] == "CTUS26030003"
    ev = {e["path"]: e for e in result["evidence"]}
    assert ev["invoice_number"]["cell_id"] == "p0-t1-r1c0"
    # 手工模板：regex / field / none / 未解析
    manual = {"num": "{{regex:CTUS[0-9]+}}", "unused": "{{label:不存在的标签}}", "explicit": "{{none}}", "alias": "{{field:invoice_number}}"}
    res2 = offline.evaluate_template(manual, corpus, config, "invoice")
    assert res2["data"]["num"] == "CTUS26030003" and res2["data"]["explicit"] is None
    assert res2["data"]["alias"] == "CTUS26030003"
    assert any("不存在的标签" in u for u in res2["unresolved"])
    # 空白/噪声邻居不被当作值
    bad_cells = [
        {"id": "p0-t9-r0c0", "page_idx": 0, "table_index": 9, "row": 0, "col": 0, "row_span": 1, "col_span": 1, "bbox": [0.1, 0.1, 0.2, 0.2], "text": "发票号", "html": "发票号"},
        {"id": "p0-t9-r0c1", "page_idx": 0, "table_index": 9, "row": 0, "col": 1, "row_span": 1, "col_span": 1, "bbox": [0.2, 0.1, 0.3, 0.2], "text": "CONTAINER NO:", "html": "CONTAINER NO:"},
        {"id": "p0-t9-r1c0", "page_idx": 0, "table_index": 9, "row": 1, "col": 0, "row_span": 1, "col_span": 1, "bbox": [0.1, 0.2, 0.2, 0.3], "text": "AB123456", "html": "AB123456"},
    ]
    payload = {"cells": bad_cells, "tables": [], "source": "middle_json", "stats": {}}
    c2 = Corpus(task_id="t2", tier="basic", parse_mode="ocr", file_suffix="pdf", cells_payload=payload, middle_json={"pages": []}, markdown="")
    r3 = offline.evaluate_template({"invoice_number": "{{field:invoice_number}}"}, c2, config, "invoice")
    assert r3["data"]["invoice_number"] == "AB123456"  # 下方单元格，而不是右侧的标签单元格


def _field_by_path(fields: list[dict[str, Any]], path: str) -> dict[str, Any]:
    return next(f for f in fields if f["path"] == path)


def test_assess_fields_green_yellow_red_and_human_override() -> None:
    config = rules.load_rules_config()
    thresholds = config["thresholds"]
    primary = make_corpus(task_id="std", tier="standard", cells=[], tables=[sample_table()], markdown="发票号 CTUS26030003 2026/3/19 价税合计 105,802.60", text_layer={})
    ref = make_corpus(task_id="bas", tier="basic", cells=sample_cells(), tables=[sample_table()])
    data = {"invoice_number": "CTUS26030003", "invoice_date": "bad-date", "total": "105,802.60", "buyer": None}
    rule_eval = rules.evaluate_rules(data, config, "invoice")
    fields = review.assess_fields(
        data, corpus=primary, ref_corpus=ref, rule_eval=rule_eval, config=config, rules_profile="invoice",
        human_fields={}, schema=None, run=None, thresholds=thresholds,
    )
    assert _field_by_path(fields, "invoice_number")["status"] == "green"
    assert _field_by_path(fields, "invoice_number")["basis"] == "corroborated"
    assert _field_by_path(fields, "invoice_date")["status"] == "red"
    assert _field_by_path(fields, "invoice_date")["basis"] == "rule_failed"
    assert _field_by_path(fields, "buyer")["status"] == "red"
    assert _field_by_path(fields, "buyer")["basis"] == "missing"
    # 无参考任务 → 只有单一来源，不得标绿
    solo = review.assess_fields(
        data, corpus=primary, ref_corpus=None, rule_eval=rule_eval, config=config, rules_profile="invoice",
        human_fields={}, schema=None, run=None, thresholds=thresholds,
    )
    assert _field_by_path(solo, "invoice_number")["status"] == "yellow"
    assert _field_by_path(solo, "invoice_number")["basis"] == "single_source"
    # 人工确认/修改/标记覆盖自动判定
    human = {
        "invoice_number": {"action": "confirmed", "reviewer": "张复核", "at": "2026-12-31T00:00:00+08:00"},
        "total": {"action": "modified", "value": 105802.6, "reviewer": "张复核", "original_value": "105,802.60"},
        "buyer": {"action": "flagged", "reviewer": "张复核"},
    }
    reviewed = review.assess_fields(
        data, corpus=primary, ref_corpus=ref, rule_eval=rule_eval, config=config, rules_profile="invoice",
        human_fields=human, schema=None, run=None, thresholds=thresholds,
    )
    assert _field_by_path(reviewed, "invoice_number")["basis"] == "human_confirmed"
    assert _field_by_path(reviewed, "total")["basis"] == "human_modified"
    assert _field_by_path(reviewed, "total")["display_value"] == 105802.6
    assert _field_by_path(reviewed, "buyer")["basis"] == "human_flagged"
    merged, applied, warnings = review.apply_human_to_data(data, human)
    assert merged["total"] == 105802.6 and applied == ["total"] and warnings == []


def test_assess_fields_cross_extraction_conflict_and_null_handling() -> None:
    config = rules.load_rules_config()
    thresholds = config["thresholds"]
    primary = make_corpus(task_id="std", tier="standard", tables=[sample_table()], markdown="CTUS26030003 105,802.60")
    ref = make_corpus(task_id="bas", tier="basic", cells=sample_cells(), tables=[sample_table()])
    data = {"invoice_number": "CTUS26030003", "total": "105,802.60", "buyer": None}
    rule_eval = rules.evaluate_rules(data, config, "invoice")
    ref_map = {"invoice_number": "CTUS26030003", "total": "24,358.225", "buyer": None}
    fields = review.assess_fields(
        data, corpus=primary, ref_corpus=ref, rule_eval=rule_eval, config=config, rules_profile="invoice",
        human_fields={}, schema=None, run=None, thresholds=thresholds, ref_structured_map=ref_map,
    )
    total = _field_by_path(fields, "total")
    assert total["status"] == "red" and total["basis"] == "conflict"
    buyer = _field_by_path(fields, "buyer")
    assert buyer["basis"] == "missing"  # 两边都为空不算冲突
    assert buyer["evidence"]["cross_extraction"]["both_empty"] is True
    # 一侧为空不构成冲突：参考有值、主任务空
    ref_map2 = {"invoice_number": "OTHER123", "total": None, "buyer": "某买方"}
    fields2 = review.assess_fields(
        data, corpus=primary, ref_corpus=ref, rule_eval=rule_eval, config=config, rules_profile="invoice",
        human_fields={}, schema=None, run=None, thresholds=thresholds, ref_structured_map=ref_map2,
    )
    assert _field_by_path(fields2, "buyer")["evidence"]["cross_extraction"]["partial"] is True
    assert _field_by_path(fields2, "invoice_number")["status"] == "red"  # 两个非空值不一致 → 冲突


def test_assess_fields_llm_quote_and_uncertain_are_weak_signals() -> None:
    config = rules.load_rules_config()
    thresholds = config["thresholds"]
    primary = make_corpus(task_id="std", tier="standard", tables=[sample_table()], markdown="发票号 CTUS26030003 2026/3/19 价税合计 105,802.60")
    data = {"invoice_number": "CTUS26030003", "invoice_date": "2026/3/19"}
    rule_eval = rules.evaluate_rules(data, config, "invoice")
    run = {
        "mode": "llm",
        "model": "mock",
        "evidence": [{"path": "invoice_number", "quote": "CTUS26030003"}, {"path": "invoice_date", "quote": "不存在的引用"}],
        "uncertain": ["invoice_date"],
    }
    fields = review.assess_fields(
        data, corpus=primary, ref_corpus=None, rule_eval=rule_eval, config=config, rules_profile="invoice",
        human_fields={}, schema=None, run=run, thresholds=thresholds,
    )
    inv = _field_by_path(fields, "invoice_number")
    # 引用已核验但只有单一来源 → 仍为待复核（模型引用不算独立来源）
    assert inv["status"] == "yellow"
    assert inv["evidence"]["llm_evidence"][0]["verified"] is True
    date_f = _field_by_path(fields, "invoice_date")
    assert date_f["basis"] == "llm_quote_unverified"
    assert date_f["evidence"]["llm_uncertain"] is True


def test_assess_cells_agree_conflict_empty_and_human() -> None:
    thresholds = rules.load_rules_config()["thresholds"]
    basic_cells = sample_cells()
    basic_cells.append({"id": "p0-t1-r2c0", "page_idx": 0, "table_index": 1, "row": 2, "col": 0, "row_span": 1, "col_span": 1, "bbox": [0.1, 0.3, 0.3, 0.35], "source_bbox": [0.1, 0.3, 0.3, 0.35], "text": "错误文本ABC", "html": "错误文本ABC"})
    basic_cells.append({"id": "p0-t1-r2c1", "page_idx": 0, "table_index": 1, "row": 2, "col": 1, "row_span": 1, "col_span": 1, "bbox": [0.3, 0.3, 0.5, 0.35], "source_bbox": [0.3, 0.3, 0.5, 0.35], "text": "", "html": ""})
    owner_table = sample_table()
    owner_table["cells"] = basic_cells
    owner_table["html_cells"] = owner_table["html_cells"] + [
        {"row": 2, "col": 0, "row_span": 1, "col_span": 1, "text": "错误文本ABC", "html": "错误文本ABC"},
        {"row": 2, "col": 1, "row_span": 1, "col_span": 1, "text": "", "html": ""},
    ]
    owner_table["rows"], owner_table["cols"], owner_table["html_rows"], owner_table["html_cols"] = 3, 2, 3, 2
    owner = make_corpus(task_id="bas", tier="basic", cells=basic_cells, tables=[owner_table])
    ref_table = {"page_idx": 0, "table_index": 1, "bbox": [0.1, 0.1, 0.5, 0.35], "has_cells": False, "cells": [], "html_cells": [
        {"row": 0, "col": 0, "row_span": 1, "col_span": 1, "text": "发票号", "html": "发票号"},
        {"row": 0, "col": 1, "row_span": 1, "col_span": 1, "text": "2026/3/19", "html": "2026/3/19"},
        {"row": 1, "col": 0, "row_span": 1, "col_span": 1, "text": "CTUS26030003", "html": "CTUS26030003"},
        {"row": 1, "col": 1, "row_span": 1, "col_span": 1, "text": "105,802.60", "html": "105,802.60"},
        {"row": 2, "col": 0, "row_span": 1, "col_span": 1, "text": "完全不同的识别结果", "html": "完全不同的识别结果"},
    ], "rows": 3, "cols": 2, "html_rows": 3, "html_cols": 2}
    ref = make_corpus(task_id="std", tier="standard", cells=[], tables=[ref_table])
    human_cells = {"bas:p0-t1-r2c1": {"action": "modified", "value": "人工订正", "reviewer": "张复核"}}
    result = review.assess_cells(owner=owner, other=ref, role="primary", human_cells=human_cells, thresholds=thresholds)
    by_id = {c["cell_id"]: c for c in result}
    assert by_id["p0-t1-r1c0"]["status"] == "green" and by_id["p0-t1-r1c0"]["basis"] == "corroborated"
    assert by_id["p0-t1-r2c0"]["status"] == "red" and by_id["p0-t1-r2c0"]["basis"] == "cross_conflict"
    assert by_id["p0-t1-r2c1"]["status"] == "green" and by_id["p0-t1-r2c1"]["basis"] == "human_modified"
    # 没有参考任务：全部只能待复核
    solo = review.assess_cells(owner=owner, other=None, role="primary", human_cells={}, thresholds=thresholds)
    assert {c["status"] for c in solo if not c["empty"]} == {"yellow"}
    # 同档位复跑不算独立来源
    same_tier = make_corpus(task_id="bas2", tier="basic", cells=sample_cells(), tables=[sample_table()])
    same = review.assess_cells(owner=owner, other=same_tier, role="primary", human_cells={}, thresholds=thresholds)
    assert {c["status"] for c in same if c["text"] == "CTUS26030003"} == {"yellow"}


def test_compare_tables_aligned_mismatch_and_corpora() -> None:
    thresholds = rules.load_rules_config()["thresholds"]
    table_a = sample_table()
    table_b = sample_table()
    table_b["cells"] = [dict(c) for c in table_a["cells"]]
    report = review.compare_tables(table_a, table_b, agree_sim=0.8)
    assert report["alignment"] == "grid_aligned"
    assert report["stats"]["agree"] == 4 and report["stats"]["conflict"] == 0
    # 网格不一致 → 文本包含对比
    html2 = '<table><tr><td>发票号</td><td>日期</td><td>备注</td></tr><tr><td>CTUS26030003</td><td>2026/3/19</td><td></td></tr></table>'
    grid2 = cells_mod.parse_html_table(html2)
    table_c = {"page_idx": 0, "table_index": 1, "bbox": [0.1, 0.1, 0.5, 0.25], "has_cells": False, "cells": [], "html": html2, "html_cells": grid2["cells"], "rows": 0, "cols": 0, "html_rows": 2, "html_cols": 3}
    report2 = review.compare_tables(table_a, table_c, agree_sim=0.8)
    assert report2["alignment"] == "grid_mismatch"
    assert report2["stats"]["agree"] >= 2
    primary = make_corpus(task_id="std", tier="standard", tables=[table_c])
    ref = make_corpus(task_id="bas", tier="basic", cells=sample_cells(), tables=[table_a])
    diff = review.compare_corpora(primary, ref, thresholds)
    assert diff["summary"]["tables_paired"] == 1 and diff["summary"]["grids_mismatched"] == 1
    assert diff["pages"][0]["tables"][0]["alignment"] == "grid_mismatch"


# ---------------------------------------------------------------------------
# 提示词模式
# ---------------------------------------------------------------------------


def test_build_context_budget_and_sections() -> None:
    table = sample_table()
    corpus = make_corpus(cells=sample_cells(), tables=[table], markdown="长文本 " * 2000)
    ctx = prompt_mode.build_context({"filename": "a.pdf", "tier": "basic"}, corpus, {"max_chars": 1500})
    assert ctx["budget_chars"] == 1500
    assert ctx["total_chars"] <= 1600
    kinds = [s["kind"] for s in ctx["sections"]]
    assert "table_cells" in kinds and "markdown" in kinds
    md_section = next(s for s in ctx["sections"] if s["kind"] == "markdown")
    assert md_section["truncated"] is True
    assert "CTUS26030003" in ctx["text"]
    # 关闭 markdown 后不包含该节
    ctx2 = prompt_mode.build_context({"filename": "a.pdf"}, corpus, {"max_chars": 12000, "include_markdown": False})
    assert not any(s["kind"] == "markdown" for s in ctx2["sections"])


def test_detect_envelope_and_plain_json() -> None:
    data, ev, unc = prompt_mode.detect_envelope({"data": {"a": 1}, "evidence": [{"path": "a", "quote": "q"}], "uncertain": ["b"]})
    assert data == {"a": 1} and ev[0]["path"] == "a" and unc == ["b"]
    data2, ev2, unc2 = prompt_mode.detect_envelope({"a": 1})
    assert data2 == {"a": 1} and ev2 == [] and unc2 == []
    data3, _, _ = prompt_mode.detect_envelope({"data": {"b": 2}})
    assert data3 == {"b": 2}


def test_run_offline_prompt_record() -> None:
    corpus = make_corpus(cells=sample_cells(), tables=[sample_table()], markdown="CTUS26030003")
    example = {"invoice_number": "发票号码", "invoice_date": "开票日期", "total": 0}
    record = prompt_mode.run_offline_prompt(task_meta={"id": "t1", "filename": "a.pdf"}, corpus=corpus, prompt="提取发票信息", example=example, profile="auto")
    assert record["mode"] == "offline" and record["ok"] is True
    assert record["data"]["invoice_number"] == "CTUS26030003"
    assert record["evidence_checks"] and all(c["verified"] for c in record["evidence_checks"])
    assert record["plan"]["mode"] == "offline" and record["steps"]
    assert record["validation"]["ok"] is True


def test_save_run_record_writes_structured_and_history(tmp_path: Path) -> None:
    record = {"run_id": "run-20261231-000000-abcd", "created_at": "2026-12-31T00:00:00+08:00", "mode": "offline", "ok": True, "data": {"a": 1}, "prompt": "p", "target": {}, "llm": None}
    prompt_mode.save_run_record(tmp_path, record)
    assert json.loads((tmp_path / "structured.json").read_text(encoding="utf-8")) == {"a": 1}
    runs = prompt_mode.list_runs(tmp_path)
    assert runs and runs[0]["run_id"] == record["run_id"] and runs[0]["is_current"] is True
    assert prompt_mode.load_latest_run(tmp_path)["data"] == {"a": 1}


# ---------------------------------------------------------------------------
# LLM 接入（mock OpenAI 兼容服务）
# ---------------------------------------------------------------------------


class _MockLLM(BaseHTTPRequestHandler):
    calls: dict[str, int] = {}
    reject_json_mode: bool = False

    def log_message(self, *args: Any) -> None:  # noqa: D401
        pass

    def _send(self, status: int, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:  # noqa: N802
        self._send(200, {"data": [{"id": "mock-basic"}, {"id": "mock-auth"}]})

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length) or b"{}")
        model = body.get("model")
        _MockLLM.calls[model] = _MockLLM.calls.get(model, 0) + 1
        count = _MockLLM.calls[model]
        if model == "mock-auth":
            self._send(401, {"error": {"message": "invalid api key sk-secret-should-not-leak"}})
            return
        if _MockLLM.reject_json_mode and "response_format" in body:
            self._send(400, {"error": {"message": "response_format not supported"}})
            return
        if model == "mock-basic" and count == 1:
            content = "not json at all"
        elif model == "mock-basic-canary":
            content = json.dumps({"data": {"a": 1}, "evidence": [], "uncertain": []})
        else:
            content = json.dumps({"data": {"invoice_number": "CTUS26030003"}, "evidence": [{"path": "invoice_number", "quote": "CTUS26030003"}], "uncertain": []}, ensure_ascii=False)
        self._send(200, {"model": model, "choices": [{"message": {"content": content}}], "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}})


@pytest.fixture()
def mock_llm():
    _MockLLM.calls = {}
    _MockLLM.reject_json_mode = False
    server = ThreadingHTTPServer(("127.0.0.1", 0), _MockLLM)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    port = server.server_address[1]
    try:
        yield f"http://127.0.0.1:{port}/v1"
    finally:
        server.shutdown()
        server.server_close()


def test_llm_config_env_resolution_and_key_not_exposed(monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = llm_mod.resolve_llm_config(None, env={"OPENAI_BASE_URL": "https://api.example.com/v1?token=secret", "OPENAI_API_KEY": "sk-abcdef123456", "OPENAI_MODEL": "m1"})
    assert cfg["base_url"] == "https://api.example.com/v1" and cfg["api_key"] == "sk-abcdef123456" and cfg["source"] == "env:openai"
    public = llm_mod.public_llm_info(cfg)
    assert public["api_key_set"] is True and "sk-abcdef123456" not in json.dumps(public)
    assert llm_mod.chat_url("http://127.0.0.1:11434") == "http://127.0.0.1:11434/v1/chat/completions"
    assert llm_mod.chat_url("https://api.openai.com/v1") == "https://api.openai.com/v1/chat/completions"
    assert llm_mod.models_url("http://127.0.0.1:11434/v1/") == "http://127.0.0.1:11434/v1/models"


def test_llm_retry_parse_validate_and_secret_scrub(mock_llm: str) -> None:
    corpus = make_corpus(cells=sample_cells(), tables=[sample_table()], markdown="CTUS26030003")
    example = {"invoice_number": "发票号码"}
    record = prompt_mode.run_llm_extract(
        task_meta={"id": "t1", "filename": "a.pdf"}, corpus=corpus, prompt="提取发票号",
        example=example, llm_override={"base_url": mock_llm, "model": "mock-basic", "api_key": "sk-very-secret-key"}, max_attempts=2,
    )
    assert record["ok"] is True
    assert len(record["attempts"]) == 2  # 第一次非法 JSON → 带错误重试第二次成功
    assert record["data"]["invoice_number"] == "CTUS26030003"
    assert record["evidence_checks"][0]["verified"] is True
    assert "sk-very-secret-key" not in json.dumps(record, ensure_ascii=False)  # 密钥不落记录
    # 认证失败：明确错误且不回显密钥
    auth = prompt_mode.run_llm_extract(
        task_meta={"id": "t1", "filename": "a.pdf"}, corpus=corpus, prompt="提取", example=example,
        llm_override={"base_url": mock_llm, "model": "mock-auth", "api_key": "sk-very-secret-key"}, max_attempts=2,
    )
    assert auth["ok"] is False and auth["error"]["code"] == "llm_auth"
    assert "sk-very-secret-key" not in json.dumps(auth, ensure_ascii=False)
    # 服务不支持 response_format → 去掉后重试一次
    _MockLLM.reject_json_mode = True
    record2 = prompt_mode.run_llm_extract(
        task_meta={"id": "t1", "filename": "a.pdf"}, corpus=corpus, prompt="提取", example=example,
        llm_override={"base_url": mock_llm, "model": "mock-other"}, max_attempts=1,
    )
    assert record2["ok"] is True and record2["attempts"][0]["json_mode"] is False
    assert any("response_format" in d for d in record2["plan"]["deviations"])


def test_llm_not_configured_and_unreachable_fail_fast() -> None:
    corpus = make_corpus(cells=sample_cells(), tables=[sample_table()], markdown="")
    rec = prompt_mode.run_llm_extract(task_meta={"id": "t1", "filename": "a.pdf"}, corpus=corpus, prompt="p", example={"a": 1}, llm_override={"base_url": "", "model": ""})
    assert rec["ok"] is False and rec["error"]["code"] == "llm_not_configured"
    rec2 = prompt_mode.run_llm_extract(
        task_meta={"id": "t1", "filename": "a.pdf"}, corpus=corpus, prompt="p", example={"a": 1},
        llm_override={"base_url": "http://127.0.0.1:9/v1", "model": "x", "timeout_s": 5}, max_attempts=1,
    )
    assert rec2["ok"] is False and rec2["error"]["code"] in ("llm_unreachable", "llm_timeout")


def test_probe_llm_reports_local_candidates(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_MODEL", raising=False)
    monkeypatch.delenv("WORKBENCH_LLM_BASE_URL", raising=False)
    status = llm_mod.probe_llm()
    assert status["available"] is False
    assert any(p["name"] == "Ollama" for p in status["providers"])
    assert status["hints"]


# ---------------------------------------------------------------------------
# 执行方案偏差、页码与 API 冒烟
# ---------------------------------------------------------------------------


def test_compute_parse_deviations() -> None:
    plan = {"tier": "standard", "expected_parse_mode": "ocr"}
    actual = {"tier_actual": "standard", "parse_mode": "ocr"}
    assert compute_parse_deviations(plan, actual, {"source": None, "stats": {"table_count": 1}}) != []
    dev = compute_parse_deviations(plan, actual, {"source": "sidecar", "stats": {"table_count": 1}})
    assert any("附加" in d for d in dev)
    assert compute_parse_deviations({"tier": "basic", "expected_parse_mode": "txt"}, {"tier_actual": "basic", "parse_mode": "ocr"}, {"source": "middle_json", "stats": {"table_count": 1}})
    mismatch = compute_parse_deviations({"tier": "basic", "expected_parse_mode": "txt"}, {"tier_actual": "flash", "parse_mode": "ocr"}, {"source": "middle_json", "stats": {"table_count": 0}})
    assert any("实际档位" in d for d in mismatch) and any("parse_mode" in d for d in mismatch)


def test_normalize_page_range_rejects_out_of_range() -> None:
    from workbench.tasks import ApiError, normalize_page_range

    assert normalize_page_range("", pdf_page_count=3) == ""
    assert normalize_page_range("all", pdf_page_count=3) == "all"
    assert normalize_page_range("1-3,1", pdf_page_count=3) == "1-3"  # 共享页范围算法会去重合并
    with pytest.raises(ApiError) as exc:
        normalize_page_range("1-99", pdf_page_count=3)
    assert exc.value.code == "invalid_page_range"
    with pytest.raises(ApiError):
        normalize_page_range("r4", pdf_page_count=3)
    with pytest.raises(ApiError):
        normalize_page_range("0", pdf_page_count=3)


def test_api_smoke(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient

    from workbench.server import create_app

    app = create_app(data_dir=tmp_path / "data", repo_root=Path(__file__).resolve().parents[2])
    client = TestClient(app)
    health = client.get("/api/health").json()
    assert health["ok"] is True and health["data_dir"].endswith("data")
    assert client.get("/api/tasks").json()["tasks"] == []
    logic = client.get("/api/plan/logic").json()
    assert {"parse", "prompt", "review"} <= set(logic)
    default_rules = client.get("/api/rules/default").json()
    assert "thresholds" in default_rules["config"]
    # 不支持的类型与空文件
    bad = client.post("/api/tasks", files={"file": ("x.txt", b"hello", "text/plain")}, data={"tier": "basic", "auto_start": "false"})
    assert bad.status_code == 400 and bad.json()["error"]["code"] == "unsupported_file_type"
    empty = client.post("/api/tasks", files={"file": ("x.pdf", b"", "application/pdf")}, data={"tier": "basic", "auto_start": "false"})
    assert empty.status_code == 400 and empty.json()["error"]["code"] == "empty_file"
    bad_tier = client.post("/api/tasks", files={"file": ("x.pdf", b"%PDF-1.4", "application/pdf")}, data={"tier": "ultra", "auto_start": "false"})
    assert bad_tier.status_code == 400 and bad_tier.json()["error"]["code"] == "invalid_tier"
    assert client.get("/api/tasks/not-a-task").status_code == 400
    assert client.get("/api/tasks/20261231-000000-abcdef").status_code == 404
    assert client.get("/api/llm/status").status_code == 200
    tpl = client.post("/api/offline/template", json={"example_text": json.dumps({"invoice_number": "发票号码", "total": 0})}).json()
    assert "invoice_number" in tpl["template"] and "label:" in tpl["template"]["invoice_number"]
    # 首页与静态文件
    index = client.get("/")
    assert index.status_code == 200 and "MinerU 表格复核工作台" in index.text
    assert client.get("/static/app.js").status_code == 200

def test_sidecar_signals_and_unlocalized_cells(tmp_path: Path) -> None:
    """VLM 附加文件（mineru.table_cells）：signals 只作弱证据透传，无 bbox 的 localized=false 记录跳过并说明。"""
    raw = {
        "type": "table_cell", "page_idx": 0, "table_index": 9, "row": 0, "col": 0, "row_span": 1, "col_span": 1,
        "bbox": [0.1326, 0.5186, 0.3081, 0.5472], "text": "Marks & Numbers", "html": "Marks &amp; Numbers",
        "localized": True, "bbox_source": "fitted_grid", "text_anchored": True, "cell_source": "vlm_html",
        "signals": {"text_source": "vlm_table_html", "vlm_block_score": None, "ocr_match_count": 1, "ocr_match_mean_score": 0.9872},
    }
    rec = cells_mod.normalize_cell_record(raw, origin="sidecar:table_cells.json")
    assert rec is not None
    assert rec["signals"]["ocr_match_mean_score"] == 0.9872 and rec["bbox_source"] == "fitted_grid" and rec["text_anchored"] is True
    assert rec["confidence"] is None  # OCR 锚点分不是单元格文本置信度，不当作 confidence
    out_dir = tmp_path / "output"
    out_dir.mkdir()
    payload = {
        "schema": "mineru.table_cells", "version": 1,
        "cells": [
            raw,
            {**raw, "row": 0, "col": 1, "bbox": None, "localized": False, "bbox_source": "unavailable", "text": "无定位", "signals": {}},
        ],
    }
    (out_dir / "table_cells.json").write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    loaded = cells_mod.load_cells(tmp_path, {"pages": [], "extensions": {}})
    assert loaded["source"] == "sidecar" and loaded["source_files"] == ["output/table_cells.json"]
    assert len(loaded["cells"]) == 1 and loaded["stats"]["skipped"] == 1
    assert any("缺少可用 bbox" in w for w in loaded["warnings"])
    # 单元格复核把 signals 作为弱证据透传，不影响绿/黄/红判定
    thresholds = rules.load_rules_config()["thresholds"]
    table = {"page_idx": 0, "table_index": 9, "bbox": [0.1, 0.5, 0.5, 0.6], "has_cells": True, "rows": 1, "cols": 1, "cells": loaded["cells"], "html_cells": [], "html_rows": 1, "html_cols": 1}
    table["html_cells"] = [{"row": 0, "col": 0, "row_span": 1, "col_span": 1, "text": "Marks & Numbers", "html": "Marks & Numbers"}]
    owner = make_corpus(task_id="std", tier="standard", cells=loaded["cells"], tables=[table])
    solo = review.assess_cells(owner=owner, other=None, role="primary", human_cells={}, thresholds=thresholds)
    assert solo[0]["status"] == "yellow"  # 有模型信号也不能单独标绿
    sig = solo[0]["evidence"]["model_signal"]
    assert sig["available"] is True and sig["confidence"] is None and "弱证据" in sig["note"] and "0.9872" in sig["note"]

# ---------------------------------------------------------------------------
# 非表格内容块（document_blocks）
# ---------------------------------------------------------------------------


def _sample_middle_with_blocks() -> dict[str, Any]:
    """合成含 header/text/doc_title/list/image(seal)/table(caption/footnote)/page_number 与旋转页的 Middle JSON。"""
    return {
        "schema": "docvortex.middle",
        "schema_version": "2.1",
        "metadata": {"file_suffix": "pdf", "producer": {"name": "mineru", "version": "4.5.8"}},
        "extensions": {
            "mineru": {"tier": "standard", "parse_mode": "ocr"},
            "mineru_source_transforms": {"1": [[0.0, 1.0, 0.0], [-1.0, 0.0, 1.0], [0.0, 0.0, 1.0]]},
        },
        "pages": [
            {
                "page_idx": 0,
                "blocks": [
                    {"type": "header", "index": 0, "bbox": [0.7, 0.06, 0.92, 0.1], "content": [{"type": "text", "content": "ACME Ltd"}]},
                    {"type": "text", "index": 1, "bbox": [0.1, 0.15, 0.5, 0.2], "content": [{"type": "text", "content": "Invoice No. 4200027963"}, {"type": "inline_equation", "content": "x^2"}]},
                    {"type": "doc_title", "index": 2, "bbox": [0.1, 0.12, 0.4, 0.14], "level": 1, "content": [{"type": "text", "content": "Proforma Invoice"}]},
                    {"type": "list", "index": 3, "bbox": [0.1, 0.5, 0.6, 0.6], "content": [{"type": "list", "content": [{"type": "text", "content": "item A"}, {"type": "text", "content": "item B"}]}]},
                    {"type": "image", "index": 4, "sub_type": "seal", "bbox": [0.6, 0.7, 0.8, 0.85], "content": [{"type": "image_body", "index": 4, "bbox": [0.6, 0.7, 0.8, 0.85], "image_path": "images/page_0_image_4.webp", "content": "SEAL OCR"}]},
                    {
                        "type": "table", "index": 5, "bbox": [0.1, 0.6, 0.9, 0.9],
                        "content": [
                            {"type": "table_caption", "index": 6, "bbox": [0.1, 0.58, 0.4, 0.6], "content": [{"type": "text", "content": "Table 1 caption"}]},
                            {"type": "table_body", "index": 5, "bbox": [0.1, 0.6, 0.9, 0.88], "content": "<table><tr><td>A</td></tr></table>"},
                            {"type": "table_footnote", "index": 7, "bbox": [0.1, 0.88, 0.5, 0.9], "content": [{"type": "text", "content": "Source: ACME"}]},
                        ],
                    },
                    {"type": "page_number", "index": 8, "bbox": [0.8, 0.92, 0.92, 0.94], "content": [{"type": "text", "content": "Page 1/2"}]},
                ],
            },
            {
                "page_idx": 1,
                "blocks": [
                    {"type": "text", "index": 0, "bbox": [0.1, 0.2, 0.3, 0.4], "content": [{"type": "text", "content": "Rotated page text"}]},
                    {"type": "text", "index": 1, "content": [{"type": "text", "content": "No bbox text"}]},
                ],
            },
        ],
    }


def test_extract_document_blocks_types_text_and_transform(tmp_path: Path) -> None:
    from workbench.core import blocks as blocks_mod

    payload = blocks_mod.build_document_blocks_payload("tid", _sample_middle_with_blocks())
    by_id = {b["block_id"]: b for b in payload["blocks"]}
    assert set(by_id) == {"p0-b0", "p0-b1", "p0-b2", "p0-b3", "p0-b4", "p0-b6", "p0-b7", "p0-b8", "p1-b0", "p1-b1"}
    # 文本/公式/列表
    assert by_id["p0-b1"]["type"] == "text" and by_id["p0-b1"]["text"] == "Invoice No. 4200027963 $x^2$"
    assert by_id["p0-b2"]["type"] == "doc_title" and by_id["p0-b2"]["level"] == 1 and by_id["p0-b2"]["type_label"] == "文档标题"
    assert by_id["p0-b3"]["text"] == "- item A\n- item B"
    # 图像/印章块
    assert by_id["p0-b4"]["type"] == "image" and by_id["p0-b4"]["sub_type"] == "seal" and by_id["p0-b4"]["type_label"] == "印章"
    assert by_id["p0-b4"]["text"] == "SEAL OCR" and by_id["p0-b4"]["image_path"] == "images/page_0_image_4.webp"
    # 表格的 caption/footnote 提升为独立块，table_body 不进入非表格块
    assert by_id["p0-b6"]["type"] == "table_caption" and by_id["p0-b6"]["parent_table_index"] == 5
    assert by_id["p0-b7"]["type"] == "table_footnote" and by_id["p0-b7"]["text"] == "Source: ACME"
    assert by_id["p0-b6"]["origin"] == "table_child"
    assert not any(b["type"] == "table" or b["type"] == "table_body" for b in payload["blocks"])
    # 旋转页的 source_bbox 逆变换投影，无 bbox 块保留 has_bbox=False
    assert by_id["p1-b0"]["bbox"] == [0.1, 0.2, 0.3, 0.4]
    assert by_id["p1-b0"]["source_bbox"] == [0.2, 0.7, 0.4, 0.9]
    assert by_id["p1-b1"]["has_bbox"] is False and by_id["p1-b1"]["source_bbox"] is None
    stats = payload["stats"]
    assert stats["block_count"] == 10 and stats["without_bbox"] == 1
    assert stats["by_type"]["seal"] == 1 and stats["by_type"]["table_caption"] == 1 and stats["table_child_blocks"] == 2
    assert stats["image_blocks"] == 1
    # 写出附加产出（不改 middle_json）
    written = blocks_mod.write_document_blocks(tmp_path, "tid", _sample_middle_with_blocks())
    out_file = tmp_path / "output" / "document_blocks.json"
    assert out_file.is_file()
    loaded = json.loads(out_file.read_text(encoding="utf-8"))
    assert loaded["schema"] == "workbench.document_blocks" and loaded["task_id"] == "tid"
    assert len(loaded["blocks"]) == len(written["blocks"]) == 10
    assert blocks_mod.load_or_build_document_blocks(tmp_path, "tid", None)["blocks"] == loaded["blocks"]


def _blocks_payload_for_corpus() -> dict[str, Any]:
    from workbench.core import blocks as blocks_mod

    return blocks_mod.build_document_blocks_payload("t1", _sample_middle_with_blocks())


def test_corpus_blocks_grounding_and_offline_block_expressions() -> None:
    payload = _blocks_payload_for_corpus()
    cells = sample_cells()
    corpus = Corpus(
        task_id="t1", tier="standard", parse_mode="ocr", file_suffix="pdf",
        cells_payload={"cells": cells, "tables": [sample_table()], "source": "middle_json", "stats": {}},
        middle_json=_sample_middle_with_blocks(), markdown="", blocks_payload=payload,
    )
    block_units = [u for u in corpus.units if u.origin == "block"]
    assert {u.block_id for u in block_units} >= {"p0-b0", "p0-b1", "p0-b2", "p0-b3", "p0-b4", "p0-b6", "p0-b7"}
    g = corpus.ground_value("Invoice No. 4200027963")
    assert g["grounded"] and g["block_matches"] and g["block_matches"][0]["block_id"] == "p0-b1"
    assert g["block_matches"][0]["block_type"] == "text" and g["block_matches"][0]["layout_bbox"] == [0.1, 0.15, 0.5, 0.2]
    g2 = corpus.ground_value("SEAL OCR")
    assert g2["block_matches"][0]["block_id"] == "p0-b4"

    config = rules.load_rules_config()
    template = {
        "invoice_number": r"{{regex:Invoice No\. (\d+)|group:1|source:block|types:text,doc_title}}",
        "header": "{{label:ACME|source:block|value:(Ltd)|group:1}}",
        "caption": "{{block:p0-b6}}",
        "footnote_excerpt": r"{{block:p0-b7|value:(ACME)$}}",
        "cell_only": r"{{regex:CTUS\d+|group:0|source:cell}}",
        "unresolved_block": "{{block:p9-b9}}",
        "wrong_type": r"{{regex:ACME|source:block|types:doc_title}}",
    }
    res = offline.evaluate_template(template, corpus, config, "generic")
    assert res["data"]["invoice_number"] == "4200027963"
    assert res["data"]["header"] == "Ltd"
    assert res["data"]["caption"] == "Table 1 caption"
    assert res["data"]["footnote_excerpt"] == "ACME"
    assert res["data"]["cell_only"] == "CTUS26030003"
    assert res["data"]["unresolved_block"] is None and res["data"]["wrong_type"] is None
    assert any("p9-b9" in u for u in res["unresolved"]) and any("types=doc_title" in u for u in res["unresolved"])
    ev = {e["path"]: e for e in res["evidence"]}
    assert ev["invoice_number"]["block_id"] == "p0-b1" and ev["invoice_number"]["block_type"] == "text"
    assert ev["invoice_number"]["bbox"] == [0.1, 0.15, 0.5, 0.2] and ev["invoice_number"]["origin"] == "block"
    assert ev["caption"]["block_id"] == "p0-b6" and ev["caption"]["block_type"] == "table_caption"
    assert ev["header"]["block_id"] == "p0-b0"
    assert ev["cell_only"]["origin"] == "cell" and ev["cell_only"]["cell_id"] == "p0-t1-r1c0"

    # 缺省（不限定 source）时内容块也在检索语料中；label 标签可命中内容块
    res2 = offline.evaluate_template({"title": "{{label:Proforma|source:block|max:40}}", "seal": "{{label:SEAL|source:block|value:(OCR)}}", "seal_plain": "{{label:SEAL|source:block|max:20}}"}, corpus, config, "generic")
    assert res2["data"]["title"] == "Invoice"  # doc_title 是 "Proforma Invoice"，后面文本只取到空格分隔
    assert res2["data"]["seal"] == "OCR"  # 显式 value 正则命中，允许全大写短值
    assert res2["data"]["seal_plain"] is None  # 无正则时全大写短文本被当作标签噪声拒绝


def test_assess_blocks_human_and_compare_blocks() -> None:
    thresholds = rules.load_rules_config()["thresholds"]
    # 构造主任务（standard）与参考任务（basic）内容块：一致 / 冲突 / 仅主 / 缺失 / 空图像 / 无 bbox
    def blk(block_id, page_idx, btype, text, bbox, sub_type=None):
        return {"block_id": block_id, "page_idx": page_idx, "type": btype, "sub_type": sub_type, "type_label": "", "bbox": bbox, "source_bbox": bbox, "text": text, "has_bbox": bbox is not None, "image_path": ""}

    owner_blocks = [
        blk("p0-b0", 0, "header", "ACME Ltd", [0.7, 0.06, 0.92, 0.1]),
        blk("p0-b1", 0, "text", "Invoice No. 4200027963", [0.1, 0.15, 0.5, 0.2]),
        blk("p0-b2", 0, "text", "完全不同的主任务文本 ABCXYZ", [0.1, 0.3, 0.6, 0.4]),
        blk("p0-b3", 0, "text", "Only primary text here", [0.1, 0.5, 0.4, 0.55]),
        blk("p0-b4", 0, "image", "", [0.6, 0.7, 0.8, 0.85], "seal"),
        blk("p0-b5", 0, "text", "No bbox block", None),
        blk("p0-b6", 0, "doc_title", "Ref empty title", [0.1, 0.6, 0.4, 0.65]),
    ]
    ref_blocks = [
        blk("p0-b0", 0, "header", "ACME Ltd", [0.7, 0.06, 0.92, 0.1]),
        blk("p0-b1", 0, "text", "Invoice No. 4200027963", [0.1, 0.15, 0.5, 0.2]),
        blk("p0-b2", 0, "text", "reference different text totally", [0.1, 0.3, 0.6, 0.4]),
        blk("p0-b4", 0, "image", "", [0.6, 0.7, 0.8, 0.85], "seal"),
        blk("p0-b6", 0, "doc_title", "", [0.1, 0.6, 0.4, 0.65]),
        blk("p0-b7", 0, "text", "Only reference text", [0.1, 0.8, 0.4, 0.85]),
    ]
    owner = make_corpus(task_id="std", tier="standard", blocks=[])
    owner.blocks_payload = {"blocks": owner_blocks}
    ref = make_corpus(task_id="bas", tier="basic", blocks=[])
    ref.blocks_payload = {"blocks": ref_blocks}
    human = {
        "std:p0-b3": {"action": "modified", "value": "人工订正文本", "reviewer": "张复核"},
    }
    result = review.assess_blocks(owner=owner, other=ref, role="primary", human_blocks=human, thresholds=thresholds)
    by_id = {b["block_id"]: b for b in result}
    assert by_id["p0-b0"]["status"] == "green" and by_id["p0-b0"]["basis"] == "corroborated"
    assert by_id["p0-b1"]["status"] == "green"
    assert by_id["p0-b2"]["status"] == "red" and by_id["p0-b2"]["basis"] == "cross_conflict"
    assert by_id["p0-b3"]["status"] == "green" and by_id["p0-b3"]["basis"] == "human_modified"
    assert by_id["p0-b3"]["display_text"] == "人工订正文本"
    assert by_id["p0-b4"]["status"] == "neutral" and by_id["p0-b4"]["basis"] == "image"
    assert by_id["p0-b5"]["status"] == "yellow" and by_id["p0-b5"]["basis"] == "no_bbox" and by_id["p0-b5"]["has_bbox"] is False
    # 主任务空、参考有文本（此处主 p0-b6 有文本、参考空）→ single_source；参考空不导致绿
    assert by_id["p0-b6"]["status"] == "yellow"
    # 无参考任务：全部非空块只能黄/红或人工确认
    solo = review.assess_blocks(owner=owner, other=None, role="primary", human_blocks={}, thresholds=thresholds)
    solo_by = {b["block_id"]: b for b in solo}
    assert solo_by["p0-b0"]["status"] == "yellow" and solo_by["p0-b0"]["basis"] == "single_source"
    assert solo_by["p0-b2"]["status"] == "yellow"
    # 同档位复跑不算独立来源
    same = make_corpus(task_id="std2", tier="standard", blocks=[])
    same.blocks_payload = {"blocks": ref_blocks}
    same_res = review.assess_blocks(owner=owner, other=same, role="primary", human_blocks={}, thresholds=thresholds)
    assert {b["status"] for b in same_res if b["block_id"] == "p0-b0"} == {"yellow"}

    # 跨来源对比：一致/冲突/仅主/仅参考/文本缺失
    diff = review.compare_blocks(owner, ref, thresholds)
    st = diff["stats"]
    assert st["paired"] >= 5 and st["agree"] >= 2 and st["conflict"] >= 1 and st["only_primary"] >= 1 and st["only_reference"] >= 1
    statuses = {it["status"] for it in diff["items"]}
    assert {"conflict", "only_primary", "only_reference"} <= statuses
    conflict_item = next(it for it in diff["items"] if it["status"] == "conflict")
    assert conflict_item["primary"]["block_id"] == "p0-b2" and conflict_item["similarity"] is not None and conflict_item["iou"] is not None


def test_assess_fields_block_provenance_and_structured_final(tmp_path: Path) -> None:
    config = rules.load_rules_config()
    thresholds = config["thresholds"]
    blocks_payload = _blocks_payload_for_corpus()
    primary = Corpus(
        task_id="std", tier="standard", parse_mode="ocr", file_suffix="pdf",
        cells_payload={"cells": [], "tables": [], "source": None, "stats": {}},
        middle_json=_sample_middle_with_blocks(), markdown="", blocks_payload=blocks_payload,
    )
    ref_blocks = json.loads(json.dumps(blocks_payload))
    ref = Corpus(
        task_id="bas", tier="basic", parse_mode="ocr", file_suffix="pdf",
        cells_payload={"cells": [], "tables": [], "source": None, "stats": {}},
        middle_json=_sample_middle_with_blocks(), markdown="", blocks_payload=ref_blocks,
    )
    data = {"invoice_number": "4200027963", "header": "ACME Ltd"}
    rule_eval = rules.evaluate_rules(data, config, "generic")
    fields = review.assess_fields(
        data, corpus=primary, ref_corpus=ref, rule_eval=rule_eval, config=config, rules_profile="generic",
        human_fields={}, schema=None, run=None, thresholds=thresholds,
    )
    inv = next(f for f in fields if f["path"] == "invoice_number")
    assert inv["status"] == "green" and inv["basis"] == "corroborated"
    assert any("内容块 p0-b1" in r["text"] for r in inv["reasons"])
    assert any(loc.get("block_id") == "p0-b1" and loc.get("origin") == "block" for loc in inv["locations"])
    header = next(f for f in fields if f["path"] == "header")
    assert any(loc.get("block_id") == "p0-b0" for loc in header["locations"])

    # structured_final.json：data + sources（保留 block_id / bbox）+ human
    out = tmp_path / "output"
    out.mkdir()
    middle = _sample_middle_with_blocks()
    # 让 p0-b1 的文本同时包含可被 grounding 的完整值
    (out / "middle_json.json").write_text(json.dumps(middle, ensure_ascii=False), encoding="utf-8")
    task_dir = tmp_path
    task_meta = {"id": "std", "filename": "a.pdf", "file_suffix": "pdf", "source_path": str(tmp_path / "missing.pdf"), "page_range": "", "tier": "standard", "ocr_mode": "auto"}
    human_state = {
        "reviewer": "张复核", "updated_at": "2026-12-31T00:00:00+08:00",
        "fields": {"header": {"action": "modified", "value": "ACME Co., Ltd.", "original_value": "ACME Ltd", "reviewer": "张复核"}, "invoice_number": {"action": "confirmed", "reviewer": "张复核"}},
        "cells": {}, "blocks": {"std:p0-b0": {"action": "confirmed", "reviewer": "张复核"}},
    }
    data2 = {"invoice_number": "4200027963", "header": "ACME Ltd"}
    document = review.build_structured_final_document(task_id="std", task_dir=task_dir, task_meta=task_meta, data=data2, human_state=human_state)
    assert document["schema"] == "workbench.structured_final" and document["task_id"] == "std"
    assert document["data"]["header"] == "ACME Co., Ltd." and document["data"]["invoice_number"] == "4200027963"
    header_src = document["sources"]["header"]
    assert header_src[0]["origin"] == "human" and header_src[0]["value"] == "ACME Co., Ltd." and header_src[0]["original_value"] == "ACME Ltd"
    inv_src = document["sources"]["invoice_number"]
    assert inv_src and inv_src[0]["origin"] == "block" and inv_src[0]["block_id"] == "p0-b1"
    assert inv_src[0]["block_type"] == "text" and inv_src[0]["bbox"] == [0.1, 0.15, 0.5, 0.2] and inv_src[0]["source_bbox"] is not None
    assert document["human"]["blocks"]["std:p0-b0"]["action"] == "confirmed"
    assert "header" in document["human"]["applied_paths"]


def test_prompt_context_blocks_and_evidence_block_verification() -> None:
    payload = _blocks_payload_for_corpus()
    corpus = Corpus(
        task_id="t1", tier="standard", parse_mode="ocr", file_suffix="pdf",
        cells_payload={"cells": sample_cells(), "tables": [sample_table()], "source": "middle_json", "stats": {}},
        middle_json=_sample_middle_with_blocks(), markdown="Some markdown text", blocks_payload=payload,
    )
    ctx = prompt_mode.build_context({"filename": "a.pdf", "tier": "standard"}, corpus, {"max_chars": 12000})
    kinds = [s["kind"] for s in ctx["sections"]]
    assert kinds[0] == "blocks" and "table_cells" in kinds
    assert "block_id=p0-b1 type=text page=0" in ctx["text"]
    assert "Invoice No. 4200027963 $x^2$" in ctx["text"]
    assert "block_id=p0-b4 type=image/seal page=0" in ctx["text"]
    assert "block_id=p0-b6 type=table_caption page=0" in ctx["text"]
    ctx_no_blocks = prompt_mode.build_context({"filename": "a.pdf"}, corpus, {"max_chars": 12000, "include_blocks": False})
    assert "blocks" not in [s["kind"] for s in ctx_no_blocks["sections"]]
    assert "block_id=p0-b1" not in ctx_no_blocks["text"]
    # envelope 保留 block_id
    data, ev, unc = prompt_mode.detect_envelope({"data": {"a": 1}, "evidence": [{"path": "a", "quote": "q", "page": 0, "block_id": "p0-b1"}], "uncertain": []})
    assert data == {"a": 1} and ev[0]["block_id"] == "p0-b1"
    # 引用核验：引用真实存在 + block_id 存在 → 通过；block_id 不存在 → 不通过；无 block_id 的普通引用仍可核验
    checks = prompt_mode._evidence_checks(
        [
            {"path": "invoice_number", "quote": "Invoice No. 4200027963", "page": 0, "block_id": "p0-b1"},
            {"path": "invoice_number", "quote": "Invoice No. 4200027963", "page": 0, "block_id": "p9-b9"},
            {"path": "header", "quote": "ACME Ltd", "page": 0, "block_id": "p0-b0"},
            {"path": "seal", "quote": "SEAL OCR", "page": 0},
        ],
        corpus,
    )
    assert checks[0]["verified"] is True and checks[0]["block_exists"] is True and checks[0]["matches"][0]["block_id"] == "p0-b1"
    assert checks[1]["verified"] is False and checks[1]["block_exists"] is False  # block_id 不存在不算通过
    assert checks[2]["verified"] is True and checks[2]["matches"][0]["origin"] == "block"
    assert checks[3]["verified"] is True and checks[3]["block_exists"] is None


def test_blocks_api_and_decision(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient

    from workbench.server import create_app

    data_dir = tmp_path / "data"
    task_id = "20261231-000001-abcdef"
    task_dir = data_dir / task_id
    (task_dir / "output").mkdir(parents=True)
    (task_dir / "output" / "middle_json.json").write_text(json.dumps(_sample_middle_with_blocks(), ensure_ascii=False), encoding="utf-8")
    (task_dir / "output" / "markdown.md").write_text("# demo", encoding="utf-8")
    task = {
        "id": task_id, "created_at": "2026-12-31T00:00:00+08:00", "updated_at": "2026-12-31T00:00:00+08:00",
        "filename": "a.pdf", "suffix": "pdf", "size_bytes": 1, "sha256": "x" * 64, "source_file": "input/a.pdf",
        "source_path": str(task_dir / "input" / "a.pdf"), "tier": "standard", "page_range": "", "ocr_mode": "auto",
        "status": "succeeded", "auto_start": True, "progress": {"stage": "done", "message": "", "percent": 100},
        "tier_actual": "standard", "parse_mode": "ocr", "started_at": None, "finished_at": "2026-12-31T00:00:01+08:00",
        "elapsed_ms": 1, "queue_ms": 0, "error": None, "error_detail": None, "plan": {}, "runner_meta": None, "summary": None, "artifacts": None,
    }
    (task_dir / "task.json").write_text(json.dumps(task, ensure_ascii=False), encoding="utf-8")
    app = create_app(data_dir=data_dir, repo_root=Path(__file__).resolve().parents[2])
    client = TestClient(app)
    blocks_resp = client.get(f"/api/tasks/{task_id}/blocks")
    assert blocks_resp.status_code == 200
    payload = blocks_resp.json()
    assert payload["stats"]["block_count"] == 10 and payload["file"] == "output/document_blocks.json"
    assert any(b["block_id"] == "p0-b4" and b["sub_type"] == "seal" for b in payload["blocks"])
    assert (task_dir / "output" / "document_blocks.json").is_file()
    dl = client.get(f"/api/tasks/{task_id}/files/document_blocks")
    assert dl.status_code == 200 and "document_blocks.json" in dl.headers.get("content-disposition", "")
    # 人工复核内容块（target=block）
    dec = client.post(f"/api/tasks/{task_id}/review/decision", json={"target": "block", "key": f"{task_id}:p0-b0", "action": "confirmed", "note": "目视一致", "reviewer": "张复核"})
    assert dec.status_code == 200 and dec.json()["ok"] is True
    review_json = json.loads((task_dir / "review.json").read_text(encoding="utf-8"))
    assert review_json["blocks"][f"{task_id}:p0-b0"]["action"] == "confirmed"
    dec2 = client.post(f"/api/tasks/{task_id}/review/decision", json={"target": "block", "key": f"{task_id}:p0-b1", "action": "modified", "value": "人工订正", "reviewer": "张复核"})
    assert dec2.status_code == 200 and dec2.json()["original_value"] == "Invoice No. 4200027963 $x^2$"

def test_scroll_preservation_wiring() -> None:
    """列表点选重绘时保持滚动位置：校验滚动键、快照/恢复调用与筛选/任务切换复位。"""
    import shutil
    import subprocess

    static_dir = Path(__file__).resolve().parents[1] / "static"
    js = (static_dir / "app.js").read_text(encoding="utf-8")
    html = (static_dir / "index.html").read_text(encoding="utf-8")
    for key in ("locate-page", "table-grid", "block-list", "review-fields", "review-cells", "review-blocks", "review-rules"):
        assert f'data-scroll-key="{key}"' in js, key
    assert 'data-scroll-key="task-list"' in html
    for fn in (
        "function scrollSnapshot(",
        "function applyScrollSnapshot(",
        "function restoreScrollSnapshot(",
        "function withScrollPreservedSync(",
        "function saveTabScrollFor(",
        "function tabScrollContext(",
    ):
        assert fn in js, fn
    # 点选单元格/内容块局部重绘时保持滚动；内容块换页时仅保持内容块列表自身滚动
    assert "withScrollPreservedSync('#tab-locate', () => renderLocate())" in js
    assert "withScrollPreservedSync('#tab-locate', () => renderLocate(), { keys: ['block-list'], window: true, details: false })" in js
    # 复核人工确认/修改/标记与在线编辑重绘时保持滚动；runReview 捕获并恢复
    assert "const reviewScrollBefore = state.activeTab === 'review' ? scrollSnapshot('#tab-review') : null;" in js
    assert "if (state.activeTab === 'review' && reviewScrollBefore) restoreScrollSnapshot('#tab-review', reviewScrollBefore);" in js
    assert js.count("withScrollPreservedSync('#tab-review', () => renderReviewSummaryAndBody())") >= 6
    # 标签页切换：离开保存快照，返回时按上下文键恢复；筛选/任务切换清空旧快照（按预期复位）
    assert "saveTabScrollFor(prev)" in js
    assert "if (saved && saved.contextKey === tabScrollContext(tab)) restoreScrollSnapshot" in js
    assert "state.tabScroll = { locate: null, review: null };" in js
    assert js.count("state.tabScroll.locate = null;") >= 5
    assert js.count("state.tabScroll.review = null;") >= 8
    # 任务列表重绘保持自身滚动位置
    assert "const prevScrollTop = el ? el.scrollTop : 0;" in js and "el.scrollTop = prevScrollTop;" in js
    node = shutil.which("node")
    if node:
        res = subprocess.run([node, "--check", str(static_dir / "app.js")], capture_output=True, text=True, timeout=60, check=False)
        assert res.returncode == 0, res.stderr

