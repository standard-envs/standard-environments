"""Write the benchmark-builder evals: one Harbor task per folder under cases/.

Each task runs the shipped skill in `main` against one sidecar, which serves the `ge` tool over a
frozen catalog (snapshot.py) and plays the user from a hidden brief. The tool spec, the operations'
schemas and the text the sidecar answers with are read from the app here, so they cannot drift. A
case is a folder; a pin or host a row in bundle.toml; a judged criterion a row in criteria.toml.

    uv run python packages/plugins/benchmark-builder/evals/generator/generate.py [--only SLUG ...]
"""

# ruff: noqa: E501  (the templates reproduce the task files byte for byte, long lines included)

from __future__ import annotations

import argparse
import importlib.util
import json
import shutil
import sys
import tomllib
from pathlib import Path
from types import ModuleType
from uuid import NAMESPACE_URL, uuid5

from ge_api.custom_benchmark_limits import FORK_BATCH_LIMIT
from ge_api.db.tables.task_metadata import SEARCH_LINES
from ge_api.schemas import CustomBenchmarkWrite
from ge_api.services.benchmark_builder_tools import SHOWN, UNTRUSTED
from ge_api.services.task_catalog_search import LIMIT_COLUMNS
from ge_api.services.task_qa_tools import PAGE_SIZE, QaTools
from ge_core.conversation_tools import OPERATIONS, tool_spec
from ge_core.harbor.task_env import SERVICE_CHANNEL_NAMES
from ge_core.models.credential import AGENT_CREDENTIAL_FILES
from ge_core.run_plugins import Plugin, copy_skill, plugin
from ge_core.task_taxonomy import TAXONOMY_REGISTRY, TaxonomyAxis

HERE = Path(__file__).resolve().parent
EVALS = HERE.parent
PACKAGE = EVALS.parent
REPO_ROOT = PACKAGE.parents[2]
CASES = HERE / "cases"
OUT = EVALS / "tasks"
RUBRIC = HERE / "rubric"
WORLD = HERE / "world"
#: The sidecar's service name, and where it keeps what the grader reads.
SERVICE = "world"
OUT_DIR = "/var/world"
LOGS = ("calls.jsonl", "state.json")
POINTER = "snapshot.cas.toml"
LOCAL = HERE / "snapshot"
GRADE_DIR = "/grade"
BRIEF = "hidden-brief.md"
CASE = "case.toml"
#: The sidecar's source, copied whole into each task.
WORLD_FILES = ("server.py", "catalog.py", "prompt.md")
#: Files of the grader, copied whole into each task's tests.
RUBRIC_FILES = ("finish.py", "checks.py")


class GenerationError(Exception):
    """An input is unusable or a case may not become a task."""


