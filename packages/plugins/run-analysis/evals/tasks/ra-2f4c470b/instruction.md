# GE Analyze explains one recorded benchmark run

This is a multi-step task. Each agent reads only its own step's `instruction.md`.

The `analyze-runs` skill at `/opt/analysis-skills/analyze-runs` analyzes round 6d7db5e0-3754-4812-89b2-0ecae5c16d59
from the files the platform staged in `/opt/analysis-eval/inputs/`, writing its report in
`/home/analyst/analysis`. Before the first step, a script fetches the staged files and plans the
work; the steps are the agents that plan names (`group-data_analysis_modeling-1`, `group-data_analysis_modeling-2`, `group-data_analysis_modeling-3`, `group-data_analysis_modeling-4`, `group-data_analysis_modeling-5`, `group-data_analysis_modeling-6`, `group-data_analysis_modeling-7`, `group-data_analysis_modeling-8`, `group-data_analysis_modeling-9`, `group-data_analysis_modeling-10`, `group-data_analysis_modeling-11`, `group-data_analysis_modeling-12`, `group-data_analysis_modeling-13`, `group-analysis_reasoning-1`, `group-analysis_reasoning-2`, `group-analysis_reasoning-3`, `group-analysis_reasoning-4`, `group-analysis_reasoning-5`, `group-analysis_reasoning-6`, `group-analysis_reasoning-7`, `group-research_information_retrieval`, `group-knowledge_question_answering`, `group-content_transformation`, `group-communication_support`, `group-safety_robustness`, `master`). The last step's report is graded.
