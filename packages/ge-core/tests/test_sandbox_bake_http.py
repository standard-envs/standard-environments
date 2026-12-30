"""Unit tests for scripts/sandbox_bake_transport.py HTTP and PATCH contracts."""

from __future__ import annotations

import base64
import hashlib
import http.server
import io
import json
import tarfile
import threading
from pathlib import Path

import pytest
from sandbox_bake_test_support import (
    CP_A,
    NOW,
    FakeGcp,
    FakeHistory,
    load_dispatcher,
    make_base_job,
    make_ctx,
    make_hosted,
    make_public,
    make_selected,
)


@pytest.mark.timeout(5)
def test_http_transport_handles_404_412_patch_and_short_execution_names() -> None:
    """Stdlib GcpHttp exercises real HTTP paths, headers, 404/412, and exec names."""
    mod = load_dispatcher()
    seen: list[tuple[str, str]] = []
    auth_headers: list[str | None] = []
    bodies: dict[str, bytes] = {}
    generations = {"state": 0, "deployer": 0}

    class Handler(http.server.BaseHTTPRequestHandler):
        """Serve mock GCS, Cloud Run v2, and Compute v1 responses."""

        def log_message(self, format: str, *args: object) -> None:
            """Silence HTTP server logs in pytest."""

        def _check_auth(self) -> bool:
            """Record Authorization header and reject unauthenticated requests."""
            hdr = self.headers.get("Authorization")
            auth_headers.append(hdr)
            if hdr != "Bearer tok":
                self.send_response(401)
                self.end_headers()
                return False
            return True

        def do_GET(self) -> None:
            """Serve state 404/200, metadata, job, and execution endpoints."""
            if not self._check_auth():
                return
            seen.append(("GET", self.path))
            if "/storage/v1/b/b1/o/sandbox-base%2F" in self.path:
                key = self.path.split("%2F")[1].split(".")[0]
                if key not in bodies:
                    self.send_response(404)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("x-goog-generation", str(generations[key]))
                self.end_headers()
                self.wfile.write(bodies[key])
                return
            if "/compute/v1/projects/p/zones/z/instances/vm" in self.path:
                items = [{"key": "ge-sandbox-bake-job", "value": "j1"}]
                body = json.dumps({"metadata": {"items": items}}).encode()
            elif self.path.endswith("/jobs/j1/executions/j1-abc"):
                body = json.dumps({"completionTime": "2026-12-29T21:00:00Z"}).encode()
            else:
                body = json.dumps(make_base_job()).encode()
            self.send_response(200)
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:
            """Serve GCS media uploads with ifGenerationMatch."""
            if not self._check_auth():
                return
            seen.append(("POST", self.path))
            raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            if "sandbox-base%2Finput" not in self.path:
                key = self.path.split("%2F")[1].split(".")[0]
                if f"ifGenerationMatch={generations[key]}" not in self.path:
                    self.send_response(412)
                    self.end_headers()
                    return
                bodies[key] = raw
                generations[key] += 1
                gen = generations[key]
            else:
                gen = 77
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps({"generation": str(gen)}).encode())

        def do_PATCH(self) -> None:
            """Serve Cloud Run v2 Job PATCH."""
            if not self._check_auth():
                return
            seen.append(("PATCH", self.path))
            _ = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps({"name": "operations/op-1"}).encode())

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        base = f"http://127.0.0.1:{server.server_port}"
        gcp = mod.GcpHttp("tok", storage_url=base, run_url=base, compute_url=base)
        assert gcp.read_state("b1") == mod.StateRecord(None, 0)
        assert gcp.upload_input("b1", b"{}") == 77
        assert gcp.write_state("b1", {"schema": 1}, 0) == 1
        with pytest.raises(mod.PreconditionFailedError):
            gcp.write_state("b1", {"schema": 1}, 0)
        assert gcp.read_deployer_state("b1") == mod.StateRecord(None, 0)
        record = {"schema": 1, "queued": None}
        assert gcp.write_deployer_state("b1", record, 0) == 1
        with pytest.raises(mod.PreconditionFailedError):
            gcp.write_deployer_state("b1", record, 0)
        assert gcp.read_deployer_state("b1") == mod.StateRecord(record, 1)
        assert gcp.read_state("b1") == mod.StateRecord({"schema": 1}, 1)
        assert gcp.get_vm_metadata("p", "z", "vm") == {"ge-sandbox-bake-job": "j1"}
        assert gcp.patch_job("p", "r", "j1", {"name": "j1"}) == {
            "name": "operations/op-1"
        }
        assert gcp.get_execution("p", "r", "j1", "j1-abc")["completionTime"]
        assert gcp.get_execution(
            "p", "r", "j1", "projects/p/locations/r/jobs/j1/executions/j1-abc"
        )["completionTime"]
        assert auth_headers and all(h == "Bearer tok" for h in auth_headers)
        wrong = mod.GcpHttp("wrong", storage_url=base, run_url=base, compute_url=base)
        with pytest.raises(mod.HttpStatusError) as exc_info:
            wrong.get_job("p", "r", "j1")
        assert exc_info.value.status == 401
        exec_paths = [p for m, p in seen if m == "GET" and "/executions/" in p]
        assert exec_paths == [
            "/v2/projects/p/locations/r/jobs/j1/executions/j1-abc",
            "/v2/projects/p/locations/r/jobs/j1/executions/j1-abc",
        ]
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.timeout(5)
def test_http_error_body_is_not_truncated_past_400_chars() -> None:
    """Error bodies longer than 400 characters keep their trailing diagnostic text."""
    mod = load_dispatcher()
    long_body = ("x" * 420) + "MISSING_PERMISSION_MARKER"

    class ErrHandler(http.server.BaseHTTPRequestHandler):
        """Return HTTP 403 with a >400-character body."""

        def log_message(self, format: str, *args: object) -> None:
            """Silence server logs."""

        def do_GET(self) -> None:
            """Return HTTP 403 with the long diagnostic body."""
            self.send_response(403)
            self.end_headers()
            self.wfile.write(long_body.encode("utf-8"))

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), ErrHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        base = f"http://127.0.0.1:{server.server_port}"
        gcp = mod.GcpHttp("tok", run_url=base)
        with pytest.raises(mod.HttpStatusError) as exc_info:
            gcp.get_job("p", "r", "j")
        assert "MISSING_PERMISSION_MARKER" in str(exc_info.value)
    finally:
        server.shutdown()
        server.server_close()


