"""离线兜底：不依赖 LLM 的确定性模板映射。

模板是一个 JSON 结构，字符串值可写占位表达式：
  {{regex:模式}}                     在识别结果中正则搜索，默认取第 1 组（无分组取整体）
  {{regex:模式|group:2|flags:i}}     指定分组与正则旗标
  {{label:标签1;;标签2|value:模式}}  按标签找值：同单元格标签后文本，或标签右侧相邻单元格；
                                     给出 value 时用正则在该候选文本里提取
  {{label:标签}}                     取标签后文本（无 value 时最多取 40 字符）
  {{table_rows|header:0|table:9}}    把某张表转换为“表头 → 值”的对象数组
  {{field:规范字段名}}               展开为内置同义标签表达式（如 invoice_number）
  {{none}}                           显式输出 null
混合文本 "单号：{{regex:...}}" 会做字符串插值。

每个值都记录来源单元格/文本块（provenance），复核阶段仍会独立接地核验。
"""

from __future__ import annotations

import re
from typing import Any

from .corpus import Corpus, Unit
from .rules import canonical_for_key, load_rules_config
from .util import normalize_exact, normalize_loose

# 内置规范字段的默认表达式（标签按常见单据版式，从左到右依次尝试）
DEFAULT_FIELD_TEMPLATES: dict[str, str] = {
    "invoice_number": "{{label:发票号码;;发票号;;Invoice No.;;Invoice No;;Invoice Number;;No.|value:[A-Za-z0-9][A-Za-z0-9\\-]{3,29}}}",
    "invoice_date": "{{label:开票日期;;Invoice Date;;ETD;;Date|value:(?:19|20)\\d{2}[-/.年]\\d{1,2}[-/.月]\\d{1,2}日?|\\d{1,2}/\\d{1,2}/(?:19|20)\\d{2}}}",
    "buyer": "{{label:购买方名称;;购买方;;购方名称;;购方;;买方;;Buyer;;Sold To|max:80}}",
    "seller": "{{label:销售方名称;;销售方;;销方名称;;销方;;卖方;;Seller;;Vendor|max:80}}",
    "amount": "{{label:金额合计;;不含税金额;;金额;;Total Net Amount;;Net Amount;;Amount|value:(?:USD|CNY|RMB|¥|￥|\\$)?\\s*-?[\\d,]+(?:\\.\\d+)?(?!\\s*[A-Za-z])}}",
    "tax": "{{label:合计税额;;税额;;VAT;;Tax|value:(?:USD|CNY|RMB|¥|￥|\\$)?\\s*-?[\\d,]+(?:\\.\\d+)?(?!\\s*[A-Za-z])}}",
    "total": "{{label:价税合计（小写）;;价税合计(小写);;价税合计;;含税金额;;Total Gross Value;;Total value USD;;Total Amount;;Grand Total;;TOTAL AMOUNT;;Total|value:(?:USD|CNY|RMB|¥|￥|\\$)?\\s*-?[\\d,]+(?:\\.\\d+)?(?!\\s*[A-Za-z])}}",
    "total_in_words": "{{label:价税合计（大写）;;价税合计(大写);;大写金额;;大写|value:[零〇壹贰叁肆伍陆柒捌玖拾佰仟万亿圆元角分整正]+}}",
    "line_items": "{{table_rows}}",
    "waybill_number": "{{label:运单号;;运单编号;;提单号;;Waybill No.;;Waybill No;;Bill of Lading No.;;Накладная|value:[A-Za-z0-9А-Яа-яЁё][A-Za-z0-9А-Яа-яЁё\\-/_]{3,29}}}",
    "container_number": "{{label:集装箱号;;箱号;;Container No.;;Container No;;CONTAINER NO.:;|value:[A-Z]{3,4}U?\\s?\\d{6,7}}}",
    "dispatch_station": "{{label:发站;;始发站;;Station of Departure;;Станция отправлений;;Станция отправления;;从|max:60}}",
    "destination_station": "{{label:到站;;终到站;;Station of Destination;;Станция назначения|max:60}}",
    "consignor": "{{label:发货人;;托运人;;Consignor;;Shipper;;Отправитель|max:100}}",
    "consignee": "{{label:收货人;;Consignee;;Получателя;;Получатель|max:100}}",
    "dispatch_date": "{{label:发运日期;;发车日期;;Date|value:(?:19|20)\\d{2}[-/.年]\\d{1,2}[-/.月]\\d{1,2}日?}}",
    "total_amount": "{{label:合计金额;;总金额;;合计;;TOTAL AMOUNT|value:(?:USD|CNY|RMB|¥|￥|\\$)?\\s*-?[\\d,]+(?:\\.\\d+)?(?!\\s*[A-Za-z])}}",
}

