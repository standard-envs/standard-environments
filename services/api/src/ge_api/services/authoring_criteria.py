from __future__ import annotations

import ast
import json
import math
import re
import tomllib
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Literal, cast
from uuid import UUID

import tomlkit
from sqlalchemy.ext.asyncio import AsyncSession

# The draft service below already uses these API contracts; keep one aggregation type.
# Moving this alias alone would not remove that dependency.
from ge_api.authoring_schemas import Aggregation
from ge_api.services.authoring import (
    AuthoringNotFound,
    AuthoringValidationError,
    delete_draft_file,
    get_draft,
    is_rubric_toml_path,
    list_draft_tree,
    read_draft_file,
    write_draft_file,
)
from ge_api.services.rewardkit_calls import JsonValue, project_call, project_literal
from ge_core.ports.identity import Principal
from ge_core.ports.storage import ObjectStorage

# Only RewardKit aggregation policies can be edited through TOML.
if TYPE_CHECKING:
    from rewardkit.models import Criterion, JudgeTomlConfig


_AGGREGATIONS = ("weighted_mean", "all_pass", "any_pass", "threshold", "required_pass")
#: Aggregations that make a score all-or-nothing, so never the output named `reward`.
_STRICT_AGGREGATIONS = ("all_pass", "any_pass", "threshold", "required_pass")


@dataclass(frozen=True, slots=True)
class JudgeRubricProjection:
    type: Literal["binary", "likert", "numeric"]
    judge: str
    prompt: str
    files: tuple[str, ...] = ()
    negated: bool = False
    optional: bool = False


@dataclass(frozen=True, slots=True)
class CriterionProjection:
    id: str
    statement: str
    kind: Literal["programmatic", "judge"]
    path: str
    dimension: str
    function: str
    config: dict[str, JsonValue]
    weight: float
    rubric: JudgeRubricProjection | None = None
    shared: bool = False
    editable: bool = True


@dataclass(frozen=True, slots=True)
class RubricDocument:
    """A declared rubric whose native layout is preserved for reading."""

    path: str
    content: str


@dataclass(frozen=True, slots=True)
class DraftCriteriaProjection:
    revision_id: UUID
    aggregation: Aggregation
    criteria: tuple[CriterionProjection, ...]
    rubric_documents: tuple[RubricDocument, ...] = ()


@dataclass(frozen=True, slots=True)
class CriteriaProjection:
    aggregation: Aggregation
    criteria: tuple[CriterionProjection, ...]
    rubric_documents: tuple[RubricDocument, ...] = ()


@dataclass(frozen=True, slots=True)
class _ProgrammaticRecord:
    projection: CriterionProjection
    expression: ast.stmt
    call: ast.Call | None


@dataclass(frozen=True, slots=True)
class _CustomFactory:
    name: str
    description: str | None
    shared: bool
    parameters: tuple[str, ...]
    defaults: dict[str, JsonValue]


def _decorator(
    node: ast.expr, aliases: set[str], direct_names: set[str]
) -> tuple[str | None, bool] | None:
    call = node if isinstance(node, ast.Call) else None
    target = call.func if call is not None else node
    recognized = (
        isinstance(target, ast.Attribute)
        and isinstance(target.value, ast.Name)
        and target.value.id in aliases
        and target.attr == "criterion"
    ) or (isinstance(target, ast.Name) and target.id in direct_names)
    if not recognized:
        return None
    if call is None:
        return None, False
    if call.args or any(
        keyword.arg not in {"description", "shared"} for keyword in call.keywords
    ):
        raise ValueError("custom criterion decorator is invalid")
    values = {keyword.arg: project_literal(keyword.value) for keyword in call.keywords}
    description = values.get("description")
    shared = values.get("shared", False)
    if description is not None and not isinstance(description, str):
        raise ValueError("custom criterion decorator is invalid")
    if not isinstance(shared, bool):
        raise ValueError("custom criterion decorator is invalid")
    return description, shared


def _custom_factories(
    tree: ast.Module, aliases: set[str], direct_names: set[str]
) -> dict[str, _CustomFactory]:
    factories: dict[str, _CustomFactory] = {}
    for statement in tree.body:
        if not isinstance(statement, ast.FunctionDef):
            continue
        matches = [
            parsed
            for decorator in statement.decorator_list
            if (parsed := _decorator(decorator, aliases, direct_names)) is not None
        ]
        if not matches:
            continue
        if len(matches) != 1:
            raise ValueError("custom criterion decorator is invalid")
        if (
            statement.args.posonlyargs
            or statement.args.vararg is not None
            or statement.args.kwonlyargs
            or statement.args.kwarg is not None
            or not statement.args.args
            or statement.args.args[0].arg != "workspace"
        ):
            raise ValueError("custom criterion signature is unsupported")
        parameters = tuple(argument.arg for argument in statement.args.args[1:])
        defaults: dict[str, JsonValue] = {}
        if statement.args.defaults:
            default_names = parameters[-len(statement.args.defaults) :]
            defaults = {
                name: project_literal(value)
                for name, value in zip(
                    default_names, statement.args.defaults, strict=True
                )
            }
        description, shared = matches[0]
        factories[statement.name] = _CustomFactory(
            statement.name, description, shared, parameters, defaults
        )
    return factories


