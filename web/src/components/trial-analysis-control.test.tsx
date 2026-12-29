import { QueryClient } from "@tanstack/react-query";
import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";

import { TrialAnalysisControl } from "@/components/trial-analysis-control";
import * as trialStream from "@/data/trial-stream";
import * as download from "@/lib/download";
import { emitChange, installFakeEventSource, liveWrapper, markReady, streamSubjects } from "@/lib/live-events.test-support";
import { CREDIT_REFUSAL, expectUsageAlert } from "@/components/credit-refusal.test-support";
import { workflowCredential } from "@/components/workflow-proxy-line.test-support";

// A build with the Usage section, as the hosted one has.
vi.mock("@/app/(app)/settings/settings-extensions", () => ({
  EXTRA_SETTINGS_SECTIONS: [{ id: "usage", label: "Usage", audience: "all" }],
}));

/** A running analysis as `GET /trials/{id}/analysis` maps it; its status is its job's. */
const running: trialStream.TrialAnalysis = {
  jobId: "analysis-job", sourceTrialId: "trial-1", status: "running",
  agent: "codex", model: "gpt", report: null, error: null,
};

afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals(); window.history.replaceState(null, "", "/"); });

it("waits on a running analysis's job, whose status the control shows", async () => {
  installFakeEventSource();
  vi.spyOn(trialStream, "fetchTrialAnalysis").mockResolvedValue(running);
  const { Wrapper } = liveWrapper();
  render(<TrialAnalysisControl trialId="trial-1" devUserId="me" agent="codex" model="gpt" />, { wrapper: Wrapper });
  await waitFor(() => expect(streamSubjects()).toContain("trial:trial-1"));
  expect(streamSubjects()).toContain("job:analysis-job");
});

/** A row's control, as the task page renders it with the run list's answer. */
function row(analysisRunning: boolean) {
  return <TrialAnalysisControl trialId="trial-1" devUserId="me" agent="codex" model="gpt" analysisRunning={analysisRunning} />;
}

it("reads nothing for a trial the list calls idle until its history is opened", async () => {
  const latest = vi.spyOn(trialStream, "fetchTrialAnalysis").mockResolvedValue(null);
  vi.spyOn(trialStream, "fetchTrialAnalysisHistory").mockResolvedValue({ items: [], total: 0 });
  render(row(false), { wrapper: liveWrapper().Wrapper });
  await act(async () => {});
  expect(latest).not.toHaveBeenCalled();

  await userEvent.click(screen.getByRole("button", { name: "History" }));

  await waitFor(() => expect(latest).toHaveBeenCalledExactlyOnceWith("trial-1"));
});

it("says Analyzing from the list's answer and returns to Analyze when the attempt ends", async () => {
  installFakeEventSource();
  const first = Promise.withResolvers<trialStream.TrialAnalysis | null>();
  const latest = vi.spyOn(trialStream, "fetchTrialAnalysis").mockReturnValueOnce(first.promise)
    .mockResolvedValue({ ...running, status: "succeeded" });
  render(row(true), { wrapper: liveWrapper().Wrapper });
  expect(screen.getByRole("button", { name: "Analyzing…" })).toBeVisible();
  await act(async () => first.resolve(running));
  await waitFor(() => expect(streamSubjects()).toContain("trial:trial-1"));

  act(() => { markReady(); emitChange(["job:analysis-job"]); });

  expect(await screen.findByRole("button", { name: "Analyze" })).toBeVisible();
  expect(latest.mock.calls.length).toBeGreaterThan(1);
});

it("says Analyze when the read of a running attempt is refused, as before", async () => {
  vi.spyOn(trialStream, "fetchTrialAnalysis").mockRejectedValue(new Error("Analysis read failed (403)."));
  render(row(true), { wrapper: liveWrapper().Wrapper });

  expect(await screen.findByRole("button", { name: "Analyze" })).toBeVisible();
});

it("keeps following a running attempt read earlier, though the list calls the trial idle", async () => {
  installFakeEventSource();
  const latest = vi.spyOn(trialStream, "fetchTrialAnalysis").mockResolvedValue({ ...running, status: "succeeded" });
  // Fresh for 30 s, as the app's client holds it, so only the change event reads again.
  const { client, Wrapper } = liveWrapper(new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 30_000 } } }));
  client.setQueryData(["trial", "trial-1", "analysis", "me"], running);
  render(row(false), { wrapper: Wrapper });
  await waitFor(() => expect(streamSubjects()).toContain("trial:trial-1"));

  act(() => { markReady(); emitChange(["job:analysis-job"]); });

  expect(await screen.findByRole("button", { name: "Analyze" })).toBeVisible();
  expect(latest).toHaveBeenCalled();
});

