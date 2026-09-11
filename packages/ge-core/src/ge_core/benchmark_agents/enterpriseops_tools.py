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
    if "required" in schema and any(
        not isinstance(item, str) for item in schema["required"]
    ):
        raise ValueError("required schema list must contain only strings")
    if "type" in schema:
        value = schema["type"]
        if not isinstance(value, (str, list)):
            raise ValueError("type schema value must be a string or list")
        if isinstance(value, list) and any(not isinstance(item, str) for item in value):
            raise ValueError("type schema list must contain only strings")


def clean_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Copy EnterpriseOps' LLM schema cleanup with explicit container errors."""
    return _clean_schema(schema, default_object=True)


def _constrains_object_scope(schema: dict[str, Any]) -> bool:
    for keyword in ("additionalProperties", "unevaluatedProperties"):
        value = schema.get(keyword, True)
        if value is False or isinstance(value, dict) and bool(value):
            return True
    return False


def _constrains_additional_properties(schema: dict[str, Any]) -> bool:
    value = schema.get("additionalProperties", True)
    return value is False or isinstance(value, dict) and bool(value)


def _has_only_object_type(schema: dict[str, Any]) -> bool:
    value = schema.get("type")
    if value is None or value == "object":
        return True
    return isinstance(value, list) and bool(value) and set(value) == {"object"}


def _explicit_object_count(options: list[Any]) -> int:
    return sum(
        isinstance(option, dict) and option.get("type") == "object"
        for option in options
    )


def _must_retain_null(schema: dict[str, Any]) -> bool:
    if "const" in schema:
        return schema["const"] is None
    if isinstance(schema.get("enum"), list):
        return None in schema["enum"]
    annotations = {
        "type",
        "title",
        "description",
        "default",
        "examples",
        "deprecated",
        "readOnly",
        "writeOnly",
        "$comment",
    }
    return bool(set(schema) - annotations)


def _clean_schema(schema: dict[str, Any], *, default_object: bool) -> dict[str, Any]:
    if not isinstance(schema, dict):
        raise ValueError("schema must be an object")
    current = deepcopy(schema)
    _members(current)
    if "oneOf" in current:
        options = _list(current, "oneOf")
        selected = _first_object(options)
        if selected is not None and _explicit_object_count(options) == 1:
            current = _merge_selected_object(current, "oneOf", selected)
        else:
            current["oneOf"] = _clean_options(options)
    if "allOf" in current:
        members = _list(current, "allOf")
        object_members = [
            member
            for member in members
            if isinstance(member, dict)
            and (
                member.get("type") == "object"
                or "type" not in member
                and default_object
                and "properties" in member
            )
        ]
        has_closed_scope = _constrains_object_scope(current) or any(
            _constrains_object_scope(member) for member in object_members
        )
        if len(object_members) == len(members):
            if has_closed_scope:
                current["allOf"] = _clean_options(members)
                current.setdefault("type", "object")
            elif _has_only_object_type(current):
                current = _merge_object_members(current, object_members)
            else:
                current["allOf"] = _clean_options(members)
        else:
            current["allOf"] = _clean_options(members)
    if "anyOf" in current:
        options = _list(current, "anyOf")
        selected = _first_object(options)
        if selected is not None and _explicit_object_count(options) == 1:
            current = _merge_selected_object(current, "anyOf", selected)
        else:
            current["anyOf"] = _clean_options(options)

    _members(current)
    if default_object and not any(
        key in current for key in ("oneOf", "anyOf", "allOf")
    ):
        current.setdefault("type", "object")
    if current.get("type") == "object":
        current.setdefault("properties", {})
    properties = current.get("properties")
    if not isinstance(properties, dict):
        return current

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
            null_types = [entry for entry in types if entry.lower() == "null"]
            null_is_constrained = _must_retain_null(item)
            retained_types = [
                *non_null,
                *(null_types[:1] if null_is_constrained else []),
            ]
            if len(retained_types) == 1:
                item["type"] = retained_types[0]
            elif retained_types:
                item.pop("type")
                alternatives = [{"type": entry} for entry in retained_types]
                if "anyOf" in item:
                    existing = item.pop("anyOf")
                    item.setdefault("allOf", [])
                    _list(item, "allOf").extend(
                        [{"anyOf": alternatives}, {"anyOf": existing}]
                    )
                else:
                    item["anyOf"] = alternatives
            elif types:
                item["type"] = types[0]
        if item.get("type") == "object" and "properties" in item:
            item = _clean_schema(item, default_object=False)
        if item.get("type") == "array" and isinstance(item.get("items"), dict):
            item["items"] = _clean_schema(item["items"], default_object=False)
        cleaned[name] = item
    current["properties"] = cleaned
    return current


