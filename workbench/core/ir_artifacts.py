"""IR（ocr-ir/1）与工作台内部视图之间的适配层。

- MinerU 适配器：由现有 pipeline 产物（middle_json、table_cells / extensions.mineru_table_cells、
  document_blocks 逻辑、页图、markdown）生成并写出 ``output/ocr_ir.json``；
- 视图转换：把任意后端的 ``ocr_ir.json`` 转为工作台既有视图结构（cells_payload / blocks_payload /
  page_metas），使定位、提示词、复核、跨后端对比无需感知具体后端。
"""

from __future__ import annotations

import json
import re
import shutil
from pathlib import Path
from typing import Any

from . import cells as cells_mod
from . import ocr_ir
from . import pages as pages_mod
from .ocr_ir import normalize_polygon
from .blocks import (
    IMAGE_LIKE_TYPES,
    block_content_text,
    block_image_info,
    block_type_label,
    summarize_blocks,
)
from .util import atomic_write_bytes, atomic_write_json, normalize_bbox, normalize_exact, now_iso

IR_FILENAME = ocr_ir.OCR_IR_FILENAME

_IR_TYPE_MAP = {
    "text": "text",
    "paragraph": "text",
    "title": "paragraph_title",
    "doc_title": "doc_title",
    "header": "header",
    "footer": "footer",
    "page_number": "page_number",
    "list": "list",
    "image": "image",
    "seal": "seal",
    "chart": "chart",
    "equation": "formula",
    "interline_equation": "formula",
    "inline_equation": "formula",
    "table_caption": "table_caption",
    "table_footnote": "table_footnote",
    "caption": "table_caption",
    "footnote": "table_footnote",
    "table": "table",
}

_TABLE_ID_RE = re.compile(r"^p(\d+)-t(\d+)$")
_TABLE_CELL_ID_RE = re.compile(r"^(p\d+-t\d+)-r(\d+)c(\d+)")


def ir_path(task_dir: Path) -> Path:
    """任务目录下 IR 文件路径（output/ocr_ir.json）。"""
    return task_dir / "output" / IR_FILENAME


def is_ir_backed(task_meta: dict[str, Any] | None) -> bool:
    """任务是否以 IR 作为主数据源（非 MinerU 后端或导入的 IR 任务）。"""
    if not isinstance(task_meta, dict):
        return False
    backend = str(task_meta.get("backend") or "mineru")
    return backend != "mineru" or bool(task_meta.get("ir_import"))


def load_task_ir(task_dir: Path) -> tuple[dict[str, Any] | None, list[str]]:
    """读取并校验任务的 output/ocr_ir.json。"""
    return ocr_ir.load_ir_file(ir_path(task_dir))


def _map_ir_type(mtype: str, sub_type: str | None) -> str:
    """把 Middle JSON 块类型映射为 IR 块类型（seal/chart 直接作为独立类型）。"""
    if mtype == "image" and sub_type in ("seal", "chart"):
        return sub_type
    if mtype in ("seal", "chart"):
        return mtype
    return _IR_TYPE_MAP.get(mtype, "other")


def _table_body_html(block: dict[str, Any]) -> str:
    """提取 table 块内 table_body 的 HTML/文本。"""
    content = block.get("content")
    children = content if isinstance(content, list) else [content] if content else []
    for child in children:
        if isinstance(child, dict) and child.get("type") == "table_body":
            body = child.get("content")
            if isinstance(body, str):
                return body
            if isinstance(body, list):
                return "".join(str(part) for part in body)
    return ""


def _px_bbox(bbox: list[float] | None, width: float, height: float) -> list[float] | None:
    """把归一化 bbox 换算为页图像素 bbox（仅用于 blocks[].source_bbox_px）。"""
    if not bbox or width <= 0 or height <= 0:
        return None
    return [round(bbox[0] * width, 1), round(bbox[1] * height, 1), round(bbox[2] * width, 1), round(bbox[3] * height, 1)]


def _mineru_version(middle_json: dict[str, Any] | None) -> str:
    """读取 MinerU 版本（Middle JSON metadata 优先）。"""
    meta = ((middle_json or {}).get("metadata") or {}) if isinstance(middle_json, dict) else {}
    producer = meta.get("producer") if isinstance(meta, dict) else None
    if isinstance(producer, dict) and producer.get("version"):
        return str(producer["version"])
    try:
        import mineru

        return str(getattr(mineru, "__version__", "") or "")
    except Exception:  # noqa: BLE001
        return ""


