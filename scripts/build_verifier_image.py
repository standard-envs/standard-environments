"""Build `images/verifier` from the pin ge-core declares -- never a second copy.

The image existed for months with `harbor-rewardkit[all]==0.1.7` written into
the Dockerfile while `packages/ge-core/pyproject.toml` pinned the fork. Both
lines looked like pins and neither was wrong on its own; together they were two
Harbors in one system. Job 3990fc52 is what that cost: the host accepted
`REWARDKIT_JUDGE=agy`, the container's RewardKit had never heard of `agy`, and
the judge fell through to litellm and failed the grade with `LLM Provider NOT
provided`. Nothing in either file was detectably stale, because neither file
knew the other existed.

So the Dockerfile no longer names a RewardKit. It takes the wheel filename and
the commit as build arguments with no defaults, and this script is what supplies
them -- read out of ge-core's `pyproject.toml`, parsed by the same `HarborPin`
parser the runtime uses, so "exact" means one thing everywhere. A branch or a
tag is refused here exactly as it is refused there.

A *wheel*, not a `git+https://` requirement, because the fork is private. Making
the image build resolve it would put a GitHub credential inside the build of a
container that runs untrusted task code, and would need `git` in the final
image. So the clone happens here, on a host that already holds that credential
for `uv sync`, and the image receives a file. The clone is verified to be at the
declared commit before anything is built from it.

Two other values travel the same way, for the same reason:

* `HOST_JUDGES` -- `JOB_ENV_SELECTOR_VALUES["REWARDKIT_JUDGE"]`, the set of
  judges the API will *accept* from a user. The build asserts the container's
  `rewardkit.agents.known_agents()` equals it plus `UNOFFERED_JUDGES` (the
  reviewed `UNOFFERED_REWARDKIT_JUDGES`, fx), so an image that cannot honour a
  selector the platform accepts fails to build rather than failing a paid run.
* `IMAGE_VERSION` -- the tag, recorded inside the image so a stored grade can
  be traced without the registry still holding it.
* `JUDGE_CLIS` -- each CLI judge's per-architecture `pinned_clis.toml` artifacts, which
  the image installs digest-checked, and `JUDGE_MINIMUMS`, the versions it asserts.

Usage:

    uv run python scripts/build_verifier_image.py --print     # resolve only
    uv run python scripts/build_verifier_image.py             # docker build

Everything after `--` is passed through to `docker build`, which is how you get
`--progress=plain`, `--platform`, or `--no-cache` without this script growing a
flag for each.
"""

from __future__ import annotations

import argparse
import json
import shlex
import shutil
import subprocess
import sys
import tempfile
import tomllib
from dataclasses import dataclass
from pathlib import Path

from rewardkit.judge_clis import JUDGE_CLIS

from ge_cli_core.harbor.pin import HarborPin
from ge_cli_core.harbor.scaffold import DEFAULT_VERIFIER_IMAGE
from ge_cli_core.models.job_env import (
    JOB_ENV_SELECTOR_VALUES,
    UNOFFERED_REWARDKIT_JUDGES,
)
from ge_core.pinned_clis import Artifact, pinned_cli

#: This file lives at `<repo>/scripts/`, and the docker build context is the
#: repo root -- the build copies `packages/ge-core` and `packages/ge-criteria`
#: out of this exact tree.
REPO_ROOT = Path(__file__).resolve().parents[1]
GE_CORE_PYPROJECT = REPO_ROOT / "packages" / "ge-core" / "pyproject.toml"
UV_LOCK = REPO_ROOT / "uv.lock"
DOCKERFILE = REPO_ROOT / "images" / "verifier" / "Dockerfile"
#: Inside the build context (the repo root) and inside `.gitignore`'s `.ge-data/`.
#: The Dockerfile copies this whole directory and deletes it in the same layer.
STAGE_DIR = REPO_ROOT / ".ge-data" / "verifier-stage"

#: The distribution whose pin the verifier installs. `harbor` itself is not in
#: the image: the verifier grades, it does not run trials.
REWARDKIT = "harbor-rewardkit"

#: The tag new tasks select, so the documented build produces exactly that image;
#: bump it in `ge_cli_core.harbor.scaffold` whenever the image's contents change.
DEFAULT_REPOSITORY, _, DEFAULT_IMAGE_VERSION = DEFAULT_VERIFIER_IMAGE.partition(":")


class PinMismatch(RuntimeError):
    """The declaration cannot produce a buildable, exact RewardKit spec."""