def test_build_patch_body_preserves_writable_config_and_enforces_token_limit() -> None:
    """build_patch_body keeps writable job config, replaces image/args, checks <63."""
    mod = load_dispatcher()
    job = make_base_job()  # job short name "ge-sandbox-base-bake" is 20 chars
    new_image = (
        "us-east1-docker.pkg.dev/general-envs-poc-20260824/ge/control-plane@sha256:"
        + "b" * 64
    )
    ok = mod.build_patch_body(
        job, image=new_image, dispatch_id="100-1-a", start_token="t" * 42
    )
    assert ok["startExecutionToken"] == "t" * 42
    assert ok["name"] == job["name"]
    assert ok["etag"] == job["etag"]
    assert ok["labels"] == job["labels"]
    assert ok["launchStage"] == job["launchStage"]
    assert "runExecutionToken" not in ok and "uid" not in ok
    tmpl = ok["template"]
    assert tmpl["parallelism"] == 1 and tmpl["taskCount"] == 1
    inner = tmpl["template"]
    assert inner["timeout"] == "7200s"
    assert inner["maxRetries"] == 0
    assert inner["serviceAccount"] == job["template"]["template"]["serviceAccount"]
    assert inner["executionEnvironment"] == "EXECUTION_ENVIRONMENT_GEN2"
    c0 = inner["containers"][0]
    orig_c0 = job["template"]["template"]["containers"][0]
    assert c0["image"] == new_image and c0["args"] == ["100-1-a"]
    assert c0["command"] == orig_c0["command"]
    assert c0["env"] == orig_c0["env"]
    assert c0["resources"] == orig_c0["resources"]
    with pytest.raises(mod.DispatchError, match="63"):
        mod.build_patch_body(
            job, image=CP_A, dispatch_id="100-1-a", start_token="t" * 43
        )


def test_script_release_history_verify_release_checks_build_provenance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """verify_release delegates to hosted_build_record.verified_public_build."""
    from scripts import hosted_build_record as hbr

    mod = load_dispatcher()
    monkeypatch.setenv("GITHUB_REPOSITORY", "standard-envs/standard-environments")
    monkeypatch.setenv("HOSTED_REPOSITORY", "standard-envs/standard-environments-cloud")
    pub_sha, priv_sha = "a" * 40, "b" * 40
    expected_payload = {
        "commit": pub_sha,
        "run_number": 11,
        "control_plane": CP_A,
        "pair": {
            "release_id": "101-1",
            "public": {
                "repository": "standard-envs/standard-environments",
                "sha": pub_sha,
                "check_run_id": 1,
            },
            "private": {
                "repository": "standard-envs/standard-environments-cloud",
                "sha": priv_sha,
                "check_run_id": 2,
            },
        },
    }
    calls: list[tuple[str, str, str]] = []

    def _fake_verified_public(
        repo: str, hosted: str, release_id: str
    ) -> dict[str, object]:
        """Return payload for 101-1 and raise ValueError otherwise."""
        calls.append((repo, hosted, release_id))
        if release_id != "101-1":
            raise ValueError("unverified release")
        return expected_payload

    monkeypatch.setattr(hbr, "verified_public_build", _fake_verified_public)
    hist = mod.ScriptReleaseHistory()
    assert hist.verify_release("101-1") == expected_payload
    assert hist.verify_release("101-2") is None
    assert hist.verify_release("bad-id") is None
    assert calls == [
        (
            "standard-envs/standard-environments",
            "standard-envs/standard-environments-cloud",
            "101-1",
        ),
        (
            "standard-envs/standard-environments",
            "standard-envs/standard-environments-cloud",
            "101-2",
        ),
        (
            "standard-envs/standard-environments",
            "standard-envs/standard-environments-cloud",
            "bad-id",
        ),
    ]

    monkeypatch.delenv("GITHUB_REPOSITORY", raising=False)
    assert hist.verify_release("101-1") is None


