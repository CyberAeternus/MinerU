"""解析子进程入口：调用仓库现有解析管线并把产物写到任务输出目录。

用法（由工作台服务启动，不直接面向用户）：
  python -m workbench.runner --input <file> --output <dir> --tier basic --ocr-mode auto --pages ""

标准输出中的 `@@WF_PROGRESS {json}` 行用于向服务端报告阶段；结束时写 output/../runner_meta.json
并在最后一行输出 `@@WF_RESULT {json}`。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import traceback
from pathlib import Path
from typing import Any


def _emit(marker: str, payload: dict[str, Any]) -> None:
    """向 stdout 输出机器可读标记行（同时保留在任务日志中）。"""
    try:
        sys.stdout.write(f"{marker} {json.dumps(payload, ensure_ascii=False)}\n")
        sys.stdout.flush()
    except Exception:  # noqa: BLE001
        pass


def _now_iso() -> str:
    """当前 ISO 时间。"""
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def main(argv: list[str] | None = None) -> int:
    """运行一次解析并写出产物与 runner_meta.json。"""
    parser = argparse.ArgumentParser(description="Workbench parse runner")
    parser.add_argument("--input", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--tier", default="standard")
    parser.add_argument("--pages", default="")
    parser.add_argument("--ocr-mode", default="auto")
    parser.add_argument("--meta", default="")
    args = parser.parse_args(argv)

    # 确保优先导入当前工作区（worktree）内的 mineru，而不是其它可编辑安装路径
    repo_root = str(Path(__file__).resolve().parent.parent)
    if repo_root in sys.path:
        sys.path.remove(repo_root)
    sys.path.insert(0, repo_root)

    output_dir = Path(args.output)
    output_dir.mkdir(parents=True, exist_ok=True)
    meta_path = Path(args.meta) if args.meta else output_dir.parent / "runner_meta.json"
    t0 = time.perf_counter()
    stages: list[dict[str, Any]] = []
    meta: dict[str, Any] = {
        "ok": False,
        "started_at": _now_iso(),
        "finished_at": None,
        "tier_requested": args.tier,
        "tier_actual": None,
        "parse_mode": None,
        "stages": stages,
        "error": None,
        "pages": None,
        "tables": None,
        "cells": None,
        "elapsed_ms": None,
        "mineru_file": None,
        "python": sys.executable,
    }
    try:
        _emit("@@WF_PROGRESS", {"stage": "import", "message": "加载解析管线（mineru.parser）…"})
        t = time.perf_counter()
        import mineru  # noqa: F401
        from mineru.parser import parse as mineru_parse
        from mineru.parser.writer import FileBasedDataWriter

        meta["mineru_file"] = str(Path(mineru.__file__).resolve())
        stages.append({"step": "导入解析模块", "ms": int((time.perf_counter() - t) * 1000)})

        _emit("@@WF_PROGRESS", {"stage": "parse", "message": f"执行解析（档位 {args.tier}，OCR 模式 {args.ocr_mode}）…"})
        t = time.perf_counter()
        result = mineru_parse(
            args.input,
            tier=args.tier,
            ocr_mode=args.ocr_mode,
            page_range=args.pages or "",
        )
        parse_ms = int((time.perf_counter() - t) * 1000)
        stages.append({"step": "模型解析（parse）", "ms": parse_ms})

        _emit("@@WF_PROGRESS", {"stage": "save", "message": "写出 Markdown / Middle JSON / Structured Content 与素材…"})
        t = time.perf_counter()
        writer = FileBasedDataWriter(str(output_dir))
        result.save(writer)
        stages.append({"step": "写出产物（result.save）", "ms": int((time.perf_counter() - t) * 1000)})

        # 读取写出后的 Middle JSON 统计实际执行信息
        t = time.perf_counter()
        middle: dict[str, Any] = {}
        try:
            with open(output_dir / "middle_json.json", "r", encoding="utf-8") as handle:
                middle = json.load(handle)
        except (OSError, ValueError):
            middle = result.to_dict() if hasattr(result, "to_dict") else {}
        extensions = middle.get("extensions") if isinstance(middle.get("extensions"), dict) else {}
        mineru_ext = extensions.get("mineru") if isinstance(extensions.get("mineru"), dict) else {}
        meta["tier_actual"] = mineru_ext.get("tier") or args.tier
        meta["parse_mode"] = mineru_ext.get("parse_mode")
        pages = middle.get("pages") if isinstance(middle.get("pages"), list) else []
        meta["pages"] = len(pages)
        table_count = 0
        for page in pages:
            for block in (page or {}).get("blocks") or []:
                if isinstance(block, dict) and block.get("type") == "table":
                    table_count += 1
        meta["tables"] = table_count
        cells = extensions.get("mineru_table_cells")
        extension_count = len(cells) if isinstance(cells, list) else 0
        meta["cells_extension"] = extension_count
        sidecar_count = 0
        sidecar_path = output_dir / "table_cells.json"
        if sidecar_path.is_file():
            try:
                with open(sidecar_path, "r", encoding="utf-8") as handle:
                    sidecar = json.load(handle)
                side_cells = sidecar.get("cells") if isinstance(sidecar, dict) else None
                if isinstance(side_cells, list):
                    sidecar_count = sum(1 for c in side_cells if isinstance(c, dict) and c.get("bbox") is not None)
                    meta["table_cells"] = {"file": "table_cells.json", "schema": sidecar.get("schema"), "cells": len(side_cells), "localized": sidecar_count}
            except (OSError, ValueError):
                meta["table_cells"] = {"file": "table_cells.json", "error": "unreadable"}
        meta["cells"] = extension_count or sidecar_count
        meta["mineru_extensions"] = sorted(extensions.keys()) if isinstance(extensions, dict) else []
        stages.append({"step": "统计输出产物", "ms": int((time.perf_counter() - t) * 1000)})

        meta["ok"] = True
        _emit("@@WF_PROGRESS", {"stage": "done", "message": "解析完成"})
    except Exception as exc:  # noqa: BLE001 - 子进程边界：把完整错误写回 meta 与日志
        meta["error"] = f"{type(exc).__name__}: {exc}"
        traceback.print_exc()
        _emit("@@WF_PROGRESS", {"stage": "failed", "message": f"解析失败：{type(exc).__name__}: {exc}"})
    finally:
        meta["finished_at"] = _now_iso()
        meta["elapsed_ms"] = int((time.perf_counter() - t0) * 1000)
        try:
            with open(meta_path, "w", encoding="utf-8") as handle:
                json.dump(meta, handle, ensure_ascii=False, indent=2)
        except OSError:
            pass
        _emit("@@WF_RESULT", {k: meta.get(k) for k in ("ok", "tier_actual", "parse_mode", "pages", "tables", "cells", "elapsed_ms", "error")})
    return 0 if meta["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
