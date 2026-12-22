"""454: a Batch VM's identity can never delete or overwrite a stored run tree."""

from __future__ import annotations

import re
import textwrap
import unicodedata
from collections.abc import Iterable
from pathlib import Path
from typing import NamedTuple

import pytest

from scripts.repo_scans import scan_matches, scanned_files

ROOT = Path(__file__).resolve().parents[3]
#: The files this guard reads (grammar: `scripts/repo_scans.py`).
SCANS = ("infra/gcpbatch/*.tf", "infra/gcpbatch/*.tf.json")
#: Outside named run and conversion outputs, neither role can delete or overwrite.
_NON_DELETING = {"roles/storage.objectViewer", "roles/storage.objectCreator"}
_RUNNER = "google_service_account.runner.email"
_IDENT_START_CATS = frozenset({"Lu", "Ll", "Lt", "Lm", "Lo", "Nl"})
_IDENT_CONT_CATS = _IDENT_START_CATS | frozenset({"Nd", "Mn", "Mc", "Pc"})
_OTHER_ID_START = frozenset(
    {"\u1885", "\u1886", "\u2118", "\u212e", "\u309b", "\u309c"}
)
_OTHER_ID_CONT = _OTHER_ID_START | frozenset(
    {"\u00b7", "\u0387", "\u19da", *(chr(cp) for cp in range(0x1369, 0x1372))}
)
_TOP_LEVEL_BLOCK_ARITY: dict[str, int] = {
    "resource": 2,
    "data": 2,
    "ephemeral": 2,
    "variable": 1,
    "output": 1,
    "provider": 1,
    "check": 1,
    "locals": 0,
    "terraform": 0,
    "moved": 0,
    "import": 0,
    "removed": 0,
}
_SIMPLE_ESCAPES = {"n": "\n", "r": "\r", "t": "\t", '"': '"', "\\": "\\"}
_HEX_DIGITS = frozenset("0123456789abcdefABCDEF")
_BUCKET_IAM_KINDS = (
    "google_storage_bucket_iam_member",
    "google_storage_bucket_iam_binding",
    "google_storage_bucket_iam_policy",
)
_MANAGED_FOLDER_IAM_KINDS = (
    "google_storage_managed_folder_iam_member",
    "google_storage_managed_folder_iam_binding",
    "google_storage_managed_folder_iam_policy",
)
_CANARY_CAS_LABELS = frozenset({"canary_cas_read", "canary_cas_trees"})


class _HclToken(NamedTuple):
    """Single HCL2 lexical token with character offsets in scrubbed text."""

    kind: str
    value: str
    start: int
    end: int


class _HclBlock(NamedTuple):
    """Parsed nested HCL2 block inside a resource body."""

    kind: str
    attrs: dict[str, list[tuple[str, ...]]]
    blocks: tuple[_HclBlock, ...] = ()


class _HclResource(NamedTuple):
    """Parsed top-level HCL2 `resource` block with normalized attributes and blocks."""

    kind: str
    label: str
    raw: str
    attrs: dict[str, list[tuple[str, ...]]]
    blocks: tuple[_HclBlock, ...]


class _BucketIamRule(NamedTuple):
    """Allowed attributes and optional condition for one bucket IAM member grant."""

    bucket: tuple[str, ...]
    role: tuple[str, ...]
    member: tuple[str, ...]
    for_each: tuple[str, ...] | None = None
    condition: tuple[str, ...] | None = None


def _scan_ident(text: str, start: int) -> int:
    """Return end index of a Unicode HCL2 identifier starting at *start*, or *start*."""
    n = len(text)
    if start >= n:
        return start
    ch = text[start]
    if (
        ch != "_"
        and ch not in _OTHER_ID_START
        and unicodedata.category(ch) not in _IDENT_START_CATS
    ):
        return start
    i = start + 1
    while i < n:
        ch = text[i]
        if (
            ch in {"_", "-"}
            or ch in _OTHER_ID_CONT
            or unicodedata.category(ch) in _IDENT_CONT_CATS
        ):
            i += 1
        else:
            break
    return i


def _match_heredoc_start(text: str, start: int) -> tuple[str, int] | None:
    """Match an HCL2 `<<IDENT` or `<<-IDENT` opener and return (marker, body_pos)."""
    if text[start : start + 2] != "<<":
        return None
    pos = start + 3 if text[start + 2 : start + 3] == "-" else start + 2
    end = _scan_ident(text, pos)
    if end == pos:
        return None
    marker = text[pos:end]
    ws_end = end
    while ws_end < len(text) and text[ws_end] in " \t":
        ws_end += 1
    if text[ws_end : ws_end + 2] == "\r\n":
        return marker, ws_end + 2
    if text[ws_end : ws_end + 1] == "\n":
        return marker, ws_end + 1
    return None


def _scan_quoted(text: str, start: int) -> int:
    """Return end index after a double-quoted HCL2 string and its templates."""
    i, n = start + 1, len(text)
    while i < n:
        ch = text[i]
        if ch == "\\":
            i += 2
        elif ch == '"':
            return i + 1
        elif text[i : i + 3] in {"$${", "%%{"}:
            i += 3
        elif text[i : i + 2] in {"${", "%{"}:
            i = _scan_template_expr(text, i + 2)
        else:
            i += 1
    raise ValueError(f"unterminated HCL string at offset {start}")


def _scan_template_expr(text: str, start: int) -> int:
    """Return end index after the closing `}` of a `${...}` or `%{...}` expression."""
    i, n, depth = start, len(text), 1
    while i < n and depth:
        ch = text[i]
        if ch == '"':
            i = _scan_quoted(text, i)
        elif text[i : i + 2] == "<<":
            i = _scan_heredoc(text, i)
        elif ch == "#" or text[i : i + 2] == "//":
            nl = text.find("\n", i)
            i = n if nl < 0 else nl + 1
        elif text[i : i + 2] == "/*":
            end = text.find("*/", i + 2)
            if end < 0:
                raise ValueError(f"unterminated HCL block comment at offset {i}")
            i = end + 2
        else:
            depth += 1 if ch == "{" else -1 if ch == "}" else 0
            i += 1
    if depth:
        raise ValueError(f"unterminated HCL template expression at offset {start}")
    return i


