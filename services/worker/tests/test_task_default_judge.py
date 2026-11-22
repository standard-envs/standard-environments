"""A saved judge key on a task-default judge gets a job-scoped gateway key (#2527)."""

from __future__ import annotations

from types import SimpleNamespace

from harbor_fixtures import job_result, rung_trial
from test_job_submission import (
    CONTRIBUTOR,
    FakeRunner,
    RecordingGatewayRoutes,
    _own_key_price,
    _saved_key,
    _smoke_proven_gateway_registry,
    make_service,
)

from ge_api.db.tables import PluginRunGatewayRoute
from ge_api.services.bundles import ingest_bundle
from ge_api.services.credentials import register_credential
from ge_api.services.jobs import submit_task_job
from ge_api.testing import write_bundle
from ge_core.models.credential import CredentialKind, CredentialProvider
from ge_core.ports.runner import RunStatus
from ge_core.run_plugins import JUDGE_ROLE
from ge_worker.testing import drive


def _rubric_toml(judge: str | None) -> str:
    """A rubric TOML in the shape `tests/rubric/judge.toml` ships, naming *judge*."""
    line = f'judge = "{judge}"\n' if judge else ""
    return (
        f"[judge]\n{line}files = []\ntimeout = 5\n\n[[criterion]]\n"
        'id = "c1"\nname = "c1"\ndescription = "It is correct."\ntype = "binary"\n'
    )


async def _task_with_rubric(
    session,
    bundle_storage,
    tmp_path,
    judge: str | None,
    script: str | None = None,
    vendored_bytes: int = 0,
    rubric_at: str = "tests/rubric/judge.toml",
    script_at: str = "tests/grade.py",
):
    """One ingested task: a rubric at *rubric_at* naming *judge* (or none), a file
    *script_at* of *script*, and *vendored_bytes* of `tests/vendor.js`."""
    root = write_bundle(tmp_path / f"rubric-{judge or 'none'}".replace("/", "-"))
    (root / rubric_at).parent.mkdir(parents=True, exist_ok=True)
    (root / rubric_at).write_text(_rubric_toml(judge))
    with (root / "task.toml").open("a") as task_toml:
        # The standard template declares every provider key without reading it.
        task_toml.write("\n[verifier.env]\n")
        for name in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY"):
            task_toml.write(f'{name} = "${{{name}:-}}"\n')
    if script is not None:
        (root / script_at).parent.mkdir(parents=True, exist_ok=True)
        (root / script_at).write_text(script)
    placed = (rubric_at, *([script_at] if script is not None else []))
    for step in sorted({p.split("/")[1] for p in placed if p.startswith("steps/")}):
        (root / "steps" / step / "tests").mkdir(parents=True, exist_ok=True)
        (root / "steps" / step / "instruction.md").write_text("Validate.\n")
        with (root / "task.toml").open("a") as task_toml:
            task_toml.write(f'\n[[steps]]\nname = "{step}"\n')
    if vendored_bytes:
        (root / "tests" / "vendor.js").write_bytes(b"x" * vendored_bytes)
    return (
        await ingest_bundle(session, bundle_storage, CONTRIBUTOR, root, layered=True)
    ).task


async def _launch_task_default_judge(
    session,
    bundle_storage,
    tmp_path,
    monkeypatch,
    judge: str | None,
    script: str | None = None,
    provider: CredentialProvider = CredentialProvider.ANTHROPIC,
    vendored_bytes: int = 0,
    rubric_at: str = "tests/rubric/judge.toml",
    script_at: str = "tests/grade.py",
    sign_in: bool = False,
):
    """Submit a task with a saved *provider* key (a sign-in when *sign_in*) as judge
    and no selector; drive it."""
    from ge_core.ports.model_gateway import ModelTarget

    _own_key_price(monkeypatch)
    task = await _task_with_rubric(
        session,
        bundle_storage,
        tmp_path,
        judge,
        script,
        vendored_bytes,
        rubric_at,
        script_at,
    )
    runner = FakeRunner(
        job_result([rung_trial("goose", 0.0, task_name=task.qualified_name)])
    )
    runner.status_value = RunStatus.RUNNING
    lifecycle = RecordingGatewayRoutes()
    service = make_service(
        session,
        runner,
        data_dir=tmp_path / "task-default-judge",
        storage=bundle_storage,
        gateway_route_lifecycle=lifecycle,
    )
    if sign_in:
        key = await register_credential(
            session,
            service._services.secrets,
            user_id="dev-contributor",
            provider=provider,
            kind=CredentialKind.OAUTH_SUBSCRIPTION,
            label="Sign-in",
            secret="sk-ant-oat01-" + "a" * 40,
            salt="task-default-sign-in-test",
        )
    else:
        key = await _saved_key(session, service, provider)
    job = await submit_task_job(
        session,
        task,
        meter=service._services.meter,
        model_catalogs=[],
        agents=[],
        targets=[ModelTarget("goose", "openai/gpt-4.1")],
        submitted_by="dev-contributor",
        platform_gateway=lifecycle,
        harness_registry=_smoke_proven_gateway_registry(),
        judge_credential_id=key.credential_id,
        cheaperinference_byok_enabled=True,
        may_spend_owner_keys=True,
    )
    await session.commit()
    await drive(service)
    return job, runner, key


