import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { BUILDING_PAGE } from "@/data/custom-benchmark-leaderboard";
import { modelGroupKey } from "@/data/leaderboard-model-groups";
import { loads, visitFresh } from "@/test/beacons";
import { markCases } from "@/test/mark-cases";
import { openWithRetainedFailure } from "@/test/retained-failure";
import { LeaderboardGrouping } from "./leaderboard-model-groups";
import { ID, modelUrl, mount, opening, page, resetOpening, settings } from "./leaderboard-model-groups.test-support";

afterEach(/** Reset mounted views, browser state and mocked requests. */ () => { cleanup(); vi.unstubAllGlobals(); localStorage.clear(); window.history.replaceState(null, "", "/"); resetOpening(); });

/** How each row of the mark table is arranged: the opening answer, the summary and the page answer as the row names. */
const MARK_STATES: Record<string, () => Promise<void>> = {
  "opening names no setup, summary pending": async () => {
    opening.answer = { audience: "custom", settings_ids: {} };
    modelUrl();
    const { fetch } = mount((url) => (url.includes("/settings") ? new Promise<object>(() => undefined) : page()));
    await waitFor(() => expect(fetch.mock.calls.some(([url]) => String(url).endsWith("/default"))).toBe(true));
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 20)); });
  },
  "summary confirms no setup": async () => {
    modelUrl();
    mount((url) => (url.includes("/settings") ? settings({ settings_id: null, groups: [], task_ids: [] }) : page({ items: [], total: 0 })));
    await screen.findByText(/No model groups yet/);
  },
  "summary confirms a setup with no groups": async () => {
    modelUrl();
    mount((url) => (url.includes("/settings") ? settings({ groups: [] }) : page({ items: [], total: 0 })));
    await screen.findByText(/No model groups yet/);
  },
  "page data read": async () => {
    modelUrl();
    mount();
    await screen.findAllByText("0.4200");
  },
  "page data read, still building": async () => {
    modelUrl();
    mount((url) => (url.includes("/settings") ? settings() : page({ building: true })));
    await screen.findByText(BUILDING_PAGE);
  },
  "page cached with a retained access failure": async () => {
    modelUrl(); let denied = false;
    /** Answer one request: the opening, the settings, then the page, which is refused once `denied` is set. */
    const respond = (url: string): Response => {
      if (url.endsWith("/default")) return new Response(JSON.stringify(opening.answer));
      if (url.replace("/summary", "/settings").includes("/settings")) return new Response(JSON.stringify(settings()));
      if (denied) return new Response(JSON.stringify({ detail: "saved model-group tasks are unavailable; choose visible tasks" }), { status: 409 });
      return new Response(JSON.stringify(page()));
    };
    vi.stubGlobal("fetch", vi.fn(async (url: string) => respond(String(url))));
    // Built by hand, not through `mount`: openWithRetainedFailure needs the client and the unrendered element, and `mount` renders at once.
    const client = new QueryClient({ defaultOptions: { queries: { retry: false, retryDelay: 60_000 } } });
    const ui = <QueryClientProvider client={client}><LeaderboardGrouping benchmarkId={ID} devUserId="owner" ownerKind="custom" isAdmin={false} canEdit standard={<p>Original Standard leaderboard</p>} /></QueryClientProvider>;
    await openWithRetainedFailure({ ui, client, key: [...modelGroupKey("custom", "owner", ID, "custom"), "page"], url: `/benchmarks/custom/${ID}?view=leaderboard`,
      loaded: async () => { await screen.findAllByText("0.4200"); denied = true; }, failed: () => screen.findByText(/Could not load model group leaderboard/) });
  },
  "page and summary cached, saved tasks unavailable": async () => {
    modelUrl(); let unavailable = false;
    const { client } = mount((url) => (url.includes("/settings") ? settings({ unavailable }) : page()));
    await screen.findAllByText("0.4200");
    cleanup();
    unavailable = true;
    const summaryKey = [...modelGroupKey("custom", "owner", ID, "custom"), "summary"];
    client.setQueryData(summaryKey, { ...client.getQueryData<object>(summaryKey), unavailable: true });
    vi.mocked(navigator.sendBeacon).mockClear();
    visitFresh(`/benchmarks/custom/${ID}?view=leaderboard`);
    render(<QueryClientProvider client={client}><LeaderboardGrouping benchmarkId={ID} devUserId="owner" ownerKind="custom" isAdmin={false} canEdit standard={<p>Original Standard leaderboard</p>} /></QueryClientProvider>);
    await screen.findByText(/includes unavailable tasks/);
  },
};

it("has an arrangement for every leaderboard-model-groups row of the mark table", () => {
  expect(Object.keys(MARK_STATES).sort()).toEqual(markCases("leaderboard-model-groups").map((row) => row.state).sort());
});

it.each(markCases("leaderboard-model-groups"))("sends $marks page_load with $state", async ({ state, marks }) => {
  visitFresh(`/benchmarks/custom/${ID}?view=leaderboard`);
  await MARK_STATES[state]!();
  if (marks) await waitFor(() => expect(loads()).toHaveLength(marks));
  else expect(loads()).toEqual([]);
});
