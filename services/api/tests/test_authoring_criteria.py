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


async def test_current_draft_projects_programmatic_rewardkit_without_execution(
    session, users, bundle_storage
) -> None:
    from ge_api.services.authoring_criteria import read_draft_criteria

    draft = await create_or_resume_new_draft(
        session,
        bundle_storage,
        OWNER,
        org="acme",
        name="projected-criteria",
    )

    projection = await read_draft_criteria(
        session,
        bundle_storage,
        OWNER,
        draft.draft_id,
    )

    assert projection.revision_id == draft.current_revision_id
    assert projection.aggregation == "weighted_mean"
    assert [criterion.id for criterion in projection.criteria] == [
        "file_exists:output.txt"
    ]
    criterion = projection.criteria[0]
    assert criterion.kind == "programmatic"
    assert criterion.path == "tests/criteria.py"
    assert criterion.dimension == "reward"
    assert criterion.function == "rk.file_exists"
    assert criterion.statement == "rk.file_exists (output.txt)"
    assert criterion.config == {"path": "output.txt"}
    assert criterion.weight == 1.0


async def test_current_draft_combines_canonical_judge_and_programmatic_criteria(
    session, users, bundle_storage
) -> None:
    from ge_api.services.authoring_criteria import read_draft_criteria

    draft = await create_or_resume_new_draft(
        session,
        bundle_storage,
        OWNER,
        org="acme",
        name="mixed-criteria",
    )
    updated = await write_draft_file(
        session,
        bundle_storage,
        OWNER,
        draft.draft_id,
        "tests/accuracy/rubric.toml",
        """[judge]
judge = "claude-code"
model = "claude-sonnet-4-6"
mode = "batched"

[scoring]
aggregation = "weighted_mean"

[[criterion]]
id = "accurate"
name = "accurate"
description = "Answer is accurate"
type = "binary"
weight = 2.0
files = ["report.md"]
""",
        expected_revision=draft.current_revision_id,
    )

    projection = await read_draft_criteria(
        session,
        bundle_storage,
        OWNER,
        draft.draft_id,
    )

    assert projection.revision_id == updated.current_revision_id
    assert [criterion.id for criterion in projection.criteria] == ["accurate"]
    criterion = projection.criteria[0]
    assert criterion.statement == "Answer is accurate"
    assert criterion.kind == "judge"
    assert criterion.weight == 2.0
    assert criterion.path == "tests/accuracy/rubric.toml"
    assert criterion.dimension == "accuracy"
    assert criterion.function == "rk.llm_judge"
    assert criterion.config == {
        "aggregation": "weighted_mean",
        "mode": "batched",
        "model": "claude-sonnet-4-6",
    }
    assert criterion.rubric.type == "binary"
    assert criterion.rubric.judge == "claude-code"
    assert criterion.rubric.prompt == "Answer is accurate"
    assert criterion.rubric.files == ("report.md",)


async def test_dynamic_programmatic_source_fails_closed_without_execution_or_leakage(
    session, users, bundle_storage
) -> None:
    from ge_api.services.authoring_criteria import read_draft_criteria

    draft = await create_or_resume_new_draft(
        session,
        bundle_storage,
        OWNER,
        org="acme",
        name="dynamic-criteria",
    )
    updated = await write_draft_file(
        session,
        bundle_storage,
        OWNER,
        draft.draft_id,
        "tests/criteria.py",
        """import rewardkit as rk

raise RuntimeError("credential-shaped-private-value")
rk.file_exists(load_private_path())
""",
        expected_revision=draft.current_revision_id,
    )

    with pytest.raises(AuthoringValidationError) as caught:
        await read_draft_criteria(
            session,
            bundle_storage,
            OWNER,
            draft.draft_id,
        )

    assert str(caught.value) == "criteria projection is invalid"
    assert "credential-shaped-private-value" not in repr(caught.value)
    assert updated.current_revision_id != draft.current_revision_id


@pytest.mark.parametrize(
    "source",
    [
        "from rewardkit.criteria import file_exists\nfile_exists('output.txt')\n",
        "import rewardkit.unsupported as rk\nrk.file_exists('output.txt')\n",
    ],
)
async def test_unsupported_rewardkit_import_forms_fail_closed(
    session, users, bundle_storage, source: str
) -> None:
    from ge_api.services.authoring_criteria import read_draft_criteria

    draft = await create_or_resume_new_draft(
        session,
        bundle_storage,
        OWNER,
        org="acme",
        name=f"unsupported-import-{abs(hash(source))}",
    )
    await write_draft_file(
        session,
        bundle_storage,
        OWNER,
        draft.draft_id,
        "tests/criteria.py",
        source,
        expected_revision=draft.current_revision_id,
    )
    with pytest.raises(
        AuthoringValidationError, match="criteria projection is invalid"
    ):
        await read_draft_criteria(session, bundle_storage, OWNER, draft.draft_id)