def _scan_heredoc(text: str, start: int) -> int:
    """Return end index of a `<<IDENT` / `<<-IDENT` heredoc before its final newline."""
    matched = _match_heredoc_start(text, start)
    if matched is None:
        raise ValueError(f"invalid HCL heredoc opener at offset {start}")
    marker, i = matched
    n, at_line_start = len(text), True
    while i < n:
        if at_line_start:
            nl = text.find("\n", i)
            line_end = n if nl < 0 else nl
            if text[i:line_end].strip(" \t\r") == marker:
                return line_end
            at_line_start = False
        if text[i : i + 3] in {"$${", "%%{"}:
            i += 3
        elif text[i : i + 2] in {"${", "%{"}:
            i = _scan_template_expr(text, i + 2)
        elif text[i] == "\n":
            i += 1
            at_line_start = True
        else:
            i += 1
    raise ValueError(f"unterminated HCL heredoc {marker!r} at offset {start}")


def _strip_hcl_comments(text: str) -> str:
    """Strip a leading BOM and `#`/`//`/`/* ... */` comments outside strings."""
    text = text.removeprefix("\ufeff")
    out: list[str] = []
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if ch == '"':
            end = _scan_quoted(text, i)
            out.append(text[i:end])
            i = end
        elif text[i : i + 2] == "<<":
            end = _scan_heredoc(text, i)
            out.append(text[i:end])
            i = end
        elif ch == "#" or text[i : i + 2] == "//":
            nl = text.find("\n", i)
            i = n if nl < 0 else nl
        elif text[i : i + 2] == "/*":
            end = text.find("*/", i + 2)
            if end < 0:
                raise ValueError(f"unterminated HCL block comment at offset {i}")
            out.append(" ")
            i = end + 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _tokenize_hcl(scrubbed: str) -> list[_HclToken]:
    """Tokenize comment-stripped HCL2 text into strings, heredocs, and symbols."""
    tokens: list[_HclToken] = []
    i, n = 0, len(scrubbed)
    while i < n:
        ch = scrubbed[i]
        if ch in " \t\r":
            i += 1
        elif ch == "\n":
            tokens.append(_HclToken("NL", "\n", i, i + 1))
            i += 1
        elif ch == '"':
            end = _scan_quoted(scrubbed, i)
            tokens.append(_HclToken("STR", scrubbed[i:end], i, end))
            i = end
        elif scrubbed[i : i + 2] == "<<":
            end = _scan_heredoc(scrubbed, i)
            tokens.append(_HclToken("HEREDOC", scrubbed[i:end], i, end))
            i = end
        elif ch in "{}[]()=":
            tokens.append(_HclToken(ch, ch, i, i + 1))
            i += 1
        elif (ident_end := _scan_ident(scrubbed, i)) > i:
            tokens.append(_HclToken("IDENT", scrubbed[i:ident_end], i, ident_end))
            i = ident_end
        else:
            tokens.append(_HclToken("OTHER", ch, i, i + 1))
            i += 1
    return tokens


def _expr_tokens(expr: str) -> tuple[str, ...]:
    """Return normalized non-newline token values for an HCL2 attribute expression."""
    return tuple(
        tok.value
        for tok in _tokenize_hcl(_strip_hcl_comments(expr))
        if tok.kind != "NL"
    )