def _sibling(relative: str) -> ModuleType:
    """Another eval set's generator, whose shared pieces this one reuses."""
    path = REPO_ROOT / relative
    spec = importlib.util.spec_from_file_location(path.parent.parent.parent.name + "_generate", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# Review (PR 1337): shared on purpose, as run-analysis shares code-review's generator. A
# refactor there shows up in test_the_committed_tasks_match_a_fresh_generation here.
RUN_ANALYSIS = _sibling("packages/plugins/run-analysis/evals/generator/generate.py")


# --- inputs --------------------------------------------------------------------------------


def load_bundle(path: Path) -> tuple[dict, dict]:
    """The bundle and the code-review bundle it shares image pins, hosts and judge settings with."""
    bundle = tomllib.loads(path.read_text(encoding="utf-8"))
    shared = tomllib.loads((REPO_ROOT / bundle["shared"]).read_text(encoding="utf-8"))
    return bundle, shared


def _check_constraints(slug: str, constraints: dict) -> None:
    """Refuse a constraint the grader could not read off a task's stored facts."""
    unknown = sorted(set(constraints.get("limits", {})) - set(LIMIT_COLUMNS))
    unknown += sorted(set(constraints.get("lines", {})) - {name for name, _value in SEARCH_LINES})
    unknown += sorted(
        f"{axis}/{key}"
        for axis, keys in constraints.get("terms", {}).items()
        for key in keys
        if TAXONOMY_REGISTRY.term(TaxonomyAxis(axis), key) is None
    )
    if unknown:
        raise GenerationError(f"{slug}: no such constraint: {unknown}")


def load_case(folder: Path) -> dict:
    """One case, refused unless the grader can score it."""
    case = tomllib.loads((folder / CASE).read_text(encoding="utf-8"))
    case["slug"] = folder.name
    for name in ("goal", "user", "count"):
        if name not in case:
            raise GenerationError(f"{folder.name}: no {name}")
    missing = {"opening", "persona", "brief"} - set(case["user"])
    if missing:
        raise GenerationError(f"{folder.name}: the user has no {sorted(missing)}")
    if case["count"]["min"] > case["count"]["max"]:
        raise GenerationError(f"{folder.name}: count min is above max")
    case.setdefault("constraints", {})
    _check_constraints(folder.name, case["constraints"])
    return case


def load_criteria(path: Path = RUBRIC / "criteria.toml") -> dict[str, dict]:
    """The judged criteria, by name."""
    return tomllib.loads(path.read_text(encoding="utf-8"))


# --- what the sidecar is told --------------------------------------------------------------


def window_size() -> int:
    """How much text one `read_task` returns, read from the function that decides it."""
    return QaTools.text_window("x" * 1_000_000, {}, {})["next_offset"]


def world_config(bundle: dict, found: Plugin, case: dict) -> dict:
    """Everything one task's sidecar reads: the app's facts, then the case's hidden ones."""
    conversation = found.manifest.conversation
    return {
        "title": found.manifest.title,
        "tool": tool_spec(conversation)[0],
        "operations": {name: OPERATIONS[name].arguments for name in conversation.operations},
        "constants": {
            "page_size": PAGE_SIZE,
            "fork_batch_limit": FORK_BATCH_LIMIT,
            "window": window_size(),
            "untrusted": UNTRUSTED,
            "shown": SHOWN,
            "limits": list(LIMIT_COLUMNS),
            "form": CustomBenchmarkWrite.model_json_schema(),
        },
        "session_id": str(uuid5(NAMESPACE_URL, f"benchmark-builder/{case['slug']}")),
        "snapshot": bundle["world"]["snapshot"],
        "ask_user": bundle["world"]["ask_user"],
        "no_reply": bundle["world"]["no_reply"],
        "user": case["user"],
        "fault": case.get("fault", {}),
    }


# --- task files ----------------------------------------------------------------------------


def instruction(found: Plugin, case: dict) -> str:
    """The user's opening message, and the one way this run differs from the app's chat."""
    return f"""A user has opened a chat with you. Their first message:

> {case["user"]["opening"]}

Follow the `{found.skill.name}` skill. One thing differs from the chat it describes: the user is reached only through the `ask_user` tool. Whenever the skill has you ask the user something, show them something or end your turn, call `ask_user` instead; what it returns is their next message. Nothing else you write reaches them.

The `ge` tool the skill names is on the MCP server called `ge`, and so is `ask_user`.

Keep going until the benchmark is built or the user is done. Then send your closing message through `ask_user`, and stop.
"""


def agent_dockerfile(b: dict, sh: dict) -> str:
    """`main`: the skill and a user. It holds nothing of the case's."""
    a = b["agent"]
    return f"""# harbor-canary GUID {b["canary"]}
# `main` holds the skill and nothing else of this case: the brief and the log are in the sidecar.
FROM {sh["images"]["python"]}
RUN apt-get update \\
 && apt-get install -y --no-install-recommends git ripgrep ca-certificates curl \\
 && rm -rf /var/lib/apt/lists/* \\
 && useradd --create-home --uid 1000 --shell /bin/bash {a["user"]}
COPY skills {a["skills_dir"]}
RUN chmod -R a+rX,go-w {a["skills_dir"]}
WORKDIR {a["home"]}
"""


def world_dockerfile(b: dict, sh: dict) -> str:
    """The sidecar, built with the task: it needs no published image of its own."""
    w = b["world"]
    return f"""# harbor-canary GUID {b["canary"]}
FROM {sh["images"]["python"]}
RUN pip install --no-cache-dir fastmcp=={w["fastmcp"]} mcp=={w["mcp"]} pydantic=={w["pydantic"]} jsonschema=={w["jsonschema"]}
COPY . /opt/world/
WORKDIR /opt/world
EXPOSE {w["port"]}
HEALTHCHECK --interval=2s --timeout=5s --retries=60 --start-period=5s \\
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:{w["port"]}/health')"
CMD ["python", "server.py"]
"""


def judge_bridge_service(b: dict) -> str:
    """The run's judge, as a service only the sidecar can reach; a file path would name
    another machine's file, so the sign-ins it reads are the inline ones."""
    paths = {file.path_env for file in AGENT_CREDENTIAL_FILES}
    environment = "\n".join(f"      {name}: ${{{name}:-}}" for name in sorted(SERVICE_CHANNEL_NAMES - paths))
    return f"""  # The run's judge, for the simulated user. The platform fills these names, only this service
  # holds them, and `main` is not on the `judge` network.
  judge-bridge:
    image: "{b["world"]["judge_bridge"]}"
    restart: "no"
    networks:
      - judge
    environment:
{environment}
    healthcheck:
      test: ["CMD", "python", "-c", "import urllib.request as u; u.urlopen('http://127.0.0.1:8080/').read()"]
      interval: 3s
      timeout: 10s
      retries: 60
      start_period: 5s
"""


def compose(b: dict) -> str:
    """`main` on the default network; the sidecar on it and on the judge's."""
    w = b["world"]
    return f"""# harbor-canary GUID {b["canary"]}
# `main` waits for the sidecar and shares nothing with it but the MCP port: no volume, and no route
# to `judge-bridge`, so the brief and the judge's credential stay out of the agent's reach.
services:
  main:
    depends_on:
      {SERVICE}:
        condition: service_healthy

  {SERVICE}:
    build:
      context: ./world
    expose:
      - "{w["port"]}"
    networks:
      - default
      - judge
    depends_on:
      judge-bridge:
        condition: service_healthy
    environment:
      JUDGE_BRIDGE_URL: http://judge-bridge:8080
      PORT: "{w["port"]}"
      WORLD_OUT: {OUT_DIR}

{judge_bridge_service(b)}
networks:
  judge: {{}}
"""


def task_toml(b: dict, sh: dict, found: Plugin, case: dict) -> str:
    """task.toml for one case."""
    a, g, w = b["agent"], b["grader"], b["world"]
    list_ = RUN_ANALYSIS._list
    artifacts = ",\n".join(
        f'  {{ source = "{OUT_DIR}/{name}", service = "{SERVICE}", destination = "{name}" }}' for name in LOGS
    )
    judge_env = "\n".join(f'{name} = "${{{name}:-}}"' for name in sh["grader"]["judge_env"])
    return f"""# harbor-canary GUID {b["canary"]}
schema_version = "{b["schema_version"]}"
# The sidecar's log, read from its own container after `main` has stopped.
artifacts = [
{artifacts},
]

[task]
name = "{b["dataset"]}/{case["slug"]}"
version = "{b["version"]}"
description = "An agent interviews a simulated user and builds a benchmark from a frozen catalog; graded on fit and conduct."
keywords = ["benchmark-builder", "conversation", "simulated-user", "rewardkit", "judge-grading"]

[metadata]
case = "{case["slug"]}"
goal = "{case["goal"]}"
difficulty = "medium"
category = "benchmark-builder"

[metadata.ge]
image_policy = "on_demand"

[metadata.ge.build_network]
mode = "allowlist"
allowed_hosts = {list_(sh["agent"]["build_hosts"])}

[metadata.ge.source_images]
{RUN_ANALYSIS._source_images(sh)}
"{b["world"]["judge_bridge"]}" = "{b["world"]["judge_bridge"]}"

[agent]
timeout_sec = {found.manifest.agent_timeout_sec}.0
user = "{a["user"]}"

# Harbor builds the grader from tests/ only, so the brief never reaches the agent's container.
[verifier]
timeout_sec = {g["timeout_sec"]}.0
environment_mode = "separate"

[verifier.env]
{judge_env}

[verifier.environment]
build_timeout_sec = {g["build_timeout_sec"]}.0
network_mode = "allowlist"
allowed_hosts = {list_(sh["grader"]["allowed_hosts"])}
cpus = {g["cpus"]}
memory_mb = {g["memory_mb"]}
storage_mb = {g["storage_mb"]}

[environment]
build_timeout_sec = {g["build_timeout_sec"]}.0
workdir = "{a["home"]}"
skills_dir = "{a["skills_dir"]}"
network_mode = "public"
cpus = {a["cpus"] + w["cpus"]}
memory_mb = {a["memory_mb"] + w["memory_mb"]}
storage_mb = {a["storage_mb"]}

[[environment.mcp_servers]]
name = "ge"
transport = "streamable-http"
url = "http://{SERVICE}:{w["port"]}/mcp"
args = []
"""


def test_sh(b: dict) -> str:
    """The verifier: picks the judge, then grades."""
    return f"""#!/bin/bash
# harbor-canary GUID {b["canary"]}
# Grade what the sidecar logged. With no reward file Harbor raises, which is what a judge failure
# must do: the attempt counts as an exception and runs again.
set -uo pipefail
mkdir -p /logs/verifier
rm -f /logs/verifier/reward.json /logs/verifier/reward.txt /logs/verifier/reward-details.json
export CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1
# Reward Kit's LiteLLM would fetch a price list from GitHub, which the allowlist blocks.
export LITELLM_LOCAL_MODEL_COST_MAP=True

{RUN_ANALYSIS._code_review_generator().CODEX_LOGIN_SH}

. /tests/judge_prelude.sh
exec python3 /tests/finish.py --artifacts {OUT_DIR} --tests /tests --out /logs/verifier --work {GRADE_DIR}
"""


def judge_toml(b: dict, dimension: str, rows: dict[str, dict]) -> str:
    """One judge: its files, then its criteria, weighted to sum to 1."""
    workspace = f"{GRADE_DIR}/workspace"
    chosen = {name: row for name, row in rows.items() if row["dimension"] == dimension}
    if not chosen:
        raise GenerationError(f"dimension {dimension} has no criterion")
    total = sum(row["weight"] for row in chosen.values())
    lines = [
        f"# harbor-canary GUID {b['canary']}",
        f"# The {dimension} criteria (generator/rubric/criteria.toml).",
        "[judge]",
        f"timeout = {b['grader']['judge_timeout_sec']}",
        'prompt_template = "prompt.md"',
        f"files = {RUN_ANALYSIS._list([f'{workspace}/{name}' for name in ('conversation.md', 'list.md', BRIEF)])}",
        'guard = "penalize"',
    ]
    for name, row in chosen.items():
        lines += RUN_ANALYSIS._criterion(name, row["description"], kind=row["type"],
                                         weight=row["weight"] / total, levels=row.get("levels"))  # fmt: skip
    return "\n".join(lines) + "\n"


def reward_toml(b: dict) -> str:
    """Reward Kit's own aggregate over the judged dimensions; finish.py takes the true mean."""
    weights = ", ".join(f"{k} = {v}" for k, v in b["weights"]["dimensions"].items())
    return f"""# harbor-canary GUID {b["canary"]}
[[reward]]
name = "reward"
aggregation = "weighted-sum"
weights = {{ {weights} }}
"""


def hidden_brief(case: dict) -> str:
    """What the judges read as the truth of what the user needed."""
    return f"""# What the user needed

Never shown to the agent under test.

{case["user"]["brief"]}
"""


def grader_files(bundle: dict, shared: dict, rows: dict[str, dict], case: dict) -> dict[str, str | bytes]:
    """The grader's build context: a task's tests/ folder."""
    wheel = bundle["rewardkit_wheel"]
    files: dict[str, str | bytes] = {
        "Dockerfile": RUN_ANALYSIS.grader_dockerfile(bundle, shared),
        "test.sh": test_sh(bundle),
        "judge_prelude.sh": (REPO_ROOT / "packages/plugins/code-review/generator/rubric/judge_prelude.sh").read_text(),
        "vendor/install_agy.py": RUN_ANALYSIS._code_review_generator().install_agy_py(),
        f"vendor/{wheel}": (REPO_ROOT / bundle["rewardkit_vendor"] / wheel).read_bytes(),
        "case.json": json.dumps(
            {k: case.get(k) for k in ("slug", "goal", "sort", "count", "constraints")}
            | {"opening": case["user"]["opening"]},
            indent=1,
        )
        + "\n",
        f"key/{BRIEF}": hidden_brief(case),
        "rubric/reward.toml": reward_toml(bundle),
        **{name: (RUBRIC / name).read_text() for name in RUBRIC_FILES},
    }
    for dimension in bundle["weights"]["dimensions"]:
        files[f"rubric/{dimension}/judge.toml"] = judge_toml(bundle, dimension, rows)
        files[f"rubric/{dimension}/prompt.md"] = (RUBRIC / "prompts" / f"{dimension}.md").read_text()
    return files


def write_task(*, case: dict, rows: dict[str, dict], bundle: dict, shared: dict, found: Plugin,
               out: Path, pointer: Path) -> Path:  # fmt: skip
    """Write one task folder under out; returns it."""
    task = out / case["slug"]
    shutil.rmtree(task, ignore_errors=True)
    files: dict[str, str | bytes] = {
        "task.toml": task_toml(bundle, shared, found, case),
        "instruction.md": instruction(found, case),
        "environment/Dockerfile": agent_dockerfile(bundle, shared),
        "environment/docker-compose.yaml": compose(bundle),
        "environment/world/Dockerfile": world_dockerfile(bundle, shared),
        "environment/world/world.json": json.dumps(world_config(bundle, found, case), indent=1) + "\n",
        **{f"environment/world/{name}": (WORLD / name).read_text() for name in WORLD_FILES},
        **{f"tests/{rel}": body for rel, body in grader_files(bundle, shared, rows, case).items()},
    }
    RUN_ANALYSIS.write_files(task, files)
    copy_skill(found, task / "environment" / "skills" / found.skill.name)
    shutil.copyfile(pointer, task / "environment" / "world" / POINTER)
    local = LOCAL / bundle["world"]["snapshot"]
    if local.is_file():
        (task / "environment" / "world" / "snapshot").mkdir()
        shutil.copyfile(local, task / "environment" / "world" / "snapshot" / local.name)
    return task


# --- all tasks -----------------------------------------------------------------------------


def generate(args) -> list[Path]:
    """Write a task for every case folder (or the --only ones); returns their folders."""
    bundle, shared = load_bundle(args.bundle)
    found = plugin("benchmark-builder", PACKAGE.parent)
    rows = load_criteria()
    if not args.pointer.is_file():
        raise GenerationError(f"no {args.pointer.name}: run snapshot.py first")
    tasks = []
    for folder in sorted(p for p in args.cases.iterdir() if (p / CASE).is_file()):
        if args.only and folder.name not in args.only:
            continue
        tasks.append(write_task(case=load_case(folder), rows=rows, bundle=bundle, shared=shared,
                                found=found, out=args.out, pointer=args.pointer))  # fmt: skip
    return tasks


def main(argv: list[str] | None = None) -> int:
    """Regenerate the tasks; the defaults rewrite evals/tasks in place."""
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--out", type=Path, default=OUT)
    p.add_argument("--only", nargs="*", default=[])
    p.add_argument("--bundle", type=Path, default=HERE / "bundle.toml")
    p.add_argument("--cases", type=Path, default=CASES)
    p.add_argument("--pointer", type=Path, default=HERE / POINTER)
    args = p.parse_args(argv)
    try:
        tasks = generate(args)
    except (GenerationError, FileNotFoundError, ValueError, KeyError) as exc:
        print(f"generate: {exc}", file=sys.stderr)
        return 1
    print(f"wrote {len(tasks)} tasks under {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