it("keeps the launched attempt when the read its click started answers late", async () => {
  installFakeEventSource();
  const late = Promise.withResolvers<trialStream.TrialAnalysis | null>();
  const latest = vi.spyOn(trialStream, "fetchTrialAnalysis").mockReturnValue(late.promise);
  vi.spyOn(trialStream, "fetchTrialAnalysisAttempt").mockResolvedValue(running);
  const launch = Promise.withResolvers<trialStream.TrialAnalysis>();
  vi.spyOn(trialStream, "startTrialAnalysis").mockReturnValue(launch.promise);
  render(row(false), { wrapper: liveWrapper().Wrapper });
  await userEvent.click(screen.getByRole("button", { name: "Analyze" }));
  await waitFor(() => expect(latest).toHaveBeenCalled());

  await act(async () => launch.resolve(running));
  await act(async () => late.resolve(null));

  expect(screen.getByRole("button", { name: "Analyzing…" })).toBeVisible();
});

it("reads the latest attempt behind a linked report, though the list calls the trial idle", async () => {
  window.history.replaceState(null, "", "/?analysisTrial=trial-1&analysis=older-job");
  installFakeEventSource();
  vi.spyOn(trialStream, "fetchTrialAnalysisAttempt").mockResolvedValue({ ...running, jobId: "older-job", status: "succeeded" });
  vi.spyOn(trialStream, "fetchTrialAnalysis").mockResolvedValue(running);
  render(row(false), { wrapper: liveWrapper().Wrapper });

  expect(await screen.findByRole("button", { name: "Analyzing…" })).toBeVisible();
});

it("saves the loaded Markdown report without fetching it again and surfaces HTTP 402 report refusals", async () => {
  const remedy =
    "The organization paying for this download has no prepaid credit left. Ask an owner to add credit in Settings → Usage, then retry.";
  window.history.replaceState(null, "", "/?analysisTrial=trial-1&analysis=older-job");
  installFakeEventSource();
  const save = vi.spyOn(download, "saveBlob").mockImplementation(() => {});
  const fetchSpy = vi.fn(async (url: string) => {
    if (String(url).endsWith("/report")) {
      return new Response("# Saved report\n", { status: 200 });
    }
    return new Response(null, { status: 404 });
  });
  vi.stubGlobal("fetch", fetchSpy);
  vi.spyOn(trialStream, "fetchTrialAnalysisAttempt").mockResolvedValue({
    ...running, jobId: "older-job", status: "succeeded", reportAvailable: true,
  });
  vi.spyOn(trialStream, "fetchTrialAnalysis").mockResolvedValue({
    ...running, jobId: "older-job", status: "succeeded", reportAvailable: true,
  });
  const first = render(row(false), { wrapper: liveWrapper().Wrapper });
  await userEvent.click(await screen.findByRole("link", { name: "Download Markdown" }));
  expect(save).toHaveBeenCalledTimes(1);
  expect(save.mock.calls[0]?.[0]).toBe("trial-trial-1-analysis-older-job.md");
  expect(fetchSpy.mock.calls.filter(([url]) => String(url).endsWith("/report"))).toHaveLength(1);
  first.unmount();

  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) => {
      if (String(url).endsWith("/report")) {
        return new Response(JSON.stringify({ detail: remedy }), {
          status: 402,
          headers: { "content-type": "application/json" },
        });
      }
      return new Response(null, { status: 404 });
    }),
  );
  render(row(false), { wrapper: liveWrapper().Wrapper });
  expect(await screen.findByRole("alert")).toHaveTextContent(remedy);
});

it.each([
  ["spent credit", 402, CREDIT_REFUSAL, false],
  ["a spend ceiling", 402, "this launch is over your spend ceiling", true],
  ["a missing credential", 409, "no usable credential", true],
])("after a launch refused for %s (%i), offers credentials only where one could help", async (_why, status, detail, offered) => {
  installFakeEventSource();
  const readiness = vi.spyOn(trialStream, "fetchTrialAnalysisReadiness").mockResolvedValue({
    artifactAvailable: true, agent: "codex", model: "gpt", credentialRequired: true, runnable: true,
    blockedCode: null, blockedReason: null,
    credentialOptions: ["key-1", "key-2"].map((id) => workflowCredential({ id, label: id, provider: "openai", kind: "api_key" })),
    preselectedCredentialId: null, platformGatewayAvailable: false, platformGatewayReason: null,
  });
  vi.stubGlobal("fetch", vi.fn(async (_url: string, init?: RequestInit) =>
    init?.method === "POST" ? Response.json({ detail }, { status }) : new Response(null, { status: 404 })));
  render(row(false), { wrapper: liveWrapper().Wrapper });
  await userEvent.click(screen.getByRole("button", { name: "Analyze" }));

  expect(await screen.findByText("Retry analysis")).toBeVisible();
  if (!offered) await expectUsageAlert();
  await waitFor(() => expect(readiness).toHaveBeenCalled());
  await act(async () => { await new Promise((resolve) => setTimeout(resolve, 0)); });
  expect(screen.queryAllByRole("combobox", { name: "Credential" })).toHaveLength(offered ? 1 : 0);
  expect(screen.queryAllByRole("link", { name: "Manage credentials" })).toHaveLength(offered ? 1 : 0);
});
