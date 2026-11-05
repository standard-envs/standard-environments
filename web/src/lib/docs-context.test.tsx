import { fireEvent, render, screen } from "@testing-library/react";
import { beforeEach, expect, it, vi } from "vitest";
import { DocsProvider, useDocs } from "./docs-context";

const push = vi.fn();
const navigation = vi.hoisted(() => ({ pathname: "/benchmarks" }));
vi.mock("next/navigation", () => ({ useSearchParams: () => new URLSearchParams(window.location.search), usePathname: () => navigation.pathname, useRouter: () => ({ push }) }));

/** Expose the context and an ordinary stateful app action. */
function Workspace() {
  const docs = useDocs();
  return <><output>{docs.open ? docs.slug : "closed"}</output><span data-testid="passage">{docs.blockId ?? "none"}</span><span data-testid="context-target">{docs.contextTarget ?? "none"}</span><button onClick={() => docs.setOpen(!docs.open)}>Docs</button><button onClick={() => docs.setFollow(!docs.follow)}>Follow</button><button data-docs-target="settings" onClick={() => push("normal-action")}>Settings action</button><button onClick={() => docs.select("results", "score")}>Read score</button><button onClick={() => docs.showInApp("run-agent")}>Show setup</button></>;
}

beforeEach(() => { vi.unstubAllGlobals(); localStorage.clear(); navigation.pathname = "/benchmarks"; window.history.replaceState(null, "", "/benchmarks"); push.mockReset(); });

it("follows declared targets only when opted in without cancelling their action", () => {
  render(<DocsProvider><Workspace /></DocsProvider>);
  fireEvent.click(screen.getByText("Docs"));
  fireEvent.click(screen.getByText("Settings action"));
  expect(screen.getByRole("status")).toHaveTextContent("benchmarks");
  fireEvent.click(screen.getByText("Follow"));
  fireEvent.click(screen.getByText("Settings action"));
  expect(screen.getByRole("status")).toHaveTextContent("credentials");
  expect(push).toHaveBeenCalledWith("normal-action");
});

it("addresses a passage without replacing app filters and restores it on browser history", () => {
  window.history.replaceState(null, "", "/benchmarks?domain=finance");
  render(<DocsProvider><Workspace /></DocsProvider>);
  fireEvent.click(screen.getByText("Read score"));
  const url = new URL(window.location.href);
  expect(url.searchParams.get("domain")).toBe("finance");
  expect(url.searchParams.get("docsBlock")).toBe("score");
  window.history.replaceState(null, "", "/benchmarks?docs=credentials");
  fireEvent.popState(window);
  expect(screen.getByRole("status")).toHaveTextContent("credentials");
});

it("uses a safe list destination when a context-dependent control is not mounted", () => {
  render(<DocsProvider><Workspace /></DocsProvider>);
  fireEvent.click(screen.getByText("Docs"));
  fireEvent.click(screen.getByText("Show setup"));
  expect(push).toHaveBeenCalledWith("/benchmarks");
  expect(screen.getByRole("status")).toHaveTextContent("benchmarks");
});

it("reveals the app when following a target from the narrow modal reader", () => {
  vi.stubGlobal("matchMedia", vi.fn(() => ({ matches: true })));
  render(<DocsProvider><Workspace /></DocsProvider>);
  fireEvent.click(screen.getByText("Docs"));
  expect(screen.getByRole("status")).toHaveTextContent("benchmarks");
  fireEvent.click(screen.getByText("Show setup"));
  expect(push).toHaveBeenCalledWith("/benchmarks");
  expect(screen.getByRole("status")).toHaveTextContent("closed");
});

it("restores the default guide and passage when Back removes the docs parameters", () => {
  render(<DocsProvider><Workspace /></DocsProvider>);
  fireEvent.click(screen.getByText("Docs"));
  fireEvent.click(screen.getByText("Read score"));
  expect(screen.getByRole("status")).toHaveTextContent("results");
  expect(screen.getByTestId("passage")).toHaveTextContent("score");
  window.history.replaceState(null, "", "/benchmarks");
  fireEvent.popState(window);
  expect(screen.getByRole("status")).toHaveTextContent("benchmarks");
  expect(screen.getByTestId("passage")).toHaveTextContent("none");
  expect(localStorage.getItem("ge.docs.open")).toBe("true");
});

it("keeps a manually chosen guide during ordinary app navigation with Follow off", () => {
  const view = render(<DocsProvider><Workspace /></DocsProvider>);
  fireEvent.click(screen.getByText("Docs"));
  fireEvent.click(screen.getByText("Read score"));
  window.history.pushState(null, "", "/settings?tab=credentials");
  navigation.pathname = "/settings";
  view.rerender(<DocsProvider><Workspace /></DocsProvider>);
  expect(screen.getByRole("status")).toHaveTextContent("results");
  expect(screen.getByTestId("passage")).toHaveTextContent("score");
});

it("opens the preferred default reader from an empty docs selection", () => {
  window.history.replaceState(null, "", "/benchmarks?docs=");
  render(<DocsProvider><Workspace /></DocsProvider>);
  expect(screen.getByRole("status")).toHaveTextContent("benchmarks");
  expect(screen.getByTestId("passage")).toHaveTextContent("none");
});

it("follows a new app route after a manual guide selection only when opted in", () => {
  const view = render(<DocsProvider><Workspace /></DocsProvider>);
  fireEvent.click(screen.getByText("Docs"));
  fireEvent.click(screen.getByText("Read score"));
  fireEvent.click(screen.getByText("Follow"));
  expect(screen.getByTestId("context-target")).toHaveTextContent("none");
  window.history.pushState(null, "", "/settings");
  navigation.pathname = "/settings";
  view.rerender(<DocsProvider><Workspace /></DocsProvider>);
  expect(screen.getByTestId("context-target")).toHaveTextContent("settings");
});
