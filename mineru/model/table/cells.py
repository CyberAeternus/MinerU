# Copyright (c) Opendatalab. All rights reserved.
"""表结构识别单元格几何的收集通道。

结构模型在渲染阶段生成单元格几何；服务层通过本模块的上下文收集器按次取回，
避免修改 ``recognize_table`` 的既有返回值与调用签名。收集器按 contextvars 隔离，
未启用时不产生任何额外行为。
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

_table_cell_sink: ContextVar[list[dict[str, Any]] | None] = ContextVar("mineru_table_cell_sink", default=None)


def emit_table_cells(cells: list[dict[str, Any]]) -> None:
    """当外层启用了收集器时，追加当前表格在裁图坐标系下的单元格记录。"""
    sink = _table_cell_sink.get()
    if sink is not None and cells:
        sink.extend(cells)


@contextmanager
def collect_table_cells() -> Iterator[list[dict[str, Any]]]:
    """在单次表格识别期间收集结构模型产出的单元格记录。"""
    sink: list[dict[str, Any]] = []
    token = _table_cell_sink.set(sink)
    try:
        yield sink
    finally:
        _table_cell_sink.reset(token)


__all__ = ["collect_table_cells", "emit_table_cells"]
