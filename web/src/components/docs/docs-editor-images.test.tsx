import { BlockNoteEditor } from "@blocknote/core";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { DocsBlocks, docsImageUrl } from "./docs-blocks";
import { docsEditorSchema } from "./docs-editor-schema";

it("loads three editor images through the shared admission limit", /** Exercise BlockNote image nodes against two active image reads. */ async () => {
  const src = Object.getOwnPropertyDescriptor(HTMLImageElement.prototype, "src")!;
  let active = 0;
  const admitted: HTMLImageElement[] = [];
  const denied: HTMLImageElement[] = [];
  Object.defineProperty(HTMLImageElement.prototype, "src", { configurable: true, get: src.get, set(value: string) {
    src.set!.call(this, value);
    if (!value.includes("/docs/images/")) return;
    if (active >= 2) { denied.push(this); queueMicrotask(/** Simulate the API rejecting the third concurrent read. */ () => this.dispatchEvent(new Event("error"))); }
    else { active += 1; admitted.push(this); }
  } });
  const host = document.createElement("div"); document.body.append(host);
  const editor = BlockNoteEditor.create({ schema: docsEditorSchema, initialContent: ["a", "b", "c"].map(/** Create a distinct persisted image block. */ (id) => ({ type: "image" as const, props: { url: `/api/ge/docs/images/${id.repeat(64)}`, name: id } })), resolveFileUrl: /** Resolve the same URL used by the visual editor. */ async (url) => docsImageUrl(url) ?? "" });
  try {
    editor.mount(host);
    await waitFor(/** Wait for the first two admitted image nodes. */ () => expect(admitted.length).toBe(2));
    expect(denied).toHaveLength(0);
    active -= 1; admitted[0].dispatchEvent(new Event("load"));
    await waitFor(/** Wait for the queued image after a slot is released. */ () => expect(admitted.length).toBe(3));
    expect(denied).toHaveLength(0);
  } finally { editor.unmount(); host.remove(); Object.defineProperty(HTMLImageElement.prototype, "src", src); }
});
it("does not start an admitted image after immediate editor unmount", /** Prevent a settled resolver from loading into a detached node. */ async () => {
  const descriptor = Object.getOwnPropertyDescriptor(HTMLImageElement.prototype, "src")!;
  const assigned = vi.fn();
  Object.defineProperty(HTMLImageElement.prototype, "src", { configurable: true, get: descriptor.get, set(value: string) { assigned(value); descriptor.set!.call(this, value); } });
  const host = document.createElement("div"); document.body.append(host);
  const editor = BlockNoteEditor.create({ schema: docsEditorSchema, initialContent: [{ type: "image", props: { url: `/docs/images/${"a".repeat(64)}`, name: "Example" } }], resolveFileUrl: /** Match the visual editor resolver. */ async (url) => docsImageUrl(url) ?? "" });
  try {
    editor.mount(host); editor.unmount(); host.remove();
    await Promise.resolve(); await Promise.resolve();
    expect(assigned).not.toHaveBeenCalled();
  } finally { Object.defineProperty(HTMLImageElement.prototype, "src", descriptor); }
});

it("shares image admission between the reader and BlockNote", /** Reader and editor consume the same two slots. */ async () => {
  const reader = render(<DocsBlocks blocks={[{ id: "reader", type: "image", props: { url: `/docs/images/${"d".repeat(64)}`, name: "Reader image" } }]} />);
  const readerImage = await screen.findByAltText("Reader image");
  const host = document.createElement("div"); document.body.append(host);
  const editor = BlockNoteEditor.create({ schema: docsEditorSchema, initialContent: ["a", "b"].map(/** Create distinct editor images. */ (id) => ({ type: "image" as const, props: { url: `/docs/images/${id.repeat(64)}`, name: id } })), resolveFileUrl: /** Match the visual editor resolver. */ async (url) => docsImageUrl(url) ?? "" });
  try {
    editor.mount(host);
    await waitFor(/** Wait for the first admitted editor image. */ () => expect(host.querySelectorAll("img[src]" )).toHaveLength(1));
    fireEvent.load(readerImage);
    await waitFor(/** Admit the second editor image after the reader finishes. */ () => expect(host.querySelectorAll("img[src]" )).toHaveLength(2));
  } finally { editor.unmount(); host.remove(); reader.unmount(); }
});

it("releases active and queued editor image slots on unmount", /** Closing the editor must not block later reader images. */ async () => {
  const host = document.createElement("div"); document.body.append(host);
  const editor = BlockNoteEditor.create({ schema: docsEditorSchema, initialContent: ["a", "b", "c"].map(/** Create enough editor images to fill the queue. */ (id) => ({ type: "image" as const, props: { url: `/docs/images/${id.repeat(64)}`, name: id } })), resolveFileUrl: /** Match the visual editor resolver. */ async (url) => docsImageUrl(url) ?? "" });
  editor.mount(host);
  await waitFor(/** Wait for both initial image slots. */ () => expect(host.querySelectorAll("img[src]")).toHaveLength(2));
  editor.unmount(); host.remove();
  const reader = render(<DocsBlocks blocks={[{ id: "one", type: "image", props: { url: `/docs/images/${"d".repeat(64)}`, name: "One" } }, { id: "two", type: "image", props: { url: `/docs/images/${"e".repeat(64)}`, name: "Two" } }]} />);
  try { expect(await screen.findAllByRole("img")).toHaveLength(2); }
  finally { reader.unmount(); }
});

