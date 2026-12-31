"""识别后端、公共 IR（ocr-ir/1）、能力降级与跨后端复核测试。"""

from __future__ import annotations

import io
import json
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from workbench.backends import (
    BackendError,
    backend_label,
    degradations_for,
    get_backend,
    list_backends,
    profile_capabilities,
)
from workbench.core import blocks as blocks_mod
from workbench.core import cells as cells_mod
from workbench.core import corpus as corpus_mod
from workbench.core import ir_artifacts
from workbench.core import ocr_ir
from workbench.core import pages as pages_mod
from workbench.core import review as review_mod
from workbench.core import rules as rules_mod
from workbench.core.ocr_ir import OCR_IR_SCHEMA, ir_stats, validate_ir

ROOT = Path(__file__).resolve().parents[2]
FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures" / "paddleocr_vl_fixture"
FIXTURE_IR = FIXTURE_DIR / "ocr_ir.json"


def _fixture() -> dict[str, Any]:
    data = json.loads(FIXTURE_IR.read_text(encoding="utf-8"))
    assert data["fixture"]["synthetic"] is True  # 明确标注为合成 fixture
    return data


def _sample_mineru_middle() -> dict[str, Any]:
    """构造含 header/text/doc_title/list/image(seal)/table(caption/footnote)/page_number 与旋转页的 Middle JSON。"""
    return {
        "schema": "docvortex.middle",
        "schema_version": "2.1",
        "metadata": {"file_suffix": "pdf", "producer": {"name": "mineru", "version": "4.5.8-test"}},
        "extensions": {
            "mineru": {"tier": "basic", "parse_mode": "ocr"},
            "mineru_source_transforms": {"1": [[0.0, 1.0, 0.0], [-1.0, 0.0, 1.0], [0.0, 0.0, 1.0]]},
            "mineru_table_cells": [
                {"page_idx": 0, "table_index": 5, "row": 0, "col": 0, "row_span": 1, "col_span": 1, "bbox": [0.1, 0.6, 0.5, 0.74], "text": "A", "html": "A"},
                {"page_idx": 0, "table_index": 5, "row": 0, "col": 1, "row_span": 1, "col_span": 1, "bbox": [0.5, 0.6, 0.9, 0.74], "text": "B", "html": "B"},
            ],
        },
        "pages": [
            {
                "page_idx": 0,
                "blocks": [
                    {"type": "header", "index": 0, "bbox": [0.7, 0.06, 0.92, 0.1], "content": [{"type": "text", "content": "ACME Ltd"}]},
                    {"type": "text", "index": 1, "bbox": [0.1, 0.15, 0.5, 0.2], "content": [{"type": "text", "content": "Invoice No. 4200027963"}]},
                    {"type": "doc_title", "index": 2, "bbox": [0.1, 0.12, 0.4, 0.14], "content": [{"type": "text", "content": "Proforma Invoice"}]},
                    {
                        "type": "table", "index": 5, "bbox": [0.1, 0.6, 0.9, 0.88],
                        "content": [
                            {"type": "table_caption", "index": 6, "bbox": [0.1, 0.58, 0.4, 0.6], "content": [{"type": "text", "content": "Table 1 caption"}]},
                            {"type": "table_body", "index": 5, "bbox": [0.1, 0.6, 0.9, 0.88], "content": "<table><tr><td>A</td><td>B</td></tr></table>"},
                            {"type": "table_footnote", "index": 7, "bbox": [0.1, 0.88, 0.5, 0.9], "content": [{"type": "text", "content": "Source: ACME"}]},
                        ],
                    },
                    {"type": "image", "index": 8, "sub_type": "seal", "bbox": [0.6, 0.7, 0.8, 0.85], "content": [{"type": "image_body", "image_path": "images/page_0_image_8.webp", "content": "SEAL OCR"}]},
                    {"type": "page_number", "index": 9, "bbox": [0.8, 0.92, 0.92, 0.94], "content": [{"type": "text", "content": "Page 1/2"}]},
                ],
            },
            {"page_idx": 1, "blocks": [{"type": "text", "index": 0, "bbox": [0.1, 0.2, 0.3, 0.4], "content": [{"type": "text", "content": "Rotated page text"}]}]},
        ],
    }


def _write_task_shell(task_dir: Path, *, task_id: str, middle: dict[str, Any], sha: str = "a" * 64, backend: str | None = "mineru", pdf: bool = False) -> dict[str, Any]:
    (task_dir / "output").mkdir(parents=True, exist_ok=True)
    (task_dir / "output" / "middle_json.json").write_text(json.dumps(middle, ensure_ascii=False), encoding="utf-8")
    (task_dir / "output" / "markdown.md").write_text("# demo\n", encoding="utf-8")
    source_path = task_dir / "input" / "a.pdf"
    if pdf:
        from PIL import Image

        source_path.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (200, 280), (255, 255, 255)).save(source_path, "PDF")
    task: dict[str, Any] = {
        "id": task_id, "created_at": "2026-12-31T00:00:00+08:00", "updated_at": "2026-12-31T00:00:00+08:00",
        "filename": "a.pdf", "suffix": "pdf", "size_bytes": 1, "sha256": sha, "source_file": "input/a.pdf",
        "source_path": str(source_path), "tier": "basic", "page_range": "", "ocr_mode": "auto",
        "status": "succeeded", "auto_start": True, "progress": {"stage": "done", "message": "", "percent": 100},
        "tier_actual": "basic", "parse_mode": "ocr", "started_at": None, "finished_at": "2026-12-31T00:00:01+08:00",
        "elapsed_ms": 1, "queue_ms": 0, "error": None, "error_detail": None, "plan": {}, "runner_meta": None, "summary": None, "artifacts": None,
    }
    if backend is not None:
        task["backend"] = backend
    (task_dir / "task.json").write_text(json.dumps(task, ensure_ascii=False), encoding="utf-8")
    return task


# ---------------------------------------------------------------------------
# IR 校验与往返
# ---------------------------------------------------------------------------


def test_ir_fixture_is_valid_and_roundtrips(tmp_path: Path) -> None:
    data = _fixture()
    assert validate_ir(data) == []
    assert data["schema_version"] == OCR_IR_SCHEMA
    assert data["capabilities"]["cell_bbox"] is False and data["table_cells"] == []
    out = tmp_path / "ocr_ir.json"
    ocr_ir.write_ir_file(out, data)
    loaded, errors = ocr_ir.load_ir_file(out)
    assert errors == [] and loaded == data
    stats = ocr_ir.ir_stats(loaded)
    assert stats["pages"] == 1 and stats["tables"] == 1 and stats["table_cells"] == 0 and stats["blocks"] == len(data["blocks"])


def test_ir_validation_rejects_contract_violations() -> None:
    base = _fixture()
    assert validate_ir({**base, "schema_version": "ocr-ir/2"})
    bad_bool = json.loads(json.dumps(base))
    bad_bool = json.loads(json.dumps(base))
    bad_bool["capabilities"]["cell_bbox"] = "yes"
    assert any("cell_bbox" in e for e in validate_ir(bad_bool))
    # cell_bbox=false 却伪造单元格坐标
    fake_cells = json.loads(json.dumps(base))
    fake_cells["table_cells"] = [{"id": "p0-t0-r0c0", "table_id": "p0-t0", "page": 0, "row": 0, "col": 0, "row_span": 1, "col_span": 1, "bbox": [0.1, 0.1, 0.2, 0.2], "text": "x", "html": "x"}]
    assert any("cell_bbox=false" in e for e in validate_ir(fake_cells))
    # block_bbox=false 却有 bbox
    bad_block_bbox = json.loads(json.dumps(base))
    bad_block_bbox["capabilities"]["block_bbox"] = False
    assert any("block_bbox=false" in e for e in validate_ir(bad_block_bbox))
    # bbox 越界 / 非法类型 / 重复 id / 未知类型 / polygon 伪造
    bad_bbox = json.loads(json.dumps(base))
    bad_bbox["blocks"][0]["bbox"] = [0.1, 0.2, 1.4, 0.3]
    assert any("blocks[0].bbox" in e for e in validate_ir(bad_bbox))
    bad_type = json.loads(json.dumps(base))
    bad_type["blocks"][0]["type"] = "unknown_thing"
    assert any("type 不支持" in e for e in validate_ir(bad_type))
    dup = json.loads(json.dumps(base))
    dup["blocks"][1]["id"] = dup["blocks"][0]["id"]
    assert any("重复" in e for e in validate_ir(dup))
    poly = json.loads(json.dumps(base))
    poly["blocks"][0]["polygon"] = [[0.1, 0.1], [0.2, 0.1], [0.2, 0.2]]
    assert any("polygon" in e for e in validate_ir(poly))
    bad_cell = json.loads(json.dumps(base))
    bad_cell["table_cells"] = [{"id": "c1", "table_id": "missing", "page": 0, "row": 0, "col": 0, "row_span": 1, "col_span": 1, "bbox": None}]
    errs = validate_ir(bad_cell)
    assert any("table_id=missing" in e for e in errs) and any("bbox 缺失" in e for e in errs)


# ---------------------------------------------------------------------------
# MinerU 适配器
# ---------------------------------------------------------------------------


def test_mineru_ir_adapter_builds_contract_from_artifacts(tmp_path: Path) -> None:
    middle = _sample_mineru_middle()
    task_id = "20261231-000001-abcdef"
    task_dir = tmp_path / task_id
    task = _write_task_shell(task_dir, task_id=task_id, middle=middle, pdf=True)
    task.update({"tier": "basic", "tier_actual": "basic", "sha256": "b" * 64, "filename": "demo.pdf"})
    (task_dir / "output" / "markdown.md").write_text("# 发票 demo\n\n<table><tr><td>A</td><td>B</td></tr></table>\n", encoding="utf-8")
    cells_payload, _ = pages_mod.load_task_cells(task_dir, task_dir / "output")
    assert cells_payload["source"] == "middle_json" and len(cells_payload["cells"]) == 2
    ir, errors = ir_artifacts.write_mineru_ir(task_dir, task, middle, cells_payload)
    assert errors == []
    assert ir is not None
    assert ir_artifacts.ir_path(task_dir).is_file()
    assert validate_ir(ir) == []
    assert ir["backend"]["id"] == "mineru" and ir["backend"]["profile"] == "basic"
    assert ir["backend"]["version"] == "4.5.8-test"
    assert ir["source"] == {"file": "demo.pdf", "sha256": "b" * 64, "page_count": 2}
    caps = ir["capabilities"]
    assert caps["cell_bbox"] is True and caps["block_bbox"] is True
    assert caps["confidence"] == "none" and caps["polygon"] is False
    assert caps["html_tables"] is True and caps["chart_seal_default_image"] is True
    assert ir["doc"]["postprocess_markdown"].startswith("# 发票 demo")
    # 块类型映射、顺序、表格块与表题/表注 parent_table、单元格 id/bbox
    by_type = {b["type"] for b in ir["blocks"]}
    assert {"header", "text", "doc_title", "table", "table_caption", "table_footnote", "seal", "page_number"} <= by_type
    p0_blocks = [b for b in ir["blocks"] if b["page"] == 0]
    assert [b["order"] for b in p0_blocks] == list(range(len(p0_blocks)))
    assert all(b["id"] == f"p0-b{b['order']}" for b in p0_blocks)
    table_block = next(b for b in p0_blocks if b["type"] == "table")
    assert table_block["html"].startswith("<table>") and table_block["bbox"] == [0.1, 0.6, 0.9, 0.88]
    caption = next(b for b in p0_blocks if b["type"] == "table_caption")
    assert caption["parent_table"] == "p0-t0" and caption["text"] == "Table 1 caption"
    assert next(b for b in p0_blocks if b["type"] == "seal")["image_path"] == "images/page_0_image_8.webp"
    assert len(ir["tables"]) == 1
    table = ir["tables"][0]
    assert table["id"] == "p0-t0" and table["block_id"] == table_block["id"]
    assert (table["n_row"], table["n_col"]) == (1, 2) and table["merged_across_pages"] is False
    assert [c["id"] for c in ir["table_cells"]] == ["p0-t0-r0c0", "p0-t0-r0c1"]
    assert ir["table_cells"][0]["text"] == "A" and ir["table_cells"][0]["bbox"] == [0.1, 0.6, 0.5, 0.74]
    # 旋转页：source_bbox 已投影回原页
    p1 = [b for b in ir["blocks"] if b["page"] == 1][0]
    assert p1["bbox"] == [0.2, 0.7, 0.4, 0.9] and p1.get("layout_bbox") == [0.1, 0.2, 0.3, 0.4]
    # pages 含实际页尺寸，页图路径相对输出目录
    assert [p["index"] for p in ir["pages"]] == [0, 1]
    assert all(p["image"] == f"pages/page_{p['index']}.png" for p in ir["pages"])
    assert ir["pages"][0]["width"] > 0 and ir["pages"][0]["height"] > 0
    # 页图补齐输出到 output/pages/
    assert (task_dir / "output" / "pages" / "page_0.png").is_file()


