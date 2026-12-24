"""Session pieces from made-up Codex logs in the record order Codex 0.179.0 writes."""

from __future__ import annotations

import json
from typing import Any

import pytest

from ge_cli_core.claude_code_projection import MISSING_RESULT_KEY, TracingPeriods
from ge_cli_core.codex_session import project_codex_session


class Log:
    """Write numbered, dated records the way a paginated Codex log holds them."""

    def __init__(self, *, first: int = 0) -> None:
        """Start an empty log whose next record takes ordinal *first*."""
        self.data = b""
        self.ordinal = first
        self.second = 0

    def add(self, kind: str, **payload: Any) -> Log:
        """Append one complete record at the current second."""
        record = {
            "timestamp": f"2026-12-22T00:00:{self.second:02d}.000Z",
            "ordinal": self.ordinal,
            "type": kind,
            "payload": payload,
        }
        self.data += json.dumps(record).encode() + b"\n"
        self.ordinal += 1
        return self

    def meta(self, name: str = "lead", **fields: Any) -> Log:
        """Open the file with its session record."""
        return self.add("session_meta", id=name, cli_version="0.179.0", **fields)

    def prompt(self, text: str) -> Log:
        """Start a turn with the user's message."""
        self.add("event_msg", type="task_started")
        self.add("turn_context", model="made-up-model")
        return self.message("user", text)

    def message(self, role: str, text: str) -> Log:
        """Append one message of either side."""
        content = [{"type": "output_text", "text": text}]
        return self.add("response_item", type="message", role=role, content=content)

    def usage(self, prompt: int, answer: int, model: str = "made-up-model") -> Log:
        """Append one reply's own usage, written before its tool results."""
        usage = {
            "input_tokens": prompt,
            "cached_input_tokens": 10,
            "cache_write_input_tokens": 3,
            "output_tokens": answer,
            "total_tokens": prompt + answer,
        }
        return self.add("token_usage_record", model=model, usage=usage)

    def call(self, name: str) -> Log:
        """Append a tool call."""
        return self.add(
            "response_item",
            type="function_call",
            call_id=name,
            name="exec_command",
            arguments='{"cmd": "echo made-up"}',
        )

    def result(self, name: str, text: str) -> Log:
        """Append a tool result."""
        return self.add(
            "response_item", type="function_call_output", call_id=name, output=text
        )

    def close(self) -> Log:
        """End one reply; Codex writes this after the reply's tool results."""
        return self.add("event_msg", type="token_count", info=None)

    def counted(self, total: int, last: dict[str, int]) -> Log:
        """End one reply with Codex's running total and the last usage it added."""
        info = {
            "total_token_usage": {"total_tokens": total},
            "last_token_usage": last,
        }
        return self.add("event_msg", type="token_count", info=info)

    def stopped(self) -> Log:
        """Append what Codex writes once the user stops a turn.
        A real 0.179.0 log gives that message the developer role (seen 2026-12-23)."""
        text = "<turn_aborted>\nThe user interrupted the turn.\n</turn_aborted>"
        content = [{"type": "input_text", "text": text}]
        self.add("response_item", type="message", role="developer", content=content)
        return self.add("event_msg", type="turn_aborted", reason="interrupted")


def _texts(steps: list[dict[str, Any]]) -> list[str]:
    """The messages of *steps*, in order."""
    return [step["message"] for step in steps]


def test_reply_waits_for_its_tool_result() -> None:
    """A call is held whole until its result, then sent once with it and its usage."""
    log = Log().meta().prompt("look")
    before = len(log.data)
    log.message("assistant", "looking").call("c1").usage(100, 5)

    waiting = project_codex_session(log.data)
    assert _texts(waiting.steps) == ["look"]
    assert waiting.consumed == before
    assert waiting.total_tokens is None

    log.result("c1", "made-up output").close()
    rest = project_codex_session(
        log.data[waiting.consumed :], next_step_id=waiting.next_step_id
    )
    [step] = rest.steps
    assert (step["step_id"], step["message"]) == (2, "looking")
    assert step["observation"]["results"] == [
        {"source_call_id": "c1", "content": "made-up output"}
    ]
    assert step["metrics"] == {
        "prompt_tokens": 100,
        "completion_tokens": 5,
        "cached_tokens": 10,
        "extra": {"cache_write_input_tokens": 3},
    }
    assert rest.total_tokens == 105
    assert rest.consumed == len(log.data) - waiting.consumed


