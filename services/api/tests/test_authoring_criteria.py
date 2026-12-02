"""RewardKit projections over immutable authoring revisions."""

from __future__ import annotations

import ast
import inspect

import pytest

from ge_api.services.authoring import (
    AuthoringConflict,
    AuthoringNotFound,
    AuthoringValidationError,
    create_or_resume_new_draft,
    read_draft_file,
    write_draft_file,
)
from ge_core.ports.identity import Principal, Role

OWNER = Principal(user_id="dev-contributor", role=Role.CONTRIBUTOR)
OTHER = Principal(user_id="dev-reviewer", role=Role.CONTRIBUTOR)


def _programmatic_literal(kind: str) -> str:
    return {
        "s": '"value"',
        "i": "1",
        "n": "1.5",
        "b": "True",
        "si": '"value"',
        "j": '{"key": [1, True]}',
        "sd": '{"type": "object"}',
        "box": "(0, 0, 10, 10)",
    }[kind.removeprefix("o")]


def test_programmatic_contract_matches_the_pinned_runtime_registry() -> None:
    import rewardkit.criteria
    from rewardkit.session import _factory_registry

    import ge_criteria
    from ge_api.services.rewardkit_calls import PROGRAMMATIC_SIGNATURES

    expected_names = set(rewardkit.criteria.__all__) | {
        name for names in ge_criteria.CRITERIA.values() for name in names
    }
    assert set(PROGRAMMATIC_SIGNATURES) == expected_names

    def contract_kind(annotation: object) -> str:
        text = str(annotation).replace("<class '", "").replace("'>", "")
        nullable = " | None" in text
        text = text.replace(" | None", "")
        kinds = {
            "str": "s",
            "builtins.str": "s",
            "int": "i",
            "builtins.int": "i",
            "float": "n",
            "builtins.float": "n",
            "bool": "b",
            "builtins.bool": "b",
            "int | str": "si",
            "str | int": "si",
            "Any": "j",
            "typing.Any": "j",
            "object": "j",
            "builtins.object": "j",
            "str | dict[str, Any]": "sd",
            "tuple[int, int, int, int]": "box",
        }
        kind = kinds[text]
        return f"o{kind}" if nullable else kind

    for function, rules in PROGRAMMATIC_SIGNATURES.items():
        runtime = list(
            inspect.signature(_factory_registry[function]).parameters.values()
        )
        runtime = runtime[1:]
        assert [parameter.name for parameter in runtime] == [
            rule.name for rule in rules
        ]
        assert [
            parameter.default is inspect.Parameter.empty for parameter in runtime
        ] == [rule.required for rule in rules]
        assert [contract_kind(parameter.annotation) for parameter in runtime] == [
            rule.kind for rule in rules
        ]


def test_every_pinned_programmatic_contract_has_a_projectable_static_call() -> None:
    from ge_api.services.rewardkit_calls import PROGRAMMATIC_SIGNATURES, project_call

    for function, signature in PROGRAMMATIC_SIGNATURES.items():
        arguments = [
            _programmatic_literal(rule.kind) for rule in signature if rule.required
        ]
        call = ast.parse(f"rk.{function}({', '.join(arguments)})").body[0]
        assert isinstance(call, ast.Expr)
        assert isinstance(call.value, ast.Call)

        projected = project_call(call.value, function)

        assert projected.function == function
        assert projected.criterion_id














































@pytest.mark.parametrize(
    "header",
    ["[[criterion]]  # first golden issue", "[[ criterion ]]"],
)
def test_a_rubric_header_with_spacing_or_a_comment_is_still_read(header: str) -> None:
    """RewardKit parses the TOML, so a commented or spaced header is still a rubric."""
    from ge_api.services.authoring_criteria import project_criteria_sources

    source = (
        f'[judge]\ntimeout = 600\n\n{header}\nname = "g01"\n'
        'description = "Finds the bug"\ntype = "binary"\n'
    )

    projection = project_criteria_sources([("tests/rubric/recall/judge.toml", source)])

    assert [(c.id, c.dimension) for c in projection.criteria] == [("g01", "recall")]


def test_a_toml_of_blank_lines_is_classified_in_linear_time() -> None:
    """The rubric marker never lets whitespace span lines, so a criteria source of many
    blank lines (up to 2 MiB each) cannot cost quadratic time."""
    import time

    from ge_api.services.authoring_criteria import project_criteria_sources

    started = time.perf_counter()
    projection = project_criteria_sources(
        [("tests/rubric/recall/judge.toml", "\n" * 40_000 + "x = 1\n")]
    )

    assert projection.criteria == ()
    assert time.perf_counter() - started < 0.5




