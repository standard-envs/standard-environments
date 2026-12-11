"""The startup gate that job 3990fc52 would have tripped (ticket 138.D).

Two halves. The first is pure: given labels, does the worker refuse the right
images and start on the right ones? That runs everywhere and is what most of
this file is. The second is `docker`-marked and reads the *real* image -- its
labels, and then its RewardKit registry from inside the container, which is the
only measurement that can catch a label that was written correctly about an
image that is wrong.
"""

from __future__ import annotations

import importlib.util
import json
import logging
import os
import re
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path

import pytest

from ge_cli_core.harbor.scaffold import DEFAULT_VERIFIER_IMAGE
from ge_cli_core.models.job_env import (
    JOB_ENV_SELECTOR_VALUES,
    UNOFFERED_REWARDKIT_JUDGES,
)
from ge_core.pinned_clis import pinned_cli
from ge_worker.verifier_parity import (
    COMMIT_LABEL,
    JUDGES_LABEL,
    VERSION_LABEL,
    VerifierParityError,
    assert_verifier_parity,
    expected_judges,
    parity_failure,
    parse_manifest,
)

#: The tag scaffolded tasks and the worker use; the build script builds the same.
PARITY_IMAGE = DEFAULT_VERIFIER_IMAGE

REFERENCE = "ge-verifier:test"
GE_CRITERIA_PYPROJECT = (
    Path(__file__).parents[3] / "packages" / "ge-criteria" / "pyproject.toml"
)


def _labels(judges: str, **extra: str) -> dict[str, str]:
    return {
        JUDGES_LABEL: judges,
        COMMIT_LABEL: "72b1ef55bd6bc82e03989b8b033f8cfccb4cb6ca",
        VERSION_LABEL: "0.4.0",
        **extra,
    }


# --- the host side of the comparison ----------------------------------------


def test_expected_judges_is_the_selector_allowlist_not_a_second_list() -> None:
    """The set compared against is the one the API validates submissions with.

    Restating it would recreate the defect one layer up: a worker that agreed
    with an image about a judge list the API had never heard of.
    """
    assert expected_judges() == tuple(
        sorted(JOB_ENV_SELECTOR_VALUES["REWARDKIT_JUDGE"])
    )
    # Named explicitly so a silent narrowing of the allowlist is a failing test
    # here rather than a quiet loss of a judge everywhere.
    assert expected_judges() == ("agy", "claude-code", "codex")


# --- parsing -----------------------------------------------------------------


def test_labels_parse_into_a_sorted_manifest() -> None:
    manifest = parse_manifest(_labels("codex,agy,claude-code"))
    assert manifest.judges == ("agy", "claude-code", "codex")
    assert manifest.image_version == "0.4.0"
    assert manifest.rewardkit_commit == "72b1ef55bd6bc82e03989b8b033f8cfccb4cb6ca"
    assert manifest.labelled is True


def test_whitespace_and_empty_entries_do_not_become_judges() -> None:
    """`docker inspect` hands back whatever was in the LABEL, verbatim."""
    manifest = parse_manifest(_labels(" codex , agy ,, claude-code "))
    assert manifest.judges == ("agy", "claude-code", "codex")


def test_an_image_with_no_labels_is_unlabelled_not_judgeless() -> None:
    """0.3.0 has no parity labels, and that is not the same as having no judges.

    Collapsing the two would make every pre-0.4.0 image look like a mismatch
    and refuse the start, which is a fleet outage wearing a safety check's
    clothing.
    """
    for labels in (None, {}, {"org.opencontainers.image.title": "ge-verifier"}):
        manifest = parse_manifest(labels)
        assert manifest.judges == ()
        assert manifest.labelled is False


# --- the verdict -------------------------------------------------------------


def test_matching_judges_pass() -> None:
    manifest = parse_manifest(_labels(",".join(expected_judges())))
    assert parity_failure(manifest, REFERENCE) is None


def test_a_judge_the_platform_accepts_and_the_image_lacks_is_refused() -> None:
    """This is 3990fc52 exactly: host says agy, image has never heard of it."""
    manifest = parse_manifest(_labels("claude-code,codex"))
    failure = parity_failure(manifest, REFERENCE)
    assert failure is not None
    assert "agy" in failure
    assert REFERENCE in failure
    # The message has to say what it costs, or it reads as a version nit.
    assert "grading" in failure


