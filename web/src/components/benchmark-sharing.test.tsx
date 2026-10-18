import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";
import { BenchmarkSharing } from "./benchmark-sharing";

/** Mount the real sharing client with a fresh query cache. */
function mount() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
  render(<QueryClientProvider client={client}><BenchmarkSharing benchmarkId="benchmark" userId="owner" onClose={() => undefined} /></QueryClientProvider>);
}

afterEach(() => vi.unstubAllGlobals());

it("grants View, changes to Edit and revokes the named recipient", async () => {
  let people: { user_id: string; email: string; display_name: string; can_edit: boolean }[] = [];
  const writes: unknown[] = [];
  vi.stubGlobal("fetch", vi.fn(async (_url: string, init?: RequestInit) => {
    if (init?.method === "PUT") {
      const body = JSON.parse(String(init.body)); writes.push(body);
      people = [{ user_id: "friend", email: body.email, display_name: "Friend", can_edit: body.can_edit }];
    }
    if (init?.method === "DELETE") { writes.push("revoke"); people = []; }
    return new Response(JSON.stringify(people), { status: 200 });
  }));
  const user = userEvent.setup();
  mount();
  await user.type(screen.getByLabelText("Account email"), "friend@example.com");
  await user.click(screen.getByRole("button", { name: "Share" }));
  await screen.findByText("Friend");
  expect(writes[0]).toEqual({ email: "friend@example.com", can_edit: false });
  await user.selectOptions(screen.getByLabelText("Access for friend@example.com"), "edit");
  await waitFor(() => expect(writes[1]).toEqual({ email: "friend@example.com", can_edit: true }));
  await waitFor(() => expect(screen.getByRole("button", { name: "Remove" })).toBeEnabled());
  await user.click(screen.getByRole("button", { name: "Remove" }));
  await waitFor(() => expect(screen.queryByText("Friend")).not.toBeInTheDocument());
  expect(writes[2]).toBe("revoke");
});

it("keeps the email and permission when a share fails so it can be retried", async () => {
  vi.stubGlobal("fetch", vi.fn(async (_url: string, init?: RequestInit) =>
    new Response(JSON.stringify(init?.method === "PUT" ? { detail: "The recipient must sign in first." } : []), { status: init?.method === "PUT" ? 422 : 200 })));
  const user = userEvent.setup();
  mount();
  await user.type(screen.getByLabelText("Account email"), "friend@example.com");
  await user.selectOptions(screen.getByLabelText("Access", { exact: true }), "edit");
  await user.click(screen.getByRole("button", { name: "Share" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("The recipient must sign in first.");
  expect(screen.getByLabelText("Account email")).toHaveValue("friend@example.com");
  expect(screen.getByLabelText("Access", { exact: true })).toHaveValue("edit");
});

it("ignores a dispatched access change when a recipient has no email", async () => {
  const writes: unknown[] = [];
  vi.stubGlobal("fetch", vi.fn(async (_url: string, init?: RequestInit) => {
    if (init?.method === "PUT") writes.push(JSON.parse(String(init.body)));
    return new Response(JSON.stringify([{ user_id: "friend", email: null, display_name: "Friend", can_edit: false }]), { status: 200 });
  }));
  mount();
  const access = await screen.findByLabelText("Access for Friend");
  expect(access).toBeDisabled();
  // Exercise the callback directly; normal user interaction cannot change this disabled select.
  await act(async () => { fireEvent.change(access, { target: { value: "edit" } }); });
  expect(writes).toEqual([]);
});

it("suggests the accounts a share would accept and drops a new recipient from them", async () => {
  let candidates = [
    { user_id: "friend", email: "friend@example.com", display_name: "Friend" },
    { user_id: "pal", email: "pal@example.com", display_name: null },
  ];
  vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
    if (init?.method === "PUT") candidates = candidates.filter((person) => person.email !== "friend@example.com");
    if (url.endsWith("/share-candidates")) return new Response(JSON.stringify(candidates), { status: 200 });
    return new Response(JSON.stringify([]), { status: 200 });
  }));
  const user = userEvent.setup();
  mount();
  const field = screen.getByLabelText("Account email");
  /** The email values the field currently suggests, in order. */
  const options = () => [...(field as HTMLInputElement).list!.options].map((option) => option.value);
  await waitFor(() => expect(options()).toEqual(["friend@example.com", "pal@example.com"]));
  expect(field).toHaveAttribute("autocomplete", "off");
  await user.type(field, "friend@example.com");
  await user.click(screen.getByRole("button", { name: "Share" }));
  await waitFor(() => expect(options()).toEqual(["pal@example.com"]));
});

it("says when account suggestions fail to load and keeps the email field usable", async () => {
  vi.stubGlobal("fetch", vi.fn(async (url: string) =>
    url.endsWith("/share-candidates")
      ? new Response(JSON.stringify({ detail: "directory down" }), { status: 500 })
      : new Response(JSON.stringify([]), { status: 200 })));
  mount();
  expect(await screen.findByRole("alert")).toHaveTextContent("Could not load account suggestions: directory down");
  expect(screen.getByLabelText("Account email")).toBeEnabled();
});
