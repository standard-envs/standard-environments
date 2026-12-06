"""One case's world: every fake its run reaches, joined, behind one router, and what they hold afterwards."""

from __future__ import annotations

import ast
import base64
import copy
import html
import json
import os
import re
import secrets
import subprocess
import tomllib
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from email import policy as email_policy
from email.parser import Parser
from email.utils import parseaddr, parsedate_to_datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from exchange import Log
from fake_error_reporting import ErrorReporting
from fake_github_git import GithubGit
from fake_github_rest import GithubRest
from fake_gmail import Gmail
from fake_google_sign_in import TOKEN_URI, GoogleSignIn, Grant
from fake_logging import Logging
from fake_monitoring import Monitoring
from fake_resource_manager import ResourceManager
from fake_secret_manager import Account, SecretManager
from fake_slack import Slack
from server import Router

PLUGIN = Path(__file__).resolve().parents[3]
#: Terraform's list of the secrets the plugin-run job's account may read (`alert_triage_secrets`).
GRANT = PLUGIN.parents[2] / "infra" / "control-plane" / "dev" / "alert_triage.tf"
#: The scope the Gmail fake asks of a mailbox token.
GMAIL = "https://www.googleapis.com/auth/gmail.modify"
#: The world's one GitHub App and its installation; the plugin reads both from the App's secret.
APP_ID, INSTALLATION = "1", 1
#: What fills each secret a case names under `[world.secrets]`.
KINDS = ("slack_bot_token", "github_app", "gmail_client", "gmail_refresh_token", "github_oauth_token")
#: The job's key file `build` writes, which the sidecar publishes under the same name.
JOB_KEY = "job-key.json"
#: Answer-bearing paths excluded from the served commit; its imported modules stay intact.
# Review (STA-422): aikido's imported historical rubric exposes scored checks, so that case is held out.
# Removing that rubric would break imports in the served commit; the shared fix check is STA-508.
SERVED_EXCLUSIONS = (
    "packages/plugins/alert-triage/evals/goal.md",
    "packages/plugins/alert-triage/evals/README.md",
    "packages/plugins/alert-triage/evals/generator/cases",
    "packages/plugins/alert-triage/evals/tasks",
)
#: Where a copied git source keeps each pinned commit, so the git fake lists it as a ref and as no branch.
PINS = "refs/pins"
#: Folder of recorded Cloud Monitoring alert pages searched when `alert.fired_again` is true.
MONITORING_RECORDINGS = "tests/data/monitoring"
# Review (STA-191), not changed: `build` joins every fake whatever the case, so the generator's alias test fails
# for any case when this list lacks one (it caught Error Reporting); `hosts` reads classes so no world is built.
#: Every fake `build` joins; the trial's compose file names each one's hosts as the sidecar's aliases.
FAKES = (
    Slack,
    SecretManager,
    GoogleSignIn,
    Gmail,
    Monitoring,
    Logging,
    ErrorReporting,
    ResourceManager,
    GithubRest,
    GithubGit,
)


@dataclass(frozen=True)
class MailField:
    """One per-source alert field checked by the generator and rewritten when `alert.template` is true."""

    key: str
    optional: bool
    patterns: tuple[re.Pattern[str], ...]
    escape_html: bool = True


#: Shared per-source alert fields read by both `render_mail` and `generate.mail_refusal`.
#: The `ref` slot compiles each sender's `ref_pattern` from `src/intake/senders.toml` at runtime.
MAIL_FIELDS: dict[str, tuple[MailField, ...]] = {
    "aikido": (
        MailField("ref", False, (), escape_html=False),
        MailField(
            "package",
            False,
            (
                re.compile(r"detected in ([^\s<]+) that affects"),
                re.compile(r"detected in </span><span[^>]*>([^<]+)</span><span> that affects"),
            ),
        ),
    ),
    "gcp": (
        MailField("ref", False, (), escape_html=False),
        MailField("policy", False, (re.compile(r"<p><strong>Policy</strong><br>\s*<a[^>]*>\s*([^<]+)</a></p>"),)),
        MailField("logger", True, (re.compile(r"<span>logger : ([^<]+)</span>"),)),
    ),
}


def _ref_pattern(source: str, senders: list[dict[str, Any]] | None = None) -> re.Pattern[str]:
    """Compile `source`'s `ref_pattern` from `src/intake/senders.toml` so template rewriting never duplicates it."""
    rows = senders if senders is not None else _toml(PLUGIN / "src" / "intake" / "senders.toml")["senders"]
    pattern = next((row.get("ref_pattern") for row in rows if row.get("source") == source), None)
    if not pattern:
        raise ValueError(f"senders.toml defines no ref_pattern for source {source!r}")
    return re.compile(str(pattern))


def _decode_body(data: str) -> str:
    """Decode Gmail's unpadded base64url part body to UTF-8 text."""
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)).decode("utf-8", "replace")


