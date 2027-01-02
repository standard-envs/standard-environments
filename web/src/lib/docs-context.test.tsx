import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { createRef, type ReactNode } from "react";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, expect, it, vi } from "vitest";
import { DocsProvider, useDocs } from "./docs-context";
import { DOCS_TARGETS, docsRouteTarget, docsTargetAccessible, docsTargetHostsPath, type DocsTargetKey } from "./docs-targets";
import { SourceIntegration } from "@/app/(app)/harnesses/source-integration";
import { CORE_SETTINGS_SECTIONS, SETTINGS_SECTIONS } from "@/app/(app)/settings/settings-sections";
import { SettingsSurface } from "@/app/(app)/settings/settings-surface";
import { TASKS_SECTIONS } from "@/app/(app)/tasks/tasks-sections";
import { AppSidebar } from "@/components/app-sidebar";
import { TaskPageSection } from "@/components/task-sections/task-sections";
import { OutputLinkBoundary } from "@/components/trial-outputs";
import { CampaignTaskGrid } from "@/components/campaign-board/task-grid";
import { DocsDock } from "@/components/docs/docs-dock";
import { onRouterTransitionStart } from "@/instrumentation-client";

const push = vi.fn();
const replace = vi.fn();
const navigation = vi.hoisted(/** Create the context test state. */ () => ({ pathname: "/benchmarks" }));
const queryClient = vi.hoisted(/** Provide a minimal query client mock for UserProfileMenu inside AppSidebar. */ () => ({ cancelQueries: vi.fn(async () => {}), removeQueries: vi.fn() }));
vi.mock("@tanstack/react-query", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@tanstack/react-query")>()),
  useQueryClient: () => queryClient,
}));
vi.mock("next/navigation", /** Provide the navigation test mock. */ () => ({ useSearchParams: /** Return the mocked search params. */ () => new URLSearchParams(window.location.search), usePathname: /** Return the mocked pathname. */ () => navigation.pathname, useRouter: /** Return the mocked router. */ () => ({ push, replace }) }));
vi.mock("@/data/hooks", /** Stub the credentials vault hook for SettingsSurface integration tests. */ () => ({ useVault: /** Return a loading vault state. */ () => ({ resources: {}, actions: {}, isLoading: true, error: null }) }));
vi.mock("@/data/profile-hooks", /** Stub profile hooks for SettingsSurface integration tests. */ () => ({ useProfile: /** Return a loading profile state. */ () => ({ data: undefined, isLoading: true, error: null }), useWriteProfile: /** Return an idle profile mutation state. */ () => ({ isPending: false, error: null, reset: vi.fn(), mutate: vi.fn() }) }));

/** Expose the context and an ordinary stateful app action. */
function Workspace({ qaOpen = false, runOpen = false }: { qaOpen?: boolean; runOpen?: boolean }) {
  const docs = useDocs();
  return <><output>{docs.open ? docs.slug : "closed"}</output><span data-testid="passage">{docs.blockId ?? "none"}</span><span data-testid="context-target">{docs.contextTarget ?? "none"}</span><span data-testid="app-notice">{docs.appNotice}</span><button onClick={/** Toggle the documentation dock. */ () => docs.setOpen(!docs.open)}>Docs</button><button onClick={/** Update the follow setting. */ () => docs.setFollow(!docs.follow)}>Follow</button><button data-docs-target="settings" onClick={/** Record the ordinary app action. */ () => push("normal-action")}>Settings action</button><button onClick={/** Select this documentation passage. */ () => docs.select("results", "score")}>Read score</button><button onClick={/** Reveal this documentation target in the app. */ () => docs.showInApp("run-agent")}>Show setup</button><button onClick={/** Follow a guide target automatically. */ () => docs.showInApp("run-agent", "automatic")}>Auto setup</button><button onClick={/** Reveal this documentation target in the app. */ () => docs.showInApp("settings")}>Reveal settings</button><button onClick={/** Reveal this documentation target in the app. */ () => docs.showInApp("task-qa")}>Show QA</button>{navigation.pathname === "/tasks" && <div data-docs-target="tasks" tabIndex={-1}>Task list</div>}{qaOpen && <div data-docs-target="task-qa" tabIndex={-1}>QA conversation</div>}{runOpen && <><fieldset data-docs-target="run-agent" tabIndex={-1}><legend>Agent</legend></fieldset><fieldset data-docs-target="run-grading" tabIndex={-1}><legend>Grading</legend><button>Judge setting</button></fieldset></>}</>;
}

beforeEach(/** Reset context fixtures before each test. */ () => { vi.unstubAllGlobals(); localStorage.clear(); navigation.pathname = "/benchmarks"; window.history.replaceState(null, "", "/benchmarks"); push.mockReset(); replace.mockReset(); Element.prototype.scrollIntoView = vi.fn(); });

it("follows declared targets only when opted in without cancelling their action", /** Follows declared targets only when opted in without cancelling their action. */ () => {
  render(<DocsProvider><Workspace /></DocsProvider>);
  fireEvent.click(screen.getByText("Docs"));
  fireEvent.click(screen.getByText("Settings action"));
  expect(screen.getByRole("status")).toHaveTextContent("benchmarks");
  fireEvent.click(screen.getByText("Follow"));
  fireEvent.click(screen.getByText("Settings action"));
  expect(screen.getByRole("status")).toHaveTextContent("benchmarks");
  expect(screen.getByTestId("context-target")).toHaveTextContent("settings");
  expect(push).toHaveBeenCalledWith("normal-action");
});

/** A button that opens a guide itself, the way the Credentials row's "How to call models" button does. */
function OpenGuide({ marked }: { marked: boolean }) {
  const docs = useDocs();
  return <button {...(marked ? { "data-docs-opens-guide": "" } : {})} onClick={/** Select the call-models passage. */ () => docs.select("settings-api-keys", "settings-api-keys-call-models")}>{marked ? "Open marked guide" : "Open unmarked guide"}</button>;
}

it("keeps the guide a control opens itself when Follow is on and the control sits in a followed target", /** The click that selects a guide is not replayed as a context follow. */ () => {
  navigation.pathname = "/settings"; window.history.replaceState(null, "", "/settings"); localStorage.setItem("ge.docs.follow", "true");
  render(<DocsProvider><Workspace /><div data-docs-target="settings-credentials-stored" tabIndex={-1}><OpenGuide marked /></div></DocsProvider>);
  fireEvent.click(screen.getByText("Docs"));
  fireEvent.focusIn(screen.getByText("Open marked guide"));
  expect(screen.getByTestId("context-target")).not.toHaveTextContent("settings-credentials-stored");
  fireEvent.click(screen.getByText("Open marked guide"));
  expect(screen.getByRole("status")).toHaveTextContent("settings-api-keys");
  expect(screen.getByTestId("passage")).toHaveTextContent("settings-api-keys-call-models");
  expect(screen.getByTestId("context-target")).toHaveTextContent("none");
});

it("still follows an ordinary control in the same target when Follow is on", /** Only a control that opens a guide itself opts out of following. */ () => {
  navigation.pathname = "/settings"; window.history.replaceState(null, "", "/settings"); localStorage.setItem("ge.docs.follow", "true");
  render(<DocsProvider><Workspace /><div data-docs-target="settings-credentials-stored" tabIndex={-1}><OpenGuide marked={false} /></div></DocsProvider>);
  fireEvent.click(screen.getByText("Docs"));
  fireEvent.click(screen.getByText("Open unmarked guide"));
  expect(screen.getByTestId("context-target")).toHaveTextContent("settings-credentials-stored");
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
  expect(push).toHaveBeenCalledWith("/tasks");
  expect(screen.getByRole("status")).toHaveTextContent("benchmarks");
});

it("reveals the app when following a target from the narrow modal reader", /** Reveals the app when following a target from the narrow modal reader. */ () => {
  vi.stubGlobal("matchMedia", vi.fn(/** Supply the narrow-screen media query. */ () => ({ matches: true })));
  render(<DocsProvider><Workspace /></DocsProvider>);
  fireEvent.click(screen.getByText("Docs"));
  expect(screen.getByRole("status")).toHaveTextContent("benchmarks");
  fireEvent.click(screen.getByText("Show setup"));
  expect(push).toHaveBeenCalledWith("/tasks");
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
  expect(screen.getByRole("status")).toHaveTextContent("results");
  expect(screen.getByTestId("context-target")).toHaveTextContent("settings");
});

it("keeps a contextual QA reveal pending until the actual conversation control mounts", /** Keeps a contextual QA reveal pending until the actual conversation control mounts. */ async () => {
  navigation.pathname = "/benchmarks";
  window.history.replaceState(null, "", "/benchmarks?docs=task-qa");
  const view = render(<DocsProvider><Workspace /></DocsProvider>);
  fireEvent.click(screen.getByText("Show QA"));
  expect(screen.getByTestId("app-notice")).toHaveTextContent("Choose a custom benchmark and open its Task QA conversation");
  view.rerender(<DocsProvider><Workspace qaOpen /></DocsProvider>);
  await waitFor(/** Wait for the QA conversation to receive focus. */ () => expect(screen.getByText("QA conversation")).toHaveFocus());
  expect(screen.getByTestId("app-notice")).toBeEmptyDOMElement();
});

