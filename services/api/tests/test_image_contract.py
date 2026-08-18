"""The five-verb contract check (SPEC 5.3f, D16).

Three layers, and the split is deliberate.

**Pure**, over the fold from probe records to verdicts. That is where the rule
that matters lives -- a `collect` which produces an archive but reports success
when it cannot write is *failed*, not ok -- and pinning it here means the
regression is caught in CI, on a machine with no docker and no 5.4 GB image.

**Database**, over what gets recorded. `contract_ok` is derived and never
passed, and the database refuses a certified row with no check behind it.

**Docker**, marked and deselected in CI, over the real images. Marked rather
than skipped at runtime: a docker test silently skipped in CI is how a broken
exit criterion survives a week of green builds.
"""

from __future__ import annotations

import shutil
import subprocess
from contextlib import asynccontextmanager
from datetime import UTC, datetime

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import DBAPIError, IntegrityError

from ge_api.db.tables import EnvironmentImage, EnvironmentImageContractCheck
from ge_api.services.image_contract import (
    CONTRACT_VERSION,
    ContractCheckError,
    ContractManifest,
    ContractReport,
    _build_probe_script,
    _fold,
    _manifest_from_json,
    _manifest_from_prefix,
    _parse_records,
    certify_image,
    record_contract_check,
)
from ge_core.models.catalog import ContractVerbStatus, ImageOrigin

APEX_IMAGE = "apex-agents-env:0.2.0"
MINIMAL_IMAGE = "ge-minimal:0.1.0"
NEGATIVE_CONTROL_IMAGE = "python:3.12-slim"


def _image_present(reference: str) -> bool:
    if shutil.which("docker") is None:
        return False
    return (
        subprocess.run(
            ["docker", "image", "inspect", reference],
            capture_output=True,
            check=False,
        ).returncode
        == 0
    )


def _record(name: str, status: str, detail: str = "") -> str:
    return f"GE-CHECK\t{name}\t{status}\t{detail}"


def _passing_records() -> list[str]:
    return [
        _record("entrypoint", "ok", "exec'd /bin/true and exited 0"),
        _record("stage_barrier", "ok", "exits 1 while the upload is incomplete"),
        _record("stage_release", "ok", "exits 0 once the world is staged"),
        _record("mcp_dispatch", "ok", "rejects an unknown server name (exit 2)"),
        _record("mcp_server:echo", "ok", "completed an initialize handshake"),
        _record("collect_artifact", "ok", "one archive, 10 members, 329 bytes"),
        _record("collect_reporting", "ok", "exits 1 when it cannot write"),
        _record("import", "ok", "present; refuses to run without its input"),
    ]


def _report_from(records: list[str], reference: str = MINIMAL_IMAGE) -> ContractReport:
    return ContractReport(
        reference=reference, verbs=_fold(_parse_records("\n".join(records)))
    )


@asynccontextmanager
async def rejects(session, *, match: str | None = None):
    """Assert the enclosed writes are refused by the database.

    A savepoint rather than a bare try/except: in Postgres a failed statement
    aborts the transaction, and without rolling back every subsequent query in
    the test fails with "current transaction is aborted".
    """
    savepoint = await session.begin_nested()
    try:
        yield
        await session.flush()
    except (IntegrityError, DBAPIError) as exc:
        if match is not None:
            assert match in str(exc).lower(), f"expected {match!r} in: {exc}"
        await savepoint.rollback()
        return
    await savepoint.rollback()
    raise AssertionError("expected the database to reject this write")


# --------------------------------------------------------------------------
# the fold: probe records -> one verdict per verb
# --------------------------------------------------------------------------


def test_a_fully_implemented_image_certifies() -> None:
    report = _report_from(_passing_records())

    assert [v.verb for v in report.verbs] == [
        "entrypoint",
        "stage",
        "mcp",
        "collect",
        "import",
    ]
    assert all(v.is_ok for v in report.verbs)
    assert report.contract_ok is True


