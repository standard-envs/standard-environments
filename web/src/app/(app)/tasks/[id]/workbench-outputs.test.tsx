/**
 * The workbench's run section used to show Transcript / Grades / Logs for
 * the active trial but never the agent's collected outputs or a way to
 * retry a failed grade — both already existed on the dedicated trial page.
 * A contributor reading the workbench for trial e0500b01 (gcpbatch lane)
 * saw no answer even though the agent wrote `app/answer.md`, retained
 * inside `artifacts/tmp/apex_final.tar.gz`.
 */

import { QueryClient } from "@tanstack/react-query";
import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactNode } from "react";
import { afterEach, expect, it, vi } from "vitest";

import { DocsDock } from "@/components/docs/docs-dock";
import type { GradeReport, Identity, Task, Transcript } from "@/contracts";
import * as authoringApi from "@/data/authoring-client";
import * as analysesApi from "@/data/analyses-client";
import * as api from "@/data/client";
import { stubAgentRoster } from "@/data/roster.test-support";
import * as datasetApi from "@/data/dataset-client";
import { queryKeys } from "@/data/hooks";
import * as runGroupsApi from "@/data/run-groups-client";
import { trialDetailQuery } from "@/data/trial-detail-query";
import * as trialStream from "@/data/trial-stream";
import type { TrialStreamEvent } from "@/data/trial-stream";


import { DocsProvider, useDocs } from "@/lib/docs-context";
import { IdentityProvider } from "@/lib/identity";
import { emitChange, installFakeEventSource, LiveQueryProvider } from "@/lib/live-events.test-support";

import { Workbench } from "./workbench";
// The lazy viewer is loaded with the file, so a cold first load is not timed against a find.
import "@/modules/transcript-viewer/module";

// The header's Harbor checks reads its own card; this file's fetch stubs answer outputs only.
vi.mock("@/components/harbor-checks", () => ({ HarborChecks: () => null }));

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn(), replace: vi.fn() }),
  usePathname: /** Return the workbench route. */ () => `/tasks/${TASK_ID}`,
  useSearchParams: /** Read the fixture URL. */ () => new URLSearchParams(window.location.search),
}));

vi.mock("@/components/docs/docs-reader", /** Keep the reader's guide fetch out of the workbench test. */ () => ({
  DocsReader: /** Render guide content without contacting the API. */ () => <p>Guide content</p>,
}));

const TASK_ID = "138920ac-ccea-4887-b7f7-d8e53cd0d2f3";
const JOB_ID = "7db115b0-5575-4d8a-a6f1-dd2481988ceb";
const TRIAL_ID = "e0500b01-e52e-4635-934f-c329c85a432c";
/** The trial a regrade's run graded. */
const GRADED_TRIAL_ID = "c2a1f7de-6c0e-4b0f-8a57-5d0a4c1f9e21";
const LEGACY_TRIAL_DETAIL = {
  trial_id: TRIAL_ID,
  task_id: null,
  agent_name: "codex",
  model_name: "gpt-5.4",
  exception_type: null,
  started_at: "2026-08-27T10:00:00Z",
  finished_at: "2026-08-27T10:01:00Z",
  cost_usd: null,
  submitted_by: "dev-contributor",
};
const TRIAL_DETAIL = { ...LEGACY_TRIAL_DETAIL, redacted: false };
const ARCHIVE = "artifacts/tmp/apex_final.tar.gz";

const TASK: Task = {
  id: TASK_ID,
  org: "acme",
  name: "audited-task",
  version: "1",
  digest: `sha256:${"a".repeat(64)}`,
  title: "Audited task",
  instruction: "Complete the task.",
  domain: "finance",
  state: "accepted",
  harborVersion: "1.4",
  contributorId: "dev-contributor",
  updatedAt: "2026-09-15T12:00:00Z",
  apps: [],
  gate: [],
  gatePassed: false,
  authorRunStatus: "not_applicable",
  provenance: "benchmark_reference",
};

const JOB: api.PlatformJob = {
  id: JOB_ID,
  submittedBy: "dev-contributor",
  taskId: TASK_ID,
  submittedAt: "2026-09-15T10:00:00-04:00",
  kind: "harbor_run",
  status: "succeeded",
  environment: "gcpbatch",
  cancelRequestedAt: null,
  estimatedUsd: null,
  trialIds: [TRIAL_ID],
  liveTrialIds: [],
};

const TRANSCRIPT: Transcript = {
  trialId: TRIAL_ID,
  agent: "codex",
  model: "gpt-5.4",
  modelProvider: "openai",
  credentialSource: "byo_api_key",
  judge: null,
  status: "complete",
  startedAt: "2026-09-15T10:00:00Z",
  durationMs: 1000,
  costUsd: null,
  costMeasurementSource: null,
  tokens: { input: null, cache: null, output: null },
  steps: [],
};

const GRADE: GradeReport = {
  trialId: TRIAL_ID,
  aggregation: "reported",
  total: 0,
  reportedReward: 0,
  meanScore: null,
  entries: [],
};

const RETRY_STATE_UNAVAILABLE = {
  ...TRIAL_DETAIL,
  grading_retryable: false,
  grading_retry_reason: "trial has no retryable grading failure",
  grading_retry_job_id: null,
};
const RETRY_STATE_AVAILABLE = {
  ...TRIAL_DETAIL,
  grading_retryable: true,
  grading_retry_reason: null,
  grading_retry_job_id: null,
};

const DEFAULT_ARCHIVE_MEMBERS = [
  { name: "app/answer.md", media_type: "text/markdown", size_bytes: 5375 },
  { name: "app/report.pdf", media_type: "application/pdf", size_bytes: 2400 },
];

function archiveRow(members: readonly Record<string, unknown>[]) {
  return {
    name: ARCHIVE,
    kind: "output-archive",
    media_type: "application/gzip",
    size_bytes: 3183952,
    modified_at: "2026-09-15T15:32:26.967000Z",
    truncated: false,
    members,
  };
}

/**
 * Wire shapes verified 2026-09-15 against the running dev API for trial
 * e0500b01: GET /trials/{id}/artifacts (services/api/src/ge_api/services/
 * trial_artifacts.py::list_artifacts, _archive_members) and GET /trials/{id}
 * (services/api/src/ge_api/routers/trials.py, grading_retryable /
 * grading_retry_reason fields).
 */
function stubTrialFetch(
  fetchImpl: (input: RequestInfo | URL, init?: RequestInit) => Promise<Response>,
) {
  vi.stubGlobal("fetch", vi.fn(fetchImpl));
}

/** Default responder for the Outputs listing, folder and trial detail. */
function defaultFetchImpl(retryState: Record<string, unknown> = RETRY_STATE_UNAVAILABLE) {
  /** Serve the fixture for the requested route. */
  return async (input: RequestInfo | URL) => {
    const url = String(input);
    const { pathname, searchParams } = new URL(url, "http://test");
    if (pathname.endsWith("/artifacts")) {
      return Response.json(searchParams.get("outputs") === "false" ? [] : [archiveRow(DEFAULT_ARCHIVE_MEMBERS)]);
    }
    if (url.includes("/files?")) return agentPhaseFilesFetch(input);
    return Response.json(retryState);
  };
}

/**
 * A live reference makes `useWorkspace` treat the live preview stream as
 * gating `isLoading` (hooks.ts's `liveReference && liveTranscript.isPending`).
 * Publish one `state` event synchronously, then hang — a real open stream
 * on a trial the projector has not produced a step for yet.
 */
function liveStatePublisher(streamRef: string) {
  return async (
    _reference: string,
    onEvent: (event: TrialStreamEvent) => void | Promise<void>,
  ): Promise<void> => {
    const trialName = streamRef.split(":")[1] ?? streamRef;
    void onEvent({
      type: "state",
      data: {
        stream_ref: streamRef,
        trial_name: trialName,
        agent_name: "codex",
        model_name: null,
        state: "running",
        last_step_id: 0,
        trial_id: null,
        detail: null,
      },
    });
    return new Promise(() => undefined);
  };
}

/** Mount the workbench in the real dock with its header's documentation action. */
function WorkbenchDocs({ children }: { children: ReactNode }) {
  const docs = useDocs();
  return (
    <>
      <button type="button" data-docs-trigger onClick={/** Open the guide. */ () => docs.setOpen(true)}>
        Open documentation
      </button>
      <DocsDock>{children}</DocsDock>
    </>
  );
}

/** Render the workbench for a run with optional fixture overrides. */
async function renderActiveWorkbench(options: {
  retryState?: Record<string, unknown>;
  job?: Partial<api.PlatformJob>;
  task?: Partial<Task>;
  transcript?: Partial<Transcript>;
  /** The page's transcript read never answers. */
  transcriptPending?: boolean;
  identity?: Identity;
  gcTime?: number;
  fetchImpl?: (input: RequestInfo | URL, init?: RequestInit) => Promise<Response>;
  streamImpl?: typeof trialStream.streamTrial;
  withDocs?: boolean;
} = {}) {
  vi.spyOn(authoringApi, "loadTaskPreviewWorkspace").mockResolvedValue({
    task: { ...TASK, ...options.task },
    criteria: { aggregation: "weighted_mean", criteria: [] },
  });
  vi.spyOn(datasetApi, "fetchTaskRuns").mockResolvedValue({ items: [] });
  vi.spyOn(api, "resolveLaunchTaskId").mockResolvedValue(TASK_ID);
  const fetchJob = vi
    .spyOn(api, "fetchJob")
    .mockResolvedValue({ ...JOB, ...options.job });
  const fetchTranscript = vi.spyOn(api, "fetchTranscript").mockResolvedValue({
    ...TRANSCRIPT,
    ...options.transcript,
  });
  if (options.transcriptPending) fetchTranscript.mockReturnValue(new Promise(() => undefined));
  vi.spyOn(api, "fetchGrade").mockResolvedValue(GRADE);
  stubAgentRoster({
    items: [],
    total: 0,
    limit: 100,
    offset: 0,
  });
  vi.spyOn(api, "fetchJudgeCatalog").mockReturnValue(new Promise(() => undefined));
  vi.spyOn(api, "fetchCredentials").mockResolvedValue([]);
  // Self-hosted endpoint roster (judge setup): a raw-fetch call this file's
  // fetchImpl stubs never anticipated, so it must be mocked centrally.
  vi.spyOn(api, "fetchEndpoints").mockResolvedValue([]);
  vi.spyOn(runGroupsApi, "fetchRunGroupLaneReadiness").mockResolvedValue({
    lanes: [{
      provider: "gcpbatch",
      label: "GCP Batch",
      description: "GCP Batch (private VM pair)",
      acceptsDrafts: true,
      ready: true,
      reason: null,
    }],
  });
  // Default never resolves: the live-preview stream is not what most tests
  // here exercise, and a real fetch/EventSource would otherwise escape the
  // mocked network. A caller with a live trial reference must override this
  // (see liveStatePublisher) or useWorkspace's isLoading hangs forever.
  vi.spyOn(trialStream, "streamTrial").mockImplementation(
    options.streamImpl ?? (() => new Promise(() => undefined)),
  );
  stubTrialFetch(options.fetchImpl ?? defaultFetchImpl(options.retryState));

  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: options.gcTime ?? 0 } },
  });
  installFakeEventSource();
  /** Supply the same live query client across viewer changes. */
  const Wrapper = ({ children }: { children: ReactNode }) => (
    <LiveQueryProvider client={client}>{children}</LiveQueryProvider>
  );
  /** Build the workbench under the requested viewer. */
  const workbenchFor = (identity?: Identity, jobId = JOB_ID) => {
    const workbench = <Workbench taskId={TASK_ID} initialJobId={jobId} />;
    return (
      <IdentityProvider initialIdentity={identity}>
        {options.withDocs ? <DocsProvider><WorkbenchDocs>{workbench}</WorkbenchDocs></DocsProvider> : workbench}
      </IdentityProvider>
    );
  };
  const { rerender } = render(workbenchFor(options.identity), { wrapper: Wrapper });
  // Transcript is always present once the run slot renders, whether the
  // active trial is a live reference or a retained one; Outputs is not
  // (round 2 finding 1) — callers that need it await it themselves.
  await screen.findByRole("tab", { name: "Transcript" });
  /** Switch the verified viewer without recreating the query client. */
  const changeViewer = (identity: Identity) => rerender(workbenchFor(identity));
  /** Open another run of the task on the same page, its job already read. */
  const changeJob = (job: api.PlatformJob) => {
    client.setQueryData(queryKeys.job(job.id, "dev-contributor"), job);
    rerender(workbenchFor(options.identity, job.id));
  };
  return { client, fetchJob, fetchTranscript, changeViewer, changeJob };
}

afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  window.history.replaceState(null, "", window.location.pathname);
});

it("shows one grading refusal while the workbench judge picker is open", /** Exercise the refused POST with the real retained-run picker open. */ async () => {
  const user = userEvent.setup();
  const refusal = "The retained grading evidence is unavailable";
  const get = defaultFetchImpl(RETRY_STATE_AVAILABLE);
  const fetchImpl = vi.fn(/** Refuse only a grading retry POST. */ async (input: RequestInfo | URL, init?: RequestInit) => {
    if (String(input).endsWith(`/trials/${TRIAL_ID}/retry-grading`) && init?.method === "POST") {
      return Response.json({ detail: refusal }, { status: 409 });
    }
    return get(input);
  });
  await renderActiveWorkbench({ withDocs: true, fetchImpl });
  await user.click(await screen.findByRole("button", { name: "Change judge" }));
  const picker = screen.getByRole("region", { name: "Grading judge panel" });
  await user.click(screen.getByRole("button", { name: "Retry grading" }));

  const notices = await screen.findAllByText(refusal);
  expect(notices, "the open picker must show one grading refusal").toHaveLength(1);
  expect(within(picker).getByText(refusal)).toBeVisible();

  await user.click(within(picker).getByRole("button", { name: "Cancel" }));
  expect(screen.queryByRole("region", { name: "Grading judge panel" })).not.toBeInTheDocument();
  expect(screen.getByText(refusal)).toBeVisible();
});

it("makes the open workbench judge picker inert under narrow Documentation", /** Exercise the dock's modal interaction boundary with the picker already open. */ async () => {
  vi.stubGlobal("matchMedia", vi.fn(/** Render the narrow documentation layout. */ () => ({
    matches: true, addEventListener: vi.fn(), removeEventListener: vi.fn(),
  })));
  const user = userEvent.setup();
  await renderActiveWorkbench({ withDocs: true, retryState: RETRY_STATE_AVAILABLE });
  await user.click(await screen.findByRole("button", { name: "Change judge" }));
  const cancel = within(screen.getByRole("group", { name: "Regrade judge" }))
    .getByRole("button", { name: "Cancel" });
  expect(cancel.closest("[inert]")).toBeNull();

  await user.click(screen.getByRole("button", { name: "Open documentation" }));
  const dialog = screen.getByRole("dialog", { name: "Documentation" });
  expect(dialog).toHaveFocus();
  expect(cancel.closest("[inert]"), "narrow Documentation must make the grading picker inert").not.toBeNull();

  await user.click(within(dialog).getByRole("button", { name: "Close documentation" }));
  expect(cancel).toBeVisible();
  expect(cancel.closest("[inert]")).toBeNull();
});

it("workbench shows an Outputs tab listing app/answer.md from the collected archive", async () => {
  const user = userEvent.setup();
  await renderActiveWorkbench();

  await user.click(await screen.findByRole("tab", { name: "Outputs" }));
  await user.click(await screen.findByRole("button", { name: /show 2 outputs/i }));
  expect(screen.getByRole("button", { name: "app/answer.md" })).toBeInTheDocument();
  // Non-markdown members render as plain text, not a button (only Markdown
  // outputs open inline; every member still shows and gets its own download).
  expect(screen.getByText("app/report.pdf")).toBeInTheDocument();
});

it("workbench offers Retry grading in the toolbar for a retryable trial", async () => {
  await renderActiveWorkbench({
    retryState: {
      ...TRIAL_DETAIL,
      grading_retryable: true,
      grading_retry_reason: null,
      grading_retry_job_id: null,
    },
  });

  expect(
    await screen.findByRole("button", { name: "Retry grading" }),
  ).toBeInTheDocument();
});

it("workbench marks grading retry unavailable with the server's reason", async () => {
  await renderActiveWorkbench({
    retryState: {
      ...TRIAL_DETAIL,
      grading_retryable: false,
      grading_retry_reason: "grading replacement failed",
      grading_retry_job_id: null,
    },
  });

  const notice = await screen.findByText("grading retry unavailable");
  expect(notice).toHaveAttribute("title", "grading replacement failed");
});

it("workbench refetches outputs once the run reaches a terminal status (round 1 finding 1)", async () => {
  const user = userEvent.setup();
  let artifactCalls = 0;
  const { client, fetchJob } = await renderActiveWorkbench({
    // A retained trial can be ingested before the job's own status turns
    // terminal (grading may still be running); trialIds is already set.
    job: { status: "running", trialIds: [TRIAL_ID], liveTrialIds: [] },
    fetchImpl: async (input) => {
      const url = String(input);
      if (url.endsWith("/artifacts")) {
        artifactCalls += 1;
        // First read: the run is mid-flight, so the archive is partial —
        // answer.md has not been written into it yet.
        const members = artifactCalls === 1
          ? [DEFAULT_ARCHIVE_MEMBERS[1]!]
          : DEFAULT_ARCHIVE_MEMBERS;
        return Response.json([archiveRow(members)]);
      }
      return Response.json(RETRY_STATE_UNAVAILABLE);
    },
  });

  await user.click(await screen.findByRole("tab", { name: "Outputs" }));
  await user.click(await screen.findByRole("button", { name: /show 1 output/i }));
  expect(screen.queryByRole("button", { name: "app/answer.md" })).not.toBeInTheDocument();

  // The job's poll (usePlatformRun) lands a terminal status; simulate that
  // refetch directly rather than waiting out its real interval.
  fetchJob.mockResolvedValue({
    ...JOB,
    status: "succeeded",
    trialIds: [TRIAL_ID],
    liveTrialIds: [],
  });
  await act(async () => {
    await client.refetchQueries({ queryKey: queryKeys.job(JOB_ID, "dev-contributor") });
  });

  expect(await screen.findByRole("button", { name: "app/answer.md" })).toBeInTheDocument();
  expect(artifactCalls).toBeGreaterThanOrEqual(2);
});

it("workbench resolves relative Markdown output links through the trial page's link boundary (round 1 finding 2)", async () => {
  const user = userEvent.setup();
  const NOTES_ANCHOR_PREFIX = "#output-";
  await renderActiveWorkbench({
    fetchImpl: async (input) => {
      const url = String(input);
      if (url.endsWith("/artifacts")) {
        return Response.json([archiveRow([
          { name: "app/answer.md", media_type: "text/markdown", size_bytes: 40 },
          { name: "app/notes.md", media_type: "text/markdown", size_bytes: 20 },
        ])]);
      }
      if (url.includes("/outputs/content")) {
        const member = new URL(url, "http://test").searchParams.get("member");
        const text =
          member === "app/answer.md"
            ? "See [notes](notes.md) for detail."
            : "# Notes\n\nSupporting detail.";
        return Response.json({
          name: member,
          media_type: "text/markdown",
          size_bytes: text.length,
          truncated: false,
          text,
        });
      }
      return Response.json(RETRY_STATE_UNAVAILABLE);
    },
  });

  await user.click(await screen.findByRole("tab", { name: "Outputs" }));
  await user.click(await screen.findByRole("button", { name: /show 2 outputs/i }));
  await user.click(screen.getByRole("button", { name: "app/answer.md" }));
  const link = await screen.findByRole("link", { name: "notes" });

  await user.click(link);

  // Without OutputLinkBoundary this click is a real navigation to the literal
  // relative href ("notes.md" against /tasks/{id}); wrapped, it resolves to
  // the retained output's own anchor instead.
  expect(window.location.hash.startsWith(NOTES_ANCHOR_PREFIX)).toBe(true);
  expect(await screen.findByRole("heading", { name: "Notes" })).toBeInTheDocument();
});

it("workbench shows a loading state while outputs are being fetched (round 1 finding 3a)", async () => {
  const user = userEvent.setup();
  await renderActiveWorkbench({
    fetchImpl: async (input) => {
      const url = String(input);
      if (url.endsWith("/artifacts")) return new Promise<Response>(() => undefined);
      return Response.json(RETRY_STATE_UNAVAILABLE);
    },
  });

  await user.click(await screen.findByRole("tab", { name: "Outputs" }));

  expect(await screen.findByText("loading outputs…")).toBeInTheDocument();
});

it("workbench explains that a run left no retained outputs (round 1 finding 3b)", async () => {
  const user = userEvent.setup();
  await renderActiveWorkbench({
    fetchImpl: async (input) => {
      const url = String(input);
      if (url.endsWith("/artifacts")) {
        // Real trace kinds this trial has, none of them a retained output.
        return Response.json([
          { name: "agent/trajectory.json", kind: "agent-trajectory", media_type: "application/json", size_bytes: 383444, modified_at: "2026-09-15T15:32:26.841000Z", truncated: false, members: [] },
          { name: "harbor.log", kind: "harbor-log", media_type: "text/plain", size_bytes: 2415, modified_at: "2026-09-15T15:37:51.692000Z", truncated: false, members: [] },
        ]);
      }
      return Response.json(RETRY_STATE_UNAVAILABLE);
    },
  });

  await user.click(await screen.findByRole("tab", { name: "Outputs" }));

  expect(
    await screen.findByText("This run left no retained outputs."),
  ).toBeInTheDocument();
  expect(screen.queryByText("loading outputs…")).not.toBeInTheDocument();
});