def test_codex_reply_time_comes_from_the_message_or_call() -> None:
    """Tool output and closing usage records can be later than the reply."""
    log = Log().meta().message("developer", "instructions")
    log.second = 1
    log.prompt("look")
    log.second = 2
    log.call("c1")
    log.second = 3
    log.result("c1", "output").close()
    log.second = 4
    log.message("assistant", "done")
    log.second = 5
    log.close()

    steps = project_codex_session(log.data).steps
    assert [(step["source"], step["timestamp"]) for step in steps] == [
        ("system", "2026-12-22T00:00:00.000Z"),
        ("user", "2026-12-22T00:00:01.000Z"),
        ("agent", "2026-12-22T00:00:02.000Z"),
        ("agent", "2026-12-22T00:00:04.000Z"),
    ]


def test_names_the_model_and_version() -> None:
    """The first piece names both; a later piece without them claims neither."""
    log = Log().meta().prompt("one")
    first = project_codex_session(log.data)
    assert (first.model_name, first.agent_version) == ("made-up-model", "0.179.0")
    more = Log().message("assistant", "two").usage(1, 1).close()
    later = project_codex_session(more.data, next_step_id=2)
    assert (later.model_name, later.agent_version) == (None, None)


def test_a_later_turn_names_the_session_only_from_its_prompt() -> None:
    """`done` cuts at the next prompt, so the ended run's read holds that turn's record
    and the text a session-start hook added, as a resumed Codex 0.179.0 writes them."""
    log = Log().meta()
    log.add("turn_context", model="model-a").message("user", "one")
    log.message("assistant", "reply").usage(1, 1, "model-a").close()
    log.add("event_msg", type="task_started").add("turn_context", model="model-b")
    log.message("developer", "what the hook added")
    piece = project_codex_session(log.data)
    assert piece.model_name == "model-a"
    assert [(step["source"], step.get("model_name")) for step in piece.steps] == [
        ("user", None),
        ("agent", "model-a"),
        ("system", None),
    ]


def test_each_reply_names_its_own_model() -> None:
    """A read can start after the turn's own record, and a turn can change model."""
    log = Log().message("assistant", "one").usage(1, 1, "model-a").close()
    log.prompt("next").message("assistant", "two").usage(1, 1, "model-b").close()
    steps = project_codex_session(log.data).steps
    assert [step.get("model_name") for step in steps] == ["model-a", None, "model-b"]


def _session(*, records: bool) -> Log:
    """Whole replies, one cut short and one after a new model; older logs have no
    usage *records*, only Codex's running total."""
    log, total = Log().meta(), 0
    replies = [("a", "one", 100), ("a", "two", 104), ("a", "cut", 0), ("b", "end", 106)]
    for model, text, prompt in replies:
        log.add("turn_context", model=f"model-{model}").message("user", "ask")
        log.message("assistant", text)
        if prompt:
            log.call(text)
            total += prompt + 5
            if records:
                log.usage(prompt, 5, f"model-{model}")
            log.result(text, "done")
            last = {"input_tokens": prompt, "output_tokens": 5}
        # A reply cut short leaves both counts as the reply before it set them.
        log.counted(total, last)
        if not prompt:
            log.stopped()
    return log


