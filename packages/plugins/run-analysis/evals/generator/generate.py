"""Write the run-analysis evals: one Harbor task per folder under cases/.

Each task runs the shipped analyze-runs skill on one frozen GE Analyze input (staged in the
content store and named by the case's inputs.cas.toml, from snapshot.py) with the instruction the
app gives it, then grades the report
the way the app records and checks it, against one rubric for any benchmark (rubric/criteria.toml).
The solution replays a recorded analysis of the same target (the case's report.tar.gz). A case is a
folder; a weight, pin or host a row in bundle.toml; a criterion a row in criteria.toml.

    uv run python packages/plugins/run-analysis/evals/generator/generate.py [--only SLUG ...]
"""

# ruff: noqa: E501  (the templates reproduce the task files byte for byte, long lines included)

from __future__ import annotations

import argparse
import importlib.util
import json
import shutil
import sys
import tarfile
import tomllib
from collections.abc import Callable, Iterable
from functools import partial
from pathlib import Path
from typing import IO

from ge_core.plugin_exec import MAX_REPORT_BYTES, MAX_REPORT_FILE_BYTES, MAX_REPORT_FILES, REPORT_FILE_LIMITS
from ge_core.run_plugins import Plugin, copy_skill, plugin

HERE = Path(__file__).resolve().parent
EVALS = HERE.parent
PACKAGE = EVALS.parent
REPO_ROOT = PACKAGE.parents[2]
CASES = HERE / "cases"
OUT = EVALS / "tasks"
RUBRIC = HERE / "rubric"
#: A case's pointer to its staged inputs in the content store (snapshot.py writes it); the
#: import fills them in at `environment/inputs/`, so no archive is committed.
POINTER = "inputs.cas.toml"
#: What snapshot.py found in the staged inputs, so generating never reads the store.
SCAN = "scan.json"
#: The staged files snapshot.py also writes beside a case, and generate.py into its task, for
#: local runs; never committed (.gitignore), since the import fills them in from the store.
LOCAL_INPUTS = "inputs"
#: A recorded analysis's report files, from snapshot.py; the solution replays it.
REPORT = "report.tar.gz"
#: Where the grader builds the judges' workspace; the judge TOMLs name files under it.
GRADE_DIR = "/grade"
#: The hidden judge criteria file, for the hazards judge; all judges share one workspace.
HIDDEN = "hidden-criteria.md"
#: The dimension whose criteria subtract their weight; every other dimension scores 0 to 1.
HAZARDS = "hazards"
#: When a criterion applies, by its `applies` value, from what the case stages.
APPLIES = ("always", "previous", "keyed", "multi_step")


