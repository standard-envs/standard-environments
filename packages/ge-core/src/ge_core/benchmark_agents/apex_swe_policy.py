"""Pure APEX-SWE prompt, action parsing, completion, and todo policies."""

# ruff: noqa: E501

import json
import re
from collections.abc import Callable
from copy import deepcopy
from datetime import datetime
from typing import Any

APEX_SWE_SOURCE_REVISION = "7cfa580dd59704ff15cf558bda80257c23b6cb04"
MAX_ACTIONS = 100
MAX_CONTENT_CHARS = 262_144

_BASE_PROMPT = r"""You are an AI assistant tasked with solving command-line tasks in a Linux environment. You will be given a task description and the output from previously executed commands. Your goal is to solve the task by providing batches of shell commands.

Format your response as XML with the following structure:

<response>
<analysis>
Analyze the current state based on the terminal output provided. What do you see? What has been accomplished? What still needs to be done?
</analysis>
<plan>
Describe your plan for the next steps. What commands will you run and why? Be specific about what you expect each command to accomplish.
</plan>
<commands>
<keystrokes duration="0.1">ls -la</keystrokes>
<keystrokes duration="0.1">cd /app && find . -name '*.py' | grep django</keystrokes>[[TODO_EXAMPLES]]
</commands>
<task_complete>false</task_complete>
</response>

Required sections:
- <analysis>: Your analysis of the current situation
- <plan>: Your plan for the next steps[[TWO_SPACES]]
- <commands>: Commands to execute using keystrokes format

Optional sections:
- <task_complete>: Include this tag if the task is complete. Can be:
  - <task_complete>true</task_complete> (task complete)
  - <task_complete>false</task_complete> (task not complete)
  - If not present, task is assumed not complete

COMMAND FORMAT:
Use the keystrokes format to avoid JSON parsing issues:
<keystrokes duration="0.1">simple command here</keystrokes>

IMPORTANT: The text inside keystrokes tags is sent exactly as typed to the terminal.
- NO JSON escaping needed
- NO quote escaping needed[[TWO_SPACES]]
- Write commands exactly as you would type them
- Use duration="0.1" for fast commands (ls, cd, grep)
- Use duration="1.0" for slower commands (find, python scripts)

⚠️⚠️⚠️ CRITICAL - FILE WRITING ⚠️⚠️⚠️
NEVER use heredoc syntax (cat << EOF, cat <<'EOF', cat >> file << EOF, etc.) as it WILL cause terminal hangs and timeouts!

ALWAYS use one of these methods instead:

1. Python (BEST - works for ANY content):
   python3 -c 'import sys; open("/path/to/file", "w").write(sys.argv[1])' 'your content here'
[[THREE_SPACES]]
   For multi-line, encode newlines in a Python one-liner:
   python3 -c 'from pathlib import Path; Path("/path/to/file").write_text("line1\nline2\nline3\n")'

2. printf for simple multi-line:
   printf '%s\n' 'line1' 'line2' 'line3' > /path/to/file

3. echo for single line:
   echo 'single line' > /path/to/file

4. tee for appending:
   echo 'new line' | tee -a /path/to/file

5. sed for inserting/replacing in existing files:
   sed -i 's/old/new/g' /path/to/file

DO NOT use: cat << EOF, cat <<'EOF', cat >> file << 'EOF', or any heredoc variant!

DEBUGGING & ADAPTIVE PROBLEM SOLVING:
When commands fail, reason through the problem systematically:

1. Understand the Environment:
   - Examine project structure and configuration files to understand the tooling
   - Check for dependency lock files, build configs, or package manifests
   - Identify which tools/runtimes are actually installed and available
[[THREE_SPACES]]
2. Analyze Failures Intelligently:
   - Read error messages carefully - they often tell you exactly what's wrong
   - "command not found" → Tool might not be in PATH, or wrong tool is being used
   - Permission errors → Check file permissions or try different approach
   - Missing dependencies → Understand the project's dependency management system
[[THREE_SPACES]]
3. Adapt Your Approach:
   - Don't just retry the same failing command repeatedly
   - If a provided command fails, investigate WHY and find the correct alternative
   - Look for evidence in the codebase: what tools does it actually use?
   - Try equivalent commands with different tools if one doesn't work
   - Test assumptions by exploring the environment before executing complex steps[[TODO_WORKFLOW]]

ENVIRONMENT:
- Working directory: /app (source code and task files location)

Task Description:
[[TASK_INSTRUCTION]]

Current terminal state:
Starting fresh - no previous commands executed"""