@pytest.mark.parametrize("records", [True, False])
def test_reads_that_start_anywhere_give_what_one_read_gives(records: bool) -> None:
    """Each cut falls between two records, so also right before the reply cut short."""
    data = _session(records=records).data
    whole = project_codex_session(data)
    replies = [step for step in whole.steps if step["source"] == "agent"]
    assert [
        (step["model_name"], step["metrics"]["prompt_tokens"]) for step in replies
    ] == [("model-a", 100), ("model-a", 104), ("model-a", 0), ("model-b", 106)]
    assert whole.total_tokens == 109 + 105 + 111
    assert whole.model_name == "model-b"  # a switch inside one read keeps the newest
    ends = [at + 1 for at, byte in enumerate(data) if byte == ord("\n")]
    for end in ends[:-1]:
        first = project_codex_session(data[:end])
        rest = project_codex_session(
            data[first.consumed :],
            next_step_id=first.next_step_id,
            carried=first.carried,
        )
        assert first.steps + rest.steps == whole.steps
        assert (first.total_tokens or 0) + (rest.total_tokens or 0) == 325


def test_a_first_reply_cut_short_counts_nothing() -> None:
    """Codex has no total yet, so only the message that the turn stopped tells it."""
    log = Log().meta().prompt("one").message("assistant", "cut").close()
    unknown = project_codex_session(log.data)
    assert "metrics" not in unknown.steps[-1]
    cut = project_codex_session(log.stopped().data).steps[1]
    assert (cut["message"], cut["metrics"]["prompt_tokens"]) == ("cut", 0)


@pytest.mark.parametrize(
    "text",
    [
        "what does <turn_aborted> mean?",
        "<turn_aborted> is what I see",
        "it ends in </turn_aborted>",
    ],
)
def test_a_prompt_that_quotes_the_stop_tag_stops_nothing(text: str) -> None:
    """The reply before it is whole, and its provider reports no usage."""
    log = Log().meta().prompt("one").message("assistant", "whole").close()
    content = [{"type": "input_text", "text": text}]
    log.add("response_item", type="message", role="user", content=content)
    piece = project_codex_session(log.data)
    assert _texts(piece.steps) == ["one", "whole", text]
    assert "metrics" not in piece.steps[1]
    assert not any("extra" in step for step in piece.steps)


@pytest.mark.parametrize("ran_a_tool", [False, True], ids=["cut-reply", "tool"])
def test_a_stopped_turn_marks_the_stop_step(ran_a_tool: bool) -> None:
    """The log names no cancelled reply, so only Codex's stop message is marked."""
    log = Log().meta().prompt("one")
    if ran_a_tool:
        log.message("assistant", "running").call("c1").usage(100, 5)
        log.result("c1", "aborted by user after 5.5s")
    log.close().stopped()
    log.prompt("two").message("assistant", "after").usage(1, 1).close()
    steps = project_codex_session(log.data).steps
    [stop] = [step for step in steps if "extra" in step]
    assert stop["message"].startswith("<turn_aborted>")
    assert (stop["source"], stop["extra"]) == ("system", {"stop_reason": "aborted"})


@pytest.mark.parametrize("total", [None, 300])
def test_usage_that_no_total_confirms_stays_unknown(total: int | None) -> None:
    """The last usage may be of an earlier reply, or one Codex counted twice."""
    log = Log().message("assistant", "one")
    log.counted(300, {"input_tokens": 10, "output_tokens": 5})
    carried = {"tokens": 200} if total else None
    piece = project_codex_session(log.data, carried=carried)
    assert "metrics" not in piece.steps[0]
    assert piece.total_tokens is None
    assert piece.carried == {"tokens": 300, "turns": [None]}


def test_partial_last_line_is_read_again() -> None:
    """A half-written record stays unread until its newline arrives."""
    log = Log().meta().prompt("one")
    whole = len(log.data)
    log.message("user", "two")
    cut = project_codex_session(log.data[:-5])
    assert (_texts(cut.steps), cut.consumed) == (["one"], whole)
    assert _texts(project_codex_session(log.data[whole:]).steps) == ["two"]


def test_forced_read_takes_an_unanswered_call_and_unterminated_line() -> None:
    """The session's end sends what is there, saying a result is missing."""
    log = Log().meta().prompt("one").message("assistant", "trying").call("c1")
    data = log.data.rstrip(b"\n")
    assert _texts(project_codex_session(data, final=True).steps) == ["one"]
    ended = project_codex_session(data, final=True, force=True)
    assert _texts(ended.steps) == ["one", "trying"]
    [result] = ended.steps[1]["observation"]["results"]
    assert result["content"] == "[no output recorded]"
    assert ended.consumed == len(data)


