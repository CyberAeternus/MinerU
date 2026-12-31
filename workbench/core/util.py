"""通用工具：原子写文件、文本归一化、JSON 容错提取、金额/日期解析。"""

from __future__ import annotations

import json
import math
import os
import re
import secrets
import tempfile
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# 时间 / 标识 / 文件
# ---------------------------------------------------------------------------


def now_iso() -> str:
    """返回带本地时区偏移的 ISO 时间字符串。"""
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def new_task_id() -> str:
    """生成按时间排序、仅含小写字母数字与连字符的任务目录名。"""
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    return f"{stamp}-{secrets.token_hex(3)}"


def new_run_id() -> str:
    """生成提示词运行记录 ID。"""
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    return f"run-{stamp}-{secrets.token_hex(2)}"


def atomic_write_bytes(path: Path, data: bytes) -> None:
    """同目录临时文件写入后原子替换，避免半截文件。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.replace(tmp_name, path)
    finally:
        try:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
        except OSError:
            pass


def atomic_write_text(path: Path, text: str) -> None:
    """UTF-8 原子写入文本。"""
    atomic_write_bytes(path, text.encode("utf-8", errors="replace"))


def atomic_write_json(path: Path, data: Any, *, indent: int = 2) -> None:
    """UTF-8 原子写入 JSON。"""
    atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=indent))


def read_json_file(path: Path, default: Any = None) -> Any:
    """读取 JSON，不存在或损坏时返回默认值（不抛出）。"""
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return default


_UNSAFE_NAME_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_WINDOWS_RESERVED = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


def safe_filename(name: str, *, max_len: int = 120) -> str:
    """清洗上传文件名：仅保留基名、去掉路径分隔与控制字符，并规避 Windows 保留名。"""
    base = os.path.basename((name or "").replace("\\", "/"))
    base = unicodedata.normalize("NFC", base)
    base = _UNSAFE_NAME_CHARS.sub("_", base).strip(" .")
    if not base:
        base = "upload.bin"
    stem, dot, suffix = base.rpartition(".")
    if not dot:
        stem, suffix = base, ""
    if stem.upper() in _WINDOWS_RESERVED:
        stem = f"_{stem}"
    suffix = suffix[:16]
    keep = max_len - (len(suffix) + 1 if suffix else 0)
    stem = stem[:max(1, keep)]
    return f"{stem}.{suffix}" if suffix else stem


def scrub_secrets(text: str, secrets_: list[str]) -> str:
    """把已知密钥从文本中抹掉，用于日志/错误消息脱敏。"""
    out = text or ""
    for secret in secrets_:
        if secret and len(secret) >= 4:
            out = out.replace(secret, "***")
    return out


# ---------------------------------------------------------------------------
# 文本归一化
# ---------------------------------------------------------------------------

_LOOSE_STRIP = re.compile(
    r"[\s\u3000，,。.、;；:：'\"“”‘’·•\-_—–~!！?？()（）\[\]【】{}<>《》「」『』|/\\]+"
)


def normalize_exact(value: Any) -> str:
    """NFKC + 折叠空白：用于“逐字相等”判断。"""
    if value is None:
        return ""
    text = unicodedata.normalize("NFKC", str(value)).replace("\r\n", "\n").replace("\r", "\n")
    return re.sub(r"[ \t\u3000]+", " ", text).strip()


def normalize_loose(value: Any) -> str:
    """去空白与常见标点、转小写：用于宽松比对（OCR 标点差异、千分位等）。"""
    text = normalize_exact(value)
    text = _LOOSE_STRIP.sub("", text)
    return text.lower()


def html_fragment_to_text(fragment: Any) -> str:
    """把单元格 HTML 片段转为可读纯文本（保留公式定界符，去掉标签）。"""
    import html as html_mod

    if fragment is None:
        return ""
    text = str(fragment)
    text = re.sub(r"<eq>(.*?)</eq>", lambda m: f"${html_mod.unescape(m.group(1))}$", text, flags=re.S | re.I)
    text = re.sub(r"<img[^>]*>", "", text, flags=re.I)
    text = re.sub(r"<br\s*/?>", " ", text, flags=re.I)
    text = re.sub(r"<[^>]+>", "", text)
    return normalize_exact(html_mod.unescape(text))


# ---------------------------------------------------------------------------
# JSON 容错提取
# ---------------------------------------------------------------------------


class JsonExtractError(ValueError):
    """无法从文本中提取合法 JSON。"""


_FENCE_RE = re.compile(r"```(?:json|JSON)?\s*(.*?)```", re.S)


def _strip_fence(text: str) -> str:
    """去掉 Markdown 代码围栏，返回内部文本（若存在）。"""
    match = _FENCE_RE.search(text)
    if match and match.group(1).strip():
        return match.group(1).strip()
    return text.strip()


def _iter_balanced_json(text: str):
    """按字符扫描出顶层平衡的 {...}/[...] 片段，感知字符串与转义。"""
    pairs = {"{": "}", "[": "]"}
    for start, ch in enumerate(text):
        if ch not in pairs:
            continue
        stack: list[str] = []
        in_string = False
        escape = False
        for idx in range(start, len(text)):
            c = text[idx]
            if in_string:
                if escape:
                    escape = False
                elif c == "\\":
                    escape = True
                elif c == '"':
                    in_string = False
                continue
            if c == '"':
                in_string = True
            elif c in pairs:
                stack.append(pairs[c])
            elif c in "}]":
                if not stack or stack.pop() != c:
                    break
                if not stack:
                    yield text[start : idx + 1]
                    break


_TRAILING_COMMA_RE = re.compile(r",(\s*[}\]])")


def _repair_jsonish(text: str) -> str:
    """轻量修复：去 BOM、尾随逗号。保守处理，不改引号与结构。"""
    out = text.lstrip("\ufeff").strip()
    out = _TRAILING_COMMA_RE.sub(r"\1", out)
    return out


def extract_json_value(text: str) -> Any:
    """从 LLM 文本里尽量提取第一个合法 JSON 值（对象/数组）。失败抛 JsonExtractError。"""
    if not isinstance(text, str) or not text.strip():
        raise JsonExtractError("响应为空")
    candidates: list[str] = []
    stripped = _strip_fence(text)
    candidates.append(stripped)
    candidates.extend(_iter_balanced_json(text))
    seen: set[str] = set()
    last_error: Exception | None = None
    for candidate in candidates:
        if candidate in seen:
            continue
        seen.add(candidate)
        for variant in (candidate, _repair_jsonish(candidate)):
            try:
                value = json.loads(variant)
            except Exception as exc:  # noqa: BLE001 - 逐候选尝试
                last_error = exc
                continue
            if isinstance(value, (dict, list)):
                return value
            # 标量不是我们要的结构化结果，继续尝试后面的候选
    raise JsonExtractError(f"未找到合法 JSON：{last_error}")


# ---------------------------------------------------------------------------
# 数值 / 金额 / 日期
# ---------------------------------------------------------------------------

_MONEY_STRIP_RE = re.compile(
    r"(?i)(人民币|rmb|cny|usd|eur|美元|元|圆|¥|￥|\$|€|,|\s|　|约|approximately|about)"
)
_NUMBER_TOKEN_RE = re.compile(r"-?\d[\d,]*(?:\.\d+)?")


def parse_number(value: Any) -> float | None:
    """把金额/数值字段转为 float；支持千分位、货币符号与括号负数。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return None if math.isnan(value) or math.isinf(value) else float(value)
    if not isinstance(value, str):
        return None
    text = unicodedata.normalize("NFKC", value).strip()
    if not text:
        return None
    negative = False
    if text.startswith("(") and text.endswith(")"):
        negative = True
        text = text[1:-1]
    cleaned = _MONEY_STRIP_RE.sub("", text)
    if cleaned.upper().startswith("-"):
        negative = True
        cleaned = cleaned[1:]
    match = re.fullmatch(r"\d+(?:\.\d+)?", cleaned)
    if not match:
        # 字段可能是“USD 2900”之类的短表达式，再尝试首个数字 token
        token = _NUMBER_TOKEN_RE.search(text)
        if not token:
            return None
        cleaned = token.group(0).replace(",", "")
    try:
        number = float(cleaned)
    except ValueError:
        return None
    return -number if negative else number


