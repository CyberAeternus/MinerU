"""PaddleOCR-VL 识别后端：以子进程调用外部适配器脚本，读取其写出的 ocr-ir/1。

配置（环境变量）::

    WORKBENCH_PADDLE_ADAPTER_CMD = "python C:\\path\\to\\paddleocr_vl_adapter.py"
    # 可带占位符（此时不再追加参数）：
    WORKBENCH_PADDLE_ADAPTER_CMD = "python C:\\path\\adapter.py --input {input} --output-dir {output_dir} --pages {pages}"

未配置占位符时，工作台按 CLI 契约追加参数：
    <cmd> --input <绝对路径> --output-dir <任务 output 目录> [--pages <页码范围>]

适配器结束前必须写出 ``<output-dir>/ocr_ir.json``（schema_version=ocr-ir/1），
工作台会读入并按契约校验；校验失败按失败处理（不虚构结果、不静默降级）。
"""

from __future__ import annotations

import os
import shlex
import shutil
import sys
from pathlib import Path
from typing import Any

from .base import BackendError, profile_descriptor

BACKEND_ID = "paddleocr_vl"
ENV_ADAPTER_CMD = "WORKBENCH_PADDLE_ADAPTER_CMD"
PLACEHOLDERS = ("{input}", "{output_dir}", "{pages}")

_CAPS: dict[str, Any] = {
    "block_bbox": True,
    "cell_bbox": True,
    "reading_order": True,
    "html_tables": True,
    "confidence": "layout_only",
    "polygon": True,
    "page_image": True,
    "image_crops": True,
    "multi_page_postprocess": ["merge_tables", "relevel_titles"],
    "chart_seal_default_image": True,
}

_CELL_PATH = (
    "PaddleOCR-VL 1.8 单元格级定位：适配器 table_cells 提供 2×2/多格 bbox，并可带归一化多边形 polygon（≥3 点）；"
    "表结构来自表格单元格检测/类似路径，表格 HTML 来自 label=table 块。实际是否提供以任务 IR 的 capabilities 为准："
    "旧版 IR（cell_bbox=false / polygon=false）仍按块级 + 表格 HTML 只读降级；新 IR 支持单元格叠加与单元格复核。"
)

_PROFILES: list[dict[str, Any]] = [
    profile_descriptor(
        profile_id="v1.8",
        label="PaddleOCR-VL 1.8",
        description="PaddleOCR-VL 1.8 外部适配器：版面块（含表格 HTML）+ 阅读顺序 + 默认多页后处理（restructure_pages：merge_tables + relevel_titles；--no-postprocess 时关闭，实际以 IR capabilities 为准）；支持单元格级坐标（table_cells，可带 polygon 多边形）；置信度仅布局级弱信号。",
        capabilities=_CAPS,
        uses_vlm=True,
        uses_structure_model=False,
        cell_path=_CELL_PATH,
    )
]

_HINT = (
    "设置环境变量 WORKBENCH_PADDLE_ADAPTER_CMD 指向外部适配器命令，例如："
    "set WORKBENCH_PADDLE_ADAPTER_CMD=python C:\\path\\paddleocr_vl_adapter.py"
    "（也可用 {input} {output_dir} {pages} 占位符自定义参数；未写占位符时自动追加 "
    "--input <绝对路径> --output-dir <任务 output 目录> [--pages <范围>]）"
)


def split_command(cmd: str) -> list[str]:
    """按平台规则拆分命令字符串（Windows 保留反斜杠）。"""
    text = (cmd or "").strip()
    if not text:
        return []
    tokens = shlex.split(text, posix=(os.name != "nt"))
    if os.name == "nt":
        tokens = [token[1:-1] if len(token) >= 2 and token[0] == token[-1] and token[0] in ("'", '"') else token for token in tokens]
    return [token for token in tokens if token != ""]