def _project_custom_call(
    call: ast.Call, factory: _CustomFactory, path: str, dimension: str
) -> CriterionProjection:
    if any(isinstance(argument, ast.Starred) for argument in call.args) or any(
        keyword.arg is None for keyword in call.keywords
    ):
        raise ValueError("custom criterion call is invalid")
    if len(call.args) > len(factory.parameters):
        raise ValueError("custom criterion call is invalid")
    values = dict(factory.defaults)
    supplied: set[str] = set()
    for name, node in zip(factory.parameters, call.args, strict=False):
        values[name] = project_literal(node)
        supplied.add(name)
    metadata: dict[str, JsonValue] = {}
    for keyword in call.keywords:
        assert keyword.arg is not None
        if keyword.arg in {"name", "weight", "isolated"}:
            metadata[keyword.arg] = project_literal(keyword.value)
        elif keyword.arg in factory.parameters and keyword.arg not in supplied:
            values[keyword.arg] = project_literal(keyword.value)
            supplied.add(keyword.arg)
        else:
            raise ValueError("custom criterion call is invalid")
    if any(name not in values for name in factory.parameters):
        raise ValueError("custom criterion call is invalid")
    criterion_name = metadata.get("name")
    weight = metadata.get("weight", 1.0)
    isolated = metadata.get("isolated")
    if (
        (
            criterion_name is not None
            and (not isinstance(criterion_name, str) or not criterion_name)
        )
        or isinstance(weight, bool)
        or not isinstance(weight, (int, float))
        or not math.isfinite(float(weight))
        or not 0 <= float(weight) <= 10_000
        or (isolated is not None and not isinstance(isolated, bool))
    ):
        raise ValueError("custom criterion call is invalid")
    first = values.get(factory.parameters[0], "") if factory.parameters else ""
    statement = factory.description or factory.name
    try:
        statement = statement.format(**values)
    except (IndexError, KeyError, ValueError):
        raise ValueError("custom criterion description is invalid") from None
    config = dict(values)
    if isolated is not None:
        config["isolated"] = isolated
    return CriterionProjection(
        criterion_name
        or (f"{factory.name}:{str(first)[:50]}" if values else factory.name),
        statement,
        "programmatic",
        path,
        dimension,
        f"custom.{factory.name}",
        config,
        float(weight),
        shared=factory.shared,
    )


def _programmatic_records(source: str, path: str) -> tuple[_ProgrammaticRecord, ...]:
    tree = ast.parse(source, filename=path)
    aliases: set[str] = set()
    direct_decorators: set[str] = set()
    for statement in tree.body:
        if isinstance(statement, ast.Import):
            for alias in statement.names:
                if alias.name.startswith("rewardkit"):
                    if alias.name not in {"rewardkit", "rewardkit.criteria"}:
                        raise ValueError("RewardKit import form is unsupported")
                    aliases.add(alias.asname or "rewardkit")
        elif isinstance(statement, ast.ImportFrom) and (
            statement.module or ""
        ).startswith("rewardkit"):
            if statement.module != "rewardkit":
                raise ValueError("RewardKit import form is unsupported")
            for alias in statement.names:
                if alias.name == "criteria":
                    aliases.add(alias.asname or alias.name)
                elif alias.name == "criterion":
                    direct_decorators.add(alias.asname or alias.name)
                else:
                    raise ValueError("RewardKit import form is unsupported")
    factories = _custom_factories(tree, aliases, direct_decorators)
    root = tests_root(path)
    relative = (root[1] if root else PurePosixPath(path)).as_posix()
    folder = relative.removeprefix("tests/").rsplit("/", 1)[0]
    if folder == relative.removeprefix("tests/"):
        folder = "reward"
    dimension = _dimension(path, folder)
    top_level_calls = {
        id(statement.value)
        for statement in tree.body
        if isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Call)
    }
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or id(node) in top_level_calls:
            continue
        function = node.func
        rewardkit_call = (
            isinstance(function, ast.Attribute)
            and isinstance(function.value, ast.Name)
            and function.value.id in aliases
            and function.attr != "criterion"
        )
        custom_call = isinstance(function, ast.Name) and function.id in factories
        if rewardkit_call or custom_call:
            raise ValueError(
                "criteria must be registered by top-level call expressions"
            )
    records: list[_ProgrammaticRecord] = []
    for statement in tree.body:
        if isinstance(statement, ast.FunctionDef) and statement.name in factories:
            factory = factories[statement.name]
            if not factory.parameters and not factory.shared:
                projection = _project_custom_call(
                    ast.Call(
                        func=ast.Name(id=factory.name),
                        args=[],
                        keywords=[],
                    ),
                    factory,
                    path,
                    dimension,
                )
                records.append(_ProgrammaticRecord(projection, statement, None))
            continue
        if not isinstance(statement, ast.Expr) or not isinstance(
            statement.value, ast.Call
        ):
            continue
        call = statement.value
        if (
            isinstance(call.func, ast.Attribute)
            and isinstance(call.func.value, ast.Name)
            and call.func.value.id in aliases
        ):
            projected = project_call(call, call.func.attr)
            first_value = next(
                iter(projected.arguments.values()), projected.criterion_id
            )
            projection = CriterionProjection(
                id=projected.criterion_id,
                statement=f"rk.{projected.function} ({first_value})",
                kind="programmatic",
                path=path,
                dimension=dimension,
                function=f"rk.{projected.function}",
                config=projected.arguments,
                weight=projected.weight,
            )
        elif isinstance(call.func, ast.Name) and call.func.id in factories:
            projection = _project_custom_call(
                call, factories[call.func.id], path, dimension
            )
        else:
            continue
        records.append(_ProgrammaticRecord(projection, statement, call))
    return tuple(records)


