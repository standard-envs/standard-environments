import { expect, it } from "vitest";
import { harnessArchiveUrl, type HarnessTree } from "./harness-client";

const tree: HarnessTree = {
  kind: "github" as const,
      repository: "https://github.com/openai/codex",
  revision: "a".repeat(40),
  paths: [],
  sizes: {},
  entrypoints: [],
  view: "original",
};
it("downloads the original repository directly at the displayed commit", () => {
  expect(harnessArchiveUrl("codex", "original", tree)).toBe(
    `https://github.com/openai/codex/archive/${tree.revision}.tar.gz`,
  );
});
it("downloads installed Harbor source through the authenticated API", () => {
  expect(
    harnessArchiveUrl("terminus-2", "original", {
      ...tree,
      kind: "harbor" as const,
      repository: "Installed Harbor source",
      revision: "sha256:abc",
    }),
  ).toBe(
    "/api/ge/harnesses/terminus-2/archive?view=original&revision=sha256%3Aabc",
  );
});
