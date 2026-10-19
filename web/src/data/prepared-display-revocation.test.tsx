import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, renderHook, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";
import type { ReactNode } from "react";
import type { AtifTrajectory } from "@/contracts/atif";

import { Traces } from "@/app/(app)/trials/[id]/trial-review";
import { TranscriptReadStatus } from "@/components/transcript-read-status";
import * as api from "./client";
import * as authoringApi from "./authoring-client";
import * as datasetApi from "./dataset-client";
import * as stream from "./trial-stream";
import * as fixtures from "./fixtures";
import { queryKeys, useWorkspace } from "./hooks";
import { trialDetail } from "./trial.test-support";

const revoked = vi.hoisted(() => ({ at: Date.now(), task: undefined as unknown }));
vi.mock("@/lib/zero-reads", () => ({ useZeroTaskDisplay: () => revoked.task, useZeroTrialDisplay: () => ({ zeroReadRevokedAt: revoked.at }) }));
vi.mock("next/navigation", () => ({ useRouter: () => ({ push: vi.fn() }) }));
const TRIAL = "00000000-0000-4000-8000-000000000001";
const USER = "alice";
const ARTIFACT = "agent/trajectory.json";
const PRIVATE_TRAJECTORY: AtifTrajectory = { schema_version: "ATIF-v1.5", agent: { name: "codex" }, steps: [{ step_id: 1, source: "agent", message: "PRIVATE LEGACY EVIDENCE" }] };
const CAPS = { canWrite: false, canReview: false, isAdmin: false, isOwner: false };

afterEach(() => { vi.unstubAllGlobals(); revoked.task = undefined; });

/** Keep previously cached legacy bodies while the authoritative prepared route denies access. */
function browserCache() {
  const fetch = vi.fn<typeof globalThis.fetch>(async () => new Response(null, { status: 404 }));
  vi.stubGlobal("fetch", fetch);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
  /** Keep every observer on the same identity-scoped browser cache. */
  function Wrapper({ children }: { children: ReactNode }) { return <QueryClientProvider client={client}>{children}</QueryClientProvider>; }
  return { client, Wrapper, fetch };
}

it("keeps cached legacy playback hidden and shows the revoked404 error in the shared workspace", async () => {
  const { client, Wrapper } = browserCache();
  vi.spyOn(api, "fetchApiTrial").mockResolvedValue(trialDetail(TRIAL));
  vi.spyOn(api, "fetchTranscript").mockResolvedValue({ ...fixtures.transcript, trialId: TRIAL, steps: [] });
  vi.spyOn(api, "fetchGrade").mockResolvedValue(null);
  const legacyRead = vi.spyOn(stream, "fetchRecordedTrajectory").mockResolvedValue({ kind: "trajectory", trajectory: PRIVATE_TRAJECTORY });
  client.setQueryData([...queryKeys.transcript(TRIAL, USER), "fallback"], { kind: "trajectory", trajectory: PRIVATE_TRAJECTORY });
  const shown: string[] = [];
  const hook = renderHook(() => {
    const workspace = useWorkspace(undefined, TRIAL, { openTrial: vi.fn(), openCriterion: vi.fn() }, USER);
    shown.push(JSON.stringify(workspace.resources.transcript) ?? "");
    return workspace;
  }, { wrapper: Wrapper });
  await waitFor(() => expect(hook.result.current.transcriptRead?.error?.message).toContain("no longer available"));
  expect(shown.join("\n")).not.toContain("PRIVATE LEGACY EVIDENCE");
  expect(legacyRead).not.toHaveBeenCalled();
  render(<TranscriptReadStatus state={hook.result.current.transcriptRead} />);
  expect(screen.getByRole("alert")).toHaveTextContent("This transcript is no longer available.");
  expect(screen.getByRole("button", { name: "Retry transcript" })).toBeVisible();
  expect(screen.queryByText("Loading transcript…")).toBeNull();
  hook.unmount();
  client.clear();
});

it("keeps a cached legacy trace hidden and shows the revoked404 error in trial evidence", async () => {
  const { client, Wrapper, fetch } = browserCache();
  const row = { name: ARTIFACT, kind: "agent-trajectory" as const, mediaType: "application/json", sizeBytes: 100, modifiedAt: null, truncated: false };
  client.setQueryData(["trial", TRIAL, "trace", ARTIFACT, USER], { ...row, text: JSON.stringify(PRIVATE_TRAJECTORY) });
  const view = render(<Wrapper><Traces trialId={TRIAL} devUserId={USER} rows={[row]} isPending={false} transcript={undefined} capabilities={CAPS} /></Wrapper>);
  await userEvent.click(screen.getByRole("button", { name: /agent\/trajectory\.json/ }));
  expect(await screen.findByRole("alert")).toHaveTextContent("This transcript is no longer available.");
  expect(screen.queryByText("PRIVATE LEGACY EVIDENCE")).toBeNull();
  expect(fetch.mock.calls.every(([url]) => String(url).includes("/display?"))).toBe(true);
  view.unmount();
  client.clear();
});

it.each([200, 404])("hides a removed task projection until a fresh workspace authorization settles; status=%s", async (status) => {
  const { client, Wrapper } = browserCache();
  const taskId = "00000000-0000-4000-8000-000000000002";
  let revalidating = false;
  const read = vi.spyOn(authoringApi, "loadTaskPreviewWorkspace").mockImplementation(async () => {
    if (revalidating && status === 404) throw new Error("Task workspace unavailable (404).");
    return { task: { ...fixtures.task, id: taskId, instruction: revalidating ? "REAUTHORIZED TASK" : "PRIVATE TASK CONTENT" }, criteria: fixtures.criteria };
  });
  vi.spyOn(datasetApi, "fetchTaskRuns").mockResolvedValue({ items: [] });
  const hook = renderHook(() => useWorkspace(taskId, undefined, { openTrial: vi.fn(), openCriterion: vi.fn() }, USER), { wrapper: Wrapper });
  await waitFor(() => expect(hook.result.current.resources.task?.instruction).toBe("PRIVATE TASK CONTENT"));
  revalidating = true;
  revoked.task = { zeroReadRevokedAt: Date.now() };
  hook.rerender();
  expect(hook.result.current.resources.task).toBeUndefined();
  expect(hook.result.current.resources.criteria).toBeUndefined();
  await waitFor(() => expect(read).toHaveBeenCalledTimes(2));
  if (status === 404) {
    await waitFor(() => expect(hook.result.current.error?.message).toContain("404"));
    expect(hook.result.current.resources.task).toBeUndefined();
    expect(hook.result.current.resources.criteria).toBeUndefined();
  } else {
    await waitFor(() => expect(hook.result.current.resources.task?.instruction).toBe("REAUTHORIZED TASK"));
    expect(hook.result.current.error).toBeNull();
  }
  expect(hook.result.current.isLoading).toBe(false);
  hook.unmount();
  client.clear();
});
