import { afterEach, expect, it, vi } from "vitest";

import { toEnd } from "./follow-end";

afterEach(() => {
  vi.restoreAllMocks();
  Reflect.deleteProperty(document, "scrollingElement");
});

it("measures the document's box from the window's top, however far the document has scrolled", () => {
  const box = document.documentElement;
  Object.defineProperty(document, "scrollingElement", { configurable: true, value: box });
  vi.spyOn(box, "clientHeight", "get").mockReturnValue(400);
  vi.spyOn(box, "scrollHeight", "get").mockReturnValue(2000);
  vi.spyOn(box, "getBoundingClientRect").mockReturnValue({ top: -200 } as DOMRect);
  box.scrollTop = 200;
  const end = document.createElement("div");
  vi.spyOn(end, "getBoundingClientRect").mockReturnValue({ bottom: 700 } as DOMRect);

  toEnd(box, { current: Infinity }, end);

  expect(box.scrollTop).toBe(500);
});
