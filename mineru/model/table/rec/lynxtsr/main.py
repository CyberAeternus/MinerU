# Copyright (c) Opendatalab. All rights reserved.
"""LynxTSR 两阶段表格识别，结构和补读分开执行。"""

from dataclasses import dataclass
from typing import Any

import numpy as np

from .....types import BBox
from ....ocr.image import rgb_to_bgr
from ....runtime.onnx import table_ort_session
from ...cells import emit_table_cells
from . import decode
from .grid import build_cells
from .reread import refine_cell_text

LynxGrid = tuple[np.ndarray, list[float], list[float]]


@dataclass
class LynxStructure:
    """一次表格推理的结构和文字归属，只属于本次调用。"""

    rows: list[float]
    cols: list[float]
    cells: list[dict[str, Any]]

    @property
    def boxes(self) -> np.ndarray:
        """为双模型比较提供和 UNet 同一坐标系的物理格。"""
        return np.asarray([[[x, y], [r, y], [r, b], [x, b]] for x, y, r, b in (cell["bbox"] for cell in self.cells)]).reshape(
            -1, 4, 2
        )


class LynxTSR:
    """复用本地表格推理设备和 OCR 识别器，按需加载两个 ONNX 会话。"""

    def __init__(self, splitter: str, head: str, ocr_engine: Any, *, small_backend: str | None = None):
        """初始化分隔线模型、合并头和补读依赖。"""
        self.splitter = table_ort_session(splitter, small_backend=small_backend, model_kind="lynxtsr_splitter")
        self.head = table_ort_session(head, small_backend=small_backend, model_kind="lynxtsr_head")
        self.ocr_engine = ocr_engine

    def detect_grid(self, rgb: np.ndarray) -> LynxGrid:
        """先切分行列，再按合并头输出恢复网格。超过位置容量时保留分隔线。"""
        h, w = rgb.shape[:2]
        size = int(decode.CANVAS)
        canvas = np.empty((1, size, size, 3), dtype=np.uint8)
        down, across = decode.canvas_into(rgb_to_bgr(rgb), canvas[0])
        rs, cs, count, f0, f1 = self.splitter.run(None, {"canvas": canvas})
        rs[0, down:] = -np.inf
        horizontal = decode.row_cuts(rs[0])
        vertical = decode.column_cuts(cs[0], across, int(count[0].argmax()), decode.text_map(canvas[0], (h, w)))
        scale = decode.CANVAS / max(h, w)
        ys = [0.0, *((q + 0.5) * decode.BAND for q in horizontal), h * scale]
        xs = [0.0, *((q + 0.5) * decode.BAND for q in vertical), w * scale]
        nr, nc = len(ys) - 1, len(xs) - 1
        if nr * nc > decode.MAX_CELLS:
            grid = np.zeros((nr, nc), dtype=np.int64)
            rows, cols = range(nr), range(nc)
        else:
            logits, row = self.head.run(None, {"f0": f0, "f1": f1, "boxes": decode.cell_boxes(xs, ys)})
            grid, rows, cols = decode.printer(logits, row)
        return grid, [ys[q] / scale for q in rows] + [float(h)], [xs[q] / scale for q in cols] + [float(w)]

    def detect(
        self,
        rgb: np.ndarray,
        tokens: list,
        atomic: frozenset[int],
        *,
        image_boxes: dict[int, BBox] | None = None,
        prepared_grid: LynxGrid | None = None,
    ) -> LynxStructure:
        """网格可在 OCR 之前计算，文字归格仍使用完整的 OCR 和原子对象标记。"""
        grid, rows, cols = prepared_grid if prepared_grid is not None else self.detect_grid(rgb)
        words = []
        for i, (points, text, confidence) in enumerate(tokens):
            quad = np.asarray(points).reshape(-1, 2)
            words.append(
                {
                    "bbox": [*quad.min(0), *quad.max(0)],
                    "text": text,
                    "quad": quad,
                    "atomic": i in atomic,
                    "confidence": confidence,
                }
            )
            if image_boxes and i in image_boxes:
                words[-1]["image_bbox"] = image_boxes[i]
        return LynxStructure(rows, cols, build_cells(grid, rows, cols, words))

    def render(self, rgb: np.ndarray, structure: LynxStructure, *, ocr_engine: Any = None) -> str:
        """选中后再拆分跨列文字、补读有墨迹空格，并导出带跨度的 HTML。"""
        if not structure.cells:
            return ""
        # 校正仅影响本次文字归属，保留参与模型选择的原始几何与 OCR 框。
        cells = [cell.copy() for cell in structure.cells]
        refine_cell_text(
            rgb_to_bgr(rgb), cells, structure.rows, structure.cols, self.ocr_engine if ocr_engine is None else ocr_engine
        )
        lines = [[] for _ in structure.rows[:-1]]
        records: list[dict[str, Any]] = []
        ordered_cells = sorted(cells, key=lambda c: (c["row_nums"].start, c["column_nums"].start))
        for cell in ordered_cells:
            rs, cs = cell["row_nums"], cell["column_nums"]
            attrs = (f' rowspan="{len(rs)}"' if len(rs) > 1 else "") + (f' colspan="{len(cs)}"' if len(cs) > 1 else "")
            lines[rs.start].append(f"<td{attrs}>{cell['cell text']}</td>")
            bbox = [float(value) for value in cell["bbox"]]
            # LynxTSR 单元格为网格矩形：多边形取矩形四角；confidence 为格内 OCR token 识别分均值（原始弱信号）。
            record: dict[str, Any] = {
                "row": int(rs.start),
                "col": int(cs.start),
                "row_span": int(len(rs)),
                "col_span": int(len(cs)),
                "bbox": bbox,
                "html": cell["cell text"],
                "polygon": [
                    [round(bbox[0], 2), round(bbox[1], 2)],
                    [round(bbox[2], 2), round(bbox[1], 2)],
                    [round(bbox[2], 2), round(bbox[3], 2)],
                    [round(bbox[0], 2), round(bbox[3], 2)],
                ],
            }
            confidences = [
                float(token["confidence"])
                for token in cell.get("spans") or []
                if isinstance(token.get("confidence"), (int, float))
                and not isinstance(token.get("confidence"), bool)
                and str(token.get("text") or "").strip()
            ]
            if confidences:
                record["confidence"] = round(max(0.0, min(1.0, sum(confidences) / len(confidences))), 4)
                record["confidence_source"] = "ocr_rec_mean"
            records.append(record)
        emit_table_cells(records)
        return "<table>" + "".join("<tr>" + "".join(line) + "</tr>" for line in lines) + "</table>"
