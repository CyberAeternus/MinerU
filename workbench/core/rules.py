"""可配置规则集：字段格式校验与单据勾稽关系（金额/税额/价税合计、大写、明细合计等）。

规则配置来自 workbench/config/rules.json，也可由请求覆盖（用于页面上的“规则配置”编辑）。
所有规则失败信息都写成可读中文，供复核界面展示判定依据。
"""

from __future__ import annotations

import copy
import json
import re
from pathlib import Path
from typing import Any

from .util import (
    chinese_upper_amount_to_number,
    normalize_loose,
    parse_date_like,
    parse_number,
)

CONFIG_PATH = Path(__file__).resolve().parent.parent / "config" / "rules.json"

DEFAULT_THRESHOLDS: dict[str, Any] = {
    "min_independent_sources_for_green": 1,
    "require_primary_grounding": True,
    "allow_rule_derived_corroboration": True,
    "allow_human_confirm_green": True,
    "cell_agree_similarity": 0.8,
    "cell_conflict_similarity": 0.45,
    "block_match_iou": 0.35,
}


def load_rules_config(override: dict[str, Any] | None = None) -> dict[str, Any]:
    """读取默认规则配置；override 做顶层键替换（thresholds 浅合并）。非法返回默认并附带错误。"""
    try:
        config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        config = {"version": 1, "thresholds": dict(DEFAULT_THRESHOLDS), "field_aliases": {}, "profiles": {}, "default_profile": "generic"}
    if isinstance(override, dict) and override:
        merged = copy.deepcopy(config)
        for key, value in override.items():
            if key == "thresholds" and isinstance(value, dict):
                merged.setdefault("thresholds", {}).update(value)
            else:
                merged[key] = value
        config = merged
    thresholds = dict(DEFAULT_THRESHOLDS)
    if isinstance(config.get("thresholds"), dict):
        thresholds.update(config["thresholds"])
    config["thresholds"] = thresholds
    if not isinstance(config.get("profiles"), dict) or not config["profiles"]:
        config["profiles"] = {"generic": {"label": "通用", "match_keywords": [], "fields": {}, "relations": []}}
    if not isinstance(config.get("field_aliases"), dict):
        config["field_aliases"] = {}
    if config.get("default_profile") not in config["profiles"]:
        config["default_profile"] = next(iter(config["profiles"]))
    return config


def validate_rules_config(config: Any) -> list[str]:
    """校验配置结构，返回错误消息列表（空表示可用）。"""
    errors: list[str] = []
    if not isinstance(config, dict):
        return ["规则配置必须是 JSON 对象"]
    profiles = config.get("profiles")
    if profiles is not None and not isinstance(profiles, dict):
        errors.append("profiles 必须是对象")
    elif isinstance(profiles, dict):
        for name, profile in profiles.items():
            if not isinstance(profile, dict):
                errors.append(f"profile {name} 必须是对象")
                continue
            fields = profile.get("fields")
            if fields is not None and not isinstance(fields, dict):
                errors.append(f"profile {name}.fields 必须是对象")
            relations = profile.get("relations")
            if relations is not None and not isinstance(relations, list):
                errors.append(f"profile {name}.relations 必须是数组")
            else:
                for rel in relations or []:
                    if not isinstance(rel, dict):
                        errors.append(f"profile {name}.relations 含非对象项")
                        continue
                    rtype = rel.get("type")
                    if rtype not in ("add_equals", "sum_field_equals", "uppercase_equals_number", "equals"):
                        errors.append(f"profile {name}.relations 含未知类型 {rtype!r}")
                    if rtype == "add_equals" and (not isinstance(rel.get("operands"), list) or not rel.get("target")):
                        errors.append(f"relation {rel.get('id')} 缺少 operands/target")
                    if rtype == "sum_field_equals" and (not rel.get("array") or not rel.get("target")):
                        errors.append(f"relation {rel.get('id')} 缺少 array/target")
                    if rtype == "uppercase_equals_number" and (not rel.get("uppercase") or not rel.get("number")):
                        errors.append(f"relation {rel.get('id')} 缺少 uppercase/number")
    if "field_aliases" in config and not isinstance(config["field_aliases"], dict):
        errors.append("field_aliases 必须是对象")
    if "thresholds" in config and not isinstance(config["thresholds"], dict):
        errors.append("thresholds 必须是对象")
    return errors


