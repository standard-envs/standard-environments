import { act, fireEvent, render, screen } from "@testing-library/react";
import { beforeEach, expect, it } from "vitest";
import { useLeaderboardGroupSelection } from "./leaderboard-group-selection";

/** Expose one screen's active canonical group without any evidence mutation. */
function Screen({ user = "owner", benchmark = "benchmark", name = "group" }) {
  const selection = useLeaderboardGroupSelection(user, benchmark);
  return <div><output aria-label={name}>{selection.groupId ?? "default"}/{selection.partitionId ?? "all"}</output><button onClick={() => selection.chooseComparison("shared", "partition")}>Choose {name}</button><button onClick={() => selection.chooseComparison(null)}>Clear {name}</button></div>;
}

beforeEach(() => {
  localStorage.clear();
  window.history.replaceState(null, "", "/?view=leaderboard");
});

it("shares the active group across screens and restores it after navigation", () => {
  const mounted = render(<><Screen name="leaderboard" /><Screen name="qa" /></>);
  fireEvent.click(screen.getByText("Choose leaderboard"));
  expect(screen.getByLabelText("qa")).toHaveTextContent("shared/partition");
  mounted.unmount();
  window.history.replaceState(null, "", "/?view=qa");
  render(<Screen />);
  expect(screen.getByLabelText("group")).toHaveTextContent("shared/partition");
});

it("gives explicit links precedence and isolates users and benchmarks", () => {
  localStorage.setItem("ge.leaderboard-group:owner:benchmark", JSON.stringify(["saved", null]));
  window.history.replaceState(null, "", "/?leaderboard_group=linked&leaderboard_partition=one");
  const mounted = render(<Screen />);
  expect(screen.getByLabelText("group")).toHaveTextContent("linked/one");
  mounted.unmount();
  window.history.replaceState(null, "", "/");
  render(<><Screen user="other" name="other user" /><Screen benchmark="other" name="other benchmark" /></>);
  expect(screen.getByLabelText("other user")).toHaveTextContent("default/all");
  expect(screen.getByLabelText("other benchmark")).toHaveTextContent("default/all");
});

it("observes storage events and browser history without replacing an explicit link", () => {
  render(<Screen />);
  act(() => {
    localStorage.setItem("ge.leaderboard-group:owner:benchmark", JSON.stringify(["external", null]));
    window.dispatchEvent(new StorageEvent("storage", { key: "ge.leaderboard-group:owner:benchmark" }));
  });
  expect(screen.getByLabelText("group")).toHaveTextContent("external/all");
  act(() => {
    window.history.pushState(null, "", "/?leaderboard_group=history");
    window.dispatchEvent(new PopStateEvent("popstate"));
  });
  expect(screen.getByLabelText("group")).toHaveTextContent("history/all");
});

it("restores the previous default when Back returns to a URL without a group", async () => {
  render(<Screen />);
  fireEvent.click(screen.getByText("Choose group"));
  expect(screen.getByLabelText("group")).toHaveTextContent("shared/partition");
  await act(async () => {
    const returned = new Promise<void>((resolve) => window.addEventListener("popstate", () => resolve(), { once: true }));
    window.history.back();
    await returned;
  });
  expect(screen.getByLabelText("group")).toHaveTextContent("default/all");
});


it("keeps a cleared default when Forward follows a removed explicit group", async () => {
  window.history.replaceState(null, "", "/?leaderboard_group=removed");
  render(<Screen />);
  fireEvent.click(screen.getByText("Clear group"));
  expect(screen.getByLabelText("group")).toHaveTextContent("default/all");
  await act(async () => {
    const returned = new Promise<void>((resolve) => window.addEventListener("popstate", () => resolve(), { once: true }));
    window.history.back(); await returned;
  });
  expect(screen.getByLabelText("group")).toHaveTextContent("removed/all");
  await act(async () => {
    const returned = new Promise<void>((resolve) => window.addEventListener("popstate", () => resolve(), { once: true }));
    window.history.forward(); await returned;
  });
  expect(screen.getByLabelText("group")).toHaveTextContent("default/all");
});


it("follows shared preferences after Back restores an implicit entry and after remount", async () => {
  localStorage.setItem("ge.leaderboard-group:owner:benchmark", JSON.stringify(["original", null]));
  const mounted = render(<Screen />);
  fireEvent.click(screen.getByText("Choose group"));
  await act(async () => {
    const returned = new Promise<void>((resolve) => window.addEventListener("popstate", () => resolve(), { once: true }));
    window.history.back(); await returned;
  });
  expect(screen.getByLabelText("group")).toHaveTextContent("original/all");
  act(() => {
    localStorage.setItem("ge.leaderboard-group:owner:benchmark", JSON.stringify(["external", null]));
    window.dispatchEvent(new StorageEvent("storage", { key: "ge.leaderboard-group:owner:benchmark" }));
  });
  expect(screen.getByLabelText("group")).toHaveTextContent("external/all");
  mounted.unmount();
  render(<Screen />);
  expect(screen.getByLabelText("group")).toHaveTextContent("external/all");
});


it("ignores a restored implicit entry marker on a fresh mount", () => {
  localStorage.setItem("ge.leaderboard-group:owner:benchmark", JSON.stringify(["latest", null]));
  window.history.replaceState({ geLeaderboardSelection: { "ge.leaderboard-group:owner:benchmark": ["historic", null] } }, "", "/?view=qa");
  render(<Screen />);
  expect(screen.getByLabelText("group")).toHaveTextContent("latest/all");
});


it("keeps restored history local when unrelated storage changes", async () => {
  localStorage.setItem("ge.leaderboard-group:owner:benchmark", JSON.stringify(["original", null]));
  render(<Screen />);
  fireEvent.click(screen.getByText("Choose group"));
  await act(async () => {
    const returned = new Promise<void>((resolve) => window.addEventListener("popstate", () => resolve(), { once: true }));
    window.history.back(); await returned;
  });
  localStorage.setItem("ge.leaderboard-group:owner:benchmark", JSON.stringify(["shared", "partition"]));
  act(() => window.dispatchEvent(new StorageEvent("storage", { key: "ge.leaderboard-group:owner:other" })));
  expect(screen.getByLabelText("group")).toHaveTextContent("original/all");
});

it("does not persist Back snapshots over the latest shared preference", async () => {
  localStorage.setItem("ge.leaderboard-group:owner:benchmark", JSON.stringify(["original", null]));
  const mounted = render(<Screen />);
  fireEvent.click(screen.getByText("Choose group"));
  await act(async () => {
    const returned = new Promise<void>((resolve) => window.addEventListener("popstate", () => resolve(), { once: true }));
    window.history.back(); await returned;
  });
  expect(screen.getByLabelText("group")).toHaveTextContent("original/all");
  expect(JSON.parse(localStorage.getItem("ge.leaderboard-group:owner:benchmark")!)).toEqual(["shared", "partition"]);
  mounted.unmount(); render(<Screen />);
  expect(screen.getByLabelText("group")).toHaveTextContent("shared/partition");
});
