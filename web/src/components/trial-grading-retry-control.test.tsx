import { QueryClient, QueryClientProvider, useQuery } from "@tanstack/react-query";
import { act, fireEvent, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";

import { fetchJob } from "@/data/client";
import { queryKeys } from "@/data/hooks";
import { liveSubject, useLiveSubjects } from "@/lib/live-events";
import { emitChange, installFakeEventSource, LiveQueryProvider, streamSubjects } from "@/lib/live-events.test-support";
import { appears, outsideAct } from "@/test/events";

import { TrialGradingRetryControl } from "./trial-grading-retry-control";
import { CREDIT_REFUSAL, expectUsageAlert } from "@/components/credit-refusal.test-support";

// A build with the Usage section, as the hosted one has.
vi.mock("@/app/(app)/settings/settings-extensions", () => ({
  EXTRA_SETTINGS_SECTIONS: [{ id: "usage", label: "Usage", audience: "all" }],
}));

const { push } = vi.hoisted(() => ({ push: vi.fn() }));
vi.mock("next/navigation", () => ({ useRouter: () => ({ push }) }));

const TRIAL = "36af7554-ad7d-4141-b9bb-d31b12933aa0";
const TRIAL_DETAIL = {
  trial_id: TRIAL,
  task_id: "c61c94ce-d236-4d78-a6a0-5c9d6ecb474c",
  agent_name: "codex",
  model_name: "gpt-5.4",
  exception_type: null,
  started_at: "2026-08-27T10:00:00Z",
  finished_at: "2026-08-27T10:01:00Z",
  cost_usd: null,
};
const REPLACEMENT = "26af7554-ad7d-4141-b9bb-d31b12933aa0";

const LANES = {
  lanes: [
    {
      provider: "docker", label: "Local Docker", description: "this worker (docker or gke)",
      accepts_drafts: true, sizes_boot_disk: false, ready: true, can_prepare: false, reason: null,
    },
    {
      provider: "gcpbatch", label: "GCP Batch", description: "GCP Batch (private VM pair)",
      accepts_drafts: true, sizes_boot_disk: true, ready: true, can_prepare: false, reason: null,
    },
  ],
};

afterEach(() => {
  push.mockReset();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

/** Mount the replacement control with its own query cache. */
function mount({ normalStatus = false, live = false } = {}) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const Provider = live ? LiveQueryProvider : QueryClientProvider;
  render(
    <Provider client={queryClient}>
      <TrialGradingRetryControl trialId={TRIAL} devUserId="dev-contributor" />
      {normalStatus && <OrdinaryJobStatus />}
    </Provider>,
  );
  return queryClient;
}

it("offers a retry when the retry state itself fails to load", async () => {
  // Late Codex review on PR 396: refetch-on-focus is off app-wide, so a
  // failed first read used to leave the control stuck on the error for the
  // rest of the session.
  let reads = 0;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) => {
      // The lane list is its own read; only the trial's retry state fails here.
      if (String(url).endsWith("/run-groups/readiness")) return Response.json(LANES);
      reads += 1;
      return reads === 1
        ? Response.json({ detail: "upstream unavailable" }, { status: 503 })
        : Response.json({
            ...TRIAL_DETAIL,
            grading_retryable: true,
            grading_retry_reason: null,
            grading_retry_job_id: null,
          });
    }),
  );
  mount();

  await screen.findByText(/upstream unavailable|503/);
  await userEvent.click(screen.getByRole("button", { name: "Retry" }));

  expect(
    await screen.findByRole("button", { name: "Retry grading" }),
  ).toBeEnabled();
});

it("keeps the retry action beside a finished replacement", async () => {
  // Late Codex review on PR 396: the server marks the trial regradable
  // again once a replacement finishes; the history chip must not hide that.
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL) =>
      String(input).includes("/jobs/") ? Response.json({
        job_id: REPLACEMENT, task_id: TRIAL_DETAIL.task_id, navigation_task_id: TRIAL_DETAIL.task_id,
        submitted_at: "2026-08-27T10:00:00Z", kind: "grading-retry", status: "failed",
      }) : Response.json({
        ...TRIAL_DETAIL,
        grading_retryable: true,
        grading_retry_reason: null,
        grading_retry_job_id: REPLACEMENT,
        grading_retry_job_status: "failed",
      }),
    ),
  );
  mount();

  expect(
    await appears(/** Wait for the protected terminal action. */ () => screen.queryByRole("button", { name: "grading retry failed" })),
  ).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Retry grading" })).toBeEnabled();
  expect(screen.getByRole("button", { name: "Change judge" })).toBeEnabled();
});

const V4 = "c61c94ce-d236-4d78-a6a0-5c9d6ecb474c";
const V5 = "ffe034ed-b1d7-4cd4-a7bf-f974df7e4be5";
const V6 = "0e9d1c2b-3a4f-4b5c-8d6e-7f8091a2b3c4";

