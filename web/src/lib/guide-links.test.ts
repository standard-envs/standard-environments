import { readFileSync } from "node:fs";

import { describe, expect, it } from "vitest";

import { API_KEYS_GUIDE, CALL_MODELS_BLOCK, guideHref } from "./guide-links";

describe("guideHref", () => {
  it("opens a guide beside the page, keeping the page's own query", () => {
    expect(guideHref("/settings", API_KEYS_GUIDE)).toBe("/settings?docs=settings-api-keys");
    expect(guideHref("/settings?section=api-keys", API_KEYS_GUIDE, CALL_MODELS_BLOCK)).toBe(
      "/settings?section=api-keys&docs=settings-api-keys&docsBlock=settings-api-keys-call-models",
    );
  });
});

describe("the call-models guide link", () => {
  // Review note: vitest runs from web/, as run-groups-client.test.ts reads ../services/api/openapi.json,
  // so this relative path holds wherever the pre-push hook starts it.
  const guide = JSON.parse(
    readFileSync("../services/api/src/ge_api/docs_seed/settings-api-keys.json", "utf8"),
  ) as { slug: string; blocks: Array<{ id: string; type: string }> };

  it("names a heading the checked-in guide has", () => {
    expect(guide.slug).toBe(API_KEYS_GUIDE);
    expect(guide.blocks.find((block) => block.id === CALL_MODELS_BLOCK)?.type).toBe("heading");
  });
});