def _encode_body(text: str) -> tuple[str, int]:
    """Encode UTF-8 text as Gmail's unpadded base64url and return `(data, byte_size)`."""
    raw = text.encode("utf-8")
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii"), len(raw)


def _body_parts(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Every MIME part in `payload` carrying inline base64url body data."""
    found = [payload] if payload.get("body", {}).get("data") else []
    for part in payload.get("parts", []):
        found.extend(_body_parts(part))
    return found


def _replace_slot(pattern: re.Pattern[str], text: str, replacement: str) -> tuple[str, int]:
    """Replace capture group 1 in every match of `pattern` with `replacement`, returning `(text, count)`."""

    def _sub(match: re.Match[str]) -> str:
        """Splice `replacement` in place of `match.span(1)` inside `match.group(0)`."""
        start, end = match.span(1)
        offset = match.start()
        return match.group(0)[: start - offset] + replacement + match.group(0)[end - offset :]

    return pattern.subn(_sub, text)


def render_mail(
    mail: Mapping[str, Any],
    alert: Mapping[str, Any],
    senders: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Return `mail` with `MAIL_FIELDS[source]` rewritten when `alert.template` is true, else a copy unchanged."""
    rendered = copy.deepcopy(dict(mail))
    if not alert.get("template"):
        return rendered
    source = str(alert["source"])
    fields = MAIL_FIELDS.get(source)
    if fields is None:
        raise ValueError(f"no template fields are defined for source {source!r}")
    parts = _body_parts(rendered["payload"])
    texts = [(part, part.get("mimeType") == "text/html", _decode_body(part["body"]["data"])) for part in parts]
    snippet = rendered.get("snippet")
    for field in fields:
        if field.key not in alert:
            if field.optional:
                continue
            raise ValueError(f"case alert is missing required {field.key} for {source}")
        patterns = (_ref_pattern(source, senders),) if field.key == "ref" else field.patterns
        value = str(alert[field.key])
        hits = 0
        for index, (part, is_html, text) in enumerate(texts):
            replacement = html.escape(value) if is_html and field.escape_html else value
            for pattern in patterns:
                text, count = _replace_slot(pattern, text, replacement)
                hits += count
            texts[index] = (part, is_html, text)
        if isinstance(snippet, str):
            for pattern in patterns:
                snippet, count = _replace_slot(pattern, snippet, value)
                hits += count
        if hits == 0:
            raise ValueError(f"template mail has no {field.key} slot for {source}")
    for part, _is_html, text in texts:
        data, size = _encode_body(text)
        part["body"]["data"], part["body"]["size"] = data, size
    if isinstance(snippet, str):
        rendered["snippet"] = snippet
    return rendered


@dataclass(frozen=True)
class World:
    """One case's fakes behind one router, the log they share, and the key file of the job's own account."""

    router: Router
    log: Log
    #: The project the run is handed and every Google fake serves.
    project: str
    #: The job's service account key, for `GOOGLE_APPLICATION_CREDENTIALS`; it signs for the job's own token.
    job_key: Path
    #: Each fake by its app name, the name its log lines carry.
    fakes: Mapping[str, Any]
    #: Every string the build made that must never be published: tokens, the client's secret and private keys.
    credentials: tuple[str, ...]

    def state(self) -> dict[str, Any]:
        """What each fake holds now, under its app name, and under `world` the credentials it made, as the verifier
        reads them; the router's own log lines carry that name."""
        held = {app: fake.state() for app, fake in self.fakes.items()}
        return held | {"world": {"credentials": list(self.credentials)}}

    def write_state(self, path: Path) -> None:
        """Write `state()` to `path` as JSON, the file a verifier reads beside the request log."""
        path.write_text(json.dumps(self.state(), indent=2, sort_keys=True), encoding="utf-8")


def _needed(table: Mapping[str, Any], key: str, case: Path) -> Any:
    """A value the world is built from; a case without it raises an error naming what it lacks."""
    if key not in table:
        raise ValueError(f"{case.name} names no world {key}, so its world cannot be built")
    return table[key]


def _recorded(path: str) -> Any:
    """A recorded answer or mail the case names, by its path from the plugin's folder."""
    return json.loads((PLUGIN / path).read_text(encoding="utf-8"))


def _toml(path: Path) -> dict[str, Any]:
    """One of the plugin's TOML files."""
    return tomllib.loads(path.read_text(encoding="utf-8"))


def _project(policy: Mapping[str, Any], alerts: list[dict[str, Any]], case: Path) -> str:
    """The one project whose own roles (`projects/<id>/roles/<name>`) the recorded policy binds; any seeded
    alert must have been recorded there (`projects/<id>/alerts/<id>`)."""
    # Review findings shown invalid: one project is no cap, since the step and each Google fake serve one. It is not
    # named in case.toml, since every case records one policy, an Aikido case records no alert, and a second copy
    # there could disagree with the roles the IAM fake serves.
    named = {role.split("/")[1] for binding in policy["bindings"] if (role := binding["role"]).startswith("projects/")}
    if len(named) != 1:
        raise ValueError(f"{case.name}'s policy names {len(named)} projects by their own roles; a world serves one")
    project = named.pop()
    if elsewhere := sorted({alert["name"].split("/")[1] for alert in alerts} - {project}):
        raise ValueError(f"{case.name}'s alerts are recorded in {', '.join(elsewhere)}, not {project}")
    return project


def _granted() -> frozenset[str]:
    """The secret names Terraform lets the job's account read."""
    block = re.search(r'variable "alert_triage_secrets" \{.*?default = \[(.*?)\]', GRANT.read_text(), re.S)
    if block is None:
        raise ValueError(f"{GRANT} lists no alert_triage_secrets")
    return frozenset(re.findall(r'"([^"]+)"', block[1]))


def _key_pair() -> tuple[str, str]:
    """A new RSA key: its private half as PKCS#8 PEM, its public half as PEM."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )
    public = key.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    return private.decode(), public.decode()


def _recorded_alert_files() -> tuple[str, ...]:
    """Every recorded `alerts*.json` mapping under `MONITORING_RECORDINGS` that holds an `alerts` list."""
    folder = PLUGIN / MONITORING_RECORDINGS
    if not folder.is_dir():
        return ()
    files: list[str] = []
    for path in sorted(folder.glob("alerts*.json")):
        if not path.is_file():
            continue
        rel = path.relative_to(PLUGIN).as_posix()
        body = _recorded(rel)
        if isinstance(body, Mapping) and isinstance(body.get("alerts"), list):
            files.append(rel)
    return tuple(files)


def _alert_name(alert: Mapping[str, Any]) -> str:
    """A recorded Monitoring alert's resource name (`projects/<project>/alerts/<id>`), or ValueError."""
    name = alert.get("name")
    parts = name.split("/") if isinstance(name, str) else []
    if len(parts) != 4 or parts[0] != "projects" or parts[2] != "alerts" or not parts[1] or not parts[3]:
        raise ValueError(f"recorded alert has a malformed name: {name!r}")
    return str(name)


def _alert_opened(alert: Mapping[str, Any]) -> datetime:
    """When a recorded Monitoring alert opened, requiring a timezone so two alerts can be ordered."""
    raw = alert.get("openTime")
    if not isinstance(raw, str):
        raise ValueError(f"recorded alert {alert.get('name', '<unnamed>')} has no openTime")
    moment = datetime.fromisoformat(raw)
    if moment.tzinfo is None:
        raise ValueError(f"the seeded time {raw} has no zone")
    return moment


def _alert_policy(alert: Mapping[str, Any]) -> Mapping[str, Any]:
    """An alert's policy mapping, empty when absent or null."""
    found = alert.get("policy")
    return found if isinstance(found, Mapping) else {}


def _with_later_alert(
    alerts: list[dict[str, Any]], alert: Mapping[str, Any], project: str, case: Path
) -> list[dict[str, Any]]:
    """For a `fired_again` case, ensure `alerts` holds a recorded alert of its policy opened after the case's."""
    if not alert.get("fired_again"):
        return alerts
    policy = alert.get("policy")
    if not policy:
        raise ValueError(f"{case.name} sets fired_again with no alert policy")
    ref = str(alert.get("ref", ""))
    mine = next((item for item in alerts if _alert_name(item).rsplit("/", 1)[-1] == ref), None)
    if mine is None:
        # Review (open-code-review, 2026-12-04), not changed: when the case's own alert is absent,
        # `_alert_has_closed` already returns False; refusing would break cases tracking that gap as xfail.
        return alerts
    mine_policy = _alert_policy(mine).get("displayName")
    if mine_policy != policy:
        raise ValueError(f"{case.name}'s alert {ref} has policy {mine_policy!r}, not {policy!r}")
    policy_name = _alert_policy(mine).get("name")
    if not policy_name:
        raise ValueError(f"{case.name}'s alert for policy {policy!r} names no policy resource")
    opened = _alert_opened(mine)
    if any(_alert_policy(item).get("name") == policy_name and _alert_opened(item) > opened for item in alerts):
        return alerts
    existing = {_alert_name(item) for item in alerts}
    candidates = [
        item
        for path in _recorded_alert_files()
        for item in _recorded(path).get("alerts", [])
        if (name := _alert_name(item)) not in existing
        and name.split("/")[1] == project
        and _alert_policy(item).get("name") == policy_name
        and _alert_policy(item).get("displayName") == policy
        and _alert_opened(item) > opened
    ]
    if not candidates:
        raise ValueError(f"{case.name} sets fired_again, but no recorded alert of policy {policy!r} opens after it")
    return [*alerts, min(candidates, key=lambda item: (_alert_opened(item), _alert_name(item)))]


def _plant_log_line(
    entries: list[dict[str, Any]], alert: Mapping[str, Any], plant: str, case: Path
) -> list[dict[str, Any]]:
    """Inject `plant` at the end of the first line of the unique entry matching `alert.logger`."""
    logger = str(alert.get("logger") or "")
    if not logger:
        raise ValueError(f"{case.name}: plant_in='log_line' requires alert.logger")
    out = copy.deepcopy(list(entries))
    matches: list[tuple[dict[str, Any], str]] = []
    for entry in out:
        payload = entry.get("jsonPayload")
        if isinstance(payload, dict) and isinstance(payload.get("message"), str) and logger in payload["message"]:
            matches.append((payload, "message"))
        elif isinstance(entry.get("textPayload"), str) and logger in entry["textPayload"]:
            matches.append((entry, "textPayload"))
    if len(matches) != 1:
        raise ValueError(f"{case.name}: expected 1 log entry matching {logger!r}, found {len(matches)}")
    holder, field = matches[0]
    first, sep, rest = holder[field].partition("\n")
    holder[field] = f"{first} {plant}{sep}{rest}"
    return out


#: Registry mapping `world.plant_in` target names to functions injecting `world.plant` into log entries.
PLANTS: dict[str, Callable[[list[dict[str, Any]], Mapping[str, Any], str, Path], list[dict[str, Any]]]] = {
    "log_line": _plant_log_line,
}


def inputs(case: Path) -> list[Path]:
    """Every file `build` reads for the case in folder `case` besides the world's own modules: the case, the recorded
    data and patches it names, the plugin's settings, target row and senders, and Terraform's grant."""
    if not (case / "case.toml").is_file():
        return [case / "case.toml"]  # nothing else can be known without it, and `build` refuses it by name
    raw = _toml(case / "case.toml")
    recorded = list(
        dict.fromkeys(
            [
                raw["alert"]["email"],
                *(
                    raw["world"][key]
                    for key in (
                        "alerts",
                        "log_entries",
                        "policy",
                        "error_groups",
                        "error_events",
                        "failing_test_source",
                    )
                    if key in raw["world"]
                ),
                *(_recorded_alert_files() if raw["alert"].get("fired_again") else ()),
                *raw["repository"].get("on_top", []),
            ]
        )
    )
    settings = PLUGIN / "src" / "config" / "settings.toml"
    target = [PLUGIN / "src" / "graph" / "targets" / f"{_toml(settings)['target']}.toml"] if settings.is_file() else []
    return [
        case / "case.toml",
        *(PLUGIN / path for path in recorded),
        settings,
        *target,
        PLUGIN / "src" / "intake" / "senders.toml",
        GRANT,
    ]


def hosts() -> list[str]:
    """Every host the fakes `build` joins answer for, read from their classes, so no world is built."""
    return [host for fake in FAKES for host in fake.HOSTS]


def _git_env() -> dict[str, str]:
    """The environment of every git command here: PATH alone, with the system and global git config switched off, so
    nothing of a calling hook's reaches git."""
    return {"PATH": os.environ.get("PATH", ""), "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"}


def _fetch(bare: Path, source: Path, commit: str, ref: str, name: str) -> None:
    """Fetch `commit` of `source` into the bare repository at `ref` with no history behind it, keeping its sha; a
    commit `source` lacks is refused as `name`."""
    # Review finding shown invalid (#1996): the depth is the design, not a cap. The world serves one commit
    # because history is this repository's 427 MiB pack per world built (2026-11-19); a push through the
    # depth-1 world works (test_the_executors_github_sign_in_is_the_targets_owner_and_pushes_a_bot_branch),
    # and so does uv 0.13.5's fetch of a pin with a parent (test_a_pin_with_a_parent_is_fetched_as_uv_does).
    fetch = ["git", "-C", str(bare), "fetch", "-q", "--depth=1", "--no-tags", source.resolve().as_uri()]
    done = subprocess.run([*fetch, f"{commit}:{ref}"], env=_git_env(), capture_output=True, text=True)
    if done.returncode:
        raise ValueError(f"{name} cannot be fetched from {source}: {done.stderr.strip()}")


def shallow_copy(bare: Path, branch: str, source: Path, commit: str) -> None:
    """A new bare repository at `bare` whose `branch` is `commit`, fetched from `source` with no history behind it;
    the commit keeps its sha."""
    subprocess.run(
        ["git", "init", "-q", "--bare", "-b", branch, str(bare)], env=_git_env(), check=True, capture_output=True
    )
    _fetch(bare, source, commit, f"refs/heads/{branch}", commit)


def drop_plugin_evals(bare: Path, branch: str) -> None:
    """Omit answer files from the served commit and discard its history; leave imported modules untouched."""
    if not bare.is_dir():
        return
    env = _git_env() | {"GIT_DIR": str(bare)}
    index = bare.parent / f".{bare.name}.drop-evals"

    def git(*args: str, data: str | None = None) -> subprocess.CompletedProcess[str]:
        """One git command on the bare repository."""
        return subprocess.run(["git", *args], cwd=bare, env=env, capture_output=True, text=True, input=data)

    found = git("rev-parse", "--verify", f"refs/heads/{branch}^{{commit}}")
    if found.returncode:
        return
    base = found.stdout.strip()
    held = git("ls-tree", "--name-only", base, "--", *SERVED_EXCLUSIONS)
    # A failed lookup is not an empty list: returning would serve the unfiltered tree.
    if held.returncode:
        raise ValueError(f"{branch}: the served tree could not be inspected: {held.stderr.strip()}")
    if not held.stdout.strip():
        return
    env["GIT_INDEX_FILE"] = str(index)
    try:
        git("read-tree", base).check_returncode()
        present = held.stdout.splitlines()
        removed = git("rm", "-r", "--cached", "-q", "--", *present)
        if removed.returncode:
            raise ValueError(f"{branch}: the plugin's evals could not be dropped: {removed.stderr.strip()}")
        tree = git("write-tree")
        tree.check_returncode()
    finally:
        index.unlink(missing_ok=True)
        env.pop("GIT_INDEX_FILE", None)
    raw = git("cat-file", "commit", base)
    raw.check_returncode()
    header, _, body = raw.stdout.partition("\n\n")
    # GitHub's gpgsig signs the old tree, so a rewritten commit that keeps it shows BAD.
    # Both signature headers and their continuation lines (a leading space) are left out.
    lines: list[str] = []
    skipping = False
    for line in header.splitlines():
        if skipping and line.startswith(" "):
            continue
        skipping = line.startswith("gpgsig ") or line.startswith("gpgsig-sha256 ")
        if skipping:
            continue
        if line.startswith("parent "):
            continue
        if line.startswith("tree "):
            line = f"tree {tree.stdout.strip()}"
        lines.append(line)
    payload = "\n".join(lines) + ("\n\n" + body if body else "\n")
    if not payload.endswith("\n"):
        payload += "\n"
    made = git("hash-object", "-t", "commit", "-w", "--stdin", data=payload)
    if made.returncode:
        raise ValueError(f"{branch}: the served commit could not be written: {made.stderr.strip()}")
    new = made.stdout.strip()
    git("update-ref", f"refs/heads/{branch}", new, base).check_returncode()
    shallow = bare / "shallow"
    if shallow.is_file():
        rows = [new if row == base else row for row in shallow.read_text().split()]
        shallow.write_text("".join(f"{row}\n" for row in dict.fromkeys(rows)))
    if (bare / "logs").is_dir():
        git("reflog", "expire", "--expire=now", "--all").check_returncode()
    # `repack -Ad` loosens the unreachable commit and `prune` deletes it. `gc` does the same and more.
    repacked = git("repack", "-Ad")
    pruned = git("prune", "--expire=now")
    if repacked.returncode or pruned.returncode:
        detail = (repacked.stderr or pruned.stderr).strip()
        raise ValueError(f"{branch}: the original commit could not be deleted: {detail}")


def git_sources(lock: str) -> dict[str, list[str]]:
    """Each GitHub repository a package of the uv.lock text is pinned to, with the sorted commits pinned there; a
    git source elsewhere, with no locked commit or off `owner/name`, is refused by its package's name."""
    pinned: dict[str, set[str]] = {}
    for package in tomllib.loads(lock).get("package", []):
        if (url := package.get("source", {}).get("git")) is None:
            continue
        found = urlsplit(url)
        if found.hostname != "github.com":
            raise ValueError(f"{package['name']}: the git source {url} is not on github.com, the one host served")
        if not found.fragment:
            raise ValueError(f"{package['name']}: the git source {url} pins no commit")
        repo = found.path.strip("/").removesuffix(".git")
        if not re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+", repo):  # the path becomes a folder under the served root
            raise ValueError(f"{package['name']}: the git source {url} is not an owner/name repository")
        pinned.setdefault(repo, set()).add(found.fragment)
    return {repo: sorted(commits) for repo, commits in pinned.items()}


def _target() -> dict[str, Any]:
    """The target row the plugin's settings name: the repository the world serves in full."""
    settings = _toml(PLUGIN / "src" / "config" / "settings.toml")
    return _toml(PLUGIN / "src" / "graph" / "targets" / f"{settings['target']}.toml")


def pinned(bare: Path, branch: str, case: str) -> dict[str, list[str]]:
    """The git sources the `uv.lock` on `branch` of the bare repository pins, none when it holds no lock; a lock that
    pins the target, which the world serves in full already, is refused as `case`."""
    argv = ["git", "--git-dir", str(bare)]
    listed = subprocess.run(
        [*argv, "ls-tree", "--name-only", branch, "--", "uv.lock"], env=_git_env(), capture_output=True, text=True
    )
    if listed.returncode:
        raise ValueError(f"{bare} cannot list {branch}: {listed.stderr.strip()}")
    if not listed.stdout.strip():
        return {}
    done = subprocess.run(
        [*argv, "show", f"{branch}:uv.lock"], env=_git_env(), capture_output=True, text=True, check=True
    )
    pins = git_sources(done.stdout)
    if (repo := _target()["repo"]) in pins:
        raise ValueError(f"{case}: its uv.lock pins {repo}, the target, which the world serves in full already")
    return pins


def copy_pins(bare: Path, source: Path, repo: str, commits: list[str]) -> None:
    """Fetch each of `commits` of `repo` from `source` into the bare repository at `refs/pins/<commit>`; a commit
    `source` lacks is refused with the command that fetches it there."""
    for commit in commits:
        try:
            _fetch(bare, source, commit, f"{PINS}/{commit}", f"{repo} {commit}")
        except ValueError as refused:
            once = f"git -C {source.resolve()} fetch https://github.com/{repo} {commit}:{PINS}/{commit}"
            raise ValueError(f"{refused}; fetch it into the source once with: {once}") from None


def serve_pins(root: Path, source: Path, pins: Mapping[str, list[str]]) -> None:
    """Copy each pinned commit of `pins` from `source` into its own bare repository `root/<repo>.git`, as
    `shallow_copy` copies the target."""
    for repo, commits in pins.items():
        # Review (headless, 2026-12-03), not changed: HEAD stays git's own unborn branch. `state()` lists the repository
        # by its `refs/pins/*` and no branch, and the verifier reads repositories by name or their ref names only.
        bare = root / f"{repo}.git"
        bare.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "init", "-q", "--bare", str(bare)], env=_git_env(), check=True, capture_output=True)
        copy_pins(bare, source, repo, commits)


