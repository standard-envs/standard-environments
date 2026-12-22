"""scripts/retry_network.sh and which release-chain calls go through it (STA-198)."""

from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
from pathlib import Path

import pytest
import yaml

from scripts.repo_scans import scanned_files

ROOT = Path(__file__).resolve().parents[3]
#: The files this guard reads (grammar: `scripts/repo_scans.py`).
SCANS = (".github/workflows/*.yml", "infra/**/*.sh", "scripts/*.py", "scripts/*.sh")
RETRY = ROOT / "scripts" / "retry_network.sh"
# The three failures of 2026-12-02 (Deploy 46799254696 twice, Build images 46801298160).
SEEN = [
    "dial tcp [2001:4860:4860::8888]:443: connect: network is unreachable",
    "error connecting to api.github.com",
    "URLError: <urlopen error [Errno -3] Temporary failure in name resolution>",
]

# Prints "partial N" then its error for the first $FLAKY_FAILS tries, then "result".
FLAKY = """#!/usr/bin/env bash
n=0; [ -f "$STATE/tries" ] && read -r n < "$STATE/tries"
n=$((n + 1)); echo "$n" > "$STATE/tries"
if [ "$n" -le "$FLAKY_FAILS" ]; then
  echo "partial $n"
  if [ "${FLAKY_ON:-err}" = out ]; then echo "$FLAKY_ERROR"
  else echo "$FLAKY_ERROR" >&2; fi
  exit "${FLAKY_CODE:-1}"
fi
echo result
"""


