import { cleanup, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import * as plugins from "@/data/plugin-settings-client";
import * as tracesApi from "@/data/traces-client";
import * as runsApi from "@/data/workflow-runs-client";
import * as identityStore from "@/lib/identity-store";
import { installFakeEventSource, liveWrapper } from "@/lib/live-events.test-support";

import WorkflowLanePage from "./page";

vi.mock("next/navigation", () => ({ useRouter: () => ({ push: vi.fn() }) }));

const USER = identityStore.PRESETS.contributor.userId;
const WF = "f0000000-0000-4000-8000-000000000001";

/** Mount the async Level 3 route component with raw percent-encoded *lane*. */
async function renderLaneRoute(lane: string) {
  const element = await WorkflowLanePage({ params: Promise.resolve({ workflowId: WF, lane }) });
  const { Wrapper } = liveWrapper();
  return render(element, { wrapper: Wrapper });
}

beforeEach(() => {
  installFakeEventSource();
  vi.spyOn(plugins, "fetchOwnPluginPicks").mockResolvedValue([]);
  identityStore.setIdentity(identityStore.PRESETS.contributor);
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

it.each([
  ["padded ascii", "%20control-plane%20", "control-plane", "control-plane"],
  ["python next-line padding", "%C2%85mac%C2%85", "mac", "mac"],
  ["python separator padding", "%1Cmac%1C", "mac", "mac"],
  ["internal spaces", "team%20alpha", "team alpha", "team%20alpha"],
  ["literal percent", "a%2520b", "a%20b", "a%2520b"],
  ["literal percent-slash", "a%252Fb", "a%2Fb", "a%252Fb"],
  ["plus sign", "a%2Bb", "a+b", "a%2Bb"],
  ["unicode", "caf%C3%A9", "café", "caf%C3%A9"],
  ["legacy slash lane", "control%2Fplane", "control/plane", "control%2Fplane"],
  ["unstripped BOM", "%EF%BB%BFmac%EF%BB%BF", "\ufeffmac\ufeff", "%EF%BB%BFmac%EF%BB%BF"],
])("decodes once and canonicalizes %s to %s without double-decoding", async (_label, raw, canonical, encoded) => {
  const folder = { folder_id: WF, owner_id: USER, name: "Rex Agent Teams", created_at: "2026-12-04T10:00:00Z" };
  vi.spyOn(tracesApi, "fetchTraceFolder").mockResolvedValue({
    ...folder,
    groups: [],
    refinement: { repository: null, lane_repositories: new Map() },
  });
  const fetchRuns = vi.spyOn(runsApi, "fetchWorkflowRuns").mockResolvedValue([]);
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes("/settings")) {
        return new Response(JSON.stringify({ format: 1, settings: [], setting_texts: [], setting_defaults: [] }));
      }
      if (url.endsWith("/database")) {
        return new Response(JSON.stringify({ is_set: false, connections: null }));
      }
      return new Response(JSON.stringify({ format: 1, workflows: [], lanes: [], runs: [], rounds: [] }));
    }),
  );

  await renderLaneRoute(raw);

  await waitFor(() => expect(document.querySelector("h1")?.textContent).toBe(canonical));
  expect(document.querySelector("section")).toHaveAttribute("aria-label", `Loop settings for ${canonical}`);
  await waitFor(() => expect(fetchRuns).toHaveBeenCalledWith(WF, undefined, expect.any(AbortSignal), canonical));
  expect(screen.getByRole("link", { name: "Settings" })).toHaveAttribute(
    "href",
    `/tasks/workflows/${WF}/settings?lane=${encoded}`,
  );
});

it.each([
  ["ascii spaces", "%20%20%20"],
  ["tabs and newlines", "%09%0D%0A"],
  ["nbsp", "%C2%A0"],
  ["next line", "%C2%85"],
  ["unit separator", "%1F"],
])("rejects whitespace-only lane segment (%s) as not found without fetching workflow or runs", async (_label, raw) => {
  const folder = vi.spyOn(tracesApi, "fetchTraceFolder");
  const fetchRuns = vi.spyOn(runsApi, "fetchWorkflowRuns");

  await renderLaneRoute(raw);

  expect(screen.getByRole("alert")).toHaveTextContent("This page was not found.");
  expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
  expect(screen.queryByRole("region", { name: /Loop settings/ })).toBeNull();
  expect(folder).not.toHaveBeenCalled();
  expect(fetchRuns).not.toHaveBeenCalled();
});
