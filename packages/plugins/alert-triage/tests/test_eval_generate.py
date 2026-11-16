"""The eval's generator: what a task holds, what `main` holds of the case (nothing), and what it refuses."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
import yaml
from at_support import PLUGIN, REPO_ROOT, generator, world_module

generate = generator()
world_builder = world_module("world")
Replay = generate.Replay

SLUG = "dependency-bump"
CASE = PLUGIN / "evals" / "generator" / "cases" / SLUG
COMMITTED = PLUGIN / "evals" / "tasks" / SLUG
COPY = Path("environment") / "world" / "case-commit.git"
SCRIPT = PLUGIN / "evals" / "generator" / "generate.py"


def _tree(root: Path) -> dict[str, tuple[bytes, bool]]:
    """Every file under `root` but the case's commit copy: its bytes and whether it is executable."""
    return {
        path.relative_to(root).as_posix(): (path.read_bytes(), os.access(path, os.X_OK))
        for path in root.rglob("*")
        if path.is_file() and COPY not in path.relative_to(root).parents
    }


@pytest.fixture(scope="module")
def fresh(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """One generation of the case into a new folder, without the case's commit."""
    out = tmp_path_factory.mktemp("tasks")
    assert generate.main(["--case", SLUG, "--out", str(out)]) == 0
    return out / SLUG


def test_a_fresh_generation_is_the_committed_task_file_for_file(fresh: Path) -> None:
    """The committed task is what the generator writes now, so a stale task cannot be committed."""
    made, kept = _tree(fresh), _tree(COMMITTED)
    assert sorted(made) == sorted(kept)
    assert [name for name in made if made[name] != kept[name]] == []


def test_main_holds_nothing_of_the_case_and_only_the_drivers_byte_for_byte(fresh: Path) -> None:
    """`environment/` outside `world/` is `main`'s build context: its own four files and the three drivers, no other
    file of the plugin, whose copy is the pinned image's own."""
    environment = fresh / "environment"
    assert sorted(path.name for path in environment.iterdir()) == sorted(
        ["Dockerfile", "docker-compose.yaml", "start.sh", "settings.json", "replay", "world"]
    )
    drivers = ["closing.py", "opening.py", "replay.py"]
    assert sorted(path.name for path in (environment / "replay").iterdir()) == drivers
    replay = PLUGIN / "evals" / "generator" / "replay"
    assert all((environment / "replay" / name).read_bytes() == (replay / name).read_bytes() for name in drivers)


def test_the_settings_read_back_through_replay_with_the_recorded_mail(fresh: Path) -> None:
    """The opening driver finds the case's mail by the id the recorded mail carries."""
    case = tomllib.loads((CASE / "case.toml").read_text())
    mail = json.loads((PLUGIN / case["alert"]["email"]).read_text())["id"]
    replay = Replay.read(fresh / "environment" / "settings.json")
    assert (replay.case, replay.mail, replay.home) == (SLUG, mail, Path("/home/triage"))


def test_every_host_the_world_serves_is_an_alias_of_the_sidecar(fresh: Path, tmp_path: Path) -> None:
    """`main` reaches each fake by its real name only through the sidecar's network aliases."""
    served = world_builder.build(CASE, tmp_path, REPO_ROOT).router.hosts
    compose = yaml.safe_load((fresh / "environment" / "docker-compose.yaml").read_text())
    aliases = compose["services"]["world"]["networks"]["default"]["aliases"]
    assert served and set(served) <= set(aliases), sorted(set(served) - set(aliases))


def test_with_source_the_copy_is_the_cases_commit(tmp_path: Path) -> None:
    """`--source` lays a one-commit copy whose `main` is the case's commit, for a local build."""
    out = tmp_path / "tasks"
    assert generate.main(["--case", SLUG, "--source", str(REPO_ROOT), "--out", str(out)]) == 0
    head = subprocess.run(
        ["git", "rev-parse", "main"], cwd=out / SLUG / COPY, capture_output=True, text=True, check=True
    )
    assert head.stdout.strip() == tomllib.loads((CASE / "case.toml").read_text())["repository"]["commit"]


def _doctored(root: Path, edits: dict[str, tuple[str, str]]) -> None:
    """A cases folder of copies of the case, each with one text replaced, and a bundle naming them."""
    text = (CASE / "case.toml").read_text()
    for slug, (old, new) in edits.items():
        assert old in text, old
        (root / "cases" / slug).mkdir(parents=True)
        (root / "cases" / slug / "case.toml").write_text(text.replace(old, new, 1))
    bundle = generate.BUNDLE.read_text().replace('tasks = ["dependency-bump"]', f"tasks = {json.dumps(list(edits))}")
    (root / "bundle.toml").write_text(bundle)


REFUSED = {
    "missing-mail": ('email = "tests/data/gmail/message-aikidio.json"', 'email = "tests/data/gmail/none.json"'),
    "failing-gate": ('gate = "passes"', 'gate = "fails"\nfailing_test = "web/x.test.ts"'),
    "fired-again": ('package = "undici"', 'package = "undici"\nfired_again = true'),
    "wrong-ref": ('ref = "52083655"', 'ref = "1"'),
    "wrong-package": ('package = "undici"', 'package = "left-pad"'),
}
REASONS = {
    "missing-mail": "missing ",
    "failing-gate": "the failing test a failing gate plants is not built yet",
    "fired-again": "the later alert a fired_again case needs is not built yet",
    "wrong-ref": "does not carry the case's ref 1",
    "wrong-package": "does not carry the case's package left-pad",
}


@pytest.mark.parametrize("slug", sorted(REFUSED))
def test_each_refusal_names_its_reason_and_writes_nothing(
    slug: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A case the generator may not write ends in one line naming why, exit 1, and no folder."""
    _doctored(tmp_path, {slug: REFUSED[slug]})
    monkeypatch.setattr(generate, "CASES", tmp_path / "cases")
    monkeypatch.setattr(generate, "BUNDLE", tmp_path / "bundle.toml")
    out = tmp_path / "out"
    assert generate.main(["--out", str(out)]) == 1
    err = capsys.readouterr().err
    assert err.startswith(f"generate: {slug}: ") and REASONS[slug] in err, err
    assert "Traceback" not in err and not out.exists()


def test_a_source_without_the_commit_is_refused_by_the_cli(tmp_path: Path) -> None:
    """Run as a trial author runs it: a repository lacking the case's commit exits 1 with git's reason, and no task."""
    empty = tmp_path / "empty"
    subprocess.run(["git", "init", "-q", str(empty)], check=True)
    out = tmp_path / "out"
    done = subprocess.run(
        [sys.executable, str(SCRIPT), "--source", str(empty), "--out", str(out)], capture_output=True, text=True
    )
    assert done.returncode == 1, done.stderr
    assert done.stderr.startswith("generate: ") and "Traceback" not in done.stderr, done.stderr
    assert not out.exists()


def test_a_refusal_leaves_an_earlier_task_as_it_was(tmp_path: Path) -> None:
    """A refused run over a folder that holds a task changes none of its files."""
    out = tmp_path / "out"
    shutil.copytree(COMMITTED, out / SLUG, ignore=shutil.ignore_patterns("case-commit.git"))
    before = _tree(out)
    empty = tmp_path / "empty"
    subprocess.run(["git", "init", "-q", str(empty)], check=True)
    assert generate.main(["--source", str(empty), "--out", str(out)]) == 1
    assert _tree(out) == before and sorted(p.name for p in out.iterdir()) == [SLUG]