def test_mineru_ir_adapter_flash_without_cells_sets_cell_bbox_false(tmp_path: Path) -> None:
    middle = _sample_mineru_middle()
    middle["extensions"].pop("mineru_table_cells", None)
    task_id = "20261231-000002-abcdef"
    task_dir = tmp_path / task_id
    task = _write_task_shell(task_dir, task_id=task_id, middle=middle)
    task.update({"tier": "flash", "tier_actual": "flash"})
    cells_payload, _ = pages_mod.load_task_cells(task_dir, task_dir / "output")
    assert cells_payload["cells"] == []
    ir, errors = ir_artifacts.write_mineru_ir(task_dir, task, middle, cells_payload, materialize_pages=False)
    assert errors == [] and ir is not None
    assert ir["backend"]["profile"] == "flash"
    assert ir["capabilities"]["cell_bbox"] is False
    assert ir["table_cells"] == []
    assert ir["tables"][0]["id"] == "p0-t0" and ir["tables"][0]["n_row"] == 1 and ir["tables"][0]["n_col"] == 2


# ---------------------------------------------------------------------------
# 后端注册表
# ---------------------------------------------------------------------------


def test_backend_registry_matrix_and_paddle_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("WORKBENCH_PADDLE_ADAPTER_CMD", raising=False)
    backends = list_backends(env={"WORKBENCH_PADDLE_ADAPTER_CMD": ""}, repo_root=ROOT)
    ids = [b["id"] for b in backends]
    assert ids == ["mineru", "paddleocr_vl"]
    mineru = get_backend("mineru", env={"WORKBENCH_PADDLE_ADAPTER_CMD": ""}, repo_root=ROOT)
    assert mineru is not None and mineru["available"] is True
    assert [p["id"] for p in mineru["profiles"]] == ["flash", "basic", "standard", "advanced"]
    assert profile_capabilities("mineru", "flash")["cell_bbox"] is False
    assert profile_capabilities("mineru", "flash")["confidence"] == "none"
    assert profile_capabilities("mineru", "basic")["cell_bbox"] is True
    # MinerU 各档块级版面检测分（弱信号）→ layout_only；basic 单元格有多边形；standard 只有 bbox
    assert profile_capabilities("mineru", "basic")["confidence"] == "layout_only"
    assert profile_capabilities("mineru", "basic")["polygon"] is True
    assert profile_capabilities("mineru", "standard")["confidence"] == "layout_only"
    assert profile_capabilities("mineru", "standard")["polygon"] is False
    assert profile_capabilities("mineru", "standard")["multi_page_postprocess"] == []
    paddle = get_backend("paddleocr_vl", env={"WORKBENCH_PADDLE_ADAPTER_CMD": ""}, repo_root=ROOT)
    assert paddle is not None
    assert paddle["available"] is False and paddle["configured"] is False
    assert "WORKBENCH_PADDLE_ADAPTER_CMD" in paddle["unavailable_reason"]
    assert paddle["profiles"][0]["id"] == "v1.8"
    caps = paddle["profiles"][0]["capabilities"]
    assert caps["cell_bbox"] is True and caps["block_bbox"] is True and caps["html_tables"] is True
    assert caps["confidence"] == "layout_only" and caps["polygon"] is True
    assert caps["chart_seal_default_image"] is True
    assert caps["multi_page_postprocess"] == ["merge_tables", "relevel_titles"]
    badges = {b["key"]: b for b in paddle["profiles"][0]["capability_badges"]}
    assert badges["cell_bbox"]["enabled"] is True and badges["polygon"]["enabled"] is True
    assert "多边形" in badges["polygon"]["text"]
    # 新能力不再触发单元格/多边形降级；仍保留布局级弱置信度说明
    deg = degradations_for(caps)
    assert not any("不提供单元格级坐标" in d for d in deg)
    assert not any("多边形坐标不支持" in d for d in deg)
    assert any("布局级弱置信度" in d for d in deg)
    # 旧 IR/旧能力（cell_bbox=false, polygon=false）仍按降级文案
    old_caps = {**caps, "cell_bbox": False, "polygon": False}
    assert any("不提供单元格级坐标" in d for d in degradations_for(old_caps))
    assert any("多边形坐标不支持" in d for d in degradations_for(old_caps))
    assert any("不提供单元格级坐标" in d for d in degradations_for(profile_capabilities("mineru", "flash")))
    assert backend_label("paddleocr_vl") == "PaddleOCR-VL"


def test_paddle_adapter_status_available_with_existing_script(tmp_path: Path) -> None:
    script = tmp_path / "adapter.py"
    script.write_text("print('ok')\n", encoding="utf-8")
    env = {"WORKBENCH_PADDLE_ADAPTER_CMD": f'"{sys.executable}" "{script}"'}
    paddle = get_backend("paddleocr_vl", env=env, repo_root=ROOT)
    assert paddle is not None and paddle["available"] is True and paddle["unavailable_reason"] == ""
    missing = get_backend("paddleocr_vl", env={"WORKBENCH_PADDLE_ADAPTER_CMD": f'"{sys.executable}" "{tmp_path / "nope.py"}"'}, repo_root=ROOT)
    assert missing is not None and missing["available"] is False and "不存在" in missing["unavailable_reason"]
    from workbench.backends import paddleocr_vl as paddle_mod

    argv = paddle_mod.build_adapter_command(input_path=tmp_path / "a.pdf", output_dir=tmp_path / "out", pages="1-2", env=env, repo_root=ROOT)
    assert argv[0] == sys.executable and argv[1] == str(script)
    assert "--pages" in argv and argv[argv.index("--pages") + 1] == "1-2"
    assert str((tmp_path / "a.pdf").resolve()) in argv and str((tmp_path / "out").resolve()) in argv
    with pytest.raises(BackendError):
        paddle_mod.build_adapter_command(input_path=tmp_path / "a.pdf", output_dir=tmp_path / "out", env={"WORKBENCH_PADDLE_ADAPTER_CMD": ""}, repo_root=ROOT)


# ---------------------------------------------------------------------------
# PaddleOCR-VL 外部适配器子进程（fake adapter + fixture IR，不依赖真实运行时）
# ---------------------------------------------------------------------------