it("cancels a pending reveal when another guide is chosen", /** Cancels a pending reveal when another guide is chosen. */ async () => {
  navigation.pathname = "/benchmarks"; window.history.replaceState(null, "", "/benchmarks");
  const view = render(<DocsProvider><Workspace /></DocsProvider>);
  fireEvent.click(screen.getByText("Show QA"));
  expect(screen.getByTestId("app-notice")).toHaveTextContent("Choose a custom benchmark");
  fireEvent.click(screen.getByText("Read score"));
  view.rerender(<DocsProvider><Workspace qaOpen /></DocsProvider>);
  await act(/** Flush queued React effects. */ async () => { await Promise.resolve(); });
  expect(screen.getByText("QA conversation")).not.toHaveFocus();
  expect(screen.getByTestId("app-notice")).toBeEmptyDOMElement();
});

it("cancels a pending reveal after navigation to an unrelated route", /** Cancels a pending reveal after navigation to an unrelated route. */ async () => {
  navigation.pathname = "/benchmarks"; window.history.replaceState(null, "", "/benchmarks");
  const view = render(<DocsProvider><Workspace /></DocsProvider>);
  fireEvent.click(screen.getByText("Show QA"));
  expect(screen.getByTestId("app-notice")).toHaveTextContent("Choose a custom benchmark");
  navigation.pathname = "/settings"; window.history.pushState(null, "", "/settings");
  view.rerender(<DocsProvider><Workspace qaOpen /></DocsProvider>);
  await act(/** Flush queued React effects. */ async () => { await Promise.resolve(); });
  expect(screen.getByText("QA conversation")).not.toHaveFocus();
  expect(screen.getByTestId("app-notice")).toBeEmptyDOMElement();
});

it("keeps a pending reveal through the requested route and its task detail", /** Keeps a pending reveal through the requested route and its task detail. */ async () => {
  navigation.pathname = "/settings"; window.history.replaceState(null, "", "/settings");
  const view = render(<DocsProvider><Workspace /></DocsProvider>);
  fireEvent.click(screen.getByText("Show QA"));
  navigation.pathname = "/benchmarks"; window.history.pushState(null, "", "/benchmarks");
  view.rerender(<DocsProvider><Workspace /></DocsProvider>);
  navigation.pathname = "/benchmarks/custom/detail"; window.history.pushState(null, "", "/benchmarks/custom/detail");
  view.rerender(<DocsProvider><Workspace qaOpen /></DocsProvider>);
  await waitFor(/** Wait for the QA conversation to receive focus. */ () => expect(screen.getByText("QA conversation")).toHaveFocus());
  expect(screen.getByTestId("app-notice")).toBeEmptyDOMElement();
});

it("prefers a mounted QA conversation over its generic task route on a fresh open", /** Prefers a mounted QA conversation over its generic task route on a fresh open. */ () => {
  navigation.pathname = "/benchmarks/custom/example"; window.history.replaceState(null, "", "/benchmarks/custom/example");
  const rects = vi.spyOn(Element.prototype, "getClientRects").mockReturnValue([{ width: 10, height: 10 }] as unknown as DOMRectList);
  render(<DocsProvider><Workspace qaOpen /></DocsProvider>);
  fireEvent.click(screen.getByText("Docs"));
  expect(screen.getByTestId("context-target")).toHaveTextContent("task-qa");
  rects.mockRestore();
});

it("uses the last focused run control when opening Docs from run setup", /** Uses the last focused run control when opening Docs from run setup. */ () => {
  navigation.pathname = "/tasks/example"; window.history.replaceState(null, "", "/tasks/example");
  const rects = vi.spyOn(Element.prototype, "getClientRects").mockReturnValue([{ width: 10, height: 10 }] as unknown as DOMRectList);
  render(<DocsProvider><Workspace runOpen /></DocsProvider>);
  fireEvent.focusIn(screen.getByText("Judge setting"));
  fireEvent.click(screen.getByText("Docs"));
  expect(screen.getByTestId("context-target")).toHaveTextContent("run-grading");
  rects.mockRestore();
});

it("restores an open dock with the mounted QA context", /** Restores an open dock with the mounted QA context. */ () => {
  navigation.pathname = "/benchmarks/custom/example"; window.history.replaceState(null, "", "/benchmarks/custom/example");
  localStorage.setItem("ge.docs.open", "true");
  const rects = vi.spyOn(Element.prototype, "getClientRects").mockReturnValue([{ width: 10, height: 10 }] as unknown as DOMRectList);
  render(<DocsProvider><Workspace qaOpen /></DocsProvider>);
  expect(screen.getByTestId("context-target")).toHaveTextContent("task-qa");
  rects.mockRestore();
});

it("ignores a hidden contextual control and preserves an explicit guide", /** Ignores a hidden contextual control and preserves an explicit guide. */ () => {
  navigation.pathname = "/benchmarks/custom/example"; window.history.replaceState(null, "", "/benchmarks/custom/example?docs=results");
  const rects = vi.spyOn(Element.prototype, "getClientRects").mockReturnValue([{ width: 10, height: 10 }] as unknown as DOMRectList);
  const view = render(<DocsProvider><Workspace qaOpen /></DocsProvider>);
  expect(screen.getByRole("status")).toHaveTextContent("results");
  expect(screen.getByTestId("context-target")).toHaveTextContent("none");
  view.unmount(); window.history.replaceState(null, "", "/benchmarks/custom/example");
  render(<DocsProvider><Workspace qaOpen /></DocsProvider>);
  screen.getByText("QA conversation").setAttribute("hidden", "");
  fireEvent.click(screen.getByText("Docs"));
  expect(screen.getByTestId("context-target")).toHaveTextContent("benchmarks");
  rects.mockRestore();
});

it("does not follow incidental clicks on the workspace route wrapper", /** Preserve a chosen guide when an ordinary workspace control is used. */ () => {
  render(<DocsProvider><div data-docs-workspace data-docs-target="benchmarks"><Workspace /><button>Unrelated action</button></div></DocsProvider>);
  fireEvent.click(screen.getByText("Read score"));
  fireEvent.click(screen.getByText("Follow"));
  fireEvent.click(screen.getByText("Unrelated action"));
  expect(screen.getByRole("status")).toHaveTextContent("results");
  expect(screen.getByTestId("passage")).toHaveTextContent("score");
});

it("retains a followed control until the reader resolves its published binding", /** Retain a target selected before the lazy reader mounts. */ () => {
  navigation.pathname = "/tasks/example"; window.history.replaceState(null, "", "/tasks/example");
  render(<DocsProvider><Workspace runOpen /></DocsProvider>);
  fireEvent.click(screen.getByText("Read score"));
  fireEvent.click(screen.getByText("Follow"));
  fireEvent.focusIn(screen.getByText("Judge setting"));
  expect(screen.getByRole("status")).toHaveTextContent("results");
  expect(screen.getByTestId("context-target")).toHaveTextContent("run-grading");
});

it("recognizes a visible QA conversation on its benchmark host", /** Resolve mounted context independently of its fallback route. */ () => {
  navigation.pathname = "/benchmarks/custom/example"; window.history.replaceState(null, "", navigation.pathname);
  const rects = vi.spyOn(Element.prototype, "getClientRects").mockReturnValue([{ width: 10, height: 10 }] as unknown as DOMRectList);
  render(<DocsProvider><Workspace qaOpen /></DocsProvider>);
  fireEvent.click(screen.getByText("Docs"));
  expect(screen.getByTestId("context-target")).toHaveTextContent("task-qa");
  rects.mockRestore();
});

it("keeps a hidden QA reveal pending until its tab becomes visible", /** Do not consume a request on an invisible mounted conversation. */ async () => {
  navigation.pathname = "/benchmarks/custom/example"; window.history.replaceState(null, "", navigation.pathname);
  const view = render(<DocsProvider><Workspace /><div hidden><div data-docs-target="task-qa" tabIndex={-1}>Hidden QA</div></div></DocsProvider>);
  fireEvent.click(screen.getByText("Show QA"));
  expect(screen.getByText("Hidden QA")).not.toHaveFocus();
  expect(screen.getByTestId("app-notice")).toHaveTextContent("Choose a custom benchmark");
  view.rerender(<DocsProvider><Workspace /><div><div data-docs-target="task-qa" tabIndex={-1}>Hidden QA</div></div></DocsProvider>);
  await waitFor(/** Wait until the visible conversation receives focus. */ () => expect(screen.getByText("Hidden QA")).toHaveFocus());
});

it("routes an unavailable run setup to the task workbench entry", /** Use a destination whose detail pages can contain the control. */ () => {
  render(<DocsProvider><Workspace /></DocsProvider>);
  fireEvent.click(screen.getByText("Show setup"));
  expect(push).toHaveBeenCalledWith("/tasks");
});

it("reveals a mounted control under the temporarily inert mobile workspace", /** Ignore the modal's temporary workspace inertness when locating its target. */ async () => {
  vi.stubGlobal("matchMedia", vi.fn(/** Provide the narrow-screen breakpoint. */ () => ({ matches: true })));
  /** Mirror the dock's temporary inert workspace while the modal is open. */
  function MobileWorkspace() {
    const docs = useDocs();
    return <><button onClick={/** Open the documentation modal. */ () => docs.setOpen(true)}>Open</button><button onClick={/** Reveal the mounted settings control. */ () => docs.showInApp("settings")}>Reveal</button><div data-docs-workspace inert={docs.open ? true : undefined}><button data-docs-target="settings">Settings target</button></div></>;
  }
  render(<DocsProvider><MobileWorkspace /></DocsProvider>);
  fireEvent.click(screen.getByText("Open"));
  fireEvent.click(screen.getByText("Reveal"));
  expect(push).not.toHaveBeenCalled();
  await waitFor(/** Wait for focus after the workspace leaves inert mode. */ () => expect(screen.getByText("Settings target")).toHaveFocus());
});

