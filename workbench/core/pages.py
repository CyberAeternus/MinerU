"""页面图像渲染、页索引映射与 bbox 叠加图（供预览和留档核对）。"""

from __future__ import annotations

import io
import math
import threading
from pathlib import Path
from typing import Any

from .cells import load_cells, load_middle_json
from .util import atomic_write_bytes, read_json_file

RENDER_SCALE = 2.0  # 144 DPI，与 issue3 核对图一致
_PAGE_LOCK = threading.Lock()

STATUS_COLORS: dict[str, tuple[int, int, int]] = {
    "green": (22, 163, 74),
    "yellow": (217, 119, 6),
    "red": (220, 38, 38),
    "neutral": (37, 99, 235),
}
TABLE_COLORS = [(37, 99, 235), (124, 58, 237), (13, 148, 136), (219, 39, 119), (202, 138, 4), (71, 85, 105)]
STATUS_LABELS = {"green": "OK", "yellow": "?", "red": "!", "neutral": ""}


def pdf_page_indices(pdf_path: str | Path, page_range: str | None) -> list[int]:
    """按页范围计算 0-based 原始 PDF 页索引列表；page_range 为空表示全部页。"""
    import docvortex.document.pdf  # noqa: F401 - 先加载公共 PDF 包再取锁
    import pypdfium2 as pdfium
    from docvortex.document.pdf.pdfium import pdfium_guard

    with pdfium_guard():
        document = pdfium.PdfDocument(str(pdf_path))
        try:
            count = len(document)
        finally:
            document.close()
    if count <= 0:
        return []
    raw = (page_range or "").strip()
    if not raw or raw.lower() == "all":
        return list(range(count))
    from mineru.parser.page_range import parse_page_range

    try:
        indices = parse_page_range(raw, count)
    except Exception:  # noqa: BLE001 - 范围非法时交给解析阶段报错，这里退回全部页
        return list(range(count))
    return indices


def read_pdf_page_summary(pdf_path: str | Path) -> list[dict[str, Any]]:
    """读取 PDF 每页原始尺寸与旋转角（不保留任何 PDFium 对象）。"""
    import docvortex.document.pdf  # noqa: F401
    import pypdfium2 as pdfium
    from docvortex.document.pdf.pdfium import pdfium_guard

    pages: list[dict[str, Any]] = []
    try:
        with pdfium_guard():
            document = pdfium.PdfDocument(str(pdf_path))
            try:
                for index in range(len(document)):
                    page = document[index]
                    try:
                        width, height = page.get_size()
                        rotation = int(page.get_rotation())
                    finally:
                        page.close()
                    pages.append({"width_pt": round(width, 1), "height_pt": round(height, 1), "rotation": rotation})
            finally:
                document.close()
    except Exception:  # noqa: BLE001 - 损坏 PDF 由解析阶段给出明确错误
        return []
    return pages


def extract_pdf_text_layer(pdf_path: str | Path) -> list[str]:
    """提取 PDF 自带文本层（每页一段，按中间页序对应的 PDF 页）；无文本层返回空串。"""
    import docvortex.document.pdf  # noqa: F401
    import pypdfium2 as pdfium
    from docvortex.document.pdf.pdfium import pdfium_guard

    texts: list[str] = []
    try:
        with pdfium_guard():
            document = pdfium.PdfDocument(str(pdf_path))
            try:
                for index in range(len(document)):
                    page = document[index]
                    try:
                        textpage = page.get_textpage()
                        try:
                            texts.append(textpage.get_text_range() or "")
                        finally:
                            textpage.close()
                    finally:
                        page.close()
            finally:
                document.close()
    except Exception:  # noqa: BLE001
        return []
    return texts


def source_transforms(middle_json: dict[str, Any] | None) -> dict[str, Any]:
    """读取 Middle JSON 的原文逆变换表（key 为字符串页号）。"""
    if not isinstance(middle_json, dict):
        return {}
    ext = middle_json.get("extensions")
    if not isinstance(ext, dict):
        return {}
    transforms = ext.get("mineru_source_transforms")
    return transforms if isinstance(transforms, dict) else {}