_RUNNER_MEMBER = _expr_tokens(f'"serviceAccount:${{{_RUNNER}}}"')
_WORKER_MEMBER = _expr_tokens('"serviceAccount:${google_service_account.worker.email}"')
_EACH_MEMBER = _expr_tokens('"serviceAccount:${each.value.email}"')
_BATCH_BUCKET = _expr_tokens("google_storage_bucket.batch.name")
_CAS_BUCKET = _expr_tokens("data.google_storage_bucket.cas.name")
_VIEWER = _expr_tokens('"roles/storage.objectViewer"')
_CREATOR = _expr_tokens('"roles/storage.objectCreator"')
_ADMIN = _expr_tokens('"roles/storage.objectAdmin"')
_CAS_TREES_COND = _expr_tokens("local.cas_trees")
_CANARY_RUNNERS = _expr_tokens("google_service_account.canary_runner")
_TEAM_ASSET_FOR_EACH = _expr_tokens("var.team_private_asset_grants")
_TEAM_ASSET_BUCKET = _expr_tokens("each.value.bucket")
_TEAM_ASSET_ROLE = _expr_tokens(
    "google_project_iam_custom_role.team_private_asset_reader[0].id"
)
_TEAM_ASSET_MEMBER = _expr_tokens(
    '"serviceAccount:${google_service_account.canary_runner[each.value.job_id].email}"'
)
_TEAM_ASSET_PRECONDITION = _expr_tokens(
    "(!contains(local.team_private_asset_reserved_buckets, "
    "each.value.bucket) && "
    "tostring(data.google_storage_bucket.team_private_asset[each.value.bucket]"
    ".project_number) == data.google_project.this.number && "
    "data.google_storage_bucket.team_private_asset[each.value.bucket]"
    ".uniform_bucket_level_access)"
)
_TEAM_ASSET_CONDITION = _expr_tokens(
    'endswith(each.value.object_prefix, "/") ? '
    r'"resource.name.startsWith(\"projects/_/buckets/'
    r'${each.value.bucket}/objects/${each.value.object_prefix}\")" : '
    r'"resource.name == \"projects/_/buckets/'
    r'${each.value.bucket}/objects/${each.value.object_prefix}\""'
)
_ALLOWED_BUCKET_IAM: dict[str, _BucketIamRule] = {
    "runner_batch_read": _BucketIamRule(_BATCH_BUCKET, _VIEWER, _RUNNER_MEMBER),
    "runner_batch_write": _BucketIamRule(
        _BATCH_BUCKET,
        _expr_tokens("each.value.role"),
        _RUNNER_MEMBER,
        for_each=_expr_tokens("local.runner_batch_writes"),
        condition=_expr_tokens(
            r'"resource.name.startsWith(\"${local.batch_objects}/${each.value.prefix}\")"'
        ),
    ),
    "worker_batch_bucket": _BucketIamRule(_BATCH_BUCKET, _ADMIN, _WORKER_MEMBER),
    "runner_cas_reader": _BucketIamRule(_CAS_BUCKET, _VIEWER, _RUNNER_MEMBER),
    "runner_cas_trees": _BucketIamRule(
        _CAS_BUCKET, _CREATOR, _RUNNER_MEMBER, condition=_CAS_TREES_COND
    ),
    "worker_cas_trees": _BucketIamRule(
        _CAS_BUCKET, _CREATOR, _WORKER_MEMBER, condition=_CAS_TREES_COND
    ),
    "worker_cas_read": _BucketIamRule(_CAS_BUCKET, _VIEWER, _WORKER_MEMBER),
    "worker_plugin_run_cleanup": _BucketIamRule(
        _CAS_BUCKET,
        _expr_tokens("google_project_iam_custom_role.plugin_run_cleanup.id"),
        _WORKER_MEMBER,
        condition=_expr_tokens(
            r'"resource.name.startsWith(\"projects/_/buckets/'
            r'${data.google_storage_bucket.cas.name}/objects/plugin-runs/\")"'
        ),
    ),
    "worker_deletes_call_records": _BucketIamRule(
        _expr_tokens('"${var.project_id}-gateway-calls"'),
        _expr_tokens("google_project_iam_custom_role.call_record_deletion.id"),
        _WORKER_MEMBER,
    ),
    "canary_cas_read": _BucketIamRule(
        _CAS_BUCKET, _VIEWER, _EACH_MEMBER, for_each=_CANARY_RUNNERS
    ),
    "canary_cas_trees": _BucketIamRule(
        _CAS_BUCKET,
        _CREATOR,
        _EACH_MEMBER,
        for_each=_CANARY_RUNNERS,
        condition=_CAS_TREES_COND,
    ),
    "team_private_asset_read": _BucketIamRule(
        _TEAM_ASSET_BUCKET,
        _TEAM_ASSET_ROLE,
        _TEAM_ASSET_MEMBER,
        for_each=_TEAM_ASSET_FOR_EACH,
        condition=_TEAM_ASSET_CONDITION,
    ),
}
_CANARY_FOLDER_FOR_EACH = _expr_tokens("google_storage_managed_folder.canary_job")
_CANARY_FOLDER_BUCKET = _expr_tokens("each.value.bucket")
_CANARY_FOLDER_NAME = _expr_tokens("each.value.name")
_CANARY_FOLDER_ROLE = _expr_tokens(
    "google_project_iam_custom_role.canary_job_objects[0].id"
)
_CANARY_FOLDER_MEMBER = _expr_tokens(
    '"serviceAccount:${google_service_account.canary_runner[each.key].email}"'
)


def _parse_block_body(
    tokens: list[_HclToken],
) -> tuple[dict[str, list[tuple[str, ...]]], tuple[_HclBlock, ...]]:
    """Parse top-level attributes and direct nested blocks inside a block body."""
    attrs: dict[str, list[tuple[str, ...]]] = {}
    blocks: list[_HclBlock] = []
    i, n = 0, len(tokens)
    while i < n:
        if tokens[i].kind == "NL":
            i += 1
            continue
        if tokens[i].kind == "IDENT" and i + 1 < n and tokens[i + 1].kind == "=":
            name = tokens[i].value
            i += 2
            expr: list[str] = []
            depth = 0
            while i < n:
                kind = tokens[i].kind
                if kind == "NL" and depth == 0:
                    i += 1
                    break
                if kind in "{[(":
                    depth += 1
                elif kind in "}])":
                    depth -= 1
                if kind != "NL":
                    expr.append(tokens[i].value)
                i += 1
            attrs.setdefault(name, []).append(tuple(expr))
            continue
        block_kind = tokens[i].value if tokens[i].kind == "IDENT" else ""
        while i < n and tokens[i].kind not in {"{", "NL"}:
            i += 1
        if i >= n or tokens[i].kind == "NL":
            i += 1
            continue
        open_idx = i
        depth, i = 1, i + 1
        while i < n and depth:
            depth += 1 if tokens[i].kind == "{" else -1 if tokens[i].kind == "}" else 0
            i += 1
        child_attrs, child_blocks = _parse_block_body(tokens[open_idx + 1 : i - 1])
        blocks.append(
            _HclBlock(kind=block_kind, attrs=child_attrs, blocks=child_blocks)
        )
    return attrs, tuple(blocks)


def _decode_hcl_string_label(raw: str) -> str:
    """Decode a quoted HCL2 block label per HCL2 escape rules, failing closed."""
    assert len(raw) >= 2 and raw[0] == '"' and raw[-1] == '"'
    inner = raw[1:-1]
    out: list[str] = []
    i, n = 0, len(inner)
    while i < n:
        ch = inner[i]
        if ch == "\\":
            if i + 1 >= n:
                raise ValueError(f"dangling escape in HCL label {raw!r}")
            esc = inner[i + 1]
            if esc in _SIMPLE_ESCAPES:
                out.append(_SIMPLE_ESCAPES[esc])
                i += 2
            elif esc in {"u", "U"}:
                width = 4 if esc == "u" else 8
                hex_digits = inner[i + 2 : i + 2 + width]
                if len(hex_digits) != width or any(
                    c not in _HEX_DIGITS for c in hex_digits
                ):
                    raise ValueError(f"invalid Unicode escape in HCL label {raw!r}")
                codepoint = int(hex_digits, 16)
                if codepoint > 0x10FFFF or 0xD800 <= codepoint <= 0xDFFF:
                    raise ValueError(f"invalid Unicode scalar in HCL label {raw!r}")
                out.append(chr(codepoint))
                i += 2 + width
            else:
                raise ValueError(f"unsupported escape \\{esc} in HCL label {raw!r}")
        elif inner[i : i + 3] in {"$${", "%%{"}:
            out.append(inner[i + 1 : i + 3])
            i += 3
        elif inner[i : i + 2] in {"${", "%{"}:
            raise ValueError(f"template syntax not allowed in HCL label {raw!r}")
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _label_text(tok: _HclToken) -> str:
    """Return decoded label text from an HCL2 string or identifier token."""
    return _decode_hcl_string_label(tok.value) if tok.kind == "STR" else tok.value