def test_a_judge_the_image_has_and_the_platform_refuses_is_also_reported() -> None:
    """Harmless on its own, and the exact shape the first defect hid in.

    An image ahead of the allowlist is a capability nobody can reach. Tolerating
    it means tolerating the two sides disagreeing, which is the condition that
    let an unreachable-in-the-other-direction judge survive to a paid run.
    """
    manifest = parse_manifest(_labels("agy,claude-code,codex,gemini-cli"))
    failure = parity_failure(manifest, REFERENCE)
    assert failure is not None
    assert "gemini-cli" in failure


def test_an_unlabelled_image_is_not_a_mismatch() -> None:
    assert parity_failure(parse_manifest({}), REFERENCE) is None


# --- the startup gate --------------------------------------------------------


async def test_startup_refuses_a_labelled_mismatch(monkeypatch) -> None:
    monkeypatch.setattr(
        "ge_worker.verifier_parity.inspect_labels",
        _fake_inspect(_labels("claude-code,codex")),
    )
    with pytest.raises(VerifierParityError, match="agy"):
        await assert_verifier_parity(REFERENCE)


async def test_startup_accepts_a_labelled_match(monkeypatch) -> None:
    monkeypatch.setattr(
        "ge_worker.verifier_parity.inspect_labels",
        _fake_inspect(_labels(",".join(expected_judges()))),
    )
    manifest = await assert_verifier_parity(REFERENCE)
    assert manifest is not None and manifest.judges == expected_judges()


async def test_startup_reports_but_does_not_refuse_a_pre_parity_image(
    monkeypatch,
) -> None:
    """0.3.0 must still start a worker, loudly.

    Enforcement follows the image rather than a flag: the day the platform is
    pointed at a labelled verifier, the check turns itself on with nothing for
    anyone to remember.
    """
    monkeypatch.setattr("ge_worker.verifier_parity.inspect_labels", _fake_inspect({}))
    with _captured_reports() as reports:
        manifest = await assert_verifier_parity("ge-verifier:0.3.0")
    assert manifest is not None and manifest.labelled is False
    assert ("ERROR", True) in {
        (level, "no parity labels" in line) for level, line in reports
    }, reports


async def test_startup_reports_but_does_not_refuse_an_unreadable_image(
    monkeypatch,
) -> None:
    """No docker, or the image not pulled, is an ordinary CI box.

    Refusing there would make this check the most common reason a worker fails
    to start, which is how a safety check gets deleted.
    """
    monkeypatch.setattr(
        "ge_worker.verifier_parity.inspect_labels",
        _fake_inspect(None, "docker is not on PATH"),
    )
    with _captured_reports() as reports:
        assert await assert_verifier_parity(REFERENCE) is None
    # The control-plane image has no docker: an ERROR here fired at every start.
    assert [level for level, line in reports if "unchecked" in line] == ["WARNING"]


