"""任务管理：上传校验、执行方案、排队、子进程解析、取消/超时、产物索引与缓存。"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import traceback
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import Any, BinaryIO

from .core import blocks as blocks_mod
from .core import pages as pages_mod
from .core.util import (
    atomic_write_bytes,
    atomic_write_json,
    new_task_id,
    now_iso,
    read_json_file,
    safe_filename,
)
from .plan import build_parse_plan, compute_parse_deviations

TASK_ID_RE = re.compile(r"^\d{8}-\d{6}-[0-9a-f]{6}$")
TIERS = ("flash", "basic", "standard", "advanced")
OCR_MODES = ("auto", "txt", "ocr")
PROGRESS_PERCENT = {"queued": 2, "import": 8, "parse": 25, "save": 85, "done": 100}


class ApiError(Exception):
    """带 HTTP 状态码与机器可读 code 的业务错误。"""

    def __init__(self, status_code: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message


def parseable_suffixes() -> frozenset[str]:
    """仓库支持的解析扩展名（复用 mineru.filetypes，避免两处漂移）。"""
    try:
        from mineru.filetypes import PARSEABLE_EXTENSIONS

        return frozenset(str(ext).lower().lstrip(".") for ext in PARSEABLE_EXTENSIONS)
    except Exception:  # noqa: BLE001 - 极端情况下退回常见集合
        return frozenset("pdf png jpg jpeg webp gif bmp tif tiff jp2 doc docx ppt pptx xls xlsx rtf odt ods odp wps et dps pages numbers key html htm shtml mhtml mht csv tsv epub ofd tex latex".split())


def normalize_page_range(raw: str | None, *, pdf_page_count: int | None = None) -> str:
    """校验并规范化页码表达式；PDF 已知页数时检查越界。"""
    text = (raw or "").strip()
    try:
        from mineru.parser.page_range import normalize_page_range_input

        normalized = normalize_page_range_input(text)
    except Exception as exc:  # noqa: BLE001
        raise ApiError(400, "invalid_page_range", f"页码范围不合法：{exc}") from exc
    if pdf_page_count is not None and normalized and normalized.lower() != "all":
        # docvortex 的 expand_page_range 会把越界页码裁剪到总页数，这里显式拒绝越界输入
        for token in normalized.split(","):
            token = token.strip()
            if not token:
                continue
            match = re.fullmatch(r"(r?)(\d+)(?:\s*-\s*(r?)(\d+))?", token, re.I)
            if not match:
                raise ApiError(400, "invalid_page_range", f"页码范围写法不合法：{token}")
            for number in (match.group(2), match.group(4)):
                if number is not None and (int(number) < 1 or int(number) > pdf_page_count):
                    raise ApiError(400, "invalid_page_range", f"页码范围超出 PDF 总页数（{pdf_page_count} 页）：{token}")
        try:
            from mineru.parser.page_range import expand_page_range

            expand_page_range(normalized, pdf_page_count)
        except Exception as exc:  # noqa: BLE001
            raise ApiError(400, "invalid_page_range", f"页码范围不合法：{exc}") from exc
    return normalized


class TaskManager:
    """管理 .orca/workbench 下的任务目录与解析子进程。"""

    def __init__(
        self,
        *,
        data_dir: Path,
        repo_root: Path,
        parse_concurrency: int = 1,
        task_timeout_s: int = 1800,
        max_upload_bytes: int = 150 * 1024 * 1024,
    ) -> None:
        self.data_dir = Path(data_dir).resolve()
        self.repo_root = Path(repo_root).resolve()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.parse_concurrency = max(1, int(parse_concurrency))
        self.task_timeout_s = max(30, int(task_timeout_s))
        self.max_upload_bytes = max(1, int(max_upload_bytes))
        self._lock = threading.RLock()
        self._tasks: dict[str, dict[str, Any]] = {}
        self._futures: dict[str, Future[Any]] = {}
        self._procs: dict[str, subprocess.Popen[bytes]] = {}
        self._cancel_requested: set[str] = set()
        self._executor = ThreadPoolExecutor(max_workers=self.parse_concurrency, thread_name_prefix="wf-parse")
        self._load_existing()

    # ------------------------------------------------------------------ 目录与读取
    def task_dir(self, task_id: str) -> Path:
        """校验任务 ID 并返回任务目录（防路径穿越）。"""
        if not isinstance(task_id, str) or not TASK_ID_RE.match(task_id):
            raise ApiError(400, "invalid_task_id", "任务 ID 不合法")
        path = (self.data_dir / task_id).resolve()
        try:
            path.relative_to(self.data_dir)
        except ValueError as exc:
            raise ApiError(400, "invalid_task_id", "任务 ID 不合法") from exc
        if not path.is_dir():
            raise ApiError(404, "task_not_found", f"任务不存在：{task_id}")
        return path

    def get_task(self, task_id: str) -> dict[str, Any]:
        """获取任务记录（不存在抛 404）。"""
        with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                self.task_dir(task_id)
                raise ApiError(404, "task_not_found", f"任务不存在：{task_id}")
            return dict(task)

    def _save_task(self, task: dict[str, Any]) -> None:
        """持久化 task.json（原子写）。"""
        task["updated_at"] = now_iso()
        directory = self.data_dir / task["id"]
        if directory.is_dir():
            atomic_write_json(directory / "task.json", task)

    def _load_existing(self) -> None:
        """启动时加载已有任务；上次未结束的任务标记为失败（服务重启中断）。"""
        changed = False
        for directory in sorted(self.data_dir.iterdir()):
            if not directory.is_dir() or not TASK_ID_RE.match(directory.name):
                continue
            data = read_json_file(directory / "task.json", None)
            if not isinstance(data, dict) or data.get("id") != directory.name:
                continue
            if data.get("status") in ("queued", "running"):
                data["status"] = "failed"
                data["error"] = "服务重启导致任务中断，请重新提交解析"
                data["finished_at"] = now_iso()
                changed = True
                try:
                    atomic_write_json(directory / "task.json", data)
                except OSError:
                    pass
            self._tasks[directory.name] = data
        _ = changed

    def list_tasks(self, *, limit: int = 100) -> list[dict[str, Any]]:
        """按创建时间倒序列出任务摘要。"""
        with self._lock:
            tasks = [dict(t) for t in self._tasks.values()]
        tasks.sort(key=lambda t: t.get("created_at") or "", reverse=True)
        out: list[dict[str, Any]] = []
        for task in tasks[:limit]:
            out.append(self._task_summary(task))
        return out

    def _task_summary(self, task: dict[str, Any]) -> dict[str, Any]:
        """任务列表/详情用摘要（不含大字段）。"""
        return {
            "id": task.get("id"),
            "filename": task.get("filename"),
            "suffix": task.get("suffix"),
            "size_bytes": task.get("size_bytes"),
            "sha256": task.get("sha256"),
            "tier": task.get("tier"),
            "tier_actual": task.get("tier_actual"),
            "parse_mode": task.get("parse_mode"),
            "page_range": task.get("page_range"),
            "ocr_mode": task.get("ocr_mode"),
            "status": task.get("status"),
            "progress": task.get("progress"),
            "created_at": task.get("created_at"),
            "updated_at": task.get("updated_at"),
            "started_at": task.get("started_at"),
            "finished_at": task.get("finished_at"),
            "elapsed_ms": task.get("elapsed_ms"),
            "queue_ms": task.get("queue_ms"),
            "error": task.get("error"),
            "summary": task.get("summary"),
            "artifacts": task.get("artifacts"),
            "has_plan": bool(task.get("plan")),
        }

    # ------------------------------------------------------------------ 创建任务
    def create_task(
        self,
        *,
        filename: str,
        stream: BinaryIO,
        tier: str,
        page_range: str | None,
        ocr_mode: str,
        auto_start: bool = True,
    ) -> dict[str, Any]:
        """校验上传流并创建任务（planned 或直接入队），返回任务摘要+方案。"""
        tier = (tier or "").strip().lower()
        ocr_mode = (ocr_mode or "auto").strip().lower()
        if tier not in TIERS:
            raise ApiError(400, "invalid_tier", f"不支持的档位：{tier}（可选 {', '.join(TIERS)}）")
        if ocr_mode not in OCR_MODES:
            raise ApiError(400, "invalid_ocr_mode", f"不支持的 OCR 模式：{ocr_mode}")
        display_name = safe_filename(filename or "upload.bin")
        suffix = display_name.rsplit(".", 1)[-1].lower() if "." in display_name else ""
        if suffix not in parseable_suffixes():
            raise ApiError(400, "unsupported_file_type", f"不支持的文件类型 .{suffix}；支持 PDF、图片与 Office/HTML/CSV/EPUB/OFD 等原生格式。")

        task_id = new_task_id()
        directory = self.data_dir / task_id
        input_dir = directory / "input"
        input_dir.mkdir(parents=True, exist_ok=False)
        source_path = input_dir / display_name
        hasher = hashlib.sha256()
        size = 0
        try:
            with open(source_path, "wb") as handle:
                while True:
                    chunk = stream.read(1024 * 1024)
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > self.max_upload_bytes:
                        raise ApiError(413, "file_too_large", f"文件超过大小上限 {self.max_upload_bytes // (1024 * 1024)} MB")
                    hasher.update(chunk)
                    handle.write(chunk)
            if size == 0:
                raise ApiError(400, "empty_file", "上传的文件为空")
            sha256 = hasher.hexdigest()

            # PDF 页数探测 + 页码范围校验
            pdf_page_count: int | None = None
            if suffix == "pdf":
                summary = pages_mod.read_pdf_page_summary(source_path)
                pdf_page_count = len(summary) or None
                if pdf_page_count is None:
                    raise ApiError(400, "invalid_pdf", "无法读取 PDF 页数，文件可能损坏或加密。")
            normalized_pages = normalize_page_range(page_range, pdf_page_count=pdf_page_count)

            plan = build_parse_plan(
                task_id=task_id,
                filename=display_name,
                suffix=suffix,
                source_path=source_path,
                tier=tier,
                page_range=normalized_pages,
                ocr_mode=ocr_mode,
                size_bytes=size,
            )
            created_at = now_iso()
            task: dict[str, Any] = {
                "id": task_id,
                "created_at": created_at,
                "updated_at": created_at,
                "filename": display_name,
                "suffix": suffix,
                "size_bytes": size,
                "sha256": sha256,
                "source_file": f"input/{display_name}",
                "source_path": str(source_path),
                "tier": tier,
                "page_range": normalized_pages,
                "ocr_mode": ocr_mode,
                "status": "planned",
                "auto_start": bool(auto_start),
                "progress": {"stage": "planned", "message": "已生成执行方案，等待确认开始", "percent": 0},
                "tier_actual": None,
                "parse_mode": None,
                "started_at": None,
                "finished_at": None,
                "elapsed_ms": None,
                "queue_ms": None,
                "error": None,
                "error_detail": None,
                "plan": plan,
                "runner_meta": None,
                "summary": None,
                "artifacts": None,
            }
            atomic_write_json(directory / "plan.json", plan)
            with self._lock:
                self._tasks[task_id] = task
                self._save_task(task)
        except Exception:
            shutil.rmtree(directory, ignore_errors=True)
            raise
        if auto_start:
            self.start_task(task_id)
        with self._lock:
            current = dict(self._tasks[task_id])
        return self._task_summary(current) | {"plan": current.get("plan")}

    # ------------------------------------------------------------------ 启动/排队
    def start_task(self, task_id: str) -> dict[str, Any]:
        """把 planned 任务加入解析队列。"""
        with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                raise ApiError(404, "task_not_found", f"任务不存在：{task_id}")
            if task["status"] != "planned":
                raise ApiError(409, "invalid_state", f"任务当前状态为 {task['status']}，不能重复开始")
            task["status"] = "queued"
            task["queued_at"] = now_iso()
            task["progress"] = {"stage": "queued", "message": "已加入解析队列", "percent": 2}
            self._save_task(task)
            future = self._executor.submit(self._run_task, task_id)
            self._futures[task_id] = future
            current = dict(task)
        return self._task_summary(current)

    def cancel_task(self, task_id: str) -> dict[str, Any]:
        """取消任务：计划中直接取消；运行中终止解析子进程。"""
        proc: subprocess.Popen[bytes] | None = None
        with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                raise ApiError(404, "task_not_found", f"任务不存在：{task_id}")
            status = task["status"]
            if status in ("succeeded", "failed", "cancelled", "timed_out"):
                return self._task_summary(task)
            self._cancel_requested.add(task_id)
            if status == "planned":
                task["status"] = "cancelled"
                task["error"] = "用户取消（未开始解析）"
                task["finished_at"] = now_iso()
                task["progress"] = {"stage": "cancelled", "message": "已取消", "percent": 0}
                self._save_task(task)
                return self._task_summary(task)
            if status == "queued":
                future = self._futures.get(task_id)
                if future is not None and future.cancel():
                    task["status"] = "cancelled"
                    task["error"] = "用户取消（排队中）"
                    task["finished_at"] = now_iso()
                    task["progress"] = {"stage": "cancelled", "message": "已取消", "percent": 0}
                    self._save_task(task)
                return self._task_summary(task)
            proc = self._procs.get(task_id)
            task["progress"] = {"stage": "cancelling", "message": "正在终止解析进程…", "percent": task.get("progress", {}).get("percent", 0)}
        if proc is not None:
            _kill_process_tree(proc)
        return self.get_task_summary_safe(task_id)

    def get_task_summary_safe(self, task_id: str) -> dict[str, Any]:
        """安全获取摘要。"""
        with self._lock:
            task = self._tasks.get(task_id)
            return self._task_summary(task) if task else {"id": task_id, "status": "unknown"}

    def delete_task(self, task_id: str) -> None:
        """删除已结束任务目录（运行中拒绝）。"""
        with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                raise ApiError(404, "task_not_found", f"任务不存在：{task_id}")
            if task["status"] in ("queued", "running", "cancelling"):
                raise ApiError(409, "task_busy", "任务正在执行，不能删除；请先取消")
            directory = self.task_dir(task_id)
            self._tasks.pop(task_id, None)
            self._cancel_requested.discard(task_id)
        shutil.rmtree(directory, ignore_errors=True)

    # ------------------------------------------------------------------ 执行
    def _run_task(self, task_id: str) -> None:
        """在工作线程中启动 runner 子进程并跟踪状态。"""
        directory = self.data_dir / task_id
        output_dir = directory / "output"
        log_path = directory / "task.log"
        try:
            with self._lock:
                task = self._tasks.get(task_id)
                if task is None:
                    return
                if task_id in self._cancel_requested:
                    task["status"] = "cancelled"
                    task["error"] = "用户取消"
                    task["finished_at"] = now_iso()
                    self._save_task(task)
                    return
                task["status"] = "running"
                task["started_at"] = now_iso()
                queued_at = task.get("queued_at")
                if queued_at:
                    try:
                        from datetime import datetime

                        task["queue_ms"] = int((datetime.now().astimezone() - datetime.fromisoformat(queued_at)).total_seconds() * 1000)
                    except ValueError:
                        task["queue_ms"] = None
                task["progress"] = {"stage": "starting", "message": "启动解析子进程…", "percent": 5}
                self._save_task(task)
                source_path = task["source_path"]
                tier = task["tier"]
                ocr_mode = task["ocr_mode"]
                page_range = task["page_range"] or ""
                plan = task.get("plan") or {}
            output_dir.mkdir(parents=True, exist_ok=True)
            runner_meta_path = directory / "runner_meta.json"
            cmd = [
                sys.executable,
                "-m",
                "workbench.runner",
                "--input",
                source_path,
                "--output",
                str(output_dir),
                "--tier",
                tier,
                "--ocr-mode",
                ocr_mode,
                "--pages",
                page_range,
                "--meta",
                str(runner_meta_path),
            ]
            env = os.environ.copy()
            existing_pythonpath = env.get("PYTHONPATH", "")
            env["PYTHONPATH"] = str(self.repo_root) + (os.pathsep + existing_pythonpath if existing_pythonpath else "")
            env["PYTHONIOENCODING"] = "utf-8"
            env["PYTHONUNBUFFERED"] = "1"
            creationflags = 0x08000000 if os.name == "nt" else 0  # CREATE_NO_WINDOW

            t_start = time.perf_counter()
            timed_out = False
            cancelled = False
            runner_meta: dict[str, Any] | None = None
            with open(log_path, "a", encoding="utf-8", errors="replace") as log_handle:
                log_handle.write(f"[{now_iso()}] 启动解析进程：{' '.join(cmd)}\n")
                log_handle.flush()
                proc = subprocess.Popen(
                    cmd,
                    cwd=str(self.repo_root),
                    env=env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    creationflags=creationflags,
                )
                with self._lock:
                    self._procs[task_id] = proc
                queue: list[str | None] = []
                done_event = threading.Event()

                def reader() -> None:
                    try:
                        assert proc.stdout is not None
                        for raw_line in iter(proc.stdout.readline, b""):
                            line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
                            queue.append(line)
                            log_handle.write(line + "\n")
                            log_handle.flush()
                    finally:
                        queue.append(None)
                        done_event.set()

                reader_thread = threading.Thread(target=reader, name=f"wf-reader-{task_id}", daemon=True)
                reader_thread.start()
                index = 0
                while True:
                    while index < len(queue):
                        line = queue[index]
                        index += 1
                        if line is None:
                            continue
                        self._handle_runner_line(task_id, line, runner_meta_path)
                        if line.startswith("@@WF_RESULT "):
                            try:
                                runner_meta = json.loads(line[len("@@WF_RESULT "):])
                            except ValueError:
                                runner_meta = None
                    if done_event.is_set() and index >= len(queue):
                        break
                    if proc.poll() is not None and done_event.is_set() and index >= len(queue):
                        break
                    with self._lock:
                        if task_id in self._cancel_requested:
                            cancelled = True
                    if not cancelled and (time.perf_counter() - t_start) > self.task_timeout_s:
                        timed_out = True
                    if cancelled or timed_out:
                        _kill_process_tree(proc)
                        # 等待读取线程收尾（最多 5 秒）
                        done_event.wait(5)
                        break
                    time.sleep(0.05)
                try:
                    return_code = proc.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    _kill_process_tree(proc)
                    return_code = proc.wait(timeout=10)
                reader_thread.join(timeout=2)
                log_handle.write(f"[{now_iso()}] 解析进程结束，退出码 {return_code}\n")
                log_handle.flush()
            with self._lock:
                self._procs.pop(task_id, None)

            file_meta = read_json_file(runner_meta_path, None)
            if isinstance(file_meta, dict):
                runner_meta = {**(runner_meta or {}), **file_meta}
            runner_meta = runner_meta or {}
            elapsed_ms = int((time.perf_counter() - t_start) * 1000)

            with self._lock:
                task = self._tasks.get(task_id)
                if task is None:
                    return
                task["runner_meta"] = runner_meta
                task["elapsed_ms"] = elapsed_ms
                if cancelled:
                    task["status"] = "cancelled"
                    task["error"] = "用户取消：已终止解析子进程"
                elif timed_out:
                    task["status"] = "timed_out"
                    task["error"] = f"解析超时（超过 {self.task_timeout_s} 秒），已终止子进程"
                elif return_code == 0 and runner_meta.get("ok"):
                    task["status"] = "succeeded"
                    task["tier_actual"] = runner_meta.get("tier_actual") or tier
                    task["parse_mode"] = runner_meta.get("parse_mode")
                    task["progress"] = {"stage": "done", "message": "解析完成", "percent": 100}
                else:
                    task["status"] = "failed"
                    task["error"] = runner_meta.get("error") or f"解析子进程退出码 {return_code}，详见任务日志"
                    task["error_detail"] = _tail_text(log_path, 40)
                task["finished_at"] = now_iso()
                if task["status"] == "succeeded":
                    self._finalize_success(task, directory, runner_meta)
                else:
                    if task["status"] in ("cancelled", "timed_out") or task["error"]:
                        task["progress"] = {"stage": task["status"], "message": task.get("error") or "", "percent": 100 if task["status"] != "cancelled" else 0}
                    task["artifacts"] = self._artifact_index(directory)
                    atomic_write_json(directory / "task.json", task)
                    plan_event = {
                        "kind": "parse",
                        "task_id": task_id,
                        "status": task["status"],
                        "plan": plan,
                        "actual": {
                            "tier_requested": tier,
                            "tier_actual": runner_meta.get("tier_actual"),
                            "parse_mode": runner_meta.get("parse_mode"),
                            "elapsed_ms": elapsed_ms,
                            "runner_elapsed_ms": runner_meta.get("elapsed_ms"),
                            "stages": runner_meta.get("stages") or [],
                            "error": task.get("error"),
                        },
                        "steps": _server_steps(task, runner_meta),
                        "deviations": compute_parse_deviations(plan, runner_meta, None) + ([task["error"]] if task.get("error") else []),
                    }
                    from .core.prompt_mode import append_run_log

                    append_run_log(directory, plan_event)
        except Exception as exc:  # noqa: BLE001 - 执行线程边界：记录失败，不让服务崩溃
            traceback.print_exc()
            with self._lock:
                task = self._tasks.get(task_id)
                if task is not None:
                    task["status"] = "failed"
                    task["error"] = f"工作台执行异常：{type(exc).__name__}: {exc}"
                    task["finished_at"] = now_iso()
                    task["elapsed_ms"] = task.get("elapsed_ms") or 0
                    task["progress"] = {"stage": "failed", "message": task["error"], "percent": 100}
                    self._procs.pop(task_id, None)
                    self._save_task(task)
                    try:
                        with open(directory / "task.log", "a", encoding="utf-8", errors="replace") as handle:
                            handle.write(f"[{now_iso()}] 工作台执行异常：\n{traceback.format_exc()}\n")
                    except OSError:
                        pass

    def _handle_runner_line(self, task_id: str, line: str, runner_meta_path: Path) -> None:
        """解析 runner 的进度行并更新任务进度。"""
        if not line.startswith("@@WF_PROGRESS "):
            return
        try:
            payload = json.loads(line[len("@@WF_PROGRESS "):])
        except ValueError:
            return
        stage = str(payload.get("stage") or "")
        message = str(payload.get("message") or "")
        percent = PROGRESS_PERCENT.get(stage, 50)
        with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                return
            task["progress"] = {"stage": stage, "message": message, "percent": percent}
            task["updated_at"] = now_iso()
            self._save_task(task)

    def _finalize_success(self, task: dict[str, Any], directory: Path, runner_meta: dict[str, Any]) -> None:
        """解析成功后统计单元格/表格与产物，写回 task.json 与 run_log.json。"""
        output_dir = directory / "output"
        plan = task.get("plan") or {}
        cells_payload: dict[str, Any] | None = None
        try:
            cells_payload, middle_json = pages_mod.load_task_cells(directory, output_dir)
            page_metas = pages_mod.page_metas(directory, task, middle_json)
            blocks_payload = blocks_mod.write_document_blocks(directory, str(task.get("id") or ""), middle_json)
            block_stats = blocks_payload.get("stats") or {}
            summary = {
                "pages": runner_meta.get("pages"),
                "tables": cells_payload.get("stats", {}).get("table_count"),
                "tables_with_cells": cells_payload.get("stats", {}).get("tables_with_cells"),
                "cells": cells_payload.get("stats", {}).get("cell_count"),
                "cell_source": cells_payload.get("source"),
                "cell_source_files": cells_payload.get("source_files"),
                "cells_label": "middle_json 扩展" if cells_payload.get("source") == "middle_json" else ("附加 *table_cells*.json" if cells_payload.get("source") == "sidecar" else "无单元格坐标"),
                "tier": task.get("tier_actual") or task.get("tier"),
                "parse_mode": task.get("parse_mode"),
                "page_count": len(page_metas),
                "has_markdown": (output_dir / "markdown.md").exists(),
                "has_middle_json": (output_dir / "middle_json.json").exists(),
                "has_structured_content": (output_dir / "structured_content.json").exists(),
                "sidecar_warnings": cells_payload.get("warnings") or [],
                "blocks": block_stats.get("block_count"),
                "blocks_text": block_stats.get("text_blocks"),
                "blocks_image": block_stats.get("image_blocks"),
                "blocks_without_bbox": block_stats.get("without_bbox"),
                "blocks_by_type": block_stats.get("by_type"),
                "has_document_blocks": blocks_mod.document_blocks_path(directory).is_file(),
            }
        except Exception as exc:  # noqa: BLE001 - 统计失败不影响任务成功
            summary = {"error": f"统计产物失败：{type(exc).__name__}: {exc}", "pages": runner_meta.get("pages")}
        task["summary"] = summary
        task["progress"] = {"stage": "done", "message": "解析完成", "percent": 100}
        task["artifacts"] = self._artifact_index(directory)
        deviations = compute_parse_deviations(plan, runner_meta, cells_payload)
        if summary.get("error"):
            deviations.append(summary["error"])
        actual = {
            "tier_requested": task.get("tier"),
            "tier_actual": runner_meta.get("tier_actual") or task.get("tier_actual"),
            "parse_mode": runner_meta.get("parse_mode") or task.get("parse_mode"),
            "pages": runner_meta.get("pages"),
            "tables": runner_meta.get("tables"),
            "cells": runner_meta.get("cells"),
            "cell_source": cells_payload.get("source") if cells_payload else None,
            "blocks": (summary or {}).get("blocks") if isinstance(summary, dict) else None,
            "elapsed_ms": task.get("elapsed_ms"),
            "queue_ms": task.get("queue_ms"),
            "runner_elapsed_ms": runner_meta.get("elapsed_ms"),
            "stages": runner_meta.get("stages") or [],
            "mineru_file": runner_meta.get("mineru_file"),
        }
        event = {
            "kind": "parse",
            "task_id": task["id"],
            "status": "succeeded",
            "plan": plan,
            "actual": actual,
            "steps": _server_steps(task, runner_meta),
            "deviations": deviations,
        }
        atomic_write_json(directory / "task.json", task)
        from .core.prompt_mode import append_run_log

        append_run_log(directory, event)

    # ------------------------------------------------------------------ 产物与视图
    def _artifact_index(self, directory: Path) -> dict[str, Any]:
        """列出任务目录中可下载的产物。"""
        output = directory / "output"
        overlays = directory / "overlays"
        files: list[dict[str, Any]] = []
        for key, path, label in (
            ("markdown", output / "markdown.md", "markdown.md（原始输出）"),
            ("middle_json", output / "middle_json.json", "middle_json.json（Middle JSON 2.1）"),
            ("structured_content", output / "structured_content.json", "structured_content.json"),
            ("structured", directory / "structured.json", "structured.json（提示词结构化结果）"),
            ("structured_final", directory / "structured_final.json", "structured_final.json（人工确认最终版）"),
            ("table_cells", directory / "exports" / "table_cells.json", "table_cells.json（单元格块）"),
            ("document_blocks", output / "document_blocks.json", "document_blocks.json（非表格内容块）"),
        ):
            files.append({"key": key, "label": label, "exists": path.is_file(), "size": path.stat().st_size if path.is_file() else 0, "url": f"/api/tasks/{directory.name}/files/{key}"})
        images_dir = output / "images"
        files.append({"key": "images", "label": "images/（表格/公式裁图）", "exists": images_dir.is_dir(), "size": 0, "url": f"/api/tasks/{directory.name}/files/images.zip"})
        overlay_files = sorted(overlays.glob("*.png")) if overlays.is_dir() else []
        logs = [
            {"key": "task_log", "label": "task.log（任务日志）", "exists": (directory / "task.log").is_file(), "size": (directory / "task.log").stat().st_size if (directory / "task.log").is_file() else 0, "url": f"/api/tasks/{directory.name}/files/log"},
            {"key": "plan", "label": "plan.json（执行方案）", "exists": (directory / "plan.json").is_file(), "size": (directory / "plan.json").stat().st_size if (directory / "plan.json").is_file() else 0, "url": f"/api/tasks/{directory.name}/files/plan"},
            {"key": "run_log", "label": "run_log.json（实际执行记录）", "exists": (directory / "run_log.json").is_file(), "size": (directory / "run_log.json").stat().st_size if (directory / "run_log.json").is_file() else 0, "url": f"/api/tasks/{directory.name}/files/run_log"},
            {"key": "review", "label": "review.json（人工复核记录）", "exists": (directory / "review.json").is_file(), "size": (directory / "review.json").stat().st_size if (directory / "review.json").is_file() else 0, "url": f"/api/tasks/{directory.name}/files/review"},
        ]
        return {
            "files": files,
            "logs": logs,
            "overlays": [{"name": p.name, "size": p.stat().st_size, "url": f"/api/tasks/{directory.name}/overlays/{p.name}"} for p in overlay_files],
        }

    def refresh_artifacts(self, task_id: str) -> dict[str, Any]:
        """重新索引产物并写回 task.json。"""
        directory = self.task_dir(task_id)
        artifacts = self._artifact_index(directory)
        with self._lock:
            task = self._tasks[task_id]
            task["artifacts"] = artifacts
            self._save_task(task)
        return artifacts

    def cells_view(self, task_id: str, *, refresh: bool = False) -> dict[str, Any]:
        """获取单元格/表格/页面视图数据（带磁盘缓存）。"""
        directory = self.task_dir(task_id)
        cache_path = directory / "cells_view.json"
        task = self.get_task(task_id)
        if not refresh and cache_path.is_file():
            cached = read_json_file(cache_path, None)
            if isinstance(cached, dict) and cached.get("task_id") == task_id and cached.get("finished_at") == task.get("finished_at"):
                return cached
        output_dir = directory / "output"
        payload, middle_json = pages_mod.load_task_cells(directory, output_dir)
        metas = pages_mod.page_metas(directory, task, middle_json)
        # 每页文本层字符数（用于复核/对比说明）
        if task.get("suffix") == "pdf":
            try:
                source_path = Path(task.get("source_path") or "")
                if source_path.exists():
                    texts = pages_mod.extract_pdf_text_layer(source_path)
                    indices = pages_mod.pdf_page_indices(source_path, task.get("page_range") or "")
                    for order, meta in enumerate(metas):
                        if order < len(indices) and indices[order] < len(texts):
                            chars = len((texts[indices[order]] or "").strip())
                            meta["text_layer_chars"] = chars
                            meta["has_text_layer"] = chars > 0
            except Exception:  # noqa: BLE001
                pass
        view = {
            "task_id": task_id,
            "finished_at": task.get("finished_at"),
            "tier": task.get("tier_actual") or task.get("tier"),
            "tier_actual": task.get("tier_actual"),
            "parse_mode": task.get("parse_mode"),
            "source": payload.get("source"),
            "source_files": payload.get("source_files"),
            "reason": payload.get("reason"),
            "warnings": payload.get("warnings"),
            "stats": payload.get("stats"),
            "cells": payload.get("cells"),
            "tables": payload.get("tables"),
            "pages": metas,
            "transforms": pages_mod.source_transforms(middle_json),
            "sidecar_expected": "附加 *table_cells*.json",
        }
        try:
            atomic_write_json(cache_path, view)
        except OSError:
            pass
        return view

    def blocks_view(self, task_id: str, *, refresh: bool = False) -> dict[str, Any]:
        """获取非表格内容块视图（读取/生成 output/document_blocks.json）。"""
        directory = self.task_dir(task_id)
        task = self.get_task(task_id)
        middle_json = pages_mod.load_middle_json(directory / "output")
        payload = blocks_mod.load_or_build_document_blocks(directory, task_id, middle_json, refresh=refresh)
        blocks = payload.get("blocks") or []
        return {
            "task_id": task_id,
            "schema": payload.get("schema"),
            "version": payload.get("version"),
            "generated_at": payload.get("generated_at"),
            "source": payload.get("source"),
            "file": "output/document_blocks.json",
            "coordinate_system": payload.get("coordinate_system"),
            "stats": payload.get("stats") or blocks_mod.summarize_blocks(blocks),
            "blocks": blocks,
            "has_middle_json": isinstance(middle_json, dict),
        }

    def read_log(self, task_id: str, *, tail: int | None = None) -> str:
        """读取任务日志文本（可选行数）。"""
        directory = self.task_dir(task_id)
        path = directory / "task.log"
        if not path.is_file():
            return ""
        text = path.read_text(encoding="utf-8", errors="replace")
        if tail:
            lines = text.splitlines()
            return "\n".join(lines[-tail:])
        return text


def _tail_text(path: Path, lines: int) -> str:
    """读取文件末尾若干行。"""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    return "\n".join(text.splitlines()[-lines:])


def _server_steps(task: dict[str, Any], runner_meta: dict[str, Any]) -> list[dict[str, Any]]:
    """合并服务端排队/子进程阶段耗时，形成实际步骤列表。"""
    steps: list[dict[str, Any]] = []
    steps.append({"step": "上传校验 + 生成执行方案", "ms": None, "status": "ok", "detail": f"文件 {task.get('filename')}（{task.get('size_bytes')} 字节），档位 {task.get('tier')}"})
    if task.get("queue_ms") is not None:
        steps.append({"step": "排队等待", "ms": task.get("queue_ms"), "status": "ok", "detail": "解析并发度 1（默认），等待前序任务完成" if task.get("queue_ms", 0) > 500 else "无需等待"})
    for stage in runner_meta.get("stages") or []:
        if isinstance(stage, dict):
            steps.append({"step": stage.get("step"), "ms": stage.get("ms"), "status": "ok", "detail": ""})
    if runner_meta.get("parse_mode"):
        steps.append({"step": "实际解析结果", "ms": None, "status": "ok", "detail": f"档位 {runner_meta.get('tier_actual')}，parse_mode={runner_meta.get('parse_mode')}，页数 {runner_meta.get('pages')}，表格 {runner_meta.get('tables')}，单元格 {runner_meta.get('cells')}"})
    steps.append({"step": "统计产物与单元格", "ms": None, "status": "ok", "detail": "加载 middle_json 扩展 / 附加 *table_cells*.json，汇总页图与单元格视图"})
    return steps


def kill_all_processes(manager: TaskManager) -> None:
    """服务退出时终止仍在运行的解析子进程（供 atexit/关停调用）。"""
    with manager._lock:
        procs = list(manager._procs.items())
    for task_id, proc in procs:
        manager._cancel_requested.add(task_id)
        _kill_process_tree(proc)


def _kill_process_tree(proc: subprocess.Popen[bytes]) -> None:
    """终止子进程及其子进程树（Windows 用 taskkill /T /F）。"""
    if proc.poll() is not None:
        return
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True,
                timeout=15,
                creationflags=0x08000000,
                check=False,
            )
        else:
            proc.terminate()
    except Exception:  # noqa: BLE001
        pass
    try:
        if proc.poll() is None:
            proc.kill()
    except Exception:  # noqa: BLE001
        pass
