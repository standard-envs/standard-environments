# ruff: noqa: E501
from __future__ import annotations

import ast
import math
from dataclasses import dataclass
from typing import cast

type JsonValue = (
    str | int | float | bool | None | list[JsonValue] | dict[str, JsonValue]
)


@dataclass(frozen=True, slots=True)
class ParameterRule:
    name: str
    kind: str
    required: bool


@dataclass(frozen=True, slots=True)
class CallProjection:
    criterion_id: str
    weight: float
    function: str
    arguments: dict[str, JsonValue]


_SIGNATURE_ROWS = (
    "command_output_contains=cmd:s! text:s! cwd:os timeout:i;command_output_matches=cmd:s! expected:s! cwd:os timeout:i;command_output_matches_regex=cmd:s! pattern:s! cwd:os timeout:i;command_succeeds=cmd:s! cwd:os timeout:i;csv_cell_equals=path:s! row:i! col:si! expected:s!;"
    "db_query_matches=target:s! query:s! op:s expected:j minimum:on maximum:on engine:s case_sensitive:b;db_query_matches_csv=target:s! query:s! expected_csv:s! engine:s ordered:b has_header:b mode:s;db_query_row_count=target:s! query:s! expected:i! op:s engine:s;diff_ratio=path:s! expected:s!;document_part_count=path:s! expected:i! op:s;"
    "document_text_matches=path:s! op:s expected:j minimum:on maximum:on part:oi case_sensitive:b;document_text_similarity=path:s! expected_path:s! threshold:n;docx_table_cell_matches=path:s! row:i! col:i! op:s expected:j minimum:on maximum:on table:i case_sensitive:b;file_contains=path:s! text:s!;file_contains_regex=path:s! pattern:s!;"
    "file_exists=path:s!;file_matches=path:s! expected:s!;file_not_exists=path:s!;files_equal=path1:s! path2:s!;http_response_contains=url:s! text:s! timeout:i;http_status_equals=url:s! status:i timeout:i;ical_event_matches=path:s! field:s op:s expected:j case_sensitive:b;image_not_blank=path:s! tolerance:n;"
    "image_region_similarity=path:s! expected_path:s! box:obox;image_similarity=path1:s! path2:s!;image_size_equals=path:s! width:i! height:i!;json_contains=path:s! expected_path:s!;json_key_equals=path:s! key:s! expected:j!;json_parses=path:s!;json_path_equals=path:s! json_path:s! expected:j!;"
    "json_query_count=path:s! expression:s! expected:i! op:s;json_query_matches=path:s! expression:s! op:s expected:j minimum:on maximum:on mode:s case_sensitive:b;json_schema_valid=path:s! schema:sd! mode:s;pdf_page_similarity=path:s! expected_path:s! page:i dpi:i;sheet_bold=path:s! cell:s! bold:b sheet:os mode:s;"
    "sheet_cell_matches=path:s! cell:s! op:s expected:j minimum:on maximum:on sheet:os case_sensitive:b mode:s;sheet_exists=path:s! sheet:s!;sheet_fill_color=path:s! cell:s! color:s! sheet:os mode:s;sheet_font_color=path:s! cell:s! color:s! sheet:os mode:s;sheet_formula_equals=path:s! cell:s! formula:s! sheet:os mode:s;"
    "sheet_row_count=path:s! expected:i! op:s sheet:os ignore_blank:b;sqlite_query_equals=db_path:s! query:s! expected:j!;trajectory_tool_not_used=tool_name:s! path:s;trajectory_tool_used=tool_name:s! min_count:i path:s;trajectory_turn_count=max_turns:i! path:s;xlsx_cell_equals=path:s! cell:s! expected:j! sheet:os"
)


def _parse_signature(spec: str) -> tuple[ParameterRule, ...]:
    pairs = (token.split(":", 1) for token in spec.split())
    return tuple(
        ParameterRule(name, kind.removesuffix("!"), kind.endswith("!"))
        for name, kind in pairs
    )


PROGRAMMATIC_SIGNATURES = {
    name: _parse_signature(spec)
    for name, spec in (row.split("=", 1) for row in _SIGNATURE_ROWS.split(";"))
}


_MISSING = object()


def _json_literal(value: object, *, depth: int = 0) -> JsonValue | object:
    if depth > 16:
        return _MISSING
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else _MISSING
    if isinstance(value, (list, tuple)):
        if len(value) > 1024:
            return _MISSING
        items: list[JsonValue] = []
        for item in value:
            projected = _json_literal(item, depth=depth + 1)
            if projected is _MISSING:
                return _MISSING
            items.append(cast(JsonValue, projected))
        return items
    if isinstance(value, dict):
        if len(value) > 1024:
            return _MISSING
        result: dict[str, JsonValue] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                return _MISSING
            projected = _json_literal(item, depth=depth + 1)
            if projected is _MISSING:
                return _MISSING
            result[key] = cast(JsonValue, projected)
        return result
    return _MISSING