@contextmanager
def _captured_reports():
    """Records on the module's own logger, not through the root.

    Shared process state, found the hard way: these assertions passed alone and
    failed in the full worker suite. `caplog` reads a handler pytest installs
    on the *root* logger, so anything that reconfigures root hides the record.
    Worse, the suite runs Alembic, whose `fileConfig` call applies
    `disable_existing_loggers=True` -- the stdlib default -- which sets
    `.disabled` on every logger that already exists, including this one. A
    disabled logger drops the call before any handler is consulted, which is
    why attaching a handler and clearing `logging.disable` both looked like
    they should have worked and did not.

    Re-enabling it here is right for a test and would be wrong in the worker:
    if the worker ever runs migrations in-process, its logging goes silent for
    real, and the fix belongs at that call site rather than in a helper.
    """
    from ge_worker import verifier_parity

    captured: list[tuple[str, str]] = []

    class _Recorder(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            captured.append((record.levelname, record.getMessage()))

    logger = verifier_parity.logger
    handler = _Recorder(level=logging.WARNING)
    previous = (logger.level, logger.disabled, logging.root.manager.disable)
    logger.addHandler(handler)
    logger.setLevel(logging.WARNING)
    logger.disabled = False
    logging.disable(logging.NOTSET)
    try:
        yield captured
    finally:
        logger.removeHandler(handler)
        logger.setLevel(previous[0])
        logger.disabled = previous[1]
        logging.disable(previous[2])


def _fake_inspect(labels: dict[str, str] | None, unreadable: str | None = None):
    async def _inspect(_reference: str):
        return labels, unreadable

    return _inspect


# --- one pin, one place ------------------------------------------------------
#
# The parity check is the last line of defence. This is the first: the image
# cannot be built from a RewardKit that anything other than ge-core named.

REPO_ROOT = Path(__file__).resolve().parents[3]
VERIFIER_DOCKERFILE = REPO_ROOT / "images" / "verifier" / "Dockerfile"


def _build_script():
    """Load `scripts/build_verifier_image.py` by path; it is not importable.

    Registered in `sys.modules` before execution because its `@dataclass` is
    resolved under `from __future__ import annotations`, and dataclasses looks
    the defining module up by name to evaluate them.
    """
    name = "ge_build_verifier_image"
    if name in sys.modules:
        return sys.modules[name]
    path = REPO_ROOT / "scripts" / "build_verifier_image.py"
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def test_the_build_reads_the_commit_ge_core_declares() -> None:
    from ge_cli_core.harbor.pin import HarborPin

    build_script = _build_script()
    declared = HarborPin.parse(
        build_script.declared_rewardkit_spec(), distribution="harbor-rewardkit"
    )
    inputs = build_script.resolve("0.4.0", "ge-verifier", stage=False)
    assert inputs.rewardkit_commit == declared.commit
    assert inputs.build_args()["HOST_JUDGES"] == ",".join(expected_judges())
    assert inputs.build_args()["UNOFFERED_JUDGES"] == "fx"


def test_the_build_pins_the_litellm_uv_lock_resolves() -> None:
    """The judges' LiteLLM is the platform's pin, passed to the Dockerfile exactly."""
    import tomllib

    build_script = _build_script()
    locked = {
        package["version"]
        for package in tomllib.loads((REPO_ROOT / "uv.lock").read_text())["package"]
        if package["name"] == "litellm"
    }
    inputs = build_script.resolve("0.4.0", "ge-verifier", stage=False)
    assert {inputs.build_args()["LITELLM_VERSION"]} == locked
    dockerfile = (REPO_ROOT / "images" / "verifier" / "Dockerfile").read_text()
    assert '"litellm==${LITELLM_VERSION}"' in dockerfile


def test_the_build_default_tag_is_the_scaffold_default() -> None:
    """The documented build produces the image new tasks and the worker select."""
    build_script = _build_script()
    parser_defaults = build_script.resolve(
        build_script.DEFAULT_IMAGE_VERSION, build_script.DEFAULT_REPOSITORY, stage=False
    )
    assert parser_defaults.tag == DEFAULT_VERIFIER_IMAGE


def _pinned_spec(artifact) -> dict:
    """*artifact* as `pinned_clis.toml` holds it: url, digest, member, helpers and each
    companion's own spec, read from the row rather than from the build script."""
    return {
        "url": artifact.url,
        "digest": artifact.digest,
        "member": artifact.member,
        "helpers": list(artifact.helpers),
        "companions": {
            name: _pinned_spec(companion)
            for name, companion in artifact.companions.items()
        },
    }


def test_the_build_bakes_each_judge_cli_at_its_pinned_minimum() -> None:
    """`JUDGE_CLIS` is every offered CLI judge's `pinned_clis.toml` row per image arch,
    under RewardKit's command name, and `JUDGE_MINIMUMS` is the runner's minimum."""
    from rewardkit.judge_clis import JUDGE_CLIS

    from ge_core.pinned_clis import judge_minimum_env

    args = _build_script().resolve("0.4.0", "ge-verifier", stage=False).build_args()
    baked = {entry["judge"]: entry for entry in json.loads(args["JUDGE_CLIS"])}
    assert set(baked) == {j for j in expected_judges() if j in JUDGE_CLIS}
    for judge, entry in baked.items():
        row = pinned_cli(judge)
        assert row is not None
        assert (entry["binary"], entry["version"]) == (
            JUDGE_CLIS[judge].binary,
            row.version,
        )
        for arch, target in (("AMD64", "linux-x86_64"), ("ARM64", "linux-arm64")):
            assert entry["artifacts"][arch] == _pinned_spec(row.artifacts[target])
    minimums = dict(pair.split("=") for pair in args["JUDGE_MINIMUMS"].split(","))
    assert minimums == {
        judge: judge_minimum_env(judge)["REWARDKIT_JUDGE_MIN_VERSION"]
        for judge in baked
    }


def _fourth_judge(monkeypatch: pytest.MonkeyPatch, targets: tuple[str, ...]):
    """The build script with a fake fourth CLI judge, `newcli`, offered and registered,
    pinned for *targets* only."""
    from dataclasses import replace

    from rewardkit.judge_clis import JUDGE_CLIS

    build_script = _build_script()
    codex = pinned_cli("codex")
    assert codex is not None
    row = replace(
        codex,
        name="newcli",
        version="3.2.1",
        artifacts={t: codex.artifacts["linux-x86_64"] for t in targets},
    )
    monkeypatch.setattr(
        build_script, "host_judges", lambda: (*expected_judges(), "newcli")
    )
    monkeypatch.setitem(
        build_script.JUDGE_CLIS, "newcli", replace(JUDGE_CLIS["codex"], binary="newcli")
    )
    monkeypatch.setattr(
        build_script,
        "pinned_cli",
        lambda name: row if name == "newcli" else pinned_cli(name),
    )
    return build_script


def test_a_fourth_cli_judge_is_baked_from_the_registry_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A judge added to the selector, RewardKit's registry and `pinned_clis.toml` is
    baked and held to its minimum with no edit to the build or the Dockerfile."""
    build_script = _fourth_judge(monkeypatch, ("linux-x86_64", "linux-arm64"))

    args = build_script.judge_cli_args()

    newcli = [j for j in json.loads(args["JUDGE_CLIS"]) if j["judge"] == "newcli"]
    assert [(j["binary"], j["version"], sorted(j["artifacts"])) for j in newcli] == [
        ("newcli", "3.2.1", ["AMD64", "ARM64"])
    ]
    assert "newcli=3.2.1" in args["JUDGE_MINIMUMS"].split(",")


@pytest.mark.parametrize("targets", [("linux-x86_64",), ()])
def test_a_cli_judge_with_no_artifact_for_an_image_arch_stops_the_build(
    monkeypatch: pytest.MonkeyPatch, targets: tuple[str, ...]
) -> None:
    """A CLI judge the image cannot install for every architecture it is built for
    fails the build by name instead of shipping an image without it."""
    build_script = _fourth_judge(monkeypatch, targets)

    with pytest.raises(
        build_script.PinMismatch, match="CLI judge newcli pins no artifact"
    ):
        build_script.judge_cli_args()


@pytest.mark.parametrize(
    "passthrough",
    [
        ["--build-arg", "JUDGE_CLIS=[]"],
        ["--no-cache", "--build-arg=JUDGE_MINIMUMS=codex=9.9.9"],
        ["--build-arg", "IMAGE_VERSION"],
    ],
)
def test_a_passthrough_build_arg_cannot_override_a_derived_one(
    passthrough: list[str],
) -> None:
    """Docker keeps the last `--build-arg` of a name, so a passthrough naming one the
    script derives is refused rather than silently replacing the pin."""
    inputs = _build_script().resolve("0.4.0", "ge-verifier", stage=False)

    with pytest.raises(_build_script().PinMismatch, match="would override"):
        inputs.docker_command(passthrough)


def test_other_passthrough_flags_and_build_args_still_reach_docker() -> None:
    """Flags and build args the script does not derive pass through unchanged."""
    inputs = _build_script().resolve("0.4.0", "ge-verifier", stage=False)

    command = inputs.docker_command(["--no-cache", "--build-arg", "EXTRA=1"])

    assert command[-4:-1] == ["--no-cache", "--build-arg", "EXTRA=1"]


def test_the_dockerfile_takes_the_judge_clis_only_from_the_build() -> None:
    """The judge CLIs come only from `JUDGE_CLIS` through the digest-checking installer;
    no npm install or per-judge version argument remains to bypass it."""
    text = VERIFIER_DOCKERFILE.read_text()
    for name in ("JUDGE_CLIS", "JUDGE_MINIMUMS", "TARGETARCH"):
        assert re.search(rf"^ARG {name}$", text, re.MULTILINE), name
    assert "RUN python -I /opt/ge/install_judge_clis.py /usr/local/bin" in text
    body = "\n".join(
        line for line in text.splitlines() if not line.lstrip().startswith("#")
    )
    for unpinned in (
        "npm install",
        "@openai/codex",
        "@anthropic-ai/claude-code",
        "AGY_",
    ):
        assert unpinned not in body, unpinned
    assert "judge CLIs below their minimum" in text


def _judge_minimum_step() -> str:
    """The Dockerfile's judge-minimum RUN step, as the shell runs it."""
    joined = VERIFIER_DOCKERFILE.read_text().replace("\\\n", "")
    (step,) = [
        line.removeprefix("RUN ")
        for line in joined.splitlines()
        if line.startswith('RUN test -n "${JUDGE_MINIMUMS}"')
    ]
    return step


@pytest.mark.parametrize(
    ("codex", "passes"),
    [
        ("codex-cli 0.147.0", False),
        ("codex-cli 0.159.2", True),
        ("codex-cli 0.160.0", True),
    ],
)
def test_the_build_fails_when_a_baked_cli_is_below_its_minimum(
    tmp_path: Path, codex: str, passes: bool
) -> None:
    """The image's own minimum step, run against CLIs that print what the real ones do,
    stops the build for a stale codex and passes one at or above its minimum."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    outputs = {"codex": codex, "claude": "2.1.296 (Claude Code)", "agy": "1.4.2"}
    for name, output in outputs.items():
        (bin_dir / name).write_text(f"#!/bin/sh\necho '{output}'\n")
    (bin_dir / "python").write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
    for path in bin_dir.iterdir():
        path.chmod(0o755)
    env = {
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "JUDGE_MINIMUMS": "agy=1.4.2,claude-code=2.1.296,codex=0.159.2",
    }

    run = subprocess.run(
        ["sh", "-c", _judge_minimum_step()], env=env, capture_output=True, text=True
    )

    assert (run.returncode == 0) is passes, run.stderr
    if not passes:
        assert (
            "judge CLIs below their minimum: ['codex 0.147.0 < 0.159.2']" in run.stderr
        )


def _installer():
    """Load the image's judge installer, `images/verifier/install_judge_clis.py`."""
    path = REPO_ROOT / "images" / "verifier" / "install_judge_clis.py"
    spec = importlib.util.spec_from_file_location("ge_install_judge_clis", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _archive(members: dict[str, bytes]) -> bytes:
    """A gzip tar holding *members*."""
    import io
    import tarfile

    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        for name, body in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(body)
            tar.addfile(info, io.BytesIO(body))
    return buffer.getvalue()


@pytest.fixture
def judge_store(monkeypatch: pytest.MonkeyPatch):
    """The installer with its fetch answered from memory, plus a `newcli` entry whose
    artifacts differ per architecture and include a companion."""
    import hashlib

    installer = _installer()
    real_fetch = installer.fetch
    served: dict[str, bytes] = {}
    fetched: list[str] = []

    def fetch(url: str) -> bytes:
        """Serve *url* from memory, recording it; the real fetch judges its scheme."""
        if not url.startswith("https://"):
            return real_fetch(url)
        fetched.append(url)
        return served[url]

    def artifact(name: str, members: dict[str, bytes], member: str) -> dict:
        """Serve *members* as one archive and describe it as an artifact."""
        url = f"https://artifacts.test/{name}.tar.gz"
        served[url] = _archive(members)
        digest = "sha512:" + hashlib.sha512(served[url]).hexdigest()
        return {"url": url, "digest": digest, "member": member, "companions": {}}

    entry: dict = {"judge": "newcli", "binary": "newcli", "version": "3.2.1"}
    entry["artifacts"] = {}
    for arch in ("AMD64", "ARM64"):
        body = f"#!/bin/sh\necho 'newcli 3.2.1 ({arch})'\n".encode()
        spec = artifact(
            f"newcli-{arch}", {f"bin/newcli-{arch}": body}, f"bin/newcli-{arch}"
        )
        host = f"#!/bin/sh\necho host-{arch}\n".encode()
        spec["companions"] = {"newcli-host": artifact(f"host-{arch}", {"h": host}, "h")}
        entry["artifacts"][arch] = spec
    monkeypatch.setattr(installer, "fetch", fetch)
    return installer, entry, fetched


@pytest.mark.parametrize(
    ("targetarch", "arch"), [("amd64", "AMD64"), ("arm64", "ARM64")]
)
def test_the_image_installs_each_judge_from_its_target_architecture_s_artifact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, judge_store, targetarch, arch
) -> None:
    """For each `TARGETARCH` the installer fetches only that architecture's artifacts,
    writes the binary and its companion as executables, and checks the version."""
    installer, entry, fetched = judge_store
    monkeypatch.setenv("TARGETARCH", targetarch)
    monkeypatch.setenv("JUDGE_CLIS", json.dumps([entry]))

    assert installer.main(["install_judge_clis.py", str(tmp_path)]) == 0

    spec = entry["artifacts"][arch]
    assert fetched == [spec["companions"]["newcli-host"]["url"], spec["url"]][::-1]
    assert f"({arch})" in (tmp_path / "newcli").read_text()
    assert (tmp_path / "newcli-host").read_text().strip().endswith(f"host-{arch}")
    assert all(os.access(tmp_path / n, os.X_OK) for n in ("newcli", "newcli-host"))


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"digest": "sha512:" + "0" * 128}, "!= pinned"),
        ({"digest": "md5:abc"}, "sha256 or sha512"),
        ({"url": "http://artifacts.test/newcli-ARM64.tar.gz"}, "only https"),
        ({"member": "bin/missing"}, "has no file bin/missing"),
    ],
)
def test_the_image_refuses_an_artifact_that_is_not_the_pinned_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, judge_store, change, reason
) -> None:
    """A digest that does not match, a non-sha2 digest, a non-https url or a missing
    member stops the build by name with nothing written."""
    installer, entry, _ = judge_store
    entry["artifacts"]["ARM64"].update(change)
    monkeypatch.setenv("TARGETARCH", "arm64")
    monkeypatch.setenv("JUDGE_CLIS", json.dumps([entry]))

    with pytest.raises(installer.InstallRefused, match=reason):
        installer.install(entry, "ARM64", tmp_path)

    assert not (tmp_path / "newcli").exists()