async def test_a_task_default_judge_gets_a_job_scoped_gateway_key_never_the_saved_key(
    session, users, bundle_storage, tmp_path, monkeypatch
) -> None:
    """With no selector, the model the rubric names routes on the saved key's own-key
    gateway route: the verifier holds a per-job key, not the saved one (#2527)."""
    job, runner, key = await _launch_task_default_judge(
        session, bundle_storage, tmp_path, monkeypatch, "anthropic/claude-opus-5-5"
    )

    route = await session.get(PluginRunGatewayRoute, (job.job_id, JUDGE_ROLE))
    assert route is not None and route.credential_id == key.credential_id
    assert route.cli_model == "byok/anthropic/claude-opus-5-5"
    spec = runner.submissions[0]
    assert spec.judge_credential is None
    assert spec.judge_gateway_runtime is not None
    assert spec.judge_gateway_runtime.key == "sk-runtime-only"
    assert spec.extra_env["REWARDKIT_JUDGE"] == "openai/byok/anthropic/claude-opus-5-5"


async def test_a_task_default_judge_naming_no_model_runs_as_before_without_the_key(
    session, users, bundle_storage, tmp_path, monkeypatch
) -> None:
    """Reward Kit refuses to guess a judge, so a rubric naming none is unjudged on main
    with or without the key; the key just never reaches the verifier."""
    job, runner, _ = await _launch_task_default_judge(
        session, bundle_storage, tmp_path, monkeypatch, None
    )

    assert await session.get(PluginRunGatewayRoute, (job.job_id, JUDGE_ROLE)) is None
    spec = runner.submissions[0]
    assert spec.judge_credential is None
    assert spec.judge_gateway_runtime is None
    assert "REWARDKIT_JUDGE" not in spec.extra_env


async def test_a_task_default_judge_the_saved_key_cannot_serve_refuses_the_launch(
    session, users, bundle_storage, tmp_path, monkeypatch
) -> None:
    """An OpenAI judge on an Anthropic key has no route: the launch names why, and no
    raw key goes to the verifier."""
    job, runner, _ = await _launch_task_default_judge(
        session, bundle_storage, tmp_path, monkeypatch, "openai/gpt-5-mini"
    )

    await session.refresh(job)
    assert runner.submissions == []
    assert job.status is RunStatus.FAILED
    assert job.failure_reason == "credential_unusable"
    assert "openai/gpt-5-mini" in (job.last_error or "")


async def test_a_grader_script_reading_the_saved_key_refuses_the_launch_without_advice(
    session, users, bundle_storage, tmp_path, monkeypatch
) -> None:
    """A script that reads the key itself cannot get it on any route, so the launch
    names the script and key, and does not suggest a judge that would not help."""
    job, runner, _ = await _launch_task_default_judge(
        session,
        bundle_storage,
        tmp_path,
        monkeypatch,
        "openai/gpt-5-mini",
        script='import os\nkey = os.environ["OPENAI_API_KEY"]\n',
        provider=CredentialProvider.OPENAI,
    )

    await session.refresh(job)
    assert runner.submissions == []
    assert job.status is RunStatus.FAILED
    assert job.failure_reason == "credential_unusable"
    assert "tests/grade.py reads OPENAI_API_KEY itself" in (job.last_error or "")
    assert "a saved key never reaches task code" in (job.last_error or "")
    assert "REWARDKIT_JUDGE" not in (job.last_error or "")


async def test_a_gateway_only_saved_key_is_refused_not_nacked_as_a_missing_bundle(
    session, users, bundle_storage, tmp_path, monkeypatch
) -> None:
    """A key that lands in no env name has no variable to scan for, and a judge on
    another provider still gets the clear refusal rather than a retry loop."""
    job, runner, _ = await _launch_task_default_judge(
        session,
        bundle_storage,
        tmp_path,
        monkeypatch,
        "anthropic/claude-opus-5-5",
        provider=CredentialProvider.DEEPSEEK,
    )

    await session.refresh(job)
    assert runner.submissions == []
    assert job.status is RunStatus.FAILED
    assert job.failure_reason == "credential_unusable"
    assert "grader script" not in (job.last_error or "")


