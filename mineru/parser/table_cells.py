# Copyright (c) Opendatalab. All rights reserved.
"""附加表格单元格产出的独立文件协议。"""

from __future__ import annotations

import json
from typing import Any

TABLE_CELLS_FILE = "table_cells.json"
TABLE_CELLS_SCHEMA = "mineru.table_cells"
TABLE_CELLS_VERSION = 1


def table_cells_document(cells: list[dict[str, Any]]) -> dict[str, Any]:
    """构造独立附加文件对象，保留版本号以支持后续字段扩展。"""
    return {"schema": TABLE_CELLS_SCHEMA, "version": TABLE_CELLS_VERSION, "cells": cells}


def table_cells_json(cells: list[dict[str, Any]]) -> str:
    """把附加单元格块序列化为 UTF-8 JSON 文本。"""
    return json.dumps(table_cells_document(cells), ensure_ascii=False, indent=2)


def parse_table_cells_document(value: Any) -> list[dict[str, Any]] | None:
    """校验独立附加文件或后台回传对象，无法确认结构时返回 None。"""
    if isinstance(value, dict) and value.get("schema") == TABLE_CELLS_SCHEMA and isinstance(value.get("cells"), list):
        cells = value["cells"]
    elif isinstance(value, list):
        cells = value
    else:
        return None
    if any(not isinstance(cell, dict) or cell.get("type") != "table_cell" for cell in cells):
        return None
    return list(cells)


__all__ = [
    "TABLE_CELLS_FILE",
    "TABLE_CELLS_SCHEMA",
    "TABLE_CELLS_VERSION",
    "parse_table_cells_document",
    "table_cells_document",
    "table_cells_json",
]
