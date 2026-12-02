"""OKF Schema and Cross-Reference Link Integrity Validator."""

from __future__ import annotations

import os
import re
import subprocess
from collections.abc import Iterable, Sequence
from datetime import date, datetime
from enum import StrEnum
from pathlib import Path

import yaml
from markdown_it import MarkdownIt
from pydantic import ValidationError
from rich.console import Console
from rich.markup import escape
from rich.panel import Panel
from rich.table import Table

from ge_okf.attestations import load_attestations
from ge_okf.external_roots import is_external_reference, normalise_external_roots
from ge_okf.models import (
    InlineLink,
    MarkdownHeading,
    OKFConceptType,
    OKFDocument,
    OKFFrontmatter,
    SourceRecord,
    ValidationErrorItem,
    ValidationReport,
    ValidationSeverity,
)
from ge_okf.parser import (
    ParserError,
    extract_frontmatter_raw,
    parse_markdown_ast,
    parse_okf_index_file,
    parse_okf_log_file,
)


class ValidationProfile(StrEnum):
    """Validation contracts supported by ge-okf."""

    OKF_V02 = "okf-v0.2"
    GE_GRAPH = "ge-graph"


# Rich drops only a few controls, so ESC and the rest are removed before printing;
# tab and newline stay.
_TERMINAL_CONTROLS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def strip_terminal_controls(value: object) -> str:
    """Return a value's text without terminal control characters."""
    return _TERMINAL_CONTROLS.sub("", str(value))


def markup_free(value: object) -> str:
    """Return a value Rich prints as written: controls dropped, markup escaped."""
    return escape(strip_terminal_controls(value))


def find_repo_root(path: str | Path | None = None) -> Path:
    """Find repository root by walking upwards looking for .git or pyproject.toml."""
    if path:
        p = Path(path).resolve()
        if p.is_file():
            p = p.parent
        curr = p
        while curr != curr.parent:
            if (curr / ".git").exists() or (curr / "pyproject.toml").exists():
                return curr
            if curr.name == "okf":
                return curr.parent
            curr = curr.parent
        if p.name == "okf":
            return p.parent
        return p
    return Path.cwd().resolve()


_REPOSITORY_LOCATION_VARS = frozenset(
    {
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_COMMON_DIR",
        "GIT_INDEX_FILE",
        "GIT_OBJECT_DIRECTORY",
    }
)
# A checkout's core.fsmonitor command would otherwise run during git calls.
_GIT_SAFE_CONFIG = ("-c", "core.fsmonitor=false")
# A reference that starts with a scheme names something outside the repository;
# a local path whose first segment has a colon needs a ./ prefix (schema, coverage).
_URI_SCHEME = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*:")


def _git_env() -> dict[str, str]:
    """Return the environment without variables that would name another repository."""
    return {
        key: value
        for key, value in os.environ.items()
        if key not in _REPOSITORY_LOCATION_VARS
    }


def _check_ignore(root: Path, paths: Sequence[str]) -> set[str] | None:
    """Ask git which of these paths it ignores; None when git cannot answer for them."""
    payload = "".join(f"{path}\0" for path in paths)
    result = subprocess.run(
        ["git", *_GIT_SAFE_CONFIG, "-C", str(root), "check-ignore", "--stdin", "-z"],
        input=payload,
        capture_output=True,
        # Git's paths are bytes: UTF-8 keeps a non-UTF-8 locale from failing on them.
        encoding="utf-8",
        errors="surrogateescape",
        check=False,
        env=_git_env(),
    )
    if result.returncode not in (0, 1):
        return None
    return {path for path in result.stdout.split("\0") if path}


def _in_git_checkout(root: Path) -> bool:
    """Return whether git can use the repository at root at all."""
    result = subprocess.run(
        [
            "git",
            *_GIT_SAFE_CONFIG,
            "-C",
            str(root),
            "rev-parse",
            "--is-inside-work-tree",
        ],
        capture_output=True,
        text=True,
        check=False,
        env=_git_env(),
    )
    return result.returncode == 0


def _git_ignored_paths(root: Path, paths: Iterable[str]) -> set[str]:
    """Repo-relative paths git ignores; a batch git refuses is judged path by path."""
    candidates = sorted(set(paths))
    if not candidates:
        return set()
    try:
        batch = _check_ignore(root, candidates)
        if batch is not None:
            return batch
        # Outside a checkout git refuses every path alike; one probe says so.
        if not _in_git_checkout(root):
            return set()
        # One path git cannot judge (beyond a symlink) fails the whole batch.
        return _judge_by_halves(root, candidates)
    except OSError:
        return set()


def _judge_by_halves(root: Path, candidates: list[str]) -> set[str]:
    """Ignored paths among candidates, halving any batch git refuses."""
    batch = _check_ignore(root, candidates)
    if batch is not None or len(candidates) == 1:
        return batch or set()
    middle = len(candidates) // 2
    return _judge_by_halves(root, candidates[:middle]) | _judge_by_halves(
        root, candidates[middle:]
    )


