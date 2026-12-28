import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import type { Credential } from "@/contracts";
import * as api from "@/data/client";
import { stubAgentRoster } from "@/data/roster.test-support";
import * as runGroupsApi from "@/data/run-groups-client";
import * as skillOverlaysApi from "@/data/skill-overlays-client";
import * as startEnvApi from "@/data/start-env-client";
import * as teamPlansApi from "@/data/team-plans-client";
import { launchDraftSlot, writeLaunchDraft } from "@/lib/launch-draft";

import { model, openRouterAgent } from "@/components/agent-selector.test-support";
import type { LineupPicks, LineupTask } from "@/components/team-lineup";
import { BenchmarkRunLauncher } from "./benchmark-run-launcher";
import * as studio from "./studio-launch-verification";

const KEY = "d13b3791-bba3-4ba8-a328-ad21f0696510";
const SOURCE = runGroupsApi.customBenchmarkSource("6b1f4a2c-4a1e-4a9e-8f2b-2f0f0b6d9a11");
const seat = { name: "lead", role: null, start: null, cli: "aider", harnesses: ["aider"], own_command: true,
  model_in_command: true, reasoning_in_command: true, model: "one", reasoning: null };
/** A roll call and a sprint whose own launcher starts them, a team the site starts, and an ordinary task. */
const ROLL = { id: "roll", title: "Roll call", tags: ["team-harness"], contributorId: "me" };
const SPRINT = { id: "sprint", title: "Sprint", tags: ["team-harness"], contributorId: "me" };
const TEAM = { id: "team", title: "Plain team", tags: ["team-harness"], contributorId: "someone" };
const SOLO = { id: "solo", title: "Solo", tags: [], contributorId: "someone" };
const LANES = [
  { provider: "docker", label: "Local Docker", description: "local", acceptsDrafts: true, ready: true, reason: null, supportsTeamHarness: true },
  { provider: "gcpbatch", label: "GCP Batch", description: "batch", acceptsDrafts: true, ready: true, reason: null, supportsTeamHarness: true,
    supportsStartSh: true, takesProvisioningModel: true },
];
/** The spy each test starts with. */
const submit = () => vi.mocked(runGroupsApi.submitRunGroup);

beforeEach(() => {
  vi.spyOn(runGroupsApi, "fetchRunGroupLaneReadiness").mockResolvedValue({ lanes: LANES });
  vi.spyOn(api, "fetchJudgeCatalog").mockResolvedValue([{ id: "codex", label: "Codex", state: "live", models: [{ slug: "m", efforts: [] }],
    credentialProvider: "openrouter", credentialKinds: ["api_key"], credentialRequired: true }] as unknown as api.JudgeSourceCatalog[]);
  vi.spyOn(api, "fetchCredentials").mockResolvedValue([{ id: KEY, provider: "openrouter", kind: "api_key", label: "Key", usable: true,
    credentialSource: "byo_api_key", isDefault: true, health: "valid" } as unknown as Credential]);
  vi.spyOn(api, "fetchEndpoints").mockResolvedValue([]);
  vi.spyOn(skillOverlaysApi, "fetchSkillOverlays").mockResolvedValue([]);
  vi.spyOn(startEnvApi, "fetchStartEnv").mockResolvedValue({
    names: [{ name: "LOGGED", optional: true }], logins: [], agent_logins: [{ credential_id: KEY, clis: ["aider"] }], judge_logins: [] });
  vi.spyOn(teamPlansApi, "preview").mockImplementation(async ({ tasks }) => ({ trials: "1",
    tasks: Object.fromEntries(Object.keys(tasks).map((id) => [id, { members: [{ ...seat, model: id }], trials: "1", lineups: "1",
      experiment: "", compute: null, pricing: null }])) }));
  stubAgentRoster({ items: [openRouterAgent("aider", [model("vendor/model")], KEY)], total: 1, limit: 100, offset: 0 });
  let made = 0;
  vi.spyOn(runGroupsApi, "submitRunGroup").mockImplementation(async () => {
    made += 1;
    return { groupId: `group-${made}` } as runGroupsApi.RunGroup;
  });
});
afterEach(() => { vi.restoreAllMocks(); window.localStorage.clear(); window.sessionStorage.clear(); });

/** Open the launcher on *tasks*, with an ordinary agent already picked in this tab. */
async function open(tasks: readonly LineupTask[], more: Partial<Parameters<typeof BenchmarkRunLauncher>[0]> = {}, lineup?: LineupPicks) {
  writeLaunchDraft(launchDraftSlot("me", runGroupsApi.sourceKey(SOURCE), "tasks"), {
    targets: [{ harness: "aider", providerModelId: "vendor/model", credentialId: KEY, credentialSource: "byo_api_key" }],
    rounds: 1, maxConcurrency: null, useActiveSkill: false, skillOverlay: { overlayId: "", compare: false }, automaticRetries: null,
    runLane: null, judge: { backend: "", model: "", effort: "", credentialId: "" }, lineup,
  });
  render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
    <BenchmarkRunLauncher source={SOURCE} devUserId="me" tasks={tasks} selectedTaskCount={tasks.length} totalTaskCount={tasks.length}
      taskSelection={{ mode: "subset", taskIds: tasks.map(({ id }) => id) }} {...more} />
  </QueryClientProvider>);
  await screen.findByText("GCP Batch");
}
const button = () => screen.getByRole("button", { name: /Launch run group|Retry launch/ });
/** Press the one launch button once nothing holds it, and return the requests it made. */
async function launch(calls: number) {
  await waitFor(() => expect(button()).toBeEnabled());
  fireEvent.click(button());
  await waitFor(() => expect(submit()).toHaveBeenCalledTimes(calls));
  await waitFor(() => expect(button()).toBeEnabled());
  return submit().mock.calls.map(([input]) => input);
}

