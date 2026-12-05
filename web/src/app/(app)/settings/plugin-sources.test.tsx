import { StrictMode, type ReactNode } from "react";
import { defaultScheduler, focusManager, notifyManager, QueryClient, QueryClientProvider, useQuery } from "@tanstack/react-query";
import { act, fireEvent, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import type { PluginSources } from "@/data/plugin-settings-client";
import * as identityStore from "@/lib/identity-store";
import { ZERO_PENDING } from "@/lib/zero-connection";

/** The live source snapshot, with commits delivered as subscription events. */
const replica = vi.hoisted(() => {
  let snapshot: unknown;
  const listeners = new Set<() => void>();
  return {
    /** Return the latest authorized snapshot. */
    read: () => snapshot,
    /** Publish a new replica answer. */
    commit(next: unknown) { snapshot = next; listeners.forEach((listener) => listener()); },
    /** Subscribe until the component unmounts. */
    subscribe(listener: () => void) { listeners.add(listener); return () => listeners.delete(listener); },
  };
});
vi.mock("@/lib/zero-reads", async (importOriginal) => {
  const { useSyncExternalStore } = await import("react");
  return {
    ...await importOriginal<typeof import("@/lib/zero-reads")>(),
    useZeroPluginSources: () => useSyncExternalStore(replica.subscribe, replica.read),
  };
});

import { PluginSourcesSection } from "./plugin-sources";

const SPEC: PluginSources = {
  title: "Mail sources", key: "address",
  fields: [{ name: "address", label: "Sender address", kind: "text", required: true, help: "" }],
};
const GMAIL_CHECKS = [
  { name: "label", ok: false, detail: "missing in Gmail" },
  { name: "filter", ok: false, detail: "no filter labels this sender" },
  { name: "mail", ok: false, detail: "no email from this sender yet" },
];
const HEALTHY_GMAIL_CHECKS = [
  { name: "label", ok: true, detail: "" },
  { name: "filter", ok: true, detail: "" },
  { name: "mail", ok: true, detail: "Approval email" },
];
const SIGN_IN_CHECKS = [
  { name: "sign-in", ok: false, detail: "Sign in again to check this source." },
];
/** A stored view with the same checks the API projects. */
function snapshot(
  revision = 1,
  addresses = ["hello@aikido.dev"],
  { checks = GMAIL_CHECKS, needsSignIn = false }: { checks?: typeof GMAIL_CHECKS; needsSignIn?: boolean } = {},
) {
  return {
    plugin: "alert-triage", revision,
    view: { rows: addresses.map((address) => ({ values: { address }, checks: [
      ...checks,
    ] })), needs_sign_in: needsSignIn, sign_in: true },
  };
}
/** A control observer proves the focus stimulus reaches TanStack Query. */
function FocusControl({ read }: { read: () => Promise<string> }) {
  useQuery({ queryKey: ["focus-control"], queryFn: read, refetchOnWindowFocus: "always" });
  return null;
}

/** Mount the section as Settings does, over a fresh query cache. */
function show(focusProbe?: () => Promise<string>) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const mounted = render(<PluginSourcesSection plugin="alert-triage" spec={SPEC} />, {
    /** Preserve the same cache when a test changes the plugin. */
    wrapper: ({ children }: { children: ReactNode }) => <QueryClientProvider client={client}>{focusProbe ? <FocusControl read={focusProbe} /> : null}{children}</QueryClientProvider>,
  });
  return { ...mounted, client };
}

beforeEach(() => {
  identityStore.setIdentity(identityStore.PRESETS.admin);
  replica.commit(snapshot());
});
afterEach(() => {
  vi.unstubAllGlobals();
  focusManager.setFocused(undefined);
  notifyManager.setScheduler(defaultScheduler);
  identityStore.setIdentity(identityStore.PRESETS.contributor);
});

it("waits for Zero without a saved-list GET, shows its checks, and finds senders only on click", async () => {
  const request = vi.fn<typeof fetch>(async () => new Response(JSON.stringify([{ values: { address: "new@example.com" }, detail: "Recent mail" }])));
  vi.stubGlobal("fetch", request);
  replica.commit(ZERO_PENDING);
  show();
  expect(request).not.toHaveBeenCalled();
  expect(screen.getByRole("button", { name: "Add a source" })).toBeDisabled();

  act(() => replica.commit(snapshot()));
  expect(screen.getByText("hello@aikido.dev")).toBeInTheDocument();
  expect(screen.getByText("✗ label: missing in Gmail")).toBeInTheDocument();
  expect(screen.getByText("✗ filter: no filter labels this sender")).toBeInTheDocument();
  expect(screen.getByText("✗ mail: no email from this sender yet")).toBeInTheDocument();
  expect(request).not.toHaveBeenCalled();

  await userEvent.click(screen.getByRole("button", { name: "Find senders" }));
  expect(await screen.findByText("new@example.com")).toBeInTheDocument();
  expect(request).toHaveBeenCalledTimes(1);
  expect(request.mock.calls[0]?.[0]).toMatch(/\/sources\/suggestions$/);
});