def _page_dims_from_meta(pages_meta: list[dict[str, Any]], middle_json: dict[str, Any] | None) -> dict[int, tuple[float, float]]:
    """从页元数据得到每页宽高（页图像素优先，其次布局点数×2）。"""
    dims: dict[int, tuple[float, float]] = {}
    layout = (middle_json or {}).get("extensions", {}).get("docvortex_layout") if isinstance(middle_json, dict) else None
    layout_sizes: dict[int, tuple[float, float]] = {}
    if isinstance(layout, dict):
        for page in layout.get("pages") or []:
            if isinstance(page, dict) and page.get("page_idx") is not None:
                try:
                    layout_sizes[int(page["page_idx"])] = (float(page.get("width_pt") or 0), float(page.get("height_pt") or 0))
                except (TypeError, ValueError):
                    continue
    for meta in pages_meta:
        idx = int(meta.get("page_idx", 0) or 0)
        w = float(meta.get("px_w") or 0)
        h = float(meta.get("px_h") or 0)
        if w <= 0 or h <= 0:
            lw, lh = layout_sizes.get(idx, (0.0, 0.0))
            w, h = lw * pages_mod.RENDER_SCALE, lh * pages_mod.RENDER_SCALE
        if w <= 0 or h <= 0:
            lw, lh = float(meta.get("layout_width_pt") or 0), float(meta.get("layout_height_pt") or 0)
            w, h = lw, lh
        dims[idx] = (round(w, 1) if w > 0 else 0.0, round(h, 1) if h > 0 else 0.0)
    return dims


