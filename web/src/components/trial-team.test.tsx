import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, expect, it, vi } from "vitest";

import { trialWireSchema } from "@/data/client";
import { fetchAllTrialFiles, fetchTrialFile, type TrialFile } from "@/data/trial-stream";

import { TrialTeam } from "./trial-team";

vi.mock("@/data/trial-stream", async (original) => ({
  ...await original<typeof import("@/data/trial-stream")>(),
  fetchAllTrialFiles: vi.fn(),
  fetchTrialFile: vi.fn(),
}));

const MEMBERS = trialWireSchema.shape.team_members.parse([
  { seat_name: "agent1", lifecycle_status: "timed_out" },
  { seat_name: "agent7", lifecycle_status: "errored" },
]);

/** One run-folder row as the listing serves it, under the trial's own folder. */
const file = (path: string): TrialFile => ({
  path: `trial-x/${path}`, mediaType: "application/octet-stream", sizeBytes: 210,
  modifiedAt: null, previewable: true, downloadable: true,
});

const LOGS = ["agent/agent7/antigravity-cli.err", "agent/agent7/trajectory.json", "agent/agent1/claude-code.txt"].map(file);

/** A listing the files route answered 404. */
const GONE = { files: [], truncated: false, directories: [], unavailable: true };

/** Render the team of a trial whose run folder holds *files*; the result redraws it
 *  for a viewer who may, or may no longer, read that folder. */
function renderTeam(files: readonly TrialFile[], canReadFolder = true, truncated = false, { agentPhase = true, gone = false, members = MEMBERS } = {}) {
  vi.mocked(fetchAllTrialFiles).mockResolvedValue(gone ? GONE : { files, truncated, directories: [] });
  const client = new QueryClient();
  /** The panel over one query cache, as the page draws it. */
  const team = (readable: boolean) => (
    <QueryClientProvider client={client}>
      <TrialTeam
        trialId="t1" devUserId="u1" members={members} canReadFolder={readable} phase={agentPhase ? "agent" : undefined}
        errors={readable ? { agent7: "NonZeroAgentExitCodeError" } : {}}
      />
    </QueryClientProvider>
  );
  const view = render(team(canReadFolder));
  return (readable: boolean) => view.rerender(team(readable));
}

beforeEach(() => {
  vi.clearAllMocks();
});

it("shows a failed seat's recorded error and its log files, not its transcript or another seat's", async () => {
  renderTeam(LOGS);

  const logs = await screen.findByRole("group", { name: "agent7 logs" });
  expect(within(logs).getByRole("button", { name: "antigravity-cli.err" })).toBeInTheDocument();
  expect(within(logs).queryByText("trajectory.json")).not.toBeInTheDocument();
  expect(screen.queryByText("claude-code.txt")).not.toBeInTheDocument();
  expect(screen.getByText("errored").closest("td")).toHaveTextContent("NonZeroAgentExitCodeError");
  expect(fetchAllTrialFiles).toHaveBeenCalledWith("t1", "agent");
});

it("opens a log in place", async () => {
  renderTeam(LOGS);
  vi.mocked(fetchTrialFile).mockResolvedValue({ ...LOGS[0], truncated: false, text: "error: request failed (code 403)" });

  await userEvent.click(await screen.findByRole("button", { name: "antigravity-cli.err" }));

  expect(await screen.findByText("error: request failed (code 403)")).toBeInTheDocument();
});

it("names a later step's log by its step", async () => {
  renderTeam([file("steps/second/agent/agent7/codex.txt")]);

  expect(await screen.findByRole("button", { name: "second/codex.txt" })).toBeInTheDocument();
});

it("shows no raw message list, though the run folder holds the hub's file", async () => {
  renderTeam([...LOGS, file("agent/hub/messages.json")]);

  await screen.findByRole("group", { name: "agent7 logs" });
  expect(fetchTrialFile).not.toHaveBeenCalled();
  expect(screen.queryByText(/messages\.json/)).not.toBeInTheDocument();
  expect(screen.getByRole("columnheader", { name: "Messages received" })).toBeInTheDocument();
});

it("lists no run folder for a team whose seats all ended well", () => {
  renderTeam(LOGS, true, false, { members: MEMBERS.filter((member) => member.lifecycle_status !== "errored") });

  expect(screen.getByRole("region", { name: "Team" })).toBeInTheDocument();
  expect(fetchAllTrialFiles).not.toHaveBeenCalled();
});

it("says a run folder it cannot list failed, rather than showing none", async () => {
  vi.mocked(fetchAllTrialFiles).mockRejectedValue(new Error("HTTP 503"));
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <TrialTeam trialId="t1" devUserId="u1" members={MEMBERS} canReadFolder errors={{}} />
    </QueryClientProvider>,
  );

  expect(await screen.findByRole("alert")).toHaveTextContent("Failed to read the team's files: HTTP 503");
});

it("says when the listing was cut, so a missing log is not read as none", async () => {
  renderTeam([], true, true);

  expect(await screen.findByText("Not every file in the run folder is listed.")).toBeInTheDocument();
});

it("reads no run folder for a viewer who may not", () => {
  renderTeam(LOGS, false);

  expect(screen.getByRole("region", { name: "Team" })).toBeInTheDocument();
  expect(fetchAllTrialFiles).not.toHaveBeenCalled();
});

it("drops the cached folder once the viewer may no longer read it", async () => {
  const redraw = renderTeam(LOGS, true, true);
  await screen.findByRole("group", { name: "agent7 logs" });

  redraw(false);

  expect(screen.queryByRole("group", { name: "agent7 logs" })).not.toBeInTheDocument();
  expect(screen.queryByText("Not every file in the run folder is listed.")).not.toBeInTheDocument();
});

it("says an agent phase folder missing from storage is unavailable", async () => {
  const redraw = renderTeam([], true, false, { gone: true });

  expect(await screen.findByRole("alert")).toHaveTextContent("This trial's agent phase folder is unavailable in storage.");

  redraw(false);
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
});

it("says nothing when the run folder itself answers 404, as the run folder section does", async () => {
  const redraw = renderTeam([], true, false, { agentPhase: false, gone: true });
  await act(async () => { await vi.mocked(fetchAllTrialFiles).mock.results[0]?.value; });
  redraw(true);

  expect(fetchAllTrialFiles).toHaveBeenCalledTimes(1);
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
});
