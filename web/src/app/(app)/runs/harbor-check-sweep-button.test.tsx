import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import { harborCheckSweepKey } from "@/data/harbor-check-sweeps";
import * as liveEvents from "@/lib/live-events";

import {
  HarborCheckSweepControl,
  harborCheckSweepOffered,
} from "./harbor-check-sweep-button";

const source = { kind: "dataset" as const, id: "dataset-1" };

/** Build a stub Harbor checks sweep payload for control tests. */
function sweep(status: string, state: string, canCancel = true) {
  return {
    sweep_id: "sweep-1",
    status,
    stop_reason: null,
    can_cancel: canCancel,
    tasks: [
      {
        task_id: "task-1",
        name: "task-0",
        state,
        job_id: "job-1",
        passed: state === "passed" ? true : null,
      },
    ],
  };
}

describe("Harbor checks sweep refresh", () => {
  afterEach(() => {
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  it("subscribes to the benchmark sweep subject even before a sweep starts and refreshes on invalidation", async () => {
    const spy = vi.spyOn(liveEvents, "useLiveSubjects");
    let reads = 0;
    vi.stubGlobal(
      "fetch",
      vi.fn(async (_url: string, init?: RequestInit) => {
        if (init?.method === "POST") return Response.json(sweep("running", "running"));
        reads += 1;
        if (reads === 1) return new Response("missing", { status: 404 });
        return Response.json(sweep("done", "passed"));
      }),
    );
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={client}>
        <HarborCheckSweepControl
          source={source}
          devUserId="dev-admin"
          selection={{ mode: "all" }}
          disabled={false}
        />
      </QueryClientProvider>,
    );

    const expectedSubject = (liveEvents.liveSubject as { harborSweep?: (id: string) => string })
      .harborSweep?.("dataset-1");
    expect(expectedSubject).toBe("harbor_sweep:dataset-1");
    await waitFor(() =>
      expect(spy).toHaveBeenCalledWith(
        ["harbor_sweep:dataset-1"],
        harborCheckSweepKey("dev-admin", source),
      ),
    );

    await userEvent.click(await screen.findByRole("button", { name: "Run Harbor Checks" }));
    expect(await screen.findByRole("button", { name: "Cancel Harbor checks" })).toBeInTheDocument();
    await client.invalidateQueries({ queryKey: harborCheckSweepKey("dev-admin", source) });

    expect(await screen.findByText("task-0 · passed")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Cancel Harbor checks" })).toBeNull();
  });

  it("clicks Cancel Harbor checks, calls the cancel endpoint, and renders cancelled state", async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith("/harbor-checks/cancel")) {
        expect(init?.method).toBe("POST");
        return Response.json(sweep("cancelled", "cancelled"), { status: 202 });
      }
      return Response.json(sweep("running", "running"));
    });
    vi.stubGlobal("fetch", fetchMock);
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={client}>
        <HarborCheckSweepControl
          source={source}
          devUserId="dev-admin"
          selection={{ mode: "all" }}
          disabled={false}
        />
      </QueryClientProvider>,
    );

    const cancelBtn = await screen.findByRole("button", { name: "Cancel Harbor checks" });
    await userEvent.click(cancelBtn);

    expect(await screen.findByText("task-0 · cancelled")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Cancel Harbor checks" })).toBeNull();
    expect(
      fetchMock.mock.calls.some(([url]) => String(url).endsWith("/harbor-checks/cancel")),
    ).toBe(true);
  });

  it("subscribes only to the benchmark harborSweep subject even when tasks are running elsewhere", async () => {
    const spy = vi.spyOn(liveEvents, "useLiveSubjects");
    vi.stubGlobal(
      "fetch",
      vi.fn(async () =>
        Response.json({
          sweep_id: "sweep-elsewhere",
          status: "done",
          stop_reason: null,
          can_cancel: true,
          tasks: [
            {
              task_id: "task-a",
              name: "task-a",
              state: "running elsewhere",
              job_id: null,
              passed: null,
            },
            {
              task_id: "task-b",
              name: "task-b",
              state: "running elsewhere",
              job_id: null,
              passed: null,
            },
          ],
        }),
      ),
    );
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={client}>
        <HarborCheckSweepControl
          source={source}
          devUserId="dev-admin"
          selection={{ mode: "all" }}
          disabled={false}
        />
      </QueryClientProvider>,
    );

    expect(await screen.findByText("task-a · running elsewhere")).toBeInTheDocument();
    expect(screen.getByText("task-b · running elsewhere")).toBeInTheDocument();
    await waitFor(() =>
      expect(spy).toHaveBeenCalledWith(
        ["harbor_sweep:dataset-1"],
        harborCheckSweepKey("dev-admin", source),
      ),
    );
  });

  it("surfaces initial sweep query errors and lets the user retry", async () => {
    let fail = true;
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => {
        if (fail) return Response.json({ detail: "sweep store unavailable" }, { status: 500 });
        return Response.json(sweep("done", "passed"));
      }),
    );
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={client}>
        <HarborCheckSweepControl
          source={source}
          devUserId="dev-admin"
          selection={{ mode: "all" }}
          disabled={false}
        />
      </QueryClientProvider>,
    );

    expect(await screen.findByRole("alert")).toHaveTextContent("sweep store unavailable");
    expect(screen.getByRole("button", { name: "Run Harbor Checks" })).toBeDisabled();

    fail = false;
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByText("task-0 · passed")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("serializes subset task_ids in the POST request body and respects opt-out", async () => {
    expect(
      harborCheckSweepOffered({
        source: { kind: "custom", id: "bm-1" },
        taskSelection: { mode: "subset", taskIds: ["t1"] },
        campaign: false,
        promptArms: false,
        isAdmin: false,
        offered: false,
      }),
    ).toBe(false);

    const fetchMock = vi.fn(async (_url: string, init?: RequestInit) => {
      if (init?.method === "POST") return Response.json(sweep("running", "running"));
      return new Response("missing", { status: 404 });
    });
    vi.stubGlobal("fetch", fetchMock);
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={client}>
        <HarborCheckSweepControl
          source={{ kind: "custom", id: "bm-1" }}
          devUserId="dev-user"
          selection={{ mode: "subset", taskIds: ["task-a", "task-b"] }}
          disabled={false}
        />
      </QueryClientProvider>,
    );

    await userEvent.click(await screen.findByRole("button", { name: "Run Harbor Checks" }));
    const postCall = fetchMock.mock.calls.find(([, init]) => init?.method === "POST");
    expect(postCall?.[0]).toContain("/custom-benchmarks/bm-1/harbor-checks");
    expect(JSON.parse(String(postCall?.[1]?.body))).toEqual({
      selection: { mode: "subset", task_ids: ["task-a", "task-b"] },
    });
  });

  it("hides Cancel Harbor checks when the viewer cannot cancel the running sweep", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => Response.json(sweep("running", "running", false))),
    );
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={client}>
        <HarborCheckSweepControl
          source={{ kind: "custom", id: "bm-1" }}
          devUserId="dev-viewer"
          selection={{ mode: "all" }}
          disabled={false}
        />
      </QueryClientProvider>,
    );

    expect(await screen.findByText("task-0 · running")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Cancel Harbor checks" })).toBeNull();
  });

  it("does not leak prior source mutation data when switching benchmarks", async () => {
    const sourceA = { kind: "dataset" as const, id: "dataset-a" };
    const sourceB = { kind: "dataset" as const, id: "dataset-b" };
    let startedA = false;
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string, init?: RequestInit) => {
        if (init?.method === "POST" && url.includes("dataset-a")) {
          startedA = true;
          return Response.json(sweep("running", "running"));
        }
        if (url.includes("dataset-a") && startedA) {
          return Response.json(sweep("running", "running"));
        }
        return new Response("missing", { status: 404 });
      }),
    );
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const selection = { mode: "all" as const };
    const { rerender } = render(
      <QueryClientProvider client={client}>
        <HarborCheckSweepControl
          source={sourceA}
          devUserId="admin"
          selection={selection}
          disabled={false}
        />
      </QueryClientProvider>,
    );
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Run Harbor Checks" }));
    expect(await screen.findByRole("button", { name: "Cancel Harbor checks" })).toBeInTheDocument();
    expect(await screen.findByText("task-0 · running")).toBeInTheDocument();

    rerender(
      <QueryClientProvider client={client}>
        <HarborCheckSweepControl
          source={sourceB}
          devUserId="admin"
          selection={selection}
          disabled={false}
        />
      </QueryClientProvider>,
    );
    expect(screen.queryByText("task-0 · running")).toBeNull();
    expect(screen.queryByRole("button", { name: "Cancel Harbor checks" })).toBeNull();
    const button = await screen.findByRole("button", { name: "Run Harbor Checks" });
    expect(button).toBeEnabled();
  });
});