/** A retained trial names the grading job independently of the original task. */
function gradingHistory() {
  return { ...TRIAL_DETAIL, grading_retryable: false, grading_retry_job_id: REPLACEMENT, grading_retry_job_status: "failed" };
}

/** Return a replacement row with the exact task version used by the grader. */
function gradingJob(navigation?: string | null) {
  return {
    job_id: REPLACEMENT,
    task_id: V5,
    ...(navigation !== undefined ? { navigation_task_id: navigation } : {}),
    submitted_at: "2026-08-27T10:00:00Z",
    kind: "grading-retry",
    status: "failed",
  };
}

it.each([null, undefined, V4])("keeps replacement history without a protected action for %s", async (navigation) => {
  vi.stubGlobal("fetch", vi.fn(/** Answer the retained detail and the unauthorized replacement. */ async (url) =>
    Response.json(String(url).includes("/jobs/") ? gradingJob(navigation) : gradingHistory()),
  ));
  const client = mount();
  const settled = Promise.withResolvers<void>();
  const stop = client.getQueryCache().subscribe(/** Watch the job query finish even when its plain label stays identical. */ (event) => {
    if (event.query.queryKey[0] === "job" && event.query.queryKey[1] === REPLACEMENT && event.query.state.status === "success") {
      settled.resolve();
    }
  });
  try {
    await outsideAct(settled.promise);
  } finally {
    stop();
  }
  expect(screen.getByText(`grading retry failed · ${REPLACEMENT}`).closest("a, button")).toBeNull();
  expect(screen.queryByRole("button", { name: "grading retry failed" })).toBeNull();
  expect(client.getQueryState(queryKeys.job(REPLACEMENT, "dev-contributor"))).toBeUndefined();
});

it("rechecks the exact replacement on activation even after a quiet withdrawal", async () => {
  const fresh = Promise.withResolvers<Response>();
  const started = Promise.withResolvers<void>();
  const reads: string[] = [];
  vi.stubGlobal("fetch", vi.fn(/** Serve one granted navigation read, followed by a held recheck. */ async (url) => {
    if (!String(url).includes("/jobs/")) return Response.json(gradingHistory());
    reads.push(String(url));
    if (reads.length === 1) return Response.json(gradingJob(V5));
    started.resolve();
    return fresh.promise;
  }));
  const client = mount();
  const button = await appears(/** Find the protected replacement action only after it settles. */ () =>
    screen.queryByRole("button", { name: "grading retry failed" }) ?? screen.queryByRole("link", { name: "grading retry failed" }));
  expect(button.tagName).toBe("BUTTON");
  expect(reads).toHaveLength(1);
  expect(reads[0]).toMatch(/\/jobs\/.+\?include_navigation_task=true$/);
  expect(client.getQueryState(queryKeys.job(REPLACEMENT, "dev-contributor"))).toBeUndefined();
  await act(async () => { fireEvent.click(button); await started.promise; });
  expect(push).not.toHaveBeenCalled();
  expect(screen.queryByRole("button", { name: "grading retry failed" })).toBeNull();
  fresh.resolve(Response.json(gradingJob(null)));
  const notice = await appears(/** Wait for the recheck to refuse. */ () => screen.queryByRole("alert"));
  expect(notice).toHaveTextContent("This task is unavailable.");
  expect(push).not.toHaveBeenCalled();
  expect(reads).toHaveLength(2);
});

/** A normal status consumer on the same job uses its original cache key. */
function OrdinaryJobStatus() {
  const key = queryKeys.job(REPLACEMENT, "dev-contributor");
  const status = useQuery({ queryKey: key, queryFn: () => fetchJob(REPLACEMENT) });
  useLiveSubjects([status.data?.status === "running" && liveSubject.job(REPLACEMENT)], key);
  return <div>{status.data && `ordinary status: ${status.data.status}`}</div>;
}

