import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { PaidDownloadLink, useScopedDownloadError } from "./paid-download-link";
import { contentDispositionFilename } from "@/lib/download";

const REMEDY =
  "The organization paying for this download has no prepaid credit left. Ask an owner to add credit in Settings → Usage, then retry.";

let savedNames: string[] = [];

beforeEach(() => {
  savedNames = [];
  vi.stubGlobal("URL", Object.assign(URL, {
    createObjectURL: vi.fn(() => "blob:test"),
    revokeObjectURL: vi.fn(),
  }));
  vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(function (this: HTMLAnchorElement) {
    savedNames.push(this.download);
  });
});

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  delete (window as { showSaveFilePicker?: unknown }).showSaveFilePicker;
});

it("parses plain and RFC 5987 Content-Disposition filenames safely", () => {
  expect(contentDispositionFilename('attachment; filename="task-1.tar.gz"')).toBe("task-1.tar.gz");
  expect(contentDispositionFilename("attachment; filename=\"source\"; filename*=UTF-8''dir%2Ffile%201.txt")).toBe("file 1.txt");
  expect(contentDispositionFilename('attachment; filename="../../etc/passwd"')).toBe("passwd");
  expect(contentDispositionFilename(null)).toBeNull();
});

it("surfaces HTTP 402 detail inline on plain left-click without saving a blob", async () => {
  const fetchMock = vi.fn(
    async () =>
      new Response(JSON.stringify({ detail: REMEDY }), {
        status: 402,
        headers: { "content-type": "application/json" },
      }),
  );
  vi.stubGlobal("fetch", fetchMock);
  render(
    <PaidDownloadLink href="/api/ge/tasks/t1/archive" fallbackFilename="task-t1.tar.gz">
      Download bundle
    </PaidDownloadLink>,
  );

  await userEvent.click(screen.getByRole("link", { name: "Download bundle" }));

  expect(await screen.findByRole("alert")).toHaveTextContent(REMEDY);
  expect(savedNames).toEqual([]);
  expect(fetchMock).toHaveBeenCalledTimes(1);
});

it("links Settings → Usage inside PaidDownloadLink alert when Usage is installed", async () => {
  vi.resetModules();
  vi.doMock("@/app/(app)/settings/settings-extensions", () => ({
    EXTRA_SETTINGS_SECTIONS: [{ id: "usage", label: "Usage", audience: "all" }],
  }));
  const fetchMock = vi.fn(
    async () =>
      new Response(JSON.stringify({ detail: REMEDY }), {
        status: 402,
        headers: { "content-type": "application/json" },
      }),
  );
  vi.stubGlobal("fetch", fetchMock);
  try {
    const { PaidDownloadLink: HostedPaidDownloadLink } = await import("./paid-download-link");
    render(
      <HostedPaidDownloadLink href="/api/ge/tasks/t1/archive" fallbackFilename="task-t1.tar.gz">
        Download hosted bundle
      </HostedPaidDownloadLink>,
    );
    await userEvent.click(screen.getByRole("link", { name: "Download hosted bundle" }));
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(REMEDY);
    expect(screen.getByRole("link", { name: "Settings → Usage" })).toHaveAttribute(
      "href",
      "/settings?section=usage#balance",
    );
  } finally {
    vi.doUnmock("@/app/(app)/settings/settings-extensions");
    vi.resetModules();
  }
});

it("fetches a successful API download once and saves with Content-Disposition filename", async () => {
  const fetchMock = vi.fn(
    async () =>
      new Response("gz-bytes", {
        status: 200,
        headers: { "content-disposition": 'attachment; filename="task-t1.tar.gz"' },
      }),
  );
  vi.stubGlobal("fetch", fetchMock);
  render(
    <PaidDownloadLink href="/api/ge/tasks/t1/archive" fallbackFilename="fallback.tar.gz">
      Download bundle
    </PaidDownloadLink>,
  );

  await userEvent.click(screen.getByRole("link", { name: "Download bundle" }));

  await waitFor(() => expect(savedNames).toEqual(["task-t1.tar.gz"]));
  expect(fetchMock).toHaveBeenCalledTimes(1);
});

it("falls back cleanly when a non-402 API error has no JSON detail", async () => {
  vi.stubGlobal("fetch", vi.fn(async () => new Response("missing", { status: 404 })));
  render(
    <PaidDownloadLink href="/api/ge/mcp-catalog/s/archive" fallbackFilename="s.tar.gz">
      Download source
    </PaidDownloadLink>,
  );

  await userEvent.click(screen.getByRole("link", { name: "Download source" }));

  expect(await screen.findByRole("alert")).toHaveTextContent("Download failed with HTTP 404");
  expect(savedNames).toEqual([]);
});