async def test_judge_criterion_update_appends_one_revision_and_preserves_neighbors(
    session, users, bundle_storage
) -> None:
    from ge_api.services.authoring_criteria import (
        read_draft_criteria,
        update_draft_criterion,
    )

    draft = await create_or_resume_new_draft(
        session,
        bundle_storage,
        OWNER,
        org="acme",
        name="update-judge",
    )
    seeded = await write_draft_file(
        session,
        bundle_storage,
        OWNER,
        draft.draft_id,
        "tests/accuracy/rubric.toml",
        '''[judge]
judge = "claude-code"

[[criterion]]
id = "first"
description = """First
weight = preserved text
statement"""

# Preserve this neighbor comment exactly.
[[criterion]]
id = "second"
description = "Second statement"
weight = 4.0
''',
        expected_revision=draft.current_revision_id,
    )

    weighted = await update_draft_criterion(
        session,
        bundle_storage,
        OWNER,
        draft.draft_id,
        "first",
        expected_revision=seeded.current_revision_id,
        weight=3.5,
    )
    assert weighted.criteria[0].statement == "First\nweight = preserved text\nstatement"
    assert weighted.criteria[0].weight == 3.5

    projection = await update_draft_criterion(
        session,
        bundle_storage,
        OWNER,
        draft.draft_id,
        "first",
        expected_revision=weighted.revision_id,
        statement="Résumé quality 😀",
    )

    assert projection.revision_id != seeded.current_revision_id
    first, second = projection.criteria
    assert (first.id, first.statement, first.weight) == (
        "first",
        "Résumé quality 😀",
        3.5,
    )
    assert (second.id, second.statement, second.weight) == (
        "second",
        "Second statement",
        4.0,
    )
    source = await read_draft_file(
        session,
        bundle_storage,
        OWNER,
        draft.draft_id,
        "tests/accuracy/rubric.toml",
    )
    assert "# Preserve this neighbor comment exactly.\n[[criterion]]" in source.content
    assert source.content.count("[[criterion]]") == 2

    with pytest.raises(AuthoringValidationError, match="rubric update is invalid"):
        await update_draft_criterion(
            session,
            bundle_storage,
            OWNER,
            draft.draft_id,
            "first",
            expected_revision=projection.revision_id,
            statement="invalid\x7fstatement",
        )
    current = await read_draft_criteria(session, bundle_storage, OWNER, draft.draft_id)
    assert current.revision_id == projection.revision_id


async def test_programmatic_weight_update_rewrites_only_the_selected_static_call(
    session, users, bundle_storage
) -> None:
    from ge_api.services.authoring_criteria import update_draft_criterion

    draft = await create_or_resume_new_draft(
        session,
        bundle_storage,
        OWNER,
        org="acme",
        name="update-programmatic",
    )
    source = """import rewardkit as rk

NOTE = "line\u2028separator"

# Keep this authored explanation.
rk.file_exists("output.txt", name="output", weight=1.0)
rk.file_not_exists("forbidden.txt", name="forbidden")
"""
    seeded = await write_draft_file(
        session,
        bundle_storage,
        OWNER,
        draft.draft_id,
        "tests/criteria.py",
        source,
        expected_revision=draft.current_revision_id,
    )

    projection = await update_draft_criterion(
        session,
        bundle_storage,
        OWNER,
        draft.draft_id,
        "output",
        expected_revision=seeded.current_revision_id,
        weight=2.5,
    )

    output = next(item for item in projection.criteria if item.id == "output")
    forbidden = next(item for item in projection.criteria if item.id == "forbidden")
    assert output.weight == 2.5
    assert output.config == {"path": "output.txt"}
    assert forbidden.weight == 1.0
    updated = await read_draft_file(
        session,
        bundle_storage,
        OWNER,
        draft.draft_id,
        "tests/criteria.py",
    )
    assert updated.content == source.replace("weight=1.0", "weight=2.5")


