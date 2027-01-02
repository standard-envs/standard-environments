"""Checks that the checked-in guides say what the code and the UI they describe do."""

import importlib
import inspect
import json
import re
import tomllib
from functools import cache
from pathlib import Path
from typing import get_args

from typer.core import TyperGroup
from typer.main import get_command

from ge_api.analysis_targets import PluginLaunch
from ge_api.routers.judges import OWNERS_JUDGE_REASON
from ge_api.routers.runs import run_filters
from ge_api.schemas import (
    ImportedRunLabel,
    JobSubmitRequest,
    TrialTeamMemberRead,
)
from ge_api.services.api_keys import MAX_KEYS_PER_HOUR
from ge_api.services.data_removals import KEPT_DAYS
from ge_api.services.docs_content import walk_blocks
from ge_api.services.docs_seed import load_seed_guides
from ge_api.services.jobs import NO_STORED_ARCHIVE_REFUSAL
from ge_api.services.owner_key_spend import OWNER_KEYS_SPEND_REFUSAL
from ge_api.services.plugin_runs import NO_OWN_CREDENTIAL, plugin_launch
from ge_api.services.run_group_lanes import EXECUTION_LANES
from ge_api.services.run_visibility import AUDIENCES
from ge_cli._entry import main as se_entry
from ge_cli._push import publishable_files
from ge_cli.main import app as se_app
from ge_cli_core.sandbox_manifest import SandboxSection, read_sandbox
from ge_cli_core.secret_scan import ARCHIVE_SUFFIXES, MAX_TASK_TOML_BYTES
from ge_cli_core.task_layout import (
    MAX_BUNDLE_DECOMPRESSED_BYTES,
    MAX_BUNDLE_ENTRIES,
)
from ge_core.config import RunnerEnvironment
from ge_core.credentials.oauth_refresh import SUBSCRIPTION_REFRESH
from ge_core.gcp_batch.gpus import (
    DEFAULT_GPU_TYPES,
    GPU_OFFERINGS,
    builtin_memory_mib,
    builtin_vcpus,
)
from ge_core.harbor.import_environment import local_litellm_model_cost_map
from ge_core.harbor.launch_options import user_facing_launch_options
from ge_core.harbor.provider_support import PINNED_HARNESS_PROVIDER_SUPPORT
from ge_core.harbor.reviewed_hosts import REVIEWED_HOSTS
from ge_core.harbor.team_contract import FrozenSeat
from ge_core.harbor.team_evidence import parse_team_evidence
from ge_core.lanes import LANES
from ge_core.live.native_tail import MAX_SOURCE_BYTES
from ge_core.live.task_log import task_live_log
from ge_core.metering.payer import (
    OUTCOME_PAYERS,
    PAYER_ROWS,
    PLATFORM_FAILURE_REASONS,
    Payer,
)
from ge_core.models.credential import PROVIDER_DISPLAY_NAMES
from ge_core.models.task_secrets import TASK_SECRET_ENV_NAMES
from ge_core.ports.identity import ADMIN_ROLES, Role
from ge_core.run_plugins import load_plugins, plugins_root

# Preload Harbor's LiteLLM dependency before reading the pinned option declarations.
with local_litellm_model_cost_map():
    import harbor.llms.litellm_config  # noqa: F401


def test_an_extra_folders_guide_takes_over_the_slug_and_help_keys_it_names(tmp_path):
    """A replaced guide keeps its place, a new one goes last, no key is held twice."""
    extra = {
        "admin.json": {"slug": "settings-admin", "blocks": [], "targets": []},
        "new.json": {
            "slug": "new",
            "blocks": [],
            "targets": [{"key": "settings-credentials", "block_id": None}],
        },
    }
    (tmp_path / "docs_seed.json").write_text(json.dumps(list(extra)))
    for name, guide in extra.items():
        (tmp_path / name).write_text(json.dumps(guide))
    checked_in = load_seed_guides()

    loaded = load_seed_guides((tmp_path,))

    assert [g["slug"] for g in loaded] == [*(g["slug"] for g in checked_in), "new"]
    by_slug = {g["slug"]: g for g in loaded}
    assert by_slug["settings-admin"] == extra["admin.json"]
    assert by_slug["new"] == extra["new.json"]
    holders = [
        g["slug"]
        for g in loaded
        for target in g.get("targets", [])
        if target["key"] == "settings-credentials"
    ]
    assert holders == ["new"]
    untouched = {"settings-admin", "settings-credentials"}
    assert [g for g in checked_in if g["slug"] not in untouched] == [
        g for g in loaded if g["slug"] not in untouched | {"new"}
    ]


def test_plugins_guide_names_the_saved_mail_source_checks():
    """An administrator can tell what each Gmail check and action does."""
    text = _text(_block("settings-plugins", "settings-plugins-alert-triage-sources"))
    assert "whether the Gmail label exists" in text
    assert "whether a filter applies it to that sender" in text
    assert "whether the sender has mail" in text
    assert "Hover over the passing mail check to see the newest subject." in text
    assert "failed sign-in check" in text
    assert "Recheck" in text
    assert "Find senders" in text


def test_credentials_guide_says_where_a_saved_key_or_sign_in_goes():
    """The guide names the native-key path and makes no API-returns-nothing claim."""
    guide = next(g for g in load_seed_guides() if g["slug"] == "settings-credentials")
    text = {
        block["id"]: "".join(item.get("text", "") for item in block["content"])
        for block in guide["blocks"]
        if isinstance(block["content"], list)
    }
    receives = text["settings-credentials-what-a-run-receives-p"]
    assert (
        "a harness that can only use its provider's own key is given yours" in receives
    )
    assert "never your provider key" not in receives
    kept = text["settings-credentials-how-secrets-are-kept-p"]
    assert "no page shows one again" in kept
    assert "no page or API returns one" not in kept


def test_credentials_guide_explains_what_revoking_a_credential_stops():
    """The saved-key guide tells users that revocation stops queued and active work."""
    text = _text(
        _block("settings-credentials", "settings-credentials-what-a-run-receives-p")
    )

    assert (
        "Revoking a credential cancels queued plugin runs and wakes active plugin "
        "runs and Task QA chats that use it."
    ) in text
    assert (
        "Most stop at once; one that cannot be stopped at that moment is stopped "
        "by the next recovery check, which runs every five minutes by default."
    ) in text


def test_credentials_guide_sends_each_refreshed_sign_in_to_a_separate_login():
    """Each refreshed sign-in comes from its own login (ADR-0008): every home the guide
    sets runs that CLI as its command, and the row names the auth.json written there."""
    guide = next(g for g in load_seed_guides() if g["slug"] == "settings-credentials")
    shown = "\n".join(
        _inline(b["content"])
        for b in walk_blocks(guide["blocks"])
        if b["type"] == "codeBlock"
    )
    table = next(
        b
        for b in guide["blocks"]
        if b["id"] == "settings-credentials-add-a-credential-table"
    )
    rows = [
        ["".join(item["text"] for item in cell["content"]) for cell in row["cells"]]
        for row in table["content"]["rows"]
    ]
    homes_checked = 0
    for provider, _kind in SUBSCRIPTION_REFRESH:
        label = PROVIDER_DISPLAY_NAMES[provider]
        (where,) = [cells[1] for cells in rows if cells[0].startswith(f"{label} ")]
        named = re.fullmatch(r"(\S+) from a separate (\w+) login", where)
        assert named, (label, where)
        path, cli = named.groups()
        # A home set any other way would skip the checks below, so each one is quoted.
        values = re.findall(rf"{cli.upper()}_HOME=(\S*)", shown)
        assert all(re.fullmatch(r'"\$HOME/[^"]+"', v) for v in values), (label, values)
        for home, runs in set(
            re.findall(
                rf'{cli.upper()}_HOME="\$HOME/([^"]+)"([ \t]+{cli}(?=[\s|&;()<>]|$))?',
                shown,
            )
        ):
            assert runs, (label, home)
            homes_checked += 1
            assert path == f"~/{home}/auth.json", (label, path, home)
    # Review finding shown invalid: homes_checked counts only homes the guide's code
    # shows, so removing the Codex steps fails here; Grok's row is held to its wording
    # alone, because the guide shows no Grok login whose home its path could match.
    assert homes_checked


def test_credentials_guide_says_how_to_open_a_hidden_sign_in_folder():
    """The sign-in table names files inside dot folders, which file pickers hide, so the
    section says how a picker opens one."""
    table = _block(
        "settings-credentials", "settings-credentials-add-a-credential-table"
    )
    assert re.search(r"~/\.[^/\s]+/", _text(table))
    section = _section("settings-credentials", "settings-credentials-add-a-credential")
    for keys in ("Cmd+Shift+G", "Cmd+Shift+.", "Ctrl+H"):
        assert keys in section, keys


def test_credentials_guide_repeats_the_codex_sign_in_from_a_fresh_home():
    """A repeated Codex sign-in starts by deleting the old home, because
    `mkdir -p -m 700` leaves an existing folder's auth.json and mode as they were."""
    text = _text(
        _block("settings-credentials", "settings-credentials-codex-sign-in-upload")
    )
    assert "To sign in again later, delete the folder if it is still there" in text


def test_credentials_guide_replaces_a_codex_sign_in_with_edit():
    """Signing in again, in a browser or over SSH, ends in Edit on the saved credential;
    adding the new file saves a second copy, which Edit then refuses as a duplicate."""
    text = _text(
        _block("settings-credentials", "settings-credentials-codex-sign-in-upload")
    )
    assert (
        "run the commands above again, then open Edit on the saved credential, "
        "choose the new auth.json, and save" in text
    )
    assert "repeat these steps" not in text
    ssh = _text(
        _block("settings-credentials", "settings-credentials-codex-sign-in-ssh-copy")
    )
    assert (
        "and the copy below again, then open Edit on the saved credential, "
        "choose the new file, and save" in ssh
    )


# Review finding shown invalid (tautological): this guards the guide text In-app
# docs rule 1 requires, as this module's other guide tests do, and fails if that
# sentence is removed.
def test_retry_guide_says_the_regrade_limit_bounds_the_batch_read():
    """The retry guide states that a regrade limit bounds the Batch evidence read."""
    text = "".join(
        item.get("text", "")
        for item in _block("retry-and-rerun", "retry-and-rerun-group-regrade")[
            "content"
        ]
        if isinstance(item, dict)
    )
    assert "replacement limit also bounds the Batch evidence read" in text
    assert (
        "is refused without taking a slot, so the same press reads on to the next"
        " source until the limit is filled."
    ) in text
    assert "stays unread when an earlier source is refused for another reason" in text
    assert "graded from its trial still takes a slot" in text
    assert "listed as over the replacement limit." in text
    assert (
        "a later Regrade reaches them once the runs ahead of them no longer fill the"
        " limit."
    ) in text


def _block(slug: str, block_id: str) -> dict:
    """One block of a seeded guide, by id."""
    # Not cached: one load of every guide takes about 7 ms.
    guide = next(g for g in load_seed_guides() if g["slug"] == slug)
    return next(b for b in guide["blocks"] if b["id"] == block_id)


def _inline(content: list) -> str:
    """Join inline runs, following a link into its text."""
    return "".join(i.get("text") or _inline(i.get("content", [])) for i in content)


def test_hub_guide_keeps_draft_bookmarks_and_places_actions_in_my_benchmarks():
    """Old bookmarks still open Drafts, and both benchmark actions have a home."""
    guide = next(g for g in load_seed_guides() if g["slug"] == "tasks")
    assert guide["title"] == "Workspace"
    assert "tasks-new-draft" not in {target["key"] for target in guide["targets"]}
    assert "+ New task" not in json.dumps(guide["blocks"])
    assert _inline(_block("tasks", "tasks-new-task")["content"]) == "Drafts"
    drafts = _inline(_block("tasks", "tasks-new-task-p")["content"])
    assert "/tasks?section=tasks&tab=drafts" in drafts
    assert "Fork to edit" in drafts
    for key in ("tasks-create-custom-benchmark-p", "tasks-build-with-agent-note"):
        assert "My benchmarks" in _inline(_block("tasks", key)["content"])


def test_tasks_guide_explains_shared_benchmark_drafts_after_archive_and_refusal():
    """The Shared with me guide names both draft outcomes and the Retry action."""
    text = _inline(_block("tasks", "tasks-my-benchmarks-p")["content"])
    assert "Standard settings stay visible and saving is disabled" in text
    assert "Retry opens the saved benchmark after access returns" in text
    assert "start a new draft or reopen the archive confirmation" in text
    assert "task list also updates when tasks are added, removed, or replaced" in text


def test_tasks_guide_explains_prompt_recovery_after_downgrade():
    """The guide explains what opens when a downgrade closes retained recovery."""
    text = _inline(_block("tasks", "tasks-my-benchmarks-p")["content"])
    assert (
        "If you had retained instruction recovery open in Prompts, "
        "the workspace closes it and shows the committed prompt tree."
    ) in text


def test_tasks_guide_documents_the_eval_library_navigation_filters_and_states():
    """The Eval library guide covers its route, filters, rows, links and states."""
    guide = next(g for g in load_seed_guides() if g["slug"] == "tasks")
    assert "okf/adrs/adr-0132-persistent-left-navigation.md" in guide["source_refs"]
    assert "okf/adrs/adr-0072-evaluations-sidebar-navigation.md" in guide["source_refs"]
    assert "okf/architectures/trace-data.md" in guide["source_refs"]
    assert {"key": "tasks-eval-library", "block_id": "tasks-eval-library"} in guide[
        "targets"
    ]
    intro = _inline(_block("tasks", "tasks-p")["content"])
    assert "Eval library (/tasks?section=eval-library)" in intro
    heading = _block("tasks", "tasks-eval-library")
    assert heading["type"] == "heading"
    assert heading["content"][0]["text"] == "Eval library"
    text = _inline(_block("tasks", "tasks-eval-library-p")["content"])
    for phrase in (
        "/tasks?section=eval-library",
        "Refinement is not switched on yet.",
        "an access message",
        "Use Retry",
        "/tasks/evals/<evalId>#task-<taskId>",
        "Held for you",
        "No gate yet",
        "Needs setup",
        "Pull request",
        "Publication unconfirmed",
        "No files",
        "Files still running",
        "Files lost",
        "Show more",
    ):
        assert phrase in text, phrase
    filters = _inline(_block("tasks", "tasks-eval-library-filters-p")["content"])
    for phrase in (
        "Search",
        "Status",
        "Published",
        "Files",
        "All projects",
        "No eval library tasks yet.",
        "No tasks match.",
        "Refinement is unavailable. Try again later.",
        "nothing refreshes on a timer.",
    ):
        assert phrase in filters, phrase


