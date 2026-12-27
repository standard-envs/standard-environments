import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, expect, it, vi } from "vitest";

import * as client from "@/data/client";
import * as trialStream from "@/data/trial-stream";
import { saveBlob } from "@/lib/download";
import { FailureTrace } from "./failure-trace";

vi.mock("@/data/client", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/data/client")>()),
  fetchApiTrial: vi.fn(),
}));
vi.mock("@/data/trial-stream", () => ({
  fetchTrialFileDownload: vi.fn(),
  fetchTrialFiles: vi.fn(),
}));
vi.mock("@/lib/download", () => ({ saveBlob: vi.fn() }));

beforeEach(() => {
  vi.mocked(client.fetchApiTrial).mockReset();
  vi.mocked(trialStream.fetchTrialFileDownload).mockReset();
  vi.mocked(trialStream.fetchTrialFiles).mockReset();
  vi.mocked(saveBlob).mockReset();
});

const TRIAL = "589eafc6-6cfd-4a09-9be4-0d2a4e0c2f11";
const TRIAL_FOLDER = "sha256-1ba43482fd460a649cb67fb94__k8htxN3";

/** The grader log downloads from the failed trial's own run folder. */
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

/** A 5xx root download fails instead of substituting a step log. */
it("does not fall back to a step log after a server error", async () => {
  vi.mocked(client.fetchApiTrial).mockResolvedValue({
    trial_name: TRIAL_FOLDER,
  } as Awaited<ReturnType<typeof client.fetchApiTrial>>);
  vi.mocked(trialStream.fetchTrialFileDownload).mockRejectedValue(
    new client.ApiRequestError("server", 500),
  );
  render(
    <FailureTrace
      stage="grader"
      reason="verifier_not_scored"
      message="the verifier refused"
      trialId={TRIAL}
      devUserId="dev-contributor"
      canReadRunFolder
    />,
  );

  await userEvent.click(
    screen.getByRole("button", { name: "Download verifier log" }),
  );

  expect(await screen.findByText("Download failed")).toBeVisible();
  expect(trialStream.fetchTrialFiles).not.toHaveBeenCalled();
});

/** A unique log in a later batch is still found. */
it("finds a verifier log after the first listing batch", async () => {
  const file = {
    filename: "verifier-test-stdout.txt",
    blob: new Blob(["later step"]),
  };
  const steps = ["one", "two", "three", "four", "five"];
  vi.mocked(client.fetchApiTrial).mockResolvedValue({
    trial_name: TRIAL_FOLDER,
  } as Awaited<ReturnType<typeof client.fetchApiTrial>>);
  vi.mocked(trialStream.fetchTrialFileDownload).mockImplementation(
    /** Serve only the fifth step's log; the root call fails. */
    async (_trialId, path) => {
      if (path.endsWith("/five/verifier/test-stdout.txt")) return file;
      throw new client.ApiRequestError("missing", 404);
    },
  );
  vi.mocked(trialStream.fetchTrialFiles).mockImplementation(
    /** Return the five-step tree with a stdout file only under five. */
    async (_trialId, directory) => {
      if (directory === `${TRIAL_FOLDER}/steps`) {
        return {
          files: [],
          truncated: false,
          directories: steps.map((step) => `${TRIAL_FOLDER}/steps/${step}`),
        };
      }
      if (directory.endsWith("/verifier")) {
        const hasStdout = directory.includes("/five/verifier");
        return {
          files: hasStdout
            ? [
                {
                  path: `${directory}/test-stdout.txt`,
                  mediaType: "text/plain",
                  sizeBytes: 12,
                  modifiedAt: null,
                  previewable: true,
                  downloadable: true,
                },
              ]
            : [],
          truncated: false,
          directories: [],
        };
      }
      return {
        files: [],
        truncated: false,
        directories: [`${directory}/verifier`],
      };
    },
  );
  render(
    <FailureTrace
      stage="grader"
      reason="verifier_not_scored"
      message="the verifier refused"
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
      `${TRIAL_FOLDER}/steps/five/verifier/test-stdout.txt`,
    ),
  );
  expect(saveBlob).toHaveBeenCalledWith(file.filename, file.blob);
});

