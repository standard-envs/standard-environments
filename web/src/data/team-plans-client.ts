import type { RunTargetSelection } from "@/contracts";
import { API_BASE_URL } from "@/lib/api-base";

export type SeatPick = RunTargetSelection | { credentialId: string };
export type Choices = { seats?: Record<string, SeatPick> };
export type Seat = {
  name: string;
  role: string | null;
  start: string | null;
  cli: string;
  model_in_command: boolean;
  reasoning_in_command: boolean;
  model: string | null;
  reasoning: string | null;
};
type Plan = { members: Seat[]; trials: string; lineups: string; experiment: string };
type Preview = { tasks: Record<string, Plan | null>; trials: string };
export type TeamRequest = { tasks: Record<string, Choices>; rounds: number; concurrency: number };

/** Keep the credential reference and the chosen launch values, never a catalog snapshot. */
function wirePick(pick: SeatPick) {
  if (!("harness" in pick)) return { credential_id: pick.credentialId };
  return {
    harness: pick.harness, provider_model_id: pick.providerModelId, credential_id: pick.credentialId,
    gateway: pick.gateway, options: pick.options, compaction: pick.compaction,
  };
}

/** The server owns authorization, runtime equivalence and the CLI export. */
export async function preview(body: TeamRequest, signal: AbortSignal): Promise<Preview> {
  const tasks = Object.fromEntries(Object.entries(body.tasks).map(([id, { seats }]) => [
    id, seats ? { seats: Object.fromEntries(Object.entries(seats).map(([name, pick]) => [name, wirePick(pick)])) } : {},
  ]));
  const response = await fetch(`${API_BASE_URL}/tasks/team-plans`, {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ ...body, tasks }), signal,
  });
  if (!response.ok) {
    throw new Error(response.status === 422 ? "Check the selected seats and profiles." : "Could not read the selected task versions.");
  }
  return response.json();
}
