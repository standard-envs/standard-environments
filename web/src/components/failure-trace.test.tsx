import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, it, vi } from "vitest";

import * as client from "@/data/client";
import * as trialStream from "@/data/trial-stream";
import { saveBlob } from "@/lib/download";
import { FailureTrace } from "./failure-trace";

vi.mock("@/data/client", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/data/client")>()),
  fetchApiTrial: vi.fn(),
}));
vi.mock("@/data/trial-stream", () => ({ fetchTrialFileDownload: vi.fn() }));
vi.mock("@/lib/download", () => ({ saveBlob: vi.fn() }));

const TRIAL = "589eafc6-6cfd-4a09-9be4-0d2a4e0c2f11";
const TRIAL_FOLDER = "sha256-1ba43482fd460a649cb67fb94__k8htxN3";

it("downloads the grader's stored stdout from the failed trial's run folder", async () => {
  const file = {
    filename: "verifier-test-stdout.txt",
    blob: new Blob(["reference refused"]),
  };
  vi.mocked(client.fetchApiTrial).mockResolvedValue({
    trial_name: TRIAL_FOLDER,
  } as Awaited<ReturnType<typeof client.fetchApiTrial>>);
  vi.mocked(trialStream.fetchTrialFileDownload).mockResolvedValue(file);
  render(
    <FailureTrace
      stage="grader"
      reason="verifier_not_scored"
      message="[grade] NOT SCORED: the reference fails here too"
      trialId={TRIAL}
      devUserId="dev-contributor"
      canReadRunFolder
    />,
  );

  await userEvent.click(
    screen.getByRole("button", { name: "Download verifier log" }),
  );

  await waitFor(() =>
    expect(trialStream.fetchTrialFileDownload).toHaveBeenCalledWith(
      TRIAL,
      `${TRIAL_FOLDER}/verifier/test-stdout.txt`,
    ),
  );
  expect(saveBlob).toHaveBeenCalledWith(file.filename, file.blob);
});

it("falls back to the failed step's verifier log folder", async () => {
  const file = {
    filename: "verifier-test-stdout.txt",
    blob: new Blob(["step refused"]),
  };
  vi.mocked(client.fetchApiTrial).mockResolvedValue({
    trial_name: TRIAL_FOLDER,
  } as Awaited<ReturnType<typeof client.fetchApiTrial>>);
  vi.mocked(trialStream.fetchTrialFileDownload).mockImplementation(
    async (_trialId, path) => {
      if (path.includes("/steps/tests/")) return file;
      throw new Error("404");
    },
  );
  render(
    <FailureTrace
      stage="grader"
      reason="verifier_not_scored"
      message="step tests: [verifier] NOT SCORED: the check broke"
      trialId={TRIAL}
      devUserId="dev-contributor"
      canReadRunFolder
    />,
  );

  await userEvent.click(
    screen.getByRole("button", { name: "Download verifier log" }),
  );

  await waitFor(() =>
    expect(trialStream.fetchTrialFileDownload).toHaveBeenLastCalledWith(
      TRIAL,
      `${TRIAL_FOLDER}/steps/tests/verifier/test-stdout.txt`,
    ),
  );
  expect(saveBlob).toHaveBeenCalledWith(file.filename, file.blob);
});

it("does not fall back to another log when the step request fails", async () => {
  vi.mocked(client.fetchApiTrial).mockResolvedValue({
    trial_name: TRIAL_FOLDER,
  } as Awaited<ReturnType<typeof client.fetchApiTrial>>);
  vi.mocked(trialStream.fetchTrialFileDownload).mockImplementation(
    async (_trialId, path) => {
      if (path.includes("/steps/tests/")) {
        throw new client.ApiRequestError("boom", 500);
      }
      return { filename: "root.txt", blob: new Blob(["root"]) };
    },
  );
  render(
    <FailureTrace
      stage="grader"
      reason="verifier_not_scored"
      message="step tests: [verifier] NOT SCORED: the check broke"
      trialId={TRIAL}
      devUserId="dev-contributor"
      canReadRunFolder
    />,
  );

  await userEvent.click(
    screen.getByRole("button", { name: "Download verifier log" }),
  );

  expect(await screen.findByRole("alert")).toHaveTextContent("Download failed");
  expect(trialStream.fetchTrialFileDownload).toHaveBeenCalledTimes(1);
  expect(saveBlob).not.toHaveBeenCalled();
});

it("falls back to the trial log only when the step log is missing", async () => {
  const file = { filename: "root.txt", blob: new Blob(["root"]) };
  vi.mocked(client.fetchApiTrial).mockResolvedValue({
    trial_name: TRIAL_FOLDER,
  } as Awaited<ReturnType<typeof client.fetchApiTrial>>);
  vi.mocked(trialStream.fetchTrialFileDownload).mockImplementation(
    async (_trialId, path) => {
      if (path.includes("/steps/tests/")) {
        throw new client.ApiRequestError("missing", 404);
      }
      return file;
    },
  );
  render(
    <FailureTrace
      stage="grader"
      reason="verifier_not_scored"
      message="step tests: [verifier] NOT SCORED: the check broke"
      trialId={TRIAL}
      devUserId="dev-contributor"
      canReadRunFolder
    />,
  );

  await userEvent.click(
    screen.getByRole("button", { name: "Download verifier log" }),
  );

  await waitFor(() =>
    expect(trialStream.fetchTrialFileDownload).toHaveBeenLastCalledWith(
      TRIAL,
      `${TRIAL_FOLDER}/verifier/test-stdout.txt`,
    ),
  );
  expect(saveBlob).toHaveBeenCalledWith(file.filename, file.blob);
});

it("reads a reference refusal as a task defect only at the grader stage", () => {
  const { rerender } = render(
    <FailureTrace
      stage="grader"
      reason="verifier_not_scored"
      message="[grade] NOT SCORED: the reference fails here too"
      devUserId="dev-contributor"
    />,
  );
  expect(
    screen.getByText(/task's own reference solution fails this check/),
  ).toBeVisible();

  rerender(
    <FailureTrace
      stage="agent"
      reason="rate_limit"
      message="the reference fails here too"
      devUserId="dev-contributor"
    />,
  );
  expect(
    screen.queryByText(/task's own reference solution fails this check/),
  ).toBeNull();
  expect(screen.getByText("The model provider rate-limited the run.")).toBeVisible();
});

it("offers no verifier log to a viewer without the run folder", () => {
  vi.mocked(client.fetchApiTrial).mockClear();
  render(
    <FailureTrace
      stage="grader"
      reason="verifier_not_scored"
      message="[grade] NOT SCORED: the reference fails here too"
      trialId={TRIAL}
      devUserId="dev-contributor"
      canReadRunFolder={false}
    />,
  );

  expect(
    screen.queryByRole("button", { name: "Download verifier log" }),
  ).toBeNull();
  expect(client.fetchApiTrial).not.toHaveBeenCalled();
});

it("still explains a failed execution that stored no error text", () => {
  render(
    <FailureTrace
      stage="agent"
      reason="run_result_missing"
      devUserId="dev-contributor"
    />,
  );

  expect(
    screen.getByText("The run ended without a readable result."),
  ).toBeVisible();
  expect(
    screen.queryByRole("button", { name: "Download verifier log" }),
  ).toBeNull();
});
