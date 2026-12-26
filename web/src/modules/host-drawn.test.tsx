import { act, render, screen, waitFor } from "@testing-library/react";
import { createElement, type ReactNode } from "react";
import { describe, expect, it, vi } from "vitest";

import { ModuleHost } from "./host";
import type { LayoutConfig, ModuleCapabilities } from "./types";

const gates = vi.hoisted(() => ({
  ok: Promise.withResolvers<{ default: () => ReactNode }>(),
  stackOne: Promise.withResolvers<{ default: () => ReactNode }>(),
  stackTwo: Promise.withResolvers<{ default: () => ReactNode }>(),
  swapA: Promise.withResolvers<{ default: () => ReactNode }>(),
  swapB: Promise.withResolvers<{ default: () => ReactNode }>(),
  fail: Promise.withResolvers<{ default: () => ReactNode }>(),
}));

vi.mock("./registry", async () => {
  const { lazy } = await import("react");
  const { z } = await import("zod");

  /** Build a manifest for one test module. */
  const manifest = (id: string, load: () => Promise<{ default: () => ReactNode }>, requires: string[] = []) => ({
    id,
    name: id,
    description: "test module",
    version: "1.0.0",
    configSchema: z.object({}),
    requires,
    writes: [],
    load,
  });

  return {
    MODULE_REGISTRY: {
      "pending-ok": manifest("pending-ok", () => gates.ok.promise),
      "stack-one": manifest("stack-one", () => gates.stackOne.promise),
      "stack-two": manifest("stack-two", () => gates.stackTwo.promise),
      "swap-a": manifest("swap-a", () => gates.swapA.promise),
      "swap-b": manifest("swap-b", () => gates.swapB.promise),
      "pending-fail": manifest("pending-fail", () => gates.fail.promise),
      "needs-transcript": manifest("needs-transcript", () => gates.ok.promise, ["transcript"]),
    },
    MODULE_COMPONENTS: {
      "pending-ok": lazy(() => gates.ok.promise),
      "stack-one": lazy(() => gates.stackOne.promise),
      "stack-two": lazy(() => gates.stackTwo.promise),
      "swap-a": lazy(() => gates.swapA.promise),
      "swap-b": lazy(() => gates.swapB.promise),
      "pending-fail": lazy(() => gates.fail.promise),
    },
  };
});

const CAPS: ModuleCapabilities = { canWrite: false, canReview: false, isAdmin: false, isOwner: false };

/** A stack layout showing one test module instance. */
function layout(moduleId: string): LayoutConfig {
  return { id: "test", name: "Test", slots: { main: { presentation: "stack", instances: [{ instanceId: "one", moduleId, config: {} }] } } };
}

