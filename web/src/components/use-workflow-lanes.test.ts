import { act, cleanup, renderHook, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import * as runsApi from "@/data/workflow-runs-client";
import { emitChange, installFakeEventSource, liveWrapper, streamSubjects } from "@/lib/live-events.test-support";

import { useWorkflowLanes } from "./use-workflow-lanes";

const WORKFLOW = "11111111-1111-4111-8111-111111111111";

beforeEach(installFakeEventSource);

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

it("reads a workflow's lanes again when a run of it starts or ends", async () => {
  const read = vi.spyOn(runsApi, "fetchWorkflowLanes").mockResolvedValue([]);
  renderHook(() => useWorkflowLanes(WORKFLOW, "owner", true), { wrapper: liveWrapper().Wrapper });
  await waitFor(() => expect(streamSubjects()).toEqual(["gateway_calls:owner", `trace_folder:${WORKFLOW}`]));
  await waitFor(() => expect(read).toHaveBeenCalledTimes(1));
  expect(read).toHaveBeenCalledWith(WORKFLOW, expect.anything());

  act(() => emitChange([`trace_folder:${WORKFLOW}`]));
  await waitFor(() => expect(read).toHaveBeenCalledTimes(2));
});

it("asks for no gateway notices for a reader who does not own the workflow", async () => {
  vi.spyOn(runsApi, "fetchWorkflowLanes").mockResolvedValue([]);
  renderHook(() => useWorkflowLanes(WORKFLOW, "sharee", false), { wrapper: liveWrapper().Wrapper });
  await waitFor(() => expect(streamSubjects()).toEqual([`trace_folder:${WORKFLOW}`]));
});