def test_a_nested_rubric_roots_reward_toml_sets_the_aggregation() -> None:
    """`rewardkit tests/rubric` reads tests/rubric/reward.toml's one unnamed
    `[[reward]]` table (RewardKit 0.2) for its aggregation."""
    from ge_api.services.authoring_criteria import project_criteria_sources

    rubric = (
        '[judge]\ntimeout = 600\n\n[[criterion]]\nname = "g01"\n'
        'description = "Finds the bug"\ntype = "binary"\n'
    )
    projection = project_criteria_sources(
        [
            ("tests/rubric/reward.toml", '[[reward]]\naggregation = "all_pass"\n'),
            ("tests/rubric/recall/judge.toml", rubric),
        ]
    )

    assert projection.aggregation == "all_pass"


def test_a_judge_toml_typo_is_refused_like_rewardkit_refuses_it() -> None:
    """RewardKit 0.2 validates judge TOMLs strictly; an unknown key fails here too."""
    from ge_api.services.authoring import AuthoringValidationError
    from ge_api.services.authoring_criteria import project_criteria_sources

    rubric = (
        '[judge]\ntimout = 600\n\n[[criterion]]\nname = "g01"\n'
        'description = "Finds the bug"\ntype = "binary"\n'
    )
    with pytest.raises(AuthoringValidationError):
        project_criteria_sources([("tests/rubric/recall/judge.toml", rubric)])


def test_a_judge_toml_kebab_case_aggregation_is_read() -> None:
    """A judge TOML's `[scoring]` takes RewardKit 0.2's kebab-case spelling too."""
    from ge_api.services.authoring_criteria import project_criteria_sources

    rubric = (
        '[judge]\ntimeout = 600\n\n[[criterion]]\nname = "g01"\n'
        'description = "Finds the bug"\ntype = "binary"\n\n'
        '[scoring]\naggregation = "all-pass"\n'
    )
    projection = project_criteria_sources([("tests/rubric/recall/judge.toml", rubric)])

    assert [item.dimension for item in projection.criteria] == ["recall"]
    assert [item.config["aggregation"] for item in projection.criteria] == ["all_pass"]


def test_a_reward_toml_holding_a_judge_is_read_as_a_judge() -> None:
    """RewardKit validates a TOML with `[judge]` or `[[criterion]]` as a judge first,
    whatever its name, so a judge saved as reward.toml is not refused as a reward."""
    from ge_api.services.authoring_criteria import project_criteria_sources

    rubric = (
        '[judge]\ntimeout = 600\n\n[[criterion]]\nname = "g01"\n'
        'description = "Finds the bug"\ntype = "binary"\n'
    )
    projection = project_criteria_sources([("tests/quality/reward.toml", rubric)])

    assert [item.id for item in projection.criteria] == ["g01"]


def test_a_nested_reward_toml_is_validated_too() -> None:
    """RewardKit reads every folder's reward.toml, so a removed key in a nested one
    is refused even when the root reward.toml is valid."""
    from ge_api.services.authoring import AuthoringValidationError
    from ge_api.services.authoring_criteria import project_criteria_sources

    with pytest.raises(AuthoringValidationError):
        project_criteria_sources(
            [
                ("tests/reward.toml", '[[reward]]\nname = "overall"\n'),
                ("tests/quality/reward.toml", "weight = 2.0\n"),
                (
                    "tests/quality/files.py",
                    'import rewardkit as rk\nrk.file_exists("a")\n',
                ),
            ]
        )


def test_rewardkit_kebab_case_aggregations_are_read() -> None:
    """RewardKit 0.2 spells aggregations in kebab case; snake case still works."""
    from ge_api.services.authoring_criteria import project_criteria_sources

    nested = project_criteria_sources(
        [("tests/reward.toml", '[[reward]]\naggregation = "all-pass"\n')]
    )
    named = project_criteria_sources(
        [
            (
                "tests/reward.toml",
                '[[reward]]\nname = "reward"\naggregation = "required-pass"\n',
            )
        ]
    )

    assert nested.aggregation == "all_pass"
    assert named.aggregation == "required_pass"




