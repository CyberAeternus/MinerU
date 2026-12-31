"""轻量 JSON Schema 子集校验与“示例 → Schema”推断。

只覆盖业务单据场景常用的关键字，避免为工作台引入额外依赖；
不认识的注解关键字（title/description/format/default 等）会被忽略。
"""

from __future__ import annotations

import math
import re
from typing import Any

__all__ = ["infer_schema_from_example", "validate_instance", "schema_required_paths", "schema_leaf_paths"]

_TYPE_CHECKS = {
    "object": lambda v: isinstance(v, dict),
    "array": lambda v: isinstance(v, list),
    "string": lambda v: isinstance(v, str),
    "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v),
    "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "boolean": lambda v: isinstance(v, bool),
    "null": lambda v: v is None,
}


def _types_of(schema: dict[str, Any]) -> set[str]:
    """取 schema 的非 null 类型集合。"""
    t = schema.get("type")
    if isinstance(t, list):
        return {str(x) for x in t if x != "null"}
    if isinstance(t, str) and t != "null":
        return {t}
    return set()


def _merge_schemas(schemas: list[dict[str, Any]]) -> dict[str, Any]:
    """合并多个示例推断出的 schema（对象合并属性，数组合并 items，标量取类型并集）。"""
    schemas = [s for s in schemas if isinstance(s, dict) and s]
    if not schemas:
        return {}
    if len(schemas) == 1:
        return schemas[0]
    union: set[str] = set()
    for s in schemas:
        union |= _types_of(s)
    if union == {"object"}:
        props: dict[str, list[Any]] = {}
        for s in schemas:
            for key, sub in (s.get("properties") or {}).items():
                props.setdefault(key, []).append(sub)
        merged: dict[str, Any] = {
            "type": ["object", "null"],
            "properties": {k: _merge_schemas(v) for k, v in props.items()},
        }
        required_sets = [set(s.get("required") or []) for s in schemas if s.get("required")]
        if required_sets:
            common = set.intersection(*required_sets)
            if common:
                merged["required"] = sorted(common)
        return merged
    if union == {"array"}:
        item_schemas = [s.get("items") for s in schemas if isinstance(s.get("items"), dict)]
        return {"type": ["array", "null"], "items": _merge_schemas(item_schemas)}
    if not union:
        return {}
    # 简单类型并集：number/integer 合并为 number；统一允许 null 与数字字符串以外的原类型
    normalized = set()
    for t in union:
        normalized.add("number" if t in ("integer", "number") else t)
    ordered = [t for t in ("string", "number", "boolean", "object", "array") if t in normalized]
    return {"type": ordered + ["null"]}


def _infer(value: Any, *, root: bool = False) -> dict[str, Any]:
    """按示例值推断单值 schema。

    示例只示意“结构”（字段名与层级），因此类型做成宽松校验：允许 null（缺失字段），
    数值字段也接受数字字符串（OCR/离线模板常见）。仅顶层对象把示例键视为必填；
    数组元素与嵌套对象不强制必填（示例行/示例条目不是完整模板）。
    """
    if value is None:
        return {"type": ["string", "number", "integer", "boolean", "array", "object", "null"]}
    if isinstance(value, bool):
        return {"type": ["boolean", "null"]}
    if isinstance(value, int):
        return {"type": ["integer", "number", "string", "null"]}
    if isinstance(value, float):
        return {"type": ["number", "string", "null"]}
    if isinstance(value, str):
        return {"type": ["string", "null"]}
    if isinstance(value, list):
        schema: dict[str, Any] = {"type": ["array", "null"]}
        if value:
            schema["items"] = _merge_schemas([_infer(v) for v in value])
        return schema
    if isinstance(value, dict):
        schema = {
            "type": ["object", "null"],
            "properties": {str(k): _infer(v) for k, v in value.items()},
        }
        if root:
            schema["required"] = [str(k) for k in value]
        return schema
    return {}


def infer_schema_from_example(example: Any) -> dict[str, Any]:
    """从“目标结构示例”推断宽松 JSON Schema：顶层示例键必填，类型允许 null/数字字符串。"""
    return _infer(example, root=True)


def _resolve_ref(ref: str, root: dict[str, Any]) -> dict[str, Any] | None:
    """解析本地 #/... 引用。"""
    if not isinstance(ref, str) or not ref.startswith("#/"):
        return None
    node: Any = root
    for part in ref[2:].split("/"):
        part = part.replace("~1", "/").replace("~0", "~")
        if isinstance(node, dict) and part in node:
            node = node[part]
        else:
            return None
    return node if isinstance(node, dict) else None


