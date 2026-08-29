/**
 * Typed fixtures standing in for the API (SPEC §7 is not built yet).
 *
 * These are shaped exactly like the eventual responses, so swapping in
 * openapi-fetch + generated types is a change to `client.ts` only. Nothing
 * outside `src/data` knows these are fixtures.
 */

import type {
  AgentRosterEntry,
  Credential,
  CriteriaSet,
  GradeReport,
  Task,
  TaskSummary,
  Transcript,
  TrialSummary,
} from "@/contracts";

export const agentRoster: readonly AgentRosterEntry[] = [
  {
    name: "claude-code",
    state: "available",
    credentialProvider: "anthropic",
    credentialKinds: ["oauth_subscription", "api_key"],
    satisfyingCredentialId: "cred_anthropic_oauth",
    satisfyingCredentialSource: "byo_oauth",
    routing: {
      classification: "subscription-cli",
      acceptedProviders: ["anthropic"],
      modelNameSeparator: "/",
      credentialChannel: "model_connection",
      evidenceFreshness: "fresh",
    },
    modelCatalog: { state: "runtime_default", choices: [] },
  },
  {
    name: "codex",
    state: "available",
    credentialProvider: "openai",
    credentialKinds: ["oauth_subscription", "api_key"],
    satisfyingCredentialId: "cred_codex_auth_json",
    satisfyingCredentialSource: "byo_oauth",
    routing: {
      classification: "subscription-cli",
      acceptedProviders: ["openai"],
      modelNameSeparator: "/",
      credentialChannel: "model_connection",
      evidenceFreshness: "fresh",
    },
    modelCatalog: { state: "runtime_default", choices: [] },
  },
  {
    name: "qwen-coder",
    state: "unavailable",
    credentialProvider: "openai",
    credentialKinds: ["api_key"],
    reason: "Add a usable openai api_key credential to run this agent.",
    routing: {
      classification: "shared-routing",
      acceptedProviders: ["openai"],
      modelNameSeparator: "/",
      credentialChannel: "model_connection",
      evidenceFreshness: "fresh",
    },
    modelCatalog: { state: "runtime_default", choices: [] },
  },
  {
    name: "aider",
    state: "unavailable",
    credentialKinds: [],
    reason:
      "Pinned Harbor does not declare one supported credential provider for this agent; provider-selectable models are not offered until their credential path can be proven.",
    routing: {
      classification: "shared-routing",
      acceptedProviders: ["anthropic", "openai"],
      modelNameSeparator: "/",
      credentialChannel: "model_connection",
      evidenceFreshness: "fresh",
    },
    modelCatalog: { state: "unknown", choices: [] },
  },
];

/**
 * The vault's fixtures (SPEC §5.3c, §8.4j).
 *
 * Every `hint` here is a plausible *shape* and not a truncation of anything —
 * these are what the server sends, which is already the non-reversible form.
 * There is no `secret` field to populate, which is the point: a fixture file
 * that could hold a credential is a fixture file somebody eventually pastes
 * one into.
 */
export const credentials: readonly Credential[] = [
  {
    id: "cred_anthropic_oauth",
    provider: "anthropic",
    kind: "oauth_subscription",
    label: "claude-code (max) subscription",
    fingerprint: "e40d5f4ec1a24b7f8d3e05c9a17b2f64",
    hint: "sk-ant-…9c2f",
    credentialSource: "byo_oauth",
    isDefault: false,
    health: "valid",
    usable: true,
    createdAt: new Date(Date.now() - 3 * 86400_000).toISOString(),
    lastUsedAt: new Date(Date.now() - 2 * 3600_000).toISOString(),
    expiresAt: new Date(Date.now() + 20 * 86400_000).toISOString(),
  },
  {
    id: "cred_codex_auth_json",
    provider: "openai",
    kind: "oauth_subscription",
    label: "codex auth.json (chatgpt)",
    fingerprint: "5717f2bd3c8e40a19b6d2f7c05e8a341",
    hint: "auth.json",
    credentialSource: "byo_oauth",
    isDefault: false,
    // No expiry recorded: `unknown`, not `valid` — we have not checked.
    health: "unknown",
    usable: true,
    createdAt: new Date(Date.now() - 3 * 86400_000).toISOString(),
  },
  {
    // Gemini's subscription terms are unresearched (SPEC §5.3c), so the vault
    // stores the assertion and refuses the run. Rendered disabled with the
    // reason rather than hidden — see the module's docstring.
    id: "cred_google_oauth",
    provider: "google",
    kind: "oauth_subscription",
    label: "gemini subscription",
    fingerprint: "9a1c3e5f7b9d2048c6e0a2b4d6f80135",
    hint: "…4f2a",
    credentialSource: "byo_oauth",
    isDefault: false,
    // No verified mapping for this provider/kind pair — the server's own word.
    health: "unsupported",
    usable: false,
    unusableReason:
      "google oauth_subscription has no verified credential mapping — its subscription terms are unresearched",
    createdAt: new Date(Date.now() - 86400_000).toISOString(),
  },
];