async def test_programmatic_weight_update_preserves_a_trailing_comma(
    session, users, bundle_storage
) -> None:
    from ge_api.services.authoring_criteria import update_draft_criterion

    draft = await create_or_resume_new_draft(
        session,
        bundle_storage,
        OWNER,
        org="acme",
        name="update-programmatic-trailing-comma",
    )
    seeded = await write_draft_file(
        session,
        bundle_storage,
        OWNER,
        draft.draft_id,
        "tests/criteria.py",
        """import rewardkit as rk

rk.file_exists(
    "output.txt",
    name="output",  # Preserve this comment.
)
""",
        expected_revision=draft.current_revision_id,
    )

    projection = await update_draft_criterion(
        session,
        bundle_storage,
        OWNER,
        draft.draft_id,
        "output",
        expected_revision=seeded.current_revision_id,
        weight=2.5,
    )

    assert projection.criteria[0].weight == 2.5
    updated = await read_draft_file(
        session,
        bundle_storage,
        OWNER,
        draft.draft_id,
        "tests/criteria.py",
    )
    assert ",, weight" not in updated.content
    assert 'name="output", weight=2.5,  # Preserve this comment.\n)' in updated.content


async def test_removing_the_last_judge_criterion_removes_its_canonical_file(
    session, users, bundle_storage
) -> None:
    from ge_api.services.authoring_criteria import remove_draft_criterion

    draft = await create_or_resume_new_draft(
        session,
        bundle_storage,
        OWNER,
        org="acme",
        name="remove-judge",
    )
    seeded = await write_draft_file(
        session,
        bundle_storage,
        OWNER,
        draft.draft_id,
        "tests/accuracy/rubric.toml",
        """[judge]
judge = "claude-code"

[[criterion]]
id = "only"
description = "Only criterion"
""",
        expected_revision=draft.current_revision_id,
    )

    projection = await remove_draft_criterion(
        session,
        bundle_storage,
        OWNER,
        draft.draft_id,
        "only",
        expected_revision=seeded.current_revision_id,
    )

    assert projection.revision_id != seeded.current_revision_id
    assert [item.id for item in projection.criteria] == ["file_exists:output.txt"]
    with pytest.raises(AuthoringNotFound):
        await read_draft_file(
            session,
            bundle_storage,
            OWNER,
            draft.draft_id,
            "tests/accuracy/rubric.toml",
        )


async def test_removing_a_dimensions_last_criterion_drops_its_reward_weight(
    session, users, bundle_storage
) -> None:
    """Deleting a weighted dimension's last file takes its weight from the parent
    reward.toml, which Reward Kit would otherwise refuse as an unknown input."""
    from ge_api.services.authoring_criteria import remove_draft_criterion

    draft = await create_or_resume_new_draft(
        session, bundle_storage, OWNER, org="acme", name="remove-dimension"
    )
    revision = draft.current_revision_id
    judge = (
        '[judge]\nsamples = 3\n\n[[criterion]]\nname = "{name}"\n'
        'description = "{name}"\ntype = "binary"\n{negate}weight = 1.0\n'
    )
    root = '# Root.\n[[reward]]\nname = "reward"\naggregation = "weighted-mean"\n'
    files = {
        "tests/rubric/reward.toml": root
        + "weights = { quality = 0.5, hazards = 1.0 }\n",
        "tests/rubric/quality/judge.toml": judge.format(name="sound", negate=""),
        "tests/rubric/hazards/judge.toml": judge.format(
            name="leak", negate="negate = true\n"
        ),
    }
    for path, content in files.items():
        revision = (
            await write_draft_file(
                session, bundle_storage, OWNER, draft.draft_id, path, content,
                expected_revision=revision,
            )
        ).current_revision_id  # fmt: skip

    projection = await remove_draft_criterion(
        session,
        bundle_storage,
        OWNER,
        draft.draft_id,
        "leak",
        expected_revision=revision,
    )

    reward = await read_draft_file(
        session, bundle_storage, OWNER, draft.draft_id, "tests/rubric/reward.toml"
    )
    assert reward.content == root + "weights = {quality = 0.5}\n"
    assert [item.id for item in projection.criteria if item.kind == "judge"] == [
        "sound"
    ]
    with pytest.raises(AuthoringNotFound):
        await read_draft_file(
            session,
            bundle_storage,
            OWNER,
            draft.draft_id,
            "tests/rubric/hazards/judge.toml",
        )