def _make_fake_adapter(tmp_path: Path) -> Path:
    script = tmp_path / "fake_paddle_adapter.py"
    script.write_text(
        "\n".join(
            [
                "import argparse, json, shutil, sys",
                "from pathlib import Path",
                "parser = argparse.ArgumentParser()",
                "parser.add_argument('--input', required=True)",
                "parser.add_argument('--output-dir', required=True)",
                "parser.add_argument('--pages', default='')",
                "args = parser.parse_args()",
                f"src = Path(r'{FIXTURE_DIR}')",
                "out = Path(args.output_dir)",
                "out.mkdir(parents=True, exist_ok=True)",
                "shutil.copy2(src / 'ocr_ir.json', out / 'ocr_ir.json')",
                "shutil.copytree(src / 'pages', out / 'pages', dirs_exist_ok=True)",
                "record = {'input': args.input, 'output_dir': args.output_dir, 'pages': args.pages, 'python': sys.executable}",
                "(out.parent / 'adapter_invocation.json').write_text(json.dumps(record), encoding='utf-8')",
                "print('@@WF_PROGRESS ' + json.dumps({'stage': 'parse', 'message': 'fake PaddleOCR-VL adapter 运行中'}))",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    return script


def _wait_done(manager: Any, task_id: str, timeout: float = 40.0) -> dict[str, Any]:
    deadline = time.time() + timeout
    while time.time() < deadline:
        task = manager.get_task(task_id)
        if task.get("status") not in ("queued", "running"):
            return task
        time.sleep(0.15)
    raise AssertionError(f"task {task_id} not finished in {timeout}s")


def test_paddle_backend_subprocess_runs_adapter_and_degrades_cells(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from workbench.tasks import ApiError, TaskManager

    adapter = _make_fake_adapter(tmp_path)
    monkeypatch.setenv("WORKBENCH_PADDLE_ADAPTER_CMD", f'"{sys.executable}" "{adapter}"')
    manager = TaskManager(data_dir=tmp_path / "data", repo_root=ROOT)
    try:
        summary = manager.create_task(
            filename="fixture.png",
            stream=io.BytesIO(b"fake-image-bytes"),
            tier="v1.8",
            page_range="",
            ocr_mode="auto",
            auto_start=False,
            backend="paddleocr_vl",
        )
        task_id = summary["id"]
        assert summary["backend"] == "paddleocr_vl" and summary["backend_label"] == "PaddleOCR-VL"
        assert summary["tier"] == "v1.8"
        plan = summary["plan"]
        # 注册表静态能力已更新（cell_bbox/polygon=true）；实际行为以适配器写出的 IR capabilities 为准（本测试 fixture 是旧 IR）
        assert plan["backend"] == "paddleocr_vl" and plan["capabilities"]["cell_bbox"] is True
        assert plan["capabilities"]["polygon"] is True
        assert plan["degradations"] and any("布局级弱置信度" in d for d in plan["degradations"])
        manager.start_task(task_id)
        task = _wait_done(manager, task_id)
        assert task["status"] == "succeeded", task.get("error")
        assert task["tier_actual"] == "v1.8" and task["parse_mode"] == "ocr"
        assert task["capabilities"]["cell_bbox"] is False and task["capabilities"]["confidence"] == "layout_only"
        assert task["capabilities_source"] == "ir"
        # CLI 契约：--input 绝对路径、--output-dir 为任务 output 目录
        invocation = json.loads((tmp_path / "data" / task_id / "adapter_invocation.json").read_text(encoding="utf-8"))
        assert Path(invocation["input"]).is_absolute() and Path(invocation["output_dir"]).is_absolute()
        assert Path(invocation["output_dir"]) == (tmp_path / "data" / task_id / "output").resolve()
        # 产物
        task_dir = tmp_path / "data" / task_id
        assert (task_dir / "output" / "ocr_ir.json").is_file()
        assert (task_dir / "output" / "document_blocks.json").is_file()
        assert (task_dir / "output" / "pages" / "page_0.png").is_file()
        summary_meta = task["summary"]
        assert summary_meta["has_ocr_ir"] is True and summary_meta["cells"] == 0 and summary_meta["tables"] == 1
        assert summary_meta["blocks"] == 16
        # run_log 记录 backend
        run_log = json.loads((task_dir / "run_log.json").read_text(encoding="utf-8"))
        parse_events = [e for e in run_log if e.get("kind") == "parse"]
        assert parse_events and parse_events[-1]["backend"] == "paddleocr_vl"
        assert parse_events[-1]["actual"]["backend"] == "paddleocr_vl"
        assert any("cell_bbox=false" in d for d in parse_events[-1]["deviations"])
        # cells 视图：无单元格、表格 HTML 只读栅格、能力矩阵
        view = manager.cells_view(task_id)
        assert view["backend"] == "paddleocr_vl" and view["cell_bbox"] is False
        assert view["capabilities"]["cell_bbox"] is False and view["confidence_level"] == "layout_only"
        assert view["cells"] == [] and view["source"] is None
        assert "不提供单元格级坐标" in (view["reason"] or "")
        assert view["stats"]["table_count"] == 1 and view["stats"]["tables_with_cells"] == 0
        table = view["tables"][0]
        assert table["has_cells"] is False and table["cell_ids"] == []
        assert table["format"] == "html" and table["html_cells"] and table["rows"] == 4 and table["cols"] == 6
        assert view["pages"][0]["px_w"] == 1240 and view["pages"][0]["render_kind"] == "ir"
        assert view["degradations"]
        # blocks 视图：不含 table 块，含置信度弱信号与能力
        bview = manager.blocks_view(task_id)
        assert bview["source"] == "ocr_ir" and bview["confidence_level"] == "layout_only"
        assert bview["stats"]["block_count"] == 16
        assert all(b["type"] != "table" for b in bview["blocks"])
        assert any(b["type"] == "seal" for b in bview["blocks"])
        assert any(b["confidence"] is not None for b in bview["blocks"])
        # IR 视图与页图
        ir_view = manager.ir_view(task_id)
        assert ir_view["present"] is True and ir_view["errors"] == [] and ir_view["stats"]["table_cells"] == 0
        assert ir_view["ir"]["backend"]["id"] == "paddleocr_vl"
        png = pages_mod.render_page_image(task_dir, task, 0)
        assert png and png[:8] == b"\x89PNG\r\n\x1a\n"
        # 适配器未配置时明确报错、不建任务
        monkeypatch.delenv("WORKBENCH_PADDLE_ADAPTER_CMD", raising=False)
        before = set(p.name for p in (tmp_path / "data").iterdir())
        with pytest.raises(ApiError) as exc:
            manager.create_task(filename="fixture.png", stream=io.BytesIO(b"x"), tier="v1.8", page_range="", ocr_mode="auto", auto_start=False, backend="paddleocr_vl")
        assert exc.value.code == "backend_unavailable" and "WORKBENCH_PADDLE_ADAPTER_CMD" in exc.value.message
        assert set(p.name for p in (tmp_path / "data").iterdir()) == before
        # 不支持的档位 / 后端
        with pytest.raises(ApiError) as exc2:
            manager.create_task(filename="fixture.png", stream=io.BytesIO(b"x"), tier="standard", page_range="", ocr_mode="auto", auto_start=False, backend="paddleocr_vl")
        assert exc2.value.code == "invalid_tier"
        with pytest.raises(ApiError) as exc3:
            manager.create_task(filename="fixture.png", stream=io.BytesIO(b"x"), tier="v1.8", page_range="", ocr_mode="auto", auto_start=False, backend="nope")
        assert exc3.value.code == "invalid_backend"
    finally:
        manager._executor.shutdown(wait=False)


def test_paddle_adapter_invalid_ir_fails_honestly(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from workbench.tasks import TaskManager

    script = tmp_path / "bad_adapter.py"
    script.write_text(
        "\n".join(
            [
                "import argparse",
                "from pathlib import Path",
                "parser = argparse.ArgumentParser()",
                "parser.add_argument('--input', required=True)",
                "parser.add_argument('--output-dir', required=True)",
                "parser.add_argument('--pages', default='')",
                "args = parser.parse_args()",
                "out = Path(args.output_dir)",
                "out.mkdir(parents=True, exist_ok=True)",
                "(out / 'ocr_ir.json').write_text('{\"schema_version\": \"ocr-ir/1\", \"backend\": {\"id\": \"paddleocr_vl\"}}', encoding='utf-8')",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("WORKBENCH_PADDLE_ADAPTER_CMD", f'"{sys.executable}" "{script}"')
    manager = TaskManager(data_dir=tmp_path / "data", repo_root=ROOT)
    try:
        summary = manager.create_task(filename="fixture.png", stream=io.BytesIO(b"x"), tier="v1.8", page_range="", ocr_mode="auto", auto_start=True, backend="paddleocr_vl")
        task = _wait_done(manager, summary["id"])
        assert task["status"] == "failed" and "未通过契约校验" in (task.get("error") or "")
    finally:
        manager._executor.shutdown(wait=False)


# ---------------------------------------------------------------------------
# 导入已有 IR / API / 降级 / 跨后端复核
# ---------------------------------------------------------------------------


def test_import_ir_api_and_backward_compatible_old_task(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient

    from workbench.server import create_app

    data_dir = tmp_path / "data"
    old_id = "20261231-000003-abcdef"
    old_dir = data_dir / old_id
    _write_task_shell(old_dir, task_id=old_id, middle=_sample_mineru_middle(), backend=None)
    app = create_app(data_dir=data_dir, repo_root=ROOT)
    client = TestClient(app)
    # 后端注册表
    backends = client.get("/api/backends").json()
    ids = [b["id"] for b in backends["backends"]]
    assert ids == ["mineru", "paddleocr_vl"]
    assert "capabilities" in backends["labels"]
    # 导入 fixture IR
    resp = client.post("/api/import-ir", json={"path": str(FIXTURE_DIR)})
    assert resp.status_code == 200, resp.text
    imported = resp.json()
    task_id = imported["id"]
    assert imported["backend"] == "paddleocr_vl" and imported["backend_label"] == "PaddleOCR-VL"
    assert imported["tier"] == "v1.8"
    assert imported["capabilities"]["cell_bbox"] is False
    assert imported["sha256"] == _fixture()["source"]["sha256"]
    assert imported["plan"]["kind"] == "import_ir" and imported["plan"]["backend"] == "paddleocr_vl"
    task_dir = data_dir / task_id
    assert (task_dir / "output" / "ocr_ir.json").is_file()
    assert (task_dir / "output" / "pages" / "page_0.png").is_file()
    assert (task_dir / "output" / "document_blocks.json").is_file()
    assert (task_dir / "output" / "markdown.md").is_file()
    # 视图 API
    cells = client.get(f"/api/tasks/{task_id}/cells").json()
    assert cells["backend"] == "paddleocr_vl" and cells["cell_bbox"] is False and cells["cells"] == []
    assert cells["tables"][0]["html_cells"] and cells["tables"][0]["has_cells"] is False
    blocks = client.get(f"/api/tasks/{task_id}/blocks").json()
    assert blocks["stats"]["block_count"] == 16 and blocks["confidence_level"] == "layout_only"
    ir_api = client.get(f"/api/tasks/{task_id}/ir").json()
    assert ir_api["present"] is True and ir_api["ir"]["schema_version"] == "ocr-ir/1"
    assert client.get(f"/api/tasks/{task_id}/pages/0/image").status_code == 200
    dl = client.get(f"/api/tasks/{task_id}/files/ocr_ir")
    assert dl.status_code == 200 and "ocr_ir" in dl.headers.get("content-disposition", "")
    # 继续可用：离线模板提示词 + 下载
    example = {"invoice_number": "Proforma Invoice No.", "delivery_term": "FCA"}
    pr = client.post(
        f"/api/tasks/{task_id}/prompt",
        json={
            "mode": "offline",
            "prompt": "提取发票号与交货条件",
            "example": example,
            "template": {
                "invoice_number": r"{{regex:Proforma Invoice No\. (\d+)|group:1|source:block}}",
                "delivery_term": r"{{regex:FCA\s+La Wantzenau|source:block}}",
            },
        },
    )
    assert pr.status_code == 200, pr.text
    rec = pr.json()
    assert rec["ok"] is True and rec["data"]["invoice_number"] == "4200027963"
    assert rec["data"]["delivery_term"] == "FCA La Wantzenau"
    # 非法 IR 导入
    bad_dir = tmp_path / "bad_ir"
    bad_dir.mkdir()
    (bad_dir / "ocr_ir.json").write_text(json.dumps({"schema_version": "ocr-ir/1"}), encoding="utf-8")
    bad_resp = client.post("/api/import-ir", json={"path": str(bad_dir)})
    assert bad_resp.status_code == 400 and bad_resp.json()["error"]["code"] == "invalid_ir"
    assert client.post("/api/import-ir", json={"path": str(tmp_path / "missing")}).status_code == 404
    # 旧格式任务（无 backend 字段）：按 mineru 处理、不报错；访问 IR 时按需生成
    old_task = client.get(f"/api/tasks/{old_id}").json()
    assert old_task["backend"] == "mineru" and old_task["capabilities"]["cell_bbox"] is True
    old_cells = client.get(f"/api/tasks/{old_id}/cells").json()
    assert old_cells["backend"] == "mineru" and old_cells["cell_bbox"] is True
    assert old_cells["cells"]
    old_ir = client.get(f"/api/tasks/{old_id}/ir").json()
    assert old_ir["present"] is True and old_ir["ir"]["backend"]["id"] == "mineru"
    assert (old_dir / "output" / "ocr_ir.json").is_file()
    # 任务列表包含后端徽标信息
    listed = {t["id"]: t for t in client.get("/api/tasks").json()["tasks"]}
    assert listed[task_id]["backend"] == "paddleocr_vl" and listed[old_id]["backend"] == "mineru"


def test_cross_backend_reference_review_block_level_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from fastapi.testclient import TestClient

    from workbench.server import create_app

    data_dir = tmp_path / "data"
    fixture = _fixture()
    sha = fixture["source"]["sha256"]
    # 参考任务：模拟同源的 MinerU standard 任务（含块级 bbox + 单元格），sha 相同
    ref_id = "20261231-000004-abcdef"
    ref_dir = data_dir / ref_id
    table = fixture["tables"][0]
    grid = cells_mod.parse_html_table(table["html"])
    cells_ext = []
    for c in grid["cells"]:
        cells_ext.append(
            {
                "page_idx": 0,
                "table_index": 0,
                "row": c["row"],
                "col": c["col"],
                "row_span": c["row_span"],
                "col_span": c["col_span"],
                "bbox": cells_mod.interpolate_grid_bbox(table["bbox"], grid["rows"], grid["cols"], c["row"], c["col"], c["row_span"], c["col_span"]),
                "text": c["text"],
                "html": c["html"],
            }
        )
    mj_blocks = []
    for b in fixture["blocks"]:
        if b["type"] == "table":
            mj_blocks.append(
                {
                    "type": "table", "index": 99, "bbox": b["bbox"],
                    "content": [{"type": "table_body", "index": 99, "bbox": b["bbox"], "content": b["html"]}],
                }
            )
        else:
            mj_blocks.append({"type": b["type"], "index": b["order"], "bbox": b["bbox"], "content": [{"type": "text", "content": b["text"]}]})
    middle = {
        "schema": "docvortex.middle", "schema_version": "2.1",
        "metadata": {"producer": {"name": "mineru", "version": "test"}},
        "extensions": {"mineru": {"tier": "standard", "parse_mode": "ocr"}, "mineru_table_cells": cells_ext},
        "pages": [{"page_idx": 0, "blocks": mj_blocks}],
    }
    _write_task_shell(ref_dir, task_id=ref_id, middle=middle, sha=sha, backend="mineru")
    ref_task = json.loads((ref_dir / "task.json").read_text(encoding="utf-8"))
    ref_task.update({"tier": "standard", "tier_actual": "standard", "filename": fixture["source"]["file"]})
    (ref_dir / "task.json").write_text(json.dumps(ref_task, ensure_ascii=False), encoding="utf-8")
    # 主任务：导入的 PaddleOCR-VL fixture IR（无单元格）
    app = create_app(data_dir=data_dir, repo_root=ROOT)
    client = TestClient(app)
    imported = client.post("/api/import-ir", json={"path": str(FIXTURE_DIR)}).json()
    primary_id = imported["id"]
    assert imported["sha256"] == sha
    # 两个后端任务 sha 相同 → 可作为参考；主任务 capability cell_bbox=false → 仅块级对比
    resp = client.post(f"/api/tasks/{primary_id}/review", json={"reference_task_id": ref_id, "profile": "auto"})
    assert resp.status_code == 200, resp.text
    result = resp.json()
    assert result["compare_level"] == "block_only"
    assert result["cells"] == []  # 主任务无单元格
    assert result["reference_cells"] and all(c["role"] == "reference" for c in result["reference_cells"])
    assert result["plan"]["primary"]["backend"] == "paddleocr_vl"
    assert result["plan"]["reference"]["backend"] == "mineru"
    assert result["plan"]["reference"]["independent"] is True
    assert any("块级对比" in d and "单元格级坐标" in d for d in result["plan"]["deviations"])
    assert result["diff"]["compare_level"] == "block_only"
    assert any("单元格级坐标" in n for n in result["diff"]["notes"])
    # 块级对齐应有配对/一致（fixture 块位置/文本与参考任务一致）
    blk_stats = result["diff"]["summary"]["blocks"]
    assert blk_stats["paired"] >= 10 and blk_stats["agree"] >= 10
    assert result["blocks"] and any(b["status"] in ("green", "yellow") for b in result["blocks"])
    # 块级复核可用（cell 复核停用由前端按能力隐藏）：块证据含弱信号说明
    layout_block = next((b for b in result["blocks"] if b["type"] == "seal"), result["blocks"][0])
    ms = layout_block["evidence"]["model_signal"]
    assert ms["confidence_level"] == "layout_only" and "弱信号" in ms["note"]
    # run_log 复核事件记录 backend
    pdir = data_dir / primary_id
    run_log = json.loads((pdir / "run_log.json").read_text(encoding="utf-8"))
    review_events = [e for e in run_log if e.get("kind") == "review"]
    assert review_events and review_events[-1]["plan"]["primary"]["backend"] == "paddleocr_vl"
    # 两边都有单元格时的同源对比（同后端不同档位）仍为 cell_and_block（用 Python 直接验证不破坏既有语义）
    corpus_a = corpus_mod.build_corpus(ref_dir, ref_task, source="primary")
    assert corpus_a.backend == "mineru" and corpus_a.cells_payload["cells"]
    corpus_b = corpus_mod.build_corpus(ref_dir, {**ref_task, "tier": "basic", "tier_actual": "basic"}, source="reference")
    assert review_mod._ref_independent(corpus_a, corpus_b) is True
    diff = review_mod.compare_corpora(corpus_a, corpus_b, rules_mod.load_rules_config()["thresholds"])
    assert diff["compare_level"] == "cell_and_block"


def test_capability_degradation_notes_and_helpers() -> None:
    caps = {"block_bbox": True, "cell_bbox": False, "reading_order": True, "html_tables": True, "confidence": "layout_only", "polygon": False, "page_image": True, "image_crops": True, "multi_page_postprocess": [], "chart_seal_default_image": True}
    steps = ir_artifacts.cells_payload_from_ir(_fixture())
    assert steps["cells"] == [] and steps["tables"][0]["has_cells"] is False
    assert "不提供单元格级坐标" in steps["reason"]
    notes = degradations_for(caps)
    assert any("布局级弱置信度" in n for n in notes) and any("多边形" in n for n in notes)
    # IR 输出能力诚实：fixture 的 cell_bbox=false 与 table_cells=[] 一致
    assert validate_ir(_fixture()) == []
    # 无 bbox 的卡片式块保留 null（不伪造）
    assert all(b["bbox"] is not None for b in _fixture()["blocks"])
    _ = (blocks_mod, corpus_mod, rules_mod)


# ---------------------------------------------------------------------------
# 真实适配器对接修正：n_row/n_col 允许 null、block_images 导入复制、sub_type 展示
# ---------------------------------------------------------------------------


def test_ir_table_null_row_col_allowed_and_degraded_view() -> None:
    base = json.loads(json.dumps(_fixture()))
    base["tables"][0]["n_row"] = None
    base["tables"][0]["n_col"] = None
    assert validate_ir(base) == []
    # HTML 可解析时：回退到 HTML 栅格行列
    payload = ir_artifacts.cells_payload_from_ir(base)
    table = payload["tables"][0]
    assert table["n_row"] is None and table["n_col"] is None
    assert (table["rows"], table["cols"]) == (4, 6) and table["rows_known"] is True and table["html_cells"]
    # 无 HTML 且 n_row/n_col 为 null 时：rows/cols 为 0（未知），不崩溃、不伪造
    broken = json.loads(json.dumps(base))
    broken["tables"][0]["html"] = ""
    broken["tables"][0]["n_row"] = None
    broken["tables"][0]["n_col"] = None
    assert validate_ir(broken) == []
    payload2 = ir_artifacts.cells_payload_from_ir(broken)
    table2 = payload2["tables"][0]
    assert (table2["rows"], table2["cols"]) == (0, 0)
    assert table2["rows_known"] is False and table2["cols_known"] is False
    # 非整数仍被拒绝
    bad = json.loads(json.dumps(base))
    bad["tables"][0]["n_row"] = "16"
    assert any("n_row" in e for e in validate_ir(bad))


def test_import_ir_copies_block_images_and_preserves_relative_paths(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient

    from workbench.server import create_app

    # 构造带 block_images 裁剪图的 IR 目录（模拟真实 PaddleOCR-VL 产物）
    sample_dir = tmp_path / "sample_ir"
    (sample_dir / "pages").mkdir(parents=True)
    (sample_dir / "block_images").mkdir(parents=True)
    (sample_dir / "pages" / "page_0.png").write_bytes((FIXTURE_DIR / "pages" / "page_0.png").read_bytes())
    (sample_dir / "block_images" / "p0-b0.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"block-image-bytes")
    (sample_dir / "block_images" / "p0-b15.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"seal-crop")
    ir = json.loads(json.dumps(_fixture()))
    ir["blocks"][0]["image_path"] = "block_images/p0-b0.png"
    ir["blocks"][0]["sub_type"] = "header_image"
    seal = next(b for b in ir["blocks"] if b["type"] == "seal")
    seal["image_path"] = "block_images/p0-b15.png"
    seal["sub_type"] = "seal"
    (sample_dir / "ocr_ir.json").write_text(json.dumps(ir, ensure_ascii=False), encoding="utf-8")

    data_dir = tmp_path / "data"
    app = create_app(data_dir=data_dir, repo_root=ROOT)
    client = TestClient(app)
    resp = client.post("/api/import-ir", json={"path": str(sample_dir)})
    assert resp.status_code == 200, resp.text
    task_id = resp.json()["id"]
    task_dir = data_dir / task_id
    assert (task_dir / "output" / "block_images" / "p0-b0.png").is_file()
    assert (task_dir / "output" / "block_images" / "p0-b15.png").is_file()
    img = client.get(f"/api/tasks/{task_id}/output/block_images/p0-b0.png")
    assert img.status_code == 200 and img.content.startswith(b"\x89PNG")
    img2 = client.get(f"/api/tasks/{task_id}/output/block_images/p0-b15.png")
    assert img2.status_code == 200
    # 视图保留 image_path 与 sub_type，类型标签体现 sub_type
    blocks = client.get(f"/api/tasks/{task_id}/blocks").json()
    by_id = {b["block_id"]: b for b in blocks["blocks"]}
    assert by_id["p0-b0"]["image_path"] == "block_images/p0-b0.png"
    assert by_id["p0-b0"]["sub_type"] == "header_image"
    assert "header_image" in by_id["p0-b0"]["type_label"]
    assert by_id[seal["id"]]["type_label"] == "印章" and by_id[seal["id"]]["image_path"] == "block_images/p0-b15.png"
    # 页面图仍可用
    assert client.get(f"/api/tasks/{task_id}/pages/0/image").status_code == 200


def test_real_paddle_ir_samples_if_present() -> None:
    """若本机存在 PaddleOCR 专家的真实 IR 样例则校验/转换（不存在时跳过，不依赖外部路径）。"""
    sample_root = Path(r"C:\pro\src\paddleOCR\.orca\ir-samples")
    if not sample_root.is_dir():
        pytest.skip("未找到真实 PaddleOCR IR 样例目录")
    found = False
    for name in ("invoice1", "waybill1"):
        sample_dir = sample_root / name
        ir_file = sample_dir / "ocr_ir.json"
        if not ir_file.is_file():
            continue
        found = True
        ir, errors = ocr_ir.load_ir_file(ir_file)
        assert ir is not None and errors == [], f"{name}: {errors[:5]}"
        assert ir["backend"]["id"] == "paddleocr_vl" and ir["backend"]["profile"] == "v1.8"
        assert ir["capabilities"]["cell_bbox"] is False and ir["table_cells"] == []
        assert "merge_tables" in ir["capabilities"]["multi_page_postprocess"]
        payload = ir_artifacts.cells_payload_from_ir(ir)
        assert payload["cells"] == [] and payload["tables"]
        for table in payload["tables"]:
            assert table["has_cells"] is False and table["html"]
        blocks_payload = ir_artifacts.blocks_payload_from_ir(ir, "real")
        assert blocks_payload["stats"]["block_count"] > 0
        for blk in ir["blocks"]:
            ip = blk.get("image_path")
            if isinstance(ip, str) and ip:
                assert (sample_dir / ip).is_file(), ip
        # 真实样例自带 markdown（doc 或顶层）
        assert ir_artifacts.markdown_from_ir(ir).strip()
    if not found:
        pytest.skip("真实样例目录为空")


# ---------------------------------------------------------------------------
# PaddleOCR-VL 单元格级 + 多边形（fixture）
# ---------------------------------------------------------------------------

CELLS_POLY_FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures" / "paddleocr_vl_cells_polygon_fixture"


def _cells_poly_fixture() -> dict[str, Any]:
    data = json.loads((CELLS_POLY_FIXTURE_DIR / "ocr_ir.json").read_text(encoding="utf-8"))
    assert data["fixture"]["synthetic"] is True
    return data


def test_ir_polygon_validation_rules() -> None:
    ir = _cells_poly_fixture()
    assert validate_ir(ir) == []
    assert ir["capabilities"]["polygon"] is True
    assert len(ir["table_cells"]) == 4 and all(len(c["polygon"]) == 4 for c in ir["table_cells"])
    assert sum(1 for b in ir["blocks"] if b.get("polygon")) == 3
    assert sum(1 for b in ir["blocks"] if not b.get("polygon")) == 3
    # capabilities.polygon=false 时 blocks/table_cells 的非空 polygon 均被拒
    off = json.loads(json.dumps(ir))
    off["capabilities"]["polygon"] = False
    errs = validate_ir(off)
    assert any("blocks[0].polygon" in e and "polygon=false" in e for e in errs)
    assert any("table_cells[0].polygon" in e and "polygon=false" in e for e in errs)
    # 非法多边形：少于 3 点、越界、退化（共线）、类型错误
    for bad_poly in (
        [[0.1, 0.1], [0.2, 0.2]],
        [[0.1, 0.1], [0.2, 0.2], [1.2, 0.3]],
        [[0.1, 0.1], [0.3, 0.3], [0.5, 0.5]],
        "not-a-polygon",
        [[0.1, 0.1], [0.2, "x"], [0.3, 0.4]],
    ):
        bad = json.loads(json.dumps(ir))
        bad["blocks"][0]["polygon"] = bad_poly
        assert any("blocks[0].polygon" in e for e in validate_ir(bad)), bad_poly
    # 支持平铺偶数数组与 {x,y} 点对象，规范化后均为 [[x,y],...]
    flat = json.loads(json.dumps(ir))
    flat["blocks"][1]["polygon"] = [0.1, 0.15, 0.45, 0.15, 0.45, 0.17, 0.1, 0.17]
    assert validate_ir(flat) == []
    assert ocr_ir.normalize_polygon(flat["blocks"][1]["polygon"])[0] == [0.1, 0.15]
    pts_obj = json.loads(json.dumps(ir))
    pts_obj["table_cells"][0]["polygon"] = [{"x": 0.13, "y": 0.52}, {"x": 0.53, "y": 0.52}, {"x": 0.53, "y": 0.65}, {"x": 0.13, "y": 0.65}]
    assert validate_ir(pts_obj) == []
    assert len(ocr_ir.normalize_polygon(pts_obj["table_cells"][0]["polygon"])) == 4
    assert ocr_ir.normalize_polygon([[0.1, 0.1], [0.2, 0.2]]) is None


def test_paddle_cells_polygon_ir_to_views_and_review_cell_and_block(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient

    from workbench.server import create_app

    fixture = _cells_poly_fixture()
    sha = fixture["source"]["sha256"]
    # 视图层：IR → cells/blocks 保留 polygon
    cells_payload = ir_artifacts.cells_payload_from_ir(fixture)
    assert cells_payload["source"] == "ocr_ir" and cells_payload["stats"]["cell_count"] == 4
    assert all(len(c["polygon"]) == 4 for c in cells_payload["cells"])
    assert cells_payload["tables"][0]["has_cells"] is True and cells_payload["tables"][0]["rows"] == 2 and cells_payload["tables"][0]["cols"] == 2
    blocks_payload = ir_artifacts.blocks_payload_from_ir(fixture, "t")
    by_id = {b["block_id"]: b for b in blocks_payload["blocks"]}
    assert len(by_id["p0-b0"]["polygon"]) == 4 and by_id["p0-b1"]["polygon"] is None
    assert len(by_id["p0-b5"]["polygon"]) == 4 and by_id["p0-b4"]["polygon"] is None

    # 同源 MinerU 参考任务（2×2 单元格，与 fixture 同一表格 bbox/文本）
    data_dir = tmp_path / "data"
    ref_id = "20261231-000006-abcdef"
    ref_dir = data_dir / ref_id
    table = fixture["tables"][0]
    cells_ext = []
    for c in fixture["table_cells"]:
        cells_ext.append({
            "page_idx": 0, "table_index": 0, "row": c["row"], "col": c["col"],
            "row_span": c["row_span"], "col_span": c["col_span"], "bbox": c["bbox"], "text": c["text"], "html": c["html"],
        })
    mj_blocks = [
        {"type": "text", "index": 0, "bbox": [0.137, 0.158, 0.466, 0.17], "content": [{"type": "text", "content": "ARLANXEO Emulsion Rubber France S.A.S / 67610 La Wantzenau France"}]},
        {"type": "table", "index": 99, "bbox": table["bbox"], "content": [{"type": "table_body", "index": 99, "bbox": table["bbox"], "content": table["html"]}]},
    ]
    middle = {
        "schema": "docvortex.middle", "schema_version": "2.1",
        "metadata": {"producer": {"name": "mineru", "version": "test"}},
        "extensions": {"mineru": {"tier": "standard", "parse_mode": "ocr"}, "mineru_table_cells": cells_ext},
        "pages": [{"page_idx": 0, "blocks": mj_blocks}],
    }
    _write_task_shell(ref_dir, task_id=ref_id, middle=middle, sha=sha, backend="mineru")
    ref_task = json.loads((ref_dir / "task.json").read_text(encoding="utf-8"))
    ref_task.update({"tier": "standard", "tier_actual": "standard", "filename": "fixture_paddle_cells_polygon.pdf"})
    (ref_dir / "task.json").write_text(json.dumps(ref_task, ensure_ascii=False), encoding="utf-8")

    app = create_app(data_dir=data_dir, repo_root=ROOT)
    client = TestClient(app)
    resp = client.post("/api/import-ir", json={"path": str(CELLS_POLY_FIXTURE_DIR)})
    assert resp.status_code == 200, resp.text
    imported = resp.json()
    tid = imported["id"]
    assert imported["backend"] == "paddleocr_vl" and imported["capabilities"]["cell_bbox"] is True
    assert imported["capabilities"]["polygon"] is True and imported["capabilities"]["confidence"] == "layout_only"
    # 单元格视图：cells 带 polygon，表格 2×2 含单元格
    cells = client.get(f"/api/tasks/{tid}/cells").json()
    assert cells["cell_bbox"] is True and cells["source"] == "ocr_ir"
    assert cells["stats"]["cell_count"] == 4 and cells["stats"]["tables_with_cells"] == 1
    assert all(len(c["polygon"]) == 4 for c in cells["cells"])
    assert cells["tables"][0]["has_cells"] is True and cells["tables"][0]["rows"] == 2 and cells["tables"][0]["cols"] == 2
    assert len(cells["tables"][0]["cell_ids"]) == 4 and len(cells["tables"][0]["html_cells"]) == 4
    assert cells["backend_info"]["engine"] == "native"
    blocks = client.get(f"/api/tasks/{tid}/blocks").json()
    bmap = {b["block_id"]: b for b in blocks["blocks"]}
    assert len(bmap["p0-b0"]["polygon"]) == 4 and bmap["p0-b1"]["polygon"] is None
    # 页图 / 叠加图（含多边形渲染）200 PNG
    assert client.get(f"/api/tasks/{tid}/pages/0/image").status_code == 200
    ov = client.get(f"/api/tasks/{tid}/overlay/0.png?mode=all&save=1")
    assert ov.status_code == 200 and ov.content.startswith(b"\x89PNG")
    # 提示词（单元格接地）
    pr = client.post(f"/api/tasks/{tid}/prompt", json={
        "mode": "offline", "prompt": "提取 PO 号",
        "example": {"po": "PO"},
        "template": {"po": r"{{regex:Your PO (\d+)|group:1}}"},
    })
    assert pr.status_code == 200, pr.text
    rec = pr.json()
    assert rec["ok"] is True and rec["data"]["po"] == "1503025"
    assert any(e.get("cell_id") == "p0-t0-r1c1" for e in rec.get("evidence") or [])
    # 跨后端复核：两侧都有单元格 → cell_and_block；单元格评估保留 polygon
    rv = client.post(f"/api/tasks/{tid}/review", json={"reference_task_id": ref_id, "profile": "auto"}).json()
    assert rv["compare_level"] == "cell_and_block"
    assert rv["diff"]["compare_level"] == "cell_and_block"
    assert rv["plan"]["primary"]["backend"] == "paddleocr_vl" and rv["plan"]["reference"]["backend"] == "mineru"
    assert rv["plan"]["reference"]["independent"] is True
    assert len(rv["cells"]) == 4 and len(rv["reference_cells"]) == 4
    assert all(len(c["polygon"]) == 4 for c in rv["cells"])
    assert {c["status"] for c in rv["cells"]} == {"green"}
    assert all(c["basis"] == "corroborated" for c in rv["cells"])
    assert any("逐格" in n or "cell" in n for n in rv["diff"]["notes"])
    # 带状态着色的多边形叠加图
    ov2 = client.get(f"/api/tasks/{tid}/overlay/0.png?mode=all&statuses=1&save=1")
    assert ov2.status_code == 200 and ov2.content.startswith(b"\x89PNG")
    # 旧 IR 兼容：无 cells/polygon 的旧 fixture 仍按旧能力降级
    old = client.post("/api/import-ir", json={"path": str(FIXTURE_DIR)}).json()
    old_cells = client.get(f"/api/tasks/{old['id']}/cells").json()
    assert old_cells["cell_bbox"] is False and old_cells["cells"] == []
    assert "不提供单元格级坐标" in (old_cells["reason"] or "")


def test_polygon_frontend_wiring() -> None:
    import shutil
    import subprocess

    static_dir = Path(__file__).resolve().parents[1] / "static"
    js = (static_dir / "app.js").read_text(encoding="utf-8")
    css = (static_dir / "styles.css").read_text(encoding="utf-8")
    for token in (
        "function normalizePolygon(",
        "function polygonDetailHtml(",
        "addPolygonShape",
        "poly-layer",
        "poly-shape",
        "poly-bbox-rect",
        "poly-block",
        "poly-cell",
        "多边形（polygon）",
        "多边形（IR polygon 实线为主",
    ):
        assert token in js, token
    for token in (".poly-layer", ".poly-shape", ".poly-bbox-rect", ".poly-tag", ".poly-shape.selected"):
        assert token in css, token
    node = shutil.which("node")
    if node:
        res = subprocess.run([node, "--check", str(static_dir / "app.js")], capture_output=True, text=True, timeout=60, check=False)
        assert res.returncode == 0, res.stderr


# ---------------------------------------------------------------------------
# 真实 PaddleOCR-VL cells + polygon 样例（invoice1_cells / waybill1_cells）
# ---------------------------------------------------------------------------

REAL_SAMPLE_ROOT = Path(r"C:\pro\src\paddleOCR\.orca\ir-samples")


def test_real_paddle_cells_samples_validate_and_convert() -> None:
    """真实新样例：html_vl18 等扩展字段不报错且保留；cells 网格与多边形一致；空占位/跨度可处理。"""
    if not REAL_SAMPLE_ROOT.is_dir():
        pytest.skip("未找到真实 PaddleOCR IR 样例目录")
    expected = {
        "invoice1_cells": {"pages": 3, "blocks": 48, "tables": 2, "cells": 53, "block_images": 4, "per_table": [(6, 7, 17), (9, 4, 36)], "empty": 20},
        "waybill1_cells": {"pages": 1, "blocks": 4, "tables": 2, "cells": 98, "block_images": 0, "per_table": [(1, 1, 1), (36, 19, 97)], "empty": 46},
    }
    found = 0
    for name, exp in expected.items():
        sample_dir = REAL_SAMPLE_ROOT / name
        ir_file = sample_dir / "ocr_ir.json"
        if not ir_file.is_file():
            continue
        found += 1
        ir, errors = ocr_ir.load_ir_file(ir_file)
        assert ir is not None and errors == [], f"{name}: {errors[:5]}"
        stats = ocr_ir.ir_stats(ir)
        assert stats["pages"] == exp["pages"] and stats["blocks"] == exp["blocks"] and stats["tables"] == exp["tables"] and stats["table_cells"] == exp["cells"]
        caps = ir["capabilities"]
        assert ir["backend"]["id"] == "paddleocr_vl" and ir["backend"]["profile"] == "v1.8"
        assert caps["cell_bbox"] is True and caps["polygon"] is True and caps["confidence"] == "layout_only"
        assert caps["block_bbox"] is True and caps["reading_order"] is True and caps["html_tables"] is True
        assert caps["multi_page_postprocess"] == ["merge_tables", "relevel_titles"]
        # 48/48、4/4 blocks 均带 4 点 polygon（扩展字段不参与校验也不丢失）
        assert all(len(b["polygon"]) == 4 for b in ir["blocks"])
        assert ocr_ir.normalize_polygon(ir["blocks"][0]["polygon"]) is not None
        # 扩展字段 html_vl18 / cells_source / source_bbox_px 被允许并原样保留在 IR 中
        for table in ir["tables"]:
            assert isinstance(table.get("html_vl18"), str) and table["html_vl18"]
            assert table.get("cells_source")
            assert isinstance(table.get("source_bbox_px"), list) and len(table["source_bbox_px"]) == 4
            assert "<table" in table["html"].lower()
            grid = cells_mod.parse_html_table(table["html"])
            assert (grid["rows"], grid["cols"]) == (table["n_row"], table["n_col"])
        # 重建 IR 后扩展字段仍在（不被规范化丢弃）
        dumped = json.loads(json.dumps(ir))
        assert validate_ir(dumped) == [] and all(t.get("html_vl18") for t in dumped["tables"])
        # cells：全部带 4 点 polygon 与 bbox，id/table/page 一致，网格无重叠/越界
        cells = ir["table_cells"]
        assert all(len(c["polygon"]) == 4 for c in cells)
        assert all(c["polygon"] == [[c["bbox"][0], c["bbox"][1]], [c["bbox"][2], c["bbox"][1]], [c["bbox"][2], c["bbox"][3]], [c["bbox"][0], c["bbox"][3]]] for c in cells)
        assert sum(1 for c in cells if not (c.get("text") or "").strip()) == exp["empty"]
        payload = ir_artifacts.cells_payload_from_ir(ir)
        assert payload["source"] == "ocr_ir" and payload["stats"]["cell_count"] == exp["cells"]
        assert payload["stats"]["tables_with_cells"] == exp["tables"]
        assert len(payload["tables"]) == exp["tables"]
        for t, (nrow, ncol, ncell) in zip(payload["tables"], exp["per_table"], strict=True):
            assert (t["rows"], t["cols"]) == (nrow, ncol)
            assert t["has_cells"] is True and len(t["cells"]) == ncell and len(t["cell_ids"]) == ncell
            assert t["html_vl18"] and t["cells_source"]
            assert t["html_rows"] == nrow and t["html_cols"] == ncol
            assert all(len(c["polygon"]) == 4 for c in t["cells"])
            # 逻辑网格不重叠、不越界
            occupied: dict[tuple[int, int], str] = {}
            for c in t["cells"]:
                assert c["row"] + c["row_span"] <= nrow and c["col"] + c["col_span"] <= ncol
                for dr in range(c["row_span"]):
                    for dc in range(c["col_span"]):
                        key = (c["row"] + dr, c["col"] + dc)
                        assert key not in occupied, f"{name} {t['table_index']} overlap at {key}"
                        occupied[key] = c["id"]
        blocks_payload = ir_artifacts.blocks_payload_from_ir(ir, "real")
        assert blocks_payload["stats"]["block_count"] == exp["blocks"] - exp["tables"]
        assert all(len(b["polygon"]) == 4 for b in blocks_payload["blocks"])
        # 裁剪图存在（含 header_image/seal）
        imgs = [b["image_path"] for b in ir["blocks"] if b.get("image_path")]
        assert len(imgs) == exp["block_images"]
        for rel in imgs:
            assert (sample_dir / rel).is_file(), rel
        # 单元格文本来自 PP-OCRv4（与 1.8 VLM HTML 可能略异）：html_vl18 与网格 html 均保留
        assert all(t["html_vl18"] for t in payload["tables"])
    if not found:
        pytest.skip("未找到 *_cells 真实样例")


def test_real_paddle_cells_samples_import_api_if_present(tmp_path: Path) -> None:
    """真实新样例经 POST /api/import-ir 导入：cells/polygon/大表/block_images/叠加图/下载。"""
    from fastapi.testclient import TestClient

    from workbench.server import create_app

    inv = REAL_SAMPLE_ROOT / "invoice1_cells"
    wb = REAL_SAMPLE_ROOT / "waybill1_cells"
    if not (inv / "ocr_ir.json").is_file() or not (wb / "ocr_ir.json").is_file():
        pytest.skip("未找到真实 *_cells 样例")
    data_dir = tmp_path / "data"
    app = create_app(data_dir=data_dir, repo_root=ROOT)
    client = TestClient(app)

    # ---- invoice1_cells ----
    resp = client.post("/api/import-ir", json={"path": str(inv)})
    assert resp.status_code == 200, resp.text
    res = resp.json()
    tid = res["id"]
    assert res["backend"] == "paddleocr_vl" and res["capabilities"]["cell_bbox"] is True and res["capabilities"]["polygon"] is True
    cells = client.get(f"/api/tasks/{tid}/cells").json()
    assert cells["cell_bbox"] is True and cells["source"] == "ocr_ir"
    assert cells["stats"] == {"cell_count": 53, "table_count": 2, "tables_with_cells": 2, "skipped": 0}
    assert all(len(c["polygon"]) == 4 for c in cells["cells"])
    assert len(cells["tables"]) == 2
    t0, t1 = sorted(cells["tables"], key=lambda t: str(t["table_index"]))
    assert (t0["rows"], t0["cols"], len(t0["cells"])) == (6, 7, 17)
    assert (t1["rows"], t1["cols"], len(t1["cells"])) == (9, 4, 36)
    assert t0["html_vl18"] and t0["cells_source"] and "<table" in t0["html"].lower()
    # 空占位格保留（空文本、有 bbox/polygon）
    assert sum(1 for c in cells["cells"] if not (c["text"] or "").strip()) == 20
    assert any(c["row_span"] > 1 or c["col_span"] > 1 for c in cells["cells"])
    blocks = client.get(f"/api/tasks/{tid}/blocks").json()
    assert blocks["stats"]["block_count"] == 46 and all(len(b["polygon"]) == 4 for b in blocks["blocks"])
    # block_images 复制且 200
    crops = [b for b in blocks["blocks"] if b["image_path"]]
    assert len(crops) == 4
    for b in crops:
        r = client.get(f"/api/tasks/{tid}/output/{b['image_path']}")
        assert r.status_code == 200 and r.content.startswith(b"\x89PNG"), b["image_path"]
    # IR 视图保留 html_vl18 扩展字段（不丢失）
    ir_view = client.get(f"/api/tasks/{tid}/ir").json()
    assert ir_view["present"] is True and ir_view["errors"] == []
    assert all(t.get("html_vl18") for t in ir_view["ir"]["tables"])
    assert client.get(f"/api/tasks/{tid}/pages/0/image").status_code == 200
    ov = client.get(f"/api/tasks/{tid}/overlay/0.png?mode=all&save=1")
    assert ov.status_code == 200 and ov.content.startswith(b"\x89PNG")
    dl = client.get(f"/api/tasks/{tid}/files/ocr_ir")
    assert dl.status_code == 200 and "html_vl18" in dl.text
    # 离线模板从单元格取文本（PP-OCRv4 文本）
    pr = client.post(f"/api/tasks/{tid}/prompt", json={
        "mode": "offline", "prompt": "提取发票号",
        "example": {"invoice_number": "Invoice No."},
        "template": {"invoice_number": r"{{regex:Invoice\s*No\.?\s*([A-Za-z0-9]{6,20})|group:1|source:cell}}"},
    }).json()
    assert pr["ok"] is True

    # ---- waybill1_cells（36×19 大表）----
    resp2 = client.post("/api/import-ir", json={"path": str(wb)})
    assert resp2.status_code == 200, resp2.text
    tid2 = resp2.json()["id"]
    cells2 = client.get(f"/api/tasks/{tid2}/cells").json()
    assert cells2["stats"]["cell_count"] == 98 and cells2["cell_bbox"] is True
    big = next(t for t in cells2["tables"] if t["table_index"] == 1)
    assert (big["rows"], big["cols"], len(big["cells"])) == (36, 19, 97)
    assert len(big["html_cells"]) > 0 and all(len(c["polygon"]) == 4 for c in big["cells"])
    assert sum(1 for c in big["cells"] if not (c["text"] or "").strip()) == 46
    assert sum(1 for c in big["cells"] if c["row_span"] > 1 or c["col_span"] > 1) == 84
    assert big["html_vl18"]
    ov2 = client.get(f"/api/tasks/{tid2}/overlay/0.png?mode=all&save=1")
    assert ov2.status_code == 200 and ov2.content.startswith(b"\x89PNG")
    blocks2 = client.get(f"/api/tasks/{tid2}/blocks").json()
    assert blocks2["stats"]["block_count"] == 2 and all(len(b["polygon"]) == 4 for b in blocks2["blocks"])


def test_cross_backend_rotated_page_uses_source_bbox_coordinates() -> None:
    """旋转页：MinerU 布局 bbox 与 Paddle 原页坐标不同，跨后端比对需优先用 source_bbox。"""
    thresholds = rules_mod.load_rules_config()["thresholds"]
    # Paddle 主任务：单元格/表格 bbox 已在原页坐标系
    p_cell = {"id": "p1-t0-r0c0", "page_idx": 1, "table_index": 0, "row": 0, "col": 0, "row_span": 1, "col_span": 1,
              "bbox": [0.2, 0.7, 0.4, 0.9], "source_bbox": [0.2, 0.7, 0.4, 0.9], "text": "Rotated cell", "html": "Rotated cell"}
    p_table = {"page_idx": 1, "table_index": 0, "bbox": [0.2, 0.7, 0.4, 0.9], "source_bbox": [0.2, 0.7, 0.4, 0.9], "html": "<table><tr><td>Rotated cell</td></tr></table>",
               "rows": 1, "cols": 1, "cells": [p_cell], "html_cells": [{"row": 0, "col": 0, "row_span": 1, "col_span": 1, "text": "Rotated cell", "html": "Rotated cell"}],
               "html_rows": 1, "html_cols": 1, "has_cells": True, "cell_ids": [p_cell["id"]], "source": "ocr_ir"}
    primary = corpus_mod.Corpus(task_id="paddle", tier="v1.8", parse_mode="ocr", file_suffix="pdf",
                                cells_payload={"cells": [p_cell], "tables": [p_table], "source": "ocr_ir", "stats": {}}, middle_json=None, markdown="",
                                backend="paddleocr_vl", capabilities=ir_artifacts.ocr_ir.normalize_capabilities(_cells_poly_fixture()["capabilities"]))
    # MinerU 参考任务：布局 bbox 在旋转坐标系，source_bbox 投影回原页（与 Paddle 一致）
    r_cell = {"id": "p1-t4-r0c0", "page_idx": 1, "table_index": 4, "row": 0, "col": 0, "row_span": 1, "col_span": 1,
              "bbox": [0.1, 0.2, 0.3, 0.4], "source_bbox": [0.2, 0.7, 0.4, 0.9], "text": "Rotated cell", "html": "Rotated cell"}
    r_table = {"page_idx": 1, "table_index": 4, "bbox": [0.1, 0.2, 0.3, 0.4], "source_bbox": [0.2, 0.7, 0.4, 0.9], "html": "<table><tr><td>Rotated cell</td></tr></table>",
               "rows": 1, "cols": 1, "cells": [r_cell], "html_cells": [{"row": 0, "col": 0, "row_span": 1, "col_span": 1, "text": "Rotated cell", "html": "Rotated cell"}],
               "html_rows": 1, "html_cols": 1, "has_cells": True, "cell_ids": [r_cell["id"]], "source": "middle_json"}
    ref = corpus_mod.Corpus(task_id="mineru", tier="standard", parse_mode="ocr", file_suffix="pdf",
                            cells_payload={"cells": [r_cell], "tables": [r_table], "source": "middle_json", "stats": {}}, middle_json=None, markdown="",
                            backend="mineru")
    matched = review_mod.match_cell_to_other(p_cell, primary, ref, thresholds)
    assert matched["match_type"] == "cell" and matched["verdict"] == "agree" and matched["independent"] is True
    diff = review_mod.compare_corpora(primary, ref, thresholds)
    assert diff["compare_level"] == "cell_and_block"
    assert diff["summary"]["tables_paired"] == 1 and diff["summary"]["grids_aligned"] == 1 and diff["summary"]["agree"] == 1
    # 旋转页表格配对按 source_bbox 命中（布局 bbox 的 IoU 为 0）
    from workbench.core.util import bbox_iou
    assert bbox_iou(p_table["bbox"], r_table["bbox"]) == 0.0


def test_real_paddle_cells_rot_samples_validate_and_convert() -> None:
    """旋转矫正新样例：rotation_deg/rotation_source 扩展字段保留；p2 4×9 方向正确；waybill 除 rotation 外与旧 cells 一致。"""
    if not REAL_SAMPLE_ROOT.is_dir():
        pytest.skip("未找到真实 PaddleOCR IR 样例目录")
    inv_dir = REAL_SAMPLE_ROOT / "invoice1_cells_rot"
    wb_dir = REAL_SAMPLE_ROOT / "waybill1_cells_rot"
    if not (inv_dir / "ocr_ir.json").is_file() or not (wb_dir / "ocr_ir.json").is_file():
        pytest.skip("未找到 *_cells_rot 真实样例")
    inv, errs = ocr_ir.load_ir_file(inv_dir / "ocr_ir.json")
    assert inv is not None and errs == []
    assert ir_stats(inv) == {"pages": 3, "blocks": 48, "tables": 2, "table_cells": 53, "blocks_by_type": {"header": 2, "text": 38, "table": 2, "page_number": 2, "doc_title": 2, "seal": 2}}
    assert all(len(b["polygon"]) == 4 for b in inv["blocks"])
    t0, t2 = inv["tables"]
    assert t0["id"] == "p0-t0" and (t0["n_row"], t0["n_col"]) == (6, 7)
    assert t0["rotation_deg"] == 0.0 and t0.get("rotation_source") is None
    assert t2["id"] == "p2-t0" and (t2["n_row"], t2["n_col"]) == (4, 9)
    assert t2["rotation_deg"] == 270.0 and t2["rotation_source"] == "orientation_classifier"
    assert t2.get("html_vl18") and t2.get("cells_source") == "table_recognition_v2"
    p2_cells = [c for c in inv["table_cells"] if c["table_id"] == "p2-t0"]
    assert len(p2_cells) == 36
    assert sum(1 for c in p2_cells if (c.get("text") or "").strip()) == 20
    assert max(c["row"] + c.get("row_span", 1) for c in p2_cells) == 4
    assert max(c["col"] + c.get("col_span", 1) for c in p2_cells) == 9
    assert any("发票号" == (c.get("text") or "").strip() for c in p2_cells)
    assert all(len(c["polygon"]) == 4 for c in p2_cells)
    payload = ir_artifacts.cells_payload_from_ir(inv)
    vt2 = next(t for t in payload["tables"] if t["page_idx"] == 2)
    assert (vt2["rows"], vt2["cols"], len(vt2["cells"])) == (4, 9, 36)
    assert vt2["rotation_deg"] == 270.0 and vt2["rotation_source"] == "orientation_classifier"
    assert sum(1 for c in vt2["cells"] if c["text"].strip()) == 20
    # p2 单元格 bbox 已映射回原页坐标（与 MinerU 参考表 [0.315,0.118,0.446,0.919] 同区域）
    xs = [v for c in vt2["cells"] for v in (c["bbox"][0], c["bbox"][2])]
    ys = [v for c in vt2["cells"] for v in (c["bbox"][1], c["bbox"][3])]
    assert 0.30 <= min(xs) and max(xs) <= 0.46 and 0.11 <= min(ys) and max(ys) <= 0.93

    # waybill1_cells_rot：与旧 waybill1_cells 的 tables/cells 除 rotation 字段外完全相等
    wb, werrs = ocr_ir.load_ir_file(wb_dir / "ocr_ir.json")
    assert wb is not None and werrs == []
    old_wb, _ = ocr_ir.load_ir_file(REAL_SAMPLE_ROOT / "waybill1_cells" / "ocr_ir.json")
    assert old_wb is not None
    assert wb["table_cells"] == old_wb["table_cells"]
    assert len(wb["tables"]) == len(old_wb["tables"]) == 2
    for t_new, t_old in zip(wb["tables"], old_wb["tables"]):
        assert t_new.get("rotation_deg") == 0.0 and t_new.get("rotation_source") is None
        diff = {k for k in set(t_new) | set(t_old) if t_new.get(k) != t_old.get(k)}
        assert diff <= {"rotation_deg", "rotation_source"}, diff
    payload_wb = ir_artifacts.cells_payload_from_ir(wb)
    big = next(t for t in payload_wb["tables"] if t["table_index"] == 1)
    assert (big["rows"], big["cols"], len(big["cells"])) == (36, 19, 97)


def test_real_paddle_cells_rot_import_and_p2_grid_review_cell_and_block(tmp_path: Path) -> None:
    """导入 rotation 样例；p2 旋转表 4×9 与 MinerU 参考同网格逐格对比（source_bbox 对齐，非全冲突）。"""
    from fastapi.testclient import TestClient

    from workbench.server import create_app

    inv_dir = REAL_SAMPLE_ROOT / "invoice1_cells_rot"
    wb_dir = REAL_SAMPLE_ROOT / "waybill1_cells_rot"
    if not (inv_dir / "ocr_ir.json").is_file() or not (wb_dir / "ocr_ir.json").is_file():
        pytest.skip("未找到 *_cells_rot 真实样例")
    data_dir = tmp_path / "data"
    app = create_app(data_dir=data_dir, repo_root=ROOT)
    client = TestClient(app)
    resp = client.post("/api/import-ir", json={"path": str(inv_dir)})
    assert resp.status_code == 200, resp.text
    tid = resp.json()["id"]
    cells = client.get(f"/api/tasks/{tid}/cells").json()
    assert cells["cell_bbox"] is True and cells["stats"]["cell_count"] == 53
    vt2 = next(t for t in cells["tables"] if t["page_idx"] == 2)
    assert (vt2["rows"], vt2["cols"], len(vt2["cells"])) == (4, 9, 36)
    assert vt2["rotation_deg"] == 270.0 and vt2["rotation_source"] == "orientation_classifier"
    assert vt2["html_vl18"] and vt2["cells_source"] == "table_recognition_v2"
    assert sum(1 for c in vt2["cells"] if c["text"].strip()) == 20
    assert all(len(c["polygon"]) == 4 for c in vt2["cells"])
    assert client.get(f"/api/tasks/{tid}/overlay/2.png?mode=all&save=1").status_code == 200
    # waybill rot 导入（36×19 仍正常）
    resp2 = client.post("/api/import-ir", json={"path": str(wb_dir)})
    assert resp2.status_code == 200, resp2.text
    tid2 = resp2.json()["id"]
    cells2 = client.get(f"/api/tasks/{tid2}/cells").json()
    big = next(t for t in cells2["tables"] if t["table_index"] == 1)
    assert (big["rows"], big["cols"], len(big["cells"])) == (36, 19, 97)
    assert cells2["stats"]["cell_count"] == 98

    # 跨后端 p2 旋转表逐格对比：主任务为 Paddle（原页坐标 polygon/bbox），参考模拟 MinerU（layout bbox 在旋转坐标系 + source_bbox 投影回原页）
    ir, _ = ocr_ir.load_ir_file(inv_dir / "ocr_ir.json")
    payload = ir_artifacts.cells_payload_from_ir(ir)
    p2_table = next(t for t in payload["tables"] if t["page_idx"] == 2)
    p2_cells = p2_table["cells"]
    ref_cells = []
    for c in p2_cells:
        b = c["bbox"]
        bbox_rot = [round(b[1], 6), round(b[0], 6), round(b[3], 6), round(b[2], 6)]  # 故意用旋转坐标系布局框
        ref_cells.append({
            "id": f"p2-t4-r{c['row']}c{c['col']}", "page_idx": 2, "table_index": 4, "row": c["row"], "col": c["col"],
            "row_span": c["row_span"], "col_span": c["col_span"], "bbox": bbox_rot, "source_bbox": b, "text": c["text"], "html": c["html"],
        })
    ref_table = {
        "page_idx": 2, "table_index": 4, "bbox": [0.081, 0.315, 0.882, 0.446], "source_bbox": p2_table["bbox"],
        "html": p2_table["html"], "format": "html", "rows": 4, "cols": 9,
        "cells": ref_cells, "html_cells": [], "html_rows": 4, "html_cols": 9, "has_cells": True,
        "cell_ids": [c["id"] for c in ref_cells], "source": "middle_json",
    }
    primary = corpus_mod.Corpus(
        task_id="paddle", tier="v1.8", parse_mode="ocr", file_suffix="pdf",
        cells_payload={"cells": p2_cells, "tables": [p2_table], "source": "ocr_ir", "stats": {}},
        middle_json=None, markdown="", blocks_payload={"blocks": []},
        backend="paddleocr_vl", capabilities=ir_artifacts.ocr_ir.normalize_capabilities(ir["capabilities"]),
    )
    ref = corpus_mod.Corpus(
        task_id="mineru", tier="standard", parse_mode="ocr", file_suffix="pdf",
        cells_payload={"cells": ref_cells, "tables": [ref_table], "source": "middle_json", "stats": {}},
        middle_json=None, markdown="", blocks_payload={"blocks": []}, backend="mineru",
    )
    thresholds = rules_mod.load_rules_config()["thresholds"]
    diff = review_mod.compare_corpora(primary, ref, thresholds)
    assert diff["compare_level"] == "cell_and_block"
    assert diff["summary"]["tables_paired"] == 1 and diff["summary"]["grids_aligned"] == 1 and diff["summary"]["grids_mismatched"] == 0
    t_report = diff["pages"][0]["tables"][0]
    assert t_report["alignment"] == "grid_aligned"
    assert t_report["stats"]["agree"] == 20 and t_report["stats"]["conflict"] == 0 and t_report["stats"]["ref_cells_empty"] == 16
    # 单元格评估：非空格独立印证判绿并保留 polygon；空占位格 neutral
    assessed = review_mod.assess_cells(owner=primary, other=ref, role="primary", human_cells={}, thresholds=thresholds)
    assert len(assessed) == 36 and all(len(c["polygon"]) == 4 for c in assessed)
    non_empty = [c for c in assessed if not c["empty"]]
    empty = [c for c in assessed if c["empty"]]
    assert len(non_empty) == 20 and {c["status"] for c in non_empty} == {"green"}
    assert all(c["basis"] == "corroborated" for c in non_empty)
    assert len(empty) == 16 and {c["status"] for c in empty} == {"neutral"}
    matched = review_mod.match_cell_to_other(non_empty[0], primary, ref, thresholds)
    assert matched["match_type"] == "cell" and matched["verdict"] == "agree" and matched["independent"] is True


# ---------------------------------------------------------------------------
# MinerU 置信度 / 单元格多边形 / 多页后处理（llm_aided）
# ---------------------------------------------------------------------------


def test_mineru_table_cell_polygon_and_confidence_core_export() -> None:
    """核心：UNet 单元格记录导出 crop 坐标 polygon 与 OCR 识别分；_page_table_cells 归一化并处理旋转。"""
    import numpy as np

    from mineru.backend.analysis.pdf import tables as pdf_tables
    from mineru.model.table.rec.unet_table.utils_table_recover import build_table_cell_records

    logi = [[0, 0, 0, 0], [0, 0, 1, 1]]
    cell_box_map = {0: ["A"], 1: ["B"]}
    polygons = np.array(
        [
            [[10, 10], [90, 12], [92, 50], [8, 48]],
            [[100, 10], [180, 10], [180, 50], [100, 50]],
        ],
        dtype=float,
    )
    records = build_table_cell_records(logi, cell_box_map, polygons, {0: 0.9123, 1: 0.8})
    assert len(records) == 2
    assert records[0]["polygon"] == [[10.0, 10.0], [90.0, 12.0], [92.0, 50.0], [8.0, 48.0]]
    assert records[0]["confidence"] == 0.9123 and records[0]["confidence_source"] == "ocr_rec_mean"
    assert records[1]["confidence"] == 0.8
    # 无 cell_bboxes / 无 confidence 时不伪造
    plain = build_table_cell_records(logi, cell_box_map)
    assert all("polygon" not in r and "confidence" not in r for r in plain)

    # _page_table_cells：裁剪坐标 -> 原页归一化；旋转（angle=270 / inverse=90）逐点映射与 bbox 一致
    crop = np.zeros((200, 300, 3), dtype=np.uint8)
    cells = [
        {
            "row": 0, "col": 0, "row_span": 1, "col_span": 1, "bbox": [10, 10, 90, 40],
            "polygon": [[10, 10], [90, 10], [90, 40], [10, 40]], "html": "x", "text": "x",
            "confidence": 0.95, "confidence_source": "ocr_rec_mean",
        }
    ]
    task0 = {"page_size": (1000, 1000), "table_bbox": (100, 100), "table_img": crop, "angle": 0}
    out0 = pdf_tables._page_table_cells(cells, task0)
    assert len(out0) == 1 and out0[0]["bbox"] == [0.11, 0.11, 0.19, 0.14]
    assert out0[0]["polygon"] == [[0.11, 0.11], [0.19, 0.11], [0.19, 0.14], [0.11, 0.14]]
    assert out0[0]["confidence"] == 0.95 and out0[0]["confidence_source"] == "ocr_rec_mean"
    task270 = {"page_size": (1000, 1000), "table_bbox": (100, 100), "table_img": crop, "angle": 270}
    out270 = pdf_tables._page_table_cells(cells, task270)
    assert len(out270) == 1
    assert out270[0]["bbox"] == [0.11, 0.31, 0.14, 0.39]
    poly = out270[0]["polygon"]
    xs = sorted({p[0] for p in poly})
    ys = sorted({p[1] for p in poly})
    assert xs == [0.11, 0.14] and ys == [0.31, 0.39]
    assert poly[0] == [0.14, 0.39] or poly[0] == [0.11, 0.39] or set(map(tuple, poly)) == {(0.11, 0.39), (0.11, 0.31), (0.14, 0.31), (0.14, 0.39)}


def test_mineru_ir_confidence_polygon_and_postprocess_mapping(tmp_path: Path) -> None:
    """MinerU 适配器：block layout score、cell polygon/confidence、续表标记与 runner_meta 多页后处理写入 IR。"""
    middle = _sample_mineru_middle()
    middle["extensions"]["mineru_block_scores"] = [
        {"page_idx": 0, "bbox": [0.7, 0.06, 0.92, 0.1], "type": "header", "score": 0.7712, "source": "layout_model"},
        {"page_idx": 0, "bbox": [0.1, 0.15, 0.5, 0.2], "type": "text", "score": 0.8811, "source": "layout_model"},
        {"page_idx": 0, "bbox": [0.1, 0.6, 0.9, 0.88], "type": "table", "score": 0.9333, "source": "layout_model"},
    ]
    for cell in middle["extensions"]["mineru_table_cells"]:
        cell["polygon"] = [
            [cell["bbox"][0], cell["bbox"][1]], [cell["bbox"][2], cell["bbox"][1]],
            [cell["bbox"][2], cell["bbox"][3]], [cell["bbox"][0], cell["bbox"][3]],
        ]
        cell["confidence"] = 0.9 if cell["col"] == 0 else 0.6
        cell["confidence_source"] = "ocr_rec_mean"
    # 第 1 页追加跨页续表块（continues_prev + LLM cell_merge）
    middle["pages"][1]["blocks"].append(
        {"type": "table", "index": 3, "bbox": [0.1, 0.1, 0.6, 0.4], "continues_prev": True, "cell_merge": [1, 0, 1],
         "content": [{"type": "table_body", "index": 3, "bbox": [0.1, 0.1, 0.6, 0.4], "content": "<table><tr><td>C</td></tr></table>"}]}
    )
    task_id = "20261231-000007-abcdef"
    task_dir = tmp_path / task_id
    task = _write_task_shell(task_dir, task_id=task_id, middle=middle)
    task.update({"tier": "basic", "tier_actual": "basic"})
    cells_payload, _ = pages_mod.load_task_cells(task_dir, task_dir / "output")
    runner_meta = {
        "postprocess": {
            "requested": ["title_leveling", "cross_page_table_cell_merge"],
            "applied": True,
            "error": None,
            "is_full_document": True,
            "llm": {"base_url": "http://127.0.0.1:11434/v1", "model": "mock-model", "api_key_set": True},
            "features": {
                "title_leveling": {"requested": True, "total": 1, "succeeded": 1, "failed": 0, "pending": 0},
                "cross_page_table_cell_merge": {"requested": True, "total": 1, "succeeded": 1, "failed": 0, "pending": 0},
            },
        }
    }
    ir = ir_artifacts.build_mineru_ir(task_dir, task, middle, cells_payload, runner_meta=runner_meta)
    assert ocr_ir.validate_ir(ir) == []
    blocks_by_type: dict[str, list[dict[str, Any]]] = {}
    for block in ir["blocks"]:
        blocks_by_type.setdefault(block["type"], []).append(block)
    assert blocks_by_type["header"][0]["confidence"] == 0.7712
    assert blocks_by_type["header"][0]["confidence_source"] == "layout_model"
    text_blocks = [b for b in blocks_by_type["text"] if b.get("confidence") is not None]
    assert text_blocks and text_blocks[0]["confidence"] == 0.8811
    table_block = next(b for b in blocks_by_type["table"] if b["page"] == 0)
    assert table_block["confidence"] == 0.9333 and table_block["confidence_source"] == "layout_model"
    # 单元格 polygon / confidence 映射
    cells = ir["table_cells"]
    assert len(cells) == 2 and all(len(c["polygon"]) == 4 for c in cells)
    assert cells[0]["confidence"] == 0.9 and cells[0]["confidence_source"] == "ocr_rec_mean"
    assert cells[1]["confidence"] == 0.6
    # 续表与 LLM 合并标记
    p1_table = next(t for t in ir["tables"] if t["page"] == 1)
    assert p1_table["continued_from"] == "p0-t0"
    assert p1_table["merged_across_pages"] is True and p1_table.get("cell_merge") == [1, 0, 1]
    p0_table = next(t for t in ir["tables"] if t["page"] == 0)
    assert p0_table["continued_from"] is None and p0_table["merged_across_pages"] is False
    # capabilities & doc.postprocess
    caps = ir["capabilities"]
    assert caps["confidence"] == "layout_only" and caps["polygon"] is True
    assert caps["multi_page_postprocess"] == ["title_leveling", "cross_page_table_cell_merge"]
    pp = ir["doc"]["postprocess"]
    assert pp["source"] == "mineru.llm_aided" and pp["applied"] is True
    assert pp["features"]["title_leveling"]["succeeded"] == 1
    assert '"api_key":' not in json.dumps(pp) and "sk-" not in json.dumps(pp)
    # 未开启后处理 / 失败时不谎言能力
    ir_off = ir_artifacts.build_mineru_ir(task_dir, task, middle, cells_payload, runner_meta={"postprocess": {"requested": ["title_leveling"], "applied": False, "error": "llm timeout", "features": {}}})
    assert ir_off["capabilities"]["multi_page_postprocess"] == []
    assert ir_off["doc"]["postprocess"]["applied"] is False and "llm timeout" in ir_off["doc"]["postprocess"]["error"]
    ir_plain = ir_artifacts.build_mineru_ir(task_dir, task, middle, cells_payload)
    assert ir_plain["capabilities"]["multi_page_postprocess"] == []


def test_mineru_block_scores_attach_to_document_blocks(tmp_path: Path) -> None:
    """blocks.py：mineru_block_scores 扩展按页+bbox 挂到 document_blocks（置信度弱信号）。"""
    middle = _sample_mineru_middle()
    middle["extensions"]["mineru_block_scores"] = [
        {"page_idx": 0, "bbox": [0.7, 0.06, 0.92, 0.1], "score": 0.77, "source": "layout_model"},
        {"page_idx": 0, "bbox": [0.1, 0.15, 0.5, 0.2], "score": 0.88, "source": "layout_model"},
    ]
    payload = blocks_mod.build_document_blocks_payload("tid", middle)
    by_id = {b["block_id"]: b for b in payload["blocks"]}
    assert by_id["p0-b0"]["confidence"] == 0.77 and by_id["p0-b0"]["confidence_source"] == "layout_model"
    assert by_id["p0-b1"]["confidence"] == 0.88
    assert "confidence" not in by_id["p0-b2"]


def test_postprocess_runner_wrapper_and_plan_rejection(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from workbench import runner as runner_mod
    from workbench.core import postprocess as pp_mod
    from workbench.plan import build_parse_plan

    # 1) run_llm_postprocess：无 LLM 配置 → 明确 error（不静默跳过）
    dummy = type("DummyMiddle", (), {"is_full_document": True})()
    meta_no_llm = runner_mod.run_llm_postprocess(dummy, features=["title_leveling"], base_url="", model="")
    assert meta_no_llm["requested"] == ["title_leveling"] and meta_no_llm["applied"] is False
    assert "未配置多页后处理所需 LLM" in meta_no_llm["error"]

    # 2) 注入假 apply_llm_aided_postprocess：验证 config 字段、报告、base_url 脱敏、密钥不落 meta
    import mineru.backend.postprocess.llm_aided as llm_aided_mod

    captured: dict[str, Any] = {}

    def fake_apply(middle_json: Any, config: Any, *, client: Any = None, report: Any = None) -> None:
        captured["config"] = config
        assert config.features.title_leveling is True and config.features.cross_page_table_cell_merge is False
        report.title_leveling.total = 2
        report.title_leveling.succeeded = 1
        report.title_leveling.failed = 1
        report.cross_page_table_cell_merge.total = 0

    monkeypatch.setattr(llm_aided_mod, "apply_llm_aided_postprocess", fake_apply)
    meta = runner_mod.run_llm_postprocess(
        dummy, features="title_leveling", base_url="http://127.0.0.1:1234/v1?token=secret", model="mock-model", api_key="sk-secret-key"
    )
    assert meta["applied"] is True and meta["error"] is None
    assert meta["features"]["title_leveling"]["succeeded"] == 1 and meta["features"]["title_leveling"]["failed"] == 1
    assert "token=secret" not in meta["llm"]["base_url"] and "sk-secret-key" not in json.dumps(meta)
    assert captured["config"].api_key == "sk-secret-key"

    # 3) 异常时错误信息脱敏
    def fake_raise(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("auth failed for sk-secret-key")

    monkeypatch.setattr(llm_aided_mod, "apply_llm_aided_postprocess", fake_raise)
    meta_err = runner_mod.run_llm_postprocess(dummy, features=["title_leveling"], base_url="http://x/v1", model="m", api_key="sk-secret-key")
    assert meta_err["applied"] is False and "sk-secret-key" not in meta_err["error"] and "***" in meta_err["error"]

    # 4) 执行方案：默认未开启 / 已配置 LLM 时开启；deviations 文案
    for key in ("WORKBENCH_LLM_BASE_URL", "WORKBENCH_LLM_MODEL", "WORKBENCH_LLM_API_KEY", "OPENAI_BASE_URL", "OPENAI_MODEL", "OPENAI_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    sample_pdf = tmp_path / "in.pdf"
    plan_off = build_parse_plan(task_id="t", filename="a.pdf", suffix="pdf", source_path=sample_pdf, tier="basic", page_range=None, ocr_mode="auto")
    assert plan_off["postprocess"]["enabled"] is False and "未开启" in plan_off["postprocess"]["summary"]
    assert plan_off["postprocess"]["available"] is False
    assert any("多页后处理" in n for n in plan_off["notes"])
    monkeypatch.setenv("WORKBENCH_LLM_BASE_URL", "http://127.0.0.1:9/v1")
    monkeypatch.setenv("WORKBENCH_LLM_MODEL", "mock-model")
    plan_on = build_parse_plan(task_id="t", filename="a.pdf", suffix="pdf", source_path=sample_pdf, tier="basic", page_range=None, ocr_mode="auto", postprocess=["title_leveling"])
    assert plan_on["postprocess"]["enabled"] is True and plan_on["postprocess"]["available"] is True
    assert "title_leveling" in plan_on["postprocess"]["summary"] and "mock-model" in plan_on["postprocess"]["summary"]
    assert plan_on["requested"]["postprocess"] == ["title_leveling"]
    assert pp_mod.normalize_postprocess("title_leveling, cross_page_table_cell_merge") == ["title_leveling", "cross_page_table_cell_merge"]
    with pytest.raises(ValueError):
        pp_mod.normalize_postprocess("unknown_feature")
    devs = pp_mod.postprocess_deviations({"postprocess": meta})
    assert any("title_leveling" in d and "1/2" in d for d in devs)


def test_postprocess_api_validation_and_rejection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from fastapi.testclient import TestClient

    from workbench.server import create_app

    for key in ("WORKBENCH_LLM_BASE_URL", "WORKBENCH_LLM_MODEL", "WORKBENCH_LLM_API_KEY", "OPENAI_BASE_URL", "OPENAI_BASE_URL", "OPENAI_MODEL", "OPENAI_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    data_dir = tmp_path / "data"
    app = create_app(data_dir=data_dir, repo_root=ROOT)
    client = TestClient(app)
    png_bytes = b"\x89PNG\r\n\x1a\n" + b"0" * 16
    # 无 LLM：开启多页后处理被明确拒绝并给原因，不创建任务
    resp = client.post(
        "/api/tasks",
        files={"file": ("a.png", png_bytes, "image/png")},
        data={"backend": "mineru", "tier": "basic", "auto_start": "false", "postprocess": json.dumps(["title_leveling"])},
    )
    assert resp.status_code == 409 and resp.json()["error"]["code"] == "llm_not_configured"
    assert "多页后处理" in resp.json()["error"]["message"] and "LLM" in resp.json()["error"]["message"]
    assert not any(p.is_dir() for p in data_dir.iterdir()) if data_dir.is_dir() else True
    # 非法功能名 / 非 MinerU 后端
    bad = client.post(
        "/api/tasks",
        files={"file": ("a.png", png_bytes, "image/png")},
        data={"backend": "mineru", "tier": "basic", "auto_start": "false", "postprocess": "nope"},
    )
    assert bad.status_code == 400 and bad.json()["error"]["code"] == "invalid_postprocess"
    monkeypatch.setenv("WORKBENCH_PADDLE_ADAPTER_CMD", "")
    pd = client.post(
        "/api/tasks",
        files={"file": ("a.png", png_bytes, "image/png")},
        data={"backend": "paddleocr_vl", "tier": "v1.8", "auto_start": "false", "postprocess": "title_leveling"},
    )
    assert pd.status_code in (400, 409)
    # 配置 LLM 后：创建 planned 任务，方案记录 postprocess，未开始解析
    monkeypatch.setenv("WORKBENCH_LLM_BASE_URL", "http://127.0.0.1:9/v1")
    monkeypatch.setenv("WORKBENCH_LLM_MODEL", "mock-model")
    ok = client.post(
        "/api/tasks",
        files={"file": ("a.png", png_bytes, "image/png")},
        data={"backend": "mineru", "tier": "basic", "auto_start": "false", "postprocess": json.dumps(["title_leveling", "cross_page_table_cell_merge"])},
    )
    assert ok.status_code == 200, ok.text
    res = ok.json()
    assert res["postprocess"] == ["title_leveling", "cross_page_table_cell_merge"]
    assert res["plan"]["postprocess"]["enabled"] is True
    assert res["plan"]["postprocess"]["requested"] == ["title_leveling", "cross_page_table_cell_merge"]
    assert "mock-model" in res["plan"]["postprocess"]["summary"]
    task_json = json.loads((data_dir / res["id"] / "task.json").read_text(encoding="utf-8"))
    assert task_json["postprocess"] == ["title_leveling", "cross_page_table_cell_merge"]
    assert "api_key" not in json.dumps(task_json.get("plan", {})).lower() or "api_key_set" in json.dumps(task_json.get("plan", {}))


def test_postprocess_frontend_wiring() -> None:
    static_dir = Path(__file__).resolve().parents[1] / "static"
    js = (static_dir / "app.js").read_text(encoding="utf-8")
    html = (static_dir / "index.html").read_text(encoding="utf-8")
    for token in ("renderPostprocessHint", "postprocessPlanHtml", "pp-title-leveling", "pp-cell-merge", "confidenceLabel", "版面检测分", "OCR 识别分均值"):
        assert token in js, token
    assert 'id="pp-title-leveling"' in html and 'id="pp-cell-merge"' in html and 'id="pp-hint"' in html
    assert "fd.append('postprocess'" in js
