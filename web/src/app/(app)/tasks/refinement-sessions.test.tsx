import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { RefinementSessions } from "@/components/refinement-sessions";
import * as runsApi from "@/data/workflow-runs-client";
import { makeRun, RUN_ID, WORKFLOW_ID } from "@/data/workflow-runs.test-support";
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

it("gives admins alone the collected sessions: turned on there, opened from there, never refined or shared", async () => {
  vi.spyOn(runsApi, "fetchWorkflowRuns").mockResolvedValue([makeRun({ name: "refine 1", lane: "dave · Refactors" })]);
  const fetched = vi.fn(async (_path: string, sent?: RequestInit) =>
    Response.json(sent?.method === "PUT" ? { collecting: true, workflow_id: WORKFLOW_ID } : { collecting: false, workflow_id: null }));
  vi.stubGlobal("fetch", fetched);
  identityStore.setIdentity(identityStore.PRESETS.dev);
  renderPage({ section: "refinement-sessions" });
  const nav = screen.getByRole("navigation", { name: "Evaluations sections" });
  expect(within(nav).queryByRole("link", { name: "Refinement sessions" })).toBeNull();
  expect(screen.getByRole("status")).toHaveTextContent("not available for this identity");
  expect(fetched).not.toHaveBeenCalledWith("/api/ge/refinement-sessions", expect.anything());

  act(() => identityStore.setIdentity(identityStore.PRESETS.admin));
  const section = await screen.findByRole("region", { name: "Refinement sessions" });
  const collect = await within(section).findByRole("checkbox", { name: "Collect sessions" });
  expect(collect).not.toBeChecked();
  await userEvent.click(collect);

  expect(await within(section).findByRole("link", { name: "refine 1" })).toHaveAttribute(
    "href", `/tasks/refinement-sessions/${WORKFLOW_ID}/runs/${RUN_ID}`,
  );
  expect(fetched).toHaveBeenCalledWith("/api/ge/refinement-sessions", expect.objectContaining({ body: '{"collecting":true}' }));
  expect(collect).toBeChecked();
  expect(within(section).queryAllByRole("button")).toEqual([]);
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
