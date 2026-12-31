"""解析执行方案与执行逻辑说明（解析前展示、执行后对照）。

plan.json 记录“计划怎么跑”，run_log.json 记录“实际怎么跑、每步耗时、与计划的偏差”。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .core.pages import extract_pdf_text_layer, pdf_page_indices, read_pdf_page_summary

TIER_INFO: dict[str, dict[str, Any]] = {
    "flash": {
        "label": "flash · 极速",
        "engines": ["原生解析器（文本型 PDF 直接抽文本）", "Flash OCR（无文本层扫描件）"],
        "uses_vlm": False,
        "uses_structure_model": False,
        "cell_path": "无：flash 档不运行表格结构模型，不产出单元格坐标；表格以整表 HTML 或 Markdown 形式输出。",
        "description": "不加载 AI 大模型，速度快；适合文字型 PDF、Office/HTML/CSV/EPUB 等原生格式与快速预览。",
    },
    "basic": {
        "label": "basic · 中",
        "engines": ["ONNX 小模型：版面分析、OCR、公式识别、表格识别（UNet / LynxTSR 表格结构模型）", "PDF 文本层（text 模式）"],
        "uses_vlm": False,
        "uses_structure_model": True,
        "cell_path": "basic TSR 路径：表格结构模型（UNet/LynxTSR）逐格产出 bbox、行列与跨度 → 换算为页内 [0,1] 归一化坐标 → 写入 Middle JSON 的 extensions.mineru_table_cells（不改变原 table/table_body 输出）。",
        "description": "ONNX 小模型（布局/OCR/公式/表格），不加载 VLM；速度快，表格有逐格坐标但文本质量取决于 OCR。",
    },
    "standard": {
        "label": "standard · 高",
        "engines": ["ONNX 小模型（版面/OCR/公式）", "VLM（本地 llama.cpp GGUF）直接输出文本与整表 HTML"],
        "uses_vlm": True,
        "uses_structure_model": False,
        "cell_path": "VLM 整表 HTML + 附加 table_cells.json：解析器在本机表结构模型可用时对 VLM 表格裁图做单元格定位（按 OCR 文本锚点拟合物理网格），把独立文件 table_cells.json（schema=mineru.table_cells，字段同 basic 单元格块，bbox 不可用的格标 localized=false）写到输出目录；不修改 middle_json/markdown。工作台自动读取该附加文件并按同一套坐标换算叠加。",
        "description": "ONNX 小模型 + 本地 VLM；复杂版式与表格文本质量更高，表格默认只有整表 HTML。",
    },
    "advanced": {
        "label": "advanced · 极高",
        "engines": ["复用 standard 模型", "提高推理投入（xhigh）"],
        "uses_vlm": True,
        "uses_structure_model": False,
        "cell_path": "同 standard：VLM 整表 HTML + 附加 table_cells.json（本地表结构模型对齐/拟合）；工作台自动读取并叠加。",
        "description": "复用 standard 模型并增加推理投入，速度最慢，适合排版困难的页面。",
    },
}

PARSE_LOGIC = [
    {
        "title": "为什么这样选档位 / 路径",
        "items": [
            "档位由你在页面上显式选择，工作台不会擅自降档；解析在独立子进程中调用仓库现有的 mineru.parser.parse，不重写任何识别模型。",
            "flash 不加载 AI 模型（原生解析/Flash OCR）；basic 走 ONNX 小模型与表格结构模型（UNet/LynxTSR）；standard/advanced 额外调用本地 VLM（llama.cpp GGUF）。",
            "PDF 文本层是否有内容决定自动模式（auto）走文本抽取还是 OCR；勾选“强制 OCR”则忽略文本层（ocr 模式），选“仅文本层”则不做 OCR（txt 模式）。",
            "你可以在解析前查看本页的“本次执行方案”；解析结束后 run_log.json 会记录实际档位、实际 parse_mode、每步耗时，以及和计划不一致的原因（如有）。",
        ],
    },
    {
        "title": "每一步做什么",
        "items": [
            "1. 上传校验：扩展名必须在仓库支持的 PARSEABLE_EXTENSIONS 内，大小不超过上限；文件以原文件名副本保存到 .orca/workbench/<任务id>/input/。",
            "2. 子进程解析：python -m workbench.runner 调用 mineru.parser.parse(path, tier, ocr_mode, page_range)，再按 ParseResult.save 写出 markdown.md、middle_json.json、structured_content.json 与 images/。",
            "3. 加载单元格：优先读 middle_json.extensions.mineru_table_cells；没有时在任务目录扫描附加的 *table_cells*.json（按同一字段语义容错解析：page_idx/table_index/row/col/row_span/col_span/bbox/text/html）。",
            "4. 页面预览：用 pypdfium2 按 2 倍缩放（约 144 DPI）渲染原始 PDF 页图并缓存；图片输入直接用原图。",
            "5. 叠加与定位：把单元格 bbox 按原始页坐标叠到页图上，点击任意单元格显示 text/html/行列/跨度/页码/坐标，可按表格筛选。",
            "6. 非表格内容块：从 middle_json 提取 text/doc_title/header/footer/page_number/list/image(seal)/equation/table_caption/table_footnote 等独立块（表格的 caption/footnote 子块也提升为独立块），按页内 [0,1] bbox + 原文逆变换写附加文件 output/document_blocks.json（不改 middle_json）；页面与单元格一起叠加（点虚线框）、列表筛选、复核三色着色，提示词与 structured_final 可引用 block_id。",
        ],
    },
    {
        "title": "单元格坐标如何换算回页面",
        "items": [
            "单元格 bbox 是归一化页内坐标 [x0,y0,x1,y1]（0~1），与 Middle JSON 其它块同一坐标系。",
            "若该页被页面矫正（如扫描页旋转 90°），bbox 位于矫正后坐标系（见 extensions.docvortex_layout 的宽高）；extensions.mineru_source_transforms[str(page_idx)] 给出 3×3 逆变换矩阵。",
            "换算：把 bbox 的四个角点代入逆变换矩阵做透视投影，再裁剪到 [0,1] 后取外接矩形（与 mineru.integrations.source_geometry._source_bbox 同规则），得到原文页面上的 source_bbox。",
            "前端始终在“原始页图”上绘制 source_bbox；没有逆变换的页 source_bbox 即原 bbox。服务端留档的叠加图（overlays/*.png）走完全相同的换算。",
        ],
    },
    {
        "title": "单元格来源与档位限制",
        "items": [
            "basic：UNet/LynxTSR 逐格几何来自表结构识别模型，行列与同页 table_body HTML 一一对应，跨度与 HTML 的 rowspan/colspan 一致，写入 middle_json 的 extensions.mineru_table_cells。",
            "standard/advanced（VLM）：整表 HTML 来自 VLM；解析器另外对表格裁图跑本机表结构模型，把 VLM HTML 的逻辑格对齐到拟合的物理网格，附加写出独立文件 table_cells.json（bbox 不可用的格 localized=false，附 bbox_source / text_anchored / signals 等弱信号）；不改 middle_json/markdown。",
            "flash（OCR 模式）与原生 TXT 表格：同样附加写 table_cells.json（纯文本表直接取结构模型单元格）；flash TXT/Office 原生模式不加载模型，不产出。",
            "结构模型不可用或未识别为 HTML 的表格不写单元格、不会中断解析；未识别到单元格时页面会说明原因，并仍可浏览整表栅格。",
        ],
    },
]


def probe_document(source_path: Path, suffix: str, page_range: str | None) -> dict[str, Any]:
    """探测 PDF 页数/文本层与选页范围，供方案与逻辑说明使用（不抛异常）。"""
    info: dict[str, Any] = {
        "is_pdf": suffix == "pdf",
        "page_count": None,
        "selected_pages": [],
        "selected_labels": "",
        "text_layer_pages": 0,
        "text_layer_chars": 0,
        "scanned": None,
        "probe_error": "",
    }
    if suffix != "pdf" or not source_path.exists():
        return info
    try:
        summary = read_pdf_page_summary(source_path)
        info["page_count"] = len(summary)
        indices = pdf_page_indices(source_path, page_range or "")
        info["selected_pages"] = indices
        if indices:
            info["selected_labels"] = _format_pages(indices)
        texts = extract_pdf_text_layer(source_path)
        selected_texts = [texts[i] for i in indices if 0 <= i < len(texts)]
        non_empty = [t for t in selected_texts if t.strip()]
        info["text_layer_pages"] = len(non_empty)
        info["text_layer_chars"] = sum(len(t.strip()) for t in non_empty)
        info["scanned"] = bool(indices) and not non_empty
    except Exception as exc:  # noqa: BLE001 - 探测失败不阻断解析
        info["probe_error"] = f"{type(exc).__name__}: {exc}"
    return info


def _format_pages(indices: list[int]) -> str:
    """把 0-based 页索引压缩成 1-based 标签，如 1-3,5。"""
    if not indices:
        return ""
    parts: list[str] = []
    start = prev = indices[0]
    for idx in indices[1:]:
        if idx == prev + 1:
            prev = idx
            continue
        parts.append(str(start + 1) if start == prev else f"{start + 1}-{prev + 1}")
        start = prev = idx
    parts.append(str(start + 1) if start == prev else f"{start + 1}-{prev + 1}")
    return ",".join(parts)


def expected_parse_mode(tier: str, ocr_mode: str, probe: dict[str, Any]) -> tuple[str, str]:
    """预测实际 parse_mode 与理由（auto 时按文本层判断）。"""
    if ocr_mode == "ocr":
        return "ocr", "已勾选“强制 OCR”：忽略 PDF 文本层，全部走 OCR。"
    if ocr_mode == "txt":
        return "txt", "已选择“仅文本层”：只读取 PDF 自带文本层（无文本层的页会没有内容）。"
    if not probe.get("is_pdf"):
        return "native", "非 PDF 输入：按文件类型走原生解析/Flash OCR。"
    if probe.get("page_count") is None:
        return "auto", "无法探测 PDF 文本层，按 auto 由解析器决定。"
    if probe.get("text_layer_pages", 0) > 0:
        return "txt", f"所选页中有 {probe['text_layer_pages']} 页带文本层（共 {probe['text_layer_chars']} 字符），auto 模式优先走文本抽取；扫描页/缺文本页会自动 OCR。"
    return "ocr", "所选页未检测到 PDF 文本层（扫描件），auto 模式会走 OCR。"


def build_parse_plan(
    *,
    task_id: str,
    filename: str,
    suffix: str,
    source_path: Path,
    tier: str,
    page_range: str | None,
    ocr_mode: str,
    size_bytes: int | None = None,
    backend: str = "mineru",
    postprocess: list[str] | None = None,
) -> dict[str, Any]:
    """生成解析执行方案（解析开始前写入 plan.json 并展示给用户）。"""
    from .backends import backend_label, describe_capabilities, get_backend, profile_capabilities, profile_degradations
    from .core.postprocess import postprocess_plan_block

    backend_id = (backend or "mineru").strip().lower() or "mineru"
    spec = get_backend(backend_id) or {
        "id": backend_id, "label": backend_label(backend_id), "description": "", "profiles": [],
        "available": False, "unavailable_reason": f"未知识别后端：{backend_id}", "configure_hint": "",
    }
    profile_info = next((p for p in spec.get("profiles") or [] if str(p.get("id")) == str(tier)), None)
    capabilities = profile_capabilities(backend_id, tier)
    degradations = profile_degradations(backend_id, tier)
    probe = probe_document(source_path, suffix, page_range)
    if backend_id == "mineru":
        tier_info = TIER_INFO.get(tier) or TIER_INFO["standard"]
        parse_mode_expected, mode_reason = expected_parse_mode(tier, ocr_mode, probe)
    else:
        tier_info = {
            "label": str((profile_info or {}).get("label") or f"{spec['label']} · {tier}"),
            "engines": [f"外部适配器（{spec['label']}，子进程 CLI）：{spec.get('description') or ''}"],
            "uses_vlm": bool((profile_info or {}).get("uses_vlm", True)),
            "uses_structure_model": False,
            "cell_path": str((profile_info or {}).get("cell_path") or ""),
            "description": str((profile_info or {}).get("description") or ""),
        }
        parse_mode_expected, mode_reason = "ocr", f"{spec['label']} 外部适配器识别（OCR/VL），不按 PDF 文本层自动分流；ocr_mode 仅作记录。"
    notes: list[str] = []
    if backend_id != "mineru":
        if not spec.get("available"):
            notes.append(f"识别后端当前不可用：{spec.get('unavailable_reason') or '未配置'}。{spec.get('configure_hint') or ''}".strip())
        else:
            notes.append(f"识别后端 {spec['label']} 通过外部适配器子进程执行，产出 output/ocr_ir.json（ocr-ir/1）后由工作台读入并校验。")
    if suffix != "pdf" and tier != "flash":
        if suffix in ("png", "jpg", "jpeg", "webp", "bmp", "gif", "tif", "tiff", "jp2"):
            notes.append("图片输入：按图片档位执行（flash 走 Flash OCR，其余档位按所选档位处理）。")
        else:
            notes.append("非 PDF/图片格式（Office/HTML/CSV/EPUB/OFD 等）：按仓库约定固定使用 Flash 原生解析。")
    if backend_id == "mineru":
        if tier in ("standard", "advanced"):
            notes.append("VLM 档表格默认只有整表 HTML；单元格叠加依赖输出目录中附加的 *table_cells*.json（若有）。")
        if tier == "basic":
            notes.append("basic 档的表格单元格坐标来自 UNet/LynxTSR 表结构模型，写入 extensions.mineru_table_cells（含单元格多边形与 OCR 识别分弱信号）。")
        if tier == "flash":
            notes.append("flash 档不产出单元格坐标。")
    requested_postprocess = [str(name) for name in (postprocess or []) if str(name)]
    postprocess_plan = postprocess_plan_block(requested_postprocess)
    if backend_id != "mineru" and requested_postprocess:
        notes.append("多页后处理（llm_aided）仅适用于 MinerU 后端；当前后端将忽略该开关。")
        postprocess_plan["enabled"] = False
        postprocess_plan["summary"] = f"{spec['label']} 后端不执行 MinerU 多页后处理（已忽略 {', '.join(requested_postprocess)}）"
    else:
        notes.append(f"多页后处理：{postprocess_plan['summary']}")
    page_desc = "全部页" if not page_range else page_range
    if probe.get("selected_labels"):
        page_desc = f"{page_desc}（实际 {probe['selected_labels']}）"
    plan: dict[str, Any] = {
        "kind": "parse",
        "task_id": task_id,
        "created_at": _now(),
        "backend": backend_id,
        "backend_label": spec["label"],
        "profile": tier,
        "capabilities": capabilities,
        "capability_badges": describe_capabilities(capabilities),
        "degradations": degradations,
        "input": {
            "filename": filename,
            "suffix": suffix,
            "size_bytes": size_bytes,
            "pdf_page_count": probe.get("page_count"),
            "selected_pages_1based": probe.get("selected_labels"),
            "pdf_text_layer_pages": probe.get("text_layer_pages"),
            "pdf_text_layer_chars": probe.get("text_layer_chars"),
            "scanned": probe.get("scanned"),
        },
        "requested": {"backend": backend_id, "tier": tier, "page_range": page_range or "", "ocr_mode": ocr_mode, "postprocess": requested_postprocess},
        "postprocess": postprocess_plan,
        "tier": tier,
        "tier_label": tier_info["label"],
        "engines": list(tier_info["engines"]),
        "uses_vlm": bool(tier_info["uses_vlm"]),
        "uses_structure_model": bool(tier_info["uses_structure_model"]),
        "page_range": page_desc,
        "ocr_mode": ocr_mode,
        "expected_parse_mode": parse_mode_expected,
        "parse_mode_reason": mode_reason,
        "cell_path": tier_info["cell_path"],
        "notes": notes,
        "outputs": [
            "output/ocr_ir.json（公共识别 IR ocr-ir/1）",
            "output/markdown.md",
            "output/middle_json.json（含 extensions.mineru_table_cells，若该档位产出；外部后端不产出）",
            "output/structured_content.json（MinerU 管线产物）",
            "output/images/（表格/公式/图表裁图，如有）",
            "plan.json（本方案）/ run_log.json（实际执行与耗时）/ task.log（进程日志）",
        ],
        "steps_plan": [
            {"step": "校验上传文件并保存副本", "expected": "扩展名/大小合法，复制到 input/"},
            (
                {"step": f"启动解析子进程（backend=mineru, tier={tier}, ocr_mode={ocr_mode}, pages={page_range or 'all'}）", "expected": f"预计 parse_mode={parse_mode_expected}"}
                if backend_id == "mineru"
                else {"step": f"启动外部适配器子进程（backend={backend_id}, profile={tier}, pages={page_range or 'all'}）", "expected": "写出 output/ocr_ir.json 并通过契约校验"}
            ),
            {"step": "写出 Markdown / Middle JSON / Structured Content / images", "expected": "ParseResult.save 产物（外部后端为 IR + 页面图）"},
            {"step": "加载单元格（middle_json 扩展 → 附加 *table_cells*.json → ocr_ir.json）", "expected": "按后端能力矩阵决定是否有单元格坐标"},
            {"step": "渲染原始页图并换算坐标（source transforms）", "expected": "生成页图缓存与 bbox 叠加"},
        ],
        "deviations": [],
    }
    if backend_id != "mineru":
        plan["adapter"] = {
            "env_var": "WORKBENCH_PADDLE_ADAPTER_CMD" if backend_id == "paddleocr_vl" else "",
            "available": bool(spec.get("available")),
            "reason": spec.get("unavailable_reason") or "",
            "command": spec.get("adapter_command") or "",
            "hint": spec.get("configure_hint") or "",
        }
    body = "\n".join(
        [
            f"任务 {task_id} · {filename}",
            f"识别后端：{spec['label']} · {tier_info['label']}（{'使用 VLM' if tier_info['uses_vlm'] else '不使用 VLM'}）",
            f"档位：{tier_info['label']}",
            f"页码：{page_desc}；OCR 模式：{ocr_mode} → 预计 {parse_mode_expected}",
            f"多页后处理：{postprocess_plan.get('summary') or '未开启'}",
            f"单元格来源：{tier_info['cell_path']}",
        ]
    )
    plan["summary"] = body
    plan["logic"] = PARSE_LOGIC
    return plan


def build_import_plan(
    *,
    task_id: str,
    filename: str,
    backend_id: str,
    backend_label: str,
    profile: str,
    capabilities: dict[str, Any],
    degradations: list[str],
    source_file: str,
    sha256: str,
    page_count: int,
    copied_pages: list[str],
    ir_stats: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """生成“导入已有 IR”任务的执行方案（plan.json）。"""
    from .backends import describe_capabilities

    stats = ir_stats or {}
    notes = [
        "本任务由本地 ocr_ir.json（ocr-ir/1）导入，不运行解析子进程；IR 已通过结构校验。",
        f"IR 来源：{source_file}（SHA-256 {sha256[:16] or '未提供'}…，{page_count} 页；复制页面图 {len(copied_pages)} 个）。",
    ]
    if not capabilities.get("cell_bbox"):
        notes.append("该后端不提供单元格级坐标（capabilities.cell_bbox=false）：仅启用块级定位、表格 HTML 只读浏览与块级复核。")
    plan: dict[str, Any] = {
        "kind": "import_ir",
        "task_id": task_id,
        "created_at": _now(),
        "backend": backend_id,
        "backend_label": backend_label,
        "profile": profile,
        "tier": profile,
        "tier_label": f"{backend_label} · {profile}",
        "capabilities": capabilities,
        "capability_badges": describe_capabilities(capabilities),
        "degradations": degradations,
        "requested": {"backend": backend_id, "tier": profile, "page_range": "", "ocr_mode": "import"},
        "input": {"filename": filename, "source_file": source_file, "sha256": sha256, "page_count": page_count},
        "engines": [f"导入已有 IR（{backend_label} {profile}，不重新识别）"],
        "uses_vlm": False,
        "uses_structure_model": False,
        "page_range": "全部页",
        "ocr_mode": "import",
        "expected_parse_mode": "import",
        "parse_mode_reason": "直接读取 ocr_ir.json，不执行解析。",
        "cell_path": "由 IR capabilities 决定：cell_bbox=true 时加载 table_cells，否则仅块级/表格 HTML。",
        "notes": notes,
        "ir": {"schema_version": "ocr-ir/1", "stats": stats, "copied_pages": copied_pages},
        "outputs": ["output/ocr_ir.json", "output/document_blocks.json", "output/markdown.md（若 IR doc 包含）", "plan.json / run_log.json"],
        "steps_plan": [
            {"step": "读取并校验 ocr_ir.json", "expected": "schema=ocr-ir/1，能力字段与内容一致"},
            {"step": "复制 IR、页面图与 images/ 到任务 output/", "expected": f"复制页面图 {len(copied_pages)} 个"},
            {"step": "按能力矩阵生成视图（单元格/内容块/页）", "expected": "cell_bbox=false 时仅块级定位与表格 HTML 只读浏览"},
        ],
        "deviations": [],
        "logic": PARSE_LOGIC,
    }
    plan["summary"] = "\n".join(
        [
            f"任务 {task_id} · {filename}",
            f"识别后端：{backend_label} · {profile}（导入已有 IR，不重新识别）",
            f"IR 统计：{stats.get('pages', page_count)} 页 · {stats.get('blocks', '?')} 块 · {stats.get('tables', '?')} 表 · {stats.get('table_cells', '?')} 单元格",
        ]
    )
    return plan


def _now() -> str:
    """当前 ISO 时间。"""
    from .core.util import now_iso

    return now_iso()


def compute_parse_deviations(plan: dict[str, Any], actual: dict[str, Any], cells_payload: dict[str, Any] | None) -> list[str]:
    """比较计划与实际执行，列出偏差及原因。"""
    deviations: list[str] = []
    planned_tier = plan.get("tier")
    actual_tier = actual.get("tier_actual")
    if actual_tier and planned_tier and actual_tier != planned_tier:
        deviations.append(f"实际档位为 {actual_tier}，与请求的 {planned_tier} 不一致（{actual.get('tier_note') or '解析器按文件类型/能力自动处理'}）。")
    expected_mode = plan.get("expected_parse_mode")
    actual_mode = actual.get("parse_mode")
    if expected_mode in ("txt", "ocr") and actual_mode and actual_mode != expected_mode:
        reason = "解析器根据实际文本层/页内容判定走了另一路径"
        if actual_mode == "ocr" and expected_mode == "txt":
            reason = "部分页缺少可用文本层，被判定为 OCR"
        deviations.append(f"计划 parse_mode={expected_mode}，实际={actual_mode}（{reason}）。")
    if cells_payload is not None:
        source = cells_payload.get("source")
        stats = cells_payload.get("stats") or {}
        if planned_tier == "basic" and not source:
            deviations.append(f"计划从 basic TSR 获取单元格坐标，但本次未产出单元格（表格数 {stats.get('table_count', 0)}；可能未识别到表格或表结构模型未返回几何）。")
        elif planned_tier == "basic" and source == "sidecar":
            deviations.append("计划从 middle_json.extensions.mineru_table_cells 读取单元格，实际来自附加的 *table_cells*.json。")
        elif planned_tier in ("standard", "advanced"):
            if source == "sidecar":
                files = "、".join(cells_payload.get("source_files") or ["table_cells.json"])
                deviations.append(f"VLM 档按设计不写 middle_json 扩展：单元格坐标 {stats.get('cell_count', 0)} 格来自附加产出 {files}（localized=false 的格已跳过）。")
            elif not source:
                deviations.append("VLM 档本次未产出附加 table_cells.json（可能所选页无表格、纯文本表跳过或表结构模型不可用）；仍可浏览整表 HTML 栅格。")
        elif planned_tier == "flash" and source:
            deviations.append(f"flash 档意外发现单元格来源：{source}。")
    return deviations


PROMPT_LOGIC = [
    {
        "title": "提示词模式的两条路径",
        "items": [
            "LLM 模式：把本次识别结果（表格单元格文本+行列号 → 表格 HTML → Markdown，含页图尺寸）按字符预算裁剪，连同你的提示词与目标结构示例/JSON Schema 发给 OpenAI 兼容 /chat/completions；系统提示词要求只输出严格 JSON，并逐字段附原文 quote。",
            "离线模板模式：不调用任何 LLM，用确定性标签/正则/表格映射（{{label:..}}、{{regex:..}}、{{table_rows}}、{{field:..}}）从识别结果取值；每个值直接来自识别文本并带来源单元格（provenance）。不理解语义，只做版式化抽取；对不上的字段留空并列在 unresolved。",
            "两种模式生成后都走同一套校验与复核：JSON 容错解析（去围栏/提取平衡括号/修尾逗号）→ JSON Schema 子集校验（失败时 LLM 模式带错误重试）→ 接地核验 → 复核页按绿/黄/红判定。",
        ],
    },
    {
        "title": "token 控制与引用核验",
        "items": [
            "上下文预算默认 12000 字符（约 5~6k token，按 2.2 字符/token 粗估），可在页面调整；始终保留文档信息与页图尺寸，优先保留单元格行列文本，其次表格 HTML，最后 Markdown，超出预算从后往前截断并在方案里标明。",
            "LLM 返回的每条 evidence.quote 都会被程序回查本次识别结果（单元格 → 表格 HTML → 文本块 → Markdown → PDF 文本层）；找不到引用的字段不会被标绿。",
            "LLM 自报的 uncertain 只是弱信号，记录并展示，不单独决定绿色；绿色判定依赖程序接地 + 独立来源交叉印证 + 规则校验（或人工确认）。",
        ],
    },
]

REVIEW_LOGIC = [
    {
        "title": "置信度分级定义（为什么不是模型自报分数）",
        "items": [
            "绿色（确定，✓）：主识别结果中接地成功（值能在单元格/表格 HTML/文本块/Markdown/PDF 文本层中原样或规范化找到，且不是过弱匹配），并且至少有 1 个独立来源印证：另一档位任务（不同模型）也找到相同值、或 PDF 文本层（OCR/VLM 结果对照嵌入式文本层）也找到、或结构化交叉抽取一致、或勾稽规则（金额+税额=价税合计等）通过且参与字段均已接地；同时无规则失败/冲突；或制单员已确认/修改。",
            "黄色（待复核，!）：只有单一来源、接地失败、LLM 引用未在识别结果中找到、值为布尔/不可接地类型，或证据不足以判绿；需要人工确认。",
            "红色（冲突/无效，✕）：字段缺失或为空、规则校验失败（格式/勾稽）、与其他来源冲突（参考任务同位置文本不一致、参考任务结构化结果不一致）、或制单员标记存疑。",
            "空单元格/无需复核（·）：空文本且参考来源同位置也为空，不计入绿黄红统计。",
            "模型的 OCR/VLM 置信度、logprob、LLM 自报不确定都只作弱证据展示，不能单独把字段标绿；当前 MinerU 输出未提供字段级置信度，复核不会依赖这些数字。",
        ],
    },
    {
        "title": "交叉校验用到的来源",
        "items": [
            "同一任务内部：单元格块文本 vs 表格 HTML 栅格文本（同源一致性检查，不算独立来源）；单元格文本 vs PDF 文本层（仅 OCR/VLM 解析模式下文本层才是独立来源，文本型解析自身就读文本层，不算独立）。",
            "跨任务：相同源文件（核对 SHA-256）的另一档位解析结果，如 standard VLM vs basic OCR；仅当档位或解析模式不同才算独立模型来源，同档位复跑不算独立。",
            "表格对比：按 bbox 配对表格；表格行列一致时按 (row,col,span) 逐格比较；网格行列不一致（如 VLM 28×13 vs TSR 37×10）时改为文本包含比较，避免把不同网格误报为冲突。",
            "结构化交叉抽取：若参考任务也生成了 structured.json，则按字段路径比较两边的值（数值按数值、日期按日期、其余宽松文本比较），不一致标红。",
            "非表格内容块：同页内容块按位置重叠（IoU/包含度，阈值 block_match_iou）+ 文本相似度对齐，一致才算独立印证，不一致/仅单侧列出明细；单元格块与参考单元格块/HTML 栅格按 bbox 与文本相似度对齐。",
        ],
    },
    {
        "title": "规则校验（可配置）",
        "items": [
            "规则集在 workbench/config/rules.json，可在复核页“规则配置”里编辑后用于本次复核（也可恢复默认）。",
            "字段规则：必填、正则模式（发票号码/运单号/箱号等）、日期格式、金额格式、中文大写金额格式。",
            "勾稽关系：金额 + 税额 = 价税合计；明细行合计 = 金额；大写金额 = 小写价税合计；字段相等。容差与规则可配置，结果按字段归档为通过/失败/跳过并写明原因。",
            "档案自动选择：按识别文本中匹配关键词选择 invoice/waybill/generic 档案，也可在页面手动指定。",
        ],
    },
    {
        "title": "人工确认闭环与已知误判场景",
        "items": [
            "制单员可对每个字段和单元格执行：确认（绿）、修改（绿，记录修改前后值）、标记存疑（红）、重置（回到自动判定）；每次操作记录复核人、备注与时间，保存在任务目录 review.json。",
            "“最终确认版”导出（structured_final.json）会把人工修改合并进结构化 JSON；自动判定结果不会被覆盖，便于追溯。",
            "可能误判的情况：① 扫描件且无另一档位结果、无文本层时，单一来源只能全标黄，需人工确认或增加参考任务；② 参考任务与主任务 OCR/VLM 文本差异较大时单元格会标红（属于需要人工核对，不一定代表主任务错误）；③ 勾稽规则通过只能说明数值之间自洽，不能证明取值正确；④ 数字/日期经过重新格式化后接地采用规范化匹配，极短或为 0 的数值匹配偏弱，会被降级为待复核；⑤ 人工修改后的 JSON 若再次改动，LLM 证据引用可能与新值不再对应，复核会以新值重新接地。",
        ],
    },
]
