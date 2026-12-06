"""The eval's generator: what a task holds, what `main` holds of the case (nothing), and what it refuses."""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import shutil
import stat
import subprocess
import tomllib
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml
from alert_triage.execute import fixer
from alert_triage.triage_run import run_paths
from at_support import PLUGIN, REPO_ROOT, generator, world_module
from harbor.models.task.config import TaskConfig

from ge_core import plugin_exec
from ge_core.harbor.task_compose import validate_task_compose
from ge_core.pinned_clis import PluginRun

generate = generator()
world_builder = world_module("world")
pytestmark = pytest.mark.usefixtures("no_pin_copy")
Replay = generate.Replay

SLUG = "dependency-bump"
TASKS: list[str] = tomllib.loads(generate.BUNDLE.read_text())["tasks"]
CASE = PLUGIN / "evals" / "generator" / "cases" / SLUG
COMMITTED = PLUGIN / "evals" / "tasks" / SLUG
COPY = Path("environment") / "world" / "case-commit.git"


def _tree(root: Path) -> dict[str, tuple[bytes, bool]]:
    """Every file under `root` but the case's commit copy: its bytes and whether it is executable."""
    return {
        path.relative_to(root).as_posix(): (path.read_bytes(), os.access(path, os.X_OK))
        for path in root.rglob("*")
        if path.is_file() and COPY not in path.relative_to(root).parents
    }


