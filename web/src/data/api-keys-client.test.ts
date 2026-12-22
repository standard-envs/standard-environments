import { afterEach, describe, expect, it, vi } from "vitest";

import { createApiKey, fetchApiKeys } from "./api-keys-client";

/** A fetch response stub with the given JSON body and status. */
function jsonResponse(payload: unknown, status = 200): Response {
  return { ok: status >= 200 && status < 300, status, json: /** Resolve to the stubbed body. */ async () => payload } as Response;
}

const BASE_WIRE = {
  prefix: "0123456789ab",
  starts_with: "ge-sk-0123456789ab",
  label: "laptop",
  created_at: "2026-11-19T12:00:00Z",
  last_used_at: null,
  expires_at: null,
  revoked_at: null,
};

afterEach(/** Restore global fetch after each client test. */ () => vi.unstubAllGlobals());

describe("api-keys-client reaches_models", /** Check reaches_models on both key responses. */ () => {
  it("maps reaches_models on fetchApiKeys and defaults false when absent", /** List rows that set, clear and omit reaches_models. */ async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValueOnce(
        jsonResponse([
          { ...BASE_WIRE, prefix: "aaaaaaaaaaaa", reaches_models: true },
          { ...BASE_WIRE, prefix: "bbbbbbbbbbbb", reaches_models: false },
          { ...BASE_WIRE, prefix: "cccccccccccc" },
        ]),
      ),
    );

    const keys = await fetchApiKeys();

    expect(keys.map(/** Pair each key's prefix with its readiness. */ (key) => [key.prefix, key.reachesModels])).toEqual([
      ["aaaaaaaaaaaa", true],
      ["bbbbbbbbbbbb", false],
      ["cccccccccccc", false],
    ]);
  });

  it("maps api_key.reaches_models on createApiKey", /** Create a key whose response says it reaches models. */ async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValueOnce(
        jsonResponse(
          {
            key: "ge-sk-0123456789ab.SECRET",
            api_key: { ...BASE_WIRE, reaches_models: true },
            reaches_models: true,
            gateway_base_url: "https://gateway.example",
          },
          201,
        ),
      ),
    );

    const created = await createApiKey("laptop", 90);

    expect(created.reachesModels).toBe(true);
    expect(created.apiKey.reachesModels).toBe(true);
    expect(created.apiKey.workflowId).toBeNull();
  });

  it("maps workflow_id on createApiKey and fetchApiKeys", /** Send and read optional workflow_id on Settings key routes. */ async () => {
    const workflowId = "11111111-1111-1111-1111-111111111111";
    const fetchMock = vi.fn()
      .mockResolvedValueOnce(
        jsonResponse(
          {
            key: "ge-sk-0123456789ab.SECRET",
            api_key: { ...BASE_WIRE, workflow_id: workflowId, reaches_models: true },
            reaches_models: true,
            gateway_base_url: null,
          },
          201,
        ),
      )
      .mockResolvedValueOnce(
        jsonResponse([
          { ...BASE_WIRE, prefix: "aaaaaaaaaaaa", workflow_id: workflowId },
          { ...BASE_WIRE, prefix: "bbbbbbbbbbbb", workflow_id: null },
        ]),
      );
    vi.stubGlobal("fetch", fetchMock);

    const created = await createApiKey("wf-laptop", 30, workflowId);
    const listed = await fetchApiKeys();

    expect(fetchMock.mock.calls.map(/** Pair the URL and method sent. */ ([url, init]) => [url, init?.method])).toEqual([
      ["/api/ge/settings/api-keys", "POST"],
      ["/api/ge/settings/api-keys", undefined],
    ]);
    expect(created.apiKey.workflowId).toBe(workflowId);
    expect(JSON.parse(String(fetchMock.mock.calls[0][1]?.body))).toEqual({
      label: "wf-laptop",
      expires_in_days: 30,
      workflow_id: workflowId,
    });
    expect(listed.map(/** Pair prefix and workflowId. */ (key) => [key.prefix, key.workflowId])).toEqual([
      ["aaaaaaaaaaaa", workflowId],
      ["bbbbbbbbbbbb", null],
    ]);
  });

  it("sends an empty workflow id for the API to refuse", /** Dropping it would make a key for no workflow. */ async () => {
    const fetchMock = vi.fn().mockResolvedValueOnce(jsonResponse({ detail: "invalid" }, 422));
    vi.stubGlobal("fetch", fetchMock);

    await expect(createApiKey("wf-laptop", 30, "")).rejects.toThrow();

    expect(JSON.parse(String(fetchMock.mock.calls[0][1]?.body))).toMatchObject({ workflow_id: "" });
  });
});