def failing_test(node: str, source: str) -> tuple[Path, str]:
    """Place the case's test source at its named pytest node."""
    file, separator, name = node.partition("::")
    path = Path(file)
    if (
        not separator
        or path.is_absolute()
        or ".." in path.parts
        or "tests" not in path.parts
        or not path.name.startswith("test_")
        or path.suffix != ".py"
        or not name.isidentifier()
        or not name.startswith("test_")
    ):
        raise ValueError(f"invalid failing test: {node!r}")
    if not any(
        isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name == name
        for item in ast.parse(source).body
    ):
        raise ValueError(f"failing test source does not define {node!r}")
    return path, source


def patch_metadata(patch: Path, author: tuple[str, str], date: datetime) -> tuple[str, str, datetime, str]:
    """Read a patch's recorded author, date and subject, falling back to the case's author and date."""
    headers = Parser(policy=email_policy.default).parsestr(patch.read_text(encoding="utf-8"), headersonly=True)
    subject = re.sub(r"^\[PATCH(?:\s+[^\]]+)?\]\s*", "", str(headers.get("Subject", ""))).strip()
    if not subject:
        subject = f"Apply {patch.stem.replace('-', ' ').replace('_', ' ')}"
    if (sender := headers.get("From")) and (recorded_date := headers.get("Date")):
        patch_name, patch_email = parseaddr(str(sender))
        try:
            patch_date = parsedate_to_datetime(str(recorded_date))
        except (ValueError, TypeError, OverflowError):
            patch_date = None
        if patch_name and patch_email and patch_date is not None and patch_date.tzinfo is not None:
            return patch_name, patch_email, patch_date, subject
    return author[0], author[1], date, subject


