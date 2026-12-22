"""The hosted image pruner: exact packages, newest builds kept, their children held."""

# Review note: the repo sets no file-length rule and many test files pass 1,000 lines,
# so the bundle cases stay in this module beside the one script they test.

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.repo_scans import scanned_files

SCRIPTS = Path(__file__).resolve().parents[3] / "scripts"
#: The files this guard reads (grammar: `scripts/repo_scans.py`).
SCANS = ("packages/plugins/*/evals/generator/bundle.toml",)


def _load():
    """Import the script the way the workflow runs it, from `scripts/`."""
    sys.path.insert(0, str(SCRIPTS))
    try:
        spec = importlib.util.spec_from_file_location(
            "prune_hosted_images", SCRIPTS / "prune_hosted_images.py"
        )
        assert spec is not None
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
    monkeypatch.setattr(
        module,
        "_gcloud",
        lambda *args: __import__("json").dumps([] if args[2] == "tags" else rows),
    )
    assert [v["version"] for v in module.list_versions("r/ge/web")] == ["sha256:x"]


def test_a_release_past_gclouds_100_listed_tags_keeps_its_build(monkeypatch) -> None:
    """PR 2081 review: `images list --include-tags` names at most 100 tags a version
    and a reused Zero build gets one per release, so the prune reads `tags list` too."""
    import json

    module = _load()
    package = "us-east1-docker.pkg.dev/p/ge/zero"
    named = "projects/p/locations/us-east1/repositories/ge/packages/zero"
    releases = [f"sha-{n:040x}" for n in range(101)]
    tags = {
        "sha256:a": [f"content-{'a' * 64}", *releases],
        "sha256:b": ["sha-" + "b" * 40],
        "sha256:c": ["sha-" + "c" * 40],
    }

    def gcloud(*args: str) -> str:
        """`images list` stops at 100 tags as in gcloud 590; `tags list` returns all."""
        if args[2] == "tags":
            rows = [
                {
                    "tag": f"{named}/tags/{t}",
                    "image": package,
                    "version": f"{named}/versions/{d}",
                }
                for d, listed in tags.items()
                for t in listed
            ]
            return json.dumps(rows)
        return json.dumps(
            [
                {
                    "version": d,
                    "createTime": f"2026-11-16T21:0{n}:00.000000Z",
                    "tags": listed[:100] if "--include-tags" in args else "",
                    "package": package,
                }
                for n, (d, listed) in enumerate(tags.items())
            ]
        )

    monkeypatch.setattr(module, "_gcloud", gcloud)
    versions = module.list_versions(package)

    assert module.superseded(versions, lambda _digest: [], 2, releases[-1]) == []


def test_every_hosted_image_row_is_pruned_by_default() -> None:
    """Parity: a new row in `IMAGES` is pruned with no edit here."""
    module = _load()
    seen: list[str] = []

    def record(package: str) -> list[str]:
        """Record the package and report no versions."""
        seen.append(package)
        return []

    module.list_versions = record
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
    assert (
        names.index("Move beast's dataset worker to the release")
        < at
        < names.index("Record the outcome")
    )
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

    def record(package: str) -> list[str]:
        """Record the package and report no versions."""
        seen.append(package)
        return []

    module.list_versions = record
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


@pytest.mark.parametrize(
    ("name", "field"),
    [
        ("control-plane", "control_plane"),
        ("web", "web"),
        ("plugin-run", "plugin_run"),
        ("zero", "zero"),
    ],
)
def test_previous_release_payload_holds_a_reused_digest_and_its_children(
    name: str, field: str, tmp_path, monkeypatch
) -> None:
    """After A → B → A → C, rollback to the second A still has its images."""
    module = _load()
    repo = f"r/ge/{name}"
    recorded = "sha256:" + "a" * 64
    versions = [*_build("x", 1), *_build("a", 5), *_build("b", 10), *_build("c", 20)]
    for version in versions:
        version["package"] = repo
    a = next(v for v in versions if v["version"] == "sha256:a-index")
    a.update(version=recorded, tags=["sha-a", "sha-reuse"])
    payload = tmp_path / "previous.json"
    payload.write_text(
        json.dumps(
            {
                "control_plane": "r/ge/control-plane@sha256:" + "b" * 64,
                "web": "r/ge/web@sha256:" + "b" * 64,
                **{field: f"{repo}@{recorded}"},
            }
        )
    )
    removed = []
    monkeypatch.setattr(module, "list_versions", lambda _: versions)
    monkeypatch.setattr(module, "_gcloud", lambda *_: "token")
    monkeypatch.setattr(
        module,
        "index_children",
        lambda *_: (
            lambda digest: _children("sha256:a-index" if digest == recorded else digest)
        ),
    )
    monkeypatch.setattr(
        module, "delete", lambda package, digest: removed.append((package, digest))
    )

    assert (
        module.main(
            [name, "--registry", "r/ge", "--delete", "--keep-payload", str(payload)]
        )
        == 0
    )
    assert set(removed) == {
        (repo, "sha256:x-index"),
        (repo, "sha256:x-image"),
        (repo, "sha256:x-attestation"),
    }