_TODO_EXAMPLES = """

<!-- Use tool_use blocks for the todo task list tool. The body is a JSON object. -->
<tool_use>
{"tool":"todo","action":"add","title":"Run the test suite","status":"todo"}
</tool_use>

<tool_use>
{"tool":"todo","action":"list"}
</tool_use>"""

_TODO_WORKFLOW = """

WORKFLOW WITH TODO TOOL:
- For larger tasks, first break the work into 3-8 concise subtasks using the todo tool (prefer bulk_add). Keep titles action-oriented and specific.
- At the beginning of each response, list the current todos to re-anchor your plan and context:
  <tool_use>
  {"tool":"todo","action":"list"}
  </tool_use>
- Choose the next item, set it to "inprogress" before executing shell commands, and mark it "done" when finished. Add or adjust items as you discover new work.
- Keep referring to the todo list to track progress and avoid repeating steps.

TODO TOOL USAGE:
- Tool name: "todo". Actions: add, list, update_status, delete, bulk_add.
- Allowed statuses: todo, inprogress, done.
- All examples:
  <tool_use>
  {"tool":"todo","action":"add","title":"Set up repository","status":"todo"}
  </tool_use>
  <tool_use>
  {"tool":"todo","action":"list"}
  </tool_use>
  <tool_use>
  {"tool":"todo","action":"update_status","id":1,"status":"inprogress"}
  </tool_use>
  <tool_use>
  {"tool":"todo","action":"update_status","title":"Set up repository","status":"done"}
  </tool_use>
  <tool_use>
  {"tool":"todo","action":"delete","id":1}
  </tool_use>
  <tool_use>
  {"tool":"todo","action":"delete","title":"Set up repository"}
  </tool_use>
  <tool_use>
  {"tool":"todo","action":"bulk_add","tasks":[
    {"title":"Create virtualenv"},
    {"title":"Install dependencies","status":"inprogress"}
  ]}
  </tool_use>"""

_DURATION_PATTERN = re.compile(r'\bduration=["\']([^"\']+)["\']')


def initial_prompt(instruction: str, *, todo_enabled: bool) -> str:
    """Return the pinned APEX-SWE initial prompt with its optional todo guide."""
    return (
        _BASE_PROMPT.replace(
            "[[TODO_EXAMPLES]]", _TODO_EXAMPLES if todo_enabled else ""
        )
        .replace("[[TODO_WORKFLOW]]", _TODO_WORKFLOW if todo_enabled else "")
        .replace("[[TWO_SPACES]]", "  ")
        .replace("[[THREE_SPACES]]", "   ")
        .replace("[[TASK_INSTRUCTION]]", instruction)
    )


def episode_prompt(
    step: int,
    initial: str,
    terminal: str,
    todos: str | None,
    action_results: list[dict[str, Any]] | None = None,
) -> str:
    """Return the pinned full-first, incremental-later episode prompt."""
    if not terminal or not terminal.strip():
        return initial if step == 1 else "No terminal output available."
    todos_section = f"\n\nTODO LIST (auto-included):\n{todos}" if todos else ""
    terminal_section = (
        f"CURRENT TERMINAL STATE:\n{terminal}{todos_section}\n\n"
        "Analyze the current terminal state above to understand what has been "
        "executed and what the current state is."
    )
    if action_results:
        terminal_section += "\n\nACTION RESULTS:\n" + json.dumps(
            action_results, ensure_ascii=False
        )
    if step != 1:
        return terminal_section + " Continue with your next actions."
    if "Note: You have a maximum" in initial:
        before, after = initial.split("Note: You have a maximum", maxsplit=1)
        return before + terminal_section + "\n\nNote: You have a maximum" + after
    return initial + "\n\n" + terminal_section


