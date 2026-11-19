import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render } from "@testing-library/react";
import { vi } from "vitest";

import { apiUrl } from "@/data/test-support";

import { Repositories } from "./repositories";

export const SOURCE = "9b2f9c1e-3f0a-4a8e-9a55-2f4f5d0e6c11";

/** A fetch Response with this JSON payload and status. */
export function response(payload: unknown, status = 200): Response {
  return {
    ok: status >= 200 && status < 300,
    status,
    json: async () => payload,
  } as Response;
}

/** `RepoSourceRead` as `routers/repo_sources.py` returns it. */
export const sourceWire = {
  source_id: SOURCE,
  installation_id: 169715718,
  github_repo_id: 747019986,
  full_name: "davidbzyk/Ollama",
  default_branch: "main",
  manifest_path: "se.toml",
  created_at: "2026-10-09T18:00:00Z",
  benchmarks: [],
};

/** `RepoImportRead` as `routers/repo_sources.py` returns it. */
export function importWire(state: "running" | "done", read: number, manifest_path = "se.toml") {
  return {
    import_id: "5d1e2f3a-0b4c-4d5e-8f60-718293a4b5c6",
    source_id: SOURCE,
    manifest_path,
    commit_sha: "4b3c2d1e0f9a8b7c6d5e4f3a2b1c0d9e8f7a6b5c",
    state,
    reason: null,
    created_at: "2026-10-10T18:00:00Z",
    finished_at: state === "done" ? "2026-10-10T18:01:00Z" : null,
    tasks: ["alpha", "beta"].map((name, index) => ({
      path: `evals/tasks/${name}`,
      state: index < read ? "done" : "pending",
      task_id: index < read ? `0000000${index}-0000-4000-8000-000000000000` : null,
      trusted: index === 0 && index < read,
      reason: index === 1 && index < read ? "the local validity gate did not pass: nop did not score 0.0" : null,
    })),
  };
}

/** A fetch that answers by URL, recording every call. */
export function routes(table: Record<string, () => Response>) {
  // Each row reads its imports; a test that is not about them sees none yet.
  const planned: Record<string, () => Response> = {
    [`GET ${apiUrl(`/repo-sources/${SOURCE}/imports`)}`]: () => response([]),
    ...table,
  };
  const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
    const key = `${init?.method ?? "GET"} ${url}`;
    // An import cell asks for its own set; the route answers whatever set is asked.
    const answer = planned[key] ?? planned[key.replace(/\?manifest_path=[^&]*$/, "")];
    if (!answer) throw new Error(`unplanned ${key}`);
    return answer();
  });
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

/** Repositories under a fresh QueryClient, ready to render. */
export function open() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return { ui: <QueryClientProvider client={client}><Repositories /></QueryClientProvider>, client };
}

/** Render Repositories under a fresh QueryClient, returning it. */
export function mount() {
  const { ui, client } = open();
  render(ui);
  return client;
}