it("cancels a pending reveal when Back selects another guide", /** Do not focus controls belonging to an abandoned guide. */ async () => {
  navigation.pathname = "/tasks"; window.history.replaceState(null, "", "/tasks?docs=first");
  const view = render(<DocsProvider><Workspace /></DocsProvider>);
  fireEvent.click(screen.getByText("Show setup"));
  expect(screen.getByTestId("app-notice")).not.toBeEmptyDOMElement();
  window.history.replaceState(null, "", "/tasks?docs=other"); fireEvent.popState(window);
  view.rerender(<DocsProvider><Workspace runOpen /></DocsProvider>);
  await act(/** Flush reveal effects after history navigation. */ async () => { await Promise.resolve(); });
  expect(screen.getByTestId("app-notice")).toBeEmptyDOMElement();
  expect(screen.getByText("Agent").parentElement).not.toHaveFocus();
});

it("keeps the selected guide while its pending reveal reaches task details", /** Preserve a user's chosen passage throughout the reveal path. */ async () => {
  navigation.pathname = "/tasks"; window.history.replaceState(null, "", "/tasks?docs=results&docsBlock=score");
  localStorage.setItem("ge.docs.follow", "true");
  const view = render(<DocsProvider><Workspace /></DocsProvider>);
  fireEvent.click(screen.getByText("Show setup"));
  navigation.pathname = "/tasks/example"; window.history.pushState(null, "", "/tasks/example");
  view.rerender(<DocsProvider><Workspace /></DocsProvider>);
  expect(screen.getByRole("status")).toHaveTextContent("results");
  expect(screen.getByTestId("passage")).toHaveTextContent("score");
  expect(screen.getByTestId("context-target")).toHaveTextContent("none");
  view.rerender(<DocsProvider><Workspace runOpen /></DocsProvider>);
  await waitFor(/** Wait until the real target is focused. */ () => expect(screen.getByText("Agent").parentElement).toHaveFocus());
  expect(screen.getByTestId("context-target")).toHaveTextContent("none");
  expect(screen.getByTestId("passage")).toHaveTextContent("score");
});

it("routes unavailable Task QA to a benchmark entry", /** Use a route leading to the real QA host. */ () => {
  navigation.pathname = "/settings"; window.history.replaceState(null, "", "/settings");
  render(<DocsProvider><Workspace /></DocsProvider>);
  fireEvent.click(screen.getByText("Show QA"));
  expect(push).toHaveBeenCalledWith("/benchmarks");
});

it("follows a tab that activates a contextual control", /** Allow a tab to announce context without becoming a reveal target. */ () => {
  navigation.pathname = "/benchmarks/custom/example"; window.history.replaceState(null, "", navigation.pathname + "?docs=results");
  localStorage.setItem("ge.docs.follow", "true");
  render(<DocsProvider><Workspace /><button data-docs-follow-target="task-qa">Open QA tab</button></DocsProvider>);
  fireEvent.click(screen.getByText("Open QA tab"));
  expect(screen.getByTestId("context-target")).toHaveTextContent("task-qa");
});

it("keeps a pending reveal when Back only changes app filters", /** Preserve reveal intent when the documentation selection is unchanged. */ async () => {
  navigation.pathname = "/tasks"; window.history.replaceState(null, "", "/tasks?docs=results&docsBlock=score&view=one");
  const view = render(<DocsProvider><Workspace /></DocsProvider>);
  fireEvent.click(screen.getByText("Show setup"));
  window.history.replaceState(null, "", "/tasks?docs=results&docsBlock=score&view=two"); fireEvent.popState(window);
  view.rerender(<DocsProvider><Workspace runOpen /></DocsProvider>);
  await waitFor(/** Wait for the still-requested control. */ () => expect(screen.getByText("Agent").parentElement).toHaveFocus());
});


it("routes run setup from the benchmark builder to the task list", /** Exclude the builder plugin from run-setup hosts. */ () => {
  navigation.pathname = "/tasks/build"; window.history.replaceState(null, "", "/tasks/build");
  render(<DocsProvider><Workspace /></DocsProvider>);
  fireEvent.click(screen.getByText("Show setup"));
  expect(push).toHaveBeenCalledWith("/tasks");
});

it("cancels only automatic reveals when Follow is disabled", /** Respect follow-off while preserving explicit reveal intent. */ async () => {
  navigation.pathname = "/tasks"; window.history.replaceState(null, "", "/tasks"); localStorage.setItem("ge.docs.follow", "true");
  const view = render(<DocsProvider><Workspace /></DocsProvider>);
  fireEvent.click(screen.getByText("Auto setup"));
  fireEvent.click(screen.getByText("Follow"));
  view.rerender(<DocsProvider><Workspace runOpen /></DocsProvider>);
  await act(/** Flush any abandoned reveal. */ async () => { await Promise.resolve(); });
  expect(screen.getByText("Agent").parentElement).not.toHaveFocus();
  expect(screen.getByTestId("app-notice")).toBeEmptyDOMElement();
  view.rerender(<DocsProvider><Workspace /></DocsProvider>);
  fireEvent.click(screen.getByText("Show setup"));
  view.rerender(<DocsProvider><Workspace runOpen /></DocsProvider>);
  await waitFor(/** Wait for the explicitly requested target. */ () => expect(screen.getByText("Agent").parentElement).toHaveFocus());
});


it("does not reuse an old opening context after leaving and returning", /** Re-evaluate context when revisiting a previously viewed route. */ () => {
  navigation.pathname = "/benchmarks/custom/example"; window.history.replaceState(null, "", navigation.pathname);
  const rects = vi.spyOn(Element.prototype, "getClientRects").mockReturnValue([{ width: 10, height: 10 }] as unknown as DOMRectList);
  const view = render(<DocsProvider><Workspace qaOpen /></DocsProvider>);
  fireEvent.click(screen.getByText("Docs")); fireEvent.click(screen.getByText("Follow"));
  expect(screen.getByTestId("context-target")).toHaveTextContent("task-qa");
  navigation.pathname = "/settings"; window.history.pushState(null, "", "/settings");
  view.rerender(<DocsProvider><Workspace /></DocsProvider>);
  navigation.pathname = "/benchmarks/custom/example"; window.history.pushState(null, "", navigation.pathname);
  view.rerender(<DocsProvider><Workspace /></DocsProvider>);
  expect(screen.getByTestId("context-target")).toHaveTextContent("benchmarks");
  rects.mockRestore();
});

it("keeps the mobile reader open for automatic following", /** Allow guide browsing until the user explicitly reveals the app. */ async () => {
  vi.stubGlobal("matchMedia", vi.fn(/** Supply the narrow-screen breakpoint. */ () => ({ matches: true })));
  navigation.pathname = "/tasks"; window.history.replaceState(null, "", "/tasks"); localStorage.setItem("ge.docs.follow", "true");
  const view = render(<DocsProvider><Workspace /></DocsProvider>);
  fireEvent.click(screen.getByText("Docs"));
  fireEvent.click(screen.getByText("Auto setup"));
  expect(screen.getByRole("status")).not.toHaveTextContent("closed");
  expect(screen.getByTestId("app-notice")).toHaveTextContent("Choose a task");
  fireEvent.click(screen.getByText("Docs"));
  view.rerender(<DocsProvider><Workspace runOpen /></DocsProvider>);
  await waitFor(/** Reveal the target after the reader is dismissed. */ () => expect(screen.getByText("Agent").parentElement).toHaveFocus());
});

it.each([
  ["/tasks/drafts/example/compare", "Show setup", "/tasks?docs=results&docsBlock="],
  ["/benchmarks/example", "Show QA", "/benchmarks?docs=results&docsBlock="],
  ["/benchmarks/analyses/example", "Show QA", "/benchmarks?docs=results&docsBlock="],
])("uses the fallback for non-host route %s", /** Avoid waiting for a contextual control on a route that cannot mount it. */ (path, button, destination) => {
  navigation.pathname = path; window.history.replaceState(null, "", `${path}?docs=results`);
  render(<DocsProvider><Workspace /></DocsProvider>);
  fireEvent.click(screen.getByText(button));
  expect(push).toHaveBeenCalledWith(destination);
});

it("retains a selected passage during same-path navigation with follow enabled", /** Keep URL and reader selection in sync when app filters change. */ () => {
  navigation.pathname = "/tasks/example"; window.history.replaceState(null, "", "/tasks/example?docs=results&docsBlock=score&view=one");
  localStorage.setItem("ge.docs.follow", "true");
  const view = render(<DocsProvider><Workspace /></DocsProvider>);
  window.history.pushState(null, "", "/tasks/example?view=two");
  view.rerender(<DocsProvider><Workspace /></DocsProvider>);
  const url = new URL(window.location.href);
  expect(url.searchParams.get("docs")).toBe("results");
  expect(url.searchParams.get("docsBlock")).toBe("score");
  expect(url.searchParams.get("view")).toBe("two");
});

it("preserves a legacy fragment passage when revealing a fallback route", /** Canonicalize the selected legacy fragment into docsBlock on navigation. */ () => {
  // /campaigns is a registered route that does not host run setup, so the push to /tasks is the fallback.
  navigation.pathname = "/campaigns"; window.history.replaceState(null, "", "/campaigns?docs=starting-runs#agent");
  render(<DocsProvider><Workspace /></DocsProvider>);
  fireEvent.click(screen.getByText("Show setup"));
  expect(push).toHaveBeenCalledWith("/tasks?docs=starting-runs&docsBlock=agent");
});

