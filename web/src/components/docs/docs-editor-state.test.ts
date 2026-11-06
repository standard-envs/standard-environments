import { expect, it } from "vitest";
import type { DocsPageSummary } from "@/data/docs-client";
import { docsLiveTargets, docsParentChoices } from "./docs-editor-state";

it("excludes the current page and all descendants from parent choices", /** Excludes the current page and all descendants from parent choices. */ () => {
  const pages = [{ id: "root", parent_id: null }, { id: "child", parent_id: "root" }, { id: "grandchild", parent_id: "child" }, { id: "other", parent_id: null }] as DocsPageSummary[];
  expect(docsParentChoices(pages, "root").map(/** Collect the page IDs in the tree. */ (page) => page.id)).toEqual(["other"]);
});


it("prunes deleted anchors while retaining page and nested block targets", /** Keep only bindings that still refer to a live block. */ () => {
  expect(docsLiveTargets({ slug: "guide", title: "Guide", parent_id: null, position: 0,
    blocks: [{ id: "parent", type: "paragraph", children: [{ id: "nested", type: "heading" }] }],
    targets: [{ key: "page", block_id: null }, { key: "live", block_id: "nested" }, { key: "deleted", block_id: "gone" }],
  })).toEqual([{ key: "page", block_id: null }, { key: "live", block_id: "nested" }]);
});
