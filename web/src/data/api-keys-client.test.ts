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
  });
});
