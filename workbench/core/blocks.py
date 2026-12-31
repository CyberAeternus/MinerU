"""非表格内容块：把 Middle JSON 中 text / doc_title / header / footer / page_number /
list / image(seal) / equation / table_caption / table_footnote 等统一为独立可定位块。

输出为附加文件 `output/document_blocks.json`（不修改 middle_json 与原输出）；
表格单元格仍由 `table_cells` 路径处理，页面统一称「内容块 / 单元格」两类。
"""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path
from typing import Any

from .pages import project_bbox_to_source, source_transforms
from .util import atomic_write_json, normalize_bbox, normalize_exact, now_iso

DOCUMENT_BLOCKS_FILE = "document_blocks.json"
DOCUMENT_BLOCKS_SCHEMA = "workbench.document_blocks"
DOCUMENT_BLOCKS_VERSION = 1

TABLE_CHILD_TYPES = ("table_caption", "table_footnote")
IMAGE_CHILD_TYPES = ("image_body",)
IMAGE_LIKE_TYPES = ("image", "chart", "seal")

BLOCK_TYPE_LABELS: dict[str, str] = {
    "text": "文本",
    "paragraph": "段落",
    "title": "标题",
    "doc_title": "文档标题",
    "header": "页眉",
    "footer": "页脚",
    "page_number": "页码",
    "list": "列表",
    "code": "代码",
    "image": "图片",
    "seal": "印章",
    "chart": "图表",
    "equation": "公式",
    "interline_equation": "行间公式",
    "table_caption": "表题",
    "table_footnote": "表注",
    "caption": "题注",
    "footnote": "脚注",
}


def block_type_label(block_type: str | None, sub_type: str | None = None) -> str:
    """返回内容块类型的中文标签（印章等 sub_type 优先）。"""
    if sub_type == "seal":
        return "印章"
    base = BLOCK_TYPE_LABELS.get(str(block_type or ""), str(block_type or "未知"))
    if sub_type:
        return f"{base}（{sub_type}）"
    return base


def _node_text(node: Any) -> str:
    """递归提取内容节点文本：文本原样、公式包 $...$、列表换行。"""
    if node is None:
        return ""
    if isinstance(node, str):
        return node.strip()
    if isinstance(node, list):
        parts = [_node_text(item) for item in node]
        return " ".join(p for p in parts if p)
    if not isinstance(node, dict):
        return ""
    ntype = str(node.get("type") or "")
    content = node.get("content")
    if ntype in ("equation", "inline_equation", "interline_equation"):
        if isinstance(content, str):
            return f"${content.strip()}$"
    if ntype == "list" and isinstance(content, list):
        lines: list[str] = []
        for item in content:
            text = _node_text(item)
            if text:
                lines.append(f"- {text}")
        return "\n".join(lines)
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts = []
        for child in content:
            if isinstance(child, dict) and child.get("type") in ("table_body", "image_body"):
                continue
            text = _node_text(child)
            if text:
                parts.append(text)
        return " ".join(parts)
    if isinstance(content, dict):
        return _node_text(content)
    return ""


def _content_text(content: Any) -> str:
    """提取块 content 的纯文本（兼容字符串、span 数组、嵌套列表）。"""
    if isinstance(content, str):
        return normalize_exact(content)
    if isinstance(content, (list, dict)):
        return normalize_exact(_node_text(content))
    return ""


def _image_body_info(block: dict[str, Any]) -> tuple[str, str]:
    """提取 image 块的 image_path 与 OCR 文本。"""
    image_path = ""
    text = ""
    content = block.get("content")
    children = content if isinstance(content, list) else [content] if isinstance(content, dict) else []
    for child in children:
        if isinstance(child, dict) and child.get("type") in IMAGE_CHILD_TYPES:
            image_path = str(child.get("image_path") or "")
            inner = child.get("content")
            text = normalize_exact(inner) if isinstance(inner, str) else _content_text(inner)
            break
    if not image_path and isinstance(content, str):
        text = normalize_exact(content)
    return image_path, text


def block_content_text(block: dict[str, Any]) -> str:
    """提取任意 Middle JSON 块 content 的纯文本（公式保留 $...$，列表换行，跳过表格/图像子体）。"""
    content = block.get("content")
    if isinstance(content, list):
        parts: list[str] = []
        for child in content:
            if isinstance(child, dict) and child.get("type") in ("table_body", "image_body"):
                continue
            child_text = _node_text(child)
            if child_text:
                parts.append(child_text)
        return normalize_exact(" ".join(parts))
    if isinstance(content, (str, dict)):
        return normalize_exact(_node_text(content))
    return ""


def block_image_info(block: dict[str, Any]) -> tuple[str, str]:
    """提取图像类块的 (image_path, OCR 文本)。"""
    return _image_body_info(block)