def find_number_tokens(text: str) -> list[tuple[float, str]]:
    """提取文本中的数值 token 及原文片段。"""
    tokens: list[tuple[float, str]] = []
    for match in _NUMBER_TOKEN_RE.finditer(text or ""):
        raw = match.group(0)
        cleaned = raw.replace(",", "")
        try:
            tokens.append((float(cleaned), raw))
        except ValueError:
            continue
    return tokens


_DATE_PATTERNS = [
    re.compile(r"(?P<y>(?:19|20)\d{2})\s*[-/.年]\s*(?P<m>\d{1,2})\s*[-/.月]\s*(?P<d>\d{1,2})\s*日?"),
    re.compile(r"(?P<y>(?:19|20)\d{2})(?P<m>\d{2})(?P<d>\d{2})(?!\d)"),
    re.compile(r"(?<![\d/])(?P<d>\d{1,2})/(?P<m>\d{1,2})/(?P<y>(?:19|20)\d{2})(?![\d/])"),
    re.compile(r"(?<![\d/])(?P<m>\d{1,2})/(?P<d>\d{1,2})/(?P<y>(?:19|20)\d{2})(?![\d/])"),
]


def parse_date_like(value: Any) -> tuple[int, int, int] | None:
    """识别常见日期写法，返回 (year, month, day)；无法识别返回 None。"""
    if value is None:
        return None
    text = unicodedata.normalize("NFKC", str(value)).strip()
    match = _DATE_PATTERNS[0].search(text)
    if match:
        y, m, d = int(match["y"]), int(match["m"]), int(match["d"])
        if _valid_ymd(y, m, d):
            return y, m, d
        return None
    match = _DATE_PATTERNS[1].search(text)
    if match:
        y, m, d = int(match["y"]), int(match["m"]), int(match["d"])
        if _valid_ymd(y, m, d):
            return y, m, d
    # 斜杠日月年/月日年：两种解释都可能，取月日都 <=12 时的第一种（日月年优先，符合国内单据习惯）
    for pattern in (_DATE_PATTERNS[2], _DATE_PATTERNS[3]):
        match = pattern.search(text)
        if match:
            y, m, d = int(match["y"]), int(match["m"]), int(match["d"])
            if _valid_ymd(y, m, d):
                return y, m, d
    return None