def _parse_resources(text: str) -> list[_HclResource]:
    """Extract all top-level HCL2 `resource` blocks and their normalized attributes."""
    scrubbed = _strip_hcl_comments(text)
    tokens = _tokenize_hcl(scrubbed)
    found: list[_HclResource] = []
    header: list[_HclToken] = []
    i, n = 0, len(tokens)
    while i < n:
        tok = tokens[i]
        if tok.kind == "NL":
            i += 1
            continue
        if tok.kind == "}":
            raise ValueError(f"unexpected '}}' at top level at offset {tok.start}")
        if tok.kind != "{":
            header.append(tok)
            i += 1
            continue
        open_idx = i
        depth, i = 1, i + 1
        while i < n and depth:
            depth += 1 if tokens[i].kind == "{" else -1 if tokens[i].kind == "}" else 0
            i += 1
        if depth:
            raise ValueError(f"unterminated HCL block at offset {tok.start}")
        close_idx = i - 1
        if not header or header[0].kind != "IDENT":
            offset = header[0].start if header else tok.start
            raise ValueError(
                f"unexpected HCL top-level block header at offset {offset}"
            )
        arity = _TOP_LEVEL_BLOCK_ARITY.get(header[0].value)
        if arity is None:
            raise ValueError(
                f"unsupported HCL top-level block {header[0].value!r} "
                f"at offset {header[0].start}"
            )
        if len(header) != arity + 1 or any(
            label.kind not in {"STR", "IDENT"} for label in header[1:]
        ):
            raise ValueError(
                f"malformed HCL {header[0].value!r} header at offset {header[0].start}"
            )
        if header[0].value == "resource":
            attrs, blocks = _parse_block_body(tokens[open_idx + 1 : close_idx])
            found.append(
                _HclResource(
                    kind=_label_text(header[1]),
                    label=_label_text(header[2]),
                    raw=scrubbed[header[0].start : tokens[close_idx].end],
                    attrs=attrs,
                    blocks=blocks,
                )
            )
        header.clear()
    if header:
        raise ValueError(f"unexpected trailing HCL tokens at offset {header[0].start}")
    return found


def _load_terraform_files(paths: Iterable[Path]) -> list[_HclResource]:
    """Parse `.tf` files and fail closed on any `.tf.json` file in the guarded root."""
    found: list[_HclResource] = []
    for path in paths:
        if path.name.endswith(".tf.json"):
            raise ValueError(
                f"Terraform JSON file {path.name!r} is disallowed in guarded root"
            )
        found.extend(_parse_resources(path.read_text()))
    return found


def _all_resources() -> list[_HclResource]:
    """All top-level HCL2 `resource` blocks across the scanned Terraform files."""
    return _load_terraform_files(scanned_files(ROOT, SCANS, untracked=True))


def _blocks(kind: str) -> list[str]:
    """Every comment-stripped `resource "<kind>"` block across the scanned files."""
    return [res.raw for res in _all_resources() if res.kind == kind]


def _is_allowed_bucket_iam_resource(res: _HclResource) -> bool:
    """Allow only declared bucket IAM member grants with exact scope and condition."""
    if res.kind != "google_storage_bucket_iam_member":
        return False
    rule = _ALLOWED_BUCKET_IAM.get(res.label)
    if rule is None:
        return False
    expected_for_each = [rule.for_each] if rule.for_each is not None else None
    if (
        res.attrs.get("bucket") != [rule.bucket]
        or res.attrs.get("role") != [rule.role]
        or res.attrs.get("member") != [rule.member]
        or res.attrs.get("for_each") != expected_for_each
        or res.attrs.get("count") is not None
    ):
        return False
    conditions = [b for b in res.blocks if b.kind == "condition"]
    if rule.condition is None:
        return res.blocks == ()
    if len(conditions) != 1 or conditions[0].attrs.get("expression") != [
        rule.condition
    ]:
        return False
    if res.label != "team_private_asset_read":
        return len(res.blocks) == 1
    lifecycles = [b for b in res.blocks if b.kind == "lifecycle"]
    if len(res.blocks) != 2 or len(lifecycles) != 1:
        return False
    lifecycle = lifecycles[0]
    if lifecycle.attrs or len(lifecycle.blocks) != 1:
        return False
    precondition = lifecycle.blocks[0]
    return (
        precondition.kind == "precondition"
        and precondition.attrs.get("condition") == [_TEAM_ASSET_PRECONDITION]
        and set(precondition.attrs) == {"condition", "error_message"}
    )


def _is_allowed_managed_folder_iam_resource(res: _HclResource) -> bool:
    """Allow only the per-job canary managed-folder member grant and custom role."""
    return (
        res.kind == "google_storage_managed_folder_iam_member"
        and res.label == "canary_job_objects"
        and res.attrs.get("for_each") == [_CANARY_FOLDER_FOR_EACH]
        and res.attrs.get("bucket") == [_CANARY_FOLDER_BUCKET]
        and res.attrs.get("managed_folder") == [_CANARY_FOLDER_NAME]
        and res.attrs.get("role") == [_CANARY_FOLDER_ROLE]
        and res.attrs.get("member") == [_CANARY_FOLDER_MEMBER]
        and res.attrs.get("count") is None
        and res.blocks == ()
    )