def _clean_options(options: list[Any]) -> list[Any]:
    return [
        _clean_schema(option, default_object=False)
        if isinstance(option, dict)
        else deepcopy(option)
        for option in options
    ]


def _first_object(options: list[Any]) -> dict[str, Any] | None:
    for option in options:
        if isinstance(option, dict) and option.get("type") == "object":
            return deepcopy(option)
    return None


def _merge_selected_object(
    outer: dict[str, Any], union: str, selected: dict[str, Any]
) -> dict[str, Any]:
    siblings = {key: value for key, value in outer.items() if key != union}
    if (
        not _has_only_object_type(siblings)
        or _constrains_additional_properties(siblings)
        or _constrains_object_scope(selected)
    ):
        sibling_branch = _clean_schema(siblings, default_object=False)
        sibling_branch.setdefault("type", "object")
        return {
            "type": "object",
            "allOf": [
                sibling_branch,
                _clean_schema(selected, default_object=False),
            ],
        }
    merged = _merge_object_members(siblings, [selected], drop_all_of=False)
    if "required" not in siblings and "required" not in selected:
        merged.pop("required", None)
    return merged


def _merge_property_schema(left: Any, right: Any) -> Any:
    if left is False or right is False:
        return False
    if left is True:
        return deepcopy(right)
    if right is True:
        return deepcopy(left)
    if not isinstance(left, dict) or not isinstance(right, dict):
        return {"allOf": [deepcopy(left), deepcopy(right)]}
    scope_sensitive = {"if", "then", "else", "unevaluatedProperties"}
    if left != right and (
        _constrains_object_scope(left)
        or _constrains_object_scope(right)
        or scope_sensitive.intersection(left)
        or scope_sensitive.intersection(right)
    ):
        return {"allOf": [deepcopy(left), deepcopy(right)]}
    merged = deepcopy(left)
    for key, value in right.items():
        if key not in merged:
            merged[key] = deepcopy(value)
        elif merged[key] != value:
            return {"allOf": [deepcopy(left), deepcopy(right)]}
    return merged


def _merge_object_members(
    outer: dict[str, Any],
    members: list[dict[str, Any]],
    *,
    drop_all_of: bool = True,
) -> dict[str, Any]:
    merged = {
        key: deepcopy(value)
        for key, value in outer.items()
        if not (drop_all_of and key == "allOf")
    }
    merged.setdefault("type", "object")
    merged.setdefault("properties", {})
    merged.setdefault("required", [])
    for member in members:
        _members(member)
        if any(name in member for name in ("if", "then", "else")):
            merged.setdefault("allOf", []).append(
                _clean_schema(member, default_object=False)
            )
            continue
        has_coupled_conflict = any(
            name not in {"type", "properties", "required"}
            and name in merged
            and merged[name] != value
            for name, value in member.items()
        )
        if has_coupled_conflict:
            merged.setdefault("allOf", []).append(
                _clean_schema(member, default_object=False)
            )
            continue
        for name, value in member.items():
            if name == "type":
                continue
            if name == "required":
                for required_name in value:
                    if required_name not in merged["required"]:
                        merged["required"].append(deepcopy(required_name))
                continue
            if name == "properties":
                for property_name, property_schema in value.items():
                    if property_name in merged["properties"]:
                        existing = merged["properties"][property_name]
                        merged["properties"][property_name] = _merge_property_schema(
                            existing, property_schema
                        )
                    else:
                        merged["properties"][property_name] = deepcopy(property_schema)
                continue
            if name not in merged or merged[name] == value:
                merged[name] = deepcopy(value)
            elif name == "additionalProperties" and (
                merged[name] is False or value is False
            ):
                merged[name] = False
            else:
                merged.setdefault("allOf", []).append({name: deepcopy(value)})
    return merged