def _literal(node: ast.expr) -> object:
    try:
        return ast.literal_eval(node)
    except (ValueError, TypeError, RecursionError, MemoryError):
        return _MISSING


def _matches(rule: ParameterRule, value: object) -> bool:
    kind = rule.kind
    if kind.startswith("o"):
        if value is None:
            return True
        kind = kind[1:]
    if kind == "s":
        return type(value) is str
    if kind == "i":
        return type(value) is int
    if kind == "n":
        return type(value) is int or (type(value) is float and math.isfinite(value))
    if kind == "b":
        return type(value) is bool
    if kind == "si":
        return type(value) in (str, int)
    if kind == "j":
        return _json_literal(value) is not _MISSING
    if kind == "sd":
        return type(value) is str or (
            isinstance(value, dict) and _json_literal(value) is not _MISSING
        )
    if kind == "box":
        return (
            isinstance(value, tuple)
            and len(value) == 4
            and all(type(item) is int for item in value)
        )
    return False


def _normalise(value: object) -> JsonValue:
    normalised = _json_literal(value)
    if normalised is _MISSING:
        raise ValueError("programmatic criterion value is not JSON-safe")
    return cast(JsonValue, normalised)


def project_literal(node: ast.expr) -> JsonValue:
    value = _literal(node)
    if value is _MISSING:
        raise ValueError("programmatic criterion value is not static JSON")
    return _normalise(value)


def project_call(call: ast.Call, function: str) -> CallProjection:
    signature = PROGRAMMATIC_SIGNATURES.get(function)
    if signature is None:
        raise ValueError("programmatic criterion function is unsupported")
    if any(isinstance(arg, ast.Starred) for arg in call.args):
        raise ValueError("programmatic criterion expanded arguments are unsupported")
    if len(call.args) > len(signature):
        raise ValueError("programmatic criterion has too many positional arguments")
    if any(keyword.arg is None for keyword in call.keywords):
        raise ValueError("programmatic criterion expanded keywords are unsupported")

    keyword_names = [keyword.arg for keyword in call.keywords]
    if len(keyword_names) != len(set(keyword_names)):
        raise ValueError("programmatic criterion keyword appears more than once")
    keywords = {keyword.arg: keyword.value for keyword in call.keywords}

    supplied: dict[str, ast.expr] = {}
    for rule, node in zip(signature, call.args, strict=False):
        supplied[rule.name] = node
    for name, node in keywords.items():
        assert name is not None
        if name in supplied:
            raise ValueError("programmatic criterion argument appears more than once")
        supplied[name] = node

    parameter_rules = {rule.name: rule for rule in signature}
    metadata_rules = {
        "name": ParameterRule("name", "os", False),
        "weight": ParameterRule("weight", "n", False),
        "isolated": ParameterRule("isolated", "b", False),
    }
    allowed = parameter_rules | metadata_rules
    if any(name not in allowed for name in supplied):
        raise ValueError("programmatic criterion keyword is unsupported")
    if any(rule.required and rule.name not in supplied for rule in signature):
        raise ValueError("programmatic criterion is missing a required argument")

    values: dict[str, object] = {}
    for name, node in supplied.items():
        value = _literal(node)
        if value is _MISSING or not _matches(allowed[name], value):
            raise ValueError("programmatic criterion argument has an invalid type")
        values[name] = value

    first_value = values[signature[0].name]
    runtime_default_id = f"{function}:{str(first_value)[:50]}"
    explicit_name = values.get("name")
    if explicit_name is not None and not isinstance(explicit_name, str):
        raise ValueError("programmatic criterion name is invalid")
    criterion_id = explicit_name or runtime_default_id
    raw_weight = values.get("weight", 1.0)
    if isinstance(raw_weight, bool) or not isinstance(raw_weight, (int, float)):
        raise ValueError("programmatic criterion weight is invalid")
    weight = float(raw_weight)
    if not 0 <= weight <= 10_000:
        raise ValueError("programmatic criterion weight is invalid")

    arguments = {
        rule.name: _normalise(values[rule.name])
        for rule in signature
        if rule.name in values
    }
    if "isolated" in values:
        arguments["isolated"] = _normalise(values["isolated"])
    return CallProjection(criterion_id, weight, function, arguments)