_EXPR_FULL = re.compile(r"^\{\{\s*(.*?)\s*\}\}$", re.S)
_EXPR_ANY = re.compile(r"\{\{\s*(.*?)\s*\}\}", re.S)


def _split_expr_parts(inner: str) -> list[str]:
    """按顶层 `|` 切分表达式，忽略正则括号/字符类内的 `|` 与转义字符。"""
    parts: list[str] = []
    buf: list[str] = []
    depth = 0
    in_class = False
    escape = False
    for ch in inner:
        if escape:
            buf.append(ch)
            escape = False
            continue
        if ch == "\\":
            buf.append(ch)
            escape = True
            continue
        if in_class:
            buf.append(ch)
            if ch == "]":
                in_class = False
            continue
        if ch == "[":
            in_class = True
            buf.append(ch)
            continue
        if ch == "(":
            depth += 1
            buf.append(ch)
            continue
        if ch == ")":
            depth = max(0, depth - 1)
            buf.append(ch)
            continue
        if ch == "|" and depth == 0:
            parts.append("".join(buf).strip())
            buf = []
            continue
        buf.append(ch)
    parts.append("".join(buf).strip())
    return parts


def _parse_expr(inner: str) -> tuple[str, str, dict[str, str], set[str]]:
    """解析表达式内部：name, arg, options, flags。"""
    parts = _split_expr_parts(inner)
    head = parts[0]
    if ":" in head:
        name, arg = head.split(":", 1)
    else:
        name, arg = head, ""
    options: dict[str, str] = {}
    flags: set[str] = set()
    for part in parts[1:]:
        if not part:
            continue
        if ":" in part:
            key, value = part.split(":", 1)
            options[key.strip().lower()] = value.strip()
        else:
            flags.add(part.lower())
    return name.strip().lower(), arg.strip(), options, flags


def _compile(pattern: str, flags: set[str]) -> re.Pattern[str] | None:
    """编译正则，非法表达式返回 None。"""
    flag = 0
    if "i" in flags:
        flag |= re.I
    if "m" in flags:
        flag |= re.M
    if "s" in flags:
        flag |= re.S
    try:
        return re.compile(pattern, flag)
    except re.error:
        return None


def _provenance(unit: Any, quote: str, match: str = "template") -> dict[str, Any]:
    """模板表达式命中的来源记录（含内容块 block_id 与坐标）。"""
    return {
        "origin": unit.origin,
        "page_idx": unit.page_idx,
        "table_index": unit.table_index,
        "row": unit.row,
        "col": unit.col,
        "cell_id": unit.cell_id,
        "block_id": unit.block_id,
        "block_type": unit.block_type,
        "bbox": unit.bbox,
        "source_bbox": unit.bbox,
        "layout_bbox": unit.meta.get("layout_bbox") or unit.bbox,
        "quote": (quote or unit.text or "")[:200],
        "match": match,
    }


def _unit_matches_types(unit: Any, want: set[str]) -> bool:
    """判断非表格内容块是否属于指定类型（type 或 sub_type，如 seal）。"""
    btype = str(unit.block_type or unit.meta.get("block_type") or "").lower()
    sub_type = str(unit.meta.get("sub_type") or "").lower()
    return (btype in want) or (bool(sub_type) and sub_type in want)


