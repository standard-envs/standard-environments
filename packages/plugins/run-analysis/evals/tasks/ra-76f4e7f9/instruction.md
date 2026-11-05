# GE Analyze explains one recorded benchmark run

This is a multi-step task. Each agent reads only its own step's `instruction.md`.

The `analyze-runs` skill at `/opt/analysis-skills/analyze-runs` analyzes run_group 5418ee09-2c8e-498f-aa65-aaa1b9dcd5c9
from the files the platform staged in `/opt/analysis-eval/inputs/`, writing its report in
`/home/analyst/analysis`. Before the first step, a script fetches the staged files and plans the
work; the steps are the agents that plan names (`helper-1`, `helper-2`, `helper-3`, `helper-4`, `helper-5`, `master`, `suggestion-check`). The last step's report is graded.
