"""识别结果语料与“值 → 原文位置”接地（grounding）。

所有接地都基于本次实际识别结果（单元格、表格 HTML、文本块、Markdown、PDF 文本层），
返回可点击定位的坐标/单元格证据，供复核判定与前端高亮使用。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .cells import interpolate_grid_bbox, load_cells, load_middle_json
from .pages import extract_pdf_text_layer, pdf_page_indices
from .util import (
    date_candidates_in_text,
    find_number_tokens,
    normalize_bbox,
    normalize_exact,
    normalize_loose,
    parse_date_like,
    parse_number,
)

ORIGIN_LABELS = {
    "cell": "单元格块",
    "table_html": "表格 HTML",
    "block": "文本块",
    "markdown": "Markdown",
    "pdf_text_layer": "PDF 文本层",
}


@dataclass
class Unit:
    """可检索文本单元：带来源、页码、表格行列与坐标。"""

    unit_id: str
    origin: str
    text: str
    page_idx: int | None = None
    table_index: Any = None
    row: int | None = None
    col: int | None = None
    cell_id: str | None = None
    block_id: str | None = None
    block_type: str | None = None
    bbox: list[float] | None = None
    exact: str = ""
    loose: str = ""
    meta: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.exact:
            self.exact = normalize_exact(self.text)
        if not self.loose:
            self.loose = normalize_loose(self.text)


def _join_block_text(block: dict[str, Any]) -> str:
    """提取文本类块的纯文本（公式保留 $...$）。"""
    content = block.get("content")
    parts: list[str] = []
    if isinstance(content, list):
        for child in content:
            if not isinstance(child, dict):
                continue
            ctype = child.get("type")
            value = child.get("content")
            if isinstance(value, str):
                if ctype in ("equation", "inline_equation"):
                    parts.append(f"${value}$")
                else:
                    parts.append(value)
            elif ctype == "list" and isinstance(value, list):
                for item in value:
                    if isinstance(item, dict):
                        for sub in item.get("content") or []:
                            if isinstance(sub, dict) and isinstance(sub.get("content"), str):
                                parts.append(sub["content"])
    elif isinstance(content, str):
        parts.append(content)
    return normalize_exact(" ".join(p for p in parts if p))


class Corpus:
    """一份解析结果的检索语料。"""

    def __init__(
        self,
        *,
        task_id: str,
        tier: str,
        parse_mode: str,
        file_suffix: str,
        cells_payload: dict[str, Any],
        middle_json: dict[str, Any] | None,
        markdown: str,
        text_layer_pages: dict[int, str] | None = None,
        text_layer_pdf_pages: list[int] | None = None,
        blocks_payload: dict[str, Any] | None = None,
        source: str = "primary",
        backend: str = "mineru",
        capabilities: dict[str, Any] | None = None,
    ) -> None:
        self.task_id = task_id
        self.tier = tier
        self.parse_mode = parse_mode
        self.file_suffix = file_suffix
        self.source = source
        self.backend = backend or "mineru"
        self.capabilities = capabilities if isinstance(capabilities, dict) else {}
        self.cells_payload = cells_payload
        self.middle_json = middle_json
        self.markdown = markdown or ""
        self.text_layer_pages = text_layer_pages or {}
        self.text_layer_pdf_pages = text_layer_pdf_pages or []
        self.blocks_payload: dict[str, Any] = blocks_payload if isinstance(blocks_payload, dict) else {}
        self.units: list[Unit] = []
        self._build_units()

    # ------------------------------------------------------------------ 构建
    def _build_units(self) -> None:
        units: list[Unit] = []
        cells = self.cells_payload.get("cells") or []
        for cell in cells:
            units.append(
                Unit(
                    unit_id=f"cell:{cell['id']}",
                    origin="cell",
                    text=cell.get("text") or "",
                    page_idx=cell.get("page_idx"),
                    table_index=cell.get("table_index"),
                    row=cell.get("row"),
                    col=cell.get("col"),
                    cell_id=cell.get("id"),
                    bbox=cell.get("source_bbox") or cell.get("bbox"),
                    meta={"table_cell": True, "layout_bbox": cell.get("bbox"), "polygon": cell.get("polygon")},
                )
            )
        for table in self.cells_payload.get("tables") or []:
            page_idx = table.get("page_idx")
            table_idx = table.get("table_index")
            table_bbox = table.get("bbox")
            grid_cells = table.get("cells") if table.get("has_cells") else table.get("html_cells")
            if not grid_cells:
                grid_cells = table.get("html_cells") or []
            rows = table.get("rows") if table.get("has_cells") else table.get("html_rows")
            cols = table.get("cols") if table.get("has_cells") else table.get("html_cols")
            for index, cell in enumerate(grid_cells or []):
                # 已有单元格块的表格不再重复加入同文本的 HTML 单元（同源重复无意义）
                if table.get("has_cells"):
                    continue
                bbox = interpolate_grid_bbox(
                    table_bbox,
                    int(rows or 0),
                    int(cols or 0),
                    int(cell.get("row", 0)),
                    int(cell.get("col", 0)),
                    int(cell.get("row_span", 1)),
                    int(cell.get("col_span", 1)),
                )
                units.append(
                    Unit(
                        unit_id=f"html:{page_idx}:{table_idx}:{cell.get('row')}:{cell.get('col')}:{index}",
                        origin="table_html",
                        text=cell.get("text") or "",
                        page_idx=page_idx,
                        table_index=table_idx,
                        row=cell.get("row"),
                        col=cell.get("col"),
                        bbox=bbox,
                        meta={"interpolated": True, "html": cell.get("html", "")},
                    )
                )
        # 非表格内容块（text/header/doc_title/page_number/list/image(seal)/equation/table_caption/table_footnote 等）
        block_records: list[dict[str, Any]] = []
        if isinstance(self.blocks_payload.get("blocks"), list):
            block_records = self.blocks_payload["blocks"]
        elif isinstance(self.middle_json, dict):
            try:
                from .blocks import extract_document_blocks

                block_records = extract_document_blocks(self.middle_json)
            except Exception:  # noqa: BLE001 - 语料构建失败不应阻断复核
                block_records = []
        for blk in block_records:
            if not isinstance(blk, dict):
                continue
            text = str(blk.get("text") or "")
            if not text.strip():
                continue
            units.append(
                Unit(
                    unit_id=f"block:{blk.get('block_id')}",
                    origin="block",
                    text=text,
                    page_idx=blk.get("page_idx"),
                    bbox=blk.get("source_bbox") or blk.get("bbox"),
                    block_id=blk.get("block_id"),
                    block_type=blk.get("type"),
                    meta={
                        "block_type": blk.get("type"),
                        "sub_type": blk.get("sub_type"),
                        "index": blk.get("index"),
                        "parent_table_index": blk.get("parent_table_index"),
                        "layout_bbox": blk.get("bbox"),
                        "polygon": blk.get("polygon"),
                    },
                )
            )
        if self.markdown.strip():
            units.append(Unit(unit_id=f"md:{self.task_id}", origin="markdown", text=self.markdown))
        for page_idx, text in sorted(self.text_layer_pages.items()):
            if text and text.strip():
                units.append(
                    Unit(
                        unit_id=f"textlayer:{page_idx}",
                        origin="pdf_text_layer",
                        text=text,
                        page_idx=page_idx,
                        meta={"independent": self._text_layer_independent()},
                    )
                )
        self.units = units

    def _text_layer_independent(self) -> bool:
        """PDF 文本层只有在 OCR/VLM 解析模式下才是独立来源；文本型解析本身就读文本层。"""
        return self.parse_mode == "ocr"

    @property
    def pdf_text_layer_independent(self) -> bool:
        """PDF 文本层相对本任务是否构成独立来源。"""
        return bool(self.text_layer_pages) and self._text_layer_independent()

    # ------------------------------------------------------------------ 检索
    def find_string(self, value: Any, *, max_matches: int = 10) -> list[dict[str, Any]]:
        """在语料中查找字符串值，返回按来源排序的匹配位置列表。"""
        exact_value = normalize_exact(value)
        loose_value = normalize_loose(value)
        if not exact_value:
            return []
        allow_substring = len(loose_value) >= 2
        matches: list[dict[str, Any]] = []
        per_origin: dict[str, int] = {}
        origin_order = {"cell": 0, "table_html": 1, "pdf_text_layer": 2, "block": 3, "markdown": 4}
        for unit in sorted(self.units, key=lambda u: origin_order.get(u.origin, 9)):
            if not unit.loose:
                continue
            matched_kind: str | None = None
            quote = ""
            if exact_value == unit.exact:
                matched_kind = "exact"
                quote = unit.text[:160]
            elif allow_substring and exact_value in unit.exact:
                matched_kind = "exact"
                idx = unit.exact.find(exact_value)
                quote = unit.exact[max(0, idx - 30) : idx + len(exact_value) + 30]
            elif allow_substring and loose_value in unit.loose:
                matched_kind = "normalized"
                idx = unit.loose.find(loose_value)
                quote = unit.text[:160] if unit.origin in ("cell", "table_html") else unit.text[max(0, idx - 30) : idx + len(loose_value) + 30]
            if matched_kind is None:
                continue
            if per_origin.get(unit.origin, 0) >= 3:
                continue
            per_origin[unit.origin] = per_origin.get(unit.origin, 0) + 1
            matches.append(self._match_record(unit, quote, matched_kind))
            if len(matches) >= max_matches:
                break
        return matches

    def find_number(self, value: float, *, max_matches: int = 10) -> list[dict[str, Any]]:
        """在语料中查找数值（支持千分位/货币符号/小数），返回匹配位置。"""
        matches: list[dict[str, Any]] = []
        per_origin: dict[str, int] = {}
        origin_order = {"cell": 0, "table_html": 1, "pdf_text_layer": 2, "block": 3, "markdown": 4}
        tolerance = max(0.005, abs(value) * 1e-9)
        for unit in sorted(self.units, key=lambda u: origin_order.get(u.origin, 9)):
            if not unit.text:
                continue
            found_token: str | None = None
            for token_value, raw in find_number_tokens(unit.text):
                if abs(token_value - value) <= tolerance:
                    found_token = raw
                    break
            if found_token is None:
                continue
            if per_origin.get(unit.origin, 0) >= 3:
                continue
            per_origin[unit.origin] = per_origin.get(unit.origin, 0) + 1
            matches.append(self._match_record(unit, found_token, "numeric"))
            if len(matches) >= max_matches:
                break
        return matches

    def find_date(self, value: Any, *, max_matches: int = 10) -> list[dict[str, Any]]:
        """在语料中按日期语义查找（容忍不同日期写法）。"""
        parsed = parse_date_like(value)
        if parsed is None:
            return []
        matches: list[dict[str, Any]] = []
        per_origin: dict[str, int] = {}
        for unit in self.units:
            if not unit.text:
                continue
            for candidate in date_candidates_in_text(unit.text):
                if candidate == parsed:
                    if per_origin.get(unit.origin, 0) >= 3:
                        break
                    per_origin[unit.origin] = per_origin.get(unit.origin, 0) + 1
                    matches.append(self._match_record(unit, str(value), "date"))
                    break
        return matches

    def _match_record(self, unit: Unit, quote: str, kind: str) -> dict[str, Any]:
        """构造统一的匹配记录。"""
        return {
            "unit_id": unit.unit_id,
            "origin": unit.origin,
            "origin_label": ORIGIN_LABELS.get(unit.origin, unit.origin),
            "page_idx": unit.page_idx,
            "table_index": unit.table_index,
            "row": unit.row,
            "col": unit.col,
            "cell_id": unit.cell_id,
            "block_id": unit.block_id,
            "block_type": unit.block_type,
            "sub_type": unit.meta.get("sub_type"),
            "bbox": unit.bbox,
            "source_bbox": unit.bbox,
            "layout_bbox": unit.meta.get("layout_bbox") or unit.bbox,
            "polygon": unit.meta.get("polygon"),
            "quote": (quote or "").strip()[:200],
            "match": kind,
            "independent": bool(unit.meta.get("independent")),
        }

    # ------------------------------------------------------------------ 接地
    def ground_value(self, value: Any) -> dict[str, Any]:
        """对单个字段值做接地，返回 {kind, grounded, matches, origins, ...}。"""
        result: dict[str, Any] = {
            "value": value,
            "kind": "other",
            "applicable": True,
            "grounded": False,
            "weak": False,
            "matches": [],
            "origins": [],
            "cell_matches": [],
            "text_layer_found": False,
            "note": "",
        }
        if value is None or isinstance(value, bool):
            result["applicable"] = False
            result["note"] = "空值/布尔值不做接地"
            return result
        if isinstance(value, (list, dict)):
            result["applicable"] = False
            result["note"] = "容器值按叶子字段分别接地"
            return result

        matches: list[dict[str, Any]] = []
        if isinstance(value, (int, float)):
            result["kind"] = "number"
            number = float(value)
            matches.extend(self.find_number(number))
            if len(str(int(number))) >= 4:
                matches.extend(m for m in self.find_string(str(int(number))) if m["match"] != "numeric")
            if number == 0:
                result["weak"] = True
        elif isinstance(value, str):
            text = value.strip()
            if not text:
                result["applicable"] = False
                result["note"] = "空字符串不做接地"
                return result
            parsed_date = parse_date_like(text) if re.search(r"\d", text) else None
            if parsed_date is not None and re.search(r"\d{4}.*\d{1,2}.*\d{1,2}|[\d]{1,2}/[\d]{1,2}/[\d]{4}", text):
                result["kind"] = "date"
                matches.extend(self.find_date(text))
            number = parse_number(text)
            if number is not None and re.fullmatch(r"[¥￥$€\s]*[-+]?[\d,]+(?:\.\d+)?\s*(?:元|美元|USD|CNY|RMB)?", text, re.I):
                if result["kind"] == "other":
                    result["kind"] = "number"
                matches.extend(self.find_number(number))
            if result["kind"] != "number" or not matches:
                result["kind"] = "string" if result["kind"] == "other" else result["kind"]
                matches.extend(self.find_string(text))
            if parse_number(text) == 0:
                result["weak"] = True

        # 去重（同 unit + 同 match 类型）
        deduped: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()
        for match in matches:
            key = (match["unit_id"], match["match"])
            if key in seen:
                continue
            seen.add(key)
            deduped.append(match)
        result["matches"] = deduped[:14]
        result["cell_matches"] = [m for m in deduped if m["origin"] == "cell"][:5]
        result["block_matches"] = [m for m in deduped if m["origin"] == "block"][:5]
        origins: list[str] = []
        for match in deduped:
            if match["origin"] not in origins:
                origins.append(match["origin"])
        result["origins"] = origins
        result["text_layer_found"] = "pdf_text_layer" in origins
        result["grounded"] = bool(deduped)
        if not deduped:
            result["note"] = "未在本次识别结果中找到该值"
        return result


# ---------------------------------------------------------------------------
# 从任务目录构建 Corpus
# ---------------------------------------------------------------------------


def _read_text(path: Path, limit: int = 2_000_000) -> str:
    """读取文本文件（带大小上限）。"""
    try:
        if not path.exists() or path.stat().st_size > limit:
            return ""
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def build_corpus(
    task_dir: Path,
    task_meta: dict[str, Any],
    *,
    source: str = "primary",
    include_text_layer: bool = True,
) -> Corpus:
    """读取任务产物并构建语料（含可选的 PDF 文本层）。"""
    output_dir = task_dir / "output"
    from .ir_artifacts import blocks_payload_from_ir, cells_payload_from_ir, is_ir_backed, load_task_ir
    from .ocr_ir import normalize_capabilities

    backend_id = str(task_meta.get("backend") or "mineru")
    ir_backed = is_ir_backed(task_meta)
    ir: dict[str, Any] | None = None
    middle_json = load_middle_json(output_dir)
    capabilities: dict[str, Any] = {}
    blocks_payload: dict[str, Any] | None = None
    if ir_backed:
        ir, _errors = load_task_ir(task_dir)
        if ir is not None:
            backend_id = str((ir.get("backend") or {}).get("id") or backend_id)
            capabilities = normalize_capabilities(ir.get("capabilities"))
            cells_payload = cells_payload_from_ir(ir)
            blocks_payload = blocks_payload_from_ir(ir, str(task_meta.get("id") or ""))
        else:
            cells_payload = {"cells": [], "tables": [], "source": None, "source_files": [], "reason": "任务缺少可读的 output/ocr_ir.json", "warnings": [], "stats": {"cell_count": 0, "table_count": 0, "tables_with_cells": 0}}
            blocks_payload = {"blocks": [], "stats": {}}
        middle_json = None
    else:
        cells_payload = load_cells(task_dir, middle_json)
        # 为旋转/矫正页补充 source_bbox（投影回原页坐标），跨后端/跨档位比对统一用原页坐标
        try:
            from .pages import project_cells_payload

            project_cells_payload(cells_payload, middle_json)
        except Exception:  # noqa: BLE001 - 投影失败时退回布局 bbox
            pass
        capabilities = normalize_capabilities(task_meta.get("capabilities"))
        if isinstance(middle_json, dict):
            try:
                from .blocks import build_document_blocks_payload

                blocks_payload = build_document_blocks_payload(str(task_meta.get("id") or ""), middle_json)
            except Exception:  # noqa: BLE001
                blocks_payload = None
    markdown = _read_text(output_dir / "markdown.md")
    ext_mineru = {}
    if isinstance(middle_json, dict) and isinstance(middle_json.get("extensions"), dict):
        ext_mineru = middle_json["extensions"].get("mineru") or {}
    tier = str(task_meta.get("tier_actual") or task_meta.get("tier") or ext_mineru.get("tier") or "")
    if ir is not None:
        tier = str(task_meta.get("tier_actual") or task_meta.get("tier") or (ir.get("backend") or {}).get("profile") or "")
        backend_id = str((ir.get("backend") or {}).get("id") or backend_id)
    parse_mode = str(task_meta.get("parse_mode") or ext_mineru.get("parse_mode") or ("ocr" if ir_backed else ""))
    suffix = str(task_meta.get("file_suffix") or task_meta.get("suffix") or "").lower()
    if not suffix:
        source_name = str(task_meta.get("filename") or (ir or {}).get("source", {}).get("file") or "")
        if "." in source_name:
            suffix = source_name.rsplit(".", 1)[-1].lower()
    text_layer_pages: dict[int, str] = {}
    pdf_pages: list[int] = []
    if include_text_layer and suffix == "pdf":
        source_path = Path(task_meta.get("source_path") or "")
        if source_path.exists():
            raw = extract_pdf_text_layer(source_path)
            if any(t.strip() for t in raw):
                pdf_indices = pdf_page_indices(source_path, task_meta.get("page_range") or "")
                pdf_pages = pdf_indices
                page_ids = [p.get("page_idx") for p in ((middle_json or {}).get("pages") or []) if isinstance(p, dict)]
                if not page_ids and ir is not None:
                    page_ids = [int(p.get("index", i)) for i, p in enumerate(ir.get("pages") or []) if isinstance(p, dict)]
                if not page_ids:
                    page_ids = list(range(len(pdf_indices)))
                for order, page_idx in enumerate(page_ids):
                    if order < len(pdf_indices) and pdf_indices[order] < len(raw):
                        text_layer_pages[int(page_idx)] = raw[pdf_indices[order]]
    return Corpus(
        task_id=str(task_meta.get("id") or ""),
        tier=tier,
        parse_mode=parse_mode,
        file_suffix=suffix,
        cells_payload=cells_payload,
        middle_json=middle_json,
        markdown=markdown,
        text_layer_pages=text_layer_pages,
        text_layer_pdf_pages=pdf_pages,
        blocks_payload=blocks_payload,
        source=source,
        backend=backend_id,
        capabilities=capabilities,
    )
