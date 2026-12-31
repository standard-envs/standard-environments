import { act, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { ZeroReadProvider } from "./zero-reads";
import { listenerOf, resetSync, sync, syncJwt } from "./zero-reads.test-support";
import { useZeroSeatScores } from "./zero-seat-scores";

vi.mock("@/lib/identity", async () => (await import("./zero-reads.test-support")).identityModule);
vi.mock("../../../services/zero/src/schema", async () => (await import("./zero-reads.test-support")).schemaModule);
vi.mock("../../../services/zero/src/queries", async () => (await import("./zero-reads.test-support")).queriesModule);
vi.mock("@rocicorp/zero", async () => (await import("./zero-reads.test-support")).zeroModule);

const ROOT = "11111111-1111-4111-8111-111111111111";
const REGRADE = "22222222-2222-4222-8222-222222222222";
const ACTIVITY = { subjectTrialId: ROOT, rootTrialId: ROOT, part: "activity", payload: { version: 1, seats: [{ seat: "idle", status: "not_used" }, { seat: "lead", status: "ungraded" }] } };
const COUNTED = { subjectTrialId: ROOT, rootTrialId: ROOT, part: "counted", payload: { version: 1, seats: [{ seat: "idle", conflict: true }, { seat: "lead", score: 0 }] } };
const LINK = { subjectTrialId: REGRADE, rootTrialId: ROOT, part: "root_link", payload: null };

/** The scores a page would show for *trialId*. */
function Scores({ trialId, enabled = true }: { trialId: string; enabled?: boolean }) {
  return <output>{JSON.stringify(Object.fromEntries(useZeroSeatScores(trialId, enabled)))}</output>;
}
/** The page under its Zero provider. */
const page = (trialId: string, enabled = true) => <ZeroReadProvider><Scores trialId={trialId} enabled={enabled} /></ZeroReadProvider>;
const shown = () => JSON.parse(screen.getByRole("status").textContent!);
/** Give one trial's query a complete answer. */
const answer = (trialId: string, rows: unknown[]) => act(() => listenerOf({ seatScores: { trialId } })(rows, "complete"));
/** Wait until the page has opened one trial's query. */
const opened = (trialId: string) => waitFor(() => listenerOf({ seatScores: { trialId } }));
const SCORED = { idle: { notUsed: true, conflict: true }, lead: { score: 0 } };

beforeEach(() => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ token: syncJwt("sync-jwt") })));
});
afterEach(resetSync);

it("joins a trial's parts by seat, and drops the score alone when the grade is withdrawn", async () => {
  render(page(ROOT));
  await opened(ROOT);
  expect(shown()).toEqual({});
  answer(ROOT, [ACTIVITY, COUNTED]);
  expect(shown()).toEqual(SCORED);
  answer(ROOT, [ACTIVITY]);
  expect(shown()).toEqual({ idle: { notUsed: true }, lead: {} });
  answer(ROOT, []);
  expect(shown()).toEqual({});
});

it("reads the scores of a regrade's page from the trial its link names, until the link is withdrawn", async () => {
  render(page(REGRADE));
  await opened(REGRADE);
  answer(REGRADE, [LINK]);
  await opened(ROOT);
  answer(ROOT, [ACTIVITY, COUNTED]);
  expect(shown()).toEqual(SCORED);
  answer(REGRADE, []);
  expect(shown()).toEqual({});
  answer(REGRADE, [LINK]);
  expect(shown()).toEqual({});
});

it("shows nothing of one trial or one account on the next", async () => {
  const view = render(page(ROOT));
  await opened(ROOT);
  answer(ROOT, [ACTIVITY, COUNTED]);
  view.rerender(page(REGRADE));
  expect(shown()).toEqual({});
  view.rerender(page(ROOT));
  await opened(ROOT);
  answer(ROOT, [ACTIVITY, COUNTED]);
  expect(shown()).toEqual(SCORED);
  sync.userId = "bob";
  view.rerender(page(ROOT));
  expect(shown()).toEqual({});
});

it("adds nothing from a payload of another version", async () => {
  render(page(ROOT));
  await opened(ROOT);
  answer(ROOT, [ACTIVITY, { ...COUNTED, payload: { ...COUNTED.payload, version: 2 } }]);
  expect(shown()).toEqual({ idle: { notUsed: true }, lead: {} });
});

it("asks only for the sync token, and opens no query for a trial with no seats", async () => {
  const view = render(page(ROOT, false));
  await waitFor(() => expect(sync.options.length).toBeGreaterThan(0));
  expect(sync.queries.filter((query) => JSON.stringify(query).includes("seatScores"))).toEqual([]);
  view.rerender(page(ROOT));
  await opened(ROOT);
  answer(ROOT, []);
  const urls = vi.mocked(fetch).mock.calls.map(([input]) => String(input instanceof Request ? input.url : input));
  expect(new Set(urls.map((url) => new URL(url, "https://app.test").pathname))).toEqual(new Set(["/api/ge/sync/token"]));
});