it("rechecks once, takes fresh checks from Zero, and keeps an unsaved edit", async () => {
  const checked = snapshot(2, ["hello@aikido.dev"], { checks: HEALTHY_GMAIL_CHECKS });
  const request = vi.fn<typeof fetch>(async () => new Response(JSON.stringify({ ...checked.view, revision: 2 })));
  vi.stubGlobal("fetch", request);
  show();
  expect(screen.getByText("✗ label: missing in Gmail")).toBeInTheDocument();
  expect(screen.getByText("✗ filter: no filter labels this sender")).toBeInTheDocument();
  expect(screen.getByText("✗ mail: no email from this sender yet")).toBeInTheDocument();
  await userEvent.click(screen.getByRole("button", { name: "Edit" }));
  await userEvent.clear(screen.getByRole("textbox"));
  await userEvent.type(screen.getByRole("textbox"), "draft@example.com");
  await userEvent.click(screen.getByRole("button", { name: "Recheck" }));
  expect(request).toHaveBeenCalledTimes(1);
  expect(request.mock.calls[0]?.[0]).toMatch(/\/sources\/recheck$/);
  expect(request.mock.calls[0]?.[1]).toMatchObject({ method: "POST" });
  expect(screen.getByRole("button", { name: "Recheck" })).toBeDisabled();
  expect(screen.getByText("✗ label: missing in Gmail")).toBeInTheDocument();
  expect(screen.getByText("✗ filter: no filter labels this sender")).toBeInTheDocument();
  expect(screen.getByText("✗ mail: no email from this sender yet")).toBeInTheDocument();

  act(() => replica.commit(checked));
  expect(screen.getByText("✓ label")).toBeInTheDocument();
  expect(screen.getByText("✓ filter")).toBeInTheDocument();
  expect(screen.getByText("✓ mail")).toHaveAttribute("title", "Approval email");
  expect(screen.getByRole("textbox")).toHaveValue("draft@example.com");
  expect(screen.getByRole("button", { name: "Recheck" })).toBeEnabled();
  expect(request).toHaveBeenCalledTimes(1);
});

it("shows a refused Gmail sign-in check and its recovery link", () => {
  replica.commit(snapshot(1, ["hello@aikido.dev"], { checks: SIGN_IN_CHECKS, needsSignIn: true }));
  show();
  expect(screen.getByText("✗ sign-in: Sign in again to check this source.")).toBeInTheDocument();
  expect(screen.getByRole("status")).toHaveTextContent("Saving needs a permission the stored sign-in does not grant.");
  expect(screen.getByRole("link", { name: "Sign in again" })).toHaveAttribute(
    "href",
    expect.stringMatching(/\/plugin-events\/alert-triage\/sign-in$/),
  );
});

it("prevents another whole-list edit until Zero carries the saved revision", async () => {
  const request = vi.fn<typeof fetch>(async () => new Response(JSON.stringify({ ...snapshot(2, []).view, revision: 2 })));
  vi.stubGlobal("fetch", request);
  show();
  await userEvent.click(screen.getByRole("button", { name: "Remove" }));
  expect(request.mock.calls[0]?.[1]).toMatchObject({ method: "PUT", body: '{"rows":[]}' });
  expect(screen.getByRole("button", { name: "Add a source" })).toBeDisabled();
  expect(screen.getByRole("button", { name: "Remove" })).toBeDisabled();
  expect(screen.getByRole("button", { name: "Edit" })).toBeDisabled();

  act(() => replica.commit(snapshot(2, [])));
  expect(screen.getByRole("button", { name: "Add a source" })).toBeEnabled();
  expect(screen.queryByText("hello@aikido.dev")).not.toBeInTheDocument();
  expect(request).toHaveBeenCalledTimes(1);
});

it("drops an edited row's draft if another save moves that row", async () => {
  vi.stubGlobal("fetch", vi.fn());
  replica.commit(snapshot(1, ["first@example.com", "second@example.com"]));
  show();
  await userEvent.click(screen.getAllByRole("button", { name: "Edit" })[1]!);
  expect(screen.getByRole("textbox")).toHaveValue("second@example.com");
  act(() => replica.commit(snapshot(2, ["second@example.com"])));
  expect(screen.queryByRole("form", { name: "Edit source" })).not.toBeInTheDocument();
});

it("keeps an edited row's draft while unavailable Zero sources reload unchanged", async () => {
  let finish!: (response: Response) => void;
  const request = vi.fn<typeof fetch>(() => new Promise<Response>((resolve) => { finish = resolve; }));
  vi.stubGlobal("fetch", request);
  replica.commit(snapshot(1, ["hello@aikido.dev"]));
  show();
  await userEvent.click(screen.getByRole("button", { name: "Edit" }));
  await userEvent.clear(screen.getByRole("textbox"));
  await userEvent.type(screen.getByRole("textbox"), "draft@example.com");

  act(() => replica.commit(undefined));
  await act(async () => {});
  expect(request).toHaveBeenCalledTimes(1);
  expect(request.mock.calls[0]?.[0]).toMatch(/\/plugin-events\/alert-triage\/sources$/);
  await act(async () => finish(new Response(JSON.stringify(snapshot().view))));

  expect(await screen.findByText("hello@aikido.dev")).toBeInTheDocument();
  expect(screen.getByRole("textbox")).toHaveValue("draft@example.com");
  expect(request).toHaveBeenCalledTimes(1);
});

it.each([
  [ZERO_PENDING, "Reading the sources…"],
  [{ zeroReadRevokedAt: 4 }, "Access to the saved sources was withdrawn."],
] as const)("explains the missing snapshot and makes no GET (%s)", async (answer, message) => {
  const request = vi.fn();
  vi.stubGlobal("fetch", request);
  show();
  await userEvent.click(screen.getByRole("button", { name: "Edit" }));
  act(() => replica.commit(answer));
  expect(screen.getByText(message)).toBeInTheDocument();
  expect(screen.queryByText("hello@aikido.dev")).not.toBeInTheDocument();
  expect(screen.queryByRole("form")).not.toBeInTheDocument();
  expect(request).not.toHaveBeenCalled();
});