def _filter_units(units: list[Any], options: dict[str, str] | None) -> list[Any]:
    """按表达式选项过滤检索单元：`source:block|cell|markdown`、`types:text,doc_title,seal`。

    `source:block` 只查非表格内容块；给出 `types` 时只保留对应类型的非表格内容块。
    """
    opts = options or {}
    source = str(opts.get("source") or "").strip().lower()
    types_raw = str(opts.get("types") or "").strip().lower()
    if source:
        if source in ("block", "blocks", "non_table", "nontable"):
            units = [u for u in units if u.origin == "block"]
        elif source in ("block+cell", "both", "block_cell"):
            units = [u for u in units if u.origin in ("block", "cell", "table_html")]
        elif source in ("cell", "cells", "table", "tables"):
            units = [u for u in units if u.origin in ("cell", "table_html")]
        elif source in ("markdown", "md"):
            units = [u for u in units if u.origin == "markdown"]
        elif source in ("text_layer", "textlayer", "layer"):
            units = [u for u in units if u.origin == "pdf_text_layer"]
    if types_raw:
        want = {t.strip() for t in types_raw.split(",") if t.strip()}
        units = [u for u in units if u.origin == "block" and _unit_matches_types(u, want)]
    return units


def _ordered_units(corpus: Corpus, *, include_markdown: bool = True) -> list[Any]:
    """按“单元格 → 表格 HTML → 文本块 → Markdown”的精度顺序返回检索单元。"""
    order = {"cell": 0, "table_html": 1, "block": 2, "pdf_text_layer": 3, "markdown": 4}
    units = [u for u in corpus.units if include_markdown or u.origin != "markdown"]
    return sorted(units, key=lambda u: (order.get(u.origin, 9), u.page_idx if u.page_idx is not None else 999))


def _known_labels() -> set[str]:
    """收集内置模板里出现过的全部标签（宽松形式），用于识别“另一个标签单元格”。"""
    labels: set[str] = set()
    for expr in DEFAULT_FIELD_TEMPLATES.values():
        match = re.search(r"\{\{\s*label:([^|}]+)", expr)
        if not match:
            continue
        for part in match.group(1).split(";;"):
            loose = normalize_loose(part)
            if loose:
                labels.add(loose)
    labels.update({"no", "date", "total", "amount", "tax"})
    return labels


_KNOWN_LABELS = _known_labels()


def _is_label_like(text: str) -> bool:
    """判断候选文本是否更像另一个标签/表头而不是字段值。"""
    value = text.strip()
    if not value:
        return True
    if value.endswith((":", "：")):
        return True
    loose = normalize_loose(value)
    if loose in _KNOWN_LABELS:
        return True
    # 全大写且不含数字的短文本（如 POL / POD / ETD / TOTAL），多为表头标签
    if re.fullmatch(r"[A-Z][A-Z &/\-.]{1,28}", value) and not re.search(r"\d", value):
        return True
    return False


def _neighbor_candidates(corpus: Corpus, unit: Any) -> list[Any]:
    """在表格中查找标签单元格的下方与右侧相邻非空单元格（常见表格式版式：上标签下值 / 左标签右值）。"""
    if unit.origin not in ("cell", "table_html") or unit.row is None or unit.col is None:
        return []
    below: list[Any] = []
    right: list[Any] = []
    for cand in corpus.units:
        if cand.origin != unit.origin or cand.page_idx != unit.page_idx:
            continue
        if str(cand.table_index) != str(unit.table_index) or not cand.text.strip():
            continue
        if cand.col is None or cand.row is None:
            continue
        if cand.row > unit.row and cand.col <= unit.col < cand.col + max(1, int(cand.meta.get("col_span", 1)) or 1):
            below.append(cand)
        if cand.row == unit.row and cand.col >= unit.col + max(1, int(unit.meta.get("col_span", 1)) or 1):
            right.append(cand)
    below.sort(key=lambda u: (u.row, u.col))
    right.sort(key=lambda u: u.col)
    return below[:2] + right[:2]


def _strip_html(text: str) -> str:
    """去掉 HTML 标签，供 Markdown 单元的标签查找使用。"""
    import html as html_mod

    cleaned = re.sub(r"<style[\s\S]*?</style>|<script[\s\S]*?</script>", " ", text, flags=re.I)
    cleaned = re.sub(r"<br\s*/?>|</(?:p|div|tr|td|th|li|h\d)>", "\n", cleaned, flags=re.I)
    cleaned = re.sub(r"<[^>]+>", " ", cleaned)
    return html_mod.unescape(cleaned)


def _find_label_index(text: str, label: str) -> int:
    """查找标签位置；纯英文标签要求词边界（避免 Date 命中 Dated / Update）。"""
    if re.fullmatch(r"[A-Za-z0-9 .\-/&]+", label):
        match = re.search(r"(?<![A-Za-z])" + re.escape(label) + r"(?![A-Za-z])", text, re.I)
        return match.start() if match else -1
    return text.find(label)


