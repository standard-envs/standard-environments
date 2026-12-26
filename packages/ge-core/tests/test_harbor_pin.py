"""The Harbor pin, in both shapes it is allowed to take (tickets 002, 125).

`==` was the only shape until the agy patches -- a rewritten `antigravity-cli`
adapter and rewardkit's `agy` judge backend -- landed in a fork nobody has
released. A git pin at an exact commit is what carries them, and ticket 125
called out ahead of time that `pinned_harbor_version()` would refuse to read
one and take `se doctor` and 002's drift check offline with it.

The invariant survives the change of shape: exactly one declared pin, and it
names one immutable thing. A commit is a *stricter* pin than a version -- a
release can be yanked and re-uploaded under the same number, a SHA cannot -- so
this widens what rule 1 accepts without weakening it. A branch or a tag is the
thing that would weaken it, and is refused by name.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx

# Module scope: litellm takes ~2 s to import, so it loads at collection, not in a test.
# rewardkit names stay in each test, so a bad pin fails that test, not collection.
import litellm
import pytest

from ge_cli_core.harbor import pin as pin_module
from ge_cli_core.harbor.pin import (
    HarborPin,
    PinUnreadable,
    harbor_pin,
    pinned_harbor_version,
)

_SHA = "a0d8bd286d9541694fec0fb1e5e5da8969ace0c2"
_FORK = "https://github.com/standard-envs/harbor-patches"


def _declaring(requirement: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pin_module, "requires", lambda _distribution: [requirement])


# --- the version shape -------------------------------------------------------


@pytest.mark.parametrize(
    ("requirement", "expected"),
    [
        ("harbor==0.21.0", "0.21.0"),
        # Case-insensitive name and generous whitespace, both of which real
        # build backends emit.
        ("Harbor == 0.21.0", "0.21.0"),
        ("harbor==0.21.0", "0.21.0"),
    ],
)
def test_a_version_pin_still_reads_as_it_always_did(
    monkeypatch: pytest.MonkeyPatch, requirement: str, expected: str
) -> None:
    _declaring(requirement, monkeypatch)
    monkeypatch.setattr(pin_module, "version", lambda _distribution: expected)
    pin = harbor_pin()
    assert pin == HarborPin(kind="version", version=expected, url=None, commit=None)
    assert pinned_harbor_version() == expected


def test_a_range_is_still_refused() -> None:
    for spec in ("harbor>=0.21.0", "harbor~=0.21", "harbor<1.0,>=0.21"):
        with pytest.raises(PinUnreadable, match="exact"):
            HarborPin.parse(spec)


# --- the git shape -----------------------------------------------------------


def test_a_git_pin_reads_as_a_url_and_an_exact_commit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _declaring(f"harbor @ git+{_FORK}@{_SHA}", monkeypatch)
    assert harbor_pin() == HarborPin(kind="git", version=None, url=_FORK, commit=_SHA)


@pytest.mark.parametrize(
    "requirement",
    [
        f"harbor@git+{_FORK}@{_SHA}",
        f"harbor  @  git+{_FORK}@{_SHA}",
        f"harbor @ git+{_FORK}.git@{_SHA}",
        f"harbor @ git+{_FORK}@{_SHA}#subdirectory=src",
        f"harbor @ git+ssh://git@github.com/standard-envs/harbor-patches@{_SHA}",
        f"HARBOR @ GIT+{_FORK}@{_SHA.upper()}",
    ],
)
def test_git_pin_parsing_tolerates_the_spellings_metadata_produces(
    requirement: str,
) -> None:
    """`Requires-Dist` normalises inconsistently across build backends.

    Every form here names the same commit, so every form has to read as the
    same pin -- including the uppercase SHA, which is the same object.
    """
    pin = HarborPin.parse(requirement)
    assert pin.kind == "git"
    assert pin.commit == _SHA


def test_git_pin_is_exact() -> None:
    """A branch or tag in place of a SHA is refused -- a branch is a range.

    Ticket 125's named acceptance. This is the whole reason the git shape is
    allowed at all: `@main` resolves to a different tree every time somebody
    pushes, which is the package-hijack surface rule 1 exists to close, and it
    would do it while *looking* like a pin.
    """
    for ref in ("main", "fix/antigravity-adapter-and-agy-judge", "v0.21.0", "HEAD"):
        with pytest.raises(PinUnreadable, match="exact 40-character commit"):
            HarborPin.parse(f"harbor @ git+{_FORK}@{ref}")


def test_a_git_url_with_no_ref_at_all_is_refused() -> None:
    """No ref is the worst case: it silently means the default branch."""
    with pytest.raises(PinUnreadable, match="exact 40-character commit"):
        HarborPin.parse(f"harbor @ git+{_FORK}")


def test_an_abbreviated_sha_is_refused() -> None:
    """Seven hex characters collide; forty do not, and uv writes forty."""
    with pytest.raises(PinUnreadable, match="exact 40-character commit"):
        HarborPin.parse(f"harbor @ git+{_FORK}@a0d8bd2")


def test_a_non_git_direct_reference_is_refused() -> None:
    """A URL to a wheel or an sdist names a file that can be replaced."""
    with pytest.raises(PinUnreadable, match="git"):
        HarborPin.parse("harbor @ https://example.invalid/harbor-0.21.0.whl")


# --- what the rest of the platform asks the pin ------------------------------


def test_pinned_harbor_version_fails_loudly_when_harbor_is_absent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Harbor is required, so absence is a broken environment, not a minimal one.

    An earlier design answered this from the declaration alone so it could work
    without Harbor installed. The principal removed that mode (2026-08-26), and
    with it the reason: a silent stamp would produce an artifact naming a
    Harbor version nothing verified.
    """
    from importlib.metadata import PackageNotFoundError

    def absent(_name: str) -> str:
        raise PackageNotFoundError("harbor")

    monkeypatch.setattr(pin_module, "version", absent)

    with pytest.raises(PinUnreadable, match="harbor is not installed"):
        pinned_harbor_version()