it.each(["Find senders", "Remove", "Recheck"])("clears every private answer on a 403 from %s", async (action) => {
  let refuse = false;
  const request = vi.fn(async () => new Response(JSON.stringify(refuse ? { detail: "forbidden" } : [{ values: { address: "new@example.com" }, detail: "Mail" }]), { status: refuse ? 403 : 200 }));
  vi.stubGlobal("fetch", request);
  show();
  await userEvent.click(screen.getByRole("button", { name: "Find senders" }));
  expect(await screen.findByText("new@example.com")).toBeInTheDocument();
  await userEvent.click(screen.getByRole("button", { name: "Edit" }));
  refuse = true;
  await userEvent.click(screen.getByRole("button", { name: action }));
  expect(await screen.findByRole("alert")).toHaveTextContent("forbidden");
  expect(screen.queryByText("hello@aikido.dev")).not.toBeInTheDocument();
  expect(screen.queryByText("new@example.com")).not.toBeInTheDocument();
  expect(screen.queryByRole("form")).not.toBeInTheDocument();
  act(() => replica.commit(snapshot(2)));
  expect(screen.queryByText("hello@aikido.dev")).not.toBeInTheDocument();
});

it.each(["identity", "withdrawal", "plugin"])("ignores a late suggestion after %s changes", async (change) => {
  let finish!: (response: Response) => void;
  const request = vi.fn<typeof fetch>(() => new Promise<Response>((resolve) => { finish = resolve; }));
  vi.stubGlobal("fetch", request);
  const mounted = show();
  await userEvent.click(screen.getByRole("button", { name: "Edit" }));
  await userEvent.click(screen.getByRole("button", { name: "Find senders" }));
  if (change === "identity") act(() => identityStore.setIdentity({ ...identityStore.PRESETS.admin, userId: "another-admin" }));
  else if (change === "withdrawal") act(() => replica.commit({ zeroReadRevokedAt: 5 }));
  else mounted.rerender(<PluginSourcesSection plugin="other-plugin" spec={SPEC} />);
  expect(request.mock.calls[0]?.[1]?.signal?.aborted).toBe(true);
  await act(async () => finish(new Response(JSON.stringify([{ values: { address: "late@example.com" }, detail: "Old viewer" }]))));
  expect(screen.queryByRole("form")).not.toBeInTheDocument();
  expect(screen.queryByText("late@example.com")).not.toBeInTheDocument();
});

it("keeps explicit requests working through the development effect cleanup", async () => {
  const request = vi.fn(async () => new Response("[]"));
  vi.stubGlobal("fetch", request);
  render(<StrictMode><QueryClientProvider client={new QueryClient()}><PluginSourcesSection plugin="alert-triage" spec={SPEC} /></QueryClientProvider></StrictMode>);
  await userEvent.click(screen.getByRole("button", { name: "Find senders" }));
  expect(request).toHaveBeenCalledTimes(1);
});

it("lets an authorized missing projection recover through an explicit Recheck", async () => {
  const request = vi.fn(async () => new Response(JSON.stringify({ ...snapshot(1).view, revision: 1 })));
  vi.stubGlobal("fetch", request);
  replica.commit({ plugin: "alert-triage", revision: 0, view: null });
  show();
  expect(screen.getByRole("button", { name: "Add a source" })).toBeDisabled();
  expect(screen.getByRole("button", { name: "Find senders" })).toBeDisabled();
  expect(screen.getByRole("status")).toHaveTextContent("Saved source checks are unavailable.");
  expect(screen.getByRole("button", { name: "Recheck" })).toBeEnabled();
  expect(request).not.toHaveBeenCalled();
  await userEvent.click(screen.getByRole("button", { name: "Recheck" }));
  expect(request).toHaveBeenCalledTimes(1);
  act(() => replica.commit(snapshot()));
  expect(screen.getByText("hello@aikido.dev")).toBeInTheDocument();
});

it("keeps a loaded empty list distinct from an unavailable projection", () => {
  const request = vi.fn();
  vi.stubGlobal("fetch", request);
  replica.commit(snapshot(1, []));
  show();
  expect(screen.queryByRole("status")).not.toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Add a source" })).toBeEnabled();
  expect(screen.getByRole("button", { name: "Find senders" })).toBeEnabled();
  expect(request).not.toHaveBeenCalled();
});

it.each(["identity", "withdrawal", "plugin"])("ignores a late save after %s changes", async (change) => {
  let finish!: (response: Response) => void;
  const request = vi.fn<typeof fetch>(() => new Promise<Response>((resolve) => { finish = resolve; }));
  vi.stubGlobal("fetch", request);
  const mounted = show();
  await userEvent.click(screen.getByRole("button", { name: "Remove" }));
  if (change === "identity") act(() => identityStore.setIdentity({ ...identityStore.PRESETS.admin, userId: "another-admin" }));
  else if (change === "withdrawal") act(() => replica.commit({ zeroReadRevokedAt: 5 }));
  else mounted.rerender(<PluginSourcesSection plugin="other-plugin" spec={SPEC} />);
  expect(request.mock.calls[0]?.[1]?.signal?.aborted).toBe(true);
  await act(async () => finish(new Response(JSON.stringify({ ...snapshot(99, ["late@example.com"]).view, revision: 99 }))));
  expect(screen.queryByText("late@example.com")).not.toBeInTheDocument();
  if (change !== "withdrawal") expect(screen.getByRole("button", { name: "Add a source" })).toBeEnabled();
});

it("keeps field refusal messages scoped to validation and withdraws a structured 403", async () => {
  vi.stubGlobal("fetch", vi.fn(async () => new Response(JSON.stringify({ detail: { message: "forbidden", field: "address" } }), { status: 403 })));
  show();
  await userEvent.click(screen.getByRole("button", { name: "Recheck" }));
  expect(await screen.findByRole("alert")).toBeInTheDocument();
  expect(screen.queryByText("hello@aikido.dev")).not.toBeInTheDocument();
});

