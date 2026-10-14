import { fetchRunGroup, fetchRunGroupLineage } from "../run-groups-client";
import { projectRunObservability } from "../run-observability";

/** Feed recorded API fixtures to the same projector as the batched snapshot. */
export async function fetchRunObservability(id: string, signal: AbortSignal) {
  const group = await fetchRunGroup(id, signal);
  const page = await fetchRunGroupLineage(id, {}, signal);
  /** Preserve HTTP failure behavior when adapting fixtures to the snapshot projector. */
  const read = async (collection: string, key: string) => {
    const response = await fetch(`/${collection}/${key}`, { signal });
    if (!response.ok) throw new Error("Unavailable record");
    return response.json();
  };
  return projectRunObservability({ groupId: id, group, rows: page.items,
    records: { job: (key) => read("jobs", key), trial: (key) => read("trials", key), task: (key) => read("tasks", key) },
  }, signal);
}