it("co-mounts with ordinary status, retires on invalidation, and opens only the newest authorized job", async () => {
  const refresh = Promise.withResolvers<Response>();
  const started = Promise.withResolvers<void>();
  const navigated = Promise.withResolvers<string>();
  push.mockImplementationOnce(navigated.resolve);
  let ordinaryReads = 0;
  let navigationReads = 0;
  vi.stubGlobal("fetch", vi.fn(/** Distinguish opt-in navigation from generic job status. */ async (url) => {
    if (!String(url).includes("/jobs/")) return Response.json(gradingHistory());
    if (!String(url).includes("?include_navigation_task=true")) {
      ordinaryReads += 1;
      return Response.json({ ...gradingJob(), status: "running" });
    }
    navigationReads += 1;
    if (navigationReads === 2) {
      started.resolve();
      return refresh.promise;
    }
    return Response.json(gradingJob(V5));
  }));
  const client = mount({ normalStatus: true });
  await appears(/** Wait for the ordinary consumer. */ () => screen.queryByText("ordinary status: running"));
  await appears(/** Wait for the protected button. */ () => screen.queryByRole("button", { name: "grading retry failed" }));
  expect([ordinaryReads, navigationReads]).toEqual([1, 1]);

  const invalidated = client.invalidateQueries({ queryKey: queryKeys.job(REPLACEMENT, "dev-contributor") });
  await outsideAct(started.promise);
  await appears(/** A currently invalidated target remains a status label. */ () =>
    screen.queryByText(`grading retry failed · ${REPLACEMENT}`));
  expect(screen.queryByRole("button", { name: "grading retry failed" })).toBeNull();
  refresh.resolve(Response.json(gradingJob(V5)));
  await outsideAct(invalidated);

  const open = await appears(/** The fresh positive result restores the button. */ () =>
    screen.queryByRole("button", { name: "grading retry failed" }));
  await act(async () => {
    fireEvent.click(open);
    await navigated.promise;
  });
  expect(push).toHaveBeenCalledExactlyOnceWith(`/tasks/${V5}?job=${REPLACEMENT}`);
  expect([ordinaryReads, navigationReads]).toEqual([2, 3]);
});

it.each([false, true])("reads each mounted job response once on a terminal event (ordinary status: %s)", async (normalStatus) => {
  installFakeEventSource();
  const reads = { ordinary: 0, optedIn: 0, trial: 0 };
  let status = "running";
  vi.stubGlobal("fetch", vi.fn(/** Serve both job shapes and the trial updated by the terminal event. */ async (url) => {
    if (!String(url).includes("/jobs/")) {
      reads.trial += 1;
      return Response.json({ ...gradingHistory(), grading_retry_job_status: status });
    }
    const optedIn = String(url).endsWith("?include_navigation_task=true");
    reads[optedIn ? "optedIn" : "ordinary"] += 1;
    return Response.json({ ...gradingJob(optedIn ? V5 : undefined), status });
  }));
  const client = mount({ normalStatus, live: true });
  await appears(/** Both active observers have rendered before delivery. */ () =>
    (!normalStatus || screen.queryByText("ordinary status: running")) && screen.queryByRole("button", { name: "retrying grading" }));
  const subject = `job:${REPLACEMENT}`;
  expect(streamSubjects()).toEqual([subject]);
  expect(reads).toEqual({ ordinary: Number(normalStatus), optedIn: 1, trial: 1 });

  const invalidations = vi.spyOn(client, "invalidateQueries");
  status = "succeeded";
  await act(async () => { emitChange([subject]); });
  await appears(/** The terminal job has refreshed the trial and both observers. */ () =>
    (!normalStatus || screen.queryByText("ordinary status: succeeded")) && screen.queryByRole("button", { name: "grading retry succeeded" }));
  await act(async () => { await Promise.all(invalidations.mock.results.map(({ value }) => value)); });
  expect(reads).toEqual({ ordinary: 2 * Number(normalStatus), optedIn: 2, trial: 2 });
  expect(streamSubjects()).toEqual([]);
});

/** A regradable trial's detail with these `grading_task_versions` rows. */
function retryState(versions: object[]) {
  return {
    ...TRIAL_DETAIL,
    grading_retryable: true,
    grading_retry_reason: null,
    grading_retry_job_id: null,
    grading_task_versions: versions,
  };
}

it("names the latest version and offers no other", async () => {
  /** The server grades the latest, so the page names it and sends no version. */
  // Nemotron 9936ea3f ran on v4; v5 and v6 can both grade its recorded run.
  const posts: unknown[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (_url: string, init?: RequestInit) => {
      if (init?.method === "POST") {
        posts.push(init.body);
        return Response.json({ job_id: REPLACEMENT }, { status: 202 });
      }
      return Response.json(
        retryState([
          { task_id: V6, version: 6, refusal: null, default: true },
          { task_id: V5, version: 5, refusal: null, default: false },
          {
            task_id: V4,
            version: 4,
            refusal: "shared-mode verifier step(s)",
            default: false,
          },
        ]),
      );
    }),
  );
  mount();

  expect(await screen.findByText("task v6 (latest)")).toBeVisible();
  expect(
    screen.queryByRole("combobox", { name: "Task version to grade against" }),
  ).toBeNull();
  await userEvent.click(screen.getByRole("button", { name: "Retry grading" }));

  await vi.waitFor(() => expect(posts).toEqual([undefined]));
});

it("shows no version note for a task with one version", async () => {
  /** A single-version task keeps the plain Retry grading button. */
  vi.stubGlobal(
    "fetch",
    vi.fn(async () =>
      Response.json(
        retryState([{ task_id: V5, version: 5, refusal: null, default: true }]),
      ),
    ),
  );
  mount();

  expect(
    await screen.findByRole("button", { name: "Retry grading" }),
  ).toBeEnabled();
  expect(screen.queryByText(/\(latest\)/)).toBeNull();
});

