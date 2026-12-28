// @vitest-environment node
import { describe, expect, it } from "vitest";

import { DEFAULT_DOCS_RETURN, docsEditorHref, docsEditorReturn, safeDocsEditorReturn } from "./docs-editor-return";

describe("docs editor return helpers", /** Verify editor return links stay inside the authenticated app reader. */ () => {
  it("falls back to the in-app reader instead of the public /docs page", /** Check default fallback on missing or untrusted values. */ () => {
    expect(DEFAULT_DOCS_RETURN).toBe("/benchmarks?docs=");
    expect(safeDocsEditorReturn(null)).toBe("/benchmarks?docs=");
    expect(safeDocsEditorReturn("")).toBe("/benchmarks?docs=");
    expect(safeDocsEditorReturn("//evil.example/")).toBe("/benchmarks?docs=");
    expect(safeDocsEditorReturn("https://evil.example/docs")).toBe("/benchmarks?docs=");
    expect(safeDocsEditorReturn("/benchmarks\n")).toBe("/benchmarks?docs=");
    expect(safeDocsEditorReturn("/settings?section=profile&docs=credentials#top")).toBe("/settings?section=profile&docs=credentials#top");
  });

  it("omits returnTo only for the default in-app reader destination", /** Check editor href serialization. */ () => {
    expect(docsEditorHref("/docs/page-1/edit", DEFAULT_DOCS_RETURN)).toBe("/docs/page-1/edit");
    expect(docsEditorHref("/docs/page-1/edit", "/tasks?docs=tasks")).toBe("/docs/page-1/edit?returnTo=%2Ftasks%3Fdocs%3Dtasks");
    expect(docsEditorReturn("/benchmarks", "q=1", "#top", "cli", "intro")).toBe("/benchmarks?q=1&docs=cli&docsBlock=intro#top");
  });
});
