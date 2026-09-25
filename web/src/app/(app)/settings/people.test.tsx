import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import { apiUrl } from "@/data/test-support";

import { People } from "./people";

function response(payload: unknown, status = 200): Response {
  return { ok: status >= 200 && status < 300, status, json: async () => payload } as Response;
}

const minutesAgo = (minutes: number) => new Date(Date.now() - minutes * 60_000).toISOString();

// `PeopleRead` as routers/people.py serializes it.
function peopleBody(deletionSync: unknown = null) {
  return {
    people: [
      { user_id: "user_owner", display_name: "Owner", email: "owner@example.com", role: "admin", is_active: true, created_at: minutesAgo(9000) },
      { user_id: "user_amy", display_name: "Amy", email: "amy@example.com", role: "contributor", is_active: true, created_at: minutesAgo(120) },
      { user_id: "user_ben", display_name: "Ben", email: "ben@example.com", role: "dev", is_active: true, created_at: minutesAgo(60) },
      { user_id: "user_lab", display_name: "Lab", email: null, role: "lab", is_active: true, created_at: minutesAgo(30) },
    ],
    deletion_sync: deletionSync,
  };
}

function mount() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
  render(<QueryClientProvider client={client}><People /></QueryClientProvider>);
}

const row = (name: string) => screen.getByRole("cell", { name: new RegExp(name) }).closest("tr")!;

afterEach(() => vi.unstubAllGlobals());

describe("People", () => {
  it("offers Dev only between contributor and dev; the owner and lab rows have no toggle", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(response(peopleBody())));
    mount();

    await screen.findByText("Amy");
    expect(within(row("Amy")).getByRole("button", { name: "Make dev" })).toBeInTheDocument();
    expect(within(row("Ben")).getByRole("button", { name: "Remove dev" })).toBeInTheDocument();
    expect(within(row("Owner")).queryByRole("button")).toBeNull();
    expect(within(row("Owner")).getByText("owner")).toBeInTheDocument();
    expect(within(row("Lab")).queryByRole("button")).toBeNull();
  });

  it("grants dev through the role route and reloads the list", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(response(peopleBody()))
      .mockResolvedValueOnce(response({ ...peopleBody().people[1], role: "dev" }))
      .mockResolvedValue(response(peopleBody()));
    vi.stubGlobal("fetch", fetchMock);
    mount();

    await userEvent.setup().click(await screen.findByRole("button", { name: "Make dev" }));

    const put = fetchMock.mock.calls[1]!;
    expect(put[0]).toBe(apiUrl("/admin/people/user_amy/role"));
    expect(put[1]).toMatchObject({ method: "PUT", body: JSON.stringify({ role: "dev" }) });
    await vi.waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(3));
  });

  it("shows the server's refusal", async () => {
    vi.stubGlobal(
      "fetch",
      vi
        .fn()
        .mockResolvedValueOnce(response(peopleBody()))
        .mockResolvedValueOnce(response({ detail: "'user_amy' has a deleted identity and cannot be granted a role" }, 409)),
    );
    mount();

    await userEvent.setup().click(await screen.findByRole("button", { name: "Make dev" }));

    expect(await screen.findByRole("alert")).toHaveTextContent("has a deleted identity");
  });

  it.each([
    [null, "No WorkOS application is configured"],
    [{ checked_at: minutesAgo(4), interval_seconds: 300, stale: false }, "last synced 4m ago; the sync runs every 5 minutes"],
    [{ checked_at: minutesAgo(40), interval_seconds: 300, stale: true }, "last ran 40m ago, more than three runs late"],
    [{ checked_at: null, interval_seconds: 300, stale: true }, "has never run"],
  ])("reports the deletion sync: %j", async (sync, text) => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(response(peopleBody(sync))));
    mount();

    expect(await screen.findByText(new RegExp(text))).toBeInTheDocument();
  });
});
