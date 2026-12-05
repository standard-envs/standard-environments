import { afterEach, expect, it, vi } from "vitest";

import {
  fetchTraceLaneTrajectory,
  normalizeTraceUploadFiles,
  uploadTraceGroup,
} from "./traces-client";

/** Answer the lane display route with *steps* fragments for a display that says it holds *stepCount*. */
function serveDisplay(steps: number, stepCount: number) {
  vi.stubGlobal("fetch", vi.fn(async () => new Response(JSON.stringify({
    metadata: { schema_version: "ATIF-v1.5", agent: { name: "codex" }, session_id: "lead", step_count: stepCount },
    chunks: Array.from({ length: steps }, (_, index) => ({
      chunk_index: index, step_index: index, part_index: 0, part_count: 1,
      content: JSON.stringify({ step_id: index + 1, source: "agent", message: `step ${index + 1}` }),
    })),
    total_bytes: 256,
  }), { status: 200 })));
}

afterEach(() => vi.unstubAllGlobals());

it("decodes a lane's whole display into the trajectory the viewer plays", async () => {
  serveDisplay(2, 2);

  const trajectory = await fetchTraceLaneTrajectory("lane-1");

  expect(trajectory.session_id).toBe("lead");
  expect(trajectory.steps.map((step) => step.message)).toEqual(["step 1", "step 2"]);
});

it("refuses a display holding fewer steps than it declares instead of playing a cut transcript", async () => {
  serveDisplay(1, 2);

  await expect(fetchTraceLaneTrajectory("lane-1")).rejects.toThrow("Incomplete prepared trajectory.");
});

it("normalizes wrapper folders across trace layouts without stripping Harbor trial or Antigravity .system_generated", () => {
  const b = new Blob(["{}"]);
  expect(normalizeTraceUploadFiles([
    { path: "/export/abc.jsonl", file: b },
    { path: "/export/abc/subagents/lane.jsonl", file: b },
    { path: "/export/.DS_Store", file: b },
  ]).map((item) => item.path)).toEqual(["abc.jsonl", "abc/subagents/lane.jsonl"]);

  expect(normalizeTraceUploadFiles([
    { path: "codex-home/sessions/2026/12/04/rollout-1.jsonl", file: b },
  ]).map((item) => item.path)).toEqual(["sessions/2026/12/04/rollout-1.jsonl"]);

  expect(normalizeTraceUploadFiles([
    { path: "sessions/2026/12/04/rollout-1.jsonl", file: b },
  ]).map((item) => item.path)).toEqual(["sessions/2026/12/04/rollout-1.jsonl"]);

  expect(normalizeTraceUploadFiles([
    { path: "agy/brain/lead/.system_generated/logs/transcript_full.jsonl", file: b },
    { path: "agy/brain/lane/.system_generated/logs/transcript_full.jsonl", file: b },
  ]).map((item) => item.path)).toEqual([
    "brain/lead/.system_generated/logs/transcript_full.jsonl",
    "brain/lane/.system_generated/logs/transcript_full.jsonl",
  ]);

  expect(normalizeTraceUploadFiles([
    { path: "trial-1/trajectory.json", file: b },
  ]).map((item) => item.path)).toEqual(["trial-1/trajectory.json"]);

  expect(normalizeTraceUploadFiles([
    { path: "job-1/trial-1/trajectory.json", file: b },
  ]).map((item) => item.path)).toEqual(["trial-1/trajectory.json"]);

  expect(normalizeTraceUploadFiles([
    { path: ".cursor/projects/demo/agent-transcripts/id1/id1.jsonl", file: b },
  ]).map((item) => item.path)).toEqual(["projects/demo/agent-transcripts/id1/id1.jsonl"]);

  // A wrapper folder literally named `projects` holding a Claude session must still strip.
  expect(normalizeTraceUploadFiles([
    { path: "projects/sess-1.jsonl", file: b },
  ]).map((item) => item.path)).toEqual(["sess-1.jsonl"]);
});

it("filters recognized Claude sidecars beneath an existing lead while keeping unexpected files", () => {
  const b = new Blob(["{}"]);
  expect(normalizeTraceUploadFiles([
    { path: "demo/lead.jsonl", file: b },
    { path: "demo/lead/subagents/a.jsonl", file: b },
    { path: "demo/lead/subagents/a.meta.json", file: b },
    { path: "demo/lead/tool-results/result.txt", file: b },
    { path: "demo/lead/tool-results/nested/out.txt", file: b },
  ]).map((item) => item.path)).toEqual(["lead.jsonl", "lead/subagents/a.jsonl"]);

  expect(normalizeTraceUploadFiles([
    { path: "lead.jsonl", file: b },
    { path: "lead/subagents/a.meta.json", file: b },
    { path: "lead/tool-results/result.txt", file: b },
    { path: "lead/notes.txt", file: b },
    { path: "orphan/tool-results/result.txt", file: b },
  ]).map((item) => item.path)).toEqual(["lead.jsonl", "lead/notes.txt", "orphan/tool-results/result.txt"]);
});