def _write_table() -> dict[str, str]:
    text = (ROOT / "infra/gcpbatch/main.tf").read_text()
    rows = re.findall(r'\w+\s*=\s*\{ role = "([^"]+)", prefix = "([^"]+)" \}', text)
    return {prefix: role for role, prefix in rows}


def test_the_runner_reaches_the_batch_bucket_through_member_grants_only() -> None:
    # A binding or policy resource is authoritative and would bypass the rules below.
    for kind in (
        "google_storage_bucket_iam_binding",
        "google_storage_bucket_iam_policy",
    ):
        assert not [b for b in _blocks(kind) if "google_storage_bucket.batch" in b]
    project = [b for b in _blocks("google_project_iam_member") if _RUNNER in b]
    assert not [b for b in project if "roles/storage" in b]


def test_an_unconditional_runner_grant_on_the_batch_bucket_cannot_delete() -> None:
    grants = [
        block
        for block in _blocks("google_storage_bucket_iam_member")
        if "google_storage_bucket.batch.name" in block and _RUNNER in block
    ]
    unconditional = [grant for grant in grants if "condition {" not in grant]
    assert len(grants) > len(unconditional) > 0
    for grant in unconditional:
        assert re.search(r'role\s*=\s*"([^"]+)"', grant).group(1) in _NON_DELETING  # type: ignore[union-attr]


def test_every_conditional_runner_grant_is_bound_to_its_tables_prefix() -> None:
    conditional = [
        block
        for block in _blocks("google_storage_bucket_iam_member")
        if "google_storage_bucket.batch.name" in block
        and _RUNNER in block
        and "condition {" in block
    ]
    assert conditional
    for grant in conditional:
        # The expression is built from the row's own prefix, so the table is the truth.
        assert "for_each = local.runner_batch_writes" in grant
        assert "role     = each.value.role" in grant
        # The whole expression, so nothing can be OR-ed onto the prefix test.
        expression = re.search(r'expression = "(.*)"\n', grant)
        assert expression is not None
        assert expression.group(1) == (
            'resource.name.startsWith(\\"${local.batch_objects}/${each.value.prefix}\\")'
        )


def test_only_live_output_prefixes_carry_a_role_that_can_delete() -> None:
    """Replacement and deletion stay confined to the three named output prefixes."""
    table = _write_table()
    assert table["sha256/"] == "roles/storage.objectCreator"
    assert {p for p, role in table.items() if role not in _NON_DELETING} == {
        "jobs/",
        "skill2env/generation/",
        "skill2env/validation/",
    }


def test_canary_job_role_waits_for_the_iam_api() -> None:
    """A fresh project enables IAM before creating the canary's custom role."""
    header = 'resource "google_project_iam_custom_role" "canary_job_objects" {'
    [role] = [
        block
        for block in _blocks("google_project_iam_custom_role")
        if block.startswith(header)
    ]
    assert re.search(
        r"^\s*depends_on\s*=\s*\[google_project_service\.apis"
        r'\["iam\.googleapis\.com"\]\]\s*$',
        role,
        re.MULTILINE,
    )


def test_skill2env_phase_outputs_allow_progress_replacement_without_control_writes():
    """Phase outputs can be replaced; trusted control records stay read-only."""
    from uuid import uuid4

    def object_name(job, phase, file):
        """Where the removed Skill2Env GCP runner wrote one phase file."""
        return f"skill2env/{phase}/{job}/{file}"

    table = _write_table()
    job = uuid4()
    for phase in ("generation", "validation"):
        name = object_name(job, phase, "progress/0.json")
        assert any(
            name.startswith(prefix) and role == "roles/storage.objectAdmin"
            for prefix, role in table.items()
        )
    control = object_name(job, "control", "request.json")
    assert not any(
        control.startswith(prefix) and role != "roles/storage.objectViewer"
        for prefix, role in table.items()
    )


def test_bucket_grants_match_the_shared_canary_and_private_asset_rules() -> None:
    """Check each bucket member against its declared role, scope and conditions."""
    resources = [res for res in _all_resources() if res.kind in _BUCKET_IAM_KINDS]
    assert resources
    canary_labels = {res.label for res in resources if res.label in _CANARY_CAS_LABELS}
    assert canary_labels == _CANARY_CAS_LABELS
    unexpected = [
        f"{res.kind}.{res.label}"
        for res in resources
        if not _is_allowed_bucket_iam_resource(res)
    ]
    assert not unexpected, f"unexpected bucket IAM blocks: {unexpected}"


def test_only_per_job_canary_folders_hold_managed_folder_grants() -> None:
    """Every managed-folder IAM block is scoped to each canary's own job folder."""
    resources = [
        res for res in _all_resources() if res.kind in _MANAGED_FOLDER_IAM_KINDS
    ]
    assert [res.label for res in resources] == ["canary_job_objects"]
    unexpected = [
        f"{res.kind}.{res.label}"
        for res in resources
        if not _is_allowed_managed_folder_iam_resource(res)
    ]
    assert not unexpected, f"unexpected managed-folder IAM blocks: {unexpected}"


def test_team_private_asset_reader_is_get_only_and_never_bound_at_project_level() -> (
    None
):
    """Private asset reads use a get-only role and a per-object bucket condition."""
    headers = [
        b
        for b in _blocks("google_project_iam_custom_role")
        if b.startswith(
            'resource "google_project_iam_custom_role" "team_private_asset_reader" {'
        )
    ]
    assert len(headers) == 1
    role = headers[0]
    assert re.search(
        r'^\s*role_id\s*=\s*"geTeamPrivateAssetReader"\s*$', role, re.MULTILINE
    )
    assert re.search(
        r'^\s*permissions\s*=\s*\["storage\.objects\.get"\]\s*$',
        role,
        re.MULTILINE,
    )
    assert re.search(
        r"^\s*depends_on\s*=\s*\[google_project_service\.apis"
        r'\["iam\.googleapis\.com"\]\]\s*$',
        role,
        re.MULTILINE,
    )
    assert "retain_team_private_asset_reader_role" in role
    assert "length(var.team_private_asset_grants) > 0" in role
    grants = [
        res
        for res in _all_resources()
        if res.kind == "google_storage_bucket_iam_member"
        and res.label == "team_private_asset_read"
    ]
    assert len(grants) == 1
    assert _is_allowed_bucket_iam_resource(grants[0])
    for kind in (
        "google_project_iam_member",
        "google_project_iam_binding",
        "google_project_iam_policy",
        "google_project_iam_audit_config",
    ):
        for block in _blocks(kind):
            assert "team_private_asset_reader" not in block
            assert "team_private_asset_grants" not in block