class OKFValidator:
    """Validator for OKF v0.2 schemas, cross-references, and graph integrity."""

    def __init__(
        self,
        repo_root: str | Path | None = None,
        strict: bool = False,
        check_sources: bool = True,
        check_anchors: bool = True,
        profile: ValidationProfile | str = ValidationProfile.GE_GRAPH,
        external_roots: Sequence[str | Path] | None = None,
    ) -> None:
        self.repo_root = Path(repo_root).resolve() if repo_root else None
        self.strict = strict
        self.check_sources = check_sources
        self.check_anchors = check_anchors
        self.external_roots = normalise_external_roots(external_roots)
        self.profile = ValidationProfile(profile)
        self.documents: dict[str, OKFDocument] = {}
        self.doc_headings: dict[str, set[str]] = {}

    @staticmethod
    def _is_offset_datetime(value: datetime | date | None) -> bool:
        return (
            isinstance(value, datetime)
            and value.tzinfo is not None
            and value.utcoffset() is not None
        )

    def _profile_frontmatter_items(
        self,
        frontmatter: OKFFrontmatter,
        rel_path: str,
    ) -> list[ValidationErrorItem]:
        items: list[ValidationErrorItem] = []

        def finding(
            rule_id: str,
            message: str,
            severity: ValidationSeverity = ValidationSeverity.ERROR,
        ) -> None:
            items.append(
                ValidationErrorItem(
                    rule_id=rule_id,
                    message=message,
                    file_path=rel_path,
                    line=2,
                    severity=severity,
                )
            )

        if self.profile == ValidationProfile.GE_GRAPH:
            if not frontmatter.title:
                finding("VAL-S03", "Field 'title' is required by the ge-graph profile")
            if not frontmatter.description:
                finding(
                    "VAL-S04",
                    "Field 'description' is required by the ge-graph profile",
                )
            known_types = {item.value for item in OKFConceptType}
            if frontmatter.type.lower() not in known_types:
                finding(
                    "VAL-S02",
                    f"Unknown ge-graph concept type: '{frontmatter.type}'",
                )
            legacy_statuses = {
                "draft",
                "stable",
                "deprecated",
                "superseded",
                "archived",
            }
            if frontmatter.status not in legacy_statuses:
                finding("VAL-S07", f"Invalid status: '{frontmatter.status}'")
            if frontmatter.covers is not None and (
                not isinstance(frontmatter.covers, (list, tuple))
                or any(
                    not isinstance(item, str) or not item.strip()
                    for item in frontmatter.covers
                )
            ):
                finding(
                    "VAL-S08",
                    "Field 'covers' must be a list of non-empty strings",
                )
            return items

        warning = ValidationSeverity.WARNING
        if frontmatter.status not in {"draft", "stable", "deprecated"}:
            finding(
                "VAL-S07",
                "OKF v0.2 status must be draft, stable, or deprecated",
                warning,
            )
        for source in frontmatter.sources:
            if not isinstance(source, SourceRecord):
                finding(
                    "VAL-S08",
                    "OKF v0.2 sources entries must be mappings with resource",
                    warning,
                )
        timestamp_values: list[tuple[str, datetime | date | None]] = [
            ("stale_after", frontmatter.stale_after),
        ]
        if frontmatter.generated:
            timestamp_values.append(("generated.at", frontmatter.generated.at))
        for verification in frontmatter.verified or []:
            timestamp_values.append(("verified.at", verification.at))
            if verification.at is None:
                finding(
                    "VAL-S06",
                    "OKF v0.2 verified events require 'at'",
                    warning,
                )
        if frontmatter.usage_window:
            timestamp_values.extend(
                [
                    ("usage_window.from", frontmatter.usage_window.from_),
                    ("usage_window.to", frontmatter.usage_window.to),
                ]
            )
        for source in frontmatter.sources:
            if not isinstance(source, SourceRecord):
                continue
            timestamp_values.append(("sources[].last_modified", source.last_modified))
            if source.usage_window:
                timestamp_values.extend(
                    [
                        ("sources[].usage_window.from", source.usage_window.from_),
                        ("sources[].usage_window.to", source.usage_window.to),
                    ]
                )
        for field_name, value in timestamp_values:
            if value is not None and not self._is_offset_datetime(value):
                finding(
                    "VAL-S06",
                    f"Field '{field_name}' must be an ISO 8601 datetime with offset",
                    warning,
                )
        if frontmatter.type.casefold() == "attested computation" and not (
            frontmatter.runtime and frontmatter.runtime.strip()
        ):
            finding(
                "VAL-A01",
                "Attested Computation concepts require a non-empty runtime",
                warning,
            )
        return items

    @staticmethod
    def _schema_rule_for_field(field: str) -> str:
        return {
            "type": "VAL-S02",
            "title": "VAL-S03",
            "description": "VAL-S04",
            "timestamp": "VAL-S05",
            "stale_after": "VAL-S06",
            "generated": "VAL-S06",
            "verified": "VAL-S06",
            "usage_window": "VAL-S06",
            "status": "VAL-S07",
            "tags": "VAL-S08",
            "sources": "VAL-S08",
            "related": "VAL-S08",
            "depends_on": "VAL-S08",
            "implements": "VAL-S08",
            "supersedes": "VAL-S08",
            "superseded_by": "VAL-S08",
            "links": "VAL-S08",
            "runtime": "VAL-A01",
            "parameters": "VAL-A01",
            "computation": "VAL-A01",
            "executor": "VAL-A01",
            "attester": "VAL-A01",
        }.get(field, "VAL-S01")

    @staticmethod
    def _index_has_list_link(body: str) -> bool:
        """Return whether an index body has a relative link inside a list item."""
        list_item_depth = 0
        for token in MarkdownIt().parse(body):
            if token.type == "list_item_open":
                list_item_depth += 1
                continue
            if token.type == "list_item_close":
                list_item_depth = max(0, list_item_depth - 1)
                continue
            if token.type != "inline" or not list_item_depth or not token.children:
                continue
            for child in token.children:
                if child.type != "link_open" or not child.attrs:
                    continue
                href = str(child.attrs.get("href", "")).strip()
                target = href.split("#", 1)[0].strip()
                has_uri_scheme = bool(_URI_SCHEME.match(href))
                target_path = Path(target.rstrip("/"))
                targets_concept = target_path.suffix.casefold() == ".md"
                targets_directory = target.endswith("/") or not target_path.suffix
                if (
                    target
                    and not has_uri_scheme
                    and not href.startswith("//")
                    and (targets_concept or targets_directory)
                ):
                    return True
        return False

    @staticmethod
    def _log_sections(body: str) -> list[tuple[str, int, bool]]:
        """Return level-two log headings and whether each contains a list item."""
        sections: list[list[str | int | bool]] = []
        active_section: list[str | int | bool] | None = None
        tokens = MarkdownIt().parse(body)
        for index, token in enumerate(tokens):
            if token.type == "heading_open" and token.tag in {"h1", "h2"}:
                active_section = None
            if token.type == "heading_open" and token.tag == "h2":
                heading_text = ""
                if index + 1 < len(tokens) and tokens[index + 1].type == "inline":
                    heading_text = tokens[index + 1].content.strip()
                line = token.map[0] + 1 if token.map else 1
                active_section = [heading_text, line, False]
                sections.append(active_section)
            elif token.type == "list_item_open" and active_section is not None:
                active_section[2] = True
        return [
            (str(text), int(line), bool(has_list)) for text, line, has_list in sections
        ]

    @staticmethod
    def _computation_fence_count(body: str) -> int:
        """Count fences inside level-one Computation sections."""
        in_computation = False
        fence_count = 0
        tokens = MarkdownIt().parse(body)
        for index, token in enumerate(tokens):
            if token.type == "heading_open" and token.tag == "h1":
                heading_text = ""
                if index + 1 < len(tokens) and tokens[index + 1].type == "inline":
                    heading_text = tokens[index + 1].content.strip()
                in_computation = heading_text.casefold() == "computation"
            elif in_computation and token.type == "fence":
                fence_count += 1
        return fence_count

    def _ensure_repo_root(self, target_path: Path) -> Path:
        if self.repo_root is None:
            self.repo_root = find_repo_root(target_path)
        return self.repo_root

    def _bookkeeping_path(self, path: Path, bundle_root: Path | None = None) -> str:
        """Return a canonical bundle path or legacy GE repository path."""
        repo_root = self._ensure_repo_root(path)
        root = (
            bundle_root
            if self.profile == ValidationProfile.OKF_V02 and bundle_root
            else repo_root
        )
        try:
            return path.relative_to(root).as_posix()
        except ValueError:
            return path.as_posix()

    def validate_file_schema(
        self,
        file_path: str | Path,
        bundle_root: Path | None = None,
    ) -> tuple[OKFDocument | None, list[ValidationErrorItem]]:
        """Validate single file against VAL-S01 through VAL-S09 rules."""
        path_obj = Path(file_path).resolve()
        rel_path = self._bookkeeping_path(path_obj, bundle_root=bundle_root)

        errors: list[ValidationErrorItem] = []

        if not path_obj.is_file():
            errors.append(
                ValidationErrorItem(
                    rule_id="VAL-S01",
                    message=f"File does not exist: {file_path}",
                    file_path=rel_path,
                    severity=ValidationSeverity.ERROR,
                )
            )
            return None, errors

        try:
            content = path_obj.read_text(encoding="utf-8")
        except UnicodeDecodeError as e:
            errors.append(
                ValidationErrorItem(
                    rule_id="VAL-S01",
                    message=f"File is not valid UTF-8: {e}",
                    file_path=rel_path,
                    severity=ValidationSeverity.ERROR,
                )
            )
            return None, errors

        # VAL-S01: Frontmatter extraction
        try:
            raw_fm, body, fm_lines = extract_frontmatter_raw(content)
        except ParserError as e:
            errors.append(
                ValidationErrorItem(
                    rule_id="VAL-S01",
                    message=e.message,
                    file_path=rel_path,
                    line=e.line or 1,
                    severity=ValidationSeverity.ERROR,
                )
            )
            return None, errors

        # VAL-S01: YAML Syntax
        try:
            fm_data = yaml.load(raw_fm, Loader=yaml.SafeLoader) or {}
        except (yaml.YAMLError, ValueError) as e:
            line = getattr(e, "problem_mark", None)
            line_no = line.line + 2 if line else 1
            msg = getattr(e, "problem", str(e))
            errors.append(
                ValidationErrorItem(
                    rule_id="VAL-S01",
                    message=f"YAML syntax/parsing error: {msg}",
                    file_path=rel_path,
                    line=line_no,
                    severity=ValidationSeverity.ERROR,
                )
            )
            return None, errors

        if not isinstance(fm_data, dict):
            errors.append(
                ValidationErrorItem(
                    rule_id="VAL-S01",
                    message="Frontmatter must be a YAML dictionary/mapping",
                    file_path=rel_path,
                    line=1,
                    severity=ValidationSeverity.ERROR,
                )
            )
            return None, errors

        canonical = self.profile == ValidationProfile.OKF_V02
        if canonical:
            type_value = fm_data.get("type")
            if not isinstance(type_value, str) or not type_value.strip():
                errors.append(
                    ValidationErrorItem(
                        rule_id="VAL-S02",
                        message="Field 'type' must be a non-empty string",
                        file_path=rel_path,
                        line=2,
                        severity=ValidationSeverity.ERROR,
                    )
                )
                return None, errors

        try:
            frontmatter = OKFFrontmatter(**fm_data)
        except ValidationError as exc:
            reported_fields: set[str] = set()
            invalid_optional_fields: set[str] = set()
            for issue in exc.errors(include_url=False):
                field = str(issue["loc"][0]) if issue["loc"] else "frontmatter"
                reported_fields.add(field)
                if canonical and field != "type":
                    invalid_optional_fields.add(field)
                errors.append(
                    ValidationErrorItem(
                        rule_id=self._schema_rule_for_field(field),
                        message=f"Field '{field}': {issue['msg']}",
                        file_path=rel_path,
                        line=2,
                        severity=(
                            ValidationSeverity.WARNING
                            if canonical and field != "type"
                            else ValidationSeverity.ERROR
                        ),
                    )
                )
            if canonical and invalid_optional_fields:
                permissive_data = {
                    key: value
                    for key, value in fm_data.items()
                    if key not in invalid_optional_fields
                }
                frontmatter = OKFFrontmatter(**permissive_data)
            else:
                for field, rule_id in (
                    ("title", "VAL-S03"),
                    ("description", "VAL-S04"),
                ):
                    if field not in fm_data and field not in reported_fields:
                        errors.append(
                            ValidationErrorItem(
                                rule_id=rule_id,
                                message=(
                                    f"Field '{field}' is required by the "
                                    "ge-graph profile"
                                ),
                                file_path=rel_path,
                                line=2,
                                severity=ValidationSeverity.ERROR,
                            )
                        )
                return None, errors

        errors.extend(self._profile_frontmatter_items(frontmatter, rel_path))

        headings, inline_links = parse_markdown_ast(
            body, frontmatter_line_count=fm_lines
        )

        if (
            self.profile == ValidationProfile.OKF_V02
            and frontmatter.type.casefold() == "attested computation"
        ):
            fence_count = self._computation_fence_count(body)
            has_path_computation = bool(frontmatter.computation)
            valid_computation = (has_path_computation and fence_count == 0) or (
                not has_path_computation and fence_count == 1
            )
            if not valid_computation:
                errors.append(
                    ValidationErrorItem(
                        rule_id="VAL-A02",
                        message=(
                            "Attested Computation must use exactly one computation "
                            "path or fenced # Computation block"
                        ),
                        file_path=rel_path,
                        line=2,
                        severity=(
                            ValidationSeverity.WARNING
                            if self.profile == ValidationProfile.OKF_V02
                            else ValidationSeverity.ERROR
                        ),
                    )
                )

        # VAL-S09: H1 Heading Alignment is a GE graph quality rule.
        h1_headings = [h for h in headings if h.level == 1]
        if (
            self.profile == ValidationProfile.GE_GRAPH
            and frontmatter.title
            and h1_headings
        ):
            first_h1 = h1_headings[0].text.strip()
            if first_h1.lower() != frontmatter.title.strip().lower():
                errors.append(
                    ValidationErrorItem(
                        rule_id="VAL-S09",
                        message=(
                            f"H1 heading '{first_h1}' does not match "
                            f"frontmatter title '{frontmatter.title}'"
                        ),
                        file_path=rel_path,
                        line=h1_headings[0].line,
                        severity=ValidationSeverity.WARNING,
                    )
                )

        doc = OKFDocument(
            path=path_obj,
            relative_path=rel_path,
            frontmatter=frontmatter,
            body=body,
            raw_frontmatter=raw_fm,
            headings=headings,
            inline_links=inline_links,
            line_count=len(content.splitlines()),
            frontmatter_line_count=fm_lines,
        )

        return doc, errors

    def validate_reserved_file(
        self,
        file_path: str | Path,
        bundle_root: str | Path,
    ) -> list[ValidationErrorItem]:
        """Validate the reserved index.md and log.md structures."""
        return self._reserved_findings(file_path, bundle_root)[0]

    def _reserved_findings(
        self,
        file_path: str | Path,
        bundle_root: str | Path,
    ) -> tuple[list[ValidationErrorItem], list[InlineLink]]:
        """Validate a reserved file and return its findings with its inline links."""
        path_obj = Path(file_path).resolve()
        root = Path(bundle_root).resolve()
        rel_path = self._bookkeeping_path(path_obj, bundle_root=root)
        items: list[ValidationErrorItem] = []
        links: list[InlineLink] = []

        def error(rule_id: str, message: str, line: int = 1) -> None:
            items.append(
                ValidationErrorItem(
                    rule_id=rule_id,
                    message=message,
                    file_path=rel_path,
                    line=line,
                    severity=ValidationSeverity.ERROR,
                )
            )

        try:
            content = path_obj.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            error("VAL-S01", f"Cannot read reserved file: {exc}")
            return items, links

        normalized_content = content.removeprefix("\ufeff")
        has_frontmatter = normalized_content.startswith(("---\n", "---\r\n"))
        if path_obj.name.lower() == "index.md":
            try:
                parsed_index = parse_okf_index_file(path_obj, bundle_root=root)
            except (ParserError, OSError) as exc:
                error("VAL-I01", str(exc))
                return items, links
            links = parsed_index.inline_links
            if not any(heading.text.strip() for heading in parsed_index.headings):
                error("VAL-I01", "index.md must contain at least one section")
            if not self._index_has_list_link(parsed_index.body):
                error(
                    "VAL-I01",
                    "index.md must contain a Markdown list entry linking to a "
                    "concept or subdirectory",
                )
            if has_frontmatter:
                try:
                    raw_fm, _, _ = extract_frontmatter_raw(normalized_content)
                    fm_data = yaml.load(raw_fm, Loader=yaml.SafeLoader) or {}
                except (ParserError, yaml.YAMLError, ValueError) as exc:
                    error("VAL-I01", f"Invalid index frontmatter: {exc}")
                    return items, links
                if path_obj.parent != root:
                    error(
                        "VAL-I01", "Only the bundle-root index.md may have frontmatter"
                    )
                elif not isinstance(fm_data, dict) or set(fm_data) != {"okf_version"}:
                    error(
                        "VAL-I01",
                        "Root index.md frontmatter may contain only okf_version",
                    )
            items.extend(
                self._reserved_link_items(
                    path_obj,
                    parsed_index.headings,
                    parsed_index.inline_links,
                    root,
                    rel_path,
                )
            )
            return items, links

        if has_frontmatter:
            error("VAL-L01", "Reserved log.md must not contain frontmatter")
            return items, links
        try:
            parsed_log = parse_okf_log_file(path_obj)
        except (ParserError, OSError) as exc:
            error("VAL-L01", str(exc))
            return items, links
        links = parsed_log.inline_links
        log_sections = self._log_sections(parsed_log.body)
        if not log_sections:
            error("VAL-L01", "log.md must contain at least one YYYY-MM-DD section")
        for heading_text, heading_line, has_list_entry in log_sections:
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", heading_text):
                error(
                    "VAL-L01",
                    "Log entry headings must use YYYY-MM-DD",
                    heading_line,
                )
                continue
            try:
                date.fromisoformat(heading_text)
            except ValueError:
                error("VAL-L01", "Log entry heading is not a valid date", heading_line)
            if not has_list_entry:
                error(
                    "VAL-L01",
                    "Each log date section must contain at least one Markdown "
                    "list entry",
                    heading_line,
                )
        if parsed_log.entry_dates != sorted(parsed_log.entry_dates, reverse=True):
            error("VAL-L01", "Log entry headings must be newest first")
        items.extend(
            self._reserved_link_items(
                path_obj,
                parsed_log.headings,
                parsed_log.inline_links,
                root,
                rel_path,
            )
        )
        return items, links

    def _resolve_reference_path(
        self,
        source_path: Path,
        target_ref: str,
        bundle_root: Path | None = None,
    ) -> Path | None:
        """Resolve a reference using canonical or GE profile semantics."""
        clean_ref = target_ref.split("#")[0].strip()
        if not clean_ref:
            return None

        root = self._ensure_repo_root(source_path)
        container = (
            bundle_root
            if self.profile == ValidationProfile.OKF_V02 and bundle_root
            else root
        )
        for candidate in self._reference_candidates(
            source_path, clean_ref, root, bundle_root
        ):
            if candidate.exists() and candidate.is_relative_to(container):
                return candidate
        return None

    def _reference_candidates(
        self,
        source_path: Path,
        clean_ref: str,
        root: Path,
        bundle_root: Path | None = None,
    ) -> list[Path]:
        """Return the candidate paths a reference may name, in resolver order."""
        if self.profile == ValidationProfile.OKF_V02 and bundle_root:
            base = bundle_root if clean_ref.startswith("/") else source_path.parent
            return [Path(os.path.normpath(base / clean_ref.lstrip("/")))]
        # Canonical OKF uses bundle-absolute leading slashes; the GE graph profile
        # retains its established repository-root interpretation.
        if clean_ref.startswith("/"):
            return [Path(os.path.normpath(root / clean_ref.lstrip("/")))]
        # The repository root is tried before the source document's directory.
        return [
            Path(os.path.normpath(root / clean_ref)),
            Path(os.path.normpath(source_path.parent / clean_ref)),
        ]

    def _resolve_target_path(
        self,
        source_doc: OKFDocument,
        target_ref: str,
        bundle_root: Path | None = None,
    ) -> Path | None:
        """Resolve a concept reference."""
        return self._resolve_reference_path(
            source_doc.path,
            target_ref,
            bundle_root=bundle_root,
        )

    def _is_external_reference(
        self,
        source_path: Path,
        target_ref: str,
        bundle_root: Path | None = None,
    ) -> bool:
        """Return whether a missing reference belongs to an excluded companion root."""
        repo_root = self._ensure_repo_root(source_path)
        canonical_root = (
            bundle_root if self.profile == ValidationProfile.OKF_V02 else None
        )
        return is_external_reference(
            repo_root,
            source_path,
            target_ref,
            self.external_roots,
            bundle_root=canonical_root,
        )

    @staticmethod
    def _heading_slugs(path: Path) -> set[str]:
        """Read Markdown heading slugs from a target file."""
        content = path.read_text(encoding="utf-8")
        try:
            _, body, fm_lines = extract_frontmatter_raw(content)
        except ParserError:
            body = content.removeprefix("\ufeff")
            fm_lines = 0
        headings, _ = parse_markdown_ast(body, fm_lines)
        return {heading.slug for heading in headings}

    def _reserved_link_items(
        self,
        path: Path,
        headings: list[MarkdownHeading],
        links: list[InlineLink],
        bundle_root: Path,
        rel_path: str,
    ) -> list[ValidationErrorItem]:
        """Validate canonical links emitted by a reserved file."""
        items: list[ValidationErrorItem] = []
        own_slugs = {heading.slug for heading in headings}

        def warning(rule_id: str, message: str, line: int) -> None:
            items.append(
                ValidationErrorItem(
                    rule_id=rule_id,
                    message=message,
                    file_path=rel_path,
                    line=line,
                    severity=ValidationSeverity.WARNING,
                )
            )

        for link in links:
            if link.is_external:
                continue
            if not link.target_path:
                if link.target_anchor and link.target_anchor not in own_slugs:
                    warning(
                        "LNK-003",
                        f"Anchor '#{link.target_anchor}' not found in reserved file",
                        link.line,
                    )
                continue
            resolved = self._resolve_reference_path(
                path,
                link.target_path,
                bundle_root=bundle_root,
            )
            if not resolved:
                warning(
                    "LNK-002",
                    f"Reserved-file link target does not exist: '{link.target_path}'",
                    link.line,
                )
                continue
            if link.target_anchor:
                try:
                    target_slugs = (
                        self._heading_slugs(resolved) if resolved.is_file() else set()
                    )
                except (OSError, UnicodeDecodeError):
                    target_slugs = set()
                if link.target_anchor not in target_slugs:
                    warning(
                        "LNK-003",
                        f"Anchor '#{link.target_anchor}' not found in target",
                        link.line,
                    )
        return items

    def _frontmatter_pointer_fields(
        self, doc: OKFDocument
    ) -> list[tuple[str, list[str]]]:
        """List each frontmatter field that names link targets, with those targets."""
        fm = doc.frontmatter
        rel_fields = [
            ("related", fm.related),
            ("depends_on", fm.depends_on),
            ("implements", fm.implements),
            ("supersedes", fm.supersedes),
        ]
        if self.check_sources:
            rel_fields.append(
                (
                    "sources",
                    [
                        source.resource if isinstance(source, SourceRecord) else source
                        for source in fm.sources
                    ],
                )
            )
        if fm.superseded_by:
            rel_fields.append(("superseded_by", [fm.superseded_by]))
        if (
            self.profile == ValidationProfile.OKF_V02
            and fm.type.casefold() == "attested computation"
        ):
            attested_assets = [
                ("Attested Computation computation", fm.computation),
                (
                    "Attested Computation executor.resource",
                    fm.executor.resource if fm.executor else None,
                ),
                (
                    "Attested Computation attester.resource",
                    fm.attester.resource if fm.attester else None,
                ),
            ]
            rel_fields.extend(
                (field_name, [target])
                for field_name, target in attested_assets
                if target
            )
        return rel_fields

    @staticmethod
    def _path_exists(path: Path) -> bool:
        """Return whether a path exists, treating OS path errors as absent."""
        try:
            return path.exists()
        except (OSError, ValueError):
            return False

    def _judged_candidate(
        self,
        source: Path,
        target: str,
        root: Path,
        bundle_root: Path | None = None,
        *,
        resource: bool = False,
    ) -> Path | None:
        """Return the in-repository path the resolver reads for a pointer or link."""
        clean = target.strip() if resource else target.split("#", 1)[0].strip()
        if not clean or clean.startswith("mailto:") or _URI_SCHEME.match(clean):
            return None
        if resource:
            # Freshness joins a top-level resource onto the root as given, without
            # collapsing `..` before symlink resolution (freshness.py).
            candidate = root / clean
            return candidate if candidate.is_relative_to(root) else None
        candidates = self._reference_candidates(source, clean, root, bundle_root)
        paths = [Path(os.path.normpath(candidate)) for candidate in candidates]
        # Review note (ePMr, invalid): a link escaping the bundle into an ignored file
        # still gets LNK-007, since other checkouts cannot resolve that file. okf-v0.2
        # also reports LNK-002 on that target (okf-frontmatter-v02.md LNK-007), and the
        # reserved index/log and attested asset tests pin this behavior.

        # The resolver reads only candidates inside the repository: the first that
        # exists, else the first spelling, which is what a missing link is judged at.
        inside = [path for path in paths if path.is_relative_to(root)]
        if not inside:
            return None
        return next((path for path in inside if self._path_exists(path)), inside[0])

    def _gitignore_spelling(
        self,
        source: Path,
        target: str,
        root: Path,
        bundle_root: Path | None = None,
        *,
        resource: bool = False,
    ) -> str | None:
        """Return the repo-relative path a pointer or link resolves to."""
        chosen = self._judged_candidate(
            source, target, root, bundle_root, resource=resource
        )
        if chosen is None:
            return None
        # Git refuses a path through a symlink, so judge the place it really names.
        # A loop, a symlink out of the repository or a NUL byte is one git cannot judge.
        try:
            real_root = root.resolve()
            real = chosen.resolve()
        except (OSError, RuntimeError, ValueError):
            return None
        if not real.is_relative_to(real_root):
            return None
        return real.relative_to(real_root).as_posix()

    # Review note (ej32, invalid): the walk stays beside _gitignore_spellings,
    # which it feeds. Module size is a refactor, not a defect: validator.py was
    # 1,763 lines at 59b2bf5e3f, before this PR.
    def _literal_symlink_spellings(
        self,
        source: Path,
        target: str,
        root: Path,
        bundle_root: Path | None = None,
        *,
        resource: bool = False,
    ) -> list[str]:
        """Return each in-repository symlink hop the pointer's path runs through."""
        chosen = self._judged_candidate(
            source, target, root, bundle_root, resource=resource
        )
        if chosen is None:
            return []
        real_root = Path(os.path.realpath(root))
        hops: list[str] = []
        here = real_root
        # Walk as the OS does: a `..` steps up from where the path really is, so it
        # runs only after the links before it are followed, inside or outside the repo.

        # One entry per link, keyed by its real parent and name: None while it is open,
        # so a repeat is a loop. Once closed, it holds the place the walk stood after.
        expanded: dict[Path, Path | None] = {}
        # A pending item is a name, or a link whose expansion ends when it is reached.
        todo: list[str | Path] = list(reversed(chosen.relative_to(root).parts))
        while todo:
            item = todo.pop()
            if isinstance(item, Path):
                expanded[item] = here
                continue
            if item == "..":
                here = here.parent
                continue
            ahead = here / item
            try:
                is_link = ahead.is_symlink()
            except (OSError, ValueError):
                break
            if not is_link:
                here = ahead
                continue
            if ahead in expanded:
                # A finished link reuses its end; an open one is a loop.
                end = expanded[ahead]
                if end is None:
                    break
                here = end
                continue
            inside = ahead.is_relative_to(real_root)
            spelling = ahead.relative_to(real_root).as_posix() if inside else str(ahead)
            if inside and spelling not in hops:
                hops.append(spelling)
            try:
                pointed = Path(os.readlink(ahead))
            except OSError:
                break
            parts = pointed.parts[1:] if pointed.is_absolute() else pointed.parts
            if pointed.is_absolute():
                here = Path(pointed.anchor)
            expanded[ahead] = None
            todo.append(ahead)
            todo.extend(reversed(parts))
        return hops

    def _gitignore_spellings(
        self,
        source: Path,
        target: str,
        root: Path,
        bundle_root: Path | None = None,
        *,
        resource: bool = False,
    ) -> list[str]:
        """Return every repo-relative path git must judge for a pointer or link."""
        spellings = [
            *self._literal_symlink_spellings(
                source, target, root, bundle_root, resource=resource
            ),
            self._gitignore_spelling(
                source, target, root, bundle_root, resource=resource
            ),
        ]
        return [spelling for spelling in spellings if spelling is not None]

    def _points_into_gitignored(
        self,
        source: Path,
        target: str,
        root: Path,
        bundle_root: Path | None,
        ignored: set[str],
        *,
        resource: bool = False,
    ) -> bool:
        """Return whether a pointer or link names a path git ignores."""
        spellings = self._gitignore_spellings(
            source, target, root, bundle_root, resource=resource
        )
        return any(spelling in ignored for spelling in spellings)

    def _lnk007_error(
        self, rel_path: str, message: str, line: int | None = None
    ) -> ValidationErrorItem:
        """Build one LNK-007 error for a pointer or link into a git-ignored path."""
        return ValidationErrorItem(
            rule_id="LNK-007",
            message=message,
            file_path=rel_path,
            line=line,
            severity=ValidationSeverity.ERROR,
        )

    def _reserved_entry(
        self, path: Path, bundle_root: Path, links: list[InlineLink]
    ) -> tuple[str, Path, list[InlineLink]]:
        """Return a reserved file's bundle path, its path and its parsed links."""
        # Invalid review note: both callers pass the same bundle root to this entry
        # and to link integrity (a file's directory, or the directory itself).
        resolved = path.resolve()
        root = bundle_root.resolve()
        return self._bookkeeping_path(resolved, bundle_root=root), resolved, links

    def _reserved_gitignored_items(
        self,
        reserved: Sequence[tuple[str, Path, list[InlineLink]]],
        root: Path,
        bundle_root: Path | None,
        ignored: set[str],
    ) -> list[ValidationErrorItem]:
        """Return LNK-007 items for reserved index and log links into ignored paths."""
        items: list[ValidationErrorItem] = []
        for rel_path, path, links in reserved:
            for link in links:
                if link.is_external or not link.target_path:
                    continue
                if self._points_into_gitignored(
                    path, link.target_path, root, bundle_root, ignored
                ):
                    items.append(
                        self._lnk007_error(
                            rel_path,
                            f"Inline link target is git-ignored, so other "
                            f"checkouts cannot resolve it: '{link.target_path}'",
                            line=link.line,
                        )
                    )
        return items

    def _gitignored_pointers(
        self,
        documents: dict[str, OKFDocument],
        root: Path,
        bundle_root: Path | None,
        reserved: Sequence[tuple[str, Path, list[InlineLink]]] = (),
    ) -> set[str]:
        """Return the git-ignored repo paths the documents' pointers and links name."""
        candidates: set[str] = set()
        for _, path, links in reserved:
            for link in links:
                if link.is_external or not link.target_path:
                    continue
                candidates.update(
                    self._gitignore_spellings(path, link.target_path, root, bundle_root)
                )
        for doc in documents.values():
            targets = [
                target
                for _, values in self._frontmatter_pointer_fields(doc)
                for target in values
            ]
            targets.extend(
                link.target_path
                for link in doc.inline_links
                if link.target_path and not link.is_external
            )
            for target in targets:
                candidates.update(
                    self._gitignore_spellings(doc.path, target, root, bundle_root)
                )
            if doc.frontmatter.resource:
                candidates.update(
                    self._gitignore_spellings(
                        doc.path, doc.frontmatter.resource, root, resource=True
                    )
                )
        return _git_ignored_paths(root, candidates)

    def validate_link_integrity(
        self,
        documents: dict[str, OKFDocument],
        legacy_dirs: list[str | Path] | None = None,
        bundle_root: Path | None = None,
        reserved: Sequence[tuple[str, Path, list[InlineLink]]] = (),
    ) -> list[ValidationErrorItem]:
        """Validate LNK-001 through LNK-007 rules across all loaded documents."""
        errors: list[ValidationErrorItem] = []
        root = self.repo_root or Path.cwd().resolve()
        ignored = self._gitignored_pointers(documents, root, bundle_root, reserved)
        errors.extend(
            self._reserved_gitignored_items(reserved, root, bundle_root, ignored)
        )

        doc_headings = {
            rel: {h.slug for h in doc.headings} for rel, doc in documents.items()
        }

        adj_graph: dict[str, set[str]] = {rel: set() for rel in documents}
        dependency_graph: dict[str, set[str]] = {rel: set() for rel in documents}

        for rel_path, doc in documents.items():
            fm = doc.frontmatter

            # LNK-007: A frontmatter resource pointer into a git-ignored path
            if fm.resource and self._points_into_gitignored(
                doc.path, fm.resource, root, bundle_root, ignored, resource=True
            ):
                errors.append(
                    self._lnk007_error(
                        rel_path,
                        f"Target is git-ignored, so other checkouts cannot "
                        f"resolve it: '{fm.resource}' (field: 'resource')",
                    )
                )

            # LNK-001: Frontmatter Target Exists
            rel_fields = self._frontmatter_pointer_fields(doc)

            for field_name, targets in rel_fields:
                for target in targets:
                    if target.startswith(("http://", "https://", "mailto:")):
                        continue
                    if self._points_into_gitignored(
                        doc.path, target, root, bundle_root, ignored
                    ):
                        errors.append(
                            self._lnk007_error(
                                rel_path,
                                f"Target is git-ignored, so other checkouts "
                                f"cannot resolve it: '{target}' "
                                f"(field: '{field_name}')",
                            )
                        )
                    resolved = self._resolve_target_path(
                        doc,
                        target,
                        bundle_root=bundle_root,
                    )
                    if not resolved and not self._is_external_reference(
                        doc.path, target, bundle_root
                    ):
                        errors.append(
                            ValidationErrorItem(
                                rule_id="LNK-001",
                                message=(
                                    f"Referenced target does not exist: "
                                    f"'{target}' (field: '{field_name}')"
                                ),
                                file_path=rel_path,
                                severity=ValidationSeverity.ERROR,
                            )
                        )
                    elif resolved:
                        t_rel = self._bookkeeping_path(
                            resolved,
                            bundle_root=bundle_root,
                        )
                        adj_graph[rel_path].add(t_rel)
                        if field_name in ("depends_on", "supersedes"):
                            dependency_graph[rel_path].add(t_rel)

            # LNK-002 & LNK-003: Inline Markdown Links and Anchors
            for link in doc.inline_links:
                if link.is_external:
                    continue

                if link.target_path:
                    if self._points_into_gitignored(
                        doc.path, link.target_path, root, bundle_root, ignored
                    ):
                        errors.append(
                            self._lnk007_error(
                                rel_path,
                                f"Inline link target is git-ignored, so other "
                                f"checkouts cannot resolve it: '{link.target_path}'",
                                line=link.line,
                            )
                        )
                    resolved = self._resolve_target_path(
                        doc,
                        link.target_path,
                        bundle_root=bundle_root,
                    )
                    if not resolved and not self._is_external_reference(
                        doc.path, link.target_path, bundle_root
                    ):
                        errors.append(
                            ValidationErrorItem(
                                rule_id="LNK-002",
                                message=(
                                    f"Inline link target does not exist: "
                                    f"'{link.target_path}'"
                                ),
                                file_path=rel_path,
                                line=link.line,
                                severity=ValidationSeverity.ERROR,
                            )
                        )
                        continue
                    if not resolved:
                        continue

                    t_rel = self._bookkeeping_path(
                        resolved,
                        bundle_root=bundle_root,
                    )
                    adj_graph[rel_path].add(t_rel)

                    if self.check_anchors and link.target_anchor:
                        target_slugs = doc_headings.get(t_rel, set())
                        if not target_slugs and resolved.is_file():
                            try:
                                target_content = resolved.read_text(encoding="utf-8")
                            except (OSError, UnicodeDecodeError) as exc:
                                errors.append(
                                    ValidationErrorItem(
                                        rule_id="LNK-003",
                                        message=f"Cannot inspect target anchors: {exc}",
                                        file_path=rel_path,
                                        line=link.line,
                                        severity=ValidationSeverity.ERROR,
                                    )
                                )
                                continue
                            try:
                                _, target_body, t_fm_lines = extract_frontmatter_raw(
                                    target_content
                                )
                            except ParserError:
                                target_body = target_content
                                t_fm_lines = 0
                            t_headings, _ = parse_markdown_ast(target_body, t_fm_lines)
                            target_slugs = {h.slug for h in t_headings}
                            doc_headings[t_rel] = target_slugs

                        if target_slugs and link.target_anchor not in target_slugs:
                            errors.append(
                                ValidationErrorItem(
                                    rule_id="LNK-003",
                                    message=(
                                        f"Anchor '#{link.target_anchor}' "
                                        f"not found in target '{t_rel}'"
                                    ),
                                    file_path=rel_path,
                                    line=link.line,
                                    severity=ValidationSeverity.WARNING,
                                )
                            )
                elif self.check_anchors and link.target_anchor:
                    own_slugs = doc_headings.get(rel_path, set())
                    if link.target_anchor not in own_slugs:
                        errors.append(
                            ValidationErrorItem(
                                rule_id="LNK-003",
                                message=(
                                    f"Anchor '#{link.target_anchor}' "
                                    f"not found in current document"
                                ),
                                file_path=rel_path,
                                line=link.line,
                                severity=ValidationSeverity.WARNING,
                            )
                        )

        # LNK-004: Orphan Concept Detection
        in_degrees: dict[str, int] = {rel: 0 for rel in documents}
        out_degrees: dict[str, int] = {
            rel: len(targets) for rel, targets in adj_graph.items()
        }

        for _rel, adjacent_targets in adj_graph.items():
            for t in adjacent_targets:
                if t in in_degrees:
                    in_degrees[t] += 1

        for rel, _doc in documents.items():
            if Path(rel).name.lower() in ("index.md", "readme.md"):
                continue

            if in_degrees.get(rel, 0) == 0 and out_degrees.get(rel, 0) == 0:
                errors.append(
                    ValidationErrorItem(
                        rule_id="LNK-004",
                        message=(
                            f"Orphan concept detected: '{rel}' has zero "
                            f"incoming or outgoing relationships"
                        ),
                        file_path=rel,
                        severity=ValidationSeverity.WARNING,
                    )
                )

        # LNK-005: Cycle Detection
        cycles = self._find_directed_cycles(dependency_graph)
        for cycle in cycles:
            errors.append(
                ValidationErrorItem(
                    rule_id="LNK-005",
                    message=f"Cycle detected in dependency graph: {' -> '.join(cycle)}",
                    file_path=cycle[0],
                    severity=ValidationSeverity.ERROR,
                )
            )

        # LNK-006: Legacy Redirection Integrity Check
        if legacy_dirs:
            for l_dir in legacy_dirs:
                ld_path = (
                    (root / l_dir).resolve()
                    if not Path(l_dir).is_absolute()
                    else Path(l_dir).resolve()
                )
                if not ld_path.is_dir():
                    continue
                for l_file in sorted(ld_path.glob("**/*.md")):
                    try:
                        l_rel = l_file.relative_to(root).as_posix()
                    except ValueError:
                        l_rel = l_file.as_posix()

                    try:
                        l_content = l_file.read_text(encoding="utf-8")
                    except (OSError, UnicodeDecodeError) as exc:
                        errors.append(
                            ValidationErrorItem(
                                rule_id="LNK-006",
                                message=f"Cannot inspect legacy document: {exc}",
                                file_path=l_rel,
                                severity=ValidationSeverity.ERROR,
                            )
                        )
                        continue
                    if not l_content.startswith(("---\n", "---\r\n")):
                        continue
                    try:
                        raw_fm, _, _ = extract_frontmatter_raw(l_content)
                        l_fm = yaml.load(raw_fm, Loader=yaml.SafeLoader) or {}
                        if isinstance(l_fm, dict) and (
                            l_fm.get("deprecated") is True
                            or "canonical_okf_path" in l_fm
                        ):
                            target_okf = l_fm.get("canonical_okf_path")
                            if not target_okf:
                                errors.append(
                                    ValidationErrorItem(
                                        rule_id="LNK-006",
                                        message=(
                                            f"Deprecated legacy file missing "
                                            f"'canonical_okf_path': '{l_rel}'"
                                        ),
                                        file_path=l_rel,
                                        severity=ValidationSeverity.ERROR,
                                    )
                                )
                            else:
                                target_path = (root / target_okf).resolve()
                                if not target_path.exists():
                                    errors.append(
                                        ValidationErrorItem(
                                            rule_id="LNK-006",
                                            message=(
                                                f"Deprecated file '{l_rel}' points "
                                                f"to missing target '{target_okf}'"
                                            ),
                                            file_path=l_rel,
                                            severity=ValidationSeverity.ERROR,
                                        )
                                    )
                    except (ParserError, yaml.YAMLError, ValueError) as exc:
                        errors.append(
                            ValidationErrorItem(
                                rule_id="LNK-006",
                                message=f"Invalid legacy frontmatter: {exc}",
                                file_path=l_rel,
                                severity=ValidationSeverity.ERROR,
                            )
                        )

        return errors

    def _find_directed_cycles(self, graph: dict[str, set[str]]) -> list[list[str]]:
        """Detect directed cycles in adjacency map using DFS."""
        visited: set[str] = set()
        rec_stack: set[str] = set()
        cycles: list[list[str]] = []

        def dfs(node: str, path: list[str]) -> None:
            visited.add(node)
            rec_stack.add(node)
            for neighbor in sorted(graph.get(node, set())):
                if neighbor not in visited:
                    dfs(neighbor, path + [neighbor])
                elif neighbor in rec_stack:
                    idx = path.index(neighbor) if neighbor in path else 0
                    cycles.append(path[idx:] + [neighbor])
            rec_stack.remove(node)

        for node in sorted(graph.keys()):
            if node not in visited:
                dfs(node, [node])

        return cycles

    def validate_attestations(self, bundle_root: Path) -> list[ValidationErrorItem]:
        """Errors for attestation files whose records break the contract."""
        return [
            ValidationErrorItem(
                rule_id="ATT-001",
                message=problem.message,
                file_path=problem.source_file,
            )
            for problem in load_attestations(bundle_root)[1]
        ]

    def validate_knowledge_base(
        self,
        target_path: str | Path = "okf",
        legacy_dirs: list[str | Path] | None = None,
    ) -> ValidationReport:
        """Run full validation across target knowledge base directory or file."""
        target_obj = (
            Path(target_path).resolve()
            if Path(target_path).is_absolute()
            else (
                (self.repo_root / target_path).resolve()
                if self.repo_root
                else Path(target_path).resolve()
            )
        )
        self._ensure_repo_root(target_obj)
        bundle_root = target_obj if target_obj.is_dir() else target_obj.parent

        all_errors: list[ValidationErrorItem] = []
        all_warnings: list[ValidationErrorItem] = []
        checked_files: list[str] = []
        documents: dict[str, OKFDocument] = {}
        reserved: list[tuple[str, Path, list[InlineLink]]] = []

        if target_obj.is_file():
            checked_files.append(str(target_obj))
            if (
                self.profile == ValidationProfile.OKF_V02
                and target_obj.name.lower() in {"index.md", "log.md"}
            ):
                doc = None
                items, links = self._reserved_findings(target_obj, target_obj.parent)
                reserved.append(
                    self._reserved_entry(target_obj, target_obj.parent, links)
                )
            else:
                doc, items = self.validate_file_schema(
                    target_obj,
                    bundle_root=bundle_root,
                )
                if doc:
                    documents[doc.relative_path] = doc
            for it in items:
                if it.severity == ValidationSeverity.ERROR:
                    all_errors.append(it)
                else:
                    all_warnings.append(it)
        elif target_obj.is_dir():
            for md_file in sorted(target_obj.glob("**/*.md")):
                if (
                    self.profile == ValidationProfile.GE_GRAPH
                    and md_file.name.lower()
                    in (
                        "graph_report.md",
                        "freshness_report.md",
                        "validation_report.md",
                    )
                ):
                    continue
                if (
                    self.profile == ValidationProfile.OKF_V02
                    and md_file.name.lower() in {"index.md", "log.md"}
                ):
                    items, links = self._reserved_findings(md_file, target_obj)
                    reserved.append(self._reserved_entry(md_file, target_obj, links))
                    checked_files.append(str(md_file))
                    for it in items:
                        if it.severity == ValidationSeverity.ERROR:
                            all_errors.append(it)
                        else:
                            all_warnings.append(it)
                    continue
                doc, items = self.validate_file_schema(
                    md_file,
                    bundle_root=bundle_root,
                )
                checked_files.append(str(md_file))
                if doc:
                    documents[doc.relative_path] = doc
                for it in items:
                    if it.severity == ValidationSeverity.ERROR:
                        all_errors.append(it)
                    else:
                        all_warnings.append(it)
            if not checked_files:
                all_errors.append(
                    ValidationErrorItem(
                        rule_id="VAL-S01",
                        message="No OKF Markdown documents found",
                        file_path=str(target_obj),
                        severity=ValidationSeverity.ERROR,
                    )
                )
        else:
            all_errors.append(
                ValidationErrorItem(
                    rule_id="VAL-S01",
                    message=f"Target path does not exist: {target_path}",
                    file_path=str(target_path),
                    severity=ValidationSeverity.ERROR,
                )
            )

        if target_obj.is_dir():
            all_errors.extend(self.validate_attestations(target_obj))
        link_items = self.validate_link_integrity(
            documents,
            legacy_dirs=legacy_dirs,
            bundle_root=bundle_root,
            reserved=reserved,
        )
        if self.profile == ValidationProfile.OKF_V02:
            for item in link_items:
                item.severity = ValidationSeverity.WARNING
        for it in link_items:
            if it.severity == ValidationSeverity.ERROR:
                all_errors.append(it)
            else:
                all_warnings.append(it)

        if self.strict and self.profile == ValidationProfile.GE_GRAPH:
            for w in all_warnings:
                w.severity = ValidationSeverity.ERROR
                all_errors.append(w)
            all_warnings.clear()

        return ValidationReport(
            file_count=len(checked_files),
            errors=all_errors,
            warnings=all_warnings,
            checked_files=checked_files,
        )


