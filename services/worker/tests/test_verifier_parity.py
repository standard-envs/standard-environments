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
import re
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest

from ge_core.harbor.scaffold import DEFAULT_VERIFIER_IMAGE
from ge_core.models.job_env import JOB_ENV_SELECTOR_VALUES, UNOFFERED_REWARDKIT_JUDGES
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
    from ge_core.harbor.pin import HarborPin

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


def test_the_build_bakes_each_judge_cli_at_its_pinned_minimum() -> None:
    """The image bakes and asserts codex, claude-code and agy at the `pinned_clis.toml`
    rows the runner holds graders to, so offline grading installs none."""
    from ge_core.pinned_clis import judge_minimum_env, pinned_cli

    args = _build_script().resolve("0.4.0", "ge-verifier", stage=False).build_args()
    assert args["CODEX_CLI_VERSION"] == pinned_cli("codex").version
    assert args["CLAUDE_CODE_VERSION"] == pinned_cli("claude-code").version
    assert args["AGY_CLI_VERSION"] == pinned_cli("agy").version
    minimums = dict(pair.split("=") for pair in args["JUDGE_MINIMUMS"].split(","))
    assert minimums == {
        judge: judge_minimum_env(judge)["REWARDKIT_JUDGE_MIN_VERSION"]
        for judge in expected_judges()
    }
    for arch, target in (("AMD64", "linux-x86_64"), ("ARM64", "linux-arm64")):
        artifact = pinned_cli("agy").artifacts[target]
        assert args[f"AGY_URL_{arch}"] == artifact.url
        assert f"sha256:{args[f'AGY_SHA256_{arch}']}" == artifact.digest