def test_hcl_scrubber_and_parser_handle_comments_whitespace_strings_and_heredocs() -> (
    None
):
    """HCL2 scrubber and parser handle comments, whitespace, strings, and heredocs."""
    sample = textwrap.dedent(
        r"""
        # resource "google_storage_bucket_iam_member" "commented_hash" {
        #   bucket = google_storage_bucket.batch.name
        # }
        // resource "google_storage_bucket_iam_member" "commented_slash" {
        //   bucket = google_storage_bucket.batch.name
        // }
        /* resource "google_storage_bucket_iam_member" "commented_block" {
             bucket = google_storage_bucket.batch.name
           } */
        locals {
          url = "https://example.com/#not-comment/*also-not*/"
          script = <<EOF
        # keep hash
        // keep slash
        /* keep block */
          EOF still in body
        resource "google_storage_bucket_iam_member" "inside_heredoc" {
          bucket = google_storage_bucket.batch.name
        }
        EOF   
          flush_indented = <<FLUSH
        body line
          FLUSH
          indented = <<-END
            }
            resource "google_storage_bucket_iam_member" "inside_indented" {
              bucket = google_storage_bucket.batch.name
            }
          END  
          dollars = "$$${literal"
          quad_dollars = "$$$${literal"
          percents = "%%%{literal"
        }
        /* leading */ resource "google_storage_bucket_iam_member" "leading_comment" {
          bucket = google_storage_bucket.batch.name # trailing comment
          role   = "roles/storage.objectViewer" // slash comment
          member = "serviceAccount:${lookup(local.m, "}", "x")}"
          condition {
            title      = "tricky \"}\\ }"
            note       = "ends with backslash \\"
            member     = "serviceAccount:${google_service_account.runner.email}"
            expression = <<-EXPR
              member = "serviceAccount:${google_service_account.runner.email}"
            EXPR
          }
        }
        """
    )
    scrubbed = _strip_hcl_comments(sample)
    assert '"https://example.com/#not-comment/*also-not*/"' in scrubbed
    assert "# keep hash" in scrubbed
    assert "commented_hash" not in scrubbed
    assert "commented_slash" not in scrubbed
    assert "commented_block" not in scrubbed

    resources = _parse_resources(sample)
    assert [(r.kind, r.label) for r in resources] == [
        ("google_storage_bucket_iam_member", "leading_comment")
    ]
    [res] = resources
    assert res.attrs["bucket"] == [_expr_tokens("google_storage_bucket.batch.name")]
    assert res.attrs["member"] == [
        _expr_tokens('"serviceAccount:${lookup(local.m, "}", "x")}"')
    ]
    assert not _is_allowed_bucket_iam_resource(res)

    body = (
        "\n"
        "  for_each = local.job_accounts\n"
        "  bucket   = google_storage_bucket.batch.name\n"
        '  role     = "roles/storage.objectViewer"\n'
        '  member   = "serviceAccount:${each.value.email}"\n'
        "}\n"
    )
    for header in (
        'resource "google_storage_bucket_iam_member" "extra" {',
        'resource  "google_storage_bucket_iam_member"  "extra"  {',
        'resource\t"google_storage_bucket_iam_member"\t"extra"{',
        'resource"google_storage_bucket_iam_member""extra"{',
        '/* inline */ resource "google_storage_bucket_iam_member" "extra" {',
        'resource /* a */ "google_storage_bucket_iam_member" /* b */ "extra" /* c */ {',
        'resource\n  "google_storage_bucket_iam_member"\n  "extra"\n{',
        "resource google_storage_bucket_iam_member extra {",
        "resource google_storage_bucket_iam_member café {",
        r'resource "google_storage_bucket_iam_m\u0065mber" "extra" {',
        r'resource "google_storage_bucket_iam_m\U00000065mber" "extra" {',
    ):
        parsed = _parse_resources(header + body)
        assert len(parsed) == 1, f"missed header: {header!r}"
        assert parsed[0].kind == "google_storage_bucket_iam_member"
        assert parsed[0].label in {"extra", "café"}
        assert not _is_allowed_bucket_iam_resource(parsed[0])

    plain_benign = _parse_resources('resource "null_resource" "example" {}')
    escaped_benign = _parse_resources(
        r'resource "null_r\u0065source" "ex\U00000061mple" {}'
    )
    assert [(r.kind, r.label) for r in escaped_benign] == [
        (r.kind, r.label) for r in plain_benign
    ]

    assert _parse_resources('ephemeral "google_secret" "tok" {}') == []

    bom_grant = '\ufeffresource "google_storage_bucket_iam_member" "extra" {' + body
    bom_parsed = _parse_resources(bom_grant)
    assert [(r.kind, r.label) for r in bom_parsed] == [
        ("google_storage_bucket_iam_member", "extra")
    ]
    assert not _is_allowed_bucket_iam_resource(bom_parsed[0])

    for marker in ("A\u00b7B", "\u2118"):
        hidden_grant = (
            f"locals {{\n  x = <<{marker}\n}}\n/*\n{marker}\n}}\n"
            'resource "google_storage_bucket_iam_member" "extra" {' + body + "# */\n"
        )
        hidden_parsed = _parse_resources(hidden_grant)
        assert [(r.kind, r.label) for r in hidden_parsed] == [
            ("google_storage_bucket_iam_member", "extra")
        ]
        assert not _is_allowed_bucket_iam_resource(hidden_parsed[0])

    for heredoc_body in (
        '${/*\nOUT\n*/ ""}\n/*\n',
        '${/*\nOUT\n*/ ""}\n$${not_expr\n/*\n',
    ):
        heredoc_template_grant = (
            f"locals {{\n  x = <<OUT\n{heredoc_body}OUT\n}}\n"
            'resource "google_storage_bucket_iam_member" "extra" {' + body + "# */\n"
        )
        heredoc_template_parsed = _parse_resources(heredoc_template_grant)
        assert [(r.kind, r.label) for r in heredoc_template_parsed] == [
            ("google_storage_bucket_iam_member", "extra")
        ]
        assert not _is_allowed_bucket_iam_resource(heredoc_template_parsed[0])

    for broken in (
        'resource "google_storage_bucket_iam_member" "x" { a = "unterminated }',
        '/* unterminated comment resource "google_storage_bucket_iam_member" "x" {}',
        'resource "google_storage_bucket_iam_member" "x" {\n  a = <<EOF\n  hello\n',
        'resource "google_storage_bucket_iam_member" "x" {',
        'resource "google_storage_bucket_iam_member" "a" "b" {}',
        r'resource "google_storage_bucket_iam_member" "bad\x41" {}',
        'resource "google_storage_bucket_iam_member" "${var.x}" {}',
        "locals {\n  x = <<123\n}\n",
        "locals {\n  x = <<A\u200cB\n}\n",
        'bogus "google_storage_bucket_iam_member" "extra" {}',
        'locals {}\n\ufeffresource "google_storage_bucket_iam_member" "extra" {}',
        'ephemeral "only_one" {}',
        'locals "extra" {}',
        'module "extra" { source = "../modules/extra" }',
        'resource "google_storage_bucket_iam_member" "dangling"',
    ):
        with pytest.raises(ValueError):
            _parse_resources(broken)