def _valid_ymd(y: int, m: int, d: int) -> bool:
    """判断年月日是否合法（含闰年）。"""
    try:
        datetime(y, m, d)
    except ValueError:
        return False
    return True


def date_candidates_in_text(text: str) -> list[tuple[int, int, int]]:
    """抽取一段文本中所有可能的日期（对斜杠含糊写法给出两种解释）。"""
    found: list[tuple[int, int, int]] = []
    for pattern in _DATE_PATTERNS[:3]:
        for match in pattern.finditer(text or ""):
            y, m, d = int(match["y"]), int(match["m"]), int(match["d"])
            if pattern is _DATE_PATTERNS[0] or pattern is _DATE_PATTERNS[1]:
                if _valid_ymd(y, m, d):
                    found.append((y, m, d))
            else:
                for mm, dd in ((m, d), (d, m)):
                    if _valid_ymd(y, mm, dd):
                        found.append((y, mm, dd))
    for match in _DATE_PATTERNS[3].finditer(text or ""):
        y, m, d = int(match["y"]), int(match["m"]), int(match["d"])
        for mm, dd in ((m, d), (d, m)):
            if _valid_ymd(y, mm, dd):
                found.append((y, mm, dd))
    return found


_CN_DIGITS = {
    "零": 0, "〇": 0, "壹": 1, "一": 1, "贰": 2, "貳": 2, "二": 2, "两": 2, "叁": 3, "參": 3, "三": 3,
    "肆": 4, "四": 4, "伍": 5, "五": 5, "陆": 6, "陸": 6, "六": 6, "柒": 7, "七": 7,
    "捌": 8, "八": 8, "玖": 9, "九": 9,
}
_CN_SMALL_UNITS = {"拾": 10, "十": 10, "佰": 100, "百": 100, "仟": 1000, "千": 1000}
_CN_BIG_UNITS = {"万": 10_000, "萬": 10_000, "亿": 100_000_000, "億": 100_000_000}


def chinese_upper_amount_to_number(text: Any) -> float | None:
    """把中文大写金额（如“壹拾万零伍佰捌拾元陆角”）解析为数值；不合法返回 None。"""
    if not isinstance(text, str):
        return None
    clean = unicodedata.normalize("NFKC", text)
    clean = re.sub(r"(人民币|RMB|￥|¥|[:：\s（）()])", "", clean)
    clean = clean.replace("整", "").replace("正", "")
    if not clean:
        return None
    if "元" not in clean and not any(u in clean for u in ("角", "分")):
        return None
    clean = clean.replace("圆", "元")
    int_part, has_yuan, frac_part = clean.partition("元")
    if not has_yuan and int_part:
        # “伍角陆分”这类没有元位的写法：整体当角分处理
        frac_part, int_part = int_part, ""
    total = 0.0
    if int_part:
        section = 0
        number = 0
        saw_digit = False
        for ch in int_part:
            if ch in _CN_DIGITS:
                number = _CN_DIGITS[ch]
                saw_digit = True
            elif ch in _CN_SMALL_UNITS:
                unit = _CN_SMALL_UNITS[ch]
                if number == 0 and not saw_digit and unit == 10:
                    number = 1
                section += number * unit
                number = 0
                saw_digit = False
            elif ch in _CN_BIG_UNITS:
                section += number
                number = 0
                saw_digit = False
                if ch in ("万", "萬"):
                    total += (section or 1) * _CN_BIG_UNITS[ch]
                else:
                    total = (total + section) * _CN_BIG_UNITS[ch]
                section = 0
            else:
                return None
        section += number
        total += section
    if frac_part:
        number = 0
        frac = 0.0
        for ch in frac_part:
            if ch in _CN_DIGITS:
                number = _CN_DIGITS[ch]
            elif ch in ("角",):
                frac += number * 0.1
                number = 0
            elif ch in ("分",):
                frac += number * 0.01
                number = 0
            elif ch in ("零", "〇"):
                continue
            else:
                return None
        total += frac
    return round(total, 2)