def test_stop_takes_a_finished_reply_without_its_closing_record() -> None:
    """A finished turn is sent at its stop, and not for a stop it is newer than."""
    log = Log().meta().prompt("one")
    boundary = len(log.data)
    log.message("assistant", "answer").usage(7, 3)
    assert _texts(project_codex_session(log.data, final=True).steps)[1:] == ["answer"]
    late = project_codex_session(log.data, final=True, final_before=boundary)
    assert (_texts(late.steps), late.consumed) == (["one"], boundary)


def test_copied_parent_history_is_skipped() -> None:
    """A forked child's file repeats its parent; only the child's records count."""
    log = Log().meta("child", subagent_history_start_ordinal=6)
    log.meta("lead").prompt("parent prompt").usage(500, 500)
    assert log.ordinal == 6
    copied = project_codex_session(log.data, subagent=True)
    assert (copied.steps, copied.consumed) == ([], 0)

    log.prompt("child prompt").message("assistant", "child answer").usage(20, 2).close()
    piece = project_codex_session(log.data, subagent=True)
    assert _texts(piece.steps) == ["child prompt", "child answer"]
    assert [step["step_id"] for step in piece.steps] == [1, 2]
    assert piece.total_tokens == 22
    assert piece.consumed == len(log.data)


def test_file_after_a_rewind_is_read_from_its_start() -> None:
    """Its numbering starts above zero, which must not look like copied history."""
    log = Log(first=15).meta(history_base={"end_ordinal_exclusive": 15})
    log.prompt("after rewind").message("assistant", "again")
    usage = {"input_tokens": 120, "output_tokens": 5}
    # Codex's running total drops back to the rewind point; the spent tokens do not.
    log.add("token_usage_record", usage=usage, thread_token_usage={"total_tokens": 231})
    piece = project_codex_session(log.close().data, next_step_id=9)
    assert _texts(piece.steps) == ["after rewind", "again"]
    assert piece.total_tokens == 125


def test_usage_without_a_step_still_counts() -> None:
    """Compaction spends tokens but shows no step."""
    log = Log().add("compacted").usage(40, 4).add("event_msg", type="context_compacted")
    piece = project_codex_session(log.data)
    assert (piece.steps, piece.total_tokens) == ([], 44)


@pytest.mark.parametrize("missing", ["input_tokens", "output_tokens"])
def test_usage_without_a_main_count_is_unknown_not_zero(missing: str) -> None:
    """A partial record gives no metrics rather than a number that is too low."""
    usage = {"input_tokens": 30, "output_tokens": 6}
    del usage[missing]
    log = Log().meta().prompt("one").message("assistant", "two")
    piece = project_codex_session(
        log.add("token_usage_record", usage=usage).close().data
    )
    assert "metrics" not in piece.steps[1]
    assert piece.total_tokens is None


def test_a_repeated_closing_record_adds_nothing() -> None:
    """With no reply before it, it reports the usage already taken once more."""
    last = {"input_tokens": 30, "cached_input_tokens": 4, "output_tokens": 6}
    log = Log().meta().prompt("one").message("assistant", "two")
    log.counted(36, last).counted(36, last)
    piece = project_codex_session(log.data)
    assert piece.steps[1]["metrics"]["prompt_tokens"] == 30
    assert piece.total_tokens == 36


@pytest.mark.parametrize("off,on", [(3, 5), (1, 3), (1, 5)])
def test_reply_touching_an_off_period_is_never_sent(off: int, on: int) -> None:
    """A reply written while off, or across either switch, is dropped whole."""
    log = Log().meta().prompt("open")
    log.second = 2
    log.message("assistant", "private call").call("c1").usage(9, 9)
    log.second = 4
    log.result("c1", "private result").close()
    log.second = 6
    log.prompt("open again")
    start = 1767225600.0 + 355 * 86400
    piece = project_codex_session(
        log.data, periods=TracingPeriods((start + off, start + on))
    )
    assert _texts(piece.steps) == ["open", "open again"]
    assert piece.total_tokens is None
    assert piece.consumed == len(log.data)