it("retains BlockNote image resize behavior", /** Keep the native image resize controls functional. */ async () => {
  const host = document.createElement("div"); document.body.append(host);
  const editor = BlockNoteEditor.create({ schema: docsEditorSchema, initialContent: [{ id: "image-id", type: "image", props: { url: `/docs/images/${"a".repeat(64)}`, name: "Example" } }], resolveFileUrl: /** Match the visual editor resolver. */ async (url) => docsImageUrl(url) ?? "" });
  try {
    editor.mount(host);
    await waitFor(/** Wait until the native image is mounted. */ () => expect(host.querySelector("img[src]")).not.toBeNull());
    const handles = host.querySelectorAll(".bn-resize-handle");
    expect(handles).toHaveLength(2);
    const wrapper = handles[1].closest(".bn-file-block-content-wrapper")!;
    Object.defineProperty(wrapper, "clientWidth", { configurable: true, value: 120 });
    fireEvent.mouseDown(handles[1], { clientX: 100 });
    fireEvent.mouseMove(window, { clientX: 160 });
    fireEvent.mouseUp(handles[1]);
    const changed = editor.getBlock("image-id");
    expect(changed?.type).toBe("image");
    if (changed?.type !== "image") throw new Error("Expected the image block");
    expect(changed.props.previewWidth).toBe(180);
  } finally { editor.unmount(); host.remove(); }
});

it("does not reserve a slot for an image with its preview disabled", /** File-only blocks should not consume image admission. */ async () => {
  const host = document.createElement("div"); document.body.append(host);
  const editor = BlockNoteEditor.create({ schema: docsEditorSchema, initialContent: ["a", "b", "c"].map(/** Create images that display only their file names. */ (id) => ({ type: "image" as const, props: { url: `/docs/images/${id.repeat(64)}`, name: id, showPreview: false } })), resolveFileUrl: /** Match the visual editor resolver. */ async (url) => docsImageUrl(url) ?? "" });
  try {
    editor.mount(host);
    const reader = render(<DocsBlocks blocks={[{ id: "visible", type: "image", props: { url: `/docs/images/${"d".repeat(64)}`, name: "Visible" } }]} />);
    try { expect(await screen.findByAltText("Visible")).toBeInTheDocument(); }
    finally { reader.unmount(); }
  } finally { editor.unmount(); host.remove(); }
});

it.each(["image", "video"] as const)("keeps a saved %s's hidden preview through an edit", /** A page saved with the preview off stays that way. */ (type) => {
  const host = document.createElement("div"); document.body.append(host);
  const editor = BlockNoteEditor.create({ schema: docsEditorSchema, initialContent: [{ id: "media", type, props: { url: `/docs/${type}s/${"a".repeat(64)}`, name: "Clip", showPreview: false } }] });
  try {
    editor.mount(host);
    editor.updateBlock("media", { type, props: { caption: "Edited" } });
    expect(editor.getBlock("media")?.props).toMatchObject({ caption: "Edited", showPreview: false });
    expect(host.querySelector("img, video")).toBeNull();
    expect(host).toHaveTextContent("Clip");
  } finally { editor.unmount(); host.remove(); }
});

it("retries editor image errors finitely and allows a manual retry", /** Keep retry behavior aligned with the reader. */ async () => {
  const host = document.createElement("div"); document.body.append(host);
  const editor = BlockNoteEditor.create({ schema: docsEditorSchema, initialContent: [{ type: "image", props: { url: `/docs/images/${"a".repeat(64)}`, name: "Example" } }], resolveFileUrl: /** Match the visual editor resolver. */ async (url) => docsImageUrl(url) ?? "" });
  try {
    editor.mount(host);
    await waitFor(/** Wait for the native image to start. */ () => expect(host.querySelector("img[src]")).not.toBeNull());
    const element = host.querySelector("img")!;
    vi.useFakeTimers(); vi.spyOn(Math, "random").mockReturnValue(0);
    for (const delay of [1000, 2000, 4000]) {
      fireEvent.error(element);
      act(/** Advance only the failure-triggered backoff. */ () => vi.advanceTimersByTime(delay));
    }
    fireEvent.error(element);
    const retry = host.querySelector("button")!;
    expect(retry).toHaveTextContent("Retry Example");
    expect(retry).not.toHaveAttribute("hidden");
    fireEvent.click(retry);
    expect(new URL(element.src).searchParams.has("docsRetry")).toBe(true);
    expect(retry).toHaveAttribute("hidden");
  } finally { editor.unmount(); host.remove(); }
});

afterEach(/** Restore spies and timers after each renderer probe. */ () => { vi.useRealTimers(); vi.restoreAllMocks(); });
