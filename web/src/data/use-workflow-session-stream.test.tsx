import { renderHook, waitFor } from "@testing-library/react";
import { expect, it, vi } from "vitest";

import { transcriptFromAtif } from "@/data/hooks";
import { streamWorkflowSession, workflowSessionSchema } from "@/data/workflow-runs-client";
import { makeSession, WORKFLOW_ID } from "@/data/workflow-runs.test-support";

import { useWorkflowSessionStream } from "./use-workflow-session-stream";

vi.mock("@/data/hooks", () => ({ transcriptFromAtif: vi.fn(() => ({})) }));
vi.mock("@/data/workflow-runs-client", async (original) => ({
  ...(await original<typeof import("@/data/workflow-runs-client")>()),
  streamWorkflowSession: vi.fn(),
}));

it.each([
  ["the session's own schema version", { schema_version: "ATIF-v2.0" }, "ATIF-v2.0"],
  ["the v1 preview for a session that names none", {}, "ATIF-v1.7-preview"],
])("reads a live session as %s", async (_what, sent, version) => {
  const state = workflowSessionSchema.parse({ ...makeSession(), ...sent });
  vi.mocked(streamWorkflowSession).mockImplementation((_workflow, _session, onEvent) => {
    onEvent({ type: "state", data: state });
    return new Promise(() => undefined);
  });
  const { result } = renderHook(() => useWorkflowSessionStream(WORKFLOW_ID, makeSession()));
  await waitFor(() => expect(result.current.transcript).toBeDefined());
  expect(vi.mocked(transcriptFromAtif).mock.lastCall?.[1].schema_version).toBe(version);
});
