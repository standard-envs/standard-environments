import { afterEach, describe, expect, it, vi } from "vitest";

import aiderTwoKeysRow from "./__fixtures__/aider-two-openrouter-keys-row.json";
import * as client from "./client";
import { verdictOf } from "./roster.test-support";

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("verdictOf", () => {
  it("keeps exactly what the list read parses from the same served row", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () =>
        Response.json({ items: [aiderTwoKeysRow], total: 1, limit: 500, offset: 0 }),
      ),
    );

    const full = await client.fetchAgentModels("aider");
    const { verdicts } = await client.fetchAgentVerdicts();

    expect(verdictOf(full)).toEqual(verdicts[0]);
  });
});
