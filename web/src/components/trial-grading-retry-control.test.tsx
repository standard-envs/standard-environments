import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";

import { TrialGradingRetryControl } from "./trial-grading-retry-control";

const TRIAL = "36af7554-ad7d-4141-b9bb-d31b12933aa0";
const TRIAL_DETAIL = {
  trial_id: TRIAL,
  task_id: null,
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
    { provider: "docker", label: "Local Docker", description: "", accepts_drafts: true, ready: true, reason: null },
    { provider: "gcpbatch", label: "GCP Batch", description: "", accepts_drafts: true, ready: true, reason: null },
  ],
};

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

function mount() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={queryClient}>
      <TrialGradingRetryControl trialId={TRIAL} devUserId="dev-contributor" />
    </QueryClientProvider>,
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
    vi.fn(async () =>
      Response.json({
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
    await screen.findByRole("link", { name: "grading retry failed" }),
  ).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Retry grading" })).toBeEnabled();
  expect(screen.getByRole("button", { name: "Change judge" })).toBeEnabled();
});

const V4 = "c61c94ce-d236-4d78-a6a0-5c9d6ecb474c";
const V5 = "ffe034ed-b1d7-4cd4-a7bf-f974df7e4be5";
const V6 = "0e9d1c2b-3a4f-4b5c-8d6e-7f8091a2b3c4";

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

it("grades against the chosen version of the task", async () => {
  /** Picking v5 in the select sends its task_id with the retry. */
  // Nemotron 9936ea3f ran on v4; v5 and v6 can both grade its recorded run.
  const posts: unknown[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (_url: string, init?: RequestInit) => {
      if (init?.method === "POST") {
        posts.push(JSON.parse(String(init.body)));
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

  const select = await screen.findByRole("combobox", {
    name: "Task version to grade against",
  });
  expect(
    [...select.querySelectorAll("option")].map((o) => o.textContent),
  ).toEqual(["task v6 (default)", "task v5"]);
  await userEvent.selectOptions(select, V5);
  await userEvent.click(screen.getByRole("button", { name: "Retry grading" }));

  await vi.waitFor(() => expect(posts).toEqual([{ task_id: V5 }]));
});

it("names the grading version even when only one of several can grade", async () => {
  /** The select shows the one regradable version so the target is never hidden. */
  vi.stubGlobal(
    "fetch",
    vi.fn(async () =>
      Response.json(
        retryState([
          { task_id: V5, version: 5, refusal: null, default: true },
          {
            task_id: V4,
            version: 4,
            refusal: "shared-mode verifier step(s)",
            default: false,
          },
        ]),
      ),
    ),
  );
  mount();

  const select = await screen.findByRole("combobox", {
    name: "Task version to grade against",
  });
  expect(
    [...select.querySelectorAll("option")].map((o) => o.textContent),
  ).toEqual(["task v5 (default)"]);
});

it("shows no version choice for a task with one version", async () => {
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
  expect(screen.queryByRole("combobox")).toBeNull();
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

it("grades on the chosen lane", async () => {
  /** Picking a lane sends it with the retry; leaving it keeps the run's own. */
  // 9936ea3f ran on Docker; its v4 grader builds only on amd64, so GCP Batch.
  const posts: unknown[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init?: RequestInit) => {
      if (init?.method === "POST") {
        posts.push(JSON.parse(String(init.body)));
        return Response.json({ job_id: REPLACEMENT }, { status: 202 });
      }
      if (String(url).endsWith("/run-groups/readiness")) return Response.json(LANES);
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
  await userEvent.click(screen.getByRole("button", { name: "Retry grading" }));

  await vi.waitFor(() => expect(posts).toEqual([{ environment: "gcpbatch" }]));
});
