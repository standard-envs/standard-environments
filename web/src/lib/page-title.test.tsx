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

it("updates document.title when the resolved label changes and restores fallback when empty", () => {
  const { rerender } = renderHook(
    ({ label, fallback }: { label?: string | null; fallback?: string }) => useDocumentTitle(label, fallback),
    { initialProps: { label: undefined as string | null | undefined, fallback: "Task" as string | undefined } },
  );
  expect(document.title).toBe("Task — Standard Environments");

  rerender({ label: "apex-0001", fallback: "Task" });
  expect(document.title).toBe("apex-0001 — Standard Environments");

  rerender({ label: undefined, fallback: "Task" });
  expect(document.title).toBe("Task — Standard Environments");

  rerender({ label: "Workflows", fallback: undefined });
  expect(document.title).toBe("Workflows — Standard Environments");

  rerender({ label: "", fallback: undefined });
  expect(document.title).toBe("Workflows — Standard Environments");
});
