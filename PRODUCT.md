# General Environments

<!-- impeccable:product-schema 1 -->

## Platform

web

## Users

The repository's stated audience is people building and comparing agent evaluations, including engineers and domain experts learning task authoring. They inspect published tasks, fork or build benchmarks, run agents, and examine the evidence behind results.

Enterprise workflow owners are a later audience in the product plan. Prioritization among community builders, evaluation researchers, and enterprise users remains open for future surface briefs.

## Product Purpose

General Environments makes agent tasks inspectable, editable, runnable, and comparable through a browser. A user should be able to understand a task's environment, goal, and verifiers, then examine what an agent did and how it was graded.

## Positioning

The product combines browser-based task authoring, a benchmark library, model credentials, hosted execution, and evaluation diagnostics around standard Harbor tasks. Harbor owns execution and grading; General Environments owns the library, authoring experience, calibration, catalog, and marketplace direction.

## Operating Context

Users browse benchmarks, inspect tasks, create private forks or custom benchmarks, choose supported harness and model combinations, launch runs, and inspect trajectories, artifacts, and criterion results. The CLI supports local task creation, validation, execution, and grading.

Runs use local Docker or supported cloud execution lanes. Model access depends on the supported provider and harness combination: users can supply API keys, supported subscriptions, or self-hosted models.

The public website and authenticated application are separate surfaces. Their copy and workflows must reflect that distinction.

## Capabilities and Constraints

- Preserve Harbor task compatibility and its ownership of execution and grading.
- Explain task validity, execution failures, grading outcomes, and result publication as distinct states.
- Show the evidence behind grades, including available trajectories, artifacts, and criterion results.
- Respect ownership and visibility boundaries for credentials, private tasks, benchmarks, and run evidence.
- Check implementation and deployment evidence before presenting a planned feature as available.
- Treat enterprise training services, shared-cost campaigns, and paid task sales as roadmap direction until verified as delivered.

## Brand Commitments

The product name is General Environments; the repository and CLI use `ge`. Additional voice and brand requirements remain undecided.

## Evidence on Hand

- [README.md](README.md) describes the application, CLI, capabilities, and development workflow.
- [Vision and plan](okf/strategy/vision-plan.md) records the community, enterprise, and marketplace direction; its dated capability counts are not current marketing proof.
- [Web consoles](okf/architectures/ui-lab-consoles.md) documents task authoring and evidence inspection.
- [Run submission](okf/architectures/run-submission.md) and [outcome classification](okf/architectures/run-outcome-classification.md) describe run and result semantics.
- `web/src/` contains the existing interface; `web/public/trials/` contains example trajectory assets. These assets do not establish current benchmark performance or customer outcomes.

## Product Principles

1. Make task construction and grading evidence available for inspection.
2. Let people learn by inspecting, modifying, and running tasks.
3. Preserve the execution context needed to compare results meaningfully.
4. Distinguish delivered capabilities from product plans and execution progress from scored outcomes.

## Current Interface Priorities

Desktop evaluation workflows take priority; mobile refinement is deferred. Launch configuration stays inline, with required variables visible together and grouped for scanning. Public run evidence must not be labeled restricted merely because another user submitted it; private evidence retains its access boundaries.

PinchBench's upstream task metadata declares `grading_type` as `automated`, `llm_judge`, or `hybrid`. On 7 October 2026 the owner reported 25 automated tasks, 21 LLM-judged tasks, and 101 hybrid tasks; these counts are a dated snapshot. Missing criterion details do not establish that grading failed or is incomplete.

## Open Decisions

Product-specific accessibility requirements and additional audience or brand constraints have not been established in this initialization.
