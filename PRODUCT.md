# Standard Environments

<!-- impeccable:product-schema 1 -->

## Platform

web

## Users

The repository's stated audience is people building and comparing agent evaluations, including engineers and domain experts learning task authoring. They inspect published tasks, fork or build benchmarks, run agents, and examine the evidence behind results.

The initial commercial audience is businesses that need a specific agent workflow built, an evaluation pipeline that stays current as the workflow changes, or both. Engineering and workflow owners need evidence that changes preserve required behavior. Community builders and evaluation researchers remain users of the open tools and examples.

## Product Purpose

Standard Environments makes agent tasks inspectable, editable, runnable, and comparable through a browser. A user should be able to understand a task's environment, goal, and verifiers, then examine what an agent did and how it was graded.

## Positioning

Businesses can engage the team to build a bespoke agent workflow, bring existing tasks, or work with an expert to design evaluations. The intended service connects these evaluations to a pipeline that reruns when the workflow changes or at a chosen cadence, and proposes evaluation-case updates for human review before adoption. Results feed into GE for comparison across supported harnesses and models. Automated triggers and case-update review are service direction, not established here as shipped self-service capabilities.

The public landing should explain these connected capabilities while retaining the community effort as a central part of GE: discover open benchmarks, inspect how tasks are built, contribute improvements, and compare results. Bespoke services and community participation are two entry points into the same evaluation platform. The landing page leads with "Evaluate and refine agentic workflows for any business outcome" and a Get early access form. Planned services serve individuals, teams and businesses, including smaller and mid-market businesses, and include bespoke workflows, custom harness development and expert evaluation design. The service heading is Built for your workflow, with business services explicit in the supporting copy. Show evaluation followed by analysis and reviewed improvement, then re-evaluation; do not imply autonomous self-improvement. Community participants can fork tasks or whole benchmarks and create custom benchmarks.

The existing product combines browser-based task authoring, a benchmark library, model credentials, hosted execution, and evaluation diagnostics around standard Harbor tasks. Harbor owns execution and grading; Standard Environments owns the library, authoring experience, calibration, catalog, and marketplace direction.

## Operating Context

Users browse benchmarks, inspect tasks, create private forks or custom benchmarks, choose supported harness and model combinations, launch runs, and inspect trajectories, artifacts, and criterion results. The CLI supports local task creation, validation, execution, and grading.

Runs use local Docker or supported cloud execution lanes. Model access depends on the supported provider and harness combination: users can supply API keys, supported subscriptions, or self-hosted models.

The app opens on `/tasks`. A persistent left sidebar groups Workspace (My benchmarks, Tasks, Evals, Eval library, EDD, Eval planner, Workflows, Refinements) and Explore (Benchmarks, Harnesses, MCP, Campaigns). Settings replaces the sidebar's contents, and the account menu sits at its foot. Hosted deployments can add sections, such as Agent Control Plane.

The public website and authenticated application are separate surfaces. Their copy and workflows must reflect that distinction.

## Capabilities and Constraints

- Preserve Harbor task compatibility and its ownership of execution and grading.
- Explain task validity, execution failures, grading outcomes, and result publication as distinct states.
- Show the evidence behind grades, including available trajectories, artifacts, and criterion results.
- Respect ownership and visibility boundaries for credentials, private tasks, benchmarks, and run evidence.
- Check implementation and deployment evidence before presenting a planned feature as available.
- Treat enterprise training services and paid task sales as roadmap direction until verified as delivered. Campaigns (a public benchmark split across contributors' own credentials) are delivered; compute is metered for each attempt and charged to the organization that pays for it, from its prepaid credit.

## Brand Commitments

The product name is Standard Environments; the CLI command is `se`, with `ge` kept as an alias. Additional voice and brand requirements remain undecided.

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

## Reference Workflow

The code-review project is the owner's concrete example of workflow development paired with evaluations. Its task brief proposes a review pipeline and comparisons of context approaches using precision, recall, and F1. Its notebook guide describes reviewing changes, comparing context arms, and scoring stored development runs; those local experiments are distinct from published benchmark results.

The owner intends to open-source the pipeline with examples showing how to add evaluations. Publication, customer adoption, and production change-triggered evaluation are not verified by this document. The example should make the workflow and its evaluation method understandable without exposing private answer keys or development credentials.

## Open Decisions

The contrast target is WCAG AA: 4.5:1 for text and 3:1 for field borders. `web/src/lib/theme-contrast.test.ts` checks the theme's color pairs. Further accessibility requirements and additional audience or brand constraints have not been established.