async def test_removing_a_reward_tomls_last_input_removes_the_reward_toml(
    session, users, bundle_storage
) -> None:
    """With nothing left to aggregate, the parent reward.toml goes too, since Reward
    Kit refuses a [[reward]] over a folder with no scoring inputs."""
    from ge_api.services.authoring_criteria import remove_draft_criterion

    draft = await create_or_resume_new_draft(
        session, bundle_storage, OWNER, org="acme", name="remove-last-input"
    )
    revision = draft.current_revision_id
    files = {
        "tests/rubric/reward.toml": '[[reward]]\nname = "reward"\n'
        'aggregation = "weighted-mean"\nweights = { hazards = 1.0 }\n',
        "tests/rubric/hazards/judge.toml": '[judge]\n\n[[criterion]]\nname = "leak"\n'
        'description = "leak"\ntype = "binary"\nnegate = true\nweight = 1.0\n',
    }
    for path, content in files.items():
        revision = (
            await write_draft_file(
                session, bundle_storage, OWNER, draft.draft_id, path, content,
                expected_revision=revision,
            )
        ).current_revision_id  # fmt: skip

    projection = await remove_draft_criterion(
        session,
        bundle_storage,
        OWNER,
        draft.draft_id,
        "leak",
        expected_revision=revision,
    )

    assert not [item for item in projection.criteria if item.kind == "judge"]
    for path in files:
        with pytest.raises(AuthoringNotFound):
            await read_draft_file(session, bundle_storage, OWNER, draft.draft_id, path)


async def test_removing_a_nested_folders_last_input_cleans_every_ancestor(
    session, users, bundle_storage
) -> None:
    """An emptied folder loses its reward.toml, and its own weight in the next
    reward.toml up, until a folder that still has scoring inputs."""
    from ge_api.services.authoring_criteria import remove_draft_criterion

    draft = await create_or_resume_new_draft(
        session, bundle_storage, OWNER, org="acme", name="remove-nested"
    )
    revision = draft.current_revision_id
    root = '[[reward]]\nname = "reward"\naggregation = "weighted-mean"\n'
    judge = (
        '[judge]\n\n[[criterion]]\nname = "{name}"\ndescription = "{name}"\n'
        'type = "binary"\nweight = 1.0\n'
    )
    files = {
        "tests/reward.toml": root + "weights = { rubric = 1.0, other = 1.0 }\n",
        "tests/other/judge.toml": judge.format(name="kept"),
        "tests/rubric/reward.toml": root + "weights = { hazards = 1.0 }\n",
        "tests/rubric/hazards/judge.toml": judge.format(name="leak"),
    }
    for path, content in files.items():
        revision = (
            await write_draft_file(
                session, bundle_storage, OWNER, draft.draft_id, path, content,
                expected_revision=revision,
            )
        ).current_revision_id  # fmt: skip

    await remove_draft_criterion(
        session,
        bundle_storage,
        OWNER,
        draft.draft_id,
        "leak",
        expected_revision=revision,
    )

    top = await read_draft_file(
        session, bundle_storage, OWNER, draft.draft_id, "tests/reward.toml"
    )
    assert top.content == root + "weights = {other = 1.0}\n"
    for path in ("tests/rubric/reward.toml", "tests/rubric/hazards/judge.toml"):
        with pytest.raises(AuthoringNotFound):
            await read_draft_file(session, bundle_storage, OWNER, draft.draft_id, path)


async def test_a_dimension_named_tests_still_loses_its_weight(
    session, users, bundle_storage
) -> None:
    """The cleanup stops at the owning tests/ folder, not at any folder of that name."""
    from ge_api.services.authoring_criteria import remove_draft_criterion

    draft = await create_or_resume_new_draft(
        session, bundle_storage, OWNER, org="acme", name="remove-named-tests"
    )
    revision = draft.current_revision_id
    root = '[[reward]]\nname = "reward"\naggregation = "weighted-mean"\n'
    judge = (
        '[judge]\n\n[[criterion]]\nname = "{name}"\ndescription = "{name}"\n'
        'type = "binary"\nweight = 1.0\n'
    )
    files = {
        "tests/reward.toml": root + "weights = { tests = 1.0, other = 1.0 }\n",
        "tests/other/judge.toml": judge.format(name="kept"),
        "tests/tests/judge.toml": judge.format(name="leak"),
    }
    for path, content in files.items():
        revision = (
            await write_draft_file(
                session, bundle_storage, OWNER, draft.draft_id, path, content,
                expected_revision=revision,
            )
        ).current_revision_id  # fmt: skip

    await remove_draft_criterion(
        session,
        bundle_storage,
        OWNER,
        draft.draft_id,
        "leak",
        expected_revision=revision,
    )

    top = await read_draft_file(
        session, bundle_storage, OWNER, draft.draft_id, "tests/reward.toml"
    )
    assert top.content == root + "weights = {other = 1.0}\n"


