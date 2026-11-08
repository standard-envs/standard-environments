# LangGraph plugin-run fixtures

`result.json`, `subagents.json` and `summary.json` are the three files Harbor's Python
runner (`harbor/agents/installed/langgraph_runner.py`) writes for one run of the toy deep
agent in `toy-agent/`: a coordinator that delegates a lookup to a `researcher` subagent
through the `task` tool, then writes the answer. The conversation is the one recorded on
beast on 2026-11-04 (spike S2a, `.notes/scratch/2026-11-04-s2-langgraph-atif/`):
`subagents.json` is that run's file verbatim, and `result.json` and `summary.json` are
that run's messages and callback totals replayed through the runner's own
`_to_jsonable` and `_run_summary`, so their shape is the runner's. The run spent
19,560 input and 386 output tokens across five model calls, two of them the subagent's.

`toy-agent/` is the project the run came from, with its model chosen at run time from
`configurable["model"]`, as a plugin's graph must for a gateway alias to reach it.
