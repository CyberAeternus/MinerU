"""OpenAI 兼容 LLM 接入：配置解析、本机探测、对话调用与错误映射。

约定：
  - 页面请求可临时传入 base_url / model / api_key；api_key 只在内存中用于本次请求，
    不落盘、不进日志、不在任何响应中回显（响应只给 api_key_set 布尔值）。
  - 环境变量：OPENAI_BASE_URL / OPENAI_API_KEY / OPENAI_MODEL，
    以及工作台专属覆盖 WORKBENCH_LLM_BASE_URL / WORKBENCH_LLM_API_KEY / WORKBENCH_LLM_MODEL。
  - 启动时会探测本机常见本地服务（Ollama 11434、LM Studio 1234、vLLM 8000/8080）。
"""

from __future__ import annotations

import os
import re
import time
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import httpx

from .util import scrub_secrets

DEFAULT_TIMEOUT_S = 90.0
CONNECT_TIMEOUT_S = 6.0
_LOCAL_MODEL_PROBE_TIMEOUT_S = 0.9
_ENV_PROBE_TIMEOUT_S = 2.5

LOCAL_CANDIDATES: list[dict[str, str]] = [
    {"name": "Ollama", "base_url": "http://127.0.0.1:11434/v1", "root": "http://127.0.0.1:11434"},
    {"name": "LM Studio", "base_url": "http://127.0.0.1:1234/v1", "root": "http://127.0.0.1:1234"},
    {"name": "本地 OpenAI 兼容服务 (8000)", "base_url": "http://127.0.0.1:8000/v1", "root": "http://127.0.0.1:8000"},
    {"name": "本地 OpenAI 兼容服务 (8080)", "base_url": "http://127.0.0.1:8080/v1", "root": "http://127.0.0.1:8080"},
]