def _normalize_matrix(matrix: Any) -> list[list[float]] | None:
    """校验 3x3 逆变换矩阵。"""
    if not isinstance(matrix, (list, tuple)) or len(matrix) != 3:
        return None
    rows: list[list[float]] = []
    try:
        for row in matrix:
            if not isinstance(row, (list, tuple)) or len(row) != 3:
                return None
            rows.append([float(v) for v in row])
    except (TypeError, ValueError):
        return None
    if any(not math.isfinite(v) for r in rows for v in r):
        return None
    return rows


def project_bbox_to_source(bbox: list[float], matrix: Any) -> list[float] | None:
    """把矫正坐标系的归一化 bbox 投影回原文页面坐标（与 source_geometry._source_bbox 同规则）。"""
    parsed = _normalize_matrix(matrix)
    if parsed is None:
        return list(bbox)
    try:
        from mineru.integrations.source_geometry import _source_bbox

        projected = _source_bbox(bbox, parsed)  # type: ignore[arg-type]
        if projected is None:
            return None
        return [float(v) for v in projected]
    except Exception:  # noqa: BLE001 - 回退到本地同规则实现
        pass
    (a, b, c), (d, e, f), (g, h, i) = parsed
    left, top, right, bottom = 1.0, 1.0, 0.0, 0.0
    for x in (bbox[0], bbox[2]):
        for y in (bbox[1], bbox[3]):
            z = g * x + h * y + i
            if z <= 1e-6:
                return None
            u, v = (a * x + b * y + c) / z, (d * x + e * y + f) / z
            if not math.isfinite(u) or not math.isfinite(v):
                return None
            left, top = min(left, u), min(top, v)
            right, bottom = max(right, u), max(bottom, v)
    left, top = max(0.0, left), max(0.0, top)
    right, bottom = min(1.0, right), min(1.0, bottom)
    if left >= right or top >= bottom:
        return None
    return [left, top, right, bottom]


def project_polygon_to_source(polygon: Any, matrix: Any) -> list[list[float]] | None:
    """把矫正坐标系的多边形顶点投影回原文页面坐标（逐点透视投影并裁剪到 [0,1]）。"""
    if not isinstance(polygon, (list, tuple)) or len(polygon) < 3:
        return None
    parsed = _normalize_matrix(matrix)
    if parsed is None:
        points = []
        for item in polygon:
            if not isinstance(item, (list, tuple)) or len(item) < 2:
                return None
            x, y = float(item[0]), float(item[1])
            if not (math.isfinite(x) and math.isfinite(y)):
                return None
            points.append([round(min(1.0, max(0.0, x)), 4), round(min(1.0, max(0.0, y)), 4)])
        return points
    (a, b, c), (d, e, f), (g, h, i) = parsed
    points: list[list[float]] = []
    for item in polygon:
        if not isinstance(item, (list, tuple)) or len(item) < 2:
            return None
        x, y = float(item[0]), float(item[1])
        z = g * x + h * y + i
        if abs(z) <= 1e-6:
            return None
        u, v = (a * x + b * y + c) / z, (d * x + e * y + f) / z
        if not (math.isfinite(u) and math.isfinite(v)):
            return None
        points.append([round(min(1.0, max(0.0, u)), 4), round(min(1.0, max(0.0, v)), 4)])
    return points if len(points) >= 3 else None


def project_cells_payload(cells_payload: dict[str, Any], middle_json: dict[str, Any] | None) -> dict[str, Any]:
    """为单元格和表格补充 source_bbox（原文页坐标），并同步投影单元格多边形，不改动原始 bbox。"""
    transforms = source_transforms(middle_json)

    def project(page_idx: int, bbox: list[float] | None) -> list[float] | None:
        if bbox is None:
            return None
        matrix = transforms.get(str(page_idx))
        if matrix is None:
            return list(bbox)
        return project_bbox_to_source(bbox, matrix)

    for cell in cells_payload.get("cells", []):
        cell["source_bbox"] = project(cell["page_idx"], cell.get("bbox"))
        raw_polygon = cell.get("polygon")
        matrix = transforms.get(str(cell["page_idx"]))
        if raw_polygon is not None and matrix is not None:
            projected_polygon = project_polygon_to_source(raw_polygon, matrix)
            cell["layout_polygon"] = raw_polygon
            cell["polygon"] = projected_polygon
    for table in cells_payload.get("tables", []):
        table["source_bbox"] = project(table["page_idx"], table.get("bbox"))
    return cells_payload