def _extract_from_candidate(display_text: str, label_exact: str, pattern: re.Pattern[str] | None, max_len: int) -> tuple[str, str] | None:
    """从“标签所在文本”的标签之后提取值。"""
    idx = _find_label_index(display_text, label_exact)
    if idx < 0:
        return None
    rest = display_text[idx + len(label_exact):]
    rest = re.sub(r"^[\s:：\-—=_|｜/\\]*", "", rest)
    if pattern is not None:
        # 值必须紧跟在标签之后（允许货币符号/空格），避免把标签后很远处的数字误当字段值
        match = pattern.match(rest.lstrip())
        if match is None:
            return None
        value = match.group(1) if match.lastindex else match.group(0)
        if not (value or "").strip():
            return None
        # 显式 value 正则命中的值由正则负责约束，不再用“像标签”的启发式拒绝（如 OCR / LODZ 等全大写值）
        return value.strip(), (match.group(0) or "").strip()
    if not rest.strip():
        return None
    cut = re.split(r"[\n\r\t|｜]|\s{3,}", rest, maxsplit=1)[0]
    # 无格式约束时，遇到明显的下一个字段分隔（分号/逗号后跟空格）截断
    cut = re.split(r"[;；]|,(?=\s)", cut, maxsplit=1)[0]
    value = cut.strip()[:max_len].rstrip(" .:：;；,，、")
    if not value or _is_label_like(value):
        return None
    return value, value


def _extract_from_neighbor(neighbor: Any, pattern: re.Pattern[str] | None, max_len: int) -> tuple[str, str] | None:
    """从相邻单元格文本提取值。"""
    nb_text = neighbor.text.strip()
    nb_clean = _strip_html(nb_text) if neighbor.origin == "markdown" else nb_text
    if not nb_clean or _is_label_like(nb_clean):
        return None
    if pattern is not None:
        match = pattern.match(nb_clean.lstrip())
        if match is None:
            return None
        value = match.group(1) if match.lastindex else match.group(0)
        value = (value or "").strip()
        if not value or _is_label_like(value):
            return None
        return value, match.group(0).strip()
    value = nb_clean[:max_len].rstrip(" .:：;；,，、")
    if not value or _is_label_like(value):
        return None
    return value, nb_clean[:max_len]


def _search_label(
    corpus: Corpus,
    labels: list[str],
    value_pattern: str,
    max_len: int,
    flags: set[str],
    options: dict[str, str] | None = None,
) -> tuple[Any, str, str] | None:
    """按标签顺序在语料中查找值；返回 (unit, value, quote) 或 None。

    取值优先级：同单元格/内容块标签之后的文本 → 下方相邻单元格 → 右侧相邻单元格。
    可用 `source:block` 限定只查非表格内容块，`types:text,doc_title` 限定内容块类型。
    """
    pattern = _compile(value_pattern, flags) if value_pattern else None
    units = _filter_units(_ordered_units(corpus), options)
    for label in labels:
        label = label.strip()
        if not label:
            continue
        label_exact = normalize_exact(label)
        for unit in units:
            display_text = _strip_html(unit.text) if unit.origin == "markdown" else unit.text
            candidate = _extract_from_candidate(display_text, label_exact, pattern, max_len)
            if candidate is not None:
                return unit, candidate[0], candidate[1]
            # 标签单元格本身（可能带冒号）→ 看下方/右侧相邻单元格
            unit_norm = normalize_exact(display_text).rstrip(":：").strip()
            if _find_label_index(display_text, label_exact) >= 0 and (unit_norm == label_exact.rstrip(":：").strip() or len(unit_norm) <= len(label_exact) + 2):
                for neighbor in _neighbor_candidates(corpus, unit):
                    nb = _extract_from_neighbor(neighbor, pattern, max_len)
                    if nb is not None:
                        return neighbor, nb[0], nb[1]
    return None


def _looks_like_noise(value: str) -> bool:
    """过滤明显不是字段值的噪声（纯符号、仅标签冒号等）。"""
    text = value.strip()
    if not text:
        return True
    if re.fullmatch(r"[\s:：\-—=_|｜/\\.,，。;；]+", text):
        return True
    return False


