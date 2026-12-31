"""MinerU 多页后处理（LLM 辅助）配置与展示辅助。

支持两种 MinerU `llm_aided` 功能（需要 OpenAI 兼容 LLM，默认关闭）：
  - title_leveling：按文档结构用 LLM 重排段落标题层级（level 2–6）
  - cross_page_table_cell_merge：用 LLM 判断跨页续表边界行中单元格的续接关系（cell_merge 标记）

本模块只做开关规范化、可用性判断、方案/偏差文案；不导入重依赖，也不接触密钥落盘。
"""

from __future__ import annotations

from typing import Any

from .llm import public_llm_info, resolve_llm_config, sanitize_base_url

ALLOWED_POSTPROCESS: tuple[str, ...] = ("title_leveling", "cross_page_table_cell_merge")
POSTPROCESS_LABELS: dict[str, str] = {
    "title_leveling": "标题层级重排（title_leveling）",
    "cross_page_table_cell_merge": "跨页表格单元格续接（cross_page_table_cell_merge）",
}
POSTPROCESS_DESCRIPTIONS: dict[str, str] = {
    "title_leveling": "调用 LLM 基于文档标题序列重排段落标题层级（2–6 级），改写 MiddleJson 块 level。",
    "cross_page_table_cell_merge": "对已检测到的跨页续表边界行调用 LLM，判断上下单元格是否续接，写入 TableBlock.cell_merge 标记。",
}


def normalize_postprocess(raw: Any) -> list[str]:
    """规范化多页后处理开关：接受 list/tuple 或逗号/JSON 字符串；非法项抛 ValueError。"""
    if raw is None:
        return []
    items: list[str] = []
    if isinstance(raw, (list, tuple)):
        items = [str(item) for item in raw]
    elif isinstance(raw, str):
        text = raw.strip()
        if not text:
            return []
        if text.startswith("["):
            import json

            try:
                parsed = json.loads(text)
            except ValueError as exc:
                raise ValueError(f"postprocess 不是合法 JSON：{exc}") from exc
            if not isinstance(parsed, list):
                raise ValueError("postprocess 必须是字符串数组")
            items = [str(item) for item in parsed]
        else:
            items = [part.strip() for part in text.replace(";", ",").split(",")]
    else:
        raise ValueError("postprocess 必须是字符串数组或逗号分隔字符串")
    out: list[str] = []
    for item in items:
        key = item.strip().lower()
        if not key:
            continue
        if key not in ALLOWED_POSTPROCESS:
            raise ValueError(f"不支持的多页后处理：{item}（可选 {', '.join(ALLOWED_POSTPROCESS)}）")
        if key not in out:
            out.append(key)
    return out


def llm_postprocess_status(override: dict[str, Any] | None = None, env: dict[str, str] | None = None) -> dict[str, Any]:
    """返回多页后处理 LLM 配置可用性（不探测网络，不泄露密钥）。"""
    cfg = resolve_llm_config(override, env)
    available = bool(cfg.get("base_url") and cfg.get("model"))
    reason = ""
    if not available:
        missing = []
        if not cfg.get("base_url"):
            missing.append("base_url（WORKBENCH_LLM_BASE_URL 或 OPENAI_BASE_URL）")
        if not cfg.get("model"):
            missing.append("model（WORKBENCH_LLM_MODEL 或 OPENAI_MODEL）")
        reason = f"未配置 LLM：缺少 {'、'.join(missing)}；多页后处理需要 OpenAI 兼容 LLM（可另配 WORKBENCH_LLM_API_KEY / OPENAI_API_KEY）"
    return {
        "available": available,
        "reason": reason,
        "llm": public_llm_info(cfg),
        "config": cfg,
    }