def test_the_image_refuses_a_binary_that_does_not_report_its_pin(
    tmp_path: Path, judge_store
) -> None:
    """A verified artifact whose binary reports another version stops the build."""
    installer, entry, _ = judge_store
    entry["version"] = "3.2.2"

    with pytest.raises(installer.InstallRefused, match="not 3.2.2"):
        installer.install(entry, "AMD64", tmp_path)


@pytest.mark.parametrize(
    ("env", "reason"),
    [
        ({"TARGETARCH": "riscv64"}, "unsupported TARGETARCH=riscv64"),
        ({"JUDGE_CLIS": "not json"}, "JUDGE_CLIS is not JSON"),
        ({"JUDGE_CLIS": "[]"}, "JUDGE_CLIS names no judge"),
    ],
)
def test_the_image_install_fails_closed_on_what_it_cannot_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys, env, reason
) -> None:
    """An architecture with no artifacts, or a `JUDGE_CLIS` that is unreadable or
    empty, fails the build with its reason."""
    installer = _installer()
    monkeypatch.setenv("JUDGE_CLIS", json.dumps([{"judge": "x"}]))
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(installer, "fetch", pytest.fail)

    assert installer.main(["install_judge_clis.py", str(tmp_path)]) == 1
    assert reason in capsys.readouterr().err


