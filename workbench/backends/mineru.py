"""MinerU 识别后端：走现有 runner 子进程（mineru.parser.parse），按档位给出能力矩阵。"""

from __future__ import annotations

from typing import Any

from .base import profile_descriptor

_BASE_CAPS: dict[str, Any] = {
    "block_bbox": True,
    "cell_bbox": True,
    "reading_order": True,
    "html_tables": True,
    # 块级版面检测分（PP-DocLayoutV4 score，弱信号；所有档位本地 layout 均产出）→ layout_only
    "confidence": "layout_only",
    "polygon": False,
    "page_image": True,
    "image_crops": True,
    "multi_page_postprocess": [],
    "chart_seal_default_image": True,
}

_FLASH_CAPS: dict[str, Any] = {**_BASE_CAPS, "cell_bbox": False, "confidence": "none"}
_BASIC_CAPS: dict[str, Any] = {**_BASE_CAPS, "polygon": True}

_FLASH_PATH = "无：flash 档不运行表格结构模型，不产出单元格坐标；表格以整表 HTML 或 Markdown 形式输出。"
_BASIC_PATH = "basic TSR 路径：表格结构模型（UNet/LynxTSR）逐格产出 bbox、多边形 polygon 与行列/跨度（OCR 识别分均值 confidence 弱信号）→ 换算为页内 [0,1] 归一化坐标 → 写入 Middle JSON 的 extensions.mineru_table_cells；块级 polygon 仍为 null（仅 bbox）。"
_VLM_PATH = "VLM 整表 HTML + 附加 table_cells.json（解析器在本机表结构模型可用时对表格裁图做单元格定位）；VLM HTML 单元格仅有 bbox（无 polygon）、无单元格识别置信度，块级仅 bbox；块级 layout score 见 extensions.mineru_block_scores（弱信号）。"

_PROFILES: list[dict[str, Any]] = [
    profile_descriptor(
        profile_id="flash",
        label="flash · 极速",
        description="不加载 AI 大模型，速度快；适合文字型 PDF、Office/HTML/CSV/EPUB 等原生格式与快速预览；默认不产出单元格坐标（flash OCR 模式若走表结构定位可产出 table_cells.json）。",
        capabilities=_FLASH_CAPS,
        uses_vlm=False,
        uses_structure_model=False,
        cell_path=_FLASH_PATH,
    ),
    profile_descriptor(
        profile_id="basic",
        label="basic · 中",
        description="ONNX 小模型（布局/OCR/公式/表格结构），不加载 VLM；速度快，表格有逐格坐标（含单元格多边形与 OCR 识别分弱信号）；块级置信度为版面检测分（弱信号）；块级 polygon 仍为 bbox（单元格多边形可用）。",
        capabilities=_BASIC_CAPS,
        uses_vlm=False,
        uses_structure_model=True,
        cell_path=_BASIC_PATH,
    ),
    profile_descriptor(
        profile_id="standard",
        label="standard · 高",
        description="ONNX 小模型（版面/OCR/公式）+ 本地 VLM（llama.cpp GGUF）直接输出文本与整表 HTML；表格单元格定位依赖附加 table_cells.json（仅 bbox，无 polygon）；块级置信度为版面检测分（弱信号）。",
        capabilities=_BASE_CAPS,
        uses_vlm=True,
        uses_structure_model=False,
        cell_path=_VLM_PATH,
    ),
    profile_descriptor(
        profile_id="advanced",
        label="advanced · 极高",
        description="复用 standard 模型并提高推理投入（xhigh），速度最慢，适合排版困难的页面；单元格仅 bbox、无 polygon。",
        capabilities=_BASE_CAPS,
        uses_vlm=True,
        uses_structure_model=False,
        cell_path=_VLM_PATH,
    ),
]

BACKEND_ID = "mineru"

DESCRIPTOR: dict[str, Any] = {
    "id": BACKEND_ID,
    "label": "MinerU",
    "description": "仓库内置 MinerU 解析管线（ONNX 小模型 / 本地 VLM），由 workbench.runner 子进程执行；支持 flash/basic/standard/advanced 四档。",
    "upload_supported": True,
    "available": True,
    "unavailable_reason": "",
    "configure_hint": "",
    "default_profile": "basic",
    "profiles": _PROFILES,
    "external": False,
}


def describe() -> dict[str, Any]:
    """返回 MinerU 后端描述（动态字段不缓存）。"""
    try:
        import mineru  # noqa: F401

        version = str(getattr(mineru, "__version__", "") or "")
        reason = ""
        available = True
    except Exception as exc:  # noqa: BLE001 - 环境缺失时明确标记不可用
        version = ""
        reason = f"无法导入 mineru 包：{type(exc).__name__}: {exc}"
        available = False
    desc = dict(DESCRIPTOR)
    desc["available"] = available
    desc["unavailable_reason"] = reason
    desc["version"] = version
    return desc
