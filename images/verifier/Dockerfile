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
# Build:
#   docker build -t ge-verifier:0.1.0 -f images/verifier/Dockerfile .
#   (context is the repo root -- the build copies packages/ge-criteria)

FROM python:3.12-slim-bookworm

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
COPY --from=ghcr.io/astral-sh/uv:0.11.32 /uv /usr/local/bin/uv

ENV UV_SYSTEM_PYTHON=1 \
    UV_NO_CACHE=1 \
    UV_COMPILE_BYTECODE=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

# --- pinned dependency set --------------------------------------------------
# Every version is exact. A verifier image whose dependency floats is a verifier
# whose grades are not reproducible, which defeats the point of pinning the
# image at all. Bump these deliberately and ship a new image tag.
ARG REWARDKIT_VERSION=0.1.7

RUN uv pip install --no-cache \
        "harbor-rewardkit[all]==${REWARDKIT_VERSION}" \
        # spreadsheets
        "openpyxl==3.1.5" \
        "xlrd==2.0.2" \
        "xls2xlsx==0.2.0" \
        # documents
        "python-docx==1.2.0" \
        "python-pptx==1.0.2" \
        "pypdf==6.16.1" \
        "pdf2image==1.17.0" \
        "pillow==12.3.0" \
        # databases
        "duckdb==1.4.4" \
        "asyncpg==0.31.0" \
        "sqlglot==30.17.0" \
        # structured output
        "jsonschema==4.26.0" \
        "jsonpath-ng==1.7.0" \
        "icalendar==7.0.1"

# ge-criteria last and with --no-deps: everything it needs is pinned above, and
# resolving it again here would let a transitive bound silently move a pin.
COPY packages/ge-criteria /src/ge-criteria
RUN uv pip install --no-cache --no-deps /src/ge-criteria \
    && rm -rf /src/ge-criteria /usr/local/bin/uv

# --- provenance --------------------------------------------------------------
# Written into the image so a stored grade can be traced back to exactly what
# produced it, without needing the registry to still hold the tag.
ARG IMAGE_VERSION=0.1.0
ENV GE_VERIFIER_VERSION=${IMAGE_VERSION}
RUN python -c "\
import json, importlib.metadata as md, os;\
pkgs = ['harbor-rewardkit','ge-criteria','openpyxl','xlrd','xls2xlsx','python-docx',\
'python-pptx','pypdf','pdf2image','pillow','duckdb','asyncpg','sqlglot',\
'jsonschema','jsonpath-ng','icalendar'];\
open('/etc/ge-verifier.json','w').write(json.dumps({\
'image_version': os.environ['GE_VERIFIER_VERSION'],\
'python': __import__('platform').python_version(),\
'packages': {p: md.version(p) for p in pkgs}}, indent=2, sort_keys=True))"

# --- self-check --------------------------------------------------------------
# Fails the build, not a grading run, if the image cannot actually grade. This
# is the whole value of pre-baking: the failure has to happen here.
RUN python -c "\
import rewardkit.criteria, ge_criteria;\
from rewardkit.session import _factory_registry, _builtin_names;\
ours = {n for names in ge_criteria.CRITERIA.values() for n in names};\
assert not (ours & _builtin_names), f'criteria shadow built-ins: {ours & _builtin_names}';\
missing = ours - set(_factory_registry);\
assert not missing, f'unregistered: {missing}';\
print(f'ok: {len(_builtin_names)} built-in + {len(ours)} ge-criteria')" \
    && rewardkit --help > /dev/null \
    && pdftoppm -v

# Harbor mounts the task's tests/ here and runs tests/test.sh.
WORKDIR /app
LABEL org.opencontainers.image.title="ge-verifier" \
      org.opencontainers.image.description="Platform verifier image: rewardkit + ge-criteria with all grading dependencies preinstalled." \
      org.opencontainers.image.source="https://github.com/general-environments/general-environments"

CMD ["rewardkit", "/tests"]
