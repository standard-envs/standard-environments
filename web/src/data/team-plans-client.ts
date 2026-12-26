import { BENCHMARK_PAGE_SIZES } from "@/components/page-size-select";
import type { CredentialProvider, RunTargetSelection } from "@/contracts";
import { API_BASE_URL } from "@/lib/api-base";
import { detailMessage } from "./request-detail";

export type SeatPick = RunTargetSelection | { credentialId: string };
export type Choices = { seats?: Record<string, SeatPick> };
export type Seat = {
  name: string;
  role: string | null;
  start: string | null;
  cli: string;
  /** The harness this CLI and model mean, if any; a page newer than its API gets neither this nor the next. */
  harnesses?: readonly string[];
  own_command?: boolean;
  model_in_command: boolean;
  reasoning_in_command: boolean;
  model: string | null;
  reasoning: string | null;
};
type Rate = { name: string; model: string | null; input_usd_per_million: string | null; output_usd_per_million: string | null; observed_at: string | null };
type Compute = { machine_type: string; vcpus: number; memory_mib: number; peak_vms: number; peak_vcpus: number; peak_memory_mib: number };
type Pricing = { seats: Rate[]; priced_seats: number; unpriced_seats: number; judge: Rate | null };
/** The saved key a launch gives a seat and what the task's own command runs at on it, or why it refuses the seat. */
export type SeatKey =
  | { id: string; label: string; provider: CredentialProvider; effort: string | null; refusal: null }
  | { id: null; label: null; provider: null; effort: null; refusal: string };
type Plan = { members: Seat[]; trials: string; lineups: string; experiment: string; compute: Compute | null; pricing: Pricing | null; seat_keys?: Record<string, SeatKey> };
type Preview = { tasks: Record<string, Plan | null>; trials: string };
export type TeamRequest = {
  tasks: Record<string, Choices>;
  rounds: number;
  concurrency: number;
  judge?: { env: Record<string, string>; credential_id?: string };
};

/** Keep the credential reference and the chosen launch values, never a catalog snapshot. */
function wirePick(pick: SeatPick) {
  if (!("harness" in pick)) return { credential_id: pick.credentialId };
  return {
    harness: pick.harness, provider_model_id: pick.providerModelId, credential_id: pick.credentialId,
    gateway: pick.gateway, options: pick.options, compaction: pick.compaction,
  };
}

/** A lineup's seats as every launch and preview sends them. */
export function wireLineup(seats: NonNullable<Choices["seats"]>) {
  return { seats: Object.fromEntries(Object.entries(seats).map(([name, pick]) => [name, wirePick(pick)])) };
}

/** The server owns authorization, runtime equivalence and the CLI export. */
async function previewPage(body: TeamRequest, signal: AbortSignal): Promise<(Preview & { next_offset?: number | null }) | null> {
  const tasks = Object.fromEntries(Object.entries(body.tasks).map(([id, { seats }]) => [
    id, seats ? wireLineup(seats) : {},
  ]));
  const response = await fetch(`${API_BASE_URL}/tasks/team-plans`, {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ ...body, tasks }), signal,
  });
  if (response.status === 413) return null;
  if (!response.ok) {
    // A 409 gives its reason; for a refused team that is the launch's message. Review finding
    // shown invalid (hide the other 409s): the task file routes answer with those texts too.
    const why = response.status === 409 ? detailMessage(await response.json().catch(() => null)) : undefined;
    throw new Error(why ?? (response.status === 422 ? "Check the selected seats and judge." : "Could not read the selected task versions."));
  }
  return response.json();
}

/** Preview full benchmarks in disjoint member pages with one exact trial total. */
export async function preview(body: TeamRequest, signal: AbortSignal): Promise<Preview> {
  let size = Math.max(...BENCHMARK_PAGE_SIZES);
  const entries = Object.entries(body.tasks);
  const tasks: Preview["tasks"] = {};
  let trials = BigInt(0);
  for (let start = 0; start < entries.length;) {
    const page = entries.slice(start, start + size);
    const result = await previewPage({ ...body, tasks: Object.fromEntries(page) }, signal);
    if (!result) {
      if (page.length === 1) throw new Error("The seat choices for this task are too large to preview.");
      size = Math.floor(page.length / 2);
      continue;
    }
    const consumed = result.next_offset ?? page.length;
    if (!Number.isInteger(consumed) || consumed < 1 || consumed > page.length) {
      throw new Error("Invalid team preview page.");
    }
    start += consumed;
    size = Math.min(size, consumed);
    Object.assign(tasks, result.tasks);
    trials += BigInt(result.trials);
  }
  return { tasks, trials: String(trials) };
}