def test_tasks_guide_describes_live_workflow_run_page():
    """The Hub guide covers the live workflow run page behavior."""
    guide = next(g for g in load_seed_guides() if g["slug"] == "tasks")
    assert "okf/adrs/adr-0079-live-agent-tracing.md" in guide["source_refs"]
    run = _inline(_block("tasks", "tasks-agent-traces-live-run-p")["content"])
    sessions = _inline(
        _block("tasks", "tasks-agent-traces-live-run-sessions-p")["content"]
    )
    agents = _inline(_block("tasks", "tasks-agent-traces-run-agents")["content"])
    stream = _inline(_block("tasks", "tasks-agent-traces-live-run-stream-p")["content"])
    assert "/tasks/workflows/<workflowId>/runs/<runId>" in run
    assert "Loading workflow run…" in run
    assert "This workflow run was not found." in run
    assert "Could not load this workflow run." in run
    assert "its length (from start to end, or to its last event while open)" in run
    assert "(<priced> of <total> sessions priced)" in run
    assert "<measured> of <total> sessions measured" in run
    assert "Agents table above the transcript" in sessions
    assert (
        "net tokens, cache hit percentage, model calls, tool calls and errors"
        in sessions
    )
    assert "(<measured> measured)" in sessions
    assert "Previous session and Next session buttons" in sessions
    assert "?session=<session_id>" in sessions
    assert "later run updates do not switch your selected lane" in sessions
    assert "measured_sessions, total_sessions, and measures" in agents
    assert "two model_calls and one usage record" in agents
    assert "Codex omits tool exit codes" in agents
    assert "once it finishes and is stored, not token by token" in stream
    assert "rows. Click + context" in stream
    assert (
        "reconnects by itself and carries on from the last step it received; "
        "nothing is lost or shown twice." in stream
    )
    assert (
        'If it cannot reconnect at once, it says "Stream lost. Reconnecting…" '
        "while it keeps trying." in stream
    )
    assert "If it stops with an error, an alert says why." in stream
    assert "Last-Event-ID" not in stream


def test_prompts_guides_say_edits_reach_the_repository_by_pull_request():
    """2026-12-11: Prompts writes only through a pull request (push_pull_request), and
    its tab shows for every benchmark a repository keeps, [prompts] or not."""
    row = _table("custom-benchmarks", "custom-benchmarks-tabs-table")["Prompts"]
    assert "Appears when a repository keeps the benchmark." in row
    # The button reads Push edits to GitHub once a pull is open (prompts-workspace.tsx).
    assert "Open pull request" in row
    assert "Push edits to GitHub" in row
    assert "or adds them to the one still open" not in row
    assert "never writes your default branch" in row
    assert "commit them to the repository" not in row
    repos = _inline(
        _block("settings-repositories", "settings-repositories-p")["content"]
    )
    assert "Open pull request" in repos
    assert "Push edits to GitHub" in repos
    assert "save an edit in" not in repos


def _table(slug: str, block_id: str) -> dict[str, str]:
    """A seeded table's body rows: each first cell to the rest of its row."""
    rows = _block(slug, block_id)["content"]["rows"][1:]
    cells = [[_inline(c["content"]) for c in row["cells"]] for row in rows]
    return {row[0]: " | ".join(row[1:]) for row in cells}


def test_task_format_names_the_shared_origin_an_allowlisted_antigravity_run_reaches():
    """2026-11-25: agy's eligibility host opens Google's shared API origin, so the
    network_mode row names each host the row added and what else it reaches."""
    row = _table("task-format", "task-format-task-toml-table")[
        "[environment] network_mode"
    ]
    added = REVIEWED_HOSTS["antigravity-cli"].added_inference
    assert added
    assert all(host in row for host in added)
    assert "Cloud Storage" in row


def test_task_format_gpu_row_names_every_offering_its_counts_and_the_default():
    """The gpus row lists each registered GPU type with the counts it sells, and
    the types a task naming none gets, in their order."""
    row = _table("task-format", "task-format-task-toml-table")[
        "[environment] gpus, gpu_types"
    ]
    for name, offering in GPU_OFFERINGS.items():
        *head, last = sorted(offering.machine_types)
        assert f"{name} {', '.join(map(str, head))} or {last}" in row
    assert "a task gets " + ", then ".join(DEFAULT_GPU_TYPES) in row


def test_task_format_gpu_row_sizes_the_vm_from_the_run_machine_type():
    """`phase_shapes` sizes a GPU VM from the run's machine type, so the row names
    that floor and never the task's vCPUs."""
    row = _table("task-format", "task-format-task-toml-table")[
        "[environment] gpus, gpu_types"
    ]
    assert "as many vCPUs as the run's CPU machine type" in row
    assert "the task's cpus and memory_mb do not size it" in row
    assert "task's vCPUs" not in row


def test_task_format_resource_row_exempts_a_gpu_phase_and_names_a100_sizes():
    """A GPU phase gets an empty launch need, so the resource row names that
    exception and the GPU row states each A2 size per GPU."""
    table = _table("task-format", "task-format-task-toml-table")
    resources = table["[environment] cpus, memory_mb, storage_mb"]
    assert "cpus and memory_mb do not size the VM of a phase with GPUs" in resources
    row = table["[environment] gpus, gpu_types"]
    for name in ("A100", "A100-80GB"):
        machine = GPU_OFFERINGS[name].machine_types[1][0]
        vcpus, mib = builtin_vcpus(machine), builtin_memory_mib(machine)
        assert vcpus is not None and mib is not None
        stated = f"{vcpus} vCPUs and {mib // 1024} GiB"
        assert f"an {name} VM comes with {stated}" in row


def test_task_format_gpu_row_states_an_a2_type_with_fewer_vcpus_per_gpu():
    """A2 types give 12 vCPUs per GPU except `a2-megagpu-16g`, so the row states
    that type's vCPU total."""
    row = _table("task-format", "task-format-task-toml-table")[
        "[environment] gpus, gpu_types"
    ]
    for name in ("A100", "A100-80GB"):
        for count, machines in GPU_OFFERINGS[name].machine_types.items():
            vcpus = builtin_vcpus(machines[0])
            assert vcpus is not None
            if vcpus != 12 * count:
                assert f"the {count}-GPU {name} VM has {vcpus} vCPUs in all" in row


def test_getting_started_signing_in_is_mode_aware_and_oauth_only():
    """Signing-in copy covers open and invite-only modes with Google or GitHub only."""
    block = _block("getting-started", "getting-started-signing-in-p")
    text = _inline(block["content"])
    assert "open sign-up" in text
    assert "invite-only" in text
    assert "Google or GitHub" in text
    assert "Terms" in text
    assert "email code" not in text.lower()


def test_getting_started_explains_analytics_coverage_and_both_choice_controls():
    """The analytics guide names both public surfaces and where to change consent."""
    block = _block("getting-started", "getting-started-analytics-choices-p")
    text = _inline(block["content"])
    assert "public pages on standardenvs.com and public guides" in text
    assert "Google Analytics stays off signed-in pages" in text
    assert "Analytics choices in the standardenvs.com footer" in text
    assert (
        "open Settings from the bottom-left account menu and press "
        "Analytics choices in the Settings sidebar"
    ) in text


def test_getting_started_defines_a_round_and_says_who_can_read_a_run():
    """Round is a core term, the roles table has every role, readers end at visitors."""
    core = _table("getting-started", "getting-started-core-concepts-table")
    assert core["Round"].startswith("One attempt at every evaluation")
    roles = _table("getting-started", "getting-started-roles-table")
    assert set(roles) == {role.value for role in Role}
    readers = list(_table("getting-started", "getting-started-run-readers-table"))
    assert readers[0] == "The account that launched it"
    assert readers[-1] == "A signed-out visitor"
    owner_only = _block("getting-started", "getting-started-run-readers-owner-only")
    assert "admins and devs included" in _inline(owner_only["content"])


#: Each readers-table row in order, with the words its rule carries. The words are
#: pinned on purpose: they are the rule a reader sees, so a reword updates this map.
_RUN_READERS = {
    "The account that launched it": ("own runs and run groups",),
    "An admin or dev": ("not owner-only",),
    "A benchmark's owner, sharees and, once it is published, every signed-in account": (
        "run groups and their runs",
    ),
    "A member of its shared organization": (
        "the organization's or public",
        "run groups where every run is",
        "not a draft's runs",
        "owner-only",
        "security review",
    ),
    "Any signed-in account": (
        "benchmark tasks",
        "accepted listed tasks",
        "returned to their parent",
        "not a draft's runs",
        "security review",
    ),
    "A signed-out visitor": (
        "completed, graded runs",
        "benchmark tasks",
        "returned forks",
    ),
}

#: The readers-table row each audience in run_visibility's AUDIENCES reads under.
_AUDIENCE_ROWS = {
    "evidence": "An admin or dev",
    "signed_in": "Any signed-in account",
    "public": "A signed-out visitor",
}


def test_getting_started_run_readers_table_states_each_audiences_rule():
    """Every reader row and its rule, with the audience rows widest first, which is
    AUDIENCES reversed."""
    rows = _table("getting-started", "getting-started-run-readers-table")
    assert list(rows) == list(_RUN_READERS)
    for reader, words in _RUN_READERS.items():
        for word in words:
            assert word in rows[reader].lower(), (reader, word)
    assert set(_AUDIENCE_ROWS) == set(AUDIENCES)
    widest_first = [_AUDIENCE_ROWS[audience] for audience in reversed(AUDIENCES)]
    assert [row for row in rows if row in widest_first] == widest_first
    named = set(_AUDIENCE_ROWS["evidence"].lower().split())
    others = {role.value for role in set(Role) - set(ADMIN_ROLES)}
    assert {role.value for role in ADMIN_ROLES} <= named
    assert not named & others


def test_run_setup_run_on_row_names_every_execution_lane():
    """A lane added to EXECUTION_LANES fails here until the Run on row names it."""
    run_on = _table("run-setup", "run-setup-execution-table")["Run on"]
    for lane in EXECUTION_LANES:
        assert lane.label in run_on


def test_runs_guide_names_every_get_runs_parameter():
    """A filter added to `run_filters` fails here until the Runs guide's filter list
    names its query parameter, so a reader can ask for it."""
    blocks = next(g for g in load_seed_guides() if g["slug"] == "runs")["blocks"]
    start = next(i for i, b in enumerate(blocks) if b["id"] == "runs-row-updates")
    named = set()
    for each in blocks[start + 1 :]:
        if each["type"] == "heading":
            break
        named |= {i["text"] for i in each["content"] if i["styles"].get("code")}
    for parameter in [*inspect.signature(run_filters).parameters, "sort", "order"]:
        assert parameter in named


def test_benchmark_guides_explain_rest_leaderboard_filters():
    """Keep both guides aligned with the accepted query and its validation limits."""
    from ge_api.routers.leaderboard_filters import parse_facet_filters
    from ge_api.services.leaderboard_facets import (
        MAX_SEAT_CHOICES,
        MAX_SEAT_FILTERS,
        MAX_SEAT_FILTERS_BYTES,
        MAX_SEAT_LABEL_KEYS,
    )

    for slug in ("benchmarks", "custom-benchmarks"):
        guide = next(g for g in load_seed_guides() if g["slug"] == slug)
        text = " ".join(_text(b) for b in guide["blocks"] if b["type"] == "paragraph")
        for name in inspect.signature(parse_facet_filters).parameters:
            assert name in text, (slug, name)
        for rule in (
            f"{MAX_SEAT_FILTERS_BYTES:,} UTF-8 bytes",
            f"{MAX_SEAT_FILTERS} distinct predicates",
            f"{MAX_SEAT_LABEL_KEYS} label lists",
            f"{MAX_SEAT_CHOICES} choices",
            "same seat",
            "without NUL",
            "original ranks",
            "Building",
        ):
            assert rule in text, (slug, rule)


def test_custom_benchmark_guide_explains_reader_updates():
    """Distinguish a pending score from an access change on shared leaderboards."""
    stored = _inline(
        _block("custom-benchmarks", "custom-benchmarks-model-groups-stored")["content"]
    )
    assert "Scores are still updating." in stored
    assert "your own private run" in stored
    assert "revokes your access" in stored


def test_benchmarks_guide_explains_empty_standard_task_qa():
    """The evidence guide explains a Standard start without saved groups."""
    evidence = _inline(_block("benchmarks", "benchmarks-task-qa-evidence")["content"])
    assert (
        "When Standard has no active or saved group, a new conversation starts "
        "from the benchmark's tasks." in evidence
    )


def test_benchmarks_guide_explains_task_qa_controls():
    """The Task QA section explains feedback buttons, Width popover, and Escape."""
    controls = _inline(_block("benchmarks", "benchmarks-task-qa-controls")["content"])
    assert (
        "Useful and Needs work feedback buttons directly beneath the response"
        in controls
    )
    assert (
        "Width in the header to open the Panel width slider "
        "(360px to 1000px in 20px steps"
    ) in controls
    assert "Press Escape to close the Width popover or an open disclosure" in controls
    assert "returns focus to the trigger button" in controls
    assert "Tab and Shift+Tab move through its own controls" in controls


