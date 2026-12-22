import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { fetchModelGroupDefault } from "@/data/leaderboard-model-groups";
import { GroupingControl, useGroupingChoice } from "./leaderboard-model-groups";

vi.mock("@/data/leaderboard-model-groups", async (importOriginal) => ({
  ...await importOriginal<typeof import("@/data/leaderboard-model-groups")>(),
  fetchModelGroupDefault: vi.fn(),
}));

const OWNER = "11111111-0000-4000-8000-0000000000aa";
const SETUP = "22222222-0000-4000-8000-0000000000aa";

/** Render the same mode control used by Analyze and Leaderboard. */
function Control({ kind, viewer = "viewer" }: { kind: "custom" | "dataset"; viewer?: string }) {
  return <GroupingControl {...useGroupingChoice({ benchmarkId: OWNER, devUserId: viewer, ownerKind: kind })} />;
}

afterEach(() => { cleanup(); localStorage.clear(); vi.resetAllMocks(); window.history.replaceState(null, "", "/"); });

it.each(["custom", "dataset"] as const)("lets a successful %s setup replace a legacy Standard choice", async (kind) => {
  localStorage.setItem(`ge.leaderboard-grouping:viewer:${kind}:${OWNER}`, "standard");
  vi.mocked(fetchModelGroupDefault).mockResolvedValue({ audience: "custom", settings_ids: { custom: SETUP } });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}><Control kind={kind} /></QueryClientProvider>);
  expect(await screen.findByRole("button", { name: "Model groups", pressed: true })).toBeInTheDocument();
});

/** Draw the button a Standard group bar offers, from the hook that bar is given. */
function Offer({ kind, isAdmin }: { kind: "custom" | "dataset"; isAdmin: boolean }) {
  const choice = useGroupingChoice({ benchmarkId: OWNER, devUserId: "viewer", ownerKind: kind, isAdmin });
  return <><GroupingControl {...choice} />{choice.createModelGroup ? <button type="button">Create model group</button> : null}</>;
}

it.each([
  ["a dataset's non-admin", "dataset", false, "", false],
  ["a dataset's non-admin whose link names Yours", "dataset", false, "?leaderboard_models_audience=custom", true],
  ["a dataset admin", "dataset", true, "", true],
  ["a custom benchmark", "custom", false, "", true],
] as const)("offers %s Create model group only once its audience allows it", async (_, kind, isAdmin, search, whilePending) => {
  window.history.replaceState(null, "", `/${search}`);
  let answer!: (value: { audience: "custom"; settings_ids: { custom: string } }) => void;
  vi.mocked(fetchModelGroupDefault).mockImplementation(() => new Promise((resolve) => { answer = resolve; }));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}><Offer kind={kind} isAdmin={isAdmin} /></QueryClientProvider>);
  await waitFor(() => expect(answer).toBeTypeOf("function"));
  fireEvent.click(screen.getByRole("button", { name: "Standard" }));
  expect(screen.queryByRole("button", { name: "Create model group" }) !== null).toBe(whilePending);
  await act(async () => { answer({ audience: "custom", settings_ids: { custom: SETUP } }); });
  expect(await screen.findByRole("button", { name: "Create model group" })).toBeInTheDocument();
});

it("does not show a legacy choice while its opening setup is unresolved", () => {
  localStorage.setItem(`ge.leaderboard-grouping:viewer:custom:${OWNER}`, "standard");
  vi.mocked(fetchModelGroupDefault).mockImplementation(() => new Promise(() => {}));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}><Control kind="custom" /></QueryClientProvider>);
  expect(screen.getByRole("button", { name: "Standard" })).toHaveAttribute("aria-pressed", "false");
  expect(screen.getByRole("button", { name: "Model groups" })).toHaveAttribute("aria-pressed", "false");
});

it.each(["custom", "dataset"] as const)("retains a %s choice for the same opening and yields to a changed setup", async (kind) => {
  const read = vi.mocked(fetchModelGroupDefault);
  read.mockResolvedValue({ audience: "custom", settings_ids: { custom: SETUP } });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  /** A fresh visit under the same query client. */
  const card = () => <QueryClientProvider client={client}><Control kind={kind} /></QueryClientProvider>;
  const first = render(card());
  await screen.findByRole("button", { name: "Model groups", pressed: true });
  fireEvent.click(screen.getByRole("button", { name: "Standard" }));
  first.unmount();
  const second = render(card());
  await screen.findByRole("button", { name: "Standard", pressed: true });
  await waitFor(() => expect(read).toHaveBeenCalledTimes(2));
  second.unmount();
  read.mockResolvedValue({ audience: "custom", settings_ids: { custom: "33333333-0000-4000-8000-0000000000aa" } });
  render(card());
  expect(await screen.findByRole("button", { name: "Model groups", pressed: true })).toBeInTheDocument();
});

