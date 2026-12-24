import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { StartSheet } from "./start-sheet";

afterEach(() => vi.unstubAllGlobals());

/** Render one task's sheet over a `fetch` that answers *body* with *status*. */
function mount(body: unknown, status = 200) {
  const fetch = vi.fn(async () => Response.json(body, { status }));
  vi.stubGlobal("fetch", fetch);
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <StartSheet taskId="t 1" devUserId="reader" />
    </QueryClientProvider>,
  );
  return fetch;
}

it("shows each line, with a fix only where something is missing", async () => {
  const fetch = mount({
    lines: [
      { heading: "Containers", text: "main: image x.", fix: null },
      { heading: "Keys", text: "Missing: TOKEN.", fix: "Add one." },
    ],
  });

  expect(await screen.findByText("main: image x.")).toBeInTheDocument();
  expect(screen.getByText("Fix: Add one.")).toBeInTheDocument();
  expect(screen.getAllByText(/^Fix:/)).toHaveLength(1);
  expect(fetch).toHaveBeenCalledWith(expect.stringContaining("/tasks/t%201/start-sheet"), expect.anything());
});

it("says why a sheet could not be read", async () => {
  mount({ detail: "task bundle is indexed but absent from storage" }, 409);

  expect(await screen.findByRole("alert")).toHaveTextContent("absent from storage");
});