def _source_judge_criteria(
    validated: JudgeTomlConfig, criteria: list[Criterion], path: str
) -> tuple[CriterionProjection, ...]:
    """Project runtime criteria without duplicating shared source configuration."""
    serialized = validated.model_dump(mode="json", exclude_unset=True)
    return tuple(
        CriterionProjection(
            id=criterion.id or criterion.name or "",
            statement=criterion.description,
            kind="judge",
            path=path,
            dimension=_dimension(path, PurePosixPath(path).parent.name),
            function="rk.llm_judge",
            config={"criterion": serialized["criterion"][index]},
            weight=validated.criterion[index].weight,
            editable=False,
        )
        for index, criterion in enumerate(criteria)
    )


def _judge_criteria(source: str, path: str) -> tuple[CriterionProjection, ...]:
    """Validate judge scoring and keep unsupported editor forms read-only."""
    raw = tomllib.loads(source)
    judge_table = raw.get("judge")
    criterion_tables = raw.get("criterion")
    if judge_table is None and criterion_tables is None:
        return ()
    if not isinstance(judge_table, Mapping) or not isinstance(criterion_tables, list):
        raise ValueError("judge rubric is invalid")
    # The pinned RewardKit refuses unknown keys at discovery; refuse them here first.
    from rewardkit.agents import known_agents
    from rewardkit.models import JudgeTomlConfig, normalize_aggregation
    from rewardkit.reward import _validate_weights
    from rewardkit.runner import _build_criteria_from_toml

    # RewardKit requires nonempty criteria and each description before either path;
    # empty-list and missing-description fallbacks would bypass that contract.
    validated = JudgeTomlConfig.model_validate(raw)
    runtime_criteria = _build_criteria_from_toml(validated.criterion, Path(path))
    _validate_weights(
        (item.weight for item in validated.criterion),
        normalize_aggregation(validated.scoring.aggregation),
    )
    if validated.scoring.aggregation.replace("-", "_") == "required_pass" and all(
        item.optional for item in runtime_criteria
    ):
        raise ValueError("judge rubric is invalid")
    if validated.judge.mode == "batched" and any(
        item.files for item in validated.criterion
    ):
        # RewardKit resolves an omitted judge at launch. Preserve its files without
        # inventing a model judge that cannot read per-criterion files in a batch.
        if validated.judge.judge is None:
            return _source_judge_criteria(validated, runtime_criteria, path)
        if validated.judge.judge not in known_agents():
            raise ValueError("judge rubric is invalid")
    if validated.scoring.aggregation.replace("-", "_") not in _AGGREGATIONS or any(
        item.type == "rubric" or item.weight < 0 for item in validated.criterion
    ):
        return _source_judge_criteria(validated, runtime_criteria, path)
    judge = judge_table.get("judge", "anthropic/claude-sonnet-4-6")
    model = judge_table.get("model", judge)
    mode = judge_table.get("mode", "batched")
    if not all(isinstance(value, str) for value in (judge, model, mode)):
        raise ValueError("judge rubric is invalid")
    if mode not in {"batched", "individual"}:
        raise ValueError("judge rubric is invalid")
    scoring = raw.get("scoring", {})
    if not isinstance(scoring, Mapping):
        raise ValueError("judge rubric is invalid")
    aggregation = _aggregation(scoring.get("aggregation", "weighted_mean"))
    # The dimension is the rubric's folder, as RewardKit names it.
    dimension = _dimension(path, PurePosixPath(path).parent.name)
    projected: list[CriterionProjection] = []
    for index, item in enumerate(criterion_tables):
        if not isinstance(item, Mapping):
            raise ValueError("judge rubric is invalid")
        criterion_id = runtime_criteria[index].id or runtime_criteria[index].name
        description = item.get("description", "")
        output_type = item.get("type", "binary")
        weight = item.get("weight", 1.0)
        files = item.get("files", [])
        if (
            not isinstance(criterion_id, str)
            or not criterion_id
            or not isinstance(description, str)
            or output_type not in {"binary", "likert", "numeric"}
            or isinstance(weight, bool)
            or not isinstance(weight, (int, float))
            or not math.isfinite(float(weight))
            or not 0 <= float(weight) <= 10_000
            or not isinstance(files, list)
            or any(not isinstance(file, str) or not file for file in files)
        ):
            raise ValueError("judge rubric is invalid")
        negated = item.get("negate", False)
        optional = item.get("optional", False)
        if not isinstance(negated, bool) or not isinstance(optional, bool):
            raise ValueError("judge rubric is invalid")
        projected.append(
            CriterionProjection(
                id=criterion_id,
                statement=description,
                kind="judge",
                path=path,
                dimension=dimension,
                function="rk.llm_judge",
                config={
                    "aggregation": str(aggregation),
                    "mode": mode,
                    "model": model,
                },
                weight=float(weight),
                rubric=JudgeRubricProjection(
                    type=output_type,
                    judge=judge,
                    prompt=description,
                    files=tuple(files),
                    negated=negated,
                    optional=optional,
                ),
            )
        )
    return tuple(projected)