@dataclass(frozen=True)
class BuildInputs:
    """Everything the Dockerfile needs that is derived rather than written."""

    #: The repository the fork lives in, from the declared requirement.
    rewardkit_url: str
    #: The 40-hex commit the declaration names.
    rewardkit_commit: str
    #: Filename only. The Dockerfile resolves it inside the staged directory,
    #: so a path from this machine never reaches the image.
    rewardkit_wheel: str
    #: Sorted, comma-joined. The Dockerfile compares against this literally.
    host_judges: str
    #: Registered by RewardKit but not offered; the build expects exactly these extra.
    unoffered_judges: str
    #: The LiteLLM version `uv.lock` resolves, so the judges run the platform's pin.
    litellm_version: str
    #: The judge CLI build arguments, each from its `pinned_clis.toml` row.
    judge_clis: dict[str, str]
    image_version: str
    tag: str

    def build_args(self) -> dict[str, str]:
        return {
            "REWARDKIT_WHEEL": self.rewardkit_wheel,
            "REWARDKIT_COMMIT": self.rewardkit_commit,
            "HOST_JUDGES": self.host_judges,
            "UNOFFERED_JUDGES": self.unoffered_judges,
            "LITELLM_VERSION": self.litellm_version,
            **self.judge_clis,
            "IMAGE_VERSION": self.image_version,
        }

    def docker_command(self, passthrough: list[str]) -> list[str]:
        reserved = sorted(
            set(passthrough_build_args(passthrough)) & set(self.build_args())
        )
        if reserved:
            raise PinMismatch(
                f"passthrough --build-arg {', '.join(reserved)} would override what "
                "this script derives; change its source (a pin, --image-version)"
            )
        command = ["docker", "build", "-t", self.tag, "-f", str(DOCKERFILE)]
        for name, value in self.build_args().items():
            command += ["--build-arg", f"{name}={value}"]
        command += passthrough
        command.append(str(REPO_ROOT))
        return command


def locked_litellm_version(lock: Path = UV_LOCK) -> str:
    """The one `litellm` version `uv.lock` resolves; the image pins it exactly."""
    versions = {
        package["version"]
        for package in tomllib.loads(lock.read_text())["package"]
        if package["name"] == "litellm"
    }
    if len(versions) != 1:
        raise PinMismatch(
            f"{lock} resolves litellm to {sorted(versions)}, not one version"
        )
    return versions.pop()


def declared_rewardkit_spec(pyproject: Path = GE_CORE_PYPROJECT) -> str:
    """The `harbor-rewardkit` requirement, verbatim, from ge-core's declaration.

    The pyproject rather than installed metadata: this is a check on what the
    tree *declares*, and the build happens in environments where ge-core is not
    importable as a distribution but its source is right there.
    """
    declared = tomllib.loads(pyproject.read_text())["project"]["dependencies"]
    matches = [entry for entry in declared if _requirement_name(entry) == REWARDKIT]
    if len(matches) != 1:
        raise PinMismatch(
            f"{pyproject} declares {len(matches)} `{REWARDKIT}` requirements; "
            "the verifier build reads exactly one"
        )
    return matches[0].strip()


def _requirement_name(spec: str) -> str:
    """The distribution a requirement names, lowercased with separators fused."""
    head = spec.split("@")[0].split("==")[0].split(";")[0].strip()
    head = head.split("[")[0]
    return head.replace("_", "-").replace(".", "-").lower()


def stage_wheel(url: str, commit: str, stage: Path = STAGE_DIR) -> str:
    """Clone the declared commit, build the RewardKit wheel, return its filename.

    A blobless, no-checkout clone plus a depth-1 fetch of the one commit: the
    fork is Harbor's whole monorepo and the verifier needs one subdirectory of
    it. `git rev-parse HEAD` is checked against the declaration afterwards
    rather than trusted from the fetch, because a fetch that silently resolved
    something else would produce an image that lies about its own provenance --
    which is the failure mode this entire ticket is about.
    """
    if shutil.which("git") is None:
        raise PinMismatch("git is not on PATH; the fork cannot be staged")

    if stage.exists():
        shutil.rmtree(stage)
    stage.mkdir(parents=True)

    with tempfile.TemporaryDirectory(prefix="ge-rewardkit-") as scratch:
        checkout = Path(scratch) / "fork"
        _git(
            "clone",
            "--quiet",
            "--no-checkout",
            "--filter=blob:none",
            url,
            str(checkout),
        )
        _git("-C", str(checkout), "fetch", "--quiet", "--depth", "1", "origin", commit)
        _git("-C", str(checkout), "checkout", "--quiet", commit)

        head = _git("-C", str(checkout), "rev-parse", "HEAD").strip().lower()
        if head != commit:
            raise PinMismatch(f"{url} resolved to {head}, not the declared {commit}")

        source = checkout / "packages" / "rewardkit"
        if not (source / "pyproject.toml").is_file():
            raise PinMismatch(
                f"{commit} has no packages/rewardkit; the fork layout moved and "
                "the verifier build needs to be told where RewardKit lives now"
            )
        subprocess.run(
            ["uv", "build", "--quiet", "--wheel", "--out-dir", str(stage)],
            cwd=source,
            check=True,
        )

    wheels = sorted(stage.glob("*.whl"))
    if len(wheels) != 1:
        raise PinMismatch(
            f"expected exactly one wheel in {stage}, found {[w.name for w in wheels]}"
        )
    return wheels[0].name


