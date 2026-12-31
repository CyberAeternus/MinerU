"""工作台 HTTP 服务（FastAPI）：静态页面 + 任务/单元格/提示词/复核 API。

启动：python -m workbench.server --host 127.0.0.1 --port 7861
"""

from __future__ import annotations

import argparse
import json
import mimetypes
import os
import re
import sys
import threading
import time
import traceback
import zipfile
from pathlib import Path
from typing import Any

from fastapi import FastAPI, File, Form, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from . import __version__
from .backends import labels as backend_labels
from .backends import list_backends
from .core import llm as llm_mod
from .core import pages as pages_mod
from .core import prompt_mode, review as review_mod
from .core.corpus import build_corpus
from .core.rules import load_rules_config, validate_rules_config
from .core.util import atomic_write_json, atomic_write_text, now_iso, read_json_file
from .core.validator import infer_schema_from_example, validate_instance
from .plan import PARSE_LOGIC, PROMPT_LOGIC, REVIEW_LOGIC
from .tasks import ApiError, TaskManager, kill_all_processes

PACKAGE_DIR = Path(__file__).resolve().parent
REPO_ROOT = PACKAGE_DIR.parent
STATIC_DIR = PACKAGE_DIR / "static"

_LLM_CACHE: dict[str, Any] = {"at": 0.0, "value": None}
_LLM_LOCK = threading.Lock()


def _llm_status(force: bool = False, override: dict[str, Any] | None = None) -> dict[str, Any]:
    """带 4 秒缓存的 LLM 探测结果。"""
    if not override:
        with _LLM_LOCK:
            cached = _LLM_CACHE.get("value")
            if cached is not None and not force and (time.time() - float(_LLM_CACHE.get("at") or 0)) < 4.0:
                return cached
    value = llm_mod.probe_llm(override)
    if not override:
        with _LLM_LOCK:
            _LLM_CACHE["at"] = time.time()
            _LLM_CACHE["value"] = value
    return value


def _warm_llm_probe() -> None:
    """启动时后台探测一次 LLM（不阻塞服务启动）。"""
    try:
        _llm_status(force=True)
    except Exception:  # noqa: BLE001
        pass


def _err(status: int, code: str, message: str) -> JSONResponse:
    """统一错误响应。"""
    return JSONResponse(status_code=status, content={"ok": False, "error": {"code": code, "message": message}})


def _parse_json_text(text: str | None, field_name: str) -> Any:
    """解析请求里的 JSON 文本字段；空返回 None，非法抛 ApiError(400)。"""
    if text is None:
        return None
    if isinstance(text, (dict, list)):
        return text
    stripped = str(text).strip()
    if not stripped:
        return None
    try:
        return json.loads(stripped)
    except ValueError as exc:
        raise ApiError(400, "invalid_json", f"{field_name} 不是合法 JSON：{exc}") from exc


def _render_markdown_html(markdown_text: str, *, task_id: str) -> str:
    """把 Markdown 渲染为安全 HTML（表格、公式块保留，图片指向任务输出目录）。"""
    try:
        from markdown_it import MarkdownIt

        md = MarkdownIt("commonmark", {"html": False, "linkify": False, "typographer": False}).enable(["table", "strikethrough"])
        html = md.render(markdown_text or "")
    except Exception:  # noqa: BLE001 - 渲染失败时退化为转义文本
        import html as html_mod

        return f"<pre>{html_mod.escape(markdown_text or '')}</pre>"
    # 相对图片路径改为任务输出目录地址
    html = re.sub(r'(<img[^>]+src=")(?!https?://|data:|/)([^"]+)"', lambda m: f'{m.group(1)}/api/tasks/{task_id}/output/{m.group(2).lstrip("/")}"', html)
    try:
        import nh3

        cleaned = nh3.clean(
            html,
            tags={
                "p", "br", "hr", "h1", "h2", "h3", "h4", "h5", "h6", "ul", "ol", "li", "table", "thead", "tbody", "tfoot",
                "tr", "td", "th", "caption", "colgroup", "col", "code", "pre", "blockquote", "strong", "em", "b", "i", "u",
                "s", "del", "sup", "sub", "a", "img", "span", "div", "figure", "figcaption", "section", "details", "summary",
            },
            attributes={
                "a": {"href", "title"},
                "img": {"src", "alt", "title", "width", "height"},
                "td": {"colspan", "rowspan", "align"},
                "th": {"colspan", "rowspan", "align"},
                "code": {"class"},
                "span": {"class"},
                "div": {"class"},
                "table": {"class"},
                "section": {"class"},
            },
            url_schemes={"http", "https", "mailto", "data"},
        )
        return cleaned
    except Exception:  # noqa: BLE001
        return html