it("uploads a trace group through POST /uploads, paginated signed-put targets with length header, and finalize", async () => {
  const lead = new Blob(['{"lead":1}\n']);
  const lane = new Blob(['{"lane":2}\n']);
  const calls: { url: string; method: string; headers?: Record<string, string>; credentials?: RequestCredentials }[] = [];
  const created = {
    group_id: "g-1", folder_id: "f-1", label: "my-run", source: "claude-code",
    status: "uploaded", failure: null, uploaded_at: "2026-12-05T10:00:00Z", byte_count: lead.size + lane.size, lane_count: 2,
  };
  let createBody: unknown = null;

  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    const method = init?.method ?? "GET";
    const headers = init?.headers ? Object.fromEntries(new Headers(init.headers).entries()) : undefined;
    calls.push({ url, method, headers, credentials: init?.credentials });
    if (method === "POST" && url.endsWith("/uploads")) {
      createBody = JSON.parse(String(init?.body));
      return new Response(JSON.stringify({
        session_id: "s-1", expires_at: "2026-12-06T10:00:00Z", file_count: 2, needed_count: 2, needed_bytes: lead.size + lane.size,
      }), { status: 201 });
    }
    if (method === "GET" && url.includes("/uploads/s-1/targets?start=0")) {
      return new Response(JSON.stringify({
        items: [{ ordinal: 0, path: "abc.jsonl", size: lead.size, protocol: "signed-put", url: "https://storage.googleapis.com/cas/s-1-0" }],
        next_start: 1,
      }), { status: 200 });
    }
    if (method === "GET" && url.includes("/uploads/s-1/targets?start=1")) {
      return new Response(JSON.stringify({
        items: [{ ordinal: 1, path: "abc/subagents/sub.jsonl", size: lane.size, protocol: "signed-put", url: "https://storage.googleapis.com/cas/s-1-1" }],
        next_start: null,
      }), { status: 200 });
    }
    if (method === "PUT" && url === "https://storage.googleapis.com/cas/s-1-0") {
      return new Response(null, { status: 200 });
    }
    if (method === "PUT" && url === "https://storage.googleapis.com/cas/s-1-1") {
      return new Response(null, { status: 200 });
    }
    if (method === "POST" && url.endsWith("/uploads/s-1/finalize")) {
      return new Response(JSON.stringify(created), { status: 201 });
    }
    throw new Error(`Unexpected fetch ${method} ${url}`);
  }));

  const stages: string[] = [];
  const result = await uploadTraceGroup({
    folderId: "f-1",
    label: "my-run",
    files: [
      { path: "wrap/abc.jsonl", file: lead },
      { path: "wrap/abc/subagents/sub.jsonl", file: lane },
    ],
    onProgress: (stage) => stages.push(stage.phase),
  });

  expect(result).toEqual(created);
  expect(createBody).toEqual({
    kind: "trace_group",
    folder_id: "f-1",
    label: "my-run",
    files: [
      { path: "abc.jsonl", digest: expect.stringMatching(/^sha256:[a-f0-9]{64}$/), size: lead.size, executable: false },
      { path: "abc/subagents/sub.jsonl", digest: expect.stringMatching(/^sha256:[a-f0-9]{64}$/), size: lane.size, executable: false },
    ],
  });
  const puts = calls.filter((call) => call.method === "PUT");
  expect(puts).toHaveLength(2);
  expect(puts[0]).toMatchObject({
    url: "https://storage.googleapis.com/cas/s-1-0",
    credentials: "omit",
    headers: { "x-goog-content-length-range": `${lead.size},${lead.size}` },
  });
  expect(puts[1]).toMatchObject({
    url: "https://storage.googleapis.com/cas/s-1-1",
    credentials: "omit",
    headers: { "x-goog-content-length-range": `${lane.size},${lane.size}` },
  });
  expect(stages).toEqual(["hashing", "uploading", "uploading", "finalizing"]);
});

