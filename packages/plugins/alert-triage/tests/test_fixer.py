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


def test_report_rounds_records_ready_on_the_published_pull_request(tmp_path, monkeypatch):
    """The tool writes what `finish report` writes, keeping the pull request `publish` recorded."""
    import subprocess

    import alert_triage.execute.finish as finish_module

    def clean(repo, *args, stdin=None):  # noqa: ANN001, ANN202
        """A head with nothing open, which is the only head `report` will call ready."""
        pull = {
            "state": "OPEN",
            "isDraft": False,
            "mergeStateStatus": "CLEAN",
            "reviewThreads": {"pageInfo": {"hasNextPage": False}, "nodes": []},
            "commits": {
                "nodes": [
                    {
                        "commit": {
                            "oid": "abc",
                            "statusCheckRollup": {
                                "contexts": {"pageInfo": {"hasNextPage": False}, "nodes": []},
                            },
                        }
                    }
                ]
            },
        }
        return subprocess.CompletedProcess(args, 0, json.dumps({"data": {"repository": {"pullRequest": pull}}}), "")

    monkeypatch.setattr(finish_module, "_gh", clean)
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
    assert "You triage one alert" not in prompts[0]  # triage's protocol says "you never change anything"


def test_the_reviewer_is_built_from_the_runs_reviewer_role(tmp_path):
    """The run hands triage the `reviewer` role's model, gateway and key file; the fixer's
    reviewer runs on that model and no env means no reviewer (PR 1773)."""
    from alert_triage.execute.fixer import reviewer_model

    key = tmp_path / ".ge-subagent-reviewer-key"
    key.write_text("gw-key-reviewer\n")
    env = {
        "GE_SUBAGENT_REVIEWER_MODEL": "anthropic/claude-sonnet-5-5",
        "GE_SUBAGENT_REVIEWER_PROVIDER": "anthropic",
        "GE_SUBAGENT_REVIEWER_BASE_URL": "https://gw.example",
        "GE_SUBAGENT_REVIEWER_API_KEY_FILE": str(key),
    }

    built = reviewer_model(env)

    assert built is not None
    name, model = built
    # The pick's id as the gateway key serves it, prefix and all (an OpenRouter-funded pick
    # is `anthropic/...` there too); the receipt check reads the name after the `/`.
    assert name == "anthropic/claude-sonnet-5-5"
    assert (model.model, str(model.anthropic_api_url)) == ("anthropic/claude-sonnet-5-5", "https://gw.example")
    assert model.anthropic_api_key.get_secret_value() == "gw-key-reviewer"
    assert reviewer_model({}) is None


def test_the_real_fixer_offers_the_reviewer_subagent_and_records_its_review(tmp_path):
    """With a reviewer model the fixer can hand the review to the `reviewer` subagent, and
    record_review writes through the bound `finish.review`."""
    from alert_triage.execute.fixer import build_fixer_agent, review_tool
    from at_support import GRAPH
    from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
    from langchain_core.messages import AIMessage

    (tmp_path / "wt").mkdir()
    described: list[str] = []

    class Model(GenericFakeChatModel):
        """A scripted model that records the tools bound to it."""

        def bind_tools(self, tools, **kwargs):  # noqa: ANN001, ANN201
            """Record each bound tool's name and description."""
            described.extend(f"{getattr(t, 'name', '')}: {getattr(t, 'description', '')}" for t in tools)
            return self

    recorded: list[list] = []
    tool = review_tool(lambda findings: recorded.append(findings) or tmp_path / "r.json")
    agent = build_fixer_agent(
        model=Model(messages=iter([AIMessage("done")])), worktree=tmp_path / "wt", artifacts_dir=tmp_path / "a",
        agent_dir=GRAPH, kit=tmp_path / "kit", system_prompt="s", tools=[tool],
        reviewer=Model(messages=iter([AIMessage("[]")])),
    )  # fmt: skip
    agent.invoke({"messages": [{"role": "user", "content": "hi"}]}, config={"recursion_limit": 20})

    assert any(line.startswith("task:") and "reviewer" in line for line in described)
    assert tool.invoke({"findings": [{"file": "a.py", "summary": "x"}]}) == str(tmp_path / "r.json")
    assert recorded == [[{"file": "a.py", "summary": "x"}]]


def test_a_blocked_plan_is_reported_as_needs_you():
    """A plan the fixer cannot carry out ends needs-you through report_rounds, so the
    fallback publish never turns it into no-change (PR 1773 review)."""
    from alert_triage.execute.fixer import fixer_prompt

    text = fixer_prompt(runbook="r.md", repo="davidbzyk/ge-smoke-target", kit=Path("/k"), watcher=Path("/w.sh"))
    assert "cannot be carried out, call report_rounds with `needs_you`" in text