it.each(["custom", "dataset"] as const)("keeps a %s choice made while its opening read is pending", async (kind) => {
  let answer!: (value: { audience: "custom"; settings_ids: { custom: string } }) => void;
  vi.mocked(fetchModelGroupDefault).mockImplementationOnce(() => new Promise((resolve) => { answer = resolve; }));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  /** Render the control again with its stored choice. */
  const card = () => <QueryClientProvider client={client}><Control kind={kind} /></QueryClientProvider>;
  const first = render(card());
  await waitFor(() => expect(answer).toBeTypeOf("function"));
  fireEvent.click(screen.getByRole("button", { name: "Standard" }));
  await act(async () => { answer({ audience: "custom", settings_ids: { custom: SETUP } }); });
  expect(await screen.findByRole("button", { name: "Standard", pressed: true })).toBeInTheDocument();
  first.unmount();
  vi.mocked(fetchModelGroupDefault).mockResolvedValue({ audience: "custom", settings_ids: { custom: SETUP } });
  render(card());
  expect(await screen.findByRole("button", { name: "Standard", pressed: true })).toBeInTheDocument();
});

it.each(["custom", "dataset"] as const)("binds a pending %s switch to the opening of the control that made it", async (kind) => {
  const later = Promise.withResolvers<Awaited<ReturnType<typeof fetchModelGroupDefault>>>();
  const replacement = "33333333-0000-4000-8000-0000000000aa";
  const read = vi.mocked(fetchModelGroupDefault).mockResolvedValueOnce({ audience: "custom", settings_ids: { custom: SETUP } })
    .mockReturnValueOnce(later.promise);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}><Control kind={kind} /></QueryClientProvider>);
  await screen.findByRole("button", { name: "Model groups", pressed: true });
  render(<QueryClientProvider client={client}><Control kind={kind} /></QueryClientProvider>);
  await waitFor(() => expect(read).toHaveBeenCalledTimes(2));
  const picker = screen.getAllByRole("button", { name: "Standard" })[1];
  fireEvent.click(picker);
  expect(picker).toHaveAttribute("aria-pressed", "true");
  await act(async () => { later.resolve({ audience: "custom", settings_ids: { custom: replacement } }); });
  const key = `ge.leaderboard-grouping:viewer:${kind}:${OWNER}`;
  await waitFor(() => expect(JSON.parse(localStorage.getItem(key)!)).toEqual({ mode: "standard", opening: JSON.stringify(["custom", replacement]) }), { timeout: 450 });
  expect(picker).toHaveAttribute("aria-pressed", "true");
});

it("does not apply a late opening answer or another viewer's choice after switching users", async () => {
  let answer!: (value: { audience: "custom"; settings_ids: { custom: string } }) => void;
  vi.mocked(fetchModelGroupDefault).mockImplementationOnce(() => new Promise((resolve) => { answer = resolve; }))
    .mockResolvedValue({ audience: null, settings_ids: {} });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const view = render(<QueryClientProvider client={client}><Control kind="custom" viewer="first" /></QueryClientProvider>);
  await waitFor(() => expect(answer).toBeTypeOf("function"));
  fireEvent.click(screen.getByRole("button", { name: "Model groups" }));
  view.rerender(<QueryClientProvider client={client}><Control kind="custom" viewer="second" /></QueryClientProvider>);
  await screen.findByRole("button", { name: "Standard", pressed: true });
  await act(async () => { answer({ audience: "custom", settings_ids: { custom: SETUP } }); });
  expect(screen.getByRole("button", { name: "Standard", pressed: true })).toBeInTheDocument();
});

it("follows a changed dataset opening audience while retaining the URL audience", async () => {
  window.history.replaceState(null, "", "/?leaderboard_models_audience=public&model_lineup=group%3Aone");
  const read = vi.mocked(fetchModelGroupDefault);
  read.mockResolvedValue({ audience: "public", settings_ids: { public: SETUP } });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  /** Render the dataset on each visit. */
  const card = () => <QueryClientProvider client={client}><Control kind="dataset" /></QueryClientProvider>;
  const first = render(card());
  await screen.findByRole("button", { name: "Model groups", pressed: true });
  fireEvent.click(screen.getByRole("button", { name: "Standard" }));
  first.unmount();
  read.mockResolvedValue({ audience: "custom", settings_ids: { custom: SETUP, public: SETUP } });
  render(card());
  expect(await screen.findByRole("button", { name: "Model groups", pressed: true })).toBeInTheDocument();
  expect(new URLSearchParams(window.location.search).get("leaderboard_models_audience")).toBe("public");
  expect(new URLSearchParams(window.location.search).get("model_lineup")).toBe("group:one");
});

it.each(["standard", "models"] as const)("keeps legacy %s when the opening read fails", async (choice) => {
  localStorage.setItem(`ge.leaderboard-grouping:viewer:custom:${OWNER}`, choice);
  vi.mocked(fetchModelGroupDefault).mockRejectedValue(new Error("offline"));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}><Control kind="custom" /></QueryClientProvider>);
  expect(await screen.findByRole("button", { name: choice === "standard" ? "Standard" : "Model groups", pressed: true })).toBeInTheDocument();
});

