import { z } from "zod";

import {
  ComparisonGateRunError,
  type ComparisonGateRunErrorCode,
  type ComparisonMeasurement,
  type CriteriaSet,
  type Criterion,
  type CriterionDiff,
  type CriterionFieldDiff,
  type ForkBundleDiff,
  type ForkComparison,
  type ForkComparisonSide,
  type JsonValue,
  type JudgeRubric,
  type TextDiffLine,
  type TextFieldDiff,
} from "@/contracts";
import { criterionRowKey } from "@/lib/criterion-key";
import { isCreditRefusal } from "@/lib/credit-refusal";

import {
  assertDraftWorkspaceCoherence,
  AuthoringRequestError,
  authoringJson,
  criteriaWireSchema,
  draftWorkspaceWireSchema,
  gateWireSchema,
  mapCriteria,
} from "./authoring-client";

const uuid = z.string().uuid();
const digest = z.string().regex(/^sha256:[0-9a-f]{64}$/);
const taskWorkspaceSchema = z.object({
  task: z.object({
    task_id: uuid,
    org: z.string().min(1),
    name: z.string().min(1),
    digest,
    app_slugs: z.array(z.string().min(1)),
  }),
  validity_gate: gateWireSchema.nullable(),
  instruction: z.string(),
  task_toml: z.string(),
  criteria: criteriaWireSchema.omit({ revision_id: true }),
});

const diagnosticMemberSchema = z.object({
  member_id: uuid,
  provider: z.string().min(1),
  model: z.string().min(1),
});
const diagnosticModelSetSchema = z.object({
  members: z.array(diagnosticMemberSchema),
});
const notMeasuredSchema = z.object({ status: z.literal("not_measured") });
const diagnosticsSchema = z.object({
  schema_version: z.literal("diagnostics/v1"),
  task_id: uuid,
  digest,
  hint_curve: z.union([
    notMeasuredSchema,
    z.object({
      status: z.literal("measured"),
      runs: z.array(
        z.object({
          model_set: diagnosticModelSetSchema,
          points: z.array(
            z.object({
              member_id: uuid,
              evidence: z.array(z.object({ trial_id: uuid })),
            }),
          ),
          summaries: z.array(
            z.object({
              member_id: uuid,
              curve_shape: z.string().min(1),
              rung_at_first_pass: z.string().nullable(),
            }),
          ),
        }),
      ),
    }),
  ]),
  failure_attribution: z.union([
    notMeasuredSchema,
    z.object({
      status: z.literal("measured"),
      runs: z.array(
        z.object({
          model_set: diagnosticModelSetSchema,
          attributions: z.array(
            z.object({
              trial_id: uuid,
              bucket: z.enum(["task", "agent", "harness", "undetermined"]),
              mode: z.string().min(1),
            }),
          ),
        }),
      ),
    }),
  ]),
  gate_history: z.union([
    notMeasuredSchema,
    z.object({
      status: z.literal("measured"),
      entries: z.array(
        z.object({
          checked_at: z.string().datetime({ offset: true }),
          outcome: z.string().min(1),
          rungs: z.array(
            z.object({
              rung: z.enum(["nop", "oracle"]),
              reward: z.number().nullable(),
            }),
          ),
        }),
      ),
    }),
  ]),
});

type Diagnostics = z.infer<typeof diagnosticsSchema>;
type GateWire = z.infer<typeof gateWireSchema>;

export interface ForkDraftComparisonSnapshot {
  readonly draftId: string;
  readonly parentTaskId: string;
  readonly parentDigest: string;
  readonly fork: ForkComparisonSide;
  readonly gateRun: ForkComparison["gateRun"];
}

export interface ForkParentComparisonSnapshot {
  readonly taskId: string;
  readonly digest: string;
  readonly parent: ForkComparisonSide;
}

const notMeasured = (): ComparisonMeasurement => ({ status: "not_measured" });

function formatGate(
  outcome: string,
  nopReward: number | null | undefined,
  oracleReward: number | null | undefined,
): ComparisonMeasurement {
  const reward = (value: number | null | undefined) =>
    value == null ? "—" : value.toFixed(2);
  return {
    status: "measured",
    summary: `${outcome.replaceAll("_", " ")} · nop ${reward(nopReward)} · oracle ${reward(oracleReward)}`,
  };
}

