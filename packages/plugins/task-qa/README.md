# Task QA

Task QA is a conversational GE plugin, not a Harbor benchmark task. Admins select one of the installed conversation
harnesses (`codex`, `claude-code` or `antigravity-cli`, the choices `ge_core.conversation.conversation_clis()`
offers; `antigravity-cli` runs through the `agy` adapter in `CONVERSATION_HARNESSES`),
a model and their credential in Settings → Plugins. Private benchmark and My Tasks chats
read explicitly selected task versions, completed runs and saved reports.

The API authorizes evidence retrieval and prompt proposals. The selected harness runs in an isolated
session container. Native rollouts support resume; Harbor converts them to ATIF for
inspection and export. Chat usage is separate from benchmark evaluation spend.

Prompt changes require a user-selected path and approval of the exact diff. Evaluations
use GE's existing launcher and drafts, retain the fixed rubric and link the tested revision.
Only the user publishes changes through the app's existing PR workflow.

Deployment requirements and limits are in [the architecture note](../../../okf/architectures/task-qa.md).
The [acceptance cases](ACCEPTANCE.md) distinguish local evidence from hosted verification.