/** An incomplete verifier listing could hide another log, so nothing is downloaded. */
it("refuses a step log when a verifier listing is incomplete", async () => {
  vi.mocked(client.fetchApiTrial).mockResolvedValue({
    trial_name: TRIAL_FOLDER,
  } as Awaited<ReturnType<typeof client.fetchApiTrial>>);
  vi.mocked(trialStream.fetchTrialFileDownload).mockRejectedValue(
    new client.ApiRequestError("missing", 404),
  );
  vi.mocked(trialStream.fetchTrialFiles).mockImplementation(
    /** One verifier has stdout; the second verifier listing is unavailable. */
    async (_trialId, directory) => ({
      files: directory.endsWith("/step-0/verifier")
        ? [
            {
              path: `${directory}/test-stdout.txt`,
              mediaType: "text/plain",
              sizeBytes: 12,
              modifiedAt: null,
              previewable: true,
              downloadable: true,
            },
          ]
        : [],
      truncated: false,
      unavailable: directory.endsWith("/step-one/verifier"),
      directories:
        directory === `${TRIAL_FOLDER}/steps`
          ? [`${TRIAL_FOLDER}/steps/step-0`, `${TRIAL_FOLDER}/steps/step-one`]
          : directory.endsWith("/verifier")
            ? []
            : [`${directory}/verifier`],
    }),
  );
  render(
    <FailureTrace
      stage="grader"
      reason="verifier_not_scored"
      message="the verifier refused"
      trialId={TRIAL}
      devUserId="dev-contributor"
      canReadRunFolder
    />,
  );

  await userEvent.click(
    screen.getByRole("button", { name: "Download verifier log" }),
  );

  expect(await screen.findByText("Download failed")).toBeVisible();
  expect(
    vi
      .mocked(trialStream.fetchTrialFileDownload)
      .mock.calls.some(([, path]) => path.includes("/steps/")),
  ).toBe(false);
  expect(saveBlob).not.toHaveBeenCalled();
});

/** An unavailable step listing could hide another log, so nothing is downloaded. */
it("refuses a step log when another step listing is unavailable", async () => {
  vi.mocked(client.fetchApiTrial).mockResolvedValue({
    trial_name: TRIAL_FOLDER,
  } as Awaited<ReturnType<typeof client.fetchApiTrial>>);
  vi.mocked(trialStream.fetchTrialFileDownload).mockRejectedValue(
    new client.ApiRequestError("missing", 404),
  );
  vi.mocked(trialStream.fetchTrialFiles).mockImplementation(
    /** One step has stdout; the second listing is unavailable. */
    async (_trialId, directory) => ({
      files: directory.endsWith("/verifier")
        ? [
            {
              path: `${directory}/test-stdout.txt`,
              mediaType: "text/plain",
              sizeBytes: 12,
              modifiedAt: null,
              previewable: true,
              downloadable: true,
            },
          ]
        : [],
      truncated: false,
      unavailable: directory.endsWith("/step-one"),
      directories:
        directory === `${TRIAL_FOLDER}/steps`
          ? [`${TRIAL_FOLDER}/steps/step-0`, `${TRIAL_FOLDER}/steps/step-one`]
          : directory.endsWith("/verifier")
            ? []
            : [`${directory}/verifier`],
    }),
  );
  render(
    <FailureTrace
      stage="grader"
      reason="verifier_not_scored"
      message="the verifier refused"
      trialId={TRIAL}
      devUserId="dev-contributor"
      canReadRunFolder
    />,
  );

  await userEvent.click(
    screen.getByRole("button", { name: "Download verifier log" }),
  );

  expect(await screen.findByText("Download failed")).toBeVisible();
  expect(
    vi
      .mocked(trialStream.fetchTrialFileDownload)
      .mock.calls.some(([, path]) => path.includes("/steps/")),
  ).toBe(false);
  expect(saveBlob).not.toHaveBeenCalled();
});