def test_a_missing_platform_distribution_reads_as_no_declared_pin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without `ge-core` metadata, as in a standalone `se`, the pin is undeclared."""
    from importlib.metadata import PackageNotFoundError

    from ge_cli_core.harbor.pin import PinNotDeclared

    def absent(name: str) -> list[str]:
        """Report the platform distribution missing."""
        raise PackageNotFoundError(name)

    monkeypatch.setattr(pin_module, "requires", absent)

    with pytest.raises(PinNotDeclared, match="ge-core is not installed") as raised:
        pin_module.harbor_pin()
    assert isinstance(raised.value, PinUnreadable)


def test_the_missing_harbor_message_says_what_to_install(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The refusal names the supported release, not a platform dependency."""
    from importlib.metadata import PackageNotFoundError

    def absent(name: str) -> str:
        """Report Harbor missing."""
        raise PackageNotFoundError(name)

    monkeypatch.setattr(pin_module, "version", absent)

    with pytest.raises(PinUnreadable) as raised:
        pinned_harbor_version()
    assert f"install Harbor {pin_module.HARBOR_PINNED_VERSION}" in str(raised.value)
    assert "ge-core" not in str(raised.value)


def test_pinned_harbor_version_reports_the_installed_release(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(pin_module, "version", lambda _name: "0.21.0")
    assert pinned_harbor_version() == "0.21.0"


def test_the_stamp_is_a_property_of_the_declaration_not_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The stamp mechanism: derived from the declared pin, consulting nothing installed.

    **Not a claim that a Harbor-less environment is supported.** It is not
    (principal ruling, 2026-08-26), and `pinned_harbor_version()` fails loudly
    there -- see the test above. This is the narrower and load-bearing fact:
    the stamp answers *what did we declare*, which the scaffold review gate
    depends on being answerable independently of what happens to be installed.
    If the gate read the environment, a drifted install could satisfy the
    review of a pin it does not match, which is the failure the gate exists to
    prevent.
    """
    from importlib.metadata import PackageNotFoundError

    def unavailable(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("the stamp must not consult the environment")

    def absent(_name: str) -> str:
        raise PackageNotFoundError("harbor")

    # Both environment readers are made hostile: one asserts if touched, and
    # the other reproduces a genuinely missing distribution.
    monkeypatch.setattr(pin_module, "distribution", unavailable)
    monkeypatch.setattr(pin_module, "version", absent)

    assert HarborPin.parse(f"harbor @ git+{_FORK}@{_SHA}").stamp == f"git+{_SHA[:12]}"
    assert HarborPin.parse("harbor==0.21.0").stamp == "0.21.0"

    # And through the declaration reader, which reads ge-core's metadata only.
    _declaring(f"harbor @ git+{_FORK}@{_SHA}", monkeypatch)
    assert harbor_pin().stamp == f"git+{_SHA[:12]}"


def test_the_stamp_of_a_version_pin_is_the_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _declaring("harbor==0.21.0", monkeypatch)
    assert harbor_pin().stamp == "0.21.0"
    assert HarborPin.parse("harbor==0.21.0").stamp == "0.21.0"


def test_the_stamp_distinguishes_two_commits_of_the_same_version() -> None:
    """Why the stamp is not the version.

    A fork commit and its upstream base both report 0.21.0, so a stamp that
    were the version could not tell them apart -- and the scaffold review gate
    that compares stamps would let a fork bump through unnoticed.
    """
    one = HarborPin.parse(f"harbor @ git+{_FORK}@{'a' * 40}").stamp
    two = HarborPin.parse(f"harbor @ git+{_FORK}@{'b' * 40}").stamp
    assert one != two


def test_identity_says_which_shape_it_is(monkeypatch: pytest.MonkeyPatch) -> None:
    """`se doctor` prints this, so it has to be readable by a person."""
    assert HarborPin.parse("harbor==0.21.0").identity == "harbor==0.21.0"
    identity = HarborPin.parse(f"harbor @ git+{_FORK}@{_SHA}").identity
    assert identity == f"{_FORK}@{_SHA}"


def test_a_missing_harbor_requirement_says_the_pin_has_moved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _declaring("httpx==0.28.1", monkeypatch)
    with pytest.raises(PinUnreadable, match="no unconditional `harbor`"):
        harbor_pin()


def test_a_conditional_harbor_requirement_is_not_the_pin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An extra would reintroduce the optional mode through the back door.

    "There should be no harbor less anything" (principal, 2026-08-26). A marker
    -- an extra, a platform condition, anything -- describes an environment
    where the requirement does not apply, which is precisely the mode the
    ruling removed. So a marked entry is not accepted as the pin.
    """
    _declaring(f"harbor @ git+{_FORK}@{_SHA} ; extra == 'harbor'", monkeypatch)
    with pytest.raises(PinUnreadable, match="no unconditional `harbor`"):
        harbor_pin()


# --- against the real declaration --------------------------------------------


def test_the_declared_pin_is_the_one_this_checkout_installed() -> None:
    """The drift check, restated for a git pin (002's grep-uniqueness rule).

    Version equality was the check while the pin was a version. It cannot be
    now: a fork's `harbor.__version__` still reads `0.21.0`, so comparing it
    to the base would pass while running an arbitrary tree. PEP 610's
    `direct_url.json` records the commit uv actually resolved, which is the
    same fact the declaration names -- and a stronger one.
    """
    pin = harbor_pin()
    if pin.kind == "version":
        assert pinned_harbor_version() == pin.version
        return
    assert pin_module.installed_harbor_commit() == pin.commit


# --- the extra carries more than one distribution ---------------------------


def test_the_pin_is_selected_by_name_not_by_position(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`Requires-Dist` order is a build-backend detail, not a contract.

    The extra also pins `harbor-rewardkit`, where `agy`'s judge backend lives.
    Taking the first entry under the marker worked only while `harbor` sorted
    first, and `harbor-rewardkit @ ...` does not even parse as a harbor pin.
    """
    monkeypatch.setattr(
        pin_module,
        "requires",
        lambda _d: [
            f"harbor-rewardkit @ git+{_FORK}@{_SHA}#subdirectory=packages/rewardkit",
            f"harbor @ git+{_FORK}@{_SHA}",
        ],
    )
    assert harbor_pin().commit == _SHA


def test_a_companion_pinned_to_a_different_commit_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Half a fork is not a pin.

    An agent adapter from one tree and a judge from another is two Harbors in
    one run, and it would surface as a judge that grades differently rather
    than as anything resembling a version problem.
    """
    other = "b" * 40
    monkeypatch.setattr(
        pin_module,
        "requires",
        lambda _d: [
            f"harbor @ git+{_FORK}@{_SHA}",
            f"harbor-rewardkit @ git+{_FORK}@{other}#subdirectory=packages/rewardkit",
        ],
    )
    with pytest.raises(PinUnreadable, match="one fork commit"):
        harbor_pin()


def test_a_companion_must_be_exact_too(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        pin_module,
        "requires",
        lambda _d: [
            f"harbor @ git+{_FORK}@{_SHA}",
            f"harbor-rewardkit @ git+{_FORK}@main",
        ],
    )
    with pytest.raises(PinUnreadable, match="exact 40-character commit"):
        harbor_pin()


def test_the_agy_judge_backend_is_actually_installed() -> None:
    """The reason the second pin exists, asserted against the live registry.

    Harbor declares `harbor-rewardkit` as a workspace source, which applies
    only inside Harbor's own repo -- so installing `harbor` from git brought
    the agent adapter and left the judge behind, and `known_agents()` still
    answered `codex, claude-code`. Nothing about the harbor pin alone would
    have said so.
    """
    from rewardkit import agents
    from rewardkit.models import AgentJudge

    assert "agy" in agents.known_agents()
    backend = agents.get_agent(AgentJudge(agent="agy"))
    assert backend.cli_name == "agy"


@pytest.mark.parametrize("extras", ["dspy", "dspy,computer-1"])
@pytest.mark.parametrize("whitespace", ["", " ", "\t"])
def test_optional_runtime_extras_preserve_exact_git_pin(extras, whitespace):
    pin = HarborPin.parse(f"harbor{whitespace}[{extras}] @ git+{_FORK}@{_SHA}")
    assert pin.commit == _SHA
    with pytest.raises(PinUnreadable):
        HarborPin.parse(f"harbor{whitespace}[{extras}] @ git+{_FORK}@main")


@pytest.mark.parametrize("whitespace", ["", " ", "\t"])
def test_optional_runtime_extras_preserve_exact_version_pin(whitespace):
    pin = HarborPin.parse(f"harbor{whitespace}[dspy] == 0.22.0")
    assert pin.version == "0.22.0"
    with pytest.raises(PinUnreadable):
        HarborPin.parse(f"harbor{whitespace}[dspy] >= 0.22.0")


# --- a wheel install proves its commit through the build manifest ------------


def test_a_wheel_install_named_in_the_build_manifest_reports_its_commit(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Prod installs a staged wheel: pip records its hash, the manifest its commit."""
    from harbor_wheel_fakes import (
        archive_record,
        install_harbor,
        keep_manifest,
        staged_wheel,
    )

    wheel = staged_wheel(tmp_path)
    install_harbor(monkeypatch, archive_record(wheel))
    keep_manifest(monkeypatch, tmp_path, _SHA, [wheel])

    assert pin_module.installed_harbor_commit() == _SHA


def test_a_wheel_install_with_only_the_legacy_hash_field_reports_its_commit(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PEP 610 deprecates `hash` for `hashes`; an installer may still write only it."""
    from harbor_wheel_fakes import (
        install_harbor,
        keep_manifest,
        legacy_archive_record,
        staged_wheel,
    )

    wheel = staged_wheel(tmp_path)
    install_harbor(monkeypatch, legacy_archive_record(wheel))
    keep_manifest(monkeypatch, tmp_path, _SHA, [wheel])

    assert pin_module.installed_harbor_commit() == _SHA


def test_a_proven_wheel_reports_the_commit_it_was_built_from_even_off_pin(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Like `vcs_info`, the answer is what was installed; callers compare the pin."""
    from harbor_wheel_fakes import (
        archive_record,
        install_harbor,
        keep_manifest,
        staged_wheel,
    )

    _declaring(f"harbor @ git+{_FORK}@{_SHA}", monkeypatch)
    wheel = staged_wheel(tmp_path)
    install_harbor(monkeypatch, archive_record(wheel))
    keep_manifest(monkeypatch, tmp_path, "b" * 40, [wheel])

    assert pin_module.installed_harbor_commit() == "b" * 40
    assert pin_module.installed_harbor_commit() != harbor_pin().commit


def _manifest_with(path, **changes) -> None:
    """Rewrite one field of a manifest the production writer produced."""
    import json

    manifest = json.loads(path.read_text())
    manifest.update(changes)
    path.write_text(json.dumps(manifest))


@pytest.mark.parametrize(
    "case",
    [
        "no manifest",
        "hash not in manifest",
        "hash fields disagree",
        "not sha256",
        "manifest is not json",
        "manifest from a later schema",
        "manifest commit is not a full sha",
        "manifest wheels is not a list",
        "a manifest digest is not a string",
    ],
)
def test_an_unproven_wheel_install_reports_no_commit(
    tmp_path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """An identity nothing vouches for stays unproven, as it was before (R2)."""
    import json

    from harbor_wheel_fakes import (
        archive_record,
        install_harbor,
        keep_manifest,
        no_manifest,
        staged_wheel,
    )

    wheel = staged_wheel(tmp_path)
    record = archive_record(wheel)
    if case == "hash fields disagree":
        record = archive_record(wheel, hashes="0" * 64)
    elif case == "not sha256":
        md5 = "0" * 32
        record = json.dumps(
            {
                "archive_info": {"hash": f"md5={md5}", "hashes": {"md5": md5}},
                "url": f"file:///stage/{wheel.name}",
            }
        )
    install_harbor(monkeypatch, record)
    if case == "no manifest":
        no_manifest(monkeypatch, tmp_path)
    elif case == "hash not in manifest":
        other = staged_wheel(tmp_path / "other", b"another build")
        keep_manifest(monkeypatch, tmp_path, _SHA, [other])
    else:
        path = keep_manifest(monkeypatch, tmp_path, _SHA, [wheel])
        if case == "manifest is not json":
            path.write_text("{not json")
        elif case == "manifest from a later schema":
            _manifest_with(path, schema_version=2)
        elif case == "manifest commit is not a full sha":
            _manifest_with(path, commit=_SHA[:12])
        elif case == "manifest wheels is not a list":
            _manifest_with(path, wheels={"filename": wheel.name})
        elif case == "a manifest digest is not a string":
            _manifest_with(path, wheels=[{"filename": wheel.name, "digest": ["x"]}])

    assert pin_module.installed_harbor_commit() is None


def test_a_git_install_ignores_the_manifest(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Dev installs from git; PEP 610's `vcs_info` stays the answer there."""
    import json

    from harbor_wheel_fakes import install_harbor, keep_manifest, staged_wheel

    record = {"url": _FORK, "vcs_info": {"vcs": "git", "commit_id": _SHA.upper()}}
    install_harbor(monkeypatch, json.dumps(record))
    keep_manifest(monkeypatch, tmp_path, "b" * 40, [staged_wheel(tmp_path)])

    assert pin_module.installed_harbor_commit() == _SHA


def test_the_pin_keeps_gpus_for_a_labelled_sidecar(tmp_path) -> None:
    """A rebase once dropped this patch, and every 3D world rendered on the CPU of a
    GPU VM; fail on the pin move instead of on paid runs."""
    from harbor.environments.docker import write_resources_compose_file
    from harbor.environments.docker.docker import GPU_SERVICE_LABEL

    path = write_resources_compose_file(
        tmp_path / "resources.json", gpus=1, service_gpus={"world": 1}
    )

    world = json.loads(path.read_text())["services"]["world"]
    assert GPU_SERVICE_LABEL == "harbor.gpu"
    assert world["deploy"]["resources"]["reservations"]["devices"] == [
        {"driver": "nvidia", "count": 1, "capabilities": ["gpu"]}
    ]


def test_the_pin_leaves_dependency_folders_out_of_directory_artifacts() -> None:
    """80,148 of nestjs's 82,156 stored files were `node_modules`, and walking them
    pinned the worker; fail on the pin move instead of on the next large tree."""
    from harbor.models.task.artifacts import DEPENDENCY_FOLDERS
    from harbor.models.task.config import ArtifactConfig, TaskOS
    from harbor.trial.artifact_handler import ArtifactHandler

    exclude = ArtifactHandler._collection_exclude(
        ArtifactConfig(source="/app"), "/logs/artifacts", TaskOS.LINUX
    )

    assert "node_modules" in DEPENDENCY_FOLDERS
    assert set(exclude) == set(DEPENDENCY_FOLDERS)


def test_the_pin_admits_the_host_an_allowlisted_srv_record_names() -> None:
    """apt connects to the host deb.debian.org's SRV record names, and a refusal
    there failed every first apt run; fail on the pin move instead."""
    from importlib.machinery import SourceFileLoader
    from importlib.util import module_from_spec, spec_from_loader

    from ge_core.gcp_batch.egress import sidecar_context_path

    loader = SourceFileLoader(
        "dns_snoop_pin", str(sidecar_context_path() / "bin" / "dns-snoop")
    )
    spec = spec_from_loader(loader.name, loader)
    assert spec is not None
    snoop = module_from_spec(spec)
    loader.exec_module(snoop)
    # Docker's resolver on _https._tcp.deb.debian.org SRV, cut after its one record.
    response = bytes.fromhex(
        "51a181800001000100040008065f6874747073045f746370036465620664656269616e036f7267"
        "0000210001c00c002100010000012c001d000a000101bb0664656269616e036d6170"
        "06666173746c79036e657400"
    )

    assert snoop.parse_srv_targets(response) == ["debian.map.fastly.net"]


async def test_the_pin_keeps_a_stale_judge_reason_from_dockers_merged_output() -> None:
    """Docker's exec merges stderr into stdout, so a stale judge's reason arrived on
    stdout and the trial said only `judge_cli_stale`; fail on the pin move instead."""
    from types import SimpleNamespace

    from harbor.environments.base import ExecResult
    from harbor.models.task.config import TaskOS
    from harbor.verifier.verifier import JudgeCliStaleError, Verifier

    said = "judge_cli_stale: claude 2.1.285 is below the minimum 2.1.296"

    async def merged_exec(**_kwargs: object) -> ExecResult:
        """Answer the check the way DockerEnvironment does: everything on stdout."""
        return ExecResult(return_code=3, stdout=said + "\n", stderr=None)

    verifier = SimpleNamespace(
        environment=SimpleNamespace(os=TaskOS.LINUX, exec=merged_exec),
        _runner_holds_a_judge=lambda: True,
    )

    with pytest.raises(JudgeCliStaleError, match=f"^{re.escape(said)}$"):
        await Verifier._hold_judge_cli_to_minimum(verifier, None)


async def test_the_pin_stages_the_judge_cli_for_a_verifier_with_no_network(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A grader with no network could not fetch its pinned judge CLI and the trial
    failed `judge_cli_stale`; fail on the pin move instead."""
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from harbor.environments.base import ExecResult
    from harbor.models.task.config import TaskOS
    from harbor.verifier import verifier as verifier_module
    from harbor.verifier.judge_cli_minimum import STAGED_ENV
    from harbor.verifier.verifier import Verifier

    from ge_core.pinned_clis import judge_minimum_env

    env = {"REWARDKIT_JUDGE": "claude-code", **judge_minimum_env("claude-code")}
    checks: list[dict[str, str]] = []
    uploaded: list[str] = []

    async def offline_exec(
        command: str, env: dict[str, str] | None = None, **_kwargs: object
    ) -> ExecResult:
        """Answer as a grader that cannot download: stale until the copy is staged."""
        if command == "uname -m":
            return ExecResult(return_code=0, stdout="x86_64\n", stderr=None)
        checks.append(env or {})
        if env and STAGED_ENV in env:
            return ExecResult(return_code=0, stdout="", stderr=None)
        said = "judge_cli_stale: claude-code 2.1.265 is below the minimum 2.1.319\n"
        return ExecResult(return_code=3, stdout=said, stderr=None)

    async def upload_file(_source: Path, target: str) -> None:
        """Record where the runner copied the artifact."""
        uploaded.append(target)

    def fetched(_url: str, _digest: str, archive: Path, _staged: str = "") -> None:
        """Stand in for the runner's digest-checked download."""
        archive.write_bytes(b"artifact")

    monkeypatch.setattr(verifier_module, "fetch_artifact", fetched)
    verifier = SimpleNamespace(
        environment=SimpleNamespace(
            os=TaskOS.LINUX, exec=offline_exec, upload_file=upload_file
        ),
        logger=MagicMock(),
        _runner_holds_a_judge=lambda: True,
    )
    verifier._recheck_with_staged_cli = lambda staged_env: (
        Verifier._recheck_with_staged_cli(verifier, staged_env)
    )

    await Verifier._hold_judge_cli_to_minimum(verifier, env)

    assert len(uploaded) == 1
    assert checks[-1][STAGED_ENV] == uploaded[0]


def test_the_pin_reaches_agy_url_servers_through_the_post_only_relay(
    tmp_path: Path,
) -> None:
    """agy waits on a GET a buffering MCP server never answers, so WildAWM trials hung
    with no error; fail on the pin move instead of as a stuck trial."""
    from harbor.agents.installed import antigravity_cli
    from harbor.models.task.config import MCPServerConfig

    url = "http://localhost:18080/email/mcp"
    server = MCPServerConfig(name="email", transport="streamable-http", url=url)

    agent = antigravity_cli.AntigravityCli(logs_dir=tmp_path, mcp_servers=[server])
    agent._mcp_relay_ready = True

    for entry in (
        agent._build_mcp_config()["mcpServers"]["email"],
        agent._build_settings_config()["mcpServers"]["email"],
    ):
        assert entry["command"] == "python3"
        assert entry["args"][-1] == url
    assert Path(antigravity_cli.__file__).with_name("agy_mcp_relay.py").is_file()


def test_the_pin_lets_a_run_add_a_host_to_a_verifier_allowlist() -> None:
    """A judge on the gateway reaches it through this field; fail on the pin move if a
    later replay loses it, not at grading."""
    from harbor.models.job.config import JobConfig
    from harbor.models.task.config import TaskConfig, VerifierEnvironmentMode
    from harbor.models.trial.config import AgentConfig, EnvironmentConfig
    from harbor.trial.network_policy import resolve_trial_network_plan

    job = JobConfig.model_validate({"verifier": {"extra_allowed_hosts": ["gw.test"]}})

    plan = resolve_trial_network_plan(
        TaskConfig.model_validate_toml(
            """
[verifier]
environment_mode = "separate"

[verifier.environment]
network_mode = "allowlist"
allowed_hosts = ["*.anthropic.com"]
"""
        ),
        AgentConfig(),
        EnvironmentConfig(),
        job.verifier,
        None,
        verifier_mode=VerifierEnvironmentMode.SEPARATE,
    )

    assert plan.verifier_phase.allowed_hosts == ["*.anthropic.com", "gw.test"]


def test_the_pin_reads_a_provider_outage_as_transient(tmp_path: Path) -> None:
    """xAI's 525 was `UnknownApiError`, so no retry fired; a replay that loses the
    transient-status rows fails on the pin move, not at the next outage."""
    from types import SimpleNamespace

    from harbor.agents.installed.base import ApiOverloadedError
    from harbor.agents.installed.grok_build import GrokBuild

    from ge_core.harbor.attempt_outcome import (
        PROVIDER_UNAVAILABLE,
        TRANSIENT_AGENT_EXCEPTIONS,
    )

    stdout = (
        '{"type":"result","num_turns":20}\nError: Internal error: {\n  "message": '
        '"API error (status 525 <unknown status code>): Secure connection to Grok '
        'failed. (HTTP 525).",\n  "http_status": 525\n}\n'
    )
    agent = GrokBuild(logs_dir=tmp_path, model_name="xai/grok-4.7")
    result = SimpleNamespace(return_code=1, stdout=stdout, stderr=None)
    error = agent._classify_exec_error("grok ...", result)

    assert isinstance(error, ApiOverloadedError)
    assert TRANSIENT_AGENT_EXCEPTIONS[type(error).__name__] == PROVIDER_UNAVAILABLE


#: Harbor API errors a retry cannot clear: a quota, a refusal, a size limit or unknown.
_LASTING_API_ERRORS = frozenset(
    {
        "ApiError",
        "ApiRateLimitError",
        "ApiUsageLimitError",
        "OutputTokenExceededError",
        "ContextWindowExceededError",
        "UnknownApiError",
        "ApiProviderResourceNotFoundError",
        "AgentSafetyRefusalError",
    }
)


def test_every_pinned_api_error_is_classified_for_retry() -> None:
    """A new Harbor API error fails the pin move until it is named transient or not,
    instead of silently skipping the automatic retry."""
    from harbor.agents.installed import base

    from ge_core.harbor.attempt_outcome import TRANSIENT_AGENT_EXCEPTIONS

    names = {
        name
        for name, value in vars(base).items()
        if isinstance(value, type) and issubclass(value, base.ApiError)
    }
    assert names - _LASTING_API_ERRORS == set(TRANSIENT_AGENT_EXCEPTIONS)


def test_the_pin_runs_setup_clear_of_a_task_preload() -> None:
    """A task's frozen clock failed apt and TLS during Grok's setup; it is meant for the
    agent's run, so a replay that loses the clear fails on the pin move."""
    from harbor.agents.installed.base import SETUP_EXEC_ENV

    assert SETUP_EXEC_ENV == {"LD_PRELOAD": ""}


def _codex_cli(directory: Path, version: str) -> Path:
    """A codex that prints its version line the way the real one does."""
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "codex"
    path.write_text(f"#!/bin/sh\necho 'codex-cli {version}'\n")
    path.chmod(0o755)
    return directory


@pytest.mark.parametrize(
    ("baked", "refused"), [("0.150.1", True), ("0.159.2", False), (None, False)]
)
def test_the_pinned_rewardkit_holds_the_judge_cli_to_the_minimum(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, baked: str | None, refused: bool
) -> None:
    """With no artifact to install, the installed rewardkit refuses a stale CLI by name,
    leaves a current one alone and an absent one to its backend's installer."""
    from rewardkit import agents, judge_minimum

    # Each test is its own grading process: no earlier failed install is remembered.
    monkeypatch.setattr(judge_minimum, "_FAILED", {})
    bin_dir = _codex_cli(tmp_path / "bin", baked) if baked else tmp_path / "empty"
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("REWARDKIT_JUDGE", "codex")
    monkeypatch.setenv("REWARDKIT_JUDGE_MIN_VERSION", "0.159.2")
    monkeypatch.delenv("REWARDKIT_JUDGE_MIN_ARTIFACTS", raising=False)

    if refused:
        with pytest.raises(
            agents.JudgeCliStale, match="judge_cli_stale: codex 0.150.1"
        ):
            agents.enforce_judge_minimum("codex")
    else:
        agents.enforce_judge_minimum("codex")


@pytest.mark.parametrize("machine", ["x86_64", "aarch64", "arm64"])
def test_the_pinned_rewardkit_installs_the_digest_checked_artifact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, machine: str
) -> None:
    """A stale CLI is replaced from the artifact pinned for the grader's machine, each
    architecture served from its own local archive with a known digest, no network."""
    import hashlib
    import io
    import tarfile

    from rewardkit import agents, judge_minimum

    pinned: dict[str, dict[str, str]] = {}
    archives: dict[str, tuple[bytes, bytes]] = {}
    for arch in ("x86_64", "aarch64"):
        body = f"#!/bin/sh\necho 'codex-cli 0.159.2 ({arch})'\n".encode()
        archive = io.BytesIO()
        with tarfile.open(fileobj=archive, mode="w:gz") as tar:
            info = tarfile.TarInfo(f"codex-{arch}")
            info.size = len(body)
            tar.addfile(info, io.BytesIO(body))
        url = f"https://artifacts.test/codex-{arch}.tar.gz"
        archives[url] = (archive.getvalue(), body)
        digest = "sha256:" + hashlib.sha256(archive.getvalue()).hexdigest()
        pinned[arch] = {"url": url, "digest": digest, "member": f"codex-{arch}"}
    served: list[str] = []

    def serve(requested: str, *_args: object, **_kwargs: object) -> io.BytesIO:
        """Answer each pinned URL from memory, recording that it was asked."""
        served.append(requested)
        return io.BytesIO(archives[requested][0])

    monkeypatch.setattr(judge_minimum.urllib.request, "urlopen", serve)
    monkeypatch.setattr(judge_minimum.platform, "machine", lambda: machine)
    # The pinned artifacts are Linux builds and the grader is Linux, whatever runs this.
    monkeypatch.setattr(judge_minimum.platform, "system", lambda: "Linux")
    monkeypatch.setattr(judge_minimum, "_FAILED", {})
    stale = _codex_cli(tmp_path / "bin", "0.150.1")
    monkeypatch.setenv("PATH", f"{stale}:/usr/bin:/bin")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("JUDGE_BIN_DIR", str(tmp_path / "installed"))
    monkeypatch.setenv("REWARDKIT_JUDGE", "codex")
    monkeypatch.setenv("REWARDKIT_JUDGE_MIN_VERSION", "0.159.2")
    monkeypatch.setenv("REWARDKIT_JUDGE_MIN_ARTIFACTS", json.dumps(pinned))

    agents.enforce_judge_minimum("codex")

    url = pinned["aarch64" if machine == "arm64" else machine]["url"]
    assert served == [url]
    assert agents.cli_version("codex") == "0.159.2"
    assert (tmp_path / "installed" / "codex").read_bytes() == archives[url][1]


def _gateway_judge_call(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Stub the one network call rewardkit makes and return the requests it gets."""
    # Imported here, as every test above that needs a SimpleNamespace imports it.
    from types import SimpleNamespace

    from rewardkit import judges

    sent: list[dict[str, Any]] = []

    async def answer(**kwargs: Any) -> SimpleNamespace:
        """Record the request and reply the way a judge model does."""
        sent.append(kwargs)
        reply = SimpleNamespace(content='{"score": "yes", "reasoning": "ok"}')
        return SimpleNamespace(choices=[SimpleNamespace(message=reply)])

    monkeypatch.setattr(judges.litellm, "acompletion", answer)
    return sent


async def test_the_pinned_rewardkit_sends_an_image_to_a_gateway_judge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A gateway alias such as `openai/byok/...` is in no LiteLLM map, so an image
    rubric was refused before the call and the grade exited 2; fail on the pin move."""
    # "The pin move" is this file's name for the move that first carries a fix, as in
    # every docstring above; a sha here would go stale at the next move.
    from rewardkit import judges
    from rewardkit.models import Criterion, LLMJudge

    sent = _gateway_judge_call(monkeypatch)
    shot = tmp_path / "shot.png"
    shot.write_bytes(b"image")

    await judges.arun_llm(
        LLMJudge(model="openai/byok/acme/vision-1", files=(str(shot),)),
        [Criterion(description="the shot shows a form", name="c")],
    )

    blocks = sent[0]["messages"][1]["content"]
    assert [block["type"] for block in blocks] == ["text", "image_url"]


async def test_the_pinned_rewardkit_refuses_an_image_for_a_mapped_text_only_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only an unmapped model skips the media check; a replay that skips it for every
    model would send an image to a judge LiteLLM says cannot read one."""
    from rewardkit import judges
    from rewardkit.models import Criterion, LLMJudge

    sent = _gateway_judge_call(monkeypatch)
    shot = tmp_path / "shot.png"
    shot.write_bytes(b"image")
    model = "gpt-3.5-turbo"
    assert litellm.get_model_info(model=model)
    assert not litellm.supports_vision(model=model)

    with pytest.raises(ValueError, match="does not support image input"):
        await judges.arun_llm(
            LLMJudge(model=model, files=(str(shot),)),
            [Criterion(description="the shot shows a form", name="c")],
        )

    assert sent == []


async def test_the_pinned_rewardkit_budgets_a_trajectory_for_a_gateway_judge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unmapped model's trajectory budget raised; it is now that of a model with no
    limit, 200,000 tokens less the 32,000 reserve, every prompt counted as empty."""
    from rewardkit import judges
    from rewardkit.models import Criterion, LLMJudge

    _gateway_judge_call(monkeypatch)
    monkeypatch.setattr(judges.litellm, "encode", lambda **_: [])
    budgets: list[int] = []
    format_trajectory = judges._format_trajectory_content

    # The budget shows only as the formatter's `max_tokens`, so this reads rewardkit's
    # own call; a rename there fails here, at the pin move, like the private Verifier
    # methods the tests above call.
    def spy(*args: Any, **kwargs: Any) -> Any:
        """Record the budget the judge hands the trajectory formatter."""
        budgets.append(kwargs["max_tokens"])
        return format_trajectory(*args, **kwargs)

    monkeypatch.setattr(judges, "_format_trajectory_content", spy)
    trajectory = tmp_path / "trajectory.json"
    step = {"step_id": 1, "source": "user", "message": "build the form"}
    trajectory.write_text(json.dumps({"agent": {"name": "test"}, "steps": [step]}))

    await judges.arun_llm(
        LLMJudge(model="openai/byok/acme/vision-1", atif_trajectory=str(trajectory)),
        [Criterion(description="the form is built", name="c")],
    )

    assert budgets == [200_000 - 32_000]


def test_pinned_harbor_muse_code_accepts_a_task_s_mcp_servers() -> None:
    """Muse writes a task's MCP servers into its config; without the flag Harbor's
    trial refused every such run before the agent started (harbor-patches#112)."""
    from harbor.agents.installed.muse_code import MuseCode

    assert MuseCode.capabilities.mcp_servers is True


def test_pinned_harbor_muse_code_accepts_a_task_s_skills(tmp_path: Path) -> None:
    """Muse copies a task's skills into its config; without the flag Harbor's trial
    refused every such run before the agent started (harbor-patches#135)."""
    from harbor.agents.installed.muse_code import MuseCode
    from harbor.models.task.config import TaskOS
    from harbor.trial.trial import Trial

    trial = SimpleNamespace(
        agent=MuseCode(logs_dir=tmp_path, skills_dir="/skills"),
        user_agent=None,
        agent_environment=SimpleNamespace(os=TaskOS.LINUX),
        config=SimpleNamespace(
            agent=SimpleNamespace(name="muse-code", skills=[], mcp_servers=[])
        ),
        _effective_skills_dir="/skills",
    )
    Trial._validate_agent_capabilities(trial)


async def test_pinned_harbor_muse_code_installs_without_the_model_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An allowlist task opens api.meta.ai only while the agent runs, so no command the
    sandbox runs to install Muse may fetch from it (harbor-patches#135)."""
    from harbor.agents.installed.muse_code import MuseCode

    release = "1.4.14-R7309.1"
    channel = httpx.MockTransport(
        lambda _request: httpx.Response(200, json={"version": release})
    )
    client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kwargs: client(transport=channel, **kwargs)
    )
    artifact = "https://lookaside.facebook.com/muse"
    manifest = {"version": release, "artifacts": {"x86_linux": {"url": artifact}}}
    commands: list[str] = []

    async def execute(**kwargs: Any) -> Any:
        """Record the command and answer the platform or the release manifest."""
        commands.append(kwargs["command"])
        stdout = "Linux x86_64" if "uname" in commands[-1] else json.dumps(manifest)
        return SimpleNamespace(return_code=0, stdout=stdout, stderr="")

    agent = MuseCode(logs_dir=tmp_path)
    monkeypatch.setattr(agent, "ensure_system_dependencies", AsyncMock())
    environment = AsyncMock(default_user=None)
    environment.exec.side_effect = execute

    await agent.install(environment)

    assert artifact in commands[-1]
    assert not [command for command in commands if "meta.ai" in command]


_CODEX_DISCONNECT = (
    "stream disconnected before completion: Transport error: network error: "
    "error decoding response body"
)
_AGY_TCP_RESET = (
    'AGY_ERROR: {"short_error":"agent executor error: generating and executing: '
    r"stream reading error: read tcp 192.0.2.1:54321-\u003e192.0.2.2:443: "
    'read: connection reset by peer","status":"UNKNOWN","error_code":2,'
    '"code_kind":"grpc","retryable":true,"error_id":"traj-1"}'
)
_AGY_IDLE_TIMEOUT = (
    'AGY_ERROR: {"short_error":"agent executor error: generating and executing: '
    'stream reading error: stream idle timeout (5m0s): context deadline exceeded",'
    '"status":"DEADLINE_EXCEEDED","error_code":4,"code_kind":"grpc","retryable":true}'
)


@pytest.mark.parametrize(
    ("harness", "stdout", "stderr", "expected_name"),
    [
        (
            "codex",
            json.dumps({"type": "thread.started", "thread_id": "t1"})
            + "\n"
            + json.dumps(
                {"type": "turn.failed", "error": {"message": _CODEX_DISCONNECT}}
            )
            + "\n",
            "",
            "ApiConnectionClosedError",
        ),
        (
            "codex",
            json.dumps({"type": "thread.started", "thread_id": "t1"})
            + "\n"
            + json.dumps({"type": "error", "message": _CODEX_DISCONNECT})
            + "\n",
            "",
            "NonZeroAgentExitCodeError",
        ),
        ("agy", "", "err\n" + _AGY_TCP_RESET + "\n", "ApiConnectionClosedError"),
        (
            "agy",
            "err\n" + _AGY_TCP_RESET.replace(r"\u003e", ">") + "\n",
            "",
            "ApiConnectionClosedError",
        ),
        (
            "agy",
            "",
            _AGY_TCP_RESET.replace("true", "false") + "\n",
            "NonZeroAgentExitCodeError",
        ),
        ("agy", "", _AGY_IDLE_TIMEOUT + "\n", "ApiResponseStalledError"),
    ],
    ids=[
        "codex-turn-failed-disconnect",
        "codex-reconnect-only-control",
        "agy-grpc-reset-escaped",
        "agy-grpc-reset-unescaped",
        "agy-nonretryable-reset-control",
        "agy-idle-timeout-control",
    ],
)
def test_the_pin_reads_codex_and_antigravity_stream_cuts_as_transient(
    tmp_path: Path, harness: str, stdout: str, stderr: str, expected_name: str
) -> None:
    """Codex disconnects and retryable Antigravity TCP resets classify as transient
    `ApiConnectionClosedError`; idle timeouts stay `ApiResponseStalledError` (#153)."""
    from harbor.agents.installed.antigravity_cli import AntigravityCli
    from harbor.agents.installed.codex import Codex

    from ge_core.harbor.attempt_outcome import (
        PROVIDER_UNAVAILABLE,
        TRANSIENT_AGENT_EXCEPTIONS,
    )

    if harness == "codex":
        agent: Any = Codex(logs_dir=tmp_path, model_name="openai/gpt-6-astra")
        result = SimpleNamespace(return_code=1, stdout=stdout, stderr=stderr)
        error = agent._classify_exec_error("codex exec --json", result)
    else:
        agent = AntigravityCli(
            logs_dir=tmp_path, model_name="antigravity/gemini-4-argon"
        )
        result = SimpleNamespace(return_code=3, stdout=stdout, stderr=stderr)
        error = agent._classify_exec_error("agy --prompt hi", result)

    assert type(error).__name__ == expected_name
    if expected_name in {"ApiConnectionClosedError", "ApiResponseStalledError"}:
        assert TRANSIENT_AGENT_EXCEPTIONS[expected_name] == PROVIDER_UNAVAILABLE


@pytest.mark.parametrize(
    ("events", "expected_name"),
    [
        (
            [
                {
                    "type": "result",
                    "subtype": "success",
                    "is_error": True,
                    "result": "You've hit your weekly limit · resets Dec 2, 12am (UTC)",
                }
            ],
            "ApiUsageLimitError",
        ),
        (
            [
                {"type": "assistant", "error": "rate_limit", "message": {}},
                {"type": "error", "error": "rate_limit"},
                {
                    "type": "result",
                    "subtype": "success",
                    "is_error": True,
                    "result": "You've hit your weekly limit · resets Dec 2, 12am (UTC)",
                },
            ],
            "ApiUsageLimitError",
        ),
        (
            [
                {
                    "type": "result",
                    "subtype": "success",
                    "is_error": True,
                    "result": "You've hit your 5-hour limit · resets 12:50am (UTC)",
                }
            ],
            "ApiUsageLimitError",
        ),
        (
            [
                {"type": "assistant", "error": "rate_limit", "message": {}},
                {"type": "error", "error": "rate_limit"},
                {
                    "type": "result",
                    "subtype": "success",
                    "is_error": True,
                    "result": "You've hit your 5-hour limit · resets 12:50am (UTC)",
                },
            ],
            "ApiUsageLimitError",
        ),
        (
            [
                {
                    "type": "system",
                    "subtype": "model_refusal_fallback",
                    "trigger": "refusal",
                    "direction": "retry",
                    "api_refusal_category": "bio",
                    "content": "Sonnet 5.5's safeguards flagged this message.",
                },
                {
                    "type": "result",
                    "subtype": "success",
                    "is_error": True,
                    "result": "You've hit your 5-hour limit · resets 12:50am (UTC)",
                },
            ],
            "AgentSafetyRefusalError",
        ),
    ],
    ids=[
        "weekly-bare",
        "weekly-after-rate-limit",
        "five-hour-bare",
        "five-hour-after-rate-limit",
        "safety-refusal-precedence",
    ],
)
def test_the_pin_reads_claude_usage_limits_as_manual_usage_limit(
    tmp_path: Path, events: list[dict[str, Any]], expected_name: str
) -> None:
    """Claude weekly and 5-hour limits classify as `ApiUsageLimitError` (manual retry),
    while an earlier safety stop still takes precedence (#153)."""
    from harbor.agents.installed.claude_code import ClaudeCode

    from ge_core.harbor.attempt_outcome import (
        AGENT_ENVIRONMENT_ERROR,
        TRANSIENT_AGENT_EXCEPTIONS,
        classify_agent_record,
    )
    from ge_core.retry_policy import retries_automatically

    stdout = "".join(json.dumps(event) + "\n" for event in events)
    agent = ClaudeCode(logs_dir=tmp_path, model_name="anthropic/claude-fable-5-2")
    result = SimpleNamespace(return_code=1, stdout=stdout, stderr="")
    error = agent._classify_exec_error(
        "claude --verbose --output-format=stream-json --print", result
    )

    assert type(error).__name__ == expected_name
    if expected_name == "ApiUsageLimitError":
        assert expected_name not in TRANSIENT_AGENT_EXCEPTIONS
        failure = classify_agent_record(
            {
                "exception_info": {
                    "exception_type": expected_name,
                    "exception_message": str(error),
                }
            }
        )
        assert failure is not None
        assert (failure.code, failure.retryable) == (AGENT_ENVIRONMENT_ERROR, True)
        assert not retries_automatically(failure.code, failure.phase)