def validate_file(
    file_path: str | Path,
    repo_root: str | Path | None = None,
    strict: bool = False,
    check_sources: bool = True,
    check_anchors: bool = True,
    profile: ValidationProfile | str = ValidationProfile.GE_GRAPH,
    external_roots: Sequence[str | Path] | None = None,
) -> ValidationReport:
    """Validate a single OKF document."""
    validator = OKFValidator(
        repo_root=repo_root,
        strict=strict,
        check_sources=check_sources,
        check_anchors=check_anchors,
        external_roots=external_roots,
        profile=profile,
    )
    return validator.validate_knowledge_base(target_path=file_path)


def validate_directory(
    directory: str | Path = "okf",
    repo_root: str | Path | None = None,
    strict: bool = False,
    check_sources: bool = True,
    check_anchors: bool = True,
    legacy_dirs: list[str | Path] | None = None,
    profile: ValidationProfile | str = ValidationProfile.GE_GRAPH,
    external_roots: Sequence[str | Path] | None = None,
) -> ValidationReport:
    """Validate an entire OKF directory."""
    validator = OKFValidator(
        repo_root=repo_root,
        strict=strict,
        check_sources=check_sources,
        check_anchors=check_anchors,
        external_roots=external_roots,
        profile=profile,
    )
    return validator.validate_knowledge_base(
        target_path=directory, legacy_dirs=legacy_dirs
    )