it("launches every selected team from one form and one button", async () => {
  await open([ROLL, SPRINT]);
  const lead = await screen.findByLabelText("Configure lead");
  for (const words of ["aider · roll · default effort Roll call", "aider · sprint · default effort Sprint"]) expect(lead).toHaveTextContent(words);
  expect(screen.queryByRole("combobox", { name: "Harness" })).toBeNull();
  expect(document.body).not.toHaveTextContent("start.sh");
  // Only the lane that gives a run its own machine can take a version that starts its own agents.
  expect(screen.getByRole("radio", { name: /GCP Batch/ })).toBeChecked();
  expect(screen.getByRole("radio", { name: /Local Docker/ })).toBeDisabled();

  const [first, second] = await launch(2);
  expect(first!.selection).toEqual({ mode: "subset", taskIds: ["roll"] });
  expect(second!.selection).toEqual({ mode: "subset", taskIds: ["sprint"] });
  // The page names no launcher: the API reads it from task.toml.
  for (const { run } of [first!, second!]) {
    expect(run).toEqual({ teamLineup: { seats: {} }, nAttempts: 1, automaticRetryMaxRetries: 0, sandbox: "gcpbatch" });
  }
  expect(first!.idempotencyKey).not.toBe(second!.idempotencyKey);
  expect(await screen.findByText(/Submitted 2 run groups/)).toBeVisible();
  expect(screen.getAllByRole("link", { name: /Open run group group-/ })).toHaveLength(2);
});

it("launches ordinary tasks on the agent picked and teams on their roster together", async () => {
  await open([SOLO, TEAM]);
  await screen.findByLabelText("Configure lead");
  expect(screen.getByText("1 single-agent task")).toBeVisible();
  expect(screen.getByText("1 team task")).toBeVisible();
  // A team the site starts runs on the first lane that takes teams, and may be retried like any run.
  const [ordinary, team] = await launch(2);
  expect(ordinary).toMatchObject({ selection: { taskIds: ["solo"] }, run: { sandbox: "docker", credentialId: KEY, automaticRetryMaxRetries: 1 } });
  expect(ordinary!.run).not.toHaveProperty("teamLineup");
  expect(team).toMatchObject({ selection: { taskIds: ["team"] }, run: { sandbox: "docker", teamLineup: { seats: {} } } });
  expect(team!.run).not.toHaveProperty("credentialId");
});

it("checks each run group's self-hosted models alone, as one server may load a model per group", async () => {
  const verify = vi.spyOn(studio, "verifyLaunchStudioRefreshes").mockResolvedValue(false);
  /** A seat on one of the viewer's own models. */
  const served = (providerModelId: string) => ({ harness: "aider", providerModelId, gateway: "litellm" as const });
  await open([TEAM, { ...TEAM, id: "other", title: "Other team" }], {},
    { shared: {}, own: { team: { seats: { lead: served("model-a") } }, other: { seats: { lead: served("model-b") } } } });
  await screen.findByLabelText("Configure lead");
  await waitFor(() => expect(button()).toBeEnabled());
  fireEvent.click(button());
  await waitFor(() => expect(verify).toHaveBeenCalledOnce());
  expect(verify.mock.calls[0]![0].groups).toEqual([[served("model-a")], [served("model-b")]]);
});

it("shares one concurrency cap between the run groups it makes", async () => {
  await open([ROLL, SPRINT, SOLO]);
  await screen.findByLabelText("Configure lead");
  const cap = screen.getByLabelText("Max concurrent trials");
  fireEvent.change(cap, { target: { value: "2" } });
  expect(screen.getByRole("alert")).toHaveTextContent("A cap of 2 cannot be shared across the 3 run groups; raise it.");
  fireEvent.change(cap, { target: { value: "5" } });
  expect((await launch(3)).map(({ run }) => run.maxConcurrency)).toEqual([2, 2, 1]);
});

it("retries only the teams that did not start, under the same key", async () => {
  submit().mockResolvedValueOnce({ groupId: "group-a" } as runGroupsApi.RunGroup).mockRejectedValueOnce(new Error("lane refused"));
  const onLaunched = vi.fn();
  await open([ROLL, SPRINT], { onLaunched });
  await screen.findByLabelText("Configure lead");
  await launch(2);
  expect(await screen.findByText("Sprint: lane refused")).toBeVisible();
  expect(screen.getByRole("link", { name: "Open run group" })).toHaveAttribute("href", expect.stringContaining("group=group-a"));

  const calls = await launch(3);
  expect(calls[2]).toEqual(calls[1]);
  expect(onLaunched.mock.calls.map(([groups]) => groups.length)).toEqual([1, 1]);
  expect(await screen.findByText(/Submitted 2 run groups/)).toBeVisible();
});

