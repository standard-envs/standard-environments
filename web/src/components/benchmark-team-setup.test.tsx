import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { installFakeEventSource, liveWrapper } from "@/lib/live-events.test-support";

import { BenchmarkTeamSetup } from "./benchmark-team-setup";

const TASK = "138920ac-ccea-4887-b7f7-d8e53cd0d2f3";
const OFFER = { names: [], logins: [], agent_logins: [], judge_logins: [] };

beforeEach(() => {
  installFakeEventSource();
  vi.stubGlobal("fetch", vi.fn(async () => Response.json(OFFER)));
});
afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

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