def test_a_collect_that_succeeds_without_producing_an_artifact_fails_the_image() -> (
    None
):
    """The apex defect, pinned where CI can see it.

    `apex-collect` given an unwritable path prints "collected  to <path>" and
    exits 0 having created no file: `set -uo pipefail` with no `-e`, tar's
    stderr sent to /dev/null, tar's status discarded, and an `echo` as the last
    statement. Downstream, a verifier reads exit 0 as a successful snapshot and
    grades an empty artifact -- "tasks that grade empty", which is the failure
    SPEC 5.3f consequence 1 says must fail at review, mechanically.

    The artifact probe passes on that image. If only the artifact probe
    survives a future refactor, this test is what notices.
    """
    records = [
        r for r in _passing_records() if not r.startswith("GE-CHECK\tcollect_reporting")
    ]
    records.append(
        _record(
            "collect_reporting",
            "failed",
            "SILENT FAILURE: exited 0 having written nothing to an unwritable "
            "declared path",
        )
    )
    report = _report_from(records, reference=APEX_IMAGE)

    collect = report.verb("collect")
    assert collect is not None
    assert collect.status is ContractVerbStatus.FAILED
    assert report.contract_ok is False
    # The reason has to lead the line: a reviewer reading "collect: failed"
    # needs the silent-failure sentence, not the part that passed.
    assert collect.detail.startswith("collect_reporting: SILENT FAILURE")
    assert "one archive, 10 members" in collect.detail


def test_a_stage_that_never_blocks_fails_the_image() -> None:
    """The other failure SPEC 5.3f names: a healthcheck that is not a barrier."""
    records = [
        r for r in _passing_records() if not r.startswith("GE-CHECK\tstage_barrier")
    ]
    records.append(
        _record("stage_barrier", "failed", "exited 0 with an empty staging dir")
    )
    report = _report_from(records)

    assert report.verb("stage").status is ContractVerbStatus.FAILED
    assert report.contract_ok is False


def test_skipping_mcp_does_not_certify() -> None:
    """`--skip-mcp` is a fast loop, not a shortcut to a certified row."""
    records = [
        r
        for r in _passing_records()
        if not r.startswith(("GE-CHECK\tmcp_dispatch", "GE-CHECK\tmcp_server"))
    ]
    records.append(_record("mcp", "skipped", "--skip-mcp was passed"))
    report = _report_from(records)

    assert report.verb("mcp").status is ContractVerbStatus.SKIPPED
    assert report.contract_ok is False


def test_import_is_optional_and_its_absence_certifies() -> None:
    records = [r for r in _passing_records() if not r.startswith("GE-CHECK\timport\t")]
    records.append(_record("import", "absent", "not implemented; optional"))
    report = _report_from(records)

    assert report.verb("import").status is ContractVerbStatus.ABSENT
    assert report.contract_ok is True


def test_an_import_that_lies_is_reported_without_failing_the_image() -> None:
    """Optional means it cannot fail certification, not that it goes unsaid."""
    records = [r for r in _passing_records() if not r.startswith("GE-CHECK\timport\t")]
    records.append(_record("import", "failed", "exited 0 with no source URL"))
    report = _report_from(records)

    assert report.verb("import").status is ContractVerbStatus.FAILED
    assert report.contract_ok is True


def test_a_verb_the_probe_never_reported_counts_as_missing() -> None:
    """Silence is not a pass.

    A probe that dies halfway through would otherwise certify every verb it
    never reached, which is the same class of bug as trusting an exit code.
    """
    report = _report_from(_passing_records()[:2])

    assert report.verb("collect").status is ContractVerbStatus.MISSING
    assert report.contract_ok is False


def test_a_run_that_errored_never_certifies() -> None:
    report = _report_from(_passing_records())
    assert report.contract_ok is True
    report.error = "docker is not on PATH"
    assert report.contract_ok is False


def test_the_report_prints_one_line_per_verb() -> None:
    rendered = _report_from(_passing_records()).render()

    for verb in ("entrypoint", "stage", "mcp", "collect", "import"):
        assert f"{verb}:" in rendered
    assert "contract_ok        true" in rendered


# --------------------------------------------------------------------------
# manifests: where the verbs live
# --------------------------------------------------------------------------


def test_a_manifest_declares_verb_paths_and_advertised_servers() -> None:
    manifest = _manifest_from_json(
        """
        {
          "contract_version": "1",
          "verbs": {
            "entrypoint": "/usr/local/bin/ge-entrypoint",
            "stage": "/usr/local/bin/ge-stage",
            "mcp": "/usr/local/bin/ge-mcp",
            "collect": "/usr/local/bin/ge-collect",
            "import": "/usr/local/bin/ge-import"
          },
          "mcp_servers": ["echo"],
          "state_roots": ["/filesystem"],
          "collect_path_env": "GE_COLLECT_PATH",
          "stage_dir_env": "GE_STAGE_DIR",
          "stage_expect_env": "GE_STAGE_EXPECT"
        }
        """
    )

    assert manifest.source == "manifest"
    assert manifest.verbs["collect"] == "/usr/local/bin/ge-collect"
    assert manifest.mcp_servers == ("echo",)
    assert manifest.world_subdirs == ("filesystem",)


