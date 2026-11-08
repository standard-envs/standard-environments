import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { apiUrl } from "@/data/test-support";
import * as identityStore from "@/lib/identity-store";

import { GatewayKeys } from "./gateway-keys";

/** A fetch response stub with the given JSON body and status. */
function response(payload: unknown, status = 200): Response {
  return { ok: status >= 200 && status < 300, status, json: async () => payload } as Response;
}

const MAIN = { credential_id: "22222222-2222-2222-2222-222222222222", label: "main", provider: "anthropic", hint: "sk-ant-…4f2a" };
const SECOND = { credential_id: "33333333-3333-3333-3333-333333333333", label: "router", provider: "openrouter", hint: "sk-or-…9a1c" };
const BEAST = {
  key_id: "11111111-1111-1111-1111-111111111111",
  label: "beast",
  credential_id: MAIN.credential_id,
  credential_label: "main",
  provider: "anthropic",
  last_four: "beef",
  created_at: "2026-11-08T12:00:00Z",
  expires_at: "2027-02-06T12:00:00Z",
};
const EMPTY = { enabled: true, base_url: "https://gateway.example", credentials: [MAIN, SECOND], items: [] };
const KEY = "sk-ge-gw-22222222222222222222222222222222-beef";
const CREATED = {
  key: KEY,
  gateway_key: BEAST,
  env: [
    { name: "ANTHROPIC_BASE_URL", value: "https://gateway.example" },
    { name: "ANTHROPIC_API_KEY", value: KEY },
  ],
};

/** Renders the page in a fresh query client with retries off. */
function mount() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  render(
    <QueryClientProvider client={queryClient}>
      <GatewayKeys />
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  identityStore.setIdentity(identityStore.PRESETS.contributor);
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("GatewayKeys", () => {
  it("makes a key on the chosen saved key and shows the lines to paste once", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(response(EMPTY))
      .mockResolvedValueOnce(response(CREATED, 201))
      .mockResolvedValueOnce(response({ ...EMPTY, items: [BEAST] }));
    vi.stubGlobal("fetch", fetchMock);
    const user = userEvent.setup();
    mount();

    await user.selectOptions(await screen.findByLabelText("Saved API key"), SECOND.credential_id);
    await user.type(screen.getByPlaceholderText("beast"), "beast");
    await user.click(screen.getByRole("button", { name: "Create key" }));

    expect(await screen.findByText(/ANTHROPIC_API_KEY=sk-ge-gw-/)).toBeInTheDocument();
    expect(screen.getByText(/ANTHROPIC_BASE_URL=https:\/\/gateway\.example/)).toBeInTheDocument();
    expect(fetchMock.mock.calls[0][0]).toBe(apiUrl("/settings/gateway-keys"));
    expect(JSON.parse((fetchMock.mock.calls[1][1] as RequestInit).body as string)).toEqual({
      label: "beast",
      credential_id: SECOND.credential_id,
      expires_in_days: 90,
    });
    expect(await screen.findByText("…beef")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "I have copied it" }));
    expect(screen.queryByText(/ANTHROPIC_API_KEY=/)).not.toBeInTheDocument();
  });

  it("offers only the keys the server says can back one, labelled so two can be told apart", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(response(EMPTY)));
    mount();

    const picker = (await screen.findByLabelText("Saved API key")) as HTMLSelectElement;
    expect(Array.from(picker.options).map((option) => option.text)).toEqual([
      "main (anthropic, sk-ant-…4f2a)",
      "router (openrouter, sk-or-…9a1c)",
    ]);
  });

  it("says what to do when no saved API key can back one", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(response({ ...EMPTY, credentials: [] })));
    mount();

    expect(await screen.findByText(/Save an API key under Credentials first/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Create key" })).not.toBeInTheDocument();
  });

  it("says so when this deployment has gateway keys off", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(response({ ...EMPTY, enabled: false })));
    mount();

    expect(await screen.findByText(/off on this deployment/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Create key" })).not.toBeInTheDocument();
  });

  it("revokes a key by its id", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(response({ ...EMPTY, items: [BEAST] }))
      .mockResolvedValueOnce(response(null, 204))
      .mockResolvedValueOnce(response(EMPTY));
    vi.stubGlobal("fetch", fetchMock);
    const user = userEvent.setup();
    mount();

    await user.click(await screen.findByRole("button", { name: "Revoke beast" }));

    await waitFor(() => expect(screen.queryByRole("button", { name: "Revoke beast" })).not.toBeInTheDocument());
    expect(fetchMock.mock.calls[1][0]).toBe(apiUrl(`/settings/gateway-keys/${BEAST.key_id}`));
    expect((fetchMock.mock.calls[1][1] as RequestInit).method).toBe("DELETE");
  });

  it("shows the server's refusal", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(response(EMPTY))
      .mockResolvedValueOnce(response({ detail: "the model gateway did not answer; no key was made" }, 502));
    vi.stubGlobal("fetch", fetchMock);
    const user = userEvent.setup();
    mount();

    await user.type(await screen.findByPlaceholderText("beast"), "beast");
    await user.click(screen.getByRole("button", { name: "Create key" }));

    expect(await screen.findByRole("alert")).toHaveTextContent("no key was made");
  });
});
