import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import * as groupsApi from "@/data/run-groups-client";
import { installFakeEventSource, liveWrapper } from "@/lib/live-events.test-support";

import { BenchmarkTeamSetup } from "./benchmark-team-setup";

const TASK = "138920ac-ccea-4887-b7f7-d8e53cd0d2f3";
const OFFER = { names: [], logins: [], agent_logins: [], judge_logins: [] };

beforeEach(() => {
  installFakeEventSource();
  vi.stubGlobal("fetch", vi.fn(async () => Response.json(OFFER)));
});
afterEach(() => { cleanup(); vi.unstubAllGlobals(); vi.restoreAllMocks(); });

/** A benchmark selection of one task the viewer added, tagged *tags*. */
function show(tags: string[]) {
  render(<BenchmarkTeamSetup devUserId="me" source={{ kind: "custom", id: "b" } as never}
    tasks={[{ id: TASK, title: "Solo", version: 1, tags, contributorId: "me" }]}>
    <p>Ordinary launcher</p>
  </BenchmarkTeamSetup>, { wrapper: liveWrapper().Wrapper });
}

it("runs a package with no team by its own start.sh, as its task page does", async () => {
  show(["start-sh"]);
  expect(await screen.findByRole("button", { name: "▸ Run start.sh" })).toBeVisible();
  expect(screen.queryByText("Ordinary launcher")).toBeNull();
});

it("reads no setup for an ordinary task", () => {
  show(["python"]);
  expect(screen.getByText("Ordinary launcher")).toBeVisible();
  expect(fetch).not.toHaveBeenCalled();
});

it("holds the selection until every package launched from it has its answer", async () => {
  const settle: (() => void)[] = [];
  vi.spyOn(groupsApi, "submitRunGroup").mockImplementation(() =>
    new Promise((resolve) => { settle.push(() => resolve({ groupId: `g${settle.length}` } as never)); }));
  const launching = vi.fn();
  render(<BenchmarkTeamSetup devUserId="me" source={{ kind: "custom", id: "b" } as never} onLaunchingChange={launching}
    tasks={["a", "b"].map((id) => ({ id, title: id, version: 1, tags: ["start-sh"], contributorId: "me" }))}>
    {null}
  </BenchmarkTeamSetup>, { wrapper: liveWrapper().Wrapper });
  await waitFor(() => expect(screen.getAllByRole("button", { name: "▸ Run start.sh" })).toHaveLength(2));
  for (const run of screen.getAllByRole("button", { name: "▸ Run start.sh" })) await userEvent.click(run);
  expect(settle).toHaveLength(2);

  await act(async () => settle[0]!());
  expect(launching).toHaveBeenLastCalledWith(true);
  await act(async () => settle[1]!());
  expect(launching).toHaveBeenLastCalledWith(false);
});
