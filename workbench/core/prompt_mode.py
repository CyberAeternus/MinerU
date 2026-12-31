"""提示词模式：识别结果 → 上下文裁剪 → LLM 抽取（或离线模板）→ JSON 容错解析/校验/接地。"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any

from . import llm
from .corpus import Corpus
from .offline import build_offline_template, evaluate_template
from .util import (
    JsonExtractError,
    atomic_write_json,
    atomic_write_text,
    extract_json_value,
    new_run_id,
    normalize_exact,
    now_iso,
    read_json_file,
    scrub_secrets,
)
from .validator import infer_schema_from_example, validate_instance

DEFAULT_MAX_CHARS = 12000
MAX_ATTEMPTS_DEFAULT = 2
PROMPTS_DIRNAME = "prompts"
STRUCTURED_FILENAME = "structured.json"
STRUCTURED_META_FILENAME = "structured.meta.json"

SYSTEM_PROMPT = """你是严谨的单据信息抽取助手。你只能依据用户提供的“识别结果”抽取信息，严禁编造或使用外部知识。
只输出一个合法 JSON 对象，不要输出 Markdown 代码块或任何解释文字。输出格式固定为：
{
  "data": { ...符合用户目标结构的对象... },
  "evidence": [
    {"path": "data 中的字段路径，如 invoice_number 或 line_items[0].amount", "quote": "在识别结果中逐字出现的原文片段", "page": 0, "block_id": "可选：若来自非表格内容块，填对应 block_id（如 p0-b1）"}
  ],
  "uncertain": ["你无法确定或信息不完整的字段路径"]
}
要求：
1. quote 必须逐字复制自“识别结果”，不得改写、翻译或拼接不存在的文字；金额/日期可写原样字符串。
2. 识别结果包含【非表格内容块】（带 block_id、类型、页码与文本，如 text/header/doc_title/image/table_caption）与表格单元格（r行c列）两类；字段既可来自表格，也可来自非表格内容块，来自非表格块时请在 evidence 中填写对应 block_id。
3. 找不到的字段填 null，并在 uncertain 中列出该字段路径；数字金额尽量输出数值，日期保留识别结果中的日期字符串。
4. evidence 要覆盖 data 中所有非空叶子字段（数组字段可按行给出）。
5. data 的字段名、层级必须严格符合用户给出的目标结构示例或 JSON Schema。"""


# ---------------------------------------------------------------------------
# 上下文构建（控制 token 量）
# ---------------------------------------------------------------------------


def _compact(text: str) -> str:
    """压缩连续空白，减少 token 占用。"""
    return re.sub(r"[ \t\u3000]+", " ", (text or "").replace("\r", "")).strip()


def build_context(
    task_meta: dict[str, Any],
    corpus: Corpus,
    options: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """把识别结果按字符预算裁剪为提示词上下文（单元格 → 表格 HTML → Markdown）。"""
    opts = options if isinstance(options, dict) else {}
    try:
        max_chars = int(opts.get("max_chars") or DEFAULT_MAX_CHARS)
    except (TypeError, ValueError):
        max_chars = DEFAULT_MAX_CHARS
    max_chars = max(1500, min(max_chars, 60000))
    include_markdown = bool(opts.get("include_markdown", True))
    include_table_html = bool(opts.get("include_table_html", True))
    include_cells = bool(opts.get("include_cells", True))
    include_blocks = bool(opts.get("include_blocks", True))

    # 1) 文档头（始终包含）
    middle = corpus.middle_json if isinstance(corpus.middle_json, dict) else {}
    pages = middle.get("pages") or []
    page_ids = [p.get("page_idx") for p in pages if isinstance(p, dict)]
    layout_sizes: dict[int, tuple[float, float]] = {}
    ext = middle.get("extensions") if isinstance(middle.get("extensions"), dict) else {}
    layout = ext.get("docvortex_layout") if isinstance(ext.get("docvortex_layout"), dict) else {}
    for page in layout.get("pages") or []:
        if isinstance(page, dict) and page.get("page_idx") is not None:
            try:
                layout_sizes[int(page["page_idx"])] = (float(page.get("width_pt") or 0), float(page.get("height_pt") or 0))
            except (TypeError, ValueError):
                pass
    header_lines = [
        f"文件：{task_meta.get('filename') or task_meta.get('original_filename') or ''}",
        f"识别后端：{corpus.backend or 'mineru'}；解析档位：{corpus.tier or task_meta.get('tier') or '未知'}；解析模式：{corpus.parse_mode or '未知'}；页数：{len(page_ids) or len(pages)}",
    ]
    size_parts: list[str] = []
    for page_id in page_ids[:40]:
        if page_id in layout_sizes:
            w, h = layout_sizes[page_id]
            size_parts.append(f"p{page_id}: {w:g}x{h:g}pt（渲染约 {int(w * 2)}x{int(h * 2)}px）")
        else:
            size_parts.append(f"p{page_id}: 尺寸未知")
    if size_parts:
        header_lines.append("页图尺寸：" + "；".join(size_parts))
    header_text = "\n".join(header_lines)

    # 1.5) 非表格内容块（text/title/header/image/seal/table_caption 等，带 block_id）
    block_section_text = ""
    blocks_all = corpus.blocks_payload.get("blocks") if isinstance(corpus.blocks_payload, dict) else None
    if include_blocks and isinstance(blocks_all, list) and blocks_all:
        block_lines = [f"[非表格内容块 共 {len(blocks_all)} 块；block_id 可直接作为字段来源引用]"]
        for blk in blocks_all:
            if not isinstance(blk, dict):
                continue
            text = _compact(str(blk.get("text") or ""))
            sub = f"/{blk.get('sub_type')}" if blk.get("sub_type") else ""
            bbox = blk.get("source_bbox") or blk.get("bbox")
            bbox_txt = f" bbox={[round(float(v), 4) for v in bbox]}" if isinstance(bbox, list) and len(bbox) == 4 else " bbox=无"
            body = text if text else "（无文本，图像/印章块）"
            block_lines.append(f"block_id={blk.get('block_id')} type={blk.get('type')}{sub} page={blk.get('page_idx')}{bbox_txt}: {body}")
        block_section_text = "\n".join(block_lines)

    # 2) 表格/单元格文本
    table_blocks: list[dict[str, Any]] = []
    html_blocks: list[dict[str, Any]] = []
    tables = corpus.cells_payload.get("tables") or []
    for table in tables:
        page_idx = table.get("page_idx")
        table_idx = table.get("table_index")
        grid_cells = table.get("cells") if table.get("has_cells") else table.get("html_cells")
        if not grid_cells:
            grid_cells = table.get("html_cells") or []
        rows = table.get("rows") if table.get("has_cells") else table.get("html_rows")
        cols = table.get("cols") if table.get("has_cells") else table.get("html_cols")
        source_note = "单元格块(TSR)" if table.get("has_cells") else "表格HTML栅格"
        lines = [f"[表格 page={page_idx} table={table_idx} {rows}x{cols} 来源={source_note} bbox={table.get('bbox')}]"]
        for cell in grid_cells:
            text = _compact(str(cell.get("text") or ""))
            if not text:
                continue
            span = ""
            if (cell.get("row_span") or 1) > 1 or (cell.get("col_span") or 1) > 1:
                span = f"[r{cell.get('row_span', 1)}c{cell.get('col_span', 1)}]"
            lines.append(f"r{cell.get('row')}c{cell.get('col')}{span}: {text}")
        table_blocks.append({"name": f"table_cells:p{page_idx}:t{table_idx}", "text": "\n".join(lines), "priority": 1})
        html = _compact(str(table.get("html") or ""))
        if html and (include_table_html or not table.get("has_cells")):
            if len(html) > 4000:
                html = html[:4000] + "…（截断）"
            html_blocks.append({"name": f"table_html:p{page_idx}:t{table_idx}", "text": f"[表格HTML page={page_idx} table={table_idx}]\n{html}", "priority": 2})

    markdown_text = _compact(corpus.markdown) if corpus.markdown else ""

    sections_meta: list[dict[str, Any]] = []
    remaining = max_chars - len(header_text) - 80
    parts: list[str] = ["【文档信息】\n" + header_text]

    def add_section(name: str, text: str, priority: int, kind: str) -> None:
        nonlocal remaining
        if not text.strip():
            return
        if remaining <= 120:
            sections_meta.append({"name": name, "kind": kind, "chars": len(text), "included": False, "truncated": True, "reason": "预算已用尽"})
            return
        budget = min(len(text), remaining - 60)
        truncated = budget < len(text)
        piece = text[:budget]
        parts.append(f"【{name}】\n{piece}" + ("\n…（以下内容因预算被截断）" if truncated else ""))
        remaining -= len(piece) + len(name) + 10
        sections_meta.append({"name": name, "kind": kind, "chars": len(text), "included": True, "truncated": truncated})

    if include_blocks and block_section_text:
        add_section("非表格内容块（text/doc_title/header/page_number/image/seal/table_caption 等）", block_section_text, 0, "blocks")
    if include_cells:
        for block in table_blocks:
            add_section(f"表格单元格 {block['name'].split(':', 1)[1]}", block["text"], 1, "table_cells")
    if include_table_html or True:
        # 仅在用户未排除 HTML 或该表没有单元格时才加入 HTML
        for block in html_blocks:
            name = block["name"]
            table_key = name.split(":", 1)[1]
            if not include_table_html:
                break
            add_section(f"表格 HTML {table_key}", block["text"], 2, "table_html")
    if include_markdown and markdown_text:
        add_section("Markdown 识别结果", markdown_text, 3, "markdown")

    # 若没有表格也没有 Markdown（极少见），把文本块拼进来
    if len(parts) == 1:
        block_texts = [_compact(u.text) for u in corpus.units if u.origin == "block" and u.text.strip()]
        if block_texts:
            add_section("文本块", "\n".join(block_texts), 3, "blocks")

    text = "\n\n".join(parts)
    return {
        "text": text,
        "sections": sections_meta,
        "total_chars": len(text),
        "budget_chars": max_chars,
        "tokens_estimate": int(len(text) / 2.2) + 1,
        "truncated": any(s.get("truncated") for s in sections_meta),
        "options": {
            "max_chars": max_chars,
            "include_markdown": include_markdown,
            "include_table_html": include_table_html,
            "include_cells": include_cells,
            "include_blocks": include_blocks,
        },
    }


def build_messages(
    *,
    prompt: str,
    context_text: str,
    example: Any = None,
    schema: dict[str, Any] | None = None,
) -> list[dict[str, str]]:
    """组装系统/用户消息：目标结构 + 用户提示词 + 裁剪后的识别结果。"""
    user_parts: list[str] = []
    if schema is not None:
        user_parts.append("【目标 JSON Schema】\ndata 必须符合以下 Schema（只输出符合结构的数据）：\n" + json.dumps(schema, ensure_ascii=False))
    if example is not None:
        user_parts.append("【目标结构示例】\n示例展示 data 应有的字段、层级与类型；示例值只是示意，不要照抄，请从识别结果中提取真实值：\n" + json.dumps(example, ensure_ascii=False, indent=2))
    if not schema and example is None:
        user_parts.append("【目标结构】\n用户未提供目标结构示例或 Schema：请根据任务指令自行设计清晰的字段名（英文 key + 可读值），并把完整结果放在 data 中。")
    user_parts.append("【任务指令】\n" + (prompt or "请从识别结果中提取关键业务字段，并给出每个字段的原文引用。"))
    user_parts.append("【识别结果】\n" + context_text)
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": "\n\n".join(user_parts)},
    ]


# ---------------------------------------------------------------------------
# LLM 输出解析
# ---------------------------------------------------------------------------


def detect_envelope(parsed: Any) -> tuple[Any, list[dict[str, Any]], list[str]]:
    """识别 {data, evidence, uncertain} 包裹格式；普通 JSON 直接作为 data。"""
    if isinstance(parsed, dict):
        keys = set(parsed.keys())
        envelope_keys = {"data", "evidence", "uncertain", "notes", "_notes", "summary"}
        if "data" in parsed and (keys & {"evidence", "uncertain"} or keys <= envelope_keys):
            data = parsed.get("data")
            raw_evidence = parsed.get("evidence")
            raw_uncertain = parsed.get("uncertain")
            evidence: list[dict[str, Any]] = []
            if isinstance(raw_evidence, list):
                for item in raw_evidence:
                    if isinstance(item, dict):
                        evidence.append(
                            {
                                "path": str(item.get("path") or item.get("field") or ""),
                                "quote": str(item.get("quote") or item.get("source_text") or ""),
                                "page": item.get("page", item.get("page_idx")),
                                "table_index": item.get("table_index"),
                                "row": item.get("row"),
                                "col": item.get("col"),
                                "block_id": str(item.get("block_id") or "") or None,
                            }
                        )
            elif isinstance(raw_evidence, dict):
                for path, item in raw_evidence.items():
                    if isinstance(item, str):
                        evidence.append({"path": str(path), "quote": item})
                    elif isinstance(item, dict):
                        evidence.append(
                            {
                                "path": str(path),
                                "quote": str(item.get("quote") or ""),
                                "page": item.get("page", item.get("page_idx")),
                                "table_index": item.get("table_index"),
                                "row": item.get("row"),
                                "col": item.get("col"),
                                "block_id": str(item.get("block_id") or "") or None,
                            }
                        )
                    elif isinstance(item, list):
                        for sub in item:
                            if isinstance(sub, dict):
                                evidence.append(
                                    {
                                        "path": str(path),
                                        "quote": str(sub.get("quote") or ""),
                                        "page": sub.get("page", sub.get("page_idx")),
                                        "table_index": sub.get("table_index"),
                                        "row": sub.get("row"),
                                        "col": sub.get("col"),
                                        "block_id": str(sub.get("block_id") or "") or None,
                                    }
                                )
            uncertain: list[str] = []
            if isinstance(raw_uncertain, list):
                uncertain = [str(u) for u in raw_uncertain if isinstance(u, (str, int))]
            return data, evidence, uncertain
    return parsed, [], []


def _find_quote_matches(quote: str, corpus: Corpus) -> list[dict[str, Any]]:
    """核验 LLM 引用是否存在于识别结果中（字符串/数值/日期均可）。"""
    from .review import _verify_quote

    return _verify_quote(quote, corpus)


def _evidence_checks(evidence: list[dict[str, Any]], corpus: Corpus) -> list[dict[str, Any]]:
    """逐条核验 evidence 的 quote 与 block_id；返回带 verified 与定位的列表。

    - quote 必须能在本次识别结果（单元格/表格 HTML/非表格内容块/Markdown/PDF 文本层）中找到；
    - 若给出 block_id，则要求该 block_id 真实存在于非表格内容块中，否则不算核验通过。
    """
    blocks = corpus.blocks_payload.get("blocks") if isinstance(corpus.blocks_payload, dict) else []
    block_ids = {str(b.get("block_id")) for b in (blocks or []) if isinstance(b, dict) and b.get("block_id")}
    checks: list[dict[str, Any]] = []
    for item in evidence:
        quote = str(item.get("quote") or "").strip()
        block_id = str(item.get("block_id") or "").strip() or None
        block_exists: bool | None = None
        if block_id:
            block_exists = block_id in block_ids
        matches = _find_quote_matches(quote, corpus) if quote else []
        verified = bool(matches) and (block_exists is not False if block_id else True)
        checks.append(
            {
                **item,
                "block_id": block_id,
                "block_exists": block_exists,
                "verified": verified,
                "matches": [
                    {
                        "origin": m.get("origin"),
                        "origin_label": m.get("origin_label"),
                        "page_idx": m.get("page_idx"),
                        "table_index": m.get("table_index"),
                        "row": m.get("row"),
                        "col": m.get("col"),
                        "cell_id": m.get("cell_id"),
                        "block_id": m.get("block_id"),
                        "block_type": m.get("block_type"),
                        "bbox": m.get("bbox"),
                        "source_bbox": m.get("source_bbox", m.get("bbox")),
                        "quote": m.get("quote", ""),
                        "match": m.get("match"),
                    }
                    for m in matches[:3]
                ],
            }
        )
    return checks


# ---------------------------------------------------------------------------
# 运行记录保存
# ---------------------------------------------------------------------------


def prompts_dir(task_dir: Path) -> Path:
    """提示词运行记录目录。"""
    return task_dir / PROMPTS_DIRNAME


def save_run_record(task_dir: Path, record: dict[str, Any]) -> None:
    """保存运行记录到 prompts/<run_id>.json，并在成功时更新 structured.json / meta。"""
    run_id = str(record.get("run_id") or new_run_id())
    record["run_id"] = run_id
    atomic_write_json(prompts_dir(task_dir) / f"{run_id}.json", record)
    if record.get("data") is not None and (record.get("ok") or record.get("mode") == "offline"):
        atomic_write_text(task_dir / STRUCTURED_FILENAME, json.dumps(record["data"], ensure_ascii=False, indent=2))
        meta = {
            "run_id": run_id,
            "mode": record.get("mode"),
            "ok": record.get("ok"),
            "created_at": record.get("created_at"),
            "model": (record.get("llm") or {}).get("model") if isinstance(record.get("llm"), dict) else None,
            "prompt": record.get("prompt"),
            "target": record.get("target"),
            "template": record.get("template"),
            "profile": record.get("profile"),
            "validation": record.get("validation"),
        }
        atomic_write_json(task_dir / STRUCTURED_META_FILENAME, meta)


def load_structured_meta(task_dir: Path) -> dict[str, Any] | None:
    """读取当前 structured.json 对应的运行元信息（含最近一次 prompts 记录的引用）。"""
    meta = read_json_file(task_dir / STRUCTURED_META_FILENAME, None)
    if isinstance(meta, dict):
        return meta
    # 兼容：没有 meta 但有 structured.json
    if (task_dir / STRUCTURED_FILENAME).exists():
        return {"run_id": None, "mode": None, "ok": True, "created_at": None}
    return None


def load_latest_run(task_dir: Path, run_id: str | None = None) -> dict[str, Any] | None:
    """读取指定或与当前 structured.json 对应的运行记录。"""
    if not run_id:
        meta = read_json_file(task_dir / STRUCTURED_META_FILENAME, None)
        if isinstance(meta, dict) and meta.get("run_id"):
            run_id = str(meta["run_id"])
    directory = prompts_dir(task_dir)
    if not run_id or not directory.exists():
        return None
    path = directory / f"{run_id}.json"
    data = read_json_file(path, None)
    return data if isinstance(data, dict) else None


def list_runs(task_dir: Path, *, limit: int = 30) -> list[dict[str, Any]]:
    """列出历史提示词运行（新→旧）的摘要。"""
    directory = prompts_dir(task_dir)
    if not directory.exists():
        return []
    files = sorted(directory.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)[:limit]
    meta = read_json_file(task_dir / STRUCTURED_META_FILENAME, None) or {}
    current_id = meta.get("run_id") if isinstance(meta, dict) else None
    runs: list[dict[str, Any]] = []
    for path in files:
        data = read_json_file(path, None)
        if not isinstance(data, dict):
            continue
        runs.append(
            {
                "run_id": data.get("run_id") or path.stem,
                "created_at": data.get("created_at"),
                "mode": data.get("mode"),
                "ok": data.get("ok"),
                "error": data.get("error"),
                "model": (data.get("llm") or {}).get("model") if isinstance(data.get("llm"), dict) else None,
                "prompt_preview": (data.get("prompt") or "")[:80],
                "elapsed_ms": data.get("elapsed_ms"),
                "validation_ok": (data.get("validation") or {}).get("ok"),
                "unresolved_count": len(data.get("unresolved") or []),
                "is_current": (data.get("run_id") or path.stem) == current_id,
            }
        )
    return runs


# ---------------------------------------------------------------------------
# 执行：LLM 模式
# ---------------------------------------------------------------------------


def _base_plan(mode: str, task_meta: dict[str, Any], corpus: Corpus, context: dict[str, Any], prompt: str, target: dict[str, Any]) -> dict[str, Any]:
    """构造提示词模式执行方案（先于执行展示/保存）。"""
    plan: dict[str, Any] = {
        "kind": "prompt",
        "mode": mode,
        "created_at": now_iso(),
        "task": {"task_id": task_meta.get("id"), "filename": task_meta.get("filename"), "backend": corpus.backend, "tier": corpus.tier, "parse_mode": corpus.parse_mode},
        "prompt": prompt,
        "target": target,
        "context": {
            "budget_chars": context.get("budget_chars"),
            "total_chars": context.get("total_chars"),
            "tokens_estimate": context.get("tokens_estimate"),
            "truncated": context.get("truncated"),
            "sections": context.get("sections"),
            "options": context.get("options"),
            "order": "文档信息 → 非表格内容块（block_id/类型/页/文本） → 表格单元格文本（含行列号） → 表格 HTML → Markdown；超出预算时从后往前截断",
        },
        "grounding": "生成后由程序把每个字段值回查本次识别结果（表格单元格 → 非表格内容块 block_id → 表格 HTML → Markdown → PDF 文本层）；LLM 给出的 quote 逐条核验是否真实存在，给出 block_id 时同时核验该 block_id 是否存在。",
        "deviations": [],
    }
    if mode == "offline":
        plan["offline"] = {
            "note": "不调用任何 LLM；只用确定性标签/正则/表格映射取值，值直接来自识别文本并带单元格来源（provenance）。与 LLM 模式的区别：不理解语义、不做推理/归纳，只做版式化抽取；字段对不上时会留空并列在 unresolved。",
        }
        plan["steps_plan"] = [
            "把目标结构示例/模板转成表达式（{{label:..}} / {{regex:..}} / {{block:p0-b1}} / {{table_rows}} / {{field:..}}）",
            "按 表格单元格 → 非表格内容块 → 表格 HTML → Markdown 的顺序确定性匹配取值并记录来源（block_id / cell_id / bbox）",
            "按 JSON Schema 子集校验结果类型/必填",
            "复核阶段：接地（值回查识别结果）+ 规则校验 + 与参考任务交叉印证后给绿/黄/红",
        ]
    else:
        plan["steps_plan"] = [
            "裁剪识别结果上下文（按字符预算，优先保留非表格内容块与单元格行列文本，均带 block_id/行列号）",
            "调用 OpenAI 兼容 /chat/completions，系统提示词要求严格 JSON 且每个字段附带原文 quote",
            "容错解析 JSON（去代码围栏 / 提取平衡括号 / 修尾逗号），识别 {data, evidence, uncertain} 包裹",
            "按 JSON Schema 子集校验；解析失败或校验不过时带错误信息重试",
            "逐条核验 evidence.quote 是否存在于识别结果、block_id 是否存在；再由复核引擎判定字段状态",
        ]
    return plan


def run_llm_extract(
    *,
    task_meta: dict[str, Any],
    corpus: Corpus,
    prompt: str,
    example: Any = None,
    schema: dict[str, Any] | None = None,
    options: dict[str, Any] | None = None,
    llm_override: dict[str, Any] | None = None,
    max_attempts: int = MAX_ATTEMPTS_DEFAULT,
    context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """执行 LLM 结构化抽取并返回完整运行记录（不落盘）。"""
    t_start = time.perf_counter()
    created_at = now_iso()
    run_id = new_run_id()
    steps: list[dict[str, Any]] = []
    ctx = context if context is not None else build_context(task_meta, corpus, options)
    cfg = llm.resolve_llm_config(llm_override)
    public_info = llm.public_llm_info(cfg)
    schema_used = schema if schema is not None else (infer_schema_from_example(example) if example is not None else None)
    schema_source = "schema" if schema is not None else ("example" if example is not None else "none")
    target = {"example": example, "schema": schema, "schema_used": schema_used, "schema_source": schema_source}
    plan = _base_plan("llm", task_meta, corpus, ctx, prompt, target)
    plan["llm"] = public_info
    plan["validation"] = {"schema_source": schema_source, "schema_used": schema_used is not None}

    base_record: dict[str, Any] = {
        "run_id": run_id,
        "created_at": created_at,
        "mode": "llm",
        "ok": False,
        "error": None,
        "prompt": prompt,
        "target": target,
        "context": {k: ctx.get(k) for k in ("sections", "total_chars", "budget_chars", "tokens_estimate", "truncated", "options")},
        "context_text": ctx.get("text"),
        "llm": public_info,
        "attempts": [],
        "raw_response": "",
        "data": None,
        "evidence": [],
        "evidence_checks": [],
        "uncertain": [],
        "validation": {"schema_used": schema_used is not None, "schema_source": schema_source, "ok": None, "errors": []},
        "elapsed_ms": 0,
        "plan": plan,
        "steps": steps,
    }

    messages = build_messages(prompt=prompt, context_text=ctx["text"], example=example, schema=schema)
    if not cfg["base_url"] or not cfg["model"]:
        message = (
            "未配置 LLM：请填写 base_url 与模型名，或设置环境变量 OPENAI_BASE_URL / OPENAI_API_KEY / OPENAI_MODEL；"
            "也可以改用“离线模板映射”模式。"
        )
        base_record["error"] = {"code": "llm_not_configured", "message": message}
        plan["deviations"].append("未检测到可用 LLM 配置，本次未发起请求")
        steps.append({"step": "检查 LLM 配置", "ms": 0, "status": "failed", "detail": message})
        base_record["elapsed_ms"] = int((time.perf_counter() - t_start) * 1000)
        return base_record

    attempts_limit = max(1, min(int(max_attempts or 1), 4))
    attempt_records: list[dict[str, Any]] = []
    last_error: dict[str, Any] | None = None
    data: Any = None
    evidence: list[dict[str, Any]] = []
    uncertain: list[str] = []
    final_text = ""
    validation_errors: list[dict[str, Any]] = []
    raw_response = ""

    for attempt in range(1, attempts_limit + 1):
        t_attempt = time.perf_counter()
        record: dict[str, Any] = {"attempt": attempt, "ok": False, "elapsed_ms": 0, "error": None, "usage": None, "json_mode": None, "raw_excerpt": ""}
        try:
            reply = llm.chat_completion(cfg, messages, json_mode=True)
        except llm.LLMError as exc:
            record["elapsed_ms"] = int((time.perf_counter() - t_attempt) * 1000)
            record["error"] = {"code": exc.code, "message": exc.message}
            attempt_records.append(record)
            last_error = record["error"]
            break  # 网络/认证/超时类错误不重试
        record["usage"] = reply.get("usage")
        record["json_mode"] = reply.get("json_mode")
        record["model"] = reply.get("model")
        raw_response = reply["content"]
        record["raw_excerpt"] = scrub_secrets(raw_response, [cfg.get("api_key", "")])[:800]
        if not reply.get("json_mode", True):
            if "服务不支持 response_format" not in plan["deviations"]:
                plan["deviations"].append("LLM 服务不支持 response_format=json_object，已去掉该参数重试")
        try:
            parsed = extract_json_value(raw_response)
        except JsonExtractError as exc:
            record["error"] = {"code": "json_parse_failed", "message": f"LLM 输出无法解析为合法 JSON：{exc}"}
            record["elapsed_ms"] = int((time.perf_counter() - t_attempt) * 1000)
            attempt_records.append(record)
            last_error = record["error"]
            if attempt < attempts_limit:
                messages = messages + [
                    {"role": "assistant", "content": raw_response[:6000]},
                    {
                        "role": "user",
                        "content": f"上次输出不是合法 JSON（{exc}）。请只输出一个完整的合法 JSON 对象，不要代码围栏和解释。",
                    },
                ]
                steps.append({"step": f"第 {attempt} 次调用", "ms": record["elapsed_ms"], "status": "failed", "detail": record["error"]["message"]})
                continue
            break
        parsed_data, parsed_evidence, parsed_uncertain = detect_envelope(parsed)
        errs: list[dict[str, Any]] = []
        if schema_used is not None:
            errs = validate_instance(parsed_data, schema_used)
        record["elapsed_ms"] = int((time.perf_counter() - t_attempt) * 1000)
        record["validation_errors"] = errs[:10]
        if errs and attempt < attempts_limit:
            record["error"] = {"code": "schema_invalid", "message": f"输出不符合目标结构（{len(errs)} 处）：{errs[0].get('path')}: {errs[0].get('message')}"}
            attempt_records.append(record)
            last_error = record["error"]
            messages = messages + [
                {"role": "assistant", "content": raw_response[:6000]},
                {
                    "role": "user",
                    "content": (
                        "上次输出的 JSON 结构校验未通过：\n"
                        + "\n".join(f"- {e.get('path')}: {e.get('message')}" for e in errs[:10])
                        + "\n请严格按目标结构重新输出完整 JSON（保留 evidence 与 uncertain）。"
                    ),
                },
            ]
            steps.append({"step": f"第 {attempt} 次调用", "ms": record["elapsed_ms"], "status": "failed", "detail": record["error"]["message"]})
            continue
        record["ok"] = True
        attempt_records.append(record)
        data = parsed_data
        evidence = parsed_evidence
        uncertain = parsed_uncertain
        validation_errors = errs
        final_text = raw_response
        last_error = None
        steps.append({"step": f"第 {attempt} 次调用", "ms": record["elapsed_ms"], "status": "ok", "detail": f"模型 {reply.get('model')}，输出 {len(raw_response)} 字符" + (f"，usage={reply.get('usage')}" if reply.get("usage") else "")})
        break

    base_record["attempts"] = attempt_records
    base_record["raw_response"] = scrub_secrets(final_text, [cfg.get("api_key", "")])[:200_000]
    base_record["data"] = data
    base_record["evidence"] = evidence
    base_record["evidence_checks"] = _evidence_checks(evidence, corpus) if evidence else []
    base_record["uncertain"] = uncertain
    base_record["validation"] = {
        "schema_used": schema_used is not None,
        "schema_source": schema_source,
        "ok": (not validation_errors) if data is not None else False,
        "errors": validation_errors[:20],
    }
    if last_error is not None or data is None:
        base_record["ok"] = False
        base_record["error"] = last_error or {"code": "no_output", "message": "LLM 未返回可用结果"}
        plan["deviations"].append(f"LLM 抽取失败：{base_record['error']['message']}")
    else:
        base_record["ok"] = True
    base_record["elapsed_ms"] = int((time.perf_counter() - t_start) * 1000)
    plan["actual"] = {
        "model": (attempt_records[-1].get("model") if attempt_records else cfg["model"]),
        "attempts": len(attempt_records),
        "validation_ok": base_record["validation"]["ok"],
        "evidence_quotes": len(evidence),
        "evidence_verified": sum(1 for c in base_record["evidence_checks"] if c.get("verified")),
    }
    return base_record


# ---------------------------------------------------------------------------
# 执行：离线模板模式
# ---------------------------------------------------------------------------


def run_offline_prompt(
    *,
    task_meta: dict[str, Any],
    corpus: Corpus,
    prompt: str = "",
    example: Any = None,
    schema: dict[str, Any] | None = None,
    template: Any = None,
    profile: str = "auto",
    config: dict[str, Any] | None = None,
    options: dict[str, Any] | None = None,
    template_notes: list[str] | None = None,
    template_source: str = "request",
) -> dict[str, Any]:
    """执行离线确定性模板抽取并返回运行记录（不落盘）。"""
    from .rules import load_rules_config, select_profile

    t_start = time.perf_counter()
    created_at = now_iso()
    run_id = new_run_id()
    steps: list[dict[str, Any]] = []
    rules_config = config if isinstance(config, dict) else load_rules_config()
    doc_text = (corpus.markdown or "") + " " + " ".join(c.get("text", "") for c in corpus.cells_payload.get("cells") or [])
    resolved_profile = select_profile(rules_config, doc_text, None if profile in ("auto", "", None) else profile)
    notes: list[str] = list(template_notes or [])
    if template is None:
        target_for_template = example if example is not None else (schema or {})
        if isinstance(schema, dict) and example is None:
            props = schema.get("properties")
            target_for_template = {k: None for k in props} if isinstance(props, dict) else {}
        template, build_notes = build_offline_template(target_for_template, rules_config, resolved_profile)
        notes.extend(build_notes)
        template_source = "auto_from_target"
    ctx = build_context(task_meta, corpus, options)
    schema_used = schema if schema is not None else (infer_schema_from_example(example) if example is not None else None)
    schema_source = "schema" if schema is not None else ("example" if example is not None else "none")
    target = {"example": example, "schema": schema, "schema_used": schema_used, "schema_source": schema_source}
    plan = _base_plan("offline", task_meta, corpus, ctx, prompt, target)
    plan["offline"] = {
        **(plan.get("offline") or {}),
        "template": template,
        "template_source": template_source,
        "profile": resolved_profile,
    }
    plan["validation"] = {"schema_source": schema_source, "schema_used": schema_used is not None}

    result = evaluate_template(template, corpus, rules_config, resolved_profile)
    data = result["data"]
    evidence = result["evidence"]
    unresolved = result["unresolved"]
    notes.extend(result["notes"])
    validation_errors = validate_instance(data, schema_used) if schema_used is not None else []
    steps.append({"step": "模板映射（确定性标签/正则/表格）", "ms": int((time.perf_counter() - t_start) * 1000), "status": "ok", "detail": f"解析出 {len(evidence)} 条来源，未解析 {len(unresolved)} 项"})
    steps.append({"step": "JSON Schema 校验", "ms": 0, "status": "ok" if not validation_errors else "failed", "detail": "通过" if not validation_errors else f"{len(validation_errors)} 处不符合"})
    ok = not validation_errors or schema_used is None
    record: dict[str, Any] = {
        "run_id": run_id,
        "created_at": created_at,
        "mode": "offline",
        "ok": bool(ok),
        "error": None if ok else {"code": "schema_invalid", "message": f"离线结果不符合目标结构（{len(validation_errors)} 处）"},
        "prompt": prompt,
        "target": target,
        "template": template,
        "template_source": template_source,
        "profile": resolved_profile,
        "context": {k: ctx.get(k) for k in ("sections", "total_chars", "budget_chars", "tokens_estimate", "truncated", "options")},
        "attempts": [],
        "raw_response": "",
        "data": data,
        "evidence": evidence,
        "evidence_checks": _evidence_checks([e for e in evidence if e.get("quote")], corpus),
        "uncertain": [],
        "unresolved": unresolved,
        "notes": notes,
        "validation": {"schema_used": schema_used is not None, "schema_source": schema_source, "ok": not validation_errors, "errors": validation_errors[:20]},
        "elapsed_ms": int((time.perf_counter() - t_start) * 1000),
        "plan": plan,
        "steps": steps,
    }
    plan["actual"] = {"mode": "offline", "evidence": len(evidence), "unresolved": len(unresolved), "validation_ok": not validation_errors}
    if unresolved:
        plan["deviations"].append(f"{len(unresolved)} 个字段/表达式未匹配到原文，已输出 null 并列入 unresolved")
    return record


# ---------------------------------------------------------------------------
# 运行日志（任务目录 run_log.json）
# ---------------------------------------------------------------------------


def append_run_log(task_dir: Path, event: dict[str, Any], *, max_events: int = 80) -> list[dict[str, Any]]:
    """把每次解析/提示词/复核的执行方案与步骤追加到任务目录 run_log.json。"""
    path = task_dir / "run_log.json"
    existing = read_json_file(path, None)
    events: list[dict[str, Any]] = existing if isinstance(existing, list) else []
    event = {"at": now_iso(), **event}
    events.append(event)
    events = events[-max_events:]
    atomic_write_json(path, events)
    return events


def load_run_log(task_dir: Path) -> list[dict[str, Any]]:
    """读取任务目录 run_log.json。"""
    data = read_json_file(task_dir / "run_log.json", None)
    return data if isinstance(data, list) else []