async def test_an_ordinary_grader_script_does_not_refuse_a_gateway_only_key(
    session, users, bundle_storage, tmp_path, monkeypatch
) -> None:
    """With no key variable to look for, a script naming no key is not a key read."""
    job, runner, _ = await _launch_task_default_judge(
        session,
        bundle_storage,
        tmp_path,
        monkeypatch,
        None,
        script="print('graded by rubric')\n",
        provider=CredentialProvider.DEEPSEEK,
    )

    await session.refresh(job)
    assert job.failure_reason != "credential_unusable"
    assert len(runner.submissions) == 1


async def test_a_bundle_file_too_large_to_check_refuses_the_launch_for_good(
    session, users, bundle_storage, tmp_path, monkeypatch
) -> None:
    """A grader file over the read cap cannot be checked for key reads, so the launch
    fails with its name instead of being requeued as an unavailable bundle."""
    job, runner, _ = await _launch_task_default_judge(
        session,
        bundle_storage,
        tmp_path,
        monkeypatch,
        "anthropic/claude-opus-5-5",
        vendored_bytes=2 * 1024 * 1024 + 1,
    )

    await session.refresh(job)
    assert runner.submissions == []
    assert job.failure_reason == "credential_unusable"
    assert "tests/vendor.js" in (job.last_error or "")


async def test_a_step_grader_script_reading_the_saved_key_refuses_the_launch(
    session, users, bundle_storage, tmp_path, monkeypatch
) -> None:
    """A script under `steps/<step>/tests/` is read like the task's own."""
    job, runner, _ = await _launch_task_default_judge(
        session,
        bundle_storage,
        tmp_path,
        monkeypatch,
        "openai/gpt-5-mini",
        script='import os\nkey = os.environ["OPENAI_API_KEY"]\n',
        provider=CredentialProvider.OPENAI,
        script_at="steps/validator/tests/grade.py",
    )

    await session.refresh(job)
    assert runner.submissions == []
    assert job.failure_reason == "credential_unusable"
    assert "steps/validator/tests/grade.py reads OPENAI_API_KEY" in (
        job.last_error or ""
    )


async def test_grader_files_past_the_expanded_view_budget_refuse_the_launch(
    session, users, bundle_storage, tmp_path, monkeypatch
) -> None:
    """Graders are read under the bundle's aggregate budget: two files that each fit
    it but not together refuse the launch, so many files cannot fill memory."""
    monkeypatch.setattr("ge_core.task_tree.MAX_EXPANDED_VIEW_BYTES", 3000)
    job, runner, _ = await _launch_task_default_judge(
        session,
        bundle_storage,
        tmp_path,
        monkeypatch,
        "anthropic/claude-opus-5-5",
        script="#" * 2000,
        vendored_bytes=2000,
    )

    await session.refresh(job)
    assert runner.submissions == []
    assert job.failure_reason == "credential_unusable"
    assert "expanded view exceeds" in (job.last_error or "")


async def test_rubrics_and_graders_past_the_view_budget_together_refuse_the_launch(
    session, users, bundle_storage, tmp_path, monkeypatch
) -> None:
    """A task's rubrics and graders share one read budget: each read fits it, their
    sum does not, and the launch is refused as one view over it would be."""
    judge = "anthropic/claude-opus-5-5"
    monkeypatch.setattr(
        "ge_core.task_tree.MAX_EXPANDED_VIEW_BYTES", len(_rubric_toml(judge)) + 60
    )
    job, runner, _ = await _launch_task_default_judge(
        session, bundle_storage, tmp_path, monkeypatch, judge, script="#" * 100
    )

    await session.refresh(job)
    assert runner.submissions == []
    assert job.failure_reason == "credential_unusable"
    assert "expanded view exceeds" in (job.last_error or "")


async def test_a_rubric_only_under_a_step_still_routes_the_task_default_judge(
    session, users, bundle_storage, tmp_path, monkeypatch
) -> None:
    """Step rubrics are read from `steps/<step>/tests/`, where Reward Kit keeps them."""
    job, runner, _ = await _launch_task_default_judge(
        session,
        bundle_storage,
        tmp_path,
        monkeypatch,
        "anthropic/claude-opus-5-5",
        rubric_at="steps/validator/tests/rubric/judge.toml",
    )

    route = await session.get(PluginRunGatewayRoute, (job.job_id, JUDGE_ROLE))
    assert route is not None and route.cli_model == "byok/anthropic/claude-opus-5-5"
    assert (
        runner.submissions[0].extra_env["REWARDKIT_JUDGE"]
        == "openai/byok/anthropic/claude-opus-5-5"
    )


