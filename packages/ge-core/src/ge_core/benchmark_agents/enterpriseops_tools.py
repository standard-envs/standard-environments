"""EnterpriseOps model-facing tool schema normalization."""

from __future__ import annotations

from copy import deepcopy
from typing import Any


def _list(schema: dict[str, Any], key: str) -> list[Any]:
    value = schema[key]
    if not isinstance(value, list):
        raise ValueError(f"{key} schema container must be a list")
    return value


def _members(schema: dict[str, Any]) -> None:
    if "properties" in schema and not isinstance(schema["properties"], dict):
        raise ValueError("properties schema container must be an object")
    if "required" in schema and not isinstance(schema["required"], list):
        raise ValueError("required schema container must be a list")
    if "type" in schema:
        value = schema["type"]
        if not isinstance(value, (str, list)):
            raise ValueError("type schema value must be a string or list")
        if isinstance(value, list) and any(not isinstance(item, str) for item in value):
            raise ValueError("type schema list must contain only strings")


def clean_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Copy EnterpriseOps' LLM schema cleanup with explicit container errors."""
    if not isinstance(schema, dict):
        raise ValueError("schema must be an object")
    current = deepcopy(schema)
    if "oneOf" in current:
        current = _first_object(_list(current, "oneOf"))
    if "allOf" in current:
        merged: dict[str, Any] = {"type": "object", "properties": {}, "required": []}
        for member in _list(current, "allOf"):
            if not isinstance(member, dict):
                continue
            _members(member)
            merged["properties"].update(deepcopy(member.get("properties", {})))
            merged["required"].extend(deepcopy(member.get("required", [])))
        current = merged
    if "anyOf" in current:
        current = _first_object(_list(current, "anyOf"))

    _members(current)
    current.setdefault("type", "object")
    if current["type"] == "object":
        current.setdefault("properties", {})
    properties = current.get("properties")
    if not isinstance(properties, dict):
        return current

    optional: list[str] = []
    cleaned: dict[str, Any] = {}
    for name, value in properties.items():
        if not isinstance(value, dict):
            cleaned[name] = deepcopy(value)
            continue
        item = deepcopy(value)
        _members(item)
        if isinstance(item.get("type"), list):
            types = item["type"]
            non_null = [entry for entry in types if entry.lower() != "null"]
            item["type"] = non_null[0] if non_null else "string"
            if len(non_null) < len(types) or not non_null:
                optional.append(name)
        if item.get("type") == "object" and "properties" in item:
            item = clean_schema(item)
        if item.get("type") == "array" and isinstance(item.get("items"), dict):
            item["items"] = clean_schema(item["items"])
        cleaned[name] = item
    current["properties"] = cleaned
    if optional and "required" in current:
        current["required"] = [
            name for name in current["required"] if name not in optional
        ]
    return current


def _first_object(options: list[Any]) -> dict[str, Any]:
    for option in options:
        if isinstance(option, dict) and option.get("type") == "object":
            return deepcopy(option)
    return {"type": "object", "properties": {}, "required": []}