async def test_removing_one_shared_rubric_criterion_preserves_the_neighbor_block(
    session, users, bundle_storage
) -> None:
    from ge_api.services.authoring_criteria import remove_draft_criterion

    draft = await create_or_resume_new_draft(
        session,
        bundle_storage,
        OWNER,
        org="acme",
        name="remove-shared-judge",
    )
    seeded = await write_draft_file(
        session,
        bundle_storage,
        OWNER,
        draft.draft_id,
        "tests/accuracy/rubric.toml",
        """[judge]
judge = "claude-code"

[[criterion]]
id = "remove-me"
description = "Remove me"

# This comment belongs to the retained criterion.
[[criterion]]
id = "keep-me"
description = "Keep me"

[scoring]
aggregation = "all_pass"
""",
        expected_revision=draft.current_revision_id,
    )

    projection = await remove_draft_criterion(
        session,
        bundle_storage,
        OWNER,
        draft.draft_id,
        "keep-me",
        expected_revision=seeded.current_revision_id,
    )

    assert [item.id for item in projection.criteria] == ["remove-me"]
    source = await read_draft_file(
        session,
        bundle_storage,
        OWNER,
        draft.draft_id,
        "tests/accuracy/rubric.toml",
    )
    assert "keep-me" not in source.content
    assert '[scoring]\naggregation = "all_pass"' in source.content
    assert "# This comment belongs to the retained criterion." in source.content
    assert source.content.count("[[criterion]]") == 1


async def test_removing_programmatic_criterion_preserves_neighboring_source_exactly(
    session, users, bundle_storage
) -> None:
    from ge_api.services.authoring_criteria import remove_draft_criterion

    draft = await create_or_resume_new_draft(
        session,
        bundle_storage,
        OWNER,
        org="acme",
        name="remove-programmatic",
    )
    source = """import rewardkit as rk

NOTE = "line\u2028separator"

# Remove only the next expression.
rk.file_exists("remove.txt", name="remove-me")

# Retain this comment and expression.
rk.file_not_exists("keep.txt", name="keep-me")
"""
    seeded = await write_draft_file(
        session,
        bundle_storage,
        OWNER,
        draft.draft_id,
        "tests/criteria.py",
        source,
        expected_revision=draft.current_revision_id,
    )

    projection = await remove_draft_criterion(
        session,
        bundle_storage,
        OWNER,
        draft.draft_id,
        "remove-me",
        expected_revision=seeded.current_revision_id,
    )

    assert [item.id for item in projection.criteria] == ["keep-me"]
    updated = await read_draft_file(
        session,
        bundle_storage,
        OWNER,
        draft.draft_id,
        "tests/criteria.py",
    )
    assert updated.content == source.replace(
        'rk.file_exists("remove.txt", name="remove-me")\n', ""
    )


async def test_projection_matches_rewardkit_flat_or_dimensional_discovery(
    session, users, bundle_storage
) -> None:
    from ge_api.services.authoring_criteria import read_draft_criteria

    draft = await create_or_resume_new_draft(
        session,
        bundle_storage,
        OWNER,
        org="acme",
        name="discovery-shape",
    )
    current = draft
    for path, target in (
        ("tests/root_extra.py", "ignored-root.txt"),
        ("tests/quality/criteria.py", "dimension.txt"),
        ("tests/quality/deep/criteria.py", "ignored-deep.txt"),
    ):
        current = await write_draft_file(
            session,
            bundle_storage,
            OWNER,
            draft.draft_id,
            path,
            f'import rewardkit as rk\nrk.file_exists("{target}")\n',
            expected_revision=current.current_revision_id,
        )

    projection = await read_draft_criteria(
        session,
        bundle_storage,
        OWNER,
        draft.draft_id,
    )

    assert projection.revision_id == current.current_revision_id
    assert [item.id for item in projection.criteria] == ["file_exists:dimension.txt"]
    assert projection.criteria[0].path == "tests/quality/criteria.py"
    assert projection.criteria[0].dimension == "quality"


async def test_projection_reads_the_canonical_top_level_reward_aggregation(
    session, users, bundle_storage
) -> None:
    from ge_api.services.authoring_criteria import read_draft_criteria

    draft = await create_or_resume_new_draft(
        session,
        bundle_storage,
        OWNER,
        org="acme",
        name="reward-aggregation",
    )
    updated = await write_draft_file(
        session,
        bundle_storage,
        OWNER,
        draft.draft_id,
        "tests/reward.toml",
        """[[reward]]
name = "resolved"
aggregation = "all_pass"
""",
        expected_revision=draft.current_revision_id,
    )

    projection = await read_draft_criteria(
        session,
        bundle_storage,
        OWNER,
        draft.draft_id,
    )

    assert projection.revision_id == updated.current_revision_id
    assert projection.aggregation == "all_pass"
    assert [item.id for item in projection.criteria] == ["file_exists:output.txt"]