/** A truncated root step listing cannot prove a unique log either. */
it("refuses a step log when the root step listing is truncated", async () => {
  vi.mocked(client.fetchApiTrial).mockResolvedValue({
    trial_name: TRIAL_FOLDER,
  } as Awaited<ReturnType<typeof client.fetchApiTrial>>);
  vi.mocked(trialStream.fetchTrialFileDownload).mockRejectedValue(
    new client.ApiRequestError("missing", 404),
  );
  vi.mocked(trialStream.fetchTrialFiles).mockResolvedValue({
    files: [],
    truncated: true,
    directories: [`${TRIAL_FOLDER}/steps/step-0`],
  });
  render(
    <FailureTrace
      stage="grader"
      reason="verifier_not_scored"
      message="the verifier refused"
      trialId={TRIAL}
      devUserId="dev-contributor"
      canReadRunFolder
    />,
  );

  await userEvent.click(
    screen.getByRole("button", { name: "Download verifier log" }),
  );

  expect(await screen.findByText("Download failed")).toBeVisible();
  expect(trialStream.fetchTrialFiles).toHaveBeenCalledTimes(1);
  expect(saveBlob).not.toHaveBeenCalled();
});

/** An incomplete listing cannot prove a unique log, so nothing is downloaded. */
it("refuses a step log when its listing is truncated", async () => {
  vi.mocked(client.fetchApiTrial).mockResolvedValue({
    trial_name: TRIAL_FOLDER,
  } as Awaited<ReturnType<typeof client.fetchApiTrial>>);
  vi.mocked(trialStream.fetchTrialFileDownload).mockRejectedValue(
    new client.ApiRequestError("missing", 404),
  );
  vi.mocked(trialStream.fetchTrialFiles).mockImplementation(
    /** A truncated step listing hides a possible second verifier. */
    async (_trialId, directory) => ({
      files: [],
      truncated: directory.endsWith("/step-0"),
      directories:
        directory === `${TRIAL_FOLDER}/steps`
          ? [`${TRIAL_FOLDER}/steps/step-0`]
          : [`${directory}/verifier`],
    }),
  );
  render(
    <FailureTrace
      stage="grader"
      reason="verifier_not_scored"
      message="the verifier refused"
      trialId={TRIAL}
      devUserId="dev-contributor"
      canReadRunFolder
    />,
  );

  await userEvent.click(
    screen.getByRole("button", { name: "Download verifier log" }),
  );

  expect(await screen.findByText("Download failed")).toBeVisible();
  expect(
    vi
      .mocked(trialStream.fetchTrialFileDownload)
      .mock.calls.some(([, path]) => path.includes("/steps/")),
  ).toBe(false);
  expect(saveBlob).not.toHaveBeenCalled();
});

/** A failed step listing stops the sibling workers taking more steps. */
it("stops sibling listings after a step listing fails", async () => {
  const requested: string[] = [];
  const steps = Array.from({ length: 100 }, (_, index) => `step-${index}`);
  vi.mocked(client.fetchApiTrial).mockResolvedValue({
    trial_name: TRIAL_FOLDER,
  } as Awaited<ReturnType<typeof client.fetchApiTrial>>);
  vi.mocked(trialStream.fetchTrialFileDownload).mockRejectedValue(
    new client.ApiRequestError("missing", 404),
  );
  vi.mocked(trialStream.fetchTrialFiles).mockImplementation(
    /** Fail one step listing and record the rest. */
    async (_trialId, directory) => {
      requested.push(directory);
      if (directory.endsWith("/step-1")) throw new Error("listing failed");
      if (directory === `${TRIAL_FOLDER}/steps`) {
        return {
          files: [],
          truncated: false,
          directories: steps.map((step) => `${TRIAL_FOLDER}/steps/${step}`),
        };
      }
      return {
        files: [],
        truncated: false,
        directories: [`${directory}/verifier`],
      };
    },
  );
  render(
    <FailureTrace
      stage="grader"
      reason="verifier_not_scored"
      message="the verifier refused"
      trialId={TRIAL}
      devUserId="dev-contributor"
      canReadRunFolder
    />,
  );

  await userEvent.click(
    screen.getByRole("button", { name: "Download verifier log" }),
  );

  expect(await screen.findByText("Download failed")).toBeVisible();
  expect(requested.filter((path) => path.includes("/steps/step-")).length).toBeLessThan(
    100,
  );
});