// This UUID is fixture identity, not proof that an API task exists. The launch
// client resolves it through GET /tasks/{id} and disables Run on 404; syntax
// alone must never turn a preview fixture into real billable work.
export const TASK_ID = "a3f9c1d8-4be2-477c-9a1c-3d5e7f9a1b3c";
export const TRIAL_ID = "trl_8f2a41";

export const task: Task = {
  id: TASK_ID,
  org: "bookkeeping",
  name: "q3-ledger-reconcile",
  version: "0.3.0",
  digest: "sha256:a3f9c1d84be2077c5f1b9e3a6c0d2418ff5e7b9a1c3d5e7f9a1b3c5d7e9f1a3b",
  title: "Q3 ledger reconciliation",
  instruction: `You are the bookkeeper for Harbor Lane Coffee. Reconcile the Q3 general
ledger against the bank statement in /app/filesystem/statements/.

Produce reconciliation.xlsx with every variance itemized, and write a
short memo.md explaining what caused each one to a non-accountant.`,
  domain: "accounting",
  category: "Reconciliation",
  state: "draft",
  harborVersion: "0.21.0",
  contributorId: "usr_dev",
  provenance: "contributed",
  updatedAt: new Date(Date.now() - 42 * 60_000).toISOString(),
  apps: [
    { id: "filesystem", name: "Filesystem", image: "apps/filesystem:1.4", stateful: false },
    { id: "sheets", name: "Spreadsheets", image: "apps/sheets:2.1", stateful: false },
    { id: "ledger", name: "ERPNext Books", image: "apps/erpnext:14.2", stateful: true },
  ],
  gate: [
    { id: "schema", label: "schema valid", kind: "check", status: "pass" },
    {
      id: "canary",
      label: "canary present",
      kind: "info",
      status: "pass",
      detail: "Contamination provenance, not a pass/fail check.",
    },
    {
      id: "nop",
      label: "nop 0.0",
      kind: "check",
      status: "pass",
      detail: "do-nothing agent scored 0.0",
    },
    {
      id: "oracle",
      label: "oracle 1.0",
      kind: "check",
      status: "not_run",
      detail: "not run since last edit",
      offerable: true,
    },
    { id: "check", label: "check · harbor analyze", kind: "check", status: "not_run" },
  ],
  gateOutcome: "not_run",
  gatePassed: false,
};

