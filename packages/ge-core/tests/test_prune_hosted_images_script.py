"""The hosted image pruner: exact packages, newest builds kept, their children held."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[3] / "scripts"


def _load():
    """Import the script the way the workflow runs it, from `scripts/`."""
    sys.path.insert(0, str(SCRIPTS))
    try:
        spec = importlib.util.spec_from_file_location(
            "prune_hosted_images", SCRIPTS / "prune_hosted_images.py"
        )
        module = importlib.util.module_from_spec(spec)
        assert spec.loader is not None
        spec.loader.exec_module(module)
        return module
    finally:
        sys.path.remove(str(SCRIPTS))


def _version(digest: str, minute: int, tag: str | None = None) -> dict:
    """One registry listing row, in the shape `gcloud ... images list` prints."""
    return {
        "version": f"sha256:{digest}",
        "createTime": f"2026-11-10T21:{minute:02d}:04.860991Z",
        "tags": [f"sha-{tag}"] if tag else [],
        "package": "us-east1-docker.pkg.dev/p/ge/web",
    }


def _build(name: str, minute: int) -> list[dict]:
    """A release build as buildx pushes it: image, attestation, tagged index."""
    return [
        _version(f"{name}-image", minute),
        _version(f"{name}-attestation", minute),
        _version(f"{name}-index", minute + 1, tag=name),
    ]


def _children(digest: str) -> list[str]:
    """The index reader the tests stand in for the registry's manifest API."""
    name = digest.removeprefix("sha256:").removesuffix("-index")
    return [f"sha256:{name}-image", f"sha256:{name}-attestation"]


def test_everything_older_than_the_two_newest_builds_goes_parents_first() -> None:
    """Two builds stay; older indexes are listed before the images they name."""
    module = _load()
    versions = [*_build("a", 1), *_build("b", 10), *_build("c", 20), *_build("d", 30)]

    gone = module.superseded(versions, _children)

    assert gone[:2] == ["sha256:a-index", "sha256:b-index"]
    assert sorted(gone) == sorted(
        f"sha256:{n}-{part}" for n in "ab" for part in ("image", "attestation", "index")
    )


def test_an_old_image_a_kept_index_still_names_stays() -> None:
    """An unchanged image keeps its digest, so a kept index can name an old one."""
    module = _load()
    versions = [*_build("a", 1), *_build("c", 20), *_build("d", 30)]

    def children(digest: str) -> list[str]:
        """Build `c` reuses build `a`'s image."""
        if digest == "sha256:c-index":
            return ["sha256:a-image", "sha256:c-attestation"]
        return _children(digest)

    gone = module.superseded(versions, children)

    assert "sha256:a-image" not in gone
    assert "sha256:a-index" in gone


def test_fewer_builds_than_the_keep_count_deletes_nothing() -> None:
    """One build alone is never pruned."""
    module = _load()
    assert module.superseded([*_build("a", 1)], _children) == []


def test_an_untagged_version_alone_is_never_a_build() -> None:
    """A version with no build tag never counts toward the kept builds."""
    module = _load()
    versions = [_version("loose", 50), *_build("a", 1), *_build("b", 10)]
    assert module.builds(versions) == [versions[6], versions[3]]
    assert module.superseded(versions, _children) == []


def test_only_the_exact_package_is_listed(monkeypatch) -> None:
    """`web` must never reach `webbench-*`: the listing keeps the package asked."""
    module = _load()
    rows = [
        {**_version("x", 1), "package": "r/ge/web"},
        {**_version("y", 1), "package": "r/ge/webbench-wb-deskops"},
    ]
    monkeypatch.setattr(module, "_gcloud", lambda *args: __import__("json").dumps(rows))
    assert [v["version"] for v in module.list_versions("r/ge/web")] == ["sha256:x"]


def test_every_hosted_image_row_is_pruned_by_default() -> None:
    """Parity: a new row in `IMAGES` is pruned with no edit here."""
    module = _load()
    seen: list[str] = []
    module.list_versions = lambda package: seen.append(package) or []
    assert module.main([]) == 0
    assert sorted(p.rsplit("/", 1)[1] for p in seen) == sorted(
        image.repository for image in module.IMAGES.values()
    )


