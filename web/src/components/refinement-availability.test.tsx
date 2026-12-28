import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import type { ReactElement } from "react";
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

it.each([
  [401, "Refinements", <Refinements key="refinements" />],
  [403, "Refinements", <Refinements key="refinements" />],
  [401, "Evals", <EvalsList key="evals" userId={PRESETS.contributor.userId} />],
  [403, "Evals", <EvalsList key="evals" userId={PRESETS.contributor.userId} />],
])("explains a status read refused with %i on %s", async (status, _name, page) => {
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({}, { status })));
  render(page, { wrapper: liveWrapper().Wrapper });

  expect(await screen.findByText("You don’t have access to refinements.", {}, { timeout: 350 })).toBeVisible();
  expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
});

it.each([
  ["Evals", <EvalsList key="evals" userId={PRESETS.contributor.userId} />, "No evals yet.", `refinement_evals:${PRESETS.contributor.userId}`],
  ["Refinements", <Refinements key="refinements" />, "No workflows available.", `refinement_cards:${PRESETS.contributor.userId}`],
])("keeps %s and its live subscription while status refreshes", async (_name, page, empty, subject) => {
  const pending = Promise.withResolvers<Response>();
  let statusReads = 0;
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    const path = new URL(String(input), "http://localhost").pathname;
    if (path === "/api/ge/refinement/status") {
      statusReads += 1;
      return statusReads === 1 ? Response.json({ configured: true }) : pending.promise;
    }
    if (path === "/api/ge/trace-folders" || path === "/api/ge/refinement/refinements") return Response.json([]);
    return Response.json({ format: 1, evals: [], next: null });
  }));
  const { client, Wrapper } = liveWrapper();
  render(page, { wrapper: Wrapper });
  expect(await screen.findByText(empty, {}, { timeout: 350 })).toBeVisible();
  await waitFor(() => expect(streamSubjects()).toContain(subject));

  act(() => { void client.refetchQueries({ queryKey: ["refinement-status", PRESETS.contributor.userId] }); });
  await waitFor(() => expect(statusReads).toBe(2));
  expect(screen.getByText(empty)).toBeVisible();
  expect(streamSubjects()).toContain(subject);
  await act(async () => { pending.resolve(Response.json({ configured: true })); });
});

const LISTS = [
  ["Evals", <EvalsList key="evals" userId={PRESETS.contributor.userId} />, "No evals yet.", `refinement_evals:${PRESETS.contributor.userId}`],
  ["Refinements", <Refinements key="refinements" />, "No workflows available.", `refinement_cards:${PRESETS.contributor.userId}`],
] as const;

/** Mount a list whose status reads answer in turn, and return a way to read the status again. */
function mountWithStatuses(page: ReactElement, answers: readonly (() => Response | Promise<Response>)[]) {
  let reads = 0;
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    const path = new URL(String(input), "http://localhost").pathname;
    if (path === "/api/ge/refinement/status") return answers[reads++]();
    if (path === "/api/ge/trace-folders" || path === "/api/ge/refinement/refinements") return Response.json([]);
    return Response.json({ format: 1, evals: [], next: null });
  }));
  const { client, Wrapper } = liveWrapper();
  render(page, { wrapper: Wrapper });
  return () => act(() => client.refetchQueries({ queryKey: ["refinement-status", PRESETS.contributor.userId] }));
}

const configured = () => Response.json({ configured: true });
const unavailable = () => Response.json({}, { status: 503 });

it.each(LISTS)("keeps %s and its live subscription when a status refresh fails, until Retry succeeds", async (_name, page, empty, subject) => {
  const refresh = mountWithStatuses(page, [configured, unavailable, configured]);
  const list = await screen.findByText(empty, {}, { timeout: 350 });
  await waitFor(() => expect(streamSubjects()).toContain(subject));

  await refresh();
  expect(await screen.findByText("Could not refresh refinement status.", {}, { timeout: 350 })).toBeVisible();
  expect(screen.getByText(empty)).toBe(list);
  expect(streamSubjects()).toContain(subject);

  fireEvent.click(screen.getByRole("button", { name: "Retry" }));
  await waitFor(() => expect(screen.queryByRole("alert")).toBeNull());
  expect(screen.getByText(empty)).toBe(list);
});

it.each(LISTS.flatMap(([name, page, empty, subject]) => [
  [name, "a 401", page, empty, subject, () => Response.json({}, { status: 401 }), "You don’t have access to refinements."] as const,
  [name, "a 403", page, empty, subject, () => Response.json({}, { status: 403 }), "You don’t have access to refinements."] as const,
  [name, "a switch-off", page, empty, subject, () => Response.json({ configured: false }), "Refinement is not switched on yet."] as const,
]))("removes a loaded %s list after %s, also when the next refresh fails", async (_name, _why, page, empty, subject, answer, message) => {
  const refresh = mountWithStatuses(page, [configured, answer, unavailable]);
  await screen.findByText(empty, {}, { timeout: 350 });

  await refresh();
  expect(await screen.findByText(message, {}, { timeout: 350 })).toBeVisible();
  expect(screen.queryByText(empty)).toBeNull();
  expect(streamSubjects()).not.toContain(subject);

  await refresh();
  expect(await screen.findByText("Could not refresh refinement status.", {}, { timeout: 350 })).toBeVisible();
  expect(screen.getByText(message)).toBeVisible();
  expect(screen.queryByText(empty)).toBeNull();
});

it.each(LISTS)("does not call %s switched off while Retry reads a status that never loaded", async (_name, page, empty) => {
  const pending = Promise.withResolvers<Response>();
  mountWithStatuses(page, [unavailable, () => pending.promise]);
  fireEvent.click(await screen.findByRole("button", { name: "Retry" }, { timeout: 350 }));

  expect(await screen.findByText("Loading refinement status…", {}, { timeout: 350 })).toBeVisible();
  expect(screen.queryByText("Refinement is not switched on yet.")).toBeNull();
  await act(async () => { pending.resolve(configured()); });
  expect(await screen.findByText(empty, {}, { timeout: 350 })).toBeVisible();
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