export const criteria: CriteriaSet = {
  aggregation: "weighted_mean",
  criteria: [
    {
      id: "balance_ties",
      statement: "Reconciled balance ties to the bank statement to the cent",
      kind: "programmatic",
      weight: 2,
      path: "tests/ledger/balance_ties.py",
      dimension: "ledger",
      fn: "rk.spreadsheet_cell_equals",
      config: {
        target: "reconciliation.xlsx!B42",
        compare: "final",
        tolerance: "0.00",
      },
    },
    {
      id: "no_orphans",
      statement: "Every ledger row is matched or explicitly flagged — no orphans left",
      kind: "programmatic",
      weight: 2,
      path: "tests/ledger/no_orphans.py",
      dimension: "ledger",
      fn: "rk.column_no_blanks",
      config: { file: "reconciliation.xlsx", column: "status" },
      shared: true,
    },
    {
      id: "workbook_exists",
      statement: "reconciliation.xlsx is written to the working tree",
      kind: "programmatic",
      weight: 1,
      path: "tests/ledger/workbook_exists.py",
      dimension: "ledger",
      fn: "rk.file_exists",
      config: { path: "/app/filesystem/reconciliation.xlsx" },
    },
    {
      id: "memo_plain",
      statement: "Memo explains each variance in plain language a non-accountant follows",
      kind: "judge",
      weight: 1,
      path: "tests/memo/memo_plain.toml",
      dimension: "memo",
      fn: "rk.llm_judge",
      config: { file: "memo.md", model: "judge-default" },
      rubric: {
        type: "binary",
        judge: "claude-code",
        prompt:
          "Rewards concrete causes over jargon. Penalizes unexplained accounting terms and any variance left unaddressed.",
      },
    },
    {
      id: "memo_no_fabrication",
      statement: "Memo cites no figure absent from the reconciliation workbook",
      kind: "judge",
      weight: 2,
      path: "tests/memo/memo_no_fabrication.toml",
      dimension: "memo",
      fn: "rk.llm_judge",
      config: { file: "memo.md", artifacts: "reconciliation.xlsx" },
      rubric: {
        type: "binary",
        judge: "claude-code",
        prompt: "Fails if any monetary figure in the memo is absent from the workbook.",
        negated: true,
      },
    },
  ],
};

export const transcript: Transcript = {
  trialId: TRIAL_ID,
  agent: "claude-code",
  model: "anthropic/claude-sonnet-4-5",
  modelProvider: "anthropic",
  status: "complete",
  startedAt: new Date(Date.now() - 12 * 60_000).toISOString(),
  durationMs: 6500,
  costUsd: 0.1842,
  costMeasurementSource: "harbor_context",
  tokens: { input: 28100, cache: 19200, output: 4100 },
  steps: [
    {
      id: "s1",
      kind: "setup",
      name: "environment ready",
      detail: "apps/erpnext:14.2 · 3 MCP servers · snapshot captured",
      durationMs: 600,
    },
    {
      id: "s2",
      kind: "tool",
      name: "read_file",
      detail: "/app/filesystem/statements/q3-bank.csv",
      durationMs: 900,
      tokens: { input: 4120, output: 96 },
      payload:
        "date,description,amount\n2024-07-02,DEPOSIT 4412,+12,480.00\n2024-07-05,SUPPLIER ACH,-3,209.14\n… 136 more rows",
    },
    {
      id: "s3",
      kind: "tool",
      name: "query_ledger",
      detail: "SELECT * FROM journal WHERE period = 'Q3'",
      durationMs: 1100,
      tokens: { input: 810, output: 2240 },
      payload: "142 rows · 8 accounts · debit total 481,209.44 · credit total 481,209.44",
    },
    {
      id: "s4",
      kind: "think",
      name: "thinking",
      detail: "142 journal rows, 138 statement lines — 4 unmatched",
      durationMs: 1400,
      tokens: { input: 6200, output: 780 },
    },
    {
      id: "s5",
      kind: "tool",
      name: "write_sheet",
      detail: "reconciliation.xlsx · 142 rows · variance column",
      durationMs: 1000,
      tokens: { input: 1100, output: 3400 },
    },
    {
      id: "s6",
      kind: "tool",
      name: "write_file",
      detail: "memo.md · 310 words",
      durationMs: 800,
      tokens: { input: 900, output: 620 },
    },
    {
      id: "s7",
      kind: "final",
      name: "final answer",
      detail: "Reconciled Q3. Four variances itemized in the memo.",
      durationMs: 700,
    },
  ],
};