def test_terraform_json_files_in_guarded_root_fail_closed(tmp_path: Path) -> None:
    """Any `.tf.json` file in `infra/gcpbatch/` is scanned and fails closed."""
    assert scan_matches(SCANS, "infra/gcpbatch/extra.tf.json")
    assert scan_matches(SCANS, "infra/gcpbatch/extra_override.tf.json")
    tf_json = tmp_path / "extra.tf.json"
    tf_json.write_text(
        '{"resource": {"google_storage_bucket_iam_member": {"extra": '
        '{"bucket": "${google_storage_bucket.batch.name}", '
        '"role": "roles/storage.objectAdmin", "member": "allUsers"}}}}\n'
    )
    with pytest.raises(ValueError, match=r"\.tf\.json"):
        _load_terraform_files([tf_json])


def test_bucket_and_folder_iam_allow_list_rejects_forbidden_mutations() -> None:
    """Allow-list rejects canary Batch grants, aliases, bindings, and extra labels."""
    disallowed_bucket = [
        """
        resource "google_storage_bucket_iam_member" "canary_batch_read" {
          for_each = google_service_account.canary_runner
          bucket   = google_storage_bucket.batch.name
          role     = "roles/storage.objectViewer"
          member   = "serviceAccount:${each.value.email}"
        }
        """,
        (
            'resource "google_storage_bucket_iam_member" "canary_batch_interp" {\n'
            "  for_each = var.job_identity_canaries\n"
            '  bucket   = "${var.project_id}-batch"\n'
            '  role     = "roles/storage.objectViewer"\n'
            '  member   = "serviceAccount:'
            '${google_service_account.canary_runner[each.key].email}"\n'
            "}\n"
        ),
        """
        locals { job_accounts = google_service_account.canary_runner }
        resource "google_storage_bucket_iam_member" "x" {
          for_each = local.job_accounts
          bucket   = google_storage_bucket.batch.name
          role     = "roles/storage.objectViewer"
          member   = "serviceAccount:${each.value.email}"
        }
        """,
        """
        resource "google_storage_bucket_iam_member" "runner_batch_read" {
          for_each = local.all_runners
          bucket   = google_storage_bucket.batch.name
          role     = "roles/storage.objectViewer"
          member   = "serviceAccount:${each.value.email}"
        }
        """,
        """
        resource "google_storage_bucket_iam_member" "canary_cas_read" {
          for_each = google_service_account.canary_runner
          bucket   = google_storage_bucket.batch.name
          role     = "roles/storage.objectViewer"
          member   = "serviceAccount:${each.value.email}"
        }
        """,
        """
        resource "google_storage_bucket_iam_member" "canary_extra" {
          for_each = google_service_account.canary_runner
          bucket   = data.google_storage_bucket.cas.name
          role     = "roles/storage.objectAdmin"
          member   = "serviceAccount:${each.value.email}"
        }
        """,
        """
        resource "google_storage_bucket_iam_binding" "runner_batch" {
          bucket  = google_storage_bucket.batch.name
          role    = "roles/storage.objectViewer"
          members = ["serviceAccount:${google_service_account.runner.email}"]
        }
        """,
        """
        resource "google_storage_bucket_iam_policy" "batch_policy" {
          bucket      = google_storage_bucket.batch.name
          policy_data = data.google_iam_policy.batch.policy_data
        }
        """,
        """
        resource "google_storage_bucket_iam_member" "canary_cas_read" {
          for_each = google_service_account.canary_runner
          bucket   = data.google_storage_bucket.cas.name
          role     = "roles/storage.objectAdmin"
          member   = "serviceAccount:${each.value.email}"
        }
        """,
        """
        resource "google_storage_bucket_iam_member" "canary_cas_trees" {
          for_each = google_service_account.canary_runner
          bucket   = data.google_storage_bucket.cas.name
          role     = "roles/storage.objectCreator"
          member   = "serviceAccount:${each.value.email}"
        }
        """,
        """
        resource "google_storage_bucket_iam_member" "extra_runner_batch" {
          bucket = google_storage_bucket.batch.name
          role   = "roles/storage.admin"
          member = "serviceAccount:${google_service_account.runner.email}"
        }
        """,
        """
        resource "google_storage_bucket_iam_member" "team_private_asset_read" {
          for_each = var.team_private_asset_grants
          bucket   = each.value.bucket
          role     = google_project_iam_custom_role.\
team_private_asset_reader[0].id
          member   = "serviceAccount:${google_service_account.\
canary_runner[each.value.job_id].email}"
        }
        """,
        """
        resource "google_storage_bucket_iam_member" "team_private_asset_read" {
          for_each = var.team_private_asset_grants
          bucket   = each.value.bucket
          role     = "roles/storage.objectViewer"
          member   = "serviceAccount:${google_service_account.\
canary_runner[each.value.job_id].email}"
          condition {
            title      = "team-private-asset-${each.key}"
            expression = "resource.name.startsWith(\\"projects/_/buckets/\
${each.value.bucket}/objects/${each.value.object_prefix}\\")"
          }
        }
        """,
        """
        resource "google_storage_bucket_iam_member" "team_private_asset_read" {
          for_each = var.team_private_asset_grants
          bucket   = each.value.bucket
          role     = google_project_iam_custom_role.\
team_private_asset_reader[0].id
          member   = "serviceAccount:${google_service_account.\
canary_runner[each.value.job_id].email}"
          condition {
            title      = "team-private-asset-${each.key}"
            expression = "resource.name.startsWith(\\"projects/_/buckets/\
${each.value.bucket}/objects/\\")"
          }
        }
        """,
        """
        resource "google_storage_bucket_iam_member" "team_private_asset_read" {
          for_each = var.team_private_asset_grants
          bucket   = each.value.bucket
          role     = google_project_iam_custom_role.\
team_private_asset_reader[0].id
          member   = "serviceAccount:${google_service_account.\
canary_runner[each.value.job_id].email}"
          condition {
            title      = "team-private-asset-${each.key}"
            expression = "resource.name.startsWith(\\"projects/_/buckets/\
${each.value.bucket}/objects/${each.value.object_prefix}\\")"
          }
        }
        """,
    ]
    for snippet in disallowed_bucket:
        [res] = _parse_resources(snippet)
        assert not _is_allowed_bucket_iam_resource(res), snippet

    allowed_bucket = [
        """
        resource "google_storage_bucket_iam_member" "runner_batch_read" {
          bucket /* c */ = google_storage_bucket.batch.name
          role           = "roles/storage.objectViewer"
          member /* c */ = "serviceAccount:${google_service_account.runner.email}" # ok
        }
        """,
        """
        resource "google_storage_bucket_iam_member" "canary_cas_read" {
          for_each = google_service_account.canary_runner
          bucket /* line1
          line2 */ = data . google_storage_bucket /* c */ . cas . name
          role     = "roles/storage.objectViewer"
          member   = "serviceAccount:${each.value.email}"
        }
        """,
        """
        resource "google_storage_bucket_iam_member" "canary_cas_trees" {
          for_each = google_service_account.canary_runner
          bucket   = data.google_storage_bucket.cas.name
          role     = "roles/storage.objectCreator"
          member   = "serviceAccount:${each.value.email}"
          condition {
            title      = "runner-cas-trees"
            expression = local.cas_trees
          }
        }
        """,
        """
        resource "google_storage_bucket_iam_member" "team_private_asset_read" {
          for_each = var.team_private_asset_grants
          bucket   = each.value.bucket
          role     = google_project_iam_custom_role.\
team_private_asset_reader[0].id
          member   = "serviceAccount:${google_service_account.\
canary_runner[each.value.job_id].email}"
          lifecycle {
            precondition {
              condition = (
                !contains(
                  local.team_private_asset_reserved_buckets, each.value.bucket
                ) &&
                tostring(
                  data.google_storage_bucket.team_private_asset[each.value.bucket].project_number
                ) == data.google_project.this.number &&
                data.google_storage_bucket.team_private_asset[each.value.bucket].uniform_bucket_level_access
              )
              error_message = "reserved bucket"
            }
          }
          condition {
            title       = "team-private-asset-${each.key}"
            description = "job ${each.value.job_id} exact object"
            expression  = endswith(each.value.object_prefix, "/") ? "\
resource.name.startsWith(\\"projects/_/buckets/\
${each.value.bucket}/objects/${each.value.object_prefix}\\")" : "\
resource.name == \\"projects/_/buckets/\
${each.value.bucket}/objects/${each.value.object_prefix}\\""
          }
        }
        """,
    ]
    for snippet in allowed_bucket:
        [res] = _parse_resources(snippet)
        assert _is_allowed_bucket_iam_resource(res), snippet

    disallowed_folder = [
        """
        resource "google_storage_managed_folder_iam_binding" "canary_job_objects" {
          bucket         = google_storage_bucket.batch.name
          managed_folder = "jobs/"
          role           = "roles/storage.objectAdmin"
          members        = ["serviceAccount:${google_service_account.runner.email}"]
        }
        """,
        (
            'resource "google_storage_managed_folder_iam_member" '
            '"canary_job_objects" {\n'
            "  for_each       = google_storage_managed_folder.canary_job\n"
            "  bucket         = each.value.bucket\n"
            '  managed_folder = "jobs/"\n'
            "  role = google_project_iam_custom_role.canary_job_objects[0].id\n"
            '  member         = "serviceAccount:'
            '${google_service_account.canary_runner[each.key].email}"\n'
            "}\n"
        ),
        (
            'resource "google_storage_managed_folder_iam_member" '
            '"canary_job_objects" {\n'
            "  for_each       = google_storage_managed_folder.canary_job\n"
            "  bucket         = each.value.bucket\n"
            "  managed_folder = each.value.name\n"
            '  role           = "roles/storage.admin"\n'
            '  member         = "serviceAccount:'
            '${google_service_account.canary_runner[each.key].email}"\n'
            "}\n"
        ),
    ]
    for snippet in disallowed_folder:
        [res] = _parse_resources(snippet)
        assert not _is_allowed_managed_folder_iam_resource(res), snippet
