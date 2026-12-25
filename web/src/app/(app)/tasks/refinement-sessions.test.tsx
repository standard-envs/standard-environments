import { act, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { RefinementSessions } from "@/components/refinement-sessions";
import * as runsApi from "@/data/workflow-runs-client";
import { makeRun, WORKFLOW_ID } from "@/data/workflow-runs.test-support";
import * as identityStore from "@/lib/identity-store";
import { emitChange, installFakeEventSource, liveWrapper, markReady, streamSubjects } from "@/lib/live-events.test-support";

import { mockPageDefaults, mockTaskLists, EMPTY_PAGE, renderPage } from "./page.test-support";

vi.mock("next/navigation", () => ({ useRouter: () => ({}), useSearchParams: () => new URLSearchParams() }));

beforeEach(() => {
  mockPageDefaults();
  mockTaskLists(() => EMPTY_PAGE);
});
afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

it.each([
  ["a dev", identityStore.PRESETS.dev],
  ["a contributor", identityStore.PRESETS.contributor],
])("shows Refinements to %s with no Collect sessions switch or fetch", async (_label, preset) => {
  const fetched = vi.fn(async () => Response.json({ collecting: false, workflow_id: null }));
  vi.stubGlobal("fetch", fetched);
  identityStore.setIdentity(preset);
  renderPage({ section: "refinements" });
  const nav = screen.getByRole("navigation", { name: "Evaluations sections" });
  expect(within(nav).getByRole("link", { name: "Refinements" })).toHaveAttribute(
    "href", "/tasks?section=refinements",
  );
  expect(within(nav).queryByRole("link", { name: "Refinement sessions" })).toBeNull();
  const section = await screen.findByRole("region", { name: "Refinements" });
  expect(within(section).getByText("One entry per broken-down session: what you typed and every plan and build made from it.")).toBeInTheDocument();
  expect(within(section).getByRole("status")).toHaveTextContent("No runs yet.");
  expect(within(section).queryByRole("checkbox", { name: "Collect sessions" })).toBeNull();
  expect(fetched).not.toHaveBeenCalledWith("/api/ge/refinement-sessions", expect.anything());
});

it("shows an open page that another admin turned collecting on, the first time too", async () => {
  installFakeEventSource();
  vi.spyOn(runsApi, "fetchWorkflowRuns").mockResolvedValue([makeRun({ name: "refine 1" })]);
  let stored: { collecting: boolean; workflow_id: string | null } = { collecting: false, workflow_id: null };
  vi.stubGlobal("fetch", vi.fn(async () => Response.json(stored)));
  identityStore.setIdentity(identityStore.PRESETS.admin);
  render(<RefinementSessions userId="dev-admin" />, { wrapper: liveWrapper().Wrapper });
  expect(await screen.findByRole("checkbox", { name: "Collect sessions" })).not.toBeChecked();
  await waitFor(() => expect(streamSubjects()).toEqual(["refinement_sessions"]));

  stored = { collecting: true, workflow_id: WORKFLOW_ID };
  act(() => { markReady(); emitChange(["refinement_sessions"]); });
  expect(await screen.findByRole("link", { name: "refine 1" })).toBeInTheDocument();
  expect(screen.getByRole("checkbox", { name: "Collect sessions" })).toBeChecked();
});
