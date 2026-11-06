# GE Analyze explains one recorded benchmark run

This is a multi-step task. Each agent reads only its own step's `instruction.md`.

The `analyze-runs` skill at `/opt/analysis-skills/analyze-runs` analyzes jobs 89fa687a-4115-4df2-8e5a-bef432eb21a6, 0751304b-f4b3-4c18-a408-77192444a77b, 56f1b562-e29d-4491-9e64-6e7dd081927f, c912f29c-37e9-40f3-8e38-69fd8fbb485a
from the files the platform staged in `/opt/analysis-eval/inputs/`, writing its report in
`/home/analyst/analysis`. Before the first step, a script fetches the staged files and plans the
work; the steps are the agents that plan names (`helper-1`, `master`, `suggestion-check`). The last step's report is graded.
