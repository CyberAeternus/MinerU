"""表格单元格独立块的行列、坐标与扩展投影回归测试。"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest
from docvortex.geometry import rotate_bbox

from mineru.backend.analysis.pdf import tables
from mineru.backend.postprocess.table_cells import TABLE_CELLS_EXTENSION, attach_table_cells
from mineru.model.table import selection
from mineru.model.table.cells import collect_table_cells, emit_table_cells
from mineru.model.table.rec.lynxtsr.grid import build_cells
from mineru.model.table.rec.lynxtsr.main import LynxStructure, LynxTSR
from mineru.model.table.rec.unet_table.utils_table_recover import build_table_cell_records, plot_html_table
from mineru.types import MiddleJson


def test_unet_cell_records_match_rendered_spans() -> None:
    """单元格记录沿用 HTML 渲染的裁剪、合并跨度与文本片段。"""
    logic_points = [[0, 0, 0, 1], [0, 0, 2, 2], [0, 0, 3, 3]]
    boxes = np.asarray(
        [
            [[0, 0], [20, 0], [20, 10], [0, 10]],
            [[20, 0], [30, 0], [30, 10], [20, 10]],
            [[30, 0], [40, 0], [40, 10], [30, 10]],
        ],
        dtype=float,
    )
    text_map = {0: ["甲"], 1: ["乙"], 2: ["<eq>x</eq>"]}

    records = build_table_cell_records(logic_points, text_map, boxes)

    assert [(r["row"], r["col"], r["row_span"], r["col_span"]) for r in records] == [
        (0, 0, 1, 2),
        (0, 2, 1, 1),
        (0, 3, 1, 1),
    ]
    assert records[0]["bbox"] == [0.0, 0.0, 20.0, 10.0]
    assert records[1]["html"] == "乙" and records[2]["html"] == "<eq>x</eq>"
    html = plot_html_table(logic_points, text_map, boxes)
    assert "colspan=2" in html and "乙" in html and "<eq>x</eq>" in html


def test_unet_cell_records_skip_trimmed_noise_edges() -> None:
    """外围无内容噪声列被裁剪后，记录的 row/col 与输出 HTML 保持同一坐标系。"""
    logic_points = [[0, 0, 0, 0], [0, 0, 1, 1], [0, 0, 3, 3]]
    boxes = np.asarray(
        [
            [[0, 0], [1, 0], [1, 10], [0, 10]],
            [[1, 0], [20, 0], [20, 10], [1, 10]],
            [[20, 0], [40, 0], [40, 10], [20, 10]],
        ],
        dtype=float,
    )
    records = build_table_cell_records(logic_points, {1: ["左"], 2: ["右"]}, boxes)
    assert [(r["row"], r["col"], r["row_span"], r["col_span"]) for r in records] == [(0, 0, 1, 1), (0, 2, 1, 1)]
    assert records[0]["bbox"] == [1.0, 0.0, 20.0, 10.0]


@pytest.mark.parametrize("angle", [0, 90, 180, 270])
def test_page_table_cells_convert_rotated_crop_to_page_unit_bbox(angle: int) -> None:
    """裁图坐标先逆旋转回原表裁图，再按表格页内偏移归一化。"""
    crop_width, crop_height = 200, 100
    upright_width, upright_height = (crop_height, crop_width) if angle in (90, 270) else (crop_width, crop_height)
    table_img = np.zeros((upright_height, upright_width, 3), dtype=np.uint8)
    task = {
        "page_size": (1000, 2000),
        "table_bbox": (100, 200, 100 + crop_width, 200 + crop_height),
        "table_img": table_img,
        "angle": angle,
    }
    upright_cell = (10.0, 20.0, 60.0, 80.0)
    records = tables._page_table_cells(
        [{"row": 0, "col": 0, "row_span": 1, "col_span": 1, "bbox": list(upright_cell), "html": "<eq>a</eq>"}],
        task,
    )
    ox0, oy0, ox1, oy1 = rotate_bbox(upright_cell, upright_width, upright_height, (360 - angle) % 360)
    expected = [
        round((100 + ox0) / 1000, 4),
        round((200 + oy0) / 2000, 4),
        round((100 + ox1) / 1000, 4),
        round((200 + oy1) / 2000, 4),
    ]
    assert len(records) == 1
    assert records[0]["bbox"] == expected
    assert records[0]["text"] == "$a$"
    assert records[0]["html"] == "<eq>a</eq>"


def test_table_cell_text_keeps_formula_delimiter_and_unescapes_text() -> None:
    """可读文本保留公式定界符、图片占位移除并还原转义字符。"""
    fragment = 'A&lt;b&gt;<eq>x^2</eq><img src="data:image/webp;base64,AAAA"/>'
    assert tables._table_cell_text(fragment) == "A<b>$x^2$"


def test_lynx_render_emits_cell_records_for_collector() -> None:
    """LynxTSR 渲染时向当前收集器写入行列、跨度与裁图坐标。"""
    rgb = np.full((40, 120, 3), 255, np.uint8)
    model = object.__new__(LynxTSR)
    model.ocr_engine = Mock()
    rows, cols = [0.0, 40.0], [0.0, 60.0, 120.0]
    word = {"bbox": [10, 10, 30, 30], "quad": np.array([[10, 10], [30, 10], [30, 30], [10, 30]]), "text": "甲", "atomic": False}
    structure = LynxStructure(rows, cols, build_cells(np.zeros((1, 2), np.int64), rows, cols, [word]))

    with collect_table_cells() as cells:
        html = model.render(rgb, structure)

    assert html.count("<td>") == 2
    assert [(c["row"], c["col"], c["row_span"], c["col_span"]) for c in cells] == [(0, 0, 1, 1), (0, 1, 1, 1)]
    assert [c["bbox"] for c in cells] == [[0.0, 0.0, 60.0, 40.0], [60.0, 0.0, 120.0, 40.0]]


def test_medium_table_recognition_attaches_normalized_cells(monkeypatch: pytest.MonkeyPatch) -> None:
    """结构模型输出经中台换算后挂到待识别表格块的私有字段。"""
    page = np.full((100, 200, 3), 255, np.uint8)
    table = {"type": "table", "bbox": [0.0, 0.0, 1.0, 1.0]}

    def recognize(*args: object, **kwargs: object) -> str:
        """模拟结构模型同时写入单元格几何。"""
        emit_table_cells(
            [{"row": 0, "col": 0, "row_span": 1, "col_span": 1, "bbox": [0.0, 0.0, 100.0, 50.0], "html": "<eq>x</eq>"}]
        )
        return "<table><tr><td><eq>x</eq></td></tr></table>"

    monkeypatch.setattr(selection, "recognize_table", recognize)
    context = SimpleNamespace(enable_table_overlap=False, table_ocr_model=SimpleNamespace(ocr=lambda image: [None]))

    tables._apply_medium_table_recognition(context, [[table]], [[]], [page])

    assert table["content"] == "<table><tr><td><eq>x</eq></td></tr></table>"
    assert table["_table_cells"] == [
        {
            "row": 0,
            "col": 0,
            "row_span": 1,
            "col_span": 1,
            "bbox": [0.0, 0.0, 0.5, 0.5],
            "text": "$x$",
            "html": "<eq>x</eq>",
        }
    ]


def _middle_json_with_table() -> MiddleJson:
    """构造带一个表格块的最小 MiddleJson，用于扩展投影测试。"""
    return MiddleJson.from_dict(
        {
            "schema": "docvortex.middle",
            "schema_version": "2.1",
            "is_full_document": True,
            "metadata": {"file_suffix": "pdf", "producer": {"name": "mineru", "version": "test"}},
            "extensions": {"mineru": {"tier": "basic", "parse_mode": "ocr"}},
            "pages": [
                {
                    "page_idx": 2,
                    "blocks": [
                        {
                            "type": "table",
                            "index": 5,
                            "bbox": [0.1, 0.2, 0.9, 0.8],
                            "content": [
                                {"type": "table_body", "index": 5, "bbox": [0.1, 0.2, 0.9, 0.8], "content": "<table></table>"}
                            ],
                        }
                    ],
                }
            ],
        }
    )


def test_attach_table_cells_writes_extension_blocks_without_touching_pages() -> None:
    """单元格以独立块写入扩展，并携带页号与父表格块索引。"""
    middle = _middle_json_with_table()
    pages_before = [page.model_dump() for page in middle.pages]
    cell = {
        "row": 1,
        "col": 2,
        "row_span": 2,
        "col_span": 3,
        "bbox": [0.2, 0.3, 0.5, 0.6],
        "text": "甲",
        "html": "甲",
    }
    attach_table_cells(middle, {(0, 0): {"bbox": [0.1, 0.2, 0.9, 0.8], "cells": [cell]}})

    assert middle.extensions[TABLE_CELLS_EXTENSION] == [
        {
            "type": "table_cell",
            "page_idx": 2,
            "table_index": 5,
            "row": 1,
            "col": 2,
            "row_span": 2,
            "col_span": 3,
            "bbox": [0.2, 0.3, 0.5, 0.6],
            "text": "甲",
            "html": "甲",
        }
    ]
    assert [page.model_dump() for page in middle.pages] == pages_before
    assert MiddleJson.from_dict(middle.to_dict()).extensions[TABLE_CELLS_EXTENSION][0]["table_index"] == 5