def validate_instance(instance: Any, schema: dict[str, Any]) -> list[dict[str, Any]]:
    """校验实例，返回错误列表 [{path, message}]；空列表表示通过。"""
    errors: list[dict[str, Any]] = []
    if not isinstance(schema, dict):
        return errors
    _validate(instance, schema, schema, "$", errors, depth=0)
    return errors


def _validate(
    value: Any,
    schema: dict[str, Any],
    root: dict[str, Any],
    path: str,
    errors: list[dict[str, Any]],
    *,
    depth: int,
) -> None:
    """递归校验节点；depth 防止 $ref 环导致无限递归。"""
    if depth > 64:
        return
    if "$ref" in schema:
        target = _resolve_ref(schema["$ref"], root)
        if target is not None:
            _validate(value, target, root, path, errors, depth=depth + 1)
        return
    for key in ("allOf",):
        for sub in schema.get(key) or []:
            _validate(value, sub, root, path, errors, depth=depth + 1)
    if "anyOf" in schema and isinstance(schema["anyOf"], list):
        if not any(len(validate_instance(value, sub)) == 0 for sub in schema["anyOf"] if isinstance(sub, dict)):
            errors.append({"path": path, "message": "不满足 anyOf 中任一结构"})
    if "oneOf" in schema and isinstance(schema["oneOf"], list):
        matched = sum(1 for sub in schema["oneOf"] if isinstance(sub, dict) and not validate_instance(value, sub))
        if matched != 1:
            errors.append({"path": path, "message": "需恰好满足 oneOf 中一个结构"})
    if "enum" in schema and isinstance(schema["enum"], list):
        if value not in schema["enum"]:
            errors.append({"path": path, "message": f"取值不在枚举内：{value!r}"})
    if "const" in schema and value != schema["const"]:
        errors.append({"path": path, "message": f"必须等于常量 {schema['const']!r}"})
    expected = schema.get("type")
    if expected is not None:
        types = expected if isinstance(expected, list) else [expected]
        known = [t for t in types if t in _TYPE_CHECKS]
        if known and not any(_TYPE_CHECKS[t](value) for t in known):
            errors.append({"path": path, "message": f"类型应为 {'/'.join(types)}，实际为 {_type_name(value)}"})
            return
    if isinstance(value, str):
        if "minLength" in schema and len(value) < schema["minLength"]:
            errors.append({"path": path, "message": f"长度不足 {schema['minLength']}"})
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            errors.append({"path": path, "message": f"长度超过 {schema['maxLength']}"})
        if isinstance(schema.get("pattern"), str):
            try:
                if re.search(schema["pattern"], value) is None:
                    errors.append({"path": path, "message": f"不匹配模式 {schema['pattern']}"})
            except re.error:
                pass
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            errors.append({"path": path, "message": f"小于最小值 {schema['minimum']}"})
        if "maximum" in schema and value > schema["maximum"]:
            errors.append({"path": path, "message": f"大于最大值 {schema['maximum']}"})
        if "exclusiveMinimum" in schema and value <= schema["exclusiveMinimum"]:
            errors.append({"path": path, "message": f"必须大于 {schema['exclusiveMinimum']}"})
        if "exclusiveMaximum" in schema and value >= schema["exclusiveMaximum"]:
            errors.append({"path": path, "message": f"必须小于 {schema['exclusiveMaximum']}"})
    if isinstance(value, list):
        if "minItems" in schema and len(value) < schema["minItems"]:
            errors.append({"path": path, "message": f"元素数少于 {schema['minItems']}"})
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            errors.append({"path": path, "message": f"元素数多于 {schema['maxItems']}"})
        items = schema.get("items")
        if isinstance(items, dict):
            for index, item in enumerate(value):
                _validate(item, items, root, f"{path}[{index}]", errors, depth=depth + 1)
        elif isinstance(items, list):
            for index, sub in enumerate(items[: len(value)]):
                if isinstance(sub, dict):
                    _validate(value[index], sub, root, f"{path}[{index}]", errors, depth=depth + 1)
    if isinstance(value, dict):
        props = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
        for key in schema.get("required") or []:
            if key not in value:
                errors.append({"path": f"{path}.{key}" if path != "$" else key, "message": "缺少必填字段"})
        for key, sub in props.items():
            if key in value and isinstance(sub, dict):
                _validate(value[key], sub, root, f"{path}.{key}" if path != "$" else key, errors, depth=depth + 1)
        additional = schema.get("additionalProperties", True)
        if additional is False:
            for key in value:
                if key not in props:
                    errors.append({"path": f"{path}.{key}" if path != "$" else key, "message": "不允许的额外字段"})
        elif isinstance(additional, dict):
            for key, item in value.items():
                if key not in props:
                    _validate(item, additional, root, f"{path}.{key}", errors, depth=depth + 1)


