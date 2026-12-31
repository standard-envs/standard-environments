"""The GitHub Actions record authorizing hosted image reuse."""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import zipfile
from pathlib import Path

import pytest
from hosted_image_test_support import _load as _load_builder

SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "hosted_build_record.py"


def _load():
    """Load the workflow's reader without invoking its command line."""
    spec = importlib.util.spec_from_file_location("hosted_build_record", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _record():
    """Return the producer, artifact and uploaded envelope for attempt two."""
    run = {
        "id": 14,
        "head_sha": "c" * 40,
        "run_attempt": 2,
        "path": ".github/workflows/build-images.yml",
        "event": "workflow_run",
        "head_branch": "main",
        "head_repository": {"full_name": "owner/ge"},
        "conclusion": "success",
    }
    rows = [
        {
            "image": "web",
            "tag": "us-east1-docker.pkg.dev/p/ge/web:content-" + "a" * 64,
            "ref": "us-east1-docker.pkg.dev/p/ge/web@sha256:" + "b" * 64,
            "commit": "c" * 40,
            "build_source": "b" * 40,
        }
    ]
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as output:
        output.writestr(
            "hosted-image-build.json", json.dumps({"run_attempt": 2, "images": rows})
        )
    blob = archive.getvalue()
    artifact = {
        "id": 38,
        "created_at": "2026-11-21T19:00:00Z",
        "name": "hosted-image-build",
        "workflow_run": {"id": 14},
        "expired": False,
        "digest": "sha256:" + hashlib.sha256(blob).hexdigest(),
    }
    return run, artifact, blob, rows


def test_an_intervening_noop_build_keeps_the_preceding_image_record(
    tmp_path: Path,
    monkeypatch,
) -> None:
    """A later successful hosted-only Build has no artifact and cannot hide a hit."""
    module = _load()
    run, artifact, blob, rows = _record()
    noop = {**run, "id": 15, "run_attempt": 1}
    called = []
    responses = {
        "workflows/build-images.yml/runs?"
        "branch=main&event=workflow_run&status=success&per_page=1": {
            "workflow_runs": [noop]
        },
        "runs/15/artifacts?name=hosted-image-build-1": {"artifacts": []},
        "artifacts?name=hosted-image-build": [{"artifacts": [artifact]}],
        "runs/14": run,
    }

    def api(repository: str, path: str, **kwargs) -> bytes:
        """Provide the no-op run only if the reader still selects workflows first."""
        assert repository == "owner/ge"
        called.append((path, kwargs))
        return (
            blob if path == "artifacts/38/zip" else json.dumps(responses[path]).encode()
        )

    monkeypatch.setattr(module, "_api", api)
    selected = module.previous_build("owner/ge")
    assert selected == rows
    record = tmp_path / "verified-build.json"
    record.write_text(json.dumps(selected))
    builder = _load_builder()
    assert builder.recorded_build(
        record,
        "us-east1-docker.pkg.dev/p/ge/web",
        "us-east1-docker.pkg.dev/p/ge/web:content-" + "a" * 64,
        "c" * 40,
        None,
    ) == ("us-east1-docker.pkg.dev/p/ge/web@sha256:" + "b" * 64, "b" * 40)
    assert called == [
        ("artifacts?name=hosted-image-build", {"paginate": True}),
        ("runs/14", {}),
        ("artifacts/38/zip", {}),
    ]


@pytest.mark.parametrize(
    ("case", "reads"),
    [
        ("valid", 3),
        ("dispatch", 3),
        ("missing", 1),
        ("old_name", 1),
        ("expired", 1),
        ("damaged", 3),
        ("foreign", 2),
        ("wrong_workflow", 2),
        ("failed", 2),
        ("wrong_branch", 2),
        ("wrong_event", 2),
        ("wrong_run", 2),
        ("wrong_attempt", 3),
    ],
)
def test_only_a_verified_main_build_record_is_used(case, reads, monkeypatch) -> None:
    """An absent or inadmissible record returns no cache entries and retries nothing."""
    module = _load()
    run, artifact, blob, rows = _record()
    if case == "foreign":
        run["head_repository"] = {"full_name": "fork/ge"}
    elif case == "wrong_workflow":
        run["path"] = ".github/workflows/ci.yml"
    elif case == "failed":
        run["conclusion"] = "failure"
    elif case == "wrong_branch":
        run["head_branch"] = "feature"
    elif case == "dispatch":
        run["event"] = "workflow_dispatch"
    elif case == "wrong_event":
        run["event"] = "push"
    elif case == "wrong_run":
        run["id"] = 15
    elif case == "wrong_attempt":
        run["run_attempt"] = 3
    artifact["expired"] = case == "expired"
    if case == "old_name":
        artifact["name"] = "hosted-image-build-2"
    responses = {
        "artifacts?name=hosted-image-build": json.dumps(
            [{"artifacts": [] if case == "missing" else [artifact]}]
        ).encode(),
        "runs/14": json.dumps(run).encode(),
        "artifacts/38/zip": b"different bytes" if case == "damaged" else blob,
    }
    called = []

    def api(repository: str, path: str, **kwargs) -> bytes:
        """Return only the expected API responses in order."""
        assert repository == "owner/ge"
        called.append(path)
        return responses[path]

    monkeypatch.setattr(module, "_api", api)
    expected = rows if case in ("valid", "dispatch") else []
    assert module.previous_build("owner/ge") == expected
    assert called == list(responses)[:reads]


def test_the_newest_eligible_artifact_can_follow_other_producers_and_pages(monkeypatch):
    """One listing traverses retained records without a workflow-history cutoff."""
    module = _load()
    run, artifact, blob, rows = _record()
    newer = {
        **artifact,
        "id": 40,
        "created_at": "2026-11-21T20:00:00Z",
        "workflow_run": {"id": 16},
    }
    older = {
        **artifact,
        "id": 41,
        "created_at": "2026-11-21T18:00:00Z",
        "workflow_run": {"id": 10},
    }
    called = []
    responses = {
        "artifacts?name=hosted-image-build": [
            {"artifacts": [newer]},
            {"artifacts": [older, artifact]},
        ],
        "runs/16": {**run, "id": 16, "conclusion": "cancelled"},
        "runs/14": run,
    }

    def api(repository: str, path: str, **kwargs) -> bytes:
        """Reject an extra producer read or any repeated read."""
        assert repository == "owner/ge" and path not in called
        called.append(path)
        return (
            blob if path == "artifacts/38/zip" else json.dumps(responses[path]).encode()
        )

    monkeypatch.setattr(module, "_api", api)
    assert module.previous_build("owner/ge") == rows
    assert called == [*responses, "artifacts/38/zip"]


def test_the_artifact_listing_follows_pages_without_repeating_a_snapshot(monkeypatch):
    """gh consumes each linked page once and groups the responses for selection."""
    import subprocess

    module = _load()
    called = []

    def command(argv, **kwargs):
        """Capture the actual listing command instead of replacing the API helper."""
        called.append(argv)
        return subprocess.CompletedProcess(argv, 0, b'[{"artifacts": []}]')

    monkeypatch.setattr(module.subprocess, "run", command)
    assert module.previous_build("owner/ge") == []
    assert called == [
        [
            "gh",
            "api",
            "repos/owner/ge/actions/artifacts?name=hosted-image-build",
            "--paginate",
            "--slurp",
        ]
    ]


def test_the_workflow_records_its_attempt_under_the_stable_artifact_name(tmp_path):
    """The uploaded JSON matches the reader's envelope, including a rerun attempt."""
    import os
    import subprocess

    import yaml

    workflow = SCRIPT.parent.parent / ".github/workflows/build-images.yml"
    steps = yaml.safe_load(workflow.read_text())["jobs"]["build"]["steps"]
    upload = next(
        step
        for step in steps
        if step.get("name") == "Retain the hosted image build record"
    )
    assert upload["with"]["name"] == "hosted-image-build"
    assert upload["with"]["overwrite"] is True
    build = next(
        step
        for step in steps
        if step.get("name") == "Build and push the release images for this commit"
    )
    assemble = build["run"][build["run"].index('recipe=""') :]
    rows = tmp_path / "rows"
    rows.mkdir()
    row = _record()[3][0]
    (rows / "web.json").write_text(json.dumps(row))
    subprocess.run(
        ["bash", "-euc", 'rows="$RUNNER_TEMP/rows"\n' + assemble],
        env={**os.environ, "RUNNER_TEMP": str(tmp_path), "GITHUB_RUN_ATTEMPT": "3"},
        check=True,
    )
    assert json.loads((tmp_path / "hosted-image-build.json").read_text()) == {
        "run_attempt": 3,
        "images": [row],
    }


def test_only_a_paired_build_requires_its_record_upload():
    """A lost paired record would let Migrate skip the private migrations silently."""
    import yaml

    workflow = SCRIPT.parent.parent / ".github/workflows/build-images.yml"
    steps = yaml.safe_load(workflow.read_text())["jobs"]["build"]["steps"]
    (upload,) = [
        s for s in steps if s.get("with", {}).get("name") == "hosted-image-build"
    ]
    assert upload["continue-on-error"] == "${{ needs.pending.outputs.pair == '' }}"
    assert upload["with"]["if-no-files-found"] == "error"


def _checked_pair():
    """Describe the last successful Build independently of the incoming tips."""
    return {
        "release_id": "14-2",
        "public": {"repository": "owner/ge", "sha": "c" * 40, "check_run_id": 11},
        "private": {"repository": "owner/cloud", "sha": "b" * 40, "check_run_id": 12},
    }


def _resolve(
    tmp_path,
    monkeypatch,
    *,
    marker,
    previous=True,
    changes=None,
    job_changes=None,
    dispatch=None,
    invalid_newer=False,
    prior_pair=None,
    unavailable=None,
    public_sha="e" * 40,
):
    """Run the selector with Actions reads replaced by recorded response shapes."""
    import subprocess

    module = _load()
    build, artifact, _, rows = _record()
    payload = {"run_attempt": 2, "images": rows}
    if previous:
        payload["pair"] = prior_pair or _checked_pair()
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as output:
        output.writestr("hosted-image-build.json", json.dumps(payload))
    blob = archive.getvalue()
    artifact["digest"] = "sha256:" + hashlib.sha256(blob).hexdigest()
    private = {
        "path": ".github/workflows/ci.yml",
        "name": "CI",
        "id": 31,
        "head_sha": "d" * 40,
        "head_branch": "main",
        "event": "push",
        "run_attempt": 2,
        "head_repository": {"full_name": "owner/cloud"},
        "status": "in_progress",
        "conclusion": None,
        **(changes or {}),
    }
    job = {
        "name": "merged",
        "run_id": 31,
        "run_attempt": 2,
        "head_sha": "d" * 40,
        "status": "completed" if marker else "queued",
        "conclusion": marker,
        **(job_changes or {}),
    }
    public = {
        **private,
        "id": 29,
        "head_repository": {"full_name": "owner/ge"},
        "head_sha": public_sha,
        "status": "completed",
        "conclusion": dispatch,
    }
    artifacts = [artifact]
    if dispatch:
        build["event"] = "workflow_dispatch"
    if invalid_newer:
        artifacts.append({**artifact, "id": 39, "workflow_run": {"id": 15}})

    def command(argv, **kwargs):
        """Supply the previous digest-verified artifact, main ref, CI and its jobs."""
        path = argv[argv.index("api") + 1]
        env = kwargs["env"]
        assert "HOSTED_READER_TOKEN" not in env
        if path.startswith("repos/owner/cloud/"):
            assert env["GH_TOKEN"] == "fixture"
            assert argv[0].endswith("retry_network.sh")
        else:
            assert env["GH_TOKEN"] == "public"
        if path.split("?")[0] == f"repos/owner/ge/actions/{unavailable}":
            raise subprocess.CalledProcessError(1, argv)
        if path == "repos/owner/ge/actions/artifacts/39/zip":
            return subprocess.CompletedProcess(argv, 0, b"corrupt")
        if path == "repos/owner/ge/actions/artifacts/38/zip":
            return subprocess.CompletedProcess(argv, 0, blob)
        responses = {
            "repos/owner/ge/actions/artifacts": [{"artifacts": artifacts}],
            "repos/owner/ge/actions/runs/15": {**build, "id": 15},
            "repos/owner/ge/actions/workflows/ci.yml/runs": [
                {"workflow_runs": [public]}
            ],
            "repos/owner/ge/actions/runs/14": build,
            "repos/owner/cloud/git/ref/heads/main": {"object": {"sha": "d" * 40}},
            "repos/owner/cloud/actions/workflows/ci.yml/runs": [
                {"workflow_runs": [{**private, "id": 28, "conclusion": "success"}]},
                {"workflow_runs": [private]},
            ],
            "repos/owner/cloud/actions/runs/31/attempts/2/jobs": [
                {"jobs": []},
                {"jobs": [job]},
            ],
        }
        return subprocess.CompletedProcess(
            argv, 0, json.dumps(responses[path.split("?")[0]]).encode()
        )

    target = tmp_path / "selection.json"
    for key, value in {
        "GITHUB_REPOSITORY": "owner/ge",
        "GITHUB_RUN_ID": "35",
        "GITHUB_RUN_ATTEMPT": "1",
        "HEAD_SHA": public_sha,
        "PUBLIC_CHECK_ID": "" if dispatch else "30",
        "GH_TOKEN": "public",
        "HOSTED_REPOSITORY": "owner/cloud",
        "HOSTED_READER_TOKEN": "fixture",
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(module.subprocess, "run", command)
    monkeypatch.setattr(module.sys, "argv", [str(SCRIPT), str(target), "--resolve"])
    module.main()
    return json.loads(target.read_text())


@pytest.mark.parametrize("marker", [None, "failure", "cancelled"])
def test_unchecked_private_tip_keeps_the_last_good_revision(
    tmp_path, monkeypatch, marker
):
    """A pending or unsuccessful job cannot block public work or replace a good SHA."""
    monkeypatch.setenv("APPLIED_PRIVATE", json.dumps(_checked_pair()["private"]))
    assert _resolve(tmp_path, monkeypatch, marker=marker) == {
        "private_changed": False,
        "pair": {
            "release_id": "35-1",
            "public": {"repository": "owner/ge", "sha": "e" * 40, "check_run_id": 30},
            "private": {
                "repository": "owner/cloud",
                "sha": "b" * 40,
                "check_run_id": 12,
            },
        },
    }


def test_successful_marker_qualifies_while_dispatch_is_in_progress(
    tmp_path, monkeypatch
):
    """The private job can wake Build before its workflow finishes."""
    selection = _resolve(tmp_path, monkeypatch, marker="success")
    assert selection["private_changed"] is True
    assert selection["pair"]["private"] == {
        "repository": "owner/cloud",
        "sha": "d" * 40,
        "check_run_id": 31,
    }


@pytest.mark.parametrize(
    "changes",
    [
        {"head_sha": "a" * 40},
        {"head_branch": "feature"},
        {"event": "workflow_dispatch"},
        {"head_repository": {"full_name": "fork/cloud"}},
        {"path": ".github/workflows/other.yml"},
    ],
)
def test_unrelated_check_cannot_bootstrap_a_pair(tmp_path, monkeypatch, changes):
    """Until there is a verified pair, only an exact private marker can create one."""
    assert _resolve(
        tmp_path, monkeypatch, marker="success", previous=False, changes=changes
    ) == {"private_changed": False, "pair": None}


@pytest.mark.parametrize(
    "job_changes",
    [
        {"run_id": 28},
        {"run_attempt": 1},
        {"head_sha": "a" * 40},
        {"name": "dispatch"},
        {"status": "in_progress"},
    ],
)
def test_marker_must_belong_to_latest_attempt(tmp_path, monkeypatch, job_changes):
    """A successful but unrelated job cannot authorize the current tip."""
    assert _resolve(
        tmp_path, monkeypatch, marker="success", previous=False, job_changes=job_changes
    ) == {"private_changed": False, "pair": None}


def test_dispatch_retains_previous_verified_private_despite_invalid_newer_record(
    tmp_path,
    monkeypatch,
):
    """Skip damaged evidence and keep the prior private check ID on a public change."""
    selection = _resolve(
        tmp_path, monkeypatch, marker=None, dispatch="success", invalid_newer=True
    )
    assert selection["pair"]["public"] == {
        "repository": "owner/ge",
        "sha": "e" * 40,
        "check_run_id": 29,
    }
    assert selection["pair"]["private"] == _checked_pair()["private"]


def test_dispatch_requires_successful_public_push(tmp_path, monkeypatch):
    """A dispatch with failed public CI cannot produce a pair."""
    with pytest.raises(ValueError, match="public main"):
        _resolve(tmp_path, monkeypatch, marker="success", dispatch="failure")


def _jobs():
    """Read the two jobs that pin and consume the selected sources."""
    import yaml

    workflow = SCRIPT.parent.parent / ".github/workflows/build-images.yml"
    return yaml.safe_load(workflow.read_text())["jobs"]


def test_workflow_checks_out_only_the_selected_pair_with_scoped_reader():
    """Admit before reading hosted sources and persist no checkout credentials."""
    jobs = _jobs()
    pending, build = jobs["pending"], jobs["build"]
    assert pending["outputs"].get("pair") == "${{ steps.resolve.outputs.pair }}"
    for job in (pending, build):
        reader = next(s for s in job["steps"] if s.get("id") == "reader")
        assert reader["uses"] == (
            "actions/create-github-app-token@acaece7d8da19e4b5d04e168913c70a76932682e"
        )
        assert reader["with"]["owner"] == "standard-envs"
        assert reader["with"]["repositories"] == "standard-environments-cloud"
        assert reader["with"]["app-id"] == "${{ vars.HOSTED_READER_APP_ID }}"
        assert (
            reader["with"]["private-key"] == "${{ secrets.HOSTED_READER_PRIVATE_KEY }}"
        )
        assert reader["with"]["permission-contents"] == "read"
        if job is pending:
            assert reader["with"]["permission-actions"] == "read"
            assert reader["if"] == (
                "steps.admission.outputs.current == 'true' "
                "&& vars.HOSTED_READER_APP_ID != ''"
            )
        else:
            assert reader["if"] == "needs.pending.outputs.pair != ''"
    resolve = next(s for s in pending["steps"] if s.get("id") == "resolve")
    assert resolve["env"]["PUBLIC_CHECK_ID"] == "${{ github.event.workflow_run.id }}"
    assert resolve["env"]["HEAD_SHA"] == build["env"]["COMMIT"]
    assert resolve["env"]["HOSTED_READER_TOKEN"] == "${{ steps.reader.outputs.token }}"
    steps = build["steps"]
    outer, inner = [
        s for s in steps if s.get("uses", "").startswith("actions/checkout@")
    ]
    assert outer["with"]["ref"] == build["env"]["COMMIT"]
    assert outer["with"]["persist-credentials"] is False
    assert inner["with"]["persist-credentials"] is False
    assert inner["if"] == "needs.pending.outputs.pair != ''"
    assert inner["with"]["path"] == ".hosted"
    assert inner["with"]["repository"] == (
        "${{ fromJSON(needs.pending.outputs.pair || '{}').private.repository }}"
    )
    assert inner["with"]["ref"] == (
        "${{ fromJSON(needs.pending.outputs.pair || '{}').private.sha }}"
    )
    assert inner["with"]["token"] == "${{ steps.reader.outputs.token }}"
    verify = next(s for s in steps if "hosted_checkout.py verify" in s.get("run", ""))
    assert verify["if"] == "needs.pending.outputs.pair != ''"
    assert verify["env"]["PUBLIC_SHA"] == (
        "${{ fromJSON(needs.pending.outputs.pair || '{}').public.sha }}"
    )
    assert verify["env"]["PRIVATE_SHA"] == (
        "${{ fromJSON(needs.pending.outputs.pair || '{}').private.sha }}"
    )
    images = next(s for s in steps if "build_hosted_image.py" in s.get("run", ""))
    assert steps.index(inner) < steps.index(verify) < steps.index(images)
    assert images["env"]["HOSTED_PAIR"] == "${{ needs.pending.outputs.pair }}"
    assert "HOSTED_READER_TOKEN" not in images["env"]
    cleanup = next(
        s for s in steps if "rm -rf" in s.get("run", "") and "/.hosted" in s["run"]
    )
    assert steps.index(cleanup) > steps.index(images)
    assert "always()" in cleanup["if"]


def test_private_only_change_skips_public_diff_and_builds(tmp_path):
    """Run the decision with no public checkout files and a changed private tip."""
    import subprocess

    decision = next(s for s in _jobs()["pending"]["steps"] if s.get("id") == "check")
    assert (
        decision["env"].get("PRIVATE_CHANGED")
        == "${{ steps.resolve.outputs.private_changed }}"
    )
    output = tmp_path / "output"
    subprocess.run(
        ["bash", "-ec", decision["run"]],
        cwd=tmp_path,
        check=True,
        env={"GITHUB_OUTPUT": str(output), "PRIVATE_CHANGED": "true"},
    )
    assert output.read_text() == "deploy=true\n"


def test_pair_record_names_the_actual_build_attempt(tmp_path):
    """A retry keeps both pins and records its recipe tree with the actual attempt."""
    import subprocess

    steps = _jobs()["build"]["steps"]
    build = next(s for s in steps if "build_hosted_image.py" in s.get("run", ""))
    assemble = build["run"][build["run"].index('recipe=""') :]
    recipe = tmp_path / ".hosted" / "sandbox_image"
    recipe.mkdir(parents=True)
    (recipe / "install.sh").write_text("true\n")
    subprocess.run(["git", "init", "-q", str(recipe.parent)], check=True)
    subprocess.run(
        ["git", "-C", str(recipe.parent), "add", "sandbox_image"], check=True
    )
    subprocess.run(
        [
            "git",
            "-C",
            str(recipe.parent),
            "-c",
            "user.name=Builder",
            "-c",
            "user.email=builder@example.com",
            "commit",
            "-qm",
            "guest",
        ],
        check=True,
    )
    tree = subprocess.check_output(
        ["git", "-C", str(recipe.parent), "rev-parse", "HEAD:sandbox_image"], text=True
    ).strip()
    row = _record()[3][0]
    (tmp_path / "web.json").write_text(json.dumps(row))
    subprocess.run(
        ["bash", "-euc", 'rows="$RUNNER_TEMP"\n' + assemble],
        cwd=tmp_path,
        env={
            "RUNNER_TEMP": str(tmp_path),
            "GITHUB_RUN_ATTEMPT": "3",
            "GITHUB_RUN_ID": "14",
            "HOSTED_PAIR": json.dumps(_checked_pair()),
        },
        check=True,
    )
    assert json.loads((tmp_path / "hosted-image-build.json").read_text()) == {
        "run_attempt": 3,
        "images": [row],
        "pair": {**_checked_pair(), "release_id": "14-3"},
        "sandbox_recipe_tree": tree,
    }


def test_same_private_sha_with_a_new_marker_needs_the_public_diff(
    tmp_path, monkeypatch
):
    """Rechecking the same revision does not count as a private-only change."""
    prior = _checked_pair()
    prior["private"]["sha"] = "d" * 40
    monkeypatch.setenv("APPLIED_PRIVATE", json.dumps(prior["private"]))
    result = _resolve(tmp_path, monkeypatch, marker="success", prior_pair=prior)
    assert result["private_changed"] is False
    assert result["pair"]["private"]["check_run_id"] == 31


@pytest.mark.parametrize(
    "invalid",
    [
        {"release_id": "14-1"},
        {"public": {"repository": "owner/ge", "sha": "e" * 40, "check_run_id": 11}},
        {"private": {"repository": "fork/cloud", "sha": "b" * 40, "check_run_id": 12}},
        {
            "private": {
                "repository": "owner/cloud",
                "sha": "b" * 40,
                "check_run_id": True,
            }
        },
    ],
)
def test_invalid_prior_record_cannot_supply_an_unchecked_revision(
    tmp_path, monkeypatch, invalid
):
    """Bind the pair to the correct producer, attempt, public SHA and repositories."""
    result = _resolve(
        tmp_path, monkeypatch, marker=None, prior_pair={**_checked_pair(), **invalid}
    )
    assert result == {"private_changed": False, "pair": None}


def test_bad_latest_image_cache_still_rebuilds(monkeypatch):
    """Search past a damaged record for private provenance only."""
    module = _load()
    run, artifact, blob, _ = _record()
    newer = {**artifact, "id": 39, "workflow_run": {"id": 15}}
    responses = {
        "artifacts?name=hosted-image-build": json.dumps(
            [{"artifacts": [artifact, newer]}]
        ).encode(),
        "runs/15": json.dumps({**run, "id": 15}).encode(),
        "artifacts/39/zip": b"corrupt",
        "runs/14": json.dumps(run).encode(),
        "artifacts/38/zip": blob,
    }

    def api(repository, path, **kwargs):
        """Offer a valid older archive behind a damaged latest upload."""
        return responses[path]

    monkeypatch.setattr(module, "_api", api)
    assert module.previous_build("owner/ge") == []


@pytest.mark.parametrize("unavailable", ["artifacts", "runs/14", "artifacts/38/zip"])
def test_checked_tip_rebuilds_with_unreadable_history(
    tmp_path, monkeypatch, unavailable
):
    """A successful current marker suffices when prior Build evidence is unavailable."""
    selection = _resolve(
        tmp_path, monkeypatch, marker="success", unavailable=unavailable
    )
    assert selection["private_changed"] is True
    assert selection["pair"]["private"] == {
        "repository": "owner/cloud",
        "sha": "d" * 40,
        "check_run_id": 31,
    }


@pytest.mark.parametrize("marker", [None, "failure"])
@pytest.mark.parametrize("unavailable", ["artifacts", "runs/14", "artifacts/38/zip"])
def test_unchecked_tip_and_unreadable_history_cannot_drop_private_code(
    tmp_path, monkeypatch, marker, unavailable
):
    """An outage cannot establish that this is the first paired build."""
    import subprocess

    with pytest.raises(subprocess.CalledProcessError):
        _resolve(tmp_path, monkeypatch, marker=marker, unavailable=unavailable)
    assert not (tmp_path / "selection.json").exists()


def test_failed_marker_uses_applied_private_instead_of_unreleased_build(
    tmp_path, monkeypatch
):
    """A newer Build can have failed during deployment after uploading its record."""
    applied = {"repository": "owner/cloud", "sha": "a" * 40, "check_run_id": 8}
    monkeypatch.setenv("APPLIED_PRIVATE", json.dumps(applied))
    selected = _resolve(tmp_path, monkeypatch, marker="failure")
    assert selected["pair"]["private"] == applied
    assert selected["private_changed"] is False


def _paired_record(*, zero=False):
    """A Build reusing an older runtime and carrying the composed schema head."""
    rows = []
    for name, digest in (
        ("web", "a"),
        ("control-plane", "b"),
        ("runtime", "c"),
        ("plugin-run", "d"),
        ("harbor-egress-sidecar", "e"),
        ("zero", "f"),
    ):
        if name == "zero" and not zero:
            continue
        row = {
            "image": name,
            "ref": f"registry/{name}@sha256:" + digest * 64,
            "commit": "c" * 40,
        }
        if name != "harbor-egress-sidecar":
            row.update(tag=f"registry/{name}:sha-" + "c" * 40, build_source="b" * 40)
        if name in ("control-plane", "web", "zero"):
            row.update(
                private_commit="b" * 40,
                build_private_commit="a" * 40,
                hosted_profile="production",
            )
        if name == "control-plane":
            row["alembic_head"] = "a1,b1"
        rows.append(row)
    return {"pair": _checked_pair(), "run_attempt": 2, "images": rows}


@pytest.mark.parametrize("image", ["control-plane", "web", "zero"])
def test_combined_images_bind_the_selected_private_commit(image):
    """Reused digests can come from another build, but must name this pair."""
    module = _load()
    record = _paired_record(zero=True)
    payload = module._payload(record, "owner/cloud", 3)
    assert payload["zero"] == "registry/zero@sha256:" + "f" * 64
    row = next(row for row in record["images"] if row["image"] == image)
    row["private_commit"] = "a" * 40
    with pytest.raises(ValueError, match=image):
        module._payload(record, "owner/cloud", 3)
    del row["private_commit"]
    with pytest.raises((ValueError, KeyError)):
        module._payload(record, "owner/cloud", 3)


def _upload(artifact, filename, value):
    """Build the single-file archive and its Actions metadata."""
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as files:
        files.writestr(filename, json.dumps(value))
    blob = archive.getvalue()
    artifact["digest"] = "sha256:" + hashlib.sha256(blob).hexdigest()
    return blob


def _verified_build_responses() -> dict[str, bytes]:
    """Provide the exact paired Build ZIP and the CI markers recorded inside it."""
    run, artifact, _, _ = _record()
    record = {**_paired_record(), "sandbox_recipe_tree": "d" * 40}
    blob = _upload(artifact, "hosted-image-build.json", record)
    responses = {
        "repos/owner/ge/actions/runs/14": {**run, "run_number": 3},
        "repos/owner/ge/actions/runs/14/artifacts?name=hosted-image-build": [
            {"artifacts": [artifact]}
        ],
        "repos/owner/cloud/actions/runs/12/attempts/2/jobs": [
            {
                "jobs": [
                    {
                        "name": "merged",
                        "run_id": 12,
                        "run_attempt": 2,
                        "head_sha": "b" * 40,
                        "status": "completed",
                        "conclusion": "success",
                    }
                ]
            }
        ],
    }
    for source in record["pair"]["public"], record["pair"]["private"]:
        repository, check = source["repository"], source["check_run_id"]
        responses[f"repos/{repository}/actions/runs/{check}"] = {
            "path": ".github/workflows/ci.yml",
            "name": "CI",
            "id": check,
            "run_attempt": 2,
            "event": "push",
            "head_branch": "main",
            "head_repository": {"full_name": repository},
            "head_sha": source["sha"],
            "conclusion": "success" if repository == "owner/ge" else None,
        }
    return {
        **{path: json.dumps(response).encode() for path, response in responses.items()},
        "repos/owner/ge/actions/artifacts/38/zip": blob,
    }


@pytest.mark.parametrize(
    ("changed_path", "changed_field", "value", "error"),
    [
        (None, None, None, None),
        (None, None, "14-3", "Build release producer or attempt does not match"),
        (
            "owner/ge/actions/runs/14/artifacts?name=hosted-image-build",
            None,
            [{"artifacts": []}],
            "missing or expired Build artifact",
        ),
        (
            "owner/ge/actions/artifacts/38/zip",
            None,
            b"changed archive",
            "Build artifact digest mismatch",
        ),
        (
            "owner/ge/actions/runs/11",
            "conclusion",
            "failure",
            "public CI marker does not match",
        ),
        (
            "owner/cloud/actions/runs/12/attempts/2/jobs",
            None,
            [{"jobs": []}],
            "hosted CI marker does not match",
        ),
    ],
)
def test_verified_build_cli_checks_exact_artifact_and_markers(
    tmp_path, monkeypatch, changed_path, changed_field, value, error
):
    """The command returns the original pair and recipe only with exact proof."""
    import subprocess

    module = _load()
    responses = _verified_build_responses()
    if changed_path:
        key = f"repos/{changed_path}"
        if changed_field:
            value = {**json.loads(responses[key]), changed_field: value}
        responses[key] = (
            value if isinstance(value, bytes) else json.dumps(value).encode()
        )

    def api(argv, **kwargs):
        """Provide the archived ZIP and its independent Actions endpoints."""
        path = argv[argv.index("api") + 1]
        token = (
            "private-fixture"
            if path.startswith("repos/owner/cloud/")
            else "public-fixture"
        )
        assert kwargs["env"]["GH_TOKEN"] == token
        return subprocess.CompletedProcess(argv, 0, responses[path])

    target = tmp_path / "verified.json"
    release = value if not changed_path and value else "14-2"
    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/ge")
    monkeypatch.setenv("HOSTED_REPOSITORY", "owner/cloud")
    monkeypatch.setenv("GH_TOKEN", "public-fixture")
    monkeypatch.setenv("HOSTED_READER_TOKEN", "private-fixture")
    monkeypatch.setattr(module.subprocess, "run", api)
    monkeypatch.setattr(
        module.sys, "argv", [str(SCRIPT), str(target), "--verified", release]
    )
    if error:
        with pytest.raises(ValueError, match=error):
            module.main()
        assert not target.exists()
        return
    module.main()
    result = json.loads(target.read_text())
    assert result["pair"] == _checked_pair()
    assert result["run_number"] == 3
    assert result["sandbox_recipe_tree"] == "d" * 40


def test_verified_public_build_checks_public_proof_without_reader_token(
    monkeypatch,
) -> None:
    """verified_public_build checks Build + public CI marker without private access."""
    import subprocess

    module = _load()
    responses = _verified_build_responses()
    called: list[str] = []

    def api(argv, **kwargs):
        """Serve public API responses only and forbid private repository calls."""
        path = argv[argv.index("api") + 1]
        called.append(path)
        assert not path.startswith("repos/owner/cloud/"), path
        assert kwargs["env"]["GH_TOKEN"] == "public-fixture"
        return subprocess.CompletedProcess(argv, 0, responses[path])

    monkeypatch.setenv("GH_TOKEN", "public-fixture")
    monkeypatch.delenv("HOSTED_READER_TOKEN", raising=False)
    monkeypatch.setattr(module.subprocess, "run", api)

    result = module.verified_public_build("owner/ge", "owner/cloud", "14-2")
    assert result["pair"] == _checked_pair()
    assert result["run_number"] == 3
    assert result["sandbox_recipe_tree"] == "d" * 40
    assert called

    pub_check = _checked_pair()["public"]["check_run_id"]
    bad_pub_key = f"repos/owner/ge/actions/runs/{pub_check}"
    responses[bad_pub_key] = json.dumps(
        {**json.loads(responses[bad_pub_key]), "conclusion": "failure"}
    ).encode()
    with pytest.raises(ValueError, match="public CI marker"):
        module.verified_public_build("owner/ge", "owner/cloud", "14-2")


@pytest.mark.parametrize(
    "bad",
    ["attempt", "digest", "commit", "image", "duplicate", "private", "head", "missing"],
)
def test_selected_build_never_substitutes_stale_digests(monkeypatch, bad):
    """Selection errors cannot become a request to rebuild from the public tag."""
    module = _load()
    run, artifact, _, _ = _record()
    run["run_number"] = 3
    record = _paired_record()
    if bad == "attempt":
        record["run_attempt"] = 1
    elif bad == "commit":
        record["images"][0]["commit"] = "e" * 40
    elif bad == "image":
        record["images"][0]["ref"] = record["images"][1]["ref"]
    elif bad == "duplicate":
        record["images"].append(record["images"][0])
    elif bad == "private":
        record["pair"]["private"]["repository"] = "other/cloud"
    elif bad == "head":
        del record["images"][1]["alembic_head"]
    elif bad == "missing":
        record["images"].pop()
    blob = _upload(artifact, "hosted-image-build.json", record)
    if bad == "digest":
        blob += b"corrupt"
    responses = {
        "actions/runs/14": run,
        "actions/runs/14/artifacts?name=hosted-image-build": [
            {"artifacts": [artifact]}
        ],
    }
    monkeypatch.setattr(
        module, "_read", lambda repo, path, **kw: json.dumps(responses[path]).encode()
    )
    monkeypatch.setattr(module, "_api", lambda *args: blob)
    with pytest.raises((ValueError, KeyError)):
        module.select_release("owner/ge", "owner/cloud", "c" * 40, "14")


def test_dispatch_uses_the_built_run_and_deploy_reads_only_migrates_choice(monkeypatch):
    """A later Build or a no-op must not replace the selected digests."""
    module = _load()
    run, artifact, _, _ = _record()
    sha = "c" * 40
    run.update(run_number=3, display_title=f"Build images {sha}")
    record = _paired_record()
    blob = _upload(artifact, "hosted-image-build.json", record)
    responses = {
        (
            f"actions/workflows/build-images.yml/runs?head_sha={sha}"
            "&branch=main&status=success&per_page=100"
        ): [
            {"workflow_runs": [{**run, "id": 15}]},
            {"workflow_runs": [run]},
        ],
        "actions/runs/15/artifacts?name=hosted-image-build": [{"artifacts": []}],
        "actions/runs/15/attempts/2/jobs": [
            {"jobs": [{"name": "build", "conclusion": "skipped"}]}
        ],
        "actions/runs/14/artifacts?name=hosted-image-build": [
            {"artifacts": [artifact]}
        ],
    }
    monkeypatch.setattr(
        module, "_read", lambda repo, path, **kw: json.dumps(responses[path]).encode()
    )
    monkeypatch.setattr(module, "_api", lambda *args: blob)
    choice = module.select_release("owner/ge", "owner/cloud", sha, "")
    assert choice["release_id"] == "14-2"
    relay = {**artifact, "name": "hosted-release", "id": 51, "workflow_run": {"id": 71}}
    blob = _upload(relay, "hosted-release.json", choice)
    responses = {
        "actions/runs/71/artifacts?name=hosted-release": [{"artifacts": [relay]}]
    }
    payload = module.migration_release("owner/ge", 71, sha)
    assert payload["pair"] == _checked_pair()
    assert payload["alembic_head"] == "a1,b1"
    assert payload["web"] == "registry/web@sha256:" + "a" * 64
    assert payload["billing_job"] == "registry/control-plane@sha256:" + "b" * 64
    assert payload["sidecar"] == "registry/harbor-egress-sidecar@sha256:" + "e" * 64
    assert payload["zero"] == ""
    with pytest.raises(ValueError):
        module.migration_release("owner/ge", 71, "d" * 40)
    blob = _upload(relay, "hosted-release.json", {**choice, "release_id": "14-3"})
    with pytest.raises(ValueError):
        module.migration_release("owner/ge", 71, sha)
    responses["actions/runs/71/artifacts?name=hosted-release"] = [{"artifacts": []}]
    with pytest.raises(ValueError):
        module.migration_release("owner/ge", 71, sha)


def test_payload_projects_optional_sandbox_gateway_image() -> None:
    """_payload includes sandbox_gateway when present and omits it for older records."""
    module = _load()
    pair = _checked_pair()
    pub, priv = pair["public"]["sha"], pair["private"]["sha"]
    images = [
        {
            "image": name,
            "ref": f"registry/{name}@sha256:" + "a" * 64,
            "commit": pub,
            **({"private_commit": priv} if priv_bound else {}),
            **({"alembic_head": "h1"} if name == "control-plane" else {}),
        }
        for name, priv_bound in (
            ("runtime", False),
            ("control-plane", True),
            ("plugin-run", False),
            ("web", True),
            ("harbor-egress-sidecar", False),
        )
    ]
    without = module._payload({"pair": pair, "images": images}, "owner/cloud", 7)
    assert "sandbox_gateway" not in without
    assert "sandbox_recipe_tree" not in without
    recipe_record = {"pair": pair, "images": images, "sandbox_recipe_tree": "f" * 40}
    assert module._payload(recipe_record, "owner/cloud", 7)["sandbox_recipe_tree"] == (
        "f" * 40
    )
    with pytest.raises(ValueError, match="invalid sandbox image recipe tree"):
        module._payload(
            {**recipe_record, "sandbox_recipe_tree": "main"}, "owner/cloud", 7
        )
    gw_ref = (
        "us-east1-docker.pkg.dev/p/sandbox-gateway/sandbox-gateway@sha256:" + "f" * 64
    )
    with_gw = module._payload(
        {
            "pair": pair,
            "images": [
                *images,
                {
                    "image": "sandbox-gateway",
                    "ref": gw_ref,
                    "commit": pub,
                    "private_commit": priv,
                },
            ],
        },
        "owner/cloud",
        7,
    )
    assert with_gw["sandbox_gateway"] == gw_ref