it("keeps a QA reveal pending through the Community list and focuses the later conversation", /** Preserve the intended library-to-community-to-detail journey. */ async () => {
  navigation.pathname = "/benchmarks"; window.history.replaceState(null, "", "/benchmarks?docs=task-qa");
  const view = render(<DocsProvider><Workspace /></DocsProvider>);
  fireEvent.click(screen.getByText("Show QA"));
  navigation.pathname = "/benchmarks/custom"; window.history.pushState(null, "", "/benchmarks/custom?docs=task-qa");
  view.rerender(<DocsProvider><Workspace /></DocsProvider>);
  expect(screen.getByTestId("app-notice")).toHaveTextContent("Choose a custom benchmark");
  navigation.pathname = "/benchmarks/custom/example"; window.history.pushState(null, "", "/benchmarks/custom/example?docs=task-qa");
  view.rerender(<DocsProvider><Workspace qaOpen /></DocsProvider>);
  await waitFor(/** Wait for the conversation to become the reveal destination. */ () => expect(screen.getByText("QA conversation")).toHaveFocus());
});

it.each([true, false])("honors a newly focused control on reopen only when Follow is %s", /** Preserve explicit selections when contextual following is off. */ (follow) => {
  navigation.pathname = "/tasks/example"; window.history.replaceState(null, "", "/tasks/example?docs=results&docsBlock=score");
  localStorage.setItem("ge.docs.follow", String(follow));
  const rects = vi.spyOn(Element.prototype, "getClientRects").mockReturnValue([{ width: 10, height: 10 }] as unknown as DOMRectList);
  render(<DocsProvider><Workspace runOpen /></DocsProvider>);
  fireEvent.click(screen.getByText("Docs"));
  fireEvent.focusIn(screen.getByText("Judge setting"));
  fireEvent.click(screen.getByText("Docs"));
  expect(screen.getByTestId("context-target")).toHaveTextContent(follow ? "run-grading" : "none");
  if (!follow) expect(screen.getByRole("status")).toHaveTextContent("results");
  rects.mockRestore();
});

it("keeps an explicit guide selection when opening after a closed-dock interaction", /** A direct reader selection takes precedence over captured context. */ () => {
  navigation.pathname = "/tasks/example"; window.history.replaceState(null, "", "/tasks/example?docs=results&docsBlock=score");
  localStorage.setItem("ge.docs.follow", "true");
  const rects = vi.spyOn(Element.prototype, "getClientRects").mockReturnValue([{ width: 10, height: 10 }] as unknown as DOMRectList);
  render(<DocsProvider><Workspace runOpen /></DocsProvider>);
  fireEvent.click(screen.getByText("Docs"));
  fireEvent.focusIn(screen.getByText("Judge setting"));
  fireEvent.click(screen.getByText("Read score"));
  expect(screen.getByRole("status")).toHaveTextContent("results");
  expect(screen.getByTestId("context-target")).toHaveTextContent("none");
  rects.mockRestore();
});

it.each([
  ["/benchmarks?docs=guide#intro", ""],
  ["/benchmarks?docs=guide&docsBlock=#workspace-panel", "#workspace-panel"],
  ["/benchmarks?docs=guide&docsBlock=intro#workspace-panel", "#workspace-panel"],
])("clears only a legacy docs fragment on close for %s", /** Keep marked workspace fragments while removing old guide anchors. */ (url, hash) => {
  window.history.replaceState(null, "", url);
  render(<DocsProvider><Workspace /></DocsProvider>);
  fireEvent.click(screen.getByText("Docs"));
  const result = new URL(window.location.href);
  expect(result.hash).toBe(hash);
  expect(result.searchParams.has("docs")).toBe(false);
  expect(result.searchParams.has("docsBlock")).toBe(false);
});

it("keeps the chosen passage when reopening after a mobile app reveal", /** Do not treat reveal-driven focus as a new user-selected context. */ async () => {
  navigation.pathname = "/tasks/example";
  window.history.replaceState(null, "", "/tasks/example?docs=results&docsBlock=score");
  localStorage.setItem("ge.docs.follow", "true");
  vi.stubGlobal("matchMedia", vi.fn(/** Supply the narrow-screen breakpoint. */ () => ({ matches: true })));
  const rects = vi.spyOn(Element.prototype, "getClientRects").mockReturnValue([{ width: 10, height: 10 }] as unknown as DOMRectList);
  try {
    render(<DocsProvider><Workspace runOpen /></DocsProvider>);
    fireEvent.click(screen.getByText("Show setup"));
    await waitFor(/** Wait for the requested control to receive programmatic focus. */ () => expect(screen.getByText("Agent").parentElement).toHaveFocus());
    expect(screen.getByRole("status")).toHaveTextContent("closed");
    fireEvent.click(screen.getByText("Docs"));
    expect(screen.getByRole("status")).toHaveTextContent("results");
    expect(screen.getByTestId("passage")).toHaveTextContent("score");
    expect(screen.getByTestId("context-target")).toHaveTextContent("none");
  } finally { rects.mockRestore(); }
});


/** Exercise whole-guide selection alongside the real output link handler. */
function OutputWorkspace() {
  const docs = useDocs();
  return <><button onClick={/** Open the whole guide without a selected passage. */ () => docs.select("guide")}>Choose guide</button><button onClick={/** Close the current guide. */ () => docs.setOpen(false)}>Close guide</button><OutputLinkBoundary rows={[{ name: "answer.md", kind: "output-file", mediaType: "text/markdown", sizeBytes: 10, modifiedAt: "2026-11-06T00:00:00Z", truncated: false }]}><a href="answer.md">Open output</a></OutputLinkBoundary></>;
}

it.each(["selected", "direct"])('preserves a real output link after a %s whole-guide selection', /** Mark the whole guide before the app writes its own output fragment. */ (source) => {
  window.history.replaceState(null, "", source === "direct" ? "/benchmarks?docs=guide" : "/benchmarks");
  render(<DocsProvider><OutputWorkspace /></DocsProvider>);
  if (source === "selected") fireEvent.click(screen.getByText("Choose guide"));
  expect(new URL(window.location.href).searchParams.has("docsBlock")).toBe(true);
  expect(new URL(window.location.href).searchParams.get("docsBlock")).toBe("");
  fireEvent.click(screen.getByText("Open output"));
  expect(window.location.hash).toBe("#output-direct-answer-md");
  fireEvent.click(screen.getByText("Close guide"));
  expect(window.location.hash).toBe("#output-direct-answer-md");
  expect(new URL(window.location.href).searchParams.has("docs")).toBe(false);
});

it("pushes the target href when revealing a section on the same pathname with a different query parameter", /** Switch real SettingsSurface sections when revealing a query-scoped target on /settings. */ async () => {
  navigation.pathname = "/settings";
  window.history.replaceState(null, "", "/settings?section=profile");
  /** Trigger a reveal of the credentials section while mounted alongside SettingsSurface. */
  function SectionSwitchWorkspace({ section }: { section: "profile" | "credentials" }) {
    const docs = useDocs();
    return <div>
      <button onClick={/** Reveal the credentials section in Settings. */ () => docs.showInApp("settings-credentials")}>Reveal credentials</button>
      <AppSidebar />
      <SettingsSurface section={section} />
    </div>;
  }
  const view = render(<DocsProvider><SectionSwitchWorkspace section="profile" /></DocsProvider>);
  expect(document.querySelector('[data-docs-target="settings-profile"]')).toBeInTheDocument();
  expect(screen.getByRole("link", { name: "API keys" })).toHaveAttribute("data-docs-follow-target", "settings-api-keys");
  fireEvent.click(screen.getByText("Reveal credentials"));
  expect(push).toHaveBeenCalledWith("/settings?section=credentials");
  window.history.replaceState(null, "", "/settings?section=credentials");
  view.rerender(<DocsProvider><SectionSwitchWorkspace section="credentials" /></DocsProvider>);
  await waitFor(/** Wait for the revealed SettingsSurface credentials pane to receive focus. */ () => expect(document.querySelector('[data-docs-target="settings-credentials"]')).toHaveFocus());
});

it("pushes when revealing a /tasks target in a different section or tab on the same pathname", /** Reveal tasks-table from /tasks and tasks-custom-benchmarks from /tasks?tab=shared. */ () => {
  navigation.pathname = "/tasks";
  window.history.replaceState(null, "", "/tasks");
  /** Trigger reveals of /tasks section and tab targets while mounted on /tasks. */
  function TasksRevealControls() {
    const docs = useDocs();
    return <div>
      <button onClick={/** Reveal the Tasks table target. */ () => docs.showInApp("tasks-table")}>Reveal tasks</button>
      <button onClick={/** Reveal the Forks tab target. */ () => docs.showInApp("tasks-forks")}>Reveal forks</button>
      <button onClick={/** Reveal the Agent traces target under Workflows. */ () => docs.showInApp("tasks-agent-traces")}>Reveal traces</button>
      <button onClick={/** Reveal the My benchmarks target. */ () => docs.showInApp("tasks-custom-benchmarks")}>Reveal benchmarks</button>
    </div>;
  }
  render(<DocsProvider><TasksRevealControls /></DocsProvider>);
  fireEvent.click(screen.getByText("Reveal tasks"));
  expect(push).toHaveBeenCalledWith("/tasks?section=tasks");

  push.mockClear();
  window.history.replaceState(null, "", "/tasks?section=tasks");
  fireEvent.click(screen.getByText("Reveal forks"));
  expect(push).toHaveBeenCalledWith("/tasks?section=tasks&tab=forks");

  push.mockClear();
  window.history.replaceState(null, "", "/tasks");
  fireEvent.click(screen.getByText("Reveal traces"));
  expect(push).toHaveBeenCalledWith("/tasks?section=workflows");

  push.mockClear();
  window.history.replaceState(null, "", "/tasks?tab=shared");
  fireEvent.click(screen.getByText("Reveal benchmarks"));
  expect(push).toHaveBeenCalledWith("/tasks");
});

