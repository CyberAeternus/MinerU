# Copyright (c) Opendatalab. All rights reserved.
"""把表格单元格几何投影为 MiddleJson 扩展块与独立附加产出块。"""

from __future__ import annotations

from typing import Any

from ...types import MiddleJson

TABLE_CELLS_EXTENSION = "mineru_table_cells"
BLOCK_SCORES_EXTENSION = "mineru_block_scores"

_BBOX_TOLERANCE = 1e-3
_STANDARD_CELL_FIELDS = ("row", "col", "row_span", "col_span", "bbox", "text", "html")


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


def build_table_cell_blocks(
    middle_json: MiddleJson, table_cells: dict[tuple[int, int], dict[str, Any]]
) -> list[dict[str, Any]]:
    """把按页/块记录的单元格转换成带页号与父表格索引的独立块，不修改原始文档。"""
    blocks: list[dict[str, Any]] = []
    for (page_pos, _raw_index), payload in sorted(table_cells.items()):
        if not 0 <= page_pos < len(middle_json.pages):
            continue
        page = middle_json.pages[page_pos]
        target = _match_table_block(list(page.blocks), payload.get("bbox"))
        if target is None or target.index is None:
            continue
        for cell in payload.get("cells", []):
            block: dict[str, Any] = {
                "type": "table_cell",
                "page_idx": page.page_idx,
                "table_index": target.index,
            }
            for field_name in _STANDARD_CELL_FIELDS:
                block[field_name] = cell.get(field_name)
            for field_name, value in cell.items():
                if field_name not in _STANDARD_CELL_FIELDS:
                    block[field_name] = value
            blocks.append(block)
    return blocks


def attach_table_cells(middle_json: MiddleJson, table_cells: dict[tuple[int, int], dict[str, Any]]) -> None:
    """在扩展中写入可定位的独立单元格块，不修改原有表格块与页面结构。"""
    exported = build_table_cell_blocks(middle_json, table_cells)
    if exported:
        middle_json.extensions = {**middle_json.extensions, TABLE_CELLS_EXTENSION: exported}


def attach_block_scores(middle_json: MiddleJson, block_scores: dict[int, list[dict[str, Any]]] | None) -> None:
    """把版面检测分（块级弱信号）按页/位置挂到 MiddleJson 扩展，不修改块字段与严格协议。"""
    if not block_scores:
        return
    exported: list[dict[str, Any]] = []
    for page_pos, entries in sorted(block_scores.items()):
        if not isinstance(page_pos, int) or not 0 <= page_pos < len(middle_json.pages):
            continue
        page = middle_json.pages[page_pos]
        blocks = list(page.blocks)
        used: set[int] = set()
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            score = entry.get("score")
            if not isinstance(score, (int, float)) or isinstance(score, bool):
                continue
            ebbox = entry.get("bbox")
            etype = str(entry.get("type") or "")
            target: int | None = None
            if ebbox is not None:
                for i, block in enumerate(blocks):
                    if i in used:
                        continue
                    if _bbox_close(getattr(block, "bbox", None), ebbox, tolerance=0.01):
                        target = i
                        break
            if target is None and etype:
                for i, block in enumerate(blocks):
                    if i in used:
                        continue
                    if str(getattr(block, "type", "")) == etype:
                        target = i
                        break
            if target is None:
                continue
            used.add(target)
            block = blocks[target]
            exported.append(
                {
                    "page_idx": page.page_idx,
                    "block_index": getattr(block, "index", None),
                    "bbox": list(getattr(block, "bbox", []) or []),
                    "type": str(getattr(block, "type", "") or etype),
                    "score": round(max(0.0, min(1.0, float(score))), 4),
                    "source": str(entry.get("source") or "layout_model"),
                }
            )
    if exported:
        middle_json.extensions = {**middle_json.extensions, BLOCK_SCORES_EXTENSION: exported}


__all__ = ["TABLE_CELLS_EXTENSION", "BLOCK_SCORES_EXTENSION", "attach_table_cells", "attach_block_scores", "build_table_cell_blocks"]
