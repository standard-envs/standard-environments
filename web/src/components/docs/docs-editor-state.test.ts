import { expect, it } from "vitest";
import type { DocsPageSummary } from "@/data/docs-client";
import { docsParentChoices } from "./docs-editor-state";

it("excludes the current page and all descendants from parent choices", /** Excludes the current page and all descendants from parent choices. */ () => {
  const pages = [{ id: "root", parent_id: null }, { id: "child", parent_id: "root" }, { id: "grandchild", parent_id: "child" }, { id: "other", parent_id: null }] as DocsPageSummary[];
  expect(docsParentChoices(pages, "root").map(/** Collect the page IDs in the tree. */ (page) => page.id)).toEqual(["other"]);
});
