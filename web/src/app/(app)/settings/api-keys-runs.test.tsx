import { fireEvent, render, screen } from "@testing-library/react";
import { useEffect } from "react";
import { beforeEach, expect, it, vi } from "vitest";

import { ApiKeys } from "./api-keys";

const mock = vi.hoisted(() => ({ userId: "alice", keys: [] as { prefix: string; label: string; revokedAt: null | string; expiresAt: null; startsWith: string; createdAt: string; lastUsedAt: null }[], subscribe: vi.fn(), destroy: vi.fn() }));
vi.mock("@/lib/identity", () => ({ useIdentity: () => ({ identity: { userId: mock.userId } }), capabilitiesFor: () => ({ canWrite: true }) }));
vi.mock("@/lib/page-reads", () => ({ queryView: () => "content", useMarkContent: vi.fn() }));
vi.mock("@/data/api-keys-hooks", () => ({
  useApiKeys: () => ({ data: mock.keys, isLoading: false }),
  useCreateApiKey: () => ({ reset: vi.fn() }),
  useRevokeApiKey: () => ({}),
}));
vi.mock("./api-key-runs", () => ({ ApiKeyRuns: function Runs({
  prefix,
  openRunId,
  onToggleRun,
}: {
  prefix: string;
  openRunId?: string | null;
  onToggleRun?: (runId: string) => void;
}) {
  useEffect(() => { mock.subscribe(prefix); return () => { mock.destroy(prefix); }; }, [prefix]);
  return (
    <div>
      <p>{prefix} private rows</p>
      <button type="button" onClick={() => onToggleRun?.(`run-${prefix}`)}>
        Open {prefix} run
      </button>
      {openRunId ? <p>open:{prefix}:{openRunId}</p> : null}
    </div>
  );
} }));

/** An active public key row in the shape the settings hook supplies. */
const key = (prefix: string) => ({ prefix, label: prefix, revokedAt: null, expiresAt: null, startsWith: prefix, createdAt: "2026-12-06T12:00:00Z", lastUsedAt: null });
beforeEach(() => { mock.userId = "alice"; mock.keys = [key("one"), key("two")]; mock.subscribe.mockClear(); mock.destroy.mockClear(); });

it("starts collapsed, subscribes only for the selected key, and unmounts on collapse", () => {
  render(<ApiKeys />);
  const button = screen.getByRole("button", { name: "Runs for one" });
  expect(button).toHaveAttribute("aria-expanded", "false");
  expect(button).not.toHaveAttribute("aria-controls");
  expect(mock.subscribe).not.toHaveBeenCalled();
  fireEvent.click(button);
  expect(button).toHaveAttribute("aria-expanded", "true");
  expect(screen.getByRole("region", { name: "Runs for one" })).toHaveAttribute("id", button.getAttribute("aria-controls"));
  expect(mock.subscribe).toHaveBeenCalledExactlyOnceWith("one");
  expect(screen.queryByText("two private rows")).not.toBeInTheDocument();
  fireEvent.click(button);
  expect(button).not.toHaveAttribute("aria-controls");
  expect(screen.queryByText("one private rows")).not.toBeInTheDocument();
  expect(mock.destroy).toHaveBeenCalledExactlyOnceWith("one");
});

it("unmounts private rows when the key is revoked and when the owner changes", () => {
  const view = render(<ApiKeys />);
  fireEvent.click(screen.getByRole("button", { name: "Runs for one" }));
  mock.keys = [{ ...key("one"), revokedAt: "2026-12-06T13:00:00Z" }, key("two")];
  view.rerender(<ApiKeys />);
  expect(screen.queryByText("one private rows")).not.toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Runs for one" })).not.toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "Runs for two" }));
  mock.userId = "bob";
  view.rerender(<ApiKeys />);
  expect(screen.queryByText("two private rows")).not.toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Runs for two" })).toHaveAttribute("aria-expanded", "false");
  expect(mock.destroy).toHaveBeenCalledWith("two");
});

it("keeps at most one run open across expanded keys", () => {
  render(<ApiKeys />);
  fireEvent.click(screen.getByRole("button", { name: "Runs for one" }));
  fireEvent.click(screen.getByRole("button", { name: "Runs for two" }));
  fireEvent.click(screen.getByRole("button", { name: "Open one run" }));
  expect(screen.getByText("open:one:run-one")).toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "Open two run" }));
  expect(screen.queryByText("open:one:run-one")).not.toBeInTheDocument();
  expect(screen.getByText("open:two:run-two")).toBeInTheDocument();
});
