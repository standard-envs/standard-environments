"""A grader's per-criterion details, from whichever registered file it wrote (451).

A format is one row: its file, an optional task companion, and a converter.
"""

from __future__ import annotations

import json
import logging
import math
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ge_cli_core.harbor.safe_read import entry_present, open_confined_bytes
from ge_core.task_tree import ManifestPath, TaskPath

logger = logging.getLogger(__name__)

MAX_DETAILS_BYTES = 8 * 1024 * 1024
MAX_COMPANION_BYTES = 2 * 1024 * 1024

MAX_CHECK_NAME_CHARS = 120
#: A score map's rationale is stored on every criterion, so their number is capped.
MAX_SCORE_MAP_ENTRIES = 200

#: A converted detail's field naming why the grader said its own run did not score;
#: the attempt then failed in the verifier phase whatever reward it wrote (1545).
UNSCORED_KEY = "unscored"

Converter = Callable[[object, Mapping[str, Any] | None], dict[str, Any]]


class InvalidVerifierDetails(ValueError):
    """The grader's details file does not have its format's shape."""


@dataclass(frozen=True, slots=True)
class VerifierDetailFormat:
    filename: str
    #: Path inside the task that names what each criterion asked for.
    companion: str | None
    convert: Converter


def _object(document: object) -> Mapping[str, Any]:
    if not isinstance(document, Mapping):
        raise InvalidVerifierDetails("details must be an object")
    return document


def _rewardkit(
    document: object, _companion: Mapping[str, Any] | None
) -> dict[str, Any]:
    return dict(_object(document))


def _text(value: object) -> str | None:
    return value if isinstance(value, str) and value.strip() else None


def _asked(companion: Mapping[str, Any] | None) -> dict[str, str]:
    """verifier_id -> the criterion's wording in the task's grading config."""
    verifiers = companion.get("verifiers") if companion else None
    asked: dict[str, str] = {}
    for verifier in verifiers if isinstance(verifiers, list) else []:
        if not isinstance(verifier, Mapping):
            continue
        values = verifier.get("verifier_values")
        wording = _text(values.get("criteria")) if isinstance(values, Mapping) else None
        verifier_id = verifier.get("verifier_id")
        if isinstance(verifier_id, str) and wording:
            asked[verifier_id] = wording
    return asked


def _grade_details(
    document: object, companion: Mapping[str, Any] | None
) -> dict[str, Any]:
    document = _object(document)
    results = document.get("verifier_results")
    if not isinstance(results, list):
        raise InvalidVerifierDetails("verifier_results must be an array")
    asked = _asked(companion)
    criteria: list[dict[str, Any]] = []
    for index, result in enumerate(results, start=1):
        if not isinstance(result, Mapping):
            raise InvalidVerifierDetails("a verifier result must be an object")
        values = result.get("verifier_result_values")
        values = values if isinstance(values, Mapping) else {}
        verifier_id = result.get("verifier_id")
        criterion: dict[str, Any] = {
            "id": verifier_id,
            "name": f"verifier {index}",
            "value": result.get("score"),
            "weight": 1.0,
            "raw": _text(values.get("judge_grade")),
            "reasoning": _text(values.get("grade_rationale")),
            "description": asked.get(verifier_id)
            if isinstance(verifier_id, str)
            else None,
        }
        if result.get("status") != "ok":
            criterion["error"] = _text(result.get("message")) or "verifier did not run"
        criteria.append(criterion)

    scoring = document.get("scoring_results")
    final = scoring.get("final_score") if isinstance(scoring, Mapping) else None
    if isinstance(final, bool) or not isinstance(final, (int, float)):
        raise InvalidVerifierDetails("scoring_results.final_score must be numeric")
    # Task defaults do not establish which model judged a retained attempt.
    detail: dict[str, Any] = {
        "score": float(final),
        "kind": "llm",
        "judge": {"model": None},
        "criteria": criteria,
    }
    unscored = _grading_run_refusal(document, criteria)
    if unscored:
        detail[UNSCORED_KEY] = unscored
    return {"reward": detail}


def _grading_run_refusal(
    document: Mapping[str, Any], criteria: list[dict[str, Any]]
) -> str | None:
    """Why the runner did not score: its run status is not `completed`, named by the
    checks that crashed, else its scoring error; a `completed` run keeps its score."""
    status = document.get("grading_run_status")
    if status is None or status == "completed":
        return None
    # Review (PR 1846): an agent-triggered crash also lands here; the owner kept this
    # rule, and regrading such a trial instead of rerunning it is tracked in #1870.
    crashed = [criterion["error"] for criterion in criteria if "error" in criterion]
    if crashed:
        return f"{len(crashed)} of {len(criteria)} checks errored: {crashed[0]}"
    scoring = document.get("scoring_results")
    values = (
        scoring.get("scoring_method_result_values")
        if isinstance(scoring, Mapping)
        else None
    )
    error = _text(values.get("error")) if isinstance(values, Mapping) else None
    return error or f"grading run status {status!r}"