def test_a_manifest_that_omits_a_mandatory_verb_is_refused() -> None:
    """Worse than no manifest: discovery would have found all five.

    Trusting a partial declaration reports verbs missing from an image that
    has them, which is a false negative in the direction that stops good
    images being certified.
    """
    with pytest.raises(ContractCheckError, match="omits mandatory verb"):
        _manifest_from_json('{"verbs": {"entrypoint": "/bin/x", "stage": "/bin/y"}}')


def test_a_manifest_naming_an_unknown_verb_is_refused() -> None:
    with pytest.raises(ContractCheckError, match="unknown verbs"):
        _manifest_from_json(
            '{"verbs": {"entrypoint": "/a", "stage": "/b", "mcp": "/c", '
            '"collect": "/d", "teleport": "/e"}}'
        )


def test_prefix_discovery_follows_the_env_var_convention() -> None:
    """What certifies an image nobody can rebuild.

    apex ships `apex-*` verbs and reads `APEX_STAGE_DIR` / `APEX_COLLECT_PATH`.
    Deriving the env names from the prefix is not a guess about apex; it is the
    convention apex already follows, and an image that breaks it can pass the
    names explicitly.
    """
    manifest = _manifest_from_prefix("apex", "/usr/local/bin")

    assert manifest.verbs["collect"] == "/usr/local/bin/apex-collect"
    assert manifest.stage_dir_env == "APEX_STAGE_DIR"
    assert manifest.collect_path_env == "APEX_COLLECT_PATH"
    # No convention exists for an explicit staging expectation, so the barrier
    # is asserted the way apex implements it rather than by inventing one.
    assert manifest.stage_expect_env == ""


def test_world_subdirs_come_from_the_state_roots() -> None:
    manifest = ContractManifest(
        verbs={},
        source="explicit",
        state_roots=("/filesystem", "/.apps_data", "/filesystem"),
    )
    assert manifest.world_subdirs == ("filesystem", ".apps_data")


def test_a_state_root_with_whitespace_is_refused_not_escaped() -> None:
    """The probe word-splits these lists, so a space would silently become two."""
    manifest = ContractManifest(
        verbs={"stage": "/bin/s"}, source="explicit", state_roots=("/two words",)
    )
    with pytest.raises(ContractCheckError, match="whitespace"):
        _build_probe_script(manifest, mcp_servers=(), skip_mcp=False, mcp_timeout=5)


def test_the_probe_script_quotes_every_value_it_interpolates() -> None:
    manifest = ContractManifest(
        verbs={
            verb: f"/usr/local/bin/ge-{verb}"
            for verb in ("entrypoint", "stage", "mcp", "collect", "import")
        },
        source="manifest",
        state_roots=("/filesystem",),
        stage_dir_env="GE_STAGE_DIR",
        collect_path_env="GE_COLLECT_PATH",
    )
    script = _build_probe_script(
        manifest, mcp_servers=("echo",), skip_mcp=False, mcp_timeout=5
    )

    assert "V_COLLECT=/usr/local/bin/ge-collect" in script
    assert "MCP_NAMES=echo" in script
    # The handshake is a real initialize request, not a liveness poke.
    assert '"method":"initialize"' in script


def test_the_probe_script_cannot_be_injected_through_a_verb_path() -> None:
    """Verb paths come from a file inside an image someone else may have built.

    `/etc/ge-contract.json` is contributor-supplied content by the time the
    catalog has more than one base image, and the probe is a generated shell
    script. Interpolating a path unquoted would make certifying an image a
    remote code execution against the machine running the check.
    """
    manifest = ContractManifest(
        verbs={"collect": "/bin/x; touch /tmp/pwned"},
        source="manifest",
        state_roots=(),
        stage_dir_env="GE_STAGE_DIR",
        collect_path_env="GE_COLLECT_PATH",
    )
    script = _build_probe_script(
        manifest, mcp_servers=(), skip_mcp=False, mcp_timeout=5
    )

    assert "V_COLLECT='/bin/x; touch /tmp/pwned'" in script
    assert "\ntouch /tmp/pwned" not in script


