# Copyright (c) Opendatalab. All rights reserved.
"""为缺少单元格几何的表格 HTML 补充可定位单元格块。

VLM（standard/advanced）、Flash OCR 与原生 TXT 表格路径只产出整表 HTML/文本，没有单元格坐标。
本模块复用本地表格结构模型（UNet/LynxTSR）与表内 OCR，在表格裁图上识别物理网格，再把
HTML 逻辑行列对齐到网格边界，结果写入表格块的私有键，由分析层汇总到独立附加产出。
VLM/Flash 的原有输出与 Middle JSON 字段保持不变。
"""

from __future__ import annotations

import html
import math
import re
import unicodedata
from difflib import SequenceMatcher
from typing import Any

import numpy as np
from loguru import logger

from ....types import BlockType

_NORMALIZE_RE = re.compile(r"[\W_]+")
_MIN_MATCH_TOKEN_LENGTH = 2
_MAX_HTML_CELL_SPAN = 1000
_MAX_HTML_TABLE_SLOTS = 50000
_PRIOR_WEIGHT = 0.3
_CONTAIN_MARGIN_PX = 4.0
_MAX_FIT_ITERATIONS = 4
_MIN_GAP_FRACTION = 0.25


def _numeric_score(value: object) -> float | None:
    """只接受有限数值原始分数，缺失或非法时返回 None，不伪造置信度。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _normalize_text(value: str) -> str:
    """归一化匹配文本：NFKC、小写并去除空白与标点。"""
    if not value:
        return ""
    return _NORMALIZE_RE.sub("", unicodedata.normalize("NFKC", value).lower())


def _bigrams(normalized: str) -> set[str]:
    """收集字符二元组，用于模糊匹配前的快速筛选。"""
    if len(normalized) < 2:
        return set()
    return {normalized[index : index + 2] for index in range(len(normalized) - 1)}


def _match_score(token_norm: str, cell_norm: str, cell_bigrams: set[str] | None = None) -> float:
    """计算 OCR token 与单元格文本的匹配分；无依据时返回 0。"""
    if len(token_norm) < _MIN_MATCH_TOKEN_LENGTH or not cell_norm:
        return 0.0
    if token_norm in cell_norm:
        return 1.0
    if len(token_norm) < 4 or len(cell_norm) < 4:
        return 0.0
    if cell_bigrams is not None:
        grams = _bigrams(token_norm)
        if grams and len(grams & cell_bigrams) < max(1, math.ceil(0.5 * len(grams))):
            return 0.0
    matcher = SequenceMatcher(None, token_norm, cell_norm, autojunk=False)
    match = matcher.find_longest_match(0, len(token_norm), 0, len(cell_norm))
    if match.size >= max(3, int(0.7 * len(token_norm))):
        return 0.8 * match.size / len(token_norm)
    return 0.0


def _positive_span(value: object) -> int:
    """解析 HTML 表格跨度，非法或异常值退化为 1。"""
    try:
        span = int(str(value).strip()) if value is not None else 1
    except (TypeError, ValueError):
        return 1
    if span <= 0 or span > _MAX_HTML_CELL_SPAN:
        return 1
    return span


def parse_html_table_cells(table_html: str) -> list[dict[str, Any]] | None:
    """把表格 HTML 解析为带逻辑行列、跨度和文本片段的单元格列表。"""
    if not table_html or "<table" not in table_html.lower():
        return None
    from docvortex.content.table import build_table_state_from_html

    try:
        state = build_table_state_from_html(table_html)
    except Exception:
        return None
    if state is None or not state.rows:
        return None
    cells: list[dict[str, Any]] = []
    occupied: dict[tuple[int, int], int] = {}
    max_cols = 0
    for row_index, row in enumerate(state.rows):
        try:
            row_cells = row.find_all(["td", "th"], recursive=False)
        except Exception:
            return None
        col = 0
        for node in row_cells:
            while (row_index, col) in occupied:
                col += 1
            row_span = _positive_span(node.get("rowspan"))
            col_span = _positive_span(node.get("colspan"))
            if len(occupied) + row_span * col_span > _MAX_HTML_TABLE_SLOTS:
                return None
            cell_index = len(cells)
            for row_offset in range(row_span):
                for col_offset in range(col_span):
                    slot = (row_index + row_offset, col + col_offset)
                    if slot in occupied:
                        return None
                    occupied[slot] = cell_index
            fragment = node.decode_contents()
            text = " ".join(node.get_text(" ", strip=True).split())
            cells.append(
                {
                    "row": row_index,
                    "col": col,
                    "row_span": row_span,
                    "col_span": col_span,
                    "text": text,
                    "html": fragment,
                }
            )
            col += col_span
            max_cols = max(max_cols, col)
    if not cells or max_cols <= 0:
        return None
    row_count = max(int(cell["row"]) + int(cell["row_span"]) for cell in cells)
    if len(occupied) != row_count * max_cols:
        # 存在空洞的非矩形网格无法与物理网格可靠对齐，保守放弃。
        return None
    return cells


def _token_bbox(quad: Any) -> tuple[float, float, float, float]:
    """把 OCR 四点框转换为外接矩形。"""
    points = np.asarray(quad, dtype=float).reshape(-1, 2)
    return (
        float(points[:, 0].min()),
        float(points[:, 1].min()),
        float(points[:, 0].max()),
        float(points[:, 1].max()),
    )


def _recognize_structure_cells(
    upright_crop: np.ndarray, context: Any
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """在表格裁图上运行表内 OCR 与表格结构模型，返回单元格几何和匹配用 token。"""
    from ....model.ocr.image import rgb_to_bgr
    from ....model.table import selection
    from ....model.table.cells import collect_table_cells
    from . import tables

    table_ocr_model = context.table_ocr_model
    raw_results = tables._run_table_ocr(table_ocr_model, rgb_to_bgr(upright_crop), None)
    raw_items = raw_results[0] if raw_results else None
    model_tokens: list[list[Any]] = []
    match_tokens: list[dict[str, Any]] = []
    for item in raw_items or []:
        if not item or len(item) < 2:
            continue
        box, rec = item[0], item[1]
        if not rec or len(rec) < 2:
            continue
        text = tables._normalize_medium_content(rec[0])
        if not text:
            continue
        score = float(rec[1]) if isinstance(rec[1], (int, float)) and not isinstance(rec[1], bool) else 0.0
        model_tokens.append([np.asarray(box, dtype=np.float32), html.escape(text), score])
        x0, y0, x1, y1 = _token_bbox(box)
        match_tokens.append(
            {
                "box": (x0, y0, x1, y1),
                "cx": (x0 + x1) / 2.0,
                "cy": (y0 + y1) / 2.0,
                "norm": _normalize_text(text),
                "score": score,
            }
        )
    with collect_table_cells() as collected:
        selection.recognize_table(context, upright_crop, model_tokens, frozenset())
    return [dict(cell) for cell in collected], match_tokens


def _isotonic_increasing(values: list[float], weights: list[float]) -> list[float]:
    """加权保序回归（PAVA），输出非递减序列。"""
    blocks: list[list[float]] = []
    for value, weight in zip(values, weights, strict=True):
        blocks.append([value, float(weight), 1.0])
        while len(blocks) >= 2 and blocks[-2][0] > blocks[-1][0]:
            value2, weight2, count2 = blocks.pop()
            value1, weight1, count1 = blocks.pop()
            total_weight = weight1 + weight2
            blocks.append([(value1 * weight1 + value2 * weight2) / total_weight, total_weight, count1 + count2])
    result: list[float] = []
    for value, _weight, count in blocks:
        result.extend([value] * int(count))
    return result


def _median_or_none(samples: list[float]) -> float | None:
    """返回样本中位数，空样本返回 None。"""
    return float(np.median(samples)) if samples else None


def _fill_missing_edges(samples: list[list[float]], limit: float) -> np.ndarray:
    """由边界样本中位数补齐缺失边界并裁剪到裁图范围。"""
    medians = [_median_or_none(values) for values in samples]
    known = [(index, value) for index, value in enumerate(medians) if value is not None]
    edge_count = len(samples)
    if not known:
        return np.linspace(0.0, limit, edge_count)
    filled: list[float] = []
    for index in range(edge_count):
        value = medians[index]
        if value is not None:
            filled.append(value)
            continue
        previous = max(((k, v) for k, v in known if k < index), default=None)
        following = min(((k, v) for k, v in known if k > index), default=None)
        if previous is not None and following is not None:
            ratio = (index - previous[0]) / (following[0] - previous[0])
            filled.append(previous[1] + ratio * (following[1] - previous[1]))
        elif previous is not None:
            filled.append(previous[1])
        elif following is not None:
            filled.append(following[1])
        else:
            filled.append(0.0)
    ordered = _isotonic_increasing([min(max(v, 0.0), limit) for v in filled], [1.0] * edge_count)
    ordered[0] = 0.0
    ordered[-1] = limit
    return np.asarray(ordered, dtype=float)


def _structure_grid_edges(
    structure_cells: list[dict[str, Any]], crop_width: int, crop_height: int
) -> tuple[np.ndarray, np.ndarray, int, int]:
    """由结构模型单元格恢复物理行/列边界。"""
    row_count = max(cell["row"] + cell["row_span"] for cell in structure_cells)
    col_count = max(cell["col"] + cell["col_span"] for cell in structure_cells)
    row_samples: list[list[float]] = [[] for _ in range(row_count + 1)]
    col_samples: list[list[float]] = [[] for _ in range(col_count + 1)]
    for cell in structure_cells:
        x0, y0, x1, y1 = (float(value) for value in cell["bbox"])
        row = int(cell["row"])
        col = int(cell["col"])
        row_samples[row].append(y0)
        row_samples[row + int(cell["row_span"])].append(y1)
        col_samples[col].append(x0)
        col_samples[col + int(cell["col_span"])].append(x1)
    return (
        _fill_missing_edges(row_samples, float(crop_height)),
        _fill_missing_edges(col_samples, float(crop_width)),
        row_count,
        col_count,
    )


def _fit_edges(
    estimates: list[tuple[int, float, float]],
    edge_count: int,
    physical_edges: np.ndarray,
    limit: float,
) -> np.ndarray:
    """把锚点给出的边界估计拟合为单调边界序列，未覆盖边界回退到物理边界比例先验。"""
    prior = np.interp(
        np.linspace(0.0, float(len(physical_edges) - 1), edge_count),
        np.arange(len(physical_edges), dtype=float),
        physical_edges,
    )
    samples: list[list[float]] = [[] for _ in range(edge_count)]
    for index, value, weight in estimates:
        if 0 < index < edge_count - 1 and weight > 0:
            samples[index].append(min(max(float(value), 0.0), limit))
    values: list[float] = []
    weights: list[float] = []
    for index in range(edge_count):
        if index == 0:
            values.append(0.0)
            weights.append(1e6)
        elif index == edge_count - 1:
            values.append(limit)
            weights.append(1e6)
        else:
            prior_value = min(max(float(prior[index]), 0.0), limit)
            if samples[index]:
                # 以中位数抗单个误配/跨区 token 的离群影响，并让比例先验参与投票。
                votes = sorted([*samples[index], prior_value])
                middle = len(votes) // 2
                estimate = votes[middle] if len(votes) % 2 else (votes[middle - 1] + votes[middle]) / 2
                values.append(estimate)
                weights.append(len(samples[index]) + _PRIOR_WEIGHT)
            else:
                values.append(prior_value)
                weights.append(_PRIOR_WEIGHT)
    # 用先验间距的下限防止保序回归把空行/空列压成零高度；不影响有锚点且间距正常的边界。
    offsets = [0.0] * edge_count
    for index in range(1, edge_count):
        prior_gap = max(0.0, float(prior[index] - prior[index - 1]))
        offsets[index] = offsets[index - 1] + _MIN_GAP_FRACTION * prior_gap
    shifted_values = [value - offset for value, offset in zip(values, offsets, strict=True)]
    fitted = _isotonic_increasing(shifted_values, weights)
    result = [min(max(value + offset, 0.0), limit) for value, offset in zip(fitted, offsets, strict=True)]
    result[0] = 0.0
    result[-1] = limit
    return np.asarray(result, dtype=float)


def _point_in_box(x: float, y: float, box: tuple[float, float, float, float] | list[float], margin: float = 0.0) -> bool:
    """判断点是否位于矩形内（可带容差）。"""
    return box[0] - margin <= x <= box[2] + margin and box[1] - margin <= y <= box[3] + margin


def _valid_rect(rect: list[float] | tuple[float, float, float, float]) -> bool:
    """校验矩形非退化。"""
    return rect[2] > rect[0] and rect[3] > rect[1]


def _cell_rect(cell: dict[str, Any], x_edges: np.ndarray, y_edges: np.ndarray) -> list[float]:
    """按逻辑行列与跨度取单元格外接矩形。"""
    col = int(cell["col"])
    row = int(cell["row"])
    return [
        float(x_edges[col]),
        float(y_edges[row]),
        float(x_edges[col + int(cell["col_span"])]),
        float(y_edges[row + int(cell["row_span"])]),
    ]


def _physical_cell_box(
    cx: float, cy: float, structure_cells: list[dict[str, Any]], fallback: tuple[float, float, float, float]
) -> list[float]:
    """返回包含点的物理单元格框，未命中时退回 token 框。"""
    for cell in structure_cells:
        box = cell["bbox"]
        if box[0] <= cx <= box[2] and box[1] <= cy <= box[3]:
            return [float(value) for value in box]
    return [float(value) for value in fallback]


def _anchor_boxes(
    assigned: list[int | None], tokens: list[dict[str, Any]], structure_cells: list[dict[str, Any]]
) -> dict[int, list[float]]:
    """按已分配 token 汇总每个单元格的物理锚点框。"""
    boxes: dict[int, list[float]] = {}
    for token_index, cell_index in enumerate(assigned):
        if cell_index is None:
            continue
        token = tokens[token_index]
        box = _physical_cell_box(token["cx"], token["cy"], structure_cells, token["box"])
        current = boxes.get(cell_index)
        if current is None:
            boxes[cell_index] = box
        else:
            boxes[cell_index] = [
                min(current[0], box[0]),
                min(current[1], box[1]),
                max(current[2], box[2]),
                max(current[3], box[3]),
            ]
    return boxes


def _fit_grid_boundaries(
    cells: list[dict[str, Any]],
    structure_cells: list[dict[str, Any]],
    tokens: list[dict[str, Any]],
    candidates: list[list[tuple[int, float]]],
    physical_x: np.ndarray,
    physical_y: np.ndarray,
    crop_width: int,
    crop_height: int,
) -> tuple[np.ndarray, np.ndarray, set[int]]:
    """以唯一文本匹配为初始锚点迭代拟合 VLM 行列边界，返回边界和文本锚定单元格集合。"""
    row_count = max(cell["row"] + cell["row_span"] for cell in cells)
    col_count = max(cell["col"] + cell["col_span"] for cell in cells)
    assigned: list[int | None] = [
        matches[0][0] if len(matches) == 1 else None for matches in candidates
    ]

    def fit_from_assigned() -> tuple[np.ndarray, np.ndarray, dict[int, list[float]]]:
        """按当前 token 归属重新估算物理锚点框并拟合行列边界。"""
        boxes = _anchor_boxes(assigned, tokens, structure_cells)
        row_estimates_single: list[tuple[int, float, float]] = []
        col_estimates_single: list[tuple[int, float, float]] = []
        row_estimates_all: list[tuple[int, float, float]] = []
        col_estimates_all: list[tuple[int, float, float]] = []
        for cell_index, box in boxes.items():
            cell = cells[cell_index]
            row = int(cell["row"])
            col = int(cell["col"])
            row_span = int(cell["row_span"])
            col_span = int(cell["col_span"])
            row_entries = [(row, box[1], 1.0), (row + row_span, box[3], 1.0)]
            col_entries = [(col, box[0], 1.0), (col + col_span, box[2], 1.0)]
            row_estimates_all.extend(row_entries)
            col_estimates_all.extend(col_entries)
            if row_span == 1:
                row_estimates_single.extend(row_entries)
            if col_span == 1:
                col_estimates_single.extend(col_entries)
        row_estimates = row_estimates_single if len({item[0] for item in row_estimates_single}) >= 2 else row_estimates_all
        col_estimates = col_estimates_single if len({item[0] for item in col_estimates_single}) >= 2 else col_estimates_all
        y_edges = _fit_edges(row_estimates, row_count + 1, physical_y, float(crop_height))
        x_edges = _fit_edges(col_estimates, col_count + 1, physical_x, float(crop_width))
        return x_edges, y_edges, boxes

    x_edges, y_edges, boxes = fit_from_assigned()
    for _iteration in range(_MAX_FIT_ITERATIONS):
        rects = [_cell_rect(cell, x_edges, y_edges) for cell in cells]
        changed = False
        for token_index, token in enumerate(tokens):
            if assigned[token_index] is not None or not candidates[token_index]:
                continue
            hits = [
                cell_index
                for cell_index, _score in candidates[token_index]
                if _point_in_box(token["cx"], token["cy"], rects[cell_index], _CONTAIN_MARGIN_PX)
            ]
            if len(hits) == 1:
                assigned[token_index] = hits[0]
                changed = True
        if not changed:
            break
        x_edges, y_edges, boxes = fit_from_assigned()
    return x_edges, y_edges, set(boxes)


def _tokens_in_box(
    tokens: list[dict[str, Any]], box: tuple[float, float, float, float] | list[float], margin: float = 2.0
) -> tuple[int, float | None]:
    """统计落在框内的 OCR token 数量与其 rec 分数均值（原始信号）。"""
    scores = [
        token["score"]
        for token in tokens
        if _point_in_box(token["cx"], token["cy"], box, margin)
    ]
    if not scores:
        return 0, None
    return len(scores), round(sum(scores) / len(scores), 4)


def _unlocalized_cell(
    cell: dict[str, Any], block_score: float | None, *, bbox_source: str = "unavailable"
) -> dict[str, Any]:
    """保留无法给出有效坐标的 HTML 单元格，并明确标注原因。"""
    return {
        "row": int(cell["row"]),
        "col": int(cell["col"]),
        "row_span": int(cell["row_span"]),
        "col_span": int(cell["col_span"]),
        "bbox": None,
        "text": str(cell.get("text") or ""),
        "html": str(cell.get("html") or ""),
        "localized": False,
        "bbox_source": bbox_source,
        "text_anchored": False,
        "cell_source": "vlm_html",
        "signals": {
            "text_source": "vlm_table_html",
            "vlm_block_score": block_score,
            "ocr_match_count": 0,
            "ocr_match_mean_score": None,
        },
    }


def _localize_html_cells(
    html_cells: list[dict[str, Any]],
    structure_cells: list[dict[str, Any]],
    tokens: list[dict[str, Any]],
    crop_width: int,
    crop_height: int,
    block_score: float | None,
) -> list[dict[str, Any]]:
    """把表格 HTML 的逻辑行列对齐到物理网格；结构模型不可用时诚实返回未定位块。"""
    ordered = sorted(html_cells, key=lambda cell: (int(cell["row"]), int(cell["col"])))
    if not structure_cells:
        return [_unlocalized_cell(cell, block_score) for cell in ordered]
    vlm_rows = max(int(cell["row"]) + int(cell["row_span"]) for cell in ordered)
    vlm_cols = max(int(cell["col"]) + int(cell["col_span"]) for cell in ordered)
    physical_y, physical_x, physical_rows, physical_cols = _structure_grid_edges(
        structure_cells, crop_width, crop_height
    )
    cell_norms = [_normalize_text(str(cell.get("text") or "")) for cell in ordered]
    cell_bigrams = [_bigrams(norm) for norm in cell_norms]
    candidates: list[list[tuple[int, float]]] = []
    for token in tokens:
        token_norm = token["norm"]
        matches: list[tuple[int, float]] = []
        if token_norm:
            for cell_index, cell_norm in enumerate(cell_norms):
                score = _match_score(token_norm, cell_norm, cell_bigrams[cell_index])
                if score > 0:
                    matches.append((cell_index, score))
        candidates.append(matches)

    if physical_rows == vlm_rows and physical_cols == vlm_cols:
        x_edges = np.asarray(physical_x, dtype=float)
        y_edges = np.asarray(physical_y, dtype=float)
        bbox_source = "structure_grid"
        rects = [_cell_rect(cell, x_edges, y_edges) for cell in ordered]
        anchored: set[int] = set()
        for token_index, token in enumerate(tokens):
            hits = [
                cell_index
                for cell_index, _score in candidates[token_index]
                if _point_in_box(token["cx"], token["cy"], rects[cell_index], _CONTAIN_MARGIN_PX)
            ]
            if len(hits) == 1:
                anchored.add(hits[0])
    else:
        x_edges, y_edges, anchored = _fit_grid_boundaries(
            ordered,
            structure_cells,
            tokens,
            candidates,
            physical_x,
            physical_y,
            crop_width,
            crop_height,
        )
        rects = [_cell_rect(cell, x_edges, y_edges) for cell in ordered]
        bbox_source = "fitted_grid"

    records: list[dict[str, Any]] = []
    for cell_index, cell in enumerate(ordered):
        rect = rects[cell_index]
        bbox = [round(value, 2) for value in rect] if _valid_rect(rect) else None
        if bbox is not None:
            bbox = [min(max(bbox[0], 0.0), float(crop_width)), min(max(bbox[1], 0.0), float(crop_height)),
                    min(max(bbox[2], 0.0), float(crop_width)), min(max(bbox[3], 0.0), float(crop_height))]
            if not _valid_rect(bbox):
                bbox = None
        if bbox is None:
            # 模型可用但拟合边界退化（例如 VLM 插入的空行/空列）单独标注，区别于模型不可用。
            records.append(_unlocalized_cell(cell, block_score, bbox_source=bbox_source))
            continue
        matched_scores = [
            token["score"]
            for token_index, token in enumerate(tokens)
            if any(candidate_index == cell_index for candidate_index, _ in candidates[token_index])
            and _point_in_box(token["cx"], token["cy"], bbox, _CONTAIN_MARGIN_PX)
        ]
        records.append(
            {
                "row": int(cell["row"]),
                "col": int(cell["col"]),
                "row_span": int(cell["row_span"]),
                "col_span": int(cell["col_span"]),
                "bbox": bbox,
                "text": str(cell.get("text") or ""),
                "html": str(cell.get("html") or ""),
                "localized": True,
                "bbox_source": bbox_source,
                "text_anchored": cell_index in anchored,
                "cell_source": "vlm_html",
                "signals": {
                    "text_source": "vlm_table_html",
                    "vlm_block_score": block_score,
                    "ocr_match_count": len(matched_scores),
                    "ocr_match_mean_score": round(sum(matched_scores) / len(matched_scores), 4)
                    if matched_scores
                    else None,
                },
            }
        )
    return records


def _structure_cell_records(
    structure_cells: list[dict[str, Any]],
    tokens: list[dict[str, Any]],
    block_score: float | None,
    cell_text: Any,
) -> list[dict[str, Any]]:
    """没有 HTML 行列可用时（如 Flash 纯文本表），直接输出结构模型的物理单元格。"""
    ordered = sorted(structure_cells, key=lambda cell: (int(cell["row"]), int(cell["col"])))
    records: list[dict[str, Any]] = []
    for cell in ordered:
        bbox = [float(value) for value in cell["bbox"]]
        if not _valid_rect(bbox):
            continue
        fragment = str(cell.get("html") or "")
        count, mean_score = _tokens_in_box(tokens, bbox)
        record: dict[str, Any] = {
            "row": int(cell["row"]),
            "col": int(cell["col"]),
            "row_span": int(cell["row_span"]),
            "col_span": int(cell["col_span"]),
            "bbox": bbox,
            "text": cell_text(fragment),
            "html": fragment,
            "localized": True,
            "bbox_source": "structure_grid",
            "text_anchored": True,
            "cell_source": "structure_model",
            "signals": {
                "text_source": "structure_model_ocr",
                "vlm_block_score": block_score,
                "ocr_match_count": count,
                "ocr_match_mean_score": mean_score,
            },
        }
        if cell.get("polygon") is not None:
            record["polygon"] = cell["polygon"]
        if cell.get("confidence") is not None:
            record["confidence"] = cell["confidence"]
            if cell.get("confidence_source"):
                record["confidence_source"] = cell["confidence_source"]
        records.append(record)
    return records


def _enhance_table_block(
    block: dict[str, Any], page_image: np.ndarray, page_size: tuple[int, int], context: Any
) -> list[dict[str, Any]]:
    """为单个表格块生成页面归一化坐标的附加单元格记录。"""
    from . import tables

    table_bbox = tables._table_crop_bbox(block.get("bbox"), page_size)
    if table_bbox is None:
        return []
    x0, y0, x1, y1 = table_bbox
    table_crop = page_image[y0:y1, x0:x1]
    if table_crop.size == 0:
        return []
    angle = tables._normalize_visual_block_angle(block.get("angle", 0))
    upright_crop = tables._rotate_visual_block_image_to_upright(table_crop, angle)
    crop_height, crop_width = upright_crop.shape[:2]
    if crop_height <= 0 or crop_width <= 0:
        return []
    content = block.get("content")
    html_cells = parse_html_table_cells(content if isinstance(content, str) else "")
    structure_cells: list[dict[str, Any]] = []
    match_tokens: list[dict[str, Any]] = []
    try:
        structure_cells, match_tokens = _recognize_structure_cells(upright_crop, context)
    except Exception as exc:
        if html_cells:
            logger.warning("Table structure model unavailable for cell localization: bbox={}, error={}", block.get("bbox"), exc)
        else:
            logger.warning("Table cell localization skipped: bbox={}, error={}", block.get("bbox"), exc)
    block_score = _numeric_score(block.get("score"))
    if html_cells:
        raw_records = _localize_html_cells(
            html_cells, structure_cells, match_tokens, int(crop_width), int(crop_height), block_score
        )
    elif structure_cells:
        raw_records = _structure_cell_records(structure_cells, match_tokens, block_score, tables._table_cell_text)
    else:
        return []
    task = {
        "page_size": page_size,
        "table_bbox": table_bbox,
        "table_img": upright_crop,
        "angle": angle,
    }
    return tables._page_table_cells(raw_records, task)


def enhance_window_table_cells(
    model_list: list[list[dict[str, Any]]], np_images: list[np.ndarray], context: Any
) -> None:
    """为窗口内缺少单元格几何的表格块追加附加单元格记录（私有键 _vlm_table_cells）。"""
    for page_index, page_blocks in enumerate(model_list):
        if page_index >= len(np_images):
            break
        page_image = np_images[page_index]
        if not isinstance(page_image, np.ndarray) or page_image.ndim < 2:
            continue
        page_size = (int(page_image.shape[1]), int(page_image.shape[0]))
        for block in page_blocks:
            if block.get("type") != BlockType.TABLE:
                continue
            if "_table_cells" in block or "_vlm_table_cells" in block:
                continue
            content = block.get("content")
            if not isinstance(content, str) or not content.strip() or block.get("bbox") is None:
                continue
            try:
                cells = _enhance_table_block(block, page_image, page_size, context)
            except Exception as exc:
                logger.warning(
                    "Additional table cell localization failed: page_idx={}, bbox={}, error={}",
                    page_index,
                    block.get("bbox"),
                    exc,
                )
                continue
            if cells:
                block["_vlm_table_cells"] = cells


__all__ = ["enhance_window_table_cells", "parse_html_table_cells"]
