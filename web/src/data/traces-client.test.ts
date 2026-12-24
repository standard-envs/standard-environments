import { afterEach, expect, it, vi } from "vitest";

import {
  createTraceFolder,
  deleteTraceFolder,
  fetchTraceFolderShares,
  fetchTraceLaneTrajectory,
  fetchWorkflowArchive,
  normalizeTraceUploadFiles,
  renameTraceFolder,
  shareTraceFolder,
  unshareTraceFolder,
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

it("masks known secret shapes and sensitive JSON keys before hashing and uploading", async () => {
  const token = "sk-ant-api03-aaaa1111bbbb2222cccc3333";
  const opaque = "opaque-secret-value-12345";
  const raw = new Blob([JSON.stringify({ msg: `used ${token} ok`, api_key: opaque, note: "ordinary-trace-text" }) + "\n"]);
  let createFile: { path: string; digest: string; size: number } | undefined;
  let putBytes: Uint8Array | undefined;
  let putRange: string | null = null;

  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    const method = init?.method ?? "GET";
    if (method === "POST" && url.endsWith("/uploads")) {
      const body = JSON.parse(String(init?.body)) as { files: { path: string; digest: string; size: number }[] };
      createFile = body.files[0];
      return new Response(JSON.stringify({
        session_id: "s-mask", expires_at: "2026-12-06T10:00:00Z", file_count: 1, needed_count: 1, needed_bytes: createFile!.size,
      }), { status: 201 });
    }
    if (method === "GET" && url.includes("/uploads/s-mask/targets")) {
      return new Response(JSON.stringify({
        items: [{ ordinal: 0, path: "abc.jsonl", size: createFile!.size, protocol: "signed-put", url: "https://storage.googleapis.com/cas/s-mask-0" }],
        next_start: null,
      }), { status: 200 });
    }
    if (method === "PUT") {
      putRange = new Headers(init?.headers).get("x-goog-content-length-range");
      const body = init?.body;
      putBytes = body instanceof Blob
        ? new Uint8Array(await body.arrayBuffer())
        : new Uint8Array(await new Response(body as BodyInit).arrayBuffer());
      return new Response(null, { status: 200 });
    }
    if (method === "POST" && url.endsWith("/uploads/s-mask/finalize")) {
      return new Response(JSON.stringify({
        group_id: "g-mask", folder_id: "f-1", label: "abc", source: "claude-code",
        status: "uploaded", failure: null, uploaded_at: "2026-12-05T10:00:00Z", byte_count: createFile!.size, lane_count: 1,
      }), { status: 201 });
    }
    throw new Error(`Unexpected fetch ${method} ${url}`);
  }));

  await uploadTraceGroup({ folderId: "f-1", files: [{ path: "abc.jsonl", file: raw }] });

  expect(putBytes).toBeDefined();
  const sentText = new TextDecoder().decode(putBytes);
  expect(sentText).toContain("«redacted:anthropic-api-key»");
  expect(sentText).toContain("«redacted:keyed-secret»");
  expect(sentText).toContain("ordinary-trace-text");
  expect(sentText).not.toContain(token);
  expect(sentText).not.toContain(opaque);
  const digestBuf = await globalThis.crypto.subtle.digest("SHA-256", putBytes as unknown as BufferSource);
  const expectedDigest = `sha256:${Array.from(new Uint8Array(digestBuf), (b) => b.toString(16).padStart(2, "0")).join("")}`;
  expect(createFile?.size).toBe(putBytes!.byteLength);
  expect(createFile?.digest).toBe(expectedDigest);
  expect(putRange).toBe(`${putBytes!.byteLength},${putBytes!.byteLength}`);
});

it("refuses credential filenames and token-bearing paths before calling fetch", async () => {
  const fetchMock = vi.fn();
  vi.stubGlobal("fetch", fetchMock);
  const file = new Blob(['{"lead":1}\n']);

  for (const path of [
    ".env",
    ".env.jsonl",
    "wrap/auth.json",
    "wrap/credentials.json",
    "wrap/id_rsa",
    "wrap/cert.pem",
    "sk-ant-api03-aaaa1111bbbb2222.jsonl",
  ]) {
    await expect(uploadTraceGroup({ folderId: "f-1", files: [{ path, file }] }))
      .rejects.toThrow("Trace file names contain credential material; nothing uploaded.");
  }
  expect(fetchMock).not.toHaveBeenCalled();
});