class LLMError(RuntimeError):
    """带机器可读 code 的 LLM 调用错误。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def sanitize_base_url(url: str | None) -> str:
    """去掉 URL 中的用户名口令、查询串与片段，避免把凭证带进日志或响应。"""
    text = (url or "").strip()
    if not text:
        return ""
    try:
        parts = urlsplit(text)
    except ValueError:
        return text
    netloc = parts.hostname or ""
    if parts.port:
        netloc = f"{netloc}:{parts.port}"
    return urlunsplit((parts.scheme, netloc, parts.path.rstrip("/"), "", ""))


def _normalize_base(base_url: str) -> str:
    """规范化 base_url：去掉尾部斜杠与查询串。"""
    base = sanitize_base_url(base_url)
    return base.rstrip("/")


def _is_local(url: str) -> bool:
    """是否本机回环地址。"""
    host = (urlsplit(url).hostname or "").lower()
    return host in ("127.0.0.1", "localhost", "::1")


def chat_url(base_url: str) -> str:
    """由 base_url 推导 chat/completions 地址。"""
    base = _normalize_base(base_url)
    if base.endswith("/chat/completions"):
        return base
    if re.search(r"/v\d+$", base):
        return base + "/chat/completions"
    return base + "/v1/chat/completions"


def models_url(base_url: str) -> str:
    """由 base_url 推导 models 列表地址。"""
    base = _normalize_base(base_url)
    if base.endswith("/chat/completions"):
        base = base[: -len("/chat/completions")]
    if base.endswith("/models"):
        return base
    if re.search(r"/v\d+$", base):
        return base + "/models"
    return base + "/v1/models"


def _client(base_url: str, timeout: float) -> httpx.Client:
    """构造 httpx 客户端：本机服务不走系统代理，避免代理拦截 127.0.0.1。"""
    return httpx.Client(
        timeout=httpx.Timeout(timeout, connect=min(CONNECT_TIMEOUT_S, timeout)),
        trust_env=not _is_local(base_url),
        follow_redirects=False,
    )


def _env(env: dict[str, str] | None = None) -> dict[str, str]:
    """读取环境变量（字典）。"""
    source = env if env is not None else os.environ
    return source


def resolve_llm_config(override: dict[str, Any] | None = None, env: dict[str, str] | None = None) -> dict[str, Any]:
    """合并请求覆盖与环境变量，得到本次调用的 LLM 配置（含 api_key，切勿外泄）。"""
    override = override if isinstance(override, dict) else {}
    env_map = _env(env)

    def pick(override_key: str, *env_keys: str) -> str:
        value = override.get(override_key)
        if isinstance(value, str) and value.strip():
            return value.strip()
        for key in env_keys:
            env_value = env_map.get(key)
            if isinstance(env_value, str) and env_value.strip():
                return env_value.strip()
        return ""

    base_url = pick("base_url", "WORKBENCH_LLM_BASE_URL", "OPENAI_BASE_URL")
    api_key = pick("api_key", "WORKBENCH_LLM_API_KEY", "OPENAI_API_KEY")
    model = pick("model", "WORKBENCH_LLM_MODEL", "OPENAI_MODEL")
    timeout_raw = override.get("timeout_s") or env_map.get("WORKBENCH_LLM_TIMEOUT") or DEFAULT_TIMEOUT_S
    try:
        timeout_s = float(timeout_raw)
    except (TypeError, ValueError):
        timeout_s = DEFAULT_TIMEOUT_S
    timeout_s = max(5.0, min(timeout_s, 600.0))
    try:
        temperature = float(override.get("temperature", 0.0))
    except (TypeError, ValueError):
        temperature = 0.0
    max_tokens = override.get("max_tokens")
    try:
        max_tokens = int(max_tokens) if max_tokens not in (None, "") else None
    except (TypeError, ValueError):
        max_tokens = None
    source = ""
    if override.get("base_url") or override.get("model") or override.get("api_key"):
        source = "request"
    elif env_map.get("WORKBENCH_LLM_BASE_URL") or env_map.get("WORKBENCH_LLM_API_KEY") or env_map.get("WORKBENCH_LLM_MODEL"):
        source = "env:workbench"
    elif env_map.get("OPENAI_BASE_URL") or env_map.get("OPENAI_API_KEY") or env_map.get("OPENAI_MODEL"):
        source = "env:openai"
    return {
        "base_url": _normalize_base(base_url),
        "api_key": api_key,
        "model": model,
        "timeout_s": timeout_s,
        "temperature": temperature,
        "max_tokens": max_tokens,
        "source": source,
    }


def public_llm_info(cfg: dict[str, Any]) -> dict[str, Any]:
    """可安全返回给前端/写入记录的 LLM 配置摘要（不含密钥）。"""
    return {
        "base_url": sanitize_base_url(cfg.get("base_url") or ""),
        "model": cfg.get("model") or "",
        "api_key_set": bool(cfg.get("api_key")),
        "source": cfg.get("source") or "",
        "timeout_s": cfg.get("timeout_s"),
    }


def list_models(base_url: str, api_key: str = "", *, timeout: float = 2.0) -> list[str]:
    """GET /models 列出模型名；失败抛 LLMError。"""
    if not base_url:
        raise LLMError("llm_not_configured", "未配置 LLM 服务地址")
    url = models_url(base_url)
    headers = {"Accept": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    try:
        with _client(base_url, timeout) as client:
            response = client.get(url, headers=headers)
    except httpx.TimeoutException as exc:
        raise LLMError("llm_timeout", f"探测 LLM 服务超时：{sanitize_base_url(base_url)}") from exc
    except httpx.ConnectError as exc:
        raise LLMError("llm_unreachable", f"无法连接 LLM 服务：{sanitize_base_url(base_url)}") from exc
    except httpx.HTTPError as exc:
        raise LLMError("llm_network_error", f"访问 LLM 服务失败：{type(exc).__name__}") from exc
    if response.status_code in (401, 403):
        raise LLMError("llm_auth", f"LLM 认证失败（HTTP {response.status_code}）：请检查 API Key")
    if response.status_code == 404:
        raise LLMError("llm_not_found", f"LLM 服务未提供 /models 接口（HTTP 404）：{sanitize_base_url(base_url)}")
    if response.status_code >= 400:
        raise LLMError("llm_http_error", f"LLM 服务返回错误（HTTP {response.status_code}）")
    try:
        payload = response.json()
    except ValueError as exc:
        raise LLMError("llm_bad_response", "LLM 服务返回的不是 JSON") from exc
    models: list[str] = []
    data = payload.get("data") if isinstance(payload, dict) else None
    if isinstance(data, list):
        for item in data:
            if isinstance(item, dict):
                model_id = item.get("id") or item.get("name") or item.get("model")
                if isinstance(model_id, str) and model_id:
                    models.append(model_id)
    elif isinstance(payload, dict) and isinstance(payload.get("models"), list):
        for item in payload["models"]:
            if isinstance(item, dict):
                model_id = item.get("name") or item.get("model") or item.get("id")
                if isinstance(model_id, str) and model_id:
                    models.append(model_id)
            elif isinstance(item, str):
                models.append(item)
    return models


def probe_llm(override: dict[str, Any] | None = None) -> dict[str, Any]:
    """探测可用的 LLM：已配置的环境变量/请求覆盖 + 本机常见本地服务（并行探测，避免阻塞）。"""
    from concurrent.futures import ThreadPoolExecutor

    cfg = resolve_llm_config(override)

    def probe_env() -> dict[str, Any] | None:
        if not cfg["base_url"]:
            return None
        entry: dict[str, Any] = {
            "name": "已配置的 LLM",
            "source": cfg["source"] or "request",
            "base_url": sanitize_base_url(cfg["base_url"]),
            "configured_model": cfg["model"],
            "reachable": False,
            "models": [],
            "error": "",
        }
        try:
            entry["models"] = list_models(cfg["base_url"], cfg["api_key"], timeout=_ENV_PROBE_TIMEOUT_S)[:50]
            entry["reachable"] = True
        except LLMError as exc:
            entry["error"] = exc.message
        return entry

    def probe_local(cand: dict[str, str]) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "name": cand["name"],
            "source": "local_probe",
            "base_url": cand["base_url"],
            "configured_model": "",
            "reachable": False,
            "models": [],
            "error": "",
        }
        try:
            entry["models"] = list_models(cand["base_url"], "", timeout=_LOCAL_MODEL_PROBE_TIMEOUT_S)[:50]
            entry["reachable"] = True
        except LLMError as exc:
            entry["error"] = exc.message
        return entry

    providers: list[dict[str, Any]] = []
    configured_ok = False
    seen_bases: set[str] = set()
    with ThreadPoolExecutor(max_workers=5) as pool:
        env_future = pool.submit(probe_env)
        local_futures = [pool.submit(probe_local, cand) for cand in LOCAL_CANDIDATES]
        env_entry = env_future.result()
        if env_entry is not None:
            providers.append(env_entry)
            seen_bases.add(env_entry["base_url"])
            configured_ok = bool(env_entry["reachable"])
        local_providers: list[dict[str, Any]] = []
        for cand, future in zip(LOCAL_CANDIDATES, local_futures, strict=False):
            entry = future.result()
            if entry["base_url"] in seen_bases:
                continue
            local_providers.append(entry)
            providers.append(entry)

    available = configured_ok or any(p["reachable"] and p["models"] for p in local_providers)
    recommended: dict[str, Any] | None = None
    if configured_ok and cfg["model"]:
        recommended = {"base_url": sanitize_base_url(cfg["base_url"]), "model": cfg["model"], "api_key_set": bool(cfg["api_key"]), "source": cfg["source"]}
    elif configured_ok:
        configured_models = next((p["models"] for p in providers if p["source"] == cfg["source"] and p["reachable"]), [])
        recommended = {"base_url": sanitize_base_url(cfg["base_url"]), "model": (configured_models or [""])[0], "api_key_set": bool(cfg["api_key"]), "source": cfg["source"]}
    else:
        for p in local_providers:
            if p["reachable"] and p["models"]:
                recommended = {"base_url": p["base_url"], "model": p["models"][0], "api_key_set": False, "source": "local_probe"}
                break

    hints: list[str] = []
    if not available:
        hints.append("未探测到可用的 LLM。可配置环境变量 OPENAI_BASE_URL / OPENAI_API_KEY / OPENAI_MODEL，或在页面“LLM 配置”里临时填写 base_url、模型名与 API Key（密钥只在本次请求使用，不落盘）。")
        hints.append("本机启动 Ollama（默认 127.0.0.1:11434）或 LM Studio（默认 127.0.0.1:1234）后会被自动发现。")
        hints.append("没有 LLM 时仍可使用“离线模板映射”模式：由确定性标签/正则/表格规则直接生成结构化 JSON，并带单元格 provenance。")
    else:
        hints.append("LLM 可用：生成结构化 JSON 时会把本次识别结果按 token 预算裁剪后发送，系统提示词要求逐字段给出原文引用，程序会核验引用是否真实存在。")
    return {
        "available": available,
        "configured": {"base_url": sanitize_base_url(cfg["base_url"]), "model": cfg["model"], "api_key_set": bool(cfg["api_key"]), "source": cfg["source"], "timeout_s": cfg["timeout_s"]},
        "providers": providers,
        "recommended": recommended,
        "hints": hints,
        "probed_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    }


def _map_http_error(response: httpx.Response, cfg: dict[str, Any], body_text: str) -> LLMError:
    """把 HTTP 错误映射为中文可读的 LLMError。"""
    status = response.status_code
    body = scrub_secrets(body_text or "", [cfg.get("api_key", "")])[:300]
    base = sanitize_base_url(cfg.get("base_url"))
    if status in (401, 403):
        return LLMError("llm_auth", f"LLM 认证失败（HTTP {status}）：请检查 API Key 是否正确或服务端是否要求鉴权。")
    if status == 404:
        return LLMError("llm_not_found", f"LLM 接口或模型不存在（HTTP 404）：请检查 base_url（{base}，应指向 …/v1）与模型名「{cfg.get('model')}」。")
    if status == 429:
        return LLMError("llm_rate_limited", "LLM 请求被限流（HTTP 429）：请稍后重试或降低并发。")
    if status >= 500:
        return LLMError("llm_server_error", f"LLM 服务端错误（HTTP {status}）：{body[:160]}")
    return LLMError("llm_http_error", f"LLM 请求失败（HTTP {status}）：{body[:200]}")


def chat_completion(
    cfg: dict[str, Any],
    messages: list[dict[str, str]],
    *,
    json_mode: bool = True,
    timeout_s: float | None = None,
) -> dict[str, Any]:
    """调用 OpenAI 兼容 /chat/completions。返回 {content, model, usage, elapsed_ms, json_mode}。

    失败抛 LLMError（code 机器可读、message 中文可读，绝不含 api_key）。
    """
    if not cfg.get("base_url"):
        raise LLMError("llm_not_configured", "未配置 LLM 服务地址（base_url）。请在页面填写，或设置环境变量 OPENAI_BASE_URL。")
    if not cfg.get("model"):
        raise LLMError("llm_not_configured", "未指定 LLM 模型名（model）。请在页面填写，或设置环境变量 OPENAI_MODEL。")
    url = chat_url(cfg["base_url"])
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if cfg.get("api_key"):
        headers["Authorization"] = f"Bearer {cfg['api_key']}"
    body: dict[str, Any] = {
        "model": cfg["model"],
        "messages": messages,
        "temperature": cfg.get("temperature", 0.0),
        "stream": False,
    }
    if cfg.get("max_tokens"):
        body["max_tokens"] = cfg["max_tokens"]
    if json_mode:
        body["response_format"] = {"type": "json_object"}
    timeout = float(timeout_s or cfg.get("timeout_s") or DEFAULT_TIMEOUT_S)

    t0 = time.perf_counter()
    with _client(cfg["base_url"], timeout) as client:
        try:
            response = client.post(url, headers=headers, json=body)
        except httpx.TimeoutException as exc:
            raise LLMError("llm_timeout", f"LLM 请求超时（{timeout:g}s）：服务可能不可用或过慢，可调大超时时间后重试。") from exc
        except httpx.ConnectError as exc:
            raise LLMError("llm_unreachable", f"无法连接到 LLM 服务 {sanitize_base_url(cfg['base_url'])}：请确认服务已启动、地址与端口正确、网络可达。") from exc
        except httpx.HTTPError as exc:
            raise LLMError("llm_network_error", f"访问 LLM 服务失败（{type(exc).__name__}）：{sanitize_base_url(cfg['base_url'])}") from exc
        used_json_mode = bool(json_mode)
        if response.status_code == 400 and json_mode:
            text = response.text or ""
            if "response_format" in text or "json" in text.lower():
                # 部分本地服务不支持 response_format，去掉后重试一次
                body.pop("response_format", None)
                used_json_mode = False
                try:
                    response = client.post(url, headers=headers, json=body)
                except httpx.TimeoutException as exc:
                    raise LLMError("llm_timeout", f"LLM 请求超时（{timeout:g}s）") from exc
                except httpx.ConnectError as exc:
                    raise LLMError("llm_unreachable", f"无法连接到 LLM 服务 {sanitize_base_url(cfg['base_url'])}") from exc
                except httpx.HTTPError as exc:
                    raise LLMError("llm_network_error", f"访问 LLM 服务失败（{type(exc).__name__}）") from exc
        if response.status_code >= 400:
            raise _map_http_error(response, cfg, response.text)
    elapsed_ms = int((time.perf_counter() - t0) * 1000)
    try:
        payload = response.json()
    except ValueError as exc:
        raise LLMError("llm_bad_response", "LLM 服务返回的不是合法 JSON（可能 base_url 指向了非 OpenAI 兼容服务）。") from exc
    try:
        choice = (payload.get("choices") or [])[0]
        message = choice.get("message") or {}
        content = message.get("content")
        if isinstance(content, list):
            content = "".join(str(part.get("text", "")) if isinstance(part, dict) else str(part) for part in content)
        if not isinstance(content, str) or not content.strip():
            reasoning = message.get("reasoning_content") or message.get("reasoning") or ""
            if isinstance(reasoning, str) and reasoning.strip():
                content = reasoning
            else:
                raise KeyError("empty content")
    except (IndexError, KeyError, TypeError, AttributeError) as exc:
        raise LLMError("llm_bad_response", "LLM 响应缺少 choices[0].message.content") from exc
    usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else {}
    return {
        "content": content,
        "model": str(payload.get("model") or cfg.get("model") or ""),
        "usage": {k: usage.get(k) for k in ("prompt_tokens", "completion_tokens", "total_tokens") if usage.get(k) is not None},
        "elapsed_ms": elapsed_ms,
        "json_mode": used_json_mode,
    }


def test_connection(override: dict[str, Any] | None = None) -> dict[str, Any]:
    """测试给定（或环境变量）配置的连通性：列出模型并尝试一次极短对话。"""
    cfg = resolve_llm_config(override)
    info = public_llm_info(cfg)
    if not cfg["base_url"]:
        return {"ok": False, "error": {"code": "llm_not_configured", "message": "未填写 LLM base_url，且环境变量未配置。"}, "info": info}
    result: dict[str, Any] = {"ok": False, "info": info, "models": [], "chat_ok": False, "error": None}
    try:
        models = list_models(cfg["base_url"], cfg["api_key"], timeout=4.0)
        result["models"] = models[:50]
    except LLMError as exc:
        result["error"] = {"code": exc.code, "message": exc.message}
        return result
    if not cfg["model"] and models:
        cfg = {**cfg, "model": models[0]}
        result["info"] = public_llm_info(cfg)
    if not cfg["model"]:
        result["error"] = {"code": "llm_no_model", "message": "LLM 服务可达，但没有可用模型；请先下载/启动模型。"}
        return result
    try:
        reply = chat_completion(cfg, [{"role": "user", "content": "只回复 OK"}], json_mode=False, timeout_s=min(20.0, cfg["timeout_s"]))
        result["chat_ok"] = True
        result["reply_excerpt"] = reply["content"][:80]
        result["ok"] = True
    except LLMError as exc:
        result["error"] = {"code": exc.code, "message": exc.message}
    return result