it("workbench surfaces a failed outputs fetch with a retry that refetches (round 1 finding 3c)", async () => {
  const user = userEvent.setup();
  let artifactCalls = 0;
  await renderActiveWorkbench({
    fetchImpl: async (input) => {
      const url = String(input);
      if (url.endsWith("/artifacts")) {
        artifactCalls += 1;
        if (artifactCalls === 1) {
          return new Response(null, { status: 503 });
        }
        return Response.json([archiveRow(DEFAULT_ARCHIVE_MEMBERS)]);
      }
      return Response.json(RETRY_STATE_UNAVAILABLE);
    },
  });

  await user.click(await screen.findByRole("tab", { name: "Outputs" }));
  expect(
    await screen.findByRole("alert"),
  ).toHaveTextContent("Failed to load outputs");
  // Distinct from "empty": a fetch failure is not the same fact as "no files".
  expect(screen.queryByText("This run left no retained outputs.")).not.toBeInTheDocument();

  await user.click(screen.getByRole("button", { name: "Retry" }));

  await user.click(await screen.findByRole("button", { name: /show 2 outputs/i }));
  expect(screen.getByRole("button", { name: "app/answer.md" })).toBeInTheDocument();
});

it("workbench hides Outputs and grading retry until a retained trial exists, then shows them (round 2 finding 1)", async () => {
  // Production shape of a live trial reference: `make_stream_ref` builds
  // `<job uuid>:<trial name>` (packages/ge-core/src/ge_core/live_trajectory.py:91-93),
  // and the job router surfaces it as liveTrialIds (services/api/src/ge_api/
  // routers/jobs.py:99-105). Neither the artifacts route nor the trial-detail
  // route accepts this shape — both require a trial UUID.
  const LIVE_TRIAL_REF = `${JOB_ID}:apex-trial`;
  let sawLiveRefRequest = false;
  const { client, fetchJob } = await renderActiveWorkbench({
    job: { status: "running", trialIds: [], liveTrialIds: [LIVE_TRIAL_REF] },
    // A live reference makes useWorkspace await the live preview stream; one
    // published state keeps the page live-loading forever, as it would for
    // a real running trial the projector has not yet seen a step from.
    streamImpl: liveStatePublisher(LIVE_TRIAL_REF),
    fetchImpl: async (input) => {
      const url = String(input);
      if (url.includes(encodeURIComponent(LIVE_TRIAL_REF))) {
        sawLiveRefRequest = true;
        return new Response(null, { status: 422 });
      }
      if (url.endsWith("/artifacts")) {
        return Response.json([archiveRow(DEFAULT_ARCHIVE_MEMBERS)]);
      }
      return Response.json(RETRY_STATE_UNAVAILABLE);
    },
  });

  // Transcript/Grades/Logs still render off the live reference; Outputs and
  // grading retry do not exist yet, and neither ever asked the server about
  // the live reference (would 422 in production).
  expect(screen.queryByRole("tab", { name: "Outputs" })).not.toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Retry grading" })).not.toBeInTheDocument();
  expect(screen.queryByText("grading retry unavailable")).not.toBeInTheDocument();
  expect(sawLiveRefRequest).toBe(false);

  fetchJob.mockResolvedValue({
    ...JOB,
    status: "succeeded",
    trialIds: [TRIAL_ID],
    liveTrialIds: [],
  });
  await act(async () => {
    await client.refetchQueries({ queryKey: queryKeys.job(JOB_ID, "dev-contributor") });
  });

  expect(await screen.findByRole("tab", { name: "Outputs" })).toBeInTheDocument();
  expect(sawLiveRefRequest).toBe(false);
});

it("workbench keeps a run's streamed steps when it moves to the stored trial before the stream ends", async () => {
  const ref = `${JOB_ID}:apex-trial`;
  const sent = "a step only the stream has sent";
  const { client, fetchJob } = await renderActiveWorkbench({
    job: { status: "running", trialIds: [], liveTrialIds: [ref] },
    streamImpl: /** Send one step, then stay open. */ async (reference, onEvent) => {
      await onEvent({ type: "state", data: { stream_ref: reference, trial_name: "apex-trial", agent_name: "codex",
        model_name: null, state: "running", last_step_id: 0 } });
      await onEvent({ type: "step", id: 1, data: { step_id: 1, source: "agent", message: sent } });
      return new Promise(() => undefined);
    },
    fetchImpl: /** Serve the stored trial's row, which names its run, and its archive. */ async (input) =>
      Response.json(String(input).endsWith("/artifacts")
        ? [archiveRow(DEFAULT_ARCHIVE_MEMBERS)]
        : { ...TRIAL_DETAIL, job_id: JOB_ID, trial_name: "apex-trial" }),
  });
  expect(await screen.findByText(sent)).toBeInTheDocument();

  fetchJob.mockResolvedValue({ ...JOB, status: "succeeded", trialIds: [TRIAL_ID], liveTrialIds: [] });
  await act(async () => {
    await client.refetchQueries({ queryKey: queryKeys.job(JOB_ID, "dev-contributor") });
  });

  // The stored trial's page is up, and its transcript row holds no steps.
  expect(await screen.findByRole("tab", { name: "Outputs" })).toBeInTheDocument();
  expect(screen.getByText(sent)).toBeInTheDocument();
});

it("workbench holds no streamed steps over to an unread trial of a job that lists two", async () => {
  const ref = `${JOB_ID}:apex-trial`;
  const sent = "a step only the stream has sent";
  const { client, fetchJob } = await renderActiveWorkbench({
    job: { status: "running", trialIds: [], liveTrialIds: [ref] },
    streamImpl: /** Send one step, then stay open. */ async (reference, onEvent) => {
      await onEvent({ type: "state", data: { stream_ref: reference, trial_name: "apex-trial", agent_name: "codex",
        model_name: null, state: "running", last_step_id: 0 } });
      await onEvent({ type: "step", id: 1, data: { step_id: 1, source: "agent", message: sent } });
      return new Promise(() => undefined);
    },
    fetchImpl: /** Never answer the stored trial's row. */ async () => new Promise<Response>(() => undefined),
  });
  expect(await screen.findByText(sent)).toBeInTheDocument();

  fetchJob.mockResolvedValue({ ...JOB, status: "running", trialIds: [TRIAL_ID, "another-trial"], liveTrialIds: [ref] });
  await act(async () => {
    await client.refetchQueries({ queryKey: queryKeys.job(JOB_ID, "dev-contributor") });
  });

  // The query client reports the new job a tick later.
  await waitFor(() => expect(screen.queryByText(sent)).not.toBeInTheDocument());
});

it("workbench's grading retry chip follows the replacement job's changes until it lands, without a reload (round 2 finding 2)", async () => {
  // The page's own reads ask `?grading_actions=false`; the retry state asks the bare
  // /trials/{id}. The sequence below is keyed off whether the retry mutation fired.
  // Late Codex review on PR 396: while the replacement runs, each change re-reads
  // the small job row, not the trial detail; the detail is re-read once the
  // job lands.
  vi.useFakeTimers({ shouldAdvanceTime: true });
  const REPLACEMENT = "26af7554-ad7d-4141-b9bb-d31b12933aa0";
  let retryTriggered = false;
  let jobReads = 0;
  let detailReadsAfterTrigger = 0;
  let pageReadsAfterTrigger = 0;
  const { fetchJob } = await renderActiveWorkbench({
    fetchImpl: async (input, init) => {
      const url = String(input);
      if (url.endsWith("/artifacts")) {
        return Response.json([archiveRow(DEFAULT_ARCHIVE_MEMBERS)]);
      }
      if (url.endsWith(`/trials/${TRIAL_ID}/retry-grading`) && init?.method === "POST") {
        retryTriggered = true;
        return Response.json({
          job_id: REPLACEMENT,
          status: "pending",
          retry_of_trial_id: TRIAL_ID,
        });
      }
      if (url.endsWith(`/trials/${TRIAL_ID}?grading_actions=false`)) {
        if (retryTriggered) pageReadsAfterTrigger += 1;
        return Response.json(TRIAL_DETAIL);
      }
      if (!url.endsWith(`/trials/${TRIAL_ID}`)) {
        return new Response(null, { status: 404 });
      }
      if (!retryTriggered) {
        return Response.json({
          ...TRIAL_DETAIL,
          grading_retryable: true,
          grading_retry_reason: null,
          grading_retry_job_id: null,
        });
      }
      detailReadsAfterTrigger += 1;
      const settled = jobReads >= 2;
      return Response.json({
        ...TRIAL_DETAIL,
        grading_retryable: settled,
        grading_retry_reason: settled ? null : "grading replacement is active",
        grading_retry_job_id: REPLACEMENT,
        grading_retry_job_status: settled ? "succeeded" : "pending",
      });
    },
  });

  // The workbench spies fetchJob for the source job; the shared control
  // re-reads the replacement through the same client call, so answer by id.
  fetchJob.mockImplementation(async (jobId: string) => {
    if (jobId !== REPLACEMENT) return { ...JOB, status: "succeeded", trialIds: [TRIAL_ID] };
    jobReads += 1;
    return {
      ...JOB,
      id: REPLACEMENT,
      kind: "grading-retry",
      navigationTaskId: TASK_ID,
      status: jobReads >= 2 ? "succeeded" : "running",
      trialIds: [],
      liveTrialIds: [],
    };
  });

  await userEvent.click(await screen.findByRole("button", { name: "Retry grading" }));
  expect(await screen.findByText("retrying grading")).toBeInTheDocument();
  await vi.waitFor(() => expect(jobReads).toBe(1));
  await act(async () => { await vi.advanceTimersByTimeAsync(120_000); });
  expect(jobReads).toBe(1);

  // No user action and no reload between "retrying" and "succeeded": only
  // the replacement job's change event can produce this transition.
  await act(async () => { emitChange([`job:${REPLACEMENT}`]); });
  expect(await screen.findByText("grading retry succeeded")).toBeInTheDocument();
  // The retry action stays available beside the terminal chip.
  expect(await screen.findByRole("button", { name: "Retry grading" })).toBeEnabled();
  expect(jobReads).toBe(2);
  // No timed re-read. The retry state is read to learn of the replacement and again once it
  // lands; the page's own trial read is refreshed with each, and may be read twice on landing.
  expect(detailReadsAfterTrigger).toBe(2);
  expect(pageReadsAfterTrigger).toBeGreaterThanOrEqual(2);
  expect(pageReadsAfterTrigger).toBeLessThanOrEqual(3);
});

