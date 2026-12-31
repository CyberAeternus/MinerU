"""VLM/Flash 表格附加单元格定位与独立附加产出的回归测试。"""

from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from mineru.backend.analysis.pdf import table_cells
from mineru.backend.postprocess.table_cells import build_table_cell_blocks
from mineru.parser.api_client import _parse_result_from_zip_bytes
from mineru.parser.base import ParseResult
from mineru.parser.table_cells import (
    TABLE_CELLS_FILE,
    parse_table_cells_document,
    table_cells_json,
)
from mineru.parser.writer import FileBasedDataWriter
from mineru.types import MiddleJson


def _structure_cells(rows: int, cols: int, width: float = 100.0, height: float = 100.0) -> list[dict[str, Any]]:
    """生成规则物理网格的结构单元格记录。"""
    cells: list[dict[str, Any]] = []
    for row in range(rows):
        for col in range(cols):
            cells.append(
                {
                    "row": row,
                    "col": col,
                    "row_span": 1,
                    "col_span": 1,
                    "bbox": [col * width / cols, row * height / rows, (col + 1) * width / cols, (row + 1) * height / rows],
                    "html": f"r{row}c{col}",
                }
            )
    return cells


def _token(text: str, cx: float, cy: float, *, score: float = 0.9) -> dict[str, Any]:
    """构造匹配用 OCR token 记录。"""
    return {
        "box": (cx - 5, cy - 3, cx + 5, cy + 3),
        "cx": cx,
        "cy": cy,
        "norm": table_cells._normalize_text(text),
        "score": score,
    }


def test_parse_html_table_cells_handles_spans_and_rejects_plain_text() -> None:
    """HTML 表格解析保留合并跨度、可读文本与原始片段；纯文本返回 None。"""
    markup = (
        "<table><tr><td>标题</td><td colspan='2'>合并</td></tr>"
        "<tr><td rowspan='2'>左</td><td>中</td><td>右</td></tr>"
        "<tr><td>下中</td><td>下右</td></tr></table>"
    )
    cells = table_cells.parse_html_table_cells(markup)
    assert cells is not None
    assert [(c["row"], c["col"], c["row_span"], c["col_span"]) for c in cells] == [
        (0, 0, 1, 1),
        (0, 1, 1, 2),
        (1, 0, 2, 1),
        (1, 1, 1, 1),
        (1, 2, 1, 1),
        (2, 1, 1, 1),
        (2, 2, 1, 1),
    ]
    assert cells[1]["text"] == "合并" and cells[1]["html"] == "合并"
    assert table_cells.parse_html_table_cells("发票号 CONTAINER NO:") is None


@pytest.mark.parametrize(
    "markup",
    [
        "<table><tr><td>a</td></tr><tr><td>b</td><td>c</td></tr><tr><td>d</td></tr></table>",
        "<table><tr><td rowspan='2'>a</td><td>b</td></tr><tr><td rowspan='2'>c</td></tr></table>",
    ],
)
def test_parse_html_table_cells_rejects_overlapping_cells(markup: str) -> None:
    """重叠占位无法建立唯一逻辑网格时保守放弃。"""
    assert table_cells.parse_html_table_cells(markup) is None


def test_localize_html_cells_exact_grid_uses_structure_geometry_and_signals() -> None:
    """行列数一致的表格直接使用物理网格坐标，并带上原始 OCR 匹配信号。"""
    html_cells = [
        {"row": 0, "col": 0, "row_span": 1, "col_span": 1, "text": "Alpha", "html": "Alpha"},
        {"row": 0, "col": 1, "row_span": 1, "col_span": 1, "text": "Beta", "html": "Beta"},
        {"row": 1, "col": 0, "row_span": 1, "col_span": 1, "text": "Gamma", "html": "Gamma"},
        {"row": 1, "col": 1, "row_span": 1, "col_span": 1, "text": "Delta", "html": "Delta"},
    ]
    structure = _structure_cells(2, 2)
    tokens = [_token("Alpha", 10, 10, score=0.8), _token("Beta", 60, 20, score=0.6)]

    records = table_cells._localize_html_cells(html_cells, structure, tokens, 100, 100, block_score=0.75)

    assert [r["bbox_source"] for r in records] == ["structure_grid"] * 4
    assert all(r["localized"] for r in records)
    assert records[0]["bbox"] == [0.0, 0.0, 50.0, 50.0]
    assert records[1]["bbox"] == [50.0, 0.0, 100.0, 50.0]
    assert records[0]["text_anchored"] is True and records[2]["text_anchored"] is False
    assert records[0]["cell_source"] == "vlm_html"
    assert records[0]["signals"] == {
        "text_source": "vlm_table_html",
        "vlm_block_score": 0.75,
        "ocr_match_count": 1,
        "ocr_match_mean_score": 0.8,
    }
    assert records[2]["signals"]["ocr_match_count"] == 0
    assert records[2]["signals"]["ocr_match_mean_score"] is None


