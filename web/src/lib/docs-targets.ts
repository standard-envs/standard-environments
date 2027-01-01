import { SETTINGS_SECTIONS, settingsSectionFrom } from "@/app/(app)/settings/settings-sections";
import {
  benchmarksTabFrom,
  DEFAULT_BENCHMARKS_TAB,
  DEFAULT_TASKS_TAB,
  TASKS_SECTIONS,
  tasksSectionFrom,
  tasksTabFrom,
} from "@/app/(app)/tasks/tasks-sections";
import { BENCHMARK_TASK_SEARCH_PATH, benchmarkDetailKind } from "./benchmark-views";

const RUN_SETUP_NOTICE = "Choose a task and open its run setup to see this control.";
const TASK_SECTION_NOTICE = "Choose a task to see this section.";
const SANDBOX_DETAIL_NOTICE = "Open a sandbox from the Sandboxes table to see this section.";
const TRIAL_NOTICE = "Open a trial from a run to see this section.";
const ANALYSIS_REPORT_EXCLUDED = [/^\/benchmarks\/analyses(?:\/|$)/];
const RUN_SETUP_EXCLUDED = [/^\/tasks\/drafts\/[^/]+\/compare(?:\/|$)/];

/** The shared destinations documentation may reveal, never operational actions. A row's `view` is the
 * benchmark page tab that shows it, which a reveal opens. */