it("lets a later successful setup supersede a choice made while the opening read failed", async () => {
  let fail!: (reason: Error) => void;
  const read = vi.mocked(fetchModelGroupDefault);
  read.mockImplementationOnce(() => new Promise((_resolve, reject) => { fail = reject; }));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  /** Render a fresh visit for the same viewer. */
  const card = () => <QueryClientProvider client={client}><Control kind="custom" /></QueryClientProvider>;
  const first = render(card());
  await waitFor(() => expect(fail).toBeTypeOf("function"));
  fireEvent.click(screen.getByRole("button", { name: "Standard" }));
  await act(async () => { fail(new Error("offline")); });
  await screen.findByRole("button", { name: "Standard", pressed: true });
  first.unmount();
  read.mockResolvedValue({ audience: "custom", settings_ids: { custom: SETUP } });
  render(card());
  expect(await screen.findByRole("button", { name: "Model groups", pressed: true })).toBeInTheDocument();
});

it("does not retain an unscoped choice after leaving before its opening read fails", async () => {
  let fail!: (reason: Error) => void;
  const read = vi.mocked(fetchModelGroupDefault);
  read.mockImplementationOnce(() => new Promise((_resolve, reject) => { fail = reject; }));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  /** Open a new visit for the same viewer. */
  const card = () => <QueryClientProvider client={client}><Control kind="custom" /></QueryClientProvider>;
  const first = render(card());
  await waitFor(() => expect(fail).toBeTypeOf("function"));
  fireEvent.click(screen.getByRole("button", { name: "Standard" }));
  first.unmount();
  await act(async () => { fail(new Error("offline")); });
  read.mockResolvedValue({ audience: "custom", settings_ids: { custom: SETUP } });
  render(card());
  expect(await screen.findByRole("button", { name: "Model groups", pressed: true })).toBeInTheDocument();
});

it("honors a choice from another tab once the pending opening matches it", async () => {
  let answer!: (value: { audience: "custom"; settings_ids: { custom: string } }) => void;
  vi.mocked(fetchModelGroupDefault).mockImplementationOnce(() => new Promise((resolve) => { answer = resolve; }));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const key = `ge.leaderboard-grouping:viewer:custom:${OWNER}`;
  render(<QueryClientProvider client={client}><Control kind="custom" /></QueryClientProvider>);
  await waitFor(() => expect(answer).toBeTypeOf("function"));
  act(() => {
    localStorage.setItem(key, JSON.stringify({ mode: "standard", opening: JSON.stringify(["custom", SETUP]) }));
    window.dispatchEvent(new StorageEvent("storage", { key }));
  });
  expect(screen.getByRole("button", { name: "Standard" })).toHaveAttribute("aria-pressed", "false");
  await act(async () => { answer({ audience: "custom", settings_ids: { custom: SETUP } }); });
  expect(await screen.findByRole("button", { name: "Standard", pressed: true })).toBeInTheDocument();
});

it("waits for another tab's pending choice to acquire an opening setup", async () => {
  let answer!: (value: { audience: "custom"; settings_ids: { custom: string } }) => void;
  vi.mocked(fetchModelGroupDefault).mockImplementationOnce(() => new Promise((resolve) => { answer = resolve; }));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const key = `ge.leaderboard-grouping:viewer:custom:${OWNER}`;
  render(<QueryClientProvider client={client}><Control kind="custom" /></QueryClientProvider>);
  await waitFor(() => expect(answer).toBeTypeOf("function"));
  act(() => {
    localStorage.setItem(key, JSON.stringify({ mode: "standard", opening: null, pending: "other-tab" }));
    window.dispatchEvent(new StorageEvent("storage", { key }));
  });
  expect(screen.getByRole("button", { name: "Standard" })).toHaveAttribute("aria-pressed", "false");
  act(() => {
    localStorage.setItem(key, JSON.stringify({ mode: "standard", opening: JSON.stringify(["custom", SETUP]) }));
    window.dispatchEvent(new StorageEvent("storage", { key }));
  });
  await act(async () => { answer({ audience: "custom", settings_ids: { custom: SETUP } }); });
  expect(await screen.findByRole("button", { name: "Standard", pressed: true })).toBeInTheDocument();
});

it("keeps a click when browser storage blocks writes and accepts a later tab update", async () => {
  vi.mocked(fetchModelGroupDefault).mockResolvedValue({ audience: "custom", settings_ids: { custom: SETUP } });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const key = `ge.leaderboard-grouping:viewer:custom:${OWNER}`;
  render(<QueryClientProvider client={client}><Control kind="custom" /></QueryClientProvider>);
  await screen.findByRole("button", { name: "Model groups", pressed: true });
  const blocked = vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => { throw new Error("blocked"); });
  try {
    fireEvent.click(screen.getByRole("button", { name: "Standard" }));
    expect(screen.getByRole("button", { name: "Standard", pressed: true })).toBeInTheDocument();
  } finally { blocked.mockRestore(); }
  act(() => {
    localStorage.setItem(key, JSON.stringify({ mode: "models", opening: JSON.stringify(["custom", SETUP]) }));
    window.dispatchEvent(new StorageEvent("storage", { key }));
  });
  expect(screen.getByRole("button", { name: "Model groups", pressed: true })).toBeInTheDocument();
});