def postprocess_plan_block(requested: list[str], *, override: dict[str, Any] | None = None, env: dict[str, str] | None = None) -> dict[str, Any]:
    """执行方案里的多页后处理说明（是否开启、功能、LLM 可用性与原因）。"""
    status = llm_postprocess_status(override, env)
    features = []
    for name in ALLOWED_POSTPROCESS:
        features.append(
            {
                "id": name,
                "label": POSTPROCESS_LABELS[name],
                "description": POSTPROCESS_DESCRIPTIONS[name],
                "requested": name in requested,
                "requires_llm": True,
                "available": status["available"],
                "reason": "" if status["available"] else status["reason"],
            }
        )
    if requested and not status["available"]:
        summary = f"请求开启 {', '.join(requested)}，但不可用：{status['reason']}"
    elif requested:
        summary = f"已开启：{'、'.join(requested)}（LLM {status['llm'].get('base_url')} · {status['llm'].get('model')}；API Key {'已设置' if status['llm'].get('api_key_set') else '未设置'}）"
    else:
        summary = "未开启（默认关闭；可勾选 title_leveling / cross_page_table_cell_merge，需 OpenAI 兼容 LLM）"
    return {
        "requested": list(requested),
        "enabled": bool(requested) and status["available"],
        "available": status["available"],
        "reason": status["reason"],
        "llm": status["llm"],
        "features": features,
        "summary": summary,
        "notes": [
            "多页后处理在解析后、写出产物前由 MinerU llm_aided 执行：title_leveling 改写段落标题 level；cross_page_table_cell_merge 对跨页续表边界行写 cell_merge 标记（需先由确定性规则识别为续表 continues_prev）。",
            "未配置 LLM 时该功能不可用并给出明确原因，不会静默跳过；开启后若 LLM 调用/校验失败会写入方案偏差与 IR doc.postprocess。",
        ],
    }


def postprocess_deviations(runner_meta: dict[str, Any] | None) -> list[str]:
    """根据 runner 记录的 postprocess 结果生成偏差/说明文案。"""
    if not isinstance(runner_meta, dict):
        return []
    meta = runner_meta.get("postprocess")
    if not isinstance(meta, dict):
        return []
    requested = [str(name) for name in (meta.get("requested") or []) if str(name)]
    if not requested:
        return []
    notes: list[str] = []
    error = meta.get("error")
    if error:
        notes.append(f"多页后处理失败：{error}")
    features = meta.get("features") if isinstance(meta.get("features"), dict) else {}
    for name in requested:
        report = features.get(name) if isinstance(features.get(name), dict) else {}
        total = int(report.get("total") or 0)
        succeeded = int(report.get("succeeded") or 0)
        failed = int(report.get("failed") or 0)
        if name == "title_leveling":
            if meta.get("is_full_document") is False:
                notes.append("多页后处理：title_leveling 未执行（输入不是整本文档，MinerU 对部分文档跳过标题重排）。")
            elif failed:
                notes.append(f"多页后处理：title_leveling {failed}/{total} 组标题重排失败（LLM 调用或响应校验失败）。")
            elif succeeded or total:
                notes.append(f"多页后处理：title_leveling 已执行（{succeeded}/{total} 组标题层级已重排）。")
        elif name == "cross_page_table_cell_merge":
            if failed:
                notes.append(f"多页后处理：cross_page_table_cell_merge {failed}/{total} 组候选失败（LLM 调用或响应校验失败）。")
            elif total == 0:
                notes.append("多页后处理：cross_page_table_cell_merge 未发现可判断的跨页续表候选（无 continues_prev 表或边界行不可解析）。")
            else:
                notes.append(f"多页后处理：cross_page_table_cell_merge 已执行（{succeeded}/{total} 组候选完成）。")
    if meta.get("applied") and not error:
        notes.append("多页后处理已启用并写入 IR capabilities.multi_page_postprocess；详细报告见 doc.postprocess。")
    return notes


def postprocess_runner_env(config: dict[str, Any], requested: list[str]) -> dict[str, str]:
    """把已解析的 LLM 配置转成传给 runner 子进程的环境变量（仅内存，不落盘）。"""
    env: dict[str, str] = {"WORKBENCH_POSTPROCESS": ",".join(requested)}
    base_url = str(config.get("base_url") or "")
    model = str(config.get("model") or "")
    api_key = str(config.get("api_key") or "")
    if base_url:
        env["WORKBENCH_LLM_BASE_URL"] = base_url
    if model:
        env["WORKBENCH_LLM_MODEL"] = model
    if api_key:
        env["WORKBENCH_LLM_API_KEY"] = api_key
    timeout_s = config.get("timeout_s")
    if timeout_s:
        env["WORKBENCH_LLM_TIMEOUT"] = str(timeout_s)
    return env


__all__ = [
    "ALLOWED_POSTPROCESS",
    "POSTPROCESS_LABELS",
    "POSTPROCESS_DESCRIPTIONS",
    "normalize_postprocess",
    "llm_postprocess_status",
    "postprocess_plan_block",
    "postprocess_deviations",
    "postprocess_runner_env",
    "sanitize_base_url",
]