def test_localize_html_cells_fit_grid_places_merged_html_rows() -> None:
    """物理网格多一行噪声时按文本锚点拟合边界，合并表格 HTML 的行跨度。"""
    structure = _structure_cells(3, 2)
    html_cells = [
        {"row": 0, "col": 0, "row_span": 2, "col_span": 1, "text": "Alpha Long", "html": "Alpha Long"},
        {"row": 0, "col": 1, "row_span": 1, "col_span": 1, "text": "Beta", "html": "Beta"},
        {"row": 1, "col": 1, "row_span": 1, "col_span": 1, "text": "Gamma", "html": "Gamma"},
    ]
    tokens = [
        _token("Alpha Long", 15, 15),
        _token("Beta", 75, 15),
        _token("Gamma", 75, 50),
    ]

    records = table_cells._localize_html_cells(html_cells, structure, tokens, 100, 100, block_score=None)

    assert [r["bbox_source"] for r in records] == ["fitted_grid"] * 3
    assert all(r["localized"] for r in records)
    assert all(r["text_anchored"] for r in records)
    assert records[0]["bbox"][0] == 0.0 and records[0]["bbox"][2] == 50.0
    assert records[0]["bbox"][3] > records[0]["bbox"][1]
    assert records[1]["bbox"][0] == 50.0 and records[1]["bbox"][2] == 100.0
    assert records[1]["bbox"][1] < records[1]["bbox"][3]


def test_localize_html_cells_without_structure_marks_unavailable_without_fabricating() -> None:
    """结构模型不可用时保留 HTML 单元格，但坐标为空并明确标注来源。"""
    html_cells = [{"row": 0, "col": 0, "row_span": 1, "col_span": 1, "text": "甲", "html": "甲"}]

    records = table_cells._localize_html_cells(html_cells, [], [], 100, 100, block_score=None)

    assert records[0]["bbox"] is None
    assert records[0]["localized"] is False
    assert records[0]["bbox_source"] == "unavailable"
    assert records[0]["text_anchored"] is False
    assert records[0]["signals"] == {
        "text_source": "vlm_table_html",
        "vlm_block_score": None,
        "ocr_match_count": 0,
        "ocr_match_mean_score": None,
    }


def test_fit_edges_is_monotone_robust_and_keeps_prior_gap_floor() -> None:
    """边界拟合对离群锚点稳健、保持单调，并避免把窄行压成零高度。"""
    physical = np.linspace(0.0, 300.0, 7)
    # 中间边界同时存在正常估计与跨区离群值；最后一列无锚点，只能依赖先验。
    estimates = [
        (1, 50.0, 1.0),
        (1, 0.0, 1.0),
        (1, 52.0, 1.0),
        (2, 100.0, 1.0),
        (2, 101.0, 1.0),
        (3, 150.0, 1.0),
    ]
    edges = table_cells._fit_edges(estimates, 7, physical, 300.0)

    assert edges[0] == 0.0 and edges[-1] == 300.0
    assert np.all(np.diff(edges) > 0)

    collapsed_estimates = [(1, 100.0, 1.0), (2, 100.0, 1.0), (3, 100.0, 1.0)]
    collapsed = table_cells._fit_edges(collapsed_estimates, 7, physical, 300.0)
    assert np.all(np.diff(collapsed) > 0)