def _message(log: Log, role: str, text: str) -> Log:
    """Append an input message in the part type Codex gives one."""
    content = [{"type": "input_text", "text": text}]
    return log.add("response_item", type="message", role=role, content=content)


START = 1767225600.0 + 355 * 86400


def _at(log: Log, second: int) -> Log:
    """Move the log's clock."""
    log.second = second
    return log


def _shown(log: Log, *switches: int, subagent: bool = False, **known: Any) -> list[str]:
    """What is sent, the same wherever one read ends and the next begins."""
    data = log.data
    periods = TracingPeriods(tuple(START + second for second in switches))
    whole = project_codex_session(
        data, subagent=subagent, force=True, periods=periods, carried=known
    )
    for end in [at + 1 for at, byte in enumerate(data) if byte == ord("\n")][:-1]:
        first = project_codex_session(
            data[:end], subagent=subagent, periods=periods, carried=known
        )
        rest = project_codex_session(
            data[first.consumed :],
            subagent=subagent,
            next_step_id=first.next_step_id,
            force=True,
            periods=periods,
            previous=first.interval,
            carried=first.carried,
        )
        assert first.steps + rest.steps == whole.steps
    return _texts(whole.steps)


@pytest.mark.parametrize("prompt", [1, 3], ids=["crossed", "begun-off"])
def test_a_turn_tracing_was_off_in_shows_nothing_after_the_switch(prompt: int) -> None:
    """Tracing comes back before the reply; only the next prompt is sent again."""
    log = _at(Log().meta(), prompt).prompt("ask")
    _at(log, 5).message("assistant", "late").call("c1").result("c1", "late").close()
    _at(log, 7).prompt("next").message("assistant", "answer").close()
    assert _shown(log, 2, 4) == ["ask"] * (prompt == 1) + ["next", "answer"]


def test_a_turn_read_past_a_held_reply_does_not_let_it_out() -> None:
    """The reply has no closing record yet, so the next read takes it once more."""
    log = _at(Log().meta(), 3).prompt("private")
    _at(log, 5).message("assistant", "late").call("c1")
    _at(log, 7).prompt("next").message("assistant", "answer")
    assert _shown(log, 2, 4) == ["next", "answer"]


def test_the_first_switch_ever_finds_the_prompt_read_before_it() -> None:
    """The prompt was read while the project had no switch history at all."""
    log = _at(Log().meta(), 1).prompt("ask")
    first = project_codex_session(log.data)
    _at(log, 5).message("assistant", "late").close()
    rest = project_codex_session(
        _at(log, 6).prompt("next").data[first.consumed :],
        periods=TracingPeriods((START + 2, START + 4)),
        previous=first.interval,
        carried=first.carried,
    )
    assert _texts(rest.steps) == ["next"]


@pytest.mark.parametrize(
    ("role", "text"),
    [
        ("user", "typed during the turn"),
        ("developer", "made-up instructions"),
        ("user", "<environment_context>made up</environment_context>"),
        ("user", "<turn_aborted>\nmade up\n</turn_aborted>"),
        ("user", "<subagent_notification>\n{}\n</subagent_notification>"),
    ],
)
def test_a_message_inside_a_turn_does_not_open_one(role: str, text: str) -> None:
    """Whatever follows it still answers the private prompt."""
    log = _at(Log().meta(), 3).prompt("private")
    _message(_at(log, 5), role, text).message("assistant", "late").close()
    assert _shown(_at(log, 7).prompt("next"), 2, 4) == ["next"]


def test_a_finished_subagents_notice_is_sent_only_before_a_switch() -> None:
    """It can hold a private sub-agent's answer, even in a turn that is sent itself."""
    notice = "<subagent_notification>\n{}\n</subagent_notification>"
    log = _at(Log().meta(), 1).prompt("ask")
    _message(_at(log, 5).prompt("next"), "user", notice)
    assert _shown(log) == _shown(log, 8) == ["ask", "next", notice]
    assert _shown(log, 2, 4) == ["ask", "next"]