it("drops the private editor and suggestions when the viewer loses the admin role", async () => {
  vi.stubGlobal("fetch", vi.fn(async () => new Response(JSON.stringify([{ values: { address: "new@example.com" }, detail: "Mail" }]))));
  show();
  await userEvent.click(screen.getByRole("button", { name: "Edit" }));
  await userEvent.click(screen.getByRole("button", { name: "Find senders" }));
  expect(await screen.findByText("new@example.com")).toBeInTheDocument();
  act(() => identityStore.setIdentity({ ...identityStore.PRESETS.admin, role: "contributor" }));
  expect(screen.queryByText("hello@aikido.dev")).not.toBeInTheDocument();
  expect(screen.queryByText("new@example.com")).not.toBeInTheDocument();
  expect(screen.queryByRole("form")).not.toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Recheck" })).not.toBeInTheDocument();
});

it("stops offering a sender after the saved source reaches Zero", async () => {
  const request = vi.fn<typeof fetch>(async (...args) => new Response(JSON.stringify(args[1]?.method === "PUT"
    ? { ...snapshot(2, ["new@example.com"]).view, revision: 2 }
    : [{ values: { address: "new@example.com" }, detail: "Mail" }])));
  vi.stubGlobal("fetch", request);
  replica.commit(snapshot(1, []));
  show();
  await userEvent.click(screen.getByRole("button", { name: "Find senders" }));
  await screen.findByText("new@example.com");
  await userEvent.click(screen.getByRole("button", { name: "Add" }));
  await userEvent.click(screen.getByRole("button", { name: "Save source" }));
  expect(screen.getByRole("button", { name: "Add" })).toBeDisabled();
  act(() => replica.commit(snapshot(2, ["new@example.com"])));
  expect(screen.queryByRole("list", { name: "Suggested senders" })).not.toBeInTheDocument();
  expect(screen.getByText("new@example.com")).toBeInTheDocument();
  expect(request).toHaveBeenCalledTimes(2);
});

