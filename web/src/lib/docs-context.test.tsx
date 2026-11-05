import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, expect, it, vi } from "vitest";
import { DocsProvider, useDocs } from "./docs-context";

const push = vi.fn();
const navigation = vi.hoisted(/** Create the context test state. */ () => ({ pathname: "/benchmarks" }));
vi.mock("next/navigation", /** Provide the navigation test mock. */ () => ({ useSearchParams: /** Return the mocked search params. */ () => new URLSearchParams(window.location.search), usePathname: /** Return the mocked pathname. */ () => navigation.pathname, useRouter: /** Return the mocked router. */ () => ({ push }) }));

/** Expose the context and an ordinary stateful app action. */
function Workspace({ qaOpen = false, runOpen = false }: { qaOpen?: boolean; runOpen?: boolean }) {
  const docs = useDocs();
  return <><output>{docs.open ? docs.slug : "closed"}</output><span data-testid="passage">{docs.blockId ?? "none"}</span><span data-testid="context-target">{docs.contextTarget ?? "none"}</span><span data-testid="app-notice">{docs.appNotice}</span><button onClick={/** Toggle the documentation dock. */ () => docs.setOpen(!docs.open)}>Docs</button><button onClick={/** Update the follow setting. */ () => docs.setFollow(!docs.follow)}>Follow</button><button data-docs-target="settings" onClick={/** Record the ordinary app action. */ () => push("normal-action")}>Settings action</button><button onClick={/** Select this documentation passage. */ () => docs.select("results", "score")}>Read score</button><button onClick={/** Reveal this documentation target in the app. */ () => docs.showInApp("run-agent")}>Show setup</button><button onClick={/** Reveal this documentation target in the app. */ () => docs.showInApp("settings")}>Reveal settings</button><button onClick={/** Reveal this documentation target in the app. */ () => docs.showInApp("task-qa")}>Show QA</button>{navigation.pathname === "/tasks" && <div data-docs-target="tasks" tabIndex={-1}>Task list</div>}{qaOpen && <div data-docs-target="task-qa" tabIndex={-1}>QA conversation</div>}{runOpen && <><fieldset data-docs-target="run-agent"><legend>Agent</legend></fieldset><fieldset data-docs-target="run-grading"><legend>Grading</legend><button>Judge setting</button></fieldset></>}</>;
}

beforeEach(/** Reset context fixtures before each test. */ () => { vi.unstubAllGlobals(); localStorage.clear(); navigation.pathname = "/benchmarks"; window.history.replaceState(null, "", "/benchmarks"); push.mockReset(); Element.prototype.scrollIntoView = vi.fn(); });

it("follows declared targets only when opted in without cancelling their action", /** Follows declared targets only when opted in without cancelling their action. */ () => {
  render(<DocsProvider><Workspace /></DocsProvider>);
  fireEvent.click(screen.getByText("Docs"));
  fireEvent.click(screen.getByText("Settings action"));
  expect(screen.getByRole("status")).toHaveTextContent("benchmarks");
  fireEvent.click(screen.getByText("Follow"));
  fireEvent.click(screen.getByText("Settings action"));
  expect(screen.getByRole("status")).toHaveTextContent("credentials");
  expect(push).toHaveBeenCalledWith("normal-action");
});