@pytest.mark.parametrize(
    ("parent", "expected"),
    [([1, 3], []), ([3, 6], []), ([4], ["task", "work"])],
    ids=["private", "later-prompt", "public"],
)
def test_a_subagent_shows_only_what_its_parents_turn_does(
    parent: list[int], expected: list[str]
) -> None:
    """It starts at 5, after tracing came back, and its own log says no more."""
    log = _at(Log().meta("child"), 5).prompt("task")
    _at(log, 7).message("assistant", "work").close()
    known = [f"2026-12-22T00:00:{at:02d}.000Z" for at in parent]
    assert _shown(log, 2, 4, parent=known) == expected


@pytest.mark.parametrize("parent", [[5], [3, 5], [None, 5]])
def test_a_subagent_that_may_inherit_private_work_sends_no_recap(
    parent: list[int | None],
) -> None:
    """A fork takes over its parent's conversation, and hands it to its own fork."""
    notice = "<subagent_notification>\n{}\n</subagent_notification>"
    log = _message(_at(Log().meta("child"), 6).prompt("task"), "user", notice)
    log.message("assistant", "work").close()
    known = [at and f"2026-12-22T00:00:{at:02d}.000Z" for at in parent]
    recaps = [notice] if parent == [5] else []
    for _ in ("child", "grandchild"):
        shown = _shown(log, 2, 4, subagent=True, parent=known)
        assert shown == ["task", *recaps, "work"]
        piece = project_codex_session(
            log.data,
            subagent=True,
            periods=TracingPeriods((START + 2, START + 4)),
            carried={"parent": known},
        )
        known = (piece.carried or {})["turns"]


@pytest.mark.parametrize("parent", [[3, 6], None], ids=["known", "unknown"])
def test_a_message_does_not_reopen_a_subagent_started_while_off(
    parent: list[int] | None,
) -> None:
    """Its parent's prompt at 3 was private too, and the message at 7 is public."""
    log = _at(Log().meta("child"), 3).prompt("task")
    _at(log, 7).prompt("more").message("assistant", "work").close()
    times = [f"2026-12-22T00:00:{at:02d}.000Z" for at in parent or ()]
    known = {"parent": times} if parent else {}
    assert _shown(log, 2, 4, subagent=True, **known) == []


@pytest.mark.parametrize(
    "parent", [[3], [3, 7], None], ids=["private-parent", "later-prompt", "lead"]
)
def test_a_prompt_without_a_time_stays_private_after_a_switch(
    parent: list[int] | None,
) -> None:
    """Nothing says whether it came before the switch, so its reply stays too."""
    log = _at(Log().meta(), 5)
    before = len(log.data)
    log.prompt("ask")
    log.data = log.data[:before] + log.data[before:].replace(b'"timestamp"', b'"was"')
    log.message("assistant", "late").close()
    _at(log, 8).prompt("next").message("assistant", "answer").close()
    times = [f"2026-12-22T00:00:{at:02d}.000Z" for at in parent or ()]
    known = {"parent": times} if parent else {}
    shown = _shown(log, 2, 4, subagent=bool(parent), **known)
    assert shown == ([] if parent else ["next", "answer"])
    assert _shown(log)[0] == "ask"


@pytest.mark.parametrize("parent", [[3], [3, 10], [4], [4, 10]])
def test_a_subagent_with_no_prompt_known_stays_private_after_a_switch(
    parent: list[int],
) -> None:
    """Its log does not say which of its parent's turns started it."""
    log = _at(Log(), 5).meta("child").message("assistant", "work").close()
    _at(log, 11).message("assistant", "later").close()
    known = {"parent": [f"2026-12-22T00:00:{at:02d}.000Z" for at in parent]}
    assert _shown(log, 2, 4, subagent=True, **known) == []
    assert _shown(log, subagent=True, **known) == ["work", "later"]