def create_app(*, data_dir: Path | None = None, repo_root: Path | None = None) -> FastAPI:
    """构建 FastAPI 应用（便于测试注入数据目录）。"""
    repo = Path(repo_root or os.environ.get("WORKBENCH_REPO_ROOT") or REPO_ROOT).resolve()
    root_data = Path(data_dir or os.environ.get("WORKBENCH_DATA_DIR") or (repo / ".orca" / "workbench")).resolve()
    try:
        concurrency = int(os.environ.get("WORKBENCH_PARSE_CONCURRENCY", "1"))
    except ValueError:
        concurrency = 1
    try:
        timeout_s = int(os.environ.get("WORKBENCH_TASK_TIMEOUT", "1800"))
    except ValueError:
        timeout_s = 1800
    try:
        max_mb = int(os.environ.get("WORKBENCH_MAX_UPLOAD_MB", "150"))
    except ValueError:
        max_mb = 150
    manager = TaskManager(
        data_dir=root_data,
        repo_root=repo,
        parse_concurrency=concurrency,
        task_timeout_s=timeout_s,
        max_upload_bytes=max_mb * 1024 * 1024,
    )

    api = FastAPI(title="MinerU 表格复核工作台", version=__version__, docs_url="/api/docs", openapi_url="/api/openapi.json")
    api.state.manager = manager
    api.state.repo_root = repo

    @api.exception_handler(ApiError)
    async def _api_error_handler(_request: Request, exc: ApiError) -> JSONResponse:
        error: dict[str, Any] = {"code": exc.code, "message": exc.message}
        if exc.details is not None:
            error["details"] = exc.details
        return JSONResponse(status_code=exc.status_code, content={"ok": False, "error": error})

    @api.exception_handler(Exception)
    async def _unhandled_handler(_request: Request, exc: Exception) -> JSONResponse:
        traceback.print_exc()
        return _err(500, "internal_error", f"服务内部错误：{type(exc).__name__}: {exc}")

    # ------------------------------------------------------------------ 基础
    @api.get("/api/health")
    def health() -> dict[str, Any]:
        llm_value = None
        with _LLM_LOCK:
            if _LLM_CACHE.get("value") is not None:
                llm_value = {"available": _LLM_CACHE["value"].get("available"), "recommended": _LLM_CACHE["value"].get("recommended")}
        with manager._lock:
            active = sum(1 for t in manager._tasks.values() if t.get("status") in ("queued", "running"))
        return {
            "ok": True,
            "name": "MinerU 表格复核工作台",
            "version": __version__,
            "data_dir": str(root_data),
            "repo_root": str(repo),
            "parse_concurrency": concurrency,
            "task_timeout_s": timeout_s,
            "active_tasks": active,
            "llm": llm_value,
            "backends": [b["id"] for b in list_backends(repo_root=repo)],
            "server_time": now_iso(),
        }

    @api.get("/api/plan/logic")
    def plan_logic() -> dict[str, Any]:
        return {"parse": PARSE_LOGIC, "prompt": PROMPT_LOGIC, "review": REVIEW_LOGIC}

    @api.get("/api/backends")
    def backends() -> dict[str, Any]:
        """识别后端注册表：后端 + 档位 + 能力矩阵 + 可用状态。"""
        return {"backends": list_backends(repo_root=repo), "labels": backend_labels(), "env": {"paddle_adapter": "WORKBENCH_PADDLE_ADAPTER_CMD"}}

    @api.get("/api/rules/default")
    def rules_default() -> dict[str, Any]:
        config = load_rules_config()
        return {"config": config, "thresholds": config["thresholds"]}

    # ------------------------------------------------------------------ LLM
    @api.get("/api/llm/status")
    def llm_status(refresh: int = 0) -> dict[str, Any]:
        return _llm_status(force=bool(refresh))

    @api.post("/api/llm/test")
    async def llm_test(request: Request) -> JSONResponse:
        body = await _read_json_body(request)
        override = body.get("llm") if isinstance(body.get("llm"), dict) else body
        result = llm_mod.test_connection(override if isinstance(override, dict) else None)
        if result.get("ok"):
            _llm_status(force=True)
        return JSONResponse(result)

    # ------------------------------------------------------------------ 任务
    async def _read_json_body(request: Request) -> dict[str, Any]:
        """读取 JSON 请求体并校验为对象。"""
        raw = await request.body()
        if not raw:
            return {}
        if len(raw) > 30 * 1024 * 1024:
            raise ApiError(413, "payload_too_large", "请求体过大")
        try:
            data = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise ApiError(400, "invalid_json", f"请求体不是合法 JSON：{exc}") from exc
        if not isinstance(data, dict):
            raise ApiError(400, "invalid_request", "请求体必须是 JSON 对象")
        return data

    @api.post("/api/tasks")
    async def create_task(
        file: UploadFile = File(...),
        tier: str = Form("basic"),
        page_range: str = Form(""),
        ocr_mode: str = Form("auto"),
        auto_start: str = Form("true"),
        backend: str = Form("mineru"),
        postprocess: str = Form(""),
    ) -> JSONResponse:
        auto = str(auto_start).strip().lower() not in ("0", "false", "no", "")
        try:
            summary = manager.create_task(
                filename=file.filename or "upload.bin",
                stream=file.file,
                tier=tier,
                page_range=page_range,
                ocr_mode=ocr_mode,
                auto_start=auto,
                backend=backend,
                postprocess=postprocess,
            )
        finally:
            try:
                await file.close()
            except Exception:  # noqa: BLE001
                pass
        return JSONResponse(summary)

    @api.post("/api/import-ir")
    async def import_ir(request: Request) -> JSONResponse:
        """从本地目录（或 ocr_ir.json 文件路径）导入已有 IR 为预览任务。"""
        body = await _read_json_body(request)
        source = body.get("path") or body.get("source_dir") or body.get("ir_file") or ""
        summary = manager.import_ir(str(source))
        return JSONResponse(summary)

    @api.get("/api/tasks/{task_id}/ir")
    def task_ir(task_id: str) -> JSONResponse:
        """返回任务的公共 IR（ocr-ir/1）、能力矩阵与校验结果；旧 MinerU 任务按需生成。"""
        return JSONResponse(manager.ir_view(task_id))

    @api.get("/api/tasks")
    def list_tasks(limit: int = 100) -> dict[str, Any]:
        return {"tasks": manager.list_tasks(limit=max(1, min(limit, 500)))}

    @api.get("/api/tasks/{task_id}")
    def get_task(task_id: str) -> JSONResponse:
        task = manager.get_task(task_id)
        return JSONResponse(manager._task_summary(task) | {"plan": task.get("plan"), "runner_meta": task.get("runner_meta")})

    @api.post("/api/tasks/{task_id}/start")
    def start_task(task_id: str) -> JSONResponse:
        return JSONResponse(manager.start_task(task_id))

    @api.post("/api/tasks/{task_id}/cancel")
    def cancel_task(task_id: str) -> JSONResponse:
        return JSONResponse(manager.cancel_task(task_id))

    @api.delete("/api/tasks/{task_id}")
    def delete_task(task_id: str) -> JSONResponse:
        manager.delete_task(task_id)
        return JSONResponse({"ok": True})

    @api.get("/api/tasks/{task_id}/log")
    def task_log(task_id: str, tail: int = 0, download: int = 0) -> Response:
        directory = manager.task_dir(task_id)
        text = manager.read_log(task_id, tail=tail or None)
        if download:
            path = directory / "task.log"
            if not path.is_file():
                raise ApiError(404, "log_not_found", "任务还没有日志")
            return FileResponse(path, media_type="text/plain; charset=utf-8", filename=f"{Path(manager.get_task(task_id)['filename']).stem}_task.log")
        return Response(text, media_type="text/plain; charset=utf-8")

    @api.get("/api/tasks/{task_id}/plan")
    def task_plan(task_id: str) -> dict[str, Any]:
        directory = manager.task_dir(task_id)
        task = manager.get_task(task_id)
        plan = read_json_file(directory / "plan.json", None) or task.get("plan") or {}
        run_log = prompt_mode.load_run_log(directory)
        parse_events = [e for e in run_log if e.get("kind") == "parse"]
        return {
            "task_id": task_id,
            "status": task.get("status"),
            "plan": plan,
            "run_log": run_log,
            "parse_actual": parse_events[-1] if parse_events else None,
            "logic": {"parse": PARSE_LOGIC, "prompt": PROMPT_LOGIC, "review": REVIEW_LOGIC},
        }

    @api.get("/api/tasks/{task_id}/cells")
    def task_cells(task_id: str, refresh: int = 0) -> JSONResponse:
        task = manager.get_task(task_id)
        if task.get("status") != "succeeded":
            raise ApiError(409, "task_not_ready", f"任务尚未成功完成（当前状态：{task.get('status')}）")
        return JSONResponse(manager.cells_view(task_id, refresh=bool(refresh)))

    @api.get("/api/tasks/{task_id}/blocks")
    def task_blocks(task_id: str, refresh: int = 0) -> JSONResponse:
        task = manager.get_task(task_id)
        if task.get("status") != "succeeded":
            raise ApiError(409, "task_not_ready", f"任务尚未成功完成（当前状态：{task.get('status')}）")
        return JSONResponse(manager.blocks_view(task_id, refresh=bool(refresh)))

    @api.get("/api/tasks/{task_id}/pages/{page_idx}/image")
    def page_image(task_id: str, page_idx: int) -> Response:
        directory = manager.task_dir(task_id)
        task = manager.get_task(task_id)
        data = pages_mod.render_page_image(directory, task, page_idx)
        if data is None:
            raise ApiError(404, "page_image_unavailable", "该页无法渲染页图（非 PDF/图片输入，或渲染失败）")
        return Response(data, media_type="image/png", headers={"Cache-Control": "private, max-age=300"})

    @api.get("/api/tasks/{task_id}/overlay/{page_idx}.png")
    def page_overlay(task_id: str, page_idx: int, table: str = "all", statuses: int = 0, save: int = 1, mode: str = "all") -> Response:
        directory = manager.task_dir(task_id)
        task = manager.get_task(task_id)
        if task.get("status") != "succeeded":
            raise ApiError(409, "task_not_ready", "任务尚未成功完成，无法生成叠加图")
        if mode not in ("all", "cells", "tables", "blocks"):
            mode = "all"
        view = manager.cells_view(task_id)
        if mode == "cells" and not view.get("cell_bbox"):
            mode = "all"  # 后端不提供单元格坐标：降级为块级（含表格区域）叠加
        blocks_payload = manager.blocks_view(task_id) if mode in ("all", "blocks") else None
        status_map: dict[str, str] | None = None
        block_status_map: dict[str, str] | None = None
        if statuses:
            last = read_json_file(directory / "review_last.json", None)
            if isinstance(last, dict):
                status_map = {}
                for bucket in ("cells", "reference_cells"):
                    for cell in last.get(bucket) or []:
                        if isinstance(cell, dict) and cell.get("task_id") == task_id and cell.get("cell_id"):
                            status_map[str(cell["cell_id"])] = str(cell.get("status") or "neutral")
                block_status_map = {}
                for bucket in ("blocks", "reference_blocks"):
                    for blk in last.get(bucket) or []:
                        if isinstance(blk, dict) and blk.get("task_id") == task_id and blk.get("block_id"):
                            block_status_map[str(blk["block_id"])] = str(blk.get("status") or "neutral")
        data = pages_mod.render_overlay_png(
            directory,
            task,
            page_idx=page_idx,
            cells_payload=view,
            statuses=status_map,
            table_filter=None if table in ("", "all") else table,
            save=bool(save),
            blocks_payload=blocks_payload,
            block_statuses=block_status_map,
            mode=mode,
        )
        if data is None:
            raise ApiError(404, "overlay_unavailable", "该页无法生成叠加图（页图不可用）")
        if save:
            manager.refresh_artifacts(task_id)
        return Response(data, media_type="image/png", headers={"Cache-Control": "no-store"})

    @api.get("/api/tasks/{task_id}/overlays/{name}")
    def get_overlay(task_id: str, name: str) -> Response:
        directory = manager.task_dir(task_id)
        path = pages_mod.overlay_file(directory, name)
        if path is None:
            raise ApiError(404, "overlay_not_found", "叠加图不存在")
        return FileResponse(path, media_type="image/png", filename=name)

    @api.get("/api/tasks/{task_id}/preview/markdown")
    def markdown_preview(task_id: str) -> dict[str, Any]:
        directory = manager.task_dir(task_id)
        path = directory / "output" / "markdown.md"
        if not path.is_file():
            raise ApiError(404, "markdown_not_found", "该任务没有 markdown.md")
        raw = path.read_text(encoding="utf-8", errors="replace")
        return {"html": _render_markdown_html(raw, task_id=task_id), "raw": raw, "chars": len(raw)}

    @api.get("/api/tasks/{task_id}/preview/structured_content")
    def structured_preview(task_id: str) -> dict[str, Any]:
        directory = manager.task_dir(task_id)
        data = read_json_file(directory / "output" / "structured_content.json", None)
        if data is None:
            raise ApiError(404, "structured_content_not_found", "该任务没有 structured_content.json")
        return {"data": data}

    @api.get("/api/tasks/{task_id}/artifacts")
    def artifacts(task_id: str) -> dict[str, Any]:
        manager.task_dir(task_id)
        return manager.refresh_artifacts(task_id)

    @api.get("/api/tasks/{task_id}/output/{rel_path:path}")
    def output_file(task_id: str, rel_path: str) -> Response:
        directory = manager.task_dir(task_id)
        base = (directory / "output").resolve()
        target = (base / rel_path).resolve()
        try:
            target.relative_to(base)
        except ValueError as exc:
            raise ApiError(400, "invalid_path", "非法路径") from exc
        if not target.is_file():
            raise ApiError(404, "file_not_found", "文件不存在")
        media_type = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        return FileResponse(target, media_type=media_type)

    # ------------------------------------------------------------------ 下载与导出
    def _write_table_cells_export(task_id: str) -> Path:
        """导出 table_cells.json（规范化单元格/表格视图）。"""
        directory = manager.task_dir(task_id)
        view = manager.cells_view(task_id)
        export_path = directory / "exports" / "table_cells.json"
        payload = {
            "task_id": task_id,
            "generated_at": now_iso(),
            "tier": view.get("tier_actual") or view.get("tier"),
            "parse_mode": view.get("parse_mode"),
            "source": view.get("source"),
            "source_files": view.get("source_files"),
            "coordinate_system": "bbox 为 [0,1] 归一化页内坐标；source_bbox 为按 mineru_source_transforms 投影回原页的坐标（无变换时同 bbox）",
            "stats": view.get("stats"),
            "cells": view.get("cells"),
            "tables": view.get("tables"),
        }
        atomic_write_json(export_path, payload)
        return export_path

    def _write_structured_final(task_id: str) -> Path | None:
        """生成 structured_final.json：最终确认版 data + 每个字段来源（block_id/bbox/cell_id）+ 人工记录。"""
        directory = manager.task_dir(task_id)
        data = read_json_file(directory / "structured.json", None)
        if data is None:
            return None
        task = manager.get_task(task_id)
        human = review_mod.load_human_state(directory)
        document = review_mod.build_structured_final_document(
            task_id=task_id,
            task_dir=directory,
            task_meta=task,
            data=data,
            human_state=human,
        )
        final_path = directory / "structured_final.json"
        atomic_write_json(final_path, document)
        meta_path = directory / "structured_final.meta.json"
        human_summary = document.get("human") or {}
        fields_human = human.get("fields") or {}
        atomic_write_json(
            meta_path,
            {
                "generated_at": document.get("generated_at"),
                "schema": document.get("schema"),
                "human_applied_paths": human_summary.get("applied_paths") or [],
                "warnings": human_summary.get("warnings") or [],
                "confirmed_fields": [p for p, r in fields_human.items() if isinstance(r, dict) and r.get("action") == "confirmed"],
                "modified_fields": [p for p, r in fields_human.items() if isinstance(r, dict) and r.get("action") == "modified"],
                "flagged_fields": [p for p, r in fields_human.items() if isinstance(r, dict) and r.get("action") == "flagged"],
                "reviewer": human.get("reviewer") or "",
                "updated_at": human.get("updated_at") or "",
                "sources_fields": len(document.get("sources") or {}),
            },
        )
        return final_path

    @api.get("/api/tasks/{task_id}/files/{key}")
    def download_file(task_id: str, key: str) -> Response:
        directory = manager.task_dir(task_id)
        task = manager.get_task(task_id)
        stem = Path(task.get("filename") or "document").stem
        simple: dict[str, tuple[Path, str, str]] = {
            "markdown": (directory / "output" / "markdown.md", "text/markdown; charset=utf-8", f"{stem}.md"),
            "middle_json": (directory / "output" / "middle_json.json", "application/json; charset=utf-8", f"{stem}_middle_json.json"),
            "structured_content": (directory / "output" / "structured_content.json", "application/json; charset=utf-8", f"{stem}_structured_content.json"),
            "structured": (directory / "structured.json", "application/json; charset=utf-8", f"{stem}_structured.json"),
            "plan": (directory / "plan.json", "application/json; charset=utf-8", "plan.json"),
            "run_log": (directory / "run_log.json", "application/json; charset=utf-8", "run_log.json"),
            "log": (directory / "task.log", "text/plain; charset=utf-8", f"{stem}_task.log"),
            "task_log": (directory / "task.log", "text/plain; charset=utf-8", f"{stem}_task.log"),
            "review": (directory / "review.json", "application/json; charset=utf-8", "review.json"),
            "review_last": (directory / "review_last.json", "application/json; charset=utf-8", "review_last.json"),
        }
        if key == "ocr_ir":
            if task.get("status") != "succeeded":
                raise ApiError(409, "task_not_ready", "任务尚未成功完成")
            path = manager.ensure_ir_file(task_id)
            return FileResponse(path, media_type="application/json; charset=utf-8", filename=f"{stem}_ocr_ir.json")
        if key == "table_cells":
            if task.get("status") != "succeeded":
                raise ApiError(409, "task_not_ready", "任务尚未成功完成")
            path = _write_table_cells_export(task_id)
            return FileResponse(path, media_type="application/json; charset=utf-8", filename=f"{stem}_table_cells.json")
        if key == "document_blocks":
            if task.get("status") != "succeeded":
                raise ApiError(409, "task_not_ready", "任务尚未成功完成")
            manager.blocks_view(task_id)
            path = directory / "output" / "document_blocks.json"
            if not path.is_file():
                raise ApiError(404, "file_not_found", "尚未生成 document_blocks.json")
            return FileResponse(path, media_type="application/json; charset=utf-8", filename=f"{stem}_document_blocks.json")
        if key == "structured_final":
            if task.get("status") != "succeeded":
                raise ApiError(409, "task_not_ready", "任务尚未成功完成")
            path = _write_structured_final(task_id)
            if path is None:
                raise ApiError(404, "structured_not_found", "还没有结构化 JSON，无法导出最终确认版")
            return FileResponse(path, media_type="application/json; charset=utf-8", filename=f"{stem}_structured_final.json")
        if key == "images.zip":
            images_dir = directory / "output" / "images"
            if not images_dir.is_dir() or not any(images_dir.iterdir()):
                raise ApiError(404, "images_not_found", "该任务没有 images/ 素材")
            exports = directory / "exports"
            exports.mkdir(parents=True, exist_ok=True)
            zip_path = exports / "images.zip"
            tmp_path = exports / ".images.zip.tmp"
            with zipfile.ZipFile(tmp_path, "w", zipfile.ZIP_DEFLATED) as zf:
                for child in sorted(images_dir.rglob("*")):
                    if child.is_file():
                        zf.write(child, arcname=str(Path("images") / child.relative_to(images_dir)).replace("\\", "/"))
            os.replace(tmp_path, zip_path)
            return FileResponse(zip_path, media_type="application/zip", filename=f"{stem}_images.zip")
        if key not in simple:
            raise ApiError(404, "unknown_artifact", f"未知的下载项：{key}")
        path, media_type, filename = simple[key]
        if not path.is_file():
            raise ApiError(404, "file_not_found", f"文件不存在：{key}")
        return FileResponse(path, media_type=media_type, filename=filename)

    # ------------------------------------------------------------------ 结构化 JSON
    @api.get("/api/tasks/{task_id}/structured")
    def get_structured(task_id: str) -> dict[str, Any]:
        directory = manager.task_dir(task_id)
        data = read_json_file(directory / "structured.json", None)
        meta = prompt_mode.load_structured_meta(directory)
        return {
            "present": data is not None,
            "data": data,
            "meta": meta,
            "runs": prompt_mode.list_runs(directory),
            "final_exists": (directory / "structured_final.json").is_file(),
        }

    @api.put("/api/tasks/{task_id}/structured")
    async def put_structured(task_id: str, request: Request) -> dict[str, Any]:
        directory = manager.task_dir(task_id)
        body = await _read_json_body(request)
        if "data" not in body:
            raise ApiError(400, "invalid_request", "缺少 data 字段")
        data = body["data"]
        meta = read_json_file(directory / "structured.meta.json", None)
        validation: dict[str, Any] = {"schema_used": False, "ok": True, "errors": []}
        schema = None
        if isinstance(meta, dict):
            target = meta.get("target") if isinstance(meta.get("target"), dict) else {}
            schema = target.get("schema_used") or target.get("schema")
        if isinstance(schema, dict):
            errors = validate_instance(data, schema)
            validation = {"schema_used": True, "ok": not errors, "errors": errors[:20]}
        atomic_write_text(directory / "structured.json", json.dumps(data, ensure_ascii=False, indent=2))
        base_meta = meta if isinstance(meta, dict) else {"mode": None, "ok": True, "created_at": now_iso(), "run_id": None}
        base_meta["edited_at"] = now_iso()
        base_meta["edited_by"] = str(body.get("edited_by") or "页面编辑")
        atomic_write_json(directory / "structured.meta.json", base_meta)
        # 人工修改记录可能已过时，保留但仍按当前数据重新接地
        _write_structured_final(task_id)
        manager.refresh_artifacts(task_id)
        return {"ok": True, "validation": validation, "meta": base_meta}

    @api.get("/api/tasks/{task_id}/runs")
    def list_runs(task_id: str) -> dict[str, Any]:
        directory = manager.task_dir(task_id)
        return {"runs": prompt_mode.list_runs(directory)}

    @api.get("/api/tasks/{task_id}/runs/{run_id}")
    def get_run(task_id: str, run_id: str) -> JSONResponse:
        if not re.fullmatch(r"run-[0-9]{8}-[0-9]{6}-[0-9a-f]{4}", run_id):
            raise ApiError(400, "invalid_run_id", "运行记录 ID 不合法")
        directory = manager.task_dir(task_id)
        record = read_json_file(prompt_mode.prompts_dir(directory) / f"{run_id}.json", None)
        if not isinstance(record, dict):
            raise ApiError(404, "run_not_found", "运行记录不存在")
        return JSONResponse(record)

    # ------------------------------------------------------------------ 提示词模式
    @api.post("/api/tasks/{task_id}/prompt")
    async def run_prompt(task_id: str, request: Request) -> JSONResponse:
        directory = manager.task_dir(task_id)
        task = manager.get_task(task_id)
        if task.get("status") != "succeeded":
            raise ApiError(409, "task_not_ready", f"任务尚未成功完成（当前状态：{task.get('status')}）")
        body = await _read_json_body(request)
        mode = str(body.get("mode") or "offline").lower()
        if mode not in ("llm", "offline"):
            raise ApiError(400, "invalid_mode", "mode 只支持 llm 或 offline")
        prompt_text = str(body.get("prompt") or "")
        example = _parse_json_text(body.get("example_text") if "example_text" in body else body.get("example"), "目标结构示例")
        schema = _parse_json_text(body.get("schema_text") if "schema_text" in body else body.get("schema"), "JSON Schema")
        if schema is not None and not isinstance(schema, dict):
            raise ApiError(400, "invalid_schema", "JSON Schema 必须是 JSON 对象")
        template = _parse_json_text(body.get("template_text") if "template_text" in body else body.get("template"), "离线模板")
        options = body.get("context") if isinstance(body.get("context"), dict) else {}
        corpus = build_corpus(directory, task)

        if mode == "llm":
            llm_override = body.get("llm") if isinstance(body.get("llm"), dict) else None
            max_attempts = body.get("max_attempts") or prompt_mode.MAX_ATTEMPTS_DEFAULT
            record = prompt_mode.run_llm_extract(
                task_meta=task,
                corpus=corpus,
                prompt=prompt_text,
                example=example,
                schema=schema,
                options=options,
                llm_override=llm_override,
                max_attempts=int(max_attempts) if str(max_attempts).isdigit() else prompt_mode.MAX_ATTEMPTS_DEFAULT,
            )
        else:
            rules_config = load_rules_config(body.get("rules_config") if isinstance(body.get("rules_config"), dict) else None)
            record = prompt_mode.run_offline_prompt(
                task_meta=task,
                corpus=corpus,
                prompt=prompt_text,
                example=example,
                schema=schema,
                template=template,
                profile=str(body.get("profile") or "auto"),
                config=rules_config,
                options=options,
                template_notes=body.get("template_notes") if isinstance(body.get("template_notes"), list) else None,
                template_source="request" if template is not None else "auto_from_target",
            )

        if body.get("save", True):
            prompt_mode.save_run_record(directory, record)
            prompt_mode.append_run_log(
                directory,
                {
                    "kind": "prompt",
                    "run_id": record.get("run_id"),
                    "mode": record.get("mode"),
                    "status": "succeeded" if record.get("ok") else "failed",
                    "plan": record.get("plan"),
                    "steps": record.get("steps"),
                    "deviations": (record.get("plan") or {}).get("deviations") or [],
                    "actual": (record.get("plan") or {}).get("actual"),
                    "error": record.get("error"),
                },
            )
            manager.refresh_artifacts(task_id)

        response = {k: v for k, v in record.items() if k != "context_text"}
        ctx_text = record.get("context_text") or ""
        response["context_text_preview"] = ctx_text[:1500] + ("…" if len(ctx_text) > 1500 else "")
        response["saved"] = bool(body.get("save", True))
        return JSONResponse(response)

    @api.post("/api/offline/template")
    async def build_template(request: Request) -> JSONResponse:
        """按示例结构生成离线模板（内置同义标签表达式）。"""
        from .core.offline import build_offline_template

        body = await _read_json_body(request)
        example = _parse_json_text(body.get("example_text") if "example_text" in body else body.get("example"), "目标结构示例")
        schema = _parse_json_text(body.get("schema_text") if "schema_text" in body else body.get("schema"), "JSON Schema")
        if example is None and isinstance(schema, dict) and isinstance(schema.get("properties"), dict):
            example = {k: None for k in schema["properties"]}
        if example is None:
            raise ApiError(400, "invalid_request", "请先填写目标结构示例或 JSON Schema")
        config = load_rules_config(body.get("rules_config") if isinstance(body.get("rules_config"), dict) else None)
        template, notes = build_offline_template(example, config, str(body.get("profile") or "generic"))
        return JSONResponse({"template": template, "notes": notes})

    # ------------------------------------------------------------------ 复核
    @api.get("/api/tasks/{task_id}/review/last")
    def review_last(task_id: str) -> JSONResponse:
        directory = manager.task_dir(task_id)
        data = read_json_file(directory / "review_last.json", None)
        if not isinstance(data, dict):
            # 用 200 + present=false 表达“尚未复核”，避免前端首次加载出现无意义的 404 控制台报错
            return JSONResponse({"present": False})
        return JSONResponse({**data, "present": True})

    @api.post("/api/tasks/{task_id}/review")
    async def run_review_api(task_id: str, request: Request) -> JSONResponse:
        directory = manager.task_dir(task_id)
        task = manager.get_task(task_id)
        if task.get("status") != "succeeded":
            raise ApiError(409, "task_not_ready", f"任务尚未成功完成（当前状态：{task.get('status')}）")
        body = await _read_json_body(request)

        rules_override = None
        if "rules_config_text" in body and str(body.get("rules_config_text") or "").strip():
            rules_override = _parse_json_text(body.get("rules_config_text"), "规则配置")
        elif isinstance(body.get("rules_config"), dict) and body.get("rules_config"):
            rules_override = body.get("rules_config")
        if rules_override is not None:
            errs = validate_rules_config(rules_override)
            if errs:
                raise ApiError(400, "invalid_rules", "规则配置不合法：" + "；".join(errs[:5]))

        ref_id = body.get("reference_task_id") or None
        ref_dir: Path | None = None
        ref_task: dict[str, Any] | None = None
        ref_corpus = None
        warnings: list[str] = []
        if ref_id:
            ref_task = manager.get_task(str(ref_id))
            if ref_task.get("status") != "succeeded":
                raise ApiError(409, "reference_not_ready", "参考任务尚未成功完成")
            if ref_task.get("sha256") != task.get("sha256"):
                warnings.append("参考任务的源文件与主任务不同（SHA-256 不一致），交叉对比仅供参考。")
            ref_dir = manager.task_dir(str(ref_id))
            ref_corpus = build_corpus(ref_dir, ref_task, source="reference")

        structured_meta_raw = prompt_mode.load_structured_meta(directory)
        structured = read_json_file(directory / "structured.json", None)
        structured_meta: dict[str, Any] | None = None
        schema = None
        if structured is not None:
            run = prompt_mode.load_latest_run(directory)
            target = (structured_meta_raw or {}).get("target") if isinstance(structured_meta_raw, dict) else None
            if isinstance(target, dict):
                schema = target.get("schema_used") or target.get("schema")
            if schema is None and isinstance(target, dict) and target.get("example") is not None:
                schema = infer_schema_from_example(target["example"])
            structured_meta = {
                "source": "structured.json",
                "run_id": (structured_meta_raw or {}).get("run_id") if isinstance(structured_meta_raw, dict) else None,
                "mode": (structured_meta_raw or {}).get("mode") if isinstance(structured_meta_raw, dict) else None,
                "model": (structured_meta_raw or {}).get("model") if isinstance(structured_meta_raw, dict) else None,
                "prompt": (structured_meta_raw or {}).get("prompt") if isinstance(structured_meta_raw, dict) else None,
                "edited_at": (structured_meta_raw or {}).get("edited_at") if isinstance(structured_meta_raw, dict) else None,
                "evidence": (run or {}).get("evidence") or [],
                "uncertain": (run or {}).get("uncertain") or [],
                "validation": (structured_meta_raw or {}).get("validation") if isinstance(structured_meta_raw, dict) else None,
            }
            if structured_meta.get("edited_at"):
                warnings.append("structured.json 在生成后被页面编辑过；LLM 证据引用按当前值重新接地核验。")

        human_state = review_mod.load_human_state(directory)
        primary_corpus = build_corpus(directory, task, source="primary")
        result = review_mod.run_review(
            primary_dir=directory,
            primary_meta=task,
            primary_corpus=primary_corpus,
            ref_dir=ref_dir,
            ref_meta=ref_task,
            ref_corpus=ref_corpus,
            structured=structured,
            structured_meta=structured_meta,
            schema=schema if isinstance(schema, dict) else None,
            rules_override=rules_override,
            profile_requested=str(body.get("profile") or "auto"),
            human_state=human_state,
            include_ref_structured=bool(body.get("include_reference_structured", True)),
        )
        result["warnings"] = warnings + (result.get("warnings") or [])
        atomic_write_json(directory / "review_last.json", result)
        prompt_mode.append_run_log(
            directory,
            {
                "kind": "review",
                "status": "succeeded",
                "plan": result.get("plan"),
                "steps": result.get("steps"),
                "deviations": (result.get("plan") or {}).get("deviations") or [],
                "actual": {"summary": result.get("summary"), "profile": result.get("profile")},
            },
        )
        manager.refresh_artifacts(task_id)
        return JSONResponse(result)

    @api.post("/api/tasks/{task_id}/review/decision")
    async def review_decision(task_id: str, request: Request) -> JSONResponse:
        directory = manager.task_dir(task_id)
        task = manager.get_task(task_id)
        if task.get("status") != "succeeded":
            raise ApiError(409, "task_not_ready", "任务尚未成功完成")
        body = await _read_json_body(request)
        target = str(body.get("target") or "")
        key = str(body.get("key") or "")
        action = str(body.get("action") or "")
        if target not in ("field", "cell", "block"):
            raise ApiError(400, "invalid_target", "target 只支持 field / cell / block")
        if not key:
            raise ApiError(400, "invalid_key", "缺少字段路径或单元格 key")
        if action not in ("confirmed", "modified", "flagged", "reset"):
            raise ApiError(400, "invalid_action", "action 只支持 confirmed / modified / flagged / reset")
        note = str(body.get("note") or "")
        reviewer = str(body.get("reviewer") or "")
        value = body.get("value")
        if action == "modified":
            if target == "field":
                if "value" not in body:
                    raise ApiError(400, "invalid_value", "修改字段时缺少 value")
                if reviewer and not reviewer.strip():
                    reviewer = ""
            else:
                if not isinstance(value, str) or not value.strip():
                    raise ApiError(400, "invalid_value", "修改单元格/内容块文本时必须提供非空字符串 value")
                value = value.strip()
        if target in ("cell", "block"):
            human_key = key  # 前端传入 "<task_id>:<cell_id|block_id>"
        else:
            human_key = key
        state = review_mod.load_human_state(directory)
        original_value = None
        if action == "modified" and target == "field":
            data = read_json_file(directory / "structured.json", None)
            if data is not None:
                exists, original_value = review_mod._get_by_path(data, key)
                if not exists:
                    raise ApiError(400, "invalid_path", f"结构化 JSON 中不存在字段路径：{key}")
        elif action == "modified" and target == "cell":
            owner_task_id, _, cell_id = human_key.partition(":")
            view = manager.cells_view(owner_task_id if owner_task_id and owner_task_id != task_id else task_id)
            for cell in view.get("cells") or []:
                if cell.get("id") == cell_id:
                    original_value = cell.get("text")
                    break
        elif action == "modified" and target == "block":
            owner_task_id, _, block_id = human_key.partition(":")
            bview = manager.blocks_view(owner_task_id if owner_task_id and owner_task_id != task_id else task_id)
            for blk in bview.get("blocks") or []:
                if blk.get("block_id") == block_id:
                    original_value = blk.get("text")
                    break
        state = review_mod.set_human_decision(
            state,
            target=target,
            key=human_key,
            action=action,
            value=value,
            note=note,
            reviewer=reviewer,
            original_value=original_value,
        )
        atomic_write_json(directory / "review.json", state)
        if target == "field":
            _write_structured_final(task_id)
        manager.refresh_artifacts(task_id)
        return JSONResponse({"ok": True, "human": state, "original_value": original_value})

    # ------------------------------------------------------------------ 静态页面
    if STATIC_DIR.is_dir():
        api.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @api.get("/", response_class=HTMLResponse)
    def index() -> Response:
        index_path = STATIC_DIR / "index.html"
        if not index_path.is_file():
            raise ApiError(500, "static_missing", "前端静态文件缺失")
        return HTMLResponse(index_path.read_text(encoding="utf-8"))

    return api


# 模块级 app（供 uvicorn workbench.server:app 使用）
app = create_app()


def main(argv: list[str] | None = None) -> int:
    """命令行入口：启动工作台服务。"""
    parser = argparse.ArgumentParser(description="MinerU 表格复核工作台")
    parser.add_argument("--host", default=os.environ.get("WORKBENCH_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("WORKBENCH_PORT", "7861")))
    parser.add_argument("--data-dir", default=None)
    args = parser.parse_args(argv)
    import uvicorn

    application = create_app(data_dir=Path(args.data_dir) if args.data_dir else None)
    threading.Thread(target=_warm_llm_probe, name="wf-llm-probe", daemon=True).start()
    try:
        uvicorn.run(application, host=args.host, port=args.port, log_level="info", access_log=False)
    finally:
        try:
            kill_all_processes(application.state.manager)
        except Exception:  # noqa: BLE001
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