def _layout_size(middle_json: dict[str, Any] | None) -> dict[int, tuple[float, float]]:
    """读取 docvortex_layout 中每页的矫正后尺寸（pt）。"""
    sizes: dict[int, tuple[float, float]] = {}
    if not isinstance(middle_json, dict):
        return sizes
    ext = middle_json.get("extensions") or {}
    layout = ext.get("docvortex_layout") if isinstance(ext, dict) else None
    if not isinstance(layout, dict):
        return sizes
    for page in layout.get("pages") or []:
        if isinstance(page, dict) and page.get("page_idx") is not None:
            try:
                sizes[int(page["page_idx"])] = (float(page.get("width_pt") or 0), float(page.get("height_pt") or 0))
            except (TypeError, ValueError):
                continue
    return sizes


def _pdf_page_sizes(pdf_path: Path) -> list[dict[str, Any]]:
    """缓存读取 PDF 每页尺寸/旋转。"""
    return read_pdf_page_summary(pdf_path)


def page_metas(task_dir: Path, task_meta: dict[str, Any], middle_json: dict[str, Any] | None) -> list[dict[str, Any]]:
    """构建每页预览元数据：页图来源、尺寸、是否有逆变换。"""
    source_path = Path(task_meta.get("source_path") or "")
    suffix = str(task_meta.get("file_suffix") or source_path.suffix.lstrip(".")).lower()
    transforms = source_transforms(middle_json)
    layout_sizes = _layout_size(middle_json)
    pages = (middle_json or {}).get("pages") or []
    page_indices = [int(p.get("page_idx", i)) for i, p in enumerate(pages) if isinstance(p, dict)]
    if not page_indices:
        page_indices = [0]

    pdf_indices: list[int] = []
    pdf_summary: list[dict[str, Any]] = []
    if suffix == "pdf" and source_path.exists():
        pdf_indices = pdf_page_indices(source_path, task_meta.get("page_range") or "")
        pdf_summary = _pdf_page_sizes(source_path)

    image_size: tuple[int, int] | None = None
    if suffix != "pdf" and source_path.exists():
        try:
            from PIL import Image

            with Image.open(source_path) as img:
                image_size = (int(img.width), int(img.height))
        except Exception:  # noqa: BLE001
            image_size = None

    metas: list[dict[str, Any]] = []
    for order, page_idx in enumerate(page_indices):
        pdf_page_index: int | None = None
        render_kind = "none"
        px_w = px_h = 0
        rotation = 0
        if suffix == "pdf" and pdf_indices:
            pdf_page_index = pdf_indices[order] if order < len(pdf_indices) else page_idx
            render_kind = "pdf"
            if 0 <= pdf_page_index < len(pdf_summary):
                info = pdf_summary[pdf_page_index]
                rotation = int(info.get("rotation") or 0)
                width_pt, height_pt = info["width_pt"], info["height_pt"]
                if rotation in (90, 270):
                    width_pt, height_pt = height_pt, width_pt
                px_w, px_h = round(width_pt * RENDER_SCALE), round(height_pt * RENDER_SCALE)
        elif image_size is not None and order == 0:
            render_kind = "image"
            px_w, px_h = image_size
        lay_w, lay_h = layout_sizes.get(page_idx, (0.0, 0.0))
        matrix = transforms.get(str(page_idx))
        metas.append(
            {
                "page_idx": page_idx,
                "pdf_page_index": pdf_page_index,
                "render_kind": render_kind,
                "image_url": f"/api/tasks/{task_meta.get('id')}/pages/{page_idx}/image" if render_kind != "none" else None,
                "px_w": px_w,
                "px_h": px_h,
                "rotation": rotation,
                "layout_width_pt": lay_w,
                "layout_height_pt": lay_h,
                "has_transform": matrix is not None,
                "transform": matrix,
                "has_text_layer": False,
                "text_layer_chars": 0,
            }
        )
    return metas