def test_the_image_downloads_under_the_client_name_pinned_clis_sends(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The installer cannot import ge_core, so it repeats the client name
    `pinned_clis` sends in place of Python's default, which some hosts refuse."""
    import io

    from ge_core import pinned_clis

    installer = _installer()
    sent: list[object] = []

    # Code rule 2: every function gets a docstring, stubs included.
    def urlopen(request: object, timeout: float) -> io.BytesIO:
        """Record the request and serve a canned artifact."""
        sent.append(request)
        return io.BytesIO(b"artifact")

    monkeypatch.setattr(installer.urllib.request, "urlopen", urlopen)

    assert installer.fetch("https://downloads.example.test/a.tar.gz") == b"artifact"

    (request,) = sent
    assert isinstance(request, installer.urllib.request.Request), "bare URL"
    assert request.get_header("User-agent") == pinned_clis.USER_AGENT


def test_ge_criteria_declares_the_same_rewardkit_as_ge_core() -> None:
    """Criteria and the verifier must execute against one RewardKit tree."""
    build_script = _build_script()

    assert (
        build_script.declared_rewardkit_spec(GE_CRITERIA_PYPROJECT)
        == build_script.declared_rewardkit_spec()
    )


def test_the_dockerfile_names_no_rewardkit_version() -> None:
    """The regression guard for the defect itself.

    0.3.0 carried `harbor-rewardkit[all]==0.1.7` while ge-core pinned a fork
    commit. Both lines read as pins; together they were two Harbors. A version
    reappearing in this file -- in any pin shape -- puts it back, so the check
    is on the text rather than on anything the build happens to produce.
    """
    text = VERIFIER_DOCKERFILE.read_text()
    # Comments explain the history and must be allowed to quote the old pin.
    body = "\n".join(
        line for line in text.splitlines() if not line.lstrip().startswith("#")
    )
    assert not re.search(r"harbor-rewardkit\s*(\[[^\]]*\])?\s*[=<>~!]=", body), (
        "images/verifier/Dockerfile pins a RewardKit version again; the pin "
        "belongs to packages/ge-core/pyproject.toml and nowhere else"
    )
    assert not re.search(r"git\+https://\S*harbor-patches", body), (
        "the verifier build must not resolve the private fork itself; "
        "scripts/build_verifier_image.py stages a wheel for exactly that reason"
    )


# --- against the real image --------------------------------------------------


@pytest.mark.docker
async def test_the_built_image_labels_agree_with_the_host_registry() -> None:
    manifest = await assert_verifier_parity(PARITY_IMAGE)
    assert manifest is not None
    assert manifest.labelled is True
    assert manifest.judges == expected_judges()


@pytest.mark.docker
def test_the_built_image_registry_agrees_with_its_own_label() -> None:
    """The measurement a label cannot make about itself.

    The build asserts this too, which is where it has to fail. Asserting it
    again from outside is what makes the label trustworthy afterwards: a
    correct label on a wrong image is the one failure the label-only check
    cannot see.
    """
    completed = subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "--entrypoint",
            "python",
            PARITY_IMAGE,
            "-c",
            "import json;from rewardkit.agents import known_agents;"
            "print(json.dumps(sorted(known_agents())))",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    # The registry holds the offered judges plus the reviewed unoffered ones (fx).
    assert json.loads(completed.stdout.strip()) == sorted(
        {*expected_judges(), *UNOFFERED_REWARDKIT_JUDGES}
    )


@pytest.mark.docker
def test_the_built_image_has_agy_on_path_and_the_reference_fix() -> None:
    """Registration is not the same as being able to run.

    `agy` registered with no `agy` binary is 3990fc52 one step later: the judge
    resolves, then the CLI call fails. And `AgentJudge.reference` is the other
    half of the rebuild -- without it agent judges grade against a reference
    solution they are never shown, silently, on every rubric that sets one.
    """
    completed = subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "--entrypoint",
            "sh",
            PARITY_IMAGE,
            "-c",
            'agy --version && python -c "'
            "from rewardkit.models import AgentJudge;"
            "print('reference' in AgentJudge.model_fields)\"",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    version, has_reference = completed.stdout.strip().splitlines()
    agy = pinned_cli("agy")
    assert agy is not None
    assert version == agy.version, completed.stdout
    assert has_reference == "True", completed.stdout


@pytest.mark.docker
def test_the_built_image_names_a_failed_claude_judges_reason() -> None:
    """The image's own RewardKit reads the reason from a failed Claude CLI's envelope;
    0.4.0 printed the envelope's first 200 characters, which never reached it."""
    envelope = json.dumps(
        {
            "type": "result",
            "subtype": "success",
            "is_error": True,
            "duration_ms": 412,
            "duration_api_ms": 0,
            "num_turns": 1,
            "result": "Prompt is too long",
            "stop_reason": "stop_sequence",
            "session_id": "0b5c1f3e-2a7d-4c8e-9f61-3d2a8b7e4c10",
            "total_cost_usd": 0,
            "usage": {"input_tokens": 0, "output_tokens": 0},
        }
    )
    completed = subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "-i",
            "--entrypoint",
            "python",
            PARITY_IMAGE,
            "-c",
            "import sys;from rewardkit.agents import ClaudeCodeBackend;"
            "print(ClaudeCodeBackend._error_result(sys.stdin.read()))",
        ],
        input=envelope,
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.stdout.strip() == "Prompt is too long", completed.stderr


@pytest.mark.docker
def test_the_built_image_installs_the_litellm_uv_lock_resolves() -> None:
    """Review (PR 885): the Dockerfile text holding the pin does not prove the image
    installed it; the image's own provenance file must name the locked version."""
    completed = subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "--entrypoint",
            "cat",
            PARITY_IMAGE,
            "/etc/ge-verifier.json",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    installed = json.loads(completed.stdout)["packages"]["litellm"]
    assert installed == _build_script().locked_litellm_version()
