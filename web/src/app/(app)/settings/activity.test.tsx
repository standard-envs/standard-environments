import { QueryClient } from "@tanstack/react-query";
import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { apiUrl } from "@/data/test-support";
import { liveSubject } from "@/lib/live-events";
import { emitChange, installFakeEventSource, LiveQueryProvider, streamSubjects } from "@/lib/live-events.test-support";

import { Activity } from "./activity";

/** `ActivityRead` as the API returns it, with *running* harbor runs in flight. */
const activity = (running: number) => ({
  since: "2026-10-06T12:00:00Z",
  in_flight: [
    { source: "jobs", name: "harbor_run", status: "running", count: running },
    { source: "plugins", name: "run-analysis", status: "queued", count: 1 },
  ],
  plugin_use: [{ plugin: "run-analysis", launches: 3, users: 2 }],
  plugin_use_by_user: [
    { plugin: "run-analysis", user_id: "user_amy", launches: 2 },
    { plugin: "run-analysis", user_id: null, launches: 1 },
  ],
});

const NAMES = [{ user_id: "user_amy", name: "Amy", role: "contributor" }];

/** Stub fetch: names from NAMES, then each activity read from *reads* in turn. */
function serve(...reads: unknown[]) {
  const fetchMock = vi.fn(async (input: string) => {
    if (input.startsWith(apiUrl("/identity/names"))) return Response.json(NAMES);
    if (input.startsWith(apiUrl("/admin/activity"))) return Response.json(reads.length > 1 ? reads.shift() : reads[0]);
    throw new Error(`unexpected ${input}`);
  });
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

/** The section in the query client and live stream the app mounts it in. */
function renderActivity() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(<LiveQueryProvider client={client}><Activity /></LiveQueryProvider>);
}

beforeEach(() => installFakeEventSource());
afterEach(() => vi.unstubAllGlobals());

describe("Activity", () => {
  it("lists work in flight, launches per plugin, and launches per person by name", async () => {
    serve(activity(4));
    renderActivity();

    const inFlight = await screen.findByRole("table", { name: "In flight" });
    expect(within(inFlight).getByText("harbor_run").closest("tr")).toHaveTextContent("jobharbor_runrunning4");
    const plugins = screen.getByRole("table", { name: "Plugins" });
    expect(within(plugins).getByText("run-analysis").closest("tr")).toHaveTextContent("run-analysis32");
    const byPerson = screen.getByRole("table", { name: "Plugins by person" });
    expect(await within(byPerson).findByText("Amy")).toBeInTheDocument();
    expect(within(byPerson).getByText("Deleted account")).toBeInTheDocument();
  });

  it("waits on `activity` and re-reads only when work changes", async () => {
    const fetchMock = serve(activity(4), activity(5));
    renderActivity();
    await screen.findByRole("table", { name: "In flight" });
    await waitFor(() => expect(streamSubjects()).toEqual([liveSubject.activity]));
    const reads = () => fetchMock.mock.calls.filter(([url]) => String(url).startsWith(apiUrl("/admin/activity")));
    expect(reads()).toHaveLength(1);

    await act(async () => emitChange([liveSubject.activity]));

    await waitFor(() => expect(screen.getByText("harbor_run").closest("tr")).toHaveTextContent("running5"));
    expect(reads()).toHaveLength(2);
  });

  it("takes each read's cutoff when it starts, so a page left open keeps its window", async () => {
    const start = new Date("2026-11-05T12:00:00Z").getTime();
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(start);
    try {
      const fetchMock = serve(activity(4), activity(5));
      renderActivity();
      await screen.findByRole("table", { name: "In flight" });
      await waitFor(() => expect(streamSubjects()).toEqual([liveSubject.activity]));

      vi.setSystemTime(start + 2 * 24 * 60 * 60 * 1000);
      await act(async () => emitChange([liveSubject.activity]));

      await waitFor(() => {
        const since = fetchMock.mock.calls
          .map(([url]) => String(url))
          .filter((url) => url.startsWith(apiUrl("/admin/activity")))
          .map((url) => new Date(new URL(url, "http://localhost").searchParams.get("since")!).getTime());
        expect(since).toEqual([start - 30 * 24 * 60 * 60 * 1000, start - 28 * 24 * 60 * 60 * 1000]);
      });
    } finally {
      vi.useRealTimers();
    }
  });

  it("shows a dash, never Unnamed, when the names lookup fails", async () => {
    vi.stubGlobal("fetch", vi.fn(async (input: string) =>
      input.startsWith(apiUrl("/identity/names")) ? new Response(null, { status: 500 }) : Response.json(activity(4))));
    renderActivity();
    const byPerson = await screen.findByRole("table", { name: "Plugins by person" });

    await expect(within(byPerson).findByText("Unnamed", {}, { timeout: 300 })).rejects.toThrow();
    expect(within(byPerson).getByText("—")).toBeInTheDocument();
  });

  it("marks the previous window's counts busy until the new window's read lands", async () => {
    let land!: () => void;
    const held = new Promise<void>((resolve) => { land = resolve; });
    let reads = 0;
    vi.stubGlobal("fetch", vi.fn(async (input: string) => {
      if (input.startsWith(apiUrl("/identity/names"))) return Response.json(NAMES);
      if (reads++ > 0) await held;
      return Response.json(activity(4));
    }));
    const user = userEvent.setup();
    renderActivity();
    await screen.findByRole("table", { name: "Plugins" });
    const tables = screen.getByRole("table", { name: "Plugins" }).closest("[aria-busy]")!;
    expect(tables).toHaveAttribute("aria-busy", "false");

    await user.selectOptions(screen.getByLabelText("Plugin launches over"), "7");
    await waitFor(() => expect(tables).toHaveAttribute("aria-busy", "true"));

    await act(async () => land());
    await waitFor(() => expect(tables).toHaveAttribute("aria-busy", "false"));
  });

  it("counts launches over the window picked", async () => {
    const fetchMock = serve(activity(4));
    const user = userEvent.setup();
    renderActivity();
    await screen.findByRole("table", { name: "Plugins" });

    await user.selectOptions(screen.getByLabelText("Plugin launches over"), "7");

    await waitFor(() => {
      const since = fetchMock.mock.calls
        .map(([url]) => String(url))
        .filter((url) => url.startsWith(apiUrl("/admin/activity")))
        .map((url) => new Date(new URL(url, "http://localhost").searchParams.get("since")!).getTime());
      expect(since).toHaveLength(2);
      const days = (since[1]! - since[0]!) / (24 * 60 * 60 * 1000);
      expect(Math.round(days)).toBe(23);
    });
  });
});