async def test_certification_without_docker_reports_rather_than_raising(
    monkeypatch,
) -> None:
    """A check that cannot run has not passed, and says which it is.

    The opposite contract to `resolve_image`, which records a missing docker as
    a finding on the result. Stated here rather than discovered in review: two
    modules in the same area with opposite failure behaviour is worth a test.
    """
    monkeypatch.setattr(
        "ge_api.services.image_contract.shutil.which", lambda _name: None
    )
    report = await certify_image("ge-minimal:0.1.0", resolve=False)

    assert report.error is not None
    assert "docker" in report.error
    assert report.contract_ok is False


# --------------------------------------------------------------------------
# recording
# --------------------------------------------------------------------------


async def test_recording_derives_contract_ok_and_writes_one_row_per_verb(
    session,
) -> None:
    report = _report_from(_passing_records())
    report.resolved = None

    image_id = await record_contract_check(session, report, origin=ImageOrigin.PLATFORM)

    image = await session.get(EnvironmentImage, image_id)
    assert image.contract_ok is True
    assert image.contract_version == CONTRACT_VERSION
    assert image.contract_checked_at is not None

    rows = (
        await session.scalars(
            sa.select(EnvironmentImageContractCheck).where(
                EnvironmentImageContractCheck.image_id == image_id
            )
        )
    ).all()
    assert {row.verb for row in rows} == {
        "entrypoint",
        "stage",
        "mcp",
        "collect",
        "import",
    }


async def test_a_failing_image_is_recorded_and_is_not_certified(session) -> None:
    """The acceptance criterion: `contract_ok = false` is recordable, and is
    not certification.

    Both halves matter. Refusing to record a failure would lose the finding
    entirely; recording it as certified would be the bug. `contract_ok` is
    derived inside `record_contract_check` and there is no argument through
    which a caller could claim otherwise.
    """
    records = [
        r for r in _passing_records() if not r.startswith("GE-CHECK\tcollect_reporting")
    ]
    records.append(_record("collect_reporting", "failed", "SILENT FAILURE"))
    report = _report_from(records, reference=APEX_IMAGE)

    image_id = await record_contract_check(session, report, origin=ImageOrigin.PLATFORM)

    image = await session.get(EnvironmentImage, image_id)
    assert image.contract_ok is False
    assert image.contract_checked_at is not None

    collect = await session.get(EnvironmentImageContractCheck, (image_id, "collect"))
    assert collect.status is ContractVerbStatus.FAILED
    assert "SILENT FAILURE" in collect.detail


async def test_the_database_refuses_a_certified_row_with_no_check_behind_it(
    session,
) -> None:
    """In the schema, not the service.

    The value of this rule is that it survives a backfill, a psql session, and
    a future writer that has not read `image_contract.py`.
    """
    async with rejects(session, match="certified_has_a_check_behind_it"):
        session.add(
            EnvironmentImage(
                reference="ge-liar:0.1.0",
                repository="ge-liar",
                tag="0.1.0",
                image_origin=ImageOrigin.PLATFORM,
                contract_ok=True,
            )
        )


async def test_an_unchecked_image_is_neither_certified_nor_failed(session) -> None:
    """NULL means never checked, and must not read as a failure.

    Every row written before certification existed is NULL here, and marking
    the apex corpus "failed" on that basis would be a claim nobody measured.
    """
    image = EnvironmentImage(
        reference="ge-unchecked:0.1.0",
        repository="ge-unchecked",
        tag="0.1.0",
        image_origin=ImageOrigin.PLATFORM,
    )
    session.add(image)
    await session.flush()

    assert image.contract_ok is None
    assert image.contract_checked_at is None
    assert image.contract_version is None


async def test_rechecking_replaces_the_previous_run(session) -> None:
    """The primary key is `(image_id, verb)`: latest run only, by construction."""
    failing = _report_from(
        [
            r
            for r in _passing_records()
            if not r.startswith("GE-CHECK\tcollect_reporting")
        ]
        + [_record("collect_reporting", "failed", "SILENT FAILURE")],
        reference="ge-fixed:0.1.0",
    )
    image_id = await record_contract_check(
        session, failing, origin=ImageOrigin.PLATFORM
    )

    passing = _report_from(_passing_records(), reference="ge-fixed:0.1.0")
    passing.checked_at = datetime.now(UTC)
    assert (
        await record_contract_check(session, passing, origin=ImageOrigin.PLATFORM)
        == image_id
    )

    rows = (
        await session.scalars(
            sa.select(EnvironmentImageContractCheck).where(
                EnvironmentImageContractCheck.image_id == image_id
            )
        )
    ).all()
    assert len(rows) == 5  # one row per verb, replaced not appended
    image = await session.get(EnvironmentImage, image_id)
    assert image.contract_ok is True