@pytest.mark.parametrize(
    ("parent", "expected"),
    [([1, 3, 10], []), ([4, 10], ["task", "work", "more", "late"])],
    ids=["private", "public"],
)
def test_a_subagent_with_copied_history_is_judged_by_its_own_prompt(
    parent: list[int], expected: list[str]
) -> None:
    """The copy opens with the parent's prompts, all dated when the child began."""
    log = _at(Log(), 5).meta("child", subagent_history_start_ordinal=6)
    log.meta("lead").prompt("copied").message("assistant", "copied")
    assert log.ordinal == 6
    log.prompt("task").message("assistant", "work").close()
    _at(log, 11).prompt("more").message("assistant", "late").close()
    known = {"parent": [f"2026-12-22T00:00:{at:02d}.000Z" for at in parent]}
    assert _shown(log, 2, 4, subagent=True, **known) == expected
    assert _shown(log, subagent=True, **known) == ["task", "work", "more", "late"]


def test_an_old_checkpoint_sends_nothing_before_the_next_prompt() -> None:
    """An earlier build saved an offset past the prompt, and nothing about it."""
    log = _at(Log(first=9), 5).message("assistant", "late").close()
    _at(log, 7).prompt("next").message("assistant", "answer").close()
    piece = project_codex_session(
        log.data,
        force=True,
        periods=TracingPeriods((START + 2, START + 4)),
        previous=0,
    )
    assert _texts(piece.steps) == ["next", "answer"]


@pytest.mark.parametrize("known", [{}, {"parent": ["2026-12-22T00:00:04.000Z"]}])
def test_the_version_is_sent_after_a_switch(known: dict[str, Any]) -> None:
    """The record that names it comes before the first turn and holds no work."""
    log = _at(Log(), 5).meta().add("event_msg", type="thread_settings_applied")
    log.prompt("ask").message("assistant", "answer").close()
    assert _shown(log, 2, 4, subagent=bool(known), **known) == ["ask", "answer"]
    piece = project_codex_session(
        log.data,
        subagent=bool(known),
        force=True,
        periods=TracingPeriods((START + 2, START + 4)),
        carried=known,
    )
    assert piece.agent_version == "0.179.0"


def test_malformed_record_does_not_stop_the_reader() -> None:
    """One unreadable line is passed over and the rest is sent."""
    log = Log().meta()
    log.data += b"{not json\n[1]\n"
    log.prompt("still here")
    piece = project_codex_session(log.data)
    assert _texts(piece.steps) == ["still here"]
    assert piece.consumed == len(log.data)


def test_a_missing_tool_result_carries_the_shared_flag() -> None:
    """A call whose result never arrived is flagged; a real result is not."""
    missing = Log().meta().prompt("one").message("assistant", "trying").call("c1")
    forced = project_codex_session(missing.data, final=True, force=True)
    [flagged] = forced.steps[1]["observation"]["results"]
    assert flagged == {
        "source_call_id": "c1",
        "content": "[no output recorded]",
        "extra": {MISSING_RESULT_KEY: True},
    }

    answered = Log().meta().prompt("two").message("assistant", "done").call("c1")
    answered.result("c1", "real output").close()
    [kept] = project_codex_session(answered.data, final=True).steps[1]["observation"][
        "results"
    ]
    assert kept == {"source_call_id": "c1", "content": "real output"}


def test_session_renders_text_list_tool_output_and_keeps_image_lists_json() -> None:
    """Codex list outputs of text parts show as text; non-text lists stay JSON."""
    text_out = [
        {
            "type": "input_text",
            "text": "Script completed\nWall time 0.1 seconds\nOutput:\nok",
        }
    ]
    mixed_out = [
        {"type": "input_text", "text": "screenshot"},
        {"type": "input_image", "image_url": "data:image/png;base64,AAAA"},
    ]
    log = Log().meta().prompt("run")
    log.message("assistant", "first").call("c1").add(
        "response_item", type="function_call_output", call_id="c1", output=text_out
    ).close()
    log.message("assistant", "second").call("c2").add(
        "response_item", type="function_call_output", call_id="c2", output=mixed_out
    ).close()
    steps = project_codex_session(log.data).steps
    assert steps[1]["observation"]["results"] == [
        {
            "source_call_id": "c1",
            "content": "Script completed\nWall time 0.1 seconds\nOutput:\nok",
        }
    ]
    assert steps[2]["observation"]["results"] == [
        {"source_call_id": "c2", "content": json.dumps(mixed_out, ensure_ascii=False)}
    ]


