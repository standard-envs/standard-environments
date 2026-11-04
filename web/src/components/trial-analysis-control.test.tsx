import { render, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { TrialAnalysisControl } from "@/components/trial-analysis-control";
import * as trialStream from "@/data/trial-stream";
import { installFakeEventSource, liveWrapper, streamSubjects } from "@/lib/live-events.test-support";

/** A running analysis as `GET /trials/{id}/analysis` maps it; its status is its job's. */
const running: trialStream.TrialAnalysis = {
  jobId: "analysis-job", sourceTrialId: "trial-1", status: "running",
  agent: "codex", model: "gpt", report: null, error: null,
};

afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals(); });

it("waits on a running analysis's job, whose status the control shows", async () => {
  installFakeEventSource();
  vi.spyOn(trialStream, "fetchTrialAnalysis").mockResolvedValue(running);
  const { Wrapper } = liveWrapper();
  render(<TrialAnalysisControl trialId="trial-1" devUserId="me" agent="codex" model="gpt" />, { wrapper: Wrapper });
  await waitFor(() => expect(streamSubjects()).toContain("trial:trial-1"));
  expect(streamSubjects()).toContain("job:analysis-job");
});
