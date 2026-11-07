# GE Analyze explains one recorded benchmark run

This is a multi-step task. Each agent reads only its own step's `instruction.md`.

The `analyze-runs` skill at `/opt/analysis-skills/analyze-runs` analyzes jobs 9084550b-a6aa-487a-8357-c9f15f5fa05d, c0c9e8c6-9a54-4d42-9ddd-2a91b5250a9c, d1977f7b-8216-4f9d-a71a-63f91a97b581
from the files the platform staged in `/opt/analysis-eval/inputs/`, writing its report in
`/home/analyst/analysis`. Before the first step, a script fetches the staged files and plans the
work; the steps are the agents that plan names (`helper-1`, `master`). The last step's report is graded.
