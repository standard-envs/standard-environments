import { render, screen } from "@testing-library/react";
import type { ComponentProps } from "react";
import { expect, it, vi } from "vitest";

import { TaskSetTable } from "@/components/task-set-table";
import type { CorpusTask } from "@/data/dataset-client";

vi.mock("next/link", () => ({
  default: ({ prefetch, ...props }: ComponentProps<"a"> & { prefetch?: boolean }) => <a data-prefetch={String(prefetch)} {...props} />,
}));

it("starts no route prefetch for a table of 50 tasks", () => {
  const rows = Array.from({ length: 50 }, (_, index) => ({
    task: { id: `task-${index}`, org: "acme", name: `task-${index}`, title: `Task ${index}`, domain: "finance", category: null, difficulty: null,
      state: "accepted", version: 1, digest: "sha256:0", tags: [], appSlugs: [], createdAt: "2026-08-21T12:00:00Z", provenance: "benchmark_reference" } as CorpusTask,
  }));
  render(<TaskSetTable rows={rows} columns={[]} actions={() => null} />);
  const links = screen.getAllByRole("link");
  expect(links.length).toBeGreaterThanOrEqual(50);
  expect(links.filter((link) => link.dataset.prefetch !== "false")).toEqual([]);
});