async def test_duplicate_criterion_ids_across_dimensions_fail_closed(
    session, users, bundle_storage
) -> None:
    from ge_api.services.authoring_criteria import read_draft_criteria

    draft = await create_or_resume_new_draft(
        session,
        bundle_storage,
        OWNER,
        org="acme",
        name="duplicate-criteria",
    )
    current = draft
    for dimension in ("accuracy", "style"):
        current = await write_draft_file(
            session,
            bundle_storage,
            OWNER,
            draft.draft_id,
            f"tests/{dimension}/rubric.toml",
            f"""[judge]
judge = "claude-code"

[[criterion]]
id = "duplicate"
description = "{dimension}"
""",
            expected_revision=current.current_revision_id,
        )

    with pytest.raises(AuthoringValidationError) as caught:
        await read_draft_criteria(
            session,
            bundle_storage,
            OWNER,
            draft.draft_id,
        )

    assert str(caught.value) == "criteria projection is invalid"


async def test_custom_rewardkit_criterion_definition_and_call_are_projected_statically(
    session, users, bundle_storage
) -> None:
    from ge_api.services.authoring_criteria import read_draft_criteria

    draft = await create_or_resume_new_draft(
        session,
        bundle_storage,
        OWNER,
        org="acme",
        name="custom-criterion",
    )
    await write_draft_file(
        session,
        bundle_storage,
        OWNER,
        draft.draft_id,
        "tests/criteria.py",
        """from pathlib import Path
import rewardkit as rk

@rk.criterion(description="{path} contains {text}", shared=True)
def contains(workspace: Path, path: str, text: str = "ready") -> bool:
    return text in (workspace / path).read_text()

contains("report.md", name="custom-output", weight=2.0)
contains("summary.md")
""",
        expected_revision=draft.current_revision_id,
    )

    projection = await read_draft_criteria(
        session, bundle_storage, OWNER, draft.draft_id
    )

    assert len(projection.criteria) == 2
    criterion, automatic = projection.criteria
    assert criterion.id == "custom-output"
    assert criterion.statement == "report.md contains ready"
    assert criterion.function == "custom.contains"
    assert criterion.config == {"path": "report.md", "text": "ready"}
    assert criterion.weight == 2.0
    assert criterion.shared is True
    assert automatic.id == "contains:summary.md"
    assert automatic.config == {"path": "summary.md", "text": "ready"}


async def test_removing_auto_registered_custom_criterion_removes_its_decorator(
    session, users, bundle_storage
) -> None:
    from ge_api.services.authoring_criteria import remove_draft_criterion

    draft = await create_or_resume_new_draft(
        session, bundle_storage, OWNER, org="acme", name="remove-auto-custom"
    )
    source = """import rewardkit as rk

@rk.criterion(description="Auto custom")
def auto_custom(workspace):
    return True

# Keep this neighbor.
rk.file_exists("output.txt", name="keep")
"""
    seeded = await write_draft_file(
        session,
        bundle_storage,
        OWNER,
        draft.draft_id,
        "tests/criteria.py",
        source,
        expected_revision=draft.current_revision_id,
    )

    projection = await remove_draft_criterion(
        session,
        bundle_storage,
        OWNER,
        draft.draft_id,
        "auto_custom",
        expected_revision=seeded.current_revision_id,
    )

    assert [criterion.id for criterion in projection.criteria] == ["keep"]
    updated = await read_draft_file(
        session, bundle_storage, OWNER, draft.draft_id, "tests/criteria.py"
    )
    assert "@rk.criterion" not in updated.content
    assert "def auto_custom" not in updated.content
    assert '# Keep this neighbor.\nrk.file_exists("output.txt", name="keep")' in (
        updated.content
    )


@pytest.mark.parametrize(
    "rubric",
    [
        """[judge]
judge = "openai/gpt-5"
mode = "batched"
[[criterion]]
id = "files"
description = "Uses files"
files = ["report.md"]
""",
        """[judge]
judge = "claude-code"
[scoring]
aggregation = "required_pass"
[[criterion]]
id = "optional"
description = "Optional"
optional = true
""",
    ],
)
async def test_runtime_invalid_judge_combinations_fail_before_harbor(
    session, users, bundle_storage, rubric: str
) -> None:
    from ge_api.services.authoring_criteria import read_draft_criteria

    draft = await create_or_resume_new_draft(
        session,
        bundle_storage,
        OWNER,
        org="acme",
        name=f"invalid-rubric-{abs(hash(rubric))}",
    )
    await write_draft_file(
        session,
        bundle_storage,
        OWNER,
        draft.draft_id,
        "tests/quality/rubric.toml",
        rubric,
        expected_revision=draft.current_revision_id,
    )

    with pytest.raises(
        AuthoringValidationError, match="criteria projection is invalid"
    ):
        await read_draft_criteria(session, bundle_storage, OWNER, draft.draft_id)