def test_benchmarks_guide_says_what_releases_a_held_round():
    """Complete this round keeps its round until Cancel or Done, whatever the launch's
    outcome, and a withdrawal, Building recovery and SE Analyze round removal follow."""
    held = _inline(_block("benchmarks", "benchmarks-open-a-benchmark-p")["content"])
    assert "Its launch and missing-task pages stay on that round" in held
    assert (
        "until you press Cancel, or Done beside the launch's result, whether it "
        "launched, was refused or failed"
    ) in held
    assert "switching the model group audience or the comparison group" in held
    assert "Signed-in readers see the stored Standard rounds live" in held
    assert (
        "a fresh API read after a live disconnect clears the rows it had shown" in held
    )
    assert (
        "While a dataset's first build, a publish rebuild or the rebuild after a "
        'withdrawal is running, the leaderboard shows "Building this leaderboard; it '
        'appears here when the build finishes." and refreshes itself with the rebuilt '
        "rounds when the build finishes, so you don't need to reload the page."
    ) in held
    assert "A withdrawal clears any rows the page had shown at once" in held
    assert "the API snapshot returns at most 1,000 completed rounds" in held
    assert (
        "If that held round is withdrawn, its confirm closes, its rows disappear"
        in held
    )
    assert "the page shows the Building message until the rebuilt board answers" in held
    assert "the withdrawn round does not come back" in held
    analyze = _inline(_block("analyze", "analyze-se-analyze-p")["content"])
    assert (
        "finished run groups and completed stored rounds together, newest first"
        in analyze
    )
    assert "Signed-in readers see the stored rounds live" in analyze
    assert "the API snapshot returns at most 1,000 completed rounds" in analyze
    assert (
        "A signed-in live read filters the published board's header to its "
        "completed rounds"
    ) in analyze
    assert "that live header still carries the board's incomplete rounds" in analyze
    assert (
        "If a round is withdrawn, it leaves the list, any saved "
        "selection of it and any launch target"
    ) in analyze
    assert "even while run-group reads are still pending" in analyze
    assert "eligible run groups stay selectable" in analyze
    assert (
        "Refresh rereads run groups and, when the list is reading the dataset "
        "board from the API, the dataset snapshot too."
    ) in analyze


def test_analyze_guide_explains_a_published_benchmarks_shared_board():
    """Metrics says which selections share a board, what it counts, how it updates
    and its fallback."""
    shared = _inline(_block("analyze", "analyze-metrics-shared")["content"])
    assert (
        "On a published custom benchmark that is not archived or being deleted"
        in shared
    )
    assert (
        "a group or saved model setup with a stored shared board shows that one board"
        " to every signed-in reader, its owner included"
    ) in shared
    assert "every run it counts is one any signed-in reader may see" in shared
    assert "no task on it would show as hidden" in shared
    assert "an owner's private reports never change them" in shared
    assert "no shared board reads the board with your own access" in shared
    assert "the shared board updates by itself on an open page" in shared
    assert (
        "while new scores, a regrade or a public re-run recalculate it, an open page"
        " keeps the last charts and says they are being recalculated"
    ) in shared
    assert (
        "a page opened before the new ones are stored shows Building this board"
        in shared
    )
    assert "takes the shared charts off until the new ones are stored" in shared
    assert (
        "a task or run the board counts is withdrawn or made private, the page"
        in shared
    )
    assert "even while it is being recalculated" in shared
    assert (
        "the page asks the server, which still answers with the shared board" in shared
    )
    assert "reload to see a recalculated one" in shared
    assert "takes the shared board off as soon as that change reaches it" in shared
    assert "then reads the board with your own access" in shared
    assert (
        "benchmark owners and admins receive their own stored authorized board over"
        " the same live connection"
    ) in shared
    assert (
        "Public dataset groups and setups deliver stored authorized boards over the"
        " same live connection to signed-in readers and admins, and custom dataset"
        " groups and setups deliver them to their creators."
    ) in shared
    note = _inline(_block("analyze", "analyze-metrics-note")["content"])
    assert (
        "Building this board can show between taking the old board off and storing"
        " the recalculated one"
    ) in note
    choices = _inline(_block("analyze", "analyze-metrics-choices")["content"])
    assert "a published benchmark's shared board is taken off the page" in choices
    claims = _inline(_block("analyze", "analyze-outcome-invented-claims")["content"])
    assert (
        "reports any signed-in reader may read and are the same for everyone" in claims
    )
    assert (
        "A shared board's card changes only when the shared board is stored again"
        in claims
    )


def test_analyze_guide_says_where_a_finished_report_opens():
    """SE Analyze describes opening, dismissal and file selection."""
    where = _inline(_block("analyze", "analyze-se-analyze-where")["content"])
    assert "/benchmarks/analyses/" in where
    assert "View analysis" in where
    assert "a report closes when the rebuilt page no longer contains its group" in where
    assert "An open file stays selected when another group is renamed" in where
    assert "or when the last group is deleted" in where
    assert "or when the same evidence is reordered" in where


def test_analyze_and_trial_guides_explain_byok_model_labels():
    """The guides say labels show the model alone and the record keeps the route."""
    analyze = _inline(_block("analyze", "analyze-se-analyze-p-2")["content"]).lower()
    assert (
        "openai/byok/anthropic/claude-haiku-5-5 appears as claude-haiku-5-5" in analyze
    )
    assert "saved model record keeps the full route" in analyze
    judge = _inline(_block("analyze", "analyze-judge-p")["content"]).lower()
    alone = "a judge label shows the model alone, without the openai/byok/ route"
    assert f"{alone} or the provider" in judge
    assert "one judge for each model and recorded reasoning effort" in judge
    assert "count only grades that gave a score" in judge
    trial = _inline(_block("read-a-trial", "read-a-trial-grades-p")["content"]).lower()
    assert f"{alone} or the provider" in trial
    assert "grading record keeps the full route" in trial
    # The two resellers whose model ids carry a maker, which `displayModelName` keeps.
    for guide in (judge, trial):
        assert "openrouter or gradiated judge keeps the model maker's name" in guide
        assert "anthropic/claude-haiku-5-5 or z-ai/glm-5.3" in guide


def test_trace_guide_distinguishes_dependency_arrays_from_draft3_strings():
    """Trace docs distinguish schema arrays from Draft 3 dependency strings."""
    traces = _table("read-a-trial", "read-a-trial-table")["Traces"]
    assert (
        "With saved composite-credential context, dependency property-name arrays"
        " keep their list shape regardless of `$schema`"
    ) in traces
    assert "each entry is subject to ordinary credential scrubbing" in traces
    assert (
        "With saved composite-credential context, an unambiguous Draft 3 declaration"
        in traces
    )
    assert (
        "either URI spelling preserves dependency strings as property names" in traces
    )
    assert (
        "missing, ambiguous or other dialects use strict scalar scrubbing"
    ) in traces
    assert (
        "Without saved composite-credential context, dependency strings receive"
        " ordinary scalar scrubbing"
    ) in traces


# Like test_product_name.py, these tests read web sources
# to pin the labels a guide quotes.
ROOT = Path(__file__).resolve().parents[3]
WEB = ROOT / "web" / "src"
AGENTS = ROOT / "services" / "api" / "src" / "ge_api" / "services" / "agents.py"

#: What the agent roster says of a route on the owner's keys (services/agents.py).
ROSTER_OWNER_REASON = "This harness runs only on the owner's own key."

_PAYER_WORDS = {Payer.USER: "You", Payer.PLATFORM: "The platform"}

#: The words the platform's failure row uses for each reason the platform pays.
#: The payer test's set check fails when a reason has no words here.
_PLATFORM_REASON_WORDS = {
    "sandbox_startup_loss": "sandbox did not start",
    "worker_lease_loss": "lost its lease",
    "capacity_unavailable": "no capacity",
    "platform_failure": "the platform itself failed",
    "runner_image_stale": "was stale",
    "runner_image_preparation_failed": "could not be prepared",
    "runner_code_unavailable": "runner code was missing",
    "gpu_shape_mismatch": "GPU shape did not fit",
    "terminal_result_processing_failed": "could not be processed",
    "run_result_missing": "ended with no result",
}

#: The same for the catch-all row, one entry per reason the user pays in PAYER_ROWS.
_USER_REASON_WORDS = {
    "rate_limit": "rate limit or error",
    "transient_provider_5xx": "rate limit or error",
    "authentication_failure": "configuration or credential",
    "configuration_failure": "configuration or credential",
    "schema_failure": "task or schema fault",
    "task_contract_failure": "task or schema fault",
    "void_trial": "void",
    "cancelled_trial": "cancelled trial",
    "cancelled": "cancelled trial",
    "model_failure": "model failure",
    "valid_zero_score": "zero score",
    "verifier_rejection": "verifier's rejection",
    "completed_unscored": "nothing scored",
}


def _text(block: dict) -> str:
    """A block's text: its inline runs, or every cell of a table in row order."""
    content = block.get("content") or []
    if isinstance(content, dict):
        rows = content["rows"]
        return " ".join(_inline(c["content"]) for r in rows for c in r["cells"])
    return _inline(content)


def _section(slug: str, heading_id: str) -> str:
    """The text under a heading, up to the next heading of its level or above."""
    blocks = next(g for g in load_seed_guides() if g["slug"] == slug)["blocks"]
    start = next(i for i, b in enumerate(blocks) if b["id"] == heading_id)
    level = blocks[start]["props"]["level"]
    text = []
    for each in blocks[start + 1 :]:
        if each["type"] == "heading" and each["props"]["level"] <= level:
            break
        text.append(_text(each))
    return " ".join(text)


def test_run_setup_who_pays_table_follows_each_lane_and_cost():
    """Each lane reads metered as LANES says, and every cost has a row."""
    rows = _table("run-setup", "run-setup-who-pays-table")
    # There is no gke row on purpose: LANES has none, as the docker lane serves gke
    # (ge_core/lanes.py), so the Local Docker row covers it.
    for lane in EXECUTION_LANES:
        metered = LANES[RunnerEnvironment(lane.provider)].meters_compute
        row = next(v for k, v in rows.items() if lane.label in k)
        assert row.startswith("Metered" if metered else "Not metered"), lane.label
    assert rows["Model calls on your own sign-in or API key"].startswith("You")
    assert rows["Model calls on the owner's keys"].startswith("The owner")
    assert rows["Model calls on a self-hosted server"].startswith("No one")
    assert rows["Plugin runs and Task QA chats"].startswith("Metered")


def test_run_setup_payer_table_follows_the_payer_rule():
    """Outcomes name their payers, and the platform's failure row every reason."""
    rows = _table("run-setup", "run-setup-attempt-payer-table")
    for outcome, payer in OUTCOME_PAYERS.items():
        row = rows[outcome.value.replace("_", " ").capitalize()]
        assert row.startswith(_PAYER_WORDS[payer]), outcome
    by_platform = {r.reason for r in PAYER_ROWS if r.payer is Payer.PLATFORM}
    assert by_platform | PLATFORM_FAILURE_REASONS == set(_PLATFORM_REASON_WORDS)
    platform_row = rows["Failed because of the platform"]
    assert platform_row.startswith(_PAYER_WORDS[Payer.PLATFORM])
    for words in _PLATFORM_REASON_WORDS.values():
        assert words in platform_row, words
    by_user = {r.reason for r in PAYER_ROWS if r.payer is Payer.USER}
    assert by_user == set(_USER_REASON_WORDS)
    other = rows["Failed for any other reason"]
    assert other.startswith(_PAYER_WORDS[Payer.USER])
    assert "any failure the platform did not cause" in other.lower()
    for words in _USER_REASON_WORDS.values():
        assert words in other, words
    assert rows["Launched by no account"].startswith(_PAYER_WORDS[Payer.PLATFORM])


def test_run_setup_quotes_each_refusal_of_the_owners_keys():
    """The words each surface shows for the owner's keys are in the guide as written."""
    # The guide says only the owner: may_spend_owner_keys also lets a local dev-header
    # fixture spend, a mode with no accounts to read a guide.
    text = _section("run-setup", "run-setup-owner-keys")
    refusals = (
        OWNER_KEYS_SPEND_REFUSAL,
        OWNERS_JUDGE_REASON,
        ROSTER_OWNER_REASON,
        NO_OWN_CREDENTIAL,
    )
    for refusal in refusals:
        assert refusal in text, refusal
    # agents.py raises the roster's reason as an inline literal, so read it there.
    assert ROSTER_OWNER_REASON in AGENTS.read_text()


def test_run_setup_quotes_the_refusal_of_a_version_with_no_archive():
    """The guide quotes the words the launch refusal raises, as the API raises them."""
    assert NO_STORED_ARCHIVE_REFUSAL in _section("run-setup", "run-setup-execution")


def test_credentials_guide_sends_compute_questions_to_who_pays():
    """Credentials links Who pays rather than restating how compute is metered."""
    lead = _block("settings-credentials", "settings-credentials-p")["content"]
    assert any(run.get("href") == "/docs/run-setup" for run in lead)
    assert "meters container compute" not in _inline(lead)


def test_cli_guide_covers_sandbox_settings_and_has_a_valid_example() -> None:
    """The local check has a usable example, field reference and error guidance."""
    text = _section("cli", "cli-sandbox-check")
    assert "se sandbox check [PATH]" in text and "exit code 2" in text
    example = _text(_block("cli", "cli-sandbox-example"))
    section = read_sandbox(example.encode())
    assert section is not None
    assert section.dockerfile == "Dockerfile" and section.disk_gb == 30
    for name, value in section.model_dump().items():
        assert re.search(rf"\b{name}\b", text), name
        if isinstance(value, dict):
            for field in value:
                assert re.search(rf"\b{field}\b", text), field


def test_cli_guide_tells_a_refused_workflow_key_to_get_a_new_one():
    """The in-app guide says a refused workflow key needs a new key, not a copy."""
    text = _inline(_block("cli", "cli-workflow-p")["content"])
    assert (
        "create a new key for that workflow. "
        "A key made under Settings > API keys belongs to no workflow." in text
    )
    assert "copy both the ID and key" not in text


def test_cli_guide_says_how_to_make_a_workflow_its_key_and_add_the_plugin():
    """The live tracing steps name the page's controls, key prompts and plugin."""
    text = _section("cli", "cli-workflow")
    assert "Create a key under Settings → API keys" in text
    assert "when se auth asks for it; a workflow's key works too." in text
    assert (
        "/plugin marketplace add standard-envs/live-traces\n/plugin install live-traces"
    ) in text
    assert "open Hub → Workflows and select Create workflow" in text
    assert "reopen the panel with Setup on the workflow" in text
    assert "se workflow connect asks for your workflow-mapped API key" in text
    assert "create the key with Create key in the workflow's Setup" in text
    assert 'se workflow connect "<workflow name>"' in text