async def test_a_check_that_never_ran_is_not_recorded(session) -> None:
    report = ContractReport(reference="ge-nope:0.1.0", verbs=[])
    report.error = "docker is not on PATH"

    with pytest.raises(ContractCheckError, match="did not run"):
        await record_contract_check(session, report, origin=ImageOrigin.PLATFORM)


async def test_recording_reuses_the_row_the_ingest_already_wrote(session) -> None:
    """Certification annotates an image, it does not fork it.

    A second row for the same (reference, digest) would be a unique-constraint
    violation at best and a split history at worst -- the trials that ran
    against the ingested row would point at the uncertified copy.
    """
    existing = EnvironmentImage(
        reference="ge-known:0.1.0",
        repository="ge-known",
        tag="0.1.0",
        image_origin=ImageOrigin.PLATFORM,
        resolved_digest=None,
    )
    session.add(existing)
    await session.flush()

    report = _report_from(_passing_records(), reference="ge-known:0.1.0")
    report.resolved = None

    assert (
        await record_contract_check(session, report, origin=ImageOrigin.PLATFORM)
        == existing.image_id
    )


# --------------------------------------------------------------------------
# the real images
# --------------------------------------------------------------------------

requires_minimal = pytest.mark.skipif(
    not _image_present(MINIMAL_IMAGE),
    reason=f"{MINIMAL_IMAGE} is not built; see images/minimal/Dockerfile",
)
requires_apex = pytest.mark.skipif(
    not _image_present(APEX_IMAGE), reason=f"{APEX_IMAGE} is not on this machine"
)
requires_negative_control = pytest.mark.skipif(
    not _image_present(NEGATIVE_CONTROL_IMAGE),
    reason=f"{NEGATIVE_CONTROL_IMAGE} is not on this machine",
)


@pytest.mark.docker
@requires_minimal
async def test_ge_minimal_certifies_end_to_end() -> None:
    """The contract degrades cleanly to almost-nothing (SPEC 5.3f item 3).

    A contract with one implementation is a description of that
    implementation. This is the other end of the range -- 47 MB against apex's
    5.4 GB -- passing the same check, which is what makes apex's `collect`
    failure a defect rather than an impossible bar.
    """
    report = await certify_image(MINIMAL_IMAGE)

    assert report.error is None, report.error
    assert report.manifest_source == "manifest"
    assert report.advertised_mcp_servers == ("echo",)
    assert report.contract_ok is True, report.render()
    # The MCP probe is a real handshake, so this asserts a server answered.
    assert "initialize handshake" in report.verb("mcp").detail


@pytest.mark.docker
@requires_apex
async def test_apex_collect_reports_success_while_producing_nothing() -> None:
    """The bug this ticket exists to catch, against the real image.

    Everything else about apex passes: five verbs present, `stage` blocks and
    then releases, `mcp` rejects an unknown name. `collect` writes a good
    archive to a writable path. Pointed at a path it cannot write it exits 0
    and creates no file, and a verifier downstream cannot tell the difference.
    """
    report = await certify_image(APEX_IMAGE, state_roots=("/filesystem", "/.apps_data"))

    assert report.error is None, report.error
    assert report.manifest_source.startswith("discovered")
    assert report.verb("entrypoint").is_ok
    assert report.verb("stage").is_ok
    assert report.verb("mcp").is_ok

    collect = report.verb("collect")
    assert collect.status is ContractVerbStatus.FAILED
    assert "SILENT FAILURE" in collect.detail
    # The half that works still has to be reported, or the finding reads as
    # "collect is broken" and someone rewrites a verb that mostly works.
    assert "one archive" in collect.detail
    assert report.contract_ok is False


@pytest.mark.docker
@requires_negative_control
async def test_an_ordinary_base_image_reports_every_verb_missing() -> None:
    """The negative control. No manifest, no verb family, nothing to certify."""
    report = await certify_image(NEGATIVE_CONTROL_IMAGE)

    assert report.manifest_source == "none"
    assert len(report.verbs) == 5
    assert all(v.status is ContractVerbStatus.MISSING for v in report.verbs)
    assert report.contract_ok is False