it("uploads through the API PUT endpoint when the store uses protocol put", async () => {
  const lead = new Blob(['{"lead":1}\n']);
  const puts: string[] = [];
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    const method = init?.method ?? "GET";
    if (method === "POST" && url.endsWith("/uploads")) {
      return new Response(JSON.stringify({
        session_id: "s-local", expires_at: "2026-12-06T10:00:00Z", file_count: 1, needed_count: 1, needed_bytes: lead.size,
      }), { status: 201 });
    }
    if (method === "GET" && url.includes("/uploads/s-local/targets")) {
      return new Response(JSON.stringify({
        items: [{ ordinal: 0, path: "lead.jsonl", size: lead.size, protocol: "put", url: "/uploads/s-local/files/0" }],
        next_start: null,
      }), { status: 200 });
    }
    if (method === "PUT" && url.endsWith("/uploads/s-local/files/0")) {
      puts.push(url);
      return new Response(null, { status: 204 });
    }
    if (method === "POST" && url.endsWith("/uploads/s-local/finalize")) {
      return new Response(JSON.stringify({
        group_id: "g-local", folder_id: "f-local", label: "lead", source: "claude-code",
        status: "uploaded", failure: null, uploaded_at: "2026-12-05T10:00:00Z", byte_count: lead.size, lane_count: 1,
      }), { status: 201 });
    }
    throw new Error(`Unexpected fetch ${method} ${url}`);
  }));

  const group = await uploadTraceGroup({ folder: "Refactors", files: [{ path: "lead.jsonl", file: lead }] });
  expect(group.group_id).toBe("g-local");
  expect(puts).toHaveLength(1);
});

it("refuses a mismatched or non-HTTPS upload target and cancels the open upload session", async () => {
  const lead = new Blob(['{"lead":1}\n']);
  let cancelled = false;
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    const method = init?.method ?? "GET";
    if (method === "POST" && url.endsWith("/uploads")) {
      return new Response(JSON.stringify({
        session_id: "s-bad", expires_at: "2026-12-06T10:00:00Z", file_count: 1, needed_count: 1, needed_bytes: lead.size,
      }), { status: 201 });
    }
    if (method === "GET" && url.includes("/uploads/s-bad/targets")) {
      return new Response(JSON.stringify({
        items: [{ ordinal: 0, path: "lead.jsonl", size: lead.size, protocol: "signed-put", url: "http://insecure.example/x" }],
        next_start: null,
      }), { status: 200 });
    }
    if (method === "DELETE" && url.endsWith("/uploads/s-bad")) {
      cancelled = true;
      return new Response(null, { status: 204 });
    }
    throw new Error(`Unexpected fetch ${method} ${url}`);
  }));

  await expect(uploadTraceGroup({ folder: "Refactors", files: [{ path: "lead.jsonl", file: lead }] }))
    .rejects.toThrow("non-HTTPS");
  expect(cancelled).toBe(true);
});

it("cancels the open upload session when finalize fails", async () => {
  const lead = new Blob(['{"lead":1}\n']);
  let cancelled = false;
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    const method = init?.method ?? "GET";
    if (method === "POST" && url.endsWith("/uploads")) {
      return new Response(JSON.stringify({
        session_id: "s-fail", expires_at: "2026-12-06T10:00:00Z", file_count: 1, needed_count: 1, needed_bytes: lead.size,
      }), { status: 201 });
    }
    if (method === "GET" && url.includes("/uploads/s-fail/targets")) {
      return new Response(JSON.stringify({ items: [], next_start: null }), { status: 200 });
    }
    if (method === "POST" && url.endsWith("/uploads/s-fail/finalize")) {
      return new Response(JSON.stringify({ detail: "codex rollout link missing" }), { status: 422 });
    }
    if (method === "DELETE" && url.endsWith("/uploads/s-fail")) {
      cancelled = true;
      return new Response(null, { status: 204 });
    }
    throw new Error(`Unexpected fetch ${method} ${url}`);
  }));

  await expect(uploadTraceGroup({ folder: "Refactors", files: [{ path: "lead.jsonl", file: lead }] }))
    .rejects.toThrow("codex rollout link missing");
  expect(cancelled).toBe(true);
});

it("turns malformed upload responses into a concise error instead of dumping raw zod issues", async () => {
  const lead = new Blob(['{"lead":1}\n']);
  vi.stubGlobal("fetch", vi.fn(async () => new Response(JSON.stringify({ unexpected: true }), { status: 201 })));

  await expect(uploadTraceGroup({ folder: "Refactors", files: [{ path: "lead.jsonl", file: lead }] }))
    .rejects.toThrow("The upload server returned an unexpected response.");
});