def _validate_reward_toml(source: str) -> None:
    """Refuse a reward.toml RewardKit would refuse at discovery (removed `weight`,
    `$checks`, `[scoring]` or unknown keys); one holding a judge is a judge TOML."""
    from rewardkit.models import RewardTomlConfig

    raw = tomllib.loads(source)
    if "judge" not in raw and "criterion" not in raw:
        RewardTomlConfig.model_validate(raw)


def _overall_aggregation(sources: Mapping[str, str]) -> Aggregation:
    """The aggregation in reward.toml of the folder RewardKit runs on: tests/, or the
    rubric folder (tests/<rubric>/) whose dimension folders hold the judge rubrics."""
    source = sources.get("tests/reward.toml")
    for path in sources if source is None else ():
        parts = PurePosixPath(path).parts
        if parts[:1] == ("tests",) and len(parts) == 4 and path.endswith(".toml"):
            source = sources.get(f"tests/{parts[1]}/reward.toml")
            if source is not None:
                break
    if source is None:
        return "weighted_mean"
    raw = tomllib.loads(source)
    rewards = raw.get("reward")
    scoring = raw.get("scoring", {})
    # RewardKit 0.2 keys `[scoring]` by criteria file; a directory-wide table fails.
    if not isinstance(scoring, Mapping) or not all(
        isinstance(table, Mapping) for table in scoring.values()
    ):
        raise ValueError("reward aggregation is invalid")
    if rewards is None:
        return "weighted_mean"
    if not isinstance(rewards, list) or any(
        not isinstance(item, Mapping) for item in rewards
    ):
        raise ValueError("reward aggregation is invalid")
    if len(rewards) == 1 and "name" not in rewards[0]:
        # A nested folder's one unnamed aggregation.
        return _aggregation(rewards[0].get("aggregation", "weighted_mean"))
    projected: dict[str, Aggregation] = {}
    for item in rewards:
        assert isinstance(item, Mapping)
        name = item.get("name")
        if not isinstance(name, str) or not name or name in projected:
            raise ValueError("reward aggregation is invalid")
        projected[name] = _aggregation(item.get("aggregation", "weighted_mean"))
    if len(projected) == 1:
        return next(iter(projected.values()))
    return projected.get("reward", "weighted_mean")


def reward_mean_refusal(path: str, source: str) -> str | None:
    """Why the editor refuses *source* at *path*: a strict aggregation on `reward`,
    which is a mean (stored tasks still read); None when it may be written."""
    try:
        rewards = tomllib.loads(source).get("reward", [])
        aggregations = [
            (item.get("name"), _aggregation(item.get("aggregation", "weighted_mean")))
            for item in rewards
        ]
    except (tomllib.TOMLDecodeError, AttributeError, TypeError, ValueError):
        return None
    # RewardKit names a folder's one unnamed output after it: tests/reward/ is `reward`.
    unnamed = (
        path in {"tests/reward.toml", "tests/reward/reward.toml"}
        and len(aggregations) == 1
    )
    for name, aggregation in aggregations:
        if aggregation in _STRICT_AGGREGATIONS and (
            name == "reward" or (unnamed and name is None)
        ):
            return "reward is a mean: a strict aggregation needs its own reward name"
    return None


def _aggregation(value: object) -> Aggregation:
    # RewardKit 0.2 spells aggregations in kebab case and still accepts snake case.
    if isinstance(value, str):
        value = value.replace("-", "_")
    if value not in _AGGREGATIONS:
        raise ValueError("reward aggregation is invalid")
    return cast(Aggregation, value)