def _project_bbox(bbox: list[float] | None, matrix: Any) -> list[float] | None:
    """按页面逆变换把布局坐标投影回原文页坐标；无变换时返回原 bbox。"""
    if bbox is None:
        return None
    if matrix is None:
        return list(bbox)
    projected = project_bbox_to_source(bbox, matrix)
    return projected if projected is not None else None


def extract_document_blocks(middle_json: dict[str, Any] | None, *, transforms: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """从 Middle JSON 提取全部非表格内容块（含表格的 caption/footnote 子块与 image 块）。"""
    if not isinstance(middle_json, dict):
        return []
    transforms = transforms if transforms is not None else source_transforms(middle_json)
    blocks: list[dict[str, Any]] = []
    used_ids: set[str] = set()
    fallback_counter = 0

    def add_block(
        *,
        page_idx: int,
        btype: str,
        sub_type: str | None,
        index: Any,
        bbox_raw: Any,
        text: str,
        image_path: str = "",
        level: Any = None,
        parent_table_index: Any = None,
        origin: str = "middle_json",
        continues_prev: bool = False,
    ) -> None:
        nonlocal fallback_counter
        fallback_counter += 1
        bbox = normalize_bbox(bbox_raw)
        matrix = transforms.get(str(page_idx)) if isinstance(transforms, dict) else None
        source_bbox = _project_bbox(bbox, matrix) if bbox is not None else None
        raw_id = f"p{page_idx}-b{index}" if index is not None else f"p{page_idx}-b{fallback_counter}"
        block_id = raw_id
        suffix = 2
        while block_id in used_ids:
            block_id = f"{raw_id}-{suffix}"
            suffix += 1
        used_ids.add(block_id)
        clean_text = normalize_exact(text)
        blocks.append(
            {
                "block_id": block_id,
                "page_idx": page_idx,
                "type": btype,
                "sub_type": sub_type,
                "type_label": block_type_label(btype, sub_type),
                "index": index,
                "parent_table_index": parent_table_index,
                "bbox": bbox,
                "source_bbox": source_bbox,
                "has_bbox": bbox is not None,
                "text": clean_text,
                "image_path": image_path or "",
                "level": level,
                "origin": origin,
                "chars": len(clean_text),
                "continues_prev": bool(continues_prev),
            }
        )

    for page in middle_json.get("pages") or []:
        if not isinstance(page, dict):
            continue
        page_idx = int(page.get("page_idx", 0) or 0)
        for block in page.get("blocks") or []:
            if not isinstance(block, dict):
                continue
            btype = str(block.get("type") or "unknown")
            if btype == "table":
                # 表格本身交给 table_cells；只把表题/表注提升为独立内容块
                content = block.get("content")
                for child in content if isinstance(content, list) else []:
                    if isinstance(child, dict) and child.get("type") in TABLE_CHILD_TYPES:
                        add_block(
                            page_idx=page_idx,
                            btype=str(child.get("type")),
                            sub_type=None,
                            index=child.get("index"),
                            bbox_raw=child.get("bbox"),
                            text=_content_text(child.get("content")),
                            parent_table_index=block.get("index"),
                            origin="table_child",
                        )
                continue
            if btype in ("table_body", "image_body"):
                continue
            if btype in IMAGE_LIKE_TYPES:
                image_path, text = _image_body_info(block)
                add_block(
                    page_idx=page_idx,
                    btype=btype,
                    sub_type=block.get("sub_type"),
                    index=block.get("index"),
                    bbox_raw=block.get("bbox"),
                    text=text,
                    image_path=image_path,
                    level=block.get("level"),
                    origin="middle_json",
                    continues_prev=bool(block.get("continues_prev")),
                )
                continue
            text = ""
            content = block.get("content")
            if isinstance(content, list):
                parts: list[str] = []
                for child in content:
                    if isinstance(child, dict) and child.get("type") in ("table_body", "image_body"):
                        continue
                    child_text = _node_text(child)
                    if child_text:
                        parts.append(child_text)
                text = " ".join(parts)
            elif isinstance(content, (str, dict)):
                text = _node_text(content)
            add_block(
                page_idx=page_idx,
                btype=btype,
                sub_type=block.get("sub_type"),
                index=block.get("index"),
                bbox_raw=block.get("bbox"),
                text=text,
                image_path="",
                level=block.get("level"),
                origin="middle_json",
                continues_prev=bool(block.get("continues_prev")),
            )
    _attach_block_scores(blocks, middle_json)
    return blocks


def _attach_block_scores(blocks: list[dict[str, Any]], middle_json: dict[str, Any] | None) -> None:
    """把 middle_json.extensions.mineru_block_scores（版面检测分，弱信号）按页+bbox 挂到内容块。"""
    if not isinstance(middle_json, dict):
        return
    extensions = middle_json.get("extensions") if isinstance(middle_json.get("extensions"), dict) else {}
    entries = extensions.get("mineru_block_scores")
    if not isinstance(entries, list) or not blocks:
        return
    by_page: dict[int, list[dict[str, Any]]] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        try:
            page_idx = int(entry.get("page_idx", -1))
        except (TypeError, ValueError):
            continue
        score = entry.get("score")
        if not isinstance(score, (int, float)) or isinstance(score, bool):
            continue
        ebbox = normalize_bbox(entry.get("bbox"))
        if ebbox is None:
            continue
        by_page.setdefault(page_idx, []).append({"bbox": ebbox, "score": float(score), "source": str(entry.get("source") or "layout_model")})
    if not by_page:
        return
    for block in blocks:
        candidates = by_page.get(int(block.get("page_idx", 0) or 0))
        bbox = block.get("bbox")
        if not candidates or bbox is None:
            continue
        best = None
        best_diff = 1e9
        for entry in candidates:
            diff = max(abs(float(a) - float(b)) for a, b in zip(entry["bbox"], bbox))
            if diff <= 0.02 and diff < best_diff:
                best_diff = diff
                best = entry
        if best is not None:
            block["confidence"] = round(max(0.0, min(1.0, float(best["score"]))), 4)
            block["confidence_source"] = best["source"]


def summarize_blocks(blocks: list[dict[str, Any]]) -> dict[str, Any]:
    """统计内容块数量、类型分布、有无文本/bbox。"""
    by_type: Counter[str] = Counter()
    by_type_label: dict[str, str] = {}
    for block in blocks:
        key = str(block.get("type") or "unknown")
        if block.get("sub_type") == "seal":
            key = "seal"
        by_type[key] += 1
        by_type_label[key] = block_type_label(block.get("type"), block.get("sub_type"))
    return {
        "block_count": len(blocks),
        "text_blocks": sum(1 for b in blocks if (b.get("text") or "").strip()),
        "image_blocks": sum(1 for b in blocks if b.get("type") in IMAGE_LIKE_TYPES),
        "table_child_blocks": sum(1 for b in blocks if b.get("origin") == "table_child"),
        "without_bbox": sum(1 for b in blocks if not b.get("bbox")),
        "without_text": sum(1 for b in blocks if not (b.get("text") or "").strip()),
        "by_type": dict(sorted(by_type.items(), key=lambda kv: (-kv[1], kv[0]))),
        "by_type_label": by_type_label,
    }


def build_document_blocks_payload(
    task_id: str,
    middle_json: dict[str, Any] | None,
    *,
    generated_at: str | None = None,
) -> dict[str, Any]:
    """构造 document_blocks.json 内容。"""
    blocks = extract_document_blocks(middle_json)
    return {
        "schema": DOCUMENT_BLOCKS_SCHEMA,
        "version": DOCUMENT_BLOCKS_VERSION,
        "task_id": task_id,
        "generated_at": generated_at or now_iso(),
        "source": "middle_json",
        "description": "非表格内容块（text/doc_title/header/page_number/list/image/seal/equation/table_caption/table_footnote 等），附加产出，不修改 middle_json/原输出。",
        "coordinate_system": "bbox 为 [0,1] 归一化页内坐标（矫正页为矫正后坐标）；source_bbox 为按 mineru_source_transforms 投影回原文页的坐标（无变换时同 bbox）。",
        "stats": summarize_blocks(blocks),
        "blocks": blocks,
    }


def document_blocks_path(task_dir: Path) -> Path:
    """任务输出目录下 document_blocks.json 路径。"""
    return task_dir / "output" / DOCUMENT_BLOCKS_FILE


def write_document_blocks(task_dir: Path, task_id: str, middle_json: dict[str, Any] | None, *, force: bool = False) -> dict[str, Any]:
    """写出 output/document_blocks.json（附加产出）；返回 payload。"""
    payload = build_document_blocks_payload(task_id, middle_json)
    path = document_blocks_path(task_dir)
    if force or not path.is_file():
        try:
            atomic_write_json(path, payload)
        except OSError:
            pass
    return payload


def load_or_build_document_blocks(task_dir: Path, task_id: str, middle_json: dict[str, Any] | None, *, refresh: bool = False) -> dict[str, Any]:
    """读取已写出的 document_blocks.json；不存在或要求刷新时从 middle_json 重建并写出。"""
    path = document_blocks_path(task_dir)
    if not refresh and path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = None
        if isinstance(data, dict) and data.get("schema") == DOCUMENT_BLOCKS_SCHEMA and isinstance(data.get("blocks"), list):
            if data.get("task_id") == task_id:
                return data
            data["task_id"] = task_id
            return data
    return write_document_blocks(task_dir, task_id, middle_json, force=True)