/** The traversal stops after two stdout logs, before later task-controlled steps. */
it("stops listing steps after the second verifier log", async () => {
  const requested: string[] = [];
  const steps = Array.from({ length: 100 }, (_, index) => `step-${index}`);
  vi.mocked(client.fetchApiTrial).mockResolvedValue({
    trial_name: TRIAL_FOLDER,
  } as Awaited<ReturnType<typeof client.fetchApiTrial>>);
  vi.mocked(trialStream.fetchTrialFileDownload).mockRejectedValue(
    new client.ApiRequestError("missing", 404),
  );
  vi.mocked(trialStream.fetchTrialFiles).mockImplementation(
    /** Record every listing and give the first two steps a stdout file. */
    async (_trialId, directory) => {
      requested.push(directory);
      if (directory === `${TRIAL_FOLDER}/steps`) {
        return {
          files: [],
          truncated: false,
          directories: steps.map((step) => `${TRIAL_FOLDER}/steps/${step}`),
        };
      }
      if (directory.endsWith("/verifier")) {
        const hasStdout = /\/step-(0|1)\/verifier$/.test(directory);
        return {
          files: hasStdout
            ? [
                {
                  path: `${directory}/test-stdout.txt`,
                  mediaType: "text/plain",
                  sizeBytes: 12,
                  modifiedAt: null,
                  previewable: true,
                  downloadable: true,
                },
              ]
            : [],
          truncated: false,
          directories: [],
        };
      }
      return {
        files: [],
        truncated: false,
        directories: [`${directory}/verifier`],
      };
    },
  );
  render(
    <FailureTrace
      stage="grader"
      reason="verifier_not_scored"
      message="the verifier refused"
      trialId={TRIAL}
      devUserId="dev-contributor"
      canReadRunFolder
    />,
  );

  await userEvent.click(
    screen.getByRole("button", { name: "Download verifier log" }),
  );

  expect(await screen.findByText("Download failed")).toBeVisible();
  const stepListings = requested.filter((directory) =>
    directory.includes("/steps/step-"),
  );
  expect(stepListings.length).toBeLessThan(10);
});

/** Two step logs cannot be attributed to one failure; the download fails instead. */
it("refuses to pick between two step verifier logs", async () => {
  vi.mocked(client.fetchApiTrial).mockResolvedValue({
    trial_name: TRIAL_FOLDER,
  } as Awaited<ReturnType<typeof client.fetchApiTrial>>);
  vi.mocked(trialStream.fetchTrialFileDownload).mockRejectedValue(
    new client.ApiRequestError("missing", 404),
  );
  vi.mocked(trialStream.fetchTrialFiles).mockImplementation(
    /** Serve the step folder; its listing names the verifier log file. */
    async (_trialId, directory) => ({
      files: directory.endsWith("/verifier")
        ? [
            {
              path: `${directory}/test-stdout.txt`,
              mediaType: "text/plain",
              sizeBytes: 12,
              modifiedAt: null,
              previewable: true,
              downloadable: true,
            },
          ]
        : [],
      truncated: false,
      directories:
        directory === `${TRIAL_FOLDER}/steps`
          ? [`${TRIAL_FOLDER}/steps/one`, `${TRIAL_FOLDER}/steps/two`]
          : directory.endsWith("/verifier")
            ? []
            : [`${directory}/verifier`],
    }),
  );
  render(
    <FailureTrace
      stage="grader"
      reason="verifier_not_scored"
      message="the verifier refused"
      trialId={TRIAL}
      devUserId="dev-contributor"
      canReadRunFolder
    />,
  );

  await userEvent.click(
    screen.getByRole("button", { name: "Download verifier log" }),
  );

  expect(await screen.findByText("Download failed")).toBeVisible();
  expect(
    vi
      .mocked(trialStream.fetchTrialFileDownload)
      .mock.calls.some(([, path]) => path.includes("/steps/")),
  ).toBe(false);
  expect(saveBlob).not.toHaveBeenCalled();
});