export const grade: GradeReport = {
  trialId: TRIAL_ID,
  aggregation: "weighted_mean",
  total: 0.75,
  reportedReward: 0.75,
  meanScore: 0.75,
  entries: [
    {
      dimension: "mean_score",
      criterionId: "balance_ties",
      status: "scored",
      score: 1,
      weight: 2,
      note: "Cell B42 = 48,213.66 · matches statement total exactly.",
      groundTruth: 1,
    },
    {
      dimension: "mean_score",
      criterionId: "no_orphans",
      status: "scored",
      score: 0,
      weight: 2,
      failureReason:
        "3 rows have a blank `status` (rows 88, 91, 104). The agent reconciled the totals but never flagged the unmatched entries.",
    },
    {
      dimension: "mean_score",
      criterionId: "workbook_exists",
      status: "scored",
      score: 1,
      weight: 1,
      note: "Found at /app/filesystem/reconciliation.xlsx (41 KB).",
    },
    {
      dimension: "mean_score",
      criterionId: "memo_plain",
      status: "scored",
      score: 1,
      weight: 1,
      note: "Judge: explains all four variances with concrete causes; no unexplained jargon. Agreement with GT on 12/12 prior runs.",
      groundTruth: 1,
    },
    {
      dimension: "mean_score",
      criterionId: "memo_no_fabrication",
      status: "scored",
      score: 1,
      weight: 2,
      note: "Every figure in the memo resolves to a workbook cell.",
    },
  ],
};

export const trials: readonly TrialSummary[] = [
  {
    id: TRIAL_ID,
    taskId: TASK_ID,
    agent: "claude-code",
    model: "anthropic/claude-sonnet-4-5",
    status: "complete",
    score: 0.75,
    costUsd: 0.1842,
    startedAt: transcript.startedAt,
  },
  {
    id: "trl_71c0de",
    taskId: TASK_ID,
    agent: "oracle",
    model: "—",
    status: "complete",
    score: 1,
    costUsd: 0,
    startedAt: new Date(Date.now() - 55 * 60_000).toISOString(),
  },
  {
    id: "trl_00a1b2",
    taskId: TASK_ID,
    agent: "nop",
    model: "—",
    status: "complete",
    score: 0,
    costUsd: 0,
    startedAt: new Date(Date.now() - 56 * 60_000).toISOString(),
  },
];

export const taskList: readonly TaskSummary[] = [
  {
    id: TASK_ID,
    org: task.org,
    name: task.name,
    title: task.title,
    domain: task.domain,
    category: task.category,
    state: "draft",
    version: task.version,
    updatedAt: task.updatedAt,
    criteriaCount: criteria.criteria.length,
    lastScore: 0.75,
    provenance: "contributed",
  },
  {
    id: "tsk_ar_aging_memo",
    org: "bookkeeping",
    name: "ar-aging-memo",
    title: "AR aging summary + collections memo",
    domain: "accounting",
    category: null,
    state: "submitted",
    version: "1.1.0",
    updatedAt: new Date(Date.now() - 5 * 3600_000).toISOString(),
    criteriaCount: 7,
    lastScore: 1,
    provenance: "contributed",
  },
  {
    id: "tsk_emr_intake",
    org: "clinical",
    name: "emr-intake-triage",
    title: "New-patient intake triage in OpenEMR",
    domain: "healthcare",
    category: null,
    state: "in_review",
    version: "0.9.2",
    updatedAt: new Date(Date.now() - 26 * 3600_000).toISOString(),
    criteriaCount: 11,
    lastScore: 0.82,
    provenance: "contributed",
  },
  {
    id: "tsk_pipeline_migration",
    org: "data",
    name: "pipeline-migration",
    title: "Migrate a nightly ETL job to the new warehouse schema",
    domain: "data-engineering",
    category: null,
    state: "accepted",
    version: "2.0.0",
    updatedAt: new Date(Date.now() - 3 * 86400_000).toISOString(),
    criteriaCount: 14,
    lastScore: 0.93,
    provenance: "contributed",
  },
  {
    id: "tsk_crm_dedupe",
    org: "sales-ops",
    name: "crm-dedupe",
    title: "Deduplicate 400 CRM contacts without losing activity history",
    domain: "operations",
    category: null,
    state: "changes_requested",
    version: "0.4.1",
    updatedAt: new Date(Date.now() - 8 * 3600_000).toISOString(),
    criteriaCount: 6,
    lastScore: 0.41,
    provenance: "contributed",
  },
];