def test_cli_guide_says_which_release_the_workflow_section_needs():
    """The section states one floor, 0.2.4, for every command it names."""
    # Literal, not the pin: what the section needs does not move with each release.
    text = _inline(_block("cli", "cli-workflow-key-p")["content"])
    assert "(this section needs standardenvs 0.2.4 or later)" in text


def test_cli_guide_gives_both_install_commands_and_keeps_checkout_setup():
    """Check both PyPI install commands and the checkout setup."""
    declared = tomllib.loads((ROOT / "cli" / "pyproject.toml").read_text())
    floor = declared["project"]["requires-python"].removeprefix(">=")
    install = _inline(_block("cli", "cli-set-up-p")["content"])
    assert "not published" not in install
    expected_install = "uv tool install --upgrade standardenvs"
    assert _inline(_block("cli", "cli-install-uv")["content"]) == expected_install
    assert (
        _inline(_block("quickstart", "quickstart-install-uv")["content"])
        == expected_install
    )
    assert (
        _inline(_block("cli", "cli-install-pip")["content"])
        == "pip install --upgrade standardenvs"
    )
    check = _inline(_block("cli", "cli-install-check")["content"])
    assert "se --help" in check
    assert "se task init" in check and "pip" in check and "Harbor 0.28.0" in check
    checkout = _inline(_block("cli", "cli-checkout")["content"])
    assert "checkout" in checkout and "clone" in checkout
    assert f"Python {floor}" in install
    scripts = declared["project"]["scripts"]
    for name in ("se", "ge"):
        assert name in scripts, name
        # Review finding shown invalid: the scripts hold a plain module:attribute
        # target, so no other entry-point form needs parsing.
        module, _, attribute = scripts[name].partition(":")
        assert getattr(importlib.import_module(module), attribute) is se_entry, name
    assert "doctor" in {command.name for command in se_app.registered_commands}
    setup = _inline(_block("cli", "cli-set-up-code")["content"])
    assert "uv sync" in setup and "uv run se doctor" in setup
    assert "docker" in _inline(_block("cli", "cli-set-up-p-2")["content"])
    # The other guides write bare `se`, which a checkout has only inside its .venv.
    path = _inline(_block("cli", "cli-set-up-p-3")["content"])
    assert "uv run se" in path and ".venv" in path
    # Their paths are relative to where you run, so tasks in another repository run
    # `se` from there, through the checkout's .venv or `uv run --project`.
    assert "relative to the folder you run from" in path
    assert "another repository" in path and "uv run --project <checkout> se" in path


#: The guides that used to say the CLI is not published, and the block each said it in.
_CLI_INSTALL_BLOCKS = {
    "grading": "grading-programmatic-criteria-cli",
    "import-from-github": "import-from-github-mark-tasks-as-validated-cli",
    "mcp-catalog": "mcp-catalog-push-pull-p",
    "settings-api-keys": "settings-api-keys-use-it-with-the-cli-install",
    "validate-and-push": "validate-and-push-create-and-upload-cli",
    "harnesses": "harnesses-my-harnesses-li-3",
}


def test_guides_say_se_installs_from_pypi_and_pin_no_version():
    """Each guide that runs `se` says it installs from PyPI and names no version."""
    for slug, block_id in _CLI_INSTALL_BLOCKS.items():
        text = _inline(_block(slug, block_id)["content"])
        assert "not published" not in text, slug
        assert "Install it from PyPI" in text, slug
        assert "standardenvs==" not in text, slug


def test_api_keys_guide_says_linkedin_is_optional():
    """Creating a key needs both names; LinkedIn stays optional, as the profile save
    treats it."""
    text = _inline(
        _block("settings-api-keys", "settings-api-keys-create-a-key-p")["content"]
    )
    assert "First name" in text and "Last name" in text
    assert "LinkedIn is optional" in text
    assert "and LinkedIn" not in text


def test_sandboxes_guide_says_who_launches_and_covers_github_and_catchup():
    """The released app lets only the platform owner launch, a GitHub trigger takes the
    four events, and a missed schedule run starts within 10 minutes."""
    who = _inline(_block("sandboxes", "sandboxes-who-launches")["content"])
    assert who == "On the released app, only the platform owner can launch a sandbox."
    github = _section("sandboxes", "sandboxes-trig-github")
    for event in ("PR opened", "Comment", "Issue labeled", "Push"):
        assert event in github, event
    assert "case-sensitive" in github and "deleted branch does not fire" in github
    assert "github" in _inline(_block("sandboxes", "sandboxes-trig-source")["content"])
    catchup = _inline(_block("sandboxes", "sandboxes-schedules-catchup-p")["content"])
    assert "within the last 10 minutes" in catchup


def test_sandboxes_guide_documents_command_triggers_and_webhook_label():
    """Command triggers, timeout stop override and the Webhook label match the app."""
    source = _inline(_block("sandboxes", "sandboxes-trig-source")["content"])
    for kind in ("command", "webhook", "linear", "github"):
        assert kind in source, kind

    intents = _inline(_block("sandboxes", "sandboxes-trig-intents")["content"])
    assert "Only for these event names" in intents
    assert (
        "The `intent` your sender puts in the event. Leave empty to take every event."
        in intents
    )
    assert "This trigger takes no intents." in intents
    assert "Take every intent" in intents

    busy = _inline(_block("sandboxes", "sandboxes-trig-busy")["content"])
    assert "event triggers" in busy.lower()
    prompt = _inline(_block("sandboxes", "sandboxes-trig-prompt")["content"])
    assert "event triggers" in prompt.lower()

    end = _inline(_block("sandboxes", "sandboxes-end-p")["content"])
    assert "Command trigger" in end and 'on_timeout = "stop"' in end

    command = _section("sandboxes", "sandboxes-trig-command")
    for phrase in (
        "Name",
        "Setup",
        "Sandbox command",
        "Starting command",
        "Saved prompt",
        "default",
        "start.command",
        "lane-start {name}",
        "-2",
        "Runs as",
        "Play",
        "Confirm and save",
        "Tailscale",
        "SE_PROMPT",
        "Clear",
        "Retry",
        "503",
        "Starting",
        "Building",
        "Open",
        "Sandbox unavailable",
        "resumed",
        "builder time",
        "silent fallback",
        "on_timeout",
    ):
        assert phrase in command, phrase
    assert "—" not in command


def test_sandboxes_guide_covers_48h_expiry_and_list_columns():
    """The guide offers 48h expiry and Extend and documents the list's columns."""
    expiry = _text(_block("sandboxes", "sandboxes-launch-expiry"))
    for phrase in (
        "1, 4, 12, 24 and 48 hours",
        "Schedules offer the same choices",
        "+48 h",
    ):
        assert phrase in expiry, phrase
    table = _section("sandboxes", "sandboxes-list-head")
    for phrase in (
        "Columns",
        "Name always stays visible",
        "Total cost",
        "Time left",
        "compute and storage charges so far",
        "customer-paid outbound data charges",
        "Kept ",
    ):
        assert phrase in table, phrase


def test_workflow_setup_offers_the_three_ways_to_trace_a_run():
    """Trace your first run names live calls, one hosted trial and saved uploads, and
    the CLI guide links it."""
    text = _section("workflow-setup", "workflow-setup-trace")
    assert "se trace live" in text and "se trace trial <trial_id>" in text
    assert "is unsupported" in text
    assert "se traces push <path>... --folder <name>" in text
    link = _block("cli", "cli-trace-first-run")["content"]
    assert any(
        i["type"] == "link" and i["href"] == "/docs/workflow-setup" for i in link
    )


def test_every_guide_that_runs_se_links_the_cli_setup_before_its_first_command():
    """A reader learns where `se` comes from before the first `$ se` command of any
    guide, and the push, API-key and harness guides are among those checked."""
    checked = set()
    for guide in load_seed_guides():
        blocks = list(walk_blocks(guide["blocks"]))
        runs = [
            i
            for i, b in enumerate(blocks)
            if b["type"] == "codeBlock"
            and re.search(r"^\$ se\b", _inline(b["content"]), re.M)
        ]
        if guide["slug"] == "cli" or not runs:
            continue
        checked.add(guide["slug"])
        # A block that links the CLI guide and names its Set up, not any other link.
        pointers = [
            b
            for b in blocks[: runs[0]]
            if isinstance(b["content"], list)
            and any(
                i["type"] == "link" and i["href"] == "/docs/cli" for i in b["content"]
            )
            and "Set up" in _inline(b["content"])
        ]
        assert pointers, guide["slug"]
    assert {"validate-and-push", "settings-api-keys", "harnesses"} <= checked


def test_mcp_catalog_guide_explains_the_cli_push_and_pull():
    """A catalogue admin sees how to publish and fetch a server with `se mcp`."""
    text = _section("mcp-catalog", "mcp-catalog-push-pull")
    assert "se auth --url https://<site>/api/ge" in text
    assert "se mcp push" in text and "--transport" in text
    assert "se mcp pull" in text and "admin API key" in text
    guide = next(g for g in load_seed_guides() if g["slug"] == "mcp-catalog")
    assert "okf/architectures/mcp-catalog.md" in guide["source_refs"]


def test_harnesses_guide_checks_pull_manifest_before_initializing():
    """Catalog and private-version pulls get instructions matching their manifests."""
    text = _section("harnesses", "harnesses-my-harnesses")
    assert "Private-version pulls contain [harness] metadata" in text
    assert "Catalog source pulls may lack [harness]" in text
    assert (
        "run se harness init [folder] --no-adapter only if the table is absent" in text
    )
    assert "If it is present, skip init and edit it directly" in text


def test_plugins_guide_says_how_skill_refinement_is_reached():
    """Switch defaults match plugin_launch, and the controls named exist in the UI."""
    root = plugins_root()
    assert root is not None
    found = {p.manifest.title: p for p in load_plugins(root)}
    names = {
        PluginLaunch.EVERYONE: "Everyone",
        PluginLaunch.ADMINS: "Admins only",
        PluginLaunch.OFF: "Off",
    }
    rows = _table("settings-plugins", "settings-plugins-skill-refinement-table")
    for title in ("Task QA", "Skill refinement"):
        default = names[plugin_launch(found[title], None)]
        assert rows[title].startswith(default), title
    chat = (WEB / "components" / "task-qa" / "conversation.tsx").read_text()
    panel = (WEB / "components" / "task-qa" / "refinement.tsx").read_text()
    text = _section("settings-plugins", "settings-plugins-skill-refinement")
    for control, source in (
        ("Refine skills", chat),
        ("Prepare proposal", chat),
        ("Launch refinement", panel),
    ):
        assert control in source and control in text, control


def test_tasks_guide_quotes_the_repository_link_as_the_page_and_api_say_it():
    """A label or refusal reworded in the code has to be reworded in the guide."""
    services = ROOT / "services" / "api" / "src" / "ge_api"
    page = (WEB / "components" / "workflow-repository.tsx").read_text()
    browser = (WEB / "components" / "source-browser.tsx").read_text()
    tree = (WEB / "components" / "file-tree.tsx").read_text()
    link = (services / "services" / "workflow_repositories.py").read_text()
    sources = (services / "services" / "repo_sources.py").read_text()
    routes = (services / "routers" / "repo_sources.py").read_text()
    workflows = (services / "routers" / "workflows.py").read_text()
    core = ROOT / "packages" / "ge-core" / "src" / "ge_core"
    github = (core / "github_app.py").read_text()
    text = _section("tasks", "tasks-agent-traces-repository")
    for words, source in (
        ("None linked.", page),
        ("whole repository", page),
        ("Link a repository", page),
        ("Connected repository", page),
        ("You have no connected repositories.", page),
        ("Could not load your repositories.", page),
        ("Use the whole repository", page),
        ("GitHub lists only part of a repository this large, so no folder", page),
        ("can be picked. You can use the whole repository.", page),
        ("Use folder", tree),
        ("Search source paths", browser),
        ("Previous files", browser),
        ("Next files", browser),
        ("Showing full paths because this page has deeply nested folders.", browser),
        ("Previous folders", browser),
        ("Next folders", browser),
        ("must be a folder inside the repository, such as evals/web", link),
        ("the owner no longer has access to", sources),
        ("no repository source", sources),
        ("GitHub answered", routes),
        ("GitHub did not answer", routes),
        ("Workflow not found", workflows),
        ("the GitHub App is no longer installed", github),
        ("is not in installation", github),
        ("no commit at", github),
        ("no tree", github),
    ):
        assert words in source, f"the code no longer says {words!r}"
        assert words in text, f"the guide does not say {words!r}"


def test_tasks_guide_says_the_hourly_key_limit():
    """The page's Create key is refused past the limit, so the guide says it."""
    text = _inline(_block("tasks", "tasks-agent-traces-p")["content"])
    assert (
        f"at most {MAX_KEYS_PER_HOUR} keys an hour, counting keys made in Settings"
        in text
    )


def test_tasks_guide_says_how_long_deleted_data_is_kept():
    """For a workflow and for an account, as many days as the code keeps them."""
    page = _inline(_block("tasks", "tasks-agent-traces-p")["content"])
    assert f"its runs and saved traces are deleted {KEPT_DAYS} days later" in page
    text = _inline(_block("tasks", "tasks-agent-traces-folders-p")["content"])
    assert f"{KEPT_DAYS} days later its groups, runs and traces are deleted" in text
    assert "You can still read its evals until then" in text
    for whose in ("it", "you"):
        assert f"deletes what it holds for {whose} {KEPT_DAYS} days later" in text


def test_tasks_guide_describes_workflow_owner_actions_and_share_api():
    """The guide names the owner actions, delete wording and share API answers."""
    text = _inline(_block("tasks", "tasks-agent-traces-p")["content"])
    for words in (
        "Actions menu",
        "Rename…",
        "Share…",
        "Delete…",
        "Workflow name",
        "Share workflow",
        "Account email",
        "The person can read its groups, lanes and runs, and its repository, "
        "settings and refinement results if it has them. They cannot change anything.",
        "your own email and an admin's or dev's email are refused",
        "Stored files of uploaded traces are removed later by cleanup.",
        "keys stop working at once",
        "Shared workflows show no Actions menu",
    ):
        assert words in text, words
    api = _inline(_block("tasks", "tasks-agent-traces-folders-p")["content"])
    for words in (
        "Actions menu on a workflow you own",
        "these requests do the same",
        "GET /trace-folders/{id}/shares",
        "exact email",
        "read access to the workflow's groups, lanes and runs, and to its repository, "
        "settings and refinement results if it has them, never the right to change "
        "anything",
        "The workflow owner already has access.",
        "Stored files of uploaded traces are removed at a later cleanup",
    ):
        assert words in api, words


