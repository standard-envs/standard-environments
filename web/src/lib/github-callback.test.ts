import { afterEach, expect, it, vi } from "vitest";

import { startPullRequest } from "@/data/prompt-workspaces-client";
import { githubStart } from "@/data/repo-sources-client";

afterEach(() => vi.unstubAllGlobals());

it("sends this page's own callback with both GitHub sign-ins", async () => {
  const fetchMock = vi.fn(async () =>
    Response.json({ authorize_url: "https://github.com/login/oauth/authorize", install_url: "x" }),
  );
  vi.stubGlobal("fetch", fetchMock);
  const callback = `${window.location.origin}/github/callback`;

  await githubStart();
  await startPullRequest("5d0c1e2f-0000-4000-8000-00000000c0de");

  for (const [url] of fetchMock.mock.calls as unknown as [string][]) {
    expect(new URL(url, window.location.origin).searchParams.get("callback")).toBe(callback);
  }
  expect(fetchMock).toHaveBeenCalledTimes(2);
});
