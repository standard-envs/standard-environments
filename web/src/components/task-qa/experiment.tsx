"use client";

import { useQuery } from "@tanstack/react-query";
import { useState } from "react";
import {
  BenchmarkRunLauncher,
  type PromptArms,
} from "@/app/(app)/runs/benchmark-run-launcher";
import { SelectionRun } from "@/app/(app)/tasks/selection-run";
import { fetchCorpusTask } from "@/data/dataset-client";
import { customBenchmarkSource } from "@/data/run-groups-client";
import type { QaExperiment } from "@/data/task-qa-client";
import { useIdentity } from "@/lib/identity";

/** The established launcher displays spend, lane, models and judge before submission. */
export function Experiment({
  benchmarkId,
  experiment,
  onLaunched,
}: {
  benchmarkId?: string;
  experiment: { proposalId: string; spec: QaExperiment };
  onLaunched: () => void;
}) {
  const { identity } = useIdentity();
  const [selected, setSelected] = useState<string[]>(
    experiment.spec.affected_task_ids.slice(0, 1),
  );
  const spec = experiment.spec;
  const tasks = useQuery({
    queryKey: ["task-qa-experiment-tasks", identity.userId, selected],
    enabled: !benchmarkId,
    queryFn: ({ signal }) =>
      Promise.all(selected.map((id) => fetchCorpusTask(id, signal))),
  });
  const arms: PromptArms = {
    qaProposalId: experiment.proposalId,
    committedOverlayId: spec.committed_overlay_id,
    editedOverlayId: spec.edited_overlay_id,
    taskDrafts: Object.fromEntries(
      Object.entries(spec.task_drafts)
        .filter(([id]) => selected.includes(id))
        .map(([id, value]) => [
          id,
          {
            draftId: value.draft_id,
            expectedRevisionId: value.expected_revision_id,
          },
        ]),
    ),
  };
  return (
    <section className="space-y-3 rounded border border-border-soft p-3 text-sm">
      <h3 className="font-semibold">
        {spec.kind === "skill_refinement"
          ? "Review skill comparison"
          : "Review prompt comparison"}
      </h3>
      <p>
        {spec.kind === "skill_refinement"
          ? "Baseline versus candidate skill"
          : "Committed versus edited prompts"}{" "}
        · fixed judge · exact revisions from{" "}
        {/^[0-9a-f]{7,40}$/.test(spec.commit)
          ? spec.commit.slice(0, 8)
          : spec.commit}
        . Start with one task per arm.
      </p>
      <details>
        <summary className="cursor-pointer">
          Review all prompt changes in these arms
        </summary>
        <p className="text-xs text-fg-muted">
          {spec.kind === "skill_refinement"
            ? "Both arms use the frozen complete skill bundles."
            : "Includes existing workspace edits as well as this proposal."}
        </p>
        {spec.prompt_diffs?.map((file) => (
          <div key={file.path} className="my-2">
            <p className="font-mono text-xs">{file.path}</p>
            <pre className="max-h-64 overflow-auto whitespace-pre-wrap text-xs">
              {file.diff}
            </pre>
          </div>
        ))}
      </details>
      {spec.task_ids.map((id) => (
        <label className="flex gap-2" key={id}>
          <input
            type="checkbox"
            checked={selected.includes(id)}
            onChange={() =>
              setSelected((current) =>
                current.includes(id)
                  ? current.filter((value) => value !== id)
                  : [...current, id],
              )
            }
          />
          {id}
        </label>
      ))}
      {!benchmarkId && tasks.data?.length ? (
        <SelectionRun
          devUserId={identity.userId}
          tasks={tasks.data}
          onClear={() => setSelected([])}
          canCreate
          locked={false}
          promptArms={arms}
          onLaunched={onLaunched}
        />
      ) : selected.length && benchmarkId ? (
        <BenchmarkRunLauncher
          source={customBenchmarkSource(benchmarkId)}
          devUserId={identity.userId}
          taskSelection={{ mode: "subset", taskIds: selected }}
          selectedTaskCount={selected.length}
          totalTaskCount={spec.task_ids.length}
          promptArms={arms}
          onLaunched={onLaunched}
        />
      ) : null}
    </section>
  );
}
