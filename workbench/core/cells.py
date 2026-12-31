"""表格与单元格加载：Middle JSON 扩展、VLM 附加 sidecar 文件、HTML 表格栅格化。"""

from __future__ import annotations

import json
import re
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

from .ocr_ir import normalize_polygon
from .util import html_fragment_to_text, normalize_bbox, normalize_exact

MINERU_CELLS_KEY = "mineru_table_cells"
SIDECAR_NAME_RE = re.compile(r"table[_\-\s]?cells|tablecells", re.I)
SIDECAR_MAX_BYTES = 40 * 1024 * 1024


# ---------------------------------------------------------------------------
# HTML 表格解析
# ---------------------------------------------------------------------------


class _TableHTMLParser(HTMLParser):
    """把 <table> 解析成带 rowspan/colspan 的行列栅格。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.tables: list[dict[str, Any]] = []
        self._table_stack: list[dict[str, Any]] = []
        self._row: list[dict[str, Any]] | None = None
        self._cell: dict[str, Any] | None = None
        self._cell_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if tag == "table":
            if self._table_stack:
                # 嵌套表格：作为外层单元格内容的一部分，由 _cell 的深度计数吞掉
                if self._cell is not None:
                    self._cell_depth += 1
                    self._cell["html"] += self.get_starttag_text() or "<table>"
                return
            table = {"rows": [], "attrs": attr_map}
            self._table_stack.append(table)
            return
        if not self._table_stack:
            return
        if self._cell is not None and tag != "td" and tag != "th":
            # 单元格内部标签（含嵌套表格已在上方处理）
            self._cell["html"] += self.get_starttag_text() or f"<{tag}>"
            if tag not in ("br", "img", "hr", "meta", "link", "input", "col"):
                self._cell_depth += 1
            return
        if tag == "tr":
            self._row = []
            self._table_stack[-1]["rows"].append(self._row)
        elif tag in ("td", "th"):
            if self._row is None:
                self._row = []
                self._table_stack[-1]["rows"].append(self._row)
            self._cell = {
                "row_span": _int_attr(attr_map.get("rowspan"), 1),
                "col_span": _int_attr(attr_map.get("colspan"), 1),
                "html": "",
                "header": tag == "th",
            }
            self._row.append(self._cell)
            self._cell_depth = 0

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if not self._table_stack:
            return
        if tag == "table":
            if self._cell is not None and self._cell_depth > 0:
                self._cell["html"] += "</table>"
                self._cell_depth -= 1
                return
            if self._cell is None:
                self.tables.append(self._table_stack.pop())
            return
        if self._cell is not None:
            if tag in ("td", "th") and self._cell_depth == 0:
                self._cell = None
                return
            self._cell["html"] += f"</{tag}>"
            if self._cell_depth > 0:
                self._cell_depth -= 1
            return
        if tag == "tr":
            self._row = None

    def handle_data(self, data: str) -> None:
        if self._cell is not None:
            self._cell["html"] += data

    def handle_entityref(self, name: str) -> None:
        if self._cell is not None:
            self._cell["html"] += f"&{name};"

    def handle_charref(self, name: str) -> None:
        if self._cell is not None:
            self._cell["html"] += f"&#{name};"


def _int_attr(raw: str | None, default: int) -> int:
    """解析 rowspan/colspan 属性，非法值回退默认。"""
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return default
    return max(1, min(value, 10_000))


def parse_html_table(html: str) -> dict[str, Any]:
    """把一段 HTML 解析为逻辑栅格：{rows, cols, cells:[{row,col,row_span,col_span,text,html}]}。"""
    parser = _TableHTMLParser()
    try:
        parser.feed(html or "")
        parser.close()
    except Exception:  # noqa: BLE001 - 畸形 HTML 保守退化为空表
        pass
    tables = parser.tables
    if not tables:
        return {"rows": 0, "cols": 0, "cells": []}
    return _grid_from_parsed_table(tables[0])


def _grid_from_parsed_table(table: dict[str, Any]) -> dict[str, Any]:
    """按 HTML 表格语义把行内单元格放入逻辑栅格（处理 rowspan/colspan 占位）。"""
    occupied: dict[tuple[int, int], bool] = {}
    cells: list[dict[str, Any]] = []
    max_col = 0
    row_index = 0
    for row in table.get("rows", []):
        col_index = 0
        for raw in row:
            while (row_index, col_index) in occupied:
                col_index += 1
            row_span = min(raw["row_span"], 10_000)
            col_span = min(raw["col_span"], 10_000)
            for dr in range(row_span):
                for dc in range(col_span):
                    occupied[(row_index + dr, col_index + dc)] = True
            inner = raw.get("html", "")
            cells.append(
                {
                    "row": row_index,
                    "col": col_index,
                    "row_span": row_span,
                    "col_span": col_span,
                    "text": html_fragment_to_text(inner),
                    "html": normalize_exact(inner),
                }
            )
            col_index += col_span
            max_col = max(max_col, col_index)
        row_index += 1
    return {"rows": row_index, "cols": max_col, "cells": cells}


# ---------------------------------------------------------------------------
# Middle JSON 解析
# ---------------------------------------------------------------------------


def load_middle_json(output_dir: Path) -> dict[str, Any] | None:
    """读取任务输出目录里的 middle_json.json；不存在/损坏返回 None。"""
    path = output_dir / "middle_json.json"
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _grid_from_plain_text(text: str) -> dict[str, Any]:
    """把纯文本表格（flash/原生解析常见：多空格或制表符分列）近似为栅格。"""
    lines = [line.rstrip() for line in (text or "").splitlines() if line.strip()]
    cells: list[dict[str, Any]] = []
    max_cols = 0
    for row_index, line in enumerate(lines):
        parts = [part.strip() for part in re.split(r"\s{2,}|\t", line.strip()) if part.strip()]
        if not parts:
            continue
        for col_index, part in enumerate(parts):
            cells.append({"row": row_index, "col": col_index, "row_span": 1, "col_span": 1, "text": normalize_exact(part), "html": ""})
        max_cols = max(max_cols, len(parts))
    return {"rows": len(lines), "cols": max_cols, "cells": cells}


def extract_table_blocks(middle_json: dict[str, Any] | None) -> list[dict[str, Any]]:
    """从 Middle JSON 页面块中提取 table 块（含 table_body HTML 与栅格）。"""
    if not isinstance(middle_json, dict):
        return []
    result: list[dict[str, Any]] = []
    for page in middle_json.get("pages") or []:
        if not isinstance(page, dict):
            continue
        page_idx = _to_int(page.get("page_idx"), 0)
        for block in page.get("blocks") or []:
            if not isinstance(block, dict) or block.get("type") != "table":
                continue
            html = ""
            content = block.get("content")
            children = content if isinstance(content, list) else [content] if content else []
            for child in children:
                if isinstance(child, dict) and child.get("type") == "table_body":
                    body = child.get("content")
                    if isinstance(body, str):
                        html = body
                    elif isinstance(body, list):
                        html = "".join(str(part) for part in body)
                    break
            if re.search(r"<table\b", html or "", re.I):
                grid = parse_html_table(html)
                fmt = "html"
            elif (html or "").strip():
                grid = _grid_from_plain_text(html)
                fmt = "plain_text"
            else:
                grid = {"rows": 0, "cols": 0, "cells": []}
                fmt = "empty"
            result.append(
                {
                    "page_idx": page_idx,
                    "table_index": _norm_table_index(block.get("index"), len(result)),
                    "bbox": normalize_bbox(block.get("bbox")),
                    "html": html,
                    "html_grid": grid,
                    "format": fmt,
                    "caption": "",
                    "source": "middle_json",
                }
            )
    return result


# ---------------------------------------------------------------------------
# 单元格记录归一化
# ---------------------------------------------------------------------------

_PAGE_KEYS = ("page_idx", "page_index", "page", "page_no", "page_id", "pageIdx")
_TABLE_KEYS = ("table_index", "table_idx", "table_id", "table", "tableIndex", "table_no")
_ROW_KEYS = ("row", "row_idx", "row_index", "rowIndex", "r")
_COL_KEYS = ("col", "col_idx", "col_index", "column", "column_index", "colIndex", "c")
_ROWSPAN_KEYS = ("row_span", "rowspan", "rowSpan", "row_span_count", "rs")
_COLSPAN_KEYS = ("col_span", "colspan", "colSpan", "col_span_count", "cs")
_BBOX_KEYS = ("bbox", "box", "rect", "bounds", "polygon", "poly", "quad")
_TEXT_KEYS = ("text", "cell_text", "content_text", "content", "cell_content", "value", "text_content")
_HTML_KEYS = ("html", "raw_html", "cell_html", "html_content")
_CONF_KEYS = ("confidence", "conf", "score", "prob", "rec_score", "rec_confidence", "vlm_confidence")


def _to_int(value: Any, default: int | None = None) -> int | None:
    """宽松转整数（接受 "3"、3.0）。"""
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str):
        text = value.strip()
        if re.fullmatch(r"-?\d+", text):
            return int(text)
    return default


def _norm_table_index(value: Any, default: int = 0) -> int | str:
    """表格索引：整数尽量归一为 int，其它原样保留为字符串。"""
    if value is None:
        return default
    number = _to_int(value)
    if number is not None:
        return number
    text = str(value).strip()
    return text if text else default


def _first_key(raw: dict[str, Any], keys: tuple[str, ...]) -> Any:
    for key in keys:
        if key in raw and raw[key] is not None:
            return raw[key]
    return None


def normalize_cell_record(
    raw: dict[str, Any],
    *,
    page_hint: int | None = None,
    table_hint: int | str | None = None,
    origin: str = "middle_json",
) -> dict[str, Any] | None:
    """把不同来源的单元格记录归一化为统一字段；无法解析返回 None。"""
    if not isinstance(raw, dict):
        return None
    page_idx = _to_int(_first_key(raw, _PAGE_KEYS), page_hint)
    row = _to_int(_first_key(raw, _ROW_KEYS), None)
    col = _to_int(_first_key(raw, _COL_KEYS), None)
    if page_idx is None or row is None or col is None or row < 0 or col < 0 or page_idx < 0:
        return None
    table_raw = _first_key(raw, _TABLE_KEYS)
    table_index = _norm_table_index(table_raw, table_hint if table_hint is not None else 0)
    row_span = _to_int(_first_key(raw, _ROWSPAN_KEYS), 1) or 1
    col_span = _to_int(_first_key(raw, _COLSPAN_KEYS), 1) or 1
    row_span = max(1, min(row_span, 10_000))
    col_span = max(1, min(col_span, 10_000))
    bbox = None
    for key in _BBOX_KEYS:
        if key in raw:
            bbox = normalize_bbox(raw[key])
            if bbox is not None:
                break
    if bbox is None:
        return None
    text_val = None
    for key in _TEXT_KEYS:
        if key in raw and raw[key] is not None:
            text_val = raw[key]
            break
    if isinstance(text_val, (int, float)):
        text_val = str(text_val)
    html_val = None
    for key in _HTML_KEYS:
        if key in raw and raw[key] is not None:
            html_val = raw[key]
            break
    if not isinstance(text_val, str):
        text_val = html_fragment_to_text(html_val) if html_val is not None else ""
    if not isinstance(html_val, str):
        html_val = normalize_exact(text_val)
    confidence: float | None = None
    for key in _CONF_KEYS:
        raw_conf = raw.get(key)
        if isinstance(raw_conf, (int, float)) and not isinstance(raw_conf, bool):
            confidence = float(raw_conf)
            break
        if isinstance(raw_conf, str):
            try:
                confidence = float(raw_conf)
                break
            except ValueError:
                continue
    if confidence is not None:
        if confidence > 1.0 and confidence <= 100.0:
            confidence = confidence / 100.0
        confidence = max(0.0, min(1.0, confidence))
    signals_raw = raw.get("signals") if isinstance(raw.get("signals"), dict) else None
    signals: dict[str, Any] | None = None
    if signals_raw:
        signals = {k: signals_raw.get(k) for k in ("text_source", "vlm_block_score", "ocr_match_count", "ocr_match_mean_score") if k in signals_raw}
    record: dict[str, Any] = {
        "page_idx": page_idx,
        "table_index": table_index,
        "row": row,
        "col": col,
        "row_span": row_span,
        "col_span": col_span,
        "bbox": bbox,
        "text": normalize_exact(text_val),
        "html": html_val,
        "confidence": confidence,
        "origin": origin,
    }
    if signals is not None:
        record["signals"] = signals
    for extra_key in ("localized", "bbox_source", "text_anchored", "cell_source", "confidence_source"):
        if extra_key in raw:
            record[extra_key] = raw[extra_key]
    if raw.get("polygon") is not None:
        polygon = normalize_polygon(raw.get("polygon"))
        if polygon is not None:
            record["polygon"] = polygon
    return record


def _looks_like_cell(raw: Any) -> bool:
    """判断字典是否像一条单元格记录。"""
    if not isinstance(raw, dict):
        return False
    has_row = any(k in raw for k in _ROW_KEYS)
    has_col = any(k in raw for k in _COL_KEYS)
    has_geom = any(k in raw for k in _BBOX_KEYS)
    has_text = any(k in raw for k in _TEXT_KEYS + _HTML_KEYS)
    return has_row and has_col and has_geom and has_text


def extract_cells_from_payload(payload: Any, *, origin: str) -> tuple[list[dict[str, Any]], int]:
    """容错地从任意嵌套 JSON 中收集单元格记录；返回 (记录列表, 跳过数)。"""
    found: list[dict[str, Any]] = []
    skipped = 0

    def collect_list(items: list[Any], page_hint: int | None, table_hint: int | str | None, depth: int) -> None:
        nonlocal skipped
        if not items:
            return
        cell_like = [item for item in items if _looks_like_cell(item)]
        if len(cell_like) >= max(1, len(items) // 2) and cell_like:
            for item in items:
                record = normalize_cell_record(item, page_hint=page_hint, table_hint=table_hint, origin=origin)
                if record is None:
                    skipped += 1
                else:
                    found.append(record)
            return
        for item in items[:5000]:
            walk(item, page_hint, table_hint, depth + 1)

    def walk(node: Any, page_hint: int | None, table_hint: int | str | None, depth: int) -> None:
        nonlocal skipped
        if depth > 6:
            return
        if isinstance(node, list):
            collect_list(node, page_hint, table_hint, depth)
            return
        if not isinstance(node, dict):
            return
        if _looks_like_cell(node):
            record = normalize_cell_record(node, page_hint=page_hint, table_hint=table_hint, origin=origin)
            if record is None:
                skipped += 1
            else:
                found.append(record)
            return
        local_page = _to_int(_first_key(node, _PAGE_KEYS), page_hint)
        local_table = _first_key(node, _TABLE_KEYS)
        local_table = _norm_table_index(local_table, table_hint) if local_table is not None or table_hint is not None else None
        # 单元格数组常见键
        for key in ("cells", "table_cells", "mineru_table_cells", "items", "records", "elements", "blocks"):
            if key in node and isinstance(node[key], list):
                collect_list(node[key], local_page, local_table, depth + 1)
        # 容器键
        handled = {"cells", "table_cells", "mineru_table_cells", "items", "records", "elements", "blocks"}
        for key, value in node.items():
            if key in handled:
                continue
            if isinstance(value, (dict, list)):
                walk(value, local_page, local_table, depth + 1)

    walk(payload, None, None, 0)
    return found, skipped


def find_sidecar_cell_files(task_dir: Path) -> list[Path]:
    """在任务目录中查找附加的 *table_cells*.json（跳过输出中的标准产物与提示词记录）。"""
    excluded_names = {
        "middle_json.json",
        "structured_content.json",
        "runner_meta.json",
        "task.json",
        "model_json.json",
        "structured.json",
        "content_list.json",
        "content_list_v2.json",
        "review.json",
    }
    excluded_dirs = {"prompts", "input", "overlays", "pages", "exports"}
    candidates: list[Path] = []
    if not task_dir.exists():
        return candidates
    for path in sorted(task_dir.rglob("*.json")):
        try:
            rel_parts = path.relative_to(task_dir).parts
        except ValueError:
            continue
        if any(part in excluded_dirs for part in rel_parts[:-1]):
            continue
        name = path.name.lower()
        if name in excluded_names:
            continue
        if not SIDECAR_NAME_RE.search(path.stem):
            continue
        candidates.append(path)
    return candidates


def _dedupe_cells(cells: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """按 (page, table, row, col) 去重，并给每条记录分配稳定 ID。"""
    seen: dict[str, int] = {}
    out: list[dict[str, Any]] = []
    for cell in cells:
        base = f"p{cell['page_idx']}-t{cell['table_index']}-r{cell['row']}c{cell['col']}"
        count = seen.get(base, 0) + 1
        seen[base] = count
        cell_id = base if count == 1 else f"{base}-{count}"
        cell["id"] = cell_id
        out.append(cell)
    return out


def build_table_grid_from_cells(cells: list[dict[str, Any]]) -> dict[str, Any]:
    """由单元格记录重建逻辑栅格（row/col/span）。"""
    if not cells:
        return {"rows": 0, "cols": 0, "cells": []}
    rows = max(c["row"] + c["row_span"] for c in cells)
    cols = max(c["col"] + c["col_span"] for c in cells)
    ordered = sorted(cells, key=lambda c: (c["row"], c["col"]))
    return {"rows": rows, "cols": cols, "cells": ordered}


def interpolate_grid_bbox(
    table_bbox: list[float] | None,
    rows: int,
    cols: int,
    row: int,
    col: int,
    row_span: int = 1,
    col_span: int = 1,
) -> list[float] | None:
    """按等分栅格把 HTML 单元格 (row,col,span) 映射为表 bbox 内的近似 bbox。

    仅用于跨来源对照时给无坐标的 HTML 单元格一个参考位置，精度有限，评审时按低置信位置处理。
    """
    if not table_bbox or rows <= 0 or cols <= 0:
        return None
    x0, y0, x1, y1 = table_bbox
    cw, ch = (x1 - x0) / cols, (y1 - y0) / rows
    return [
        round(x0 + col * cw, 6),
        round(y0 + row * ch, 6),
        round(x0 + min(cols, col + col_span) * cw, 6),
        round(y0 + min(rows, row + row_span) * ch, 6),
    ]


def load_cells(task_dir: Path, middle_json: dict[str, Any] | None) -> dict[str, Any]:
    """加载单元格：优先 Middle JSON 扩展，其次附加 *table_cells*.json；并合并表格块。

    返回结构可直接序列化给前端：
    {source, source_files, reason, cells, tables, stats, warnings}
    """
    warnings: list[str] = []
    cells: list[dict[str, Any]] = []
    source: str | None = None
    source_files: list[str] = []
    skipped = 0

    if isinstance(middle_json, dict):
        extensions = middle_json.get("extensions")
        if isinstance(extensions, dict) and isinstance(extensions.get(MINERU_CELLS_KEY), list):
            raw_list = extensions.get(MINERU_CELLS_KEY) or []
            for raw in raw_list:
                record = normalize_cell_record(raw, origin="middle_json")
                if record is None:
                    skipped += 1
                else:
                    cells.append(record)
            if cells:
                source = "middle_json"
                source_files = ["middle_json.json"]

    if not cells:
        for path in find_sidecar_cell_files(task_dir):
            try:
                if path.stat().st_size > SIDECAR_MAX_BYTES:
                    warnings.append(f"跳过过大的附加文件：{path.name}")
                    continue
                with open(path, "r", encoding="utf-8-sig") as handle:
                    payload = json.load(handle)
            except (OSError, ValueError) as exc:
                warnings.append(f"附加文件解析失败：{path.name}（{exc}）")
                continue
            found, skip_count = extract_cells_from_payload(payload, origin=f"sidecar:{path.name}")
            skipped += skip_count
            if found:
                cells.extend(found)
                source_files.append(str(path.relative_to(task_dir)).replace("\\", "/"))
        if cells:
            source = "sidecar"

    cells = _dedupe_cells(cells)
    if skipped and source == "sidecar":
        warnings.append(f"附加单元格文件中有 {skipped} 条记录缺少可用 bbox（localized=false 或字段不完整），已跳过；其余 {len(cells)} 条正常加载。")

    # 只保留 bbox 合法的单元格（normalize_cell_record 已过滤），按页表行列排序
    cells.sort(key=lambda c: (c["page_idx"], str(c["table_index"]).zfill(6), c["row"], c["col"]))

    tables = extract_table_blocks(middle_json)
    table_map: dict[tuple[int, str], dict[str, Any]] = {}
    for table in tables:
        key = (table["page_idx"], str(table["table_index"]))
        table_map[key] = table

    # 表格块补充单元格统计 / 栅格
    cells_by_table: dict[tuple[int, str], list[dict[str, Any]]] = {}
    for cell in cells:
        key = (cell["page_idx"], str(cell["table_index"]))
        cells_by_table.setdefault(key, []).append(cell)
        if key not in table_map:
            table_map[key] = {
                "page_idx": cell["page_idx"],
                "table_index": cell["table_index"],
                "bbox": None,
                "html": "",
                "html_grid": {"rows": 0, "cols": 0, "cells": []},
                "format": "cells",
                "caption": "",
                "source": "cells",
            }

    out_tables: list[dict[str, Any]] = []
    for table in sorted(table_map.values(), key=lambda t: (t["page_idx"], str(t["table_index"]))):
        key = (table["page_idx"], str(table["table_index"]))
        table_cells = cells_by_table.get(key, [])
        grid = build_table_grid_from_cells(table_cells) if table_cells else table.get("html_grid") or {"rows": 0, "cols": 0, "cells": []}
        html_grid = table.get("html_grid") or {"rows": 0, "cols": 0, "cells": []}
        bbox = table.get("bbox")
        if bbox is None and table_cells:
            bbox = [
                min(c["bbox"][0] for c in table_cells),
                min(c["bbox"][1] for c in table_cells),
                max(c["bbox"][2] for c in table_cells),
                max(c["bbox"][3] for c in table_cells),
            ]
        out_tables.append(
            {
                "page_idx": table["page_idx"],
                "table_index": table["table_index"],
                "bbox": bbox,
                "html": table.get("html", ""),
                "format": table.get("format", "html"),
                "rows": grid["rows"],
                "cols": grid["cols"],
                "cells": grid["cells"] if table_cells else [],
                "html_cells": html_grid["cells"],
                "html_rows": html_grid["rows"],
                "html_cols": html_grid["cols"],
                "has_cells": bool(table_cells),
                "cell_ids": [c["id"] for c in table_cells],
                "source": table.get("source", "middle_json"),
            }
        )

    if source is None:
        if not isinstance(middle_json, dict):
            reason = "尚未找到 Middle JSON 输出，无法读取表格。"
        elif not out_tables:
            reason = "本次解析结果中没有任何表格。"
        else:
            reason = (
                "本次解析没有产出单元格坐标。当前仅 basic 档的表结构模型（UNet/LynxTSR）会写入 "
                "extensions.mineru_table_cells；VLM（standard/advanced）/ flash / 原生文本表格通常只有整表 HTML。"
                "若输出目录中存在附加的 *table_cells*.json（例如 VLM 单元格定位结果），本页会自动读取。"
            )
    else:
        reason = ""

    return {
        "source": source,
        "source_files": source_files,
        "reason": reason,
        "cells": cells,
        "tables": out_tables,
        "warnings": warnings,
        "stats": {
            "cell_count": len(cells),
            "table_count": len(out_tables),
            "tables_with_cells": sum(1 for t in out_tables if t["has_cells"]),
            "skipped": skipped,
        },
    }
