import { readFileSync } from "node:fs";

import { describe, expect, it } from "vitest";

import { API_KEYS_GUIDE, CALL_MODELS_BLOCK, guideHref } from "./guide-links";

/** `guideHref` adds the docs parameters to a page's address and leaves the page's own query alone. */
describe("guideHref", () => {
  /** A guide alone and a guide with a passage both keep the query already on the page. */
  it("opens a guide beside the page, keeping the page's own query", () => {
    expect(guideHref("/settings", API_KEYS_GUIDE)).toBe("/settings?docs=settings-api-keys");
    expect(guideHref("/settings?section=api-keys", API_KEYS_GUIDE, CALL_MODELS_BLOCK)).toBe(
      "/settings?section=api-keys&docs=settings-api-keys&docsBlock=settings-api-keys-call-models",
    );
  });
});

/** The slug and heading the Settings pages link to still exist in the checked-in guide. */
describe("the call-models guide link", () => {
  // vitest runs from web/, as run-groups-client.test.ts reads ../services/api/openapi.json,
  // so this relative path holds wherever the pre-push hook starts it.
  const guide = JSON.parse(
    readFileSync("../services/api/src/ge_api/docs_seed/settings-api-keys.json", "utf8"),
  ) as { slug: string; blocks: Array<{ id: string; type: string }> };

  /** The guide file carries the linked slug, and the linked block in it is a heading. */
  it("names a heading the checked-in guide has", () => {
    expect(guide.slug).toBe(API_KEYS_GUIDE);
    expect(guide.blocks.find(/** Match the linked block by id. */ (block) => block.id === CALL_MODELS_BLOCK)?.type).toBe("heading");
  });
});
