---
type: adr
title: "ADR-0084: Add the robotics domain inside taxonomy v1"
description: "Robotics & Embodied AI is a thirteenth domain of version v1. The classifier version advances, and only the robotics tasks already published are asked again."
resource: "packages/ge-core/src/ge_core/task_taxonomy.py"
tags: [adr, taxonomy, datasets, publication]
status: stable
timestamp: "2026-12-22"
sources:
  - "packages/ge-core/src/ge_core/task_taxonomy.py"
  - "services/api/migrations/versions/20261222_robotics_domain.py"
  - "services/api/scripts/export_taxonomy.py"
  - "services/orchestrator/src/ge_orchestrator/taxonomy_classification.py"
related:
  - "okf/adrs/adr-0078-dataset-recovery.md"
  - "okf/datasets/dataset-taxonomy-publication.md"
  - "okf/runbooks/controlled-taxonomy-rollout.md"
links:
  - "https://linear.app/standard-environments/issue/STA-1079"
---

# ADR-0084: Add the robotics domain inside taxonomy v1

The registry could say that a task's environment is `physical_robotic`, but no
domain said that its subject is robotics. Robot tasks were filed under Engineering,
Software & Computing or whatever else came closest
([STA-1079](https://linear.app/standard-environments/issue/STA-1079)).

## Decision

`robotics` ("Robotics & Embodied AI") is the last domain of version `v1`. It covers
manipulation, locomotion, navigation, control and embodied agents, in the real world
or a simulation. Designing the machine itself stays `engineering`. The definition
says so, because the classifier reads the definitions.

A migration inserts the one row, and the web's registry file is exported again.

`TAXONOMY_CLASSIFIER_VERSION` advances to v3. An answer given before the term was
offered could not have chosen it, so stored reports and cached answers from v2 are
not reused.

Tasks already published keep their labels. The robotics ones are asked again by
name with the correction command in the
[rollout runbook](../runbooks/controlled-taxonomy-rollout.md).

## Alternatives

- Version `v2` of the registry. Every reader filters on the current version, so the
  filters would empty until each published task had been classified again, about
  390,000 paid calls.
- Keep classifier v2. An unchanged robotics task would take its old label back from
  the publish cache at its next publish.
- Classify every published task again. Most have nothing to do with robotics.

## Consequences

Each published dataset is classified again once, at its next publish. An upload that
was classified before the release and deferred (ADR-0078) is refused when it resumes
after it, with `taxonomy_report_invalid`, and has to be started again.

The downgrade deletes the row and is refused while a task carries the label.
