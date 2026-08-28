from __future__ import annotations

import json
import os
import runpy
import subprocess
import sys
import zipfile
from pathlib import Path

from pytest import MonkeyPatch

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPT = REPO_ROOT / "scripts" / "validate_beast_wheel.py"


def _compatible_wheel(
    tmp_path: Path,
    *,
    registered_agents: tuple[str, ...] = ("agy", "claude-code", "codex"),
    import_stdout: str | None = None,
    dependency_wheel: Path | None = None,
) -> Path:
    wheel = tmp_path / "harbor_rewardkit-9.9.9-py3-none-any.whl"
    agents = """
import json
import os
import tempfile
from pathlib import Path

__IMPORT_STDOUT__
__DEPENDENCY_IMPORT__

class AntigravityCLI:
    cli_name = "agy"

    def __init__(self):
        self.schema_path = None

    def build_command(self, prompt, schema, allowed_tools=(), cwd=None):
        fd, self.schema_path = tempfile.mkstemp(suffix=".json")
        os.close(fd)
        command = ["agy", "--dangerously-skip-permissions"]
        if cwd:
            command += ["--add-dir", str(Path(cwd).resolve())]
        command += ["--output-format", "json", "--json-schema", self.schema_path]
        effort = os.environ.get("AGY_MODEL_EFFORT")
        if effort:
            command += ["--effort", effort]
        return command + ["--print", prompt]

    def model_args(self, model):
        return ["--model", model]

    def parse_output(self, raw):
        return json.dumps(json.loads(raw)["structured_output"])

    def cleanup(self):
        if self.schema_path:
            Path(self.schema_path).unlink(missing_ok=True)

def known_agents():
    return frozenset(__REGISTERED_AGENTS__)

def get_agent(name):
    if name != "agy":
        raise ValueError(name)
    return AntigravityCLI()
"""
    agents = (
        agents.replace("__REGISTERED_AGENTS__", repr(registered_agents))
        .replace(
            "__IMPORT_STDOUT__",
            f"print({import_stdout!r})" if import_stdout is not None else "",
        )
        .replace(
            "__DEPENDENCY_IMPORT__",
            (
                "from beast_probe_dependency import PROBE_DEPENDENCY_READY\n"
                "assert PROBE_DEPENDENCY_READY"
                if dependency_wheel is not None
                else ""
            ),
        )
    )
    models = """
class AgentJudge:
    model_fields = {"reference": object()}
"""
    dependency_requirement = (
        f"Requires-Dist: ge-beast-probe-dependency @ {dependency_wheel.as_uri()}\n"
        if dependency_wheel is not None
        else ""
    )
    metadata = f"""Metadata-Version: 2.4
Name: harbor-rewardkit
Version: 9.9.9
Requires-Python: >=3.12
{dependency_requirement}"""
    wheel_metadata = """Wheel-Version: 1.0
Generator: ge-test
Root-Is-Purelib: true
Tag: py3-none-any
"""
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr("rewardkit/__init__.py", "")
        archive.writestr("rewardkit/agents.py", agents)
        archive.writestr("rewardkit/models.py", models)
        archive.writestr("harbor_rewardkit-9.9.9.dist-info/METADATA", metadata)
        archive.writestr("harbor_rewardkit-9.9.9.dist-info/WHEEL", wheel_metadata)
        archive.writestr("harbor_rewardkit-9.9.9.dist-info/RECORD", "")
    return wheel


def _probe_dependency_wheel(tmp_path: Path) -> Path:
    wheel = tmp_path / "ge_beast_probe_dependency-1.0.0-py3-none-any.whl"
    metadata = """Metadata-Version: 2.4
Name: ge-beast-probe-dependency
Version: 1.0.0
Requires-Python: >=3.12
"""
    wheel_metadata = """Wheel-Version: 1.0
Generator: ge-test
Root-Is-Purelib: true
Tag: py3-none-any
"""
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr(
            "beast_probe_dependency/__init__.py",
            "PROBE_DEPENDENCY_READY = True\n",
        )
        archive.writestr("ge_beast_probe_dependency-1.0.0.dist-info/METADATA", metadata)
        archive.writestr(
            "ge_beast_probe_dependency-1.0.0.dist-info/WHEEL", wheel_metadata
        )
        archive.writestr("ge_beast_probe_dependency-1.0.0.dist-info/RECORD", "")
    return wheel


