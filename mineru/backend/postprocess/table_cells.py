# Copyright (c) Opendatalab. All rights reserved.
"""把表格结构识别收集的单元格几何投影为 MiddleJson 扩展块。"""

from __future__ import annotations

from typing import Any

from ...types import MiddleJson

TABLE_CELLS_EXTENSION = "mineru_table_cells"

_BBOX_TOLERANCE = 1e-3


def _bbox_close(first: object, second: object, tolerance: float = _BBOX_TOLERANCE) -> bool:
    """比较两个归一化 bbox 是否在容差内一致。"""
    if not isinstance(first, (list, tuple)) or not isinstance(second, (list, tuple)):
        return False
    if len(first) != 4 or len(second) != 4:
        return False
    try:
        return all(abs(float(a) - float(b)) <= tolerance for a, b in zip(first, second, strict=True))
    except (TypeError, ValueError):
        return False


def _match_table_block(blocks: list[Any], raw_bbox: object) -> Any | None:
    """按主体框匹配原始表格块在 MiddleJson 中对应的表格块。"""
    tables = [block for block in blocks if str(getattr(block, "type", "")) == "table"]
    for block in tables:
        body = block.body
        if _bbox_close(body.bbox, raw_bbox):
            return block
    if len(tables) == 1:
        return tables[0]
    return None


def attach_table_cells(middle_json: MiddleJson, table_cells: dict[tuple[int, int], dict[str, Any]]) -> None:
    """在扩展中写入可定位的独立单元格块，不修改原有表格块与页面结构。"""
    if not table_cells:
        return
    exported: list[dict[str, Any]] = []
    for (page_pos, _raw_index), payload in sorted(table_cells.items()):
        if not 0 <= page_pos < len(middle_json.pages):
            continue
        page = middle_json.pages[page_pos]
        target = _match_table_block(list(page.blocks), payload.get("bbox"))
        if target is None or target.index is None:
            continue
        for cell in payload.get("cells", []):
            exported.append(
                {
                    "type": "table_cell",
                    "page_idx": page.page_idx,
                    "table_index": target.index,
                    "row": cell["row"],
                    "col": cell["col"],
                    "row_span": cell["row_span"],
                    "col_span": cell["col_span"],
                    "bbox": cell["bbox"],
                    "text": cell["text"],
                    "html": cell["html"],
                }
            )
    if exported:
        middle_json.extensions = {**middle_json.extensions, TABLE_CELLS_EXTENSION: exported}


__all__ = ["TABLE_CELLS_EXTENSION", "attach_table_cells"]
