---
type: research
title: "KramaBench candidate agents"
description: "Source evidence, compatibility requirements and integration status for KramaBench candidate agents."
tags:
  - agents
  - harbor
  - benchmark-native
status: draft
sources:
  - resource: "okf/agents/catalog.json"
  - resource: "https://github.com/mitdbg/Kramabench/blob/b2e0d77540263f8b6119f977fe79a8c4386b5a02/systems/dsguru/baseline_system.py"
  - resource: "https://github.com/mitdbg/Kramabench/blob/b2e0d77540263f8b6119f977fe79a8c4386b5a02/systems/dsguru/baseline_system_variations.py"
  - resource: "https://github.com/mitdbg/Kramabench/blob/b2e0d77540263f8b6119f977fe79a8c4386b5a02/systems/smolagents/deepresearch.py"
generated:
  by: "process:benchmark-native-harness-survey"
  at: "2026-09-08T18:00:00Z"
stale_after: "2026-12-08T18:00:00Z"
related:
  - "okf/agents/README.md"
  - "okf/agents/integration.md"
depends_on: []
implements: []
supersedes: []
---

# KramaBench candidate agents

Acquisition metadata pins the source to `b2e0d77540263f8b6119f977fe79a8c4386b5a02`. DS-Guru implements dataset-aware code generation, execution and retries. Separate Smolagents-based DeepResearch, Reflexion and PDT implementations live under `systems/smolagents`. The base `Smolagents.serve_query` is a placeholder; catalog evidence points to the concrete subclasses.

The `benchmark/llm_tools` interfaces evaluate answers and pipelines, so they are evaluator components rather than agent loops. The bundled `smolagents_lib` is a dependency. DS-Guru and the benchmark-specific Smolagents variants are the harness candidates.

No root code license exists in the inspected archive, and acquisition notes distinguish data-license evidence from unresolved code reuse terms. Both catalog identities remain blocked. Notes also record a legal-data path adjustment and missing external wildfire data. Source reuse, packaging and runtime trials require those issues to be resolved; neither family is selectable.

## Catalog identities

| Identifier | Name | Status |
| --- | --- | --- |
| `kramabench-dsguru` | KramaBench DS-Guru | blocked |
| `kramabench-smolagents` | KramaBench Smolagents Variants | blocked |

## Reviewed source entrypoints

- [dsguru/baseline_system.py](https://github.com/mitdbg/Kramabench/blob/b2e0d77540263f8b6119f977fe79a8c4386b5a02/systems/dsguru/baseline_system.py)
- [dsguru/baseline_system_variations.py](https://github.com/mitdbg/Kramabench/blob/b2e0d77540263f8b6119f977fe79a8c4386b5a02/systems/dsguru/baseline_system_variations.py)
- [smolagents/deepresearch.py](https://github.com/mitdbg/Kramabench/blob/b2e0d77540263f8b6119f977fe79a8c4386b5a02/systems/smolagents/deepresearch.py)
- [smolagents/reflexion.py](https://github.com/mitdbg/Kramabench/blob/b2e0d77540263f8b6119f977fe79a8c4386b5a02/systems/smolagents/reflexion.py)
- [smolagents/pdt.py](https://github.com/mitdbg/Kramabench/blob/b2e0d77540263f8b6119f977fe79a8c4386b5a02/systems/smolagents/pdt.py)