def test_current_and_previous_release_payloads_hold_plugin_run(
    tmp_path: Path,
) -> None:
    """Deploy's current and previous payloads each hold plugin-run."""
    module = _load()

    def payload(name: str, digest: str) -> Path:
        """One release payload with the fields deploy.yml always writes."""
        path = tmp_path / name
        path.write_text(
            json.dumps(
                {
                    "commit": "c" * 40,
                    "control_plane": "r/ge/control-plane@sha256:" + "1" * 64,
                    "web": "r/ge/web@sha256:" + "2" * 64,
                    "plugin_run": f"r/ge/plugin-run@sha256:{digest}",
                    "zero": "r/ge/zero@sha256:" + "4" * 64,
                    "sidecar": "r/ge/sidecar@sha256:" + "3" * 64,
                    "billing_job": "r/ge/control-plane@sha256:" + "5" * 64,
                    "alembic_head": "head",
                }
            )
        )
        return path

    current = payload("current.json", "a" * 64)
    previous = payload("previous.json", "b" * 64)

    holds = module.payload_holds([current, previous], "r/ge")

    assert holds["plugin-run"] == {
        "sha256:" + "a" * 64,
        "sha256:" + "b" * 64,
    }
    assert "runtime" not in holds


def test_deploy_prunes_only_with_the_previous_successful_payload(tmp_path) -> None:
    """Cleanup forwards the previous payload or leaves the registry alone."""
    import yaml

    workflow = SCRIPTS.parent / ".github" / "workflows" / "deploy.yml"
    steps = yaml.safe_load(workflow.read_text())["jobs"]["apply"]["steps"]
    step = next(
        s
        for s in steps
        if s.get("name") == "Delete superseded builds of the hosted images"
    )
    scripts = tmp_path / "infra/main-vm"
    scripts.mkdir(parents=True)
    previous = scripts / "last-release.sh"
    previous.write_text(
        '#!/bin/sh\n[ "$1" = payload ] && [ "$HAVE_PREVIOUS" = yes ] && '
        'printf \'{"web":"older"}\\n\'\n'
    )
    previous.chmod(0o755)
    uv = tmp_path / "uv"
    uv.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$RUNNER_TEMP/prune-args"\n')
    uv.chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "RUNNER_TEMP": str(tmp_path),
        "COMMIT": "c" * 40,
    }
    for available in ("no", "yes"):
        outcome = subprocess.run(
            ["bash", "-c", step["run"]],
            cwd=tmp_path,
            env={**env, "HAVE_PREVIOUS": available},
            capture_output=True,
            text=True,
        )
        assert outcome.returncode == 0, outcome.stderr
        if available == "no":
            assert not (tmp_path / "prune-args").exists()
        else:
            args = (tmp_path / "prune-args").read_text().splitlines()
            assert args.count("--keep-payload") == 2
            assert str(tmp_path / "payload.json") in args
            assert str(tmp_path / "previous-payload.json") in args
            assert json.loads((tmp_path / "previous-payload.json").read_text()) == {
                "web": "older"
            }


#: The 2026-11-14 merges, oldest first; `night_repo` fills in their commit SHAs.
_NIGHT = {name: "" for name in ("9f94", "00e5", "52d4", "7106", "99c3")}
_NIGHT_REPO: Path | None = None


