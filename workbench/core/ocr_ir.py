"""公共识别 IR（ocr-ir/1）的读写与校验。

契约（与 PaddleOCR-VL 适配器共用，顶层 ``ocr_ir.json`` 放在任务 ``output/`` 目录）::

    {
      "schema_version": "ocr-ir/1",
      "backend": {"id": "mineru|paddleocr_vl", "profile": "basic|standard|advanced|flash|v1.8", "engine": "...", "version": "..."},
      "source": {"file": "...", "sha256": "...", "page_count": n},
      "capabilities": {
        "block_bbox": true, "cell_bbox": true|false, "reading_order": true, "html_tables": true,
        "confidence": "full|layout_only|none", "polygon": false, "page_image": true,
        "image_crops": true, "multi_page_postprocess": ["merge_tables", "relevel_titles"],
        "chart_seal_default_image": false
      },
      "pages": [{"index": 0, "width": 1240, "height": 1754, "image": "pages/page_0.png"}],
      "blocks": [{"id": "p0-b0", "page": 0, "type": "text", "source_label": "...", "bbox": [x0,y0,x1,y1],
                  "source_bbox_px": [...], "text": "...", "html": null, "order": 0, "parent_table": null,
                  "confidence": null, "image_path": null}],
      "tables": [{"id": "p0-t0", "page": 0, "block_id": "p0-b5", "bbox": [...], "html": "...",
                  "n_row": 3, "n_col": 4, "merged_across_pages": false, "continued_from": null}],
      "table_cells": [{"id": "p0-t0-r0c0", "table_id": "p0-t0", "page": 0, "row": 0, "col": 0,
                       "row_span": 1, "col_span": 1, "bbox": [...], "text": "...", "html": "..."}],
      "doc": {"postprocess_markdown": "..."}
    }

规则：bbox 为相对 ``pages[].width/height`` 的归一化 [0,1]；不支持的能力写 null/空数组并在
capabilities 标 false，绝不伪造坐标或置信度。本模块只做结构校验与轻量归一化，不猜测/补全数据。
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

OCR_IR_SCHEMA = "ocr-ir/1"
OCR_IR_FILENAME = "ocr_ir.json"
CONFIDENCE_LEVELS = ("full", "layout_only", "none")
BLOCK_TYPES = (
    "text", "doc_title", "paragraph_title", "header", "footer", "page_number", "list",
    "image", "seal", "chart", "table", "table_caption", "table_footnote", "formula", "other",
)
BOOL_CAPABILITIES = (
    "block_bbox", "cell_bbox", "reading_order", "html_tables", "polygon",
    "page_image", "image_crops", "chart_seal_default_image",
)
DEFAULT_CAPABILITIES: dict[str, Any] = {
    "block_bbox": False,
    "cell_bbox": False,
    "reading_order": False,
    "html_tables": False,
    "confidence": "none",
    "polygon": False,
    "page_image": False,
    "image_crops": False,
    "multi_page_postprocess": [],
    "chart_seal_default_image": False,
}


def normalize_capabilities(raw: Any) -> dict[str, Any]:
    """用默认值补齐能力字段（不改变已有值）；非法类型回退默认值。"""
    caps = dict(DEFAULT_CAPABILITIES)
    caps["multi_page_postprocess"] = []
    if not isinstance(raw, dict):
        return caps
    for key in BOOL_CAPABILITIES:
        if key in raw:
            caps[key] = bool(raw[key])
    conf = raw.get("confidence")
    if conf in CONFIDENCE_LEVELS:
        caps["confidence"] = conf
    mp = raw.get("multi_page_postprocess")
    if isinstance(mp, list):
        caps["multi_page_postprocess"] = [str(item) for item in mp if isinstance(item, (str, int, float))]
    return caps


def _is_number(value: Any) -> bool:
    """是否为有限数值（排除 bool）。"""
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value))


def check_bbox(value: Any, *, path: str) -> list[str]:
    """校验归一化 bbox：必须是 4 个 [0,1] 内数值且 x1>x0、y1>y0。"""
    if value is None:
        return []
    if not isinstance(value, (list, tuple)) or len(value) != 4:
        return [f"{path} 必须是 [x0,y0,x1,y1] 4 个数字或 null"]
    if not all(_is_number(v) for v in value):
        return [f"{path} 含非数值元素"]
    x0, y0, x1, y1 = (float(v) for v in value)
    if min(x0, y0) < 0.0 or max(x1, y1) > 1.0:
        return [f"{path} 超出归一化范围 [0,1]：{list(value)}"]
    if x1 <= x0 or y1 <= y0:
        return [f"{path} 需要满足 x1>x0 且 y1>y0：{list(value)}"]
    return []


def _extract_polygon(raw: Any) -> tuple[list[list[float]] | None, str | None]:
    """解析归一化 polygon（[[x,y],...] / [{x,y},...] / 平铺偶数数组）并校验。返回 (点列表, 错误)。"""
    if raw is None:
        return None, None
    if not isinstance(raw, (list, tuple)):
        return None, "必须是 ≥3 个归一化 [x,y] 点组成的数组"
    points: list[list[float]] = []
    if len(raw) >= 3 and all(isinstance(p, (list, tuple)) and len(p) == 2 for p in raw):
        for p in raw:
            if not (_is_number(p[0]) and _is_number(p[1])):
                return None, "含非数值坐标"
            points.append([float(p[0]), float(p[1])])
    elif len(raw) >= 3 and all(isinstance(p, dict) and "x" in p and "y" in p for p in raw):
        for p in raw:
            if not (_is_number(p["x"]) and _is_number(p["y"])):
                return None, "含非数值坐标"
            points.append([float(p["x"]), float(p["y"])])
    elif len(raw) >= 6 and len(raw) % 2 == 0 and all(_is_number(v) for v in raw):
        for i in range(0, len(raw), 2):
            points.append([float(raw[i]), float(raw[i + 1])])
    else:
        return None, "必须是 ≥3 个归一化 [x,y] 点组成的数组（支持 [[x,y],...] / [{x,y},...] / 平铺偶数数组）"
    if len(points) < 3:
        return None, "至少需要 3 个点"
    if any(min(x, y) < 0.0 or max(x, y) > 1.0 for x, y in points):
        return None, "有点超出归一化范围 [0,1]"
    area2 = 0.0
    for i in range(len(points)):
        x1, y1 = points[i]
        x2, y2 = points[(i + 1) % len(points)]
        area2 += x1 * y2 - x2 * y1
    if abs(area2) / 2.0 <= 1e-12:
        return None, "面积退化（所有点共线或重合）"
    return points, None


def normalize_polygon(value: Any) -> list[list[float]] | None:
    """把 IR polygon 规范化为 [[x,y], ...]（归一化 [0,1]）；非法返回 None（不伪造、不裁剪）。"""
    points, error = _extract_polygon(value)
    return points if error is None else None


def check_polygon(value: Any, *, path: str) -> list[str]:
    """校验可选 polygon 字段：≥3 点、归一化 [0,1]、非退化。"""
    if value is None:
        return []
    _points, error = _extract_polygon(value)
    if error:
        return [f"{path} {error}"]
    return []


def check_bbox_px(value: Any, *, path: str) -> list[str]:
    """校验像素 bbox（可选字段）：4 个非负数值。"""
    if value is None:
        return []
    if not isinstance(value, (list, tuple)) or len(value) != 4:
        return [f"{path} 必须是 4 个数字或 null"]
    if not all(_is_number(v) for v in value):
        return [f"{path} 含非数值元素"]
    if any(float(v) < 0 for v in value):
        return [f"{path} 不能为负数"]
    return []


def _check_int(value: Any, *, path: str, minimum: int = 0, allow_none: bool = False) -> list[str]:
    """校验整数（排除 bool）。"""
    if value is None:
        return [] if allow_none else [f"{path} 缺失"]
    if not isinstance(value, int) or isinstance(value, bool):
        return [f"{path} 必须是整数"]
    if value < minimum:
        return [f"{path} 不能小于 {minimum}"]
    return []


def _check_str(value: Any, *, path: str, allow_none: bool = True, non_empty: bool = False) -> list[str]:
    """校验字符串字段。"""
    if value is None:
        if allow_none:
            return []
        return [f"{path} 缺失"]
    if not isinstance(value, str):
        return [f"{path} 必须是字符串"]
    if non_empty and not value.strip():
        return [f"{path} 不能为空字符串"]
    return []


def validate_ir(data: Any) -> list[str]:
    """校验 ocr-ir/1 结构；返回错误列表（空列表表示通过）。不修改入参。"""
    errors: list[str] = []
    if not isinstance(data, dict):
        return ["顶层必须是 JSON 对象"]
    if data.get("schema_version") != OCR_IR_SCHEMA:
        errors.append(f"schema_version 必须为 {OCR_IR_SCHEMA}（实际 {data.get('schema_version')!r}）")

    backend = data.get("backend")
    if not isinstance(backend, dict):
        errors.append("backend 必须是对象")
    else:
        errors.extend(_check_str(backend.get("id"), path="backend.id", allow_none=False, non_empty=True))
        for key in ("profile", "engine", "version"):
            errors.extend(_check_str(backend.get(key), path=f"backend.{key}", allow_none=True))

    source = data.get("source")
    if not isinstance(source, dict):
        errors.append("source 必须是对象")
    else:
        errors.extend(_check_str(source.get("file"), path="source.file", allow_none=False))
        errors.extend(_check_str(source.get("sha256"), path="source.sha256", allow_none=True))
        errors.extend(_check_int(source.get("page_count"), path="source.page_count", minimum=0, allow_none=True))

    capabilities = data.get("capabilities")
    caps: dict[str, Any] = {}
    if not isinstance(capabilities, dict):
        errors.append("capabilities 必须是对象")
    else:
        caps = capabilities
        for key in BOOL_CAPABILITIES:
            if key in capabilities and not isinstance(capabilities[key], bool):
                errors.append(f"capabilities.{key} 必须是布尔值")
        if "cell_bbox" not in capabilities:
            errors.append("capabilities.cell_bbox 缺失（能力矩阵依赖该字段）")
        if capabilities.get("confidence") not in CONFIDENCE_LEVELS:
            errors.append(f"capabilities.confidence 必须是 {'/'.join(CONFIDENCE_LEVELS)} 之一")
        mp = capabilities.get("multi_page_postprocess")
        if mp is not None and not (isinstance(mp, list) and all(isinstance(x, str) for x in mp)):
            errors.append("capabilities.multi_page_postprocess 必须是字符串数组")
    norm_caps = normalize_capabilities(caps)

    page_indices: set[int] = set()
    pages = data.get("pages")
    if not isinstance(pages, list):
        errors.append("pages 必须是数组")
        pages = []
    for i, page in enumerate(pages):
        prefix = f"pages[{i}]"
        if not isinstance(page, dict):
            errors.append(f"{prefix} 必须是对象")
            continue
        errs = _check_int(page.get("index"), path=f"{prefix}.index")
        errors.extend(errs)
        if isinstance(page.get("index"), int) and not isinstance(page.get("index"), bool):
            if page["index"] in page_indices:
                errors.append(f"{prefix}.index 重复：{page['index']}")
            page_indices.add(page["index"])
        for key in ("width", "height"):
            val = page.get(key)
            if not _is_number(val):
                errors.append(f"{prefix}.{key} 必须是数值")
            elif float(val) < 0:
                errors.append(f"{prefix}.{key} 不能为负数")
        errors.extend(_check_str(page.get("image"), path=f"{prefix}.image", allow_none=True))

    blocks = data.get("blocks")
    if not isinstance(blocks, list):
        errors.append("blocks 必须是数组")
        blocks = []
    block_ids: set[str] = set()
    any_block_bbox = False
    page_orders: set[tuple[int, int]] = set()
    for i, block in enumerate(blocks):
        prefix = f"blocks[{i}]"
        if not isinstance(block, dict):
            errors.append(f"{prefix} 必须是对象")
            continue
        bid = block.get("id")
        errors.extend(_check_str(bid, path=f"{prefix}.id", allow_none=False, non_empty=True))
        if isinstance(bid, str):
            if bid in block_ids:
                errors.append(f"{prefix}.id 重复：{bid}")
            block_ids.add(bid)
        errors.extend(_check_int(block.get("page"), path=f"{prefix}.page"))
        btype = block.get("type")
        if btype not in BLOCK_TYPES:
            errors.append(f"{prefix}.type 不支持：{btype!r}（可选 {', '.join(BLOCK_TYPES)}）")
        bbox = block.get("bbox")
        if bbox is not None:
            any_block_bbox = True
        errors.extend(check_bbox(bbox, path=f"{prefix}.bbox"))
        errors.extend(check_bbox_px(block.get("source_bbox_px"), path=f"{prefix}.source_bbox_px"))
        errors.extend(_check_str(block.get("source_label"), path=f"{prefix}.source_label", allow_none=True))
        errors.extend(_check_str(block.get("text"), path=f"{prefix}.text", allow_none=True))
        errors.extend(_check_str(block.get("html"), path=f"{prefix}.html", allow_none=True))
        errors.extend(_check_int(block.get("order"), path=f"{prefix}.order"))
        errors.extend(_check_str(block.get("parent_table"), path=f"{prefix}.parent_table", allow_none=True))
        errors.extend(_check_str(block.get("image_path"), path=f"{prefix}.image_path", allow_none=True))
        conf = block.get("confidence")
        if conf is not None:
            if not _is_number(conf) or not (0.0 <= float(conf) <= 1.0):
                errors.append(f"{prefix}.confidence 必须是 [0,1] 数值或 null")
        if block.get("polygon") is not None and not norm_caps.get("polygon"):
            errors.append(f"{prefix}.polygon 非空但 capabilities.polygon=false（不支持的能力不得伪造）")
        errors.extend(check_polygon(block.get("polygon"), path=f"{prefix}.polygon"))
        if page_indices and isinstance(block.get("page"), int) and block["page"] not in page_indices:
            errors.append(f"{prefix}.page={block['page']} 不在 pages 索引中")
        if isinstance(block.get("page"), int) and isinstance(block.get("order"), int):
            sig = (block["page"], block["order"])
            if sig in page_orders:
                errors.append(f"{prefix} 与其它块 (page={sig[0]}, order={sig[1]}) 重复")
            page_orders.add(sig)
    if caps.get("block_bbox") is False and any_block_bbox:
        errors.append("capabilities.block_bbox=false 但 blocks 中存在 bbox（不支持的能力不得伪造坐标）")

    tables = data.get("tables")
    if not isinstance(tables, list):
        errors.append("tables 必须是数组")
        tables = []
    table_ids: set[str] = set()
    table_pages: dict[str, int] = {}
    for i, table in enumerate(tables):
        prefix = f"tables[{i}]"
        if not isinstance(table, dict):
            errors.append(f"{prefix} 必须是对象")
            continue
        tid = table.get("id")
        errors.extend(_check_str(tid, path=f"{prefix}.id", allow_none=False, non_empty=True))
        if isinstance(tid, str):
            if tid in table_ids:
                errors.append(f"{prefix}.id 重复：{tid}")
            table_ids.add(tid)
        errors.extend(_check_int(table.get("page"), path=f"{prefix}.page"))
        if isinstance(tid, str) and isinstance(table.get("page"), int):
            table_pages[tid] = table["page"]
        block_id = table.get("block_id")
        errors.extend(_check_str(block_id, path=f"{prefix}.block_id", allow_none=True))
        if isinstance(block_id, str) and block_id and block_ids and block_id not in block_ids:
            errors.append(f"{prefix}.block_id={block_id} 未在 blocks 中找到")
        errors.extend(check_bbox(table.get("bbox"), path=f"{prefix}.bbox"))
        errors.extend(_check_str(table.get("html"), path=f"{prefix}.html", allow_none=True))
        # n_row/n_col 允许 null：后端 HTML 解析不出行列时按 null 写，工作台展示“未知”并退化为只读 HTML
        errors.extend(_check_int(table.get("n_row"), path=f"{prefix}.n_row", allow_none=True))
        errors.extend(_check_int(table.get("n_col"), path=f"{prefix}.n_col", allow_none=True))
        for key in ("merged_across_pages",):
            if key in table and not isinstance(table[key], bool):
                errors.append(f"{prefix}.{key} 必须是布尔值")
        errors.extend(_check_str(table.get("continued_from"), path=f"{prefix}.continued_from", allow_none=True))

    cells = data.get("table_cells")
    if not isinstance(cells, list):
        errors.append("table_cells 必须是数组")
        cells = []
    if caps.get("cell_bbox") is False and cells:
        errors.append("capabilities.cell_bbox=false 但 table_cells 非空（不支持的能力不得伪造单元格坐标）")
    cell_ids: set[str] = set()
    for i, cell in enumerate(cells):
        prefix = f"table_cells[{i}]"
        if not isinstance(cell, dict):
            errors.append(f"{prefix} 必须是对象")
            continue
        cid = cell.get("id")
        errors.extend(_check_str(cid, path=f"{prefix}.id", allow_none=False, non_empty=True))
        if isinstance(cid, str):
            if cid in cell_ids:
                errors.append(f"{prefix}.id 重复：{cid}")
            cell_ids.add(cid)
        tid = cell.get("table_id")
        errors.extend(_check_str(tid, path=f"{prefix}.table_id", allow_none=False, non_empty=True))
        if isinstance(tid, str) and table_ids and tid not in table_ids:
            errors.append(f"{prefix}.table_id={tid} 未在 tables 中找到")
        errors.extend(_check_int(cell.get("page"), path=f"{prefix}.page"))
        if isinstance(tid, str) and tid in table_pages and isinstance(cell.get("page"), int) and cell["page"] != table_pages[tid]:
            errors.append(f"{prefix}.page={cell['page']} 与所属表格 page={table_pages[tid]} 不一致")
        errors.extend(_check_int(cell.get("row"), path=f"{prefix}.row"))
        errors.extend(_check_int(cell.get("col"), path=f"{prefix}.col"))
        errors.extend(_check_int(cell.get("row_span"), path=f"{prefix}.row_span", minimum=1))
        errors.extend(_check_int(cell.get("col_span"), path=f"{prefix}.col_span", minimum=1))
        if cell.get("bbox") is None:
            errors.append(f"{prefix}.bbox 缺失（单元格必须有归一化 bbox）")
        errors.extend(check_bbox(cell.get("bbox"), path=f"{prefix}.bbox"))
        errors.extend(_check_str(cell.get("text"), path=f"{prefix}.text", allow_none=True))
        errors.extend(_check_str(cell.get("html"), path=f"{prefix}.html", allow_none=True))
        cell_conf = cell.get("confidence")
        if cell_conf is not None and (not _is_number(cell_conf) or not (0.0 <= float(cell_conf) <= 1.0)):
            errors.append(f"{prefix}.confidence 必须是 [0,1] 数值或 null")
        if cell.get("polygon") is not None and not norm_caps.get("polygon"):
            errors.append(f"{prefix}.polygon 非空但 capabilities.polygon=false（不支持的能力不得伪造）")
        errors.extend(check_polygon(cell.get("polygon"), path=f"{prefix}.polygon"))
    return errors


def load_ir_text(text: str) -> tuple[dict[str, Any] | None, list[str]]:
    """解析 IR JSON 文本并校验；返回 (数据, 错误)。解析失败时数据为 None。"""
    try:
        data = json.loads(text)
    except ValueError as exc:
        return None, [f"不是合法 JSON：{exc}"]
    errors = validate_ir(data)
    return (data if isinstance(data, dict) else None), errors


def load_ir_file(path: str | Path) -> tuple[dict[str, Any] | None, list[str]]:
    """读取 ocr_ir.json 并校验；文件缺失/损坏/不合法时返回 (None 或数据, 错误列表)。"""
    file_path = Path(path)
    if not file_path.is_file():
        return None, [f"文件不存在：{file_path}"]
    try:
        text = file_path.read_text(encoding="utf-8-sig")
    except OSError as exc:
        return None, [f"读取失败：{exc}"]
    return load_ir_text(text)


def write_ir_file(path: str | Path, data: dict[str, Any]) -> Path:
    """写出 ocr_ir.json（原子写）。"""
    from .util import atomic_write_json

    target = Path(path)
    atomic_write_json(target, data)
    return target


def ir_stats(ir: dict[str, Any] | None) -> dict[str, Any]:
    """IR 摘要统计（供 API/界面展示）。"""
    if not isinstance(ir, dict):
        return {"pages": 0, "blocks": 0, "tables": 0, "table_cells": 0}
    blocks = ir.get("blocks") if isinstance(ir.get("blocks"), list) else []
    tables = ir.get("tables") if isinstance(ir.get("tables"), list) else []
    cells = ir.get("table_cells") if isinstance(ir.get("table_cells"), list) else []
    pages = ir.get("pages") if isinstance(ir.get("pages"), list) else []
    by_type: dict[str, int] = {}
    for block in blocks:
        if isinstance(block, dict):
            key = str(block.get("type") or "other")
            by_type[key] = by_type.get(key, 0) + 1
    return {
        "pages": len(pages),
        "blocks": len(blocks),
        "tables": len(tables),
        "table_cells": len(cells),
        "blocks_by_type": by_type,
    }