it("workbench hides grading retry while the source job is still running, shows it once terminal (round 3 finding 1)", async () => {
  // A trial can be retained before its own job finishes (the terminal-refetch
  // fixture above uses exactly this state). retryTrialGrading only refuses
  // an already-active REPLACEMENT job, not a still-running source job, so
  // offering retry here would queue a second grader against the first —
  // duplicate judge spend racing the first grade's own outcome.
  const { client, fetchJob } = await renderActiveWorkbench({
    job: { status: "running", trialIds: [TRIAL_ID], liveTrialIds: [] },
    retryState: {
      ...TRIAL_DETAIL,
      grading_retryable: true,
      grading_retry_reason: null,
      grading_retry_job_id: null,
    },
  });

  // Outputs has no such hazard: a retained trial's collected files are
  // readable regardless of whether the source job has finished yet.
  await screen.findByRole("tab", { name: "Outputs" });
  // A gated (unmounted) control and one still awaiting its first fetch look
  // identical (both render nothing) — flush every pending mocked fetch/parse
  // so an ungated control's "Retry grading" would have had time to commit.
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
  });
  expect(
    screen.queryByRole("button", { name: "Retry grading" }),
  ).not.toBeInTheDocument();
  expect(screen.queryByText(/retrying|grading retry/)).not.toBeInTheDocument();

  fetchJob.mockResolvedValue({
    ...JOB,
    status: "succeeded",
    trialIds: [TRIAL_ID],
    liveTrialIds: [],
  });
  await act(async () => {
    await client.refetchQueries({ queryKey: queryKeys.job(JOB_ID, "dev-contributor") });
  });

  expect(
    await screen.findByRole("button", { name: "Retry grading" }),
  ).toBeInTheDocument();
});

it("workbench names the empty state for an archive with no member to list (round 3 finding 2)", async () => {
  const user = userEvent.setup();
  await renderActiveWorkbench({
    fetchImpl: async (input) => {
      const url = String(input);
      if (url.endsWith("/artifacts")) {
        // An archive holding only folders or unsafe names lists no member.
        return Response.json([archiveRow([])]);
      }
      return Response.json(RETRY_STATE_UNAVAILABLE);
    },
  });

  await user.click(await screen.findByRole("tab", { name: "Outputs" }));

  expect(
    await screen.findByText("This run left no retained outputs."),
  ).toBeInTheDocument();
});

it("keeps the sandbox stage visible once a trial replaces the pending panel (PR 523)", async () => {
  await renderActiveWorkbench({
    job: { status: "running", stage: "grading", trialIds: [TRIAL_ID], liveTrialIds: [] },
    fetchImpl: async (input) =>
      String(input).endsWith("/artifacts")
        ? Response.json([archiveRow(DEFAULT_ARCHIVE_MEMBERS)])
        : Response.json(RETRY_STATE_UNAVAILABLE),
  });

  expect(await screen.findByRole("tab", { name: "Outputs" })).toBeInTheDocument();
  expect(screen.getByTitle("sandbox stage")).toHaveTextContent("grading");
});

it.each([
  ["succeeded", true],
  ["running", false],
] as const)("offers SE analyze on a %s exact run (CI review, PR 819)", async (status, offered) => {
  vi.spyOn(analysesApi, "fetchAnalyses").mockResolvedValue([]);
  vi.spyOn(analysesApi, "fetchAnalysisLaunchOptions").mockResolvedValue({
    plugin: "run-analysis",
    version: "0.3.0",
    targets: ["round", "run_group", "jobs"],
    refusal: null,
  });
  await renderActiveWorkbench({ job: { status } });

  if (offered) {
    expect(await screen.findByRole("button", { name: "SE analyze" })).toBeEnabled();
    expect(analysesApi.fetchAnalyses).toHaveBeenCalledWith({ kind: "jobs", jobIds: [JOB_ID] }, expect.anything());
  } else {
    expect(screen.queryByRole("button", { name: "SE analyze" })).toBeNull();
  }
});

/** Return stub artifact and run-folder listings distinguishing default and `phase=agent` requests. */
async function agentPhaseFilesFetch(input: RequestInfo | URL): Promise<Response> {
  const url = new URL(String(input), "http://test");
  if (url.pathname.endsWith("/artifacts")) {
    return Response.json([archiveRow(DEFAULT_ARCHIVE_MEMBERS)]);
  }
  if (url.pathname.endsWith("/files")) {
    const path =
      url.searchParams.get("phase") === "agent"
        ? "image-build-environment.jsonl"
        : "result.json";
    return Response.json({
      files: [
        {
          path,
          media_type: "application/json",
          size_bytes: 512,
          modified_at: null,
          previewable: true,
          downloadable: true,
        },
      ],
      truncated: false,
      directories: [],
    });
  }
  return Response.json(RETRY_STATE_UNAVAILABLE);
}

/** Render the workbench Outputs tab for a transcript fixture and assert agent-phase folder visibility and fetch behavior. */
async function assertAgentPhaseFolderGating(
  transcript: Partial<Transcript>,
  offered: boolean,
): Promise<void> {
  const user = userEvent.setup();
  const { fetchTranscript } = await renderActiveWorkbench({
    transcript,
    fetchImpl: agentPhaseFilesFetch,
  });

  await waitFor(() => expect(fetchTranscript).toHaveBeenCalled());
  await fetchTranscript.mock.results[0]?.value;
  await user.click(await screen.findByRole("tab", { name: "Outputs" }));
  expect(await screen.findByRole("heading", { name: "run folder" })).toBeInTheDocument();

  if (offered) {
    expect(await screen.findByRole("heading", { name: "agent phase folder" })).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "show agent phase folder" }));
    expect(
      await screen.findByRole("button", { name: "image-build-environment.jsonl" }),
    ).toBeInTheDocument();
  } else {
    expect(screen.queryByRole("heading", { name: "agent phase folder" })).toBeNull();
  }
}

it.each([
  [{ canAnalyze: true, agentPhaseFolder: true }, true],
  [{ canAnalyze: true, agentPhaseFolder: false }, false],
  [{ canAnalyze: false, agentPhaseFolder: true }, false],
] as const)(
  "workbench Outputs tab offers the agent phase folder only when shouldOfferAgentPhaseFolder holds (#2281)",
  assertAgentPhaseFolderGating,
);

/** A signed-in contributor who did not launch the fixture run. */
const TEAMMATE: Identity = {
  userId: "dev-teammate",
  displayName: "Dev Teammate",
  role: "contributor",
  canReview: false,
};

/** An admin: the second role the private run folder is served to. */
const ADMIN: Identity = {
  userId: "dev-admin",
  displayName: "Dev Admin",
  role: "admin",
  canReview: true,
};

/** Every URL the page fetched, in order, while answering from *respond*. */
function recordingFetch(respond: (input: RequestInfo | URL, init?: RequestInit) => Promise<Response>) {
  const urls: string[] = [];
  /** Record the URL of every read the page makes, then answer from *respond*. */
  const impl = async (input: RequestInfo | URL, init?: RequestInit) => {
    urls.push(String(input));
    return respond(input, init);
  };
  return { urls, impl };
}

/** The run-folder reads the page made: the private tree, root or one directory. */
function runFolderReads(urls: readonly string[], trialId = TRIAL_ID): string[] {
  return urls.filter((url) => url.includes(`/trials/${trialId}/files`));
}

it("shows a shared run's outputs to a viewer who did not launch it, and reads no run folder", /** STA-876: the tab must not request the submitter's private tree. */ async () => {
  const user = userEvent.setup();
  const { urls, impl } = recordingFetch(defaultFetchImpl({ ...TRIAL_DETAIL, redacted: true, submitted_by: null }));
  await renderActiveWorkbench({ identity: TEAMMATE, fetchImpl: impl });

  await user.click(await screen.findByRole("tab", { name: "Outputs" }));
  await user.click(await screen.findByRole("button", { name: /show 2 outputs/i }));
  expect(screen.getByRole("button", { name: "app/answer.md" })).toBeInTheDocument();
  expect(runFolderReads(urls), "an ineligible viewer must not read the private folder").toEqual([]);
  expect(screen.queryByRole("heading", { name: "run folder" })).toBeNull();
});

it("keeps the empty-outputs state for a viewer who did not launch the run, with no run-folder read", /** STA-876: a denied folder is not drawn as an empty one. */ async () => {
  const shared = defaultFetchImpl({ ...TRIAL_DETAIL, redacted: true, submitted_by: null });
  const { urls, impl } = recordingFetch(/** Answer the outputs listing with no outputs. */ async (input) =>
    String(input).endsWith("/artifacts") ? Response.json([]) : shared(input));
  await renderActiveWorkbench({ identity: TEAMMATE, fetchImpl: impl });

  const user = userEvent.setup();
  await user.click(await screen.findByRole("tab", { name: "Outputs" }));
  expect(await screen.findByText("This run left no retained outputs.")).toBeVisible();
  expect(runFolderReads(urls)).toEqual([]);
  expect(screen.queryByText("This run left no retained files.")).toBeNull();
});

it.each([
  ["the run's submitter", undefined],
  ["an admin", ADMIN],
] as const)("offers the private run folder to %s", /** STA-876: ordinary and authorized access is unchanged. */ async (_who, identity) => {
  const user = userEvent.setup();
  const { urls, impl } = recordingFetch(defaultFetchImpl());
  await renderActiveWorkbench({ identity, fetchImpl: impl });

  await user.click(await screen.findByRole("tab", { name: "Outputs" }));
  expect(await screen.findByRole("heading", { name: "run folder" })).toBeInTheDocument();
  await waitFor(() =>
    expect(runFolderReads(urls).filter((url) => url.includes("directory="))).toHaveLength(1),
  );
  // One page read without the regrade fields, and one for Retry grading with them.
  expect(urls.filter((url) => url.split("?")[0].endsWith(`/trials/${TRIAL_ID}`)).sort()).toEqual(
    [`/api/ge/trials/${TRIAL_ID}`, `/api/ge/trials/${TRIAL_ID}?grading_actions=false`]);
});

it("offers the run folder to its submitter on a retained trial before the run ends", /** STA-876: Outputs opens as soon as the trial is retained, so an unfinished run keeps its folder. */ async () => {
  const user = userEvent.setup();
  const { urls, impl } = recordingFetch(defaultFetchImpl({ ...TRIAL_DETAIL, finished_at: null, can_analyze: false }));
  await renderActiveWorkbench({
    job: { status: "running", stage: "grading", trialIds: [TRIAL_ID], liveTrialIds: [] },
    transcript: { status: "running" },
    fetchImpl: impl,
  });

  await user.click(await screen.findByRole("tab", { name: "Outputs" }));
  expect(await screen.findByRole("heading", { name: "run folder" })).toBeInTheDocument();
  await waitFor(() =>
    expect(runFolderReads(urls).filter((url) => url.includes("directory="))).toHaveLength(1),
  );
});