/** A control that follows a guide on focus, the way the reader follows a focused target. */
function FocusFollow({ slug, blockId, label }: { slug: string; blockId?: string; label: string }) {
  const docs = useDocs();
  return <button onFocus={/** Follow this guide in place of the reader. */ () => docs.select(slug, blockId, "replace")}>{label}</button>;
}

/** Show the selected guide beside app content in the workspace. */
function FollowWorkspace({ children }: { children: ReactNode }) {
  const docs = useDocs();
  return <div data-docs-workspace><output>{docs.open ? docs.slug : "closed"}</output>{children}</div>;
}

/** Click an app link the way Next's Link does: it reports the navigation start before the page's listeners run. */
function clickAppLink(name: string) {
  const link = screen.getByRole("link", { name });
  link.addEventListener("click", /** Call the hook Next calls from `instrumentation-client.ts`. */ () => onRouterTransitionStart(link.getAttribute("href") ?? "", "push"), { once: true });
  fireEvent.click(link);
}

it("writes no history while a Settings tab's navigation is pending and records the followed guide once it lands", /** Next discards a pending navigation when history is replaced. */ () => {
  navigation.pathname = "/settings";
  window.history.replaceState(null, "", "/settings?section=profile&docs=credentials&docsBlock=");
  const view = render(<DocsProvider><FollowWorkspace><FocusFollow slug="settings-credentials" label="Follow credentials" /><AppSidebar /><SettingsSurface section="profile" /></FollowWorkspace></DocsProvider>);
  const replaceState = vi.spyOn(window.history, "replaceState");
  try {
    clickAppLink("Credentials");
    fireEvent.focusIn(screen.getByText("Follow credentials"));
    expect(replaceState).not.toHaveBeenCalled();
    expect(screen.getByRole("status")).toHaveTextContent("settings-credentials");
    window.history.pushState(null, "", "/settings");
    view.rerender(<DocsProvider><FollowWorkspace><FocusFollow slug="settings-credentials" label="Follow credentials" /><AppSidebar /><SettingsSurface section="credentials" /></FollowWorkspace></DocsProvider>);
    expect(window.location.pathname + window.location.search).toBe("/settings?docs=settings-credentials&docsBlock=");
    expect(screen.getByRole("status")).toHaveTextContent("settings-credentials");
  } finally { replaceState.mockRestore(); }
});

it("closes the dock without writing history while a Settings tab's navigation is pending", /** Closing must not discard the tab navigation either. */ () => {
  navigation.pathname = "/settings";
  window.history.replaceState(null, "", "/settings?section=profile&docs=credentials&docsBlock=");
  /** Offer the dock's close action beside the real Settings surface. */
  function CloseWorkspace({ section }: { section: "profile" | "credentials" }) {
    const docs = useDocs();
    return <FollowWorkspace><button onClick={/** Close the dock. */ () => docs.setOpen(false)}>Close docs</button><AppSidebar /><SettingsSurface section={section} /></FollowWorkspace>;
  }
  const view = render(<DocsProvider><CloseWorkspace section="profile" /></DocsProvider>);
  const replaceState = vi.spyOn(window.history, "replaceState");
  try {
    clickAppLink("Credentials");
    fireEvent.click(screen.getByText("Close docs"));
    expect(replaceState).not.toHaveBeenCalled();
    expect(screen.getByRole("status")).toHaveTextContent("closed");
    window.history.pushState(null, "", "/settings");
    view.rerender(<DocsProvider><CloseWorkspace section="credentials" /></DocsProvider>);
    expect(window.location.pathname + window.location.search).toBe("/settings");
    expect(screen.getByRole("status")).toHaveTextContent("closed");
  } finally { replaceState.mockRestore(); }
});

it("picks a guide without pushing history while a Settings tab's navigation is pending", /** A manual pick's pushState would discard the tab navigation too. */ () => {
  navigation.pathname = "/settings";
  window.history.replaceState(null, "", "/settings?section=profile&docs=credentials&docsBlock=");
  /** Offer a manual guide pick beside the real Settings surface. */
  function PickWorkspace({ section }: { section: "profile" | "credentials" }) {
    const docs = useDocs();
    return <FollowWorkspace><button onClick={/** Pick a guide from the tree. */ () => docs.select("results")}>Pick results</button><AppSidebar /><SettingsSurface section={section} /></FollowWorkspace>;
  }
  const view = render(<DocsProvider><PickWorkspace section="profile" /></DocsProvider>);
  const pushState = vi.spyOn(window.history, "pushState");
  try {
    clickAppLink("Credentials");
    fireEvent.click(screen.getByText("Pick results"));
    expect(pushState).not.toHaveBeenCalled();
  } finally { pushState.mockRestore(); }
  window.history.pushState(null, "", "/settings");
  view.rerender(<DocsProvider><PickWorkspace section="credentials" /></DocsProvider>);
  expect(window.location.pathname + window.location.search).toBe("/settings?docs=results&docsBlock=");
});

it("writes no history while a control's router.push is pending", /** Buttons such as Analyze's View navigate through the router, not a link. */ () => {
  navigation.pathname = "/tasks/example";
  window.history.replaceState(null, "", "/tasks/example?docs=tasks&docsBlock=");
  push.mockImplementation(/** Report the navigation start, as Next's router.push does. */ (href: string) => onRouterTransitionStart(href, "push"));
  const tree = /** Render the provider beside a control that navigates with router.push. */ () => <DocsProvider><FollowWorkspace><FocusFollow slug="results" label="Follow results" /><button onClick={/** Open the analysis, as AnalyzeControl's onView does. */ () => push("/benchmarks/analyses/a1")}>View analysis</button></FollowWorkspace></DocsProvider>;
  const view = render(tree());
  const replaceState = vi.spyOn(window.history, "replaceState");
  try {
    fireEvent.click(screen.getByText("View analysis"));
    fireEvent.focusIn(screen.getByText("Follow results"));
    expect(replaceState).not.toHaveBeenCalled();
  } finally { replaceState.mockRestore(); }
  navigation.pathname = "/benchmarks/analyses/a1";
  window.history.pushState(null, "", "/benchmarks/analyses/a1");
  view.rerender(tree());
  expect(window.location.pathname + window.location.search).toBe("/benchmarks/analyses/a1?docs=results&docsBlock=");
});

it("keeps writing history after a campaign grid drag, which starts no navigation", /** A link click whose handler cancels it must not hold docs writes. */ () => {
  navigation.pathname = "/campaigns/c1";
  window.history.replaceState(null, "", "/campaigns/c1?docs=results&docsBlock=");
  const running = { campaignId: "c1", taskId: "00000001-4444-4444-8444-444444444444", ordinal: 1, taskName: "task-1", state: "running", contributorRef: "other", contributorLabel: "Ana", jobId: "55555555-5555-4555-8555-555555555555", trialId: null, reward: null, returnCount: 0, lastFailure: null, finishedAt: null, updatedAt: 1 };
  /** Offer the dock's close action beside the real campaign grid. */
  function GridWorkspace() {
    const docs = useDocs();
    return <FollowWorkspace><button onClick={/** Close the dock. */ () => docs.setOpen(false)}>Close docs</button><CampaignTaskGrid taskTotal={3} tiles={[running]} range={null} onRange={vi.fn()} /></FollowWorkspace>;
  }
  render(<DocsProvider><GridWorkspace /></DocsProvider>);
  const tile = /** Find the grid tile for a task ordinal. */ (ordinal: number) => document.querySelector<HTMLElement>(`[data-ordinal="${ordinal}"]`)!;
  fireEvent.pointerDown(tile(0), { button: 0, buttons: 1 });
  fireEvent.pointerOver(tile(1), { buttons: 1 });
  fireEvent.click(tile(1), { detail: 1 });
  expect(push).not.toHaveBeenCalled();
  fireEvent.click(screen.getByText("Close docs"));
  expect(window.location.pathname + window.location.search).toBe("/campaigns/c1");
});

/** Filter the page the way a drill-down does: the whole query, docs included, goes to router.replace. */
function DrillWorkspace({ children }: { children?: ReactNode }) {
  const docs = useDocs();
  /** Copy the current query, set one filter and replace the URL. */
  function drill() {
    const next = new URLSearchParams(window.location.search);
    next.set("month", "2026-10");
    replace(`${window.location.pathname}?${next.toString()}`, { scroll: false });
  }
  return <FollowWorkspace><button onClick={drill}>Pick October</button><button onClick={/** Close the dock. */ () => docs.setOpen(false)}>Close docs</button>{children}</FollowWorkspace>;
}

/** Report each router.replace start the way Next does, then land on its URL. */
function landOnReplace(): () => void {
  replace.mockImplementation(/** Report the navigation start, as Next's router.replace does. */ (href: string) => onRouterTransitionStart(href, "replace"));
  return /** Commit the replaced URL, as Next does once the page arrives. */ () => {
    const href: unknown = replace.mock.calls.at(-1)?.[0];
    if (typeof href !== "string") throw new Error("router.replace was not called");
    window.history.replaceState(null, "", href);
  };
}