it("polls lane readiness only for a trial it can regrade", async () => {
  /** Codex review: readiness probes the daemon and Batch, so a page with no
   * retry to offer never asks for it. */
  const urls: string[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) => {
      urls.push(String(url));
      return Response.json({
        ...retryState([]),
        grading_retryable: false,
        grading_retry_reason: "the grading already succeeded",
      });
    }),
  );
  mount();

  await screen.findByText("grading retry unavailable");
  expect(urls.some((url) => url.endsWith("/run-groups/readiness"))).toBe(false);
});

it("disables a lane that is unavailable and cannot prepare", async () => {
  /** Review: as the run selector does, an unavailable lane is shown but not offered. */
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) => {
      if (String(url).endsWith("/run-groups/readiness")) {
        return Response.json({
          lanes: [
            LANES.lanes[0],
            { ...LANES.lanes[1], ready: false, can_prepare: false, reason: "no project" },
          ],
        });
      }
      return Response.json(retryState([]));
    }),
  );
  mount();

  const select = await screen.findByRole("combobox", { name: "Lane to grade on" });
  const gcp = [...select.querySelectorAll("option")].find((o) => o.value === "gcpbatch");
  expect(gcp?.disabled).toBe(true);
  expect(gcp?.textContent).toBe("GCP Batch — unavailable: no project");
});

it("rechecks lane readiness before a grading retry", /** Check that the retry picker enables Docker after the daemon recovers. */ async () => {
  let reads = 0;
  vi.stubGlobal("fetch", vi.fn(/** Return a stopped Docker daemon on the first readiness read only. */ async (url: string) => {
    if (!String(url).endsWith("/run-groups/readiness")) return Response.json(retryState([]));
    reads += 1;
    const docker = LANES.lanes[0];
    return Response.json({
      lanes: [reads === 1 ? { ...docker, ready: false, reason: "daemon stopped" } : docker],
    });
  }));
  mount();

  const lanes = within(await screen.findByRole("combobox", { name: "Lane to grade on" }));
  expect(lanes.getByRole("option", { name: /daemon stopped/ })).toBeDisabled();
  await userEvent.click(screen.getByRole("button", { name: "Recheck readiness" }));
  expect(await lanes.findByRole("option", { name: "Local Docker" })).toBeEnabled();
  expect(reads).toBe(2);
});

it("shows the readiness refusal in the grading retry controls", /** Keep Recheck available when the lane endpoint fails. */ async () => {
  vi.stubGlobal("fetch", vi.fn(/** Fail the readiness endpoint while keeping the trial regradable. */ async (url: string) =>
    String(url).endsWith("/run-groups/readiness")
      ? Response.json({ detail: "Could not check lane readiness" }, { status: 503 })
      : Response.json(retryState([])),
  ));
  mount();

  expect(await screen.findByText("Could not check lane readiness")).toBeVisible();
  expect(screen.getByRole("button", { name: "Recheck readiness" })).toBeEnabled();
});

it.each([
  { status: "ready", lane: LANES.lanes[1] },
  {
    status: "automatically preparable",
    lane: {
      ...LANES.lanes[1],
      ready: false,
      can_prepare: true,
      reason: "runner_image_behind_contract: old",
    },
  },
])("grades on the chosen $status lane", /** Send the chosen provider in the grading retry. */ async ({ lane }) => {
  // 9936ea3f ran on Docker; its v4 grader builds only on amd64, so GCP Batch.
  const posts: unknown[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(/** Serve lane readiness and record the trial's grading request. */ async (url: string, init?: RequestInit) => {
      if (String(url).endsWith(`/trials/${TRIAL}/retry-grading`) && init?.method === "POST") {
        posts.push(JSON.parse(String(init.body)));
        return Response.json({ job_id: REPLACEMENT }, { status: 202 });
      }
      if (String(url).endsWith("/run-groups/readiness")) {
        return Response.json({ lanes: [LANES.lanes[0], lane] });
      }
      return Response.json(retryState([]));
    }),
  );
  mount();

  const select = await screen.findByRole("combobox", { name: "Lane to grade on" });
  expect([...select.querySelectorAll("option")].map((o) => o.textContent)).toEqual([
    "the run's lane",
    "Local Docker",
    "GCP Batch",
  ]);
  await userEvent.selectOptions(select, "gcpbatch");
  expect(select).toHaveValue("gcpbatch");
  await userEvent.click(screen.getByRole("button", { name: "Retry grading" }));

  await vi.waitFor(/** Check the grading submission's selected provider. */ () => {
    expect(posts, "Expected a grading POST for the selected GCP Batch lane").toEqual([
      { environment: "gcpbatch" },
    ]);
  });
});