def _check_action_count(count: int) -> None:
    if count > MAX_ACTIONS:
        raise ValueError(f"action batch exceeds maximum of {MAX_ACTIONS}")


def _parsed_objects(candidates: list[str]) -> list[dict[str, Any]]:
    parsed: list[dict[str, Any]] = []
    for candidate in candidates:
        try:
            value = json.loads(candidate)
        except (json.JSONDecodeError, RecursionError):
            continue
        if isinstance(value, dict):
            parsed.append(value)
    return parsed


def _delimited_blocks(content: str, opening: str, closing: str) -> list[str]:
    """Extract delimited bodies with one forward scan."""
    blocks = []
    cursor = 0
    while (start := content.find(opening, cursor)) >= 0:
        body_start = start + len(opening)
        close_start = content.find(closing, body_start)
        if close_start < 0:
            break
        blocks.append(content[body_start:close_start])
        _check_action_count(len(blocks))
        cursor = close_start + len(closing)
    return blocks


def _keystroke_blocks(content: str) -> list[tuple[str, str]]:
    blocks = []
    cursor = 0
    opening = "<keystrokes"
    closing = "</keystrokes>"
    while (start := content.find(opening, cursor)) >= 0:
        open_end = content.find(">", start + len(opening))
        if open_end < 0:
            break
        close_start = content.find(closing, open_end + 1)
        if close_start < 0:
            break
        blocks.append(
            (
                content[start + len(opening) : open_end],
                content[open_end + 1 : close_start],
            )
        )
        _check_action_count(len(blocks))
        cursor = close_start + len(closing)
    return blocks


def parse_actions(content: str) -> list[dict[str, Any]]:
    """Parse APEX-SWE action formats in their pinned source precedence."""
    if len(content) > MAX_CONTENT_CHARS:
        raise ValueError(f"content exceeds maximum of {MAX_CONTENT_CHARS} characters")

    actions = []
    for attributes, body in _keystroke_blocks(content):
        command = body.strip()
        if not command:
            continue
        action: dict[str, Any] = {"tool": "terminal", "command": command}
        if duration_match := _DURATION_PATTERN.search(attributes):
            raw_duration = duration_match.group(1)
            try:
                action["duration"] = float(raw_duration)
            except ValueError:
                action["duration"] = raw_duration
        actions.append(action)
    _check_action_count(len(actions))

    tool_use_bodies = _delimited_blocks(content, "<tool_use>", "</tool_use>")
    raw_matches = [
        body.strip()
        for body in tool_use_bodies
        if body.strip().startswith("{") and body.strip().endswith("}")
    ]
    if raw_matches:
        _check_action_count(len(actions) + len(raw_matches))
        return actions + _parsed_objects(raw_matches)

    nested_matches: list[str] = []
    for body in tool_use_bodies:
        stripped = body.strip()
        if stripped.startswith("```json") and stripped.endswith("```"):
            nested = stripped[len("```json") : -len("```")].strip()
            if nested.startswith("{") and nested.endswith("}"):
                nested_matches.append(nested)
    if nested_matches:
        _check_action_count(len(actions) + len(nested_matches))
        return actions + _parsed_objects(nested_matches)

    array_matches = [
        body.strip()
        for body in _delimited_blocks(content, "```json", "```")
        if body.strip().startswith("[") and body.strip().endswith("]")
    ]
    if array_matches:
        try:
            batch = json.loads(array_matches[0])
        except (json.JSONDecodeError, RecursionError):
            return actions
        if not isinstance(batch, list):
            return actions
        _check_action_count(len(actions) + len(batch))
        return actions + [value for value in batch if isinstance(value, dict)]

    if actions:
        return actions

    bash_actions = []
    for block in _delimited_blocks(content, "```bash", "```"):
        command = "\n".join(line.strip() for line in block.split("\n") if line.strip())
        if command:
            bash_actions.append({"tool": "terminal", "command": command})
    _check_action_count(len(actions) + len(bash_actions))
    return actions + bash_actions


