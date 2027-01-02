import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler
from pathlib import Path

import pytest

from resumable_evals.model_proxy import EventServer
from resumable_evals.orchestrator import DirEnvironment, Episode
from resumable_evals.recording import Recording

HERE = Path(__file__).parent
HARNESS = [sys.executable, str(HERE / "fake_harness.py"), "{mcp_config}"]
MCP = {"fake": [sys.executable, str(HERE / "fake_mcp_server.py"), "{workdir}/app_data"]}


class Upstream:
    """Stateless scripted model: by default three steps of [incr, clock, note], then
    end_turn.

    ``script`` gives the tools of each step instead; ``delay`` is the model's latency.
    """

    def __init__(self, script=None, delay=0.0):
        """Serve the script on a free local port."""
        self.hits = 0
        self.status = 200
        self.script = script or [["incr", "clock", "note"]] * 3
        self.delay = delay
        up = self

        class H(BaseHTTPRequestHandler):
            """The scripted Messages API."""

            protocol_version = "HTTP/1.1"

            def do_POST(self):
                """Answer with the next step of the script, or end the turn."""
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                up.hits += 1
                time.sleep(up.delay)
                n = len(body["messages"])
                if (n - 1) // 2 < len(up.script):
                    content = [
                        {
                            "type": "tool_use",
                            "id": f"toolu_{n}_{i}",
                            "name": t,
                            "input": {},
                        }
                        for i, t in enumerate(up.script[(n - 1) // 2])
                    ]
                    reply = {"content": content, "stop_reason": "tool_use"}
                else:
                    reply = {
                        "content": [{"type": "text", "text": "counted"}],
                        "stop_reason": "end_turn",
                    }
                if up.status != 200:
                    reply = {
                        "type": "error",
                        "error": {"type": "authentication_error", "message": "invalid"},
                    }
                data = json.dumps(reply).encode()
                self.send_response(up.status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *a):
                """Keep request logs off stderr."""
                pass

        self.httpd = EventServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"


@pytest.fixture
def upstream():
    """The scripted model, shut down after the test."""
    up = Upstream()
    yield up
    up.httpd.shutdown()


@pytest.fixture
def base(tmp_path):
    """The environment's base directory, with an empty ``app_data``."""
    b = tmp_path / "base"
    (b / "app_data").mkdir(parents=True)
    return b


def episode(tmp_path, base, upstream, **kw):
    """An episode of the fake harness in a DirEnvironment copied from ``base``."""
    kw.setdefault("attempt_timeout", 30)
    return Episode(
        dir=tmp_path / "episode",
        harness=HARNESS,
        environment=DirEnvironment(base, tmp_path / "work"),
        mcp_servers=MCP,
        upstream=upstream.url,
        **kw,
    )


def crash_once(tmp_path, at_step):
    """Harness env that crashes it once, partway through step ``at_step``."""
    marker = tmp_path / "crash-marker"
    marker.touch()
    return {"CRASH_MARKER": str(marker), "CRASH_AT_STEP": str(at_step)}


def final_state(tmp_path):
    """The notes, counter and done marker the harness left."""
    work = tmp_path / "work"
    return (
        (work / "notes.txt").read_text().splitlines(),
        (work / "app_data" / "counter").read_text(),
        (work / "done.txt").read_text(),
    )


def test_clean_run(tmp_path, base, upstream):
    """An episode with no failure completes in one attempt and is not resumed."""
    meta = episode(tmp_path, base, upstream).run()
    assert (
        meta["status"] == "completed"
        and not meta["resumed"]
        and len(meta["attempts"]) == 1
    )
    assert final_state(tmp_path) == (["step 0", "step 1", "step 2"], "3", "counted")
    assert upstream.hits == 4


def test_crash_mid_step_rebuilds_and_resumes(tmp_path, base, upstream):
    """A crash mid-step rebuilds and resumes, ending as an uninterrupted run would."""
    meta = episode(tmp_path, base, upstream, env=crash_once(tmp_path, at_step=1)).run()
    assert [a["outcome"] for a in meta["attempts"]] == ["failed", "completed"]
    assert (
        meta["status"] == "completed"
        and meta["resumed"]
        and meta["resumed_from_steps"] == [2]
    )
    # Fresh environment: the crashed attempt's half-done step is not doubled.
    assert final_state(tmp_path) == (["step 0", "step 1", "step 2"], "3", "counted")
    assert upstream.hits == 4  # replayed steps were never re-requested
    assert len(Recording(tmp_path / "episode" / "mcp-fake.jsonl").events) == 3


def test_fault_after_reply_recorded_but_not_delivered(tmp_path, base, upstream):
    """A reply recorded but never delivered is replayed, not asked again."""
    meta = episode(tmp_path, base, upstream, fault_after_steps=2).run()
    assert meta["attempts"][0]["reason"] == "fault injected (harness) after step 2"
    assert meta["status"] == "completed" and meta["resumed_from_steps"] == [2]
    assert final_state(tmp_path) == (["step 0", "step 1", "step 2"], "3", "counted")
    assert upstream.hits == 4


class DirtyOnRebuild(DirEnvironment):
    """An environment that is not fresh on its second start (state leaked into
    app_data/)."""

    starts = 0

    def start(self, boot_env):
        """Start, leaking state into ``app_data`` on the second start."""
        rt = super().start(boot_env)
        work = Path(rt.workdir)
        self.starts += 1
        if self.starts == 2:
            (work / "app_data" / "counter").write_text("5")
        return rt


def test_divergence_reruns_from_scratch(tmp_path, base, upstream):
    """A divergence archives the recordings and reruns the episode from scratch."""
    ep = episode(tmp_path, base, upstream, env=crash_once(tmp_path, at_step=1))
    ep.environment = DirtyOnRebuild(base, tmp_path / "work")
    meta = ep.run()
    assert [a["outcome"] for a in meta["attempts"]] == [
        "failed",
        "diverged",
        "completed",
    ]
    div = meta["attempts"][1]["divergence"]
    assert any(d["recording"] == "mcp-fake.jsonl" for d in div)
    assert (
        meta["status"] == "completed"
        and meta["reran_after_divergence"]
        and not meta["resumed"]
    )
    assert (
        tmp_path / "episode" / "diverged-1" / "mcp-fake.jsonl.diverged.json"
    ).exists()
    assert final_state(tmp_path) == (["step 0", "step 1", "step 2"], "3", "counted")


def test_divergence_can_end_the_episode(tmp_path, base, upstream):
    """Without rerunning, a divergence ends the episode as diverged."""
    ep = episode(
        tmp_path,
        base,
        upstream,
        env=crash_once(tmp_path, at_step=1),
        rerun_on_divergence=False,
    )
    ep.environment = DirtyOnRebuild(base, tmp_path / "work")
    meta = ep.run()
    assert meta["status"] == "diverged" and len(meta["attempts"]) == 2


def test_attempt_timeout_counts_as_failure(tmp_path, base, upstream):
    """A hang: the attempt is retried."""
    ep = episode(tmp_path, base, upstream, max_attempts=2)
    ep.harness, ep.attempt_timeout = (
        [sys.executable, "-c", "import time; time.sleep(30)"],
        0.5,
    )
    meta = ep.run()
    assert meta["status"] == "failed"
    assert [a["reason"] for a in meta["attempts"]] == ["attempt timeout after 0.5s"] * 2


def test_an_attempt_waits_for_events_not_a_timer(tmp_path, base, upstream, monkeypatch):
    """While the harness runs, nothing is re-read: a 0.5 s harness is checked on its
    exit only."""
    ep = episode(tmp_path, base, upstream)
    ep.harness = [sys.executable, "-c", "import time; time.sleep(0.5)"]
    reads = []
    real = Episode._divergence_reports
    monkeypatch.setattr(
        Episode, "_divergence_reports", lambda self: reads.append(1) or real(self)
    )
    meta = ep.run()
    assert meta["status"] == "completed"
    assert len(reads) <= 3  # loop entry, the harness exiting, the attempt's report


def test_ready_runs_once_and_is_told_its_timeout(tmp_path, base, upstream):
    """--ready blocks until ready: a command that fails is not run again."""
    log = tmp_path / "ready.log"
    ep = episode(tmp_path, base, upstream, max_attempts=1, ready_timeout=7)
    ep.ready = [
        "sh",
        "-c",
        f'echo "$RESUMABLE_EVALS_TIMEOUT" >> {log}; test -n "$RESUMABLE_EVALS_WAITER"; '
        f"test $(wc -l < {log}) -ge 2",  # would pass on a second run
    ]
    meta = ep.run()
    assert meta["attempts"][0]["reason"] == "environment not ready after 7s"
    assert log.read_text().splitlines() == ["7.000"]


def test_using_up_the_time_limit_ends_the_episode(tmp_path, base, upstream):
    """Running out of working time ends the episode as timed out, without a retry."""
    ep = episode(tmp_path, base, upstream, max_attempts=3)
    ep.harness, ep.timeout = [sys.executable, "-c", "import time; time.sleep(30)"], 0.5
    meta = ep.run()
    assert meta["status"] == "timed_out" and len(meta["attempts"]) == 1  # not retried


# Review, shown invalid (Tests rule 9): imported with the package, not new here; this
# file averages 0.5 s a test, under the 5 s limit, and its new tests each run under 1 s.
def test_a_resumed_episode_gets_no_extra_time(tmp_path, base):
    """Four steps of 0.4 s against a 1.4 s limit: an uninterrupted run times out, and
    so does a resumed one, which before had the whole limit again for its last two
    steps."""
    slow = Upstream(delay=0.4)
    try:
        straight = episode(tmp_path / "a", base, slow, timeout=1.4).run()
        resumed = episode(
            tmp_path / "b", base, slow, timeout=1.4, env=crash_once(tmp_path, at_step=1)
        ).run()
    finally:
        slow.httpd.shutdown()
    assert straight["status"] == "timed_out"
    assert [a["outcome"] for a in resumed["attempts"]] == ["failed", "timed_out"], (
        resumed
    )
    events = Recording(tmp_path / "b" / "episode" / "model.jsonl").events
    lives = [e.meta["live"] for e in events]
    assert lives == sorted(
        lives
    )  # the second attempt carried on from the first one's time


def test_episode_json_is_saved_before_the_first_attempt(tmp_path, base, upstream):
    """``episode.json`` is on disk before the first attempt starts."""

    class HostLost(BaseException):
        """The orchestrator's host going away: nothing in the run catches it."""

    class Broken(DirEnvironment):
        """An environment whose start never returns, because the host is lost."""

        def start(self, boot_env):
            """Stop the run as a lost orchestrator host would."""
            raise HostLost

    ep = episode(tmp_path, base, upstream)
    ep.environment = Broken(base, tmp_path / "work")
    with pytest.raises(HostLost):
        ep.run()
    meta = json.loads((tmp_path / "episode" / "episode.json").read_text())
    assert meta["seed"] == 0 and meta["started"] and meta["attempts"] == []


def test_a_recording_without_live_time_is_not_resumed_under_a_time_limit(
    tmp_path, base, upstream
):
    """A recording without live time cannot be held to a time limit, so it is
    refused."""
    Recording(tmp_path / "episode" / "model.jsonl").append(
        0, "model", {"shape": {}, "body": {}}, {}, t=1.0
    )
    with pytest.raises(ValueError, match="no live working time"):
        episode(tmp_path, base, upstream, timeout=30).run()


def test_auth_failure_stops_the_episode(tmp_path, base, upstream):
    """An auth failure ends the episode; a rebuild cannot fix it."""
    upstream.status = 401
    meta = episode(tmp_path, base, upstream).run()
    assert meta["status"] == "auth_failed" and len(meta["attempts"]) == 1


def test_resume_with_another_seed_is_refused(tmp_path, base, upstream):
    """A resume with another seed is refused, since it would draw other values."""
    episode(tmp_path, base, upstream, env=crash_once(tmp_path, 1), max_attempts=1).run()
    assert json.loads((tmp_path / "episode" / "episode.json").read_text())["seed"] == 0
    with pytest.raises(ValueError, match="recorded with seed 0"):
        episode(tmp_path, base, upstream, seed=1).run()


def test_random_shim_refused_on_macos(tmp_path, base, upstream):
    """The randomness shim is ELF only, so a macOS environment refuses it."""
    ep = episode(tmp_path, base, upstream, random_lib="/usr/local/lib/librandpin.so")
    ep.environment.platform = "darwin"
    with pytest.raises(ValueError, match="cannot run on macOS"):
        ep.run()


def test_settling_needs_a_container(tmp_path, base, upstream):
    """Settling lists the container's processes, so a directory refuses it."""
    with pytest.raises(ValueError, match="only a container"):
        episode(tmp_path, base, upstream, settle_timeout=30).run()


def test_cli_builds_the_container_environment(tmp_path, monkeypatch):
    """The command line builds the container environment and episode it describes."""
    from resumable_evals import orchestrator

    seen = {}
    monkeypatch.setattr(
        orchestrator.Episode,
        "run",
        lambda self: seen.setdefault("ep", self) and {"status": "completed"},
    )
    orchestrator.main(
        [
            "--episode",
            str(tmp_path / "ep"),
            "--image",
            "img",
            "--workdir",
            "/w",
            "--proxy-bind",
            "172.17.0.1",
            "--volume",
            "pgdata=/var/lib/postgresql/data",
            "--docker-arg=--memory=1g",
            "--random-lib",
            "/r.so",
            "--ready",
            "pg_isready",
            "--",
            "harness",
        ]
    )
    ep = seen["ep"]
    env = ep.environment
    assert (env.image, env.workdir, env.run_args, env.volumes, env.proxy_bind) == (
        "img",
        "/w",
        ["--memory=1g"],
        {"pgdata": "/var/lib/postgresql/data"},
        "172.17.0.1",
    )
    assert (
        ep.random_lib == "/r.so"
        and ep.ready == ["sh", "-c", "pg_isready"]
        and ep.settle_timeout == 30
    )
    assert ep.harness == ["harness"]


def test_a_settle_timeout_of_zero_reaches_the_episode(tmp_path, monkeypatch):
    """``--settle-timeout 0`` means no waiting, idle wait included, not the default."""
    from resumable_evals import orchestrator

    seen = {}
    monkeypatch.setattr(
        orchestrator.Episode,
        "run",
        lambda self: seen.setdefault("ep", self) and {"status": "completed"},
    )
    orchestrator.main(
        ["--episode", str(tmp_path / "ep"), "--image", "img", "--settle-timeout", "0"]
        + ["--idle", "true", "--idle-wait", "true", "--", "harness"]
    )
    assert seen["ep"].settle_timeout == 0


def test_a_state_probe_keeps_all_its_output(tmp_path, base, upstream):
    """A probe's output is kept whole for the divergence report, however long."""
    ep = episode(tmp_path, base, upstream)
    ep.state_probes = {"big": [sys.executable, "-c", "print('x' * 5000)"]}
    rt = ep.environment.start({})
    assert ep._probe(rt, {})["big"]["output"] == "x" * 5000 + "\n"


def test_commands_keep_braces_other_than_their_placeholders(tmp_path, base, upstream):
    """A probe's awk braces pass through; only ``{workdir}`` expands."""
    ep = episode(tmp_path, base, upstream)
    rt = ep.environment.start({})
    ep.state_probes = {
        "awk": [
            "sh",
            "-c",
            "printf 'first second\\n' | awk '{print $1}'; echo {workdir}",
        ]
    }
    assert ep._probe(rt, {})["awk"]["output"] == f"first\n{rt.workdir}\n"


def test_running_a_finished_episode_again_keeps_its_result(tmp_path, base, upstream):
    """With no attempt left, a second run returns the saved result unchanged."""
    ep = episode(tmp_path, base, upstream, max_attempts=1)
    assert ep.run()["status"] == "completed"
    again = ep.run()
    assert again["status"] == "completed" and len(again["attempts"]) == 1
    assert json.loads(ep.meta_path.read_text())["status"] == "completed"


def test_a_zero_attempt_timeout_ends_the_attempt_at_once(tmp_path, base, upstream):
    """0 is a limit that has run out, not no limit."""
    ep = episode(tmp_path, base, upstream, attempt_timeout=0, max_attempts=1)
    meta = ep.run()
    assert meta["status"] == "failed"
    assert "attempt timeout" in meta["attempts"][0]["reason"]


def test_an_env_value_cannot_route_the_harness_around_the_model_proxy(
    tmp_path, base, upstream
):
    """``--env ANTHROPIC_BASE_URL`` loses to the proxy's URL, so calls are still
    recorded."""
    ep = episode(tmp_path, base, upstream, env={"ANTHROPIC_BASE_URL": "http://nowhere"})
    assert ep.run()["status"] == "completed"
    assert Recording(ep.dir / "model.jsonl").of_kind("model")


def test_only_a_rerun_after_a_divergence_counts_as_one():
    """A divergence that stopped the episode is not a rerun."""
    tag = Episode._tag
    stopped = {"attempts": [{"outcome": "diverged", "resumed_from_step": None}]}
    tag(None, stopped)
    reran = {
        "attempts": [
            {"outcome": "diverged", "resumed_from_step": None},
            {"outcome": "completed", "resumed_from_step": None},
        ]
    }
    tag(None, reran)
    assert stopped["reran_after_divergence"] is False
    assert reran["reran_after_divergence"] is True


def test_episodes_with_the_same_folder_name_get_different_containers(
    tmp_path, monkeypatch
):
    """Each start removes its container name first, so two episodes named alike must
    not share one; the same episode keeps its name across runs."""
    from resumable_evals import orchestrator

    seen = []
    monkeypatch.setattr(
        orchestrator.Episode,
        "run",
        lambda self: seen.append(self.environment.name) or {"status": "completed"},
    )
    for parent in ("a", "b", "a"):
        argv = ["--episode", str(tmp_path / parent / "ep"), "--image", "img"]
        orchestrator.main([*argv, "--", "harness"])
    assert seen[0] != seen[1] and seen[0] == seen[2], seen


def test_observers_draw_no_pinned_randomness(tmp_path, base, upstream):
    """Listings, waits, idle checks and probes run more often in a replay, so they pass
    through the randomness shim; the boot's ready check keeps its seed."""
    from resumable_evals.environments import Runtime

    seen = []

    def command(argv, env):
        """Record the env; run a command that prints an empty process list."""
        seen.append(env)
        return [sys.executable, "-c", "print('[]')"], dict(os.environ), None

    rt = Runtime(str(tmp_path), "host", [sys.executable], command, lambda n, c: n)
    ep = episode(tmp_path, base, upstream, idle=["true"], idle_wait=["true"])
    ep.state_probes = {"db": ["true"]}
    pinned = {"RESUMABLE_EVALS_SEED": "7", "RESUMABLE_EVALS_WAITER": "w.py"}
    ep._process_table(rt)
    ep._wait_exits(rt, pinned, {"job": 1}, 1)
    ep._idle(rt, pinned)
    ep._idle_wait(rt, pinned, 1)
    ep._probe(rt, pinned)
    observed = [env.get("RESUMABLE_EVALS_SEED") for env in seen]
    ep.ready = ["true"]
    ep._wait_ready(rt, pinned)
    assert observed == [""] * 6 and seen[-1]["RESUMABLE_EVALS_SEED"] == "7", seen


def test_a_finished_episode_with_attempts_left_is_not_run_again(
    tmp_path, base, upstream
):
    """Completed, auth-failed, timed-out and stopped-diverged results are final, even
    with attempts to spare; only an unfinished or failed run resumes."""
    for status in ("completed", "auth_failed", "timed_out", "diverged"):
        ep = episode(tmp_path / status, base, upstream, max_attempts=4)
        ep.dir.mkdir(parents=True)
        saved = {"status": status, "started": 1.0, "attempts": [{"outcome": status}]}
        ep.meta_path.write_text(json.dumps(saved))
        assert ep._load()["status"] == status
    ep.meta_path.write_text(json.dumps(saved | {"status": "failed"}))
    assert ep._load()["status"] == "running"


def test_a_failed_process_listing_fails_the_exit_wait(tmp_path, base, upstream):
    """With no process list there is nothing to wait on, so the wait fails at once
    instead of reporting every process gone and being re-listed straight away."""
    from resumable_evals import orchestrator
    from resumable_evals.environments import Runtime

    def command(argv, env):
        """The listing exits 1; anything else (the waiter) exits 0."""
        code = 1 if orchestrator.PROCESS_LIST in argv else 0
        return [sys.executable, "-c", f"exit({code})"], dict(os.environ), None

    rt = Runtime(str(tmp_path), "host", [sys.executable], command, lambda n, c: n)
    ep = episode(tmp_path, base, upstream)
    waiter = {"RESUMABLE_EVALS_WAITER": "w.py"}
    assert ep._wait_exits(rt, waiter, {"<process list failed>": 1}, 1) is False


def test_only_an_address_port_is_masked_in_process_titles(monkeypatch, capsys):
    """A Postgres backend's peer port differs between runs and is masked; any other
    parenthesized number is part of the command and kept."""
    import builtins
    import io

    from resumable_evals import orchestrator

    cmds = {
        "1": b"postgres: app db 127.0.0.1(54321) idle",
        "2": b"postgres: app db ::1(5432) idle",
        "3": b"python\0-c\0sleep(2)",
    }
    real_open = builtins.open
    monkeypatch.setattr(orchestrator.os, "listdir", lambda p: list(cmds))
    monkeypatch.setattr(
        builtins,
        "open",
        lambda p, *a, **k: (
            io.BytesIO(cmds[p.split("/")[2]])
            if str(p).startswith("/proc/")
            else real_open(p, *a, **k)
        ),
    )
    exec(orchestrator.PROCESS_LIST, {})
    listed = [c for _, c in json.loads(capsys.readouterr().out)]
    assert listed == [
        "postgres: app db 127.0.0.1(N) idle",
        "postgres: app db ::1(N) idle",
        "python -c sleep(2)",
    ]


def test_a_completed_episode_run_again_with_attempts_left_starts_none(
    tmp_path, base, upstream
):
    """A final result stands even with attempts to spare: no new attempt replaces the
    environment it left for grading."""
    ep = episode(tmp_path, base, upstream)  # max_attempts 4
    assert ep.run()["status"] == "completed"
    again = ep.run()
    assert again["status"] == "completed" and len(again["attempts"]) == 1


def test_an_archive_a_crash_cut_short_is_finished_on_restart(tmp_path, base, upstream):
    """A crash between the archive's renames leaves diverged-<n> and a stray report;
    the restart finishes the archive, counts the attempt and runs afresh."""
    ep = episode(tmp_path, base, upstream)
    ep.dir.mkdir(parents=True)
    saved = {"status": "running", "started": 1.0, "attempts": [], "seed": 0}
    ep.meta_path.write_text(json.dumps(saved))
    (ep.dir / "diverged-0").mkdir()
    (ep.dir / "diverged-0" / "model.jsonl").write_text("")
    (ep.dir / "model.diverged.json").write_text("{}")  # not yet moved
    meta = ep.run()
    assert [a["outcome"] for a in meta["attempts"]] == ["diverged", "completed"]
    assert (ep.dir / "diverged-0" / "model.diverged.json").exists()
    assert meta["reran_after_divergence"] is True


def test_a_seed_beyond_pythons_hash_seed_range_still_runs(tmp_path, base, upstream):
    """PYTHONHASHSEED takes 0 to 2**32 - 1; a larger or negative episode seed maps
    into it rather than stopping every Python process at startup."""
    for seed in (2**32, -1):
        ep = episode(tmp_path / str(seed), base, upstream, seed=seed)
        assert ep.run()["status"] == "completed", seed


def test_the_random_diagnostics_are_read_only_from_a_regular_file(
    tmp_path, base, upstream
):
    """The error log is in a directory anyone can write: a link put in its place (to
    /dev/zero, or another file) is not read, while the log itself is."""
    from resumable_evals.environments import Runtime

    rt = Runtime(
        str(tmp_path),
        "host",
        [sys.executable],
        lambda argv, env: (argv, dict(os.environ), None),
        lambda n, c: n,
    )
    ep = episode(tmp_path, base, upstream)
    ep.environment.random_dir = str(tmp_path / "random")
    (tmp_path / "random").mkdir()
    (tmp_path / "other").write_text("someone else's file\n")
    (tmp_path / "random" / "errors").symlink_to(tmp_path / "other")
    assert ep._random_fallbacks(rt) == []
    (tmp_path / "random" / "errors").unlink()
    (tmp_path / "random" / "errors").write_text("pid 7 (x): open counter: EACCES\n")
    assert ep._random_fallbacks(rt) == ["pid 7 (x): open counter: EACCES"]


def test_given_both_credentials_neither_is_left_for_the_harness(tmp_path, monkeypatch):
    """The API key is used; the OAuth token is removed too, so the harness, which
    inherits this process's environment, sees neither."""
    from resumable_evals import orchestrator

    monkeypatch.setenv("KEY_VAR", "sk-test")
    monkeypatch.setenv("TOKEN_VAR", "oauth-test")
    seen = {}
    monkeypatch.setattr(
        orchestrator.Episode,
        "run",
        lambda self: seen.setdefault("env", dict(os.environ)) and {"status": "ok"},
    )
    argv = ["--episode", str(tmp_path / "ep"), "--image", "img"]
    creds = ["--api-key-env", "KEY_VAR", "--oauth-token-env", "TOKEN_VAR"]
    orchestrator.main([*argv, *creds, "--", "harness"])
    assert "KEY_VAR" not in seen["env"] and "TOKEN_VAR" not in seen["env"]


def synced_inodes(monkeypatch):
    """The inodes of everything fsynced from now on."""
    synced = []
    real = os.fsync
    monkeypatch.setattr(
        os, "fsync", lambda fd: (synced.append(os.fstat(fd).st_ino), real(fd))
    )
    return synced


def test_a_new_episode_directory_is_synced_into_its_parents(
    tmp_path, base, upstream, monkeypatch
):
    """Each directory ``run`` creates for a new episode is fsynced into its parent
    before anything is recorded in it."""
    ep = episode(tmp_path, base, upstream)
    ep.dir = tmp_path / "runs" / "ep1"
    synced = synced_inodes(monkeypatch)

    def stop():
        """Stop the run once its directory is made."""
        raise RuntimeError("stop")

    monkeypatch.setattr(ep, "_load", stop)
    with pytest.raises(RuntimeError):
        ep.run()
    assert {tmp_path.stat().st_ino, (tmp_path / "runs").stat().st_ino} <= set(synced)


def test_an_archive_syncs_its_directory_and_the_moves(
    tmp_path, base, upstream, monkeypatch
):
    """A diverged run's archive directory and the renames into it are fsynced."""
    ep = episode(tmp_path, base, upstream)
    ep.dir.mkdir(parents=True)
    (ep.dir / "model.jsonl").write_text("")
    synced = synced_inodes(monkeypatch)
    ep._archive(0)
    assert {ep.dir.stat().st_ino, (ep.dir / "diverged-0").stat().st_ino} <= set(synced)


def test_an_environment_that_fails_to_start_is_a_failed_attempt_retried(
    tmp_path, base, upstream, monkeypatch
):
    """A boot crash is recorded as a failed attempt, and the next attempt runs."""
    ep = episode(tmp_path, base, upstream, max_attempts=2)
    real, starts = ep.environment.start, []

    def start(env):
        """Crash the first boot, as a container exiting during start would."""
        starts.append(env)
        if len(starts) == 1:
            raise RuntimeError("container exited during boot")
        return real(env)

    monkeypatch.setattr(ep.environment, "start", start)
    meta = ep.run()
    assert [a["outcome"] for a in meta["attempts"]] == ["failed", "completed"]
    assert "container exited during boot" in meta["attempts"][0]["reason"]
    assert meta["status"] == "completed"


def test_the_live_clock_starts_before_the_harness_can_ask(
    tmp_path, base, upstream, monkeypatch
):
    """Live time and its limit are set up before the harness process exists, so its
    first request cannot beat them."""
    import resumable_evals.orchestrator as orch

    order = []
    real_live, real_popen = orch.ModelProxy.start_live_clock, orch.subprocess.Popen

    def live(self):
        """Note the live clock starting."""
        order.append("live")
        real_live(self)

    def popen(args, *a, **kw):
        """Note the harness starting."""
        if HARNESS[1] in args:
            order.append("harness")
        return real_popen(args, *a, **kw)

    monkeypatch.setattr(orch.ModelProxy, "start_live_clock", live)
    monkeypatch.setattr(orch.subprocess, "Popen", popen)
    assert episode(tmp_path, base, upstream).run()["status"] == "completed"
    assert order == ["live", "harness"]


def test_a_setup_failure_after_the_start_tears_down_and_is_retried(
    tmp_path, base, upstream, monkeypatch
):
    """A failure between the start and the harness stops the MCP listeners already
    made, is recorded as a failed attempt, and the next attempt runs."""
    import resumable_evals.orchestrator as orch

    ep = episode(tmp_path, base, upstream, max_attempts=2)
    real_put, stops, puts = ep._put_mcp_config, [], []
    real_stop = orch.McpListener.stop

    def put(rt, listeners):
        """Fail the first attempt's setup, as a failed copy into it would."""
        puts.append(rt)
        if len(puts) == 1:
            raise RuntimeError("docker exec failed")
        return real_put(rt, listeners)

    def stop(self):
        """Count listener stops."""
        stops.append(self)
        real_stop(self)

    monkeypatch.setattr(ep, "_put_mcp_config", put)
    monkeypatch.setattr(orch.McpListener, "stop", stop)
    meta = ep.run()
    assert [a["outcome"] for a in meta["attempts"]] == ["failed", "completed"]
    assert "docker exec failed" in meta["attempts"][0]["reason"]
    assert len(stops) == 2 * len(MCP)  # the failed attempt's listeners, then the last