def test_tasks_guide_explains_custom_refinement_conflict_recovery():
    """The Tasks guide matches visible Start again labels without internal codes."""
    form = (
        WEB
        / "app"
        / "(app)"
        / "tasks"
        / "workflows"
        / "[workflowId]"
        / "refine"
        / "refine-form.tsx"
    ).read_text()
    rows = (
        WEB
        / "app"
        / "(app)"
        / "tasks"
        / "workflows"
        / "[workflowId]"
        / "custom-refinements.tsx"
    ).read_text()
    start_p = _inline(_block("tasks", "tasks-agent-traces-custom-start-p")["content"])
    row_p = _inline(_block("tasks", "tasks-agent-traces-custom-row-p")["content"])
    for label, source in (
        ("Start again", form),
        ("Start again", rows),
        ("row.tryAgain?.label", rows),
        ("None linked", form),
        ("Could not save the new draft in this tab.", rows),
    ):
        assert label in source, label
    for words in (
        "After a conflict, press Start to retry the same request.",
        "To use the lane's current link, choose Start again.",
        "sends nothing",
        "keeps your run and text in a new draft",
        "clears the error",
        "Press Start to send it.",
        "A lost reply, timeout or server error alone does not offer Start again.",
    ):
        assert words in start_p, words
    for words in (
        "After Plan failed, or when Try again is refused because of a conflict, "
        "Start again opens the form filled from the row as a new draft.",
        "sends nothing",
        "asks first",
        "leaves the saved row unchanged",
        "Press Start in the form to send it.",
        "Could not save the new draft in this tab.",
        "Press Try again to retry the saved row's same request.",
        "A lost reply, timeout or server error alone does not offer Start again.",
    ):
        assert words in row_p, words
    for wrong in (
        "keeps retrying",
        "starts a new one",
        "409",
        "UUID",
        "DatasetRequestError",
    ):
        assert wrong not in start_p, wrong
        assert wrong not in row_p, wrong


def test_plugins_guide_names_the_open_code_review_traces_artifact():
    """Its name, days and name words match the workflow and keep_traces.py."""
    import yaml

    workflow = yaml.safe_load(
        (ROOT / ".github/workflows/open-code-review.yml").read_text()
    )
    steps = workflow["jobs"]["review"]["steps"]
    upload = next(s for s in steps if "upload-artifact" in s.get("uses", ""))["with"]
    script = (ROOT / "packages/plugins/open-code-review/keep_traces.py").read_text()
    pattern = re.search(r're\.compile\(r"([A-Z|]+)"', script)
    assert pattern is not None
    words = pattern.group(1).split("|")
    text = _section("settings-plugins", "settings-plugins-external")

    assert upload["name"].split("${{")[0] + "<run id>-<attempt>" in text
    assert f"{upload['retention-days']} days" in text
    assert all(word in text for word in words)
    floor = re.search(
        r"MIN_CREDENTIAL = (\d+)",
        (ROOT / "packages/plugins/code-review/src/review_core/ci/guard.py").read_text(),
    )
    assert floor is not None
    assert f"{floor.group(1)} characters or more" in text


def _option_values(option) -> str:
    """The guide's words for one option's values, from its kind, choices and default."""
    if option.catalog_field == "efforts":
        values = "the picked model's levels"
    else:
        values = {"bool": "on or off", "int": "whole number"}.get(
            option.kind, "/".join(option.choices)
        )
    if option.default is None:
        return values
    if option.kind == "bool":  # 0 == False, so a dict lookup would turn 0 into "off"
        return f"{values}, default {'on' if option.default else 'off'}"
    return f"{values}, default {option.default}"


def test_run_setup_harness_options_table_follows_the_pinned_harnesses():
    """Each row lists exactly the options its pinned harness offers beyond web search,
    with their values and defaults, so a pin move that changes one fails here."""
    rows = _block("run-setup", "run-setup-harness-options-table")["content"]["rows"][1:]
    listed: dict[str, dict[str, str | None]] = {}
    for row in rows:
        options = listed.setdefault(_inline(row["cells"][0]["content"]), {})
        name = None
        for item in row["cells"][1]["content"]:
            if item.get("styles", {}).get("code"):
                name = item["text"]
            elif name:
                values = re.match(r"\s*\(([^)]*)\)", item["text"])
                options[name] = values[1] if values else None
                name = None
    for harness in PINNED_HARNESS_PROVIDER_SUPPORT:
        offered = {
            option.name.replace("_", " "): _option_values(option)
            for option in user_facing_launch_options(harness)
            if option.name != "disable_web_search"
        }
        assert listed.get(harness, {}) == offered, harness


def test_review_guide_says_the_placeholder_is_hidden():
    """The review guide says the placeholder page is absent from the nav and refused."""
    text = _inline(_block("review", "review-declare-it-note")["content"])
    assert "not in the navigation" in text
    assert "refused for every identity" in text


def test_guides_describe_muse_code_s_stored_model_list():
    """Run setup says Muse Code lists muse's own models and refuses unlisted ones;
    the Credentials guide says a sign-in lists with the api_key its file holds."""
    run_setup = _inline(_block("run-setup", "run-setup-agent-p")["content"])
    assert "Muse Code lists the models muse itself offers" in run_setup
    assert "without Meta's -contributor copies" in run_setup
    assert "refuses a meta/ model the launching credential's list does not" in run_setup
    assert "text field" not in run_setup
    credentials = _inline(
        _block("settings-credentials", "settings-credentials-add-a-credential-p-2")[
            "content"
        ]
    )
    assert "listed with the file's providers.meta.api_key" in credentials
    assert "a file without one still saves but lists no models" in credentials


def test_credentials_guide_describes_linear_service_credentials():
    """The Credentials guide documents Linear's read-only check and non-model limits."""
    guide = next(g for g in load_seed_guides() if g["slug"] == "settings-credentials")
    assert "okf/adrs/adr-0102-service-credentials-in-vault.md" in guide["source_refs"]
    table = _block(
        "settings-credentials", "settings-credentials-add-a-credential-table"
    )
    assert "Linear API key" in json.dumps(table)
    linear_note = _inline(
        _block("settings-credentials", "settings-credentials-linear-key")["content"]
    )
    assert "Enter printable ASCII without spaces." in linear_note
    assert "checks your Linear account without following redirects." in linear_note
    assert "401 or 403 means Linear rejected the key." in linear_note
    assert "GraphQL errors or outages, try again later." in linear_note
    assert "Failed checks leave saved keys unchanged." in linear_note
    assert (
        "cannot run models, start machines, become defaults or enter jobs."
        in linear_note
    )
    assert "Check usage is unavailable." in linear_note
    pricing = _inline(
        _block("settings-credentials", "settings-credentials-add-a-credential-p-2")[
            "content"
        ]
    )
    assert "Each eligible provider can have one default." in pricing


def test_run_setup_explains_comparisons_without_live_releases():
    """Run setup explains comparing recorded releases with no live suggestions."""
    text = _inline(_block("run-setup", "run-setup-agent-harness-version")["content"])
    assert "type a cataloged release on the first card" in text
    assert "select the same harness again" in text
    assert "Each comparison card needs a cataloged release" in text
    assert "On a locked card, Refresh is disabled" in text
    assert (
        "If its release source is unavailable, select Try again beside the version"
        in text
    )


def test_run_setup_names_the_unrouted_saved_key_refusal():
    """The run-setup guide names Run's refusal for a saved key no route reaches, and
    when it applies, beside the removed-key refusal (PR 2700 r4)."""
    text = _inline(_block("run-setup", "run-setup-agent-p")["content"])
    assert "still saved" in text
    assert "the platform gateway is off, or the key's fresh model list is empty" in text
    assert (
        "The platform gateway has no route for the selected key on this harness."
        in text
    )
    assert "A saved key that is no longer usable gives its own reason instead." in text
    assert (
        "On an unavailable harness, Run gives the harness's own reason first." in text
    )


def test_run_setup_says_which_gateway_picks_the_model_search_marks_not_offered():
    """The guide says the model search marks a pick the whole gateway list lacks unless
    an own key lists it, never one past a first page (PR 2707 r1, PR 2725 r1)."""
    text = _inline(_block("run-setup", "run-setup-agent-p")["content"])
    assert (
        "A platform-gateway pick missing from the gateway's whole model list is headed "
        "the same way, unless one of your own keys lists it, when Run asks you to "
        "select that key; one missing only from the first page of a longer list is not."
        in text
    )


def test_run_setup_says_an_unloaded_gateway_list_alone_marks_nothing_not_offered():
    """The run-setup guide says an unloaded, unreadable or cut gateway list marks no
    pick not offered, a key's own list still can, and what Run does (PR 2707 r4)."""
    text = _inline(_block("run-setup", "run-setup-agent-p")["content"])
    assert (
        "While the gateway's model list has not loaded, cannot be read or shows only "
        "its first page, that list marks no pick “not offered”; your own key's "
        "readable list can still mark its pick." in text
    )
    assert (
        "Run says “The platform gateway's model list has not loaded; try again shortly "
        "or pick another key.”, or names why the list cannot be read." in text
    )
    assert (
        "Where the platform gateway is off, Run says “The platform gateway is not "
        "available on this harness; pick another key.”" in text
    )
    assert (
        "Where only the first page of a longer list was read, a pick missing from it "
        "still launches unless a live lookup shows the gateway no longer offers it, "
        "and a keyless pick one of your keys lists asks you to select that key." in text
    )


def test_run_setup_says_another_releases_list_marks_nothing_not_offered():
    """The run-setup guide says a model missing from another release's list is not
    marked "not offered", as the model list shows it (PR 2700 follow-up)."""
    text = _inline(_block("run-setup", "run-setup-agent-p")["content"])
    assert "a missing model never disables Run and is not marked “not offered”" in text


def test_run_setup_explains_catalog_harnesses_in_harness_selector():
    """Run setup says the Harness menu lists library harnesses with blockers."""
    text = _inline(_block("run-setup", "run-setup-agent-p")["content"])
    assert (
        "The Harness menu includes every harness in the library when the catalog loads"
        in text
    )
    assert "unavailable with their catalog blocker or status" in text


def test_run_setup_web_search_sentence_follows_the_pinned_harnesses():
    """The table skips `disable web search`, so the sentence above it says most pinned
    harnesses offer it and gives its values; a pin that changes either fails here."""
    text = _inline(_block("run-setup", "run-setup-harness-options-list-p")["content"])
    match = re.search(r"disable web search \(([^)]*)\)", text)
    assert match is not None
    stated = match[1]
    offers = [
        option
        for harness in PINNED_HARNESS_PROVIDER_SUPPORT
        for option in user_facing_launch_options(harness)
        if option.name == "disable_web_search"
    ]
    assert len(offers) * 2 > len(PINNED_HARNESS_PROVIDER_SUPPORT)
    assert {_option_values(option) for option in offers} == {stated}


def test_retry_guide_states_the_taskless_regrade_fallback():
    """The Regrade paragraph grades a run against its original trial's task, the newest
    benchmark version the owner may run, and names the stored-bundle refusal."""
    from ge_api.services.regrade import NO_STORED_BUNDLE

    text = _inline(
        _block("retry-and-rerun", "retry-and-rerun-group-regrade")["content"]
    )

    assert "never recorded on it or on the original trial" not in text
    assert '"no task None" when the original trial has none' in text
    assert (
        "the newest version of its task in the run's benchmark that the run's owner "
        "may run" in text
    )
    assert "a newer version outside the benchmark, even the owner's own" in text
    assert f"task cannot be regraded: {NO_STORED_BUNDLE}" in text


def test_retry_guide_states_which_jobs_gateway_calls_prove():
    """The zero-counter rule names the jobs `source_job_trial_counts` leaves out: one
    planned for more than one trial, and one whose judge uses the agent's route."""
    text = _inline(
        _block("retry-and-rerun", "retry-and-rerun-group-regrade-source")["content"]
    )

    assert "its job ran exactly one trial and was not planned for more" in text
    assert "A job whose judge rides the agent's own gateway is left out" in text


def test_tasks_guide_says_which_benchmarks_a_chat_refuses():
    """The builder section names which states and calls are refused, and what stays."""
    text = _inline(_block("tasks", "tasks-build-with-agent-p")["content"])

    assert "published, archived or being deleted" in text
    assert "refuses a new list or a build" in text
    assert "Forks that earlier calls of a build added stay" in text
    assert "Opening the chat starts the agent" in text
    assert "does not start when the builder is off" in text


def test_studio_launch_guide_explains_endpoint_verification_recovery():
    """The guide says what blocks a Studio launch and how to recover."""
    text = _text(
        _block(
            "settings-credentials",
            "settings-credentials-self-hosted-servers-studio-launch",
        )
    )

    assert "reads the owned endpoint again before continuing" in text
    assert (
        "refuses to continue if the selected server's read fails "
        "or the endpoint was revoked"
    ) in text
    assert (
        "shares the alias prefix does not refuse the launch "
        "when one of those servers confirms the model"
    ) in text
    assert "Retry launch after a failed read" in text
    assert "select a model from another active endpoint" in text
    assert "no longer available on that endpoint" in text
    assert "select an available model and retry" in text


def test_self_hosted_guide_states_the_copied_settings_budget():
    """The guide gives the byte budget a model's copied settings are held to, and that
    a model over it is listed but refused a run."""
    from ge_core.models.load_settings import MAX_COPIED_SETTINGS_BYTES

    text = _text(
        _block(
            "settings-credentials", "settings-credentials-self-hosted-servers-budget"
        )
    )

    assert f"{MAX_COPIED_SETTINGS_BYTES:,} bytes" in text
    assert "no effort levels" in text and "build" in text
    assert "refused" in text and "refresh the endpoint" in text
    assert "last stored" not in text
    assert "over 100 ASCII characters is ignored" in text
    assert "falls back to the model id" in text


