"""Run a copied prose-task verifier offline against a retained failing archive.
The task and historical archive are mounted read-only into disposable containers.
"""

import argparse
import subprocess

PROBE = r"""
import io, json, os, subprocess, tarfile
from pathlib import Path

case = os.environ["GUARD_CASE"]
if case == "historical":
    os.environ["APEX_COLLECT_PATH"] = "/source.tar.gz"
else:
    content = {"valid": b"A finished prose answer.", "blank": b" \n",
               "invalid_utf8": b"\xff"}[case]
    with tarfile.open("/tmp/apex_final.tar.gz", "w:gz") as archive:
        directory = tarfile.TarInfo("apex/pristine")
        directory.type = tarfile.DIRTYPE
        archive.addfile(directory)
        for name, data in [("app/answer.md", content),
                           ("filesystem/incidental.txt", b"changed file")]:
            entry = tarfile.TarInfo(name)
            entry.size = len(data)
            archive.addfile(entry, io.BytesIO(data))
run = subprocess.run(["bash", "/tests/test.sh"], capture_output=True, text=True)
reward_path = Path("/logs/verifier/reward.json")
if case in ("historical", "blank"):
    assert run.returncode == 0, (run.returncode, run.stdout, run.stderr)
    assert json.loads(reward_path.read_text()) == {"mean_score": 0.0, "reward": 0.0}
elif case == "valid":
    assert run.returncode == 1, (run.returncode, run.stdout, run.stderr)
    assert "explicit REWARDKIT_JUDGE and REWARDKIT_MODEL required" in run.stderr
    assert not reward_path.exists()
else:
    assert run.returncode == 1, (run.returncode, run.stdout, run.stderr)
    assert "could not check required prose answer" in run.stderr
    assert not reward_path.exists()
assert "[verifier] grading" not in run.stdout
print(json.dumps({"case": case, "passed": True, "judge_invoked": False}))
"""


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--task", required=True)
    parser.add_argument("--archive", required=True)
    args = parser.parse_args()
    from pathlib import Path

    tests = Path(args.task).resolve() / "tests"
    archive = Path(args.archive).resolve()
    assert (tests / "test.sh").is_file() and archive.is_file()
    for case in ("historical", "blank", "valid", "invalid_utf8"):
        subprocess.run(
            [
                "docker",
                "run",
                "--rm",
                "--network",
                "none",
                "--memory",
                "2g",
                "--cpus",
                "1",
                "-v",
                f"{tests}:/tests:ro",
                "-v",
                f"{archive}:/source.tar.gz:ro",
                "-e",
                f"GUARD_CASE={case}",
                "-e",
                "REWARDKIT_JUDGE=",
                "-e",
                "REWARDKIT_MODEL=",
                "--entrypoint",
                "python3",
                "sha256:1d75802f39f2e985352d557054af56df625989d2dc24def61a03cbbff49c08fd",
                "-c",
                PROBE,
            ],
            check=True,
            timeout=120,
        )


if __name__ == "__main__":
    main()
