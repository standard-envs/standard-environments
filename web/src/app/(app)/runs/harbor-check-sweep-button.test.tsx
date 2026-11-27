import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import { harborCheckSweepKey } from "@/data/harbor-check-sweeps";

import { HarborCheckSweepControl } from "./harbor-check-sweep-button";

const source = { kind: "dataset" as const, id: "dataset-1" };

function sweep(status: string, state: string) {
  return {
    sweep_id: "sweep-1",
    status,
    stop_reason: null,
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
    vi.unstubAllGlobals();
  });

  it("shows the sweep a later read returns after the press", async () => {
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

    await userEvent.click(await screen.findByRole("button", { name: "Run Harbor Checks" }));
    expect(await screen.findByRole("button", { name: "Cancel Harbor checks" })).toBeInTheDocument();
    await client.invalidateQueries({ queryKey: harborCheckSweepKey("dev-admin", source) });

    expect(await screen.findByText("task-0 · passed")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Cancel Harbor checks" })).toBeNull();
  });
});
