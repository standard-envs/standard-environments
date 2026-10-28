# GE evaluation authoring

This portable skill walks a person and their agent through building a Harbor evaluation for a concrete target, checking the environment, and importing the tasks into General Environments.
The first worked example is the adjacent writing-evals package: six source frameworks, two frozen pages, source-specific roles and rendered outputs for later human judgment.

For Claude Code, install `src/plugin` as a local plugin; for an Agent Skills-compatible CLI, place its `skills/create-evaluation` directory in that CLI's documented skill directory.
For a CLI without automatic discovery, explicitly instruct the agent to read `src/plugin/skills/create-evaluation/SKILL.md` and follow it.
Do not assume slash commands or a particular provider are available in every harness.

Begin with a target and the source repositories you want to evaluate.
The skill helps define evidence, freeze inputs, select the verifier and role workflow, generate task folders, run oracle/nop, push or import, and inspect a small real platform trial.
Trial breadth and repetition remain launch choices; the agent must respect the user's smoke-test limit.

The workflow draws on Harbor's create-task and execution guidance, GE's CLI/repository-import contracts, and the archipelago-to-harbor authoring guidance in the local PLUGINS repository.
It is newly authored guidance, not a copy of those plugins' implementations or a claim that every source workflow is natively portable.
Public extraction is prepared only after the worked example is accepted; the example's private draft is not implicitly approved for publication.