async def test_a_verifier_env_only_declaring_the_key_still_routes_the_rubric_judge(
    session, users, bundle_storage, tmp_path, monkeypatch
) -> None:
    """The standard template declares every provider key in `[verifier.env]` without
    reading it in a script, so the rubric's judge still routes (#2527)."""
    job, runner, _ = await _launch_task_default_judge(
        session,
        bundle_storage,
        tmp_path,
        monkeypatch,
        "anthropic/claude-opus-5-5",
        script="print('graded by the rubric')\n",
    )

    assert (
        await session.get(PluginRunGatewayRoute, (job.job_id, JUDGE_ROLE)) is not None
    )
    assert runner.submissions[0].judge_credential is None


async def test_a_no_judge_task_whose_script_reads_the_saved_key_refuses_the_launch(
    session, users, bundle_storage, tmp_path, monkeypatch
) -> None:
    """No rubric names a judge, so the key is dropped and the script that reads it
    would fail at grading: the launch is refused up front, naming the script."""
    job, runner, _ = await _launch_task_default_judge(
        session,
        bundle_storage,
        tmp_path,
        monkeypatch,
        None,
        script='import os\nkey = os.environ["ANTHROPIC_API_KEY"]\n',
    )

    await session.refresh(job)
    assert runner.submissions == []
    assert job.failure_reason == "credential_unusable"
    assert "tests/grade.py reads ANTHROPIC_API_KEY itself" in (job.last_error or "")


async def test_a_no_judge_task_with_a_script_over_the_read_cap_still_launches(
    session, users, bundle_storage, tmp_path, monkeypatch
) -> None:
    """No judge drops the key, so a script too large to scan reads none and the launch
    goes ahead as it did before the refusal."""
    job, runner, _ = await _launch_task_default_judge(
        session,
        bundle_storage,
        tmp_path,
        monkeypatch,
        None,
        vendored_bytes=2 * 1024 * 1024 + 1,
    )

    await session.refresh(job)
    assert job.failure_reason != "credential_unusable"
    assert len(runner.submissions) == 1


async def test_an_over_cap_script_does_not_hide_a_key_read_in_another_no_judge_script(
    session, users, bundle_storage, tmp_path, monkeypatch
) -> None:
    """The over-cap file is left out, but a readable script beside it that reads the
    saved key still refuses the launch."""
    job, runner, _ = await _launch_task_default_judge(
        session,
        bundle_storage,
        tmp_path,
        monkeypatch,
        None,
        script='import os\nkey = os.environ["ANTHROPIC_API_KEY"]\n',
        vendored_bytes=2 * 1024 * 1024 + 1,
    )

    await session.refresh(job)
    assert runner.submissions == []
    assert job.failure_reason == "credential_unusable"
    assert "tests/grade.py reads ANTHROPIC_API_KEY itself" in (job.last_error or "")


async def test_an_over_cap_rubric_file_refuses_a_no_judge_launch(
    session, users, bundle_storage, tmp_path, monkeypatch
) -> None:
    """Rubric files are read before any judge is known and are never skipped: one over
    the cap refuses the launch even when no rubric names a judge."""
    job, runner, _ = await _launch_task_default_judge(
        session,
        bundle_storage,
        tmp_path,
        monkeypatch,
        None,
        script="#" * (2 * 1024 * 1024 + 1),
        script_at="tests/big.toml",
    )

    await session.refresh(job)
    assert runner.submissions == []
    assert job.failure_reason == "credential_unusable"


async def test_a_no_judge_task_past_the_view_budget_with_its_scripts_still_launches(
    session, users, bundle_storage, tmp_path, monkeypatch
) -> None:
    """With no judge the key is dropped: a script that pushes the view past its budget
    is left unread, even one reading the key, and the launch goes on."""
    monkeypatch.setattr(
        "ge_core.task_tree.MAX_EXPANDED_VIEW_BYTES", len(_rubric_toml(None)) + 60
    )
    reading = 'import os\nkey = os.environ["ANTHROPIC_API_KEY"]\n'
    job, runner, _ = await _launch_task_default_judge(
        session, bundle_storage, tmp_path, monkeypatch, None, script=reading
    )

    await session.refresh(job)
    assert job.failure_reason != "credential_unusable"
    assert len(runner.submissions) == 1