it.each(["missing", "denied"] as const)("keeps public artifacts visible when the admin's trial detail is %s", /** Check the two detail response shapes without changing the artifact response. */ async (detail) => {
  const user = userEvent.setup();
  const respond = defaultFetchImpl(LEGACY_TRIAL_DETAIL);
  const { urls, impl } = recordingFetch(/** Refuse only the trial detail in the denied case. */ async (input) => {
    if (detail === "denied" && String(input).split("?")[0].endsWith(`/trials/${TRIAL_ID}`)) {
      return Response.json({ detail: `no trial ${TRIAL_ID}` }, { status: 404 });
    }
    return respond(input);
  });
  const { client } = await renderActiveWorkbench({ identity: ADMIN, fetchImpl: impl });

  const { queryKey } = trialDetailQuery(TRIAL_ID, ADMIN.userId);
  await waitFor(() => expect(client.getQueryState(queryKey)?.status).toBe(detail === "denied" ? "error" : "success"));
  await user.click(await screen.findByRole("tab", { name: "Outputs" }));
  await user.click(await screen.findByRole("button", { name: /show 2 outputs/i }));
  expect(screen.getByRole("button", { name: "app/answer.md" })).toBeVisible();
  expect(runFolderReads(urls)).toEqual([]);
  expect(screen.queryByRole("heading", { name: "run folder" })).not.toBeInTheDocument();
});

it("shows only the public empty state when an admin's readable job lists a private trial", /** Model the API's evidence refusal for detail and artifacts. */ async () => {
  const user = userEvent.setup();
  const { urls, impl } = recordingFetch(/** Refuse retained trial reads for this admin. */ async () =>
    Response.json({ detail: `no trial ${TRIAL_ID}` }, { status: 404 }));
  const { client } = await renderActiveWorkbench({ identity: ADMIN, fetchImpl: impl });

  const { queryKey } = trialDetailQuery(TRIAL_ID, ADMIN.userId);
  await waitFor(() => expect(client.getQueryState(queryKey)?.status).toBe("error"));
  await user.click(await screen.findByRole("tab", { name: "Outputs" }));
  expect(await screen.findByText("This run left no retained outputs.")).toBeVisible();
  expect(screen.queryByText("This run left no retained files.")).not.toBeInTheDocument();
  expect(urls.some((url) => url.endsWith(`/trials/${TRIAL_ID}/artifacts`))).toBe(true);
  expect(runFolderReads(urls)).toEqual([]);
});

it("uses the regraded trial's access when the viewer did not submit the job", /** Preserve access to the authorized trial and its agent-phase tree. */ async () => {
  const user = userEvent.setup();
  const { urls, impl } = recordingFetch(defaultFetchImpl({ ...TRIAL_DETAIL, can_analyze: true, agent_phase_folder: true }));
  await renderActiveWorkbench({
    job: { submittedBy: TEAMMATE.userId },
    transcript: { canAnalyze: true, agentPhaseFolder: true },
    fetchImpl: impl,
  });

  await user.click(await screen.findByRole("tab", { name: "Outputs" }));
  expect(await screen.findByRole("heading", { name: "run folder" })).toBeVisible();
  await user.click(await screen.findByRole("button", { name: "show agent phase folder" }));
  expect(await screen.findByRole("button", { name: "image-build-environment.jsonl" })).toBeVisible();
  expect(runFolderReads(urls)).toHaveLength(2);
});

it("waits for the next retained trial's detail while the previous trial is cached", /** Change the trial on the same job while the detail response is pending. */ async () => {
  const user = userEvent.setup();
  const nextTrial = "de0e2380-c526-4dba-bc9c-f2e7571c684b";
  const pendingDetail = Promise.withResolvers<Response>();
  const respond = defaultFetchImpl({ ...TRIAL_DETAIL, can_analyze: true, agent_phase_folder: true });
  const { urls, impl } = recordingFetch(/** Hold only the new trial's detail. */ async (input) =>
    String(input).endsWith(`/trials/${nextTrial}?grading_actions=false`) ? pendingDetail.promise : respond(input));
  const { client, fetchJob } = await renderActiveWorkbench({
    identity: ADMIN,
    transcript: { canAnalyze: true, agentPhaseFolder: true },
    gcTime: Infinity,
    fetchImpl: impl,
  });
  await user.click(await screen.findByRole("tab", { name: "Outputs" }));
  expect(await screen.findByRole("heading", { name: "agent phase folder" })).toBeVisible();

  fetchJob.mockResolvedValue({ ...JOB, trialIds: [nextTrial] });
  await act(async () => { await client.refetchQueries({ queryKey: queryKeys.job(JOB_ID, ADMIN.userId) }); });
  await waitFor(() => expect(urls).toContain(`/api/ge/trials/${nextTrial}/artifacts`));
  expect(await screen.findByRole("button", { name: /show 2 outputs/i })).toBeVisible();
  expect(client.getQueryData(trialDetailQuery(TRIAL_ID, ADMIN.userId).queryKey)).toMatchObject({ redacted: false });
  expect(runFolderReads(urls, nextTrial)).toEqual([]);
  expect(screen.queryAllByRole("heading", { name: /folder$/ })).toHaveLength(0);

  pendingDetail.resolve(Response.json({ ...TRIAL_DETAIL, trial_id: nextTrial }));
  expect(await screen.findByRole("heading", { name: "run folder" })).toBeVisible();
  expect(screen.queryByRole("heading", { name: "agent phase folder" })).not.toBeInTheDocument();
});

it("removes the folder after the same trial's cached detail is denied on refresh", /** Keep cached data in the test client to exercise query status as well as data. */ async () => {
  const user = userEvent.setup();
  let denied = false;
  const respond = defaultFetchImpl({ ...TRIAL_DETAIL, can_analyze: true, agent_phase_folder: true });
  const { urls, impl } = recordingFetch(/** Change the response only for the existing detail endpoint. */ async (input) =>
    denied && String(input).split("?")[0].endsWith(`/trials/${TRIAL_ID}`)
      ? Response.json({ detail: `no trial ${TRIAL_ID}` }, { status: 404 })
      : respond(input));
  const { client } = await renderActiveWorkbench({
    identity: ADMIN, transcript: { canAnalyze: true, agentPhaseFolder: true }, fetchImpl: impl,
  });
  await user.click(await screen.findByRole("tab", { name: "Outputs" }));
  expect(await screen.findByRole("heading", { name: "agent phase folder" })).toBeVisible();
  expect(runFolderReads(urls)).toHaveLength(1);

  denied = true;
  const { queryKey } = trialDetailQuery(TRIAL_ID, ADMIN.userId);
  await act(async () => { await client.refetchQueries({ queryKey }); });
  expect(client.getQueryState(queryKey)).toMatchObject({ status: "error", data: { redacted: false } });
  await waitFor(() => expect(screen.queryAllByRole("heading", { name: /folder$/ })).toHaveLength(0));
  expect(screen.getByRole("button", { name: /show 2 outputs/i })).toBeVisible();
  expect(runFolderReads(urls)).toHaveLength(1);
});

it("does not reuse a different viewer's detail for the same retained trial", /** Switch viewers while the first one's authorization is still cached. */ async () => {
  const user = userEvent.setup();
  const pendingDetail = Promise.withResolvers<Response>();
  const otherAdmin = { ...ADMIN, userId: "other-admin" };
  let switched = false;
  const respond = defaultFetchImpl();
  const { urls, impl } = recordingFetch(/** Hold the detail response for the second viewer. */ async (input) =>
    switched && String(input).endsWith(`/trials/${TRIAL_ID}?grading_actions=false`) ? pendingDetail.promise : respond(input));
  const { client, changeViewer } = await renderActiveWorkbench({ identity: ADMIN, gcTime: Infinity, fetchImpl: impl });
  await user.click(await screen.findByRole("tab", { name: "Outputs" }));
  expect(await screen.findByRole("heading", { name: "run folder" })).toBeVisible();
  expect(runFolderReads(urls)).toHaveLength(1);

  switched = true;
  changeViewer(otherAdmin);
  await user.click(await screen.findByRole("tab", { name: "Outputs" }));
  expect(await screen.findByRole("button", { name: /show 2 outputs/i })).toBeVisible();
  expect(client.getQueryData(trialDetailQuery(TRIAL_ID, ADMIN.userId).queryKey)).toMatchObject({ redacted: false });
  const { queryKey } = trialDetailQuery(TRIAL_ID, otherAdmin.userId);
  expect(client.getQueryState(queryKey)?.status).toBe("pending");
  expect(runFolderReads(urls)).toHaveLength(1);

  pendingDetail.resolve(Response.json({ detail: `no trial ${TRIAL_ID}` }, { status: 404 }));
  await waitFor(() => expect(client.getQueryState(queryKey)?.status).toBe("error"));
  expect(screen.queryAllByRole("heading", { name: /folder$/ })).toHaveLength(0);
  expect(runFolderReads(urls)).toHaveLength(1);
});

/** A live reference whose stream sends the run's state, then one update of its log. */
function liveLogStream(streamRef: string): typeof trialStream.streamTrial {
  const publish = liveStatePublisher(streamRef);
  return async (reference, onEvent) => {
    const open = publish(reference, onEvent);
    void onEvent({ type: "step", id: 1, data: { step_id: 1, source: "agent", message: "10:00:01  planner  says  Start.\n" } });
    return open;
  };
}

it("opens a running run on the log its task names, with the page's Cancel beside it", async () => {
  const user = userEvent.setup();
  const ref = `${JOB_ID}:hello__abc1234`;
  const cancel = vi.spyOn(api, "cancelRun").mockReturnValue(new Promise(() => undefined));
  await renderActiveWorkbench({
    task: { liveLog: "agent/team.log" },
    job: { status: "running", trialIds: [], liveTrialIds: [ref] },
    streamImpl: liveLogStream(ref),
  });

  expect(screen.getByRole("tab", { name: "Live log" })).toHaveAttribute("aria-selected", "true");
  const log = screen.getByRole("region", { name: "Live log" });
  await waitFor(() => expect(log).toHaveTextContent("planner says Start."));
  expect(trialStream.streamTrial, "the page opens no stream beside the tab's own").toHaveBeenCalledOnce();

  await user.click(within(log).getByRole("button", { name: "Cancel" }));
  expect(cancel.mock.calls[0]?.[0]).toBe(JOB_ID);
  await waitFor(() => {
    const controls = screen.getAllByRole("button", { name: "Cancelling…" });
    expect(controls).toHaveLength(2);
    controls.forEach((control) => expect(control).toBeDisabled());
  });
});