def _resolve_entry(tokens: list[str], repo_root: Path | None) -> tuple[bool, str]:
    """尽力检查命令入口是否存在（可执行文件或 .py 脚本）。"""
    if not tokens:
        return False, "命令为空"
    first = tokens[0]
    candidates = [first]
    if first.lower().endswith(".py") or first.lower().endswith(".pyw"):
        script = first
        script_path = Path(script)
        if not script_path.is_absolute() and repo_root is not None:
            script_path = (Path(repo_root) / script_path).resolve()
        if script_path.is_file():
            return True, ""
        return False, f"适配器脚本不存在：{script_path}"
    resolved = shutil.which(first)
    if resolved is None and (os.path.isabs(first) or "/" in first or "\\" in first):
        path = Path(first)
        if not path.is_absolute() and repo_root is not None:
            path = (Path(repo_root) / path).resolve()
        if path.is_file():
            resolved = str(path)
    if resolved is None:
        return False, f"找不到可执行文件：{first}"
    # python/python.exe + script.py：检查脚本
    if len(tokens) >= 2 and tokens[1].lower().endswith((".py", ".pyw")):
        script_path = Path(tokens[1])
        if not script_path.is_absolute() and repo_root is not None:
            script_path = (Path(repo_root) / script_path).resolve()
        if not script_path.is_file():
            return False, f"适配器脚本不存在：{script_path}"
    return True, ""


def adapter_status(env: dict[str, str] | None = None, *, repo_root: Path | None = None) -> dict[str, Any]:
    """读取环境变量并返回适配器配置/可用状态（不抛异常）。"""
    environ = env if env is not None else os.environ
    raw = str(environ.get(ENV_ADAPTER_CMD) or "").strip()
    if not raw:
        return {
            "configured": False,
            "available": False,
            "command": "",
            "reason": f"未配置：环境变量 {ENV_ADAPTER_CMD} 为空（外部适配器命令未设置）",
            "hint": _HINT,
        }
    tokens = split_command(raw)
    if not tokens:
        return {
            "configured": False,
            "available": False,
            "command": raw,
            "reason": f"配置无效：{ENV_ADAPTER_CMD} 解析为空",
            "hint": _HINT,
        }
    ok, reason = _resolve_entry(tokens, repo_root)
    return {
        "configured": True,
        "available": ok,
        "command": raw,
        "reason": "" if ok else f"适配器不可用：{reason}",
        "hint": "" if ok else _HINT,
    }


def build_adapter_command(
    *,
    input_path: str | Path,
    output_dir: str | Path,
    pages: str = "",
    env: dict[str, str] | None = None,
    repo_root: Path | None = None,
) -> list[str]:
    """按 CLI 契约构造适配器 argv；未配置/不可用时抛 BackendError。"""
    status = adapter_status(env, repo_root=repo_root)
    if not status["available"]:
        raise BackendError("backend_unavailable", status["reason"])
    tokens = split_command(status["command"])
    input_abs = str(Path(input_path).resolve())
    output_abs = str(Path(output_dir).resolve())
    pages_text = str(pages or "")
    if any(any(ph in token for ph in PLACEHOLDERS) for token in tokens):
        argv: list[str] = []
        for token in tokens:
            argv.append(token.replace("{input}", input_abs).replace("{output_dir}", output_abs).replace("{pages}", pages_text))
        return argv
    if tokens[0].lower().endswith((".py", ".pyw")):
        script = tokens[0]
        script_path = Path(script)
        if not script_path.is_absolute() and repo_root is not None:
            script_path = (Path(repo_root) / script_path).resolve()
        tokens = [sys.executable, str(script_path)] + tokens[1:]
    argv = list(tokens) + ["--input", input_abs, "--output-dir", output_abs]
    if pages_text and pages_text.lower() != "all":
        argv += ["--pages", pages_text]
    return argv


def describe(env: dict[str, str] | None = None, *, repo_root: Path | None = None) -> dict[str, Any]:
    """返回 PaddleOCR-VL 后端描述（含可用状态与原因）。"""
    status = adapter_status(env, repo_root=repo_root)
    profiles = []
    for profile in _PROFILES:
        item = dict(profile)
        if not status["available"]:
            item["available"] = False
            item["unavailable_reason"] = status["reason"]
        else:
            item["available"] = True
            item["unavailable_reason"] = ""
        profiles.append(item)
    return {
        "id": BACKEND_ID,
        "label": "PaddleOCR-VL",
        "description": "外部 PaddleOCR-VL 适配器（子进程 CLI）：输出公共 IR ocr-ir/1；支持单元格级坐标与多边形（table_cells + polygon，实际以 IR capabilities 为准）；表格 HTML 来自块级 label=table。",
        "upload_supported": bool(status["available"]),
        "available": bool(status["available"]),
        "configured": bool(status["configured"]),
        "unavailable_reason": status["reason"],
        "configure_hint": status["hint"],
        "adapter_command": status["command"],
        "env_var": ENV_ADAPTER_CMD,
        "default_profile": "v1.8",
        "profiles": profiles,
        "external": True,
    }