@pytest.mark.parametrize(
    ("metadata", "texts", "expected"),
    [
        (
            {
                "content_item_kinds": [
                    "agents_md.instructions",
                    "environments.environment_context",
                ]
            },
            ["# AGENTS.md instructions", "<environment_context></environment_context>"],
            "system",
        ),
        ({"content_item_kinds": ["user.text"]}, ["hello"], "user"),
        (
            {"content_item_kinds": ["user.text"]},
            ["what is <environment_context>?"],
            "user",
        ),
        (
            {"content_item_kinds": ["user.image", "environments.environment_context"]},
            ["look"],
            "user",
        ),
        (
            {"content_item_kinds": ["unknown"]},
            ["<environment_context>wrapped</environment_context>"],
            "user",
        ),
        (
            {"content_item_kinds": ["unknown", "environments.environment_context"]},
            ["mixed"],
            "user",
        ),
        ({"content_item_kinds": []}, ["empty kinds"], "user"),
        ({"content_item_kinds": [123]}, ["bad kind"], "user"),
        (None, ["no metadata (0.147.0)"], "user"),
    ],
    ids=[
        "0179-injected-context",
        "typed-prompt",
        "typed-prompt-quoting-tag",
        "user-and-context",
        "unknown-kind",
        "unknown-and-context",
        "empty-kinds",
        "non-string-kind",
        "no-metadata",
    ],
)
def test_injected_context_kind_becomes_system_step(
    metadata: dict[str, Any] | None, texts: list[str], expected: str
) -> None:
    """Codex 0.179.0 content_item_kinds separates injected context from prompts."""
    payload: dict[str, Any] = {
        "type": "message",
        "role": "user",
        "content": [{"type": "input_text", "text": text} for text in texts],
    }
    if metadata is not None:
        payload["internal_chat_message_metadata_passthrough"] = metadata
    log = Log().meta().add("response_item", **payload)
    [step] = project_codex_session(log.data).steps
    assert step["source"] == expected


def test_injected_context_gets_no_cancel_mark_and_keeps_switch_rules() -> None:
    """Injected context takes no cancel mark; user-role stop messages keep theirs."""
    injected = {
        "type": "message",
        "role": "user",
        "content": [
            {"type": "input_text", "text": "# AGENTS.md instructions"},
            {
                "type": "input_text",
                "text": "<environment_context></environment_context>",
            },
        ],
        "internal_chat_message_metadata_passthrough": {
            "content_item_kinds": [
                "agents_md.instructions",
                "environments.environment_context",
            ]
        },
    }
    log = Log().meta().add("response_item", **injected)
    [step] = project_codex_session(log.data).steps
    assert step["source"] == "system"
    assert "extra" not in step

    private = _at(Log().meta(), 3).prompt("private")
    _at(private, 5).add("response_item", **injected).message(
        "assistant", "late"
    ).close()
    assert _shown(_at(private, 7).prompt("next"), 2, 4) == ["next"]

    user_stop = Log().meta().prompt("one").message("assistant", "cut").close()
    user_stop.add(
        "response_item",
        type="message",
        role="user",
        content=[
            {"type": "input_text", "text": "<turn_aborted>\nstop\n</turn_aborted>"}
        ],
        internal_chat_message_metadata_passthrough={
            "content_item_kinds": ["turn_aborted"]
        },
    )
    [u_stop] = [s for s in project_codex_session(user_stop.data).steps if "extra" in s]
    assert (u_stop["source"], u_stop["extra"]) == ("user", {"stop_reason": "aborted"})

    cut = Log().meta().prompt("one").message("assistant", "cut").close().stopped()
    [stop] = [s for s in project_codex_session(cut.data).steps if "extra" in s]
    assert (stop["source"], stop["extra"]) == ("system", {"stop_reason": "aborted"})