def test_an_agy_row_without_an_arm64_archive_stops_the_build(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each image architecture fetches agy from its own pinned archive, so a row that
    lacks one fails the build instead of baking another architecture's binary."""
    from dataclasses import replace

    from ge_core.pinned_clis import pinned_cli

    build_script = _build_script()
    agy = pinned_cli("agy")
    assert agy is not None
    amd64_only = replace(agy, artifacts={"linux-x86_64": agy.artifacts["linux-x86_64"]})
    monkeypatch.setattr(
        build_script,
        "pinned_cli",
        lambda name: amd64_only if name == "agy" else pinned_cli(name),
    )

    with pytest.raises(build_script.PinMismatch, match="artifact for linux-arm64"):
        build_script.judge_cli_args()


def test_the_dockerfile_takes_the_judge_clis_only_from_the_build() -> None:
    """No judge CLI version or digest has a default the build could fall back to, and
    the build asserts each baked CLI meets its minimum."""
    text = VERIFIER_DOCKERFILE.read_text()
    for name in (
        "CODEX_CLI_VERSION",
        "CLAUDE_CODE_VERSION",
        "AGY_CLI_VERSION",
        "AGY_URL_AMD64",
        "AGY_URL_ARM64",
        "AGY_SHA256_AMD64",
        "AGY_SHA256_ARM64",
        "JUDGE_MINIMUMS",
    ):
        assert re.search(rf"^ARG {name}$", text, re.MULTILINE), name
    assert "judge CLIs below their minimum" in text


def _judge_minimum_step() -> str:
    """The Dockerfile's judge-minimum RUN step, as the shell runs it."""
    joined = VERIFIER_DOCKERFILE.read_text().replace("\\\n", "")
    (step,) = [
        line.removeprefix("RUN ")
        for line in joined.splitlines()
        if line.startswith("RUN ") and "JUDGE_MINIMUMS" in line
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


def _agy_fetch_step(scratch: Path) -> str:
    """The Dockerfile's agy fetch, as Python code, writing under *scratch*, not /tmp."""
    joined = VERIFIER_DOCKERFILE.read_text().replace("\\\n", "")
    (step,) = [
        line
        for line in joined.splitlines()
        if line.startswith("RUN ") and "AGY_URL_" in line
    ]
    code = step.split('python -c "', 1)[1].split('" ', 1)[0]
    return code.replace("/tmp", str(scratch))


@pytest.fixture
def agy_archives(tmp_path: Path) -> Iterator[dict[str, tuple[str, str, bytes]]]:
    """A distinct agy archive per Docker architecture, served over local HTTP, as
    (url, sha256, the `antigravity` member's bytes)."""
    import hashlib
    import http.server
    import io
    import tarfile
    import threading

    served: dict[str, bytes] = {}
    archives: dict[str, tuple[str, str, bytes]] = {}

    class Serve(http.server.BaseHTTPRequestHandler):
        """Answer each archive path with its bytes."""

        def do_GET(self) -> None:
            """Send the archive at this path, or 404."""
            body = served.get(self.path)
            self.send_response(200 if body is not None else 404)
            self.end_headers()
            self.wfile.write(body or b"")

        def log_message(self, *_args: object) -> None:
            """Keep the test output quiet."""

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Serve)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    for arch in ("AMD64", "ARM64"):
        member = f"#!/bin/sh\necho agy-{arch}\n".encode()
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
            info = tarfile.TarInfo("antigravity")
            info.size = len(member)
            tar.addfile(info, io.BytesIO(member))
        path = f"/agy_cli_linux_{arch.lower()}.tar.gz"
        served[path] = buffer.getvalue()
        url = f"http://127.0.0.1:{server.server_port}{path}"
        archives[arch] = (url, hashlib.sha256(served[path]).hexdigest(), member)
    yield archives
    server.shutdown()


@pytest.mark.parametrize(
    ("targetarch", "arch"), [("amd64", "AMD64"), ("arm64", "ARM64"), ("", "AMD64")]
)
def test_the_agy_fetch_takes_the_target_architecture_s_archive(
    tmp_path: Path,
    agy_archives: dict[str, tuple[str, str, bytes]],
    targetarch: str,
    arch: str,
) -> None:
    """The Dockerfile's own agy step, for each `TARGETARCH`, fetches and digest-checks
    that architecture's archive and unpacks its `antigravity`."""
    env = {"PATH": "/usr/bin:/bin", "TARGETARCH": targetarch}
    for name, (url, digest, _) in agy_archives.items():
        env |= {f"AGY_URL_{name}": url, f"AGY_SHA256_{name}": digest}

    run = subprocess.run(
        [sys.executable, "-I", "-c", _agy_fetch_step(tmp_path)],
        env=env,
        capture_output=True,
        text=True,
    )

    assert run.returncode == 0, run.stderr
    assert (tmp_path / "antigravity").read_bytes() == agy_archives[arch][2]
    assert agy_archives[arch][1] in run.stdout


def test_the_agy_fetch_refuses_a_digest_or_architecture_it_does_not_pin(
    tmp_path: Path, agy_archives: dict[str, tuple[str, str, bytes]]
) -> None:
    """An arm64 archive whose bytes miss its pinned digest stops the build before
    unpacking, and an architecture with no pinned archive is refused by name."""
    env = {"PATH": "/usr/bin:/bin", "TARGETARCH": "arm64"}
    for name, (url, digest, _) in agy_archives.items():
        env |= {f"AGY_URL_{name}": url, f"AGY_SHA256_{name}": digest}
    env["AGY_SHA256_ARM64"] = agy_archives["AMD64"][1]
    code = _agy_fetch_step(tmp_path)

    mismatch = subprocess.run(
        [sys.executable, "-I", "-c", code], env=env, capture_output=True, text=True
    )
    unknown = subprocess.run(
        [sys.executable, "-I", "-c", code],
        env={**env, "TARGETARCH": "riscv64"},
        capture_output=True,
        text=True,
    )

    assert mismatch.returncode != 0
    assert "agy agy_cli_linux_arm64.tar.gz: sha256" in mismatch.stderr
    assert not (tmp_path / "antigravity").exists()
    assert unknown.returncode != 0
    assert "unsupported TARGETARCH=RISCV64" in unknown.stderr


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