async def test_criteria_reads_are_private_and_mutations_keep_the_revision_fence(
    session, users, bundle_storage
) -> None:
    from ge_api.services.authoring_criteria import (
        read_draft_criteria,
        update_draft_criterion,
    )

    draft = await create_or_resume_new_draft(
        session,
        bundle_storage,
        OWNER,
        org="acme",
        name="private-stale-criteria",
    )
    with pytest.raises(AuthoringNotFound):
        await read_draft_criteria(session, bundle_storage, OTHER, draft.draft_id)

    advanced = await write_draft_file(
        session,
        bundle_storage,
        OWNER,
        draft.draft_id,
        "instruction.md",
        "advanced\n",
        expected_revision=draft.current_revision_id,
    )
    with pytest.raises(AuthoringConflict) as caught:
        await update_draft_criterion(
            session,
            bundle_storage,
            OWNER,
            draft.draft_id,
            "file_exists:output.txt",
            expected_revision=draft.current_revision_id,
            weight=2.0,
        )
    assert caught.value.current_revision_id == advanced.current_revision_id


async def test_a_judge_rubric_in_a_nested_rubric_folder_can_be_written_and_listed(
    session, users, bundle_storage
) -> None:
    """The editor writes the rubric layouts the criteria panel reads, so a criterion it
    lists at `tests/rubric/recall/judge.toml` can be edited, one TOML per folder."""
    from ge_api.services.authoring_criteria import read_draft_criteria

    draft = await create_or_resume_new_draft(
        session, bundle_storage, OWNER, org="acme", name="rubric-folder"
    )
    await write_draft_file(
        session,
        bundle_storage,
        OWNER,
        draft.draft_id,
        "tests/rubric/recall/judge.toml",
        """[judge]
timeout = 600

[[criterion]]
name = "pr-720-g01"
description = "Empty mirror list passes installation"
type = "binary"
weight = 1.0
""",
        expected_revision=draft.current_revision_id,
    )

    projection = await read_draft_criteria(
        session, bundle_storage, OWNER, draft.draft_id
    )

    assert [(c.id, c.dimension) for c in projection.criteria] == [
        ("pr-720-g01", "recall")
    ]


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


async def test_removing_a_criterion_beside_a_commented_header_keeps_the_neighbour(
    session, users, bundle_storage
) -> None:
    """The editor splits criteria with the header the panel reads, so removing one never
    swallows a neighbour whose header carries a comment."""
    from ge_api.services.authoring_criteria import (
        read_draft_criteria,
        remove_draft_criterion,
    )

    draft = await create_or_resume_new_draft(
        session, bundle_storage, OWNER, org="acme", name="commented-headers"
    )
    written = await write_draft_file(
        session,
        bundle_storage,
        OWNER,
        draft.draft_id,
        "tests/rubric/recall/judge.toml",
        """[judge]
timeout = 600

[[criterion]]
name = "g01"
description = "First issue"
type = "binary"

[[criterion]]  # the second golden issue
name = "g02"
description = "Second issue"
type = "binary"
""",
        expected_revision=draft.current_revision_id,
    )

    await remove_draft_criterion(
        session,
        bundle_storage,
        OWNER,
        draft.draft_id,
        "g01",
        expected_revision=written.current_revision_id,
    )
    projection = await read_draft_criteria(
        session, bundle_storage, OWNER, draft.draft_id
    )

    assert [c.id for c in projection.criteria] == ["g02"]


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
    "aggregation", ["all_pass", "all-pass", "threshold", "any_pass"]
)
@pytest.mark.parametrize(
    "document",
    [
        '[[reward]]\naggregation = "{}"\n',
        '[[reward]]\nname = "reward"\naggregation = "{}"\n',
    ],
)
async def test_the_editor_refuses_a_strict_aggregation_on_reward(
    session, users, bundle_storage, aggregation, document
) -> None:
    """`reward` is a mean, so the editor refuses writing a strict one; stored tasks that
    hold one (apex's `threshold`) still project, as the kebab-case test reads."""
    from ge_api.services.authoring import AuthoringValidationError

    draft = await create_or_resume_new_draft(
        session, bundle_storage, OWNER, org="acme", name="strict-reward"
    )
    with pytest.raises(AuthoringValidationError, match="reward is a mean"):
        await write_draft_file(
            session,
            bundle_storage,
            OWNER,
            draft.draft_id,
            "tests/reward.toml",
            document.format(aggregation),
            expected_revision=draft.current_revision_id,
        )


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


