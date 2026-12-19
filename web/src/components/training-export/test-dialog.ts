import { vi } from "vitest";

/** Supply jsdom's missing modal methods on the next dialog only. */
export function installTestDialog() {
  const create = document.createElement.bind(document);
  const spy = vi.spyOn(document, "createElement").mockImplementation((tag, options) => {
    const element = create(tag, options);
    if (element instanceof HTMLDialogElement) {
      spy.mockRestore();
      if (typeof element.showModal !== "function") {
        element.showModal = () => { element.open = true; };
        element.close = () => { element.open = false; };
      }
    }
    return element;
  });
  return () => { spy.mockRestore(); };
}