def tests_root(path: str) -> tuple[str, PurePosixPath] | None:
    """The step owning a file under tests/ or steps/<step>/tests/ ("" for the task's
    own) and its path from that tests/ folder; None for any other file."""
    parts = PurePosixPath(path).parts
    if parts[:1] == ("tests",):
        return "", PurePosixPath(*parts)
    if (
        len(parts) >= 4
        and parts[0] == "steps"
        and parts[2] == "tests"
        and not parts[1].startswith((".", "__"))
    ):
        return parts[1], PurePosixPath(*parts[2:])
    return None


def criteria_dimensions(directories: Iterable[str]) -> dict[str, set[str]]:
    """Each tests/ root's dimension folders, keyed by step ("" for the task's own)."""
    found: dict[str, set[str]] = {}
    for directory in directories:
        root = tests_root(directory)
        if root is None:
            continue
        step, relative = root
        if len(relative.parts) == 2 and not relative.parts[1].startswith((".", "__")):
            found.setdefault(step, set()).add(relative.parts[1])
    return found


RUBRIC_DOCUMENT_NAMES = tuple(
    f"{stem}.{suffix}"
    for stem in ("rubric", "rubrics")
    for suffix in ("json", "md", "yaml", "yml")
)


def _is_rubric_document(name: str) -> bool:
    """Recognize declared prose or data rubrics independently of their grader."""
    return name in RUBRIC_DOCUMENT_NAMES


def is_criteria_source(path: str, dimensions: Mapping[str, Collection[str]]) -> bool:
    """Whether a task or step file declares criteria or a readable source rubric."""
    root = tests_root(path)
    if root is None:
        return False
    step, relative = root
    if _is_rubric_document(relative.name):
        return True
    if relative.as_posix() in NATIVE_RUBRIC_READERS:
        return True
    parts = relative.parts
    folders = dimensions.get(step, ())
    if path.endswith(".py"):
        return (not folders and len(parts) == 2) or (
            len(parts) == 3 and parts[1] in folders
        )
    return is_rubric_toml_path(relative.as_posix())


def _dimension(path: str, folder: str) -> str:
    """*folder* as a reward dimension, prefixed by its step as step grades are."""
    root = tests_root(path)
    return f"{root[0]}/{folder}" if root and root[0] else folder


def _native_grading_criteria(source: str, path: str) -> tuple[CriterionProjection, ...]:
    """Project the native verifier configuration without running grader code."""
    raw = json.loads(source)
    if not isinstance(raw, dict) or not isinstance(raw.get("verifiers"), list):
        raise ValueError("native rubric must contain verifiers")
    projected = []
    scoring = raw.get("scoring_config") or {}
    if not isinstance(scoring, dict):
        raise ValueError("invalid native scoring policy")
    for item in raw["verifiers"]:
        if not isinstance(item, dict):
            raise ValueError("invalid native verifier")
        values = item.get("verifier_values") or {}
        if not isinstance(values, dict):
            raise ValueError("invalid native criterion values")
        identifier = item.get("verifier_id")
        statement = values.get("criteria")
        if not isinstance(identifier, str) or not isinstance(statement, str):
            continue
        function = item.get("eval_config_id", "verifier")
        if not isinstance(function, str):
            raise ValueError("invalid native verifier function")
        config = dict(values)
        config["scoring_policy"] = scoring.get(
            "scoring_config_name", "Verifier-defined"
        )
        projected.append(
            CriterionProjection(
                id=identifier,
                statement=statement,
                kind="judge",
                path=path,
                dimension=_dimension(path, "reward"),
                function=function,
                config=config,
                weight=1.0,
                editable=False,
            )
        )
    return tuple(projected)


NATIVE_RUBRIC_READERS = {"tests/grading_config.json": _native_grading_criteria}


def _read_only_collisions(criteria: list[CriterionProjection]) -> None:
    """Preserve repeated local ids only across separate judge inputs within a step."""
    groups: dict[tuple[str, str], list[int]] = {}
    for index, item in enumerate(criteria):
        step = (tests_root(item.path) or ("", None))[0]
        groups.setdefault((step, item.id), []).append(index)

    for indices in groups.values():
        if len(indices) == 1:
            continue
        paths = {PurePosixPath(criteria[i].path) for i in indices}
        if len(paths) != len(indices) or any(path.suffix != ".toml" for path in paths):
            raise ValueError("criterion id appears more than once")
        # A judge file and a child group of the same name compete for one input.
        folders = {parent for path in paths for parent in path.parents}
        if any(path.with_suffix("") in folders for path in paths):
            raise ValueError("ambiguous scoring input")
        for index in indices:
            criteria[index] = replace(criteria[index], editable=False)