def test_a_compatible_wheel_scores_full_capability_at_offline_coverage(
    tmp_path: Path,
) -> None:
    wheel = _compatible_wheel(tmp_path)

    completed = subprocess.run(
        [sys.executable, str(SCRIPT), str(wheel), "--json"],
        capture_output=True,
        text=True,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr
    report = json.loads(completed.stdout)
    assert report["status"] == "compatible"
    assert report["capability_score"] == 100.0
    assert report["validation_coverage"] == 80.0
    assert {
        check["name"]: (check["state"], check["weight"]) for check in report["checks"]
    } == {
        "wheel_archive": ("passed", 5),
        "rewardkit_import": ("passed", 10),
        "judge_registry": ("passed", 15),
        "agent_reference": ("passed", 15),
        "agy_command": ("passed", 20),
        "agy_result_parser": ("passed", 15),
        "agy_live": ("not_run", 20),
    }


def test_wheel_dependencies_are_installed_into_the_fresh_probe_target(
    tmp_path: Path,
) -> None:
    dependency = _probe_dependency_wheel(tmp_path)
    wheel = _compatible_wheel(tmp_path, dependency_wheel=dependency)

    completed = subprocess.run(
        [sys.executable, str(SCRIPT), str(wheel), "--json"],
        capture_output=True,
        text=True,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr
    report = json.loads(completed.stdout)
    assert report["status"] == "compatible"
    assert report["capability_score"] == 100.0


def test_install_timeout_is_configurable_and_reported(tmp_path: Path) -> None:
    wheel = _compatible_wheel(tmp_path)
    binary_dir = tmp_path / "bin"
    binary_dir.mkdir()
    uv = binary_dir / "uv"
    uv.write_text("#!/bin/sh\nsleep 1\n")
    uv.chmod(0o755)
    environment = os.environ.copy()
    environment["PATH"] = f"{binary_dir}{os.pathsep}{environment['PATH']}"

    completed = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            str(wheel),
            "--install-timeout",
            "0.05",
            "--json",
        ],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )

    assert completed.returncode == 2
    report = json.loads(completed.stdout)
    assert report["status"] == "rejected"
    assert report["checks"][1]["detail"] == "wheel install timed out after 0.05s"


def test_live_watchdog_timeout_preserves_checkpointed_offline_passes(
    tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    validator = runpy.run_path(str(SCRIPT))
    offline_probe = validator["_offline_probe"]
    function_globals = offline_probe.__globals__
    calls = 0

    def fake_run(
        command: list[str], **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        nonlocal calls
        calls += 1
        if calls == 1:
            return subprocess.CompletedProcess(command, 0, "", "")
        environment = kwargs["env"]
        assert isinstance(environment, dict)
        Path(environment["GE_WHEEL_PROBE_RESULT"]).write_text(
            json.dumps(
                {
                    "rewardkit_import": [True, "rewardkit imports"],
                    "judge_registry": [True, "registered=agy,claude-code,codex"],
                    "agent_reference": [True, "AgentJudge.reference available"],
                    "agy_command": [True, "command ok"],
                    "agy_result_parser": [True, "parser ok"],
                }
            )
        )
        raise subprocess.TimeoutExpired(command, kwargs["timeout"])

    monkeypatch.setattr(function_globals["shutil"], "which", lambda _name: "uv")
    monkeypatch.setattr(function_globals["subprocess"], "run", fake_run)

    outcomes = offline_probe(
        tmp_path / "harbor_rewardkit.whl",
        install_timeout=180.0,
        live_agy_model="gemini-3.7-flash-low",
        live_agy_effort="low",
        live_agy_timeout=0.1,
    )

    assert all(
        outcomes[name][0]
        for name in (
            "rewardkit_import",
            "judge_registry",
            "agent_reference",
            "agy_command",
            "agy_result_parser",
        )
    )
    assert outcomes["agy_live"] == (
        False,
        "live capability probe timed out after 5.1s",
    )


def test_an_authenticated_agy_call_raises_coverage_to_live_validated(
    tmp_path: Path,
) -> None:
    wheel = _compatible_wheel(tmp_path)
    binary_dir = tmp_path / "bin"
    binary_dir.mkdir()
    agy = binary_dir / "agy"
    agy.write_text(
        "#!/bin/sh\n"
        "printf '%s\\n' "
        '\'{"status":"SUCCESS","structured_output":'
        '{"score":"yes","reasoning":"live probe"}}\'\n'
    )
    agy.chmod(0o755)
    environment = os.environ.copy()
    environment["PATH"] = f"{binary_dir}{os.pathsep}{environment['PATH']}"

    completed = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            str(wheel),
            "--live-agy-model",
            "gemini-3.7-flash-low",
            "--live-agy-effort",
            "low",
            "--json",
        ],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr
    report = json.loads(completed.stdout)
    assert report["status"] == "live_validated"
    assert report["capability_score"] == 100.0
    assert report["validation_coverage"] == 100.0
    assert report["checks"][-1]["state"] == "passed"
    assert "live probe" in report["checks"][-1]["detail"]


def test_a_failed_live_call_is_distinct_from_offline_wheel_compatibility(
    tmp_path: Path,
) -> None:
    wheel = _compatible_wheel(tmp_path)
    binary_dir = tmp_path / "bin"
    binary_dir.mkdir()
    agy = binary_dir / "agy"
    agy.write_text("#!/bin/sh\necho 'Please sign in' >&2\nexit 1\n")
    agy.chmod(0o755)
    environment = os.environ.copy()
    environment["PATH"] = f"{binary_dir}{os.pathsep}{environment['PATH']}"

    completed = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            str(wheel),
            "--live-agy-model",
            "gemini-3.7-flash-low",
            "--live-agy-effort",
            "low",
            "--json",
        ],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )

    assert completed.returncode == 3
    report = json.loads(completed.stdout)
    assert report["status"] == "compatible"
    assert report["live_validation"] == "failed"
    assert report["capability_score"] == 80.0
    assert report["validation_coverage"] == 100.0
    assert report["checks"][-1]["state"] == "failed"
    assert "Please sign in" in report["checks"][-1]["detail"]


