"""The fixer's review rounds: the message that hands them over and the tool that ends them."""

from __future__ import annotations

import json
from pathlib import Path

from alert_triage.execute.finish import Outcome
from alert_triage.execute.fixer import fixer_prompt, publish_tool, rounds_tool

URL = "https://github.com/davidbzyk/ge-smoke-target/pull/12"


def test_the_instructions_name_the_watcher_command_and_the_kit():
    """The watcher takes `owner/repo number`, the form `codex_review_watch.sh` reads."""
    text = fixer_prompt(runbook="r.md", repo="davidbzyk/ge-smoke-target", kit=Path("/k"), watcher=Path("/w.sh"))
    assert "`/w.sh davidbzyk/ge-smoke-target <number>`" in text and "from /k on disk" in text and "r.md" in text


def test_the_publish_tool_runs_the_bound_publish_and_returns_its_outcome():
    """The fixer's `publish` is code: the tool only passes the note and hands back the outcome."""
    notes: list[str] = []

    def bound(note: str) -> Outcome:
        """Record the note and answer as a publish that opened a pull request."""
        notes.append(note)
        return Outcome(state="opened", branch="b", pr_url=URL)

    answer = json.loads(publish_tool(bound).invoke({"note": "n"}))
    assert notes == ["n"] and (answer["state"], answer["pr_url"]) == ("opened", URL)


def test_report_rounds_records_ready_on_the_published_pull_request(tmp_path):
    """The tool writes what `finish report` writes, keeping the pull request `publish` recorded."""
    (tmp_path / "outcome.json").write_text(Outcome(state="opened", branch="b", pr_url=URL).model_dump_json())
    rounds_tool(tmp_path).invoke({"state": "ready", "rounds": 3})
    kept = json.loads((tmp_path / "outcome.json").read_text())
    assert (kept["state"], kept["rounds"], kept["pr_url"]) == ("ready", 3, URL)


def test_report_rounds_tells_the_fixer_when_ready_is_refused(tmp_path):
    """With nothing published, `ready` comes back to the fixer as a refusal it can read, not a crash."""
    answer = rounds_tool(tmp_path).invoke({"state": "ready", "rounds": 1})
    assert answer.startswith("refused:") and not (tmp_path / "outcome.json").exists()


def test_the_real_fixer_offers_the_kit_as_skills_and_ends_with_report_rounds(tmp_path):
    """Built for real, as DeepAgents 0.7 loads skills: the kit's SKILL.md is listed at /kit/ and the tool is bound."""
    from alert_triage.execute.fixer import build_fixer_agent
    from at_support import GRAPH
    from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
    from langchain_core.messages import AIMessage

    skill = tmp_path / "kit/ce-babysit-pr"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("---\nname: ce-babysit-pr\ndescription: Babysit a PR until ready.\n---\n")
    (tmp_path / "wt").mkdir()
    prompts: list[str] = []
    bound: list[str] = []

    class Model(GenericFakeChatModel):
        """A scripted model that records its prompt and the tools bound to it."""

        def bind_tools(self, tools, **kwargs):  # noqa: ANN001, ANN201
            """Record the bound tool names."""
            bound.extend(getattr(t, "name", "") for t in tools)
            return self

        def _generate(self, messages, *args, **kwargs):  # noqa: ANN001, ANN201
            """Record what the model is shown, then answer."""
            prompts.append("\n".join(str(m.content) for m in messages))
            return super()._generate(messages, *args, **kwargs)

    agent = build_fixer_agent(
        model=Model(messages=iter([AIMessage("done")])), worktree=tmp_path / "wt", artifacts_dir=tmp_path / "a",
        agent_dir=GRAPH, kit=tmp_path / "kit", system_prompt="s", tools=[rounds_tool(tmp_path / "out")],
    )  # fmt: skip
    agent.invoke({"messages": [{"role": "user", "content": "hi"}]}, config={"recursion_limit": 20})
    assert "report_rounds" in bound and "/kit/ce-babysit-pr/SKILL.md" in prompts[0]
