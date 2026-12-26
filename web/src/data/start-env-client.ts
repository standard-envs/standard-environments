import { API_BASE_URL } from "@/lib/api-base";

type LoginPart = "key" | "address";
/** One name of a run's `.env`: a saved login the worker resolves, or text stored with the run. */
type StartEnvEntry = { credential: string; part: LoginPart } | { value: string };
export type StartEnv = Record<string, StartEnvEntry>;
/** What the version's own `start.sh` reads, and what each of the caller's saved logins can fill. */
export type StartEnvOptions = {
  names: { name: string; optional: boolean }[];
  logins: { credential_id: string; label: string; part: LoginPart }[];
  /** The harnesses and programs whose agent each login can go to, and the models one of them takes no level for. */
  agent_logins: { credential_id: string; clis: string[]; no_effort?: Record<string, string[]> }[];
  /** The names that give the package's judge each login its grader can reach. */
  judge_logins: { credential_id: string; env: StartEnv }[];
};

/** Null when the API would refuse this person's start.sh run: no launcher, or not theirs. */
export async function fetchStartEnv(taskId: string, signal: AbortSignal): Promise<StartEnvOptions | null> {
  const response = await fetch(`${API_BASE_URL}/tasks/${encodeURIComponent(taskId)}/start-env`, { signal });
  if (response.status === 404) return null;
  if (!response.ok) throw new Error("Could not read this version's start.sh setup.");
  return response.json();
}