def build_mineru_ir(
    task_dir: Path,
    task_meta: dict[str, Any],
    middle_json: dict[str, Any] | None,
    cells_payload: dict[str, Any],
    *,
    blocks_payload: dict[str, Any] | None = None,
    markdown: str | None = None,
    runner_meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """由 MinerU pipeline 产物构建 ocr-ir/1 数据（不写盘）。"""
    task_id = str(task_meta.get("id") or "")
    transforms = pages_mod.source_transforms(middle_json)
    pages_meta = pages_mod.page_metas(task_dir, task_meta, middle_json)
    dims = _page_dims_from_meta(pages_meta, middle_json)
    tier = str(task_meta.get("tier_actual") or task_meta.get("tier") or "")

    pages_ir: list[dict[str, Any]] = []
    for meta in pages_meta:
        idx = int(meta.get("page_idx", 0) or 0)
        w, h = dims.get(idx, (0.0, 0.0))
        renderable = meta.get("render_kind") not in (None, "none")
        pages_ir.append(
            {
                "index": idx,
                "width": w,
                "height": h,
                "image": f"pages/page_{idx}.png" if renderable else None,
            }
        )
    if not pages_ir:
        pages_ir = [{"index": 0, "width": 0.0, "height": 0.0, "image": None}]

    def project(page_idx: int, bbox: list[float] | None) -> list[float] | None:
        if bbox is None:
            return None
        matrix = transforms.get(str(page_idx)) if isinstance(transforms, dict) else None
        if matrix is None:
            return list(bbox)
        projected = pages_mod.project_bbox_to_source(bbox, matrix)
        return projected if projected is not None else None

    # 预扫描：表格块 -> IR 表格编号（按页内出现顺序 0 起）
    table_lookup: dict[tuple[int, str], tuple[int, str]] = {}
    tables_by_page_order: dict[int, list[dict[str, Any]]] = {}
    if isinstance(middle_json, dict):
        for i, page in enumerate(middle_json.get("pages") or []):
            if not isinstance(page, dict):
                continue
            page_idx = int(page.get("page_idx", i) or 0)
            ordinal = 0
            for block in page.get("blocks") or []:
                if not isinstance(block, dict) or block.get("type") != "table":
                    continue
                table_lookup[(page_idx, str(block.get("index")))] = (ordinal, f"p{page_idx}-t{ordinal}")
                tables_by_page_order.setdefault(page_idx, []).append(block)
                ordinal += 1

    cells_tables = {(int(t.get("page_idx", 0) or 0), str(t.get("table_index"))): t for t in cells_payload.get("tables") or []}

    # 块级版面检测分（PP-DocLayoutV4 score，弱信号）：来自 middle_json.extensions.mineru_block_scores。
    block_score_entries: list[dict[str, Any]] = []
    if isinstance(middle_json, dict) and isinstance(middle_json.get("extensions"), dict):
        raw_scores = middle_json["extensions"].get("mineru_block_scores")
        if isinstance(raw_scores, list):
            block_score_entries = [entry for entry in raw_scores if isinstance(entry, dict)]

    def match_block_score(page_idx: int, layout_bbox: list[float] | None) -> tuple[float, str] | None:
        """按页 + 布局 bbox 匹配版面检测分；匹配不到返回 None（不伪造）。"""
        if not block_score_entries or layout_bbox is None:
            return None
        best: tuple[float, str] | None = None
        best_diff = 1e9
        for entry in block_score_entries:
            try:
                if int(entry.get("page_idx", -1)) != page_idx:
                    continue
            except (TypeError, ValueError):
                continue
            score = entry.get("score")
            if not isinstance(score, (int, float)) or isinstance(score, bool):
                continue
            ebbox = normalize_bbox(entry.get("bbox"))
            if ebbox is None:
                continue
            diff = max(abs(float(a) - float(b)) for a, b in zip(ebbox, layout_bbox))
            if diff <= 0.02 and diff < best_diff:
                best_diff = diff
                best = (max(0.0, min(1.0, float(score))), str(entry.get("source") or "layout_model"))
        return best

    blocks_ir: list[dict[str, Any]] = []
    tables_ir: list[dict[str, Any]] = []
    table_cells_ir: list[dict[str, Any]] = []
    next_table_n: dict[int, int] = {}
    used_block_ids: set[str] = set()
    used_cell_ids: set[str] = set()

    def add_block(
        *,
        page_idx: int,
        order: int,
        btype: str,
        source_label: str,
        bbox: list[float] | None,
        source_bbox: list[float] | None,
        text: str,
        html: str | None = None,
        parent_table: str | None = None,
        image_path: str | None = None,
        confidence: float | None = None,
        confidence_source: str | None = None,
        level: Any = None,
    ) -> str:
        base = f"p{page_idx}-b{order}"
        block_id = base
        suffix = 2
        while block_id in used_block_ids:
            block_id = f"{base}-{suffix}"
            suffix += 1
        used_block_ids.add(block_id)
        w, h = dims.get(page_idx, (0.0, 0.0))
        entry: dict[str, Any] = {
            "id": block_id,
            "page": page_idx,
            "type": btype,
            "source_label": source_label,
            "bbox": source_bbox,
            "source_bbox_px": _px_bbox(source_bbox, w, h),
            "text": text,
            "html": html,
            "order": order,
            "parent_table": parent_table,
            "confidence": round(float(confidence), 4) if confidence is not None else None,
            "image_path": image_path or None,
        }
        if confidence_source:
            entry["confidence_source"] = confidence_source
        if level is not None:
            entry["level"] = level
        if source_bbox is not None and bbox is not None and list(source_bbox) != list(bbox):
            # 保留布局坐标供交叉核验（非契约必填字段）
            entry["layout_bbox"] = list(bbox)
        blocks_ir.append(entry)
        return block_id

    if isinstance(middle_json, dict):
        for i, page in enumerate(middle_json.get("pages") or []):
            if not isinstance(page, dict):
                continue
            page_idx = int(page.get("page_idx", i) or 0)
            order = 0
            ordinal = 0
            for block in page.get("blocks") or []:
                if not isinstance(block, dict):
                    continue
                mtype = str(block.get("type") or "unknown")
                sub_type = block.get("sub_type")
                source_label = f"{mtype}/{sub_type}" if sub_type else mtype
                if mtype in ("table_body", "image_body"):
                    continue
                if mtype == "table":
                    table_id = f"p{page_idx}-t{ordinal}"
                    table_record = cells_tables.get((page_idx, str(block.get("index"))))
                    if table_record is None:
                        page_tables = tables_by_page_order.get(page_idx) or []
                        if ordinal < len(page_tables):
                            idx_of = page_tables[ordinal].get("index")
                            table_record = cells_tables.get((page_idx, str(idx_of)))
                    content = block.get("content")
                    children = content if isinstance(content, list) else []
                    for child in children:
                        if isinstance(child, dict) and child.get("type") == "table_caption":
                            cbbox = normalize_bbox(child.get("bbox"))
                            add_block(
                                page_idx=page_idx,
                                order=order,
                                btype="table_caption",
                                source_label="table_caption",
                                bbox=cbbox,
                                source_bbox=project(page_idx, cbbox),
                                text=block_content_text(child),
                                parent_table=table_id,
                            )
                            order += 1
                    t_bbox = normalize_bbox(block.get("bbox"))
                    if t_bbox is None and isinstance(table_record, dict):
                        t_bbox = normalize_bbox(table_record.get("bbox"))
                    t_source = project(page_idx, t_bbox)
                    html = _table_body_html(block)
                    if not html and isinstance(table_record, dict):
                        html = str(table_record.get("html") or "")
                    table_score = match_block_score(page_idx, t_bbox)
                    table_block_id = add_block(
                        page_idx=page_idx,
                        order=order,
                        btype="table",
                        source_label="table",
                        bbox=t_bbox,
                        source_bbox=t_source,
                        text="",
                        html=html,
                        confidence=table_score[0] if table_score else None,
                        confidence_source=table_score[1] if table_score else None,
                    )
                    order += 1
                    cell_merge = block.get("cell_merge") if isinstance(block.get("cell_merge"), list) else None
                    table_entry: dict[str, Any] = {
                        "id": table_id,
                        "page": page_idx,
                        "block_id": table_block_id,
                        "bbox": t_source,
                        "html": html,
                        "n_row": 0,
                        "n_col": 0,
                        "merged_across_pages": bool(cell_merge and any(bool(flag) for flag in cell_merge)),
                        "continued_from": None,
                        "_continues_prev": bool(block.get("continues_prev")),
                        "_layout_bbox": t_bbox,
                    }
                    if cell_merge is not None:
                        table_entry["cell_merge"] = [1 if bool(flag) else 0 for flag in cell_merge]
                    tables_ir.append(table_entry)
                    for child in children:
                        if isinstance(child, dict) and child.get("type") == "table_footnote":
                            cbbox = normalize_bbox(child.get("bbox"))
                            add_block(
                                page_idx=page_idx,
                                order=order,
                                btype="table_footnote",
                                source_label="table_footnote",
                                bbox=cbbox,
                                source_bbox=project(page_idx, cbbox),
                                text=block_content_text(child),
                                parent_table=table_id,
                            )
                            order += 1
                    ordinal += 1
                    continue
                ir_type = _map_ir_type(mtype, sub_type)
                bbox = normalize_bbox(block.get("bbox"))
                source_bbox = project(page_idx, bbox)
                image_path = ""
                if mtype in IMAGE_LIKE_TYPES:
                    image_path, text = block_image_info(block)
                else:
                    text = block_content_text(block)
                block_score = match_block_score(page_idx, bbox)
                add_block(
                    page_idx=page_idx,
                    order=order,
                    btype=ir_type,
                    source_label=source_label,
                    bbox=bbox,
                    source_bbox=source_bbox,
                    text=text,
                    image_path=image_path or None,
                    confidence=block_score[0] if block_score else None,
                    confidence_source=block_score[1] if block_score else None,
                    level=block.get("level"),
                )
                order += 1

    # 表格单元格：按 (page, table_index) 映射到 IR 表格 id；无对应表块的单元格补建表格
    next_table_n = {page: len(blocks_) for page, blocks_ in tables_by_page_order.items()}
    table_index_to_ir: dict[tuple[int, str], str] = {}
    for (page_idx, t_index), (ordinal, tid) in table_lookup.items():
        table_index_to_ir[(page_idx, t_index)] = tid
    table_by_id = {t["id"]: t for t in tables_ir}
    for cell in cells_payload.get("cells") or []:
        if not isinstance(cell, dict):
            continue
        page_idx = int(cell.get("page_idx", 0) or 0)
        t_index = str(cell.get("table_index"))
        tid = table_index_to_ir.get((page_idx, t_index))
        if tid is None:
            n = next_table_n.get(page_idx, len([t for t in tables_ir if t["page"] == page_idx]))
            next_table_n[page_idx] = n + 1
            tid = f"p{page_idx}-t{n}"
            record = cells_tables.get((page_idx, t_index)) or {}
            t_bbox = normalize_bbox(record.get("bbox"))
            tables_ir.append(
                {
                    "id": tid,
                    "page": page_idx,
                    "block_id": "",
                    "bbox": project(page_idx, t_bbox),
                    "html": str(record.get("html") or ""),
                    "n_row": 0,
                    "n_col": 0,
                    "merged_across_pages": False,
                    "continued_from": None,
                    "_layout_bbox": t_bbox,
                }
            )
            table_by_id[tid] = tables_ir[-1]
        table_index_to_ir[(page_idx, t_index)] = tid
        bbox = normalize_bbox(cell.get("source_bbox") or cell.get("bbox"))
        row = int(cell.get("row", 0) or 0)
        col = int(cell.get("col", 0) or 0)
        base_id = f"{tid}-r{row}c{col}"
        cell_id = base_id
        suffix = 2
        while cell_id in used_cell_ids:
            cell_id = f"{base_id}-{suffix}"
            suffix += 1
        used_cell_ids.add(cell_id)
        cell_entry: dict[str, Any] = {
            "id": cell_id,
            "table_id": tid,
            "page": page_idx,
            "row": row,
            "col": col,
            "row_span": int(cell.get("row_span", 1) or 1),
            "col_span": int(cell.get("col_span", 1) or 1),
            "bbox": bbox,
            "text": normalize_exact(cell.get("text") or ""),
            "html": str(cell.get("html") or ""),
        }
        cell_polygon = normalize_polygon(cell.get("polygon"))
        if cell_polygon is not None:
            cell_entry["polygon"] = cell_polygon
        raw_conf = cell.get("confidence")
        if isinstance(raw_conf, (int, float)) and not isinstance(raw_conf, bool):
            cell_entry["confidence"] = round(max(0.0, min(1.0, float(raw_conf))), 4)
            conf_source = cell.get("confidence_source")
            if isinstance(conf_source, str) and conf_source:
                cell_entry["confidence_source"] = conf_source
        table_cells_ir.append(cell_entry)

    # 表格统计 n_row/n_col、bbox 兜底
    cells_by_table: dict[str, list[dict[str, Any]]] = {}
    for cell in table_cells_ir:
        cells_by_table.setdefault(cell["table_id"], []).append(cell)
    for table in tables_ir:
        tid = table["id"]
        t_cells = cells_by_table.get(tid) or []
        html = str(table.get("html") or "")
        grid = cells_mod.parse_html_table(html) if re.search(r"<table\b", html, re.I) else {"rows": 0, "cols": 0, "cells": []}
        if t_cells:
            table["n_row"] = max(c["row"] + c["row_span"] for c in t_cells)
            table["n_col"] = max(c["col"] + c["col_span"] for c in t_cells)
        else:
            table["n_row"] = int(grid["rows"])
            table["n_col"] = int(grid["cols"])
        if table.get("bbox") is None and t_cells:
            table["bbox"] = [
                min(c["bbox"][0] for c in t_cells),
                min(c["bbox"][1] for c in t_cells),
                max(c["bbox"][2] for c in t_cells),
                max(c["bbox"][3] for c in t_cells),
            ]
        table.pop("_layout_bbox", None)

    tables_ir.sort(key=lambda t: (int(t["page"]), t["id"]))
    # 跨页续表：MinerU 确定性后处理在后续表块上写 continues_prev=True；此处解析为 continued_from 表 id。
    for table in tables_ir:
        continues_prev = bool(table.pop("_continues_prev", False))
        if continues_prev:
            previous_tables = [t for t in tables_ir if int(t["page"]) == int(table["page"]) - 1]
            if previous_tables:
                table["continued_from"] = previous_tables[-1]["id"]
    blocks_ir.sort(key=lambda b: (int(b["page"]), int(b["order"])))
    table_cells_ir.sort(key=lambda c: (int(c["page"]), c["table_id"], int(c["row"]), int(c["col"]), c["id"]))

    images_dir = task_dir / "output" / "images"
    has_image_crops = any(b.get("image_path") for b in blocks_ir) or (images_dir.is_dir() and any(p.is_file() for p in images_dir.rglob("*")))
    has_pages = any(p.get("image") for p in pages_ir) and any(dims.get(p["index"], (0, 0))[0] > 0 for p in pages_ir)
    has_block_confidence = any(b.get("confidence") is not None for b in blocks_ir)
    has_cell_confidence = any(c.get("confidence") is not None for c in table_cells_ir)
    has_polygon = any(b.get("polygon") is not None for b in blocks_ir) or any(c.get("polygon") is not None for c in table_cells_ir)
    postprocess_meta = runner_meta.get("postprocess") if isinstance(runner_meta, dict) and isinstance(runner_meta.get("postprocess"), dict) else {}
    requested_postprocess = [str(name) for name in (postprocess_meta.get("requested") or []) if str(name) in ("title_leveling", "cross_page_table_cell_merge")] if isinstance(postprocess_meta.get("requested"), list) else []
    postprocess_applied = bool(postprocess_meta.get("applied")) and not postprocess_meta.get("error")
    applied_postprocess = requested_postprocess if postprocess_applied else []
    caps = {
        "block_bbox": any(b.get("bbox") is not None for b in blocks_ir),
        "cell_bbox": bool(table_cells_ir),
        "reading_order": True,
        "html_tables": any(re.search(r"<table\b", str(t.get("html") or ""), re.I) for t in tables_ir),
        # 版面检测分仅块级布局分（弱信号，不参与校准）；单元格 OCR 识别分均值同为弱信号 → layout_only
        "confidence": "layout_only" if (has_block_confidence or has_cell_confidence) else "none",
        "polygon": bool(has_polygon),
        "page_image": bool(has_pages),
        "image_crops": bool(has_image_crops),
        "multi_page_postprocess": applied_postprocess,
        "chart_seal_default_image": True,
    }
    source_file = str(task_meta.get("filename") or task_meta.get("source_file") or "")
    page_count = len(pages_ir)
    ir: dict[str, Any] = {
        "schema_version": ocr_ir.OCR_IR_SCHEMA,
        "backend": {
            "id": "mineru",
            "profile": tier,
            "engine": "mineru.parser",
            "version": _mineru_version(middle_json),
        },
        "source": {
            "file": source_file,
            "sha256": str(task_meta.get("sha256") or ""),
            "page_count": page_count,
        },
        "capabilities": caps,
        "pages": pages_ir,
        "blocks": blocks_ir,
        "tables": tables_ir,
        "table_cells": table_cells_ir,
    }
    if markdown is None:
        md_path = task_dir / "output" / "markdown.md"
        markdown = md_path.read_text(encoding="utf-8", errors="replace") if md_path.is_file() else ""
    doc_obj: dict[str, Any] = {}
    if markdown:
        doc_obj["postprocess_markdown"] = markdown
    if postprocess_meta:
        report = postprocess_meta.get("features") if isinstance(postprocess_meta.get("features"), dict) else (postprocess_meta.get("report") if isinstance(postprocess_meta.get("report"), dict) else {})
        doc_obj["postprocess"] = {
            "source": "mineru.llm_aided",
            "requested": requested_postprocess,
            "applied": postprocess_applied,
            "features": report,
            "llm": postprocess_meta.get("llm") if isinstance(postprocess_meta.get("llm"), dict) else {},
            "error": postprocess_meta.get("error"),
        }
    if doc_obj:
        ir["doc"] = doc_obj
    return ir


def materialize_ir_pages(task_dir: Path, task_meta: dict[str, Any], ir: dict[str, Any], *, max_pages: int = 10) -> None:
    """把页图写入 output/pages/（IR 契约的 pages[].image 相对路径）。

    页数 <= max_pages 时通过工作台页图渲染补齐；页数更多时仅复用已有缓存，避免生成 IR 时长时间渲染。
    """
    output_dir = task_dir / "output"
    pages_ir = ir.get("pages") if isinstance(ir.get("pages"), list) else []
    if not pages_ir:
        return
    cached_dir = task_dir / "pages"
    for page in pages_ir:
        if not isinstance(page, dict):
            continue
        rel = page.get("image")
        if not isinstance(rel, str) or not rel:
            continue
        dest = (output_dir / rel).resolve()
        try:
            dest.relative_to(output_dir.resolve())
        except ValueError:
            continue
        if dest.is_file() and dest.stat().st_size > 0:
            continue
        idx = int(page.get("index", 0) or 0)
        try:
            cached_path = cached_dir / f"page_{idx}.png"
            data: bytes | None = None
            if cached_path.is_file() and cached_path.stat().st_size > 0:
                data = cached_path.read_bytes()
            elif len(pages_ir) <= max_pages:
                data = pages_mod.render_page_image(task_dir, task_meta, idx)
            if data:
                atomic_write_bytes(dest, data)
        except Exception:  # noqa: BLE001 - 页图补齐失败不影响 IR 主体
            continue


def write_mineru_ir(
    task_dir: Path,
    task_meta: dict[str, Any],
    middle_json: dict[str, Any] | None,
    cells_payload: dict[str, Any],
    *,
    blocks_payload: dict[str, Any] | None = None,
    markdown: str | None = None,
    materialize_pages: bool = True,
    runner_meta: dict[str, Any] | None = None,
) -> tuple[dict[str, Any] | None, list[str]]:
    """构建并写出 output/ocr_ir.json；返回 (IR 数据, 校验错误)。"""
    ir = build_mineru_ir(task_dir, task_meta, middle_json, cells_payload, blocks_payload=blocks_payload, markdown=markdown, runner_meta=runner_meta)
    errors = ocr_ir.validate_ir(ir)
    try:
        atomic_write_json(ir_path(task_dir), ir)
    except OSError as exc:
        return ir, errors + [f"写出 ocr_ir.json 失败：{exc}"]
    if materialize_pages:
        try:
            materialize_ir_pages(task_dir, task_meta, ir)
        except Exception:  # noqa: BLE001
            pass
    return ir, errors


# ---------------------------------------------------------------------------
# IR → 工作台视图
# ---------------------------------------------------------------------------


def _table_index_from_id(table_id: str, fallback: int) -> int:
    """从 p{page}-t{n} 解析表格序号。"""
    match = _TABLE_ID_RE.match(str(table_id or ""))
    if match:
        return int(match.group(2))
    return fallback


def _parent_table_index(parent_table: Any, page_idx: int) -> int | None:
    """把 IR parent_table（p0-t2）转为 table_index。"""
    if not isinstance(parent_table, str) or not parent_table:
        return None
    match = _TABLE_ID_RE.match(parent_table)
    if match:
        return int(match.group(2))
    return None


def cells_payload_from_ir(ir: dict[str, Any]) -> dict[str, Any]:
    """把 IR 的 tables/table_cells 转为 cells.load_cells 同构视图。"""
    caps = ocr_ir.normalize_capabilities(ir.get("capabilities"))
    raw_cells = ir.get("table_cells") if isinstance(ir.get("table_cells"), list) else []
    cells: list[dict[str, Any]] = []
    table_cells_map: dict[str, list[dict[str, Any]]] = {}
    seen_ids: set[str] = set()
    for raw in raw_cells:
        if not isinstance(raw, dict):
            continue
        bbox = normalize_bbox(raw.get("bbox"))
        if bbox is None:
            continue
        table_id = str(raw.get("table_id") or "")
        table_index = _table_index_from_id(table_id, 0)
        cid = str(raw.get("id") or "")
        if not cid or cid in seen_ids:
            cid = f"{table_id}-r{raw.get('row', 0)}c{raw.get('col', 0)}"
        seen_ids.add(cid)
        record = {
            "id": cid,
            "page_idx": int(raw.get("page", 0) or 0),
            "table_index": table_index,
            "row": int(raw.get("row", 0) or 0),
            "col": int(raw.get("col", 0) or 0),
            "row_span": max(1, int(raw.get("row_span", 1) or 1)),
            "col_span": max(1, int(raw.get("col_span", 1) or 1)),
            "bbox": bbox,
            "source_bbox": bbox,
            "text": normalize_exact(raw.get("text") or ""),
            "html": str(raw.get("html") or ""),
            "confidence": raw.get("confidence") if isinstance(raw.get("confidence"), (int, float)) and not isinstance(raw.get("confidence"), bool) else None,
            "confidence_source": raw.get("confidence_source") if isinstance(raw.get("confidence_source"), str) else None,
            "polygon": normalize_polygon(raw.get("polygon")),
            "origin": "ocr_ir",
        }
        cells.append(record)
        table_cells_map.setdefault(table_id, []).append(record)

    out_tables: list[dict[str, Any]] = []
    raw_tables = ir.get("tables") if isinstance(ir.get("tables"), list) else []
    for idx, table in enumerate(raw_tables):
        if not isinstance(table, dict):
            continue
        tid = str(table.get("id") or f"t{idx}")
        page_idx = int(table.get("page", 0) or 0)
        table_index = _table_index_from_id(tid, idx)
        html = str(table.get("html") or "")
        if re.search(r"<table\b", html, re.I):
            html_grid = cells_mod.parse_html_table(html)
            fmt = "html"
        elif html.strip():
            html_grid = cells_mod._grid_from_plain_text(html)
            fmt = "plain_text"
        else:
            html_grid = {"rows": 0, "cols": 0, "cells": []}
            fmt = "empty"
        table_cells = table_cells_map.get(tid, [])
        if table_cells:
            grid = cells_mod.build_table_grid_from_cells(table_cells)
            rows, cols = grid["rows"], grid["cols"]
        else:
            rows = int(table.get("n_row") or html_grid["rows"] or 0)
            cols = int(table.get("n_col") or html_grid["cols"] or 0)
        bbox = normalize_bbox(table.get("bbox"))
        out_tables.append(
            {
                "page_idx": page_idx,
                "table_index": table_index,
                "bbox": bbox,
                "source_bbox": bbox,
                "html": html,
                "format": fmt,
                "rows": rows,
                "cols": cols,
                "rows_known": rows > 0,
                "cols_known": cols > 0,
                "n_row": table.get("n_row") if isinstance(table.get("n_row"), int) else None,
                "n_col": table.get("n_col") if isinstance(table.get("n_col"), int) else None,
                "cells": table_cells,
                "html_cells": html_grid["cells"],
                "html_rows": html_grid["rows"],
                "html_cols": html_grid["cols"],
                "has_cells": bool(table_cells),
                "cell_ids": [c["id"] for c in table_cells],
                "source": "ocr_ir",
                "ir_table_id": tid,
                "block_id": table.get("block_id"),
                # 扩展字段（如 PaddleOCR-VL 新适配器）：保留透传，不参与校验但读取不丢失
                "html_vl18": table.get("html_vl18") if isinstance(table.get("html_vl18"), str) else None,
                "cells_source": table.get("cells_source") if isinstance(table.get("cells_source"), str) else None,
                "rotation_deg": table.get("rotation_deg") if isinstance(table.get("rotation_deg"), (int, float)) and not isinstance(table.get("rotation_deg"), bool) else None,
                "rotation_source": table.get("rotation_source") if isinstance(table.get("rotation_source"), str) else None,
                "merged_across_pages": bool(table.get("merged_across_pages")),
                "continued_from": table.get("continued_from") if isinstance(table.get("continued_from"), str) else None,
                "cell_merge": table.get("cell_merge") if isinstance(table.get("cell_merge"), list) else None,
            }
        )

    cells.sort(key=lambda c: (c["page_idx"], str(c["table_index"]).zfill(6), c["row"], c["col"]))
    source = "ocr_ir" if cells else None
    if source is None:
        if caps.get("cell_bbox") is False:
            reason = "该后端不提供单元格级坐标（capabilities.cell_bbox=false）：表格只读整表 HTML，页面仅做块级（表格区域 + 非表格内容块）定位叠加。"
        else:
            reason = "该 IR 没有包含表格单元格（table_cells 为空）。"
    else:
        reason = ""
    return {
        "source": source,
        "source_files": ["output/ocr_ir.json"],
        "reason": reason,
        "cells": cells,
        "tables": out_tables,
        "warnings": [],
        "stats": {
            "cell_count": len(cells),
            "table_count": len(out_tables),
            "tables_with_cells": sum(1 for t in out_tables if t["has_cells"]),
            "skipped": 0,
        },
    }


def blocks_payload_from_ir(ir: dict[str, Any], task_id: str = "") -> dict[str, Any]:
    """把 IR blocks（不含 table 块）转为 document_blocks.json 同构视图。"""
    blocks: list[dict[str, Any]] = []
    for raw in ir.get("blocks") if isinstance(ir.get("blocks"), list) else []:
        if not isinstance(raw, dict):
            continue
        btype = str(raw.get("type") or "other")
        if btype == "table":
            continue
        bbox = normalize_bbox(raw.get("bbox"))
        text = normalize_exact(raw.get("text") or "")
        sub_type = raw.get("sub_type") if isinstance(raw.get("sub_type"), str) and raw.get("sub_type") else None
        blocks.append(
            {
                "block_id": str(raw.get("id") or ""),
                "page_idx": int(raw.get("page", 0) or 0),
                "type": btype,
                "sub_type": sub_type,
                "type_label": block_type_label(btype, sub_type),
                "index": raw.get("order"),
                "parent_table_index": _parent_table_index(raw.get("parent_table"), int(raw.get("page", 0) or 0)),
                "bbox": bbox,
                "source_bbox": bbox,
                "has_bbox": bbox is not None,
                "text": text,
                "image_path": str(raw.get("image_path") or ""),
                "level": raw.get("level") if isinstance(raw.get("level"), int) and not isinstance(raw.get("level"), bool) else None,
                "origin": "ocr_ir",
                "chars": len(text),
                "continues_prev": False,
                "confidence": raw.get("confidence") if isinstance(raw.get("confidence"), (int, float)) and not isinstance(raw.get("confidence"), bool) else None,
                "confidence_source": raw.get("confidence_source") if isinstance(raw.get("confidence_source"), str) else None,
                "polygon": normalize_polygon(raw.get("polygon")),
                "source_label": raw.get("source_label"),
            }
        )
    return {
        "schema": "workbench.document_blocks",
        "version": 1,
        "task_id": task_id,
        "generated_at": now_iso(),
        "source": "ocr_ir",
        "description": "非表格内容块（来自 ocr-ir/1 blocks，不含 table 块；表格见 tables/table_cells）。",
        "coordinate_system": "bbox 为 [0,1] 归一化页内坐标，相对 IR pages[].width/height；source_bbox 同 bbox。",
        "stats": summarize_blocks(blocks),
        "blocks": blocks,
    }


def page_metas_from_ir(task_dir: Path, task_meta: dict[str, Any], ir: dict[str, Any]) -> list[dict[str, Any]]:
    """为 IR 任务构建页元数据（页图来自 IR pages[].image）。"""
    task_id = str(task_meta.get("id") or "")
    raw_pages = ir.get("pages") if isinstance(ir.get("pages"), list) else []
    if not raw_pages:
        raw_pages = [{"index": 0, "width": 0, "height": 0, "image": None}]
    metas: list[dict[str, Any]] = []
    for page in sorted((p for p in raw_pages if isinstance(p, dict)), key=lambda p: int(p.get("index", 0) or 0)):
        idx = int(page.get("index", 0) or 0)
        image_rel = page.get("image") if isinstance(page.get("image"), str) and page.get("image") else None
        render_kind = "ir" if image_rel else "none"
        metas.append(
            {
                "page_idx": idx,
                "pdf_page_index": None,
                "render_kind": render_kind,
                "image_url": f"/api/tasks/{task_id}/pages/{idx}/image" if image_rel else None,
                "px_w": int(round(float(page.get("width") or 0))),
                "px_h": int(round(float(page.get("height") or 0))),
                "rotation": 0,
                "layout_width_pt": 0,
                "layout_height_pt": 0,
                "has_transform": False,
                "transform": None,
                "has_text_layer": False,
                "text_layer_chars": 0,
            }
        )
    return metas


def read_ir_page_image(task_dir: Path, page_idx: int) -> bytes | None:
    """按 IR pages[].image 读取页图字节（防路径穿越）。"""
    output_dir = (task_dir / "output").resolve()
    try:
        raw = (output_dir / IR_FILENAME).read_text(encoding="utf-8-sig")
        ir = json.loads(raw)
    except (OSError, ValueError):
        return None
    if not isinstance(ir, dict):
        return None
    for page in ir.get("pages") or []:
        if not isinstance(page, dict):
            continue
        try:
            if int(page.get("index", -1)) != int(page_idx):
                continue
        except (TypeError, ValueError):
            continue
        rel = page.get("image")
        if not isinstance(rel, str) or not rel:
            return None
        target = (output_dir / rel).resolve()
        try:
            target.relative_to(output_dir)
        except ValueError:
            return None
        if target.is_file():
            try:
                return target.read_bytes()
            except OSError:
                return None
        return None
    return None


def markdown_from_ir(ir: dict[str, Any]) -> str:
    """读取 IR 自带 Markdown：优先 doc.postprocess_markdown，其次顶层 markdown。"""
    doc = ir.get("doc") if isinstance(ir.get("doc"), dict) else {}
    markdown = doc.get("postprocess_markdown") if isinstance(doc.get("postprocess_markdown"), str) else ""
    if not markdown.strip() and isinstance(ir.get("markdown"), str):
        markdown = ir.get("markdown") or ""
    return markdown


def copy_ir_bundle(source_dir: Path, output_dir: Path, ir: dict[str, Any], *, max_file_bytes: int = 120 * 1024 * 1024) -> list[str]:
    """导入 IR 时复制页面图、内容块裁剪图（blocks[].image_path）与 images/ 目录到任务 output/；返回复制的相对路径列表。"""
    copied: list[str] = []
    source_root = source_dir.resolve()
    output_root = output_dir.resolve()
    output_root.mkdir(parents=True, exist_ok=True)

    def safe_copy(src: Path, rel: str) -> None:
        if not src.is_file():
            return
        try:
            if src.stat().st_size > max_file_bytes:
                return
        except OSError:
            return
        target = (output_root / rel).resolve()
        try:
            target.relative_to(output_root)
        except ValueError:
            return
        if target.is_file():
            copied.append(rel)
            return
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, target)
        copied.append(rel)

    def copy_relative(rel_raw: Any) -> None:
        if not isinstance(rel_raw, str) or not rel_raw or Path(rel_raw).is_absolute():
            return
        normalized = rel_raw.replace("\\", "/").lstrip("/")
        if ".." in Path(normalized).parts:
            return
        src = (source_root / normalized).resolve()
        try:
            src.relative_to(source_root)
        except ValueError:
            return
        safe_copy(src, normalized)

    for page in ir.get("pages") or []:
        if isinstance(page, dict):
            copy_relative(page.get("image"))
    # 内容块裁剪图（如 block_images/p0-b0.png、images/xxx.webp）
    for block in ir.get("blocks") or []:
        if isinstance(block, dict):
            copy_relative(block.get("image_path"))

    images_dir = source_root / "images"
    if images_dir.is_dir():
        for child in sorted(images_dir.rglob("*")):
            if child.is_file():
                rel = str(Path("images") / child.relative_to(images_dir)).replace("\\", "/")
                safe_copy(child, rel)
    return copied