def is_complete(content: str) -> bool:
    """Recognize only the three case-insensitive source completion substrings."""
    markers = (
        "<task_complete>true</task_complete>",
        "task_complete>true<",
        "task_complete>true",
    )
    return any(marker in content.lower() for marker in markers)


class ApexTodo:
    """Manage a copied, in-memory APEX-SWE todo list."""

    def __init__(self, *, clock: Callable[[], datetime] | None = None) -> None:
        self._tasks: list[dict[str, Any]] = []
        self._next_id = 1
        self._valid_statuses = {"todo", "inprogress", "done"}
        self._clock = clock or datetime.now

    def execute(self, action: str, **kwargs: Any) -> dict[str, Any]:
        """Execute one source todo action and return mutation-isolated evidence."""
        try:
            result = self._execute(action, kwargs)
        except Exception as exc:
            result = {"success": False, "error": str(exc)}
        return deepcopy(result)

    def _execute(self, action: str, kwargs: dict[str, Any]) -> dict[str, Any]:
        if action == "add":
            title = self._title(kwargs.get("title"))
            status = self._status(kwargs.get("status"), default="todo")
            if title is None:
                return {"success": False, "error": "Missing parameter: title"}
            if status not in self._valid_statuses:
                return {"success": False, "error": f"Invalid status: {status}"}
            task = self._create_task(title, status)
            self._tasks.append(task)
            return {"success": True, "task": task}

        if action == "bulk_add":
            values = kwargs.get("tasks")
            if not isinstance(values, list):
                return {
                    "success": False,
                    "error": "Missing or invalid parameter: tasks (list required)",
                }
            added = []
            for value in values:
                if not isinstance(value, dict):
                    continue
                title = self._title(value.get("title"))
                status = self._status(value.get("status"), default="todo")
                if title is None or status not in self._valid_statuses:
                    continue
                task = self._create_task(title, status)
                self._tasks.append(task)
                added.append(task)
            return {"success": True, "tasks": added, "count": len(added)}

        if action == "list":
            return {
                "success": True,
                "tasks": self._tasks,
                "count": len(self._tasks),
            }

        if action == "update_status":
            status = self._status(kwargs.get("status"))
            if status not in self._valid_statuses:
                return {"success": False, "error": f"Invalid status: {status}"}
            found_task = self._find_task(kwargs)
            if found_task is None:
                return {"success": False, "error": "Task not found"}
            found_task["status"] = status
            found_task["updated_at"] = self._clock().isoformat()
            return {"success": True, "task": found_task}

        if action == "delete":
            found_task = self._find_task(kwargs)
            if found_task is None:
                return {"success": False, "error": "Task not found"}
            self._tasks = [
                value for value in self._tasks if value["id"] != found_task["id"]
            ]
            return {"success": True, "deleted": True, "id": found_task["id"]}

        return {"success": False, "error": f"Unknown action: {action}"}

    def render(self) -> str:
        """Render the source todo-list text used in later prompts."""
        if not self._tasks:
            return "(empty)"
        return "\n".join(
            f"- [{task.get('status', 'todo')}] #{task.get('id', '?')}: "
            f"{task.get('title', '')}"
            for task in self._tasks
        )

    @staticmethod
    def _title(value: Any) -> str | None:
        if not isinstance(value, str):
            return None
        title = value.strip()
        return title or None

    @staticmethod
    def _status(value: Any, *, default: str = "") -> str | None:
        if value is None or value == "":
            return default
        if not isinstance(value, str):
            return None
        return value.strip().lower()

    def _create_task(self, title: str, status: str) -> dict[str, Any]:
        now = self._clock().isoformat()
        task = {
            "id": self._next_id,
            "title": title,
            "status": status,
            "created_at": now,
            "updated_at": now,
        }
        self._next_id += 1
        return task

    def _find_task(self, selector: dict[str, Any]) -> dict[str, Any] | None:
        task_id = selector.get("id")
        title = selector.get("title") or None
        if type(task_id) is int:
            for task in self._tasks:
                if task["id"] == task_id:
                    return task
        if isinstance(title, str):
            for task in self._tasks:
                if task["title"] == title:
                    return task
        return None