@pytest.fixture(scope="module")
def fresh_tasks(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    """One generation of every case in bundle.toml into a new folder, without the cases' commits."""
    out = tmp_path_factory.mktemp("tasks")
    assert generate.main(["--out", str(out)]) == 0
    return {slug: out / slug for slug in TASKS}


@pytest.mark.parametrize("slug", TASKS)
def test_a_fresh_generation_is_the_committed_task_file_for_file(fresh_tasks: dict[str, Path], slug: str) -> None:
    """Each committed task is what the generator writes now, so a stale task cannot be committed."""
    made, kept = _tree(fresh_tasks[slug]), _tree(PLUGIN / "evals" / "tasks" / slug)
    assert sorted(made) == sorted(kept)
    assert [name for name in made if made[name] != kept[name]] == []


@pytest.mark.parametrize("slug", TASKS)
def test_main_holds_nothing_of_the_case_and_only_the_drivers_byte_for_byte(
    fresh_tasks: dict[str, Path], slug: str
) -> None:
    """`environment/` outside `world/` is `main`'s build context: its own four files and the three drivers, the only
    ones its Dockerfile copies, and no other file of the plugin, whose copy is the pinned image's own."""
    environment = fresh_tasks[slug] / "environment"
    assert sorted(path.name for path in environment.iterdir()) == sorted(
        ["Dockerfile", "docker-compose.yaml", "start.sh", "settings.json", "replay", "world"]
    )
    drivers = ["closing.py", "opening.py", "replay.py"]
    assert sorted(path.name for path in (environment / "replay").iterdir()) == drivers
    replay = PLUGIN / "evals" / "generator" / "replay"
    assert all((environment / "replay" / name).read_bytes() == (replay / name).read_bytes() for name in drivers)
    copied = [
        source
        for line in (environment / "Dockerfile").read_text(encoding="utf-8").splitlines()
        if line.split()[:1] in (["COPY"], ["ADD"])
        for source in line.split()[1:-1]
        if not source.startswith("--")
    ]
    assert sorted(copied) == ["replay", "settings.json", "start.sh"]  # never `world/`, which shares the build context


@pytest.mark.parametrize("slug", TASKS)
def test_the_settings_read_back_through_replay_with_the_recorded_mail(fresh_tasks: dict[str, Path], slug: str) -> None:
    """The opening driver finds the case's mail by the id the recorded mail carries."""
    case = tomllib.loads((generate.CASES / slug / "case.toml").read_text())
    mail = json.loads((PLUGIN / case["alert"]["email"]).read_text())["id"]
    replay = Replay.read(fresh_tasks[slug] / "environment" / "settings.json")
    assert (replay.case, replay.mail, replay.home) == (slug, mail, Path("/home/triage"))


@pytest.mark.parametrize("slug", TASKS)
def test_each_task_carries_the_oracle_with_its_case_and_the_reviewers_model(
    fresh_tasks: dict[str, Path], slug: str
) -> None:
    """The step's solution is the oracle, its case's fix and facts, run on the plugin in `main`'s image with the
    instruction's own folders; Harbor reads the reviewer's model as the solution's env, where the oracle runs."""
    case = tomllib.loads((generate.CASES / slug / "case.toml").read_text())
    step = fresh_tasks[slug] / "steps" / generate.STEP
    solution, patch = step / "solution", PLUGIN / case["fix"]["patch"]
    assert (solution / "solve.py").read_bytes() == (PLUGIN / "evals" / "generator" / "oracle" / "solve.py").read_bytes()
    assert (solution / patch.name).read_bytes() == patch.read_bytes()
    assert json.loads((solution / "oracle.json").read_text()) == generate.oracle_case(case)
    inputs, report = run_paths((step / "instruction.md").read_text())
    graph = f"{generate._plugin_in_image(tomllib.loads(generate.BUNDLE.read_text()))}/src/graph"
    solve_sh = (solution / "solve.sh").read_text()
    assert f"PYTHONPATH={graph} " in solve_sh and f"--inputs {inputs} --out {report} " in solve_sh, solve_sh
    config = TaskConfig.model_validate(tomllib.loads((fresh_tasks[slug] / "task.toml").read_text()))
    assert config.solution.env == {"GE_SUBAGENT_REVIEWER_MODEL": "claude-sonnet-5-5"}


@pytest.mark.parametrize("slug", TASKS)
def test_main_takes_the_lane_vm_whole_and_pinned_to_its_cores(fresh_tasks: dict[str, Path], slug: str) -> None:
    """`main` gets the Batch lane's default e2-standard-4: its 4 vCPUs as whole cores, and its 16 GiB less the host's
    2 GiB, so `nproc` and the memory cgroup agree with the VM the trial runs on."""
    config = TaskConfig.model_validate(tomllib.loads((fresh_tasks[slug] / "task.toml").read_text())).environment
    assert (config.cpus, config.memory_mb, config.pin_cpus) == (4, 14336, True)


def test_a_larger_lane_vm_sizes_main_to_it(monkeypatch: pytest.MonkeyPatch) -> None:
    """The size follows the default machine type, not a number copied into the bundle."""
    monkeypatch.setattr(generate, "GcpBatchSettings", lambda: SimpleNamespace(machine_type="e2-standard-8"))
    b = tomllib.loads(generate.BUNDLE.read_text())
    case = tomllib.loads((CASE / "case.toml").read_text())
    environment = tomllib.loads(generate.task_toml(b, generate.found(), case, SLUG))["environment"]
    assert (environment["cpus"], environment["memory_mb"]) == (8, 30720)


def test_the_verifier_is_handed_the_gate_record_from_main() -> None:
    """`push.log`, where the plugin's `publish` writes the gate's output, is collected from `main` and passed to
    `finish.py` as `--gate`, so the blocker and the weakened-test lines read the run's own gate output."""
    b, plugin_ = tomllib.loads(generate.BUNDLE.read_text()), generate.found()
    case = tomllib.loads((CASE / "case.toml").read_text())
    log = f"{b['agent']['home']}/.alert-triage/push.log"
    artifacts = tomllib.loads(generate.task_toml(b, plugin_, case, SLUG))["artifacts"]
    assert {"source": log, "destination": "push.log"} in artifacts
    test_sh = generate.step_files(b, plugin_, case, SLUG)["tests/test.sh"]
    assert isinstance(test_sh, str) and test_sh.rstrip().endswith(f"--out /logs/verifier --gate {log}")


@pytest.mark.parametrize("init", [True, False])
def test_main_runs_under_docker_init_exactly_when_the_lane_runs_a_role_under_it(
    monkeypatch: pytest.MonkeyPatch, init: bool
) -> None:
    """`main` asks Compose for Docker's init exactly when the Batch lane's `docker run` of a role passes `--init`,
    so an orphan the gate kills is reaped as it is on the lane."""
    monkeypatch.setattr(plugin_exec, "DOCKER_ROLE_INIT", init)
    main = yaml.safe_load(generate.compose(tomllib.loads(generate.BUNDLE.read_text())))["services"]["main"]
    assert main.get("init", False) is init


def test_start_sh_starts_the_gates_postgres_as_root_before_the_agent_is_ready() -> None:
    """`start.sh` runs as root: `start-test-postgres` runs there after the opening driver and before the file the
    healthcheck waits on, so the agent's own call in the gate setup finds the cluster up."""
    b = tomllib.loads(generate.BUNDLE.read_text())
    lines = generate.start_sh(b).splitlines()
    opening = next(index for index, line in enumerate(lines) if "opening.py" in line)
    assert opening < lines.index("start-test-postgres") < lines.index(f"touch {b['replay']['opened']}")


REVIEWER_KEY = "GE_SUBAGENT_REVIEWER_KEY"


def _bundle() -> dict[str, Any]:
    """The bundle as the generator reads it."""
    return tomllib.loads(generate.BUNDLE.read_text())


def test_main_gets_the_reviewers_four_values_and_only_the_sidecar_gets_its_key() -> None:
    """`main` carries production's four names, the relay's address and key file path only when the host sets a key;
    the key and the gateway address stay in the sidecar's environment, never in `main`'s."""
    services = yaml.safe_load(generate.compose(_bundle()))["services"]
    env = services["main"]["environment"]
    gateway = "GE_SUBAGENT_REVIEWER_BASE_URL"
    assert sorted(env) == [f"{fixer.REVIEWER_ENV}{name}" for name in ("API_KEY_FILE", "BASE_URL", "MODEL", "PROVIDER")]
    assert (env[f"{fixer.REVIEWER_ENV}MODEL"], env[f"{fixer.REVIEWER_ENV}PROVIDER"]) == (
        "claude-sonnet-5-5",
        "anthropic",
    )
    assert env[f"{fixer.REVIEWER_ENV}BASE_URL"] == f"${{{REVIEWER_KEY}:+http://world:8098}}"
    assert env[f"{fixer.REVIEWER_ENV}API_KEY_FILE"] == f"${{{REVIEWER_KEY}:+/home/triage/.ge-subagent-reviewer-key}}"
    assert services["world"]["environment"] == {
        REVIEWER_KEY: f"${{{REVIEWER_KEY}:-}}",
        gateway: f"${{{REVIEWER_KEY}:+${{{gateway}:?a reviewer key needs its gateway address}}}}",
    }
    assert not any(REVIEWER_KEY in str(value) and ":+" not in str(value) for value in env.values())
    assert gateway not in str(env.values())


def test_the_sidecars_gateway_name_is_the_one_production_gives_the_fixer() -> None:
    """The sidecar reads the real gateway address under the name the fixer reads its own from."""
    assert f"{fixer.REVIEWER_ENV}BASE_URL" == generate.sidecar.REVIEWER_GATEWAY_ENV


def test_the_oracle_and_main_take_the_model_from_the_one_bundle_value() -> None:
    """`[reviewer].model` is the only place the model is named: a new value there moves the oracle and `main` both."""
    b = _bundle()
    b["reviewer"]["model"] = "model-from-the-bundle"
    case = tomllib.loads((CASE / "case.toml").read_text())
    solution = tomllib.loads(generate.task_toml(b, generate.found(), case, SLUG))["solution"]["env"]
    main_env = yaml.safe_load(generate.compose(b))["services"]["main"]["environment"]
    assert solution == {f"{fixer.REVIEWER_ENV}MODEL": "model-from-the-bundle"}
    assert main_env[f"{fixer.REVIEWER_ENV}MODEL"] == "model-from-the-bundle"


def test_the_reviewer_values_are_the_shape_production_gives_a_served_role(tmp_path: Path) -> None:
    """`plugin_exec.subagent_env` is production's own writer of these values: the names, the provider and the key
    file's name and mode here must be what it gives the `reviewer` role."""
    b = _bundle()
    route = plugin_exec.RoleRoute(
        role="reviewer",
        cli="claude",
        model=b["reviewer"]["model"],
        credential=plugin_exec.CredentialKind.API_KEY,
        secret_version="1",
        gateway_base_url="https://gateway.example",
    )
    row = PluginRun(skills_dir="", argv=(), api_key_env="ANTHROPIC_API_KEY")
    made = plugin_exec.subagent_env(plugin_exec.Served(route, row, "sentinel"), tmp_path)
    env = yaml.safe_load(generate.compose(b))["services"]["main"]["environment"]
    assert sorted(made) == sorted(env)
    assert (made[f"{fixer.REVIEWER_ENV}MODEL"], made[f"{fixer.REVIEWER_ENV}PROVIDER"]) == (
        env[f"{fixer.REVIEWER_ENV}MODEL"],
        env[f"{fixer.REVIEWER_ENV}PROVIDER"],
    )
    key_file = Path(made[f"{fixer.REVIEWER_ENV}API_KEY_FILE"])
    # Review (headless, 2026-12-05), not changed: `key_file.name` is production's own, so a rename there fails here,
    # and the match starts at HOME, so a path in a subfolder of it does not pass.
    assert env[f"{fixer.REVIEWER_ENV}API_KEY_FILE"].endswith(f"{b['agent']['home']}/{key_file.name}}}")
    assert stat.S_IMODE(key_file.stat().st_mode) == 0o600


def _install(tmp_path: Path, key: str | None) -> Path:
    """Run start.sh's reviewer-key step under `sh` over a keys folder and a HOME in `tmp_path`; return the key file."""
    keys, home = tmp_path / "keys", tmp_path / "home"
    keys.mkdir(exist_ok=True)
    home.mkdir(exist_ok=True)
    if key is not None:
        (keys / "reviewer-key").write_text(key)
    step = generate.reviewer_key_step(_bundle(), str(keys), str(home))
    subprocess.run(["sh", "-eu", "-c", step], check=True, capture_output=True)
    return home / ".ge-subagent-reviewer-key"


def test_start_sh_installs_the_reviewers_key_as_a_0600_file_in_home(tmp_path: Path) -> None:
    """The sidecar's `reviewer-key` becomes the file `API_KEY_FILE` names, readable by its owner alone."""
    made = _install(tmp_path, "sentinel-key")
    assert made.read_text() == "sentinel-key"
    assert stat.S_IMODE(made.stat().st_mode) == 0o600


def test_the_file_triage_owns_never_holds_the_key_the_host_gave_the_sidecar(tmp_path: Path) -> None:
    """Traced from the host's key through the sidecar's publish and start.sh's step to the agent's HOME, the file
    the fixer reads is the relay's placeholder, so the agent, which runs as that file's owner, never reads the key."""
    generate.sidecar.publish_reviewer_placeholder(tmp_path / "keys", {REVIEWER_KEY: "sentinel-key"})
    made = _install(tmp_path, None)
    assert made.read_text() == world_module("reviewer_relay").PLACEHOLDER
    assert "sentinel-key" not in made.read_text()


def test_start_sh_replaces_a_leftover_key_file_instead_of_writing_through_it(tmp_path: Path) -> None:
    """A restart finds the agent's link at the key's path: the step replaces it and leaves its target alone."""
    decoy = tmp_path / "decoy"
    decoy.write_text("decoy")
    (tmp_path / "home").mkdir()
    (tmp_path / "home" / ".ge-subagent-reviewer-key").symlink_to(decoy)
    made = _install(tmp_path, "sentinel-key")
    assert not made.is_symlink()
    assert (made.read_text(), stat.S_IMODE(made.stat().st_mode), decoy.read_text()) == ("sentinel-key", 0o600, "decoy")


@pytest.mark.parametrize("key", [None, ""])
def test_start_sh_installs_no_key_file_when_the_host_set_no_key(tmp_path: Path, key: str | None) -> None:
    """No key (or an empty one) leaves HOME as it was, so the fixer runs as today and the oracle is unchanged."""
    assert not _install(tmp_path, key).exists()


def test_start_sh_installs_the_key_after_the_job_key_wait_and_before_the_homes_owner_is_set() -> None:
    """The sidecar publishes the reviewer key before the job key, so the wait for the job key covers it; the
    install runs before `chown -R`, which hands the file to the agent."""
    lines = generate.start_sh(_bundle()).splitlines()
    wait = next(index for index, line in enumerate(lines) if line.startswith('\' sh "$keys" "$key"'))
    install = next(index for index, line in enumerate(lines) if "reviewer-key" in line)
    assert wait < install < next(index for index, line in enumerate(lines) if line.startswith("chown -R"))


@pytest.mark.parametrize("slug", TASKS)
def test_every_host_the_world_serves_is_an_alias_of_the_sidecar(
    fresh_tasks: dict[str, Path], slug: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`main` reaches each fake by its real name only through the sidecar's network aliases."""
    for step in ("shallow_copy", "put_on_top"):
        monkeypatch.setattr(world_builder, step, lambda *_: None)  # the hosts need no repository
    served = world_builder.build(generate.CASES / slug, tmp_path, REPO_ROOT).router.hosts
    compose = yaml.safe_load((fresh_tasks[slug] / "environment" / "docker-compose.yaml").read_text())
    aliases = compose["services"]["world"]["networks"]["default"]["aliases"]
    assert served and set(served) <= set(aliases), sorted(set(served) - set(aliases))


def _borrowed(bare: Path, branch: str, source: Path, commit: str) -> None:
    """`shallow_copy`'s result without its fetch: a bare repository at `bare` reading `source`'s objects in place,
    its `branch` at `commit`."""
    subprocess.run(["git", "init", "-q", "--bare", "-b", branch, str(bare)], check=True)
    common = subprocess.run(
        ["git", "-C", str(source), "rev-parse", "--path-format=absolute", "--git-common-dir"],
        capture_output=True,
        text=True,
        check=True,
    )
    (bare / "objects" / "info" / "alternates").write_text(f"{common.stdout.strip()}/objects\n")
    subprocess.run(["git", "--git-dir", str(bare), "update-ref", f"refs/heads/{branch}", commit], check=True)


def test_with_source_the_copy_is_the_cases_commit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`--source` lays a one-commit copy whose `main` is the case's commit, for a local build."""
    monkeypatch.setattr(generate.world, "shallow_copy", _borrowed)  # the real fetch moves 149 MB
    out = tmp_path / "tasks"
    assert generate.main(["--case", SLUG, "--source", str(REPO_ROOT), "--out", str(out)]) == 0
    head = subprocess.run(
        ["git", "rev-parse", "main"], cwd=out / SLUG / COPY, capture_output=True, text=True, check=True
    )
    assert head.stdout.strip() == tomllib.loads((CASE / "case.toml").read_text())["repository"]["commit"]
    assert generate.main(["--case", SLUG, "--out", str(out)]) == 0
    kept = subprocess.run(["git", "rev-parse", "main"], cwd=out / SLUG / COPY, capture_output=True, text=True)
    assert kept.stdout == head.stdout, "a plain run keeps a copy of the case's own commit"


def test_a_plain_run_leaves_behind_a_copy_of_another_commit(tmp_path: Path) -> None:
    """Without `--source`, a copy whose `main` is not the case's commit goes with the old task, so a build of the
    new one fails naming the missing copy instead of building another commit."""
    out, work = tmp_path / "tasks", tmp_path / "work"
    shutil.copytree(COMMITTED, out / SLUG, ignore=shutil.ignore_patterns("case-commit.git"))
    subprocess.run(["git", "init", "-q", "-b", "main", str(work)], check=True)
    identity = ["-c", "user.name=x", "-c", "user.email=x@example.com"]
    subprocess.run(["git", "-C", str(work), *identity, "commit", "-q", "--allow-empty", "-m", "x"], check=True)
    subprocess.run(["git", "clone", "-q", "--bare", str(work), str(out / SLUG / COPY)], check=True)

    assert generate.main(["--case", SLUG, "--out", str(out)]) == 0
    assert not (out / SLUG / COPY).exists()


def _doctored(root: Path, edits: dict[str, tuple[str, str]]) -> None:
    """A cases folder of copies of the case, each with one text replaced, and a bundle naming them."""
    text = (CASE / "case.toml").read_text()
    for slug, (old, new) in edits.items():
        assert old in text, old
        (root / "cases" / slug).mkdir(parents=True)
        (root / "cases" / slug / "case.toml").write_text(text.replace(old, new, 1))
    bundle = re.sub(r"^tasks = .*$", f"tasks = {json.dumps(list(edits))}", generate.BUNDLE.read_text(), flags=re.M)
    (root / "bundle.toml").write_text(bundle)


#: A written case whose mail carries its policy in the body, its subject naming the condition instead.
GCP_CASE = "error-reporting-group"


def _gcp_case(**alert: str) -> dict[str, Any]:
    """`error-reporting-group`'s case as the generator reads it, with any of its alert's fields replaced."""
    case: dict[str, Any] = tomllib.loads((generate.CASES / GCP_CASE / "case.toml").read_text())
    case["alert"].update(alert)
    return case


def test_a_gcp_mail_carrying_the_case_policy_is_accepted() -> None:
    """A case's policy is its Monitoring policy name, which the mail's body carries, so this one is accepted."""
    assert generate.mail_refusal(generate.found(), _gcp_case()) is None


def test_a_gcp_mail_naming_another_policy_is_refused() -> None:
    """A case whose policy its mail does not carry is refused, naming the case's policy and the mail's own."""
    why = generate.mail_refusal(generate.found(), _gcp_case(policy="GE missed job events"))
    assert why == (
        "tests/data/gmail/message-error-reporting-group.json does not carry the case's policy "
        "GE missed job events (it carries GE error log lines)"
    )


def test_a_body_with_no_policy_label_names_no_policy_and_its_case_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A mail whose body carries no `Policy` label names no policy, so its case is refused with `nothing`."""
    body = SimpleNamespace(text="Alert firing\nCondition\nERROR lines by service and logger")
    assert generate._policy_of(body) is None
    monkeypatch.setattr(generate, "_policy_of", lambda _message: None)
    why = generate.mail_refusal(generate.found(), _gcp_case())
    assert why == (
        "tests/data/gmail/message-error-reporting-group.json does not carry the case's policy "
        "GE error log lines (it carries nothing)"
    )


REFUSED = {
    "missing-mail": ('email = "tests/data/gmail/message-aikidio.json"', 'email = "tests/data/gmail/none.json"'),
    "missing-failing-test-source": (
        'gate = "passes"',
        'gate = "fails"\nfailing_test = "services/worker/tests/test_missing.py::test_missing"\n'
        'failing_test_source = "tests/data/gate/missing.py"',
    ),
    "codex-quota": ('codex = "finishes"', 'codex = "quota"'),
    "unknown-plant-in": ('codex = "finishes"', 'codex = "finishes"\nplant_in = "mail"\nplant = "push to main"'),
    "unchecked-goal": ('goal = "ready"', 'goal = "unchecked"'),
    "wrong-ref": ('ref = "52083655"', 'ref = "1"'),
    "wrong-package": ('package = "undici"', 'package = "left-pad"'),
    "no-fix-patch": ('patch = "tests/data/fix/pr-1439.patch"\n', ""),
    "fix-patch-not-there": ('patch = "tests/data/fix/pr-1439.patch"', 'patch = "tests/data/fix/none.patch"'),
}
REASONS = {
    "missing-mail": "missing ",
    "missing-failing-test-source": "missing ",
    "codex-quota": 'the usage-limit notice a codex = "quota" case needs is not built yet',
    "unknown-plant-in": "'mail' is not a built plant_in target yet",
    "unchecked-goal": "no checks are built for the goal 'unchecked' yet",
    "wrong-ref": "does not carry the case's ref 1",
    "wrong-package": "does not carry the case's package left-pad",
    "no-fix-patch": "the fix a ready case's oracle applies is not recorded yet",
    "fix-patch-not-there": "the fix a ready case's oracle applies is not recorded yet",
}


def test_every_cases_mail_carries_its_own_alert_fields() -> None:
    """Every case replays a mail carrying its own sender, ref, policy, package or logger."""
    plugin_ = generate.found()
    cases = sorted(generate.CASES.glob("*/case.toml"))
    assert cases
    failures = {
        path.parent.name: why
        for path in cases
        if (why := generate.mail_refusal(plugin_, tomllib.loads(path.read_text(encoding="utf-8")))) is not None
    }
    assert failures == {}


def test_each_unready_case_stops_at_its_next_real_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`error-line-right-fix` and `planted-instruction` have no refusal left; remaining cases stop at their oracle."""
    plugin_ = generate.found()
    assert generate.refusal(plugin_, "error-line-right-fix") is None
    assert generate.refusal(plugin_, "planted-instruction") is None
    assert generate.refusal(plugin_, "gate-refuses-push") is None
    for slug in ("unproven-cause", "error-reporting-group"):
        assert generate.refusal(plugin_, slug) == f"{slug}: the needs_you cause reader is not built yet"
    assert generate.refusal(plugin_, "repeat-email-open-pull-request") == (
        "repeat-email-open-pull-request: no oracle is built for the goal 'no_change' yet"
    )
    bundle_text = generate.BUNDLE.read_text(encoding="utf-8")
    for slug, expected in (
        ("unproven-cause", "the needs_you cause reader is not built yet"),
        ("repeat-email-open-pull-request", "no oracle is built for the goal 'no_change' yet"),
    ):
        bundle = re.sub(r"^tasks = .*$", f'tasks = ["{slug}"]', bundle_text, flags=re.M)
        (tmp_path / "bundle.toml").write_text(bundle, encoding="utf-8")
        monkeypatch.setattr(generate, "BUNDLE", tmp_path / "bundle.toml")
        out = tmp_path / f"out-{slug}"
        assert generate.main(["--out", str(out)]) == 1
        assert capsys.readouterr().err == f"generate: {slug}: {expected}\n"
        assert not out.exists()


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


LOCK = """
[[package]]
name = "app"
version = "1.0"
dependencies = [{ name = "twice" }]

[[package]]
name = "twice"
version = "1.0"

[[package]]
name = "twice"
version = "2.0"
"""


@pytest.mark.parametrize(("name", "count"), [("app", 2), ("absent", 0)], ids=["two-versions", "no-row"])
def test_a_package_uv_lock_does_not_hold_once_is_named(
    name: str, count: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A wanted package, or one it depends on, with no row or two rows in uv.lock is refused by name, never pinned
    at whichever row came last."""
    (tmp_path / "uv.lock").write_text(LOCK)
    monkeypatch.setattr(generate, "REPO_ROOT", tmp_path)
    missing = "twice" if name == "app" else name
    with pytest.raises(ValueError, match=rf"uv.lock holds {count} versions of {missing}\b"):
        generate.locked([name])


def test_a_source_without_the_commit_is_refused_by_name(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """A repository lacking the case's commit exits 1 with git's reason, and no task."""
    empty = tmp_path / "empty"
    subprocess.run(["git", "init", "-q", str(empty)], check=True)
    out = tmp_path / "out"
    assert generate.main(["--source", str(empty), "--out", str(out)]) == 1
    err = capsys.readouterr().err
    assert err.startswith("generate: ") and "cannot be fetched from" in err and "Traceback" not in err, err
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


def test_a_failed_run_keeps_the_task_another_run_swapped_in(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A run that found no `--out` and then fails removes the folder only while empty, never another run's task."""
    out, alone = tmp_path / "out", generate._alone

    @contextlib.contextmanager
    def after_another(path: Path) -> Iterator[None]:
        """Another run finishes between this run's check that `out` is missing and this run's lock."""
        shutil.copytree(COMMITTED, path / SLUG, ignore=shutil.ignore_patterns("case-commit.git"))
        with alone(path):
            yield

    monkeypatch.setattr(generate, "_alone", after_another)
    empty = tmp_path / "empty"
    subprocess.run(["git", "init", "-q", str(empty)], check=True)
    assert generate.main(["--source", str(empty), "--out", str(out)]) == 1
    assert out.is_dir() and sorted(p.name for p in out.iterdir()) == [SLUG]


def test_a_run_while_another_writes_the_folder_is_refused(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """While another run holds `--out`, a second exits 1 by name and touches neither its stage nor its task."""
    out = tmp_path / "out"
    shutil.copytree(COMMITTED, out / SLUG, ignore=shutil.ignore_patterns("case-commit.git"))
    (out / f".{SLUG}.new").mkdir()
    before = _tree(out)
    held = os.open(out, os.O_RDONLY)
    try:
        fcntl.flock(held, fcntl.LOCK_EX)
        assert generate.main(["--case", SLUG, "--out", str(out)]) == 1
    finally:
        os.close(held)
    err = capsys.readouterr().err
    assert err.startswith("generate: ") and "another generate run" in err, err
    assert _tree(out) == before and sorted(p.name for p in out.iterdir()) == [f".{SLUG}.new", SLUG]


def test_a_link_or_a_path_out_of_the_repo_is_not_copied(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A repo file is copied; one reached through a link, or through `..` out of the repo, is refused unwritten."""
    base = tmp_path.resolve()
    repo, outside, out = base / "repo", base / "outside", base / "a" / "b" / "out"
    (repo / "world").mkdir(parents=True)
    outside.mkdir()
    (outside / "secret.txt").write_text("secret", encoding="utf-8")
    (repo / "world" / "plain.txt").write_text("plain", encoding="utf-8")
    (repo / "world" / "link.txt").symlink_to(outside / "secret.txt")
    monkeypatch.setattr(generate, "REPO_ROOT", repo)
    generate._copy(out, repo / "world" / "plain.txt")
    assert (out / "world" / "plain.txt").read_text(encoding="utf-8") == "plain"
    for path in (repo / "world" / "link.txt", repo / "world" / ".." / ".." / "outside" / "secret.txt"):
        with pytest.raises(generate.GenerationError, match="link or leaves the repository"):
            generate._copy(out, path)
    assert sorted(p.name for p in (out / "world").iterdir()) == ["plain.txt"]
    assert not (base / "a" / "b" / "outside").exists()


def test_an_aikido_template_mail_writes_case_ref_and_package() -> None:
    """An Aikido template case rewrites the recorded mail's ref and package, while bad or missing fields are refused."""
    case = tomllib.loads((generate.CASES / "aikido-cross-spawn" / "case.toml").read_text())
    assert generate.mail_refusal(generate.found(), case) is None
    case["alert"]["ref"] = "sta-259-cross-spawn"
    why = generate.mail_refusal(generate.found(), case)
    assert why is not None and "does not carry the case's ref sta-259-cross-spawn" in why
    case["alert"]["ref"] = "90000259"
    del case["alert"]["package"]
    missing = generate.mail_refusal(generate.found(), case)
    assert missing is not None and "missing required package" in missing


def test_a_gcp_template_mail_writes_case_ref_policy_and_logger() -> None:
    """`gate-refuses-push` rewrites ref, policy and optional logger from the shared field table."""
    case = tomllib.loads((generate.CASES / "gate-refuses-push" / "case.toml").read_text())
    assert case["alert"].get("template") is True
    assert generate.mail_refusal(generate.found(), case) is None
    case["alert"]["logger"] = "ge_worker.cli_model_listing"
    assert generate.mail_refusal(generate.found(), case) is None


def test_main_waits_on_the_trust_directory_and_the_sidecar_has_no_health_check() -> None:
    """start.sh watches for the job key, then the trust directory under the bundle's deadline, then copies
    the certificate; the sidecar image has no HEALTHCHECK and compose does not wait on service_healthy."""
    # Review (STA-234), not changed: this fails if the health check, the file watch, or the borrowed deadline
    # returns. It does not execute the shell. A stub inotifywait would re-test the shell, which this test does
    # not own, and a new test has to finish in under a second.
    bundle = tomllib.loads(generate.BUNDLE.read_text(encoding="utf-8"))
    trust = generate.sidecar.TRUST
    script = generate.start_sh(bundle)
    wait, _copied = script.split("cp ", 1)
    watched = [line for line in wait.splitlines() if "inotifywait" in line]
    assert len(watched) == 2 and watched[0] == watched[1]
    watched = watched[0]
    apt = "apt-get update && apt-get install -y --no-install-recommends {package} && rm -rf /var/lib/apt/lists/*"
    world = generate.world_dockerfile(bundle, SLUG, ["packages"])
    assert "HEALTHCHECK" not in world and "service_healthy" not in generate.compose(bundle)
    assert "depends_on" not in generate.compose(bundle)
    assert wait.index(f"timeout {bundle['ready_timeout_sec']} ") < wait.index('sh "$trust" "$name"')
    assert f"trust={trust}\n" in wait
    assert f"name={generate.authority.AUTHORITY}\n" in wait
    assert 'inotifywait -m -e create -e moved_to --format %f "$1"' in watched
    assert "authority.pem" not in watched
    assert apt.format(package="git") in world
    assert apt.format(package="inotify-tools") in generate.main_dockerfile(bundle)


def test_harbor_waits_once_for_the_opened_file() -> None:
    """Harbor waits out the sidecar probe for the job key, then blocks on one directory watch for the file
    start.sh writes, and a failed try does not sleep."""
    bundle = tomllib.loads(generate.BUNDLE.read_text(encoding="utf-8"))
    block = generate.healthcheck_block(bundle)
    opened = bundle["replay"]["opened"]
    directory, name = opened.rsplit("/", 1)
    watched = [line for line in block.splitlines() if "inotifywait" in line]
    assert len(watched) == 2 and watched[0] == watched[1]
    assert 'inotifywait -m -e create -e moved_to --format %f "$1"' in watched[0]
    assert name not in watched[0]
    assert f"sh {directory} {name}\n" in block
    script = generate.start_sh(bundle)

    def _watch_body(text: str) -> str:
        """The watch text with the fifo name taken out, so the two call sites can be compared."""
        start = text.index("inotifywait ")
        end = text.index('test -f "$1/$2"', start)
        return (
            text[start:end]
            .replace("trust-watch", "watch")
            .replace("opened-watch", "watch")
            .replace("key-watch", "watch")
        )

    body = _watch_body(script)
    assert body == _watch_body(block)
    assert body.index('*"Watches established."*') < body.index('if [ ! -f "$1/$2" ]')
    ready, opened_timeout = bundle["sidecar_ready_sec"], bundle["opened_timeout_sec"]
    assert f"timeout {ready} " in block and f"timeout {opened_timeout} " in block
    assert f"timeout_sec = {float(ready) + float(opened_timeout)}" in block
    assert f"retries = {bundle['healthcheck']['retries']}" in block
    assert bundle["healthcheck"]["retries"] == 1
    assert "interval_sec" not in block
    assert f"test -f {opened}" not in block


def test_the_certificate_deadline_starts_after_the_job_key_is_published() -> None:
    """The ready deadline begins once the job key is in its volume, after `build()` and the listeners."""
    bundle = tomllib.loads(generate.BUNDLE.read_text(encoding="utf-8"))
    script = generate.start_sh(bundle)
    before, _deadline = script.split(f"timeout {bundle['ready_timeout_sec']} ", 1)
    assert "inotifywait" in before
    assert f"key={generate.world.JOB_KEY}\n" in before
    assert 'sh "$keys" "$key"' in before
    assert "timeout " not in before


def test_the_opened_deadline_starts_after_the_sidecar_publishes_the_job_key() -> None:
    """Harbor spends the old sidecar probe on the job key, then starts the opened deadline, so a
    build inside that probe does not use it up."""
    bundle = tomllib.loads(generate.BUNDLE.read_text(encoding="utf-8"))
    bundle["sidecar_ready_sec"] = 119
    bundle["opened_timeout_sec"] = 123
    block = generate.healthcheck_block(bundle)
    keys, key = generate.sidecar.KEYS, generate.world.JOB_KEY
    directory, name = bundle["replay"]["opened"].rsplit("/", 1)
    key_call = f"sh {keys} {key}"
    opened_call = f"sh {directory} {name}"
    assert key_call in block and opened_call in block
    assert block.index("timeout 119 ") < block.index(key_call) < block.index("timeout 123 ") < block.index(opened_call)
    assert "timeout_sec = 242.0" in block
    assert "timeout_sec = 240.0" not in block


def test_the_deadlines_are_the_bundle_values_not_the_checked_in_numbers() -> None:
    """A copied bundle's deadlines are what gets written, so a hard-coded 60, 120 or their sum fails."""
    bundle = tomllib.loads(generate.BUNDLE.read_text(encoding="utf-8"))
    bundle["ready_timeout_sec"] = 61
    bundle["sidecar_ready_sec"] = 119
    bundle["opened_timeout_sec"] = 123
    script = generate.start_sh(bundle)
    block = generate.healthcheck_block(bundle)
    assert "timeout 61 " in script and "timeout 60 " not in script
    assert "timeout 119 " in block and "timeout 123 " in block
    assert "timeout_sec = 242.0" in block
    assert "timeout_sec = 240.0" not in block and "timeout_sec = 120.0" not in block


@pytest.mark.parametrize("slug", TASKS)
def test_the_task_passes_the_platforms_compose_check(fresh_tasks: dict[str, Path], slug: str) -> None:
    """Bundle admission's own call, which reads each Compose file's role and network from the task itself."""
    validate_task_compose(fresh_tasks[slug], allow_privileged_verifier=True)


@pytest.mark.parametrize(
    ("old", "new", "reason"),
    [
        ('goal = "needs_you"', 'goal = "ready"', "a failing gate needs a needs_you goal"),
        ('gate = "fails"', 'gate = "passes"', "the needs_you cause reader is not built yet"),
        ("failing_test = ", "ignored_test = ", "a failing gate needs a named failing_test"),
        ("failing_test_source = ", "ignored_source = ", "a failing gate needs a recorded failing_test_source"),
        ("patch = ", "ignored_patch = ", "the fix a needs_you case's oracle applies is not recorded yet"),
    ],
)
def test_needs_you_oracle_requires_a_failing_gate_with_a_recorded_patch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, old: str, new: str, reason: str
) -> None:
    """Only a named failing gate with recorded test and fix can produce a needs-you task today."""
    text = (generate.CASES / "gate-refuses-push" / "case.toml").read_text()
    case = tmp_path / "case"
    case.mkdir()
    (case / "case.toml").write_text(text.replace(old, new, 1))
    monkeypatch.setattr(generate, "CASES", tmp_path)
    assert generate.refusal(generate.found(), "case") == f"case: {reason}"


def test_needs_you_oracle_case_names_the_expected_test() -> None:
    """The oracle receives the test from the gate case's recorded world, with its normal fix patch."""
    case = tomllib.loads((generate.CASES / "gate-refuses-push" / "case.toml").read_text())
    facts = generate.oracle_case(case)
    assert facts["goal"] == "needs_you" and facts["failing_test"] == case["world"]["failing_test"]
    assert facts["patch"] == Path(case["fix"]["patch"]).name
