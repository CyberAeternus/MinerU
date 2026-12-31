"""识别后端抽象：能力矩阵描述与降级规则。"""

from __future__ import annotations

from typing import Any

from ..core.ocr_ir import CONFIDENCE_LEVELS, normalize_capabilities

CAPABILITY_LABELS: dict[str, str] = {
    "block_bbox": "块级定位",
    "cell_bbox": "单元格级定位",
    "reading_order": "阅读顺序",
    "html_tables": "HTML 表格",
    "confidence": "置信度",
    "polygon": "多边形坐标",
    "page_image": "页图",
    "image_crops": "图像裁图",
    "multi_page_postprocess": "多页后处理",
    "chart_seal_default_image": "图表/印章默认图像",
}

CONFIDENCE_LABELS: dict[str, str] = {
    "full": "完整（字段/单元格）",
    "layout_only": "仅布局级弱置信度",
    "none": "无置信度",
}

MULTI_PAGE_LABELS: dict[str, str] = {
    "merge_tables": "跨页表格合并",
    "relevel_titles": "跨页标题层级重排",
}

_BADGE_ORDER = (
    "cell_bbox", "block_bbox", "reading_order", "html_tables", "confidence",
    "multi_page_postprocess", "polygon", "page_image", "image_crops", "chart_seal_default_image",
)


class BackendError(Exception):
    """后端不可用/配置错误/适配器执行失败。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def describe_capabilities(raw: Any) -> list[dict[str, Any]]:
    """把 capabilities 转为界面/方案用的能力徽标列表。"""
    caps = normalize_capabilities(raw)
    items: list[dict[str, Any]] = []
    for key in _BADGE_ORDER:
        label = CAPABILITY_LABELS.get(key, key)
        if key == "confidence":
            level = caps.get("confidence", "none")
            items.append(
                {
                    "key": key,
                    "label": label,
                    "enabled": level != "none",
                    "value": level,
                    "text": CONFIDENCE_LABELS.get(level, str(level)),
                }
            )
        elif key == "multi_page_postprocess":
            values = caps.get("multi_page_postprocess") or []
            items.append(
                {
                    "key": key,
                    "label": label,
                    "enabled": bool(values),
                    "value": values,
                    "text": "、".join(MULTI_PAGE_LABELS.get(str(v), str(v)) for v in values) if values else "不启用",
                }
            )
        else:
            enabled = bool(caps.get(key))
            if key == "polygon":
                text = "支持（多边形 polygon，缺省回退矩形 bbox）" if enabled else "不支持（统一矩形 bbox）"
            elif key == "chart_seal_default_image":
                text = "图表/印章按图像输出" if enabled else "不适用"
            else:
                text = "支持" if enabled else "不支持"
            items.append({"key": key, "label": label, "enabled": enabled, "value": enabled, "text": text})
    return items


def degradations_for(raw: Any) -> list[str]:
    """按能力矩阵给出预期降级项说明（用于执行方案与界面提示）。"""
    caps = normalize_capabilities(raw)
    items: list[str] = []
    if not caps.get("cell_bbox"):
        items.append(
            "不提供单元格级坐标：定位页隐藏/禁用单元格叠加与单元格浏览器，表格只读整表 HTML；"
            "单元格复核停用；页面改为块级定位（含表格块区域与非表格内容块），块级复核、提示词结构化与下载继续可用。"
        )
    if not caps.get("block_bbox"):
        items.append("不提供块级 bbox：页面无法叠加定位，仅可浏览文本列表与表格 HTML。")
    if not caps.get("reading_order"):
        items.append("不提供阅读顺序：块按后端原始顺序展示，order 字段不可依赖。")
    if not caps.get("html_tables"):
        items.append("不提供 HTML 表格：表格仅以纯文本栅格只读浏览，跨后端表格对比退化为文本包含比较。")
    conf = caps.get("confidence")
    if conf == "none":
        items.append("不提供置信度：复核不依赖任何置信度数字，模型置信度仅按“无”展示。")
    elif conf == "layout_only":
        items.append("仅提供布局级弱置信度（confidence=layout_only）：只作弱信号展示，不作为校准置信度，不参与绿/黄/红判定。")
    elif conf == "full":
        items.append("提供字段/单元格置信度：仍只作弱证据，不单独决定绿色判定。")
    if caps.get("polygon") is False:
        items.append("多边形坐标不支持：统一使用矩形 bbox（polygon 字段为 null）。")
    if not caps.get("page_image"):
        items.append("无页图：无法在页面上叠加定位，仅浏览文本/表格与下载。")
    if not caps.get("image_crops"):
        items.append("无图像裁图：images/ 与内容块缩略图不可用。")
    if caps.get("chart_seal_default_image"):
        items.append("图表/印章默认按图像块处理（不做文字结构化，仅可浏览图像与 OCR 文本）。")
    return items


def profile_descriptor(
    *,
    profile_id: str,
    label: str,
    description: str,
    capabilities: Any,
    uses_vlm: bool = False,
    uses_structure_model: bool = False,
    cell_path: str = "",
) -> dict[str, Any]:
    """构造后端档位描述（含能力矩阵、降级说明与徽标）。"""
    caps = normalize_capabilities(capabilities)
    return {
        "id": profile_id,
        "label": label,
        "description": description,
        "capabilities": caps,
        "capability_badges": describe_capabilities(caps),
        "degradations": degradations_for(caps),
        "uses_vlm": bool(uses_vlm),
        "uses_structure_model": bool(uses_structure_model),
        "cell_path": cell_path,
    }


def confidence_level(raw: Any) -> str:
    """读取并校验置信度级别。"""
    caps = normalize_capabilities(raw)
    level = caps.get("confidence", "none")
    return level if level in CONFIDENCE_LEVELS else "none"