const RERUN_GROUP = "63e9790c-66c5-489b-90de-09fe18ed07fa";
const NEWER_TASK = "ffe034ed-b1d7-4cd4-a7bf-f974df7e4be5";

/** Wire shape of the RunGroupRead a rerun answers with. */
function rerunGroupWire(groupId = RERUN_GROUP) {
  return {
    group_id: groupId,
    dataset_id: null,
    custom_benchmark_id: "3ca16ac3-0000-4000-8000-000000000001",
    dataset_manifest_digest: `sha256:${"a".repeat(64)}`,
    task_set_digest: `sha256:${"b".repeat(64)}`,
    comparison_fingerprint: null,
    selected_task_count: 1,
    total_task_count: 1,
    target_count: 1,
    n_attempts: 1,
    planned_trial_count: 1,
    submitted_by: "dev-contributor",
    created_at: "2026-09-23T12:00:00Z",
    environment: "docker",
    targets: [
      { harness: "codex", model_name: "openai/gpt-6", harness_version: "0.155.0" },
    ],
    children: [],
    progress: {
      queued_count: 1,
      running_count: 0,
      terminal_count: 0,
      succeeded_count: 0,
      failed_count: 0,
      cancelled_count: 0,
    },
    attempts: {
      complete_count: 0,
      scored_count: 0,
      void_count: 0,
      unscored_count: 0,
      total_count: 1,
    },
    elapsed_seconds: null,
    cost_usd: null,
    harbor_aggregates: [],
  };
}

it("shows a refused one-task rerun", async () => {
  /** A first press that fails must explain itself, not just re-enable the button. */
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init?: RequestInit) => {
      if (init?.method === "POST")
        return Response.json({ detail: "Local Docker is unavailable" }, { status: 409 });
      return Response.json({
        ...TRIAL_DETAIL,
        grading_retryable: false,
        grading_retry_reason: "agent execution did not complete",
        latest_version_rerun: {
          group_id: RERUN_GROUP,
          task_id: NEWER_TASK,
          version: 5,
        },
      });
    }),
  );
  mount();

  await userEvent.click(
    await screen.findByRole("button", { name: "Use latest version" }),
  );
  expect(await screen.findByRole("alert")).toHaveTextContent(
    "Local Docker is unavailable",
  );
  // A refused launch leaves the version unclaimed, so the offer and its button stay.
  expect(screen.getByRole("button", { name: "Use latest version" })).toBeEnabled();
});

it("drops a stale offer after its refusal", async () => {
  /** Another tab may hold the version; the refreshed detail no longer offers it. */
  let taken = false;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init?: RequestInit) => {
      if (init?.method === "POST") {
        taken = true;
        return Response.json(
          { detail: "that task's newer version is not offered by this run" },
          { status: 409 },
        );
      }
      return Response.json({
        ...TRIAL_DETAIL,
        grading_retryable: false,
        grading_retry_reason: "agent execution did not complete",
        latest_version_rerun: taken
          ? null
          : { group_id: RERUN_GROUP, task_id: NEWER_TASK, version: 5 },
      });
    }),
  );
  mount();

  await userEvent.click(
    await screen.findByRole("button", { name: "Use latest version" }),
  );
  expect(await screen.findByRole("alert")).toHaveTextContent(
    "that task's newer version is not offered by this run",
  );
  await vi.waitFor(() =>
    expect(
      screen.queryByRole("button", { name: "Use latest version" }),
    ).toBeNull(),
  );
});

it("replays the same key when a rerun response is lost", async () => {
  /** A network failure may leave the run created; the kept key must be resendable. */
  const posts: Record<string, unknown>[] = [];
  let attempt = 0;
  let launched = false;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init?: RequestInit) => {
      if (init?.method === "POST") {
        attempt += 1;
        posts.push(JSON.parse(String(init.body)));
        if (attempt === 1) {
          // The run was created; only the response was lost, so a refresh of the
          // detail would no longer offer the version.
          launched = true;
          throw new TypeError("Failed to fetch");
        }
        return Response.json(rerunGroupWire(), { status: 202 });
      }
      return Response.json({
        ...TRIAL_DETAIL,
        grading_retryable: false,
        grading_retry_reason: "agent execution did not complete",
        latest_version_rerun: launched
          ? null
          : { group_id: RERUN_GROUP, task_id: NEWER_TASK, version: 5 },
      });
    }),
  );
  mount();

  await userEvent.click(
    await screen.findByRole("button", { name: "Use latest version" }),
  );
  expect(await screen.findByRole("alert")).toHaveTextContent("Failed to fetch");
  await userEvent.click(screen.getByRole("button", { name: "Use latest version" }));

  await vi.waitFor(() => expect(posts).toHaveLength(2));
  expect(posts[0].idempotency_key).toEqual(expect.any(String));
  expect(posts[0].idempotency_key).toBe(posts[1].idempotency_key);
  expect(posts[0].newer_task_id).toBe(NEWER_TASK);
  expect(
    await screen.findByRole("status", { name: "Use latest version result" }),
  ).toBeVisible();
});