@pytest.mark.parametrize("action", ["update", "remove"])
async def test_native_criteria_refuse_structured_edits(
    session, bundle_storage, users, action
):
    """Native rubric statements cannot be rewritten through RewardKit editors."""
    from ge_api.services.authoring_criteria import (
        remove_draft_criterion,
        update_draft_criterion,
    )

    draft = await create_or_resume_new_draft(
        session, bundle_storage, OWNER, org="acme", name="native-readonly"
    )
    written = await write_draft_file(
        session,
        bundle_storage,
        OWNER,
        draft.draft_id,
        "tests/grading_config.json",
        '{"verifiers":[{"verifier_id":"v","verifier_values":{"criteria":"Expected"}}]}',
        expected_revision=draft.current_revision_id,
    )
    operation = update_draft_criterion if action == "update" else remove_draft_criterion
    kwargs = {"statement": "Changed"} if action == "update" else {}
    with pytest.raises(AuthoringValidationError, match="read-only"):
        await operation(
            session,
            bundle_storage,
            OWNER,
            draft.draft_id,
            "v",
            expected_revision=written.current_revision_id,
            **kwargs,
        )


async def test_draft_preserves_non_utf8_source_rubric_as_diagnostic(
    session, users, bundle_storage, tmp_path
):
    """An imported binary rubric stays visible without blocking draft criteria."""
    from ge_api.db.tables import Task
    from ge_api.services.authoring import create_or_resume_draft
    from ge_api.services.authoring_criteria import read_draft_criteria
    from ge_api.services.bundles import harbor_content_digest

    source = tmp_path / "imported"
    (source / "tests").mkdir(parents=True)
    (source / "tests/rubric.json").write_bytes(b"\xff")
    bundle = await bundle_storage.put_dir_layered(source)
    task = Task(
        org="acme",
        name="binary-rubric",
        version=1,
        digest=harbor_content_digest(source),
        archive_digest=bundle.digest,
        contributor_id=OWNER.user_id,
        title="Binary rubric",
        domain="office",
        difficulty="medium",
    )
    session.add(task)
    await session.flush()
    draft = await create_or_resume_draft(session, bundle_storage, OWNER, task.task_id)
    projection = await read_draft_criteria(
        session, bundle_storage, OWNER, draft.draft_id
    )
    assert projection.criteria == ()
    assert projection.rubric_documents[0].path == "tests/rubric.json"
    assert "not UTF-8" in projection.rubric_documents[0].content


@pytest.mark.parametrize("kind", ["binary", "likert", "numeric"])
@pytest.mark.parametrize("operation", ["update", "remove"])
async def test_derived_judge_identity_supports_draft_mutations(
    session, users, bundle_storage, kind, operation
) -> None:
    """Unnamed criteria use runtime identities for projection and edits."""
    from ge_api.services.authoring_criteria import (
        read_draft_criteria,
        remove_draft_criterion,
        update_draft_criterion,
    )

    draft = await create_or_resume_new_draft(
        session, bundle_storage, OWNER, org="acme", name=f"derived-{kind}-{operation}"
    )
    path = "tests/rubric/recall/judge.toml"
    source = f'''[judge]
timeout = 600
[[criterion]]
description = "Unnamed target"
type = "{kind}"
points = 5
min = 0
max = 10
[[criterion]]
id = "neighbour"
description = "Keep this neighbour"
type = "binary"
'''
    written = await write_draft_file(
        session,
        bundle_storage,
        OWNER,
        draft.draft_id,
        path,
        source,
        expected_revision=draft.current_revision_id,
    )
    projected = await read_draft_criteria(
        session, bundle_storage, OWNER, draft.draft_id
    )
    target = projected.criteria[0]
    assert target.editable
    if operation == "update":
        result = await update_draft_criterion(
            session,
            bundle_storage,
            OWNER,
            draft.draft_id,
            target.id,
            expected_revision=written.current_revision_id,
            statement="Updated target",
            weight=2,
        )
        assert result.criteria[0].statement == "Updated target"
        assert result.criteria[0].weight == 2
    else:
        result = await remove_draft_criterion(
            session,
            bundle_storage,
            OWNER,
            draft.draft_id,
            target.id,
            expected_revision=written.current_revision_id,
        )
        assert len(result.criteria) == 1
    assert result.criteria[-1].id == "neighbour"
    assert result.criteria[-1].statement == "Keep this neighbour"