it("refuses binary NUL bytes and invalid UTF-8 trace files before calling fetch", async () => {
  const fetchMock = vi.fn();
  vi.stubGlobal("fetch", fetchMock);

  await expect(uploadTraceGroup({
    folderId: "f-1",
    files: [{ path: "abc.jsonl", file: new Blob([new Uint8Array([0xff, 0xfe])]) }],
  })).rejects.toThrow("Trace files must be UTF-8 text without binary data; nothing uploaded.");

  await expect(uploadTraceGroup({
    folderId: "f-1",
    files: [{ path: "abc.jsonl", file: new Blob(["hello\0world"]) }],
  })).rejects.toThrow("Trace files must be UTF-8 text without binary data; nothing uploaded.");

  expect(fetchMock).not.toHaveBeenCalled();
});

it("cancels the open upload session when a 2xx open response carries session_id but fails schema parsing", async () => {
  const deleted: string[] = [];
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    const method = init?.method ?? "GET";
    if (method === "POST" && url.endsWith("/uploads")) {
      return new Response(JSON.stringify({ session_id: "s-bad-schema", needed_count: "oops" }), { status: 201 });
    }
    if (method === "DELETE") {
      deleted.push(url);
      return new Response(null, { status: 204 });
    }
    throw new Error(`Unexpected fetch ${method} ${url}`);
  }));

  await expect(uploadTraceGroup({
    folderId: "f-1",
    files: [{ path: "abc.jsonl", file: new Blob(['{"lead":1}\n']) }],
  })).rejects.toThrow("The upload server returned an unexpected response.");

  expect(deleted).toHaveLength(1);
  expect(deleted[0]).toMatch(/\/uploads\/s-bad-schema$/);
});

it("keeps scanning the 64 KiB head when an unrelated line precedes a Codex or Cursor signature", async () => {
  const fetchMock = vi.fn();
  vi.stubGlobal("fetch", fetchMock);

  await expect(uploadTraceGroup({
    folderId: "f-1",
    files: [{
      path: "rollout.jsonl",
      file: new Blob(['{"note":"unrelated"}\n{"type":"session_meta","payload":{"id":"t1"}}\n']),
    }],
  })).rejects.toThrow(/Codex sessions folder/);

  await expect(uploadTraceGroup({
    folderId: "f-1",
    files: [{
      path: "chat.jsonl",
      file: new Blob(['{"note":"unrelated"}\n{"role":"user","message":"hi"}\n']),
    }],
  })).rejects.toThrow(/Cursor projects folder/);

  expect(fetchMock).not.toHaveBeenCalled();
});

it("refreshes later sibling targets from the same page even after an earlier target refreshed", async () => {
  const lead = new Blob(['{"lead":1}\n']);
  const laneA = new Blob(['{"lane":"a"}\n']);
  const laneB = new Blob(['{"lane":"b"}\n']);
  let now = 1_000_000;
  vi.spyOn(Date, "now").mockImplementation(() => now);
  const putUrls: string[] = [];

  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    const method = init?.method ?? "GET";
    if (method === "POST" && url.endsWith("/uploads")) {
      return new Response(JSON.stringify({
        session_id: "s-sib", expires_at: "2026-12-06T10:00:00Z", file_count: 3, needed_count: 3, needed_bytes: lead.size + laneA.size + laneB.size,
      }), { status: 201 });
    }
    if (method === "GET" && url.endsWith("/uploads/s-sib/targets?start=0")) {
      return new Response(JSON.stringify({
        items: [
          { ordinal: 0, path: "abc.jsonl", size: lead.size, protocol: "signed-put", url: "https://storage.googleapis.com/cas/old-0" },
          { ordinal: 1, path: "abc/subagents/a.jsonl", size: laneA.size, protocol: "signed-put", url: "https://storage.googleapis.com/cas/old-1" },
          { ordinal: 2, path: "abc/subagents/b.jsonl", size: laneB.size, protocol: "signed-put", url: "https://storage.googleapis.com/cas/old-2" },
        ],
        next_start: null,
      }), { status: 200 });
    }
    if (method === "GET" && url.endsWith("/uploads/s-sib/targets?start=1&limit=1")) {
      return new Response(JSON.stringify({
        items: [{ ordinal: 1, path: "abc/subagents/a.jsonl", size: laneA.size, protocol: "signed-put", url: "https://storage.googleapis.com/cas/fresh-1" }],
        next_start: null,
      }), { status: 200 });
    }
    if (method === "GET" && url.endsWith("/uploads/s-sib/targets?start=2&limit=1")) {
      return new Response(JSON.stringify({
        items: [{ ordinal: 2, path: "abc/subagents/b.jsonl", size: laneB.size, protocol: "signed-put", url: "https://storage.googleapis.com/cas/fresh-2" }],
        next_start: null,
      }), { status: 200 });
    }
    if (method === "PUT") {
      putUrls.push(url);
      if (url.endsWith("/old-0")) now += 601_000;
      if (url.endsWith("/fresh-1")) now += 10_000;
      return new Response(null, { status: 200 });
    }
    if (method === "POST" && url.endsWith("/uploads/s-sib/finalize")) {
      return new Response(JSON.stringify({
        group_id: "g-sib", folder_id: "f-1", label: "abc", source: "claude-code",
        status: "uploaded", failure: null, uploaded_at: "2026-12-05T10:00:00Z", byte_count: lead.size + laneA.size + laneB.size, lane_count: 3,
      }), { status: 201 });
    }
    throw new Error(`Unexpected fetch ${method} ${url}`);
  }));

  await uploadTraceGroup({
    folder: "Refactors",
    files: [
      { path: "abc.jsonl", file: lead },
      { path: "abc/subagents/a.jsonl", file: laneA },
      { path: "abc/subagents/b.jsonl", file: laneB },
    ],
  });

  expect(putUrls).toEqual([
    "https://storage.googleapis.com/cas/old-0",
    "https://storage.googleapis.com/cas/fresh-1",
    "https://storage.googleapis.com/cas/fresh-2",
  ]);
});