def test_cli_main_wires_plan_dispatch_rollback_and_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """main() routes plan, dispatch, rollback flags, env vars, outputs, and errors."""
    mod = load_dispatcher()
    pub, pub_sha = make_public(tmp_path)
    hosted, priv_sha, tree = make_hosted(tmp_path)
    sel = make_selected(
        public_sha=pub_sha,
        private_sha=priv_sha,
        release_id="100-1",
        run_number=10,
        recipe_tree=tree,
    )
    gcp = FakeGcp(mod, state=None)
    hist = FakeHistory(success=(pub_sha, sel), newest=(pub_sha, sel))
    seen_tokens: list[str] = []

    def _make_gcp(token: str, **_kw: object) -> FakeGcp:
        """Capture OIDC access token passed from main() to GcpHttp."""
        seen_tokens.append(token)
        return gcp

    monkeypatch.setattr(mod, "REPO_ROOT", pub)
    monkeypatch.setattr(mod, "GcpHttp", _make_gcp)
    monkeypatch.setattr(mod, "ScriptReleaseHistory", lambda _root: hist)

    monkeypatch.delenv("GCP_ACCESS_TOKEN", raising=False)
    err_summary = tmp_path / "err-summary.md"
    rc_err = mod.main(
        ["rollback", "--bucket", "test-bucket", "--summary", str(err_summary)]
    )
    assert rc_err == 1
    assert "::warning title=Sandbox base bake failed::missing GCP_ACCESS_TOKEN" in (
        capsys.readouterr().out
    )
    assert "missing GCP_ACCESS_TOKEN" in err_summary.read_text(encoding="utf-8")

    monkeypatch.setenv("GCP_ACCESS_TOKEN", "ya29.test-oidc-token")
    monkeypatch.setenv("SELECTED", json.dumps(sel))
    out_file = tmp_path / "github-output.txt"
    plan_summary = tmp_path / "plan-summary.md"
    rc_plan = mod.main(
        [
            "plan",
            "--project",
            "proj",
            "--zone",
            "us-east1-b",
            "--instance",
            "ge-dev-main",
            "--bucket",
            "test-bucket",
            "--output",
            str(out_file),
            "--summary",
            str(plan_summary),
        ]
    )
    assert rc_plan == 0
    assert "sandbox-base checkout:" in capsys.readouterr().out
    parsed_out = dict(
        line.split("=", 1)
        for line in out_file.read_text(encoding="utf-8").splitlines()
        if "=" in line
    )
    assert parsed_out["outcome"] == "checkout"
    assert parsed_out["needs_checkout"] == "true"
    assert parsed_out["private_sha"] == priv_sha
    assert "checkout" in plan_summary.read_text(encoding="utf-8")

    monkeypatch.setenv("TARGET", parsed_out["target"])
    disp_summary = tmp_path / "dispatch-summary.md"
    rc_disp = mod.main(
        [
            "dispatch",
            "--project",
            "proj",
            "--zone",
            "us-east1-b",
            "--instance",
            "ge-dev-main",
            "--bucket",
            "test-bucket",
            "--hosted-dir",
            str(hosted),
            "--summary",
            str(disp_summary),
        ]
    )
    assert rc_disp == 0
    assert "sandbox-base accepted:" in capsys.readouterr().out
    assert len(gcp.patches) == 1
    assert "Dispatch ID" in disp_summary.read_text(encoding="utf-8")

    monkeypatch.setenv("ROLLBACK", json.dumps(sel))
    rb_summary = tmp_path / "rollback-summary.md"
    events_before = len(gcp.events)
    rc_rb = mod.main(
        ["rollback", "--bucket", "test-bucket", "--summary", str(rb_summary)]
    )
    assert rc_rb == 0
    assert "sandbox-base rollback_invalidated:" in capsys.readouterr().out
    assert gcp.state is not None and gcp.state["desired"] is None
    assert len(gcp.patches) == 1
    assert "get_job" not in gcp.events[events_before:]
    assert "rollback_invalidated" in rb_summary.read_text(encoding="utf-8")
    assert seen_tokens == ["ya29.test-oidc-token"] * 3