function gateMeasurement(gate: GateWire | null): ComparisonMeasurement {
  return gate?.checked_at
    ? formatGate(gate.outcome, gate.nop_reward, gate.oracle_reward)
    : notMeasured();
}

function gateHistoryMeasurement(diagnostics: Diagnostics): ComparisonMeasurement {
  if (diagnostics.gate_history.status === "not_measured") return notMeasured();
  const latest = [...diagnostics.gate_history.entries].sort(
    (left, right) => Date.parse(left.checked_at) - Date.parse(right.checked_at),
  ).at(-1);
  if (!latest) return notMeasured();
  const reward = (rung: "nop" | "oracle") =>
    latest.rungs.find((item) => item.rung === rung)?.reward;
  return formatGate(latest.outcome, reward("nop"), reward("oracle"));
}

function plural(count: number, word: string): string {
  return `${count} ${word}${count === 1 ? "" : "s"}`;
}

function distribution(values: readonly string[]): string {
  const counts = new Map<string, number>();
  for (const value of values) counts.set(value, (counts.get(value) ?? 0) + 1);
  return [...counts]
    .sort(([left], [right]) => left.localeCompare(right))
    .map(([value, count]) => `${value} ×${count}`)
    .join(", ");
}

function evidenceCounts(
  runs: readonly {
    readonly model_set: {
      readonly members: readonly {
        readonly member_id: string;
        readonly provider: string;
        readonly model: string;
      }[];
    };
  }[],
  trialIds: readonly string[],
) {
  const models = new Set<string>();
  const members = new Set<string>();
  for (const run of runs) {
    for (const member of run.model_set.members) {
      models.add(`${member.provider}/${member.model}`);
      members.add(member.member_id);
    }
  }
  return `${plural(runs.length, "run")} · ${plural(models.size, "model")} · ${plural(members.size, "member")} · ${plural(new Set(trialIds).size, "trial")}`;
}

function hintMeasurement(diagnostics: Diagnostics): ComparisonMeasurement {
  if (diagnostics.hint_curve.status === "not_measured") return notMeasured();
  const runs = diagnostics.hint_curve.runs;
  const summaries = runs.flatMap((run) => run.summaries);
  if (summaries.length === 0) return notMeasured();
  const trialIds = runs.flatMap((run) =>
    run.points.flatMap((point) => point.evidence.map((item) => item.trial_id)),
  );
  const firstPass = summaries.map((summary) => summary.rung_at_first_pass ?? "none");
  const shapes = summaries.map((summary) => summary.curve_shape);
  return {
    status: "measured",
    summary: `${evidenceCounts(runs, trialIds)} · first pass ${distribution(firstPass)} · shapes ${distribution(shapes)}`,
  };
}

function failureMeasurement(diagnostics: Diagnostics): ComparisonMeasurement {
  if (diagnostics.failure_attribution.status === "not_measured") {
    return notMeasured();
  }
  const runs = diagnostics.failure_attribution.runs;
  const attributions = runs.flatMap((run) => run.attributions);
  if (attributions.length === 0) return notMeasured();
  const trialIds = attributions.map((item) => item.trial_id);
  const modes = attributions.map((item) => `${item.bucket}: ${item.mode}`);
  return {
    status: "measured",
    summary: `${evidenceCounts(runs, trialIds)} · ${distribution(modes)}`,
  };
}

