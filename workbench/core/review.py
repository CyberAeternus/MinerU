"""复核引擎：跨来源对比、字段/单元格可信度分级、人工确认闭环。

可信度不是模型自报分数，而是可解释的证据组合：
  1. 接地（grounding）：值必须能在本次识别结果（单元格/表格 HTML/文本块/Markdown/PDF 文本层）中找到；
  2. 交叉一致：至少一个独立来源（另一档位任务、PDF 文本层、结构化交叉抽取、勾稽关系）印证；
  3. 规则校验：格式、必填、金额勾稽、大写金额等；
  4. 人工确认：制单员确认/修改/标记优先于自动判定；
  5. 模型自报信号（LLM uncertain、OCR/VLM 置信度）只作弱证据，不能单独决定绿色。
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from .blocks import block_type_label
from .cells import interpolate_grid_bbox
from .corpus import Corpus
from .rules import canonical_for_key, evaluate_rules, leaf_key, load_rules_config, select_profile
from .util import (
    bbox_contains,
    bbox_iou,
    normalize_loose,
    parse_date_like,
    parse_number,
    read_json_file,
    text_similarity,
)
from .validator import flatten_json_paths, schema_required_paths

STATUS_LABELS = {"green": "确定", "yellow": "待复核", "red": "冲突/无效", "neutral": "空/无需复核"}
STATUS_ICONS = {"green": "✓", "yellow": "!", "red": "✕", "neutral": "·"}
STATUS_ORDER = {"red": 0, "yellow": 1, "green": 2, "neutral": 3}


# ---------------------------------------------------------------------------
# 人工复核状态
# ---------------------------------------------------------------------------


def load_human_state(task_dir: Path) -> dict[str, Any]:
    """读取任务目录下的人工复核记录 review.json。"""
    data = read_json_file(task_dir / "review.json", None)
    if not isinstance(data, dict):
        data = {}
    fields = data.get("fields") if isinstance(data.get("fields"), dict) else {}
    cells = data.get("cells") if isinstance(data.get("cells"), dict) else {}
    blocks = data.get("blocks") if isinstance(data.get("blocks"), dict) else {}
    return {
        "reviewer": str(data.get("reviewer") or ""),
        "fields": fields,
        "cells": cells,
        "blocks": blocks,
        "updated_at": data.get("updated_at") or "",
    }


def set_human_decision(
    state: dict[str, Any],
    *,
    target: str,
    key: str,
    action: str,
    value: Any = None,
    note: str = "",
    reviewer: str = "",
    original_value: Any = None,
) -> dict[str, Any]:
    """更新一条人工复核决策（返回新状态，不落盘）。action=reset 时删除记录。"""
    bucket_name = "fields" if target == "field" else ("blocks" if target == "block" else "cells")
    bucket = state.setdefault(bucket_name, {})
    if action == "reset":
        bucket.pop(key, None)
    else:
        record: dict[str, Any] = {
            "action": action,
            "reviewer": reviewer or state.get("reviewer") or "",
            "note": note,
            "at": _now(),
        }
        if action == "modified":
            record["value"] = value
            record["original_value"] = original_value
        bucket[key] = record
    state["reviewer"] = reviewer or state.get("reviewer") or ""
    state["updated_at"] = _now()
    return state


def _now() -> str:
    """当前 ISO 时间（延迟导入避免顶层开销）。"""
    from .util import now_iso

    return now_iso()


def _path_tokens(path: str) -> list[str | int]:
    """把 a.b[0].c 解析为 ['a','b',0,'c']。"""
    tokens: list[str | int] = []
    for part in path.split("."):
        if not part:
            continue
        match = re.match(r"^([^\[\]]+)((?:\[\d+\])*)$", part)
        if not match:
            tokens.append(part)
            continue
        tokens.append(match.group(1))
        for idx in re.findall(r"\[(\d+)\]", match.group(2)):
            tokens.append(int(idx))
    return tokens


def _get_by_path(data: Any, path: str) -> tuple[bool, Any]:
    """按路径取值，返回 (是否存在, 值)。"""
    node = data
    for token in _path_tokens(path):
        if isinstance(token, int):
            if not isinstance(node, list) or token >= len(node):
                return False, None
            node = node[token]
        else:
            if not isinstance(node, dict) or token not in node:
                return False, None
            node = node[token]
    return True, node


def apply_human_to_data(data: Any, human_fields: dict[str, Any]) -> tuple[Any, list[str], list[str]]:
    """把人工“修改”结果合并进结构化数据（深拷贝）；返回 (新数据, 已应用路径, 警告)。"""
    import copy

    merged = copy.deepcopy(data)
    applied: list[str] = []
    warnings: list[str] = []
    for path, record in (human_fields or {}).items():
        if not isinstance(record, dict) or record.get("action") != "modified":
            continue
        tokens = _path_tokens(path)
        if not tokens:
            continue
        node = merged
        ok = True
        for token in tokens[:-1]:
            if isinstance(token, int):
                if isinstance(node, list) and token < len(node):
                    node = node[token]
                else:
                    ok = False
                    break
            elif isinstance(node, dict) and token in node:
                node = node[token]
            else:
                ok = False
                break
        if not ok:
            warnings.append(f"人工修改路径不存在，已跳过：{path}")
            continue
        last = tokens[-1]
        if isinstance(last, int):
            if isinstance(node, list) and last < len(node):
                node[last] = record.get("value")
                applied.append(path)
            else:
                warnings.append(f"人工修改路径不存在，已跳过：{path}")
        elif isinstance(node, dict):
            node[last] = record.get("value")
            applied.append(path)
    return merged, applied, warnings


# ---------------------------------------------------------------------------
# 值比较辅助
# ---------------------------------------------------------------------------


def values_agree(a: Any, b: Any) -> bool:
    """判断两个字段值是否一致（数值按数值比、日期按日期比、其余按宽松文本比）。"""
    if a is None or b is None:
        return a is None and b is None
    if isinstance(a, bool) or isinstance(b, bool):
        return a == b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return abs(float(a) - float(b)) <= max(0.005, abs(float(a)) * 1e-9)
    na, nb = parse_number(a), parse_number(b)
    if na is not None and nb is not None and not _looks_like_plain_text(a):
        return abs(na - nb) <= max(0.005, abs(na) * 1e-9)
    da, db = parse_date_like(a), parse_date_like(b)
    if da is not None and db is not None and (_looks_like_date(a) or _looks_like_date(b)):
        return da == db
    return normalize_loose(a) == normalize_loose(b)


def _looks_like_plain_text(value: Any) -> bool:
    """像普通文本（含中文或长度较长）而不像金额的字符串。"""
    text = str(value)
    return bool(re.search(r"[\u4e00-\u9fffA-Za-z]", text)) and len(text) > 6


def _looks_like_date(value: Any) -> bool:
    """字符串是否明显是日期写法。"""
    return bool(re.search(r"(?:19|20)\d{2}\s*[-/.年]\s*\d{1,2}\s*[-/.月]\s*\d{1,2}|^\d{1,2}[/-]\d{1,2}[/-](?:19|20)\d{2}$", str(value)))


def _short(value: Any, limit: int = 120) -> str:
    """截断显示值。"""
    text = value if isinstance(value, str) else ("" if value is None else str(value))
    text = text.replace("\n", " ")
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _loc_from_match(match: dict[str, Any]) -> dict[str, Any]:
    """把接地匹配转为可点击定位的位置记录。"""
    return {
        "origin": match.get("origin"),
        "origin_label": match.get("origin_label"),
        "page_idx": match.get("page_idx"),
        "table_index": match.get("table_index"),
        "row": match.get("row"),
        "col": match.get("col"),
        "cell_id": match.get("cell_id"),
        "block_id": match.get("block_id"),
        "block_type": match.get("block_type"),
        "sub_type": match.get("sub_type"),
        "bbox": match.get("bbox"),
        "source_bbox": match.get("source_bbox", match.get("bbox")),
        "layout_bbox": match.get("layout_bbox"),
        "polygon": match.get("polygon"),
        "quote": match.get("quote", ""),
        "match": match.get("match"),
    }


def _dedupe_locations(matches: list[dict[str, Any]], origin_filter: set[str] | None = None, limit: int = 6) -> list[dict[str, Any]]:
    """按来源/位置去重并限制数量，优先保留有 bbox 的位置。"""
    out: list[dict[str, Any]] = []
    seen: set[tuple[Any, ...]] = set()
    ordered = sorted(matches, key=lambda m: (0 if m.get("bbox") else 1, 0 if m.get("origin") == "cell" else 1))
    for match in ordered:
        if origin_filter and match.get("origin") not in origin_filter:
            continue
        key = (match.get("origin"), match.get("page_idx"), match.get("table_index"), match.get("row"), match.get("col"), match.get("cell_id"), match.get("block_id"))
        if key in seen:
            continue
        seen.add(key)
        out.append(_loc_from_match(match))
        if len(out) >= limit:
            break
    return out


# ---------------------------------------------------------------------------
# 跨来源表格/单元格对比
# ---------------------------------------------------------------------------


def _table_cells(table: dict[str, Any]) -> list[dict[str, Any]]:
    """取表格的栅格单元格（优先单元格块，其次 HTML 栅格）。"""
    if table.get("has_cells"):
        return list(table.get("cells") or [])
    return list(table.get("html_cells") or [])


def _table_shape(table: dict[str, Any]) -> tuple[int, int]:
    """表格栅格行列数。"""
    if table.get("has_cells"):
        return int(table.get("rows") or 0), int(table.get("cols") or 0)
    return int(table.get("html_rows") or 0), int(table.get("html_cols") or 0)


def _table_text_loose(table: dict[str, Any]) -> str:
    """表格全部单元格文本拼接（宽松归一化）。"""
    return "".join(normalize_loose(c.get("text", "")) for c in _table_cells(table))


def _geom_bbox(obj: dict[str, Any] | None) -> list[float] | None:
    """跨来源比对用的几何框：优先原页坐标 source_bbox，其次布局 bbox。"""
    if not isinstance(obj, dict):
        return None
    return obj.get("source_bbox") or obj.get("bbox")


def _match_tables_by_bbox(primary_tables: list[dict[str, Any]], ref_tables: list[dict[str, Any]]) -> list[tuple[dict[str, Any] | None, dict[str, Any] | None]]:
    """按 bbox 重叠贪心配对同页表格（优先原页坐标 source_bbox），未配对的两侧也保留。"""
    pairs: list[tuple[dict[str, Any] | None, dict[str, Any] | None]] = []
    remaining = list(ref_tables)
    for pt in sorted(primary_tables, key=lambda t: -((_geom_bbox(t) or [0, 0, 0, 0])[2] - (_geom_bbox(t) or [0, 0, 0, 0])[0])):
        best_index = -1
        best_score = 0.0
        p_bbox = _geom_bbox(pt)
        if p_bbox:
            for index, rt in enumerate(remaining):
                r_bbox = _geom_bbox(rt)
                if not r_bbox:
                    continue
                iou = bbox_iou(p_bbox, r_bbox)
                contain = max(bbox_contains(p_bbox, r_bbox), bbox_contains(r_bbox, p_bbox))
                score = max(iou, 0.7 * contain)
                if score > best_score:
                    best_score = score
                    best_index = index
        if best_index >= 0 and best_score >= 0.3:
            pairs.append((pt, remaining.pop(best_index)))
        else:
            pairs.append((pt, None))
    for rt in remaining:
        pairs.append((None, rt))
    return pairs


def _best_cell_match(primary_cell: dict[str, Any], candidates: list[dict[str, Any]], agree_sim: float) -> tuple[float, dict[str, Any] | None, bool]:
    """在一组参考单元格中找最相近的一条；返回 (相似度, 参考格, 是否一致)。"""
    p_text = primary_cell.get("text", "")
    p_loose = normalize_loose(p_text)
    best_sim = 0.0
    best_cell: dict[str, Any] | None = None
    for cand in candidates:
        c_text = cand.get("text", "")
        c_loose = normalize_loose(c_text)
        if not p_loose and not c_loose:
            continue
        if p_loose and c_loose and (p_loose == c_loose or (len(min(p_loose, c_loose, key=len)) >= 2 and (p_loose in c_loose or c_loose in p_loose))):
            sim = 1.0
        else:
            sim = text_similarity(p_text, c_text)
        if sim > best_sim:
            best_sim = sim
            best_cell = cand
    agree = best_cell is not None and best_sim >= agree_sim
    return best_sim, best_cell, agree


def _grid_signature(cell: dict[str, Any]) -> tuple[Any, Any, Any, Any]:
    """单元格的 (row, col, row_span, col_span)。"""
    return (cell.get("row"), cell.get("col"), cell.get("row_span", 1), cell.get("col_span", 1))


def compare_tables(
    primary_table: dict[str, Any],
    ref_table: dict[str, Any] | None,
    *,
    agree_sim: float = 0.8,
    conflict_sim: float = 0.45,
    max_mismatches: int = 60,
) -> dict[str, Any]:
    """对比两张表：同网格时逐格比，网格不同时按文本包含比对。"""
    p_cells = _table_cells(primary_table)
    p_shape = _table_shape(primary_table)
    result: dict[str, Any] = {
        "primary": {
            "page_idx": primary_table.get("page_idx"),
            "table_index": primary_table.get("table_index"),
            "bbox": primary_table.get("bbox"),
            "rows": p_shape[0],
            "cols": p_shape[1],
            "has_cells": bool(primary_table.get("has_cells")),
            "cell_count": len(p_cells),
        },
        "reference": None,
        "alignment": "no_counterpart",
        "stats": {"compared": 0, "agree": 0, "conflict": 0, "only_primary": 0, "only_reference": 0, "ref_cells_empty": 0},
        "mismatches": [],
        "note": "",
    }
    if ref_table is None:
        result["stats"]["only_primary"] = len([c for c in p_cells if c.get("text")])
        result["note"] = "参考任务同页未找到对应表格"
        return result

    r_cells = _table_cells(ref_table)
    r_shape = _table_shape(ref_table)
    result["reference"] = {
        "page_idx": ref_table.get("page_idx"),
        "table_index": ref_table.get("table_index"),
        "bbox": ref_table.get("bbox"),
        "rows": r_shape[0],
        "cols": r_shape[1],
        "has_cells": bool(ref_table.get("has_cells")),
        "cell_count": len(r_cells),
    }
    stats = result["stats"]
    mismatches: list[dict[str, Any]] = []

    if p_shape == r_shape and p_shape[0] > 0 and p_shape[1] > 0:
        result["alignment"] = "grid_aligned"
        ref_map = {_grid_signature(c): c for c in r_cells}
        p_seen: set[tuple[Any, Any, Any, Any]] = set()
        for p_cell in sorted(p_cells, key=lambda c: (c.get("row", 0), c.get("col", 0))):
            sig = _grid_signature(p_cell)
            ref_cell = ref_map.get(sig)
            p_text = p_cell.get("text", "")
            if ref_cell is None:
                if p_text:
                    stats["only_primary"] += 1
                    if len(mismatches) < max_mismatches:
                        mismatches.append({
                            "status": "only_primary",
                            "similarity": 0.0,
                            "primary": _cell_brief(p_cell),
                            "reference": None,
                            "reason": "参考表格该位置没有对应单元格",
                        })
                continue
            p_seen.add(sig)
            stats["compared"] += 1
            r_text = ref_cell.get("text", "")
            sim, _, agree = _best_cell_match(p_cell, [ref_cell], agree_sim)
            if not p_text and not r_text:
                stats["ref_cells_empty"] += 1
                continue
            if agree or (not p_text and not r_text):
                stats["agree"] += 1
            elif not p_text or not r_text:
                stats["conflict" if p_text else "only_primary"] += 1 if p_text else 0
                if len(mismatches) < max_mismatches:
                    mismatches.append({
                        "status": "text_empty_mismatch",
                        "similarity": round(sim, 3),
                        "primary": _cell_brief(p_cell),
                        "reference": _cell_brief(ref_cell),
                        "reason": "一方为空、另一方有文本",
                    })
            else:
                stats["conflict"] += 1
                if len(mismatches) < max_mismatches:
                    mismatches.append({
                        "status": "conflict",
                        "similarity": round(sim, 3),
                        "primary": _cell_brief(p_cell),
                        "reference": _cell_brief(ref_cell),
                        "reason": f"文本不一致（相似度 {sim:.2f}）",
                    })
        for ref_cell in r_cells:
            sig = _grid_signature(ref_cell)
            if sig in p_seen:
                continue
            if ref_cell.get("text"):
                stats["only_reference"] += 1
                if len(mismatches) < max_mismatches:
                    mismatches.append({
                        "status": "only_reference",
                        "similarity": 0.0,
                        "primary": None,
                        "reference": _cell_brief(ref_cell),
                        "reason": "主任务表格该位置没有对应单元格",
                    })
        result["note"] = "网格行列一致，按 (row,col,span) 逐格对比"
    else:
        result["alignment"] = "grid_mismatch"
        ref_text_loose = _table_text_loose(ref_table)
        matched_ref_sigs: set[tuple[Any, Any, Any, Any]] = set()
        for p_cell in sorted(p_cells, key=lambda c: (c.get("row", 0), c.get("col", 0))):
            p_text = p_cell.get("text", "")
            p_loose = normalize_loose(p_text)
            if not p_loose:
                continue
            stats["compared"] += 1
            best_sim, best_ref, agree = _best_cell_match(p_cell, r_cells, agree_sim)
            if agree:
                stats["agree"] += 1
                if best_ref is not None:
                    matched_ref_sigs.add(_grid_signature(best_ref))
            elif len(p_loose) >= 2 and p_loose in ref_text_loose:
                stats["agree"] += 1
                if best_ref is not None:
                    matched_ref_sigs.add(_grid_signature(best_ref))
            else:
                stats["conflict"] += 1
                if len(mismatches) < max_mismatches:
                    mismatches.append({
                        "status": "conflict" if best_ref is not None else "only_primary",
                        "similarity": round(best_sim, 3),
                        "primary": _cell_brief(p_cell),
                        "reference": _cell_brief(best_ref) if best_ref else None,
                        "reason": f"文本在参考表格中未找到（最相近相似度 {best_sim:.2f}）",
                    })
        for r_cell in r_cells:
            sig = _grid_signature(r_cell)
            if not r_cell.get("text") or sig in matched_ref_sigs:
                continue
            r_loose = normalize_loose(r_cell.get("text", ""))
            if len(r_loose) >= 2 and r_loose in _table_text_loose(primary_table):
                continue
            stats["only_reference"] += 1
            if len(mismatches) < max_mismatches:
                mismatches.append({
                    "status": "only_reference",
                    "similarity": 0.0,
                    "primary": None,
                    "reference": _cell_brief(r_cell),
                    "reason": "参考表格该单元格文本在主任务表格中未找到",
                })
        result["note"] = f"网格行列不一致（主 {p_shape[0]}×{p_shape[1]}，参考 {r_shape[0]}×{r_shape[1]}），按文本包含关系对比，不逐格对齐"
    result["mismatches"] = mismatches
    return result


def _cell_brief(cell: dict[str, Any]) -> dict[str, Any]:
    """对比展示用的单元格摘要。"""
    return {
        "row": cell.get("row"),
        "col": cell.get("col"),
        "row_span": cell.get("row_span", 1),
        "col_span": cell.get("col_span", 1),
        "text": _short(cell.get("text", ""), 160),
        "bbox": cell.get("source_bbox") or cell.get("bbox"),
        "polygon": cell.get("polygon"),
        "page_idx": cell.get("page_idx"),
    }


def compare_corpora(primary: Corpus, ref: Corpus, thresholds: dict[str, Any]) -> dict[str, Any]:
    """构建两份解析结果的交叉对比视图（按页）。"""
    agree_sim = float(thresholds.get("cell_agree_similarity", 0.8))
    conflict_sim = float(thresholds.get("cell_conflict_similarity", 0.45))
    p_tables = primary.cells_payload.get("tables") or []
    r_tables = ref.cells_payload.get("tables") or []
    pages = sorted({int(t.get("page_idx", 0)) for t in p_tables} | {int(t.get("page_idx", 0)) for t in r_tables} | set(primary.text_layer_pages) | set(ref.text_layer_pages))
    page_reports: list[dict[str, Any]] = []
    totals = {"tables_paired": 0, "grids_aligned": 0, "grids_mismatched": 0, "cells_compared": 0, "agree": 0, "conflict": 0, "only_primary": 0, "only_reference": 0}
    for page_idx in pages:
        p_page_tables = [t for t in p_tables if int(t.get("page_idx", 0)) == page_idx]
        r_page_tables = [t for t in r_tables if int(t.get("page_idx", 0)) == page_idx]
        pairs = _match_tables_by_bbox(p_page_tables, r_page_tables) if (p_page_tables or r_page_tables) else []
        table_reports: list[dict[str, Any]] = []
        for pt, rt in pairs:
            if pt is not None:
                report = compare_tables(pt, rt, agree_sim=agree_sim, conflict_sim=conflict_sim)
            else:
                # 只有参考侧有表
                report = compare_tables(_empty_table(page_idx, rt), rt, agree_sim=agree_sim, conflict_sim=conflict_sim)
                report["alignment"] = "only_reference"
            table_reports.append(report)
            stats = report["stats"]
            totals["cells_compared"] += stats["compared"]
            totals["agree"] += stats["agree"]
            totals["conflict"] += stats["conflict"]
            totals["only_primary"] += stats["only_primary"]
            totals["only_reference"] += stats["only_reference"]
            if rt is not None and pt is not None:
                totals["tables_paired"] += 1
                if report["alignment"] == "grid_aligned":
                    totals["grids_aligned"] += 1
                elif report["alignment"] == "grid_mismatch":
                    totals["grids_mismatched"] += 1
        p_layer = primary.text_layer_pages.get(page_idx, "")
        r_layer = ref.text_layer_pages.get(page_idx, "")
        page_reports.append(
            {
                "page_idx": page_idx,
                "tables": table_reports,
                "text_layer": {
                    "primary_available": bool(p_layer.strip()),
                    "primary_chars": len(p_layer),
                    "reference_available": bool(r_layer.strip()),
                    "reference_chars": len(r_layer),
                },
            }
        )
    block_diff = compare_blocks(primary, ref, thresholds)
    totals_with_blocks = {**totals, "blocks": block_diff["stats"]}
    p_has_cells = bool(primary.cells_payload.get("cells"))
    r_has_cells = bool(ref.cells_payload.get("cells"))
    compare_level = "cell_and_block" if (p_has_cells and r_has_cells) else "block_only"
    notes = [
        "表格配对按 bbox 重叠（IoU/包含度 ≥ 0.3）；网格行列一致时逐格比较，不一致时只做文本包含比较，避免把不同网格误报为冲突。",
        "跨档位/跨后端对比时（如 standard VLM 表格 HTML vs basic TSR 单元格、MinerU vs PaddleOCR-VL），两侧来自不同模型/后端，文本一致才算相互印证。",
        "非表格内容块（text/header/doc_title/image/table_caption 等）按同页位置重叠（IoU/包含度，阈值 block_match_iou）配对，再比较文本相似度；不一致/仅单侧的列在 blocks 明细中。",
    ]
    if compare_level == "block_only":
        notes.append(
            "主任务或参考任务不提供单元格级坐标（cell_bbox=false 或无 table_cells）：不做单元格级逐格对比，仅做块级对比（非表格内容块 + 表格 HTML 栅格文本）；两侧都有单元格时才启用单元格级对比。"
        )
    return {
        "pages": page_reports,
        "summary": totals_with_blocks,
        "blocks": block_diff,
        "compare_level": compare_level,
        "notes": notes,
    }


def _empty_table(page_idx: int, ref_table: dict[str, Any]) -> dict[str, Any]:
    """构造占位空表，用于“只有参考侧有表”的对比分支。"""
    return {
        "page_idx": page_idx,
        "table_index": ref_table.get("table_index"),
        "bbox": None,
        "has_cells": False,
        "cells": [],
        "html_cells": [],
        "rows": 0,
        "cols": 0,
        "html_rows": 0,
        "html_cols": 0,
    }


# ---------------------------------------------------------------------------
# 单元格复核
# ---------------------------------------------------------------------------


def _owner_tables(owner: Corpus) -> dict[tuple[int, str], dict[str, Any]]:
    """以 (page, table_index) 索引表格。"""
    return {(int(t.get("page_idx", 0)), str(t.get("table_index"))): t for t in owner.cells_payload.get("tables") or []}


def _internal_html_check(cell: dict[str, Any], owner: Corpus) -> dict[str, Any]:
    """同源对照：单元格块文本 vs 同位置表格 HTML 栅格文本（同一次解析，不算独立来源）。"""
    table = _owner_tables(owner).get((int(cell.get("page_idx", 0)), str(cell.get("table_index"))))
    if not table or not table.get("has_cells") or not table.get("html_cells"):
        return {"status": "unavailable", "similarity": None, "html_text": ""}
    html_cell = None
    for cand in table["html_cells"]:
        if cand.get("row") == cell.get("row") and cand.get("col") == cell.get("col"):
            html_cell = cand
            break
    if html_cell is None:
        return {"status": "inconsistent", "similarity": 0.0, "html_text": "", "note": "表格 HTML 中缺少同位置单元格"}
    if (html_cell.get("row_span", 1), html_cell.get("col_span", 1)) != (cell.get("row_span", 1), cell.get("col_span", 1)):
        return {"status": "inconsistent", "similarity": None, "html_text": html_cell.get("text", ""), "note": "跨度与 HTML 不一致"}
    text_a, text_b = cell.get("text", ""), html_cell.get("text", "")
    if normalize_loose(text_a) == normalize_loose(text_b):
        return {"status": "consistent", "similarity": 1.0, "html_text": text_b}
    sim = text_similarity(text_a, text_b)
    return {"status": "consistent" if sim >= 0.8 else "inconsistent", "similarity": round(sim, 3), "html_text": text_b}


def _ref_independent(owner: Corpus, other: Corpus | None) -> bool:
    """另一份任务是否构成独立来源：不同识别后端、档位或解析模式才算独立。"""
    if other is None:
        return False
    return (other.backend, other.tier, other.parse_mode) != (owner.backend, owner.tier, owner.parse_mode)


def match_cell_to_other(cell: dict[str, Any], owner: Corpus, other: Corpus, thresholds: dict[str, Any]) -> dict[str, Any]:
    """把单元格与另一份解析结果比对，返回匹配来源、相似度与判定（agree/conflict/...）。"""
    agree_sim = float(thresholds.get("cell_agree_similarity", 0.8))
    conflict_sim = float(thresholds.get("cell_conflict_similarity", 0.45))
    page_idx = int(cell.get("page_idx", 0))
    text = cell.get("text", "")
    loose = normalize_loose(text)
    result: dict[str, Any] = {
        "available": True,
        "match_type": "none",  # cell | table | text | none
        "verdict": "no_counterpart",  # agree | conflict | ref_empty | ref_has_text | no_counterpart | ref_not_found
        "similarity": None,
        "ref_text": "",
        "ref_cell": None,
        "reason": "",
        "independent": _ref_independent(owner, other),
    }
    if not text.strip():
        # 主格为空：只记录参考同位置是否有文本
        pass

    # 1) 参考任务有单元格：按几何框匹配（优先原页坐标 source_bbox，旋转页也能对齐）
    ref_cells = [c for c in other.cells_payload.get("cells") or [] if int(c.get("page_idx", 0)) == page_idx]
    cell_bbox = _geom_bbox(cell)
    if ref_cells and cell_bbox:
        best_ref: dict[str, Any] | None = None
        best_score = 0.0
        for rc in ref_cells:
            rc_bbox = _geom_bbox(rc)
            if not rc_bbox:
                continue
            iou = bbox_iou(cell_bbox, rc_bbox)
            contain = max(bbox_contains(cell_bbox, rc_bbox), bbox_contains(rc_bbox, cell_bbox))
            score = max(iou, 0.8 * contain)
            if score > best_score:
                best_score = score
                best_ref = rc
        if best_ref is not None and best_score >= 0.45:
            ref_text = best_ref.get("text", "")
            sim = 1.0 if normalize_loose(text) == normalize_loose(ref_text) and normalize_loose(text) else text_similarity(text, ref_text)
            result.update({"match_type": "cell", "similarity": round(sim, 3), "ref_text": ref_text, "ref_cell": _cell_brief(best_ref)})
            if not loose and not normalize_loose(ref_text):
                result["verdict"] = "ref_empty"
            elif not loose:
                result.update({"verdict": "ref_has_text", "reason": "本单元格为空，但参考任务同位置有文本"})
            elif not normalize_loose(ref_text):
                result.update({"verdict": "ref_empty", "reason": "参考任务同位置单元格为空"})
            elif sim >= agree_sim:
                result.update({"verdict": "agree", "reason": f"与参考单元格文本一致（相似度 {sim:.2f}）"})
            else:
                result.update({"verdict": "conflict", "reason": f"与参考单元格文本不一致（相似度 {sim:.2f}）"})
            return result

    # 2) 与参考表格配对（bbox 重叠），在配对表的单元格中找文本
    owner_table = _owner_tables(owner).get((page_idx, str(cell.get("table_index"))))
    ref_tables = [t for t in other.cells_payload.get("tables") or [] if int(t.get("page_idx", 0)) == page_idx]
    paired: list[dict[str, Any]] = []
    owner_bbox = _geom_bbox(owner_table)
    if owner_table is not None and owner_bbox:
        for rt in ref_tables:
            rt_bbox = _geom_bbox(rt)
            if not rt_bbox:
                continue
            iou = bbox_iou(owner_bbox, rt_bbox)
            contain = max(bbox_contains(owner_bbox, rt_bbox), bbox_contains(rt_bbox, owner_bbox))
            if max(iou, 0.7 * contain) >= 0.3:
                paired.append(rt)
    if paired:
        candidates: list[dict[str, Any]] = []
        for rt in paired:
            candidates.extend(_table_cells(rt))
        if loose:
            best_sim, best_cell, agree = _best_cell_match(cell, candidates, agree_sim)
        else:
            best_sim, best_cell, agree = 0.0, candidates[0] if candidates else None, False
        ref_text = best_cell.get("text", "") if best_cell else ""
        result.update({"match_type": "table", "similarity": round(best_sim, 3), "ref_text": ref_text, "ref_cell": _cell_brief(best_cell) if best_cell else None})
        if not loose:
            # 参考侧只有 HTML 栅格（网格可能不一致），无法确认“同位置”文本，空单元格不标异常
            result.update({"verdict": "ref_empty", "reason": "空单元格（参考任务只提供整表 HTML，无法逐格确认同位置文本）"})
        elif agree:
            result.update({"verdict": "agree", "reason": f"在参考表格中找到一致文本（相似度 {best_sim:.2f}）"})
        elif not ref_text.strip():
            result.update({"verdict": "ref_empty", "reason": "参考表格对应区域为空"})
        else:
            result.update({"verdict": "conflict", "reason": f"参考表格对应区域文本不一致（最相近相似度 {best_sim:.2f}）"})
        return result

    # 3) 文本兜底：在参考任务同页内容中查找
    if loose:
        matches = [
            m
            for m in other.find_string(text)
            if (m.get("page_idx") == page_idx) or m.get("origin") == "markdown"
        ]
        if matches:
            match = matches[0]
            result.update({
                "match_type": "text",
                "verdict": "agree",
                "similarity": 1.0,
                "ref_text": text,
                "ref_cell": _loc_from_match(match),
                "reason": f"参考任务{('（' + str(match.get('origin_label')) + '）') if match.get('origin_label') else ''}中找到相同文本（位置可能不同）",
            })
            return result
        result.update({"verdict": "ref_not_found", "reason": "参考任务中未找到该文本"})
        return result
    result.update({"verdict": "ref_empty", "reason": "空单元格，参考任务无可比文本"})
    return result


def assess_cells(
    *,
    owner: Corpus,
    other: Corpus | None,
    role: str,
    human_cells: dict[str, Any],
    thresholds: dict[str, Any],
) -> list[dict[str, Any]]:
    """对某一任务的单元格逐格评估（状态：绿/黄/红/灰）。"""
    agree_sim = float(thresholds.get("cell_agree_similarity", 0.8))
    assessments: list[dict[str, Any]] = []
    cells = owner.cells_payload.get("cells") or []
    owner_task = owner.task_id
    other_independent = _ref_independent(owner, other) if other is not None else False
    for cell in cells:
        cell_id = cell.get("id") or ""
        human_key = f"{owner_task}:{cell_id}"
        human = human_cells.get(human_key)
        text = cell.get("text", "")
        internal = _internal_html_check(cell, owner)
        ref: dict[str, Any] | None = None
        if other is not None:
            ref = match_cell_to_other(cell, owner, other, thresholds)
        text_layer_agree: bool | None = None
        if owner.pdf_text_layer_independent and len(normalize_loose(text)) >= 2:
            layer = owner.text_layer_pages.get(int(cell.get("page_idx", 0)), "")
            text_layer_agree = normalize_loose(text) in normalize_loose(layer) if layer else None

        reasons: list[dict[str, str]] = []
        status = "yellow"
        basis = "single_source"
        display_text = text
        is_empty = not text.strip()

        def add(code: str, level: str, message: str) -> None:
            reasons.append({"code": code, "level": level, "text": message})

        # 同源一致性
        if internal["status"] == "inconsistent":
            add("internal_inconsistent", "error", f"单元格块与表格 HTML 同位置文本不一致（{internal.get('note') or '文本不同'}）")
        elif internal["status"] == "consistent":
            add("internal_consistent", "ok", "单元格块与表格 HTML 同位置文本一致（同源一致性，非独立来源）")

        # 参考来源证据
        corroborations: list[str] = []
        if ref is not None:
            verdict = ref["verdict"]
            ref_label = "参考任务"
            if verdict == "agree":
                if ref["independent"]:
                    corroborations.append("reference")
                    add("ref_agree", "ok", f"{ref_label}（{other.tier if other else ''}）{ref['reason']}，构成独立印证")
                else:
                    add("ref_same_source", "warn", f"{ref_label}{ref['reason']}，但同档位/同解析模式复跑不算独立来源")
            elif verdict == "conflict":
                add("ref_conflict", "error", ref["reason"])
            elif verdict == "ref_has_text":
                add("ref_has_text", "warn", ref["reason"])
            elif verdict == "ref_empty":
                add("ref_empty", "warn", ref["reason"])
            elif verdict == "ref_not_found":
                add("ref_not_found", "warn", ref["reason"])
        if text_layer_agree:
            corroborations.append("pdf_text_layer")
            add("text_layer_agree", "ok", "PDF 文本层中也能找到该单元格文本，构成独立印证")
        elif text_layer_agree is False:
            add("text_layer_diff", "warn", "PDF 文本层中未找到该单元格文本")

        if is_empty:
            if ref is not None and ref["verdict"] == "ref_has_text":
                status, basis = "yellow", "ref_has_text"
                basis = "ref_has_text"
            else:
                status, basis = "neutral", "empty"
                add("empty", "info", "空单元格，无需复核")
        elif internal["status"] == "inconsistent":
            status, basis = "red", "internal_conflict"
        elif ref is not None and ref["verdict"] == "conflict":
            status, basis = "red", "cross_conflict"
        elif corroborations:
            status, basis = "green", "corroborated"
            add("corroborated", "ok", "存在独立来源一致证据，判为确定")
        else:
            status, basis = "yellow", "single_source"
            add("needs_review", "warn", "仅单一来源（或参考任务未找到相同文本），需人工复核后才能确定")

        # 人工操作优先
        if isinstance(human, dict) and human.get("action") in ("confirmed", "modified", "flagged", "reset"):
            action = human["action"]
            if action == "confirmed":
                status, basis = "green", "human_confirmed"
                add("human_confirmed", "ok", f"制单员 {human.get('reviewer') or '（未署名）'} 已确认")
            elif action == "modified":
                status, basis = "green", "human_modified"
                display_text = str(human.get("value", ""))
                add("human_modified", "ok", f"制单员 {human.get('reviewer') or '（未署名）'} 修改为：{_short(display_text, 80)}")
            elif action == "flagged":
                status, basis = "red", "human_flagged"
                add("human_flagged", "error", f"制单员 {human.get('reviewer') or '（未署名）'} 标记存疑/需复核")
            if human.get("note"):
                add("human_note", "info", f"复核备注：{human['note']}")

        if basis == "corroborated" and is_empty:
            status, basis = "neutral", "empty"

        confidence = cell.get("confidence")
        signals = cell.get("signals") if isinstance(cell.get("signals"), dict) else None
        if confidence is not None:
            conf_source = cell.get("confidence_source")
            conf_note = (
                "单元格 OCR 识别分均值（confidence_source=ocr_rec_mean，未校准，仅作弱证据，不参与绿色判定）"
                if conf_source == "ocr_rec_mean"
                else "单元格自带的识别置信度（若存在）只作弱证据，不参与绿色判定"
            )
            model_signal = {
                "available": True,
                "confidence": confidence,
                "confidence_source": conf_source,
                "signals": signals,
                "note": conf_note,
            }
        elif signals:
            parts: list[str] = []
            if signals.get("ocr_match_mean_score") is not None:
                parts.append(f"OCR 定位锚点均分 {signals['ocr_match_mean_score']}（{signals.get('ocr_match_count')} 个 token）")
            if signals.get("vlm_block_score") is not None:
                parts.append(f"VLM 块分数 {signals['vlm_block_score']}")
            if cell.get("bbox_source"):
                parts.append(f"bbox 来源 {cell['bbox_source']}")
            if cell.get("text_anchored") is not None:
                parts.append("有文本锚点" if cell.get("text_anchored") else "无文本锚点")
            model_signal = {
                "available": True,
                "confidence": None,
                "signals": signals,
                "bbox_source": cell.get("bbox_source"),
                "text_anchored": cell.get("text_anchored"),
                "note": "识别附加信号（原始、未校准，仅作弱证据，不参与绿色判定）：" + "；".join(parts or ["无"]),
            }
        else:
            model_signal = {"available": False, "confidence": None, "signals": None, "note": "本次输出未提供单元格级置信度"}

        assessments.append(
            {
                "role": role,
                "task_id": owner_task,
                "cell_id": cell_id,
                "human_key": human_key,
                "page_idx": cell.get("page_idx"),
                "table_index": cell.get("table_index"),
                "row": cell.get("row"),
                "col": cell.get("col"),
                "row_span": cell.get("row_span", 1),
                "col_span": cell.get("col_span", 1),
                "bbox": cell.get("bbox"),
                "source_bbox": cell.get("source_bbox") or cell.get("bbox"),
                "polygon": cell.get("polygon"),
                "text": text,
                "html": cell.get("html", ""),
                "display_text": display_text,
                "empty": is_empty,
                "status": status,
                "status_label": STATUS_LABELS[status],
                "status_icon": STATUS_ICONS[status],
                "basis": basis,
                "tier": owner.tier,
                "reasons": reasons,
                "evidence": {
                    "internal_html": internal,
                    "reference": ref,
                    "text_layer": {
                        "available": bool(owner.text_layer_pages),
                        "independent": owner.pdf_text_layer_independent,
                        "agree": text_layer_agree,
                    },
                    "model_signal": model_signal,
                },
                "human": human if isinstance(human, dict) else None,
            }
        )
    return assessments


# ---------------------------------------------------------------------------
# 字段复核
# ---------------------------------------------------------------------------


def _template_matches(template: str, path: str) -> bool:
    """schema 路径模板（含 []）是否匹配实例路径。"""
    if "[]" not in template:
        return template == path
    pattern = re.escape(template).replace(r"\[\]", r"\[\d+\]")
    return re.search(f"^{pattern}$", path) is not None


def _evidence_applies(evidence_path: str, path: str) -> bool:
    """LLM 证据路径是否适用于该字段路径。"""
    if not evidence_path:
        return False
    ep = evidence_path
    if ep.startswith("data."):
        ep = ep[5:]
    if ep == path:
        return True
    if path.startswith(ep + ".") or path.startswith(ep + "["):
        return True
    if "[]" in ep and _template_matches(ep, path):
        return True
    return False


def _verify_quote(quote: str, corpus: Corpus) -> list[dict[str, Any]]:
    """核验 LLM 给出的原文引用是否真的存在于识别结果中。"""
    if not quote or not quote.strip():
        return []
    q = quote.strip()
    matches = corpus.find_string(q)
    if matches:
        return [m for m in matches if m.get("match") in ("exact", "normalized", "date")]
    number = parse_number(q)
    if number is not None and re.fullmatch(r"[¥￥$€\s]*[-+]?[\d,]+(?:\.\d+)?\s*(?:元|美元|USD|CNY|RMB)?", q, re.I):
        return corpus.find_number(number)
    if parse_date_like(q) is not None:
        return corpus.find_date(q)
    return []


def _derive_target_paths(rule_eval: dict[str, Any], config: dict[str, Any], profile: str) -> set[str]:
    """找出“勾稽关系目标字段”的实例路径（如价税合计），用于规则印证。"""
    profile_cfg = (config.get("profiles") or {}).get(profile) or {}
    rel_map = {str(r.get("id")): r for r in profile_cfg.get("relations") or [] if isinstance(r, dict)}
    targets: set[str] = set()
    for res in rule_eval.get("relation_results") or []:
        if res.get("status") != "pass":
            continue
        rel = rel_map.get(str(res.get("rule_id")))
        if not rel:
            continue
        rtype = rel.get("type")
        if rtype in ("add_equals", "sum_field_equals"):
            canonical = str(rel.get("target") or "")
        elif rtype == "uppercase_equals_number":
            canonical = str(rel.get("number") or "")
        else:
            continue
        for inst in (rule_eval.get("canonical") or {}).get(canonical, []):
            targets.add(inst["path"])
    return targets


def _relation_operands_grounded(rel: dict[str, Any], rule_eval: dict[str, Any], corpus: Corpus) -> bool:
    """勾稽关系的参与字段是否都在主识别结果中接地成功（非弱匹配）。"""
    canonical = rule_eval.get("canonical") or {}
    names: list[str] = []
    if rel.get("type") == "add_equals":
        names = [str(o) for o in rel.get("operands") or []] + [str(rel.get("target"))]
    elif rel.get("type") == "sum_field_equals":
        names = [str(rel.get("target"))]
        array_insts = canonical.get(str(rel.get("array"))) or []
        for inst in array_insts:
            if isinstance(inst.get("value"), list):
                amount_keys = [str(k) for k in rel.get("amount_keys") or []]
                for item in inst["value"]:
                    if not isinstance(item, dict):
                        continue
                    for key, val in item.items():
                        if any(normalize_loose(key) == normalize_loose(ak) or normalize_loose(ak) in normalize_loose(key) for ak in amount_keys):
                            ground = corpus.ground_value(val)
                            if not ground["grounded"] or ground.get("weak"):
                                return False
                            break
    elif rel.get("type") == "uppercase_equals_number":
        names = [str(rel.get("number"))]
    else:
        return False
    for name in names:
        for inst in canonical.get(name) or []:
            ground = corpus.ground_value(inst["value"])
            if not ground["grounded"] or ground.get("weak"):
                return False
    return True


def assess_fields(
    data: Any,
    *,
    corpus: Corpus,
    ref_corpus: Corpus | None,
    rule_eval: dict[str, Any],
    config: dict[str, Any],
    rules_profile: str,
    human_fields: dict[str, Any],
    schema: dict[str, Any] | None,
    run: dict[str, Any] | None,
    thresholds: dict[str, Any],
    ref_structured_map: dict[str, Any] | None = None,
    ref_structured_meta: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """对结构化数据的每个叶子字段给出状态、依据与证据。"""
    min_independent = int(thresholds.get("min_independent_sources_for_green", 1) or 1)
    require_grounding = bool(thresholds.get("require_primary_grounding", True))
    allow_rule_derived = bool(thresholds.get("allow_rule_derived_corroboration", True))
    allow_human_green = bool(thresholds.get("allow_human_confirm_green", True))
    uncertain_blocks = bool(thresholds.get("uncertain_requires_review", False))

    profile_cfg = (config.get("profiles") or {}).get(rules_profile) or {}
    fields_cfg = profile_cfg.get("fields") or {}
    rel_map = {str(r.get("id")): r for r in profile_cfg.get("relations") or [] if isinstance(r, dict)}
    canonical_map = rule_eval.get("canonical") or {}
    field_results_map: dict[str, list[dict[str, Any]]] = rule_eval.get("field_results") or {}
    derived_targets = _derive_target_paths(rule_eval, config, rules_profile)
    relation_pass_targets: dict[str, dict[str, Any]] = {}
    for res in rule_eval.get("relation_results") or []:
        if res.get("status") == "pass":
            for path in res.get("paths") or []:
                relation_pass_targets.setdefault(path, res)

    leaves = flatten_json_paths(data)
    leaf_paths = [p for p, _ in leaves]
    present = set(leaf_paths)

    # 规则里声明的必填字段缺失时补一条“缺失”条目
    extra_missing: list[dict[str, Any]] = []
    for res in rule_eval.get("results") or []:
        if res.get("kind") == "field" and res.get("status") == "fail" and str(res.get("rule_id", "")).startswith("required:"):
            for path in res.get("paths") or []:
                if path not in present and all(item["path"] != path for item in extra_missing):
                    extra_missing.append({"path": path, "value": None, "missing": True})
    if schema:
        for template in schema_required_paths(schema):
            if "[]" in template:
                continue
            covered = template in present or any(p.startswith(template + "[") or p.startswith(template + ".") for p in present)
            if not covered and all(item["path"] != template for item in extra_missing):
                extra_missing.append({"path": template, "value": None, "missing": True})

    items: list[dict[str, Any]] = [{"path": p, "value": v, "missing": False} for p, v in leaves] + extra_missing

    run_mode = (run or {}).get("mode") if isinstance(run, dict) else None
    run_evidence = [e for e in ((run or {}).get("evidence") or []) if isinstance(e, dict)] if isinstance(run, dict) else []
    run_uncertain = [str(u) for u in ((run or {}).get("uncertain") or [])] if isinstance(run, dict) else []
    ref_independent = _ref_independent(corpus, ref_corpus)
    ref_tier = ref_corpus.tier if ref_corpus is not None else None
    text_layer_available = bool(corpus.text_layer_pages)
    text_layer_independent = corpus.pdf_text_layer_independent

    grounding_cache: dict[str, dict[str, Any]] = {}

    def ground(text_key: str, value: Any) -> dict[str, Any]:
        if text_key not in grounding_cache:
            grounding_cache[text_key] = corpus.ground_value(value)
        return grounding_cache[text_key]

    # 预先接地所有叶子（勾稽参与字段需要）
    for item in items:
        if not item["missing"] and item["value"] is not None:
            ground(item["path"], item["value"])

    assessments: list[dict[str, Any]] = []
    for item in items:
        path = item["path"]
        value = item["value"]
        key = leaf_key(path)
        canonical = canonical_for_key(config, rules_profile, key)
        label = key
        if canonical and isinstance(fields_cfg.get(canonical), dict):
            label = str(fields_cfg[canonical].get("label") or canonical)
        elif canonical:
            label = canonical

        rules_here = field_results_map.get(path) or []
        if canonical and not rules_here:
            rules_here = field_results_map.get(canonical) or []
        # 去重（保持顺序）
        deduped_rules: list[dict[str, Any]] = []
        seen_rule: set[tuple[str, str]] = set()
        for res in rules_here:
            sig = (str(res.get("rule_id")), str(res.get("status")))
            if sig in seen_rule:
                continue
            seen_rule.add(sig)
            deduped_rules.append(res)
        rule_fails = [r for r in deduped_rules if r.get("status") == "fail"]
        rule_passes = [r for r in deduped_rules if r.get("status") == "pass"]

        is_missing = bool(item.get("missing")) or value is None or (isinstance(value, str) and not value.strip()) or value == [] or value == {}
        grounding = ground(path, value) if not is_missing and value is not None else None

        # 参考来源接地
        ref_ground: dict[str, Any] | None = None
        if ref_corpus is not None and not is_missing and grounding is not None and grounding.get("applicable"):
            ref_ground = ref_corpus.ground_value(value)

        # LLM 证据
        llm_checks: list[dict[str, Any]] = []
        if run_mode == "llm":
            for ev in run_evidence:
                if _evidence_applies(str(ev.get("path") or ""), path):
                    quote = str(ev.get("quote") or "")
                    verified_matches = _verify_quote(quote, corpus)
                    llm_checks.append(
                        {
                            "path": ev.get("path"),
                            "quote": _short(quote, 160),
                            "page": ev.get("page"),
                            "verified": bool(verified_matches),
                            "matches": [_loc_from_match(m) for m in verified_matches[:3]],
                        }
                    )
        llm_quote_provided = bool(llm_checks)
        llm_quote_unverified = any(not c["verified"] for c in llm_checks)
        llm_uncertain = any(_evidence_applies(u, path) or u == path for u in run_uncertain)

        # 结构化交叉抽取：参考任务的结构化结果
        cross_extraction: dict[str, Any] = {"available": False}
        if ref_structured_map is not None and path in ref_structured_map:
            ref_value = ref_structured_map[path]

            def _is_empty(item: Any) -> bool:
                """字段值是否视为空（null/空串/空容器）。"""
                return item is None or (isinstance(item, str) and not item.strip()) or item == [] or item == {}

            p_empty, r_empty = _is_empty(value), _is_empty(ref_value)
            if p_empty and r_empty:
                cross_extraction = {"available": True, "reference_value": ref_value, "agree": None, "both_empty": True, "meta": ref_structured_meta or {}}
            elif p_empty or r_empty:
                # 一侧为空只是“参考任务没抽到”，不构成两个来源的取值冲突
                cross_extraction = {"available": True, "reference_value": ref_value, "agree": None, "partial": True, "meta": ref_structured_meta or {}}
            else:
                cross_extraction = {"available": True, "reference_value": ref_value, "agree": values_agree(value, ref_value), "meta": ref_structured_meta or {}}

        # 勾稽规则作为独立证据（仅目标字段）
        rule_derived: dict[str, Any] | None = None
        if path in derived_targets and allow_rule_derived:
            target_res = None
            for res in rule_eval.get("relation_results") or []:
                if res.get("status") != "pass":
                    continue
                rel = rel_map.get(str(res.get("rule_id")))
                if not rel:
                    continue
                t_canon = str(rel.get("target") or rel.get("number") or "")
                if any(inst["path"] == path for inst in canonical_map.get(t_canon, [])):
                    target_res = (res, rel)
                    break
            if target_res is not None:
                res, rel = target_res
                operands_ok = _relation_operands_grounded(rel, rule_eval, corpus)
                rule_derived = {"rule_id": res.get("rule_id"), "label": res.get("label"), "pass": True, "operands_grounded": operands_ok, "message": res.get("message")}

        reasons: list[dict[str, str]] = []

        def add(code: str, level: str, message: str) -> None:
            reasons.append({"code": code, "level": level, "text": message})

        def describe_locations(ground: dict[str, Any], prefix: str) -> None:
            cell_matches = ground.get("cell_matches") or []
            block_matches = ground.get("block_matches") or []
            if cell_matches:
                first = cell_matches[0]
                add("grounded_cell", "ok", f"{prefix}单元格 p{first.get('page_idx')}·表{first.get('table_index')}·r{first.get('row')}c{first.get('col')} 中找到：“{_short(first.get('quote', ''), 60)}”")
            elif block_matches:
                first = block_matches[0]
                add("grounded_block", "ok", f"{prefix}内容块 {first.get('block_id')}（{first.get('block_type')}·p{first.get('page_idx')}）中找到：“{_short(first.get('quote', ''), 60)}”")
            elif ground.get("grounded"):
                origins = "、".join({"table_html": "表格 HTML", "block": "非表格内容块", "markdown": "Markdown", "pdf_text_layer": "PDF 文本层"}.get(o, o) for o in ground.get("origins", []))
                add("grounded_text", "ok", f"{prefix}在{origins}中找到该值")
            else:
                add("ungrounded", "warn" if prefix == "" else "info", f"{prefix}未在识别结果中找到该值")

        if not is_missing and grounding is not None:
            if grounding.get("applicable"):
                describe_locations(grounding, "主识别结果：")
                if grounding.get("weak"):
                    add("weak_grounding", "warn", "匹配到的数值过短/为 0，接地证据偏弱")
            else:
                add("grounding_not_applicable", "info", grounding.get("note") or "该值类型不做接地")

        # 独立印证来源
        corroborations: list[str] = []
        if ref_ground is not None:
            if ref_ground.get("grounded") and not ref_ground.get("weak"):
                if ref_independent:
                    corroborations.append("reference_task")
                    first_ref = (ref_ground.get("cell_matches") or ref_ground.get("matches") or [{}])[0]
                    loc_text = ""
                    if first_ref.get("origin") == "cell":
                        loc_text = f"（p{first_ref.get('page_idx')}·表{first_ref.get('table_index')}·r{first_ref.get('row')}c{first_ref.get('col')}）"
                    add("ref_grounded", "ok", f"参考任务（{ref_tier}）独立找到相同值{loc_text}，构成交叉印证")
                else:
                    add("ref_same_source", "warn", f"参考任务（{ref_tier}）也找到该值，但同档位/同模式复跑不算独立来源")
            else:
                add("ref_not_found", "info", f"参考任务（{ref_tier}）中未找到该值（可能是识别差异或参考任务未覆盖）")
        if text_layer_independent and grounding is not None and grounding.get("text_layer_found"):
            corroborations.append("pdf_text_layer")
            add("text_layer_grounded", "ok", "PDF 文本层中也能找到该值，构成独立印证（文本层 vs OCR/VLM）")
        if text_layer_available and not text_layer_independent:
            add("text_layer_same_source", "info", "PDF 文本层是本任务文本型解析自身的来源，不作为独立交叉证据")
        if rule_derived is not None:
            if rule_derived.get("operands_grounded"):
                corroborations.append("rule_derived")
                add("rule_derived", "ok", f"勾稽规则独立印证：{rule_derived.get('label')}（{_short(rule_derived.get('message', ''), 80)}）")
            else:
                add("rule_derived_ungrounded", "warn", f"勾稽规则通过（{rule_derived.get('label')}），但参与字段未能全部接地，不单独作为印证")
        if cross_extraction.get("available"):
            if cross_extraction.get("agree") is True:
                corroborations.append("cross_extraction")
                add("cross_extraction_agree", "ok", f"参考任务的结构化结果一致：{_short(cross_extraction.get('reference_value'), 60)}")
            elif cross_extraction.get("agree") is False:
                add("cross_extraction_conflict", "error", f"与参考任务结构化结果不一致：本任务={_short(value, 60)}，参考={_short(cross_extraction.get('reference_value'), 60)}")
            elif cross_extraction.get("partial"):
                side = "本任务" if is_missing else "参考任务"
                add("cross_extraction_partial", "info", f"{side}未抽取到该字段（为空），不构成取值冲突")
        if run_mode == "llm":
            if llm_checks:
                for check in llm_checks:
                    if check["verified"]:
                        add("llm_quote_verified", "ok", f"LLM 引用已核验存在：“{check['quote']}”（同模型证据，不算独立来源）")
                    else:
                        add("llm_quote_unverified", "warn", f"LLM 引用未在识别结果中找到：“{check['quote']}”")
            else:
                add("llm_no_evidence", "info", "LLM 未给出该字段的来源引用，已由程序自动接地核验")
            if llm_uncertain:
                add("llm_uncertain", "warn", "LLM 自报该字段不确定（弱信号，不单独决定状态）")
        if rule_passes:
            for res in rule_passes:
                if res.get("kind") == "field":
                    add("rule_pass", "ok", f"规则通过：{res.get('message')}")
        if rule_fails:
            for res in rule_fails:
                add("rule_fail", "error", f"规则失败：{res.get('message')}")

        human = human_fields.get(path)
        display_value = value
        status = "yellow"
        basis = "single_source"

        if isinstance(human, dict) and human.get("action") in ("confirmed", "modified", "flagged"):
            action = human["action"]
            if action == "confirmed" and allow_human_green:
                status, basis = "green", "human_confirmed"
                add("human_confirmed", "ok", f"制单员 {human.get('reviewer') or '（未署名）'} 已确认")
            elif action == "modified" and allow_human_green:
                status, basis = "green", "human_modified"
                display_value = human.get("value")
                add("human_modified", "ok", f"制单员 {human.get('reviewer') or '（未署名）'} 修改为：{_short(display_value, 80)}（原值：{_short(value, 60)}）")
            elif action == "flagged":
                status, basis = "red", "human_flagged"
                add("human_flagged", "error", f"制单员 {human.get('reviewer') or '（未署名）'} 标记存疑/需复核")
            if isinstance(human, dict) and human.get("note"):
                add("human_note", "info", f"复核备注：{human['note']}")
        else:
            if is_missing:
                status, basis = "red", "missing"
                add("missing", "error", "字段缺失或为空")
            elif cross_extraction.get("agree") is False:
                status, basis = "red", "conflict"
            elif rule_fails:
                status, basis = "red", "rule_failed"
            else:
                grounding_ok = True
                if grounding is not None and grounding.get("applicable"):
                    grounding_ok = bool(grounding.get("grounded")) and not grounding.get("weak")
                elif grounding is not None and not grounding.get("applicable"):
                    grounding_ok = False  # 布尔/特殊类型无法接地，自动只能标黄
                if require_grounding and not grounding_ok:
                    status, basis = "yellow", ("ungrounded" if grounding is not None and grounding.get("applicable") else "not_groundable")
                elif llm_quote_unverified:
                    status, basis = "yellow", "llm_quote_unverified"
                elif uncertain_blocks and llm_uncertain:
                    status, basis = "yellow", "llm_uncertain"
                elif len(corroborations) >= min_independent and (grounding_ok or not require_grounding):
                    status, basis = "green", "corroborated"
                    add("corroborated", "ok", f"主结果已接地，且有 {len(corroborations)} 个独立来源印证（{', '.join(_source_label(c) for c in corroborations)}），规则无失败")
                else:
                    status, basis = "yellow", "single_source"
                    add("needs_review", "warn", "只有单一来源，缺少独立来源印证；不得标绿，需人工复核")
            if status == "green" and basis == "corroborated" and not rule_passes and not rule_fails:
                add("no_rule", "info", "当前规则档案未对该字段配置格式/勾稽规则（不影响已满足的接地+交叉印证）")
            if rule_fails:
                add("rule_fail_summary", "error", f"{len(rule_fails)} 条规则校验失败")

        # 定位列表
        locations: list[dict[str, Any]] = []
        if grounding is not None:
            locations = _dedupe_locations(grounding.get("matches") or [])
        for check in llm_checks:
            for match in check.get("matches") or []:
                if match not in locations:
                    locations.append(match)
        locations = locations[:8]

        assessments.append(
            {
                "path": path,
                "label": label,
                "canonical": canonical,
                "value": value,
                "display_value": display_value,
                "value_type": _value_type(value),
                "missing": is_missing,
                "status": status,
                "status_label": STATUS_LABELS[status],
                "status_icon": STATUS_ICONS[status],
                "basis": basis,
                "reasons": reasons,
                "locations": locations,
                "human": human if isinstance(human, dict) else None,
                "evidence": {
                    "grounding": grounding,
                    "reference_grounding": {
                        "available": ref_ground is not None,
                        "tier": ref_tier,
                        "independent": ref_independent,
                        "grounded": bool(ref_ground and ref_ground.get("grounded") and not ref_ground.get("weak")),
                        "matches": [_loc_from_match(m) for m in (ref_ground or {}).get("matches", [])[:5]] if ref_ground else [],
                    },
                    "text_layer": {
                        "available": text_layer_available,
                        "independent": text_layer_independent,
                        "found": bool(grounding and grounding.get("text_layer_found")),
                    },
                    "llm_evidence": llm_checks,
                    "llm_uncertain": llm_uncertain,
                    "rule_derived": rule_derived,
                    "cross_extraction": cross_extraction,
                    "rules": deduped_rules,
                    "corroborations": corroborations,
                    "model_signal": {
                        "available": False,
                        "confidence_level": (corpus.capabilities or {}).get("confidence", "none"),
                        "note": (
                            "该后端仅提供布局级弱置信度（confidence=layout_only）：按弱信号记录，不作为校准置信度，不参与绿/黄/红判定。"
                            if (corpus.capabilities or {}).get("confidence") == "layout_only"
                            else "当前解析结果未提供字段级模型置信度/logprob；LLM 自报不确定仅作弱信号记录，不参与绿/黄/红判定。"
                        ),
                    },
                },
            }
        )
    return assessments


def _source_label(source: str) -> str:
    """独立来源代码转中文说明。"""
    return {
        "reference_task": "另一档位任务交叉印证",
        "pdf_text_layer": "PDF 文本层",
        "rule_derived": "规则勾稽",
        "cross_extraction": "结构化交叉抽取",
    }.get(source, source)


def _value_type(value: Any) -> str:
    """字段值类型名。"""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    if isinstance(value, dict):
        return "object"
    return type(value).__name__


# ---------------------------------------------------------------------------
# 汇总与总入口
# ---------------------------------------------------------------------------


def summarize_fields(fields: list[dict[str, Any]]) -> dict[str, int]:
    """统计字段状态数量。"""
    summary = {"green": 0, "yellow": 0, "red": 0, "total": len(fields)}
    for field in fields:
        if field["status"] in summary:
            summary[field["status"]] += 1
    return summary


def summarize_cells(cells: list[dict[str, Any]]) -> dict[str, int]:
    """统计单元格状态数量。"""
    summary = {"green": 0, "yellow": 0, "red": 0, "neutral": 0, "total": len(cells)}
    for cell in cells:
        if cell["status"] in summary:
            summary[cell["status"]] += 1
    return summary


def _flatten_to_map(data: Any) -> dict[str, Any]:
    """把结构化数据展开为 路径 → 值 映射（供交叉抽取比较）。"""
    return {path: value for path, value in flatten_json_paths(data)}


def run_review(
    *,
    primary_dir: Path,
    primary_meta: dict[str, Any],
    primary_corpus: Corpus,
    ref_dir: Path | None,
    ref_meta: dict[str, Any] | None,
    ref_corpus: Corpus | None,
    structured: Any | None,
    structured_meta: dict[str, Any] | None,
    schema: dict[str, Any] | None,
    rules_override: dict[str, Any] | None,
    profile_requested: str | None,
    human_state: dict[str, Any],
    include_ref_structured: bool = True,
) -> dict[str, Any]:
    """执行完整复核：字段分级 + 单元格分级 + 跨来源对比 + 方案/步骤。"""
    import time

    t0 = time.perf_counter()
    steps: list[dict[str, Any]] = []
    warnings: list[str] = []

    config = load_rules_config(rules_override)
    thresholds = config["thresholds"]
    doc_text = (primary_corpus.markdown or "") + " " + " ".join(c.get("text", "") for c in primary_corpus.cells_payload.get("cells") or [])
    profile = select_profile(config, doc_text, profile_requested)
    steps.append({"step": "选择规则档案", "ms": int((time.perf_counter() - t0) * 1000), "detail": f"档案={profile}（{((config.get('profiles') or {}).get(profile) or {}).get('label', profile)}）"})

    ref_independent = ref_corpus is not None and _ref_independent(primary_corpus, ref_corpus)
    text_layer_independent = primary_corpus.pdf_text_layer_independent

    # 参考任务的结构化结果（用于交叉抽取）
    ref_structured_map: dict[str, Any] | None = None
    ref_structured_meta: dict[str, Any] | None = None
    if include_ref_structured and ref_dir is not None:
        ref_data = read_json_file(ref_dir / "structured.json", None)
        if ref_data is not None:
            ref_structured_map = _flatten_to_map(ref_data)
            ref_structured_meta = {"source": "参考任务 structured.json"}
            steps.append({"step": "读取参考任务结构化结果", "ms": 0, "detail": f"{len(ref_structured_map)} 个字段路径"})

    # 字段复核
    t1 = time.perf_counter()
    fields: list[dict[str, Any]] = []
    rule_eval: dict[str, Any] = {"profile": profile, "profile_label": profile, "results": [], "field_results": {}, "relation_results": [], "canonical": {}}
    if structured is not None:
        rule_eval = evaluate_rules(structured, config, profile)
        fields = assess_fields(
            structured,
            corpus=primary_corpus,
            ref_corpus=ref_corpus,
            rule_eval=rule_eval,
            config=config,
            rules_profile=profile,
            human_fields=human_state.get("fields") or {},
            schema=schema,
            run=structured_meta,
            thresholds=thresholds,
            ref_structured_map=ref_structured_map,
            ref_structured_meta=ref_structured_meta,
        )
    else:
        warnings.append("当前任务还没有结构化 JSON（请先在“提示词结构化”页生成或保存），字段复核为空。")
    steps.append({"step": "字段复核（接地+交叉印证+规则+人工）", "ms": int((time.perf_counter() - t1) * 1000), "detail": f"{len(fields)} 个叶子字段，规则结果 {len(rule_eval.get('results') or [])} 条"})

    # 单元格复核（主任务 + 参考任务各自有单元格时都评）
    t2 = time.perf_counter()
    primary_cells = assess_cells(
        owner=primary_corpus,
        other=ref_corpus,
        role="primary",
        human_cells=human_state.get("cells") or {},
        thresholds=thresholds,
    )
    reference_cells: list[dict[str, Any]] = []
    if ref_corpus is not None and ref_corpus.cells_payload.get("cells"):
        reference_cells = assess_cells(
            owner=ref_corpus,
            other=primary_corpus,
            role="reference",
            human_cells=human_state.get("cells") or {},
            thresholds=thresholds,
        )
    steps.append({"step": "单元格复核", "ms": int((time.perf_counter() - t2) * 1000), "detail": f"主任务 {len(primary_cells)} 格，参考任务 {len(reference_cells)} 格"})

    # 非表格内容块复核（主任务 + 参考任务各自有内容块时都评）
    t2b = time.perf_counter()
    primary_blocks = assess_blocks(
        owner=primary_corpus,
        other=ref_corpus,
        role="primary",
        human_blocks=human_state.get("blocks") or {},
        thresholds=thresholds,
    )
    reference_blocks: list[dict[str, Any]] = []
    if ref_corpus is not None and (ref_corpus.blocks_payload.get("blocks") or []):
        reference_blocks = assess_blocks(
            owner=ref_corpus,
            other=primary_corpus,
            role="reference",
            human_blocks=human_state.get("blocks") or {},
            thresholds=thresholds,
        )
    steps.append({"step": "非表格内容块复核", "ms": int((time.perf_counter() - t2b) * 1000), "detail": f"主任务 {len(primary_blocks)} 块，参考任务 {len(reference_blocks)} 块"})

    # 跨来源对比
    t3 = time.perf_counter()
    diff: dict[str, Any] | None = None
    if ref_corpus is not None:
        diff = compare_corpora(primary_corpus, ref_corpus, thresholds)
        steps.append({"step": "跨来源表格/单元格对比", "ms": int((time.perf_counter() - t3) * 1000), "detail": f"配对表格 {diff['summary']['tables_paired']}，对齐 {diff['summary']['grids_aligned']}，网格不一致 {diff['summary']['grids_mismatched']}，一致 {diff['summary']['agree']}，冲突 {diff['summary']['conflict']}"})
    else:
        warnings.append("未选择参考任务：只有单一来源，无法交叉印证，自动判定最多只能到“待复核”（黄色）。")

    # 执行方案（复核）
    block_count = len(primary_blocks)
    compare_level: str | None = None
    if ref_corpus is not None:
        has_p_cells = bool(primary_corpus.cells_payload.get("cells"))
        has_r_cells = bool(ref_corpus.cells_payload.get("cells"))
        compare_level = "cell_and_block" if (has_p_cells and has_r_cells) else "block_only"
    sources: list[str] = [f"主任务识别结果（后端 {primary_corpus.backend}/{primary_corpus.tier}；表格单元格/表格 HTML/非表格内容块 {block_count} 块/Markdown）"]
    if ref_corpus is not None:
        sources.append(f"参考任务（{ref_corpus.backend}/{ref_corpus.tier}/{ref_corpus.parse_mode or '未知'}）{'，独立模型/后端' if ref_independent else '，同后端同档位复跑（非独立）'}")
    if primary_corpus.text_layer_pages:
        sources.append(f"PDF 文本层（{'独立于 OCR 结果' if text_layer_independent else '文本型解析自身来源，非独立'}）")
    if ref_structured_map is not None:
        sources.append("参考任务结构化结果（交叉抽取）")
    if structured_meta and structured_meta.get("mode") == "llm":
        sources.append(f"LLM 来源引用（模型 {structured_meta.get('model') or '未知'}；仅作核验与弱信号）")
    sources.append(f"规则集：{((config.get('profiles') or {}).get(profile) or {}).get('label', profile)}（{len((config.get('profiles') or {}).get(profile, {}).get('fields') or {})} 个字段规则，{len((config.get('profiles') or {}).get(profile, {}).get('relations') or [])} 条勾稽关系）")
    if human_state.get("fields") or human_state.get("cells") or human_state.get("blocks"):
        sources.append("人工复核记录（review.json）")
    if structured_meta and structured_meta.get("mode") == "offline":
        sources.append("离线模板映射（无 LLM；字段值来自确定性规则并自带单元格/内容块 provenance）")

    plan = {
        "kind": "review",
        "generated_at": _now(),
        "primary": {"task_id": primary_meta.get("id"), "filename": primary_meta.get("filename"), "backend": primary_corpus.backend, "tier": primary_corpus.tier, "parse_mode": primary_corpus.parse_mode},
        "reference": (
            {"task_id": ref_meta.get("id"), "filename": ref_meta.get("filename"), "backend": ref_corpus.backend, "tier": ref_corpus.tier, "parse_mode": ref_corpus.parse_mode, "independent": ref_independent}
            if ref_meta and ref_corpus
            else None
        ),
        "compare_level": compare_level,
        "sources": sources,
        "rules_profile": profile,
        "rules_profile_label": str(((config.get("profiles") or {}).get(profile) or {}).get("label", profile)),
        "thresholds": thresholds,
        "structured": structured_meta or None,
        "logic": [
            {
                "title": "可信度分级与判定规则",
                "items": [
                    "绿色（确定 ✓）= 主结果接地成功，且至少 1 个独立来源印证（另一档位/另一后端任务、PDF 文本层、结构化交叉抽取、勾稽规则），同时无规则失败/冲突；或制单员确认/修改。",
                    "黄色（待复核 !）= 只有单一来源、接地失败、LLM 引用未核验，或证据不足以判绿；需要人工确认。",
                    "红色（冲突/无效 ✕）= 字段缺失、规则校验失败、与其他来源冲突，或制单员标记存疑。",
                    "模型自报置信度/不确定只作弱证据记录，不单独决定绿色；confidence=layout_only 的后端只提供布局级弱置信度，不作为校准置信度。",
                    "跨后端参考：同一源文件（SHA-256 相同）的不同后端任务可互为参考；两侧都有单元格级坐标时才做单元格级对比，否则只做块级对比并在方案中说明。",
                ],
            }
        ],
    }
    if ref_corpus is None:
        plan["deviations"] = ["未选择参考任务，交叉印证仅能依赖 PDF 文本层/规则勾稽/人工确认"]
    else:
        plan["deviations"] = []
        if diff and diff["summary"]["grids_mismatched"]:
            plan["deviations"].append(f"{diff['summary']['grids_mismatched']} 张表的网格行列不一致，已改为文本包含对比而不逐格对齐")
        if compare_level == "block_only":
            plan["deviations"].append("主任务或参考任务不提供单元格级坐标（cell_bbox=false / 无 table_cells）：仅做块级对比（非表格内容块 + 表格 HTML 栅格文本），未做单元格级逐格对比。")
    if not ref_independent and ref_corpus is not None:
        plan["deviations"].append("参考任务与主任务后端/档位/模式相同，不构成独立来源")

    summary = {
        "fields": summarize_fields(fields),
        "cells": summarize_cells(primary_cells),
        "reference_cells": summarize_cells(reference_cells),
        "blocks": summarize_statuses(primary_blocks),
        "reference_blocks": summarize_statuses(reference_blocks),
    }
    return {
        "task_id": primary_meta.get("id"),
        "reference_task_id": ref_meta.get("id") if ref_meta else None,
        "generated_at": _now(),
        "profile": profile,
        "profile_label": plan["rules_profile_label"],
        "thresholds": thresholds,
        "structured": {"present": structured is not None, "meta": structured_meta or None},
        "summary": summary,
        "fields": fields,
        "cells": primary_cells,
        "reference_cells": reference_cells,
        "blocks": primary_blocks,
        "reference_blocks": reference_blocks,
        "diff": diff,
        "compare_level": compare_level,
        "rules": {
            "profile": profile,
            "profile_label": rule_eval.get("profile_label"),
            "results": rule_eval.get("results") or [],
            "relation_results": rule_eval.get("relation_results") or [],
        },
        "human": human_state,
        "plan": plan,
        "steps": steps,
        "warnings": warnings,
    }

# ---------------------------------------------------------------------------
# 非表格内容块复核与跨来源对齐
# ---------------------------------------------------------------------------


def summarize_statuses(items: list[dict[str, Any]]) -> dict[str, int]:
    """统计任意带 status 的复核条目（用于非表格内容块）。"""
    summary = {"green": 0, "yellow": 0, "red": 0, "neutral": 0, "total": len(items)}
    for item in items:
        if item.get("status") in summary:
            summary[item["status"]] += 1
    return summary


def _block_brief(block: dict[str, Any]) -> dict[str, Any]:
    """对比/证据展示用的内容块摘要。"""
    return {
        "block_id": block.get("block_id"),
        "page_idx": block.get("page_idx"),
        "type": block.get("type"),
        "sub_type": block.get("sub_type"),
        "type_label": block_type_label(block.get("type"), block.get("sub_type")),
        "index": block.get("index"),
        "text": _short(block.get("text", ""), 160),
        "bbox": block.get("source_bbox") or block.get("bbox"),
        "source_bbox": block.get("source_bbox") or block.get("bbox"),
        "layout_bbox": block.get("bbox"),
        "polygon": block.get("polygon"),
        "has_bbox": bool(block.get("bbox")),
    }


def _block_position_score(a: dict[str, Any], b: dict[str, Any]) -> tuple[float, float]:
    """两个内容块的位置重叠得分（IoU 与包含度取大）与 IoU（优先原页坐标 source_bbox）。"""
    a_bbox, b_bbox = _geom_bbox(a), _geom_bbox(b)
    if not a_bbox or not b_bbox:
        return 0.0, 0.0
    iou = bbox_iou(a_bbox, b_bbox)
    contain = max(bbox_contains(a_bbox, b_bbox), bbox_contains(b_bbox, a_bbox))
    return max(iou, 0.7 * contain), iou


def match_block_to_other(block: dict[str, Any], owner: Corpus, other: Corpus, thresholds: dict[str, Any]) -> dict[str, Any]:
    """把非表格内容块与另一份解析结果对齐（同页位置 IoU + 文本相似度，位置不重合时文本兜底）。"""
    match_min = float(thresholds.get("block_match_iou", 0.35))
    agree_sim = float(thresholds.get("cell_agree_similarity", 0.8))
    page_idx = int(block.get("page_idx", 0) or 0)
    text = str(block.get("text") or "")
    loose = normalize_loose(text)
    result: dict[str, Any] = {
        "available": True,
        "match_type": "none",  # block | text | none
        "verdict": "no_counterpart",  # agree | conflict | ref_empty | ref_has_text | ref_not_found | no_counterpart
        "similarity": None,
        "iou": None,
        "ref_text": "",
        "ref_block": None,
        "reason": "",
        "independent": _ref_independent(owner, other),
    }
    ref_blocks = [b for b in (other.blocks_payload.get("blocks") or []) if int(b.get("page_idx", 0) or 0) == page_idx]
    best: dict[str, Any] | None = None
    best_score = 0.0
    best_iou = 0.0
    if _geom_bbox(block):
        for rb in ref_blocks:
            score, iou = _block_position_score(block, rb)
            if rb.get("type") == block.get("type"):
                score += 0.03
            if score > best_score:
                best, best_score, best_iou = rb, score, iou
    if best is not None and best_score >= match_min:
        ref_text = str(best.get("text") or "")
        ref_loose = normalize_loose(ref_text)
        has_text = bool(text.strip())
        ref_has = bool(ref_text.strip())
        sim = 1.0 if loose and loose == ref_loose else text_similarity(text, ref_text)
        result.update({"match_type": "block", "iou": round(best_iou, 3), "similarity": round(sim, 3), "ref_text": ref_text, "ref_block": _block_brief(best)})
        if not has_text and not ref_has:
            result.update({"verdict": "agree", "reason": "与参考内容块位置对齐，两侧均无文本"})
        elif not has_text:
            result.update({"verdict": "ref_has_text", "reason": "本内容块为空，但参考任务同位置有文本"})
        elif not ref_has:
            result.update({"verdict": "ref_empty", "reason": "参考任务同位置内容块为空"})
        elif sim >= agree_sim:
            result.update({"verdict": "agree", "reason": f"与参考内容块文本一致（相似度 {sim:.2f}，位置 IoU {best_iou:.2f}）"})
        else:
            result.update({"verdict": "conflict", "reason": f"与参考内容块文本不一致（相似度 {sim:.2f}，位置 IoU {best_iou:.2f}）"})
        return result
    # 位置未对齐：文本兜底（同页内容中查找相同文本）
    if loose and len(loose) >= 4:
        matches = [
            m
            for m in other.find_string(text)
            if (m.get("page_idx") == page_idx and m.get("origin") in ("block", "cell", "table_html")) or m.get("origin") == "markdown"
        ]
        if matches:
            match = matches[0]
            result.update({
                "match_type": "text",
                "verdict": "agree",
                "similarity": 1.0,
                "ref_text": text,
                "ref_block": _loc_from_match(match),
                "reason": f"参考任务{('（' + str(match.get('origin_label')) + '）') if match.get('origin_label') else ''}中找到相同文本（位置不重合）",
            })
            return result
        result.update({"verdict": "ref_not_found", "reason": "参考任务中未找到同位置或相同文本的内容块"})
        return result
    if not text.strip():
        result.update({"verdict": "ref_empty", "reason": "空内容块，参考任务无可比文本"})
    else:
        result.update({"verdict": "ref_not_found", "reason": "参考任务中未找到同位置或相同文本的内容块"})
    return result


def _block_model_signal(block: dict[str, Any], owner: Corpus) -> dict[str, Any]:
    """内容块模型信号说明：confidence=layout_only 或块级置信度只作弱信号，不参与判定。"""
    caps = owner.capabilities if isinstance(owner.capabilities, dict) else {}
    level = caps.get("confidence") or "none"
    block_conf = block.get("confidence")
    if isinstance(block_conf, (int, float)) and not isinstance(block_conf, bool):
        note = "块级置信度（弱信号，未校准"
        note += "；该后端仅提供布局级弱置信度" if level == "layout_only" else ""
        note += "），不作为校准置信度，不参与绿/黄/红判定。"
        return {"available": True, "confidence": float(block_conf), "confidence_level": level, "note": note}
    if level == "layout_only":
        return {
            "available": True,
            "confidence": None,
            "confidence_level": "layout_only",
            "note": "该后端仅提供布局级弱置信度（confidence=layout_only）：按弱信号展示，不作为校准置信度，不参与绿/黄/红判定；本内容块未携带数值。",
        }
    if level == "full":
        return {
            "available": True,
            "confidence": None,
            "confidence_level": "full",
            "note": "该后端声明提供置信度，但本内容块未携带数值；仍只作弱证据，不参与绿/黄/红判定。",
        }
    return {
        "available": False,
        "confidence": None,
        "confidence_level": level,
        "note": "内容块未提供字段级模型置信度；LLM 引用核验作为独立证据在字段级展示。",
    }


def assess_blocks(
    *,
    owner: Corpus,
    other: Corpus | None,
    role: str,
    human_blocks: dict[str, Any],
    thresholds: dict[str, Any],
) -> list[dict[str, Any]]:
    """对某一任务的非表格内容块逐块评估（状态：绿/黄/红/灰，与单元格同一套三色口径）。"""
    assessments: list[dict[str, Any]] = []
    blocks = owner.blocks_payload.get("blocks") or []
    owner_task = owner.task_id
    for block in blocks:
        block_id = str(block.get("block_id") or "")
        human_key = f"{owner_task}:{block_id}"
        human = human_blocks.get(human_key)
        text = str(block.get("text") or "")
        btype = str(block.get("type") or "unknown")
        sub_type = block.get("sub_type")
        is_empty = not text.strip()
        is_image = btype in ("image", "chart", "seal") or sub_type == "seal"
        has_bbox = bool(block.get("bbox"))
        ref = match_block_to_other(block, owner, other, thresholds) if other is not None else None
        text_layer_agree: bool | None = None
        if owner.pdf_text_layer_independent and len(normalize_loose(text)) >= 2:
            layer = owner.text_layer_pages.get(int(block.get("page_idx", 0) or 0), "")
            text_layer_agree = normalize_loose(text) in normalize_loose(layer) if layer else None

        reasons: list[dict[str, str]] = []
        status = "yellow"
        basis = "single_source"
        display_text = text

        def add(code: str, level: str, message: str) -> None:
            reasons.append({"code": code, "level": level, "text": message})

        corroborations: list[str] = []
        if ref is not None:
            verdict = ref["verdict"]
            if verdict == "agree":
                if ref["independent"]:
                    corroborations.append("reference")
                    add("ref_agree", "ok", f"参考任务（{other.tier if other else ''}）{ref['reason']}，构成独立印证")
                else:
                    add("ref_same_source", "warn", f"参考任务{ref['reason']}，但同档位/同解析模式复跑不算独立来源")
            elif verdict == "conflict":
                add("ref_conflict", "error", ref["reason"])
            elif verdict == "ref_has_text":
                add("ref_has_text", "warn", ref["reason"])
            elif verdict == "ref_empty":
                add("ref_empty", "warn", ref["reason"])
            elif verdict == "ref_not_found":
                add("ref_not_found", "warn", ref["reason"])
        if text_layer_agree:
            corroborations.append("pdf_text_layer")
            add("text_layer_agree", "ok", "PDF 文本层中也能找到该内容块文本，构成独立印证")
        elif text_layer_agree is False:
            add("text_layer_diff", "warn", "PDF 文本层中未找到该内容块文本")

        if is_empty and is_image:
            status, basis = "neutral", "image"
            add("image_block", "info", f"图像块（{sub_type or btype}），无文本可复核")
        elif is_empty:
            if ref is not None and ref["verdict"] == "ref_has_text":
                status, basis = "yellow", "ref_has_text"
            else:
                status, basis = "neutral", "empty"
                add("empty", "info", "空内容块，无需复核")
        elif not has_bbox:
            if corroborations:
                status, basis = "green", "corroborated"
                add("corroborated", "ok", "文本兜底找到独立来源一致证据，判为确定")
            else:
                status, basis = "yellow", "no_bbox"
                add("no_bbox", "warn", "内容块缺少 bbox，无法在页图定位/按位置对齐，需人工复核")
            if ref is not None and ref["verdict"] == "conflict":
                status, basis = "red", "cross_conflict"
        elif ref is not None and ref["verdict"] == "conflict":
            status, basis = "red", "cross_conflict"
        elif corroborations:
            status, basis = "green", "corroborated"
            add("corroborated", "ok", "存在独立来源一致证据，判为确定")
        else:
            status, basis = "yellow", "single_source"
            add("needs_review", "warn", "仅单一来源（或参考任务未找到同位置/相同文本），需人工复核后才能确定")

        if isinstance(human, dict) and human.get("action") in ("confirmed", "modified", "flagged"):
            action = human["action"]
            if action == "confirmed":
                status, basis = "green", "human_confirmed"
                add("human_confirmed", "ok", f"制单员 {human.get('reviewer') or '（未署名）'} 已确认")
            elif action == "modified":
                status, basis = "green", "human_modified"
                display_text = str(human.get("value", ""))
                add("human_modified", "ok", f"制单员 {human.get('reviewer') or '（未署名）'} 修改为：{_short(display_text, 80)}")
            elif action == "flagged":
                status, basis = "red", "human_flagged"
                add("human_flagged", "error", f"制单员 {human.get('reviewer') or '（未署名）'} 标记存疑/需复核")
            if human.get("note"):
                add("human_note", "info", f"复核备注：{human['note']}")
        if basis == "corroborated" and is_empty:
            status, basis = "neutral", "empty"

        assessments.append(
            {
                "role": role,
                "task_id": owner_task,
                "block_id": block_id,
                "human_key": human_key,
                "page_idx": block.get("page_idx"),
                "type": btype,
                "sub_type": sub_type,
                "type_label": block_type_label(btype, sub_type),
                "index": block.get("index"),
                "parent_table_index": block.get("parent_table_index"),
                "bbox": block.get("bbox"),
                "source_bbox": block.get("source_bbox") or block.get("bbox"),
                "polygon": block.get("polygon"),
                "text": text,
                "display_text": display_text,
                "empty": is_empty,
                "is_image": is_image,
                "has_bbox": has_bbox,
                "image_path": block.get("image_path") or "",
                "status": status,
                "status_label": STATUS_LABELS[status],
                "status_icon": STATUS_ICONS[status],
                "basis": basis,
                "tier": owner.tier,
                "reasons": reasons,
                "evidence": {
                    "reference": ref,
                    "text_layer": {
                        "available": bool(owner.text_layer_pages),
                        "independent": owner.pdf_text_layer_independent,
                        "agree": text_layer_agree,
                    },
                    "model_signal": _block_model_signal(block, owner),
                },
                "human": human if isinstance(human, dict) else None,
            }
        )
    return assessments


def compare_blocks(primary: Corpus, ref: Corpus, thresholds: dict[str, Any]) -> dict[str, Any]:
    """跨来源非表格内容块对齐：同页位置重叠配对 + 文本相似度比较，列出不一致/仅单侧明细。"""
    match_min = float(thresholds.get("block_match_iou", 0.35))
    agree_sim = float(thresholds.get("cell_agree_similarity", 0.8))
    p_blocks = [b for b in (primary.blocks_payload.get("blocks") or []) if _geom_bbox(b)]
    r_blocks = [b for b in (ref.blocks_payload.get("blocks") or []) if _geom_bbox(b)]
    pages = sorted({int(b.get("page_idx", 0) or 0) for b in p_blocks} | {int(b.get("page_idx", 0) or 0) for b in r_blocks})
    stats = {"compared": 0, "agree": 0, "conflict": 0, "text_mismatch": 0, "only_primary": 0, "only_reference": 0, "both_empty": 0, "paired": 0}
    all_items: list[dict[str, Any]] = []
    page_reports: list[dict[str, Any]] = []
    for page_idx in pages:
        pb = [b for b in p_blocks if int(b.get("page_idx", 0) or 0) == page_idx]
        rb = [b for b in r_blocks if int(b.get("page_idx", 0) or 0) == page_idx]
        used: set[int] = set()
        page_stats = {"compared": 0, "agree": 0, "conflict": 0, "text_mismatch": 0, "only_primary": 0, "only_reference": 0, "both_empty": 0, "paired": 0}
        page_items: list[dict[str, Any]] = []

        for p_blk in pb:
            best_index = None
            best_score = 0.0
            best_iou = 0.0
            for index, r_blk in enumerate(rb):
                if index in used:
                    continue
                score, iou = _block_position_score(p_blk, r_blk)
                if r_blk.get("type") == p_blk.get("type"):
                    score += 0.03
                if score > best_score:
                    best_index, best_score, best_iou = index, score, iou
            p_text = str(p_blk.get("text") or "")
            p_loose = normalize_loose(p_text)
            p_has = bool(p_text.strip())
            if best_index is None or best_score < match_min:
                if p_has:
                    page_stats["only_primary"] += 1
                    page_items.append({
                        "status": "only_primary", "page_idx": page_idx, "iou": None, "similarity": None,
                        "primary": _block_brief(p_blk), "reference": None,
                        "reason": "参考任务同位置未找到对应内容块",
                    })
                continue
            r_blk = rb[best_index]
            used.add(best_index)
            page_stats["paired"] += 1
            r_text = str(r_blk.get("text") or "")
            r_loose = normalize_loose(r_text)
            r_has = bool(r_text.strip())
            if not p_has and not r_has:
                page_stats["compared"] += 1
                page_stats["agree"] += 1
                page_stats["both_empty"] += 1
                continue
            page_stats["compared"] += 1
            sim = 1.0 if p_loose and p_loose == r_loose else text_similarity(p_text, r_text)
            if not p_has or not r_has:
                page_stats["text_mismatch"] += 1
                page_items.append({
                    "status": "text_missing", "page_idx": page_idx, "iou": round(best_iou, 3), "similarity": round(sim, 3),
                    "primary": _block_brief(p_blk), "reference": _block_brief(r_blk),
                    "reason": "一方有文本、另一方为空（可能漏识别或块类型不同）",
                })
            elif sim >= agree_sim:
                page_stats["agree"] += 1
            else:
                page_stats["conflict"] += 1
                page_items.append({
                    "status": "conflict", "page_idx": page_idx, "iou": round(best_iou, 3), "similarity": round(sim, 3),
                    "primary": _block_brief(p_blk), "reference": _block_brief(r_blk),
                    "reason": f"内容块文本不一致（相似度 {sim:.2f}，位置 IoU {best_iou:.2f}）",
                })
        for index, r_blk in enumerate(rb):
            if index in used:
                continue
            if str(r_blk.get("text") or "").strip():
                page_stats["only_reference"] += 1
                page_items.append({
                    "status": "only_reference", "page_idx": page_idx, "iou": None, "similarity": None,
                    "primary": None, "reference": _block_brief(r_blk),
                    "reason": "主任务同位置未找到对应内容块",
                })
        for key in stats:
            stats[key] += page_stats[key]
        all_items.extend(page_items)
        page_reports.append({"page_idx": page_idx, "stats": page_stats, "items": page_items[:60]})
    return {
        "stats": stats,
        "pages": page_reports,
        "items": all_items[:120],
        "note": "非表格内容块按同页位置重叠（IoU/包含度，阈值 thresholds.block_match_iou）配对，再比较文本相似度（≥ cell_agree_similarity 判一致）；仅单侧/文本不一致的列在明细中。",
    }


def build_structured_final_document(
    *,
    task_id: str,
    task_dir: Path,
    task_meta: dict[str, Any],
    data: Any,
    human_state: dict[str, Any],
) -> dict[str, Any]:
    """构造 structured_final.json：最终确认版 data + 每个字段的来源（block_id/bbox/cell_id/quote）+ 人工记录。"""
    from .corpus import build_corpus
    from .validator import flatten_json_paths

    merged, applied, warnings = apply_human_to_data(data, human_state.get("fields") or {})
    corpus = None
    try:
        corpus = build_corpus(task_dir, task_meta)
    except Exception:  # noqa: BLE001 - 来源导出失败不应阻断最终版导出
        corpus = None
    sources: dict[str, list[dict[str, Any]]] = {}
    for path, value in flatten_json_paths(merged):
        if isinstance(value, (list, dict)):
            continue
        if value is None or (isinstance(value, str) and not value.strip()):
            continue
        human = (human_state.get("fields") or {}).get(path)
        if isinstance(human, dict) and human.get("action") == "modified":
            sources[path] = [{
                "origin": "human",
                "origin_label": "人工修改",
                "block_id": None,
                "block_type": None,
                "cell_id": None,
                "page_idx": None,
                "bbox": None,
                "source_bbox": None,
                "layout_bbox": None,
                "quote": None,
                "match": "human_modified",
                "reviewer": human.get("reviewer") or "",
                "value": value,
                "original_value": human.get("original_value"),
            }]
            continue
        if corpus is None:
            continue
        ground = corpus.ground_value(value)
        entries: list[dict[str, Any]] = []
        for match in (ground.get("matches") or [])[:5]:
            entries.append({
                "origin": match.get("origin"),
                "origin_label": match.get("origin_label"),
                "block_id": match.get("block_id"),
                "block_type": match.get("block_type"),
                "sub_type": match.get("sub_type"),
                "cell_id": match.get("cell_id"),
                "table_index": match.get("table_index"),
                "row": match.get("row"),
                "col": match.get("col"),
                "page_idx": match.get("page_idx"),
                "bbox": match.get("bbox"),
                "source_bbox": match.get("source_bbox", match.get("bbox")),
                "layout_bbox": match.get("layout_bbox"),
                "quote": match.get("quote"),
                "match": match.get("match"),
            })
        if entries:
            sources[path] = entries
    return {
        "schema": "workbench.structured_final",
        "version": 1,
        "task_id": task_id,
        "generated_at": _now(),
        "note": "data 为最终确认版数据（已合并人工修改）；sources 为每个叶子字段的来源证据（非表格块 block_id / 单元格 cell_id / 表格 HTML / 文本层 / Markdown 及其 bbox）；human 为人工复核记录摘要。",
        "data": merged,
        "sources": sources,
        "human": {
            "reviewer": human_state.get("reviewer") or "",
            "updated_at": human_state.get("updated_at") or "",
            "fields": human_state.get("fields") or {},
            "cells": human_state.get("cells") or {},
            "blocks": human_state.get("blocks") or {},
            "applied_paths": applied,
            "warnings": warnings,
        },
    }

