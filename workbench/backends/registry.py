"""识别后端注册表：列出各后端、档位、能力矩阵与可用状态。"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from ..core.ocr_ir import DEFAULT_CAPABILITIES, normalize_capabilities
from . import mineru as mineru_mod
from . import paddleocr_vl as paddle_mod
from .base import CAPABILITY_LABELS, CONFIDENCE_LABELS, MULTI_PAGE_LABELS, degradations_for, describe_capabilities

BACKEND_IDS: tuple[str, ...] = ("mineru", "paddleocr_vl")


def list_backends(*, env: dict[str, str] | None = None, repo_root: Path | None = None) -> list[dict[str, Any]]:
    """返回所有已注册识别后端（含档位、能力矩阵、可用状态与不可用原因）。"""
    return [
        mineru_mod.describe(),
        paddle_mod.describe(env if env is not None else os.environ, repo_root=repo_root),
    ]


def get_backend(backend_id: str, *, env: dict[str, str] | None = None, repo_root: Path | None = None) -> dict[str, Any] | None:
    """按 ID 获取后端描述；未知 ID 返回 None。"""
    key = str(backend_id or "").strip().lower()
    for backend in list_backends(env=env, repo_root=repo_root):
        if backend["id"] == key:
            return backend
    return None


def backend_label(backend_id: str) -> str:
    """后端显示名（未知 ID 原样返回）。"""
    key = str(backend_id or "mineru").strip().lower()
    return {"mineru": "MinerU", "paddleocr_vl": "PaddleOCR-VL"}.get(key, key)


def find_profile(backend_id: str, profile_id: str, *, env: dict[str, str] | None = None, repo_root: Path | None = None) -> dict[str, Any] | None:
    """在指定后端中查找档位描述。"""
    backend = get_backend(backend_id, env=env, repo_root=repo_root)
    if backend is None:
        return None
    for profile in backend.get("profiles") or []:
        if str(profile.get("id")) == str(profile_id):
            return profile
    return None


def profile_capabilities(backend_id: str, profile_id: str) -> dict[str, Any]:
    """获取后端+档位的静态能力矩阵；未知组合回退全 false 默认值。"""
    profile = find_profile(backend_id, profile_id)
    if profile is None:
        return normalize_capabilities(DEFAULT_CAPABILITIES)
    return normalize_capabilities(profile.get("capabilities"))


def profile_capability_badges(backend_id: str, profile_id: str) -> list[dict[str, Any]]:
    """获取后端+档位的能力徽标列表。"""
    return describe_capabilities(profile_capabilities(backend_id, profile_id))


def profile_degradations(backend_id: str, profile_id: str) -> list[str]:
    """获取后端+档位的预期降级说明。"""
    return degradations_for(profile_capabilities(backend_id, profile_id))


def labels() -> dict[str, Any]:
    """界面/方案用的能力与置信度中文标签。"""
    return {
        "capabilities": dict(CAPABILITY_LABELS),
        "confidence": dict(CONFIDENCE_LABELS),
        "multi_page": dict(MULTI_PAGE_LABELS),
    }


__all__ = [
    "BACKEND_IDS",
    "list_backends",
    "get_backend",
    "backend_label",
    "find_profile",
    "profile_capabilities",
    "profile_capability_badges",
    "profile_degradations",
    "labels",
    "describe_capabilities",
    "degradations_for",
]