it("keeps another trial's offer usable while a press is pending", async () => {
  /** The mutation observer is shared; only the trial that started it is pending. */
  const OTHER = "36af7554-ad7d-4141-b9bb-d31b12933aa1";
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init?: RequestInit) => {
      if (init?.method === "POST") return new Promise<Response>(() => {});
      const other = String(url).includes(OTHER);
      return Response.json({
        ...TRIAL_DETAIL,
        trial_id: other ? OTHER : TRIAL,
        grading_retryable: false,
        grading_retry_reason: "agent execution did not complete",
        latest_version_rerun: {
          group_id: RERUN_GROUP,
          task_id: NEWER_TASK,
          version: 5,
        },
      });
    }),
  );
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const view = render(
    <QueryClientProvider client={queryClient}>
      <TrialGradingRetryControl trialId={TRIAL} devUserId="dev-contributor" />
    </QueryClientProvider>,
  );
  await userEvent.click(
    await screen.findByRole("button", { name: "Use latest version" }),
  );
  expect(await screen.findByRole("button", { name: "Starting…" })).toBeDisabled();

  view.rerender(
    <QueryClientProvider client={queryClient}>
      <TrialGradingRetryControl trialId={OTHER} devUserId="dev-contributor" />
    </QueryClientProvider>,
  );
  expect(
    await screen.findByRole("button", { name: "Use latest version" }),
  ).toBeEnabled();
});

it("keeps each trial's finished rerun when another is pressed", async () => {
  /** Two started reruns keep their own run; returning to the first shows its link. */
  const OTHER = "36af7554-ad7d-4141-b9bb-d31b12933aa2";
  const OTHER_TASK = "0e9d1c2b-3a4f-4b5c-8d6e-7f8091a2b3c5";
  const OTHER_GROUP = "73e9790c-66c5-489b-90de-09fe18ed07fa";
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init?: RequestInit) => {
      if (init?.method === "POST") {
        const body = JSON.parse(String(init.body));
        return Response.json(
          rerunGroupWire(
            body.newer_task_id === NEWER_TASK ? RERUN_GROUP : OTHER_GROUP,
          ),
          { status: 202 },
        );
      }
      const other = String(url).includes(OTHER);
      return Response.json({
        ...TRIAL_DETAIL,
        trial_id: other ? OTHER : TRIAL,
        grading_retryable: false,
        grading_retry_reason: "agent execution did not complete",
        latest_version_rerun: {
          group_id: other ? OTHER_GROUP : RERUN_GROUP,
          task_id: other ? OTHER_TASK : NEWER_TASK,
          version: 5,
        },
      });
    }),
  );
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const view = render(
    <QueryClientProvider client={queryClient}>
      <TrialGradingRetryControl trialId={TRIAL} devUserId="dev-contributor" />
    </QueryClientProvider>,
  );
  await userEvent.click(
    await screen.findByRole("button", { name: "Use latest version" }),
  );
  await screen.findByRole("status", { name: "Use latest version result" });

  view.rerender(
    <QueryClientProvider client={queryClient}>
      <TrialGradingRetryControl trialId={OTHER} devUserId="dev-contributor" />
    </QueryClientProvider>,
  );
  await userEvent.click(
    await screen.findByRole("button", { name: "Use latest version" }),
  );
  await screen.findByRole("status", { name: "Use latest version result" });

  view.rerender(
    <QueryClientProvider client={queryClient}>
      <TrialGradingRetryControl trialId={TRIAL} devUserId="dev-contributor" />
    </QueryClientProvider>,
  );
  expect(await screen.findByRole("link", { name: "Open the new run" })).toHaveAttribute(
    "href",
    expect.stringContaining(`group=${RERUN_GROUP}`),
  );
});

it("keeps the button pending until a launched offer is refreshed", async () => {
  /** The button must not re-enable before the refresh drops the now-held offer. */
  let release: ((response: Response) => void) | undefined;
  let launched = false;
  const detail = {
    ...TRIAL_DETAIL,
    grading_retryable: false,
    grading_retry_reason: "agent execution did not complete",
    latest_version_rerun: {
      group_id: RERUN_GROUP,
      task_id: NEWER_TASK,
      version: 5,
    },
  };
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init?: RequestInit) => {
      if (init?.method === "POST") {
        launched = true;
        return Response.json(rerunGroupWire(), { status: 202 });
      }
      if (launched) {
        return new Promise<Response>((resolve) => {
          release = resolve;
        });
      }
      return Response.json(detail);
    }),
  );
  mount();

  await userEvent.click(
    await screen.findByRole("button", { name: "Use latest version" }),
  );
  await vi.waitFor(() => expect(release).toBeDefined());
  expect(
    screen.getByRole("button", { name: "Starting…" }),
  ).toBeDisabled();
  release?.(Response.json({ ...detail, latest_version_rerun: null }));
  await vi.waitFor(() =>
    expect(
      screen.queryByRole("button", { name: "Starting…" }),
    ).toBeNull(),
  );
});