@dataclass(frozen=True, slots=True)
class CheckListFields:
    """Which fields of a grader's flat list of checks carry each part (480)."""

    name: str
    #: A bool, or a numeric score in [0, 1].
    passed: str
    excluded: str | None = None
    weight: str | None = None
    detail: str | None = None
    dimension: str = "reward"


def _verdict(value: object) -> float:
    if isinstance(value, bool):
        return 1.0 if value else 0.0
    if isinstance(value, (int, float)) and 0.0 <= value <= 1.0:
        return float(value)
    raise InvalidVerifierDetails("a check's verdict must be a bool or a 0-1 score")


def _summary(detail: object) -> str:
    values = detail.values() if isinstance(detail, Mapping) else [detail]
    return ", ".join(str(value) for value in values if value is not None)


def _check(fields: CheckListFields, index: int, item: object) -> dict[str, Any]:
    if not isinstance(item, Mapping):
        raise InvalidVerifierDetails("a check must be an object")
    name = _text(item.get(fields.name))
    if name is None:
        raise InvalidVerifierDetails(f"a check needs a string {fields.name!r}")
    value = _verdict(item.get(fields.passed))
    excluded = item.get(fields.excluded) if fields.excluded else False
    if excluded is None:
        excluded = False
    if not isinstance(excluded, bool):
        raise InvalidVerifierDetails(f"{fields.excluded!r} must be a bool")
    weight: object = item.get(fields.weight, 1.0) if fields.weight else 1.0
    if isinstance(weight, bool) or not isinstance(weight, (int, float)):
        raise InvalidVerifierDetails(f"{fields.weight!r} must be numeric")
    detail = item.get(fields.detail) if fields.detail else None
    summary = _summary(detail) if detail not in (None, {}, []) else ""
    label = f"{name} {summary}" if summary else name
    verdict = "pass" if value >= 1.0 else "fail" if value <= 0.0 else f"{value:g}"
    return {
        "id": f"{index}:{name}",
        "name": label[:MAX_CHECK_NAME_CHARS],
        "value": value,
        "weight": 0.0 if excluded else float(weight),
        "raw": f"{verdict}, excluded" if excluded else verdict,
        "description": detail,
    }


def _check_list(fields: CheckListFields) -> Converter:
    """A converter for any top-level JSON array of checks named by `fields`."""

    def convert(
        document: object, _companion: Mapping[str, Any] | None
    ) -> dict[str, Any]:
        if not isinstance(document, list):
            raise InvalidVerifierDetails("a check list must be an array")
        criteria = [
            _check(fields, index, item) for index, item in enumerate(document, 1)
        ]
        total = sum(criterion["weight"] for criterion in criteria)
        earned = sum(c["value"] * c["weight"] for c in criteria)
        return {
            fields.dimension: {
                "score": earned / total if total > 0 else 0.0,
                "kind": "programmatic",
                "criteria": criteria,
            }
        }

    return convert


#: A CTRF test status as a verdict; any other status (skipped, pending, other) ran
#: no check, so its test is left out.
CTRF_VERDICTS: Mapping[str, bool] = {"passed": True, "failed": False}


def _ctrf(document: object, _companion: Mapping[str, Any] | None) -> dict[str, Any]:
    """A CTRF test report as one weight-0 criterion per test that ran: the task's own
    reward file is the score, shown here as pytest's rule (every test passed)."""
    tests = _object(_object(document).get("results")).get("tests")
    if not isinstance(tests, list):
        raise InvalidVerifierDetails("a CTRF report needs results.tests")
    criteria: list[dict[str, Any]] = []
    for index, test in enumerate(tests, 1):
        test = _object(test)
        name, status = _text(test.get("name")), test.get("status")
        if name is None or not isinstance(status, str):
            raise InvalidVerifierDetails("a CTRF test needs a string name and status")
        if (verdict := CTRF_VERDICTS.get(status)) is None:
            continue
        criteria.append(
            {
                "id": f"{index}:{name[:MAX_CHECK_NAME_CHARS]}",
                "name": name[:MAX_CHECK_NAME_CHARS],
                "value": 1.0 if verdict else 0.0,
                "weight": 0.0,
                "raw": status,
                "reasoning": _text(test.get("message")),
            }
        )
    passed = bool(criteria) and all(c["value"] == 1.0 for c in criteria)
    # Review finding shown invalid: `reward` binds, since a pytest task's reward.txt is
    # stored as `reward` (trial ec1de365), as every check-list row binds; a malformed
    # report raises like every row's, so a tampered grader file never reads as missing.
    return {
        "reward": {
            "score": 1.0 if passed else 0.0,
            "kind": "programmatic",
            "criteria": criteria,
        }
    }