it("keeps the dock closed when a navigation that carries the docs parameters lands", /** A close during the drill-down must not come back with the copied query. */ () => {
  navigation.pathname = "/settings";
  window.history.replaceState(null, "", "/settings?section=compute&docs=credentials&docsBlock=");
  const land = landOnReplace();
  const view = render(<DocsProvider><DrillWorkspace /></DocsProvider>);
  fireEvent.click(screen.getByText("Pick October"));
  fireEvent.click(screen.getByText("Close docs"));
  land();
  view.rerender(<DocsProvider><DrillWorkspace /></DocsProvider>);
  expect(window.location.pathname + window.location.search).toBe("/settings?section=compute&month=2026-10");
  expect(screen.getByRole("status")).toHaveTextContent("closed");
});

it("keeps a followed guide when a navigation that carries the docs parameters lands", /** The copied query names the guide from before the follow. */ () => {
  navigation.pathname = "/settings";
  window.history.replaceState(null, "", "/settings?section=compute&docs=credentials&docsBlock=");
  const land = landOnReplace();
  const tree = /** Render the provider beside the drill-down and a following control. */ () => <DocsProvider><DrillWorkspace><FocusFollow slug="settings-credentials" label="Follow credentials" /></DrillWorkspace></DocsProvider>;
  const view = render(tree());
  fireEvent.click(screen.getByText("Pick October"));
  fireEvent.focusIn(screen.getByText("Follow credentials"));
  land();
  view.rerender(tree());
  expect(window.location.pathname + window.location.search).toBe("/settings?section=compute&docs=settings-credentials&docsBlock=&month=2026-10");
  expect(screen.getByRole("status")).toHaveTextContent("settings-credentials");
});

it("keeps the dock closed when a reveal's navigation, which carries the docs parameters, lands", /** showInApp copies docs and docsBlock into the route it opens. */ () => {
  window.history.replaceState(null, "", "/benchmarks?docs=results&docsBlock=");
  push.mockImplementation(/** Report the navigation start, as Next's router.push does. */ (href: string) => onRouterTransitionStart(href, "push"));
  const view = render(<DocsProvider><Workspace /></DocsProvider>);
  fireEvent.click(screen.getByText("Show setup"));
  expect(push).toHaveBeenCalledWith("/tasks?docs=results&docsBlock=");
  fireEvent.click(screen.getByText("Docs"));
  navigation.pathname = "/tasks";
  window.history.pushState(null, "", "/tasks?docs=results&docsBlock=");
  view.rerender(<DocsProvider><Workspace /></DocsProvider>);
  expect(window.location.pathname + window.location.search).toBe("/tasks");
  expect(screen.getByRole("status")).toHaveTextContent("closed");
});

it("drops a legacy guide fragment when a close waits on a navigation that keeps the fragment", /** Closing removes `#block` from a legacy docs link, as it does with no navigation pending. */ () => {
  window.history.replaceState(null, "", "/benchmarks?docs=results#score");
  const view = render(<DocsProvider><DrillWorkspace /></DocsProvider>);
  replace.mockImplementation(/** Report the navigation start, as Next's router.replace does. */ (href: string) => onRouterTransitionStart(`${href}${window.location.hash}`, "replace"));
  fireEvent.click(screen.getByText("Pick October"));
  fireEvent.click(screen.getByText("Close docs"));
  window.history.replaceState(null, "", "/benchmarks?docs=results&month=2026-10#score");
  view.rerender(<DocsProvider><DrillWorkspace /></DocsProvider>);
  expect(window.location.pathname + window.location.search + window.location.hash).toBe("/benchmarks?month=2026-10");
  expect(screen.getByRole("status")).toHaveTextContent("closed");
});

it("keeps a traversed entry's guide when Back leaves for another page while a tab is loading", /** Next reports the traversal, then React 19 re-renders the provider before its popstate listener runs. */ () => {
  navigation.pathname = "/settings";
  window.history.replaceState(null, "", "/settings?section=profile&docs=credentials&docsBlock=");
  const tree = /** Render the provider beside a following control and the real Settings surface. */ (section: "profile" | "credentials") => <DocsProvider><FollowWorkspace><FocusFollow slug="settings-credentials" label="Follow credentials" /><AppSidebar /><SettingsSurface section={section} /></FollowWorkspace></DocsProvider>;
  const view = render(tree("profile"));
  clickAppLink("Credentials");
  fireEvent.focusIn(screen.getByText("Follow credentials"));
  onRouterTransitionStart("/benchmarks?docs=results&docsBlock=", "traverse");
  navigation.pathname = "/benchmarks";
  window.history.replaceState(null, "", "/benchmarks?docs=results&docsBlock=");
  view.rerender(tree("profile"));
  expect(window.location.pathname + window.location.search).toBe("/benchmarks?docs=results&docsBlock=");
  expect(screen.getByRole("status")).toHaveTextContent("results");
});

it("ends the hold when a later navigation returns to the current location", /** Clicking back to the open tab replaces the pending navigation, so nothing will land. */ () => {
  navigation.pathname = "/settings";
  window.history.replaceState(null, "", "/settings?section=profile&docs=credentials&docsBlock=");
  render(<DocsProvider><FollowWorkspace><FocusFollow slug="settings-credentials" label="Follow credentials" /><AppSidebar /><SettingsSurface section="profile" /></FollowWorkspace></DocsProvider>);
  clickAppLink("Credentials");
  clickAppLink("Profile");
  fireEvent.focusIn(screen.getByText("Follow credentials"));
  expect(window.location.pathname + window.location.search).toBe("/settings?section=profile&docs=settings-credentials&docsBlock=");
});

it("drops the held guide when Back leaves for another entry while a tab is loading", /** A history traversal keeps the entry's own guide. */ async () => {
  navigation.pathname = "/settings";
  window.history.replaceState(null, "", "/settings?section=profile&docs=guide-a&docsBlock=");
  window.history.pushState(null, "", "/settings?section=profile&docs=guide-b&docsBlock=");
  render(<DocsProvider><FollowWorkspace><FocusFollow slug="settings-credentials" label="Follow credentials" /><AppSidebar /><SettingsSurface section="profile" /></FollowWorkspace></DocsProvider>);
  clickAppLink("Credentials");
  fireEvent.focusIn(screen.getByText("Follow credentials"));
  await act(/** Go back to the first guide's entry while the tab is still loading. */ async () => {
    const back = new Promise(/** Resolve once the browser reports the traversal. */ (resolve) => window.addEventListener("popstate", resolve, { once: true }));
    window.history.back();
    await back;
  });
  expect(new URL(window.location.href).searchParams.get("docs")).toBe("guide-a");
  expect(screen.getByRole("status")).toHaveTextContent("guide-a");
});

it("writes the followed guide at once when an intercepted link only jumps to a hash", /** A link that never navigates must not hold docs writes. */ () => {
  window.history.replaceState(null, "", "/benchmarks?docs=guide&docsBlock=");
  const rows = [{ name: "answer.md", kind: "output-file", mediaType: "text/markdown", sizeBytes: 10, modifiedAt: "2026-11-06T00:00:00Z", truncated: false }] as const;
  render(<DocsProvider><FollowWorkspace><FocusFollow slug="results" blockId="score" label="Follow score" /><OutputLinkBoundary rows={rows}><a href="answer.md">Open output</a></OutputLinkBoundary></FollowWorkspace></DocsProvider>);
  fireEvent.click(screen.getByText("Open output"));
  fireEvent.focusIn(screen.getByText("Follow score"));
  expect(new URL(window.location.href).searchParams.get("docs")).toBe("results");
  expect(new URL(window.location.href).searchParams.get("docsBlock")).toBe("score");
  expect(window.location.hash).toBe("#output-direct-answer-md");
});

it("resolves a visible section target with hostPaths as opening context when Docs opens", /** Open Docs at the active section binding even when the target has no contextNotice. */ () => {
  navigation.pathname = "/settings";
  window.history.replaceState(null, "", "/settings?section=api-keys");
  const rects = vi.spyOn(Element.prototype, "getClientRects").mockReturnValue([{ width: 10, height: 10 }] as unknown as DOMRectList);
  try {
    render(<DocsProvider><div data-docs-workspace data-docs-target="settings"><Workspace /><div data-docs-target="settings-api-keys">API keys section</div></div></DocsProvider>);
    fireEvent.click(screen.getByText("Docs"));
    expect(screen.getByTestId("context-target")).toHaveTextContent("settings-api-keys");
  } finally {
    rects.mockRestore();
  }
});

it("prefers the task section matching ?view= or intersecting the scroll viewport when opening Docs", /** Choose the focused or visible task subsection instead of the first DOM section. */ () => {
  navigation.pathname = "/tasks/example";
  window.history.replaceState(null, "", "/tasks/example?view=runs");
  const rects = vi.spyOn(Element.prototype, "getClientRects").mockReturnValue([{ width: 10, height: 10 }] as unknown as DOMRectList);
  try {
    const view = render(
      <DocsProvider>
        <div data-testid="task-definition-scroll" data-docs-scroll-root>
          <section data-task-section="instruction" data-docs-target="tasks-instruction">Instruction</section>
          <section data-task-section="runs" data-docs-target="tasks-runs">Runs</section>
          <section data-task-section="gate" data-docs-target="tasks-gate">Gate</section>
        </div>
        <Workspace />
      </DocsProvider>,
    );
    fireEvent.click(screen.getByText("Docs"));
    expect(screen.getByTestId("context-target")).toHaveTextContent("tasks-runs");
    view.unmount();
    localStorage.clear();

    window.history.replaceState(null, "", "/tasks/example");
    render(
      <DocsProvider>
        <div data-testid="task-definition-scroll" data-docs-scroll-root>
          <section data-task-section="instruction" data-docs-target="tasks-instruction">Instruction</section>
          <section data-task-section="gate" data-docs-target="tasks-gate">Gate</section>
        </div>
        <Workspace />
      </DocsProvider>,
    );
    const scroller = screen.getByTestId("task-definition-scroll");
    const instruction = screen.getByText("Instruction");
    const gate = screen.getByText("Gate");
    vi.spyOn(scroller, "getBoundingClientRect").mockReturnValue({ top: 0, bottom: 500, height: 500 } as DOMRect);
    vi.spyOn(instruction, "getBoundingClientRect").mockReturnValue({ top: -400, bottom: -50, height: 350 } as DOMRect);
    vi.spyOn(gate, "getBoundingClientRect").mockReturnValue({ top: 100, bottom: 350, height: 250 } as DOMRect);
    fireEvent.click(screen.getByText("Docs"));
    expect(screen.getByTestId("context-target")).toHaveTextContent("tasks-gate");
  } finally {
    rects.mockRestore();
  }
});