def render_page_image(task_dir: Path, task_meta: dict[str, Any], page_idx: int) -> bytes | None:
    """返回指定页的 PNG 字节（首选缓存）；无法渲染返回 None。

    IR 任务（非 MinerU 后端或导入的 IR）优先读取 output/ocr_ir.json 的 pages[].image。
    """
    cache_path = task_dir / "pages" / f"page_{page_idx}.png"
    if cache_path.exists() and cache_path.stat().st_size > 0:
        try:
            return cache_path.read_bytes()
        except OSError:
            pass
    backend = str((task_meta or {}).get("backend") or "mineru")
    if backend != "mineru" or bool((task_meta or {}).get("ir_import")):
        try:
            from .ir_artifacts import read_ir_page_image

            data = read_ir_page_image(task_dir, page_idx)
        except Exception:  # noqa: BLE001 - IR 页图读取失败按无页图处理
            data = None
        if data:
            return data
        return None
    source_path = Path(task_meta.get("source_path") or "")
    if not source_path.exists():
        return None
    suffix = str(task_meta.get("file_suffix") or source_path.suffix.lstrip(".")).lower()
    data: bytes | None = None
    if suffix == "pdf":
        pdf_indices = pdf_page_indices(source_path, task_meta.get("page_range") or "")
        order = _page_order(task_meta, page_idx)
        if order is None or order >= len(pdf_indices):
            return None
        pdf_index = pdf_indices[order]
        import docvortex.document.pdf  # noqa: F401
        import pypdfium2 as pdfium
        from docvortex.document.pdf.pdfium import pdfium_guard

        with _PAGE_LOCK:
            with pdfium_guard():
                document = pdfium.PdfDocument(str(source_path))
                try:
                    page = document[pdf_index]
                    try:
                        pil_image = page.render(scale=RENDER_SCALE).to_pil().convert("RGB")
                    finally:
                        page.close()
                finally:
                    document.close()
        buffer = io.BytesIO()
        pil_image.save(buffer, format="PNG", optimize=True)
        data = buffer.getvalue()
    else:
        try:
            from PIL import Image

            with Image.open(source_path) as img:
                converted = img.convert("RGB")
                buffer = io.BytesIO()
                converted.save(buffer, format="PNG")
                data = buffer.getvalue()
        except Exception:  # noqa: BLE001
            return None
    if data:
        atomic_write_bytes(cache_path, data)
    return data


def _page_order(task_meta: dict[str, Any], page_idx: int) -> int | None:
    """把 Middle JSON 的 page_idx 换算为输出页序（选页后通常与顺序一致）。"""
    out_pages = task_meta.get("page_indices")
    if isinstance(out_pages, list) and page_idx in out_pages:
        return out_pages.index(page_idx)
    return page_idx if page_idx >= 0 else None


# ---------------------------------------------------------------------------
# 叠加图渲染（服务端留档 / 下载）
# ---------------------------------------------------------------------------


def _dashed_line(draw: Any, a: tuple[float, float], b: tuple[float, float], color: tuple[int, int, int], width: int, dash: int = 10, gap: int = 6) -> None:
    """在两点之间画虚线。"""
    ax, ay = a
    bx, by = b
    length = math.hypot(bx - ax, by - ay)
    if length <= 0:
        return
    pos = 0.0
    while pos < length:
        end = min(pos + dash, length)
        t0, t1 = pos / length, end / length
        draw.line(
            [(ax + (bx - ax) * t0, ay + (by - ay) * t0), (ax + (bx - ax) * t1, ay + (by - ay) * t1)],
            fill=color,
            width=width,
        )
        pos += dash + gap


def _dashed_rect(draw: Any, box: list[float], color: tuple[int, int, int], width: int, dash: int = 10, gap: int = 6) -> None:
    """在 PIL 图上绘制虚线矩形。"""
    x0, y0, x1, y1 = box
    steps = [((x0, y0), (x1, y0)), ((x1, y0), (x1, y1)), ((x1, y1), (x0, y1)), ((x0, y1), (x0, y0))]
    for a, b in steps:
        _dashed_line(draw, a, b, color, width, dash, gap)