it("loads a running run's log only while its tab is open, whole again after coming back", async () => {
  const user = userEvent.setup();
  const ref = `${JOB_ID}:hello__abc1234`;
  const signals: (AbortSignal | undefined)[] = [];
  const cursors: (number | undefined)[] = [];
  const open = liveLogStream(ref);
  await renderActiveWorkbench({
    task: { liveLog: "agent/team.log" },
    job: { status: "running", trialIds: [], liveTrialIds: [ref] },
    streamImpl: (reference, onEvent, signal, cursor) => {
      signals.push(signal);
      cursors.push(cursor);
      return open(reference, onEvent);
    },
  });
  const openStreams = () => signals.filter((signal) => !signal?.aborted).length;
  await waitFor(() => expect(screen.getByTestId("live-log-text")).toHaveTextContent("planner says Start."));
  expect(openStreams()).toBe(1);

  for (const tab of ["Transcript", "Logs"]) {
    await user.click(screen.getByRole("tab", { name: tab }));
    expect(openStreams(), `no log loads behind ${tab}`).toBe(0);
  }
  expect(signals).toHaveLength(1);
  expect(screen.queryByText("unknown agent")).toBeNull();
  expect(screen.queryByText("unknown model")).toBeNull();

  await user.click(screen.getByRole("tab", { name: "Live log" }));
  await waitFor(() => expect(screen.getByTestId("live-log-text").textContent).toBe("10:00:01  planner  says  Start."));
  expect(openStreams()).toBe(1);
  expect(cursors, "each opening reads from the first line").toEqual([undefined, undefined]);
});

it.each(["cancelled", "failed"] as const)(
  "opens a %s run that stored no trial on its log", async (status) => {
    const ref = `${JOB_ID}:hello__abc1234`;
    await renderActiveWorkbench({
      task: { liveLog: "agent/team.log" },
      job: { status, trialIds: [], liveTrialIds: [ref] },
      streamImpl: liveLogStream(ref),
    });

    expect(screen.getByRole("tab", { name: "Combined log" })).toHaveAttribute("aria-selected", "true");
    await waitFor(() => expect(screen.getByTestId("live-log-text")).toHaveTextContent("planner says Start."));
    expect(trialStream.streamTrial).toHaveBeenCalledOnce();
  },
);

it.each([
  ["succeeded", "at the newest line", 800, 1000],
  ["succeeded", "scrolled up", 300, 300],
  ["failed", "at the newest line", 800, 1000],
  ["failed", "scrolled up", 300, 300],
] as const)("keeps the log and the place of a reader when the run has %s, %s", async (status, _place, scrolledTo, staysAt) => {
  vi.spyOn(HTMLElement.prototype, "scrollHeight", "get").mockReturnValue(1000);
  vi.spyOn(HTMLElement.prototype, "clientHeight", "get").mockReturnValue(200);
  const ref = `${JOB_ID}:hello__abc1234`;
  const open = liveLogStream(ref);
  let send: Parameters<typeof trialStream.streamTrial>[1] | undefined;
  const { fetchJob } = await renderActiveWorkbench({
    task: { liveLog: "agent/team.log" },
    job: { status: "running", trialIds: [], liveTrialIds: [ref] },
    streamImpl: (reference, onEvent) => {
      send ??= onEvent;
      return reference === ref ? open(reference, onEvent) : new Promise(() => undefined);
    },
  });
  await waitFor(() => expect(screen.getByTestId("live-log-text")).toHaveTextContent("planner says Start."));
  const box = screen.getByTestId("live-log-text");
  /** Put the reader's view at *top*, as a scroll does. */
  const scroll = (top: number) => act(() => { box.scrollTop = top; box.dispatchEvent(new Event("scroll", { bubbles: true })); });
  scroll(scrolledTo);

  // The trial is stored while the job still runs; the job's own end comes after it.
  for (const next of ["running", status] as const) {
    fetchJob.mockResolvedValue({ ...JOB, status: next, trialIds: [TRIAL_ID], liveTrialIds: [] });
    await act(async () => { emitChange([`job:${JOB_ID}`]); });
    await screen.findByRole("tab", { name: "Outputs" });
  }
  await waitFor(() => expect(screen.queryByRole("button", { name: "Cancel" })).toBeNull());
  expect(screen.getByRole("tab", { name: "Combined log" })).toHaveAttribute("aria-selected", "true");
  expect(screen.getByTestId("live-log-text"), "the same box, never drawn anew").toBe(box);
  expect(box).toHaveTextContent("planner says Start.");
  expect(trialStream.streamTrial, "the log is not read a second time").toHaveBeenCalledOnce();

  scroll(scrolledTo);
  await act(async () => {
    await send!({ type: "step", id: 2, data: { step_id: 2, source: "agent", message: "10:00:02  planner  says  Done.\n" } });
  });
  await waitFor(() => expect(box).toHaveTextContent("planner says Done."));
  expect(box.scrollTop).toBe(staysAt);
});

it("still moves a reader on Transcript to Logs when the run fails", async () => {
  const user = userEvent.setup();
  const ref = `${JOB_ID}:hello__abc1234`;
  const { fetchJob } = await renderActiveWorkbench({
    task: { liveLog: "agent/team.log" },
    job: { status: "running", trialIds: [], liveTrialIds: [ref] },
    streamImpl: liveLogStream(ref),
  });
  await user.click(screen.getByRole("tab", { name: "Transcript" }));
  fetchJob.mockResolvedValue({ ...JOB, status: "failed", trialIds: [TRIAL_ID], liveTrialIds: [] });
  await act(async () => { emitChange([`job:${JOB_ID}`]); });
  await waitFor(() => expect(screen.getByRole("tab", { name: "Logs" })).toHaveAttribute("aria-selected", "true"));
});

it("moves a reader on Live log to Logs when the run fails before its log has a line", async () => {
  const ref = `${JOB_ID}:hello__abc1234`;
  const { fetchJob } = await renderActiveWorkbench({
    task: { liveLog: "agent/team.log" },
    job: { status: "running", trialIds: [], liveTrialIds: [ref] },
    streamImpl: liveStatePublisher(ref),
  });
  expect(await screen.findByText("Waiting for the first lines.")).toBeVisible();
  fetchJob.mockResolvedValue({ ...JOB, status: "failed", trialIds: [], liveTrialIds: [ref] });
  await act(async () => { emitChange([`job:${JOB_ID}`]); });
  await waitFor(() => expect(screen.getByRole("tab", { name: "Logs" })).toHaveAttribute("aria-selected", "true"));
});

it("opens another run of the task fresh, not on the log of the run before it", async () => {
  const ref = `${JOB_ID}:hello__abc1234`;
  const { fetchJob, changeJob } = await renderActiveWorkbench({
    task: { liveLog: "agent/team.log" },
    job: { status: "running", trialIds: [], liveTrialIds: [ref] },
    streamImpl: liveLogStream(ref),
  });
  await waitFor(() => expect(screen.getByTestId("live-log-text")).toHaveTextContent("planner says Start."));

  const other = { ...JOB, id: "0b5a2f0e-6a0c-4c53-9a39-0d2f6f3f7f11" };
  fetchJob.mockResolvedValue(other);
  act(() => changeJob(other));
  expect(screen.getByRole("tab", { name: "Combined log" })).toHaveAttribute("aria-selected", "true");
  await waitFor(() => expect(vi.mocked(trialStream.streamTrial).mock.calls.map(([reference]) => reference)).toEqual([ref, TRIAL_ID]));
});

it("still says on Transcript why a run that stored no trial failed", async () => {
  const user = userEvent.setup();
  const ref = `${JOB_ID}:hello__abc1234`;
  await renderActiveWorkbench({
    task: { liveLog: "agent/team.log" },
    job: { status: "failed", trialIds: [], liveTrialIds: [ref], lastError: "The machine stopped before the run ended." },
    streamImpl: liveLogStream(ref),
  });

  await user.click(screen.getByRole("tab", { name: "Transcript" }));
  expect(screen.getByRole("alert")).toHaveTextContent("The machine stopped before the run ended.");
});

it("leaves the page as it was for a task that names no log", async () => {
  const user = userEvent.setup();
  const ref = `${JOB_ID}:hello__abc1234`;
  await renderActiveWorkbench({
    task: { liveLog: null },
    job: { status: "running", trialIds: [], liveTrialIds: [ref] },
    streamImpl: liveLogStream(ref),
  });

  expect(screen.queryByRole("tab", { name: "Live log" })).toBeNull();
  expect(screen.getByRole("tab", { name: "Transcript" })).toHaveAttribute("aria-selected", "true");
  expect(screen.getAllByRole("button", { name: "Cancel" })).toHaveLength(1);

  expect(await screen.findByText(/planner says Start\./)).toBeVisible();
  await user.click(screen.getByRole("tab", { name: "Logs" }));
  expect(trialStream.streamTrial).toHaveBeenCalledOnce();
  expect(vi.mocked(trialStream.streamTrial).mock.calls[0]?.[2]?.aborted, "its transcript goes on behind Logs").toBe(false);
});

it.each(["succeeded", "failed"] as const)("opens a %s run on the log it stored, also on a reload", async (status) => {
  const row = { name: "live/combined.log", kind: "task-log", mediaType: "text/plain", sizeBytes: 40, modifiedAt: null, truncated: false } as const;
  vi.spyOn(trialStream, "fetchTrialTraces").mockResolvedValue([row]);
  vi.spyOn(trialStream, "fetchTrialTrace").mockResolvedValue({ ...row, text: "10:00:01  planner  says  Stored.\n" });
  const streamImpl = vi.fn(liveLogStream(TRIAL_ID));
  await renderActiveWorkbench({ task: { liveLog: "live/combined.log" }, job: { status }, streamImpl });

  expect(screen.getByRole("tab", { name: "Combined log" })).toHaveAttribute("aria-selected", "true");
  expect(screen.queryByRole("tab", { name: "Live log" })).toBeNull();
  const log = screen.getByRole("region", { name: "Combined log" });
  await waitFor(() => expect(screen.getByTestId("live-log-text")).toHaveTextContent("planner says Stored."));
  expect(within(log).queryByRole("button", { name: "Cancel" })).toBeNull();
  expect(streamImpl).not.toHaveBeenCalled();
});

/** A regrade's log is the graded run's, which another version of the task may have named (ADR-0097). */
it.each(["succeeded", "failed"] as const)("opens a %s regrade on the graded run's log though its own version names none", async (status) => {
  const row = { name: "live/combined.log", kind: "task-log", mediaType: "text/plain", sizeBytes: 40, modifiedAt: null, truncated: false } as const;
  vi.spyOn(trialStream, "fetchTrialTraces").mockResolvedValue([row]);
  vi.spyOn(trialStream, "fetchTrialTrace").mockResolvedValue({ ...row, text: "10:00:01  planner  says  Graded.\n" });
  await renderActiveWorkbench({ task: { liveLog: null }, job: { status, retryOfTrialId: GRADED_TRIAL_ID } });

  await waitFor(() => expect(screen.getByRole("tab", { name: "Combined log" })).toHaveAttribute("aria-selected", "true"));
  await waitFor(() => expect(screen.getByTestId("live-log-text")).toHaveTextContent("planner says Graded."));
});