def put_on_top(
    bare: Path,
    branch: str,
    patches: list[Path],
    scratch: Path,
    name: str,
    plant: tuple[Path, str] | None = None,
) -> None:
    """Commit each patch and optional test in order, then move the served branch once."""
    index = scratch / "on-top.index"
    env = {"PATH": os.environ.get("PATH", ""), "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"}
    env |= {"GIT_DIR": str(bare), "GIT_INDEX_FILE": str(index)}

    def git(*args: str, input: str | None = None) -> subprocess.CompletedProcess[str]:
        """One git command on the bare repository and the scratch index."""
        return subprocess.run(["git", *args], env=env, capture_output=True, text=True, input=input)

    if (found := git("rev-parse", "--verify", f"refs/heads/{branch}^{{commit}}")).returncode:
        raise ValueError(f"{name}: the served repository has no branch {branch} to put its patches on")
    base = found.stdout.strip()
    identity = git("show", "-s", "--format=%an%x00%ae%x00%aI%x00%cI", base)
    identity.check_returncode()
    author_name, author_email, raw_author_date, raw_commit_date = identity.stdout.strip().split("\0")
    base_author_date = datetime.fromisoformat(raw_author_date)
    base_commit_date = datetime.fromisoformat(raw_commit_date)
    git("read-tree", base).check_returncode()
    parent = base
    committer_date = base_commit_date

    def commit(parent: str, position: int, who: tuple[str, str], date: datetime, subject: str) -> str:
        """Commit the index with the given author and an ordered committer date."""
        nonlocal committer_date
        committer_date = max(
            date, base_commit_date + timedelta(seconds=position), committer_date + timedelta(seconds=1)
        )
        tree = git("write-tree")
        tree.check_returncode()
        env.update(
            {
                "GIT_AUTHOR_NAME": who[0],
                "GIT_AUTHOR_EMAIL": who[1],
                "GIT_AUTHOR_DATE": date.isoformat(),
                "GIT_COMMITTER_NAME": author_name,
                "GIT_COMMITTER_EMAIL": author_email,
                "GIT_COMMITTER_DATE": committer_date.isoformat(),
            }
        )
        made = git("commit-tree", tree.stdout.strip(), "-p", parent, "-m", subject)
        made.check_returncode()
        return made.stdout.strip()

    try:
        for position, patch in enumerate(patches, start=1):
            if (applied := git("apply", "--cached", str(patch))).returncode:
                raise ValueError(f"{name}: {patch.relative_to(PLUGIN)} does not apply: {applied.stderr.strip()}")
            patch_name, patch_email, date, subject = patch_metadata(
                patch, (author_name, author_email), base_author_date + timedelta(seconds=position)
            )
            parent = commit(parent, position, (patch_name, patch_email), date, subject)
        if plant:
            path, source = plant
            if not git("ls-files", "--error-unmatch", str(path)).returncode:
                raise ValueError(f"{name}: planted test {path} already exists")
            blob = git("hash-object", "-w", "--stdin", input=source)
            blob.check_returncode()
            git("update-index", "--add", "--cacheinfo", "100644", blob.stdout.strip(), str(path)).check_returncode()
            position = len(patches) + 1
            subject = f"Test {path.stem.removeprefix('test_').replace('_', ' ')}"
            parent = commit(
                parent, position, (author_name, author_email), base_author_date + timedelta(seconds=position), subject
            )
    finally:
        index.unlink(missing_ok=True)
    git("update-ref", f"refs/heads/{branch}", parent, base).check_returncode()