async def test_a_tasks_rubric_view_is_freed_before_its_script_read_starts(
    session, users, bundle_storage, tmp_path, monkeypatch
) -> None:
    """Two views of one task never overlap in memory: the rubric files are released
    before the script read begins."""
    import weakref

    from ge_worker import judge_inspection

    class Held(dict):
        """A dict a weak reference can follow."""

    real = judge_inspection._read
    refs: list[weakref.ref[Held]] = []
    alive_at_start: list[bool] = []

    async def spy(*args, **kwargs):
        """Record whether the previous read's result is still alive, then read."""
        if refs:
            alive_at_start.append(refs[-1]() is not None)
        result = Held(await real(*args, **kwargs))
        refs.append(weakref.ref(result))
        return result

    async def inline(function, *args):
        """Run the scan on the loop, so no worker thread still holds the files."""
        return function(*args)

    monkeypatch.setattr(judge_inspection, "_read", spy)
    monkeypatch.setattr(judge_inspection, "asyncio", SimpleNamespace(to_thread=inline))
    await _launch_task_default_judge(
        session,
        bundle_storage,
        tmp_path,
        monkeypatch,
        "anthropic/claude-opus-5-5",
        script="print('graded by rubric')\n",
    )

    assert alive_at_start == [False]


async def test_a_no_judge_task_whose_scripts_read_no_key_still_launches(
    session, users, bundle_storage, tmp_path, monkeypatch
) -> None:
    """The control: a no-judge task whose scripts name no key variable launches."""
    job, runner, _ = await _launch_task_default_judge(
        session,
        bundle_storage,
        tmp_path,
        monkeypatch,
        None,
        script="print('graded by rubric')\n",
    )

    await session.refresh(job)
    assert job.failure_reason != "credential_unusable"
    assert len(runner.submissions) == 1


async def test_a_gateway_only_key_reads_no_grader_script(
    session, users, bundle_storage, tmp_path, monkeypatch
) -> None:
    """A key that lands in no env name has nothing to find in a script, so its launch
    reads none: a grader file too large to scan does not refuse it."""
    job, runner, _ = await _launch_task_default_judge(
        session,
        bundle_storage,
        tmp_path,
        monkeypatch,
        "deepseek/deepseek-flash",
        provider=CredentialProvider.DEEPSEEK,
        vendored_bytes=2 * 1024 * 1024 + 1,
    )

    await session.refresh(job)
    assert job.failure_reason != "credential_unusable"
    assert (
        runner.submissions[0].extra_env["REWARDKIT_JUDGE"]
        == "openai/byok/deepseek/deepseek-flash"
    )


async def test_the_rubric_and_script_scans_run_off_the_event_loop(
    session, users, bundle_storage, tmp_path, monkeypatch
) -> None:
    """Parsing rubrics and scanning grader files is CPU work on up to 64 MiB, so it
    runs in a thread and never stalls the worker's other launches."""
    import threading

    from ge_worker import judge_inspection

    loop_thread = threading.get_ident()
    ran_on: dict[str, int] = {}

    def spy(name, real):
        """Wrap *real* so the thread it runs on is recorded under *name*."""

        def run(*args):
            """Record the calling thread, then call the wrapped function."""
            ran_on[name] = threading.get_ident()
            return real(*args)

        return run

    for name in ("rubric_judge_names", "grader_script_key_read"):
        monkeypatch.setattr(
            judge_inspection, name, spy(name, getattr(judge_inspection, name))
        )
    await _launch_task_default_judge(
        session,
        bundle_storage,
        tmp_path,
        monkeypatch,
        "anthropic/claude-opus-5-5",
        script="print('graded by rubric')\n",
    )

    assert set(ran_on) == {"rubric_judge_names", "grader_script_key_read"}
    assert loop_thread not in ran_on.values()


async def test_a_sign_in_judge_keeps_its_credential_and_mints_no_own_key_route(
    session, users, bundle_storage, tmp_path, monkeypatch
) -> None:
    """Only a saved API key is rerouted: a sign-in judge on a rubric that names its
    model stays attached to the verifier, as before, and gets no gateway route."""
    job, runner, _ = await _launch_task_default_judge(
        session,
        bundle_storage,
        tmp_path,
        monkeypatch,
        "anthropic/claude-opus-5-5",
        sign_in=True,
    )

    await session.refresh(job)
    assert job.failure_reason is None
    assert await session.get(PluginRunGatewayRoute, (job.job_id, JUDGE_ROLE)) is None
    spec = runner.submissions[0]
    assert spec.judge_credential is not None
    assert spec.judge_gateway_runtime is None
    assert "REWARDKIT_JUDGE" not in spec.extra_env