# ---------------------------------------------------------------------------
# bbox 工具
# ---------------------------------------------------------------------------


def normalize_bbox(value: Any) -> list[float] | None:
    """把多种 bbox 表示统一成 [x0,y0,x1,y1]（0~1），无法解析返回 None。"""
    if value is None:
        return None
    if isinstance(value, dict):
        for keys in (
            ("x0", "y0", "x1", "y1"),
            ("left", "top", "right", "bottom"),
            ("xmin", "ymin", "xmax", "ymax"),
            ("x_min", "y_min", "x_max", "y_max"),
        ):
            if all(k in value for k in keys):
                value = [value[k] for k in keys]
                break
        else:
            if all(k in value for k in ("x", "y", "w", "h")):
                value = [value["x"], value["y"], value["x"] + value["w"], value["y"] + value["h"]]
            else:
                return None
    if isinstance(value, (list, tuple)):
        nums = value
        if len(nums) == 1 and isinstance(nums[0], (list, tuple)):
            nums = nums[0]
        # 多边形 / 4 点：展平取 min/max
        if len(nums) in (4, 8) and all(isinstance(n, (list, tuple)) for n in nums):
            xs = [float(p[0]) for p in nums]
            ys = [float(p[1]) for p in nums]
            nums = [min(xs), min(ys), max(xs), max(ys)]
        elif len(nums) == 8 and all(isinstance(n, (int, float)) for n in nums):
            xs = [float(nums[i]) for i in range(0, 8, 2)]
            ys = [float(nums[i]) for i in range(1, 8, 2)]
            nums = [min(xs), min(ys), max(xs), max(ys)]
        if len(nums) != 4:
            return None
        try:
            x0, y0, x1, y1 = (float(n) for n in nums)
        except (TypeError, ValueError):
            return None
        if any(math.isnan(v) or math.isinf(v) for v in (x0, y0, x1, y1)):
            return None
        if x1 < x0:
            x0, x1 = x1, x0
        if y1 < y0:
            y0, y1 = y1, y0
        # 超过量纲的坐标（如像素）拒绝：单元格 bbox 约定为 [0,1] 归一化
        if max(abs(x0), abs(y0), abs(x1), abs(y1)) > 1.5:
            return None
        x0, y0 = max(0.0, min(1.0, x0)), max(0.0, min(1.0, y0))
        x1, y1 = max(0.0, min(1.0, x1)), max(0.0, min(1.0, y1))
        if x1 <= x0 or y1 <= y0:
            return None
        return [round(x0, 6), round(y0, 6), round(x1, 6), round(y1, 6)]
    return None


def bbox_iou(a: list[float], b: list[float]) -> float:
    """两个归一化 bbox 的交并比。"""
    ix0, iy0 = max(a[0], b[0]), max(a[1], b[1])
    ix1, iy1 = min(a[2], b[2]), min(a[3], b[3])
    if ix1 <= ix0 or iy1 <= iy0:
        return 0.0
    inter = (ix1 - ix0) * (iy1 - iy0)
    area_a = max(0.0, a[2] - a[0]) * max(0.0, a[3] - a[1])
    area_b = max(0.0, b[2] - b[0]) * max(0.0, b[3] - b[1])
    denom = area_a + area_b - inter
    return inter / denom if denom > 0 else 0.0


def bbox_contains(outer: list[float], inner: list[float]) -> float:
    """inner 落在 outer 内的面积占 inner 的比例。"""
    ix0, iy0 = max(outer[0], inner[0]), max(outer[1], inner[1])
    ix1, iy1 = min(outer[2], inner[2]), min(outer[3], inner[3])
    if ix1 <= ix0 or iy1 <= iy0:
        return 0.0
    area = max(0.0, inner[2] - inner[0]) * max(0.0, inner[3] - inner[1])
    return ((ix1 - ix0) * (iy1 - iy0)) / area if area > 0 else 0.0


def text_similarity(a: str, b: str) -> float:
    """归一化后的字符级相似度（0~1），用于跨来源文本比对。"""
    na, nb = normalize_loose(a), normalize_loose(b)
    if not na and not nb:
        return 1.0
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    if na in nb or nb in na:
        return min(len(na), len(nb)) / max(len(na), len(nb))
    import difflib

    return difflib.SequenceMatcher(None, na, nb).ratio()
