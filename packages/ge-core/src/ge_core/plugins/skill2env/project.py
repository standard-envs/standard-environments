"""Pinned project acquisition and immutable copies for authoring attempts."""

from __future__ import annotations

import asyncio
import json
import re
import shutil
from pathlib import Path

from harbor.models.task.config import TaskConfig

from ge_core.harbor.image_build import TaskImageBuilder, make_task_image_builder
from ge_core.harbor.image_sources import inspect_image_sources
from ge_core.layer_manifest import digest_bytes, encode_layer_manifest, tree_entries
from ge_core.plugins.skill2env._upstream.models import AGENT_USER_PATTERN
from ge_core.plugins.skill2env.contracts import (
    MAX_PROJECT_BYTES,
    MAX_PROJECT_FILES,
    validate_regular_tree,
)

# Only trusted acquisition code runs here; project hooks and LFS downloads stay off.
ACQUIRE_SCRIPT = r"""
set -euo pipefail
export GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null
export GIT_TERMINAL_PROMPT=0 GIT_LFS_SKIP_SMUDGE=1 HOME=/project
mkdir /project/repository
cd /project/repository
git init --quiet --template=
git config core.hooksPath /dev/null
git config core.autocrlf false
git config core.fsmonitor false
git config core.symlinks false
git -c protocol.version=2 fetch --quiet --depth=1 --no-tags "$1" "$2" ${3:+"$3"}
test "$(git rev-parse "$2^{commit}")" = "$2"
if test -n "$3"; then
  test "$(git rev-parse "$3^{commit}")" = "$3"
  git update-ref refs/skill2env/comparison "$3"
fi
node -e '
const fs=require("node:fs"), {execFileSync}=require("node:child_process");
const [target, comparison, maxFiles, maxBytes]=process.argv.slice(1);
// Read bounded Git metadata and check out the pinned revisions.
const git=(args)=>execFileSync("git", args, {maxBuffer: 8*1024*1024});
for (const revision of new Set([target,comparison].filter(Boolean))) {
  const entries=git(["ls-tree","-rz",revision]).toString().split("\0").filter(Boolean);
  if(entries.some(e=>/^160000 /.test(e)))
    throw Error("Project submodules are unsupported");
  git(["-c","advice.detachedHead=false","checkout","--quiet","--detach",revision]);
  const links=new Map();
  for(const entry of entries) {
    const name=entry.slice(entry.indexOf("\t")+1), stat=fs.statSync(name);
    const fd=fs.openSync(name,"r"), prefix=Buffer.alloc(128);
    const read=fs.readSync(fd,prefix,0,128,0); fs.closeSync(fd);
    if(prefix.subarray(0,read).toString().startsWith("version https://git-lfs.github.com/spec/v1\n"))
      throw Error("Project requires unsupported Git LFS objects");
    if(entry.startsWith("120000 ")) {
      if(stat.size>4096) throw Error("Project symlink target is too long");
      links.set("project/"+name,fs.readFileSync(name,"utf8"));
    }
  }
  for(const [name,target] of links) {
    if(target.startsWith("/")) throw Error("Project absolute symlink is unsupported");
    const pending=[...name.split("/").slice(0,-1),...target.split("/")];
    const resolved=[], seen=new Set();
    while(pending.length) {
      const part=pending.shift(); if(!part || part===".") continue;
      if(part==="..") {
        if(!resolved.length) throw Error("Project symlink escapes grader archive");
        resolved.pop(); continue;
      }
      resolved.push(part); const key=resolved.join("/");
      if(links.has(key) && !seen.has(key)) {
        seen.add(key); const next=links.get(key);
        if(next.startsWith("/")) throw Error("Project absolute symlink is unsupported");
        resolved.pop(); pending.unshift(...next.split("/"));
      }
    }
  }
}
git(["-c","advice.detachedHead=false","checkout","--quiet","--detach",target]);
let files=0, bytes=0; const directories=["."];
while(directories.length) {
  const directory=directories.pop();
  for(const entry of fs.readdirSync(directory,{withFileTypes:true})) {
    const name=directory+"/"+entry.name; files++;
    if(entry.isFile()) bytes+=fs.statSync(name).size;
    if(entry.isDirectory()) directories.push(name);
    if(files>Number(maxFiles) || bytes>Number(maxBytes))
      throw Error("Project exceeds snapshot limit");
  }
}
' "$2" "$3" "$4" "$5"
cp -a /project/repository /project-output/repository
"""


def snapshot_digest(root: Path) -> str:
    """Fingerprint every acquired byte and executable mode, including Git objects."""
    validate_regular_tree(
        root, max_files=MAX_PROJECT_FILES, max_bytes=MAX_PROJECT_BYTES
    )
    for path in root.rglob("*"):
        if path.is_file() and ".git" not in path.relative_to(root).parts:
            with path.open("rb") as file:
                if file.read(128).startswith(
                    b"version https://git-lfs.github.com/spec/v1\n"
                ):
                    raise ValueError("project requires unsupported Git LFS objects")
    return digest_bytes(encode_layer_manifest(tree_entries(root)))


def stage_project(snapshot: Path, workspace: Path) -> None:
    """Give an authoring attempt its own copy of the acquired project."""
    shutil.copytree(snapshot, workspace / "project")


def verify_task_project(snapshot: Path, task: Path) -> None:
    """Refuse tasks that replaced the requested initial checkout or its Git objects."""
    actual = task / "environment" / "project"
    validate_regular_tree(actual)
    if initial_project_digest(actual) != initial_project_digest(snapshot):
        raise ValueError("task project differs from the supplied commit snapshot")


