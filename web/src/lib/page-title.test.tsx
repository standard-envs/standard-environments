import { renderHook } from "@testing-library/react";
import { beforeEach, expect, it } from "vitest";

import { formatPageTitle, useDocumentTitle } from "./page-title";

beforeEach(() => {
  document.title = "Standard Environments";
});

it("formats route titles with the em-dash site suffix and falls back for blank labels", () => {
  expect(formatPageTitle("Workflows")).toBe("Workflows — Standard Environments");
  expect(formatPageTitle("  Tasks  ")).toBe("Tasks — Standard Environments");
  expect(formatPageTitle("   ")).toBe("Standard Environments");
});

it("updates document.title when the resolved label changes and skips empty values", () => {
  const { rerender } = renderHook(({ label }: { label?: string | null }) => useDocumentTitle(label), {
    initialProps: { label: undefined as string | null | undefined },
  });
  expect(document.title).toBe("Standard Environments");

  rerender({ label: "apex-0001" });
  expect(document.title).toBe("apex-0001 — Standard Environments");

  rerender({ label: "Workflows" });
  expect(document.title).toBe("Workflows — Standard Environments");

  rerender({ label: "" });
  expect(document.title).toBe("Workflows — Standard Environments");
});
