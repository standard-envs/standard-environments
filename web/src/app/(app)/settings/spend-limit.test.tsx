import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { apiUrl } from "@/data/test-support";
import * as identityStore from "@/lib/identity-store";

import { SpendLimit } from "./spend-limit";

function response(payload: unknown, status = 200): Response {
  return {
    ok: status >= 200 && status < 300,
    status,
    json: async () => payload,
  } as Response;
}

function mount() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  render(
    <QueryClientProvider client={queryClient}>
      <SpendLimit />
    </QueryClientProvider>,
  );
}

function bodyOf(call: unknown[]): unknown {
  return JSON.parse((call[1] as RequestInit).body as string);
}

beforeEach(() => {
  identityStore.setIdentity(identityStore.PRESETS.contributor);
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("SpendLimit", () => {
  it("shows no limit, saves the typed number, and clears it with a blank", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(response({ max_spend_per_run_usd: null }))
      .mockResolvedValueOnce(response({ max_spend_per_run_usd: 10 }))
      .mockResolvedValueOnce(response({ max_spend_per_run_usd: null }));
    vi.stubGlobal("fetch", fetchMock);
    const user = userEvent.setup();
    mount();

    expect(await screen.findByText("No limit set.")).toBeInTheDocument();
    expect(fetchMock.mock.calls[0][0]).toBe(apiUrl("/settings/spend-limit"));
    const save = screen.getByRole("button", { name: "Save" });
    expect(save).toBeDisabled();

    await user.type(screen.getByRole("spinbutton"), "10");
    expect(save).toBeEnabled();
    await user.click(save);

    expect(await screen.findByText("Current limit: $10.")).toBeInTheDocument();
    expect(fetchMock.mock.calls[1][1]).toMatchObject({ method: "PUT" });
    expect(bodyOf(fetchMock.mock.calls[1])).toEqual({ max_spend_per_run_usd: 10 });

    await user.clear(screen.getByRole("spinbutton"));
    await user.click(screen.getByRole("button", { name: "Save" }));

    expect(await screen.findByText("No limit set.")).toBeInTheDocument();
    expect(bodyOf(fetchMock.mock.calls[2])).toEqual({ max_spend_per_run_usd: null });
  });

  it("refuses to save zero and shows the API's refusal", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(response({ max_spend_per_run_usd: 5 }))
      .mockResolvedValueOnce(response({ detail: "not this one" }, 422));
    vi.stubGlobal("fetch", fetchMock);
    const user = userEvent.setup();
    mount();

    expect(await screen.findByText("Current limit: $5.")).toBeInTheDocument();
    const input = screen.getByRole("spinbutton");
    await user.clear(input);
    await user.type(input, "0");
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();

    await user.clear(input);
    await user.type(input, "7");
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("not this one");

    // Editing the box again clears the stale failure.
    await user.type(input, "5");
    expect(screen.queryByRole("alert")).toBeNull();
  });
});
