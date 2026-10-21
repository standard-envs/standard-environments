import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render } from "@testing-library/react";
import { useRef, useState } from "react";
import { type QaSession } from "@/data/task-qa-client";
import { Refinement, type RefinementHandle } from "./refinement";

export const row: QaSession = { session_id: "session", context_revision: 4,
  context: { task_ids: [], group_ids: [], job_ids: [], analysis_ids: [], editable_paths: [] },
  title: "Refine skills", status: "idle", model: "codex", error: null, cursor: 0,
  turns: [], proposals: [], artifacts: [] };

/** Match the preparation wire response before history adds evaluation details. */
export function preparedRevision(body: unknown) {
  const request = body as { objective: string; prompt_workspace: boolean; plugin: string | null; overlay_id: string | null; editable_paths: string[] };
  return { refinement_id: "revision", objective: request.objective, status: "prepared",
    target: { key: "target", benchmark_id: "benchmark", request, paths: request.editable_paths },
    candidate: {}, analysis_id: null, execution_status: null, error: null,
    proposal_id: null, base_overlay_id: "00000000-0000-4000-8000-000000000001",
    candidate_overlay_id: null, feedback: [],
    discussion: { turn_ids: [], omitted_turns: 0, omitted_bytes: 0 } };
}

/** Supply the shared composer contract without the conversation runtime. */
export function RefinementComposer({ session = row }: { session?: QaSession }) {
  const ref = useRef<RefinementHandle>(null);
  const [objective, setObjective] = useState("");
  const [available, setAvailable] = useState(false);
  return <>
    <Refinement ref={ref} row={session} benchmarkId="benchmark" onObjectiveChange={setObjective} onAvailabilityChange={setAvailable} />
    <label>What should improve?<textarea value={objective} onChange={(event) => setObjective(event.target.value)} /></label>
    <button disabled={!available || !objective.trim()} onClick={() => void ref.current?.prepare(objective)}>Prepare refinement</button>
  </>;
}

/** Keep query ownership scoped to one rendered conversation. */
export function mount(queryDefaults: { staleTime?: number; refetchOnWindowFocus?: boolean } = {}) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, ...queryDefaults } } });
  const view = render(
    <QueryClientProvider client={client}>
      <RefinementComposer />
    </QueryClientProvider>,
  );
  return { client, ...view };
}