def select_profile(config: dict[str, Any], document_text: str, requested: str | None = None) -> str:
    """选择规则档案：显式指定优先；auto 时按关键词命中数选择，全不命中用默认档案。"""
    profiles = config.get("profiles") or {}
    if requested and requested in profiles:
        return requested
    if requested and requested not in ("auto", "自动", ""):
        return requested if requested in profiles else str(config.get("default_profile") or "generic")
    text = normalize_loose(document_text)[:200_000]
    best_name = None
    best_score = 0
    for name, profile in profiles.items():
        if not isinstance(profile, dict):
            continue
        keywords = profile.get("match_keywords") or []
        score = sum(1 for kw in keywords if kw and normalize_loose(kw) in text)
        if score > best_score:
            best_score = score
            best_name = name
    if best_name:
        return best_name
    return str(config.get("default_profile") or "generic")


# ---------------------------------------------------------------------------
# 字段别名解析
# ---------------------------------------------------------------------------


def _canonical_aliases(config: dict[str, Any], canonical: str) -> list[str]:
    """取某规范字段的全部别名（含键名本身），统一为 loose 形式。"""
    aliases = [canonical]
    raw = (config.get("field_aliases") or {}).get(canonical)
    if isinstance(raw, list):
        aliases.extend(str(a) for a in raw if isinstance(a, (str, int, float)))
    return [normalize_loose(a) for a in aliases if normalize_loose(a)]


def leaf_key(path: str) -> str:
    """取字段路径的末级键（去掉数组下标）。"""
    tail = path.split(".")[-1]
    tail = re.sub(r"\[\d+\]$", "", tail)
    return tail.replace("[]", "")


def canonical_for_key(config: dict[str, Any], profile_name: str, key: str) -> str | None:
    """把结构化 JSON 的字段键映射到当前档案的规范字段名；无匹配返回 None。"""
    profile = (config.get("profiles") or {}).get(profile_name) or {}
    fields = profile.get("fields") or {}
    normalized = normalize_loose(key)
    if not normalized:
        return None
    for canonical in fields:
        if normalized in _canonical_aliases(config, canonical):
            return canonical
    # 关系里出现的规范字段也允许映射
    for rel in profile.get("relations") or []:
        if not isinstance(rel, dict):
            continue
        candidates: list[str] = []
        if isinstance(rel.get("operands"), list):
            candidates.extend(str(x) for x in rel["operands"])
        for key_name in ("target", "array", "uppercase", "number", "left", "right"):
            if rel.get(key_name):
                candidates.append(str(rel[key_name]))
        for canonical in candidates:
            if normalized == normalize_loose(canonical) or normalized in _canonical_aliases(config, canonical):
                return canonical
    return None


def map_canonical_fields(config: dict[str, Any], profile_name: str, data: Any) -> dict[str, list[dict[str, Any]]]:
    """在结构化数据中找出规范字段对应的实例：[{path, value, key}]。"""
    result: dict[str, list[dict[str, Any]]] = {}

    def walk(node: Any, prefix: str, depth: int, in_array: bool) -> None:
        if depth > 24:
            return
        if isinstance(node, dict):
            for key, value in node.items():
                path = f"{prefix}.{key}" if prefix else str(key)
                canonical = canonical_for_key(config, profile_name, str(key))
                # 数组元素内部同名字段（如明细行的 amount）属于明细行内容，不作为顶层规范字段实例
                if canonical is not None and not isinstance(value, dict) and not in_array:
                    result.setdefault(canonical, []).append({"path": path, "value": value, "key": str(key)})
                if isinstance(value, (dict, list)):
                    walk(value, path, depth + 1, in_array or isinstance(value, list))
        elif isinstance(node, list):
            for index, item in enumerate(node):
                walk(item, f"{prefix}[{index}]", depth + 1, True)

    walk(data, "", 0, False)
    return result


def _find_amount_in_item(item: Any, amount_keys: list[str]) -> tuple[float | None, str | None, Any]:
    """在明细行对象里找金额字段（按配置键名，支持别名）。"""
    if not isinstance(item, dict):
        return None, None, None
    normalized_keys = [normalize_loose(k) for k in amount_keys] if amount_keys else []
    for key, value in item.items():
        if normalized_keys and normalize_loose(key) not in normalized_keys:
            continue
        number = parse_number(value)
        if number is not None:
            return number, str(key), value
    # 未配置 amount_keys 时尝试常见键
    for key, value in item.items():
        if any(token in normalize_loose(key) for token in ("amount", "金额", "total", "小计", "价税合计")):
            number = parse_number(value)
            if number is not None:
                return number, str(key), value
    return None, None, None