def test_grading_guide_states_what_a_database_check_may_read_and_write():
    """The paragraph names every data-file type and the native DuckDB file limit."""
    from ge_criteria.database import _DUCKDB_FILE_SUFFIXES

    text = _text(_block("grading", "grading-programmatic-criteria-p-3"))

    assert "read only that file and write no file" in text
    assert "a DuckDB database file cannot read files outside itself" in text
    assert "for example with read_csv(...), errors the criterion" in text
    for suffix in _DUCKDB_FILE_SUFFIXES:
        assert re.search(rf"\b{suffix[1:]}\b", text, re.IGNORECASE), suffix


def test_plugins_guide_states_conversational_and_external_unsaved_defaults():
    """Cover both conversational and external manifests in the default rule."""
    text = _text(_block("settings-plugins", "settings-plugins-plugins-p-3"))

    assert "conversational and external plugins" in text
    assert "count as Admins only" in text


def test_the_team_run_example_is_a_request_the_api_accepts():
    """A reader can send the guide's team example as it is written."""
    example = _text(_block("run-setup", "run-setup-team-agent-example"))
    JobSubmitRequest.model_validate_json(example)


def test_the_cli_and_task_format_guides_qualify_stock_harbor_run():
    """Both guides name when a task needs more than stock `harbor run`."""
    for slug, block_id in (("cli", "cli-p"), ("task-format", "task-format-p")):
        assert (
            "runs under stock harbor run, unless it relies on a change the platform"
            " has made to Harbor."
        ) in _text(_block(slug, block_id)), slug


def test_trial_guide_names_the_empty_preview_option_and_what_it_leaves_alone():
    """The trial guide documents `empty_if_unavailable`, its 204 and what stays 404."""
    text = _inline(_block("read-a-trial", "read-a-trial-no-trajectory")["content"])
    assert "empty_if_unavailable=true" in text
    assert "steps/<name>/agent/trajectory.json" in text
    assert "empty 204 instead of a 404" in text
    assert "a purged run, a trial it may not read or a server error" in text


def test_trial_guide_says_when_each_imported_trial_fact_shows():
    """The guide names every import label in the order `import_label` picks, and when
    the points, the chip and a missing seat trace do and do not show."""
    text = _inline(_block("read-a-trial", "read-a-trial-imported")["content"])
    chip = text[text.index("A chip shows for") : text.index("any other import")]
    labels = get_args(ImportedRunLabel.__value__)
    places = [chip.index(label) for label in labels]
    assert places == sorted(places)
    assert "using the first of those that applies" in chip
    assert "ungraded means the run succeeded with no points recorded" in chip
    assert "any other import has no chip" in text
    assert "when both numbers were recorded" in text
    assert "every regrade, graded or not" in text
    assert "once the list has loaded" in text
    assert "A list that fails to load marks no seat" in text
    assert "the list is empty, every recorded seat reads trace missing" in text
    assert "an import that recorded no seats shows only the files it has" in text


def test_trial_guide_explains_every_team_seat_state():
    """The guide explains each state the API can send for a seat, and no other."""
    text = _inline(_block("read-a-trial", "read-a-trial-team-seats")["content"])
    states = get_args(TrialTeamMemberRead.model_fields["lifecycle_status"].annotation)
    assert set(re.findall(r"(\w+): ", text)) == set(states)


def test_cli_proxy_guides_separate_agent_judge_and_backend_keys():
    """A benchmark launch and a backend call use the same saved proxy endpoint."""
    agent = _text(_block("benchmarks", "benchmarks-cli-proxy-agent"))
    judge = _text(_block("run-setup", "run-setup-cli-proxy-judge"))
    backend = _text(
        _block("settings-credentials", "settings-credentials-cli-proxy-curl")
    )
    assert "Credential / route" in agent and "reasoning effort" in agent
    assert "judge credential" in judge and "claude-code" in judge
    assert "$CLI_PROXY_URL/v1/models" in backend and "Bearer $CLI_PROXY_KEY" in backend
    assert "SE_API_KEY" not in backend


def test_proxy_setup_explains_the_network_before_the_picker():
    """A new user needs to save a private network before choosing it."""
    guide = next(g for g in load_seed_guides() if g["slug"] == "settings-credentials")
    blocks = [
        _text(b)
        for b in guide["blocks"]
        if b["id"].startswith("settings-credentials-cli-proxy")
    ]
    saved = next(i for i, text in enumerate(blocks) if "Save Tailscale key" in text)
    picked = next(i for i, text in enumerate(blocks) if "Under Proxy network" in text)
    assert saved < picked


def test_run_setup_explains_gateway_effort_once():
    """Inline formatting must not duplicate the effort instructions."""
    text = _text(_block("run-setup", "run-setup-harness-options-gateway"))
    assert text.count("only when the picked model lists levels") == 1


def test_api_keys_guide_names_live_session_runs_and_unavailable_usage():
    """Owners can find live runs and distinguish unknown from zero usage."""
    runs = _text(_block("settings-api-keys", "settings-api-keys-your-keys-runs"))
    assert "Runs" in runs and "active key" in runs
    assert "session" in runs and "one call per row" in runs
    assert (
        "calls, input and output tokens, cache read and write tokens, and cost" in runs
    )
    assert "live" in runs and "owner" in runs
    assert "Without a live connection" in runs and "unavailable" in runs
    assert "unknown" in runs and "zero" in runs
    records = _text(_block("settings-api-keys", "settings-api-keys-call-records-p"))
    assert "indexed call metadata" in records
    assert "without request or response bodies" in records
    assert "No page shows records yet" not in records
    assert "Load more calls" in runs
    reading = _text(
        _block("settings-api-keys", "settings-api-keys-call-records-reading")
    )
    assert "run_summary_id" in reading


def _detail(row: str) -> tuple[str, set[str]]:
    """The Upload requirements bullet that explains *row*: its text and code words."""
    spans = _block("upload-requirements", f"upload-requirements-{row}")["content"]
    return _inline(spans), {s["text"] for s in spans if s.get("styles", {}).get("code")}


def test_task_format_names_a_live_log_as_the_live_reader_takes_it():
    """The example names its log, and the size is where the live view stops."""
    example = _text(_block("task-format", "task-format-live-log-toml"))
    assert task_live_log(tomllib.loads(example)) == "agent/team.log"
    rules = _text(_block("task-format", "task-format-live-log-rules"))
    assert f"passes {MAX_SOURCE_BYTES >> 20} MiB" in rules


def test_upload_requirements_names_the_files_a_push_packs(tmp_path):
    """The page names every file and folder a push packs, and a push packs no other."""
    _, named = _detail("every-task-files")
    # The command that checks it, and the package exception, packed whole.
    named -= {"se task pull org/name", "start.sh", "task/"}
    for name in (*named, "runner/"):
        path = tmp_path / name / "file" if name.endswith("/") else tmp_path / name
        path.parent.mkdir(exist_ok=True)
        path.write_text("")
    packed = {p.relative_to(tmp_path) for p in publishable_files(tmp_path)}
    assert {f"{p.parts[0]}/" if len(p.parts) > 1 else p.name for p in packed} == named


def test_upload_requirements_states_the_limits_and_fields_the_checks_read():
    """The page's sizes, keys, archive kinds and member fields are the code's own."""
    limits, _ = _detail("every-task-limits")
    assert "packed" not in limits.replace("unpacked", "")
    assert f"{MAX_BUNDLE_DECOMPRESSED_BYTES >> 30} GiB unpacked" in limits
    assert f"{MAX_BUNDLE_ENTRIES:,} files" in limits
    settings, _ = _detail("every-task-name")
    assert f"{MAX_TASK_TOML_BYTES >> 10} KiB" in settings
    _, keys = _detail("every-task-keys")
    assert {key for key in keys if re.fullmatch("[A-Z_]+", key)} == set(
        TASK_SECRET_ENV_NAMES
    )
    _, words = _detail("every-task-allow")
    assert {w for w in words if w.startswith(".")} == set(ARCHIVE_SUFFIXES)
    _, fields = _detail("team-members")
    assert fields - {"[[metadata.team.members]]", "name"} == set(
        FrozenSeat.model_fields
    )


def test_the_start_sh_request_in_the_import_guide_is_one_submit_accepts():
    """The guide's body, with a real task id in place of its placeholder, validates."""
    guide = next(g for g in load_seed_guides() if g["slug"] == "import-from-github")
    [code] = [
        block
        for block in walk_blocks(guide["blocks"])
        if block["id"] == "import-from-github-start-sh-api-code"
    ]
    body = json.loads(code["content"][0]["text"])
    body["task_id"] = "00000000-0000-4000-8000-000000000001"
    request = JobSubmitRequest.model_validate(body)
    assert request.start_sh is not None
    assert request.start_sh.args == []
    assert request.start_sh.literal_args is False
    assert request.start_sh.model_dump() == {"args": [], "env": {}}
    assert request.sandbox is not None and request.sandbox.provider == "gcpbatch"


def _sandboxes_guide_text() -> str:
    """Every block of the sandboxes guide as plain text, one line per block."""
    guide = next(g for g in load_seed_guides() if g["slug"] == "sandboxes")
    return "\n".join(_text(block) for block in walk_blocks(guide["blocks"]))


def test_sandboxes_guide_explains_network_picker_and_revision_hosts():
    """Network guidance covers choices, inheritance and the pinned host list."""
    launch = _text(_block("sandboxes", "sandboxes-launch-network"))
    for choice in ("Open", "Listed hosts", "Off", "Use setup default"):
        assert choice in launch
    assert "only choice" not in launch

    network = _section("sandboxes", "sandboxes-network")
    for fact in (
        "Open (open) allows direct internet access",
        "Listed hosts (list) uses the setup revision's Allowed hosts",
        "Off (off) ignores the list",
        "Triggers and schedules use the current revision",
        "launch repository",
        "save sandbox outputs",
        "Authorized MCP tools",
        "Reported blocked hosts",
        "Copy host",
    ):
        assert fact in network
    assert "server refuses list and off" not in network

    trigger = _text(_block("sandboxes", "sandboxes-trig-network"))
    schedule = _text(_block("sandboxes", "sandboxes-schedules-new-p"))
    assert "Use setup default to follow" in trigger
    assert "Use setup default removes a network override" in schedule
    update = _text(_block("sandboxes", "sandboxes-schedule-update-p"))
    assert "--network can change the override but cannot clear it" in update
    assert "Use setup default" in update

    credentials = _text(_block("sandboxes", "sandboxes-secrets-stand-in"))
    assert "Credential hosts" in credentials
    assert "does not grant network access" in credentials
    carry = _text(_block("sandboxes", "sandboxes-carry-in-p"))
    assert "Carry-in requires an Open network" in carry
    trouble = _text(_block("sandboxes", "sandboxes-trouble-network"))
    assert "refused when the sandbox launches" not in trouble
    assert "Reported blocked hosts" in trouble
    assert "Allowed hosts" in trouble
    assert "launch again with Listed hosts" in trouble
    requirements = _text(_block("sandboxes", "sandboxes-trouble-open"))
    assert "Carry-in and Tailscale require Open" in requirements


def test_sandboxes_guide_explains_outage_fallback():
    """Troubleshooting distinguishes repeat requests from tools that need the site."""
    outage = _text(_block("sandboxes", "sandboxes-trouble-outage"))
    assert outage == (
        "If the server stops responding or returns a 5xx error, the proxy can reuse "
        "a web approval or stand-in key when your sandbox repeats the same request. "
        "This lasts up to 10 minutes from the original request. "
        "A refusal immediately clears that request's saved answer. "
        "A 401, a changed or unreadable key (including a 502 for that key) or a "
        "gateway restart clears the sandbox's saved answers. "
        "The gateway may drop older answers sooner to stay within 2 MB per sandbox "
        "and 64 MB total. "
        "MCP tools and one-use GitHub App tokens still need the server."
    )


@cache
def _se_root() -> TyperGroup:
    """The registered CLI used by the sandbox guide examples."""
    root = get_command(se_app)
    assert isinstance(root, TyperGroup)
    return root


def _se_sandbox_group() -> TyperGroup:
    """The default group for sandbox guide prose."""
    sandbox = _se_root().commands["sandbox"]
    assert isinstance(sandbox, TyperGroup)
    return sandbox


def _option_names(group: TyperGroup, commands: set[str] | None = None) -> set[str]:
    """Options registered by the selected commands and their subcommands."""
    names: set[str] = set()
    for name in commands if commands is not None else group.commands:
        command = group.commands[name]
        for param in command.params:
            names.update(param.opts, getattr(param, "secondary_opts", []))
        if isinstance(command, TyperGroup):
            names |= _option_names(command)
    return names


def test_sandboxes_guide_toml_example_parses_with_the_real_reader():
    """The guide's [sandbox] example is a table the CLI's own reader accepts."""
    guide = next(g for g in load_seed_guides() if g["slug"] == "sandboxes")
    [example] = [
        block
        for block in walk_blocks(guide["blocks"])
        if block["type"] == "codeBlock" and block["props"].get("language") == "toml"
    ]
    assert read_sandbox(_text(example).encode()) is not None


def test_every_se_sandbox_command_the_sandboxes_guide_shows_is_registered():
    """Each `se sandbox <command>` the guide shows is one the CLI registers.
    Prose counts too, so no sentence may put a word after `se sandbox`."""
    shown = set(re.findall(r"\bse sandbox ([a-z]+)", _sandboxes_guide_text()))
    assert shown and shown <= set(_se_sandbox_group().commands)


def _unregistered_command_words(line: str) -> list[str]:
    """Lowercase words in a `se` line's command position that the CLI lacks."""
    node = _se_root()
    for word in line.removeprefix("$ ").split()[1:]:
        if word in node.commands:
            found = node.commands[word]
            if not isinstance(found, TyperGroup):
                return []
            node = found
        elif re.fullmatch(r"[a-z][a-z-]*", word):
            return [word]
    return []


def _numbers_shown(blocks: list[dict]) -> list[int]:
    """The number a docs page shows per numbered item, as docs-blocks.tsx counts."""
    shown: list[int] = []
    number = 0
    for block in blocks:
        if block["type"] != "numberedListItem":
            number = 0
            continue
        start = block["props"].get("start")
        number = start if isinstance(start, int) else number + 1
        shown.append(number)
    return shown