it("keeps a second trial pending when the first finishes", async () => {
  /** Pending is per trial: A's success must not enable B's still-running press. */
  const OTHER = "36af7554-ad7d-4141-b9bb-d31b12933aa3";
  const OTHER_TASK = "0e9d1c2b-3a4f-4b5c-8d6e-7f8091a2b3c6";
  let releaseA: ((response: Response) => void) | undefined;
  let releaseB: ((response: Response) => void) | undefined;
  let aDone = false;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init?: RequestInit) => {
      if (init?.method === "POST") {
        const body = JSON.parse(String(init.body));
        if (body.newer_task_id === NEWER_TASK) {
          return new Promise<Response>((resolve) => {
            releaseA = resolve;
          });
        }
        return new Promise<Response>((resolve) => {
          releaseB = resolve;
        });
      }
      const other = String(url).includes(OTHER);
      if (!other && aDone) {
        return Response.json({
          ...TRIAL_DETAIL,
          grading_retryable: false,
          grading_retry_reason: "agent execution did not complete",
          latest_version_rerun: null,
        });
      }
      return Response.json({
        ...TRIAL_DETAIL,
        trial_id: other ? OTHER : TRIAL,
        grading_retryable: false,
        grading_retry_reason: "agent execution did not complete",
        latest_version_rerun: {
          group_id: other ? "73e9790c-66c5-489b-90de-09fe18ed07fa" : RERUN_GROUP,
          task_id: other ? OTHER_TASK : NEWER_TASK,
          version: 5,
        },
      });
    }),
  );
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const view = render(
    <QueryClientProvider client={queryClient}>
      <TrialGradingRetryControl trialId={TRIAL} devUserId="dev-contributor" />
    </QueryClientProvider>,
  );
  await userEvent.click(
    await screen.findByRole("button", { name: "Use latest version" }),
  );
  await vi.waitFor(() => expect(releaseA).toBeDefined());
  view.rerender(
    <QueryClientProvider client={queryClient}>
      <TrialGradingRetryControl trialId={OTHER} devUserId="dev-contributor" />
    </QueryClientProvider>,
  );
  await userEvent.click(
    await screen.findByRole("button", { name: "Use latest version" }),
  );
  await vi.waitFor(() => expect(releaseB).toBeDefined());

  aDone = true;
  releaseA?.(Response.json(rerunGroupWire(), { status: 202 }));
  view.rerender(
    <QueryClientProvider client={queryClient}>
      <TrialGradingRetryControl trialId={TRIAL} devUserId="dev-contributor" />
    </QueryClientProvider>,
  );
  expect(
    await screen.findByRole("status", { name: "Use latest version result" }),
  ).toBeVisible();
  // A's refreshed detail drops the offer only after its pending cleanup has run.
  await vi.waitFor(() =>
    expect(
      screen.queryByRole("button", { name: "Use latest version" }),
    ).toBeNull(),
  );
  view.rerender(
    <QueryClientProvider client={queryClient}>
      <TrialGradingRetryControl trialId={OTHER} devUserId="dev-contributor" />
    </QueryClientProvider>,
  );
  expect(screen.getByRole("button", { name: "Starting…" })).toBeDisabled();
  releaseB?.(Response.json(rerunGroupWire("73e9790c-66c5-489b-90de-09fe18ed07fa"), { status: 202 }));
});

it("replays the same key after a 5xx rerun response", async () => {
  /** A 5xx may follow a committed rerun; keep the offer and key for a replay. */
  const posts: Record<string, unknown>[] = [];
  let attempt = 0;
  let launched = false;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init?: RequestInit) => {
      if (init?.method === "POST") {
        attempt += 1;
        posts.push(JSON.parse(String(init.body)));
        if (attempt === 1) {
          launched = true;
          return Response.json({ detail: "upstream failed" }, { status: 500 });
        }
        return Response.json(rerunGroupWire(), { status: 202 });
      }
      return Response.json({
        ...TRIAL_DETAIL,
        grading_retryable: false,
        grading_retry_reason: "agent execution did not complete",
        latest_version_rerun: launched
          ? null
          : { group_id: RERUN_GROUP, task_id: NEWER_TASK, version: 5 },
      });
    }),
  );
  mount();

  await userEvent.click(
    await screen.findByRole("button", { name: "Use latest version" }),
  );
  expect(await screen.findByRole("alert")).toHaveTextContent("upstream failed");
  await userEvent.click(screen.getByRole("button", { name: "Use latest version" }));

  await vi.waitFor(() => expect(posts).toHaveLength(2));
  expect(posts[0].idempotency_key).toEqual(expect.any(String));
  expect(posts[0].idempotency_key).toBe(posts[1].idempotency_key);
  expect(
    await screen.findByRole("status", { name: "Use latest version result" }),
  ).toBeVisible();
});

