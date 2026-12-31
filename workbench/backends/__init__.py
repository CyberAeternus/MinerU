"""识别后端注册表（MinerU 内置管线 / PaddleOCR-VL 外部适配器）。"""

from __future__ import annotations

from .base import BackendError, describe_capabilities, degradations_for
from .registry import (
    BACKEND_IDS,
    backend_label,
    find_profile,
    get_backend,
    labels,
    list_backends,
    profile_capabilities,
    profile_capability_badges,
    profile_degradations,
)

__all__ = [
    "BACKEND_IDS",
    "BackendError",
    "backend_label",
    "describe_capabilities",
    "degradations_for",
    "find_profile",
    "get_backend",
    "labels",
    "list_backends",
    "profile_capabilities",
    "profile_capability_badges",
    "profile_degradations",
]