def test_deploy_prunes_inside_the_release_turn_and_never_on_a_skipped_merge() -> None:
    """Review: pruning in its own job let a later rollback go live before it ran, and
    a skipped merge is not the live release, so both would delete the running build."""
    import yaml

    workflow = SCRIPTS.parent / ".github" / "workflows" / "deploy.yml"
    jobs = yaml.safe_load(workflow.read_text())["jobs"]
    assert "prune" not in jobs
    assert jobs["apply"]["concurrency"]["group"] == "production-deploy"
    names = [step.get("name") for step in jobs["apply"]["steps"]]
    at = names.index("Delete superseded builds of the hosted images")
    assert names.index("Move beast's dataset worker to the release") < at
    step = jobs["apply"]["steps"][at]
    assert step["if"] == "env.SUPERSEDED != 'true'"
    assert 'prune_hosted_images.py --delete --release "sha-${COMMIT}"' in step["run"]
    # The job holds the deployer's credentials, which may not delete images.
    assert "env -u CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE" in step["run"]
    assert "|| echo" in step["run"]


def test_an_image_whose_handoff_is_unconfirmed_is_left_alone() -> None:
    """Review: a rollback that could not point Zero leaves it on a build this release
    does not name, so Deploy skips that image and the rest are still pruned."""
    import yaml

    module = _load()
    seen: list[str] = []
    module.list_versions = lambda package: seen.append(package) or []
    assert module.main(["--skip", "zero"]) == 0
    assert sorted(p.rsplit("/", 1)[1] for p in seen) == sorted(
        image.repository for name, image in module.IMAGES.items() if name != "zero"
    )
    workflow = SCRIPTS.parent / ".github" / "workflows" / "deploy.yml"
    steps = yaml.safe_load(workflow.read_text())["jobs"]["apply"]["steps"]
    zero = next(s for s in steps if s.get("name") == "Point the Zero VM at the release")
    assert zero["run"].count('echo "ZERO_KEPT=true" >> "$GITHUB_ENV"') == 3
    prune = next(s for s in steps if "prune_hosted_images.py" in s.get("run", ""))
    assert "${ZERO_KEPT:+--skip zero}" in prune["run"]


def test_a_rolled_back_release_keeps_its_older_build() -> None:
    """Review: Deploy can release an older commit, and the VM pins that digest."""
    module = _load()
    versions = [*_build("a", 1), *_build("b", 10), *_build("c", 20), *_build("d", 30)]

    gone = module.superseded(versions, _children, release="sha-a")

    assert not [digest for digest in gone if "a-" in digest]
    assert "sha256:b-index" in gone


def test_a_failed_delete_with_no_message_is_still_reported(monkeypatch) -> None:
    """Review: a killed gcloud leaves stderr empty, which raised IndexError."""
    import subprocess

    module = _load()
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda command, **kwargs: subprocess.CompletedProcess(command, -9, "", ""),
    )
    assert module.delete("r/ge/web", "sha256:x") == "exit -9"


def test_a_delete_the_registry_accepted_or_already_did_is_not_a_refusal(
    monkeypatch,
) -> None:
    """Deploy 785d30723: beast may delete but not read the operation, and a child goes
    with its index; both printed as refusals and warned on a release that pruned."""
    import subprocess

    module = _load()
    for line in (
        "ERROR: (gcloud.artifacts.docker.images.delete) PERMISSION_DENIED: "
        "Permission denied on operation projects/p/locations/us-east1/operations/x",
        "ERROR: (gcloud.artifacts.docker.images.delete) "
        "Requested entity was not found.",
    ):
        monkeypatch.setattr(
            subprocess,
            "run",
            lambda command, line=line, **kwargs: subprocess.CompletedProcess(
                command, 1, "", line
            ),
        )
        assert module.delete("r/ge/web", "sha256:x") is None
    denied = "PERMISSION_DENIED: Permission 'artifactregistry.versions.delete' denied"
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda command, **kwargs: subprocess.CompletedProcess(command, 1, "", denied),
    )
    assert module.delete("r/ge/web", "sha256:x") == denied


def test_one_image_whose_index_cannot_be_read_does_not_stop_the_rest(
    monkeypatch, capsys
) -> None:
    """Review: an HTTP error reading a kept index aborted every later image."""
    module = _load()
    seen: list[str] = []

    def prune(package: str, *args: object) -> tuple[int, list[str]]:
        """Fail the first image the way urllib does, then succeed."""
        seen.append(package)
        if len(seen) == 1:
            raise OSError("HTTP Error 404")
        return 3, []

    monkeypatch.setattr(module, "_gcloud", lambda *args: "token")
    monkeypatch.setattr(module, "prune", prune)

    assert module.main(["--delete"]) == 1
    assert len(seen) == len(module.IMAGES)
    assert "not pruned: OSError" in capsys.readouterr().err