def test_first_dispatch_writes_state_before_patch_and_strips_output_fields(
    tmp_path: Path,
) -> None:
    """First bake reserves CAS, stages input, commits desired, and PATCHes once."""
    mod = load_dispatcher()
    pub, pub_sha = make_public(tmp_path)
    hosted, priv_sha, tree = make_hosted(tmp_path)
    sel = make_selected(public_sha=pub_sha, private_sha=priv_sha, recipe_tree=tree)
    gcp = FakeGcp(mod)
    hist = FakeHistory(success=(pub_sha, sel), newest=(pub_sha, sel))

    plan = mod.plan_dispatch(
        selected_raw=json.dumps(sel),
        ctx=make_ctx(mod, pub),
        gcp=gcp,
        history=hist,
        now=NOW,
    )
    assert plan.needs_checkout is True and plan.target is not None

    tokens = iter(["a1b2c3d4e5f6", "f" * 32])
    res = mod.execute_dispatch(
        target_raw=json.dumps(plan.target),
        hosted_root=hosted,
        ctx=make_ctx(mod, pub),
        gcp=gcp,
        history=hist,
        now=NOW,
        token_factory=lambda: next(tokens),
    )

    assert res.outcome == "accepted" and res.exit_code == 0
    assert "not bake completion" in res.reason
    assert res.dispatch_id == "100-1-a1b2c3d4e5f6"
    assert len(gcp.patches) == 1
    patch = gcp.patches[0]
    assert patch["etag"] == '"etag-1"'
    assert patch["startExecutionToken"] == "sbx-" + "f" * 32
    assert len(patch["startExecutionToken"]) < 63
    assert "runExecutionToken" not in patch
    for forbidden in (
        "uid",
        "generation",
        "observedGeneration",
        "createTime",
        "updateTime",
        "creator",
        "lastModifier",
        "terminalCondition",
        "latestCreatedExecution",
    ):
        assert forbidden not in patch
    c0 = patch["template"]["template"]["containers"][0]
    assert c0["image"] == CP_A and c0["args"] == ["100-1-a1b2c3d4e5f6"]
    # CAS reservation precedes upload_input; desired commit precedes PATCH.
    assert gcp.events.index("write_deployer:0") < gcp.events.index("upload_input")
    assert gcp.events.index("upload_input") < gcp.events.index("write_state:0")
    assert gcp.events.index("write_state:0") < gcp.events.index("patch_job")
    assert gcp.input_bytes is not None
    staged = json.loads(gcp.input_bytes)
    assert (staged["private_sha"], staged["public_sha"], staged["recipe_tree"]) == (
        priv_sha,
        pub_sha,
        tree,
    )
    with tarfile.open(fileobj=io.BytesIO(base64.b64decode(staged["archive"]))) as tf:
        assert "install.sh" in tf.getnames()
    assert gcp.state is not None
    desired = gcp.state["desired"]
    assert desired["input_generation"] == gcp.input_gen
    assert desired["input_sha256"] == hashlib.sha256(gcp.input_bytes).hexdigest()
    assert desired["baker_version"] == 1
    assert gcp.deployer["dispatched"]["status"] == "submitted"
    assert gcp.exec_reads == []


def test_write_plan_output_emits_exact_github_output_contract(tmp_path: Path) -> None:
    """_write_plan_output writes exact GitHub Actions step outputs for checkout/skip."""
    mod = load_dispatcher()
    out_skip = tmp_path / "skip.out"
    mod._write_plan_output(
        out_skip, mod.DispatchResult("skipped", "unchanged cached host bake inputs")
    )
    assert out_skip.read_text(encoding="utf-8") == (
        "outcome=skipped\nneeds_checkout=false\n"
    )

    out_chk = tmp_path / "checkout.out"
    target = {
        "release_id": "100-1",
        "run_number": 10,
        "public_sha": "a" * 40,
        "private_sha": "b" * 40,
        "private_repository": "standard-envs/standard-environments-cloud",
        "control_plane": CP_A,
        "recipe_tree": "c" * 40,
        "source": "selected",
    }
    mod._write_plan_output(
        out_chk,
        mod.DispatchResult("checkout", "staging", needs_checkout=True, target=target),
    )
    pairs = dict(
        line.split("=", 1) for line in out_chk.read_text(encoding="utf-8").splitlines()
    )
    assert pairs["outcome"] == "checkout"
    assert pairs["needs_checkout"] == "true"
    assert pairs["private_sha"] == "b" * 40
    assert pairs["private_repository"] == "standard-envs/standard-environments-cloud"
    assert pairs["public_sha"] == "a" * 40
    assert json.loads(pairs["target"]) == target