def _finite(value: object, field: str) -> float:
    """*value* as a finite float; anything else, a number too large included, is
    refused as invalid details, since ingest catches no other error."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise InvalidVerifierDetails(f"{field!r} must be numeric")
    try:
        number = float(value)
    except OverflowError:
        raise InvalidVerifierDetails(f"{field!r} is out of range") from None
    if not math.isfinite(number):
        raise InvalidVerifierDetails(f"{field!r} must be finite")
    return number


@dataclass(frozen=True, slots=True)
class ScoreMapFields:
    """Which fields of a grader's object carry its named scores and its total."""

    #: A mapping of criterion name to a bool or a score in [0, 1].
    scores: str
    #: The grader's own total, kept even where it is not the criteria's mean.
    score: str
    #: One rationale the grader gave for all its scores.
    reasoning: str | None = None
    judge_agent: str | None = None
    judge_model: str | None = None
    dimension: str = "reward"


def _score_map(fields: ScoreMapFields) -> Converter:
    """A converter for any JSON object holding a map of named scores (`fields`)."""

    def named(document: Mapping[str, Any], field: str | None) -> str | None:
        """The document's text at *field*, or None when unnamed or blank."""
        return _text(document.get(field)) if field else None

    def convert(
        document: object, _companion: Mapping[str, Any] | None
    ) -> dict[str, Any]:
        """The grader's object as one RewardKit-shaped dimension."""
        document = _object(document)
        scores = document.get(fields.scores)
        if not isinstance(scores, Mapping):
            raise InvalidVerifierDetails(f"{fields.scores!r} must be an object")
        if len(scores) > MAX_SCORE_MAP_ENTRIES:
            raise InvalidVerifierDetails(f"{fields.scores!r} holds too many scores")
        total = _finite(document.get(fields.score), fields.score)
        reasoning = named(document, fields.reasoning)
        # The note is copied to every criterion and ingest scrubs each copy in full,
        # so the copies together may not outgrow the cap on the file itself.
        if reasoning and len(reasoning) * len(scores) > MAX_DETAILS_BYTES:
            raise InvalidVerifierDetails(f"{fields.reasoning!r} is too long to copy")
        criteria: list[dict[str, Any]] = []
        for name, value in scores.items():
            # The name is the criterion's stored id, so it is refused, not cut.
            if _text(name) is None or len(name) > MAX_CHECK_NAME_CHARS:
                raise InvalidVerifierDetails("a score needs a short string name")
            verdict = _verdict(value)
            criteria.append(
                {
                    "id": name,
                    "name": name,
                    "value": verdict,
                    "weight": 1.0,
                    "raw": f"{verdict:g}",
                    "reasoning": reasoning,
                }
            )
        judge = {
            "agent": named(document, fields.judge_agent),
            "model": named(document, fields.judge_model),
        }
        detail: dict[str, Any] = {
            "score": total,
            "kind": "llm" if any(judge.values()) else "programmatic",
            "criteria": criteria,
        }
        if any(judge.values()):
            detail["judge"] = judge
        # Review (Codex, PR 772): this note is not stored, as for every row here: ingest
        # keeps criterion rows only. It must stay off a made-up criterion, since
        # `classify_score_reason` labels an unjudged zero from `criteria == []` and
        # this note. The grader's file stays readable in the run folder.
        if reasoning and not criteria:
            detail["note"] = reasoning
        return {fields.dimension: detail}

    return convert


#: Order is precedence: the first file present in a verifier directory is read.
VERIFIER_DETAIL_FORMATS: tuple[VerifierDetailFormat, ...] = (
    VerifierDetailFormat("reward-details.json", None, _rewardkit),
    VerifierDetailFormat(
        "grade_details.json", "tests/grading_config.json", _grade_details
    ),
    VerifierDetailFormat(
        "assertion_results.json",
        None,
        _check_list(
            CheckListFields(
                name="type", passed="passed", excluded="excluded", detail="params"
            )
        ),
    ),
    VerifierDetailFormat(
        "grading_details.json",
        None,
        _score_map(
            ScoreMapFields(
                scores="breakdown",
                score="score",
                reasoning="notes",
                judge_agent="judge",
                judge_model="judge_model",
            )
        ),
    ),
    VerifierDetailFormat("ctrf.json", None, _ctrf),
)