it("refuses a bare Codex rollout whose session_meta line extends past 64 KiB up to 1 MiB", async () => {
  const fetchMock = vi.fn();
  vi.stubGlobal("fetch", fetchMock);
  const largeMeta = JSON.stringify({ type: "session_meta", payload: { id: "t-big", pad: "x".repeat(70_000) } }) + "\n";

  await expect(uploadTraceGroup({
    folderId: "f-1",
    files: [{ path: "rollout.jsonl", file: new Blob([largeMeta]) }],
  })).rejects.toThrow(/Codex sessions folder/);

  expect(fetchMock).not.toHaveBeenCalled();
});

it("refuses a bare Codex rollout when session_meta appears past the first 1 MiB of preceding lines", async () => {
  const fetchMock = vi.fn();
  vi.stubGlobal("fetch", fetchMock);
  const padLine = JSON.stringify({ note: "x".repeat(600_000) }) + "\n";
  const lateMeta = JSON.stringify({ type: "session_meta", payload: { id: "t-late" } }) + "\n";

  await expect(uploadTraceGroup({
    folderId: "f-1",
    files: [{ path: "rollout.jsonl", file: new Blob([padLine, padLine, lateMeta]) }],
  })).rejects.toThrow(/Codex sessions folder/);

  expect(fetchMock).not.toHaveBeenCalled();
});

it("aborts a stalled cleanup DELETE after its deadline so the original finalize error still surfaces", async () => {
  vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
  try {
    let deleteAborted = false;
    let notifyDeleteStarted!: () => void;
    const deleteStarted = new Promise<void>((resolve) => {
      notifyDeleteStarted = resolve;
    });
    vi.stubGlobal("fetch", vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const method = init?.method ?? "GET";
      if (method === "POST" && url.endsWith("/uploads")) {
        return Promise.resolve(new Response(JSON.stringify({
          session_id: "s-hang", expires_at: "2026-12-06T10:00:00Z", file_count: 1, needed_count: 0, needed_bytes: 0,
        }), { status: 201 }));
      }
      if (method === "GET" && url.includes("/uploads/s-hang/targets")) {
        return Promise.resolve(new Response(JSON.stringify({ items: [], next_start: null }), { status: 200 }));
      }
      if (method === "POST" && url.endsWith("/uploads/s-hang/finalize")) {
        return Promise.resolve(new Response(JSON.stringify({ detail: "finalize failed" }), { status: 500 }));
      }
      if (method === "DELETE") {
        notifyDeleteStarted();
        return new Promise<Response>((_resolve, reject) => {
          init?.signal?.addEventListener("abort", () => {
            deleteAborted = true;
            reject(new DOMException("aborted", "AbortError"));
          });
        });
      }
      throw new Error(`Unexpected fetch ${method} ${url}`);
    }));

    const pending = uploadTraceGroup({
      folderId: "f-1",
      files: [{ path: "abc.jsonl", file: new Blob(['{"lead":1}\n']) }],
    });
    const outcome = pending.then(
      () => {
        throw new Error("expected rejection");
      },
      (err: unknown) => err,
    );

    await deleteStarted;
    vi.advanceTimersByTime(5_000);
    const err = await outcome;
    expect(err).toBeInstanceOf(Error);
    expect((err as Error).message).toBe("finalize failed");
    expect(deleteAborted).toBe(true);
  } finally {
    vi.useRealTimers();
  }
});