def project_criteria_sources(
    sources: list[tuple[str, str]],
) -> CriteriaProjection:
    """Read declared rubric formats into the shared task and draft projection."""
    criteria: list[CriterionProjection] = []
    try:
        for path, source in sources:
            root = tests_root(path)
            reader = NATIVE_RUBRIC_READERS.get(root[1].as_posix()) if root else None
            if reader is not None:
                criteria.extend(reader(source, path))
            # RewardKit reads each folder's reward.toml, so every one is validated.
            if PurePosixPath(path).name == "reward.toml":
                _validate_reward_toml(source)
            # RewardKit parses every TOML and keeps those with [judge] and criteria.
            if path.endswith(".toml"):
                criteria.extend(_judge_criteria(source, path))
        for path, source in sources:
            if path.endswith(".py"):
                criteria.extend(
                    record.projection for record in _programmatic_records(source, path)
                )
        aggregation = (
            "reported"
            if any(not item.editable for item in criteria)
            or (
                not criteria
                and any(
                    _is_rubric_document(PurePosixPath(path).name)
                    or (tests_root(path) or ("", PurePosixPath("")))[1].as_posix()
                    in NATIVE_RUBRIC_READERS
                    for path, _ in sources
                )
            )
            else _overall_aggregation(dict(sources))
        )
        _read_only_collisions(criteria)
        if any(not item.editable for item in criteria):
            aggregation = "reported"
    except SyntaxError as exc:
        location = f" on line {exc.lineno}" if exc.lineno else ""
        raise AuthoringValidationError(
            f"criteria projection is invalid due to Python syntax{location}"
        ) from None
    except (
        MemoryError,
        OverflowError,
        RecursionError,
        TypeError,
        UnicodeError,
        ValueError,
    ):
        raise AuthoringValidationError("criteria projection is invalid") from None
    source_paths = {item.path for item in criteria if not item.editable}
    return CriteriaProjection(
        aggregation=aggregation,
        criteria=tuple(criteria),
        rubric_documents=tuple(
            RubricDocument(path, source)
            for path, source in sources
            if path in source_paths
            or (source_paths and PurePosixPath(path).name == "reward.toml")
            or _is_rubric_document(PurePosixPath(path).name)
            or (tests_root(path) or ("", PurePosixPath("")))[1].as_posix()
            in NATIVE_RUBRIC_READERS
        ),
    )


async def read_draft_criteria(
    session: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    draft_id: UUID,
) -> DraftCriteriaProjection:
    draft = await get_draft(session, principal, draft_id, for_update=True)
    entries = await list_draft_tree(session, storage, principal, draft_id)
    dimensions = criteria_dimensions(entry.path for entry in entries if entry.directory)
    sources: list[tuple[str, str]] = []
    for entry in entries:
        if entry.directory or not is_criteria_source(entry.path, dimensions):
            continue
        try:
            file = await read_draft_file(
                session,
                storage,
                principal,
                draft_id,
                entry.path,
            )
            source = file.content
        except AuthoringValidationError as exc:
            if not _is_rubric_document(PurePosixPath(entry.path).name):
                raise
            source = f"Rubric could not be read: {exc}"
        sources.append((entry.path, source))
    projection = project_criteria_sources(sources)
    return DraftCriteriaProjection(
        revision_id=draft.current_revision_id,
        aggregation=projection.aggregation,
        criteria=projection.criteria,
        rubric_documents=projection.rubric_documents,
    )


#: One `[[criterion]]` header as TOML accepts it (spaced, commented, CRLF), which the
#: editor splits a rubric on; spaces and tabs only, so the scan is linear.
_CRITERION_HEADER = re.compile(
    r"^[ \t]*\[\[[ \t]*criterion[ \t]*\]\][ \t]*(?:#[^\r\n]*)?\r?$", re.MULTILINE
)
_DESCRIPTION = re.compile(r'(?ms)^description\s*=\s*(""".*?"""|\'\'\'.*?\'\'\'|[^\n]*)')


def _one_criterion(
    criteria: tuple[CriterionProjection, ...], criterion_id: str
) -> CriterionProjection | None:
    """An id-only edit must identify one criterion across all files and steps."""
    matches = [item for item in criteria if item.id == criterion_id]
    if len(matches) > 1:
        raise AuthoringValidationError(
            "criterion id is used by more than one step or rubric file"
        )
    return matches[0] if matches else None


def _judge_block(text: str, criterion_id: str) -> tuple[int, int]:
    """Locate a TOML block by the same runtime identity used in its projection."""
    from rewardkit.models import JudgeTomlConfig
    from rewardkit.runner import _build_criteria_from_toml

    config = JudgeTomlConfig.model_validate(tomllib.loads(text))
    criteria = _build_criteria_from_toml(config.criterion, Path("judge.toml"))
    starts = list(_CRITERION_HEADER.finditer(text))
    for index, match in enumerate(starts):
        end = starts[index + 1].start() if index + 1 < len(starts) else len(text)
        if (
            index < len(criteria)
            and (criteria[index].id or criteria[index].name) == criterion_id
        ):
            return match.start(), end
    raise AuthoringValidationError("criterion does not exist")