it("opens the graded run's stored combined log after a watched same-version regrade finishes with an empty stream", async () => {
  const ref = `${JOB_ID}:hello__abc1234`;
  const row = { name: "live/combined.log", kind: "task-log", mediaType: "text/plain", sizeBytes: 40, modifiedAt: null, truncated: false } as const;
  vi.spyOn(trialStream, "fetchTrialTraces").mockResolvedValue([row]);
  vi.spyOn(trialStream, "fetchTrialTrace").mockResolvedValue({ ...row, text: "10:00:01  planner  says  Graded.\n" });
  const streamImpl = vi.fn<typeof trialStream.streamTrial>(async (_reference, onEvent) => {
    await onEvent({ type: "complete", data: { state: "complete", trial_id: ref, trajectory: { schema_version: "ATIF-v1.7", agent: { name: "x" }, steps: [] } } } as unknown as Parameters<typeof onEvent>[0]);
  });
  const { fetchJob, changeJob } = await renderActiveWorkbench({
    task: { liveLog: "live/combined.log" },
    job: { status: "running", retryOfTrialId: GRADED_TRIAL_ID, trialIds: [], liveTrialIds: [ref] },
    streamImpl,
  });

  expect(screen.getByRole("tab", { name: "Live log" })).toHaveAttribute("aria-selected", "true");
  fetchJob.mockResolvedValue({ ...JOB, status: "succeeded", retryOfTrialId: GRADED_TRIAL_ID, trialIds: [], liveTrialIds: [ref] });
  await act(async () => { emitChange([`job:${JOB_ID}`]); });
  await waitFor(() => expect(screen.getByRole("tab", { name: "Transcript" })).toHaveAttribute("aria-selected", "true"));

  const landed = { ...JOB, status: "succeeded" as const, retryOfTrialId: GRADED_TRIAL_ID, trialIds: [TRIAL_ID], liveTrialIds: [ref] };
  fetchJob.mockResolvedValue(landed);
  act(() => changeJob(landed));
  await waitFor(() => expect(screen.getByRole("tab", { name: "Combined log" })).toHaveAttribute("aria-selected", "true"));
  await waitFor(() => expect(screen.getByTestId("live-log-text")).toHaveTextContent("planner says Graded."));
});

it("loads the graded run's stored combined log when a watched regrade ends with its trial id ready", async () => {
  const ref = `${JOB_ID}:hello__abc1234`;
  const row = { name: "live/combined.log", kind: "task-log", mediaType: "text/plain", sizeBytes: 40, modifiedAt: null, truncated: false } as const;
  vi.spyOn(trialStream, "fetchTrialTraces").mockResolvedValue([row]);
  vi.spyOn(trialStream, "fetchTrialTrace").mockResolvedValue({ ...row, text: "10:00:01  planner  says  Graded.\n" });
  const streamImpl = vi.fn<typeof trialStream.streamTrial>(async (_reference, onEvent) => {
    await onEvent({ type: "complete", data: { state: "complete", trial_id: ref, trajectory: { schema_version: "ATIF-v1.7", agent: { name: "x" }, steps: [] } } } as unknown as Parameters<typeof onEvent>[0]);
  });
  const { fetchJob } = await renderActiveWorkbench({
    task: { liveLog: "live/combined.log" },
    job: { status: "running", retryOfTrialId: GRADED_TRIAL_ID, trialIds: [], liveTrialIds: [ref] },
    streamImpl,
  });

  fetchJob.mockResolvedValue({ ...JOB, status: "succeeded", retryOfTrialId: GRADED_TRIAL_ID, trialIds: [TRIAL_ID], liveTrialIds: [ref] });
  await act(async () => { emitChange([`job:${JOB_ID}`]); });
  await waitFor(() => expect(screen.getByRole("tab", { name: "Combined log" })).toHaveAttribute("aria-selected", "true"));
  await waitFor(() => expect(screen.getByTestId("live-log-text")).toHaveTextContent("planner says Graded."));
});

it.each([["succeeded", "Transcript"], ["failed", "Logs"]] as const)(
  "has no log tab on a %s regrade whose graded run stored none, whatever its own version names", async (status, opensOn) => {
    vi.spyOn(trialStream, "fetchTrialTraces").mockResolvedValue([]);
    await renderActiveWorkbench({ task: { liveLog: "live/combined.log" }, job: { status, retryOfTrialId: GRADED_TRIAL_ID } });

    await waitFor(() => expect(screen.queryByRole("tab", { name: "Combined log" })).toBeNull());
    expect(screen.getByRole("tab", { name: opensOn })).toHaveAttribute("aria-selected", "true");
  },
);

it("says that a regrade's file list could not be read though its own version names no log, and reads the log on Retry", async () => {
  const user = userEvent.setup();
  const row = { name: "live/combined.log", kind: "task-log", mediaType: "text/plain", sizeBytes: 40, modifiedAt: null, truncated: false } as const;
  const list = vi.spyOn(trialStream, "fetchTrialTraces").mockRejectedValue(new Error("HTTP 503"));
  vi.spyOn(trialStream, "fetchTrialTrace").mockResolvedValue({ ...row, text: "10:00:01  planner  says  Graded.\n" });
  await renderActiveWorkbench({ task: { liveLog: null }, job: { status: "succeeded", retryOfTrialId: GRADED_TRIAL_ID } });

  expect(await screen.findByText(/Could not load the log: HTTP 503/)).toBeVisible();
  await act(async () => { await new Promise((resolve) => setTimeout(resolve, 50)); });
  expect(screen.getByText(/Could not load the log: HTTP 503/)).toBeVisible();
  // One read for the page and one as the tab opens: a list that keeps failing is not read in a loop.
  expect(list.mock.calls.length).toBeLessThanOrEqual(2);
  list.mockResolvedValue([row]);
  await user.click(screen.getByRole("button", { name: "Retry" }));
  await waitFor(() => expect(screen.getByTestId("live-log-text")).toHaveTextContent("planner says Graded."));
});

it.each([["succeeded", "complete", "Transcript"], ["failed", "failed", "Logs"]] as const)(
  "opens a %s run whose log has no line on another tab, and lets the reader open the log", async (status, ends, opensOn) => {
    const user = userEvent.setup();
    vi.spyOn(trialStream, "fetchTrialTraces").mockResolvedValue([]);
    const streamImpl = vi.fn<typeof trialStream.streamTrial>(async (_reference, onEvent) => {
      await onEvent({ type: ends, data: { state: ends, trial_id: TRIAL_ID, trajectory: { schema_version: "ATIF-v1.7", agent: { name: "x" }, steps: [] } } } as unknown as Parameters<typeof onEvent>[0]);
    });
    await renderActiveWorkbench({ task: { liveLog: "live/combined.log" }, job: { status }, streamImpl });

    await waitFor(() => expect(screen.getByRole("tab", { name: opensOn })).toHaveAttribute("aria-selected", "true"));
    await user.click(screen.getByRole("tab", { name: "Combined log" }));
    expect(await screen.findByText("This run streamed no log.")).toBeVisible();
    expect(screen.getByRole("tab", { name: "Combined log" })).toHaveAttribute("aria-selected", "true");
  },
);

/** Answer a run's trace list and each prepared transcript with one message that names its agent; `asked` records both. */
function tracesFetch(names: readonly string[], options: { detail?: Record<string, unknown>; refused?: string } = {}) {
  const asked: string[] = [];
  /** Serve the listing, the transcripts and the trial's detail as the API does. */
  const fetchImpl = async (input: RequestInfo | URL) => {
    const url = new URL(String(input), "http://test");
    if (url.pathname.endsWith("/artifacts")) {
      asked.push("list");
      return Response.json(names.map((name) => ({
        name, kind: "agent-trajectory", media_type: "application/json", size_bytes: 4136, modified_at: null, truncated: false,
      })));
    }
    const path = url.searchParams.get("artifact_path") ?? "";
    if (url.pathname.endsWith("/display/chunks")) {
      const step = { step_id: 1, source: "agent", message: `Said in ${path}` };
      return Response.json({
        state: "ready", revision: "r1", next_offset: null,
        chunks: [{ chunk_index: 0, step_index: 0, part_index: 0, part_count: 1, content: JSON.stringify(step) }],
      });
    }
    if (url.pathname.endsWith("/display")) {
      asked.push(path);
      if (path === options.refused) return new Response(null, { status: 500 });
      const empty = path === "agent/trajectory.json" && !names.includes(path);
      return Response.json(empty
        ? { state: "unavailable", revision: null, metadata: null, chunk_count: 0, total_bytes: 0, reason: "trajectory_absent_or_refused" }
        : {
            state: "ready", revision: "r1", chunk_count: 1, total_bytes: 90, reason: null,
            metadata: { schema_version: "ATIF-v1.7", agent: { name: "claude-code", model_name: "claude-opus-5-5" }, step_count: 1 },
          });
    }
    if (url.pathname.includes("/artifacts/")) return new Response(null, { status: 404 });
    return Response.json({ ...RETRY_STATE_UNAVAILABLE, ...options.detail });
  };
  return { asked, fetchImpl };
}

const TEAM_TRACES = ["agent/agent10/trajectory.json", "agent/agent2/trajectory.json", "agent/orchestrator/trajectory.json"];
const TEAM = { agent_name: "team-harness", model_name: null };
/** The names on the buttons that choose an agent, in their order. */
const agentButtons = () => within(screen.getByRole("group", { name: "Show the transcript of" }))
  .getAllByRole("button").map((button) => button.textContent);

it("shows a team run's lead first and reads another agent's transcript only when it is chosen", async () => {
  const user = userEvent.setup();
  const { asked, fetchImpl } = tracesFetch(TEAM_TRACES, { detail: TEAM });
  await renderActiveWorkbench({ transcript: { agent: "team-harness", model: null }, fetchImpl });

  expect(await screen.findByText("Said in agent/orchestrator/trajectory.json")).toBeVisible();
  expect(screen.getByRole("heading", { name: "Agent transcripts" })).toBeVisible();
  expect(agentButtons()).toEqual(["orchestrator", "agent2", "agent10"]);
  expect(screen.getByRole("button", { name: "orchestrator" })).toHaveAttribute("aria-pressed", "true");
  expect(asked.filter((path) => TEAM_TRACES.includes(path))).toEqual(["agent/orchestrator/trajectory.json"]);

  await user.click(screen.getByRole("button", { name: "agent2" }));
  expect(await screen.findByText("Said in agent/agent2/trajectory.json")).toBeVisible();
  expect(screen.queryByText("Said in agent/orchestrator/trajectory.json")).toBeNull();
  expect(screen.getByRole("button", { name: "agent2" })).toHaveAttribute("aria-pressed", "true");
  expect(screen.getByRole("button", { name: "orchestrator" })).toHaveAttribute("aria-pressed", "false");
  expect(asked).not.toContain("agent/agent10/trajectory.json");
});