/** A step-only log is found from the run folder listing, not guessed from text. */
it("finds a failed step's verifier log from the folder listing", async () => {
  const file = {
    filename: "verifier-test-stdout.txt",
    blob: new Blob(["step refused"]),
  };
  vi.mocked(client.fetchApiTrial).mockResolvedValue({
    trial_name: TRIAL_FOLDER,
  } as Awaited<ReturnType<typeof client.fetchApiTrial>>);
  vi.mocked(trialStream.fetchTrialFileDownload).mockImplementation(
    /** Serve only the step log; the root call fails. */
    async (_trialId, path) => {
      if (path.includes("/steps/tests:unit/verifier/test-stdout.txt")) return file;
      throw new client.ApiRequestError("missing", 404);
    },
  );
  vi.mocked(trialStream.fetchTrialFiles).mockImplementation(
    /** Serve the step folder; its listing names the verifier log file. */
    async (_trialId, directory) => ({
      files: directory.endsWith("/verifier")
        ? [
            {
              path: `${directory}/test-stdout.txt`,
              mediaType: "text/plain",
              sizeBytes: 12,
              modifiedAt: null,
              previewable: true,
              downloadable: true,
            },
          ]
        : [],
      truncated: false,
      directories:
        directory === `${TRIAL_FOLDER}/steps`
          ? [`${TRIAL_FOLDER}/steps/tests:unit`]
          : directory === `${TRIAL_FOLDER}/steps/tests:unit`
            ? [`${directory}/verifier`]
            : [],
    }),
  );
  render(
    <FailureTrace
      stage="grader"
      reason="verifier_not_scored"
      message="step tests:unit: [verifier] NOT SCORED: the check broke"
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
      `${TRIAL_FOLDER}/steps/tests:unit/verifier/test-stdout.txt`,
    ),
  );
  expect(saveBlob).toHaveBeenCalledWith(file.filename, file.blob);
});

/** A grader exception keeps its retained verifier log available. */
it("offers the verifier log for any grader failure with a linked trial", () => {
  render(
    <FailureTrace
      stage="grader"
      reason="grader_exception"
      message="RuntimeError: the grader could not prepare its evidence"
      trialId={TRIAL}
      devUserId="dev-contributor"
      canReadRunFolder
    />,
  );

  expect(
    screen.getByRole("button", { name: "Download verifier log" }),
  ).toBeVisible();
});

/** An agent failure never offers the verifier log, even with a linked trial. */
it("withholds the verifier log from an agent failure", () => {
  render(
    <FailureTrace
      stage="agent"
      reason="runner_transport"
      message="the runner dropped the stream"
      trialId={TRIAL}
      devUserId="dev-contributor"
      canReadRunFolder
    />,
  );

  expect(
    screen.queryByRole("button", { name: "Download verifier log" }),
  ).toBeNull();
});

/** Only a grading-stage refusal claims the reference solution is defective. */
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

/** A viewer without the run folder gets no download control. */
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

/** A stage-and-reason failure keeps its meaning without stored text. */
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

/** Live agent_no_model_calls rows explain the missing call without a verifier log. */
it("explains an agent_no_model_calls failure without claiming a cause", () => {
  const { rerender } = render(
    <FailureTrace
      taskLabel="roll-call"
      stage="agent"
      reason="agent_no_model_calls"
      message={null}
      trialId={TRIAL}
      devUserId="dev-contributor"
      canReadRunFolder
    />,
  );

  expect(
    screen.getByText("roll-call · agent failed · agent_no_model_calls"),
  ).toBeVisible();
  expect(
    screen.getByText("No successful model call was recorded."),
  ).toBeVisible();
  expect(screen.queryByText(/unrecognized reason/)).toBeNull();
  expect(
    screen.queryByRole("button", { name: "Download verifier log" }),
  ).toBeNull();

  rerender(
    <FailureTrace
      taskLabel="roll-call"
      stage="agent"
      reason="agent_no_model_calls"
      message="429 Too Many Requests"
      trialId={TRIAL}
      devUserId="dev-contributor"
      canReadRunFolder
    />,
  );

  expect(
    screen.getByText("No successful model call was recorded."),
  ).toBeVisible();
  expect(screen.getByText("429 Too Many Requests")).toBeVisible();
  expect(screen.queryByText(/rate-limited/)).toBeNull();
});