@pytest.mark.parametrize(
    ("path", "refused"),
    [("tests/reward/reward.toml", True), ("tests/quality/reward.toml", False)],
)
def test_a_reward_folder_names_the_reward_dimension(path: str, refused: bool) -> None:
    """RewardKit names a folder's one unnamed output after it, so a strict aggregation
    in `tests/reward/` is `reward` and is refused, while `tests/quality/` is not."""
    from ge_api.services.authoring_criteria import reward_mean_refusal

    refusal = reward_mean_refusal(path, '[[reward]]\naggregation = "all_pass"\n')

    assert (refusal is not None) is refused


def test_reward_toml_per_file_scoring_leaves_the_dimension_aggregation() -> None:
    """RewardKit 0.2's `[scoring.<file>]` scores one criteria file, not the folder."""
    from ge_api.services.authoring_criteria import project_criteria_sources

    projection = project_criteria_sources(
        [("tests/reward.toml", '[scoring.files]\naggregation = "all_pass"\n')]
    )

    assert projection.aggregation == "weighted_mean"


def test_the_removed_directory_wide_scoring_table_is_refused() -> None:
    """RewardKit 0.2 fails `[scoring] aggregation = ...` in reward.toml at discovery,
    so the editor refuses it too instead of showing it as valid."""
    from ge_api.services.authoring import AuthoringValidationError
    from ge_api.services.authoring_criteria import project_criteria_sources

    with pytest.raises(AuthoringValidationError):
        project_criteria_sources(
            [("tests/reward.toml", '[scoring]\naggregation = "all_pass"\n')]
        )


@pytest.mark.parametrize("source", ["weight = 2.0\n", '"$checks" = ["files"]\n'])
def test_the_other_removed_directory_wide_keys_are_refused(source: str) -> None:
    """RewardKit 0.2's reward.toml model forbids unknown keys: a leftover `weight`
    or `$checks` fails at discovery, so the editor refuses it too."""
    from ge_api.services.authoring import AuthoringValidationError
    from ge_api.services.authoring_criteria import project_criteria_sources

    with pytest.raises(AuthoringValidationError):
        project_criteria_sources([("tests/reward.toml", source)])


def test_a_crlf_rubric_is_listed_and_split_by_the_editor() -> None:
    """A rubric saved with Windows line endings is parsed like any other, and the
    editor's header split still finds each criterion."""
    from ge_api.services.authoring_criteria import (
        _judge_block,
        project_criteria_sources,
    )

    source = (
        '[judge]\r\ntimeout = 600\r\n\r\n[[criterion]]\r\nname = "g01"\r\n'
        'description = "First"\r\n\r\n[[criterion]]  # second\r\nname = "g02"\r\n'
        'description = "Second"\r\n'
    )

    projection = project_criteria_sources([("tests/rubric/recall/judge.toml", source)])
    start, end = _judge_block(source, "g01")

    assert [c.id for c in projection.criteria] == ["g01", "g02"]
    assert "g02" not in source[start:end]


def test_two_steps_may_reuse_a_criterion_name() -> None:
    """RewardKit grades each step's rubric separately, so a name repeated across steps
    is two criteria, each under its own step dimension."""
    from ge_api.services.authoring_criteria import project_criteria_sources

    rubric = (
        '[judge]\ntimeout = 600\n\n[[criterion]]\nname = "g01"\n'
        'description = "Finds the bug"\ntype = "binary"\n'
    )
    projection = project_criteria_sources(
        [
            ("steps/review/tests/recall/judge.toml", rubric),
            ("steps/validator/tests/recall/judge.toml", rubric),
        ]
    )

    assert [(c.id, c.dimension) for c in projection.criteria] == [
        ("g01", "review/recall"),
        ("g01", "validator/recall"),
    ]


def test_an_edit_by_an_id_two_steps_share_is_refused() -> None:
    """An edit names a criterion by id alone, so one shared by two steps is refused
    rather than applied to whichever step comes first."""
    from ge_api.services.authoring_criteria import (
        _one_criterion,
        project_criteria_sources,
    )

    rubric = (
        '[judge]\ntimeout = 600\n\n[[criterion]]\nname = "g01"\n'
        'description = "Finds the bug"\ntype = "binary"\n'
    )
    projection = project_criteria_sources(
        [
            ("steps/review/tests/recall/judge.toml", rubric),
            ("steps/validator/tests/recall/judge.toml", rubric),
        ]
    )

    with pytest.raises(AuthoringValidationError, match="more than one step"):
        _one_criterion(projection.criteria, "g01")






