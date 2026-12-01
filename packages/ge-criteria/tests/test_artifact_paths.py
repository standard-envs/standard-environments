"""An agent's output may not borrow the verifier's files (STA-82).

A link, an escape or a directory scores 0.0; rubric reference paths still resolve.
"""

from __future__ import annotations

import shutil
from collections.abc import Callable
from pathlib import Path

import pytest
import rewardkit as rk

import ge_criteria  # noqa: F401

Check = Callable[[str], Callable[[Path], object]]

#: One genuine fixture file per module family, with a criterion that passes on it.
FAMILIES: dict[str, tuple[str, Check]] = {
    "spreadsheet": (
        "sales.csv",
        lambda name: rk.sheet_cell_matches(name, "A1", expected="Region"),
    ),
    # A real file, not a mock: the session fixture builds app.db once and each case
    # copies it, and a refused path never reaches SQL, so a mock would save no time.
    "database": (
        "app.db",
        lambda name: rk.db_query_row_count(name, "SELECT * FROM orders", expected=3),
    ),
    "documents": (
        "report.docx",
        lambda name: rk.document_text_matches(
            name, op="contains", expected="Quarterly Report"
        ),
    ),
    "spreadsheet styles": (
        "book.xlsx",
        lambda name: rk.sheet_bold(name, "A1", bold=True),
    ),
    "docx tables": (
        "report.docx",
        lambda name: rk.docx_table_cell_matches(
            name, 0, 0, op="exact_match", expected="Metric"
        ),
    ),
    "structured": ("order.json", lambda name: rk.json_parses(name)),
    "calendar": (
        "schedule.ics",
        lambda name: rk.ical_event_matches(
            name, field="SUMMARY", op="contains", expected="Standup"
        ),
    ),
    "images": ("chart.png", lambda name: rk.image_not_blank(name)),
}


@pytest.fixture
def agent(tmp_path: Path) -> Path:
    """The agent's workspace, beside the verifier-owned ``tests/reference``."""
    root = tmp_path / "workspace"
    root.mkdir()
    return root


@pytest.fixture
def reference(tmp_path: Path, workspace: Path) -> Path:
    """A ``tests/reference`` folder holding every generated fixture file."""
    root = tmp_path / "tests" / "reference"
    shutil.copytree(workspace, root)
    return root


@pytest.fixture(params=FAMILIES)
def family(request: pytest.FixtureRequest) -> tuple[str, Check]:
    """One module family's fixture file name and passing criterion."""
    return FAMILIES[request.param]


def test_a_genuine_artifact_passes(family, agent, workspace):
    """The control: a regular file in the workspace is graded as before."""
    name, check = family
    shutil.copy(workspace / name, agent / name)

    assert check(name)(agent) is True


def test_a_link_to_the_reference_fails(family, agent, reference):
    """The reward hack: output replaced by a link to the answer scores 0.0."""
    name, check = family
    (agent / name).symlink_to(reference / name)

    assert check(name)(agent) is False


def test_a_link_out_of_the_workspace_fails(family, agent, tmp_path, workspace):
    """A link to any file outside the workspace is not the agent's output."""
    name, check = family
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    shutil.copy(workspace / name, elsewhere / name)
    (agent / name).symlink_to(elsewhere / name)

    assert check(name)(agent) is False


def test_a_dot_dot_path_out_of_the_workspace_fails(family, agent, tmp_path, workspace):
    """A relative path that climbs out of the workspace is refused."""
    name, check = family
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    shutil.copy(workspace / name, elsewhere / name)

    assert check(f"../elsewhere/{name}")(agent) is False


def test_an_absolute_path_out_of_the_workspace_fails(
    family, agent, tmp_path, workspace
):
    """An absolute path to a regular file outside the workspace is refused too."""
    name, check = family
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    shutil.copy(workspace / name, elsewhere / name)

    assert check(str(elsewhere / name))(agent) is False


def test_an_absolute_path_inside_the_workspace_passes(family, agent, workspace):
    """An absolute path that lands inside the workspace is still the agent's output."""
    name, check = family
    shutil.copy(workspace / name, agent / name)

    assert check(str(agent / name))(agent) is True


def test_a_linked_directory_into_the_reference_fails(family, agent, reference):
    """A linked parent directory cannot smuggle the reference in by name."""
    name, check = family
    (agent / "out").symlink_to(reference, target_is_directory=True)

    assert check(f"out/{name}")(agent) is False


def test_an_artifact_inside_a_tests_reference_folder_fails(family, agent, workspace):
    """A regular file under the workspace's own ``tests/reference`` is not output."""
    name, check = family
    folder = agent / "tests" / "reference"
    folder.mkdir(parents=True)
    shutil.copy(workspace / name, folder / name)

    assert check(f"tests/reference/{name}")(agent) is False


def test_a_glob_that_lands_on_a_link_fails(family, agent, reference):
    """A glob that selects a link is checked like the literal path."""
    name, check = family
    (agent / name).symlink_to(reference / name)

    assert check(f"*{Path(name).suffix}")(agent) is False


def test_a_directory_is_not_an_artifact(family, agent):
    """A directory where a file belongs scores 0.0 instead of erroring."""
    name, check = family
    (agent / name).mkdir()

    assert check(name)(agent) is False


def test_a_linked_pdf_page_fails(agent, reference):
    """A linked PDF is refused before rasterising, so poppler is not needed."""
    (agent / "invoice.pdf").symlink_to(reference / "invoice.pdf")

    check = rk.pdf_page_similarity("invoice.pdf", str(reference / "chart.png"))
    assert check(agent) is False


def test_reference_paths_still_resolve(agent, reference, workspace):
    """Rubric reference files stay readable, even from ``tests/reference``."""
    for name in ("app.db", "chart.png", "order.json", "report.docx"):
        shutil.copy(workspace / name, agent / name)

    assert (
        rk.db_query_matches_csv(
            "app.db",
            "SELECT region, total FROM orders",
            str(reference / "orders.expected.csv"),
        )(agent)
        is True
    )
    assert rk.image_region_similarity(
        "chart.png", str(reference / "chart.reference.png")
    )(agent) == pytest.approx(1.0)
    assert rk.document_text_similarity("report.docx", str(reference / "report.docx"))(
        agent
    ) == pytest.approx(1.0)
    assert (
        rk.json_contains("order.json", str(reference / "order.expected.json"))(agent)
        is True
    )
    assert (
        rk.json_schema_valid("order.json", schema=str(reference / "order.schema.json"))(
            agent
        )
        is True
    )