def _source_offset(source: str, line_number: int, byte_column: int) -> int:
    lines = re.findall(r"[^\r\n]*(?:\r\n|\r|\n|$)", source)
    line = lines[line_number - 1]
    prefix = line.encode("utf-8")[:byte_column].decode("utf-8")
    return sum(len(item) for item in lines[: line_number - 1]) + len(prefix)


def _rewrite_programmatic_weight(
    source: str, path: str, criterion_id: str, weight: float
) -> str:
    record = next(
        (
            item
            for item in _programmatic_records(source, path)
            if item.projection.id == criterion_id
        ),
        None,
    )
    if record is None:
        raise AuthoringValidationError("criterion does not exist")
    if record.call is None:
        raise AuthoringValidationError(
            "automatically registered custom criterion weight is fixed"
        )
    keyword = next(
        (item for item in record.call.keywords if item.arg == "weight"), None
    )
    if keyword is not None:
        assert keyword.value.end_lineno is not None
        assert keyword.value.end_col_offset is not None
        start = _source_offset(source, keyword.value.lineno, keyword.value.col_offset)
        end = _source_offset(
            source, keyword.value.end_lineno, keyword.value.end_col_offset
        )
        return source[:start] + repr(weight) + source[end:]
    assert record.call.end_lineno is not None and record.call.end_col_offset is not None
    end = _source_offset(source, record.call.end_lineno, record.call.end_col_offset) - 1
    trailing = re.search(r",(?:[ \t]*(?:#[^\n]*)?\n)*[ \t]*$", source[:end])
    if trailing is not None:
        insertion = trailing.start()
        return source[:insertion] + f", weight={weight!r}" + source[insertion:]
    separator = ", " if record.call.args or record.call.keywords else ""
    return source[:end] + f"{separator}weight={weight!r}" + source[end:]


def _remove_programmatic_call(source: str, path: str, criterion_id: str) -> str:
    record = next(
        (
            item
            for item in _programmatic_records(source, path)
            if item.projection.id == criterion_id
        ),
        None,
    )
    if record is None:
        raise AuthoringValidationError("criterion does not exist")
    assert record.expression.end_lineno is not None
    lines = re.findall(r"[^\r\n]*(?:\r\n|\r|\n|$)", source)
    decorators = getattr(record.expression, "decorator_list", ())
    first_line = min([record.expression.lineno, *(item.lineno for item in decorators)])
    start = sum(len(line) for line in lines[: first_line - 1])
    end = sum(len(line) for line in lines[: record.expression.end_lineno])
    return source[:start] + source[end:]


async def update_draft_criterion(
    session: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    draft_id: UUID,
    criterion_id: str,
    *,
    expected_revision: UUID,
    statement: str | None = None,
    weight: float | None = None,
) -> DraftCriteriaProjection:
    if statement is None and weight is None:
        raise AuthoringValidationError("criterion update is empty")
    if weight is not None and (
        isinstance(weight, bool)
        or not math.isfinite(weight)
        or not 0 <= weight <= 10_000
    ):
        raise AuthoringValidationError("criterion weight is invalid")
    projection = await read_draft_criteria(session, storage, principal, draft_id)
    criterion = _one_criterion(projection.criteria, criterion_id)
    if criterion is None:
        raise AuthoringValidationError("criterion does not exist")
    if not criterion.editable:
        raise AuthoringValidationError("native rubric criteria are read-only")
    source = await read_draft_file(
        session, storage, principal, draft_id, criterion.path
    )
    if criterion.kind == "programmatic":
        if statement is not None:
            raise AuthoringValidationError(
                "programmatic criterion statements are derived from executable Python"
            )
        assert weight is not None
        updated = _rewrite_programmatic_weight(
            source.content, criterion.path, criterion_id, weight
        )
        await write_draft_file(
            session,
            storage,
            principal,
            draft_id,
            criterion.path,
            updated,
            expected_revision=expected_revision,
        )
        return await read_draft_criteria(session, storage, principal, draft_id)
    start, end = _judge_block(source.content, criterion_id)
    block = source.content[start:end]
    if statement is not None:
        block, count = re.subn(
            _DESCRIPTION,
            lambda _: f"description = {json.dumps(statement, ensure_ascii=False)}",
            block,
            count=1,
        )
        if count != 1:
            raise AuthoringValidationError("criterion description is missing")
    if weight is not None:
        description = _DESCRIPTION.search(block)
        if description is None:
            raise AuthoringValidationError("criterion description is missing")
        prefix, suffix = block[: description.end()], block[description.end() :]
        suffix, count = re.subn(
            r"(?m)^weight\s*=.*$", f"weight = {weight!r}", suffix, count=1
        )
        block = prefix + (suffix if count else f"\nweight = {weight!r}" + suffix)
    updated = source.content[:start] + block + source.content[end:]
    # A description edit can change a generated id. Keep existing read-only pairs
    # intact, but never create a new ambiguous target for an id-only edit.
    candidate = project_criteria_sources([(criterion.path, updated)])
    existing = {item.id for item in projection.criteria if item.path == criterion.path}
    other = {item.id for item in projection.criteria if item.path != criterion.path}
    if any(item.id in other and item.id not in existing for item in candidate.criteria):
        raise AuthoringValidationError("criterion id is already in use")
    await write_draft_file(
        session,
        storage,
        principal,
        draft_id,
        criterion.path,
        updated,
        expected_revision=expected_revision,
    )
    return await read_draft_criteria(session, storage, principal, draft_id)


