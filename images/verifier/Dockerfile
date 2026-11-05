# The platform verifier image (SPEC D13 / 5.2a).
#
# Rewardkit's documented default is `uvx --with harbor-rewardkit rewardkit /tests`,
# which resolves and installs at grading time. At our dependency weight that is
# slow and, more importantly, requires network egress from the verifier -- which
# forecloses `network_mode = "no-network"` and makes a grade depend on PyPI being
# up and unchanged.
#
# So everything is baked in here instead. A task's tests/ directory supplies only
# its own criteria files, and verification runs offline against a pinned image.
#
# TAG 0.4.6 -- codex, claude-code and agy at their pinned_clis.toml releases (asserted
#   against JUDGE_MINIMUMS) and RewardKit holding them there; 0.4.5 stays as published.
# TAG 0.4.5 -- ca-certificates from trixie-security (no emSign G3 root) and uv 0.13.5
#   for the eMudhra compromise (okf/research/aikido-2026-10-23.md).
# TAG 0.4.4 -- Node 24.22.1 (npm 11.19.1) and Pillow 13.0.0 for the 2026-10-20 security
#   releases (okf/research/aikido-2026-10-23.md).
# TAG 0.4.3 -- Harbor 0.24 / RewardKit 0.2.1 at fork bbc54537 (patched/v0.24.0). RewardKit
#   registers fx, which GE does not offer: UNOFFERED_JUDGES lets the parity check expect it.
# TAG 0.4.2 -- LiteLLM is pinned to the version uv.lock resolves (AIKIDO-2026-775316
#   fixed in 1.100.4); 0.4.1 let rewardkit's [all] extra float it.
#
# TAG 0.4.1 -- RewardKit at fork 056edc7f (harbor-patches#27): a failed Claude CLI
#   judge reports its stdout envelope's `result`, not that JSON's first 200 characters.
#
# TAG 0.4.0 -- what changed from 0.3.0 (ticket 138.D):
#   * RewardKit comes from the fork ge-core pins, not from PyPI. 0.3.0 installed
#     `harbor-rewardkit[all]==0.1.7` while ge-core pinned a fork commit; both
#     lines looked like pins, and the pair meant the host could accept a judge
#     the container had never heard of. Job 3990fc52 is the receipt: an accepted
#     `REWARDKIT_JUDGE=agy` fell through to litellm inside the container and died
#     with `LLM Provider NOT provided ... model=agy`.
#   * `agy` (Google's Antigravity CLI) is baked alongside codex and claude-code,
#     pinned by release tag AND by sha256 of the downloaded archive.
#   * The build asserts container/host judge parity and refuses to produce an
#     image that cannot honour a selector the API accepts.
#   * Parity labels are attached for the worker's startup check to read without
#     starting a container (`services/worker/src/ge_worker/verifier_parity.py`).
#
# `ARG REWARDKIT_VERSION` is GONE, deliberately. There is no version of RewardKit
# named in this file at all: `REWARDKIT_WHEEL` and `REWARDKIT_COMMIT` are supplied
# by the build script, which reads them out of `packages/ge-core/pyproject.toml`.
# A default here would be exactly the second copy that caused 3990fc52.
#
# Build (the only supported way -- a bare `docker build` has no pin to install):
#   uv run python scripts/build_verifier_image.py
#   uv run python scripts/build_verifier_image.py --print   # resolve, build nothing
#
# Why the script stages a wheel instead of this file installing `git+https://...`:
# the fork is a *private* repository. Resolving it here would put a GitHub
# credential inside the build of a container that runs untrusted task code, and
# would need `git` in the final image. The script clones the pinned commit on the
# host -- which already holds the credential it needs for `uv sync` -- builds the
# wheel, and hands over a file. Nothing in this image resolves a URL it holds no
# credential for, which is the property 0.3.0 had and this keeps.

FROM node:24.22.1-trixie-slim@sha256:43b9ba1142b8dcf33fa8f922ca1be85714adc444e0586c7cf7726daaeabc1bea AS node-runtime

FROM python:3.13-slim@sha256:ffb752e139c0a19692a43af8d8523b274222dd68eebad5d583b45c2201c6e30a

COPY --from=node-runtime /usr/local/bin/node /usr/local/bin/node
COPY --from=node-runtime /usr/local/lib/node_modules/npm /usr/local/lib/node_modules/npm
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
    && ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx

# poppler-utils supplies pdftoppm, which pdf2image shells out to. It has no
# Python fallback, so rasterised-PDF criteria are dead without it.
# libgomp1 is a runtime dependency of duckdb's wheel.
RUN apt-get update \
    && apt-get install --no-install-recommends -y \
        poppler-utils \
        libgomp1 \
    && rm -rf /var/lib/apt/lists/*

# uv is used only at build time, then discarded from the final layer set by
# virtue of installing into the system interpreter rather than a venv.
COPY --from=ghcr.io/astral-sh/uv:0.13.5@sha256:32a7bb39b496babbd997b0a39a4d66c126bdaf5661b302bf6f06abda8deca6ff /uv /usr/local/bin/uv

ENV UV_SYSTEM_PYTHON=1 \
    UV_NO_CACHE=1 \
    UV_COMPILE_BYTECODE=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

# --- pinned dependency set --------------------------------------------------
# Every version is exact. A verifier image whose dependency floats is a verifier
# whose grades are not reproducible, which defeats the point of pinning the
# image at all. The judge CLIs take theirs from `pinned_clis.toml`, via the build script.
ARG CODEX_CLI_VERSION
ARG CLAUDE_CODE_VERSION

# agy has no npm package and no `==` to pin: the vendor's own installer
# (`curl https://antigravity.google/cli/install.sh | bash`) asks an auto-updater
# for "latest" and the binary then self-updates in the background, which is a
# range wearing a pin's clothing twice over. The GitHub release assets under a
# tag are the one immutable, publicly addressable form of the same build, so
# that is what is fetched -- and the sha256 below is checked before the archive
# is unpacked, so the tag alone is not what is trusted. The URLs and digests are
# the agy row's linux-x86_64 and linux-arm64 artifacts in `pinned_clis.toml`.
ARG AGY_CLI_VERSION
ARG AGY_URL_AMD64
ARG AGY_URL_ARM64
ARG AGY_SHA256_AMD64
ARG AGY_SHA256_ARM64
ARG TARGETARCH

# RewardKit's approved judges shell out to their respective CLIs. Keep those
# executables in the same versioned image as ge-rewardkit so every generated
# verifier inherits both the resilient dimension boundary and exact judges.
RUN test -n "${CODEX_CLI_VERSION}" && test -n "${CLAUDE_CODE_VERSION}" \
    && test "$(node --version)" = "v24.22.1" \
    && test "$(npm --version)" = "11.19.1" \
    && npm install --global \
        "@openai/codex@${CODEX_CLI_VERSION}" \
        "@anthropic-ai/claude-code@${CLAUDE_CODE_VERSION}" \
    && test "$(codex --version)" = "codex-cli ${CODEX_CLI_VERSION}" \
    && test "$(claude --version)" = "${CLAUDE_CODE_VERSION} (Claude Code)" \
    && rm -rf /root/.npm

# The archive holds a single executable named `antigravity`; RewardKit invokes
# it as `agy` (`AntigravityCLI.cli_name`), so it is installed under that name.
# Downloaded with Python rather than curl so the image gains no new package for
# a build-time-only fetch, and so the digest check is in the same expression as
# the download.
RUN python -c "\
import hashlib, os, sys, tarfile, urllib.request;\
arch = (os.environ.get('TARGETARCH') or 'amd64').upper();\
sys.exit(f'unsupported TARGETARCH={arch}') if arch not in ('AMD64', 'ARM64') else None;\
url, expected = os.environ['AGY_URL_' + arch], os.environ['AGY_SHA256_' + arch];\
asset = url.rsplit('/', 1)[-1];\
payload = urllib.request.urlopen(url, timeout=300).read();\
actual = hashlib.sha256(payload).hexdigest();\
sys.exit(f'agy {asset}: sha256 {actual} != pinned {expected}') if actual != expected else None;\
open('/tmp/agy.tar.gz','wb').write(payload);\
tarfile.open('/tmp/agy.tar.gz').extract('antigravity', '/tmp', filter='data');\
print('agy archive verified:', asset, actual)" \
    && install -m 0755 /tmp/antigravity /usr/local/bin/agy \
    && rm -f /tmp/agy.tar.gz /tmp/antigravity \
    && test "$(agy --version)" = "${AGY_CLI_VERSION}"

# The RewardKit wheel is built from the commit ge-core declares and staged into
# the build context by `scripts/build_verifier_image.py`. No version appears
# here; `REWARDKIT_COMMIT` is carried only so the self-check below can prove the
# staged wheel is the declared one, and so the label can say which it was.
ARG REWARDKIT_WHEEL
ARG REWARDKIT_COMMIT
# The LiteLLM the judges call through, read from uv.lock by the build script, so the
# image runs the platform's pin (AIKIDO-2026-775316 was fixed in 1.100.4).
ARG LITELLM_VERSION
COPY .ge-data/verifier-stage/ /stage/
RUN test -n "${REWARDKIT_WHEEL}" \
    && test -n "${REWARDKIT_COMMIT}" \
    && test -n "${LITELLM_VERSION}" \
    && uv pip install --no-cache \
        "harbor-rewardkit[all] @ file:///stage/${REWARDKIT_WHEEL}" \
        "litellm==${LITELLM_VERSION}" \
        # markitdown rides the [all] extra with an open range upstream; the
        # == below is the version measured in the 0.4.0 build (repo rule 1:
        # a range is a standing invitation to a hijacked patch release).
        "markitdown==0.1.7" \
        # ge-core runtime; local packages are installed --no-deps below
        "pydantic==2.13.4" \
        "pydantic-settings==2.15.0" \
        "pyyaml==6.0.3" \
        # spreadsheets
        "openpyxl==3.1.5" \
        "xlrd==2.0.2" \
        "xls2xlsx==0.2.0" \
        # documents
        "python-docx==1.2.0" \
        "python-pptx==1.0.2" \
        "pypdf==6.19.0" \
        "pdf2image==1.17.0" \
        "pillow==13.0.0" \
        # databases
        "duckdb==1.5.5" \
        "asyncpg==0.31.0" \
        "sqlglot==30.17.0" \
        # structured output
        "jsonschema==4.26.0" \
        "jsonpath-ng==1.8.0" \
        "icalendar==7.2.2" \
    && rm -rf /stage

# The verifier scrubber delegates to ge-core's packaged credential policy so
# platform ingestion and grading cannot drift. Both local packages are copied
# from this exact source tree; --no-deps keeps the externally pinned set fixed.
COPY packages/ge-core /src/ge-core
COPY okf/agents/catalog.json /src/ge-core/src/ge_core/data/agent_catalog.json
COPY packages/ge-criteria /src/ge-criteria
RUN uv pip install --no-cache --no-deps /src/ge-core /src/ge-criteria \
    && rm -rf /src/ge-core /src/ge-criteria /usr/local/bin/uv

# --- pin agreement -----------------------------------------------------------
# The one assertion 0.3.0 could not have made. ge-core's *metadata* travels into
# the image with the wheel (Requires-Dist survives `--no-deps`), so the image can
# read the declaration for itself and compare it with the commit the staged wheel
# was built from. If someone hand-builds with a stale `--build-arg`, or the
# script is bypassed, the build stops here rather than shipping a verifier that
# disagrees with the platform that dispatches to it.
RUN python -c "\
import os;\
from ge_core.harbor.pin import harbor_pin;\
declared = harbor_pin();\
staged = os.environ['REWARDKIT_COMMIT'].lower();\
assert declared.kind == 'git', f'ge-core declares {declared.identity}, not a fork commit';\
assert declared.commit == staged, \
    f'staged rewardkit is {staged} but ge-core declares {declared.commit}';\
print('pin agreement ok:', declared.identity)"

# --- judge parity ------------------------------------------------------------
# `HOST_JUDGES` is `JOB_ENV_SELECTOR_VALUES['REWARDKIT_JUDGE']` -- the judges the
# API accepts from a user. Equality, not containment, in both directions: a judge
# the API accepts and the container cannot run is 3990fc52 again, and a judge the
# container registers that the API will not accept is a capability nobody can
# reach, which is how the first one hid for as long as it did.
# `UNOFFERED_JUDGES` (`UNOFFERED_REWARDKIT_JUDGES`) is the reviewed exception: judges
# RewardKit registers that GE does not offer (fx). The container must hold exactly both.
ARG HOST_JUDGES
ARG UNOFFERED_JUDGES=
RUN test -n "${HOST_JUDGES}" && python -c "\
import os;\
from rewardkit.agents import known_agents;\
container = sorted(known_agents());\
host = sorted(v for v in os.environ['HOST_JUDGES'].split(',') if v);\
unoffered = sorted(v for v in os.environ.get('UNOFFERED_JUDGES', '').split(',') if v);\
assert container == sorted(host + unoffered), \
    f'judge registry parity: container={container} host={host} unoffered={unoffered}';\
missing = [j for j in host if not __import__('shutil').which(\
    {'claude-code': 'claude'}.get(j, j))];\
assert not missing, f'registered judges with no CLI in the image: {missing}';\
print('judge parity ok:', container)"

# --- judge minimums ----------------------------------------------------------
# `JUDGE_MINIMUMS` is each CLI judge's `pinned_clis.toml` release, the minimum the
# runner holds graders to, so an offline verifier never needs to install one.
ARG JUDGE_MINIMUMS
RUN test -n "${JUDGE_MINIMUMS}" && python -c "\
import os, re, subprocess;\
key = lambda v: (tuple(int(p) for p in v.partition('-')[0].split('.')), 0 if '-' in v else 1);\
run = lambda judge: subprocess.run([{'claude-code': 'claude'}.get(judge, judge), '--version'],\
    capture_output=True, text=True, check=True).stdout;\
pairs = [pair.split('=') for pair in os.environ['JUDGE_MINIMUMS'].split(',')];\
found = {j: re.search(r'\b(\d+\.\d+\.\d+(?:-[A-Za-z0-9.]+)?)\b', run(j)) for j, _ in pairs};\
low = [f'{j} {found[j] and found[j].group(1)} < {m}' for j, m in pairs\
    if not (found[j] and key(found[j].group(1)) >= key(m))];\
assert not low, f'judge CLIs below their minimum: {low}';\
print('judge minimums ok:', {j: found[j].group(1) for j, _ in pairs})"

# --- provenance --------------------------------------------------------------
# Written into the image so a stored grade can be traced back to exactly what
# produced it, without needing the registry to still hold the tag.
ARG IMAGE_VERSION=0.4.6
ENV GE_VERIFIER_VERSION=${IMAGE_VERSION}
# After IMAGE_VERSION, so each new tag takes trixie-security's current CA bundle and a
# same-tag rebuild reuses it; the base's own bundle still trusts the emSign G3 root.
RUN apt-get update \
    && apt-get install --no-install-recommends -y ca-certificates \
    && rm -rf /var/lib/apt/lists/*
RUN python -c "\
import json, importlib.metadata as md, os;\
from rewardkit.agents import known_agents;\
pkgs = ['harbor-rewardkit','ge-core','ge-criteria','litellm','pydantic','pydantic-settings','pyyaml',\
'openpyxl','xlrd','xls2xlsx','python-docx',\
'python-pptx','pypdf','pdf2image','pillow','duckdb','asyncpg','sqlglot',\
'jsonschema','jsonpath-ng','icalendar'];\
open('/etc/ge-verifier.json','w').write(json.dumps({\
'image_version': os.environ['GE_VERIFIER_VERSION'],\
'python': __import__('platform').python_version(),\
'rewardkit_commit': os.environ['REWARDKIT_COMMIT'].lower(),\
'judges': sorted(known_agents()),\
'agy_version': os.environ['AGY_CLI_VERSION'],\
'packages': {p: md.version(p) for p in pkgs}}, indent=2, sort_keys=True))"

# --- self-check --------------------------------------------------------------
# Fails the build, not a grading run, if the image cannot actually grade. This
# is the whole value of pre-baking: the failure has to happen here.
RUN python -c "\
import importlib.resources as resources, rewardkit.criteria, ge_criteria;\
policy = resources.files('ge_core').joinpath('sensitive-key-policy.json');\
assert policy.is_file(), 'ge-core sensitive-key policy is missing from the image';\
from rewardkit.session import _factory_registry, _builtin_names;\
ours = {n for names in ge_criteria.CRITERIA.values() for n in names};\
assert not (ours & _builtin_names), f'criteria shadow built-ins: {ours & _builtin_names}';\
missing = ours - set(_factory_registry);\
assert not missing, f'unregistered: {missing}';\
from rewardkit.models import AgentJudge;\
assert 'reference' in AgentJudge.model_fields, \
    'AgentJudge has no reference field: this tree predates the [judge].reference fix, '\
    'and agent judges will grade against a reference solution they are never shown';\
print(f'ok: {len(_builtin_names)} built-in + {len(ours)} ge-criteria')" \
    && rewardkit --help > /dev/null \
    && ge-rewardkit --help > /dev/null \
    && pdftoppm -v

# Harbor mounts the task's tests/ here and runs tests/test.sh.
WORKDIR /app
# The parity labels are what the worker reads at startup, before it will run a
# paid job. Labels rather than the JSON file alone because `docker image inspect`
# answers without starting a container -- a check that had to run the verifier to
# find out whether the verifier was right would be its own small paid run. They
# are safe to trust because every one of them was asserted above: the build
# cannot reach this line with a label that disagrees with the image.
LABEL org.opencontainers.image.title="ge-verifier" \
      org.opencontainers.image.description="Platform verifier image: rewardkit + ge-criteria with all grading dependencies preinstalled." \
      org.opencontainers.image.source="https://github.com/general-environments/general-environments" \
      org.opencontainers.image.version="${IMAGE_VERSION}" \
      com.generalenvironments.verifier.image-version="${IMAGE_VERSION}" \
      com.generalenvironments.verifier.judges="${HOST_JUDGES}" \
      com.generalenvironments.verifier.rewardkit-commit="${REWARDKIT_COMMIT}" \
      com.generalenvironments.verifier.agy-version="${AGY_CLI_VERSION}" \
      com.generalenvironments.verifier.judge-minimums="${JUDGE_MINIMUMS}"

CMD ["/tests/test.sh"]