/** Compare document lines, treating an absent document as zero lines. */
function lineDiff(parent: string | undefined, fork: string | undefined): TextFieldDiff {
  if (parent === fork) return { status: "unchanged", lines: [] };
  const parentLines = parent ? parent.split("\n") : [];
  const forkLines = fork ? fork.split("\n") : [];
  if (parentLines.length > 2_000 || forkLines.length > 2_000) {
    return {
      status: "changed",
      lines: [
        {
          kind: "removed",
          value: `[parent field replaced: ${parentLines.length} lines omitted]`,
        },
        {
          kind: "added",
          value: `[fork field replacement: ${forkLines.length} lines omitted]`,
        },
      ],
    };
  }
  const lengths = Array.from({ length: parentLines.length + 1 }, () =>
    Array<number>(forkLines.length + 1).fill(0),
  );
  for (let parentIndex = parentLines.length - 1; parentIndex >= 0; parentIndex -= 1) {
    for (let forkIndex = forkLines.length - 1; forkIndex >= 0; forkIndex -= 1) {
      lengths[parentIndex][forkIndex] =
        parentLines[parentIndex] === forkLines[forkIndex]
          ? lengths[parentIndex + 1][forkIndex + 1] + 1
          : Math.max(
              lengths[parentIndex + 1][forkIndex],
              lengths[parentIndex][forkIndex + 1],
            );
    }
  }

  const lines: TextDiffLine[] = [];
  let parentIndex = 0;
  let forkIndex = 0;
  while (parentIndex < parentLines.length && forkIndex < forkLines.length) {
    if (parentLines[parentIndex] === forkLines[forkIndex]) {
      lines.push({ kind: "unchanged", value: parentLines[parentIndex] });
      parentIndex += 1;
      forkIndex += 1;
    } else if (
      lengths[parentIndex + 1][forkIndex] >= lengths[parentIndex][forkIndex + 1]
    ) {
      lines.push({ kind: "removed", value: parentLines[parentIndex] });
      parentIndex += 1;
    } else {
      lines.push({ kind: "added", value: forkLines[forkIndex] });
      forkIndex += 1;
    }
  }
  while (parentIndex < parentLines.length) {
    lines.push({ kind: "removed", value: parentLines[parentIndex] });
    parentIndex += 1;
  }
  while (forkIndex < forkLines.length) {
    lines.push({ kind: "added", value: forkLines[forkIndex] });
    forkIndex += 1;
  }
  return { status: "changed", lines };
}

function stableJson(value: JsonValue | JudgeRubric | undefined): string {
  if (value === undefined) return "null";
  if (value === null || typeof value !== "object") return JSON.stringify(value);
  if (Array.isArray(value)) {
    return `[${value.map((item) => stableJson(item)).join(",")}]`;
  }
  const object = value as Readonly<Record<string, JsonValue | undefined>>;
  return `{${Object.keys(object)
    .filter((key) => object[key] !== undefined)
    .sort()
    .map((key) => `${JSON.stringify(key)}:${stableJson(object[key])}`)
    .join(",")}}`;
}

const criterionFieldRenderers = {
  statement: (criterion: Criterion) => criterion.statement,
  kind: (criterion: Criterion) => criterion.kind,
  weight: (criterion: Criterion) => String(criterion.weight),
  path: (criterion: Criterion) => criterion.path,
  dimension: (criterion: Criterion) => criterion.dimension,
  fn: (criterion: Criterion) => criterion.fn,
  config: (criterion: Criterion) => stableJson(criterion.config),
  rubric: (criterion: Criterion) => stableJson(criterion.rubric),
  editable: (criterion: Criterion) => String(criterion.editable ?? true),
  shared: (criterion: Criterion) => stableJson(criterion.shared),
} satisfies Record<
  CriterionFieldDiff["field"],
  (criterion: Criterion) => string
>;

function criteriaDiff(
  parent: CriteriaSet,
  fork: CriteriaSet,
): ForkBundleDiff["criteria"] {
  const rowKey = criterionRowKey(parent.criteria, fork.criteria);
  const parentById = new Map(parent.criteria.map((criterion) => [rowKey(criterion), criterion]));
  const forkById = new Map(fork.criteria.map((criterion) => [rowKey(criterion), criterion]));
  const ids = [...new Set([...parentById.keys(), ...forkById.keys()])].sort();
  const changes: CriterionDiff[] = [];
  for (const id of ids) {
    const parentCriterion = parentById.get(id);
    const forkCriterion = forkById.get(id);
    if (!parentCriterion) {
      changes.push({ id, status: "added", fields: [] });
      continue;
    }
    if (!forkCriterion) {
      changes.push({ id, status: "removed", fields: [] });
      continue;
    }
    const fields: CriterionDiff["fields"][number][] = [];
    for (const field of Object.keys(
      criterionFieldRenderers,
    ) as CriterionFieldDiff["field"][]) {
      const render = criterionFieldRenderers[field];
      const parentValue = render(parentCriterion);
      const forkValue = render(forkCriterion);
      if (parentValue !== forkValue) {
        fields.push({ field, parent: parentValue, fork: forkValue });
      }
    }
    if (fields.length > 0) changes.push({ id, status: "changed", fields });
  }
  const parentDocuments = new Map((parent.rubricDocuments ?? []).map((document) => [document.path, document.content]));
  const forkDocuments = new Map((fork.rubricDocuments ?? []).map((document) => [document.path, document.content]));
  const documents = [...new Set([...parentDocuments.keys(), ...forkDocuments.keys()])]
    .sort()
    .filter((path) => parentDocuments.get(path) !== forkDocuments.get(path))
    .map((path) => ({
      path,
      status: !parentDocuments.has(path) ? "added" as const : !forkDocuments.has(path) ? "removed" as const : "changed" as const,
      diff: lineDiff(parentDocuments.get(path), forkDocuments.get(path)),
    }));
  return {
    status: changes.length > 0 || documents.length > 0 ? "changed" : "unchanged",
    changes,
    ...(documents.length > 0 ? { documents } : {}),
  };
}