async def remove_draft_criterion(
    session: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    draft_id: UUID,
    criterion_id: str,
    *,
    expected_revision: UUID,
) -> DraftCriteriaProjection:
    projection = await read_draft_criteria(session, storage, principal, draft_id)
    criterion = _one_criterion(projection.criteria, criterion_id)
    if criterion is None:
        raise AuthoringValidationError("criterion does not exist")
    if not criterion.editable:
        raise AuthoringValidationError("native rubric criteria are read-only")
    if criterion.kind == "programmatic":
        source = await read_draft_file(
            session, storage, principal, draft_id, criterion.path
        )
        updated = _remove_programmatic_call(
            source.content, criterion.path, criterion_id
        )
        await write_draft_file(
            session,
            storage,
            principal,
            draft_id,
            criterion.path,
            updated,
            expected_revision=expected_revision,
        )
        return await read_draft_criteria(session, storage, principal, draft_id)
    same_file = [item for item in projection.criteria if item.path == criterion.path]
    if len(same_file) != 1:
        source = await read_draft_file(
            session, storage, principal, draft_id, criterion.path
        )
        start, end = _judge_block(source.content, criterion_id)
        block = source.content[start:end]
        description = _DESCRIPTION.search(block)
        scoring = source.content.find(
            "\n[scoring]", start + (description.end() if description else 0), end
        )
        removal_end = scoring + 1 if scoring >= 0 else end
        while removal_end > start:
            line_start = source.content.rfind("\n", 0, removal_end - 1) + 1
            line = source.content[line_start:removal_end].strip()
            if line and not line.startswith("#"):
                break
            removal_end = line_start
        updated = source.content[:start] + source.content[removal_end:]
        await write_draft_file(
            session,
            storage,
            principal,
            draft_id,
            criterion.path,
            updated,
            expected_revision=expected_revision,
        )
        return await read_draft_criteria(session, storage, principal, draft_id)
    folder = PurePosixPath(criterion.path).parent
    others = [PurePosixPath(i.path) for i in projection.criteria if i is not criterion]
    # Each folder left with nothing to score goes from the aggregation above it, upward.
    while (root := tests_root(folder.as_posix())) and root[1] != PurePosixPath("tests"):
        if any(other.is_relative_to(folder) for other in others):
            break
        expected_revision = await _drop_dimension_weight(
            session,
            storage,
            principal,
            draft_id,
            folder,
            expected_revision,
            last_input=not any(other.is_relative_to(folder.parent) for other in others),
        )
        folder = folder.parent
    await delete_draft_file(
        session,
        storage,
        principal,
        draft_id,
        criterion.path,
        expected_revision=expected_revision,
    )
    return await read_draft_criteria(session, storage, principal, draft_id)


async def _drop_dimension_weight(
    session: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    draft_id: UUID,
    folder: PurePosixPath,
    expected_revision: UUID,
    *,
    last_input: bool,
) -> UUID:
    """Drop *folder*'s weight from the parent reward.toml, or that file once nothing is
    left to score, as Reward Kit refuses both; returns the revision to delete from."""
    path = (folder.parent / "reward.toml").as_posix()
    try:
        source = await read_draft_file(session, storage, principal, draft_id, path)
    except AuthoringNotFound:
        return expected_revision
    if last_input:
        draft = await delete_draft_file(
            session,
            storage,
            principal,
            draft_id,
            path,
            expected_revision=expected_revision,
        )
        return draft.current_revision_id
    document = tomlkit.parse(source.content)
    weighted = [
        item
        for item in document.get("reward", [])
        if isinstance(item.get("weights"), Mapping) and folder.name in item["weights"]
    ]
    if not weighted:
        return expected_revision
    for item in weighted:
        weights = tomlkit.inline_table()
        weights.update({k: v for k, v in item["weights"].items() if k != folder.name})
        item["weights"] = weights
    draft = await write_draft_file(
        session,
        storage,
        principal,
        draft_id,
        path,
        tomlkit.dumps(document),
        expected_revision=expected_revision,
    )
    return draft.current_revision_id