def _polygon_pixels(polygon: Any, width: int, height: int) -> list[tuple[float, float]] | None:
    """把归一化 polygon（[[x,y],...] 或 [{x,y},...]）换算为页图像素点；非法返回 None。"""
    if not isinstance(polygon, (list, tuple)) or len(polygon) < 3:
        return None
    points: list[tuple[float, float]] = []
    for item in polygon:
        if isinstance(item, (list, tuple)) and len(item) == 2:
            x, y = item[0], item[1]
        elif isinstance(item, dict) and "x" in item and "y" in item:
            x, y = item.get("x"), item.get("y")
        else:
            return None
        if not isinstance(x, (int, float)) or isinstance(x, bool) or not isinstance(y, (int, float)) or isinstance(y, bool):
            return None
        if not (math.isfinite(float(x)) and math.isfinite(float(y))):
            return None
        points.append((float(x) * width, float(y) * height))
    return points if len(points) >= 3 else None


def _draw_polygon(draw: Any, points: list[tuple[float, float]], color: tuple[int, int, int], width: int, *, dashed: bool = False, dash: int = 8, gap: int = 5) -> None:
    """在 PIL 图上按顶点顺序绘制多边形轮廓（实线或虚线）。"""
    count = len(points)
    for i in range(count):
        a = points[i]
        b = points[(i + 1) % count]
        if dashed:
            _dashed_line(draw, a, b, color, width, dash, gap)
        else:
            draw.line([a, b], fill=color, width=width)


def _load_font(size: int) -> Any:
    """尝试加载可读 TrueType 字体，失败退化到 PIL 默认字体。"""
    from PIL import ImageFont

    for name in ("arial.ttf", "DejaVuSans.ttf", "C:/Windows/Fonts/arial.ttf", "C:/Windows/Fonts/msyh.ttc"):
        try:
            return ImageFont.truetype(name, size)
        except Exception:  # noqa: BLE001
            continue
    return ImageFont.load_default()


BLOCK_ABBR = {
    "text": "TXT", "paragraph": "TXT", "doc_title": "TITLE", "title": "TITLE", "header": "HDR", "footer": "FTR",
    "page_number": "PGN", "list": "LIST", "code": "CODE", "image": "IMG", "seal": "SEAL", "chart": "CHART",
    "equation": "EQ", "interline_equation": "EQ", "table_caption": "CAP", "table_footnote": "FNT",
    "caption": "CAP", "footnote": "FNT",
}