it("masks fine-grained GitHub PATs and real Google ya29 access tokens while keeping lowercase ya29 placeholders", async () => {
  const ghPat = "github_pat_" + "A1b2C3d4E5".repeat(4);
  const googleToken = "ya29.a0AfB_byC7xQ9kL2mN4pR6";
  const placeholder = "ya29.not-a-real-antigravity-oauth-token";
  const raw = new Blob([JSON.stringify({ msg: `${ghPat} ${googleToken} ${placeholder}` }) + "\n"]);
  let createFile: { size: number } | undefined;
  let putBytes: Uint8Array | undefined;

  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    const method = init?.method ?? "GET";
    if (method === "POST" && url.endsWith("/uploads")) {
      const body = JSON.parse(String(init?.body)) as { files: { size: number }[] };
      createFile = body.files[0];
      return new Response(JSON.stringify({
        session_id: "s-extra", expires_at: "2026-12-06T10:00:00Z", file_count: 1, needed_count: 1, needed_bytes: createFile!.size,
      }), { status: 201 });
    }
    if (method === "GET" && url.includes("/uploads/s-extra/targets")) {
      return new Response(JSON.stringify({
        items: [{ ordinal: 0, path: "abc.jsonl", size: createFile!.size, protocol: "signed-put", url: "https://storage.googleapis.com/cas/s-extra-0" }],
        next_start: null,
      }), { status: 200 });
    }
    if (method === "PUT") {
      const body = init?.body;
      putBytes = body instanceof Blob
        ? new Uint8Array(await body.arrayBuffer())
        : new Uint8Array(await new Response(body as BodyInit).arrayBuffer());
      return new Response(null, { status: 200 });
    }
    if (method === "POST" && url.endsWith("/uploads/s-extra/finalize")) {
      return new Response(JSON.stringify({
        group_id: "g-extra", folder_id: "f-1", label: "abc", source: "claude-code",
        status: "uploaded", failure: null, uploaded_at: "2026-12-05T10:00:00Z", byte_count: createFile!.size, lane_count: 1,
      }), { status: 201 });
    }
    throw new Error(`Unexpected fetch ${method} ${url}`);
  }));

  await uploadTraceGroup({ folderId: "f-1", files: [{ path: "abc.jsonl", file: raw }] });

  const sentText = new TextDecoder().decode(putBytes);
  expect(sentText).toContain("«redacted:github-fine-grained-token»");
  expect(sentText).toContain("«redacted:google-oauth»");
  expect(sentText).toContain(placeholder);
  expect(sentText).not.toContain(ghPat);
  expect(sentText).not.toContain(googleToken);
});

it("enforces the 1 MiB bare JSONL line limit on raw UTF-8 bytes including newline before trimming or parsing", async () => {
  const MAX_BYTES = 1024 * 1024;
  const metaJson = '{"type":"session_meta","payload":{"id":"t1"}}';

  // Exact 1 MiB raw UTF-8 line including '\n' is checked and refused as Codex.
  const exactPrefix = " ".repeat(MAX_BYTES - metaJson.length - 1);
  const exactLine = new Blob([`${exactPrefix}${metaJson}\n`]);
  expect(exactLine.size).toBe(MAX_BYTES);
  vi.stubGlobal("fetch", vi.fn());
  await expect(
    uploadTraceGroup({ folder: "Refactors", files: [{ path: "rollout.jsonl", file: exactLine }] }),
  ).rejects.toThrow("Codex sessions folder");

  // Whitespace-padded line of MAX_BYTES + 1 raw bytes (tiny after trim) is skipped before trimming/parsing.
  const paddedOver = new Blob([`${" ".repeat(MAX_BYTES - metaJson.length)}${metaJson}\n`]);
  expect(paddedOver.size).toBe(MAX_BYTES + 1);

  // Multibyte line > MAX_BYTES UTF-8 bytes (under MAX_BYTES UTF-16 code units) is skipped on raw bytes.
  const emojiLead = '{"type":"session_meta","payload":{"id":"';
  const emojiTail = '"}}\n';
  const emojiCount = Math.floor((MAX_BYTES - emojiLead.length - emojiTail.length) / 4) + 1;
  const multibyteOver = new Blob([`${emojiLead}${"🚀".repeat(emojiCount)}${emojiTail}`]);
  expect(multibyteOver.size).toBeGreaterThan(MAX_BYTES);

  const mockUpload = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    const method = init?.method ?? "GET";
    if (method === "POST" && url.endsWith("/uploads")) {
      return new Response(JSON.stringify({
        session_id: "s-raw", expires_at: "2026-12-06T10:00:00Z", file_count: 1, needed_count: 0, needed_bytes: 0,
      }), { status: 201 });
    }
    if (method === "GET" && url.includes("/uploads/s-raw/targets")) {
      return new Response(JSON.stringify({ items: [], next_start: null }), { status: 200 });
    }
    if (method === "POST" && url.endsWith("/uploads/s-raw/finalize")) {
      return new Response(JSON.stringify({
        group_id: "g-raw", folder_id: "f-1", label: "session", source: "claude-code",
        status: "uploaded", failure: null, uploaded_at: "2026-12-05T10:00:00Z", byte_count: 1, lane_count: 1,
      }), { status: 201 });
    }
    throw new Error(`Unexpected fetch ${method} ${url}`);
  });
  vi.stubGlobal("fetch", mockUpload);

  await expect(
    uploadTraceGroup({ folderId: "f-1", files: [{ path: "session.jsonl", file: paddedOver }] }),
  ).resolves.toMatchObject({ group_id: "g-raw" });

  await expect(
    uploadTraceGroup({ folderId: "f-1", files: [{ path: "session.jsonl", file: multibyteOver }] }),
  ).resolves.toMatchObject({ group_id: "g-raw" });
});

