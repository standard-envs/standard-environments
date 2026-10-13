import { QueryClient } from "@tanstack/react-query";
import { expect, it, vi } from "vitest";

import { rereadAfterDelete } from "./delete-reread";

it("rereads every list a task, benchmark or draft delete changes", async () => {
  const client = new QueryClient();
  const reread = vi.spyOn(client, "invalidateQueries");

  await rereadAfterDelete(client);

  expect(reread.mock.calls.map(([filters]) => filters?.queryKey)).toEqual([
    ["custom-benchmarks"],
    ["tasks"],
    ["runs"],
    ["run-groups"],
    ["run-group"],
    ["run-group-cohort"],
    ["run-group-lineage"],
    ["run-group-retry-state"],
    ["repo-sources"],
    ["drafts"],
  ]);
});