def initial_project_digest(root: Path) -> str:
    """Bind the checkout except Git's mutable index, logs and operation markers."""
    entries = [
        entry
        for entry in tree_entries(root)
        if entry.path
        not in {".git/index", ".git/ORIG_HEAD", ".git/FETCH_HEAD", ".git/logs"}
        and not entry.path.startswith(".git/logs/")
    ]
    return digest_bytes(encode_layer_manifest(entries))


WORLD_PROBE_SCRIPT = r"""
set -eu
cd /workspace/project
tree=$(git -c safe.directory=/workspace/project ls-tree -r "$1")
if printf '%s\n' "$tree" | grep '^120000 ' >/dev/null; then
  symlinks=$(git -c safe.directory=/workspace/project config --bool \
    --get core.symlinks) || test "$?" -eq 1
  test "${symlinks:-true}" = true
fi
export GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null
test "$(git -c safe.directory=/workspace/project rev-parse HEAD)" = "$1"
git -c safe.directory=/workspace/project fsck --connectivity-only \
  --no-dangling "$1" ${2:+"$2"}
if test -n "${2:-}"; then
  git -c safe.directory=/workspace/project cat-file -e "$2^{commit}"
  git -c safe.directory=/workspace/project -c core.fsmonitor=false \
    diff --no-ext-diff --no-textconv --no-renames "$2" "$1" -- >/dev/null
fi
git -c safe.directory=/workspace/project -c core.symlinks=true \
  -c core.filemode=true -c core.fsmonitor=false \
  diff --quiet --no-ext-diff --no-textconv "$1" --
git -c safe.directory=/workspace/project -c core.fsmonitor=false \
  diff --cached --quiet --no-ext-diff --no-textconv "$1" --
printf "GE_SKILL2ENV_UID=%s\n" "$(id -u)"
"""


def _probe_value(output: str, prefix: str) -> str:
    """Read one framed result while keeping Docker diagnostics in its journal."""
    values = [
        line[len(prefix) :] for line in output.splitlines() if line.startswith(prefix)
    ]
    if len(values) != 1:
        raise ValueError("project image did not report one framed probe result")
    return values[0]


def read_task_config(task: Path) -> TaskConfig:
    """Harbor's validated config for the task at *task*; reading and validating in one
    call lets async callers move the file read into the worker thread too."""
    return TaskConfig.model_validate_toml((task / "task.toml").read_text())


async def verify_project_world(
    task: Path, commit: str | None, audit: Path, *, comparison_commit: str | None = None
) -> str:
    """Build an authored world, verifying its user and optional pinned checkout."""
    sources = await asyncio.to_thread(inspect_image_sources, task)
    if sources is None:
        raise ValueError("supplied project requires an authored world Dockerfile")
    config = await asyncio.to_thread(read_task_config, task)
    builder = await make_task_image_builder(
        TaskImageBuilder,
        sources,
        "environment",
        audit / "image-build-environment.jsonl",
        state=audit / "build-state",
        cpus=config.environment.cpus,
        memory_mb=config.environment.memory_mb,
    )
    try:
        images = await builder.build(config.environment.build_timeout_sec)
        launch = (
            "run",
            "--rm",
            "--network",
            "none",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--pids-limit",
            "64",
            "--memory",
            "256m",
            "--cpus",
            "1",
        )
        user = (
            ("--user", str(config.agent.user)) if config.agent.user is not None else ()
        )
        # Image-owned tools check runtime compatibility, not hostile-image attestation.
        # Sharing approval requires a separate security review.
        uid = _probe_value(
            await builder.command(
                *launch,
                *user,
                "--entrypoint",
                "/bin/sh",
                images["main"],
                "-c",
                WORLD_PROBE_SCRIPT
                if commit is not None
                else ('set -eu\nprintf "GE_SKILL2ENV_UID=%s\\n" "$(id -u)"'),
                "skill2env-project-probe",
                commit or "",
                comparison_commit or "",
                timeout=60,
            ),
            "GE_SKILL2ENV_UID=",
        )
        if not uid.isascii() or not uid.isdecimal() or str(int(uid)) != uid:
            raise ValueError("project world probe did not report its effective UID")
        if config.agent.user is not None:
            return str(config.agent.user)
        image_user = json.loads(
            _probe_value(
                await builder.command(
                    "image",
                    "inspect",
                    "--format",
                    "GE_SKILL2ENV_USER={{json .Config.User}}",
                    images["main"],
                    timeout=10,
                ),
                "GE_SKILL2ENV_USER=",
            )
        )
        if not isinstance(image_user, str):
            raise ValueError("project image did not report its configured user")
        if not image_user:
            return uid
        if re.fullmatch(AGENT_USER_PATTERN, image_user):
            return image_user

        async def identity(override: str | None) -> tuple[str, str, frozenset[str]]:
            """Observe numeric IDs and groups without native credentials."""
            selected = ("--user", override) if override is not None else ()
            raw = await builder.command(
                *launch,
                *selected,
                "--entrypoint",
                "/bin/sh",
                images["main"],
                "-c",
                'printf "GE_SKILL2ENV_ID=%s/%s/%s\\n" "$(id -u)" "$(id -g)" "$(id -G)"',
                timeout=60,
            )
            parts = _probe_value(raw, "GE_SKILL2ENV_ID=").split("/")
            if len(parts) != 3 or not all(re.fullmatch(r"[0-9 ]+", p) for p in parts):
                raise ValueError("project image did not report its numeric identity")
            return parts[0], parts[1], frozenset(parts[2].split())

        original = await identity(None)
        fallback = f"{uid}:{original[1]}" if ":" in image_user else uid
        if await identity(fallback) != original:
            raise ValueError(
                "numeric agent user would change the image's execution identity"
            )
        return fallback
    finally:
        await asyncio.shield(builder.close())