it("refuses bare Codex, Antigravity, Cursor, and Harbor files instead of uploading them as Claude Code", async () => {
  const fetchSpy = vi.fn();
  vi.stubGlobal("fetch", fetchSpy);

  await expect(uploadTraceGroup({
    folder: "Refactors",
    files: [{ path: "rollout-2026-12-04.jsonl", file: new Blob(['{"type":"session_meta","payload":{"id":"t1"}}\n']) }],
  })).rejects.toThrow("Codex sessions folder");

  await expect(uploadTraceGroup({
    folder: "Refactors",
    files: [{ path: "transcript_full.jsonl", file: new Blob(['{"event":"start"}\n']) }],
  })).rejects.toThrow("Antigravity brain folder");

  await expect(uploadTraceGroup({
    folder: "Refactors",
    files: [{ path: "cursor-session.jsonl", file: new Blob(['{"role":"user","content":"hi"}\n']) }],
  })).rejects.toThrow("Cursor projects folder");

  await expect(uploadTraceGroup({
    folder: "Refactors",
    files: [{ path: "trajectory.json", file: new Blob(['{"steps":[]}']) }],
  })).rejects.toThrow("trial folder containing trajectory.json");

  expect(fetchSpy).not.toHaveBeenCalled();
});

it("refreshes an aging signed-put target URL before uploading a later file in the same page", async () => {
  const lead = new Blob(['{"lead":1}\n']);
  const lane = new Blob(['{"lane":2}\n']);
  let now = 1_000_000;
  vi.spyOn(Date, "now").mockImplementation(() => now);
  const putUrls: string[] = [];

  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    const method = init?.method ?? "GET";
    if (method === "POST" && url.endsWith("/uploads")) {
      return new Response(JSON.stringify({
        session_id: "s-fresh", expires_at: "2026-12-06T10:00:00Z", file_count: 2, needed_count: 2, needed_bytes: lead.size + lane.size,
      }), { status: 201 });
    }
    if (method === "GET" && url.endsWith("/uploads/s-fresh/targets?start=0")) {
      return new Response(JSON.stringify({
        items: [
          { ordinal: 0, path: "abc.jsonl", size: lead.size, protocol: "signed-put", url: "https://storage.googleapis.com/cas/old-0" },
          { ordinal: 1, path: "abc/subagents/sub.jsonl", size: lane.size, protocol: "signed-put", url: "https://storage.googleapis.com/cas/old-1" },
        ],
        next_start: null,
      }), { status: 200 });
    }
    if (method === "GET" && url.endsWith("/uploads/s-fresh/targets?start=1&limit=1")) {
      return new Response(JSON.stringify({
        items: [{ ordinal: 1, path: "abc/subagents/sub.jsonl", size: lane.size, protocol: "signed-put", url: "https://storage.googleapis.com/cas/fresh-1" }],
        next_start: null,
      }), { status: 200 });
    }
    if (method === "PUT") {
      putUrls.push(url);
      if (url.endsWith("/old-0")) now += 601_000;
      return new Response(null, { status: 200 });
    }
    if (method === "POST" && url.endsWith("/uploads/s-fresh/finalize")) {
      return new Response(JSON.stringify({
        group_id: "g-fresh", folder_id: "f-1", label: "abc", source: "claude-code",
        status: "uploaded", failure: null, uploaded_at: "2026-12-05T10:00:00Z", byte_count: lead.size + lane.size, lane_count: 2,
      }), { status: 201 });
    }
    throw new Error(`Unexpected fetch ${method} ${url}`);
  }));

  await uploadTraceGroup({
    folder: "Refactors",
    files: [
      { path: "abc.jsonl", file: lead },
      { path: "abc/subagents/sub.jsonl", file: lane },
    ],
  });

  expect(putUrls).toEqual([
    "https://storage.googleapis.com/cas/old-0",
    "https://storage.googleapis.com/cas/fresh-1",
  ]);
});

it("refuses uploading when neither folder nor folderId is given without calling fetch", async () => {
  const fetchMock = vi.fn();
  vi.stubGlobal("fetch", fetchMock);
  const files = [{ path: "abc.jsonl", file: new Blob(['{"lead":1}\n']) }];

  await expect(uploadTraceGroup({ files })).rejects.toThrow("Enter a folder name before uploading.");
  await expect(uploadTraceGroup({ folder: "   ", files })).rejects.toThrow("Enter a folder name before uploading.");
  expect(fetchMock).not.toHaveBeenCalled();
});