it("posts a new workflow name to /trace-folders and returns the created folder", async () => {
  const folder = {
    folder_id: "f-new",
    owner_id: "u-1",
    name: "My workflow",
    created_at: "2026-12-22T01:00:00Z",
  };
  const fetchMock = vi.fn(async () => new Response(JSON.stringify(folder), { status: 201 }));
  vi.stubGlobal("fetch", fetchMock);

  await expect(createTraceFolder("My workflow")).resolves.toEqual(folder);
  expect(fetchMock).toHaveBeenCalledWith(
    "/api/ge/trace-folders",
    expect.objectContaining({
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ name: "My workflow" }),
    }),
  );
});


it("reads a workflow's sharees from the encoded shares route", async () => {
  const shares = [{ user_id: "u-2", email: "reader@example.com", display_name: "Reader" }];
  const fetchMock = vi.fn(async () => new Response(JSON.stringify(shares), { status: 200 }));
  vi.stubGlobal("fetch", fetchMock);

  await expect(fetchTraceFolderShares("f/one")).resolves.toEqual(shares);
  expect(fetchMock).toHaveBeenCalledWith(
    "/api/ge/trace-folders/f%2Fone/shares",
    expect.objectContaining({ method: "GET" }),
  );
});

it("renames a workflow with PATCH and returns the updated folder", async () => {
  const folder = {
    folder_id: "f-1",
    owner_id: "u-1",
    name: "Renamed",
    created_at: "2026-12-22T01:00:00Z",
  };
  const fetchMock = vi.fn(async () => new Response(JSON.stringify(folder), { status: 200 }));
  vi.stubGlobal("fetch", fetchMock);

  await expect(renameTraceFolder("f/one", "Renamed")).resolves.toEqual(folder);
  expect(fetchMock).toHaveBeenCalledWith(
    "/api/ge/trace-folders/f%2Fone",
    expect.objectContaining({
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ name: "Renamed" }),
    }),
  );
});

it("deletes, shares by email and unshares a workflow with encoded paths and 204 handling", async () => {
  const calls: { url: string; method: string; body?: string }[] = [];
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    calls.push({
      url: String(input),
      method: init?.method ?? "GET",
      body: init?.body ? String(init.body) : undefined,
    });
    return new Response(null, { status: 204 });
  }));

  await expect(deleteTraceFolder("f/one")).resolves.toBeUndefined();
  await expect(shareTraceFolder("f/one", "reader@example.com")).resolves.toBeUndefined();
  await expect(unshareTraceFolder("f/one", "u/2")).resolves.toBeUndefined();
  expect(calls).toEqual([
    { url: "/api/ge/trace-folders/f%2Fone", method: "DELETE", body: undefined },
    {
      url: "/api/ge/trace-folders/f%2Fone/shares",
      method: "POST",
      body: JSON.stringify({ email: "reader@example.com" }),
    },
    { url: "/api/ge/trace-folders/f%2Fone/shares/u%2F2", method: "DELETE", body: undefined },
  ]);
});

it("says that the download failed when a proxy answers in the API's place", async () => {
  vi.stubGlobal("fetch", vi.fn(async () => new Response("<html>Bad Gateway</html>", { status: 502 })));

  await expect(fetchWorkflowArchive("folder-1")).rejects.toThrow("The download failed with HTTP 502.");
});