it("leaves external GitHub archive links and modifier-clicks unintercepted", async () => {
  const fetchMock = vi.fn();
  vi.stubGlobal("fetch", fetchMock);
  const prevent = vi.fn();
  render(
    <div>
      <PaidDownloadLink
        href="https://github.com/example/repo/archive/abc.tar.gz"
        fallbackFilename="repo.tar.gz"
      >
        GitHub archive
      </PaidDownloadLink>
      <PaidDownloadLink href="/api/ge/tasks/t1/archive" fallbackFilename="task-t1.tar.gz">
        API archive
      </PaidDownloadLink>
    </div>,
  );

  const github = screen.getByRole("link", { name: "GitHub archive" });
  github.addEventListener("click", (event) => {
    prevent(event.defaultPrevented);
    event.preventDefault();
  });
  await userEvent.click(github);
  expect(prevent).toHaveBeenCalledWith(false);
  expect(fetchMock).not.toHaveBeenCalled();

  const user = userEvent.setup();
  const api = screen.getByRole("link", { name: "API archive" });
  api.addEventListener("click", (event) => {
    prevent(event.defaultPrevented);
    event.preventDefault();
  });
  await user.keyboard("{Control>}");
  await user.click(api);
  await user.keyboard("{/Control}");
  expect(prevent).toHaveBeenLastCalledWith(false);
  expect(fetchMock).not.toHaveBeenCalled();
});

it("delivers errors to onError and clears them when retried", async () => {
  const onError = vi.fn();
  const fetchMock = vi
    .fn()
    .mockResolvedValueOnce(
      new Response(JSON.stringify({ detail: REMEDY }), {
        status: 402,
        headers: { "content-type": "application/json" },
      }),
    )
    .mockResolvedValueOnce(new Response("ok", { status: 200 }));
  vi.stubGlobal("fetch", fetchMock);
  render(
    <PaidDownloadLink
      href="/api/ge/task-qa/sessions/s1/artifacts/0"
      fallbackFilename="artifact-0"
      onError={onError}
    >
      NATIVE trace 1
    </PaidDownloadLink>,
  );

  const link = screen.getByRole("link", { name: "NATIVE trace 1" });
  await userEvent.click(link);
  await waitFor(() => expect(onError).toHaveBeenLastCalledWith(REMEDY));
  expect(screen.queryByRole("alert")).toBeNull();

  await userEvent.click(link);
  await waitFor(() => expect(savedNames).toEqual(["artifact-0"]));
  expect(onError).toHaveBeenLastCalledWith(null);
});

it("streams large successful downloads through showSaveFilePicker without buffering a Blob", async () => {
  const written: Uint8Array[] = [];
  const writable = new WritableStream<Uint8Array>({
    write(chunk) {
      written.push(chunk);
    },
  });
  const picker = vi.fn(async () => ({ createWritable: async () => writable }));
  Object.defineProperty(window, "showSaveFilePicker", { configurable: true, value: picker });
  const bytes = new TextEncoder().encode("streamed-gz");
  const response = new Response(
    new ReadableStream<Uint8Array>({
      start(controller) {
        controller.enqueue(bytes);
        controller.close();
      },
    }),
    { status: 200, headers: { "content-disposition": 'attachment; filename="task-1.tar.gz"' } },
  );
  const blobSpy = vi.spyOn(response, "blob");
  vi.stubGlobal("fetch", vi.fn(async () => response));

  render(
    <PaidDownloadLink href="/api/ge/tasks/t1/archive" fallbackFilename="fallback.tar.gz">
      Download bundle
    </PaidDownloadLink>,
  );
  await userEvent.click(screen.getByRole("link", { name: "Download bundle" }));
  await waitFor(() => expect(picker).toHaveBeenCalledWith({ suggestedName: "task-1.tar.gz" }));
  await waitFor(() => expect(written).toHaveLength(1));
  expect(new TextDecoder().decode(written[0])).toBe("streamed-gz");
  expect(blobSpy).not.toHaveBeenCalled();
  expect(savedNames).toEqual([]);
});