it("keeps the draft and names the invalid field when a save returns 422", async () => {
  vi.stubGlobal("fetch", vi.fn(async () => new Response(JSON.stringify({ detail: { message: "Invalid sender", field: "address" } }), { status: 422 })));
  show();
  await userEvent.click(screen.getByRole("button", { name: "Edit" }));
  await userEvent.click(screen.getByRole("button", { name: "Save source" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("Invalid sender");
  expect(screen.getByRole("textbox")).toHaveAttribute("aria-invalid", "true");
  expect(screen.getByText("hello@aikido.dev")).toBeInTheDocument();
  expect(screen.getByRole("form", { name: "Edit source" })).toBeInTheDocument();
});

it("reads the saved list once when Zero cannot answer and uses committed fallback writes", async () => {
  replica.commit(undefined);
  const request = vi.fn<typeof fetch>(async (_url, options) => {
    if (options?.method === "POST") return new Response(JSON.stringify({ ...snapshot(3, ["hello@aikido.dev"], { checks: HEALTHY_GMAIL_CHECKS }).view, revision: 3 }));
    if (options?.method === "PUT") return new Response(JSON.stringify({ ...snapshot(4, []).view, revision: 4 }));
    return new Response(JSON.stringify(snapshot().view));
  });
  vi.stubGlobal("fetch", request);
  const focusProbe = vi.fn(async () => "focused");
  show(focusProbe);
  expect(await screen.findByText("hello@aikido.dev")).toBeInTheDocument();
  expect(request).toHaveBeenCalledTimes(1);
  expect(request.mock.calls[0]?.[0]).toMatch(/\/plugin-events\/alert-triage\/sources$/);
  expect(request.mock.calls[0]?.[1]?.method).toBeUndefined();
  await act(async () => { focusManager.setFocused(false); focusManager.setFocused(true); });
  expect(focusProbe).toHaveBeenCalledTimes(2);
  expect(request).toHaveBeenCalledTimes(1);

  fireEvent.click(screen.getByRole("button", { name: "Edit" }));
  fireEvent.change(screen.getByRole("textbox"), { target: { value: "draft@example.com" } });
  fireEvent.click(screen.getByRole("button", { name: "Recheck" }));
  expect(await screen.findByText("✓ label")).toBeInTheDocument();
  expect(screen.getByRole("textbox")).toHaveValue("draft@example.com");
  expect(screen.getByRole("button", { name: "Recheck" })).toBeEnabled();
  fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
  fireEvent.click(screen.getByRole("button", { name: "Remove" }));
  await act(async () => {});
  expect(screen.queryByText("hello@aikido.dev")).not.toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Add a source" })).toBeEnabled();
  expect(request).toHaveBeenCalledTimes(3);
  expect(request.mock.calls.map((call) => call[1]?.method)).toEqual([undefined, "POST", "PUT"]);
});

it("does not read unavailable sources for a viewer without admin access", async () => {
  replica.commit(undefined);
  identityStore.setIdentity(identityStore.PRESETS.contributor);
  const request = vi.fn();
  vi.stubGlobal("fetch", request);
  show();
  await act(async () => {});
  expect(request).not.toHaveBeenCalled();
  expect(screen.queryByRole("button", { name: "Recheck" })).not.toBeInTheDocument();
});

it.each([403, 502])("does not retry a failed fallback read (%s)", async (status) => {
  replica.commit(undefined);
  const request = vi.fn(async () => new Response(JSON.stringify({ detail: "Cannot read sources" }), { status }));
  vi.stubGlobal("fetch", request);
  const focusProbe = vi.fn(async () => "focused");
  const mounted = show(focusProbe);
  expect(await screen.findByRole("alert")).toHaveTextContent("Cannot read sources");
  mounted.rerender(<PluginSourcesSection plugin="alert-triage" spec={SPEC} />);
  await act(async () => { focusManager.setFocused(false); focusManager.setFocused(true); });
  expect(focusProbe).toHaveBeenCalledTimes(2);
  expect(request).toHaveBeenCalledTimes(1);
  expect(screen.queryByText("hello@aikido.dev")).not.toBeInTheDocument();
});

it.each(["identity", "withdrawal", "plugin", "role", "pending", "ready"])("aborts a fallback read and rejects its late answer after %s changes", async (change) => {
  replica.commit(undefined);
  const pending: { finish: (response: Response) => void; signal?: AbortSignal | null }[] = [];
  const request = vi.fn<typeof fetch>((_url, options) => new Promise<Response>((finish) => { pending.push({ finish, signal: options?.signal }); }));
  vi.stubGlobal("fetch", request);
  const mounted = show();
  await act(async () => {});
  expect(pending).toHaveLength(1);
  if (change === "identity") act(() => identityStore.setIdentity({ ...identityStore.PRESETS.admin, userId: "another-admin" }));
  else if (change === "withdrawal") act(() => replica.commit({ zeroReadRevokedAt: 7 }));
  else if (change === "role") act(() => identityStore.setIdentity(identityStore.PRESETS.contributor));
  else if (change === "pending") act(() => replica.commit(ZERO_PENDING));
  else if (change === "ready") act(() => replica.commit(snapshot()));
  else mounted.rerender(<PluginSourcesSection plugin="other-plugin" spec={SPEC} />);
  expect(pending[0]?.signal?.aborted).toBe(true);
  await act(async () => pending[0]!.finish(new Response(JSON.stringify(snapshot(1, ["late@example.com"]).view))));
  expect(screen.queryByText("late@example.com")).not.toBeInTheDocument();
  expect(request).toHaveBeenCalledTimes(["identity", "plugin"].includes(change) ? 2 : 1);
});

it("does not keep a fallback answer after a write refuses access", async () => {
  replica.commit(undefined);
  const request = vi.fn<typeof fetch>(async (_url, options) => options?.method
    ? new Response(JSON.stringify({ detail: "forbidden" }), { status: 403 })
    : new Response(JSON.stringify(snapshot().view)));
  vi.stubGlobal("fetch", request);
  const { client } = show();
  await screen.findByText("hello@aikido.dev");
  fireEvent.click(screen.getByRole("button", { name: "Remove" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("forbidden");
  expect(client.getQueryCache().getAll().every((query) => query.state.data === undefined)).toBe(true);
  expect(screen.queryByText("hello@aikido.dev")).not.toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Add a source" })).not.toBeInTheDocument();
  expect(request).toHaveBeenCalledTimes(2);
});


it.each(["identity", "plugin", "withdrawal", "role"])("drops a cached fallback answer when %s changes", async (change) => {
  replica.commit(undefined);
  const request = vi.fn<typeof fetch>()
    .mockResolvedValueOnce(new Response(JSON.stringify(snapshot().view)))
    .mockImplementation(() => new Promise<Response>(() => {}));
  vi.stubGlobal("fetch", request);
  const mounted = show();
  await screen.findByText("hello@aikido.dev");
  if (change === "identity") act(() => identityStore.setIdentity({ ...identityStore.PRESETS.admin, userId: "another-admin" }));
  else if (change === "withdrawal") act(() => replica.commit({ zeroReadRevokedAt: 7 }));
  else if (change === "role") act(() => identityStore.setIdentity(identityStore.PRESETS.contributor));
  else mounted.rerender(<PluginSourcesSection plugin="other-plugin" spec={SPEC} />);
  expect(screen.queryByText("hello@aikido.dev")).not.toBeInTheDocument();
  expect(mounted.client.getQueryCache().getAll().every((query) => query.state.data === undefined)).toBe(true);
  expect(request).toHaveBeenCalledTimes(["identity", "plugin"].includes(change) ? 2 : 1);
});

it.each(["Remove", "Recheck"])("carries a confirmed fallback %s across stale Zero, pending, and recovery", async (action) => {
  replica.commit(undefined);
  const saved = snapshot(4, ["committed@example.com"]);
  let reads = 0;
  const request = vi.fn<typeof fetch>(async (_url, options) => new Response(JSON.stringify(options?.method
    ? { ...saved.view, revision: saved.revision } : reads++ ? saved.view : snapshot().view)));
  vi.stubGlobal("fetch", request);
  show();
  await screen.findByText("hello@aikido.dev");
  fireEvent.click(screen.getByRole("button", { name: action }));
  await screen.findByText("committed@example.com");
  act(() => replica.commit(snapshot(2)));
  expect(screen.getByRole("button", { name: "Add a source" })).toBeDisabled();
  expect(screen.getByRole("button", { name: "Edit" })).toBeDisabled();
  fireEvent.click(screen.getByRole("button", { name: "Remove" }));
  expect(request).toHaveBeenCalledTimes(2);
  act(() => replica.commit(ZERO_PENDING));
  expect(screen.queryByText("committed@example.com")).not.toBeInTheDocument();
  expect(request).toHaveBeenCalledTimes(2);
  act(() => replica.commit(undefined));
  expect(await screen.findByText("committed@example.com")).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Add a source" })).toBeEnabled();
  expect(request).toHaveBeenCalledTimes(3);
  act(() => replica.commit(snapshot(3)));
  expect(screen.getByRole("button", { name: "Add a source" })).toBeDisabled();
  act(() => replica.commit(saved));
  expect(screen.getByRole("button", { name: "Add a source" })).toBeEnabled();
  expect(screen.getByText("committed@example.com")).toBeInTheDocument();
  expect(request).toHaveBeenCalledTimes(3);
});

it.each(["Remove", "Recheck"])("keeps an in-flight fallback %s busy when Zero starts answering", async (action) => {
  replica.commit(undefined);
  let finish!: (response: Response) => void;
  const request = vi.fn<typeof fetch>((_url, options) => options?.method
    ? new Promise<Response>((resolve) => { finish = resolve; })
    : Promise.resolve(new Response(JSON.stringify(snapshot().view))));
  vi.stubGlobal("fetch", request);
  show();
  await screen.findByText("hello@aikido.dev");
  fireEvent.click(screen.getByRole("button", { name: action }));
  act(() => replica.commit(snapshot(2)));
  expect(screen.getByRole("button", { name: "Add a source" })).toBeDisabled();
  expect(request.mock.calls[1]?.[1]?.signal?.aborted).toBe(false);
  act(() => replica.commit(ZERO_PENDING));
  await act(async () => finish(new Response(JSON.stringify({ ...snapshot(4, []).view, revision: 4 }))));
  act(() => replica.commit(snapshot(3)));
  expect(screen.getByRole("button", { name: "Add a source" })).toBeDisabled();
  act(() => replica.commit(snapshot(4, [])));
  expect(screen.getByRole("button", { name: "Add a source" })).toBeEnabled();
  expect(request).toHaveBeenCalledTimes(2);
});

it.each(["identity", "plugin", "role"])("does not carry a committed revision into another %s scope", async (change) => {
  replica.commit(undefined);
  const request = vi.fn<typeof fetch>(async (_url, options) => new Response(JSON.stringify(options?.method
    ? { ...snapshot(99, ["private@example.com"]).view, revision: 99 } : snapshot().view)));
  vi.stubGlobal("fetch", request);
  const mounted = show();
  await screen.findByText("hello@aikido.dev");
  fireEvent.click(screen.getByRole("button", { name: "Recheck" }));
  await screen.findByText("private@example.com");
  act(() => replica.commit(snapshot(2)));
  if (change === "identity") act(() => identityStore.setIdentity({ ...identityStore.PRESETS.admin, userId: "another-admin" }));
  else if (change === "role") act(() => identityStore.setIdentity({ ...identityStore.PRESETS.admin, role: "dev" }));
  else mounted.rerender(<PluginSourcesSection plugin="other-plugin" spec={SPEC} />);
  expect(screen.queryByText("private@example.com")).not.toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Add a source" })).toBeEnabled();
});

it("forgets the committed fallback body when Zero withdraws access", async () => {
  replica.commit(undefined);
  const request = vi.fn<typeof fetch>()
    .mockResolvedValueOnce(new Response(JSON.stringify(snapshot().view)))
    .mockResolvedValueOnce(new Response(JSON.stringify({ ...snapshot(99, ["private@example.com"]).view, revision: 99 })))
    .mockImplementation(() => new Promise<Response>(() => {}));
  vi.stubGlobal("fetch", request);
  show();
  await screen.findByText("hello@aikido.dev");
  fireEvent.click(screen.getByRole("button", { name: "Recheck" }));
  await screen.findByText("private@example.com");
  act(() => replica.commit({ zeroReadRevokedAt: 8 }));
  expect(screen.queryByText("private@example.com")).not.toBeInTheDocument();
  expect(request).toHaveBeenCalledTimes(2);
  act(() => replica.commit(undefined));
  expect(screen.getByRole("status")).toHaveTextContent("Reading the sources…");
  expect(screen.queryByText("private@example.com")).not.toBeInTheDocument();
  expect(request).toHaveBeenCalledTimes(3);
});

it.each([false, true])("reads once for a new unavailable episode after a committed live revision (refusal=%s)", async (refused) => {
  const own = snapshot(4, ["own@example.com"]);
  const external = snapshot(5, ["external@example.com"]);
  const request = vi.fn<typeof fetch>(async (_url, options) => options?.method
    ? new Response(JSON.stringify({ ...own.view, revision: 4 }))
    : new Response(JSON.stringify(refused ? { detail: "Admin access withdrawn" } : external.view), { status: refused ? 403 : 200 }));
  vi.stubGlobal("fetch", request);
  show();
  await act(async () => fireEvent.click(screen.getByRole("button", { name: "Recheck" })));
  act(() => replica.commit(own));
  act(() => replica.commit(external));
  expect(request).toHaveBeenCalledTimes(1);
  await act(async () => replica.commit(undefined));
  expect(request).toHaveBeenCalledTimes(2);
  if (refused) {
    expect(await screen.findByRole("alert")).toHaveTextContent("Admin access withdrawn");
    expect(screen.queryByText("own@example.com")).not.toBeInTheDocument();
    act(() => replica.commit(external));
    expect(screen.queryByText("external@example.com")).not.toBeInTheDocument();
  } else {
    expect(await screen.findByText("external@example.com")).toBeInTheDocument();
    expect(screen.queryByText("own@example.com")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Add a source" })).toBeEnabled();
    await act(async () => { focusManager.setFocused(false); focusManager.setFocused(true); });
    expect(request).toHaveBeenCalledTimes(2);
  }
});

it.each([false, true])("waits for a fresh fallback GET after a newer live list supersedes our commit (failure=%s)", async (failure) => {
  let finish!: (response: Response) => void;
  const own = snapshot(4, ["own@example.com"]);
  const external = snapshot(5, ["external@example.com"]);
  const request = vi.fn<typeof fetch>((_url, options) => options?.method
    ? Promise.resolve(new Response(JSON.stringify({ ...own.view, revision: 4 })))
    : new Promise<Response>((resolve) => { finish = resolve; }));
  vi.stubGlobal("fetch", request);
  show();
  await act(async () => fireEvent.click(screen.getByRole("button", { name: "Recheck" })));
  act(() => replica.commit(external));
  act(() => replica.commit(undefined));
  expect(screen.getByRole("status")).toHaveTextContent("Reading the sources…");
  expect(screen.queryByText("own@example.com")).not.toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Add a source" })).toBeDisabled();
  await act(async () => finish(new Response(JSON.stringify(failure ? { detail: "Provider unavailable" } : external.view), { status: failure ? 502 : 200 })));
  if (failure) {
    expect(await screen.findByRole("alert")).toHaveTextContent("Provider unavailable");
    expect(screen.queryByText("own@example.com")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Remove" })).not.toBeInTheDocument();
  } else {
    expect(await screen.findByText("external@example.com")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Add a source" })).toBeEnabled();
  }
  expect(request).toHaveBeenCalledTimes(2);
});

it("does not let a fallback GET replace a live write confirmed while that GET was in flight", async () => {
  notifyManager.setScheduler(queueMicrotask);
  let finishRead!: (response: Response) => void;
  let finishWrite!: (response: Response) => void;
  const request = vi.fn<typeof fetch>((_url, options) => options?.method
    ? new Promise<Response>((resolve) => { finishWrite = resolve; })
    : new Promise<Response>((resolve) => { finishRead = resolve; }));
  vi.stubGlobal("fetch", request);
  show();
  fireEvent.click(screen.getByRole("button", { name: "Recheck" }));
  act(() => replica.commit(undefined));
  await act(async () => finishWrite(new Response(JSON.stringify({ ...snapshot(4, ["committed@example.com"]).view, revision: 4 }))));
  expect(request.mock.calls[0]?.[1]?.signal?.aborted).toBe(false);
  expect(screen.getByRole("button", { name: "Add a source" })).toBeDisabled();
  await act(async () => finishRead(new Response(JSON.stringify(snapshot().view))));
  expect(screen.getByText("committed@example.com")).toBeInTheDocument();
  expect(screen.queryByText("hello@aikido.dev")).not.toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Add a source" })).toBeEnabled();
  expect(request).toHaveBeenCalledTimes(2);
});

it.each(["Remove", "Recheck"])("shows a crossing %s result after the fallback GET fails", async (action) => {
  let finishRead!: (response: Response) => void;
  let finishWrite!: (response: Response) => void;
  const request = vi.fn<typeof fetch>((_url, options) => options?.method
    ? new Promise<Response>((resolve) => { finishWrite = resolve; })
    : new Promise<Response>((resolve) => { finishRead = resolve; }));
  vi.stubGlobal("fetch", request);
  show();
  fireEvent.click(screen.getByRole("button", { name: action }));
  act(() => replica.commit(undefined));
  await act(async () => finishRead(new Response(JSON.stringify({ detail: "Provider unavailable" }), { status: 502 })));
  expect(await screen.findByRole("alert")).toHaveTextContent("Provider unavailable");
  expect(request.mock.calls[0]?.[1]?.signal?.aborted).toBe(false);
  const saved = snapshot(4, ["committed@example.com"]);
  await act(async () => finishWrite(new Response(JSON.stringify({ ...saved.view, revision: saved.revision }))));
  expect(screen.getByRole("alert")).toHaveTextContent("Provider unavailable");
  expect(screen.getByText("committed@example.com")).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Add a source" })).toBeEnabled();
  act(() => replica.commit(snapshot(3)));
  expect(screen.getByRole("button", { name: "Add a source" })).toBeDisabled();
  act(() => replica.commit(saved));
  expect(screen.getByRole("button", { name: "Add a source" })).toBeEnabled();
  expect(request).toHaveBeenCalledTimes(2);
});

it("shows a busy Save notice and retries the edit only when asked", async () => {
  const saved = snapshot(4, ["external@example.com"]);
  const request = vi.fn<typeof fetch>()
    .mockResolvedValueOnce(new Response(JSON.stringify({ detail: "Another source save is in progress. Try again." }), { status: 409 }))
    .mockResolvedValueOnce(new Response(JSON.stringify({ ...saved.view, revision: saved.revision })));
  vi.stubGlobal("fetch", request);
  show();
  fireEvent.click(screen.getByRole("button", { name: "Remove" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("Another save for this plugin is in progress.");
  expect(screen.getByText("hello@aikido.dev")).toBeInTheDocument();

  act(() => replica.commit(snapshot(3, ["external@example.com", "hello@aikido.dev"])));
  expect(request).toHaveBeenCalledTimes(1);
  await act(async () => fireEvent.click(screen.getByRole("button", { name: "Retry save" })));
  expect(request).toHaveBeenCalledTimes(2);
  expect(request.mock.calls[1]?.[1]).toMatchObject({
    method: "PUT",
    body: JSON.stringify({ rows: [{ address: "external@example.com" }] }),
  });
  act(() => replica.commit(saved));
  expect(screen.getByText("external@example.com")).toBeInTheDocument();
  expect(screen.queryByText("hello@aikido.dev")).not.toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Retry save" })).not.toBeInTheDocument();
});

it("asks the admin to review the current list if the row changed before a Save retry", async () => {
  const request = vi.fn<typeof fetch>().mockResolvedValueOnce(new Response(null, { status: 409 }));
  vi.stubGlobal("fetch", request);
  show();
  fireEvent.click(screen.getByRole("button", { name: "Remove" }));
  const retry = await screen.findByRole("button", { name: "Retry save" });
  act(() => replica.commit(snapshot(3, ["replacement@example.com"])));
  fireEvent.click(retry);
  expect(screen.getByRole("alert")).toHaveTextContent("The source changed. Review the current list and try again.");
  expect(screen.getByText("replacement@example.com")).toBeInTheDocument();
  expect(request).toHaveBeenCalledTimes(1);
});

it("retries a failed fallback read once per click and restores the editor", async () => {
  replica.commit(undefined);
  let finishRetry!: (response: Response) => void;
  const request = vi.fn<typeof fetch>()
    .mockResolvedValueOnce(new Response(JSON.stringify({ detail: "Provider unavailable" }), { status: 502 }))
    .mockImplementationOnce(() => new Promise<Response>((finish) => { finishRetry = finish; }));
  vi.stubGlobal("fetch", request);
  show();
  expect(await screen.findByRole("alert")).toHaveTextContent("Provider unavailable");
  expect(request).toHaveBeenCalledTimes(1);

  const retry = screen.getByRole("button", { name: "Retry" });
  fireEvent.click(retry);
  fireEvent.click(retry);
  expect(request).toHaveBeenCalledTimes(2);
  expect(request.mock.calls[1]?.[1]?.method).toBeUndefined();
  await act(async () => finishRetry(new Response(JSON.stringify(snapshot().view))));
  expect(await screen.findByText("hello@aikido.dev")).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Add a source" })).toBeEnabled();
  expect(screen.queryByRole("button", { name: "Retry" })).not.toBeInTheDocument();
});

it("keeps a commit confirmed during Retry when the older GET completes", async () => {
  notifyManager.setScheduler(queueMicrotask);
  let finishRetry!: (response: Response) => void;
  let finishWrite!: (response: Response) => void;
  const first = snapshot(4, ["first@example.com"]);
  const next = snapshot(5, ["next@example.com"]);
  const request = vi.fn<typeof fetch>()
    .mockImplementationOnce(() => new Promise<Response>((finish) => { finishWrite = finish; }))
    .mockResolvedValueOnce(new Response(JSON.stringify({ detail: "Provider unavailable" }), { status: 502 }))
    .mockImplementationOnce(() => new Promise<Response>((finish) => { finishRetry = finish; }))
    .mockResolvedValueOnce(new Response(JSON.stringify({ ...next.view, revision: next.revision })));
  vi.stubGlobal("fetch", request);
  show();
  fireEvent.click(screen.getByRole("button", { name: "Recheck" }));
  act(() => replica.commit(undefined));
  await screen.findByRole("alert");
  await act(async () => finishWrite(new Response(JSON.stringify({ ...first.view, revision: first.revision }))));
  fireEvent.click(screen.getByRole("button", { name: "Retry" }));
  expect(await screen.findByRole("button", { name: "Retry" })).toBeDisabled();
  fireEvent.click(screen.getByRole("button", { name: "Recheck" }));
  expect(await screen.findByText("next@example.com")).toBeInTheDocument();
  await act(async () => finishRetry(new Response(JSON.stringify(first.view))));
  expect(screen.getByText("next@example.com")).toBeInTheDocument();
  expect(screen.queryByText("first@example.com")).not.toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Retry" })).not.toBeInTheDocument();
  expect(request).toHaveBeenCalledTimes(4);
});

it.each([403, 404])("withdraws the committed view when a retry returns %s", async (status) => {
  const saved = snapshot(4, ["committed@example.com"]);
  let finishWrite!: (response: Response) => void;
  const request = vi.fn<typeof fetch>()
    .mockImplementationOnce(() => new Promise<Response>((finish) => { finishWrite = finish; }))
    .mockResolvedValueOnce(new Response(JSON.stringify({ detail: "Provider unavailable" }), { status: 502 }))
    .mockResolvedValueOnce(new Response(JSON.stringify({ detail: "Source access withdrawn" }), { status }));
  vi.stubGlobal("fetch", request);
  show();
  fireEvent.click(screen.getByRole("button", { name: "Recheck" }));
  act(() => replica.commit(undefined));
  await screen.findByRole("alert");
  await act(async () => finishWrite(new Response(JSON.stringify({ ...saved.view, revision: saved.revision }))));
  expect(screen.getByText("committed@example.com")).toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "Retry" }));
  expect(await screen.findByText("Source access withdrawn")).toBeInTheDocument();
  expect(screen.queryByText("committed@example.com")).not.toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Retry" })).not.toBeInTheDocument();
  act(() => replica.commit(saved));
  expect(screen.queryByText("committed@example.com")).not.toBeInTheDocument();
  expect(request).toHaveBeenCalledTimes(3);
});

it.each(["Find senders", "Recheck"])("shows the access refusal from %s after earlier validation and suggestion errors", async (action) => {
  let stage = "validation";
  const request = vi.fn(async () => new Response(JSON.stringify({ detail: stage === "validation"
    ? { message: "Invalid sender", field: "address" } : stage === "suggestion" ? "Temporary provider failure" : "Admin access withdrawn" }),
  { status: stage === "validation" ? 422 : stage === "suggestion" ? 502 : 403 }));
  vi.stubGlobal("fetch", request);
  show();
  fireEvent.click(screen.getByRole("button", { name: "Edit" }));
  fireEvent.click(screen.getByRole("button", { name: "Save source" }));
  await screen.findByText("Invalid sender");
  stage = "suggestion";
  fireEvent.click(screen.getByRole("button", { name: "Find senders" }));
  await screen.findByText("Could not read recent mail: Temporary provider failure");
  stage = "denied";
  await act(async () => fireEvent.click(screen.getByRole("button", { name: action })));
  expect(screen.getByRole("alert")).toHaveTextContent("Admin access withdrawn");
  expect(screen.queryByText("Invalid sender")).not.toBeInTheDocument();
  const requestsAtRefusal = request.mock.calls.length;
  act(() => replica.commit(undefined));
  expect(request).toHaveBeenCalledTimes(requestsAtRefusal);
  expect(screen.getByRole("alert")).toHaveTextContent("Admin access withdrawn");
  expect(screen.queryByRole("button", { name: "Add a source" })).not.toBeInTheDocument();
});