def _extract_regex(corpus: Corpus, pattern_text: str, group: int, flags: set[str], options: dict[str, str] | None = None) -> tuple[Any, str, str] | None:
    """在语料中正则搜索，返回 (unit, value, quote)；支持 `source`/`types` 过滤（如只查非表格内容块）。"""
    pattern = _compile(pattern_text, flags)
    if pattern is None:
        return None
    for unit in _filter_units(_ordered_units(corpus), options):
        text = _strip_html(unit.text) if unit.origin == "markdown" else unit.text
        match = pattern.search(text)
        if match is None:
            continue
        try:
            value = match.group(group)
        except (IndexError, re.error):  # pragma: no cover - 分组越界
            value = match.group(0)
        if value is None:
            value = match.group(0)
        value = value.strip()
        if value:
            return unit, value, match.group(0).strip()
    return None


def _extract_from_block(corpus: Corpus, block_id: str, pattern_text: str, group: int, flags: set[str]) -> tuple[Any, str, str] | None:
    """从指定 block_id 的非表格内容块取文本（或按正则提取），返回 (unit, value, quote)。"""
    blocks = corpus.blocks_payload.get("blocks") if isinstance(corpus.blocks_payload, dict) else None
    target = next((b for b in (blocks or []) if isinstance(b, dict) and str(b.get("block_id")) == str(block_id)), None)
    if target is None:
        return None
    text = str(target.get("text") or "")
    if not text.strip():
        return None
    if pattern_text:
        pattern = _compile(pattern_text, flags)
        if pattern is None:
            return None
        match = pattern.search(text)
        if match is None:
            return None
        try:
            value = match.group(group)
        except (IndexError, re.error):
            value = match.group(0)
        if value is None:
            value = match.group(0)
        value = value.strip()
        quote = match.group(0).strip()
    else:
        value = text.strip()
        quote = text.strip()[:200]
    if not value:
        return None
    unit = Unit(
        unit_id=f"block:{target.get('block_id')}",
        origin="block",
        text=text,
        page_idx=target.get("page_idx"),
        bbox=target.get("source_bbox") or target.get("bbox"),
        block_id=target.get("block_id"),
        block_type=target.get("type"),
        meta={"block_type": target.get("type"), "sub_type": target.get("sub_type"), "layout_bbox": target.get("bbox")},
    )
    return unit, value, quote


def build_table_rows(corpus: Corpus, table_index: str | None, header_row: int = 0, header_mode: str = "first") -> tuple[list[dict[str, Any]] | None, str]:
    """把指定表格（或第一张表）转为对象数组；返回 (rows, note)。"""
    tables = corpus.cells_payload.get("tables") or []
    if not tables:
        return None, "本次解析结果没有表格"
    table = None
    if table_index is not None and str(table_index) != "":
        for cand in tables:
            if str(cand.get("table_index")) == str(table_index):
                table = cand
                break
        if table is None:
            return None, f"未找到 table_index={table_index} 的表格"
    else:
        table = tables[0]
    cells = table.get("cells") if table.get("has_cells") else table.get("html_cells")
    if not cells:
        cells = table.get("html_cells") or []
    if not cells:
        return None, "表格没有可用的单元格文本"
    rows_count = int(table.get("rows") if table.get("has_cells") else table.get("html_rows") or 0) or (max((c.get("row", 0) + c.get("row_span", 1)) for c in cells))
    cols_count = int(table.get("cols") if table.get("has_cells") else table.get("html_cols") or 0) or (max((c.get("col", 0) + c.get("col_span", 1)) for c in cells))

    # 表头：每列取 header_row 行中的单元格文本（合并表头展开到列范围）
    header_by_col: dict[int, str] = {}
    if header_mode == "first":
        for cell in cells:
            if cell.get("row") != header_row:
                continue
            text = (cell.get("text") or "").strip()
            for c in range(int(cell.get("col", 0)), int(cell.get("col", 0)) + int(cell.get("col_span", 1))):
                header_by_col[c] = text or header_by_col.get(c, f"col{c}")
        if not header_by_col:
            header_mode = "none"
    rows: list[dict[str, Any]] = []
    for r in range(rows_count):
        if header_mode == "first" and r == header_row:
            continue
        row_cells = [c for c in cells if c.get("row") == r and (c.get("text") or "").strip()]
        if not row_cells:
            continue
        if header_mode == "first":
            item: dict[str, Any] = {}
            for cell in sorted(row_cells, key=lambda c: int(c.get("col", 0))):
                key = header_by_col.get(int(cell.get("col", 0)), f"col{cell.get('col')}")
                # 合并列时表头可能为空，尝试后续列的标题
                if not key and int(cell.get("col_span", 1)) == 1:
                    key = f"col{cell.get('col')}"
                base_key = key or f"col{cell.get('col')}"
                unique_key = base_key
                suffix = 2
                while unique_key in item:
                    unique_key = f"{base_key}_{suffix}"
                    suffix += 1
                item[unique_key] = (cell.get("text") or "").strip()
            if item:
                rows.append(item)
        else:
            rows.append({"cells": [{"col": c.get("col"), "text": (c.get("text") or "").strip()} for c in sorted(row_cells, key=lambda c: int(c.get("col", 0)))]})
    if not rows:
        return None, f"表格 p{table.get('page_idx')} t{table.get('table_index')} 除表头外没有数据行"
    return rows, f"表格 p{table.get('page_idx')} t{table.get('table_index')}：{len(rows)} 行（表头 {len(header_by_col)} 列，共 {cols_count} 列）"


