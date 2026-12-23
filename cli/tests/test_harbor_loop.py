"""The full CLI loop, against a real `harbor run`. Ticket 011.

Every other test in `cli/tests` exercises help text, argument rejection, or a
file reader with no Harbor anywhere. A thin wrapper's only real failure mode is
*disagreeing with the tool it wraps*, and none of those tests can catch it. So
these run `se task init`, `se task validate`, `se run`, and `se grade` against
Harbor 0.21.0 and Docker, end to end, and read back what Harbor actually wrote.

**Cost.** Nothing here invokes a judge. The scaffolded task grades through
programmatic ge-rewardkit criteria in the platform verifier image, so both rungs
are free: `nop` writes no answer and `oracle` writes one that `rk.file_exists`
checks locally. A task with a judge rubric would make the oracle rung cost
money, which is exactly why the gate is a ladder -- see `_gate.run_ladder`.

**Marked `docker` as well as `harbor`.** `docker` is what keeps it out of CI
(`make test-py` passes `-m "not docker"`); `harbor` is the narrower handle for
running just this file, and it is deselected from a bare `pytest` by the root
`addopts`. Run it with `make test-docker`, or `uv run pytest cli/tests -m harbor`.

Prerequisite: the platform verifier image must exist locally --
`uv run python scripts/build_verifier_image.py` (builds `DEFAULT_VERIFIER_IMAGE`).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
from uuid import uuid4

import pytest

from ge_cli_core.harbor.pin import pinned_harbor_version
from ge_cli_core.harbor.scaffold import DEFAULT_VERIFIER_IMAGE

pytestmark = [pytest.mark.docker, pytest.mark.harbor]

#: The scripts directory of the interpreter running the tests. `se`, `harbor`
#: and `ge-rewardkit` live in a fully integrated synced workspace; putting it
#: first on PATH proves those installed entry points rather than global tools.
BIN = Path(sys.executable).parent
# An override remains useful for image-release testing; the acceptance default is
# the scaffold's, which carries the resilient ``ge-rewardkit`` executable from 016.


def _verifier_image(environ: Mapping[str, str]) -> str:
    """The verifier the loop runs: the override when set, else the scaffold default."""
    return environ.get("GE_TEST_VERIFIER_IMAGE", DEFAULT_VERIFIER_IMAGE)


VERIFIER_IMAGE = _verifier_image(os.environ)


def test_the_default_verifier_image_is_the_resilient_pin() -> None:
    """The loop grades with the image new tasks are scaffolded on."""
    assert _verifier_image({}) == "ge-verifier:0.4.8"


@pytest.fixture(scope="module", autouse=True)
def require_pinned_harbor() -> None:
    """Skip the Docker loop as a group when Harbor is absent; fail on drift."""
    harbor = shutil.which("harbor", path=str(BIN)) or shutil.which("harbor")
    if harbor is None:
        pytest.skip("Harbor is not installed; the real CLI loop cannot run")
    out = subprocess.run([harbor, "--version"], capture_output=True, text=True)
    version_output = (out.stdout or out.stderr).strip()
    if out.returncode != 0 or not version_output:
        pytest.fail(
            "Harbor is installed but `harbor --version` failed; "
            f"stdout={out.stdout!r}, stderr={out.stderr!r}"
        )
    installed = version_output.splitlines()[0].rsplit(" ", 1)[-1]
    expected = pinned_harbor_version()
    if installed != expected:
        pytest.fail(
            f"harbor {installed} is on PATH but ge-core pins {expected}; "
            "the real CLI loop cannot prove conformance"
        )


def _run(*args: str, cwd: Path) -> subprocess.CompletedProcess[str]:
    """Invoke the installed `se` console script, not the Typer app in-process.

    The acceptance commands are shell commands, so the thing under test is the
    console script: an in-process `CliRunner` would not catch an entry point
    that does not resolve, which is precisely what R30's rename could have
    broken.
    """
    env = {**os.environ, "PATH": f"{BIN}{os.pathsep}{os.environ.get('PATH', '')}"}
    return subprocess.run(
        [str(BIN / "se"), *args],
        cwd=cwd,
        env=env,
        text=True,
        capture_output=True,
    )


def _validate(task_dir: Path, cwd: Path, *extra: str, expected_exit: int) -> dict:
    result = _run(
        "task", "validate", str(task_dir), "--skip-quality", "--json", *extra, cwd=cwd
    )
    assert result.stdout, f"no JSON on stdout; stderr:\n{result.stderr}"
    assert result.returncode == expected_exit, result.stderr + result.stdout
    return json.loads(result.stdout)


def _author(task_dir: Path) -> None:
    """Turn the scaffold into a task that can actually be solved.

    Three of the four things `se task init` tells the author to do, done: a
    real `solve.sh`, and the top-level `artifacts` key filled in so the separate
    verifier has something to grade. The seeded `tests/criteria.py` already
    checks `output.txt`, so the criteria half needs no edit.
    """
    solve = task_dir / "solution" / "solve.sh"
    solve.write_text(
        "#!/bin/bash\nset -euo pipefail\necho done > /app/output.txt\n",
        encoding="utf-8",
    )
    config = task_dir / "task.toml"
    assert 'artifacts = [{ source = "/app/output.txt" }]' in config.read_text(
        encoding="utf-8"
    )


# --- the pin -----------------------------------------------------------------


def test_the_harbor_on_path_is_the_pinned_version():
    """Fails rather than skips when Harbor is present at the wrong version.

    Skipping would be the worse answer by far. `tasks.digest` is a hand
    reimplementation of Harbor's content-digest algorithm (rule 1, ticket 002),
    so a differently-versioned Harbor can stop trials resolving to tasks with no
    error anywhere -- and a loop test that quietly skipped would be the last
    place that drift could have been caught.
    """
    harbor = shutil.which("harbor", path=str(BIN)) or shutil.which("harbor")
    if harbor is None:
        pytest.skip("harbor is not installed; there is nothing to run the loop against")

    out = subprocess.run([harbor, "--version"], capture_output=True, text=True)
    installed = (out.stdout or out.stderr).strip().splitlines()[0].rsplit(" ", 1)[-1]
    assert installed == pinned_harbor_version(), (
        f"harbor {installed} is on PATH but ge-core pins {pinned_harbor_version()}; "
        "proving the loop against an unpinned Harbor proves nothing"
    )


# --- the loop ----------------------------------------------------------------


def test_full_loop_on_a_scaffolded_task(tmp_path: Path):
    """init -> validate -> run -> grade, on a task this test scaffolds itself.

    The scaffold is not skipped in favour of the ready-made `cli/example`
    fixture on purpose: `se task init` is half of what this ticket exists to
    prove, and a fixture would let the scaffold rot while the test stayed green.
    """
    init = _run(
        "task",
        "init",
        "acme/demo",
        "--verifier-image",
        VERIFIER_IMAGE,
        cwd=tmp_path,
    )
    assert init.returncode == 0, init.stderr

    # The scaffold lands at `<tasks-dir>/<name>`, *not* `<tasks-dir>/acme/demo`
    # -- `harbor task init` drops the org from the path. The ticket's acceptance
    # says otherwise; see its `## Review`.
    task_dir = tmp_path / "demo"
    assert task_dir.is_dir(), sorted(p.name for p in tmp_path.iterdir())
    assert "[ge]" in (task_dir / "task.toml").read_text(encoding="utf-8")

    # Structure only: no Docker, no verdict. `not_run` is the honest outcome --
    # the gate has not executed, which is a different fact from failing.
    assert (
        _validate(task_dir, tmp_path, "--skip-run", expected_exit=0)["outcome"]
        == "not_run"
    )

    # The deterministic scaffold is a real free canary: nop does nothing and
    # scores 0.0, while its seeded oracle solution creates the declared output
    # and scores 1.0. Authors replace both files, but a broken execution or
    # verifier topology is visible before they do.
    bare = _validate(task_dir, tmp_path, expected_exit=0)
    assert bare["nop_reward"] == 0.0
    assert bare["oracle_reward"] == 1.0
    assert bare["satisfied"] is True
    assert bare["outcome"] == "checks_failed"

    _author(task_dir)

    gate = _validate(task_dir, tmp_path, expected_exit=0)
    assert gate["nop_reward"] == 0.0, gate
    assert gate["oracle_reward"] == 1.0, gate
    assert gate["exceptions"] == 0, gate
    assert gate["gate_error"] is None, gate
    assert gate["canary_present"] and gate["schema_valid"], gate
    # Every check that ran is clean. `passing` additionally needs the LLM
    # quality check, which `--skip-quality` did not run -- and a skipped check
    # is not a passed one, so the outcome says so rather than rounding up.
    assert gate["satisfied"] is True, gate
    assert gate["outcome"] == "checks_failed", gate
    assert gate["skipped"] == ["quality"], gate

    # --- se run: harbor's own run, plus our sidecar -------------------------
    run = _run(
        "run",
        "--task",
        str(task_dir),
        "--agent",
        "oracle",
        "--jobs-dir",
        "runs",
        cwd=tmp_path,
    )
    assert run.returncode == 0, run.stderr
    summary = json.loads((tmp_path / "runs" / "ge-summary.json").read_text())
    assert summary["agent"] == "oracle"
    assert summary["rewards"]["reward"] == 1.0, summary

    # --- se grade: rewardkit over a workspace, no harbor ---------------------
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "output.txt").write_text("done\n")
    reward = tmp_path / "reward.json"
    graded = _run(
        "grade",
        str(task_dir / "tests"),
        "--workspace",
        str(workspace),
        "--output",
        str(reward),
        cwd=tmp_path,
    )
    assert graded.returncode == 0, graded.stderr + graded.stdout
    assert json.loads(reward.read_text())["reward"] == 1.0

    # The same criteria over an empty workspace score zero, which is what makes
    # the 1.0 above evidence rather than a constant.
    empty = tmp_path / "empty"
    empty.mkdir()
    zeroed = tmp_path / "zero.json"
    zero_grade = _run(
        "grade",
        str(task_dir / "tests"),
        "--workspace",
        str(empty),
        "--output",
        str(zeroed),
        cwd=tmp_path,
    )
    assert zero_grade.returncode == 0, zero_grade.stderr + zero_grade.stdout
    assert json.loads(zeroed.read_text())["reward"] == 0.0


def test_a_task_whose_solution_is_missing_is_void_not_scored_zero(tmp_path: Path):
    """SPEC 8.4b / R9, proved against a real Harbor failure.

    Harbor raises rather than grading when `solution/solve.sh` is gone, so the
    oracle rung produces *no reward file at all*. Recording that as 0.0 would
    make a broken task indistinguishable from a hard one forever. The reward
    stays NULL and the outcome is `void`.
    """
    assert (
        _run(
            "task",
            "init",
            "acme/demo",
            "--verifier-image",
            VERIFIER_IMAGE,
            cwd=tmp_path,
        ).returncode
        == 0
    )
    task_dir = tmp_path / "demo"
    _author(task_dir)
    (task_dir / "solution" / "solve.sh").unlink()

    gate = _validate(task_dir, tmp_path, expected_exit=1)
    assert gate["outcome"] == "void", gate
    assert gate["oracle_reward"] is None, gate
    assert gate["oracle_exceptions"] == 1, gate
    assert gate["exceptions"] == 1, gate
    assert gate["gate_error"] is not None, gate
    # nop still ran and answered -- the ladder reached oracle, which is what
    # makes this a void *rung* rather than a job that never started.
    assert gate["nop_reward"] == 0.0, gate
    assert gate["nop_exceptions"] == 0, gate


def test_a_task_that_nop_already_passes_never_reaches_the_paid_rung(tmp_path: Path):
    """The ladder, locally: a scoring nop ends it before oracle costs anything.

    The environment image ships the answer, so a do-nothing agent scores 1.0.
    That is the defect `nop_positive` names, and the point of catching it on the
    free rung is that grading the reference solution against such a task answers
    no question -- it just spends money confirming a task already ruled out.

    `oracle_exceptions` staying NULL is the assertion that matters: NULL means
    the rung never ran, which is a different fact from running and throwing.
    """
    assert (
        _run(
            "task",
            "init",
            "acme/demo",
            "--verifier-image",
            VERIFIER_IMAGE,
            cwd=tmp_path,
        ).returncode
        == 0
    )
    task_dir = tmp_path / "demo"
    _author(task_dir)
    assert not (task_dir / "environment" / "Dockerfile").exists()

    # Ticket 113 makes a certified/prebuilt image, not a contributor-owned
    # Dockerfile, the scaffold's source of truth. Build this negative-control
    # image outside the bundle, then select it through task.toml exactly as an
    # authored task selects its environment.
    image = f"ge-test-nop-positive:{uuid4().hex}"
    context = tmp_path / "nop-positive-image"
    context.mkdir()
    (context / "Dockerfile").write_text(
        "FROM ge-minimal:0.1.0\nRUN echo done > /app/output.txt\n",
        encoding="utf-8",
    )
    built = subprocess.run(
        ["docker", "build", "-t", image, str(context)],
        capture_output=True,
        text=True,
    )
    assert built.returncode == 0, built.stdout + built.stderr

    try:
        config = task_dir / "task.toml"
        source = config.read_text(encoding="utf-8")
        assert 'docker_image = "ge-minimal:0.1.0"' in source
        config.write_text(
            source.replace(
                'docker_image = "ge-minimal:0.1.0"', f'docker_image = "{image}"'
            ),
            encoding="utf-8",
        )
        gate = _validate(task_dir, tmp_path, expected_exit=1)
        assert gate["outcome"] == "nop_positive", gate
        assert gate["nop_reward"] == 1.0, gate
        assert gate["oracle_reward"] is None, gate
        assert gate["oracle_exceptions"] is None, gate
    finally:
        subprocess.run(
            ["docker", "image", "rm", "--force", image],
            capture_output=True,
            check=False,
        )
