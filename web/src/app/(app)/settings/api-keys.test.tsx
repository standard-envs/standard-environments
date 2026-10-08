import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { apiUrl } from "@/data/test-support";
import * as identityStore from "@/lib/identity-store";

import { ApiKeys } from "./api-keys";

function response(payload: unknown, status = 200): Response {
  return { ok: status >= 200 && status < 300, status, json: async () => payload } as Response;
}

const LAPTOP = {
  prefix: "0123456789ab",
  starts_with: "acme-key-0123456789ab",
  label: "laptop",
  created_at: "2026-10-08T12:00:00Z",
  last_used_at: null,
  expires_at: null,
  revoked_at: null,
};

function mount() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  render(
    <QueryClientProvider client={queryClient}>
      <ApiKeys />
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  identityStore.setIdentity(identityStore.PRESETS.contributor);
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("ApiKeys", () => {
  it("creates a key, shows its secret once, and lists it by prefix", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(response([]))
      .mockResolvedValueOnce(response({ key: "ge-sk-0123456789ab.SECRET", api_key: LAPTOP }, 201))
      .mockResolvedValueOnce(response([LAPTOP]));
    vi.stubGlobal("fetch", fetchMock);
    const user = userEvent.setup();
    mount();

    expect(await screen.findByText("No active keys.")).toBeInTheDocument();
    expect(fetchMock.mock.calls[0][0]).toBe(apiUrl("/settings/api-keys"));
    await user.type(screen.getByPlaceholderText("laptop"), "laptop");
    await user.click(screen.getByRole("button", { name: "Create key" }));

    expect(await screen.findByText("ge-sk-0123456789ab.SECRET")).toBeInTheDocument();
    expect(JSON.parse((fetchMock.mock.calls[1][1] as RequestInit).body as string)).toEqual({
      label: "laptop",
      expires_in_days: null,
    });
    expect(await screen.findByText("acme-key-0123456789ab…")).toBeInTheDocument();
    expect(screen.getByText("never used")).toBeInTheDocument();
  });

  it("keeps a new key on screen while the next name is typed, until dismissed", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(response([]))
      .mockResolvedValueOnce(response({ key: "ge-sk-0123456789ab.SECRET", api_key: LAPTOP }, 201))
      .mockResolvedValueOnce(response([LAPTOP]));
    vi.stubGlobal("fetch", fetchMock);
    const user = userEvent.setup();
    mount();

    await user.type(await screen.findByPlaceholderText("laptop"), "laptop");
    await user.click(screen.getByRole("button", { name: "Create key" }));
    expect(await screen.findByText("ge-sk-0123456789ab.SECRET")).toBeInTheDocument();
    await user.type(screen.getByPlaceholderText("laptop"), "ci");
    expect(screen.getByText("ge-sk-0123456789ab.SECRET")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "I have copied it" }));
    expect(screen.queryByText("ge-sk-0123456789ab.SECRET")).not.toBeInTheDocument();
  });

  it("leaves an expired key out of the active list", async () => {
    const expired = { ...LAPTOP, prefix: "ffffffffffff", starts_with: "acme-key-ffffffffffff", label: "old", expires_at: "2020-01-01T00:00:00Z" };
    vi.stubGlobal("fetch", vi.fn().mockResolvedValueOnce(response([LAPTOP, expired])));
    mount();

    expect(await screen.findByText("acme-key-0123456789ab…")).toBeInTheDocument();
    expect(screen.queryByText("acme-key-ffffffffffff…")).not.toBeInTheDocument();
  });

  it("revokes a key and shows the API's refusal on a capped create", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(response([LAPTOP]))
      .mockResolvedValueOnce({ ok: true, status: 204, json: async () => null } as Response)
      .mockResolvedValueOnce(response([{ ...LAPTOP, revoked_at: "2026-10-08T13:00:00Z" }]))
      .mockResolvedValueOnce(response({ detail: "you hold 10 active keys; revoke one first" }, 409));
    vi.stubGlobal("fetch", fetchMock);
    const user = userEvent.setup();
    mount();

    await user.click(await screen.findByRole("button", { name: "Revoke laptop" }));
    expect(fetchMock.mock.calls[1][0]).toBe(apiUrl("/settings/api-keys/0123456789ab"));
    expect(fetchMock.mock.calls[1][1]).toMatchObject({ method: "DELETE" });
    expect(await screen.findByText("No active keys.")).toBeInTheDocument();

    await user.type(screen.getByPlaceholderText("laptop"), "desk");
    await user.click(screen.getByRole("button", { name: "Create key" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("revoke one first");
  });
});
