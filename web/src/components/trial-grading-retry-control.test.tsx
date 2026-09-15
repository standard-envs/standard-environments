import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";

import { TrialGradingRetryControl } from "./trial-grading-retry-control";

const TRIAL = "36af7554-ad7d-4141-b9bb-d31b12933aa0";
const REPLACEMENT = "26af7554-ad7d-4141-b9bb-d31b12933aa0";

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
    vi.fn(async () => {
      reads += 1;
      return reads === 1
        ? Response.json({ detail: "upstream unavailable" }, { status: 503 })
        : Response.json({
            grading_retryable: true,
            grading_retry_reason: null,
            grading_retry_job_id: null,
          });
    }),
  );
  mount();

  await screen.findByText(/upstream unavailable|503/);
  await userEvent.click(screen.getByRole("button", { name: "Retry" }));

  expect(await screen.findByRole("button", { name: "Retry grading" })).toBeEnabled();
});

it("keeps the retry action beside a finished replacement", async () => {
  // Late Codex review on PR 396: the server marks the trial regradable
  // again once a replacement finishes; the history chip must not hide that.
  vi.stubGlobal(
    "fetch",
    vi.fn(async () =>
      Response.json({
        grading_retryable: true,
        grading_retry_reason: null,
        grading_retry_job_id: REPLACEMENT,
        grading_retry_job_status: "failed",
      }),
    ),
  );
  mount();

  expect(await screen.findByRole("link", { name: "grading retry failed" })).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Retry grading" })).toBeEnabled();
  expect(screen.getByRole("button", { name: "Change judge" })).toBeEnabled();
});