it("cancels the stream quietly on picker AbortError and falls back to saveBlob on SecurityError", async () => {
  const cancelAbort = vi.fn(async () => {});
  const abortStream = new ReadableStream<Uint8Array>({ cancel: cancelAbort });
  Object.defineProperty(window, "showSaveFilePicker", {
    configurable: true,
    value: vi.fn().mockRejectedValueOnce(new DOMException("cancelled", "AbortError"))
      .mockRejectedValueOnce(new DOMException("expired", "SecurityError")),
  });
  const fetchMock = vi
    .fn()
    .mockResolvedValueOnce(new Response(abortStream, { status: 200 }))
    .mockResolvedValueOnce(new Response("fallback-bytes", { status: 200 }));
  vi.stubGlobal("fetch", fetchMock);

  render(
    <PaidDownloadLink href="/api/ge/tasks/t1/archive" fallbackFilename="task-1.tar.gz">
      Download bundle
    </PaidDownloadLink>,
  );
  const link = screen.getByRole("link", { name: "Download bundle" });
  await userEvent.click(link);
  await waitFor(() => expect(cancelAbort).toHaveBeenCalledTimes(1));
  expect(screen.queryByRole("alert")).toBeNull();
  expect(savedNames).toEqual([]);

  await userEvent.click(link);
  await waitFor(() => expect(savedNames).toEqual(["task-1.tar.gz"]));
});

/** Answer every download with the prepaid refusal. */
function refuse() {
  return Response.json({ detail: REMEDY }, { status: 402 });
}

/** Hold each download open so a test decides when it is refused. */
function heldRefusals() {
  const refusals: (() => void)[] = [];
  vi.stubGlobal("fetch", vi.fn(() => new Promise<Response>((resolve) => {
    refusals.push(() => resolve(refuse()));
  })));
  return refusals;
}

it("drops an inline failure when the link moves to another file and does not bring it back", async () => {
  vi.stubGlobal("fetch", vi.fn(async () => refuse()));
  /** The same link, pointed at one file or another. */
  const link = (file: string) => (
    <PaidDownloadLink href={`/api/ge/files/${file}`} fallbackFilename={file}>Raw</PaidDownloadLink>
  );
  const view = render(link("a"));
  await userEvent.click(screen.getByRole("link", { name: "Raw" }));
  expect(await screen.findByRole("alert")).toHaveTextContent(REMEDY);

  view.rerender(link("b"));
  expect(screen.queryByRole("alert")).toBeNull();
  view.rerender(link("a"));
  expect(screen.queryByRole("alert")).toBeNull();
});

it("ignores a failure that arrives after the link moved to another file", async () => {
  const refusals = heldRefusals();
  /** The same link, pointed at one file or another. */
  const link = (file: string) => (
    <PaidDownloadLink href={`/api/ge/files/${file}`} fallbackFilename={file}>Raw</PaidDownloadLink>
  );
  const view = render(link("a"));
  await userEvent.click(screen.getByRole("link", { name: "Raw" }));
  view.rerender(link("b"));
  await act(async () => refusals[0]!());
  expect(screen.queryByRole("alert")).toBeNull();
});

/** A page whose links report outside themselves, as the harness list does. */
function ScopedPage({ page, files }: { page: string; files: readonly string[] }) {
  const [error, setError] = useScopedDownloadError(page);
  return (
    <>
      {files.map((file) => (
        <PaidDownloadLink key={file} href={`/api/ge/files/${file}`} fallbackFilename={file} onError={setError}>
          {file}
        </PaidDownloadLink>
      ))}
      {error ? <p role="alert">{error}</p> : null}
    </>
  );
}

it("ignores a failure from a link its page has since removed", async () => {
  const refusals = heldRefusals();
  const view = render(<ScopedPage page="1" files={["a"]} />);
  await userEvent.click(screen.getByRole("link", { name: "a" }));
  view.rerender(<ScopedPage page="2" files={["b"]} />);
  await act(async () => refusals[0]!());
  expect(screen.queryByRole("alert")).toBeNull();

  await userEvent.click(screen.getByRole("link", { name: "b" }));
  await act(async () => refusals[1]!());
  expect(screen.getByRole("alert")).toHaveTextContent(REMEDY);
});

it("downloads another file while the first is still running, and each file only once", async () => {
  const refusals = heldRefusals();
  /** The same link, pointed at one file or another. */
  const link = (file: string) => (
    <PaidDownloadLink href={`/api/ge/files/${file}`} fallbackFilename={file}>Raw</PaidDownloadLink>
  );
  const view = render(link("a"));
  const raw = screen.getByRole("link", { name: "Raw" });
  await userEvent.click(raw);
  await userEvent.click(raw);
  expect(fetch).toHaveBeenCalledTimes(1);

  view.rerender(link("b"));
  await userEvent.click(raw);
  expect(fetch).toHaveBeenCalledTimes(2);
  await act(async () => refusals[0]!());
  await userEvent.click(raw);
  expect(fetch).toHaveBeenCalledTimes(2);
});