def test_every_se_sandbox_command_path_the_guide_shows_is_registered():
    """Each command a `se` line shows, nested words too, is registered."""
    lines = _sandboxes_command_lines()
    assert lines
    missing = {line: _unregistered_command_words(line) for line in lines}
    assert {line: words for line, words in missing.items() if words} == {}


def test_command_path_check_catches_a_subcommand_the_cli_lacks():
    """`setup ssh-config` is caught; `secret set-custom` is registered, so it passes."""
    assert _unregistered_command_words("se sandbox setup ssh-config") == ["ssh-config"]
    assert (
        _unregistered_command_words("$ se sandbox secret set-custom --env NAME") == []
    )


def test_first_launch_steps_show_the_numbers_one_to_five():
    """The five steps of Your first launch show 1 to 5, not 1 at each step."""
    blocks = next(g for g in load_seed_guides() if g["slug"] == "sandboxes")["blocks"]
    start = next(i for i, b in enumerate(blocks) if b["id"] == "sandboxes-first-launch")
    end = next(
        i for i in range(start + 1, len(blocks)) if blocks[i]["type"] == "heading"
    )
    assert _numbers_shown(blocks[start + 1 : end]) == [1, 2, 3, 4, 5]


def test_setups_messages_start_after_a_lead_in_sentence():
    """The Setups and builds page messages follow a paragraph that introduces them."""
    blocks = next(g for g in load_seed_guides() if g["slug"] == "sandboxes")["blocks"]
    index = next(i for i, b in enumerate(blocks) if b["id"] == "sandboxes-setups-empty")
    lead = blocks[index - 1]
    assert lead["type"] == "paragraph" and _inline(lead["content"]).endswith(":")


def test_sandbox_terminal_guide_names_the_main_tab():
    """The browser label for the first terminal is Main."""
    text = _inline(_block("sandboxes", "sandboxes-terminal-tabs")["content"])
    assert "The first tab is Main." in text


def test_sandbox_tracing_guide_explains_routing_and_links():
    """The guide describes selection, link conditions and the host image dependency."""
    text = _inline(_block("sandboxes", "sandboxes-tracing-p")["content"])
    for term in (
        ".se/workflow.json",
        "workflow_id",
        "lane",
        "SE_WORKFLOW_ID",
        "SE_WORKFLOW_LANE",
        "SE_WORKFLOW_RUN",
        "SE_WORKFLOW_SEAT",
        "The requested workflow is used when it is live and the launcher owns it; "
        "otherwise the setup's workflow is used if it is available.",
        "If neither workflow is available, the server refuses the trace.",
        "When a first batch creates a run, a valid web origin gives it a link "
        "to the sandbox; an existing run keeps its link.",
        "host image",
    ):
        assert term in text


def test_end_time_bullets_follow_the_when_lead_in():
    """The `when` lead-in is followed directly by its signal, time and exit bullets."""
    blocks = next(g for g in load_seed_guides() if g["slug"] == "sandboxes")["blocks"]
    index = next(i for i, b in enumerate(blocks) if b["id"] == "sandboxes-end-p")
    assert [b["id"] for b in blocks[index + 1 : index + 4]] == [
        "sandboxes-end-signal",
        "sandboxes-end-time",
        "sandboxes-end-exit",
    ]


def test_sandboxes_guide_says_failed_save_stops_and_keeps_the_sandbox():
    """The guide says a failed save at the deadline stops and keeps the sandbox."""
    save = _inline(_block("sandboxes", "sandboxes-end-save")["content"])
    assert (
        "If its files are still not saved by then and the machine is still running, "
        "the sandbox is stopped and kept with its files" in save
    )
    assert "charged only for storage until you resume or delete it" in save
    assert (
        "deleted without them if you discard it, if its machine's time limit ends it "
        "before it can be stopped, if stopping fails, or if the machine is lost."
        in save
    )
    assert "the sandbox is deleted without them." not in save
    lost = _inline(_block("sandboxes", "sandboxes-trouble-lost")["content"])
    assert "lost (while running, saving, or stopping after a failed save)" in lost
    assert "stopping failed after a failed save" in lost
    assert "machine's time limit ended it before it could be stopped" in lost


def test_sandboxes_guide_documents_stopped_retention_grace():
    """An uncovered stopped sandbox gets 24 hours, then restores or discards."""
    kept = _inline(_block("sandboxes", "sandboxes-stop-kept-p")["content"])
    assert "kept for 59 days" in kept
    assert (
        "When an enrolled organization's prepaid credit runs out while it pays for "
        "a stopped sandbox and it has no authorized saved payment method, the date "
        "it is kept until moves to 24 hours after the shortfall is first seen, or "
        "to day 59 if that is sooner." in kept
    )
    assert (
        "Adding enough credit to cover the usage already accrued and leave a "
        "positive balance, adding an authorized saved payment method, or a payment "
        "exemption restores the 59-day date." in kept
    )
    assert (
        "If the shortfall lasts until that date, the sandbox is deleted without "
        "starting or saving its files, and storage usage continues until then." in kept
    )


def _unknown_guide_flags(line: str) -> set[str]:
    """Check each prose segment against its own CLI group, defaulting to sandbox."""
    unknown = set()
    for segment in re.split(r"(?=\bse [a-z-]+\b)", line):
        flags = set(re.findall(r"(?<![\w-])--[a-z][a-z-]*", segment))
        if not flags:
            continue
        match = re.match(r"se ([a-z-]+)\b", segment)
        group = match[1] if match else "sandbox"
        unknown.update(flags - _option_names(_se_root(), {group}))
    return unknown


def test_mixed_guide_commands_do_not_share_flags():
    """A later auth example cannot justify --url on GitHub Docker."""
    assert _unknown_guide_flags("se github docker --url example and se auth") == {
        "--url"
    }
    assert not _unknown_guide_flags("se auth --url example and se github docker --push")


def test_github_guide_prose_checks_subcommands():
    """Catch a misspelt GitHub command in the inline example."""
    command = "se github pr create"
    block = _block("sandboxes", "sandboxes-local-github-pr")
    assert command in [i["text"] for i in block["content"] if i["styles"].get("code")]
    assert command in _sandboxes_command_lines()
    assert _unregistered_command_words(command.replace("create", "typo")) == ["typo"]


def test_every_option_the_sandboxes_guide_shows_is_one_the_cli_registers():
    """Check flags against the named CLI groups, defaulting to sandbox in prose."""
    lines = [
        line
        for line in _sandboxes_guide_text().splitlines()
        if re.search(r"(?<![\w-])--[a-z]", line)
    ]
    assert lines
    for line in lines:
        assert not _unknown_guide_flags(line), line


def test_sandboxes_guide_sizes_are_the_reader_sizes_with_their_disks():
    """The size table lists each size the reader accepts, with that size's disk."""
    guide = next(g for g in load_seed_guides() if g["slug"] == "sandboxes")
    [table] = [b for b in walk_blocks(guide["blocks"]) if b["type"] == "table"]
    rows = [
        [_inline(cell["content"]) for cell in row["cells"]]
        for row in table["content"]["rows"][1:]
    ]
    sizes = get_args(SandboxSection.model_fields["size"].annotation)
    assert [row[0] for row in rows] == list(sizes)
    for name, *_, disk in rows:
        section = read_sandbox(f'[sandbox]\nname = "x"\nsize = "{name}"'.encode())
        assert section is not None and str(section.disk_gb) == disk


def _sandboxes_command_lines() -> list[str]:
    """Guide lines that start a `se` command, in code or inline code."""
    guide = next(g for g in load_seed_guides() if g["slug"] == "sandboxes")
    lines: list[str] = []
    for block in walk_blocks(guide["blocks"]):
        if block["type"] == "codeBlock":
            lines += _text(block).splitlines()
        elif isinstance(block.get("content"), list):
            lines += [
                i.get("text", "")
                for i in block["content"]
                if i.get("styles", {}).get("code")
            ]
    return [line for line in lines if line.removeprefix("$ ").startswith("se ")]


def _misplaced_flags(line: str) -> list[str]:
    """Flags a `se` line gives to a command that does not register them."""
    words = line.removeprefix("$ ").split()[1:]
    node = _se_root()
    command = None
    flags: list[str] = []
    for word in words:
        if word == "--":
            break
        if command is None and word in node.commands:
            found = node.commands[word]
            if isinstance(found, TyperGroup):
                node = found
            else:
                command = found
        elif word.startswith("--"):
            flags.append(word)
    if command is None:
        return flags
    names = {"--help"}
    for param in command.params:
        names.update(param.opts, getattr(param, "secondary_opts", []))
    return [flag for flag in flags if flag not in names]


def test_each_flag_on_a_se_sandbox_line_belongs_to_the_command_on_that_line():
    """Each `--flag` on a `se` line is an option of that line's command."""
    lines = _sandboxes_command_lines()
    assert lines
    assert {
        line: _misplaced_flags(line) for line in lines if _misplaced_flags(line)
    } == {}


def test_misplaced_flag_check_catches_a_flag_under_a_command_that_lacks_it():
    """`--download` after `ls` is caught; `--discard` after `rm` passes."""
    assert _misplaced_flags("se github pr create --push") == ["--push"]
    assert _misplaced_flags("se github docker --push -- IMAGE cmd --other") == []
    assert _misplaced_flags("se sandbox ls --download") == ["--download"]
    assert _misplaced_flags("$ se sandbox rm NAME --discard") == []


def test_sandboxes_guide_names_no_price_machine_type_region_or_private_name():
    """The guide shows no price, machine type, region, private name or ticket id."""
    assert not re.search(
        r"\$\s?\d|\b[a-z]\d-[a-z]+-\d|\b(?:us|europe|asia)-[a-z]+\d|"
        r"standard-environments-cloud|ge_hosted|\.hosted|\bSTA-\d",
        _sandboxes_guide_text(),
    )


def test_the_team_files_in_the_import_guide_are_ones_the_site_reads(tmp_path):
    """The guide's example files, read as a trial's, give every optional fact."""
    guide = next(g for g in load_seed_guides() if g["slug"] == "import-from-github")
    hub = tmp_path / "agent" / "hub"
    hub.mkdir(parents=True)
    for block in walk_blocks(guide["blocks"]):
        for name in ("lifecycle", "messages", "usage"):
            if block["id"] == f"import-from-github-start-sh-leaves-{name}":
                (hub / f"{name}.json").write_text(block["content"][0]["text"])
    team = parse_team_evidence(tmp_path)
    assert [
        (m.seat_name, m.role, m.observed_reasoning, m.lifecycle_status)
        + (m.assignment_count, m.n_input_tokens, m.n_output_tokens, m.cost_usd)
        for m in team.members
    ] == [
        ("dev", "writer", "low", "completed", 2, 4000, 200, 0.02),
        ("lead", "lead", "high", "completed", 1, 9000, 500, 0.05),
    ]
    assert team.usage is not None
    assert (team.usage.cost_usd, team.usage.covers_trial) == (0.07, True)


def test_tasks_guide_scopes_not_published_and_documents_recovery_branches():
    """Tasks guide scopes refusal to the final build and notes Plan ID recovery."""
    build = _inline(_block("tasks", "tasks-agent-traces-plan-page-build-p")["content"])
    assert "the final build was not pushed" in build
    assert "nothing was pushed" not in build.lower()
    assert "Earlier recovery snapshots may still be in the linked repository." in build

    recovery = _inline(
        _block("tasks", "tasks-agent-traces-plan-page-recovery-p")["content"]
    )
    assert "Plan ID" in recovery
    assert "Round details" in recovery
    assert "trace-to-skill/recover-<Plan ID>-" in recovery
    assert "best-effort" in recovery
    assert "without auto-merging" in recovery
    assert "separate from the final pull request" in recovery
    assert ".github/workflows/" in recovery
    assert "—" not in recovery


def test_tasks_and_plugins_guides_use_plain_language_and_match_current_rules():
    """STA-1662 plain-language rewrite matches code rules without internal jargon."""
    kept = _inline(_block("tasks", "tasks-agent-traces-refinement-kept-p")["content"])
    assert "Only accounts with the admin role" in kept
    assert "/settings?section=plugins&plugin=workflow-refinement" in kept
    assert "Collect sessions" in kept
    assert "Download" in kept
    assert f"{KEPT_DAYS} days" in kept
    assert "—" not in kept

    models = _inline(
        _block("tasks", "tasks-agent-traces-loop-settings-models-p")["content"]
    )
    assert "ordinary refusal" not in models.lower()
    assert "before switch-on" not in models.lower()
    assert "Add to <CLI>" in models
    assert "You don't have access to these settings." in models
    assert "Loop settings were not found." in models
    assert "Custom models" in models
    assert "+ Add custom model" in models
    assert "While refinement is off, owners can stage Loop settings" in models
    assert "shared readers see read-only defaults and Target" in models

    status = _inline(
        _block("tasks", "tasks-agent-traces-workflow-page-status-p")["content"]
    )
    for phrase in (
        "lists its length (from start to end, or to its last event while open)",
        "Open Usage to see the full local time and the last update for an open run.",
        "available gateway and estimated costs",
        "Status follows this order:",
        "Importing the run's traces",
        "Before loop · skipped",
        "Marked done",
        "Being saved",
        "Lane off",
        "Next to refine",
        "PR status unconfirmed",
        "Not published",
        "End report missing",
        "Send end report",
        "asks for confirmation",
        "No refinement records yet.",
    ):
        assert phrase in status, phrase

    switch = _inline(
        _block("tasks", "tasks-agent-traces-refinement-switch-p")["content"]
    )
    assert "offered while a lane is off" not in switch
    for phrase in (
        "already checked",
        "importing run",
        "PR status unconfirmed",
        "unfinished master plan",
        "Every lane is off: untick Hide to see them.",
    ):
        assert phrase in switch, phrase

    wf_page = _inline(_block("tasks", "tasks-agent-traces-workflow-page-p")["content"])
    assert (
        "off lanes with open runs, imports, unfinished rounds, or plans needed by a "
        "master stay visible" in wf_page
    )
    assert "both before and after refinement is turned on" in wf_page
    assert "Group, Group after review, or Separate" in wf_page

    loop_p = _inline(_block("tasks", "tasks-agent-traces-loop-settings-p")["content"])
    assert "Send saved settings" in loop_p
    assert "opening Loop settings sends any waiting" not in loop_p

    upload = _inline(_block("tasks", "tasks-agent-traces-upload-p")["content"])
    assert "—" not in upload

    plugins_kept = _inline(
        _block("settings-plugins", "settings-plugins-refinement-li-6")["content"]
    )
    assert "Accounts with the admin role alone also see" not in plugins_kept
    assert "Only accounts with the admin role see Refinement sessions" in plugins_kept
    assert "Collect sessions" in plugins_kept
    assert "off by default" in plugins_kept
    assert "Download" in plugins_kept