def test_enhance_window_table_cells_html_and_plain_text_paths(monkeypatch: pytest.MonkeyPatch) -> None:
    """窗口级入口为 HTML 表对齐 VLM 单元格，为纯文本表使用结构模型单元格，并跳过已有基础几何。"""
    page_image = np.full((100, 200, 3), 255, np.uint8)
    structure = _structure_cells(1, 2, width=200.0, height=100.0)
    tokens = [_token("Alpha", 50, 50), _token("Beta", 150, 50)]
    monkeypatch.setattr(
        table_cells, "_recognize_structure_cells", lambda upright_crop, context: ([dict(c) for c in structure], tokens)
    )
    html_block = {
        "type": "table",
        "bbox": [0.0, 0.0, 1.0, 1.0],
        "content": "<table><tr><td>Alpha</td><td>Beta</td></tr></table>",
        "score": 0.9,
    }
    plain_block = {"type": "table", "bbox": [0.0, 0.0, 1.0, 1.0], "content": "Alpha   Beta"}
    existing_block = {
        "type": "table",
        "bbox": [0.0, 0.0, 1.0, 1.0],
        "content": "<table><tr><td>done</td></tr></table>",
        "_table_cells": [{"row": 0}],
    }

    table_cells.enhance_window_table_cells([[html_block, plain_block, existing_block]], [page_image], object())

    assert html_block["content"] == "<table><tr><td>Alpha</td><td>Beta</td></tr></table>"
    html_cells = html_block["_vlm_table_cells"]
    assert [(c["row"], c["col"], c["text"], c["bbox"]) for c in html_cells] == [
        (0, 0, "Alpha", [0.0, 0.0, 0.5, 1.0]),
        (0, 1, "Beta", [0.5, 0.0, 1.0, 1.0]),
    ]
    assert html_cells[0]["bbox_source"] == "structure_grid"
    assert html_cells[0]["cell_source"] == "vlm_html"
    assert html_cells[0]["signals"]["vlm_block_score"] == 0.9
    assert html_cells[0]["signals"]["ocr_match_count"] == 1

    plain_cells = plain_block["_vlm_table_cells"]
    assert [c["cell_source"] for c in plain_cells] == ["structure_model", "structure_model"]
    assert [c["text"] for c in plain_cells] == ["r0c0", "r0c1"]
    assert plain_cells[0]["bbox_source"] == "structure_grid"
    assert "_vlm_table_cells" not in existing_block


def test_enhance_window_table_cells_model_failure_is_explicit(monkeypatch: pytest.MonkeyPatch) -> None:
    """结构模型失败时 HTML 表仍输出未定位单元格，纯文本表直接跳过且不抛出异常。"""
    page_image = np.full((100, 200, 3), 255, np.uint8)

    def fail(upright_crop: np.ndarray, context: Any) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        raise RuntimeError("missing unet model")

    monkeypatch.setattr(table_cells, "_recognize_structure_cells", fail)
    html_block = {
        "type": "table",
        "bbox": [0.0, 0.0, 1.0, 1.0],
        "content": "<table><tr><td>Alpha</td></tr></table>",
    }
    plain_block = {"type": "table", "bbox": [0.0, 0.0, 1.0, 1.0], "content": "Alpha"}

    table_cells.enhance_window_table_cells([[html_block, plain_block]], [page_image], object())

    assert html_block["_vlm_table_cells"][0]["bbox"] is None
    assert html_block["_vlm_table_cells"][0]["bbox_source"] == "unavailable"
    assert html_block["_vlm_table_cells"][0]["localized"] is False
    assert "_vlm_table_cells" not in plain_block


def _middle_json_with_table() -> MiddleJson:
    """构造带一个表格块的最小 MiddleJson。"""
    return MiddleJson.from_dict(
        {
            "schema": "docvortex.middle",
            "schema_version": "2.1",
            "is_full_document": True,
            "metadata": {"file_suffix": "pdf", "producer": {"name": "mineru", "version": "test"}},
            "extensions": {"mineru": {"tier": "standard", "parse_mode": "ocr"}},
            "pages": [
                {
                    "page_idx": 3,
                    "blocks": [
                        {
                            "type": "table",
                            "index": 7,
                            "bbox": [0.1, 0.2, 0.9, 0.8],
                            "content": [
                                {"type": "table_body", "index": 7, "bbox": [0.1, 0.2, 0.9, 0.8], "content": "<table></table>"}
                            ],
                        }
                    ],
                }
            ],
        }
    )


def test_build_table_cell_blocks_keeps_standard_fields_and_extra_flags() -> None:
    """附加单元格映射父表格索引并保留定位标记与原始信号。"""
    middle = _middle_json_with_table()
    pages_before = [page.model_dump() for page in middle.pages]
    cell = {
        "row": 0,
        "col": 1,
        "row_span": 1,
        "col_span": 2,
        "bbox": [0.2, 0.3, 0.5, 0.6],
        "text": "甲",
        "html": "甲",
        "localized": True,
        "bbox_source": "fitted_grid",
        "text_anchored": True,
        "cell_source": "vlm_html",
        "signals": {
            "text_source": "vlm_table_html",
            "vlm_block_score": None,
            "ocr_match_count": 2,
            "ocr_match_mean_score": 0.91,
        },
    }

    blocks = build_table_cell_blocks(middle, {(0, 0): {"bbox": [0.1, 0.2, 0.9, 0.8], "cells": [cell]}})

    assert blocks[0]["type"] == "table_cell"
    assert blocks[0]["page_idx"] == 3 and blocks[0]["table_index"] == 7
    assert blocks[0]["bbox"] == [0.2, 0.3, 0.5, 0.6]
    assert blocks[0]["bbox_source"] == "fitted_grid" and blocks[0]["signals"]["ocr_match_count"] == 2
    assert [page.model_dump() for page in middle.pages] == pages_before