it("shows a team run's agents without waiting for the list that reads its outputs", async () => {
  const { fetchImpl } = tracesFetch(TEAM_TRACES, { detail: TEAM });
  await renderActiveWorkbench({
    transcript: { agent: "team-harness", model: null },
    /** The list with the outputs never answers. */
    fetchImpl: async (input) => {
      const url = new URL(String(input), "http://test");
      return url.pathname.endsWith("/artifacts") && url.searchParams.get("outputs") !== "false"
        ? new Promise<Response>(() => undefined)
        : fetchImpl(input);
    },
  });

  expect(await screen.findByText("Said in agent/orchestrator/trajectory.json")).toBeVisible();
  expect(agentButtons()).toEqual(["orchestrator", "agent2", "agent10"]);
});

it("reads no agent's transcript of a team run while another tab is open", async () => {
  const user = userEvent.setup();
  const { asked, fetchImpl } = tracesFetch(TEAM_TRACES, { detail: TEAM });
  await renderActiveWorkbench({ job: { status: "failed" }, transcript: { agent: "team-harness", model: null }, fetchImpl });

  expect(screen.getByRole("tab", { name: "Logs" })).toHaveAttribute("aria-selected", "true");
  await waitFor(() => expect(asked).toContain("agent/trajectory.json"));
  expect(asked.filter((path) => path !== "agent/trajectory.json")).toEqual([]);

  await user.click(screen.getByRole("tab", { name: "Transcript" }));
  expect(await screen.findByText("Said in agent/orchestrator/trajectory.json")).toBeVisible();
});

it("shows the agents of a trial that stored team rows whatever its agent is called", async () => {
  const { fetchImpl } = tracesFetch(TEAM_TRACES, {
    detail: { agent_name: "some-launcher", team_members: [{ seat_name: "orchestrator", lifecycle_status: "completed" }] },
  });
  await renderActiveWorkbench({ transcript: { agent: "some-launcher" }, fetchImpl });

  expect(await screen.findByText("Said in agent/orchestrator/trajectory.json")).toBeVisible();
  expect(screen.queryByText("No steps recorded for this trial.")).toBeNull();
});

it("shows one agent's failed read in its place and keeps the other agents readable", async () => {
  const user = userEvent.setup();
  const { fetchImpl } = tracesFetch(TEAM_TRACES, { detail: TEAM, refused: "agent/agent2/trajectory.json" });
  await renderActiveWorkbench({ transcript: { agent: "team-harness", model: null }, fetchImpl });

  await user.click(await screen.findByRole("button", { name: "agent2" }));
  expect(await screen.findByRole("button", { name: "Retry transcript" })).toBeVisible();
  await user.click(screen.getByRole("button", { name: "agent10" }));
  expect(await screen.findByText("Said in agent/agent10/trajectory.json")).toBeVisible();
  expect(screen.queryByRole("button", { name: "Retry transcript" })).toBeNull();
});

it("says why a team run's transcripts could not be listed and lists them on Retry", async () => {
  const user = userEvent.setup();
  const { fetchImpl } = tracesFetch(TEAM_TRACES, { detail: TEAM });
  let refuse = true;
  await renderActiveWorkbench({
    transcript: { agent: "team-harness", model: null },
    fetchImpl: async (input) => refuse && new URL(String(input), "http://test").pathname.endsWith("/artifacts")
      ? new Response(null, { status: 503 })
      : fetchImpl(input),
  });

  expect(await screen.findByRole("alert")).toHaveTextContent("Trial traces request failed with HTTP 503");
  refuse = false;
  await user.click(screen.getByRole("button", { name: "Retry" }));
  expect(await screen.findByText("Said in agent/orchestrator/trajectory.json")).toBeVisible();
});

it.each([
  ["single-agent", ["agent/trajectory.json"]],
  ["multi-step", ["agent/trajectory.json", "steps/plan/agent/trajectory.json", "steps/solve/agent/trajectory.json"]],
])("shows a %s run's one transcript with no agents to choose from", async (_kind, names) => {
  const { asked, fetchImpl } = tracesFetch(names);
  await renderActiveWorkbench({ fetchImpl });

  expect(await screen.findByText("Said in agent/trajectory.json")).toBeVisible();
  expect(screen.queryByRole("group", { name: "Show the transcript of" })).toBeNull();
  expect(asked).toEqual(["agent/trajectory.json"]);
});

/** A team run's API that notes each trial read and list request; only a full read has the regrade fields. */
function teamRetryFetch(list?: () => Promise<Response>) {
  const { fetchImpl } = tracesFetch(TEAM_TRACES, { detail: TEAM });
  const reads: string[] = [];
  /** Answer the two trial reads apart and, with *list*, the agents' list its own way. */
  const impl = async (input: RequestInfo | URL) => {
    const url = new URL(String(input), "http://test");
    if (url.pathname.endsWith(`/trials/${TRIAL_ID}`)) {
      const skipped = url.searchParams.get("grading_actions") === "false";
      reads.push(skipped ? "skipped" : "full");
      return Response.json({ ...TRIAL_DETAIL, ...TEAM, ...(skipped ? {} : RETRY_STATE_AVAILABLE_FIELDS) });
    }
    if (url.pathname.endsWith("/artifacts") && url.searchParams.get("outputs") === "false") reads.push("list");
    if (list && url.pathname.endsWith("/artifacts")) return list();
    return fetchImpl(input);
  };
  return { reads, impl, fetchImpl };
}

const RETRY_STATE_AVAILABLE_FIELDS = { grading_retryable: true, grading_retry_reason: null, grading_retry_job_id: null };

it("draws a team run's agent buttons without waiting for the read that works out Retry grading", async () => {
  const { impl } = teamRetryFetch();
  await renderActiveWorkbench({
    transcript: { agent: "team-harness", model: null },
    /** The read with the regrade fields never answers. */
    fetchImpl: async (input) => {
      const url = new URL(String(input), "http://test");
      return url.pathname.endsWith(`/trials/${TRIAL_ID}`) && url.searchParams.get("grading_actions") !== "false"
        ? new Promise<Response>(() => undefined)
        : impl(input);
    },
  });

  expect(await screen.findByText("Said in agent/orchestrator/trajectory.json")).toBeVisible();
  expect(agentButtons()).toEqual(["orchestrator", "agent2", "agent10"]);
});

it("reads the Retry grading fields of a team run only once its agent list has answered", async () => {
  const listed = Promise.withResolvers<Response>();
  const { reads, impl, fetchImpl } = teamRetryFetch(() => listed.promise);
  await renderActiveWorkbench({ transcript: { agent: "team-harness", model: null }, fetchImpl: impl });

  await waitFor(() => expect(reads).toContain("skipped"));
  await act(async () => { await new Promise((resolve) => setTimeout(resolve, 20)); });
  expect(reads).not.toContain("full");
  expect(screen.queryByRole("button", { name: "Retry grading" })).toBeNull();

  listed.resolve(await fetchImpl("/artifacts"));
  expect(await screen.findByRole("button", { name: "Retry grading" })).toBeEnabled();
  expect(reads.filter((read) => read === "full")).toHaveLength(1);
  // The page waits on the request the agent buttons are drawn from, never on a second one.
  expect(reads.filter((read) => read === "list")).toHaveLength(1);
});

it.each([
  ["is refused", "succeeded", () => Promise.resolve(new Response(null, { status: 503 }))],
  ["is empty", "succeeded", () => Promise.resolve(Response.json([]))],
  ["is never asked, on a failed run that opens on Logs", "failed", () => new Promise<Response>(() => undefined)],
] as const)("still offers Retry grading when a team run's agent list %s", async (_case, status, list) => {
  const { impl } = teamRetryFetch(list);
  await renderActiveWorkbench({ job: { status }, transcript: { agent: "team-harness", model: null }, fetchImpl: impl });

  expect(await screen.findByRole("button", { name: "Retry grading" })).toBeEnabled();
});

it("holds the Retry read of a failed team run that opens on its log until the list naming the log has answered", async () => {
  const listed = Promise.withResolvers<Response>();
  const { reads, impl } = teamRetryFetch(() => listed.promise);
  await renderActiveWorkbench({ task: { liveLog: "live/combined.log" }, job: { status: "failed" }, transcript: { agent: "team-harness", model: null }, fetchImpl: impl });

  await waitFor(() => expect(reads).toContain("list"));
  await act(async () => { await new Promise((resolve) => setTimeout(resolve, 20)); });
  expect(reads).not.toContain("full");

  listed.resolve(Response.json([{ name: "live/combined.log", kind: "task-log", media_type: "text/plain", size_bytes: 40, modified_at: null }]));
  expect(await screen.findByRole("button", { name: "Retry grading" })).toBeEnabled();
  expect(screen.getByRole("tab", { name: "Combined log" })).toHaveAttribute("aria-selected", "true");
  expect(reads.filter((read) => read === "list")).toHaveLength(1);
});

it("holds the Retry read for a team run known only by the trial read's harness, before its transcript answers", /** An imported regrade stores no seats (ADR-0076). */ async () => {
  const listed = Promise.withResolvers<Response>();
  const { reads, impl, fetchImpl } = teamRetryFetch(() => listed.promise);
  await renderActiveWorkbench({ transcriptPending: true, fetchImpl: impl });

  await waitFor(() => expect(reads).toContain("list"));
  await act(async () => { await new Promise((resolve) => setTimeout(resolve, 20)); });
  expect(reads).not.toContain("full");

  listed.resolve(await fetchImpl("/artifacts"));
  expect(await screen.findByRole("button", { name: "Retry grading" })).toBeEnabled();
});

it("keeps Retry grading drawn while a team run's failed agent list is read again", async () => {
  const again = Promise.withResolvers<Response>();
  let refuse = true;
  const { reads, impl } = teamRetryFetch(() => refuse ? Promise.resolve(new Response(null, { status: 503 })) : again.promise);
  const user = userEvent.setup();
  await renderActiveWorkbench({ transcript: { agent: "team-harness", model: null }, fetchImpl: impl });
  await screen.findByRole("button", { name: "Retry grading" });

  refuse = false;
  const asked = reads.filter((read) => read === "list").length;
  await user.click(screen.getByRole("button", { name: "Retry" }));
  await waitFor(() => expect(reads.filter((read) => read === "list").length).toBeGreaterThan(asked));
  expect(screen.getByRole("button", { name: "Retry grading" })).toBeEnabled();
});
