// @vitest-environment node
import { afterEach, beforeEach, expect, it, vi } from "vitest";

vi.mock("@/lib/usage-viewer", () => ({ usageViewer: vi.fn() }));

import { usageViewer } from "@/lib/usage-viewer";
import { POST } from "./route";

let lines: string[] = [];

beforeEach(() => {
  lines = [];
  vi.spyOn(console, "info").mockImplementation((line: string) => void lines.push(line));
});

afterEach(() => {
  vi.restoreAllMocks();
});

/** A page-view beacon as `sendPageView` posts it, to the host the browser addressed. */
function beacon(body: unknown) {
  return new Request("http://localhost:3000/api/usage/page-views", {
    method: "POST",
    headers: { "content-type": "application/json", host: "localhost:3000" },
    body: JSON.stringify(body),
  });
}

it("logs one page_view line naming the session's user, with no API call", async () => {
  vi.mocked(usageViewer).mockResolvedValue("user_01ALICE");
  const fetchSpy = vi.spyOn(globalThis, "fetch");

  const response = await POST(beacon({ path: "/runs/0b8e" }));

  expect(response.status).toBe(204);
  expect(lines).toEqual(['page_view {"path":"/runs/0b8e","user":"user_01ALICE"}']);
  expect(fetchSpy).not.toHaveBeenCalled();
  expect(vi.mocked(usageViewer).mock.calls[0][0].headers.get("host")).toBe("localhost:3000");
});

it("refuses a beacon with no session and logs nothing", async () => {
  vi.mocked(usageViewer).mockResolvedValue(null);

  const response = await POST(beacon({ path: "/runs" }));

  expect(response.status).toBe(401);
  expect(lines).toEqual([]);
});

it.each([{ path: "/runs?tab=1" }, { path: "runs" }, { page: "/runs" }, "/runs"])(
  "refuses %j, which is no bare path, and logs nothing",
  async (body) => {
    vi.mocked(usageViewer).mockResolvedValue("user_01ALICE");

    const response = await POST(beacon(body));

    expect(response.status).toBe(400);
    expect(lines).toEqual([]);
  },
);
