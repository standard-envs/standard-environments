"""The corpus reader, pinned against the shape the conversion actually writes.

Each test here corresponds to an assumption the parked version of this module
got wrong. That is deliberate: all three were wrong in ways that produced no
error -- a rubric path that matched nothing, a digest that joined to nothing --
so the only defence is a test that knows what the real files look like.

Fixtures mirror `datasets/data/harbor/apex-agents/tasks/world226-rm-07`, which
is a converted task from the real corpus, not an invention.
"""

from __future__ import annotations

from pathlib import Path

from ge_adapter_apex.loader import (
    BENCHMARK_SUITE,
    load_task,
    load_tasks,
    read_criteria,
)

DIGEST = "sha256:3ef77af3f97ae339e9e66c746c4f78a042e32c55f4df39fbc492ca548a322f11"


def write_task(root: Path, name: str, *, dimension: str = "mean_score") -> Path:
    """A converted task, laid out the way the conversion lays them out."""
    task_dir = root / name
    (task_dir / "tests" / dimension).mkdir(parents=True, exist_ok=True)
    (task_dir / "task.toml").write_text(
        f"""schema_version = "1.4"
artifacts = ["/tmp/apex_final.tar.gz"]

[task]
name = "apex-agents/{name}"
version = "1.0.0"
description = "Investment Banking task from World 226."
keywords = ["apex-agents", "investment-banking", "mcp"]

[metadata]
apex_task_id = "task_9a0a0064"
apex_world_id = "world_802bca9c"
domain = "Investment Banking"
category = "professional-services"
tags = ["investment-banking", "edit_existing_sheet"]

[[environment.mcp_servers]]
name = "sheets_server"
transport = "stdio"
command = "/usr/local/bin/apex-mcp"

[[environment.mcp_servers]]
name = "mail_server"
transport = "stdio"
command = "/usr/local/bin/apex-mcp"
"""
    )
    (task_dir / "instruction.md").write_text("Do the LBO analysis.\n")
    # The rubric lives under the *dimension directory*, because rewardkit names
    # a reward after its directory. This is the path the parked loader missed.
    (task_dir / "tests" / dimension / "rubric.toml").write_text(
        """[judge]
judge = "openai/gpt-5-mini"
timeout = 900

[[criterion]]
id = "ver_354c0a6f"
description = "States that IRR is 16.1%"
type = "binary"
weight = 2.0

[[criterion]]
id = "ver_41808b08"
description = "States Upside scenario IRR is 18.12%"
type = "binary"
weight = 1.0
"""
    )
    return task_dir


def write_manifest(root: Path, names: list[str]) -> None:
    body = ["[dataset]", 'name = "apex-agents/apex-agents"', 'version = "1.0.0"', ""]
    for name in names:
        body += [
            "[[tasks]]",
            f'name = "apex-agents/{name}"',
            f'digest = "{DIGEST}"',
            "",
        ]
    (root / "dataset.toml").write_text("\n".join(body))


def test_criteria_come_from_the_dimension_directory(tmp_path: Path) -> None:
    """`tests/<dimension>/rubric.toml`, not `tests/rubric/rubric.toml`.

    The old path exists in no converted task, so the failure mode was every
    task loading with zero criteria and nothing complaining.
    """
    task_dir = write_task(tmp_path, "world226-rm-07")

    criteria, judges = read_criteria(task_dir)

    assert list(criteria) == ["mean_score"]
    assert judges == {"mean_score": "openai/gpt-5-mini"}
    assert [c.id for c in criteria["mean_score"]] == ["ver_354c0a6f", "ver_41808b08"]
    # The weight is what makes partial credit expressible; dropping it would
    # silently flatten a weighted rubric into an unweighted one.
    assert [c.weight for c in criteria["mean_score"]] == [2.0, 1.0]


