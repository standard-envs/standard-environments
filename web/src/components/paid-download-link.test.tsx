import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";

import { PaidDownloadLink } from "./paid-download-link";
import { contentDispositionFilename, saveBlob } from "@/lib/download";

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
  expect(saveBlob).not.toHaveBeenCalled();
  expect(fetchMock).toHaveBeenCalledTimes(1);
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

  await waitFor(() => expect(saveBlob).toHaveBeenCalledTimes(1));
  expect(vi.mocked(saveBlob).mock.calls[0]?.[0]).toBe("task-t1.tar.gz");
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
  expect(saveBlob).not.toHaveBeenCalled();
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
  await waitFor(() => expect(saveBlob).toHaveBeenCalledTimes(1));
  expect(onError).toHaveBeenLastCalledWith(null);
});