class RichValidationFormatter:
    """Renders clean, colored validation output to the terminal using Rich."""

    def __init__(self, console: Console | None = None) -> None:
        self.console = console or Console()

    def format_report(self, report: ValidationReport) -> None:
        """Print full structured validation report with tables and panels."""
        self.console.print("\n[bold]🔍 OKF v0.2 Knowledge Base Validation[/bold]\n")

        if not report.errors and not report.warnings:
            msg = (
                f"[bold green]✔ All {report.file_count} OKF files passed schema "
                f"and link validation with 0 errors/warnings![/bold green]"
            )
            self.console.print(
                Panel(
                    msg,
                    title="[bold green]VALIDATION SUCCEEDED[/bold green]",
                    border_style="green",
                )
            )
            return

        table = Table(
            title="Validation Findings",
            show_header=True,
            header_style="bold cyan",
            show_lines=True,
        )
        table.add_column("File Path", style="dim", no_wrap=True)
        table.add_column("Rule", style="bold", justify="center", width=10)
        table.add_column("Severity", justify="center", width=10)
        table.add_column("Line", justify="right", width=6)
        table.add_column("Message", style="white")

        for err in report.errors:
            table.add_row(
                markup_free(err.file_path),
                err.rule_id,
                "[bold red]ERROR[/bold red]",
                str(err.line) if err.line else "-",
                markup_free(err.message),
            )

        for warn in report.warnings:
            table.add_row(
                markup_free(warn.file_path),
                warn.rule_id,
                "[bold yellow]WARN[/bold yellow]",
                str(warn.line) if warn.line else "-",
                markup_free(warn.message),
            )

        self.console.print(table)
        self.console.print()

        err_color = "bold red" if report.error_count else "bold green"
        warn_color = "bold yellow" if report.warning_count else "bold green"
        status_color = "bold green" if report.valid else "bold red"
        status_word = "PASSED" if report.valid else "FAILED"

        summary_text = (
            f"Files Scanned: [bold]{report.file_count}[/bold] | "
            f"Errors: [{err_color}]{report.error_count}[/{err_color}] | "
            f"Warnings: [{warn_color}]{report.warning_count}[/{warn_color}] | "
            f"Status: [{status_color}]{status_word}[/{status_color}]"
        )
        border_style = "green" if report.valid else "red"
        title = (
            "[bold green]VALIDATION PASSED[/bold green]"
            if report.valid
            else "[bold red]VALIDATION FAILED[/bold red]"
        )

        self.console.print(
            Panel(
                summary_text,
                title=title,
                border_style=border_style,
            )
        )
