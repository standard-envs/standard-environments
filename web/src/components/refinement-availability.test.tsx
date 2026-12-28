import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { EvalsList } from "@/app/(app)/tasks/evals-list";
import { PRESETS, setIdentity } from "@/lib/identity-store";
import { installFakeEventSource, liveWrapper, streamSubjects } from "@/lib/live-events.test-support";

import { Refinements } from "./refinements";

beforeEach(() => {
  setIdentity(PRESETS.contributor);
  installFakeEventSource();
});

it.each([
  ["Refinements", <Refinements key="refinements" />, "Could not read refinements."],
  ["Evals", <EvalsList key="evals" userId={PRESETS.contributor.userId} />, "Could not load your evals."],
])("treats a configured %s list 404 as a retryable error", async (_name, page, message) => {
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    const path = new URL(String(input), "http://localhost").pathname;
    if (path === "/api/ge/refinement/status") return Response.json({ configured: true });
    if (path === "/api/ge/trace-folders") return Response.json([]);
    return Response.json({ detail: "Not Found" }, { status: 404 });
  }));
  render(page, { wrapper: liveWrapper().Wrapper });

  expect(await screen.findByText(message, {}, { timeout: 350 })).toBeVisible();
  expect(screen.getByRole("button", { name: "Retry" })).toBeVisible();
  expect(screen.queryByText("Refinement is not switched on yet.")).toBeNull();
});

it("retries a failed status read without calling an eval list first", async () => {
  let statusFails = true;
  const fetcher = vi.fn(async (input: RequestInfo | URL) => {
    const path = new URL(String(input), "http://localhost").pathname;
    if (path === "/api/ge/refinement/status") {
      return statusFails ? Response.json({}, { status: 503 }) : Response.json({ configured: true });
    }
    return Response.json({ format: 1, evals: [], next: null });
  });
  vi.stubGlobal("fetch", fetcher);
  render(<EvalsList userId={PRESETS.contributor.userId} />, { wrapper: liveWrapper().Wrapper });

  expect(await screen.findByText("Could not read refinement status.", {}, { timeout: 350 })).toBeVisible();
  expect(fetcher).toHaveBeenCalledTimes(1);
  statusFails = false;
  fireEvent.click(screen.getByRole("button", { name: "Retry" }));
  expect(await screen.findByText("No evals yet.", {}, { timeout: 350 })).toBeVisible();
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

it.each([
  ["Refinements", <Refinements key="refinements" />],
  ["Evals", <EvalsList key="evals" userId={PRESETS.contributor.userId} />],
])("shows %s as switched off without asking for lists or live notices", async (_name, page) => {
  const fetcher = vi.fn(async (input: RequestInfo | URL) => {
    const path = new URL(String(input), "http://localhost").pathname;
    return path === "/api/ge/refinement/status"
      ? Response.json({ configured: false })
      : Response.json({ detail: "Not Found" }, { status: 404 });
  });
  vi.stubGlobal("fetch", fetcher);
  render(page, { wrapper: liveWrapper().Wrapper });

  expect(await screen.findByText("Refinement is not switched on yet.", {}, { timeout: 350 })).toBeVisible();
  expect(fetcher.mock.calls.map(([input]) => new URL(String(input), "http://localhost").pathname))
    .toEqual(["/api/ge/refinement/status"]);
  expect(streamSubjects()).toEqual([]);
});