it("replays the part that landed when a partly failed launch is repeated after a reload", async () => {
  submit().mockResolvedValueOnce({ groupId: "group-a" } as runGroupsApi.RunGroup).mockRejectedValueOnce(new api.ApiRequestError("refused", 409));
  await open([ROLL, SPRINT]);
  await screen.findByLabelText("Configure lead");
  await launch(2);
  await screen.findByText("Sprint: refused");
  cleanup();

  await open([ROLL, SPRINT]);
  await screen.findByLabelText("Configure lead");
  const [first, refused, again, retried] = await launch(4);
  // The API answers a key it has seen with the group it made, so the roll call does not run twice.
  expect(again).toEqual(first);
  expect(retried!.idempotencyKey).not.toBe(refused!.idempotencyKey);
  await screen.findByText(/Submitted 2 run groups/);
  // Once the whole launch is in, the same setup starts new runs.
  const calls = await launch(6);
  expect(calls[4]!.idempotencyKey).not.toBe(first!.idempotencyKey);
});

it("lets a finished launch run again once a seat changes, and clears its message", async () => {
  await open([ROLL]);
  await screen.findByLabelText("Configure lead");
  await launch(1);
  expect(await screen.findByText(/Run group group-1 submitted/)).toBeVisible();
  fireEvent.click(screen.getByLabelText("Configure lead"));
  fireEvent.change(await screen.findByLabelText("aider route"), { target: { value: KEY } });
  await waitFor(() => expect(screen.queryByText(/submitted/)).toBeNull());
  const [first, second] = await launch(2);
  expect(second!.run.teamLineup?.seats?.lead).toMatchObject({ harness: "aider", credential_id: KEY });
  expect(second!.idempotencyKey).not.toBe(first!.idempotencyKey);
});

it("keeps no typed setting in the browser while a launch waits for its answer, and sends it again under one key", async () => {
  vi.mocked(startEnvApi.fetchStartEnv).mockResolvedValue({
    names: [{ name: "REGION", optional: false }], logins: [], agent_logins: [], judge_logins: [] });
  submit().mockRejectedValueOnce(new Error("The response was lost"));
  await open([ROLL]);
  fireEvent.change(await screen.findByLabelText("REGION value"), { target: { value: "typed-by-hand" } });
  await launch(1);
  expect(submit().mock.calls[0]![0].run.startSh).toEqual({ roll: { env: { REGION: { value: "typed-by-hand" } } } });
  const kept = Object.entries(window.localStorage).filter(([slot]) => slot.startsWith("ge.pending-launch:"));
  expect(kept).toHaveLength(1);
  expect(JSON.stringify([...kept, ...Object.entries(window.sessionStorage)])).not.toContain("typed-by-hand");

  const [first, again] = await launch(2);
  expect(again).toEqual(first);
});

it("offers a lane's VM type to every launch, and sends it only where the lane takes one", async () => {
  await open([TEAM]);
  await screen.findByLabelText("Configure lead");
  expect(screen.queryByRole("combobox", { name: "VM provisioning" })).toBeNull();
  fireEvent.click(screen.getByRole("radio", { name: /GCP Batch/ }));
  fireEvent.change(screen.getByRole("combobox", { name: "VM provisioning" }), { target: { value: "SPOT" } });
  expect((await launch(1))[0]!.run).toMatchObject({ sandbox: "gcpbatch", sandboxProvisioningModel: "SPOT" });
  fireEvent.click(screen.getByRole("radio", { name: /Local Docker/ }));
  expect((await launch(2))[1]!.run).not.toHaveProperty("sandboxProvisioningModel");
});

it("keeps a team task out of a prompt comparison", async () => {
  await open([TEAM, SOLO], { promptArms: { committedOverlayId: "a", editedOverlayId: "b", taskDrafts: {} } });
  expect(await screen.findByText("A prompt comparison runs one agent. Remove the 1 team task to launch.")).toBeVisible();
  expect(button()).toBeDisabled();
});

it("holds the launch while the selected teams are read", async () => {
  const read = Promise.withResolvers<Awaited<ReturnType<typeof teamPlansApi.preview>>>();
  vi.mocked(teamPlansApi.preview).mockReturnValue(read.promise);
  await open([TEAM]);
  await waitFor(() => expect(screen.getAllByText("Reading team workflows…").length).toBeGreaterThan(0));
  expect(button()).toBeDisabled();
  expect(within(screen.getByRole("group", { name: "Agent" })).queryByRole("combobox", { name: "Harness" })).toBeNull();
  read.resolve({ tasks: { team: null }, trials: "0" });
  expect(await screen.findByRole("combobox", { name: "Harness" })).toBeVisible();
});