const TARGETS = [
  { key: "benchmarks", label: "Benchmark library", href: "/benchmarks", slug: "benchmarks" },
  { key: "benchmarks-tasks", label: "Benchmark task search", href: BENCHMARK_TASK_SEARCH_PATH, hostExactPaths: [BENCHMARK_TASK_SEARCH_PATH], slug: "benchmarks" },
  { key: "tasks", label: "Workspace", href: "/tasks", slug: "tasks" },
  { key: "tasks-create-benchmark", label: "Create custom benchmark", href: "/tasks", hostExactPaths: ["/tasks"], slug: "tasks", audience: "write" },
  { key: "tasks-build-agent", label: "Build with agent", href: "/tasks", hostExactPaths: ["/tasks"], slug: "tasks", audience: "write", contextNotice: "Look in My benchmarks. The builder plugin must be installed and allow you to start a conversation or read a saved one." },
  { key: "tasks-evals", label: "Evals", href: "/tasks?section=evals", hostExactPaths: ["/tasks"], slug: "tasks" },
  { key: "tasks-eval-library", label: "Eval library", href: "/tasks?section=eval-library", hostExactPaths: ["/tasks"], slug: "tasks" },
  { key: "tasks-edd", label: "EDD", href: "/tasks?section=edd", hostExactPaths: ["/tasks"], slug: "tasks" },
  { key: "tasks-eval-planner", label: "Eval planner", href: "/tasks?section=eval-planner", hostExactPaths: ["/tasks"], slug: "tasks" },
  { key: "tasks-agent-traces", label: "Workflows", href: "/tasks?section=workflows", hostExactPaths: ["/tasks"], slug: "tasks" },
  { key: "tasks-refinements", label: "Refinements", href: "/tasks?section=refinements", hostExactPaths: ["/tasks"], slug: "tasks" },
  { key: "tasks-custom-benchmarks", label: "My benchmarks", href: "/tasks", hostExactPaths: ["/tasks"], slug: "tasks" },
  { key: "tasks-forks", label: "Forks", href: "/tasks?section=tasks&tab=forks", hostExactPaths: ["/tasks"], slug: "tasks" },
  { key: "tasks-table", label: "Tasks", href: "/tasks?section=tasks", hostExactPaths: ["/tasks"], slug: "tasks" },
  { key: "tasks-instruction", label: "Task: Instruction", href: "/tasks", hostPaths: ["/tasks"], slug: "workbench", contextNotice: TASK_SECTION_NOTICE },
  { key: "tasks-criteria", label: "Task: Criteria", href: "/tasks", hostPaths: ["/tasks"], slug: "workbench", contextNotice: TASK_SECTION_NOTICE },
  { key: "tasks-environment", label: "Task: Environment", href: "/tasks", hostPaths: ["/tasks"], slug: "workbench", contextNotice: TASK_SECTION_NOTICE },
  { key: "tasks-files", label: "Task: Files", href: "/tasks", hostPaths: ["/tasks"], slug: "workbench", contextNotice: TASK_SECTION_NOTICE },
  { key: "tasks-gate", label: "Task: Gate checks", href: "/tasks", hostPaths: ["/tasks"], slug: "workbench", contextNotice: TASK_SECTION_NOTICE },
  { key: "tasks-runs", label: "Task: Runs", href: "/tasks", hostPaths: ["/tasks"], slug: "workbench", contextNotice: TASK_SECTION_NOTICE },
  { key: "sandboxes-home", label: "Agent Control Plane: Sandboxes", href: "/tasks?section=sandboxes", hostExactPaths: ["/tasks"], slug: "sandboxes", audience: "owner" },
  { key: "sandboxes-mcp", label: "Agent Control Plane: MCP", href: "/tasks?section=sandboxes&tab=mcp", hostExactPaths: ["/tasks"], slug: "sandboxes", audience: "owner" },
  { key: "sandboxes-triggers", label: "Agent Control Plane: Triggers", href: "/tasks?section=sandboxes&tab=triggers", hostExactPaths: ["/tasks"], slug: "sandboxes", audience: "owner" },
  { key: "sandboxes-schedules", label: "Agent Control Plane: Schedules", href: "/tasks?section=sandboxes&tab=schedules", hostExactPaths: ["/tasks"], slug: "sandboxes", audience: "owner" },
  { key: "sandboxes-setups", label: "Agent Control Plane: Setups", href: "/tasks?section=sandboxes&tab=setups", hostExactPaths: ["/tasks"], slug: "sandboxes", audience: "owner" },
  { key: "sandboxes-guide", label: "Agent Control Plane: Setup guide", href: "/tasks?section=sandboxes", hostExactPaths: ["/tasks"], slug: "sandboxes", audience: "owner", contextNotice: "Open the Setup guide above the launch form." },
  { key: "sandboxes-list", label: "Agent Control Plane: Sandboxes table", href: "/tasks?section=sandboxes", hostExactPaths: ["/tasks"], slug: "sandboxes", audience: "owner" },
  { key: "sandboxes-launch-setup", label: "Agent Control Plane: Launch: Setup", href: "/tasks?section=sandboxes", hostExactPaths: ["/tasks"], slug: "sandboxes", audience: "owner" },
  { key: "sandboxes-launch-repo", label: "Agent Control Plane: Launch: Repository and Branch", href: "/tasks?section=sandboxes", hostExactPaths: ["/tasks"], slug: "sandboxes", audience: "owner" },
  { key: "sandboxes-launch-prompt", label: "Agent Control Plane: Launch: Prompt", href: "/tasks?section=sandboxes", hostExactPaths: ["/tasks"], slug: "sandboxes", audience: "owner" },
  { key: "sandboxes-launch-size", label: "Agent Control Plane: Launch: Size", href: "/tasks?section=sandboxes", hostExactPaths: ["/tasks"], slug: "sandboxes", audience: "owner" },
  { key: "sandboxes-launch-mcp", label: "Agent Control Plane: Launch: MCP servers", href: "/tasks?section=sandboxes", hostExactPaths: ["/tasks"], slug: "sandboxes", audience: "owner" },
  { key: "sandboxes-launch-secrets", label: "Agent Control Plane: Launch: Secrets", href: "/tasks?section=sandboxes", hostExactPaths: ["/tasks"], slug: "sandboxes", audience: "owner" },
  { key: "sandboxes-launch-network", label: "Agent Control Plane: Launch: Network", href: "/tasks?section=sandboxes", hostExactPaths: ["/tasks"], slug: "sandboxes", audience: "owner" },
  { key: "sandboxes-launch-expiry", label: "Agent Control Plane: Launch: Expiry", href: "/tasks?section=sandboxes", hostExactPaths: ["/tasks"], slug: "sandboxes", audience: "owner" },
  { key: "sandboxes-launch-end", label: "Agent Control Plane: Launch: At the end", href: "/tasks?section=sandboxes", hostExactPaths: ["/tasks"], slug: "sandboxes", audience: "owner" },
  { key: "sandboxes-launch-name", label: "Agent Control Plane: Launch: Name", href: "/tasks?section=sandboxes", hostExactPaths: ["/tasks"], slug: "sandboxes", audience: "owner" },
  { key: "sandboxes-launch-privileged", label: "Agent Control Plane: Launch: Privileged container", href: "/tasks?section=sandboxes", hostExactPaths: ["/tasks"], slug: "sandboxes", audience: "owner" },
  { key: "sandboxes-detail-status", label: "Agent Control Plane: Sandbox: Status and cost", href: "/tasks?section=sandboxes", hostPaths: ["/tasks/sandboxes"], slug: "sandboxes", audience: "owner", contextNotice: SANDBOX_DETAIL_NOTICE },
  { key: "sandboxes-detail-files", label: "Agent Control Plane: Sandbox: Saved files", href: "/tasks?section=sandboxes", hostPaths: ["/tasks/sandboxes"], slug: "sandboxes", audience: "owner", contextNotice: SANDBOX_DETAIL_NOTICE },
  { key: "sandboxes-detail-connect", label: "Agent Control Plane: Sandbox: Connect", href: "/tasks?section=sandboxes", hostPaths: ["/tasks/sandboxes"], slug: "sandboxes", audience: "owner", contextNotice: SANDBOX_DETAIL_NOTICE },
  { key: "sandboxes-detail-info", label: "Agent Control Plane: Sandbox: Details", href: "/tasks?section=sandboxes", hostPaths: ["/tasks/sandboxes"], slug: "sandboxes", audience: "owner", contextNotice: SANDBOX_DETAIL_NOTICE },
  { key: "sandboxes-detail-network", label: "Agent Control Plane: Sandbox: Network", href: "/tasks?section=sandboxes", hostPaths: ["/tasks/sandboxes"], slug: "sandboxes", audience: "owner", contextNotice: SANDBOX_DETAIL_NOTICE },
  { key: "sandboxes-detail-terminal", label: "Agent Control Plane: Sandbox: Terminal", href: "/tasks?section=sandboxes", hostPaths: ["/tasks/sandboxes"], slug: "sandboxes", audience: "owner", contextNotice: SANDBOX_DETAIL_NOTICE },
  { key: "sandboxes-detail-ports", label: "Agent Control Plane: Sandbox: Ports", href: "/tasks?section=sandboxes", hostPaths: ["/tasks/sandboxes"], slug: "sandboxes", audience: "owner", contextNotice: SANDBOX_DETAIL_NOTICE },
  { key: "sandboxes-detail-mcp", label: "Agent Control Plane: Sandbox: MCP servers", href: "/tasks?section=sandboxes", hostPaths: ["/tasks/sandboxes"], slug: "sandboxes", audience: "owner", contextNotice: SANDBOX_DETAIL_NOTICE },
  { key: "sandboxes-detail-calls", label: "Agent Control Plane: Sandbox: MCP calls", href: "/tasks?section=sandboxes", hostPaths: ["/tasks/sandboxes"], slug: "sandboxes", audience: "owner", contextNotice: SANDBOX_DETAIL_NOTICE },
  { key: "sandboxes-mcp-address", label: "Agent Control Plane: MCP: Your address", href: "/tasks?section=sandboxes&tab=mcp", hostExactPaths: ["/tasks"], slug: "sandboxes", audience: "owner" },
  { key: "sandboxes-mcp-add", label: "Agent Control Plane: MCP: Add a server", href: "/tasks?section=sandboxes&tab=mcp", hostExactPaths: ["/tasks"], slug: "sandboxes", audience: "owner" },
  { key: "sandboxes-mcp-servers", label: "Agent Control Plane: MCP: Your servers", href: "/tasks?section=sandboxes&tab=mcp", hostExactPaths: ["/tasks"], slug: "sandboxes", audience: "owner" },
  { key: "sandboxes-mcp-tools", label: "Agent Control Plane: MCP: Allowed tools", href: "/tasks?section=sandboxes&tab=mcp", hostExactPaths: ["/tasks"], slug: "sandboxes", audience: "owner", contextNotice: "Open Configure, then Show tools on a server to see this section." },
  { key: "sandboxes-mcp-outside", label: "Agent Control Plane: MCP: Calls from outside", href: "/tasks?section=sandboxes&tab=mcp", hostExactPaths: ["/tasks"], slug: "sandboxes", audience: "owner" },
  { key: "sandboxes-triggers-cards", label: "Agent Control Plane: Triggers: Command cards", href: "/tasks?section=sandboxes&tab=triggers", hostExactPaths: ["/tasks"], slug: "sandboxes", audience: "owner" },
  { key: "sandboxes-triggers-command", label: "Agent Control Plane: Triggers: Command form", href: "/tasks?section=sandboxes&tab=triggers", hostExactPaths: ["/tasks"], slug: "sandboxes", audience: "owner", contextNotice: "Open a Command trigger form to see this section." },
  { key: "sandboxes-triggers-webhook", label: "Agent Control Plane: Triggers: Webhook form", href: "/tasks?section=sandboxes&tab=triggers", hostExactPaths: ["/tasks"], slug: "sandboxes", audience: "owner", contextNotice: "Open a Webhook trigger form to see this section." },
  { key: "sandboxes-triggers-linear", label: "Agent Control Plane: Triggers: Linear form", href: "/tasks?section=sandboxes&tab=triggers", hostExactPaths: ["/tasks"], slug: "sandboxes", audience: "owner", contextNotice: "Open a Linear trigger form to see this section." },
  { key: "sandboxes-triggers-github", label: "Agent Control Plane: Triggers: GitHub form", href: "/tasks?section=sandboxes&tab=triggers", hostExactPaths: ["/tasks"], slug: "sandboxes", audience: "owner", contextNotice: "Open a GitHub trigger form to see this section." },
  { key: "sandboxes-triggers-delete", label: "Agent Control Plane: Triggers: Test and delete", href: "/tasks?section=sandboxes&tab=triggers", hostExactPaths: ["/tasks"], slug: "sandboxes", audience: "owner", contextNotice: "Open a trigger to see its actions." },
  { key: "sandboxes-triggers-history", label: "Agent Control Plane: Triggers: Delivery history", href: "/tasks?section=sandboxes&tab=triggers", hostExactPaths: ["/tasks"], slug: "sandboxes", audience: "owner", contextNotice: "Open a trigger and its delivery history to see this section." },
  { key: "sandboxes-schedules-form", label: "Agent Control Plane: Schedules: Form", href: "/tasks?section=sandboxes&tab=schedules", hostExactPaths: ["/tasks"], slug: "sandboxes", audience: "owner", contextNotice: "Open a new or existing schedule to see its form." },
  { key: "sandboxes-schedules-run", label: "Agent Control Plane: Schedules: Run now", href: "/tasks?section=sandboxes&tab=schedules", hostExactPaths: ["/tasks"], slug: "sandboxes", audience: "owner", contextNotice: "Open Schedules and choose a schedule to see its actions." },
  { key: "sandboxes-setups-upload", label: "Agent Control Plane: Setups: Upload", href: "/tasks?section=sandboxes&tab=setups", hostExactPaths: ["/tasks"], slug: "sandboxes", audience: "owner" },
  { key: "sandboxes-setups-image", label: "Agent Control Plane: Setups: From an image", href: "/tasks?section=sandboxes&tab=setups", hostExactPaths: ["/tasks"], slug: "sandboxes", audience: "owner" },
  { key: "sandboxes-setups-build", label: "Agent Control Plane: Setups: Build", href: "/tasks?section=sandboxes&tab=setups", hostExactPaths: ["/tasks"], slug: "sandboxes", audience: "owner", contextNotice: "Choose a setup to see its build controls." },
  { key: "sandboxes-setups-pull", label: "Agent Control Plane: Setups: Pull from GitHub", href: "/tasks?section=sandboxes&tab=setups", hostExactPaths: ["/tasks"], slug: "sandboxes", audience: "owner", contextNotice: "Choose a repository setup to see its source." },
  { key: "sandboxes-setups-edit", label: "Agent Control Plane: Setups: Edit", href: "/tasks?section=sandboxes&tab=setups", hostExactPaths: ["/tasks"], slug: "sandboxes", audience: "owner", contextNotice: "Choose a setup to edit it." },
  { key: "sandboxes-setups-revisions", label: "Agent Control Plane: Setups: Revisions", href: "/tasks?section=sandboxes&tab=setups", hostExactPaths: ["/tasks"], slug: "sandboxes", audience: "owner", contextNotice: "Choose a setup to see its revisions." },
  { key: "harnesses", label: "Harnesses", href: "/harnesses", slug: "harnesses" },
  { key: "harnesses-library", label: "Harnesses: Library", href: "/harnesses", hostExactPaths: ["/harnesses"], slug: "harnesses", contextNotice: "Open Library to see the public harness catalog." },
  { key: "harnesses-source", label: "Harnesses: Original source and Harbor adapter", href: "/harnesses", hostPaths: ["/harnesses"], excludedPaths: ["/harnesses/versions"], slug: "harnesses", contextNotice: "Choose a community harness to see its source and Harbor adapter." },
  { key: "harnesses-integration", label: "Harnesses: Integration details", href: "/harnesses", hostPaths: ["/harnesses"], excludedPaths: ["/harnesses/versions"], slug: "harnesses", contextNotice: "Open a harness source import to see its integration details." },
  { key: "harnesses-mine", label: "Harnesses: My harnesses", href: "/harnesses", hostExactPaths: ["/harnesses"], hostPaths: ["/harnesses/versions"], slug: "harnesses", contextNotice: "Open My harnesses to see your private harness versions." },
  { key: "mcp", label: "MCP", href: "/mcp", slug: "mcp-catalog" },
  { key: "mcp-library", label: "MCP: Catalogue", href: "/mcp", hostExactPaths: ["/mcp"], slug: "mcp-catalog", contextNotice: "Open MCP to browse the server catalogue." },
  { key: "mcp-source", label: "MCP: Server source and task snippet", href: "/mcp", hostPaths: ["/mcp"], slug: "mcp-catalog", contextNotice: "Choose an MCP server to inspect its source and task snippet." },
  { key: "campaigns", label: "Campaigns", href: "/campaigns", slug: "campaigns" },
  { key: "review", label: "Human review", href: "/review", slug: "review" },
  { key: "settings", label: "Settings", href: "/settings", slug: "credentials" },
  { key: "settings-profile", label: "Settings: Profile", href: "/settings?section=profile", hostPaths: ["/settings"], slug: "credentials" },
  { key: "settings-credentials", label: "Settings: Credentials", href: "/settings?section=credentials", hostPaths: ["/settings"], slug: "settings-credentials" },
  { key: "settings-credentials-add", label: "Settings: Stored credentials", href: "/settings?section=credentials", hostPaths: ["/settings"], slug: "settings-credentials" },
  { key: "settings-credentials-stored", label: "Settings: Key vault and write-only custody", href: "/settings?section=credentials", hostPaths: ["/settings"], slug: "settings-credentials" },
  { key: "settings-credentials-gateway", label: "Settings: LLM gateway and virtual keys", href: "/settings?section=credentials", hostPaths: ["/settings"], slug: "settings-credentials" },
  { key: "settings-credentials-runtime", label: "Settings: Harness OAuth delivery and artifact scrubbing", href: "/settings?section=credentials", hostPaths: ["/settings"], slug: "settings-credentials" },
  { key: "settings-credentials-endpoints", label: "Settings: Self-hosted servers", href: "/settings?section=credentials", hostPaths: ["/settings"], slug: "settings-credentials" },
  { key: "settings-api-keys", label: "Settings: API keys", href: "/settings?section=api-keys", hostPaths: ["/settings"], slug: "settings-api-keys" },
  // The compact intro stays bound to the CLI block on purpose; the "How to use a key"
  // button beside it opens the whole guide.
  { key: "settings-api-keys-cli", label: "Settings: se command-line tool", href: "/settings?section=api-keys", hostPaths: ["/settings"], slug: "settings-api-keys" },
  { key: "settings-api-keys-create", label: "Settings: Create a key", href: "/settings?section=api-keys", hostPaths: ["/settings"], slug: "settings-api-keys", audience: "write" },
  { key: "settings-api-keys-revoke", label: "Settings: Your keys", href: "/settings?section=api-keys", hostPaths: ["/settings"], slug: "settings-api-keys" },
  { key: "settings-api-keys-call-records", label: "Settings: Call records", href: "/settings?section=api-keys", hostPaths: ["/settings"], slug: "settings-api-keys" },
  { key: "settings-api-keys-call-records-deletion", label: "Settings: Delete saved call records", href: "/settings?section=api-keys", hostPaths: ["/settings"], slug: "settings-api-keys" },
  { key: "settings-repositories", label: "Settings: Repositories", href: "/settings?section=repositories", hostPaths: ["/settings"], slug: "settings-repositories" },
  { key: "settings-repositories-connect", label: "Settings: Connect GitHub", href: "/settings?section=repositories", hostPaths: ["/settings"], slug: "settings-repositories" },
  { key: "settings-repositories-import", label: "Settings: Import evals", href: "/settings?section=repositories", hostPaths: ["/settings"], slug: "settings-repositories" },
  { key: "settings-databases", label: "Settings: Databases", href: "/settings?section=databases", hostPaths: ["/settings"], slug: "credentials" },
  // The section id fixes these keys (settings-surface.tsx) and the Task orgs rename freed them, so no row can keep the old meaning.
  // The published Task orgs guide holds them until Update and publish, which rebinds both guides in one step.
  // Review (STA-1061), shown invalid: the filter below drops a row whose tab this build lacks; the guides stay for builds that show it.
  { key: "settings-organizations", label: "Settings: Organizations", href: "/settings?section=organizations", hostPaths: ["/settings"], slug: "settings-billing-organizations", audience: "all" },
  { key: "settings-organizations-create", label: "Settings: Create an organization", href: "/settings?section=organizations", hostPaths: ["/settings"], slug: "settings-billing-organizations", audience: "all" },
  { key: "settings-organizations-invitations", label: "Settings: Invitations to you", href: "/settings?section=organizations", hostPaths: ["/settings"], slug: "settings-billing-organizations", audience: "all" },
  { key: "settings-organizations-members", label: "Settings: Organization members", href: "/settings?section=organizations", hostPaths: ["/settings"], slug: "settings-billing-organizations", audience: "all" },
  { key: "settings-usage", label: "Settings: Usage", href: "/settings?section=usage", hostPaths: ["/settings"], slug: "settings-billing-organizations", audience: "all" },
  // The key keeps its first name, which the guides and the balance card bind to.
  { key: "settings-charges-balance", label: "Settings: Balance and add credit", href: "/settings?section=usage", hostPaths: ["/settings"], slug: "settings-billing-organizations", audience: "all" },
  { key: "settings-task-orgs", label: "Settings: Task orgs", href: "/settings?section=task-orgs", hostPaths: ["/settings"], slug: "settings-organizations", audience: "write" },
  { key: "settings-task-orgs-create", label: "Settings: Create an org", href: "/settings?section=task-orgs", hostPaths: ["/settings"], slug: "settings-organizations", audience: "write" },
  { key: "settings-task-orgs-members", label: "Settings: Task org members", href: "/settings?section=task-orgs", hostPaths: ["/settings"], slug: "settings-organizations", audience: "write" },
  { key: "settings-plugins", label: "Settings: Plugins", href: "/settings?section=plugins", hostPaths: ["/settings"], slug: "settings-plugins" },
  { key: "settings-dataset-imports", label: "Settings: Dataset imports", href: "/settings?section=dataset-imports", hostPaths: ["/settings"], slug: "settings-admin", audience: "admin" },
  { key: "settings-failed-runs", label: "Settings: Failed runs", href: "/settings?section=failed-runs", hostPaths: ["/settings"], slug: "settings-admin", audience: "admin" },
  { key: "settings-people", label: "Settings: People", href: "/settings?section=people", hostPaths: ["/settings"], slug: "settings-people-usage", audience: "owner" },
  { key: "settings-charges", label: "Settings: Charges", href: "/settings?section=charges", hostPaths: ["/settings"], slug: "settings-people-usage", audience: "owner" },
  { key: "settings-compute-usage", label: "Settings: Compute usage", href: "/settings?section=compute-usage", hostPaths: ["/settings"], slug: "settings-people-usage", audience: "owner" },
  { key: "settings-activity", label: "Settings: Activity", href: "/settings?section=activity", hostPaths: ["/settings"], slug: "settings-admin", audience: "owner" },
  { key: "task-qa", label: "Task QA conversation", href: "/benchmarks", hostExactPaths: ["/benchmarks"], hostPaths: ["/benchmarks/custom"], view: "qa", slug: "benchmarks", audience: "admin", contextNotice: "Choose a custom benchmark and open its Task QA conversation to see this control." },
  // Review finding shown invalid: the library list hosts these rows on purpose; a reveal there waits with
  // its notice and clicks the Analyze tab once the viewer opens a benchmark.
  { key: "analyze-sectors", label: "Analyze: Sectors", href: "/benchmarks", hostPaths: ["/benchmarks"], excludedPathPatterns: ANALYSIS_REPORT_EXCLUDED, view: "analyze", slug: "analyze", contextNotice: "Open a benchmark's Analyze tab to see its Sector section." },
  // The analyze-* rows mirror SECTORS (board-cards.tsx) and stay literal: DocsTargetKey comes from this
  // array and SECTORS imports it, so deriving them here would be a cycle. analyze-board.test.tsx fails on drift.
  { key: "analyze-cost", label: "Analyze: Cost and tokens", href: "/benchmarks", hostPaths: ["/benchmarks"], excludedPathPatterns: ANALYSIS_REPORT_EXCLUDED, view: "analyze", slug: "analyze", contextNotice: "Open a benchmark's Analyze tab to see its Cost and tokens section." },
  { key: "analyze-time", label: "Analyze: Time and speed", href: "/benchmarks", hostPaths: ["/benchmarks"], excludedPathPatterns: ANALYSIS_REPORT_EXCLUDED, view: "analyze", slug: "analyze", contextNotice: "Open a benchmark's Analyze tab to see its Time and speed section." },
  { key: "analyze-outcome", label: "Analyze: Outcome and quality", href: "/benchmarks", hostPaths: ["/benchmarks"], excludedPathPatterns: ANALYSIS_REPORT_EXCLUDED, view: "analyze", slug: "analyze", contextNotice: "Open a benchmark's Analyze tab to see its Outcome and quality section." },
  { key: "analyze-reliability", label: "Analyze: Consistency and reruns", href: "/benchmarks", hostPaths: ["/benchmarks"], excludedPathPatterns: ANALYSIS_REPORT_EXCLUDED, view: "analyze", slug: "analyze", contextNotice: "Open a benchmark's Analyze tab to see its Consistency and reruns section." },
  { key: "analyze-significance", label: "Analyze: Head to head and significance", href: "/benchmarks", hostPaths: ["/benchmarks"], excludedPathPatterns: ANALYSIS_REPORT_EXCLUDED, view: "analyze", slug: "analyze", contextNotice: "Open a benchmark's Analyze tab to see its Head to head and significance section." },
  { key: "analyze-behaviour", label: "Analyze: Behaviour", href: "/benchmarks", hostPaths: ["/benchmarks"], excludedPathPatterns: ANALYSIS_REPORT_EXCLUDED, view: "analyze", slug: "analyze", contextNotice: "Open a benchmark's Analyze tab to see its Behaviour section." },
  { key: "analyze-judge", label: "Analyze: Grader agreement", href: "/benchmarks", hostPaths: ["/benchmarks"], excludedPathPatterns: ANALYSIS_REPORT_EXCLUDED, view: "analyze", slug: "analyze", contextNotice: "Open a benchmark's Analyze tab to see its Grader agreement section." },
  { key: "analyze-tasks", label: "Analyze: Tasks", href: "/benchmarks", hostPaths: ["/benchmarks"], excludedPathPatterns: ANALYSIS_REPORT_EXCLUDED, view: "analyze", slug: "analyze", contextNotice: "Open a benchmark's Analyze tab to see its Tasks section." },
  { key: "custom-benchmark-tabs", label: "Custom benchmark: Tabs", href: "/tasks", benchmarkDetail: "custom", slug: "custom-benchmarks", contextNotice: "Open one of your benchmarks under My benchmarks to see its tabs." },
  { key: "benchmark-tabs", label: "Benchmark: Tabs", href: "/benchmarks", benchmarkDetail: "library", slug: "benchmarks", contextNotice: "Open a benchmark to see its tabs." },
  { key: "trial-transcript", label: "Trial: Transcript and files", href: "/tasks", hostPaths: ["/trials"], slug: "read-a-trial", contextNotice: TRIAL_NOTICE },
  { key: "trial-grades", label: "Trial: Grades", href: "/tasks", hostPaths: ["/trials"], slug: "read-a-trial", contextNotice: TRIAL_NOTICE },
  { key: "trial-analyze", label: "Trial: SE analyze", href: "/tasks", hostPaths: ["/trials"], slug: "read-a-trial", contextNotice: "Open a finished trial from a run to see its SE analyze control." },
  { key: "run-agent", label: "Run setup: Agent", href: "/tasks", hostPaths: ["/tasks"], excludedPaths: ["/tasks/build"], excludedPathPatterns: RUN_SETUP_EXCLUDED, slug: "run-setup", contextNotice: RUN_SETUP_NOTICE },
  { key: "run-grading", label: "Run setup: Grading", href: "/tasks", hostPaths: ["/tasks"], excludedPaths: ["/tasks/build"], excludedPathPatterns: RUN_SETUP_EXCLUDED, slug: "run-setup", contextNotice: RUN_SETUP_NOTICE },
  { key: "run-execution", label: "Run setup: Execution", href: "/tasks", hostPaths: ["/tasks"], excludedPaths: ["/tasks/build"], excludedPathPatterns: RUN_SETUP_EXCLUDED, slug: "run-setup", contextNotice: RUN_SETUP_NOTICE },
] as const;

