import { QueryClient, QueryClientProvider, useQuery } from "@tanstack/react-query";
import { act, fireEvent, render, screen } from "@testing-library/react";
import { beforeEach, expect, it, vi } from "vitest";

import { useWorkbenchNavigation } from "./workbench-navigation";

const { push } = vi.hoisted(() => ({ push: vi.fn() }));
vi.mock("next/navigation", () => ({ useRouter: () => ({ push }) }));

beforeEach(() => push.mockClear());

type Source = { href: string | null };

function deferred<T>() {
  /** Let the test deliver one response at a known point. */
  return Promise.withResolvers<T>();
}

/** Observe the actual cache and drive the same activation used by protected buttons. */
function Panel({ scope, read }: { scope: string; read: () => Promise<Source> }) {
  const key = ["workbench-test", scope];
  const query = useQuery({ queryKey: key, queryFn: read, initialData: { href: "/tasks/old" }, staleTime: Infinity });
  const navigation = useWorkbenchNavigation(key, query.refetch, true);
  return <>
    <button type="button" onClick={() => void navigation.open((value) => value.href)}>Open task</button>
    {navigation.notice && <span role="alert">{navigation.notice}</span>}
  </>;
}

/** Mount one viewer/scope with an isolated cache. */
function mountPanel(read: () => Promise<Source>) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  /** Reuse the cache to exercise a changed scope that stays mounted. */
  function page(scope: string) {
    return <QueryClientProvider client={client}><Panel scope={scope} read={read} /></QueryClientProvider>;
  }
  return { client, page, ...render(page("viewer-a")) };
}

it("waits for a pre-click read and opens only the result of a distinct fresh read", async () => {
  const old = deferred<Source>();
  const fresh = deferred<Source>();
  const freshStarted = deferred<void>();
  const navigated = deferred<string>();
  push.mockImplementationOnce(navigated.resolve);
  const read = vi.fn<() => Promise<Source>>().mockReturnValueOnce(old.promise).mockImplementationOnce(() => {
    freshStarted.resolve();
    return fresh.promise;
  });
  const { client } = mountPanel(read);
  const earlier = client.refetchQueries({ queryKey: ["workbench-test", "viewer-a"] });
  fireEvent.click(screen.getByRole("button", { name: "Open task" }));
  expect(read).toHaveBeenCalledTimes(1);
  await act(async () => { old.resolve({ href: "/tasks/pre-grant" }); await earlier; await freshStarted.promise; });
  expect(push).not.toHaveBeenCalled();
  await act(async () => { fresh.resolve({ href: "/tasks/authorized" }); await navigated.promise; });
  expect(push).toHaveBeenCalledExactlyOnceWith("/tasks/authorized");
});

it.each(["revoked", "network error", "viewer changed"])("never opens a stale target after %s", async (reason) => {
  const pending = deferred<Source>();
  const { client, page, rerender } = mountPanel(() => pending.promise);
  fireEvent.click(screen.getByRole("button", { name: "Open task" }));
  if (reason === "viewer changed") rerender(page("viewer-b"));
  const completion = client.getQueryCache().find({ queryKey: ["workbench-test", "viewer-a"] })?.promise;
  await act(async () => {
    if (reason === "network error") pending.reject(new Error("Read failed (503)"));
    else pending.resolve({ href: reason === "revoked" ? null : "/tasks/previous-viewer" });
    await completion?.catch(() => {});
  });
  expect(push).not.toHaveBeenCalled();
  if (reason === "network error") expect(screen.getByRole("alert")).toHaveTextContent("Read failed (503)");
  if (reason === "revoked") expect(screen.getByRole("alert")).toHaveTextContent("This task is unavailable.");
});

it("clears the failure notice once a later activation opens the task", async () => {
  const failed = deferred<Source>();
  const recovered = deferred<Source>();
  const read = vi.fn<() => Promise<Source>>().mockReturnValueOnce(failed.promise).mockReturnValueOnce(recovered.promise);
  const { client } = mountPanel(read);
  fireEvent.click(screen.getByRole("button", { name: "Open task" }));
  const first = client.getQueryCache().find({ queryKey: ["workbench-test", "viewer-a"] })?.promise;
  await act(async () => { failed.reject(new Error("Read failed (503)")); await first?.catch(() => {}); });
  expect(screen.getByRole("alert")).toHaveTextContent("Read failed (503)");

  const navigated = deferred<string>();
  push.mockImplementationOnce(navigated.resolve);
  fireEvent.click(screen.getByRole("button", { name: "Open task" }));
  await act(async () => { recovered.resolve({ href: "/tasks/restored" }); await navigated.promise; });
  expect(push).toHaveBeenCalledExactlyOnceWith("/tasks/restored");
  expect(screen.queryByRole("alert")).toBeNull();
});