@pytest.fixture(scope="module")
def stubs(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """`flaky` and a `sleep` that records its argument, written once for the module
    (a new stub script costs about 200 ms to first run on macOS)."""
    bin_dir = tmp_path_factory.mktemp("stubs")
    for name, body in (
        ("flaky", FLAKY),
        ("sleep", '#!/usr/bin/env bash\necho "$1" >> "$STATE/sleeps"\n'),
    ):
        (bin_dir / name).write_text(body)
        (bin_dir / name).chmod((bin_dir / name).stat().st_mode | stat.S_IEXEC)
    return bin_dir


def _run(
    tmp_path: Path,
    stubs: Path,
    fails: int,
    error: str,
    *flags: str,
    code: int = 1,
    on: str = "err",
) -> tuple[subprocess.CompletedProcess[str], int, list[str]]:
    """Run `flaky` through the helper with a `sleep` that only records its argument;
    return the result, the tries `flaky` saw and the pauses asked for."""
    state = tmp_path / "state"
    state.mkdir()
    env = {
        **os.environ,
        "PATH": f"{stubs}:{os.environ['PATH']}",
        "STATE": str(state),
        "FLAKY_FAILS": str(fails),
        "FLAKY_ERROR": error,
        "FLAKY_CODE": str(code),
        "FLAKY_ON": on,
    }
    done = subprocess.run(
        ["bash", str(RETRY), *flags, "flaky"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    tries = int((state / "tries").read_text())
    sleeps = (
        (state / "sleeps").read_text().split() if (state / "sleeps").exists() else []
    )
    return done, tries, sleeps


@pytest.mark.parametrize("error", SEEN)
def test_a_blip_seen_on_2026_12_02_is_retried_until_the_command_passes(
    tmp_path: Path, stubs: Path, error: str
) -> None:
    """Two blips then a pass: exit 0, one result, the pauses 2 and 4, a notice each."""
    done, tries, sleeps = _run(tmp_path, stubs, 2, error)

    assert done.returncode == 0, done.stderr
    assert tries == 3
    assert sleeps == ["2", "4"]
    assert done.stdout == "result\n"
    assert done.stderr.count("::warning title=Network retry::") == 2
    assert error in done.stderr


@pytest.mark.parametrize(
    "error",
    ["i/o timeout", "TLS handshake timeout", "read: connection reset by peer"],
)
def test_the_rest_of_the_class_is_retried_too(
    tmp_path: Path, stubs: Path, error: str
) -> None:
    """Timeouts and resets are the same failure as the three seen."""
    done, tries, _ = _run(tmp_path, stubs, 1, error)

    assert (done.returncode, tries) == (0, 2)


def test_a_failure_that_names_no_network_error_ends_at_once(
    tmp_path: Path, stubs: Path
) -> None:
    """A 404 keeps its own exit code and is tried once, with no pause."""
    done, tries, sleeps = _run(tmp_path, stubs, 5, "gh: HTTP 404 Not Found", code=22)

    assert done.returncode == 22
    assert (tries, sleeps) == (1, [])
    assert "gh: HTTP 404 Not Found" in done.stderr
    assert "::warning" not in done.stderr


def test_a_blip_that_never_clears_fails_after_the_last_retry(
    tmp_path: Path, stubs: Path
) -> None:
    """Three retries after the first try (pauses 2, 4, 8), then the command's code."""
    done, tries, sleeps = _run(tmp_path, stubs, 99, SEEN[0], code=7)

    assert done.returncode == 7
    assert (tries, sleeps) == (4, ["2", "4", "8"])
    assert done.stderr.count("::warning title=Network retry::") == 3
    assert done.stdout == "partial 4\n"


def test_a_network_error_printed_on_stdout_alone_is_not_retried(
    tmp_path: Path, stubs: Path
) -> None:
    """Only stderr is read for the signature, so output that mentions one is data."""
    done, tries, _ = _run(tmp_path, stubs, 1, SEEN[0], on="out")

    assert (done.returncode, tries) == (1, 1)


def test_output_of_a_failed_try_is_dropped(tmp_path: Path, stubs: Path) -> None:
    """A retried `gh --paginate` must not print its pages twice."""
    done, _, _ = _run(tmp_path, stubs, 1, SEEN[1])

    assert done.stdout == "result\n"


def test_output_of_a_failed_try_is_shown_when_it_streams(
    tmp_path: Path, stubs: Path
) -> None:
    """--stream, for terraform and buildx logs, shows every try as it runs."""
    done, _, _ = _run(tmp_path, stubs, 1, SEEN[1], "--stream")

    assert done.stdout == "partial 1\nresult\n"


def test_a_failed_scratch_dir_runs_the_streamed_command_once_with_its_status(
    tmp_path: Path, stubs: Path
) -> None:
    """With no temp dir for the stderr copy, the command runs once, bare, and its
    own exit status survives."""
    fake = tmp_path / "bin"
    fake.mkdir()
    (fake / "mktemp").symlink_to(shutil.which("false") or "/usr/bin/false")
    state = tmp_path / "state"
    state.mkdir()
    env = {
        **os.environ,
        "PATH": f"{fake}:{stubs}:{os.environ['PATH']}",
        "STATE": str(state),
        "FLAKY_FAILS": "9",
        "FLAKY_ERROR": SEEN[0],
        "FLAKY_CODE": "7",
    }

    done = subprocess.run(
        ["bash", str(RETRY), "--stream", "flaky"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert done.returncode == 7
    assert (state / "tries").read_text().strip() == "1"
    assert "::warning title=Network retry::no scratch directory" in done.stderr


def test_a_command_that_does_not_exist_keeps_its_own_failure(tmp_path: Path) -> None:
    """A missing program is exit 127 with no retry."""
    done = subprocess.run(
        ["bash", str(RETRY), str(tmp_path / "nope")], capture_output=True, text=True
    )

    assert done.returncode == 127
    assert "nope" in done.stderr
    assert "::warning" not in done.stderr


# -- which calls in the release chain use it ----------------------------------------

CHAIN = [
    ".github/workflows/deploy.yml",
    ".github/workflows/migrate-database.yml",
    "infra/main-vm/last-release.sh",
    "infra/main-vm/require-migration-head.sh",
]
GH = re.compile(r"(?<![\w./-])gh (?:api|run|release|pr|workflow)\b")
WRAPPED = re.compile(r'(?:scripts/retry_network\.sh|"\$retry_network") $')
READ_VERBS = {"view", "list", "watch", "download", "diff", "checks", "status"}


def _kind(command: str) -> str:
    """read, status (a Deployment status POST), create (a Deployment POST) or write."""
    words = command.split()
    if words[1] != "api":
        return "read" if words[2] in READ_VERBS else "write"
    if "graphql" in command:
        return "write" if "mutation" in command else "read"
    if "--input" in command:
        return "create"
    field = re.search(r"\s-[fF]\s", command) and "--method GET" not in command
    if field:
        return "status" if "/statuses" in command else "write"
    return "read"


def _expected(kind: str, job: str | None) -> bool:
    """Reads and repeat-safe status POSTs go through the helper; creates and other
    writes do not, and the terraform job's checkout can predate the helper."""
    return kind == "read" or (kind == "status" and job != "terraform")


def _calls() -> list[tuple[str, str | None, str, bool]]:
    """Every `gh` call in the chain as (file, job, kind, goes through the helper)."""
    found: list[tuple[str, str | None, str, bool]] = []
    for name in CHAIN:
        text = (ROOT / name).read_text()
        units = [(None, text)]
        if name.endswith(".yml"):
            jobs = yaml.safe_load(text)["jobs"]
            units = [
                (job, step["run"])
                for job, body in jobs.items()
                for step in body.get("steps", [])
                if "run" in step
            ]
        for job, run in units:
            for hit in GH.finditer(run):
                command = re.split(r"(?<!\\)\n", run[hit.start() :], maxsplit=1)[0]
                wrapped = bool(
                    WRAPPED.search(run[max(0, hit.start() - 40) : hit.start()])
                )
                found.append((name, job, _kind(command), wrapped))
    return found


def test_every_gh_call_follows_the_read_or_repeat_safe_classification() -> None:
    """Reads and status POSTs retry; Deployment creates and other writes never do."""
    calls = _calls()

    wrong = [(f, j, k) for f, j, k, w in calls if w != _expected(k, j)]
    assert wrong == []
    kinds = [kind for _, _, kind, _ in calls]
    assert kinds.count("create") == 4
    assert kinds.count("status") >= 8
    assert (
        kinds.count("read") >= 19
    )  # 11 + 5 in the two scripts, 1 in migrate, 2 in deploy
    assert "write" not in kinds


GH_SPAWN = re.compile(r'(?<![\w./-])gh (?:api|run|release|pr|workflow)\b|"gh"')
RETRIED_PYTHON = ["scripts/deploy_decide.py"]
# Files that spawn `gh` off the helper, each with its call count and reason (STA-198).
LEFT_OUT = {
    ".github/workflows/ask-coderabbit.yml": (
        1,
        "it checks out no code to run the helper from",
    ),
    ".github/workflows/deploy-landing.yml": (
        1,
        "the landing site's deploy, no release",
    ),
    "scripts/hosted_build_record.py": (1, "a failed read rebuilds; its zip is binary"),
    "scripts/release_healer.py": (4, "an explicit repair can be started again"),
    "scripts/harbor_update.py": (4, "a developer's local tool, not a release job"),
    "scripts/merge_check.py": (2, "a developer's local tool, not a release job"),
    "scripts/watch_pr.py": (2, "a developer's local tool, not a release job"),
    "scripts/watch_pr_hook.py": (1, "a developer's local tool, not a release job"),
}


def test_every_file_that_spawns_gh_is_wrapped_or_named_with_its_reason() -> None:
    """A new `gh` caller, or a new call in a LEFT_OUT file, fails here until it is
    wrapped or its count and reason are reviewed, so a gap is a stated one."""
    paths = scanned_files(ROOT, SCANS, untracked=True)
    spawning = {
        str(path.relative_to(ROOT)): len(GH_SPAWN.findall(path.read_text()))
        for path in paths
        if GH_SPAWN.search(path.read_text())
    }

    assert set(spawning) == {*CHAIN, *RETRIED_PYTHON, *LEFT_OUT}
    assert {name: spawning[name] for name in LEFT_OUT} == {
        name: count for name, (count, _) in LEFT_OUT.items()
    }


def test_deploy_decide_spawns_gh_only_through_the_retry_helper() -> None:
    """Its four calls (three reads and the cancel POST) share one `_gh`; a bare
    `["gh", ...]` added beside it would skip the retry."""
    text = (ROOT / "scripts" / "deploy_decide.py").read_text()

    assert text.count('"gh"') == 1
    assert '[str(RETRY_NETWORK), "gh", *args]' in text


TERRAFORM = re.compile(
    r"(?<![\w./-])terraform -chdir=\S+ (init|plan|apply|show)\b([^\n]*)"
)
TERRAFORM_FILES = [
    ".github/workflows/deploy.yml",
    "scripts/terraform_apply_root.sh",
    "scripts/gateway_provider_keys.sh",
]


def test_terraform_reads_retry_and_an_apply_never_does() -> None:
    """init, plan and the state read change nothing, so they retry; an apply never
    does, and `show` of a saved plan file reads only the disk."""
    wrong, seen = [], []
    for name in TERRAFORM_FILES:
        text = (ROOT / name).read_text()
        for hit in TERRAFORM.finditer(text):
            verb, rest = hit.groups()
            reads_state = verb == "show" and re.match(r"\s*-json\s*\)", rest)
            expected = verb in ("init", "plan") or bool(reads_state)
            wrapped = bool(
                re.search(
                    r'(?:retry_network\.sh"?|"\$retry")(?: --stream)? $',
                    text[max(0, hit.start() - 40) : hit.start()],
                )
            )
            seen.append(verb)
            if wrapped != expected:
                wrong.append((name, verb, rest.strip()[:40]))

    assert wrong == []
    assert sorted(set(seen)) == ["apply", "init", "plan", "show"]
    assert seen.count("apply") == 2


GLUED = re.compile(
    r'gh (?:api|run)\S|retry_network\.sh[^\s"]|"\$retry(?:_network)?"\S'
    r"|--(?:paginate|stream)\S"
)


def test_no_wrapped_call_has_lost_the_space_before_its_arguments() -> None:
    """A dropped space (`--paginate"repos/...`) is a broken command that the
    classification above reads as a good one."""
    glued = [
        (name, number)
        for name in dict.fromkeys(CHAIN + TERRAFORM_FILES)
        for number, line in enumerate((ROOT / name).read_text().splitlines(), 1)
        if GLUED.search(line)
    ]

    assert glued == []