def _git(*args: str) -> str:
    return subprocess.run(
        ["git", *args], check=True, capture_output=True, text=True
    ).stdout


def host_judges() -> tuple[str, ...]:
    """The judge names the platform accepts from a user, sorted.

    Read from the selector allowlist rather than from any list of CLIs baked
    into the image: the allowlist is what a submitted job is validated against,
    so it is the set the container has to be able to honour.
    """
    return tuple(sorted(JOB_ENV_SELECTOR_VALUES["REWARDKIT_JUDGE"]))


def passthrough_build_args(passthrough: list[str]) -> list[str]:
    """The names every `--build-arg` in *passthrough* sets, in either flag form."""
    names = []
    for index, flag in enumerate(passthrough):
        if flag == "--build-arg" and index + 1 < len(passthrough):
            names.append(passthrough[index + 1].split("=", 1)[0])
        elif flag.startswith("--build-arg="):
            names.append(flag.removeprefix("--build-arg=").split("=", 1)[0])
    return names


#: The Docker architecture each `pinned_clis.toml` Linux target is baked for.
IMAGE_TARGETS = {"AMD64": "linux-x86_64", "ARM64": "linux-arm64"}


def _artifact_spec(artifact: Artifact) -> dict[str, object]:
    """One artifact as `install_judge_clis.py` reads it."""
    return {
        "url": artifact.url,
        "digest": artifact.digest,
        "member": artifact.member,
        "helpers": list(artifact.helpers),
        "companions": {
            name: _artifact_spec(companion)
            for name, companion in sorted(artifact.companions.items())
        },
    }


def judge_cli_args() -> dict[str, str]:
    """`JUDGE_CLIS` and `JUDGE_MINIMUMS` for every CLI judge the platform offers; one
    without a pinned row, a command name or an artifact per image arch stops it."""
    judges = []
    for name in host_judges():
        if name not in JUDGE_CLIS:
            continue
        row, binary = pinned_cli(name), JUDGE_CLIS[name].binary
        if row is None or not binary:
            raise PinMismatch(
                f"CLI judge {name} has no pinned_clis.toml row or command"
            )
        missing = [t for t in IMAGE_TARGETS.values() if t not in row.artifacts]
        if missing:
            raise PinMismatch(f"CLI judge {name} pins no artifact for {missing}")
        artifacts = {
            arch: _artifact_spec(row.artifacts[target])
            for arch, target in IMAGE_TARGETS.items()
        }
        judges.append(
            {
                "judge": name,
                "binary": binary,
                "version": row.version,
                "artifacts": artifacts,
            }
        )
    if not judges:
        raise PinMismatch("the platform offers no CLI judge to bake")
    return {
        "JUDGE_CLIS": json.dumps(judges, sort_keys=True),
        "JUDGE_MINIMUMS": ",".join(f"{j['judge']}={j['version']}" for j in judges),
    }


def resolve(image_version: str, repository: str, *, stage: bool = True) -> BuildInputs:
    spec = declared_rewardkit_spec()
    pin = HarborPin.parse(spec, distribution=REWARDKIT)
    if pin.kind != "git" or pin.commit is None or pin.url is None:
        raise PinMismatch(
            f"{REWARDKIT} is pinned as {pin.identity}, which carries no fork; "
            "the agy judge and the [judge].reference fix exist only on the "
            "fork, so a released version cannot build a parity image"
        )
    wheel = stage_wheel(pin.url, pin.commit) if stage else ""
    return BuildInputs(
        rewardkit_url=pin.url,
        rewardkit_commit=pin.commit,
        rewardkit_wheel=wheel,
        host_judges=",".join(host_judges()),
        unoffered_judges=",".join(sorted(UNOFFERED_REWARDKIT_JUDGES)),
        litellm_version=locked_litellm_version(),
        judge_clis=judge_cli_args(),
        image_version=image_version,
        tag=f"{repository}:{image_version}",
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--image-version", default=DEFAULT_IMAGE_VERSION)
    parser.add_argument("--repository", default=DEFAULT_REPOSITORY)
    parser.add_argument(
        "--print",
        dest="print_only",
        action="store_true",
        help=(
            "resolve the build arguments and print them as JSON; stage nothing, "
            "clone nothing, build nothing"
        ),
    )
    parser.add_argument("passthrough", nargs="*", help="extra `docker build` flags")
    args = parser.parse_args(argv)

    inputs = resolve(args.image_version, args.repository, stage=not args.print_only)

    if args.print_only:
        print(
            json.dumps(
                {
                    "tag": inputs.tag,
                    "build_args": inputs.build_args(),
                    "command": shlex.join(inputs.docker_command(args.passthrough)),
                },
                indent=2,
                sort_keys=True,
            )
        )
        return 0

    command = inputs.docker_command(args.passthrough)
    print(shlex.join(command), flush=True)
    return subprocess.call(command)


if __name__ == "__main__":
    sys.exit(main())