def _git(*args: str, cwd: Path) -> str:
    """Run git with a throwaway identity, unsigned commits and no inherited repo."""
    identity = [
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@t",
        "-c",
        "commit.gpgsign=false",
    ]
    env = {
        key: value for key, value in os.environ.items() if not key.startswith("GIT_")
    }
    done = subprocess.run(
        ["git", *identity, *args],
        cwd=cwd,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    return done.stdout.strip()


def _use_repo(monkeypatch, module, repo: Path) -> None:
    """Point *module*'s `later_than` at the throwaway git repo *repo*."""
    real_later_than = module.later_than
    monkeypatch.setattr(
        module, "later_than", lambda since: real_later_than(since, cwd=repo)
    )


@pytest.fixture(scope="module", autouse=True)
def night_repo(tmp_path_factory):
    """A small git repo whose commits stand in for the 2026-11-14 merges."""
    global _NIGHT_REPO
    # Stands for merges 9f94d45 < 00e5f16 < 52d468b < 7106100 < 99c39c6, oldest first.
    patch = pytest.MonkeyPatch()
    for key in tuple(os.environ):
        if key.startswith("GIT_"):
            patch.delenv(key)
    repo = tmp_path_factory.mktemp("night")
    _git("init", "-q", cwd=repo)
    shas: dict[str, str] = {}
    for name in _NIGHT:
        _git("commit", "-q", "--allow-empty", "-m", name, cwd=repo)
        shas[name] = _git("rev-parse", "HEAD", cwd=repo)
    previous = dict(_NIGHT)
    _NIGHT.update(shas)
    _NIGHT_REPO = repo
    yield repo
    _NIGHT.clear()
    _NIGHT.update(previous)
    _NIGHT_REPO = None
    patch.undo()


def _pushed(commit: str, at: str) -> list[dict]:
    """A Zero build of *commit* pushed at *at* (UTC), as the registry lists it."""
    row = {"createTime": f"2026-11-14T{at}.000000Z", "package": "r/ge/zero"}
    return [
        {**row, "version": f"sha256:{commit[:12]}-image", "tags": []},
        {**row, "version": f"sha256:{commit[:12]}-attestation", "tags": []},
        {**row, "version": f"sha256:{commit[:12]}-index", "tags": [f"sha-{commit}"]},
    ]


def _replay(monkeypatch, versions: list[dict], release: str) -> set[str]:
    """Run Deploy's prune over *versions*; returns the `sha-` tags it leaves listed."""
    module = _load()
    repo = _NIGHT_REPO
    assert repo is not None
    gone: list[str] = []
    monkeypatch.setattr(module, "list_versions", lambda package: versions)
    monkeypatch.setattr(
        module,
        "index_children",
        lambda package, token: (
            lambda d: [
                d.replace("-index", "-image"),
                d.replace("-index", "-attestation"),
            ]
        ),
    )
    monkeypatch.setattr(module, "delete", lambda package, d: gone.append(d))
    _use_repo(monkeypatch, module, repo)
    module.prune("r/ge/zero", "token", 2, 2, f"sha-{release}")
    return {t for v in versions if v["version"] not in gone for t in v["tags"]}


def test_the_prune_before_a_queued_release_keeps_the_builds_it_still_needs(
    monkeypatch,
) -> None:
    """Deploy 43559482005 (2026-11-14 05:33:56) released 9f94d45 and deleted 00e5f16a's
    and 52d468's pushes, so their Deploys rebuilt them and the next prune kept those."""
    versions = [
        # The 02:33 release's build; its push time is a stand-in older than all five.
        *_pushed("50150cdeba18c68c1a917263ef2043a6302eb538", "02:20:00"),
        *_pushed(_NIGHT["9f94"], "05:00:50"),
        *_pushed(_NIGHT["00e5"], "05:09:00"),
        *_pushed(_NIGHT["52d4"], "05:14:57"),
        *_pushed(_NIGHT["7106"], "05:19:28"),
        *_pushed(_NIGHT["99c3"], "05:24:14"),
    ]

    kept = _replay(monkeypatch, versions, _NIGHT["9f94"])

    assert kept == {f"sha-{c}" for c in _NIGHT.values()}


def test_a_rebuilt_older_commit_never_costs_a_later_commit_its_build(
    monkeypatch,
) -> None:
    """Deploy 43560156873 (05:46:27) released 00e5f16a and deleted sha-71061008, whose
    Deploy wrote zero.json at 05:50:26; the Zero VM's pull answered `not found`."""
    versions = [
        *_pushed(_NIGHT["9f94"], "05:00:50"),
        *_pushed(_NIGHT["7106"], "05:19:28"),
        *_pushed(_NIGHT["99c3"], "05:24:14"),
        *_pushed(_NIGHT["00e5"], "05:36:19"),
        *_pushed(_NIGHT["52d4"], "05:38:30"),
    ]

    kept = _replay(monkeypatch, versions, _NIGHT["00e5"])

    assert kept == {f"sha-{_NIGHT[c]}" for c in ("00e5", "52d4", "7106", "99c3")}


def test_the_tip_release_in_a_quiet_queue_prunes_as_before(monkeypatch) -> None:
    """Nothing descends from the tip, so its prune keeps it and the two newest builds
    and deletes everything older: storage does not grow."""
    versions = [
        *_pushed(_NIGHT["00e5"], "05:36:19"),
        *_pushed(_NIGHT["52d4"], "05:38:30"),
        *_pushed(_NIGHT["99c3"], "05:50:06"),
    ]

    kept = _replay(monkeypatch, versions, _NIGHT["99c3"])

    assert kept == {f"sha-{_NIGHT['52d4']}", f"sha-{_NIGHT['99c3']}"}


def test_a_build_a_release_reuses_keeps_every_tag_it_carries(monkeypatch) -> None:
    """PR 09b: Zero is named by its content, so a release whose Zero inputs went back
    to an older build's reuses it and adds its own `sha-` tag, which the prune holds."""
    reused = _pushed(_NIGHT["9f94"], "05:00:50")
    reused[-1]["tags"] += [f"content-{'a' * 64}", f"sha-{_NIGHT['7106']}"]
    versions = [
        *reused,
        *_pushed(_NIGHT["00e5"], "05:09:00"),
        *_pushed(_NIGHT["52d4"], "05:14:57"),
    ]

    kept = _replay(monkeypatch, versions, _NIGHT["7106"])

    assert kept == {
        f"sha-{_NIGHT['9f94']}",
        f"content-{'a' * 64}",
        f"sha-{_NIGHT['7106']}",
        f"sha-{_NIGHT['00e5']}",
        f"sha-{_NIGHT['52d4']}",
    }


def test_a_queued_merge_that_reuses_an_older_build_keeps_it(monkeypatch) -> None:
    """PR 09b: a queued later merge whose Zero inputs match an older build just tags
    it, and the 2026-11-14 later-commit hold reads every tag, so that build stays."""
    reused = _pushed(_NIGHT["9f94"], "05:00:50")
    reused[-1]["tags"] += [f"content-{'a' * 64}", f"sha-{_NIGHT['99c3']}"]
    versions = [
        *reused,
        *_pushed(_NIGHT["00e5"], "05:09:00"),
        *_pushed(_NIGHT["52d4"], "05:14:57"),
        *_pushed(_NIGHT["7106"], "05:19:28"),
    ]

    kept = _replay(monkeypatch, versions, _NIGHT["7106"])

    assert kept == {
        f"sha-{_NIGHT['9f94']}",
        f"content-{'a' * 64}",
        f"sha-{_NIGHT['99c3']}",
        f"sha-{_NIGHT['52d4']}",
        f"sha-{_NIGHT['7106']}",
    }


def test_a_tag_whose_commit_git_cannot_place_falls_back_to_the_newest_builds(
    monkeypatch,
) -> None:
    """`git merge-base` exits 128 for a commit this checkout lacks; that build is judged
    by age alone, and the pass still runs."""
    unknown = "deadbeef" * 5
    versions = [
        *_pushed(unknown, "05:01:00"),
        *_pushed(_NIGHT["9f94"], "05:00:50"),
        *_pushed(_NIGHT["7106"], "05:19:28"),
        *_pushed(_NIGHT["99c3"], "05:24:14"),
    ]

    kept = _replay(monkeypatch, versions, _NIGHT["9f94"])

    assert kept == {f"sha-{_NIGHT[c]}" for c in ("9f94", "7106", "99c3")}


def test_only_a_full_commit_in_a_tag_is_asked_of_git(monkeypatch) -> None:
    """Review: `sha-main` reached git's argv, named the branch and kept an old build."""
    branch = [
        {**v, "tags": ["sha-main"] if v["tags"] else []}
        for v in _pushed("ab" * 20, "05:01:00")
    ]
    versions = [
        *branch,
        *_pushed(_NIGHT["9f94"], "05:00:50"),
        *_pushed(_NIGHT["7106"], "05:19:28"),
        *_pushed(_NIGHT["99c3"], "05:24:14"),
    ]
    import subprocess

    asked: list[list[str]] = []
    run = subprocess.run

    def recorded(command: list[str], **kwargs):
        """Record each git argv, then run it, so the test sees what reached git."""
        asked.append(list(command))
        return run(command, **kwargs)

    # A checkout with no local `main` answers 128 for it; only the argv shows a leak.
    monkeypatch.setattr(subprocess, "run", recorded)
    kept = _replay(monkeypatch, versions, _NIGHT["9f94"])

    assert "sha-main" not in kept
    assert not [argv for argv in asked if "main" in argv]


def test_a_checkout_that_cannot_place_the_release_prunes_nothing(monkeypatch) -> None:
    """Review: a shallow or broken checkout answered every ancestry question no, so the
    prune fell back to age and deleted the builds it protects; the image is skipped."""
    import subprocess

    import pytest

    module = _load()
    gone: list[str] = []
    versions = [
        *_pushed(_NIGHT["7106"], "05:19:28"),
        *_pushed(_NIGHT["99c3"], "05:24:14"),
    ]
    versions += _pushed(_NIGHT["9f94"], "05:00:50")
    monkeypatch.setattr(module, "list_versions", lambda package: versions)
    monkeypatch.setattr(module, "index_children", lambda package, token: _children)
    monkeypatch.setattr(module, "delete", lambda package, d: gone.append(d))

    with pytest.raises(subprocess.CalledProcessError):
        module.prune("r/ge/zero", "token", 2, 2, "sha-" + "deadbeef" * 5)
    assert gone == []


def test_a_dry_pass_that_cannot_place_the_release_reports_and_goes_on(
    monkeypatch, capsys
) -> None:
    """Review: the dry pass built `later_than` outside the delete path's
    guard, so an unplaceable release ended the run in a traceback at the first image."""
    module = _load()
    listed: list[str] = []

    def record(package: str) -> list[str]:
        """Record the package and report no versions."""
        listed.append(package)
        return []

    monkeypatch.setattr(module, "list_versions", record)

    assert module.main(["--release", "sha-" + "deadbeef" * 5]) == 1
    assert len(listed) == len(module.IMAGES)
    assert "not pruned" in capsys.readouterr().err


def test_an_unexpected_git_status_aborts_the_pass_with_nothing_deleted(
    monkeypatch, night_repo
) -> None:
    """Review: a `merge-base` status other than 0, 1 or 128 must not read as
    "not later", or the age cutoff would delete a queued release's build."""
    import subprocess

    import pytest

    module = _load()
    gone: list[str] = []
    versions = [
        *_pushed(_NIGHT["9f94"], "05:00:50"),
        *_pushed(_NIGHT["00e5"], "05:09:00"),
        *_pushed(_NIGHT["52d4"], "05:14:57"),
        *_pushed(_NIGHT["7106"], "05:19:28"),
    ]
    run = subprocess.run

    def broken(command: list[str], **kwargs):
        """Answer `merge-base` with exit 2; every other git call runs for real."""
        if command[1] == "merge-base":
            return subprocess.CompletedProcess(command, 2, b"", b"fatal: broken")
        return run(command, **kwargs)

    monkeypatch.setattr(module, "list_versions", lambda package: versions)
    monkeypatch.setattr(module, "index_children", lambda package, token: _children)
    monkeypatch.setattr(module, "delete", lambda package, d: gone.append(d))
    _use_repo(monkeypatch, module, night_repo)
    monkeypatch.setattr(module.subprocess, "run", broken)

    with pytest.raises(subprocess.CalledProcessError):
        module.prune("r/ge/zero", "token", 2, 2, f"sha-{_NIGHT['9f94']}")
    assert gone == []


def test_a_shallow_checkout_prunes_nothing(tmp_path) -> None:
    """Review: a shallow checkout can place the release yet cut the path to it
    from a later commit, so ancestry answers no; a full checkout still answers."""
    import subprocess

    import pytest

    module = _load()
    source, shallow = tmp_path / "source", tmp_path / "shallow"
    source.mkdir()

    _git("init", "-q", cwd=source)
    _git("commit", "-q", "--allow-empty", "-m", "one", cwd=source)
    _git("commit", "-q", "--allow-empty", "-m", "two", cwd=source)
    _git("clone", "-q", "--depth", "1", f"file://{source}", str(shallow), cwd=tmp_path)
    tip = _git("rev-parse", "HEAD", cwd=source)

    assert module.later_than(f"sha-{tip}", cwd=source)(f"sha-{tip}") is False
    with pytest.raises(subprocess.CalledProcessError):
        module.later_than(f"sha-{tip}", cwd=shallow)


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


def test_only_a_version_still_listed_after_the_pass_is_a_refusal(monkeypatch) -> None:
    """Deploy 785d30723: beast may delete but not read the operation, and a child goes
    with its index; both exited non-zero and warned on a release that had pruned."""
    module = _load()
    versions = [*_build("a", 1), *_build("b", 10), *_build("c", 20)]
    stuck = "sha256:a-attestation"
    listings = iter([versions, [v for v in versions if "a-" not in v["version"]]])
    monkeypatch.setattr(module, "list_versions", lambda package: next(listings))
    monkeypatch.setattr(module, "index_children", lambda package, token: _children)
    monkeypatch.setattr(
        module, "delete", lambda package, digest: "PERMISSION_DENIED on operation"
    )
    assert module.prune("r/ge/web", "token", 2, 2) == (3, [])

    listings = iter(
        [
            versions,
            [v for v in versions if "a-" not in v["version"] or v["version"] == stuck],
        ]
    )
    assert module.prune("r/ge/web", "token", 2, 2) == (
        3,
        ["PERMISSION_DENIED on operation"],
    )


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


def test_a_failed_tags_list_deletes_nothing(monkeypatch, capsys) -> None:
    """PR 2081 review: `tags list` is the only full record of a build's release tags,
    so when it fails the image is reported unpruned and nothing is deleted."""
    import json
    import subprocess

    module = _load()
    deleted: list[str] = []

    def gcloud(*args: str) -> str:
        """Answer the token and four Zero builds, tagged only under `--include-tags`
        as in gcloud 590; refuse `tags list`."""
        if args[0] == "auth":
            return "token\n"
        if args[2] == "tags":
            raise subprocess.CalledProcessError(1, ["gcloud", *args], "", "DENIED")
        return json.dumps(
            [
                {
                    "version": f"sha256:{d * 64}",
                    "createTime": f"2026-11-16T21:0{n}:00.000000Z",
                    "tags": [f"sha-{d * 40}"] if "--include-tags" in args else "",
                    "package": args[4],
                }
                for n, d in enumerate("abcd")
            ]
        )

    # Review note (pre-push review: "the asserts mostly check the stub's own error"):
    # the index, git and delete stubs keep the network and git out, so a prune that
    # read past the failed listing reaches `delete`; with a fallback to
    # `images list --include-tags`, `main` returned 0 here (checked 2026-11-16).
    monkeypatch.setattr(module, "_gcloud", gcloud)
    monkeypatch.setattr(module, "index_children", lambda _p, _t: lambda _d: [])
    monkeypatch.setattr(module, "later_than", lambda _release: lambda _tag: False)
    monkeypatch.setattr(module, "delete", lambda _p, digest: deleted.append(digest))

    assert module.main(["zero", "--delete", "--release", "sha-" + "e" * 40]) == 1
    assert deleted == []
    assert "zero: not pruned: CalledProcessError" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("images", "field", "reference", "error"),
    [
        (
            ["web"],
            "web",
            "foreign.example/p/ge/web@sha256:" + "a" * 64,
            "invalid web image reference",
        ),
        (["web"], "web", "r/ge/web@sha256:not-a-digest", "invalid web digest"),
        (
            [],
            "control_plane",
            "foreign.example/p/ge/control-plane@sha256:" + "a" * 64,
            "invalid control_plane image reference",
        ),
        (
            [],
            "control_plane",
            "r/ge/control-plane@sha256:not-a-digest",
            "invalid control_plane digest",
        ),
    ],
)
def test_an_invalid_payload_refuses_delete_before_any_registry_call(
    images: list[str],
    field: str,
    reference: str,
    error: str,
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    """Reject invalid required images before a selected or default cleanup pass."""
    module = _load()
    payload = tmp_path / "previous.json"
    payload.write_text(
        json.dumps(
            {
                "control_plane": "r/ge/control-plane@sha256:" + "b" * 64,
                "web": "r/ge/web@sha256:" + "c" * 64,
                field: reference,
            }
        )
    )
    calls = []

    def registry(*args):
        """Record credential, listing or delete access if validation regresses."""
        calls.append(args)
        return ""

    monkeypatch.setattr(module, "_gcloud", registry)
    monkeypatch.setattr(module, "list_versions", registry)
    monkeypatch.setattr(module, "index_children", registry)
    monkeypatch.setattr(module, "delete", registry)
    with pytest.raises(SystemExit) as exited:
        module.main(
            [*images, "--registry", "r/ge", "--delete", "--keep-payload", str(payload)]
        )
    assert exited.value.code == 2
    assert calls == []
    assert error in capsys.readouterr().err


_PINNED = "sha256:" + "a" * 64


def _bundle(tmp_path: Path, name: str) -> Path:
    """An eval bundle as `bundle.toml` writes it: `[images]` pins `name` by digest."""
    bundle = tmp_path / "bundle.toml"
    bundle.write_text(
        "[images]\n"
        f'python = "python:3.13-slim@sha256:{"d" * 64}"\n'
        f'{name.replace("-", "_")} = "r/ge/{name}:sha-{"a" * 40}@{_PINNED}"\n'
    )
    return bundle


def _pruned(module, monkeypatch, name: str, *extra: str) -> set[str]:
    """Run `main --delete` on one image whose oldest-but-one build `a` is pinned;
    returns every digest it deleted."""
    repo = f"r/ge/{name}"
    versions = [*_build("x", 1), *_build("a", 5), *_build("b", 10), *_build("c", 20)]
    for version in versions:
        version["package"] = repo
    pinned = next(v for v in versions if v["version"] == "sha256:a-index")
    pinned.update(version=_PINNED, tags=["sha-a"])
    removed: list[str] = []
    monkeypatch.setattr(module, "list_versions", lambda _: versions)
    monkeypatch.setattr(module, "_gcloud", lambda *_: "token")
    monkeypatch.setattr(
        module,
        "index_children",
        lambda *_: lambda d: _children("sha256:a-index" if d == _PINNED else d),
    )
    monkeypatch.setattr(module, "delete", lambda _p, digest: removed.append(digest))
    assert module.main([name, "--registry", "r/ge", "--delete", *extra]) == 0
    return set(removed)


def _two_old_pins(module, monkeypatch):
    """Builds `x` and `a` of `web` fall below the keep floor; returns `x`'s digest and
    a runner of `main --delete web` that gives every digest it deleted."""
    rolled = "sha256:" + "e" * 64
    names = {rolled: "sha256:x-index", _PINNED: "sha256:a-index"}
    versions = [*_build("x", 1), *_build("a", 5), *_build("b", 10), *_build("c", 20)]
    for version in versions:
        version["package"] = "r/ge/web"
    for digest, index in names.items():
        listed = next(v for v in versions if v["version"] == index)
        listed.update(version=digest, tags=["held"])
    removed: list[str] = []

    def children(digest: str) -> list[str]:
        """The children of a build, found by the index it was renamed from."""
        return _children(names.get(digest, digest))

    def run(*flags: str) -> set[str]:
        """Run the pass with `flags` and return what it deleted."""
        removed.clear()
        assert module.main(["web", "--registry", "r/ge", "--delete", *flags]) == 0
        return set(removed)

    monkeypatch.setattr(module, "list_versions", lambda _: versions)
    monkeypatch.setattr(module, "_gcloud", lambda *_: "token")
    monkeypatch.setattr(module, "index_children", lambda *_: children)
    monkeypatch.setattr(module, "delete", lambda _p, digest: removed.append(digest))
    return rolled, run


@pytest.mark.parametrize("name", ["control-plane", "web", "plugin-run", "zero"])
def test_a_digest_an_eval_bundle_pins_outlives_the_keep_floor(
    name: str, tmp_path: Path, monkeypatch
) -> None:
    """A digest an eval bundle pins outlives the keep floor, held like a payload's."""
    module = _load()
    older = {"sha256:x-image", "sha256:x-attestation", "sha256:x-index"}
    pinned = {_PINNED, "sha256:a-image", "sha256:a-attestation"}

    assert _pruned(module, monkeypatch, name) == older | pinned
    held = _pruned(
        module, monkeypatch, name, "--keep-bundle", str(_bundle(tmp_path, name))
    )
    assert held == older


def test_a_bundle_hold_adds_to_the_payload_hold_of_the_same_package(
    tmp_path: Path, monkeypatch
) -> None:
    """Deploy passes both flags: each alone leaves the other's build to be deleted,
    and together they keep both."""
    module = _load()
    rolled, run = _two_old_pins(module, monkeypatch)
    payload = tmp_path / "previous.json"
    payload.write_text(
        json.dumps(
            {
                "control_plane": f"r/ge/control-plane@{_PINNED}",
                "web": f"r/ge/web@{rolled}",
            }
        )
    )
    pay = ["--keep-payload", str(payload)]
    bundle = ["--keep-bundle", str(_bundle(tmp_path, "web"))]

    assert {
        "payload": run(*pay),
        "bundle": run(*bundle),
        "both": run(*pay, *bundle),
    } == {
        "payload": {_PINNED, "sha256:a-image", "sha256:a-attestation"},
        "bundle": {rolled, "sha256:x-image", "sha256:x-attestation"},
        "both": set(),
    }


def test_each_bundle_deploy_names_holds_its_own_pin(
    tmp_path: Path, monkeypatch
) -> None:
    """Deploy repeats --keep-bundle, one per plugin: each alone leaves the other's build
    to be deleted, and together they keep both."""
    module = _load()
    rolled, run = _two_old_pins(module, monkeypatch)
    first = _bundle(tmp_path, "web")
    second = tmp_path / "second.toml"
    second.write_text(
        f'[images]\nweb = "r/ge/web@{rolled}"\nzero = "r/ge/zero@sha256:{"6" * 64}"\n'
    )
    one, two = ["--keep-bundle", str(first)], ["--keep-bundle", str(second)]

    assert {"first": run(*one), "second": run(*two), "both": run(*one, *two)} == {
        "first": {rolled, "sha256:x-image", "sha256:x-attestation"},
        "second": {_PINNED, "sha256:a-image", "sha256:a-attestation"},
        "both": set(),
    }
    assert module.bundle_holds([first, second], "r/ge") == {
        "web": {_PINNED, rolled},
        "zero": {"sha256:" + "6" * 64},
    }


def test_a_bundle_holds_every_digest_it_names_for_each_package(tmp_path: Path) -> None:
    """Digests are read at any depth for any package; a Python base is not a pin."""
    module = _load()
    bundle = tmp_path / "bundle.toml"
    bundle.write_text(
        f'python = "python:3.13-slim@sha256:{"d" * 64}"\n'
        f'[images]\nweb = "r/ge/web:sha-x@sha256:{"1" * 64}"\n'
        f'[nested.deeper]\nrefs = ["r/ge/zero@sha256:{"2" * 64}", '
        f'"r/ge/zero:content-y@sha256:{"3" * 64}"]\n'
    )

    assert module.bundle_holds([bundle], "r/ge") == {
        "web": {"sha256:" + "1" * 64},
        "zero": {"sha256:" + "2" * 64, "sha256:" + "3" * 64},
    }


def test_a_bundle_pin_to_a_nested_image_name_is_held_under_that_name(
    tmp_path: Path,
) -> None:
    """A registry image path may nest, as a payload's prefix match allows; one such
    pin must not stop the pass."""
    module = _load()
    bundle = tmp_path / "bundle.toml"
    bundle.write_text(
        f'[images]\nnested = "r/ge/team/web:sha-x@sha256:{"4" * 64}"\n'
        f'flat = "r/ge/web@sha256:{"5" * 64}"\n'
    )

    assert module.bundle_holds([bundle], "r/ge") == {
        "team/web": {"sha256:" + "4" * 64},
        "web": {"sha256:" + "5" * 64},
    }


def test_every_committed_eval_bundle_names_images_under_the_pruned_registry() -> None:
    """A ref outside `DEFAULT_REGISTRY` is not read as a pin, so the prune would
    delete its image."""
    module = _load()
    bundles = scanned_files(SCRIPTS.parent, SCANS, untracked=True)

    holds = module.bundle_holds(bundles, module.DEFAULT_REGISTRY)

    # plugin-run is not in a committed eval bundle since the alert-triage eval was
    # deleted; test_current_and_previous_release_payloads_hold_plugin_run proves deploy
    # holds it from the current and previous payloads.
    assert {"judge-bridge"} <= set(holds)


@pytest.mark.parametrize(
    ("text", "error"),
    [
        (
            f'[images]\nplugin_run = "r/ge/plugin-run:sha-a@sha256:{"x" * 64}"\n',
            "bundle.toml: invalid image reference",
        ),
        (
            '[images]\nplugin_run = "r/ge/plugin-run:sha-a"\n',
            "bundle.toml: invalid image reference",
        ),
        ("[images\n", "bundle.toml: "),
        (None, "bundle.toml"),
    ],
)
def test_an_unreadable_or_malformed_bundle_refuses_delete_before_any_registry_call(
    text: str | None, error: str, tmp_path: Path, monkeypatch, capsys
) -> None:
    """A bundle the prune cannot read in full stops the pass with exit 2 before any
    credential, listing or delete, as a bad payload does."""
    module = _load()
    bundle = tmp_path / "bundle.toml"
    if text is not None:
        bundle.write_text(text)
    calls = []

    def registry(*args):
        """Record credential, listing or delete access if validation regresses."""
        calls.append(args)
        return ""

    monkeypatch.setattr(module, "_gcloud", registry)
    monkeypatch.setattr(module, "list_versions", registry)
    monkeypatch.setattr(module, "index_children", registry)
    monkeypatch.setattr(module, "delete", registry)
    with pytest.raises(SystemExit) as exited:
        module.main(["--registry", "r/ge", "--delete", "--keep-bundle", str(bundle)])
    assert exited.value.code == 2
    assert calls == []
    assert error in capsys.readouterr().err


@pytest.mark.parametrize("plugins", [["alpha", "beta", "gamma"], []])
def test_deploy_names_every_eval_bundle_to_the_prune(
    plugins: list[str], tmp_path: Path
) -> None:
    """STA-327: one `--keep-bundle` per globbed bundle, so a new plugin needs no edit;
    none for a plugin without a bundle, and none when no plugin has one."""
    import yaml

    workflow = SCRIPTS.parent / ".github" / "workflows" / "deploy.yml"
    steps = yaml.safe_load(workflow.read_text())["jobs"]["apply"]["steps"]
    step = next(
        s
        for s in steps
        if s.get("name") == "Delete superseded builds of the hosted images"
    )
    scripts = tmp_path / "infra/main-vm"
    scripts.mkdir(parents=True)
    previous = scripts / "last-release.sh"
    previous.write_text("#!/bin/sh\nprintf '{}\\n'\n")
    previous.chmod(0o755)
    uv = tmp_path / "uv"
    uv.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$RUNNER_TEMP/prune-args"\n')
    uv.chmod(0o755)
    for plugin in plugins:
        folder = tmp_path / "packages/plugins" / plugin / "evals/generator"
        folder.mkdir(parents=True)
        (folder / "bundle.toml").write_text("[images]\n")
    (tmp_path / "packages/plugins/bare/evals/generator").mkdir(parents=True)
    env = {
        **os.environ,
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "RUNNER_TEMP": str(tmp_path),
        "COMMIT": "c" * 40,
    }

    outcome = subprocess.run(
        ["bash", "-c", step["run"]],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
    )

    assert outcome.returncode == 0, outcome.stderr
    args = (tmp_path / "prune-args").read_text().splitlines()
    # The release and delete flags are the step's own, unchanged here. A bundle line
    # moved past the `||` fallback never reaches the stub, so `named` would be empty.
    named = [args[i + 1] for i, arg in enumerate(args) if arg == "--keep-bundle"]
    assert named == [
        f"packages/plugins/{plugin}/evals/generator/bundle.toml" for plugin in plugins
    ]
    assert args.count("--keep-payload") == 2
