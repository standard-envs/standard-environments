import { afterEach, describe, expect, it, vi } from "vitest";

import {
  executeRunPurge,
  previewRunPurge,
  RunPurgeRequestError,
} from "./run-purge-client";
import { apiUrl } from "./test-support";

const JOB_ID = "4f9d918b-f8bc-41ec-b068-0d0924275d5a";

function response(payload: unknown, status = 200): Response {
  return {
    ok: status >= 200 && status < 300,
    status,
    json: async () => payload,
  } as Response;
}

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("run purge client", () => {
  it("posts the filter and reads the preview, lanes omitted when every lane is meant", async () => {
    const fetchMock = vi.fn().mockResolvedValue(
      response({
        preview_token: "token-1",
        total: 1,
        counts: [{ lane: "docker", status: "failed", count: 1 }],
        job_ids: [JOB_ID],
        job_ids_truncated: false,
        local_bytes_estimate: 12,
        expires_at: "2026-09-21T12:10:00Z",
      }),
    );
    vi.stubGlobal("fetch", fetchMock);

    const preview = await previewRunPurge({
      statuses: ["failed"],
      lanes: null,
      olderThanDays: 7,
    });

    expect(fetchMock.mock.calls[0][0]).toBe(apiUrl("/admin/runs/purge/preview"));
    expect(JSON.parse(fetchMock.mock.calls[0][1].body)).toEqual({
      statuses: ["failed"],
      older_than_days: 7,
    });
    expect(preview).toEqual({
      previewToken: "token-1",
      total: 1,
      counts: [{ lane: "docker", status: "failed", count: 1 }],
      jobIds: [JOB_ID],
      truncated: false,
      localBytesEstimate: 12,
      expiresAt: "2026-09-21T12:10:00Z",
    });
  });

  it("reads a preview from an API one release behind, which sends no counts", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        response({
          preview_token: "token-1",
          total: 0,
          job_ids: [],
          job_ids_truncated: false,
          local_bytes_estimate: 0,
          expires_at: "2026-09-21T12:10:00Z",
        }),
      ),
    );

    const preview = await previewRunPurge({
      statuses: ["failed"],
      lanes: ["docker"],
      olderThanDays: 0,
    });

    expect(preview.counts).toEqual([]);
  });

  it("carries the refusal code of an expired preview", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        response({ detail: { code: "purge_preview_expired" } }, 409),
      ),
    );

    const failure = await executeRunPurge("token-1").catch((error) => error);

    expect(failure).toBeInstanceOf(RunPurgeRequestError);
    expect(failure).toMatchObject({ status: 409, code: "purge_preview_expired" });
  });

  it("shows a plain-string detail as the message", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(response({ detail: "admin role required" }, 403)),
    );

    const failure = await executeRunPurge("token-1").catch((error) => error);

    expect(failure).toMatchObject({ status: 403, message: "admin role required" });
    expect(failure.code).toBeUndefined();
  });

  it("falls back to the HTTP status for a detail it cannot read, such as a 422 list", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(response({ detail: [{ loc: ["body"], msg: "bad" }] }, 422)),
    );

    const failure = await executeRunPurge("token-1").catch((error) => error);

    expect(failure).toMatchObject({
      status: 422,
      message: "Run purge request failed with HTTP 422",
    });
  });
});
