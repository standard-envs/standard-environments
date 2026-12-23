import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, onTestFinished, vi } from "vitest";

import { buttonVariants } from "@/components/ui/button";
import * as apiKeyHooks from "@/data/api-keys-hooks";
import { apiKeyKeys } from "@/data/api-keys-hooks";
import { apiUrl } from "@/data/test-support";
import * as identityStore from "@/lib/identity-store";
import { loads, visitFresh } from "@/test/beacons";
import { markCases } from "@/test/mark-cases";
import { queryMarkStates, type ReadMode } from "@/test/query-mark-states";

import { ApiKeys } from "./api-keys";

/** A fetch response stub with the given JSON body and status. */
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

/** The page in a fresh query client with retries off, ready to render. */
function open() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return { ui: <QueryClientProvider client={client}><ApiKeys /></QueryClientProvider>, client };
}

/** Renders the page in a fresh query client with retries off. */
function mount() {
  render(open().ui);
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
      expires_in_days: 90,
    });
    expect(await screen.findByText("acme-key-0123456789ab…")).toBeInTheDocument();
    expect(screen.getByText("never used")).toBeInTheDocument();
  });

  it("says where each saved key's lines are when the key reaches models", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(response([]))
      .mockResolvedValueOnce(response({
        key: "ge-sk-0123456789ab.SECRET",
        api_key: LAPTOP,
        reaches_models: true,
        gateway_base_url: "https://gateway.example",
      }, 201))
      .mockResolvedValueOnce(response([LAPTOP]));
    vi.stubGlobal("fetch", fetchMock);
    const user = userEvent.setup();
    mount();

    await screen.findByText("No active keys.");
    await user.type(screen.getByPlaceholderText("laptop"), "laptop");
    await user.click(screen.getByRole("button", { name: "Create key" }));

    expect(await screen.findByText(/To call models, put it where Credentials says/)).toBeInTheDocument();
    expect(screen.queryByText(/could not be set up/)).not.toBeInTheDocument();
  });

  /** The intro is its one line plus a button-styled link, and that link carries the marker Follow honors. */
  it("opens with one short line and a button to the guide, not instructions", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValueOnce(response([])));
    mount();

    await screen.findByText("No active keys.");

    const intro = document.querySelector("[data-docs-target='settings-api-keys-cli']");
    expect(intro?.textContent).toBe("Keys for the se command line and for calling models.How to use a key");
    const guide = screen.getByRole("link", { name: "How to use a key" });
    expect(guide).toHaveAttribute("href", "/settings?section=api-keys&docs=settings-api-keys");
    for (const name of buttonVariants({ size: "sm" }).split(" ")) expect(guide).toHaveClass(name);
    // Follow must not replace the guide this button opens with the passage of the target around it.
    expect(guide).toHaveAttribute("data-docs-opens-guide");
  });

  it("says so when the gateway did not take a new key", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(response([]))
      .mockResolvedValueOnce(response({
        key: "ge-sk-0123456789ab.SECRET",
        api_key: LAPTOP,
        reaches_models: false,
        gateway_base_url: "https://gateway.example",
      }, 201))
      .mockResolvedValueOnce(response([LAPTOP]));
    vi.stubGlobal("fetch", fetchMock);
    const user = userEvent.setup();
    mount();

    await screen.findByText("No active keys.");
    await user.type(screen.getByPlaceholderText("laptop"), "laptop");
    await user.click(screen.getByRole("button", { name: "Create key" }));

    expect(await screen.findByText(/could not be set up to call models/)).toBeInTheDocument();
    expect(screen.queryByText(/calls models from any machine/)).not.toBeInTheDocument();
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

  it("keeps no secret in the create hook once the notice is dismissed", async () => {
    const realHook = apiKeyHooks.useCreateApiKey;
    let held: string | undefined;
    const spy = vi.spyOn(apiKeyHooks, "useCreateApiKey").mockImplementation(
      /** The real hook, noting the secret it holds on each render. */ (userId, current) => {
        const create = realHook(userId, current);
        held = create.data?.key;
        return create;
      },
    );
    onTestFinished(() => spy.mockRestore());
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(response([]))
      .mockResolvedValueOnce(response({ key: "ge-sk-0123456789ab.SECRET", api_key: LAPTOP }, 201))
      .mockResolvedValue(response([LAPTOP]));
    vi.stubGlobal("fetch", fetchMock);
    const user = userEvent.setup();
    mount();

    await user.type(await screen.findByPlaceholderText("laptop"), "laptop");
    await user.click(screen.getByRole("button", { name: "Create key" }));
    expect(await screen.findByText("ge-sk-0123456789ab.SECRET")).toBeInTheDocument();
    expect(held).toBe("ge-sk-0123456789ab.SECRET");
    await user.click(screen.getByRole("button", { name: "I have copied it" }));

    await waitFor(() => expect(held).toBeUndefined());
  });

  it("drops the shown secret when that key is revoked", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(response([]))
      .mockResolvedValueOnce(response({ key: "ge-sk-0123456789ab.SECRET", api_key: LAPTOP }, 201))
      .mockResolvedValueOnce(response([LAPTOP]))
      .mockResolvedValueOnce({ ok: true, status: 204, json: async () => null } as Response)
      .mockResolvedValueOnce(response([{ ...LAPTOP, revoked_at: "2026-10-08T13:00:00Z" }]));
    vi.stubGlobal("fetch", fetchMock);
    const user = userEvent.setup();
    mount();

    await user.type(await screen.findByPlaceholderText("laptop"), "laptop");
    await user.click(screen.getByRole("button", { name: "Create key" }));
    expect(await screen.findByText("ge-sk-0123456789ab.SECRET")).toBeInTheDocument();
    await user.click(await screen.findByRole("button", { name: "Revoke laptop" }));
    expect(await screen.findByText("No active keys.")).toBeInTheDocument();
    expect(screen.queryByText("ge-sk-0123456789ab.SECRET")).not.toBeInTheDocument();
  });

  it("drops a revoked key's secret before the list refresh answers", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(response([]))
      .mockResolvedValueOnce(response({ key: "ge-sk-0123456789ab.SECRET", api_key: LAPTOP }, 201))
      .mockResolvedValueOnce(response([LAPTOP]))
      .mockResolvedValueOnce({ ok: true, status: 204, json: async () => null } as Response)
      .mockImplementation(() => new Promise<Response>(() => {}));
    vi.stubGlobal("fetch", fetchMock);
    const user = userEvent.setup();
    mount();

    await user.type(await screen.findByPlaceholderText("laptop"), "laptop");
    await user.click(screen.getByRole("button", { name: "Create key" }));
    expect(await screen.findByText("ge-sk-0123456789ab.SECRET")).toBeInTheDocument();
    await user.click(await screen.findByRole("button", { name: "Revoke laptop" }));
    await vi.waitFor(() => expect(screen.queryByText("ge-sk-0123456789ab.SECRET")).not.toBeInTheDocument());
    // The revoked row leaves at once too, so it cannot be revoked a second time.
    expect(screen.queryByRole("button", { name: "Revoke laptop" })).not.toBeInTheDocument();
  });

  it("shows the new key even when the name is edited while it is being created", async () => {
    let answer!: (value: Response) => void;
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(response([]))
      .mockImplementationOnce(() => new Promise<Response>((resolve) => { answer = resolve; }))
      .mockResolvedValue(response([LAPTOP]));
    vi.stubGlobal("fetch", fetchMock);
    const user = userEvent.setup();
    mount();

    await user.type(await screen.findByPlaceholderText("laptop"), "laptop");
    await user.click(screen.getByRole("button", { name: "Create key" }));
    await user.type(screen.getByPlaceholderText("laptop"), "x");
    answer(response({ key: "ge-sk-0123456789ab.SECRET", api_key: LAPTOP }, 201));
    expect(await screen.findByText("ge-sk-0123456789ab.SECRET")).toBeInTheDocument();
  });

  it("shows the new key before the list refresh answers", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(response([]))
      .mockResolvedValueOnce(response({ key: "ge-sk-0123456789ab.SECRET", api_key: LAPTOP }, 201))
      .mockImplementation(() => new Promise<Response>(() => {}));
    vi.stubGlobal("fetch", fetchMock);
    const user = userEvent.setup();
    mount();

    await user.type(await screen.findByPlaceholderText("laptop"), "laptop");
    await user.click(screen.getByRole("button", { name: "Create key" }));
    expect(await screen.findByText("ge-sk-0123456789ab.SECRET")).toBeInTheDocument();
  });

  it("drops only the expired key at its deadline and re-arms for the next", async () => {
    vi.useFakeTimers();
    try {
      vi.setSystemTime(new Date("2026-10-08T12:00:00Z"));
      const soon = { ...LAPTOP, prefix: "aaaaaaaaaaaa", starts_with: "acme-key-aaaaaaaaaaaa", label: "soon", expires_at: "2026-10-08T12:00:05Z" };
      const later = { ...LAPTOP, prefix: "bbbbbbbbbbbb", starts_with: "acme-key-bbbbbbbbbbbb", label: "later", expires_at: "2026-10-08T12:10:00Z" };
      const fetchMock = vi.fn().mockResolvedValue(response([soon, later]));
      vi.stubGlobal("fetch", fetchMock);
      mount();
      await act(async () => { await vi.advanceTimersByTimeAsync(1); });

      expect(screen.getByText("acme-key-aaaaaaaaaaaa…")).toBeInTheDocument();
      await act(async () => { await vi.advanceTimersByTimeAsync(4_999); });
      expect(screen.queryByText("acme-key-aaaaaaaaaaaa…")).not.toBeInTheDocument();
      expect(screen.getByText("acme-key-bbbbbbbbbbbb…")).toBeInTheDocument();
      await act(async () => { await vi.advanceTimersByTimeAsync(595_000); });
      expect(screen.queryByText("acme-key-bbbbbbbbbbbb…")).not.toBeInTheDocument();
      expect(fetchMock).toHaveBeenCalledTimes(1);
    } finally {
      vi.useRealTimers();
    }
  });

  it("keeps a key 40 days out until its deadline after the longest timer", async () => {
    vi.useFakeTimers();
    try {
      vi.setSystemTime(new Date("2026-10-08T12:00:00Z"));
      const far = { ...LAPTOP, expires_at: "2026-11-17T12:00:00Z" };
      const fetchMock = vi.fn().mockResolvedValue(response([far]));
      vi.stubGlobal("fetch", fetchMock);
      mount();
      await act(async () => { await vi.advanceTimersByTimeAsync(1); });

      const longest = 2_147_483_647;
      const fortyDays = 40 * 24 * 60 * 60 * 1000;
      expect(screen.getByText("acme-key-0123456789ab…")).toBeInTheDocument();
      await act(async () => { await vi.advanceTimersByTimeAsync(longest); });
      expect(screen.getByText("acme-key-0123456789ab…")).toBeInTheDocument();
      await act(async () => { await vi.advanceTimersByTimeAsync(fortyDays - longest); });
      expect(screen.queryByText("acme-key-0123456789ab…")).not.toBeInTheDocument();
      expect(fetchMock).toHaveBeenCalledTimes(1);
    } finally {
      vi.useRealTimers();
    }
  });

  it("arms a nearer deadline when the key list gains one", async () => {
    vi.useFakeTimers();
    try {
      vi.setSystemTime(new Date("2026-10-08T12:00:00Z"));
      const later = { ...LAPTOP, expires_at: "2026-10-08T12:10:00Z" };
      const fetchMock = vi.fn().mockResolvedValue(response([later]));
      vi.stubGlobal("fetch", fetchMock);
      const page = open();
      render(page.ui);
      await act(async () => { await vi.advanceTimersByTimeAsync(1); });

      expect(screen.getByText("acme-key-0123456789ab…")).toBeInTheDocument();
      const soon = { ...LAPTOP, prefix: "aaaaaaaaaaaa", starts_with: "acme-key-aaaaaaaaaaaa", label: "soon", expires_at: "2026-10-08T12:00:05Z" };
      fetchMock.mockResolvedValueOnce(response([later, soon]));
      await act(async () => { await page.client.refetchQueries({ queryKey: apiKeyKeys.own(identityStore.PRESETS.contributor.userId) }); });
      await act(async () => { await vi.advanceTimersByTimeAsync(1); });
      expect(screen.getByText("acme-key-aaaaaaaaaaaa…")).toBeInTheDocument();
      await act(async () => { await vi.advanceTimersByTimeAsync(5_000); });
      expect(screen.queryByText("acme-key-aaaaaaaaaaaa…")).not.toBeInTheDocument();
      expect(screen.getByText("acme-key-0123456789ab…")).toBeInTheDocument();
      expect(fetchMock).toHaveBeenCalledTimes(2);
    } finally {
      vi.useRealTimers();
    }
  });

  it("arms a new deadline from the clock when the list changes later", async () => {
    vi.useFakeTimers();
    try {
      vi.setSystemTime(new Date("2026-10-08T12:00:00Z"));
      const far = { ...LAPTOP, expires_at: "2026-10-08T12:10:00Z" };
      const fetchMock = vi.fn().mockResolvedValue(response([far]));
      vi.stubGlobal("fetch", fetchMock);
      const page = open();
      render(page.ui);
      await act(async () => { await vi.advanceTimersByTimeAsync(1); });

      expect(screen.getByText("acme-key-0123456789ab…")).toBeInTheDocument();
      await act(async () => { await vi.advanceTimersByTimeAsync(60_000); });
      const soon = { ...LAPTOP, prefix: "aaaaaaaaaaaa", starts_with: "acme-key-aaaaaaaaaaaa", label: "soon", expires_at: "2026-10-08T12:01:05Z" };
      fetchMock.mockResolvedValueOnce(response([far, soon]));
      await act(async () => { await page.client.refetchQueries({ queryKey: apiKeyKeys.own(identityStore.PRESETS.contributor.userId) }); });
      await act(async () => { await vi.advanceTimersByTimeAsync(1); });
      expect(screen.getByText("acme-key-aaaaaaaaaaaa…")).toBeInTheDocument();
      await act(async () => { await vi.advanceTimersByTimeAsync(5_000); });
      expect(screen.queryByText("acme-key-aaaaaaaaaaaa…")).not.toBeInTheDocument();
      expect(screen.getByText("acme-key-0123456789ab…")).toBeInTheDocument();
      expect(fetchMock).toHaveBeenCalledTimes(2);
    } finally {
      vi.useRealTimers();
    }
  });

  it("lets a key last 1 to 365 days, and never forever", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(response([])));
    const user = userEvent.setup();
    mount();

    const days = await screen.findByLabelText("Expires after (days)");
    expect(days).toHaveValue(90);
    await user.type(screen.getByPlaceholderText("laptop"), "laptop");
    const create = screen.getByRole("button", { name: "Create key" });
    for (const [value, allowed] of [["366", false], ["", false], ["0", false], ["365", true], ["1", true]] as const) {
      await user.clear(days);
      if (value) await user.type(days, value);
      expect(create).toHaveProperty("disabled", !allowed);
    }
  });

  it("holds the next create until the shown secret is dismissed", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(response([]))
      .mockResolvedValueOnce(response({ key: "ge-sk-0123456789ab.SECRET", api_key: LAPTOP }, 201))
      .mockResolvedValue(response([LAPTOP]));
    vi.stubGlobal("fetch", fetchMock);
    const user = userEvent.setup();
    mount();

    await user.type(await screen.findByPlaceholderText("laptop"), "laptop");
    await user.click(screen.getByRole("button", { name: "Create key" }));
    expect(await screen.findByText("ge-sk-0123456789ab.SECRET")).toBeInTheDocument();
    await user.type(screen.getByPlaceholderText("laptop"), "ci");
    expect(screen.getByRole("button", { name: "Create key" })).toBeDisabled();
    await user.click(screen.getByRole("button", { name: "I have copied it" }));
    expect(screen.getByRole("button", { name: "Create key" })).toBeEnabled();
  });

  it("offers no key creation to an account that cannot push", async () => {
    identityStore.setIdentity(identityStore.PRESETS.lab);
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(response([])));
    mount();

    expect(await screen.findByText("No active keys.")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Create key" })).not.toBeInTheDocument();
  });

  it("keeps a create that starts while a revoke is in flight", async () => {
    let revoked!: (value: Response) => void;
    let created!: (value: Response) => void;
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(response([LAPTOP]))
      .mockResolvedValueOnce(response({ detail: "at most 5 keys an hour; try again later" }, 429))
      .mockImplementationOnce(() => new Promise<Response>((resolve) => { revoked = resolve; }))
      .mockImplementationOnce(() => new Promise<Response>((resolve) => { created = resolve; }))
      .mockResolvedValue(response([]));
    vi.stubGlobal("fetch", fetchMock);
    const user = userEvent.setup();
    mount();

    await user.type(await screen.findByPlaceholderText("laptop"), "desk");
    await user.click(screen.getByRole("button", { name: "Create key" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("try again later");
    await user.click(screen.getByRole("button", { name: "Revoke laptop" }));
    await user.click(screen.getByRole("button", { name: "Create key" }));
    await act(async () => { revoked({ ok: true, status: 204, json: async () => null } as Response); });
    await act(async () => { created(response({ key: "ge-sk-0123456789ab.SECRET", api_key: LAPTOP }, 201)); });
    expect(await screen.findByText("ge-sk-0123456789ab.SECRET")).toBeInTheDocument();
  });

  it("keeps an hourly rate refusal after a revoke, which does not lift it", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(response([LAPTOP]))
      .mockResolvedValueOnce(response({ detail: "at most 5 keys an hour; try again later" }, 429))
      .mockResolvedValueOnce({ ok: true, status: 204, json: async () => null } as Response)
      .mockResolvedValue(response([]));
    vi.stubGlobal("fetch", fetchMock);
    const user = userEvent.setup();
    mount();

    await user.type(await screen.findByPlaceholderText("laptop"), "desk");
    await user.click(screen.getByRole("button", { name: "Create key" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("try again later");
    await user.click(screen.getByRole("button", { name: "Revoke laptop" }));
    expect(await screen.findByText("No active keys.")).toBeInTheDocument();
    expect(screen.getByRole("alert")).toHaveTextContent("try again later");
  });

  it("lists a new key even when the list refresh fails", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(response([]))
      .mockResolvedValueOnce(response({ key: "ge-sk-0123456789ab.SECRET", api_key: LAPTOP }, 201))
      .mockResolvedValue(response({ detail: "unavailable" }, 503));
    vi.stubGlobal("fetch", fetchMock);
    const user = userEvent.setup();
    mount();

    await user.type(await screen.findByPlaceholderText("laptop"), "laptop");
    await user.click(screen.getByRole("button", { name: "Create key" }));
    expect(await screen.findByText("ge-sk-0123456789ab.SECRET")).toBeInTheDocument();
    expect(await screen.findByRole("button", { name: "Revoke laptop" })).toBeInTheDocument();
  });

  it("shows a failed revoke beside an older create refusal", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(response([LAPTOP]))
      .mockResolvedValueOnce(response({ detail: "at most 5 keys an hour; try again later" }, 429))
      .mockResolvedValueOnce(response({ detail: "no live key '0123456789ab'" }, 404));
    vi.stubGlobal("fetch", fetchMock);
    const user = userEvent.setup();
    mount();

    await user.type(await screen.findByPlaceholderText("laptop"), "desk");
    await user.click(screen.getByRole("button", { name: "Create key" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("try again later");
    await user.click(screen.getByRole("button", { name: "Revoke laptop" }));
    await vi.waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent("no live key"));
    expect(screen.getByRole("alert")).toHaveTextContent("try again later");
  });

  it("leaves an expired key out of the active list", async () => {
    const expired = { ...LAPTOP, prefix: "ffffffffffff", starts_with: "acme-key-ffffffffffff", label: "old", expires_at: "2020-01-01T00:00:00Z" };
    vi.stubGlobal("fetch", vi.fn().mockResolvedValueOnce(response([LAPTOP, expired])));
    mount();

    expect(await screen.findByText("acme-key-0123456789ab…")).toBeInTheDocument();
    expect(screen.queryByText("acme-key-ffffffffffff…")).not.toBeInTheDocument();
  });

  it("revokes a key and shows the API's refusal on a rate-limited create", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(response([LAPTOP]))
      .mockResolvedValueOnce({ ok: true, status: 204, json: async () => null } as Response)
      .mockResolvedValueOnce(response([{ ...LAPTOP, revoked_at: "2026-10-08T13:00:00Z" }]))
      .mockResolvedValueOnce(response({ detail: "at most 5 keys an hour; try again later" }, 429));
    vi.stubGlobal("fetch", fetchMock);
    const user = userEvent.setup();
    mount();

    await user.click(await screen.findByRole("button", { name: "Revoke laptop" }));
    expect(fetchMock.mock.calls[1][0]).toBe(apiUrl("/settings/api-keys/0123456789ab"));
    expect(fetchMock.mock.calls[1][1]).toMatchObject({ method: "DELETE" });
    expect(await screen.findByText("No active keys.")).toBeInTheDocument();

    await user.type(screen.getByPlaceholderText("laptop"), "desk");
    await user.click(screen.getByRole("button", { name: "Create key" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("try again later");
  });
});

/** Answer the keys list as *mode* says. */
function serve(mode: ReadMode) {
  const answered = response([LAPTOP]);
  const failed = response({ detail: "Server error" }, 500);
  if (mode === "pending") vi.stubGlobal("fetch", vi.fn(() => new Promise<Response>(() => undefined)));
  else if (mode === "answered") vi.stubGlobal("fetch", vi.fn().mockResolvedValue(answered));
  else if (mode === "failed") vi.stubGlobal("fetch", vi.fn().mockResolvedValue(failed));
  else vi.stubGlobal("fetch", vi.fn().mockResolvedValueOnce(answered).mockResolvedValue(failed));
}

/** How each row of the shared mark table puts the keys list in its state. */
const MARK_STATES = queryMarkStates({
  serve,
  open,
  key: apiKeyKeys.own(identityStore.PRESETS.contributor.userId),
  url: "/settings?section=api-keys",
  loaded: () => screen.findByText("acme-key-0123456789ab…"),
  failed: () => screen.findByRole("alert"),
});

it("has an arrangement for every settings-api-keys row of the mark table", () => {
  expect(Object.keys(MARK_STATES).sort()).toEqual(markCases("settings-api-keys").map((row) => row.state).sort());
});

it.each(markCases("settings-api-keys"))("sends $marks page_load with $state", async ({ state, marks }) => {
  visitFresh("/settings?section=api-keys");
  await MARK_STATES[state]!();
  if (marks) await waitFor(() => expect(loads()).toHaveLength(marks));
  else expect(loads()).toEqual([]);
});
