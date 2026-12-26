import { act, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import {
  makeRun,
  makeSession,
  makeStep,
  openableSse,
  RUN_ID,
  sseFrame,
  WORKFLOW_ID,
} from "@/data/workflow-runs.test-support";
import * as identityStore from "@/lib/identity-store";
import { installFakeEventSource, liveWrapper } from "@/lib/live-events.test-support";
import { loads, loadsSent, visitFresh } from "@/test/beacons";

import { WorkflowRunView } from "./workflow-run";

const lazyHold = vi.hoisted(() => ({
  transcript: undefined as { promise: Promise<void>; released: boolean } | undefined,
}));

vi.mock("@/modules/transcript-viewer/module", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/modules/transcript-viewer/module")>();
  const Actual = actual.default;
  /** Hold the transcript viewer while a test's chunk gate is pending. */
  function HeldTranscript(props: Parameters<typeof Actual>[0]) {
    const hold = lazyHold.transcript;
    if (hold && !hold.released) throw hold.promise;
    return <Actual {...props} />;
  }
  return { ...actual, default: HeldTranscript };
});

beforeEach(() => {
  installFakeEventSource();
  identityStore.setIdentity(identityStore.PRESETS.contributor);
  window.history.replaceState(null, "", `/tasks/workflows/${WORKFLOW_ID}/runs/${RUN_ID}`);
});

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  lazyHold.transcript = undefined;
});

it("waits for the transcript chunk to draw before sending page_load", async () => {
  const gate = Promise.withResolvers<void>();
  lazyHold.transcript = { promise: gate.promise, released: false };
  visitFresh(`/tasks/workflows/${WORKFLOW_ID}/runs/${RUN_ID}`);
  const sse = openableSse();
  const lead = makeSession({ step_count: 1 });
  vi.stubGlobal("fetch", vi.fn((url: string) => (
    url.endsWith("/stream") ? sse.response : Promise.resolve(Response.json(makeRun({ sessions: [lead] })))
  )));
  const { Wrapper } = liveWrapper();
  render(<WorkflowRunView workflowId={WORKFLOW_ID} runId={RUN_ID} />, { wrapper: Wrapper });

  await screen.findByText("Loading session…");
  act(() => sse.push(sseFrame("state", lead)));
  await screen.findByText("No steps yet.");
  act(() => sse.push(sseFrame("step", makeStep(1, "hello world", "agent"), 1)));
  await screen.findByText("loading module…");
  expect(loads()).toHaveLength(0);

  act(() => {
    lazyHold.transcript!.released = true;
    gate.resolve();
  });
  expect(await screen.findByText("hello world")).toBeInTheDocument();
  await loadsSent(1);
  expect(loads()).toHaveLength(1);
});