describe("ModuleHost module drawn signal", () => {
  it("calls onModuleDrawn only after the lazy module has rendered", async () => {
    const onDrawn = vi.fn();
    render(
      <ModuleHost layout={layout("pending-ok")} slot="main" resources={{}} actions={{}} capabilities={CAPS} onModuleDrawn={onDrawn} />,
    );
    expect(screen.getByText("loading module…")).toBeInTheDocument();
    expect(onDrawn).not.toHaveBeenCalled();

    await act(async () => {
      gates.ok.resolve({ default: () => createElement("p", null, "drawn module") });
    });
    expect(await screen.findByText("drawn module")).toBeInTheDocument();
    expect(onDrawn).toHaveBeenCalledTimes(1);
  });

  it("calls onModuleDrawn when a failed module chunk draws its error card", async () => {
    const errorSpy = vi.spyOn(console, "error").mockImplementation(() => {});
    const onDrawn = vi.fn();
    render(
      <ModuleHost layout={layout("pending-fail")} slot="main" resources={{}} actions={{}} capabilities={CAPS} onModuleDrawn={onDrawn} />,
    );
    await act(async () => {
      gates.fail.reject(new Error("chunk failed"));
    });
    expect(await screen.findByText('Module "pending-fail" crashed')).toBeInTheDocument();
    await waitFor(() => expect(onDrawn).toHaveBeenCalledTimes(1));
    errorSpy.mockRestore();
  });

  it("calls onModuleDrawn when a module early-returns its missing-resource error card", async () => {
    const onDrawn = vi.fn();
    render(
      <ModuleHost layout={layout("needs-transcript")} slot="main" resources={{}} actions={{}} capabilities={CAPS} onModuleDrawn={onDrawn} />,
    );
    expect(await screen.findByText('Unsatisfied data requirement in "needs-transcript"')).toBeInTheDocument();
    expect(onDrawn).toHaveBeenCalledTimes(1);
  });

  it("calls onModuleDrawn when missingResourceFallback draws", async () => {
    const onDrawn = vi.fn();
    render(
      <ModuleHost
        layout={layout("needs-transcript")}
        slot="main"
        resources={{}}
        actions={{}}
        capabilities={CAPS}
        onModuleDrawn={onDrawn}
        missingResourceFallback={() => createElement("p", null, "missing resource fallback")}
      />,
    );
    expect(await screen.findByText("missing resource fallback")).toBeInTheDocument();
    expect(onDrawn).toHaveBeenCalledTimes(1);
  });

  it("calls onModuleDrawn only after every stacked module has drawn", async () => {
    const onDrawn = vi.fn();
    const stacked: LayoutConfig = {
      id: "stack-two",
      name: "Stack two",
      slots: {
        main: {
          presentation: "stack",
          instances: [
            { instanceId: "one", moduleId: "stack-one", config: {} },
            { instanceId: "two", moduleId: "stack-two", config: {} },
          ],
        },
      },
    };
    render(<ModuleHost layout={stacked} slot="main" resources={{}} actions={{}} capabilities={CAPS} onModuleDrawn={onDrawn} />);
    await act(async () => {
      gates.stackOne.resolve({ default: () => createElement("p", null, "first drawn") });
    });
    expect(await screen.findByText("first drawn")).toBeInTheDocument();
    expect(onDrawn).not.toHaveBeenCalled();
    await act(async () => {
      gates.stackTwo.resolve({ default: () => createElement("p", null, "second drawn") });
    });
    expect(await screen.findByText("second drawn")).toBeInTheDocument();
    expect(onDrawn).toHaveBeenCalledTimes(1);
  });

  it("resets drawn state when the layout changes to another module", async () => {
    const firstDrawn = vi.fn();
    const secondDrawn = vi.fn();
    const layoutFor = (id: string, moduleId: string): LayoutConfig => ({
      id,
      name: id,
      slots: { main: { presentation: "stack", instances: [{ instanceId: "one", moduleId, config: {} }] } },
    });
    const { rerender } = render(
      <ModuleHost layout={layoutFor("first", "swap-a")} slot="main" resources={{}} actions={{}} capabilities={CAPS} onModuleDrawn={firstDrawn} />,
    );
    await act(async () => {
      gates.swapA.resolve({ default: () => createElement("p", null, "first module") });
    });
    expect(await screen.findByText("first module")).toBeInTheDocument();
    expect(firstDrawn).toHaveBeenCalledTimes(1);
    rerender(
      <ModuleHost layout={layoutFor("second", "swap-b")} slot="main" resources={{}} actions={{}} capabilities={CAPS} onModuleDrawn={secondDrawn} />,
    );
    expect(screen.getByText("loading module…")).toBeInTheDocument();
    expect(secondDrawn).not.toHaveBeenCalled();
    await act(async () => {
      gates.swapB.resolve({ default: () => createElement("p", null, "second module") });
    });
    expect(await screen.findByText("second module")).toBeInTheDocument();
    await waitFor(() => expect(secondDrawn).toHaveBeenCalledTimes(1));
  });

  it("calls onModuleDrawn when the slot is missing", async () => {
    const onDrawn = vi.fn();
    render(
      <ModuleHost
        layout={{ id: "empty", name: "Empty", slots: {} }}
        slot="main"
        resources={{}}
        actions={{}}
        capabilities={CAPS}
        onModuleDrawn={onDrawn}
      />,
    );
    expect(await screen.findByText("Empty slot")).toBeInTheDocument();
    await waitFor(() => expect(onDrawn).toHaveBeenCalledTimes(1));
  });

  it("calls onModuleDrawn when an additional tab is the initial tab", async () => {
    const onDrawn = vi.fn();
    const tabs: LayoutConfig = {
      id: "tabs",
      name: "Tabs",
      slots: { main: { presentation: "tabs", instances: [{ instanceId: "one", moduleId: "pending-ok", config: {} }] } },
    };
    render(
      <ModuleHost
        layout={tabs}
        slot="main"
        initialTabId="extra"
        additionalTabs={[{ id: "extra", title: "Extra", content: createElement("p", null, "extra tab content") }]}
        resources={{}}
        actions={{}}
        capabilities={CAPS}
        onModuleDrawn={onDrawn}
      />,
    );
    expect(await screen.findByText("extra tab content")).toBeInTheDocument();
    expect(onDrawn).toHaveBeenCalledTimes(1);
  });
});
