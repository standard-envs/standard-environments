import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";

import { DownloadTrace } from "./download-trace";
import { saveBlob } from "@/lib/download";

vi.mock("@/lib/download", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/download")>()),
  saveBlob: vi.fn(),
}));

const REMEDY =
  "The organization paying for this download has no prepaid credit left. Ask an owner to add credit in Settings → Usage, then retry.";

afterEach(() => {
  vi.unstubAllGlobals();
  vi.mocked(saveBlob).mockReset();
});

it("shows the HTTP 402 remedy in an alert and stays retryable", async () => {
  const fetchMock = vi
    .fn()
    .mockResolvedValueOnce(
      new Response(JSON.stringify({ detail: REMEDY }), {
        status: 402,
        headers: { "content-type": "application/json" },
      }),
    )
    .mockResolvedValueOnce(new Response("{}", { status: 200 }));
  vi.stubGlobal("fetch", fetchMock);
  render(<DownloadTrace trialId="t1" name="agent/trajectory.json" label="download" />);

  const button = screen.getByRole("button", { name: "download" });
  await userEvent.click(button);

  expect(await screen.findByRole("alert")).toHaveTextContent(REMEDY);
  expect(button).toBeEnabled();
  expect(saveBlob).not.toHaveBeenCalled();

  await userEvent.click(button);
  await waitFor(() => expect(saveBlob).toHaveBeenCalledTimes(1));
  expect(screen.queryByRole("alert")).toBeNull();
});

it("keeps the generic download failed label on non-402 errors", async () => {
  vi.stubGlobal("fetch", vi.fn(async () => new Response("boom", { status: 500 })));
  render(<DownloadTrace trialId="t1" name="agent/trajectory.json" label="download" />);

  await userEvent.click(screen.getByRole("button", { name: "download" }));

  expect(await screen.findByRole("button", { name: "download failed" })).toBeVisible();
  expect(screen.queryByRole("alert")).toBeNull();
});