def resolve_default_template(key: str, config: dict[str, Any], profile: str) -> str | None:
    """把字段键映射到内置默认表达式；未知键返回 None。"""
    canonical = canonical_for_key(config, profile, key)
    if canonical and canonical in DEFAULT_FIELD_TEMPLATES:
        return DEFAULT_FIELD_TEMPLATES[canonical]
    # 通用别名（不限档案）：直接在 field_aliases 中找
    norm = normalize_loose(key)
    for canonical_name, aliases in (config.get("field_aliases") or {}).items():
        if isinstance(aliases, list) and norm in [normalize_loose(a) for a in aliases] and canonical_name in DEFAULT_FIELD_TEMPLATES:
            return DEFAULT_FIELD_TEMPLATES[canonical_name]
    if norm in DEFAULT_FIELD_TEMPLATES:
        return DEFAULT_FIELD_TEMPLATES[norm]
    return None


def build_offline_template(target: Any, config: dict[str, Any] | None = None, profile: str = "generic") -> tuple[Any, list[str]]:
    """按示例/结构的目标键生成离线模板（值为内置表达式，未知键为 null）。返回 (template, notes)。"""
    config = config or load_rules_config()
    notes: list[str] = []

    def walk(node: Any, path: str) -> Any:
        if isinstance(node, dict):
            return {str(k): walk(v, f"{path}.{k}" if path else str(k)) for k, v in node.items()}
        key = path.split(".")[-1].replace("[]", "")
        expr = resolve_default_template(key, config, profile)
        if isinstance(node, list):
            # 数组字段（如明细行）：优先用内置的表格行表达式
            if expr is not None and expr.strip().startswith("{{table_rows"):
                return expr
            if node and isinstance(node[0], dict):
                return [walk(node[0], f"{path}[]")]
            return ["{{none}}"]
        if expr is None:
            notes.append(f"字段 {path} 没有内置同义标签，模板中留空（null），可手工填写表达式")
            return None
        return expr

    return walk(target, ""), notes


