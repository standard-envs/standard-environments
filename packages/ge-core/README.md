# ge-core

The shared contracts. Every other package and service imports this one, so
changes here are expensive — precision matters more than volume.

```
src/ge_core/
├── ports/      protocols application code depends on
├── models/     domain entities (SPEC §7.1 categories A, B, C)
├── adapters/   concrete implementations: local, plus GCS, KMS, GCP Batch and Cloud Run
└── config.py   the local ↔ cloud switch
```

## The rule

Application code depends on `ports` and `models`. It never imports an adapter.
`adapters/factory.py` is the single wiring point — the only module allowed to
name a concrete class.

```python
from ge_core.adapters import build_services

services = build_services()  # reads Settings; local defaults need no env
bundle = await services.storage.put_dir(task_dir)
```

## Storage categories (SPEC §7.1)

| Category | Who owns it | How it is stored | Here |
|---|---|---|---|
| A | Harbor authors, we receive | validated JSON in `jsonb` + promoted columns | `models/trial.py` |
| B | we author and mutate | ordinary columns, FKs, enums; JSON for a document stored whole | `models/{user,review,grading,catalog,market}.py` |
| C | task bundle content | object storage, content-addressed | `models/task.py` (index row only) |

The heuristic: jsonb for a validated document stored and read whole, ours or from
outside; columns for anything SQL filters, constrains, or joins on.

## Local defaults

Nothing needs an environment variable to run locally. Overrides use a double
underscore for nesting:

```sh
GE_STORAGE__BACKEND=gcs
GE_RUNNER__ENVIRONMENT=gke
GE_METER__DEFAULT_BALANCE_USD=25
```

## Tests

The [Skill2Env guide](src/ge_core/plugins/skill2env/README.md) documents external skill
intake, real-project task construction, grading controls, and model trials.

```sh
uv run --package ge-core pytest packages/ge-core/tests
```
