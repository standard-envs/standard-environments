# GE Analyze explains one recorded benchmark run

This is a multi-step task. Each agent reads only its own step's `instruction.md`.

The `analyze-runs` skill at `/opt/analysis-skills/analyze-runs` analyzes round 6d7db5e0-3754-4812-89b2-0ecae5c16d59
from the files the platform staged in `/opt/analysis-eval/inputs/`, writing its report in
`/home/analyst/analysis`. Before the first step, a script fetches the staged files and plans the
work; the steps are the agents that plan names (`group-data_analysis_modeling`, `group-analysis_reasoning`, `group-research_information_retrieval`, `group-knowledge_question_answering`, `group-content_transformation`, `group-communication_support`, `group-safety_robustness`, `master`). The last step's report is graded.