it("connects seeded guide targets to registered DOCS_TARGETS and reveals real TaskPageSection anchors", /** Verify seed bindings match DOCS_TARGETS and focus rendered TaskPageSection targets. */ async () => {
  const seed = seededGuides();
  const registeredKeys = new Set<string>(DOCS_TARGETS.map(/** Extract each registered target key. */ (target) => target.key));
  const seededSlugs = new Set<string>(seed.map(/** Extract each seeded guide slug. */ (guide) => guide.slug));
  for (const target of DOCS_TARGETS) {
    expect(seededSlugs.has(target.slug)).toBe(true);
  }
  expect(registeredKeys.has("tasks-new-draft")).toBe(false);
  expect(docsRouteTarget("/tasks")?.label).toBe("Workspace");
  for (const key of ["tasks-create-benchmark", "tasks-build-agent"]) {
    expect(docsTargetAccessible(key, { canWrite: true, isAdmin: false })).toBe(true);
    expect(docsTargetAccessible(key, { canWrite: false, isAdmin: true })).toBe(false);
  }
  expect(docsRouteTarget("/runs")).toBeUndefined();
  expect(docsRouteTarget("/campaigns")?.slug).toBe("campaigns");
  expect(docsRouteTarget("/review")?.slug).toBe("review");
  const sectionIds = new Set<string>(SETTINGS_SECTIONS.map(/** Extract each registered section id. */ (section) => section.id));
  const optionalSections = ["organizations", "people", "charges", "compute-usage"] as const;
  const absentOptionalTarget = /** Match a seeded target belonging to an optional panel absent from this build. */ (key: string) =>
    optionalSections.some(/** Match the root or child key of a named optional section. */ (id) =>
      !sectionIds.has(id) && (key === `settings-${id}` || key.startsWith(`settings-${id}-`)),
    );
  const taskSectionIds = new Set<string>(TASKS_SECTIONS.map(/** Extract each registered Hub section id. */ (section) => section.id));
  const optionalTaskSections = ["sandboxes"] as const;
  const absentOptionalTaskTarget = /** Match a seeded target for an optional Hub section absent from this build. */ (key: string) =>
    optionalTaskSections.some(/** Match the root or child key of a named optional Hub section. */ (id) => !taskSectionIds.has(id) && (key === id || key.startsWith(`${id}-`)));
  const sandboxesGuide = seed.find(/** Find the checked-in Agent Control Plane guide. */ (guide) => guide.slug === "sandboxes");
  expect(Object.fromEntries((sandboxesGuide?.targets ?? []).map(/** Read each seeded binding. */ (target) => [target.key, target.block_id]))).toEqual({
    "sandboxes-home": "sandboxes-launch-head",
    "sandboxes-mcp": "sandboxes-mcp",
    "sandboxes-triggers": "sandboxes-trig-head",
    "sandboxes-schedules": "sandboxes-schedules",
    "sandboxes-setups": "sandboxes-setups",
    "sandboxes-guide": "sandboxes-setup-guide",
    "sandboxes-list": "sandboxes-list-head",
    "sandboxes-launch-setup": "sandboxes-launch-setup",
    "sandboxes-launch-repo": "sandboxes-launch-repo",
    "sandboxes-launch-prompt": "sandboxes-launch-prompt",
    "sandboxes-launch-size": "sandboxes-launch-size",
    "sandboxes-launch-mcp": "sandboxes-launch-mcp",
    "sandboxes-launch-secrets": "sandboxes-launch-secrets",
    "sandboxes-launch-network": "sandboxes-launch-network",
    "sandboxes-launch-expiry": "sandboxes-launch-expiry",
    "sandboxes-launch-end": "sandboxes-launch-at-end",
    "sandboxes-launch-name": "sandboxes-launch-name",
    "sandboxes-launch-privileged": "sandboxes-launch-privileged",
    "sandboxes-detail-status": "sandboxes-detail-head",
    "sandboxes-detail-files": "sandboxes-detail-files",
    "sandboxes-detail-connect": "sandboxes-ssh",
    "sandboxes-detail-info": "sandboxes-detail-info",
    "sandboxes-detail-network": "sandboxes-network-detail",
    "sandboxes-detail-terminal": "sandboxes-terminal",
    "sandboxes-detail-ports": "sandboxes-ports",
    "sandboxes-detail-mcp": "sandboxes-detail-mcp",
    "sandboxes-detail-calls": "sandboxes-detail-calls",
    "sandboxes-mcp-address": "sandboxes-mcp-address",
    "sandboxes-mcp-add": "sandboxes-mcp-add",
    "sandboxes-mcp-servers": "sandboxes-mcp-servers",
    "sandboxes-mcp-tools": "sandboxes-mcp-tools",
    "sandboxes-mcp-outside": "sandboxes-mcp-outside",
    "sandboxes-triggers-cards": "sandboxes-trig-command-card",
    "sandboxes-triggers-command": "sandboxes-trig-command",
    "sandboxes-triggers-webhook": "sandboxes-trig-webhook",
    "sandboxes-triggers-linear": "sandboxes-trig-linear-head",
    "sandboxes-triggers-github": "sandboxes-trig-github",
    "sandboxes-triggers-delete": "sandboxes-trig-delete",
    "sandboxes-triggers-history": "sandboxes-trig-history",
    "sandboxes-schedules-form": "sandboxes-schedules-new-p",
    "sandboxes-schedules-run": "sandboxes-schedules-run-p",
    "sandboxes-setups-upload": "sandboxes-setups-upload",
    "sandboxes-setups-image": "sandboxes-setups-image",
    "sandboxes-setups-build": "sandboxes-setups-build",
    "sandboxes-setups-pull": "sandboxes-setups-pull",
    "sandboxes-setups-edit": "sandboxes-setups-edit",
    "sandboxes-setups-revisions": "sandboxes-setups-revisions",
  });
  for (const guide of seed) {
    const blockIds = new Set(guide.blocks.map(/** Collect each block ID in the seeded guide. */ (block) => block.id));
    for (const target of guide.targets ?? []) {
      if (absentOptionalTarget(target.key) || absentOptionalTaskTarget(target.key)) {
        expect(registeredKeys.has(target.key), target.key).toBe(false);
      } else {
        expect(registeredKeys.has(target.key), target.key).toBe(true);
        expect(DOCS_TARGETS.find(/** Match the registered target by key. */ (item) => item.key === target.key)?.slug).toBe(guide.slug);
      }
      if (target.block_id) expect(blockIds.has(target.block_id)).toBe(true);
    }
  }

  navigation.pathname = "/tasks/example";
  window.history.replaceState(null, "", "/tasks/example");
  const root = createRef<HTMLDivElement>();
  /** Render real TaskPageSection components and a reveal trigger. */
  function RealTaskSections() {
    const docs = useDocs();
    return (
      <div ref={root}>
        <button onClick={/** Reveal the Runs section. */ () => docs.showInApp("tasks-runs")}>Reveal runs</button>
        <button onClick={/** Reveal the list-only My tasks table from a detail page. */ () => docs.showInApp("tasks-table")}>Reveal task table</button>
        <TaskPageSection id="instruction" label="Instruction" root={root}>Instruction content</TaskPageSection>
        <TaskPageSection id="runs" label="Runs" root={root}>Runs content</TaskPageSection>
      </div>
    );
  }
  render(<DocsProvider><RealTaskSections /></DocsProvider>);
  fireEvent.click(screen.getByText("Reveal runs"));
  await waitFor(/** Wait for the real TaskPageSection to receive focus. */ () => expect(screen.getByRole("region", { name: "Runs" })).toHaveFocus());
  fireEvent.click(screen.getByText("Reveal task table"));
  expect(push).toHaveBeenCalledWith("/tasks?section=tasks");
});

it("gives every core settings section a target gated like the section itself", /** Hold the core DOCS_TARGETS to the core settings section registry. */ () => {
  for (const section of CORE_SETTINGS_SECTIONS) {
    const target = DOCS_TARGETS.find(/** Match the key the settings page derives. */ (item) => item.key === `settings-${section.id}`);
    expect(target, section.id).toBeDefined();
    expect(target && "audience" in target ? target.audience : "all", section.id).toBe(section.audience);
  }
  expect(docsTargetAccessible("settings-activity", { isAdmin: true })).toBe(false);
  expect(docsTargetAccessible("settings-activity", { isOwner: true })).toBe(true);
  expect(docsTargetAccessible("settings-plugins", {})).toBe(true);
  expect(docsTargetAccessible("settings-dataset-imports", { isAdmin: true })).toBe(true);
  expect(docsTargetAccessible("settings-dataset-imports", {})).toBe(false);
});

it("ignores the registry binding an installation's leftover Registry guide still holds", /** A guide imported before #1791 keeps its registry key, and the reader offers nothing for it. */ () => {
  for (const capabilities of [{}, { isAdmin: true, isOwner: true, canWrite: true }]) expect(docsTargetAccessible("registry", capabilities)).toBe(false);
  expect(docsRouteTarget("/registry")).toBeUndefined();
});