def test_parse_result_save_writes_optional_table_cells_file(tmp_path: Path) -> None:
    """有附加单元格时写出独立文件且不改变 Middle JSON；无附加单元格时不写。"""
    middle = _middle_json_with_table()
    cell = {
        "type": "table_cell",
        "page_idx": 3,
        "table_index": 7,
        "row": 0,
        "col": 0,
        "row_span": 1,
        "col_span": 1,
        "bbox": [0.1, 0.2, 0.4, 0.5],
        "text": "甲",
        "html": "甲",
    }
    result = ParseResult(middle_json=middle, table_cells=[cell])

    with_dir = tmp_path / "with_cells"
    result.save(FileBasedDataWriter(str(with_dir)))
    assert (with_dir / TABLE_CELLS_FILE).is_file()
    assert parse_table_cells_document(json.loads((with_dir / TABLE_CELLS_FILE).read_text(encoding="utf-8"))) == [cell]
    assert "mineru_table_cells" not in json.loads((with_dir / "middle_json.json").read_text(encoding="utf-8"))["extensions"]

    without_dir = tmp_path / "without_cells"
    ParseResult(middle_json=middle).save(FileBasedDataWriter(str(without_dir)))
    assert not (without_dir / TABLE_CELLS_FILE).exists()


def test_api_client_reads_optional_table_cells_from_zip() -> None:
    """API 结果 zip 中可选的 table_cells.json 会被读入 ParseResult，缺失或损坏时忽略。"""
    middle = _middle_json_with_table().to_dict()
    cell = {"type": "table_cell", "page_idx": 3, "table_index": 7, "bbox": [0.1, 0.2, 0.4, 0.5]}

    def archive_bytes(extra: dict[str, str]) -> bytes:
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("middle_json.json", json.dumps(middle, ensure_ascii=False))
            for name, content in extra.items():
                archive.writestr(name, content)
        return buffer.getvalue()

    parsed = _parse_result_from_zip_bytes(archive_bytes({TABLE_CELLS_FILE: table_cells_json([cell])}), include_images=False)
    assert parsed.table_cells == [cell]

    missing = _parse_result_from_zip_bytes(archive_bytes({}), include_images=False)
    assert missing.table_cells is None

    malformed = _parse_result_from_zip_bytes(archive_bytes({TABLE_CELLS_FILE: "{not json"}), include_images=False)
    assert malformed.table_cells is None


def test_webui_persist_writes_table_cells_without_changing_existing_files(tmp_path: Path) -> None:
    """WebUI 输出目录额外落盘 table_cells.json，原有三个主产物保持不变。"""
    from mineru_webui.artifacts import persist_parse_result

    middle = _middle_json_with_table()
    cell = {
        "type": "table_cell",
        "page_idx": 3,
        "table_index": 7,
        "row": 0,
        "col": 0,
        "row_span": 1,
        "col_span": 1,
        "bbox": [0.1, 0.2, 0.4, 0.5],
        "text": "甲",
        "html": "甲",
    }
    source = tmp_path / "sample.pdf"
    source.write_bytes(b"%PDF-1.4")
    artifacts = persist_parse_result(
        ParseResult(middle_json=middle, table_cells=[cell]),
        source,
        output_root=tmp_path / "output",
        page_range="",
    )
    assert (artifacts.root / TABLE_CELLS_FILE).is_file()
    assert parse_table_cells_document(json.loads((artifacts.root / TABLE_CELLS_FILE).read_text(encoding="utf-8"))) == [cell]
    assert "mineru_table_cells" not in json.loads(artifacts.middle_json_path.read_text(encoding="utf-8"))["extensions"]
    assert artifacts.markdown_path.is_file() and artifacts.structured_content_path.is_file()

    plain_artifacts = persist_parse_result(
        ParseResult(middle_json=middle), source, output_root=tmp_path / "output_plain", page_range=""
    )
    assert not (plain_artifacts.root / TABLE_CELLS_FILE).exists()