#: The task files a detail format reads beside its document, fetched from the task's
#: manifest at ingest (SN-U11); a new companion is a row above, not a code edit.
TASK_COMPANION_FILES: tuple[str, ...] = tuple(
    row.companion for row in VERIFIER_DETAIL_FORMATS if row.companion is not None
)


def companion_path(relative: str, step: str | None = None) -> str:
    """Locate a verifier companion within its own task or step."""
    return f"steps/{step}/{relative}" if step else relative


def is_grader_path(path: str) -> bool:
    """Whether a task file defines how a run is scored, at the root or in a step;
    a reference `solution/` never does, so a refiner cannot copy an answer from it."""
    parts = path.split("/")
    inner = parts[2:] if parts[0] == "steps" and len(parts) > 2 else parts
    relative = "/".join(inner)
    if inner[0] == "solution":
        return False
    return (
        relative == "task.toml"
        or relative in TASK_COMPANION_FILES
        or (inner[0] == "tests" and len(inner) > 1)
    )


def companion_patterns() -> list[str]:
    """Manifest selections for every registered root and step companion."""
    return [
        companion_path(path, step)
        for path in TASK_COMPANION_FILES
        for step in (None, "*")
    ]


def _inside(task_dir: TaskPath, relative: str) -> TaskPath | None:
    """The companion's real path, or None when a symlink leads out of the task."""
    if isinstance(task_dir, ManifestPath):
        # A manifest holds no links, and a path climbing above its root exists nowhere.
        companion = task_dir / relative
        return companion if companion.is_file() else None
    assert isinstance(task_dir, Path)
    try:
        path = (task_dir / relative).resolve(strict=True)
        return path if path.is_relative_to(task_dir.resolve(strict=True)) else None
    except OSError:
        return None


def _read_json(
    path: TaskPath | None, limit: int, *, root: TaskPath | None
) -> object | None:
    """The JSON at *path* read under *limit*; None when absent or invalid."""
    if path is None:
        return None
    try:
        with open_confined_bytes(path, root=root) as stream:
            payload = stream.read(limit + 1)
        if len(payload) > limit:
            logger.warning("verifier document over %d bytes at %s", limit, path)
            return None
        return json.loads(payload.decode("utf-8"))
    except (OSError, ValueError, RecursionError):
        logger.warning("unreadable verifier document at %s", path)
        return None


def _read_object(
    path: TaskPath | None, limit: int, *, root: TaskPath | None
) -> Mapping[str, Any] | None:
    """The JSON object at *path*, or None when it is not an object."""
    document = _read_json(path, limit, root=root)
    return document if isinstance(document, Mapping) else None


def detail_format(verifier_dir: TaskPath) -> VerifierDetailFormat | None:
    """The registry's details format whose file *verifier_dir* holds, if any."""
    return next(
        (
            row
            for row in VERIFIER_DETAIL_FORMATS
            if entry_present(verifier_dir / row.filename)
        ),
        None,
    )


def collect_verifier_details(
    verifier_dir: TaskPath,
    *,
    task_dir: TaskPath | None,
    root: TaskPath | None = None,
) -> dict[str, Any] | None:
    """RewardKit-shaped details, or None when the grader wrote no details file."""
    if isinstance(verifier_dir, Path) and verifier_dir.is_symlink():
        raise InvalidVerifierDetails(f"verifier directory is a link: {verifier_dir}")
    row = detail_format(verifier_dir)
    if row is None:
        return None
    path = verifier_dir / row.filename
    read_root = root if root is not None else verifier_dir
    document = _read_json(path, MAX_DETAILS_BYTES, root=read_root)
    if document is None:
        raise InvalidVerifierDetails(f"unreadable verifier details at {path}")
    companion_path = (
        _inside(task_dir, row.companion)
        if task_dir is not None and row.companion is not None
        else None
    )
    companion = (
        _read_object(companion_path, MAX_COMPANION_BYTES, root=companion_path.parent)
        if companion_path is not None
        else None
    )
    return row.convert(document, companion)


__all__ = [
    "TASK_COMPANION_FILES",
    "UNSCORED_KEY",
    "VERIFIER_DETAIL_FORMATS",
    "CheckListFields",
    "InvalidVerifierDetails",
    "ScoreMapFields",
    "VerifierDetailFormat",
    "collect_verifier_details",
    "detail_format",
    "is_grader_path",
]