it("opens a collapsed details disclosure when revealing harnesses-integration and maps /harnesses/versions to harnesses-mine", /** Expand closed details targets on reveal and treat saved private versions as My harnesses hosts. */ async () => {
  expect(docsTargetHostsPath("harnesses-mine", "/harnesses/versions/v1")).toBe(true);
  expect(docsTargetHostsPath("harnesses-mine", "/harnesses/aider")).toBe(false);
  expect(docsTargetHostsPath("harnesses-source", "/harnesses/versions/v1")).toBe(false);
  expect(docsTargetHostsPath("harnesses-source", "/harnesses/aider")).toBe(true);
  expect(docsTargetHostsPath("harnesses-integration", "/harnesses/versions/v1")).toBe(false);
  expect(docsTargetHostsPath("harnesses-integration", "/harnesses/aider")).toBe(true);

  navigation.pathname = "/harnesses/aider";
  window.history.replaceState(null, "", "/harnesses/aider");
  /** Render the real SourceIntegration disclosure and a reveal button. */
  function HarnessIntegrationWorkspace() {
    const docs = useDocs();
    return (
      <div>
        <button onClick={/** Reveal the integration details disclosure. */ () => docs.showInApp("harnesses-integration")}>Reveal integration</button>
        <SourceIntegration onSelectRevision={/** This disclosure fixture has no harness revision. */ () => {}} />
      </div>
    );
  }
  render(<DocsProvider><HarnessIntegrationWorkspace /></DocsProvider>);
  const details = document.querySelector<HTMLDetailsElement>('[data-docs-target="harnesses-integration"]')!;
  expect(details.open).toBe(false);
  fireEvent.click(screen.getByText("Reveal integration"));
  await waitFor(/** Wait for the real SourceIntegration disclosure to open and receive focus. */ () => {
    expect(details.open).toBe(true);
    expect(details).toHaveFocus();
  });
});

/** Every checked-in guide with the passages it binds to app targets. */
function seededGuides() {
  // Naming the manifest and the folder `docs_seed/` by path lets the pre-push hook select this test for an edit to either.
  const manifest = resolve(process.cwd(), "../services/api/src/ge_api/docs_seed.json");
  const seedDir = resolve(process.cwd(), "../services/api/src/ge_api/docs_seed/");
  const paths = JSON.parse(readFileSync(manifest, "utf8")) as string[];
  return paths.map(/** Load one seeded guide. */ (entry) => JSON.parse(readFileSync(resolve(seedDir, "..", entry), "utf8")) as {
    slug: string;
    blocks: Array<{ id: string; type: string }>;
    targets?: Array<{ key: string; block_id: string | null }>;
  });
}

it("binds every registered documentation target in the guide its row names", /** Hold the registry to the seed from its own side, so a row cannot be left with no passage to open. */ () => {
  const bound = new Set(seededGuides().flatMap(/** List one guide's bindings. */ (guide) => (guide.targets ?? []).map(/** Pair the guide with a bound key. */ (target) => `${guide.slug}:${target.key}`)));
  for (const target of DOCS_TARGETS) expect(bound.has(`${target.slug}:${target.key}`), target.key).toBe(true);
});

it("registers the trial page, the custom benchmark tabs and each Analyze section the guides describe", /** Cover the targets of #1658 and the routes that host them. */ () => {
  const slugs = {
    "trial-transcript": "read-a-trial", "trial-grades": "read-a-trial", "trial-analyze": "read-a-trial",
    "custom-benchmark-tabs": "custom-benchmarks",
    "analyze-cost": "analyze", "analyze-time": "analyze", "analyze-outcome": "analyze", "analyze-reliability": "analyze",
    "analyze-significance": "analyze", "analyze-behaviour": "analyze", "analyze-judge": "analyze", "analyze-tasks": "analyze",
  };
  for (const [key, slug] of Object.entries(slugs)) expect(DOCS_TARGETS.find(/** Match the registered key. */ (row) => row.key === key)?.slug, key).toBe(slug);
  expect(docsTargetHostsPath("trial-grades", "/trials/t1")).toBe(true);
  expect(docsTargetHostsPath("trial-grades", "/tasks")).toBe(false);
  expect(docsTargetHostsPath("custom-benchmark-tabs", "/benchmarks/custom/b1")).toBe(true);
  expect(docsTargetHostsPath("custom-benchmark-tabs", "/benchmarks/custom")).toBe(false);
  expect(docsTargetHostsPath("custom-benchmark-tabs", "/benchmarks/b1")).toBe(false);
  expect(docsTargetHostsPath("analyze-cost", "/benchmarks/b1")).toBe(true);
  expect(docsTargetHostsPath("analyze-cost", "/benchmarks/custom/b1")).toBe(true);
});

/** Offer one reveal button for a target and show the notice its reveal leaves behind. */
function RevealTarget({ target }: { target: DocsTargetKey }) {
  const docs = useDocs();
  return <><button onClick={/** Reveal the target in the app. */ () => docs.showInApp(target)}>Reveal</button><span data-testid="app-notice">{docs.appNotice}</span></>;
}

for (const [key, fallback, detail, anchor, notice] of [
  ["tasks-build-agent", "/tasks", "/tasks", "Build with agent", "Look in My benchmarks. The builder plugin must be installed and allow you to start a conversation or read a saved one."],
  ["trial-grades", "/tasks", "/trials/t1", "Grades pane", "Open a trial from a run to see this section."],
  ["custom-benchmark-tabs", "/tasks", "/benchmarks/custom/b1", "Benchmark tabs", "Open one of your benchmarks under My benchmarks to see its tabs."],
] as const) {
  it(`keeps the ${key} reveal pending through its fallback route until the page mounts the anchor`, /** Keep the reveal pending while the anchor is absent. */ async () => {
    navigation.pathname = "/settings"; window.history.replaceState(null, "", "/settings");
    const view = render(<DocsProvider><RevealTarget target={key} /></DocsProvider>);
    fireEvent.click(screen.getByText("Reveal"));
    expect(push).toHaveBeenCalledWith(fallback);
    navigation.pathname = fallback; window.history.pushState(null, "", fallback);
    view.rerender(<DocsProvider><RevealTarget target={key} /></DocsProvider>);
    expect(screen.getByTestId("app-notice")).toHaveTextContent(notice);
    navigation.pathname = detail; window.history.pushState(null, "", detail);
    view.rerender(<DocsProvider><RevealTarget target={key} /><div data-docs-target={key} tabIndex={-1}>{anchor}</div></DocsProvider>);
    await waitFor(/** Wait for the anchor to receive focus. */ () => expect(screen.getByText(anchor)).toHaveFocus());
    expect(screen.getByTestId("app-notice")).toBeEmptyDOMElement();
  });

  it(`drops the ${key} reveal when the reader leaves for an unrelated page after its fallback`, /** Keeping the fallback must not make a reveal outlive an ordinary navigation. */ () => {
    navigation.pathname = "/settings"; window.history.replaceState(null, "", "/settings");
    const view = render(<DocsProvider><RevealTarget target={key} /></DocsProvider>);
    fireEvent.click(screen.getByText("Reveal"));
    navigation.pathname = fallback; window.history.pushState(null, "", fallback);
    view.rerender(<DocsProvider><RevealTarget target={key} /></DocsProvider>);
    navigation.pathname = "/campaigns"; window.history.pushState(null, "", "/campaigns");
    view.rerender(<DocsProvider><RevealTarget target={key} /></DocsProvider>);
    expect(screen.getByTestId("app-notice")).toBeEmptyDOMElement();
  });
}

it("hosts the Task search guide on its collection route", /** Check the host and its guide passage. */ () => {
  navigation.pathname = "/benchmarks/tasks";
  window.history.replaceState(null, "", navigation.pathname);
  render(<DocsProvider><Workspace /></DocsProvider>);
  expect(screen.getByTestId("context-target")).toHaveTextContent(/^benchmarks-tasks$/);
  expect(docsRouteTarget("/benchmarks")?.key).toBe("benchmarks");
  expect(docsRouteTarget("/benchmarks/b1")?.key).toBe("benchmarks");
  expect(docsTargetHostsPath("benchmarks-tasks", "/benchmarks/tasks")).toBe(true);
  expect(docsTargetHostsPath("benchmarks-tasks", "/benchmarks/b1")).toBe(false);
  expect(docsTargetHostsPath("benchmark-tabs", "/benchmarks/tasks")).toBe(false);
  const guide = seededGuides().find(/** Locate the Library guide. */ (row) => row.slug === "benchmarks");
  expect(guide?.targets).toContainEqual({ key: "benchmarks-tasks", block_id: "benchmarks-task-search" });
});

it("reveals the Task Search container inside the docs workspace", /** Focus the page after it mounts. */ async () => {
  navigation.pathname = "/benchmarks/tasks";
  window.history.replaceState(null, "", navigation.pathname);
  const view = render(<DocsProvider><DocsDock><RevealTarget target="benchmarks-tasks" /></DocsDock></DocsProvider>);
  fireEvent.click(screen.getByText("Reveal"));
  view.rerender(<DocsProvider><DocsDock><RevealTarget target="benchmarks-tasks" />
    <div data-docs-target="benchmarks-tasks" tabIndex={-1}>Task Search</div>
  </DocsDock></DocsProvider>);
  await waitFor(/** Wait for the mount observer. */ () => expect(screen.getByText("Task Search")).toHaveFocus(), { timeout: 300 });
});