def test_a_wheel_that_cannot_be_installed_is_rejected_before_capability_claims(
    tmp_path: Path,
) -> None:
    source = _compatible_wheel(tmp_path)
    broken_dir = tmp_path / "broken"
    broken_dir.mkdir()
    broken = broken_dir / source.name
    with zipfile.ZipFile(source) as readable, zipfile.ZipFile(broken, "w") as writable:
        for name in readable.namelist():
            if not name.endswith(".dist-info/WHEEL"):
                writable.writestr(name, readable.read(name))

    completed = subprocess.run(
        [sys.executable, str(SCRIPT), str(broken), "--json"],
        capture_output=True,
        text=True,
        check=False,
    )

    assert completed.returncode == 2
    report = json.loads(completed.stdout)
    assert report["status"] == "rejected"
    checks = {check["name"]: check for check in report["checks"]}
    assert checks["wheel_archive"]["state"] == "passed"
    assert checks["rewardkit_import"]["state"] == "failed"
    assert "install" in checks["rewardkit_import"]["detail"].lower()
    assert checks["judge_registry"]["state"] == "not_run"


def test_a_wheel_missing_a_required_judge_is_rejected_with_a_partial_score(
    tmp_path: Path,
) -> None:
    wheel = _compatible_wheel(
        tmp_path,
        registered_agents=("claude-code", "codex"),
    )

    completed = subprocess.run(
        [sys.executable, str(SCRIPT), str(wheel), "--json"],
        capture_output=True,
        text=True,
        check=False,
    )

    assert completed.returncode == 2
    report = json.loads(completed.stdout)
    assert report["status"] == "rejected"
    assert report["capability_score"] == 81.2
    assert report["validation_coverage"] == 80.0
    checks = {check["name"]: check for check in report["checks"]}
    assert checks["judge_registry"]["state"] == "failed"
    assert "claude-code,codex" in checks["judge_registry"]["detail"]


def test_import_time_stdout_does_not_corrupt_the_probe_result(tmp_path: Path) -> None:
    wheel = _compatible_wheel(tmp_path, import_stdout="rewardkit import notice")

    completed = subprocess.run(
        [sys.executable, str(SCRIPT), str(wheel), "--json"],
        capture_output=True,
        text=True,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr
    report = json.loads(completed.stdout)
    assert report["status"] == "compatible"
    assert report["capability_score"] == 100.0
    assert report["validation_coverage"] == 80.0