it("does not carry a finished rerun to another trial", async () => {
  /** A cached control reused for trial B must not claim A's new run. */
  const OTHER = "26af7554-ad7d-4141-b9bb-d31b12933aa0";
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init?: RequestInit) => {
      if (init?.method === "POST") return Response.json(rerunGroupWire(), { status: 202 });
      const other = String(url).includes(OTHER);
      return Response.json({
        ...TRIAL_DETAIL,
        trial_id: other ? OTHER : TRIAL,
        grading_retryable: false,
        grading_retry_reason: "agent execution did not complete",
        latest_version_rerun: other
          ? null
          : { group_id: RERUN_GROUP, task_id: NEWER_TASK, version: 5 },
      });
    }),
  );
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const view = render(
    <QueryClientProvider client={queryClient}>
      <TrialGradingRetryControl trialId={TRIAL} devUserId="dev-contributor" />
    </QueryClientProvider>,
  );
  await userEvent.click(
    await screen.findByRole("button", { name: "Use latest version" }),
  );
  await screen.findByRole("status", { name: "Use latest version result" });

  view.rerender(
    <QueryClientProvider client={queryClient}>
      <TrialGradingRetryControl trialId={OTHER} devUserId="dev-contributor" />
    </QueryClientProvider>,
  );
  await screen.findByText("grading retry unavailable");
  expect(
    screen.queryByRole("status", { name: "Use latest version result" }),
  ).toBeNull();
  expect(screen.queryByRole("link", { name: "Open the new run" })).toBeNull();
});

it("offers a one-task rerun when the agent left no output", async () => {
  /** The trial page replaces the unavailable Retry grading with Use latest
   *  version for this trial's own task, never the whole group. */
  const posts: { url: string; body: Record<string, unknown> }[] = [];
  let started = false;
  let detailReads = 0;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init?: RequestInit) => {
      if (init?.method === "POST") {
        posts.push({ url: String(url), body: JSON.parse(String(init.body)) });
        started = true;
        return Response.json(rerunGroupWire(), { status: 202 });
      }
      detailReads += 1;
      return Response.json({
        ...TRIAL_DETAIL,
        grading_retryable: false,
        grading_retry_reason: "agent execution did not complete",
        latest_version_rerun: started
          ? null
          : {
              group_id: RERUN_GROUP,
              task_id: NEWER_TASK,
              version: 5,
            },
      });
    }),
  );
  mount();

  expect(
    await screen.findByRole("button", { name: "Use latest version" }),
  ).toBeEnabled();
  expect(screen.getByText(/newer version \(v5\)/)).toBeVisible();
  expect(screen.queryByText("grading retry unavailable")).toBeNull();
  await userEvent.click(screen.getByRole("button", { name: "Use latest version" }));

  await vi.waitFor(() => expect(posts).toHaveLength(1));
  expect(posts[0].url).toContain(`/run-groups/${RERUN_GROUP}/rerun`);
  expect(posts[0].body).toMatchObject({
    scope: "newer_versions",
    newer_task_id: NEWER_TASK,
  });
  expect(
    await screen.findByRole("status", { name: "Use latest version result" }),
  ).toBeVisible();
  await vi.waitFor(() => expect(detailReads).toBeGreaterThan(1));
  expect(
    screen.getByRole("status", { name: "Use latest version result" }),
  ).toBeVisible();
  expect(screen.getByRole("link", { name: "Open the new run" })).toHaveAttribute(
    "href",
    "/benchmarks/custom/3ca16ac3-0000-4000-8000-000000000001?view=runs&group=" +
      RERUN_GROUP,
  );
  expect(
    screen.queryByRole("button", { name: "Use latest version" }),
  ).toBeNull();
});

it("links a one-task rerun refused for spent credit to the balance", async () => {
  vi.stubGlobal("fetch", vi.fn(async (_url: string, init?: RequestInit) =>
    init?.method === "POST"
      ? Response.json({ detail: CREDIT_REFUSAL }, { status: 402 })
      : Response.json({
          ...TRIAL_DETAIL,
          grading_retryable: false,
          grading_retry_reason: "agent execution did not complete",
          latest_version_rerun: { group_id: RERUN_GROUP, task_id: NEWER_TASK, version: 5 },
        })));
  mount();
  await userEvent.click(await screen.findByRole("button", { name: "Use latest version" }));
  await expectUsageAlert();
});