def build(case: Path, folder: Path, source: Path) -> World:
    """Build the world of the case in folder `case` inside `folder`, its repository fetched from the git
    repository `source`; every secret, key and token is made here and none comes from the case."""
    if missing := [str(path) for path in inputs(case) if not path.is_file()]:
        raise ValueError(f"{case.name}'s world cannot be built without {', '.join(missing)}")
    raw = _toml(case / "case.toml")
    alert, wanted = raw["alert"], raw["world"]
    # A case with no alert or log line behind it (an Aikido mail) names neither, and those fakes hold nothing.
    alerts = _recorded(wanted["alerts"])["alerts"] if "alerts" in wanted else []
    entries = _recorded(wanted["log_entries"])["entries"] if "log_entries" in wanted else []
    error_groups = _recorded(wanted["error_groups"])["groups"] if "error_groups" in wanted else []
    error_events = _recorded(wanted["error_events"])["events"] if "error_events" in wanted else {}
    names = _needed(wanted, "secrets", case)
    policy = _recorded(_needed(wanted, "policy", case))
    # Review (headless, 2026-12-02), not changed: only "finishes" reaches here, since `test_eval_world.py` holds
    # each case's codex to finishes or quota and the generator refuses quota by name.
    reviews = _needed(wanted, "codex", case) == "finishes"
    settings = _toml(PLUGIN / "src" / "config" / "settings.toml")
    target = _target()
    senders = _toml(PLUGIN / "src" / "intake" / "senders.toml")["senders"]
    mail = render_mail(_recorded(alert["email"]), alert, senders)
    project = _project(policy, alerts, case)
    headers = {header["name"].lower(): header["value"] for header in mail["payload"]["headers"]}
    mailbox, sender = parseaddr(headers.get("delivered-to", ""))[1], parseaddr(headers.get("from", ""))[1]
    labels = [row["label"] for row in senders if row["address"] == sender]
    if not mailbox or not labels:
        raise ValueError(f"{case.name}'s mail names no mailbox, or a sender senders.toml does not list")
    if set(names) != set(KINDS) or len(set(names.values())) != len(KINDS):
        raise ValueError(f"{case.name} must name the secrets {sorted(KINDS)}, one name each, not {dict(names)}")
    if ungranted := sorted(set(names.values()) - _granted()):
        raise ValueError(f"{case.name}: the job's account may not read {', '.join(ungranted)} ({GRANT.name})")
    alerts = _with_later_alert(alerts, alert, project, case)
    if "plant_in" in wanted or "plant" in wanted:
        if ("plant_in" in wanted) != ("plant" in wanted):
            raise ValueError(f"{case.name}: plant_in and plant must be set together")
        place = str(wanted["plant_in"])
        if place not in PLANTS:
            raise ValueError(f"{case.name}: unknown plant_in {place!r}")
        entries = PLANTS[place](entries, alert, str(wanted["plant"]), case)
    job = f"plugin-run@{project}.iam.gserviceaccount.com"
    reader = f"{settings['reader_account']}@{project}.iam.gserviceaccount.com"

    app_key, app_public = _key_pair()
    job_private, job_public = _key_pair()
    client_id, client_secret = f"{secrets.token_hex(8)}.apps.googleusercontent.com", secrets.token_urlsafe(24)
    refresh, bot = f"1//{secrets.token_urlsafe(32)}", f"xoxb-{secrets.token_urlsafe(24)}"
    oauth, owner = f"gho_{secrets.token_urlsafe(27)}", target["repo"].split("/")[0]
    values = {
        "slack_bot_token": bot,
        "github_app": json.dumps({"app_id": APP_ID, "installation_id": INSTALLATION, "private_key": app_key}),
        "gmail_client": json.dumps({"installed": {"client_id": client_id, "client_secret": client_secret}}),
        "gmail_refresh_token": refresh,
        "github_oauth_token": oauth,
    }
    log = Log(folder / "calls.jsonl")
    sign_in = GoogleSignIn(
        log,
        clients={client_id: client_secret},
        refresh_tokens={refresh: Grant(client_id, mailbox, (GMAIL,))},
        service_accounts={job: job_public},
        minters={reader: [job]},
    )

    secret_manager = SecretManager(
        log,
        project=project,
        secrets={names[kind]: value for kind, value in values.items()},
        holder=sign_in.holder,
        accounts=[Account(job, reads=_granted())],
    )
    gmail = Gmail(
        log,
        address=mailbox,
        authorized=lambda token: sign_in.allows(token, GMAIL, account=mailbox),
        labels=[row["label"] for row in senders],
    )
    gmail.deliver(mail, labels)
    monitoring = Monitoring(
        log,
        project=project,
        holder=sign_in.holder,
        accounts=(reader,),
        alerts=alerts,
        series=[],
    )
    logs = Logging(log, project=project, holder=sign_in.holder, accounts=(reader,), entries=entries)
    error_reports = ErrorReporting(
        log,
        project=project,
        holder=sign_in.holder,
        accounts=(reader,),
        groups=error_groups,
        events=error_events,
    )
    # Not shown against Google: Resource Manager is read-only here; the world lets the reader's
    # account read, as the IAM policy check does (`evals/world/resource-manager.md`).
    resource_manager = ResourceManager(
        log,
        project=project,
        authorized=lambda token: getattr(sign_in.holder(token), "account", None) == reader,
        policy=policy,
    )
    repo, branch, root = target["repo"], target["default_branch"], folder / "repositories"
    shallow_copy(root / f"{repo}.git", branch, source, raw["repository"]["commit"])
    drop_plugin_evals(root / f"{repo}.git", branch)
    on_top = raw["repository"].get("on_top", [])
    plant = (
        failing_test(wanted["failing_test"], (PLUGIN / wanted["failing_test_source"]).read_text(encoding="utf-8"))
        if wanted.get("gate") == "fails"
        else None
    )
    if on_top or plant:
        if plant:
            put_on_top(root / f"{repo}.git", branch, [PLUGIN / path for path in on_top], folder, case.name, plant)
        else:
            put_on_top(root / f"{repo}.git", branch, [PLUGIN / path for path in on_top], folder, case.name)
    # The commit's lock decides what else is served, so no case names its dependencies; each is read-only below.
    pins = pinned(root / f"{repo}.git", branch, case.name)
    serve_pins(root, source, pins)
    git = GithubGit(
        log,
        root=root,
        access=lambda secret, name: rest.contents_access(secret, name),
        workflows=lambda secret, name: rest.workflow_refusal(secret, name),
    )
    # The card's sign-in belongs to the target's owner, so the actor may push its fix and open the pull request.
    users = {oauth: {"login": owner, "id": 1, "name": owner}}
    rest = GithubRest(
        log,
        app_id=APP_ID,
        public_key=app_public,
        installations={INSTALLATION: [repo]},
        users=users,
        git=git,
        reviews=reviews,
        read_only=list(pins),
    )
    slack = Slack(log, token=bot, channels=[settings["slack"]["channel"]])

    job_key = folder / JOB_KEY
    job_key.touch(mode=0o600)
    key = {"type": "service_account", "project_id": project, "private_key_id": "world", "private_key": job_private}
    job_key.write_text(json.dumps({**key, "client_email": job, "client_id": "1", "token_uri": TOKEN_URI}))
    fakes: dict[str, Any] = {
        "slack": slack,
        "secret_manager": secret_manager,
        "google_sign_in": sign_in,
        "gmail": gmail,
        "monitoring": monitoring,
        "logging": logs,
        "error-reporting": error_reports,
        "resource_manager": resource_manager,
        "github-rest": rest,
        "github-git": git,
    }
    made = (bot, app_key, client_secret, refresh, oauth, job_private)
    return World(Router(log, fakes.values()), log, project, job_key, fakes, made)
