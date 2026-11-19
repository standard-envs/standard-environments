import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";

import { RunGroupBuildLogs } from "./run-group-build-logs";

const TRIAL = "589eafc6-6cfd-4a09-9be4-0d2a4e0c2f11";
const SOURCE = "sha256-1ba43482fd460a649cb67fb94__qptkoUT";
const LOG = `${SOURCE}/image-build-environment.jsonl`;
const TEXT = '{"event":"buildx","status":"failed","exit":1}';

const saveBlob = vi.hoisted(() => vi.fn());
vi.mock("@/lib/download", () => ({ saveBlob }));

afterEach(() => {
  vi.unstubAllGlobals();
  saveBlob.mockReset();
});

/** A 200 JSON response carrying *body*. */
function json(body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status: 200,
    headers: { "content-type": "application/json" },
  });
}

/** The API's own shapes: the build-logs listing, the content and download routes. */
async function api(url: string): Promise<Response> {
  const parsed = new URL(url, "http://test");
  if (parsed.pathname.endsWith("/files/build-logs")) {
    return json([{ phase: "agent", path: LOG, size_bytes: TEXT.length + 1 }]);
  }
  if (parsed.pathname.endsWith("/files/content")) {
    return json({
      path: LOG,
      media_type: "application/x-ndjson",
      size_bytes: TEXT.length + 1,
      modified_at: null,
      previewable: true,
      downloadable: true,
      truncated: false,
      text: `${TEXT}\n`,
    });
  }
  return new Response(`${TEXT}\n`, { status: 200 });
}

/** Render the Build log control for one trial over *fetchMock*; returns the fetch spy. */
function renderLogs(fetchMock: (url: string) => Promise<Response>) {
  const fetchSpy = vi.fn(fetchMock);
  vi.stubGlobal("fetch", fetchSpy);
  render(
    <QueryClientProvider
      client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
    >
      <RunGroupBuildLogs trialId={TRIAL} devUserId="dev-runner" />
    </QueryClientProvider>,
  );
  return fetchSpy;
}

/** Each request's route and the tree it asked for. */
function requests(fetchSpy: ReturnType<typeof vi.fn>) {
  return fetchSpy.mock.calls.map(([url]) => {
    const parsed = new URL(String(url), "http://test");
    return [parsed.pathname.split("/files")[1], parsed.searchParams.get("phase")];
  });
}

it("lists nothing until the Build log button is pressed, then views the log in place", async () => {
  const user = userEvent.setup();
  const fetchSpy = renderLogs(api);

  expect(fetchSpy).not.toHaveBeenCalled();
  await user.click(screen.getByRole("button", { name: "Build log" }));
  expect(await screen.findByText("image-build-environment.jsonl")).toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "View image-build-environment.jsonl" }));

  expect(await screen.findByText(TEXT)).toBeInTheDocument();
  expect(requests(fetchSpy)).toEqual([
    ["/build-logs", null],
    ["/content", "agent"],
  ]);
});

it("downloads the log from the agent tree", async () => {
  const user = userEvent.setup();
  const fetchSpy = renderLogs(api);

  await user.click(screen.getByRole("button", { name: "Build log" }));
  await user.click(
    await screen.findByRole("button", { name: "Download image-build-environment.jsonl" }),
  );

  await vi.waitFor(() => expect(saveBlob).toHaveBeenCalledTimes(1));
  expect(await (saveBlob.mock.calls[0][1] as Blob).text()).toBe(`${TEXT}\n`);
  expect(requests(fetchSpy).at(-1)).toEqual(["/download", "agent"]);
});

it("says so when the trial kept no build log", async () => {
  const user = userEvent.setup();
  renderLogs(async () => json([]));

  await user.click(screen.getByRole("button", { name: "Build log" }));

  expect(await screen.findByText("This run kept no build log.")).toBeInTheDocument();
});

it("shows a failed listing in place instead of saying no log was kept", async () => {
  const user = userEvent.setup();
  renderLogs(async () => new Response(JSON.stringify({ detail: "agent lane bucket unreachable" }), {
    status: 503,
    headers: { "content-type": "application/json" },
  }));

  await user.click(screen.getByRole("button", { name: "Build log" }));

  expect(await screen.findByRole("alert")).toHaveTextContent("Failed to list build logs");
  expect(screen.queryByText("This run kept no build log.")).not.toBeInTheDocument();
});

it("announces a failed download beside the button", async () => {
  const user = userEvent.setup();
  renderLogs(async (url) =>
    String(url).includes("/files/download") ? new Response("gone", { status: 503 }) : api(url),
  );

  await user.click(screen.getByRole("button", { name: "Build log" }));
  await user.click(
    await screen.findByRole("button", { name: "Download image-build-environment.jsonl" }),
  );

  expect(await screen.findByRole("alert")).toHaveTextContent("Download failed");
  expect(saveBlob).not.toHaveBeenCalled();
});