def render_overlay_png(
    task_dir: Path,
    task_meta: dict[str, Any],
    *,
    page_idx: int,
    cells_payload: dict[str, Any],
    statuses: dict[str, str] | None = None,
    table_filter: str | None = None,
    save: bool = True,
    blocks_payload: dict[str, Any] | None = None,
    block_statuses: dict[str, str] | None = None,
    mode: str = "all",
) -> bytes | None:
    """把页图与表格/单元格/非表格内容块 bbox 叠加后输出 PNG。

    mode: all=全部；cells=只看表格单元格与表框；blocks=只看非表格内容块。
    statuses / block_statuses 分别指定单元格与内容块的状态着色（键为 cell id / block_id）。
    """
    from PIL import Image, ImageDraw

    page_bytes = render_page_image(task_dir, task_meta, page_idx)
    if page_bytes is None:
        return None
    mode = (mode or "all").lower()
    show_cells = mode in ("all", "cells", "tables")
    show_blocks = mode in ("all", "blocks")
    img = Image.open(io.BytesIO(page_bytes)).convert("RGB")
    draw = ImageDraw.Draw(img)
    w, h = img.size
    font = _load_font(max(12, int(min(w, h) * 0.011)))
    legend_font = _load_font(max(13, int(min(w, h) * 0.013)))

    tables = [t for t in cells_payload.get("tables", []) if t.get("page_idx") == page_idx] if show_cells else []
    if table_filter and table_filter != "all":
        tables = [t for t in tables if str(t.get("table_index")) == str(table_filter)]
    cells = [c for c in cells_payload.get("cells", []) if c.get("page_idx") == page_idx] if show_cells else []
    if table_filter and table_filter != "all":
        cells = [c for c in cells if str(c.get("table_index")) == str(table_filter)]

    for t_order, table in enumerate(tables):
        bbox = table.get("source_bbox") or table.get("bbox")
        if not bbox:
            continue
        color = TABLE_COLORS[t_order % len(TABLE_COLORS)]
        draw.rectangle([bbox[0] * w, bbox[1] * h, bbox[2] * w, bbox[3] * h], outline=color, width=3)
        label = f"T{table.get('table_index')}"
        draw.text((bbox[0] * w + 4, max(0, bbox[1] * h - 18)), label, fill=color, font=font)

    any_polygon = False
    for cell in cells:
        box = cell.get("source_bbox") or cell.get("bbox")
        poly = _polygon_pixels(cell.get("polygon"), w, h)
        if poly is not None:
            any_polygon = True
        if not box and poly is None:
            continue
        status = (statuses or {}).get(cell.get("id", ""), "neutral")
        color = STATUS_COLORS.get(status, STATUS_COLORS["neutral"])
        width = 4 if status == "red" else 3 if status in ("green", "yellow") else 2
        if poly is not None:
            _draw_polygon(draw, poly, color, width, dashed=(status == "yellow"), dash=8, gap=5)
            if box:
                rect = [box[0] * w, box[1] * h, box[2] * w, box[3] * h]
                _dashed_rect(draw, rect, (148, 163, 184), 1, dash=3, gap=3)
            else:
                xs = [p[0] for p in poly]
                ys = [p[1] for p in poly]
                rect = [min(xs), min(ys), max(xs), max(ys)]
        else:
            rect = [box[0] * w, box[1] * h, box[2] * w, box[3] * h]
            if status == "yellow":
                _dashed_rect(draw, rect, color, width)
            else:
                draw.rectangle(rect, outline=color, width=width)
        if (rect[2] - rect[0]) > 42 and (rect[3] - rect[1]) > 16:
            prefix = STATUS_LABELS.get(status, "")
            label = f"{prefix} {cell.get('row')},{cell.get('col')}".strip()
            tx, ty = rect[0] + 3, rect[1] + 1
            # 浅色底衬提升文字可读性
            try:
                tb = draw.textbbox((tx, ty), label, font=font)
                draw.rectangle([tb[0] - 1, tb[1] - 1, tb[2] + 1, tb[3] + 1], fill=(255, 255, 255))
            except Exception:  # noqa: BLE001
                pass
            draw.text((tx, ty), label, fill=color, font=font)

    # 非表格内容块：点虚线框（或 IR polygon 实线）+ 类型缩写 + block_id（按复核状态着色）
    if show_blocks and isinstance(blocks_payload, dict):
        for block in blocks_payload.get("blocks", []):
            if not isinstance(block, dict) or block.get("page_idx") != page_idx:
                continue
            box = block.get("source_bbox") or block.get("bbox")
            poly = _polygon_pixels(block.get("polygon"), w, h)
            if poly is not None:
                any_polygon = True
            if not box and poly is None:
                continue
            block_id = str(block.get("block_id") or "")
            status = (block_statuses or {}).get(block_id, "neutral")
            color = STATUS_COLORS.get(status, STATUS_COLORS["neutral"])
            width = 4 if status == "red" else 3 if status in ("green", "yellow") else 2
            if poly is not None:
                _draw_polygon(draw, poly, color, width, dashed=(status == "yellow"), dash=6, gap=4)
                if box:
                    rect = [box[0] * w, box[1] * h, box[2] * w, box[3] * h]
                    _dashed_rect(draw, rect, (148, 163, 184), 1, dash=3, gap=3)
                else:
                    xs = [p[0] for p in poly]
                    ys = [p[1] for p in poly]
                    rect = [min(xs), min(ys), max(xs), max(ys)]
            else:
                rect = [box[0] * w, box[1] * h, box[2] * w, box[3] * h]
                _dashed_rect(draw, rect, color, width, dash=4, gap=4)
            if (rect[2] - rect[0]) > 52 and (rect[3] - rect[1]) > 18:
                prefix = STATUS_LABELS.get(status, "")
                abbr = BLOCK_ABBR.get(str(block.get("sub_type") or block.get("type") or ""), BLOCK_ABBR.get(str(block.get("type") or ""), str(block.get("type") or "BLK").upper()[:4]))
                label = f"{prefix} {abbr} {block_id}".strip()
                tx, ty = rect[0] + 3, rect[1] + 1
                try:
                    tb = draw.textbbox((tx, ty), label, font=font)
                    draw.rectangle([tb[0] - 1, tb[1] - 1, tb[2] + 1, tb[3] + 1], fill=(255, 255, 255))
                except Exception:  # noqa: BLE001
                    pass
                draw.text((tx, ty), label, fill=color, font=font)

    # 图例（状态色 + 框线样式说明：实线=单元格，点虚线=非表格内容块/待复核，多边形=IR polygon）
    legend_items = [("green", "OK confirmed"), ("yellow", "REVIEW pending (dashed)"), ("red", "CONFLICT / invalid"), ("neutral", "empty / no review")]
    x, y = 12, 12
    line_h = 20
    box_w = 250
    extra_lines = (2 if (show_blocks or show_cells) else 0) + (1 if any_polygon else 0)
    draw.rectangle([x - 4, y - 4, x + box_w, y + line_h * (len(legend_items) + extra_lines) + 2], fill=(255, 255, 255), outline=(148, 163, 184))
    for key, text in legend_items:
        c = STATUS_COLORS[key]
        if key == "yellow":
            _dashed_rect(draw, [x, y + 4, x + 14, y + 14], c, 3, dash=4, gap=3)
        else:
            draw.rectangle([x, y + 4, x + 14, y + 14], outline=c, width=3)
        draw.text((x + 22, y - 1), text, fill=(15, 23, 42), font=legend_font)
        y += line_h
    if show_cells:
        draw.rectangle([x, y + 4, x + 14, y + 14], outline=(37, 99, 235), width=3)
        draw.text((x + 22, y - 1), "solid = table cell / table box", fill=(15, 23, 42), font=legend_font)
        y += line_h
    if show_blocks:
        _dashed_rect(draw, [x, y + 4, x + 14, y + 14], (15, 23, 42), 2, dash=3, gap=3)
        draw.text((x + 22, y - 1), "dotted = non-table content block", fill=(15, 23, 42), font=legend_font)
        y += line_h
    if any_polygon:
        draw.line([(x, y + 14), (x + 7, y + 3), (x + 14, y + 9), (x + 7, y + 14), (x, y + 14)], fill=(37, 99, 235), width=2)
        draw.text((x + 22, y - 1), "polygon = IR polygon (thin dashed = bbox)", fill=(15, 23, 42), font=legend_font)
        y += line_h

    buffer = io.BytesIO()
    img.save(buffer, format="PNG", optimize=True)
    data = buffer.getvalue()
    if save:
        suffix = "" if not table_filter or table_filter == "all" else f"_t{table_filter}"
        if mode not in ("all", ""):
            suffix += f"_{mode}"
        if statuses or block_statuses:
            suffix += "_status"
        atomic_write_bytes(task_dir / "overlays" / f"page_{page_idx}{suffix}.png", data)
    return data


def overlay_file(task_dir: Path, name: str) -> Path | None:
    """安全获取 overlays 目录下已生成的 PNG。"""
    if not name or any(ch in name for ch in "/\\.."):
        return None
    path = (task_dir / "overlays" / name).resolve()
    try:
        path.relative_to((task_dir / "overlays").resolve())
    except ValueError:
        return None
    return path if path.is_file() else None


def load_task_cells(task_dir: Path, output_dir: Path) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """一次加载 Middle JSON、单元格并投影原文坐标。"""
    middle_json = load_middle_json(output_dir)
    payload = load_cells(task_dir, middle_json)
    project_cells_payload(payload, middle_json)
    return payload, middle_json