def _type_name(value: Any) -> str:
    """返回 JSON 类型名，用于错误消息。"""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    if isinstance(value, dict):
        return "object"
    return type(value).__name__


def schema_required_paths(schema: dict[str, Any] | None, root: dict[str, Any] | None = None) -> list[str]:
    """列出顶层及嵌套对象中被标记为 required 的字段路径（点号分隔）。"""
    if not isinstance(schema, dict):
        return []
    root = root if isinstance(root, dict) else schema
    result: list[str] = []

    def walk(node: dict[str, Any], prefix: str, depth: int) -> None:
        if depth > 16:
            return
        if "$ref" in node:
            target = _resolve_ref(node["$ref"], root)
            if target:
                walk(target, prefix, depth + 1)
            return
        props = node.get("properties") if isinstance(node.get("properties"), dict) else {}
        for key in node.get("required") or []:
            path = f"{prefix}.{key}" if prefix else str(key)
            if path not in result:
                result.append(path)
        for key, sub in props.items():
            if isinstance(sub, dict) and sub.get("type") == "object":
                walk(sub, f"{prefix}.{key}" if prefix else str(key), depth + 1)
            elif isinstance(sub, dict) and sub.get("type") == "array" and isinstance(sub.get("items"), dict):
                items = sub["items"]
                item_prefix = f"{prefix}.{key}[]" if prefix else f"{key}[]"
                walk(items, item_prefix, depth + 1)

    walk(schema, "", 0)
    return result


def schema_leaf_paths(schema: dict[str, Any] | None) -> list[str]:
    """列出 schema 中所有叶子字段的路径模板（数组用 [] 表示元素）。"""
    if not isinstance(schema, dict):
        return []
    result: list[str] = []

    def walk(node: dict[str, Any], prefix: str, depth: int) -> None:
        if depth > 16:
            return
        if "$ref" in node:
            target = _resolve_ref(node["$ref"], schema)
            if target:
                walk(target, prefix, depth + 1)
            return
        if node.get("type") == "object" or isinstance(node.get("properties"), dict):
            props = node.get("properties") if isinstance(node.get("properties"), dict) else {}
            if not props and prefix:
                result.append(prefix)
            for key, sub in props.items():
                if isinstance(sub, dict):
                    walk(sub, f"{prefix}.{key}" if prefix else str(key), depth + 1)
                else:
                    result.append(f"{prefix}.{key}" if prefix else str(key))
            return
        if node.get("type") == "array" and isinstance(node.get("items"), dict):
            walk(node["items"], f"{prefix}[]", depth + 1)
            return
        if prefix and prefix not in result:
            result.append(prefix)

    walk(schema, "", 0)
    return result


def flatten_json_paths(value: Any, *, max_depth: int = 24) -> list[tuple[str, Any]]:
    """把 JSON 实例展开为 (path, leaf_value) 列表。

    对象展开到叶子；数组展开为 `items[0].field` 形式；空对象/空数组本身作为叶子保留，
    便于“缺失/空”判定。
    """
    leaves: list[tuple[str, Any]] = []

    def walk(node: Any, prefix: str, depth: int) -> None:
        if depth > max_depth:
            leaves.append((prefix, node))
            return
        if isinstance(node, dict):
            if not node:
                leaves.append((prefix, {}))
                return
            for key, sub in node.items():
                child = f"{prefix}.{key}" if prefix else str(key)
                walk(sub, child, depth + 1)
            return
        if isinstance(node, list):
            if not node:
                leaves.append((prefix, []))
                return
            for index, item in enumerate(node):
                walk(item, f"{prefix}[{index}]", depth + 1)
            return
        leaves.append((prefix, node))

    walk(value, "", 0)
    return leaves