def evaluate_template(template: Any, corpus: Corpus, config: dict[str, Any], profile: str, *, include_markdown: bool = True) -> dict[str, Any]:
    """执行模板，返回 {data, evidence, unresolved, notes}。"""
    evidence: list[dict[str, Any]] = []
    unresolved: list[str] = []
    notes: list[str] = []

    def eval_expr(inner: str, path: str) -> Any:
        name, arg, options, flags = _parse_expr(inner)
        if name == "none":
            return None
        if name == "field":
            expr = resolve_default_template(arg, config, profile)
            if expr is None:
                unresolved.append(f"{path}（未知规范字段 {arg}）")
                return None
            match = _EXPR_FULL.match(expr.strip())
            return eval_expr(match.group(1) if match else expr, path)
        if name == "regex":
            group = 1
            try:
                group = int(options.get("group", "1"))
            except ValueError:
                group = 1
            found = _extract_regex(corpus, arg, group, flags, options)
            if found is None:
                scope = f"[source={options.get('source')}|types={options.get('types')}]" if (options.get("source") or options.get("types")) else ""
                unresolved.append(f"{path}（regex 未匹配{scope}：{arg[:60]}）")
                return None
            unit, value, quote = found
            evidence.append({"path": path, "quote": quote, "page": unit.page_idx, "table_index": unit.table_index, "row": unit.row, "col": unit.col, "cell_id": unit.cell_id, "match": "regex", **_prov_origin(unit)})
            return value
        if name == "label":
            labels = [x for x in arg.split(";;") if x.strip()]
            pattern = options.get("value", "")
            max_len = 40
            try:
                max_len = int(options.get("max", "40"))
            except ValueError:
                max_len = 40
            found = _search_label(corpus, labels, pattern, max_len, flags, options)
            if found is None:
                scope = f"[source={options.get('source')}|types={options.get('types')}]" if (options.get("source") or options.get("types")) else ""
                unresolved.append(f"{path}（未找到标签 {labels[0] if labels else arg!r} 的值{scope}）")
                return None
            unit, value, quote = found
            evidence.append({"path": path, "quote": quote, "page": unit.page_idx, "table_index": unit.table_index, "row": unit.row, "col": unit.col, "cell_id": unit.cell_id, "match": "label", **_prov_origin(unit)})
            return value
        if name == "block":
            try:
                group = int(options.get("group", "1") or 1)
            except ValueError:
                group = 1
            pattern_text = options.get("value") or options.get("regex") or ""
            found = _extract_from_block(corpus, arg, pattern_text, group, flags)
            if found is None:
                unresolved.append(f"{path}（内容块 {arg} 不存在、无文本或未匹配）")
                return None
            unit, value, quote = found
            evidence.append({"path": path, "quote": quote, "page": unit.page_idx, "table_index": None, "row": None, "col": None, "cell_id": None, "match": "block", **_prov_origin(unit)})
            return value
        if name == "table_rows":
            header_row = 0
            try:
                header_row = int(options.get("header", "0"))
            except ValueError:
                header_row = 0
            header_mode = options.get("mode", "first")
            if options.get("header", "").lower() == "none":
                header_mode = "none"
            rows, note = build_table_rows(corpus, options.get("table"), header_row, header_mode)
            notes.append(f"{path}: {note}")
            if rows is None:
                unresolved.append(f"{path}（{note}）")
                return None
            evidence.append({"path": path, "quote": "", "match": "table_rows", "note": note})
            return rows
        unresolved.append(f"{path}（未知表达式 {name!r}）")
        return None

    def eval_string(text: str, path: str) -> Any:
        full = _EXPR_FULL.match(text.strip())
        if full:
            return eval_expr(full.group(1), path)
        if "{{" not in text:
            return text

        def replace(match: re.Match[str]) -> str:
            value = eval_expr(match.group(1), path)
            return "" if value is None else str(value)

        return _EXPR_ANY.sub(replace, text)

    def walk(node: Any, path: str) -> Any:
        if isinstance(node, str):
            return eval_string(node, path)
        if isinstance(node, dict):
            return {k: walk(v, f"{path}.{k}" if path else str(k)) for k, v in node.items()}
        if isinstance(node, list):
            return [walk(v, f"{path}[{i}]") for i, v in enumerate(node)]
        return node

    data = walk(template, "")
    return {"data": data, "evidence": evidence, "unresolved": unresolved, "notes": notes}


def _prov_origin(unit: Any) -> dict[str, Any]:
    """来源单元的来源标签、内容块 block_id 与坐标（写入 evidence / structured_final）。"""
    return {
        "origin": unit.origin,
        "origin_label": {"cell": "单元格块", "table_html": "表格 HTML", "block": "非表格内容块", "markdown": "Markdown", "pdf_text_layer": "PDF 文本层"}.get(unit.origin, unit.origin),
        "source_label": {"cell": "单元格块", "table_html": "表格 HTML", "block": "非表格内容块", "markdown": "Markdown", "pdf_text_layer": "PDF 文本层"}.get(unit.origin, unit.origin),
        "block_id": unit.block_id,
        "block_type": unit.block_type,
        "sub_type": unit.meta.get("sub_type"),
        "bbox": unit.bbox,
        "source_bbox": unit.bbox,
        "layout_bbox": unit.meta.get("layout_bbox") or unit.bbox,
    }