it("addresses a passage without replacing app filters and restores it on browser history", /** Addresses a passage without replacing app filters and restores it on browser history. */ () => {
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

it("uses a safe list destination when a context-dependent control is not mounted", /** Uses a safe list destination when a context-dependent control is not mounted. */ () => {
  render(<DocsProvider><Workspace /></DocsProvider>);
  fireEvent.click(screen.getByText("Docs"));
  fireEvent.click(screen.getByText("Show setup"));
  expect(push).toHaveBeenCalledWith("/benchmarks");
  expect(screen.getByRole("status")).toHaveTextContent("benchmarks");
});

it("reveals the app when following a target from the narrow modal reader", /** Reveals the app when following a target from the narrow modal reader. */ () => {
  vi.stubGlobal("matchMedia", vi.fn(/** Supply the narrow-screen media query. */ () => ({ matches: true })));
  render(<DocsProvider><Workspace /></DocsProvider>);
  fireEvent.click(screen.getByText("Docs"));
  expect(screen.getByRole("status")).toHaveTextContent("benchmarks");
  fireEvent.click(screen.getByText("Show setup"));
  expect(push).toHaveBeenCalledWith("/benchmarks");
  expect(screen.getByRole("status")).toHaveTextContent("closed");
});

it("restores the default guide and passage when Back removes the docs parameters", /** Restores the default guide and passage when Back removes the docs parameters. */ () => {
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

it("keeps a manually chosen guide during ordinary app navigation with Follow off", /** Keeps a manually chosen guide during ordinary app navigation with Follow off. */ () => {
  const view = render(<DocsProvider><Workspace /></DocsProvider>);
  fireEvent.click(screen.getByText("Docs"));
  fireEvent.click(screen.getByText("Read score"));
  window.history.pushState(null, "", "/settings?tab=credentials");
  navigation.pathname = "/settings";
  view.rerender(<DocsProvider><Workspace /></DocsProvider>);
  expect(screen.getByRole("status")).toHaveTextContent("results");
  expect(screen.getByTestId("passage")).toHaveTextContent("score");
});

it("opens the preferred default reader from an empty docs selection", /** Opens the preferred default reader from an empty docs selection. */ () => {
  window.history.replaceState(null, "", "/benchmarks?docs=");
  render(<DocsProvider><Workspace /></DocsProvider>);
  expect(screen.getByRole("status")).toHaveTextContent("benchmarks");
  expect(screen.getByTestId("passage")).toHaveTextContent("none");
});

it("follows a new app route after a manual guide selection only when opted in", /** Follows a new app route after a manual guide selection only when opted in. */ () => {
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

it("preserves a reader-selected passage during reveal focus and still follows later user focus", /** Preserves a reader-selected passage during reveal focus and still follows later user focus. */ () => {
  render(<DocsProvider><Workspace /></DocsProvider>);
  fireEvent.click(screen.getByText("Read score"));
  fireEvent.click(screen.getByText("Follow"));
  fireEvent.click(screen.getByText("Reveal settings"));
  expect(screen.getByRole("status")).toHaveTextContent("results");
  expect(screen.getByTestId("passage")).toHaveTextContent("score");
  fireEvent.focusIn(screen.getByText("Settings action"));
  expect(screen.getByRole("status")).toHaveTextContent("credentials");
});

it("keeps a contextual QA reveal pending until the actual conversation control mounts", /** Keeps a contextual QA reveal pending until the actual conversation control mounts. */ async () => {
  navigation.pathname = "/tasks";
  window.history.replaceState(null, "", "/tasks?docs=task-qa");
  const view = render(<DocsProvider><Workspace /></DocsProvider>);
  fireEvent.click(screen.getByText("Show QA"));
  expect(screen.getByTestId("app-notice")).toHaveTextContent("Choose a task and open its Task QA conversation");
  expect(screen.getByText("Task list")).not.toHaveFocus();
  view.rerender(<DocsProvider><Workspace qaOpen /></DocsProvider>);
  await waitFor(/** Wait for the QA conversation to receive focus. */ () => expect(screen.getByText("QA conversation")).toHaveFocus());
  expect(screen.getByTestId("app-notice")).toBeEmptyDOMElement();
});

it("cancels a pending reveal when another guide is chosen", /** Cancels a pending reveal when another guide is chosen. */ async () => {
  navigation.pathname = "/tasks"; window.history.replaceState(null, "", "/tasks");
  const view = render(<DocsProvider><Workspace /></DocsProvider>);
  fireEvent.click(screen.getByText("Show QA"));
  expect(screen.getByTestId("app-notice")).toHaveTextContent("Choose a task");
  fireEvent.click(screen.getByText("Read score"));
  view.rerender(<DocsProvider><Workspace qaOpen /></DocsProvider>);
  await act(/** Flush queued React effects. */ async () => { await Promise.resolve(); });
  expect(screen.getByText("QA conversation")).not.toHaveFocus();
  expect(screen.getByTestId("app-notice")).toBeEmptyDOMElement();
});

it("cancels a pending reveal after navigation to an unrelated route", /** Cancels a pending reveal after navigation to an unrelated route. */ async () => {
  navigation.pathname = "/tasks"; window.history.replaceState(null, "", "/tasks");
  const view = render(<DocsProvider><Workspace /></DocsProvider>);
  fireEvent.click(screen.getByText("Show QA"));
  expect(screen.getByTestId("app-notice")).toHaveTextContent("Choose a task");
  navigation.pathname = "/settings"; window.history.pushState(null, "", "/settings");
  view.rerender(<DocsProvider><Workspace qaOpen /></DocsProvider>);
  await act(/** Flush queued React effects. */ async () => { await Promise.resolve(); });
  expect(screen.getByText("QA conversation")).not.toHaveFocus();
  expect(screen.getByTestId("app-notice")).toBeEmptyDOMElement();
});

it("keeps a pending reveal through the requested route and its task detail", /** Keeps a pending reveal through the requested route and its task detail. */ async () => {
  navigation.pathname = "/benchmarks"; window.history.replaceState(null, "", "/benchmarks");
  const view = render(<DocsProvider><Workspace /></DocsProvider>);
  fireEvent.click(screen.getByText("Show QA"));
  navigation.pathname = "/tasks"; window.history.pushState(null, "", "/tasks");
  view.rerender(<DocsProvider><Workspace /></DocsProvider>);
  navigation.pathname = "/tasks/detail"; window.history.pushState(null, "", "/tasks/detail");
  view.rerender(<DocsProvider><Workspace qaOpen /></DocsProvider>);
  await waitFor(/** Wait for the QA conversation to receive focus. */ () => expect(screen.getByText("QA conversation")).toHaveFocus());
  expect(screen.getByTestId("app-notice")).toBeEmptyDOMElement();
});

it("prefers a mounted QA conversation over its generic task route on a fresh open", /** Prefers a mounted QA conversation over its generic task route on a fresh open. */ () => {
  navigation.pathname = "/tasks/example"; window.history.replaceState(null, "", "/tasks/example");
  const rects = vi.spyOn(Element.prototype, "getClientRects").mockReturnValue([{ width: 10, height: 10 }] as unknown as DOMRectList);
  render(<DocsProvider><Workspace qaOpen /></DocsProvider>);
  fireEvent.click(screen.getByText("Docs"));
  expect(screen.getByTestId("context-target")).toHaveTextContent("task-qa");
  rects.mockRestore();
});

it("uses the last focused run control when opening Docs from run setup", /** Uses the last focused run control when opening Docs from run setup. */ () => {
  navigation.pathname = "/benchmarks/example"; window.history.replaceState(null, "", "/benchmarks/example");
  const rects = vi.spyOn(Element.prototype, "getClientRects").mockReturnValue([{ width: 10, height: 10 }] as unknown as DOMRectList);
  render(<DocsProvider><Workspace runOpen /></DocsProvider>);
  fireEvent.focusIn(screen.getByText("Judge setting"));
  fireEvent.click(screen.getByText("Docs"));
  expect(screen.getByTestId("context-target")).toHaveTextContent("run-grading");
  rects.mockRestore();
});

it("restores an open dock with the mounted QA context", /** Restores an open dock with the mounted QA context. */ () => {
  navigation.pathname = "/tasks/example"; window.history.replaceState(null, "", "/tasks/example");
  localStorage.setItem("ge.docs.open", "true");
  const rects = vi.spyOn(Element.prototype, "getClientRects").mockReturnValue([{ width: 10, height: 10 }] as unknown as DOMRectList);
  render(<DocsProvider><Workspace qaOpen /></DocsProvider>);
  expect(screen.getByTestId("context-target")).toHaveTextContent("task-qa");
  rects.mockRestore();
});

it("ignores a hidden contextual control and preserves an explicit guide", /** Ignores a hidden contextual control and preserves an explicit guide. */ () => {
  navigation.pathname = "/tasks/example"; window.history.replaceState(null, "", "/tasks/example?docs=results");
  const rects = vi.spyOn(Element.prototype, "getClientRects").mockReturnValue([{ width: 10, height: 10 }] as unknown as DOMRectList);
  const view = render(<DocsProvider><Workspace qaOpen /></DocsProvider>);
  expect(screen.getByRole("status")).toHaveTextContent("results");
  expect(screen.getByTestId("context-target")).toHaveTextContent("none");
  view.unmount(); window.history.replaceState(null, "", "/tasks/example");
  render(<DocsProvider><Workspace qaOpen /></DocsProvider>);
  screen.getByText("QA conversation").setAttribute("hidden", "");
  fireEvent.click(screen.getByText("Docs"));
  expect(screen.getByTestId("context-target")).toHaveTextContent("tasks");
  rects.mockRestore();
});