/** Identify the app route without the reader-owned `docs` and `docsBlock` parameters. */
export function docsAppRoute(pathname: string, search: URLSearchParams | string): string {
  const params = new URLSearchParams(typeof search === "string" ? search : search.toString());
  params.delete("docs"); params.delete("docsBlock");
  const query = params.toString();
  return query ? `${pathname}?${query}` : pathname;
}

/** Read the section named by a target href's query string. */
function targetSection(href: string): string | null {
  const query = href.includes("?") ? href.slice(href.indexOf("?") + 1).split("#", 1)[0] : "";
  return new URLSearchParams(query).get("section");
}

/** Resolve the active tab for a Hub section, omitting core defaults. */
function hubTab(section: string, requested: string | null): string | null {
  if (section === "benchmarks") {
    const tab = benchmarksTabFrom(requested ?? undefined);
    return tab === DEFAULT_BENCHMARKS_TAB ? null : tab;
  }
  if (section === "tasks") {
    const tab = tasksTabFrom(requested ?? undefined);
    return tab === DEFAULT_TASKS_TAB ? null : tab;
  }
  return requested || null;
}

/** Offer links only when this build registers the Settings or Hub panel they open. */
export const DOCS_TARGETS = TARGETS.filter(({ href }) => {
  const path = href.split(/[?#]/, 1)[0];
  const section = targetSection(href);
  if (path === "/settings") return section === null || SETTINGS_SECTIONS.some(/** Match the linked panel. */ (tab) => tab.id === section);
  if (path === "/tasks" && section !== null) return TASKS_SECTIONS.some(/** Match the linked Hub section. */ (tab) => tab.id === section);
  return true;
});

export type DocsTargetKey = (typeof TARGETS)[number]["key"];

/** Retired explicit documentation links, replaced once when a page opens on them. */
export const RETIRED_DOCS_LINKS = [
  {
    pathname: "/tasks",
    search: { section: "sandboxes", tab: "triggers", docs: "tasks", docsBlock: "tasks-new-task" },
    replacement: { slug: "sandboxes", blockId: "sandboxes-trig-head", targetKey: "sandboxes-triggers" },
  },
] as const;

/** Check whether a target's canonical href matches the current section and tab. */
export function docsTargetMatchesLocation(key: string, pathname: string, search: string): boolean {
  const target = DOCS_TARGETS.find(/** Match the registered target key. */ (item) => item.key === key);
  if (!target) return false;
  const destination = new URL(target.href, "http://docs.local");
  if (destination.pathname !== pathname) return false;
  const current = new URLSearchParams(search);
  if (pathname === "/tasks") {
    const section = tasksSectionFrom(current.get("section") ?? undefined);
    const targetHubSection = tasksSectionFrom(destination.searchParams.get("section") ?? undefined);
    return targetHubSection === section && hubTab(section, destination.searchParams.get("tab")) === hubTab(section, current.get("tab"));
  }
  if (pathname === "/settings") {
    return settingsSectionFrom(current.get("section") ?? undefined) === settingsSectionFrom(destination.searchParams.get("section") ?? undefined);
  }
  return false;
}

/** Check whether a registered documentation target is available to the caller. */
export function docsTargetAccessible(key: string, capabilities: { isAdmin?: boolean; isOwner?: boolean; canWrite?: boolean }): boolean {
  const target = DOCS_TARGETS.find(/** Match the registered target key. */ (item) => item.key === key);
  if (!target) return false;
  if ("audience" in target && target.audience === "owner") return Boolean(capabilities.isOwner);
  if ("audience" in target && target.audience === "admin") return Boolean(capabilities.isAdmin);
  if ("audience" in target && target.audience === "write") return capabilities.canWrite ?? true;
  return true;
}

/** Prefer an exact page before the first matching route family. */
export function docsRouteTarget(pathname: string) {
  return DOCS_TARGETS.find(/** Match a registered page. */ (target) => pathname === target.href)
    ?? DOCS_TARGETS.find(/** Match a detail page. */ (target) => pathname.startsWith(`${target.href}/`));
}

/** Routes where a contextual control may be mounted, independent of its fallback. */
export function docsTargetHostsPath(key: string, pathname: string): boolean {
  const target = DOCS_TARGETS.find(/** Match the registered target key. */ (item) => item.key === key);
  if (!target) return false;
  if ("benchmarkDetail" in target) return benchmarkDetailKind(pathname) === target.benchmarkDetail;
  const excluded: readonly string[] = "excludedPaths" in target ? target.excludedPaths : [];
  if (excluded.some(/** Reject paths outside this target’s host family. */ (path) => pathname === path || pathname.startsWith(`${path}/`))) return false;
  const patterns: readonly RegExp[] = "excludedPathPatterns" in target ? target.excludedPathPatterns : [];
  if (patterns.some(/** Reject route families excluded from this target. */ (pattern) => pattern.test(pathname))) return false;
  const exact: readonly string[] = "hostExactPaths" in target ? target.hostExactPaths : [];
  const paths: readonly string[] = "hostPaths" in target ? target.hostPaths : ("hostExactPaths" in target ? [] : [target.href]);
  return exact.includes(pathname) || paths.some(/** Match a host route and its detail pages. */ (path) => pathname === path || pathname.startsWith(`${path}/`));
}

/** Check whether a path is the fallback page a reveal opens when its control is not mounted. */
export function docsTargetFallbackPath(key: string, pathname: string): boolean {
  const target = DOCS_TARGETS.find(/** Match the registered target key. */ (item) => item.key === key);
  return target?.href.split(/[?#]/, 1)[0] === pathname;
}

/** Map a Settings section id to its registered documentation target key when present. */
export function settingsDocsTarget(section: string): string | undefined {
  const key = `settings-${section}`;
  return DOCS_TARGETS.some(/** Match a registered settings target key. */ (target) => target.key === key) ? key : undefined;
}