def test_criterion_ids_are_preserved_for_gt_joins(tmp_path: Path) -> None:
    """The ids are the upstream APEX `verifier_id`s.

    They are the join key between rewardkit's `reward-details.json` and human
    GT grades (SPEC 3.3), which is the whole input to the calibration loop.
    Without them, agreement could only be computed by matching prose.
    """
    record = load_task(write_task(tmp_path, "world226-rm-07"))

    ids = [c.id for c in record.criteria["mean_score"]]
    assert ids == ["ver_354c0a6f", "ver_41808b08"]
    assert record.criteria_count == 2


def test_task_metadata_is_read_from_the_bundle(tmp_path: Path) -> None:
    record = load_task(write_task(tmp_path, "world226-rm-07"))

    assert record.qualified_name == "apex-agents/world226-rm-07"
    assert record.org == "apex-agents"
    assert record.name == "world226-rm-07"
    assert record.domain == "Investment Banking"
    assert record.category == "professional-services"
    assert record.suite == BENCHMARK_SUITE
    assert record.artifacts == ("/tmp/apex_final.tar.gz",)
    # Apps *are* the MCP server entries (D9), so there is no second list.
    assert record.mcp_servers == ("sheets_server", "mail_server")
    assert record.apex_task_id == "task_9a0a0064"


def test_digest_comes_from_the_manifest_never_computed_here(tmp_path: Path) -> None:
    """Harbor already computed it; inventing a second scheme joins to nothing.

    The parked version hashed a hand-picked file list under its own
    `sha256-tree-v0` scheme. Verification of the real digest belongs to
    `ge_api.services.bundles.harbor_content_digest`, not here.
    """
    write_task(tmp_path, "world226-rm-07")
    write_manifest(tmp_path, ["world226-rm-07"])

    records = list(load_tasks(tmp_path))

    assert [r.digest for r in records] == [DIGEST]


def test_a_task_missing_from_the_manifest_still_loads(tmp_path: Path) -> None:
    """Driven by the directory, not the manifest.

    A task on disk but absent from `dataset.toml` is a conversion bug worth
    seeing. Skipping it would hide exactly the gap worth noticing.
    """
    write_task(tmp_path, "listed")
    write_task(tmp_path, "unlisted")
    write_manifest(tmp_path, ["listed"])

    records = {r.name: r.digest for r in load_tasks(tmp_path)}

    assert records == {"listed": DIGEST, "unlisted": None}


def test_a_directory_without_a_task_toml_is_skipped(tmp_path: Path) -> None:
    write_task(tmp_path, "real")
    (tmp_path / "not-a-task").mkdir()

    assert [r.name for r in load_tasks(tmp_path)] == ["real"]


def test_multiple_dimensions_are_kept_separate(tmp_path: Path) -> None:
    """Forward-looking: the corpus is single-dimension today, the format is not.

    `tests/correctness/` and `tests/structure/` are two named rewards, and
    collapsing them would lose the per-dimension scores that make a legacy
    multi-check verifier queryable per check (SPEC 5.2).
    """
    task_dir = write_task(tmp_path, "multi", dimension="correctness")
    (task_dir / "tests" / "structure").mkdir(parents=True)
    (task_dir / "tests" / "structure" / "rubric.toml").write_text(
        """[judge]
judge = "openai/gpt-5-mini"

[[criterion]]
id = "ver_struct"
description = "Sheet has the required tabs"
type = "binary"
weight = 1.0
"""
    )

    record = load_task(task_dir)

    assert record.dimensions == ("correctness", "structure")
    assert record.criteria_count == 3


def test_a_corrupt_rubric_does_not_sink_the_task(tmp_path: Path) -> None:
    """One bad rubric must not cost the other 479 tasks."""
    task_dir = write_task(tmp_path, "broken")
    (task_dir / "tests" / "mean_score" / "rubric.toml").write_text("[judge\nbroken =")

    record = load_task(task_dir)

    assert record.criteria_count == 0
    assert record.qualified_name == "apex-agents/broken"