# ---------------------------------------------------------------------------
# 规则求值
# ---------------------------------------------------------------------------


def _fmt(value: float) -> str:
    """金额/数值的紧凑可读格式（避免 :g 截断有效数字）。"""
    text = f"{value:.6f}".rstrip("0").rstrip(".")
    return text if text not in ("", "-0") else "0"


def _result(
    rule_id: str,
    label: str,
    status: str,
    message: str,
    *,
    kind: str = "field",
    paths: list[str] | None = None,
    detail: dict[str, Any] | None = None,
    derived: bool = False,
) -> dict[str, Any]:
    """构造统一规则结果。"""
    return {
        "rule_id": rule_id,
        "label": label,
        "kind": kind,
        "status": status,  # pass | fail | skipped
        "message": message,
        "paths": paths or [],
        "detail": detail or {},
        "derived": derived,
    }


def evaluate_rules(
    data: Any,
    config: dict[str, Any],
    profile_name: str,
    *,
    data_paths: list[str] | None = None,
) -> dict[str, Any]:
    """对结构化数据执行字段规则与勾稽关系。

    返回：
      profile, profile_label, results（全部规则结果）,
      field_results: {字段路径（实例路径与规范化路径模板）: [规则结果]},
      relation_results: [...], canonical: {规范名: [{path, value}]}
    """
    profile = (config.get("profiles") or {}).get(profile_name) or {}
    fields_cfg: dict[str, Any] = profile.get("fields") or {}
    relations_cfg: list[Any] = profile.get("relations") or []
    canonical = map_canonical_fields(config, profile_name, data)
    results: list[dict[str, Any]] = []
    field_results: dict[str, list[dict[str, Any]]] = {}

    def attach(paths: list[str], result: dict[str, Any]) -> None:
        for path in paths:
            field_results.setdefault(path, []).append(result)

    # 1) 字段规则
    for canonical_name, field_cfg in fields_cfg.items():
        if not isinstance(field_cfg, dict):
            continue
        label = str(field_cfg.get("label") or canonical_name)
        instances = canonical.get(canonical_name, [])
        if field_cfg.get("required"):
            if not instances:
                res = _result(
                    f"required:{canonical_name}",
                    f"{label}必填",
                    "fail",
                    f"缺少必填字段「{label}」（{canonical_name}）",
                    paths=[canonical_name],
                )
                results.append(res)
                attach([canonical_name], res)
            else:
                for inst in instances:
                    value = inst["value"]
                    empty = value is None or (isinstance(value, str) and not value.strip()) or value == [] or value == {}
                    if empty:
                        res = _result(
                            f"required:{canonical_name}",
                            f"{label}必填",
                            "fail",
                            f"字段「{label}」为空",
                            paths=[inst["path"]],
                        )
                        results.append(res)
                        attach([inst["path"]], res)
        for inst in instances:
            path, value = inst["path"], inst["value"]
            if value is None or (isinstance(value, str) and not value.strip()):
                continue  # 缺值由状态引擎按“缺失”处理，不再叠加格式失败
            type_name = str(field_cfg.get("type") or "")
            patterns = field_cfg.get("pattern")
            if patterns:
                pat_list = patterns if isinstance(patterns, list) else [patterns]
                ok = False
                for pat in pat_list:
                    try:
                        if re.search(str(pat), str(value)):
                            ok = True
                            break
                    except re.error:
                        continue
                if ok:
                    res = _result(
                        f"pattern:{canonical_name}",
                        f"{label}格式",
                        "pass",
                        f"「{label}」格式符合规则",
                        paths=[path],
                        detail={"value": value, "patterns": pat_list},
                    )
                else:
                    res = _result(
                        f"pattern:{canonical_name}",
                        f"{label}格式",
                        "fail",
                        f"「{label}」= {value!r} 不符合格式要求 {pat_list}",
                        paths=[path],
                        detail={"value": value, "patterns": pat_list},
                    )
                results.append(res)
                attach([path], res)
            if type_name == "date":
                parsed = parse_date_like(value)
                if parsed is None:
                    res = _result(
                        f"date:{canonical_name}",
                        f"{label}日期格式",
                        "fail",
                        f"「{label}」= {value!r} 不是可识别的日期",
                        paths=[path],
                    )
                else:
                    res = _result(
                        f"date:{canonical_name}",
                        f"{label}日期格式",
                        "pass",
                        f"「{label}」= {value!r} 解析为 {parsed[0]:04d}-{parsed[1]:02d}-{parsed[2]:02d}",
                        paths=[path],
                        detail={"parsed": list(parsed)},
                    )
                results.append(res)
                attach([path], res)
            elif type_name == "money":
                number = parse_number(value)
                if number is None:
                    res = _result(f"money:{canonical_name}", f"{label}金额格式", "fail", f"「{label}」= {value!r} 不是合法金额", paths=[path])
                else:
                    res = _result(
                        f"money:{canonical_name}",
                        f"{label}金额格式",
                        "pass",
                        f"「{label}」= {value!r} 解析为 {_fmt(number)}",
                        paths=[path],
                        detail={"value": number},
                    )
                results.append(res)
                attach([path], res)
            elif type_name == "chinese_amount_upper":
                number = chinese_upper_amount_to_number(value)
                if number is None:
                    res = _result(
                        f"upper:{canonical_name}",
                        f"{label}大写金额格式",
                        "fail",
                        f"「{label}」= {value!r} 无法解析为中文大写金额",
                        paths=[path],
                    )
                else:
                    res = _result(
                        f"upper:{canonical_name}",
                        f"{label}大写金额格式",
                        "pass",
                        f"「{label}」解析为 {_fmt(number)}",
                        paths=[path],
                        detail={"value": number},
                    )
                results.append(res)
                attach([path], res)
            elif type_name == "container_number":
                text = re.sub(r"[\s\-]", "", str(value)).upper()
                if re.fullmatch(r"[A-Z]{3,4}\d{6,8}", text):
                    res = _result(f"container:{canonical_name}", "箱号格式", "pass", f"箱号 {text} 符合 ISO 6346 样式", paths=[path])
                else:
                    res = _result(f"container:{canonical_name}", "箱号格式", "fail", f"箱号 {value!r} 不符合 4 位字母 + 6~8 位数字", paths=[path])
                results.append(res)
                attach([path], res)

    # 2) 勾稽关系
    relation_results: list[dict[str, Any]] = []
    for rel in relations_cfg:
        if not isinstance(rel, dict):
            continue
        rel_id = str(rel.get("id") or rel.get("type") or "relation")
        label = str(rel.get("label") or rel_id)
        rtype = rel.get("type")
        tolerance = float(rel.get("tolerance", 0.01) or 0.0)

        def paths_of(canonical_name: str) -> list[str]:
            return [inst["path"] for inst in canonical.get(canonical_name, [])]

        def single_value(canonical_name: str) -> tuple[float | None, Any, str | None]:
            instances = canonical.get(canonical_name, [])
            if not instances:
                return None, None, None
            inst = instances[0]
            return parse_number(inst["value"]), inst["value"], inst["path"]

        if rtype == "add_equals":
            operands = [str(o) for o in rel.get("operands") or []]
            target_name = str(rel.get("target") or "")
            paths = paths_of(target_name) + [p for o in operands for p in paths_of(o)]
            numbers: list[float] = []
            missing: list[str] = []
            raw_operands: dict[str, Any] = {}
            for op in operands:
                num, raw, _ = single_value(op)
                if num is None:
                    missing.append(op)
                else:
                    numbers.append(num)
                    raw_operands[op] = raw
            target_num, target_raw, _ = single_value(target_name)
            if target_num is None:
                missing.append(target_name)
            if missing:
                res = _result(rel_id, label, "skipped", f"缺少参与勾稽的字段：{', '.join(missing)}", kind="relation", paths=paths, detail={"relation": rtype})
            else:
                total = sum(numbers)
                tol = max(tolerance, abs(target_num) * 1e-6)
                diff = total - target_num
                detail = {"operands": raw_operands, "sum": round(total, 6), "target": target_raw, "difference": round(diff, 6), "tolerance": tol}
                if abs(diff) <= tol:
                    res = _result(rel_id, label, "pass", f"{' + '.join(raw_operands.get(o, str(o)) for o in operands)} = {target_raw}（勾稽一致）", kind="relation", paths=paths, detail=detail, derived=True)
                else:
                    res = _result(rel_id, label, "fail", f"勾稽不一致：{_fmt(total)} ≠ {_fmt(target_num)}（差额 {_fmt(diff)}，容差 {_fmt(tol)}）", kind="relation", paths=paths, detail=detail, derived=True)
        elif rtype == "sum_field_equals":
            array_name = str(rel.get("array") or "")
            target_name = str(rel.get("target") or "")
            amount_keys = [str(k) for k in rel.get("amount_keys") or []]
            instances = canonical.get(array_name, [])
            array_items: list[tuple[str, Any]] = []
            for inst in instances:
                if isinstance(inst["value"], list):
                    array_items.extend((f"{inst['path']}[{i}]", item) for i, item in enumerate(inst["value"]))
            target_num, target_raw, target_path = single_value(target_name)
            paths = paths_of(target_name) + paths_of(array_name)
            if not array_items or target_num is None:
                res = _result(rel_id, label, "skipped", "缺少明细数组或目标金额，无法核对", kind="relation", paths=paths, detail={"relation": rtype})
            else:
                total = 0.0
                count = 0
                item_paths: list[str] = []
                for item_path, item in array_items:
                    num, key, _ = _find_amount_in_item(item, amount_keys)
                    if num is not None:
                        total += num
                        count += 1
                        item_paths.append(item_path)
                if count == 0:
                    res = _result(rel_id, label, "skipped", "明细行中未找到可解析的金额字段", kind="relation", paths=paths, detail={"relation": rtype})
                else:
                    tol = max(tolerance, abs(target_num) * 1e-6)
                    diff = total - target_num
                    detail = {"sum": round(total, 6), "target": target_raw, "item_count": count, "difference": round(diff, 6), "tolerance": tol}
                    use_paths = paths + item_paths
                    if abs(diff) <= tol:
                        res = _result(rel_id, label, "pass", f"{count} 条明细合计 {_fmt(total)} = {target_raw}（勾稽一致）", kind="relation", paths=use_paths, detail=detail, derived=True)
                    else:
                        res = _result(rel_id, label, "fail", f"明细合计 {_fmt(total)} ≠ {target_raw}（差额 {_fmt(diff)}，容差 {_fmt(tol)}）", kind="relation", paths=use_paths, detail=detail, derived=True)
        elif rtype == "uppercase_equals_number":
            upper_name = str(rel.get("uppercase") or "")
            number_name = str(rel.get("number") or "")
            upper_inst = (canonical.get(upper_name) or [None])[0]
            number_inst = (canonical.get(number_name) or [None])[0]
            paths = paths_of(upper_name) + paths_of(number_name)
            if not upper_inst or not number_inst:
                res = _result(rel_id, label, "skipped", "缺少大写或小写金额字段", kind="relation", paths=paths, detail={"relation": rtype})
            else:
                upper_value = chinese_upper_amount_to_number(upper_inst["value"])
                lower_value = parse_number(number_inst["value"])
                if upper_value is None or lower_value is None:
                    res = _result(rel_id, label, "skipped", "大写金额或小写金额无法解析，跳过比对", kind="relation", paths=paths, detail={"relation": rtype})
                else:
                    tol = max(tolerance, abs(lower_value) * 1e-6)
                    diff = upper_value - lower_value
                    detail = {"uppercase": upper_inst["value"], "uppercase_value": upper_value, "number": number_inst["value"], "number_value": lower_value, "difference": round(diff, 6)}
                    if abs(diff) <= tol:
                        res = _result(rel_id, label, "pass", f"大写 {_fmt(upper_value)} = 小写 {_fmt(lower_value)}（一致）", kind="relation", paths=paths, detail=detail, derived=True)
                    else:
                        res = _result(rel_id, label, "fail", f"大写 {_fmt(upper_value)} ≠ 小写 {_fmt(lower_value)}（差额 {_fmt(diff)}）", kind="relation", paths=paths, detail=detail, derived=True)
        elif rtype == "equals":
            left_name = str(rel.get("left") or "")
            right_name = str(rel.get("right") or "")
            left, right = single_value(left_name), single_value(right_name)
            paths = paths_of(left_name) + paths_of(right_name)
            if left[1] is None or right[1] is None:
                res = _result(rel_id, label, "skipped", "缺少参与比对的字段", kind="relation", paths=paths, detail={"relation": rtype})
            elif normalize_loose(left[1]) == normalize_loose(right[1]):
                res = _result(rel_id, label, "pass", f"一致：{left[1]!r}", kind="relation", paths=paths, derived=True)
            else:
                res = _result(rel_id, label, "fail", f"不一致：{left[1]!r} ≠ {right[1]!r}", kind="relation", paths=paths, derived=True)
        else:
            continue
        relation_results.append(res)
        results.append(res)
        attach(res["paths"], res)

    return {
        "profile": profile_name,
        "profile_label": str(profile.get("label") or profile_name),
        "results": results,
        "field_results": field_results,
        "relation_results": relation_results,
        "canonical": canonical,
    }