function normalizeTaskIdentity(taskToml: string): string {
  const sectionPattern = /^\s*\[\[?([^\]]+)\]\]?\s*(?:#.*)?$/;
  const namePattern = /^(\s*name\s*=\s*)(["']).*?\2(\s*(?:#.*)?)$/;
  let section: string | undefined;
  let replaced = false;
  return taskToml
    .split("\n")
    .map((line) => {
      const header = sectionPattern.exec(line);
      if (header) {
        section = header[1].trim();
        return line;
      }
      if (section !== "task" || replaced) return line;
      const name = namePattern.exec(line);
      if (!name) return line;
      replaced = true;
      return `${name[1]}${name[2]}<task-identity>${name[2]}${name[3]}`;
    })
    .join("\n");
}

function bundleDiff(
  parent: ForkComparisonSide,
  fork: ForkComparisonSide,
): ForkBundleDiff {
  const parentApps = new Set(parent.bundle.apps);
  const forkApps = new Set(fork.bundle.apps);
  const added = [...forkApps].filter((app) => !parentApps.has(app)).sort();
  const removed = [...parentApps].filter((app) => !forkApps.has(app)).sort();
  const taskToml = lineDiff(
    normalizeTaskIdentity(parent.bundle.taskToml),
    normalizeTaskIdentity(fork.bundle.taskToml),
  );
  return {
    instruction: lineDiff(parent.bundle.instruction, fork.bundle.instruction),
    criteria: criteriaDiff(parent.bundle.criteria, fork.bundle.criteria),
    taskToml: {
      ...taskToml,
      ...(parent.label !== fork.label
        ? { identityChange: { parent: parent.label, fork: fork.label } }
        : {}),
    },
    apps: {
      status: added.length > 0 || removed.length > 0 ? "changed" : "unchanged",
      added,
      removed,
    },
  };
}

export async function loadForkDraftSnapshot(
  draftId: string,
  signal?: AbortSignal,
): Promise<ForkDraftComparisonSnapshot> {
  const fork = draftWorkspaceWireSchema.parse(
    await authoringJson(`/drafts/${draftId}/workspace`, { signal }),
  );
  assertDraftWorkspaceCoherence(fork, draftId);
  if (!fork.parent_task_id || !fork.forked_from_digest) {
    throw new Error("This draft is not a fork with a visible parent.");
  }
  return {
    draftId,
    parentTaskId: fork.parent_task_id,
    parentDigest: fork.forked_from_digest,
    fork: {
      label: `${fork.draft.org}/${fork.draft.name}`,
      digest: fork.harbor_digest,
      bundle: {
        instruction: fork.instruction,
        criteria: mapCriteria(fork.criteria),
        taskToml: fork.task_toml,
        apps: fork.app_slugs,
      },
      instruments: {
        gate: gateMeasurement(fork.validity_gate),
        criterionResults: notMeasured(),
        hintCurve: notMeasured(),
        failureAttribution: notMeasured(),
      },
    },
    gateRun: {
      revisionId: fork.revision_id,
      estimatedUsd: fork.estimated_usd,
      active: fork.active_job_id !== null,
    },
  };
}

export async function loadForkParentSnapshot(
  parentTaskId: string,
  parentDigest: string,
  signal?: AbortSignal,
): Promise<ForkParentComparisonSnapshot> {
  const [parentPayload, diagnosticsPayload] = await Promise.all([
    authoringJson(`/tasks/${parentTaskId}/workspace`, { signal }),
    authoringJson(`/tasks/${parentTaskId}/diagnostics`, { signal }),
  ]);
  const parent = taskWorkspaceSchema.parse(parentPayload);
  const diagnostics = diagnosticsSchema.parse(diagnosticsPayload);
  if (parent.task.task_id !== parentTaskId || parent.task.digest !== parentDigest) {
    throw new Error("Fork lineage changed while the comparison was loading.");
  }
  if (
    diagnostics.task_id !== parent.task.task_id ||
    diagnostics.digest !== parent.task.digest
  ) {
    throw new Error("Parent diagnostics changed while the comparison was loading.");
  }
  const authoritativeGate = gateMeasurement(parent.validity_gate);
  return {
    taskId: parent.task.task_id,
    digest: parent.task.digest,
    parent: {
      label: `${parent.task.org}/${parent.task.name}`,
      digest: parent.task.digest,
      bundle: {
        instruction: parent.instruction,
        criteria: mapCriteria(parent.criteria),
        taskToml: parent.task_toml,
        apps: parent.task.app_slugs,
      },
      instruments: {
        gate:
          authoritativeGate.status === "measured"
            ? authoritativeGate
            : gateHistoryMeasurement(diagnostics),
        criterionResults: notMeasured(),
        hintCurve: hintMeasurement(diagnostics),
        failureAttribution: failureMeasurement(diagnostics),
      },
    },
  };
}

export function combineForkComparison(
  draft: ForkDraftComparisonSnapshot,
  parent: ForkParentComparisonSnapshot,
): ForkComparison {
  if (
    draft.parentTaskId !== parent.taskId ||
    draft.parentDigest !== parent.digest ||
    draft.parentDigest !== parent.parent.digest
  ) {
    throw new Error("Fork lineage changed while the comparison was loading.");
  }
  return {
    draftId: draft.draftId,
    parent: parent.parent,
    fork: draft.fork,
    diff: bundleDiff(parent.parent, draft.fork),
    gateRun: draft.gateRun,
  };
}

export async function loadForkComparison(
  draftId: string,
): Promise<ForkComparison> {
  const draft = await loadForkDraftSnapshot(draftId);
  const parent = await loadForkParentSnapshot(
    draft.parentTaskId,
    draft.parentDigest,
  );
  return combineForkComparison(draft, parent);
}

const remedies: Readonly<Record<ComparisonGateRunErrorCode, string>> = {
  spend_refused: "Use your own provider credential, or a smaller run under your spend ceiling, then retry.",
  credential_conflict: "Review saved credentials in Settings, then retry.",
  gate_run_refused: "Reload the comparison for the current revision and estimate.",
  owner_keys_revalidation_unavailable:
    "Revalidation on the owner's keys is unavailable. Retry when the provider is configured.",
  lane_refused: "This deployment cannot run gates. Run it where a Docker worker serves them.",
  stale_revision:
    "Reloaded the comparison to the current draft revision. Retry the gate.",
  unknown: "Retry the gate. If it is refused again, reload the comparison.",
};

function gateErrorCode(error: AuthoringRequestError): ComparisonGateRunErrorCode {
  if (error.status === 409 && error.currentRevisionId) return "stale_revision";
  if (
    error.code === "spend_refused" ||
    error.code === "credential_conflict" ||
    error.code === "gate_run_refused" ||
    error.code === "lane_refused"
  ) {
    return error.code;
  }
  // The API still sends the old `platform_revalidation_unavailable`, so read it and
  // the new code as the same refusal.
  if (
    error.code === "owner_keys_revalidation_unavailable" ||
    error.code === "platform_revalidation_unavailable"
  ) {
    return "owner_keys_revalidation_unavailable";
  }
  if (error.status === 402) return "spend_refused";
  return "unknown";
}

export async function runForkGate(
  draftId: string,
  revisionId: string,
  maxEstimatedUsd: number,
): Promise<void> {
  try {
    await authoringJson(`/drafts/${draftId}/gate`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({
        expected_revision_id: revisionId,
        max_estimated_usd: maxEstimatedUsd,
      }),
    });
  } catch (cause) {
    if (!(cause instanceof AuthoringRequestError)) throw cause;
    const code = gateErrorCode(cause);
    const remedy = code === "spend_refused" && isCreditRefusal(cause.message) ? "" : remedies[code];
    throw new ComparisonGateRunError(cause.message, code, remedy);
  }
}