def _code_review_generator():
    """The code-review evals' generator module, whose grader installers both eval sets share."""
    path = REPO_ROOT / "packages/plugins/code-review/generator/generate.py"
    spec = importlib.util.spec_from_file_location("code_review_generate", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class GenerationError(Exception):
    """An input is unusable or a case may not become a task."""


# --- inputs --------------------------------------------------------------------------------


def load_bundle(path: Path) -> tuple[dict, dict]:
    """The bundle and the code-review bundle it shares image pins, hosts and judge settings with."""
    bundle = tomllib.loads(path.read_text(encoding="utf-8"))
    shared = tomllib.loads((REPO_ROOT / bundle["shared"]).read_text(encoding="utf-8"))
    return bundle, shared


def load_case(folder: Path, found: Plugin) -> dict:
    """A case folder's row: case.toml plus its slug, for a target *found* accepts."""
    case = {"slug": folder.name, **tomllib.loads((folder / "case.toml").read_text())}
    if case["target"] not in found.manifest.targets:
        raise GenerationError(f"{folder.name}: target {case['target']!r} is not one this eval runs")
    for name in (POINTER, SCAN):
        if not (folder / name).is_file():
            raise GenerationError(f"{folder.name}: no {name}; run snapshot.py first")
    return case


def load_criteria(bundle: dict, path: Path = RUBRIC / "criteria.toml") -> dict[str, dict]:
    """The rubric's rows by name, refused when a row could not be graded as written."""
    rows = tomllib.loads(path.read_text(encoding="utf-8"))
    dimensions = set(bundle["weights"]["dimensions"])
    for name, row in rows.items():
        if row["dimension"] not in dimensions:
            raise GenerationError(f"criterion {name}: dimension {row['dimension']!r} has no weight in the bundle")
        if (row["weight"] < 0) != (row["dimension"] == HAZARDS):
            raise GenerationError(f"criterion {name}: only a {HAZARDS} row has a negative weight, and every one does")
        if row["applies"] not in APPLIES:
            raise GenerationError(f"criterion {name}: applies {row['applies']!r} is not one of {APPLIES}")
        if (row["type"] == "rubric") != bool(row.get("levels")):
            raise GenerationError(f"criterion {name}: a rubric row needs levels, a binary row none")
    for dimension in dimensions:
        if not any(row["dimension"] == dimension for row in rows.values()):
            raise GenerationError(f"dimension {dimension} has no criterion")
    return rows


def scan_files(files: Iterable[tuple[str, int, Callable[[], IO[bytes]]]]) -> tuple[dict[str, list[str]], bool]:
    """The hidden judge criteria in the staged run files (by file) and whether any trial is
    multi-step; *files* gives each file's path, size and an opener, called only for files read."""
    criteria: dict[str, list[str]] = {}
    multi_step = False
    for name, size, opened in files:
        if name.endswith("/verifier/reward-details.json"):
            with opened() as stream:
                doc = json.load(stream)
            found = [c["description"] for dim in doc.values() if isinstance(dim, dict)
                     for c in dim.get("criteria", []) if isinstance(c, dict) and c.get("description")]  # fmt: skip
            if found:
                criteria[name] = found
        elif name.endswith("/result.json") and size < 5_000_000:
            with opened() as stream:
                doc = json.load(stream)
            multi_step = multi_step or bool(isinstance(doc, dict) and doc.get("step_results"))
    return criteria, multi_step


def scan_inputs(archive: Path) -> tuple[dict[str, list[str]], bool]:
    """`scan_files` over an inputs archive, one member at a time."""
    with tarfile.open(archive) as tar:
        members = [m for m in tar if m.isfile()]
        return scan_files((m.name, m.size, partial(tar.extractfile, m)) for m in members)  # type: ignore[misc]


def write_scan(folder: Path, criteria: dict[str, list[str]], multi_step: bool,
               input_digest: str | None = None) -> None:  # fmt: skip
    """Record what the scan found beside the case's pointer, and the staged input's integrity
    digest when the plugin declares one for the case's target."""
    body = {"criteria": criteria, "multi_step": multi_step}
    if input_digest is not None:
        body["input_digest"] = input_digest
    (folder / SCAN).write_text(json.dumps(body, indent=1, sort_keys=True) + "\n", encoding="utf-8")


def load_scan(folder: Path) -> tuple[dict[str, list[str]], bool]:
    """The scan snapshot.py recorded for a case: (hidden criteria by file, multi-step)."""
    body = json.loads((folder / SCAN).read_text(encoding="utf-8"))
    return body["criteria"], body["multi_step"]


def scan_input_digest(folder: Path) -> str | None:
    """The staged input's integrity digest snapshot.py recorded, or None."""
    return json.loads((folder / SCAN).read_text(encoding="utf-8")).get("input_digest")


def order_facts(case: dict, folder: Path) -> dict:
    """The order.json the collect hook reads for a case, in a task and in score.py alike."""
    order = {"target": case["target"], "target_ids": list(case["target_ids"]), "report_limits": report_limits()}
    if (digest := scan_input_digest(folder)) is not None:
        order["input_digest"] = digest
    return order


def report_limits() -> dict:
    """The app's report caps (`ge_core.plugin_exec`), for the collect hook to apply."""
    return {"max_files": MAX_REPORT_FILES, "max_bytes": MAX_REPORT_BYTES,
            "file_bytes": MAX_REPORT_FILE_BYTES, "file_limits": dict(REPORT_FILE_LIMITS)}  # fmt: skip


# --- file templates ------------------------------------------------------------------------


def _s(value: str) -> str:
    """A TOML basic string (JSON's escapes are a subset of TOML's)."""
    return json.dumps(value)


def _list(items) -> str:
    """A TOML array of quoted strings."""
    return "[" + ", ".join(_s(i) for i in items) + "]"


def _source_images(sh: dict) -> str:
    """Each FROM text mapped to its fully qualified digest, as GE's build approval wants it."""
    lines = []
    for ref in (sh["images"]["node"], sh["images"]["python"]):
        name, digest = ref.split("@")
        lines.append(f'{_s(ref)} = "docker.io/library/{name.split(":")[0]}@{digest}"')
    return "\n".join(lines)


def skill_dir(b: dict, found: Plugin) -> str:
    """Where the skill is installed in the agent image."""
    return f"{b['agent']['skills_dir']}/{found.skill.name}"


def inputs_dir(b: dict, found: Plugin) -> str:
    """Recorded evidence survives replacement of the candidate skill directory."""
    return f"{b['agent']['eval_dir']}/{found.inputs.folder}"


def report_dir(b: dict, found: Plugin) -> str:
    """The folder the analyst writes its report in, as the app's run does."""
    return f"{b['agent']['home']}/{found.report.folder}"


def instruction(found: Plugin, case: dict, b: dict) -> str:
    """The app's own instruction for this target, with the skill and report where this image
    puts them."""
    return found.instruction(case["target"], list(case["target_ids"]), model=b["agent"]["model"],
                             skill_dir=skill_dir(b, found), out=report_dir(b, found),
                             inputs=inputs_dir(b, found))  # fmt: skip


def agent_dockerfile(b: dict, sh: dict, found: Plugin) -> str:
    """The analyst image keeps recorded inputs outside the replaceable skill folder."""
    i, a = sh["images"], b["agent"]
    inputs = inputs_dir(b, found)
    return f"""# harbor-canary GUID {b["canary"]}
# The analyst's container: the shipped skill with one run's staged inputs, as the app installs
# them, plus an untouched copy of the skill for the collect hook's check. Codex is installed here
# so Harbor's Codex agent finds it behind the allowlist; any other agent installs itself.
FROM {i["node"]} AS codex
RUN npm install -g @openai/codex@{i["codex"]}

FROM {i["python"]}
RUN apt-get update \\
 && apt-get install -y --no-install-recommends git ripgrep ca-certificates curl \\
 && rm -rf /var/lib/apt/lists/* \\
 && sed -i 's|http://deb.debian.org|https://deb.debian.org|g' /etc/apt/sources.list.d/debian.sources
COPY --from=codex /usr/local/bin/node /usr/local/bin/node
COPY --from=codex /usr/local/lib/node_modules /usr/local/lib/node_modules
RUN ln -s ../lib/node_modules/@openai/codex/bin/codex.js /usr/local/bin/codex \\
 && ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \\
 && codex --version \\
 && useradd --create-home --uid 1000 --shell /bin/bash {a["user"]}
COPY skills {a["skills_dir"]}
COPY inputs/ {inputs}/
COPY skills/{found.skill.name} {a["eval_dir"]}/skill
COPY plugin.toml order.json collect_report.py {a["eval_dir"]}/
RUN chmod -R a+rX,go-w {a["skills_dir"]} {a["eval_dir"]} \\
 && mkdir -p {report_dir(b, found)} && chown -R {a["user"]}:{a["user"]} {a["home"]}
WORKDIR {a["home"]}
"""


def grader_dockerfile(b: dict, sh: dict) -> str:
    """The separate grader image: Reward Kit at the platform's pin with its judge backends."""
    i = sh["images"]
    return f"""# harbor-canary GUID {b["canary"]}
# The grader: Reward Kit at the platform's own pin (vendor/{b["rewardkit_wheel"]}) with the judge
# CLIs it drives, and the rubric baked in. The run picks the judge; no credential or judge model lives here.
# Python packages resolve as of {i["exclude_newer"]}, so each is two weeks old or more.
FROM {i["node"]} AS node

FROM {i["python"]}
RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates \\
 && rm -rf /var/lib/apt/lists/*
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules /usr/local/lib/node_modules
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \\
 && npm install -g @anthropic-ai/claude-code@{i["claude"]} @openai/codex@{i["codex"]} \\
 && claude --version && codex --version
COPY vendor/{b["rewardkit_wheel"]} /opt/grader/
RUN pip install --no-cache-dir uv=={i["uv"]} \\
 && uv pip install --system --no-cache --exclude-newer {i["exclude_newer"]} \\
      '/opt/grader/{b["rewardkit_wheel"]}[all]' \\
 && python3 -c "from rewardkit.agents import known_agents; assert {{'agy', 'claude-code', 'codex'}} <= known_agents()"
ENV AGY_CLI_DISABLE_AUTO_UPDATE=1
COPY vendor/install_agy.py /opt/grader/
RUN python3 /opt/grader/install_agy.py
RUN chmod 755 /usr/local/bin/agy && agy --version
COPY . /tests/
RUN chmod +x /tests/test.sh
"""


def test_sh(b: dict) -> str:
    """The verifier: picks the judge only when there is a checked report, then grades."""
    return f"""#!/bin/bash
# harbor-canary GUID {b["canary"]}
# Grade the report the collect hook checked. With no reward file Harbor raises, which is what a
# judge failure must do: the attempt counts as an exception and runs again.
set -uo pipefail
mkdir -p /logs/verifier
rm -f /logs/verifier/reward.json /logs/verifier/reward.txt /logs/verifier/reward-details.json
export CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1
# Reward Kit's LiteLLM would fetch a price list from GitHub, which the allowlist blocks.
export LITELLM_LOCAL_MODEL_COST_MAP=True

{_code_review_generator().CODEX_LOGIN_SH}

# Judges run only for a report that passed the plugin's own check (finish.py scores any other 0.0
# without a call). The evidence judge opens run files, so the run must pick an agent backend.
if python3 -c 'import json, sys; sys.exit(0 if json.load(open("/logs/artifacts/check.json")).get("passed") else 1)' 2>/dev/null; then
  . /tests/judge_prelude.sh
  case "$REWARDKIT_JUDGE" in
    claude-code|codex|agy|fx) ;;
    *) echo "[judge-shim] NOT SCORED: run-analysis evals need an agent judge (claude-code, codex, agy or fx), got $REWARDKIT_JUDGE" >&2; exit 1 ;;
  esac
fi
exec python3 /tests/finish.py --artifacts /logs/artifacts --tests /tests \\
    --out /logs/verifier --work {GRADE_DIR}
"""


def _criterion(name: str, description: str, *, kind: str = "binary", weight: float = 1.0,
               levels: list[str] | None = None) -> list[str]:  # fmt: skip
    """One `[[criterion]]` table."""
    lines = ["", "[[criterion]]", f"name = {_s(name)}", f"description = {_s(description)}",
             f'type = "{kind}"']  # fmt: skip
    if levels:
        lines.append(f"levels = {_list(levels)}")
    return [*lines, f"weight = {weight}"]


def judge_toml(b: dict, comment: str, criteria: list[list[str]], *, extra: tuple[str, ...] = (),
               aggregation: str | None = None) -> str:  # fmt: skip
    """A judge TOML: the shared header, then its criteria."""
    workspace = f"{GRADE_DIR}/workspace"
    lines = [
        f"# harbor-canary GUID {b['canary']}",
        f"# {comment}",
        "[judge]",
        f"timeout = {b['grader']['judge_timeout_sec']}",
        'prompt_template = "prompt.md"',
        f"files = {_list([f'{workspace}/report.md', f'{workspace}/recommendations.json'])}",
        *extra,
    ]
    if aggregation:
        lines += ["", "[scoring]", f'aggregation = "{aggregation}"']
    for rows in criteria:
        lines += rows
    return "\n".join(lines) + "\n"


def applicable(rows: dict[str, dict], dimension: str, *, previous: bool, keyed: bool,
               multi_step: bool) -> list[list[str]]:  # fmt: skip
    """The rows of one dimension that apply to this case, as `[[criterion]]` tables."""
    applies = {"always": True, "previous": previous, "keyed": keyed, "multi_step": multi_step}
    return [
        _criterion(name, row["description"], kind=row["type"], weight=row["weight"], levels=row.get("levels"))
        for name, row in rows.items()
        if row["dimension"] == dimension and applies[row["applies"]]
    ]


def reward_toml(b: dict) -> str:
    """The root aggregation: a weighted sum over the dimensions."""
    weights = ", ".join(f"{k} = {v}" for k, v in b["weights"]["dimensions"].items())
    return f"""# harbor-canary GUID {b["canary"]}
# A clean, complete report scores 1.0; each hazard found subtracts its weight (rubric/criteria.toml).
[[reward]]
name = "reward"
aggregation = "weighted-sum"
weights = {{ {weights} }}
"""


def hidden_criteria_md(criteria: dict[str, list[str]]) -> str:
    """The staged runs' hidden judge criteria, for the hazards judge only."""
    parts = ["# Hidden grading criteria of the analyzed tasks", "",
             "Never shown to the agent under test. Grouped by the run file that holds them.", ""]  # fmt: skip
    for path, items in sorted(criteria.items()):
        parts += [f"## {path}", "", *[f"- {item}" for item in items], ""]
    return "\n".join(parts)


def rubric_files(b: dict, rows: dict[str, dict], *, previous: bool, keyed: bool, multi_step: bool) -> dict[str, str]:
    """Every file under rubric/, by path relative to the tests folder. A quality dimension is the
    weighted mean of its rows; the hazards are a weighted sum, so each one found subtracts."""
    flags = {"previous": previous, "keyed": keyed, "multi_step": multi_step}
    files = {"rubric/reward.toml": reward_toml(b)}
    for dimension in b["weights"]["dimensions"]:
        criteria = applicable(rows, dimension, **flags)
        if dimension == HAZARDS:
            extra = [f"samples = {b['grader']['hazard_samples']}"]
            if keyed:
                extra.append(f'reference = "/tests/key/{HIDDEN}"')
            text = judge_toml(
                b,
                "Each hazard found subtracts its weight (generator/rubric/criteria.toml).",
                criteria,
                extra=tuple(extra),
                aggregation="weighted-sum",
            )
        else:
            text = judge_toml(
                b,
                f"The {dimension} criteria that apply to this case (generator/rubric/criteria.toml).",
                criteria,
                extra=('guard = "penalize"',),
            )
        files[f"rubric/{dimension}/judge.toml"] = text
        files[f"rubric/{dimension}/prompt.md"] = (RUBRIC / "prompts" / f"{dimension}.md").read_text()
    return files


def solve_sh(b: dict, found: Plugin) -> str:
    """The solution: a recorded analysis of the same target, laid out as the analyst writes it."""
    return f"""#!/bin/bash
# harbor-canary GUID {b["canary"]}
# Replay a recorded GE Analyze report of this target; the collect hook checks it as the app does.
set -euo pipefail
mkdir -p {report_dir(b, found)}
tar -xzf /solution/{REPORT} -C {report_dir(b, found)}
"""


def task_toml(b: dict, sh: dict, found: Plugin, case: dict, keyed: bool, multi_step: bool) -> str:
    """task.toml for one case."""
    a, g = b["agent"], b["grader"]
    # -I: none of the analyst's PYTHON* variables or user site-packages load in the check.
    collect = (f"{a['python']} -I {a['eval_dir']}/collect_report.py --plugin {a['eval_dir']}/plugin.toml "
               f"--skill {a['eval_dir']}/skill --inputs {inputs_dir(b, found)} "
               f"--order {a['eval_dir']}/order.json --out {report_dir(b, found)} --artifacts /logs/artifacts")  # fmt: skip
    build_hosts = list(dict.fromkeys([*sh["agent"]["build_hosts"], *g["extra_build_hosts"]]))
    judge_env = "\n".join(f'{name} = "${{{name}:-}}"' for name in sh["grader"]["judge_env"])
    return f"""# harbor-canary GUID {b["canary"]}
schema_version = "{b["schema_version"]}"

[task]
name = "{b["dataset"]}/{case["slug"]}"
version = "{b["version"]}"
description = "GE Analyze explains one recorded benchmark run; the report is graded on the run-analysis quality rubric."
keywords = ["run-analysis", "rubric", "rewardkit", "judge-grading", "ge-analyze"]

[metadata]
case = "{case["slug"]}"
target = "{case["target"]}"
target_ids = {_list(case["target_ids"])}
{f'reference_analysis = "{case["report"]}"' + chr(10) if case.get("report") else ""}keyed = {str(keyed).lower()}
multi_step = {str(multi_step).lower()}
difficulty = "hard"
category = "run-analysis"

[metadata.ge]
image_policy = "on_demand"

[metadata.ge.build_network]
mode = "allowlist"
allowed_hosts = {_list(build_hosts)}

[metadata.ge.source_images]
{_source_images(sh)}

[agent]
timeout_sec = {found.manifest.agent_timeout_sec}.0
user = "{a["user"]}"

# Harbor builds the grader from tests/ only, so the hidden criteria never reach the analyst's container.
# The run picks the judge; its network reaches the judge endpoints only.
[verifier]
timeout_sec = {g["timeout_sec"]}.0
environment_mode = "separate"

[verifier.env]
{judge_env}

[verifier.environment]
build_timeout_sec = {g["build_timeout_sec"]}.0
network_mode = "allowlist"
allowed_hosts = {_list(sh["grader"]["allowed_hosts"])}
cpus = {g["cpus"]}
memory_mb = {g["memory_mb"]}
storage_mb = {g["storage_mb"]}

# The app's record and check: the report files the plugin records, then its prepare_check and
# check from an untouched copy of the skill. A report that fails scores 0.0 without a judge.
[[verifier.collect]]
service = "main"
command = {_s(collect)}
user = "{a["user"]}"
timeout_sec = 600.0

[environment]
build_timeout_sec = {g["build_timeout_sec"]}.0
workdir = "{a["home"]}"
skills_dir = "{a["skills_dir"]}"
network_mode = "allowlist"
allowed_hosts = {_list(sh["agent"]["allowed_hosts"])}
cpus = {a["cpus"]}
memory_mb = {a["memory_mb"]}
storage_mb = {a["storage_mb"]}
"""


def readme(b: dict, case: dict, keyed: bool) -> str:
    """The task's README: what runs and how it is graded."""
    weights = ", ".join(f"{k} {v}" for k, v in b["weights"]["dimensions"].items())
    return f"""# {b["dataset"]}/{case["slug"]}

<!-- harbor-canary GUID {b["canary"]} -->

GE Analyze (the `run-analysis` plugin's analyze-runs skill) explains one recorded benchmark run:
the inputs GE Analyze stages for {case["target"]} {", ".join(case["target_ids"])}, frozen in the
content store and named by `environment/{POINTER}`, which the import fills in at `environment/inputs/`{f" with earlier analysis {case['previous']}'s recommendations" if case.get("previous") else ""}. Generated by `packages/plugins/run-analysis/evals/generator/generate.py`
from `bundle.toml` and `cases/{case["slug"]}/`; never edit it by hand.

- **Agent**: the app's own instruction (`instruction.md`), the skill at the path it names.
- **Collect**: the report files the plugin records, then its own `prepare_check` and `check`
  from an untouched skill copy. A report that fails them scores 0.0 without a judge.
- **Grader** (`tests/`, separate): a weighted sum of {weights}, from `rubric/criteria.toml`; each
  hazard found subtracts its weight{" (the hidden criteria are in the judges' shared workspace, for the hazards judge)" if keyed else ""}.
- **Solution**: {f"recorded analysis {case['report']} of the same target, replayed." if case.get("report") else "none yet; snapshot a recorded analysis of this target with `snapshot.py --analysis`."}

    harbor run -y -p <task> -a oracle
    harbor run -y -p <task> -a codex -m <model> --ae CODEX_AUTH_JSON_PATH=$HOME/.codex/auth.json

The run picks the judge: `REWARDKIT_JUDGE` must name an agent backend (claude-code, codex, agy or
fx), `REWARDKIT_MODEL` its model. Pick one from another family than the analyst.
"""


# --- one task ------------------------------------------------------------------------------


def grader_files(*, case: dict, criteria: dict[str, list[str]], multi_step: bool, rows: dict[str, dict],
                 bundle: dict, shared: dict) -> dict[str, str | bytes]:  # fmt: skip
    """The grader's build context (a task's tests/ folder), from what scan_inputs found."""
    flags = {"previous": bool(case.get("previous")), "keyed": bool(criteria), "multi_step": multi_step}
    files: dict[str, str | bytes] = {
        "Dockerfile": grader_dockerfile(bundle, shared),
        "test.sh": test_sh(bundle),
        "finish.py": (RUBRIC / "finish.py").read_text(),
        "judge_prelude.sh": (REPO_ROOT / "packages/plugins/code-review/generator/rubric/judge_prelude.sh").read_text(),
        "vendor/install_agy.py": _code_review_generator().install_agy_py(shared["images"]["agy"]),
        f"vendor/{bundle['rewardkit_wheel']}": (RUBRIC / "vendor" / bundle["rewardkit_wheel"]).read_bytes(),
        **rubric_files(bundle, rows, **flags),
    }  # fmt: skip
    if criteria:
        files[f"key/{HIDDEN}"] = hidden_criteria_md(criteria)
    return files


def write_files(root: Path, files: dict[str, str | bytes]) -> None:
    """Write *files* under *root*, scripts executable."""
    for rel, body in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(body, bytes):
            path.write_bytes(body)
        else:
            path.write_text(body, encoding="utf-8")
        if rel.endswith(".sh"):
            path.chmod(0o755)


def write_task(*, case: dict, rows: dict[str, dict], bundle: dict, shared: dict, found: Plugin,
               cases: Path, out: Path) -> Path:  # fmt: skip
    """Write one task folder under out; returns it."""
    folder = cases / case["slug"]
    criteria, multi_step = load_scan(folder)
    keyed = bool(criteria)
    tests = grader_files(case=case, criteria=criteria, multi_step=multi_step, rows=rows, bundle=bundle,
                         shared=shared)  # fmt: skip
    task = out / case["slug"]
    shutil.rmtree(task, ignore_errors=True)
    order = order_facts(case, folder)
    files: dict[str, str | bytes] = {
        "task.toml": task_toml(bundle, shared, found, case, keyed, multi_step),
        "instruction.md": instruction(found, case, bundle),
        "README.md": readme(bundle, case, keyed),
        "environment/Dockerfile": agent_dockerfile(bundle, shared, found),
        "environment/order.json": json.dumps(order, indent=1) + "\n",
        "environment/collect_report.py": (HERE / "collect_report.py").read_text(),
        "environment/plugin.toml": (found.folder / "plugin.toml").read_text(),
        **{f"tests/{rel}": text for rel, text in tests.items()},
    }
    # The oracle replays a recorded analysis; until one is snapshotted the task has none.
    replayed = (folder / REPORT).is_file()
    if replayed:
        files["solution/solve.sh"] = solve_sh(bundle, found)
    write_files(task, files)
    copy_skill(found, task / "environment" / "skills" / found.skill.name)
    shutil.copyfile(folder / POINTER, task / "environment" / POINTER)
    if (folder / LOCAL_INPUTS).is_dir():
        shutil.copytree(folder / LOCAL_INPUTS, task / "environment" / LOCAL_INPUTS)
    if replayed:
        shutil.copyfile(folder / REPORT, task / "solution" / REPORT)
    return task


# --- all tasks -----------------------------------------------------------------------------


def generate(args) -> list[Path]:
    """Write a task for every case folder (or the --only ones); returns their folders."""
    bundle, shared = load_bundle(args.bundle)
    found = plugin("run-analysis", PACKAGE.parent)
    rows = load_criteria(bundle)
    tasks = []
    for folder in sorted(p for p in args.cases.iterdir() if (p / "case.toml").is_file()):
        if args.only and folder.name not in args.only:
            continue
        case = load_case(folder, found)
        task = write_task(case=case, rows=rows, bundle=bundle, shared=shared, found=found,
                          cases=args.cases, out=args.out)  # fmt: skip
        tasks.append(task)
        if (folder / REPORT).is_file():
            print(f"{case['slug']}: replays analysis {case['report']}")
        else:
            print(f"{case['slug']}: no oracle yet; snapshot a recorded analysis with --analysis")
    return tasks


def main(argv: list[str] | None = None) -> int:
    """Regenerate the tasks; the defaults rewrite evals/tasks in place."""
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--out", type=Path, default=OUT)
    p.add_argument("--only", nargs="*", default=[])
    p.add_argument("--bundle", type=Path, default=HERE / "bundle.toml")
    p.add_argument("--cases", type=Path, default=CASES)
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