def test_start_sheet_guides_document_task_secret_lineage_admission():
    """Upload requirements and Validate and push align Start Sheet Keys with lineage."""
    upload_keys = _text(
        _block("upload-requirements", "upload-requirements-every-task-keys")
    )
    assert "start sheet" in upload_keys.lower()
    assert "without reading your saved credentials" in upload_keys

    rows = _block("validate-and-push", "validate-and-push-start-sheet-table")[
        "content"
    ]["rows"]
    keys_row = next(r for r in rows if _inline(r["cells"][0]["content"]) == "Keys")
    keys_text = " ".join(_inline(cell["content"]) for cell in keys_row["cells"])
    assert "HF_TOKEN" in keys_text
    assert "unreviewed" in keys_text
    assert "private fork" in keys_text


def test_settings_guide_documents_databases_section():
    """The Settings guide describes Settings -> Databases and binds its target."""
    guide = next(g for g in load_seed_guides() if g["slug"] == "credentials")
    targets = {t["key"]: t["block_id"] for t in guide.get("targets", [])}
    assert targets["settings-databases"] == "credentials-databases"

    table_rows = _block("credentials", "credentials-table")["content"]["rows"]
    assert any(
        _inline(row["cells"][0]["content"]) == "Databases" for row in table_rows[1:]
    )

    body = (
        _inline(_block("credentials", "credentials-databases-p")["content"])
        + " "
        + _inline(_block("credentials", "credentials-databases-sync")["content"])
    )
    assert "—" not in body
    for phrase in (
        "Connect a database",
        "Tailscale keys",
        "Settings → Credentials",
        "Loop settings → Database",
        "Passwords are stored encrypted and never returned",
        "even for admins",
    ):
        assert phrase in body, phrase


def test_both_database_guides_explain_copy_and_unanswered_saves() -> None:
    """Owners can check what a copy shares and where to verify an uncertain save."""
    for guide, block in (
        ("credentials", "credentials-databases-copy"),
        ("tasks", "tasks-agent-traces-loop-settings-database-copy"),
    ):
        text = _inline(_block(guide, block)["content"])
        for phrase in (
            "Copy a saved database",
            "destination changes",
            "independent",
            "Tailscale key",
            "Settings → Databases",
            "before trying again",
        ):
            assert phrase in text


def test_loop_settings_explains_when_a_database_password_is_optional() -> None:
    """Loop settings distinguishes a passwordless Tailscale login from public access."""
    prefix = "tasks-agent-traces-loop-settings-database"
    form = _inline(_block("tasks", f"{prefix}-p")["content"])
    private = _inline(_block("tasks", f"{prefix}-tailscale-p")["content"])
    public = _inline(_block("tasks", f"{prefix}-public-p")["content"])

    assert "password if required" in form
    assert "without a password" in private and "leave Password blank" in private
    assert "a password is required" in public


def test_quickstart_is_the_setup_page():
    """The setup page covers access, install, connect and one first run."""
    guide = next(g for g in load_seed_guides() if g["slug"] == "quickstart")
    blocks = list(walk_blocks(guide["blocks"]))
    text = " ".join(_text(block) for block in blocks)
    links = [
        item["href"]
        for block in blocks
        if isinstance(block.get("content"), list)
        for item in block["content"]
        if item.get("type") == "link"
    ]
    before = _inline(_block("quickstart", "quickstart-before-p")["content"])
    assert before.startswith("When open sign-up is enabled on dev.standardenvs.com, ")
    assert "Google or GitHub" in before
    assert "invite-only" in before
    assert "email code" not in before.lower()
    assert "https://standardenvs.com/#access" in links
    assert "uv tool install --upgrade standardenvs" in text
    assert "se --help" in text
    for phrase in (
        "Settings → Profile",
        "First name",
        "Last name",
        "Settings → API keys",
        "se auth --url https://dev.standardenvs.com/api/ge",
        "Settings → Credentials",
        "Benchmarks",
        "Trial",
        "se trace trial <trial_id>",
        "Set up a workflow",
        "Task format",
    ):
        assert phrase in text, phrase
    for href in (
        "/settings?section=profile",
        "/settings?section=api-keys",
        "/settings?section=credentials",
        "/docs/cli",
        "/benchmarks",
        "/docs/run-setup",
        "/docs/read-a-trial",
        "/docs/workflow-setup",
        "/docs/task-format",
    ):
        assert href in links, href
    assert "—" not in text


def test_billing_guide_is_a_customer_faq_without_internal_rates():
    """Billing covers customer costs, payers and credit without internal rates."""
    guide = next((g for g in load_seed_guides() if g["slug"] == "billing"), None)
    assert guide is not None
    assert guide["title"] == "Billing"
    blocks = list(walk_blocks(guide["blocks"]))
    text = " ".join(_text(block) for block in blocks)
    add_credit = next(
        block for block in blocks if block.get("id") == "billing-add-credit-p"
    )
    assert "When payments are available" in _text(add_credit)
    checkout = next(
        block for block in blocks if block.get("id") == "billing-checkout-p"
    )
    assert _text(checkout).startswith("When payments are available,")
    links = [
        item["href"]
        for block in blocks
        if isinstance(block.get("content"), list)
        for item in block["content"]
        if item.get("type") == "link"
    ]
    for phrase in (
        "Model calls",
        "Platform compute",
        "Outbound data",
        "Personal",
        "shared organization",
        "There is nothing to choose.",
        "in flight",
        "accrues",
        "no prepaid credit left",
        "whole-dollar amount of at least $5",
        "Pay with a credit card",
        "popup",
        "Stripe Checkout",
        "Settings → Usage",
        "paid downloads",
    ):
        assert phrase in text, phrase
    assert "Manage payment methods" not in text
    assert "Customer Portal" not in text
    assert "/settings?section=usage" in links
    lowered = text.lower()
    for banned in (
        "markup",
        "multiplier",
        "our cost",
        "cost plus",
        "machine type",
        "per-second",
    ):
        assert banned not in lowered, banned
    assert not re.search(
        r"\$\d+(?:\.\d+)?\s*(?:/|per)\s*(?:gib|gb|hour|minute|second)",
        lowered,
    )


def test_billing_links_to_sandboxes_sizes_table():
    """Billing links its sandboxes section to the stable Sizes table anchor."""
    guides = {g["slug"]: g for g in load_seed_guides()}
    billing = guides["billing"]
    sandboxes = guides["sandboxes"]
    billing_p = next(b for b in billing["blocks"] if b["id"] == "billing-sandboxes-p")
    hrefs = [
        item["href"] for item in billing_p["content"] if item.get("type") == "link"
    ]
    assert "/docs/sandboxes?docsBlock=sandboxes-sizes-table" in hrefs
    assert "okf/adrs/adr-0122-in-app-docs-table-extensions.md" in billing["source_refs"]
    sizes_table = next(
        b for b in sandboxes["blocks"] if b["id"] == "sandboxes-sizes-table"
    )
    assert sizes_table["type"] == "table"


def test_billing_guide_is_registered_as_the_thirtieth_non_admin_core_guide():
    """The core manifest registers billing as the thirtieth non-admin guide."""
    paths = json.loads(
        (ROOT / "services" / "api" / "src" / "ge_api" / "docs_seed.json").read_text()
    )
    assert paths[-1] == "docs_seed/billing.json"
    assert paths.count("docs_seed/billing.json") == 1
    non_admin = [path for path in paths if path != "docs_seed/settings-admin.json"]
    assert len(non_admin) == 30


def test_run_setup_links_billing_and_has_no_unbilled_compute_claim():
    """Run setup links Billing from Who pays and no other guide links it."""
    guide = next(g for g in load_seed_guides() if g["slug"] == "run-setup")
    blocks = guide["blocks"]
    start = next(
        i for i, block in enumerate(blocks) if block["id"] == "run-setup-who-pays"
    )
    end = next(
        (
            i
            for i, block in enumerate(blocks[start + 1 :], start + 1)
            if block["type"] == "heading" and block["props"]["level"] <= 2
        ),
        len(blocks),
    )
    who = blocks[start:end]
    text = " ".join(_text(block) for block in who)
    assert "Nothing is charged for compute yet" not in text
    assert "charged to no one yet" not in text
    assert "Billing" in text
    hrefs = [
        item["href"]
        for block in who
        if isinstance(block.get("content"), list)
        for item in block["content"]
        if item.get("type") == "link"
    ]
    assert "/docs/billing" in hrefs
    for other in load_seed_guides():
        if other["slug"] == "billing":
            continue
        for block in walk_blocks(other["blocks"]):
            if not isinstance(block.get("content"), list):
                continue
            hrefs = [
                item.get("href")
                for item in block["content"]
                if item.get("type") == "link"
            ]
            if "/docs/billing" in hrefs:
                assert other["slug"] == "run-setup", other["slug"]
    for other in load_seed_guides():
        text = " ".join(_text(block) for block in walk_blocks(other["blocks"]))
        assert "not charged yet" not in text, other["slug"]
        assert "charged to no one yet" not in text, other["slug"]
        assert "nothing is charged for compute yet" not in text.lower(), other["slug"]


def test_docs_public_manifest_opts_in_the_thirty_non_admin_guides():
    """docs_public.json lists the 30 non-admin guides with unique slugs and metadata."""
    public_entries = json.loads(
        (ROOT / "services" / "api" / "src" / "ge_api" / "docs_public.json").read_text()
    )
    seed_slugs = {guide["slug"] for guide in load_seed_guides()}
    public_slugs = [entry["slug"] for entry in public_entries]
    assert len(public_entries) == 30
    assert len(set(public_slugs)) == 30
    assert "settings-admin" not in public_slugs
    assert "quickstart" in public_slugs
    assert "billing" in public_slugs
    assert set(public_slugs) == seed_slugs - {"settings-admin"}
    for entry in public_entries:
        assert entry["title"].strip()
        assert entry["description"].strip()


def test_tasks_evals_guides_cover_unscored_setup_pull_request_decisions():
    """Hub guide describes setup draft buttons, unscored warning and states."""
    decide = _inline(_block("tasks", "tasks-evals-decide-p")["content"])
    decided = _inline(_block("tasks", "tasks-evals-decided-p")["content"])
    for phrase in (
        "Push setup PR",
        "Retry setup PR",
        "Open setup pull request",
        "unscored setup pull request",
        "not a passing eval",
    ):
        assert phrase in decide
    for phrase in (
        "Opening the setup pull request…",
        "Setup PR (unscored)",
        "Setup pull request",
        "different commits",
        "files are no longer kept",
        "same repository and ID",
    ):
        assert phrase in decided


def test_evals_guide_documents_eval_library_uuid_detail_and_tests_filter():
    """Tasks guide documents /tasks/eval-library/<taskId> and the Files Tests filter."""
    files_text = _text(_block("tasks", "tasks-evals-files-p"))
    assert "All files" in files_text
    assert "Tests" in files_text
    assert "256 KB" in files_text
    assert "withheld" in files_text

    detail_text = _text(_block("tasks", "tasks-evals-library-detail-p"))
    assert "/tasks/eval-library/<taskId>" in detail_text
    assert "Refinement is not switched on yet." in detail_text
    assert "Task not found." in detail_text
    assert "Provenance" in detail_text
    assert "Publication & PR history" in detail_text
    assert "View workflow map" in detail_text
    assert "Gate rounds" in detail_text
    assert "Task files" in detail_text
    assert "Original" in detail_text
    assert "Current (Git)" in detail_text
    assert "Compare" in detail_text
    assert "Reload current files" in detail_text
    assert "Open eval" in detail_text


def test_analyze_guide_documents_individual_seat_scores_and_precedence():
    """Analyze guide explains Seat score precedence, coverage, and no rankings."""
    role_text = _text(_block("analyze", "analyze-team-role"))
    members_text = _text(_block("analyze", "analyze-team-members"))
    for phrase in (
        "Seat score",
        "counted grade",
        "0.00",
        "not used",
        "Ungraded",
        "conflict",
        "graded, ungraded, not used, unknown and conflict",
        "not an individual ranking",
    ):
        assert phrase in role_text, phrase
    for phrase in (
        "Seat score",
        "By task",
        "0.00",
        "not used",
        "Ungraded",
        "conflict",
        "Selecting a Step hides Seat score",
        "no individual ranking",
    ):
        assert phrase in members_text, phrase
    assert "—" not in role_text
    assert "—" not in members_text


def test_task_search_guide_reveals_the_collection_heading():
    """The Tasks navigation entry and its contextual guide must lead to task search."""
    guide = next(g for g in load_seed_guides() if g["slug"] == "benchmarks")
    assert "Tasks" in _table("benchmarks", "benchmarks-table")
    target = {"key": "benchmarks-tasks", "block_id": "benchmarks-task-search"}
    assert target in guide["targets"]
    assert _block("benchmarks", target["block_id"])["type"] == "heading"


def test_guides_document_hosted_linear_tools_setting():
    """Plugins and Agent Control Plane guides document the Linear tools setting."""
    plugins = _text(
        _block("settings-plugins", "settings-plugins-refinement-linear-tools")
    )
    sandboxes = _text(_block("sandboxes", "sandboxes-mcp-refinement-linear"))
    for text in (plugins, sandboxes):
        assert "—" not in text
        for phrase in (
            "Where a deployment enables hosted Linear MCP",
            "Linear tools",
            "Off by default",
            "master rounds use the workflow setting",
            "personal",
            "organization",
            "create and update issues",
            "post comments",
            "read-only",
            "blocked",
            "linear-read",
            "linear-report",
        ):
            assert phrase in text, phrase
        assert "eval builders" in text.lower()
    assert "switching Linear tools off stops subsequent tool calls" in plugins
    assert "tool selection narrows access further" in sandboxes
