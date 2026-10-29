import { act, cleanup, render, screen } from "@testing-library/react";
import { useEffect } from "react";
import { afterEach, expect, it, vi } from "vitest";
import { useUrlView, type BenchmarkView } from "./url-view";

// Next commits a router.replace after the click handler returns, as the app router does.
vi.mock("next/navigation", () => ({
  useRouter: () => ({ replace: (href: string) => { setTimeout(() => window.history.replaceState(null, "", href), 0); } }),
}));

afterEach(() => { cleanup(); window.history.replaceState(null, "", "/"); });

/** A view that records the URL it sees when it mounts, as Analyze's selection restore reads it. */
function View({ name, seen }: { name: BenchmarkView; seen: string[] }) {
  useEffect(/** Record the URL on mount. */ () => { seen.push(`${name}:${window.location.search}`); }, [name, seen]);
  return <p>{name}</p>;
}

/** A page with two tabs, rendering only the selected view. */
function Page({ seen }: { seen: string[] }) {
  const [view, selectView] = useUrlView("leaderboard");
  return <>
    <button onClick={/** Open Analyze. */ () => selectView("analyze")}>Analyze</button>
    <View key={view} name={view} seen={seen} />
  </>;
}

it("puts the selected tab in the URL before that tab's view mounts", async () => {
  window.history.replaceState(null, "", "/?view=leaderboard");
  const seen: string[] = [];
  render(<Page seen={seen} />);
  await act(async () => { screen.getByRole("button", { name: "Analyze" }).click(); });
  expect(seen).toContain("analyze:?view=analyze");
  expect(window.location.search).toBe("?view=analyze");
});
