// Element helpers the public Benchmarks page's results and its Analysis section share.

/** An element with a class and children, text going in as text. */
export function el<K extends keyof HTMLElementTagNameMap>(doc: Document, tag: K, className: string, ...children: (Node | string)[]): HTMLElementTagNameMap[K] {
  const node = doc.createElement(tag);
  if (className) node.className = className;
  node.append(...children);
  return node;
}

/** A small button with a click action. */
export function button(doc: Document, className: string, label: string, onClick: () => void): HTMLButtonElement {
  const node = el(doc, "button", className, label);
  node.type = "button";
  node.addEventListener("click", onClick);
  return node;
}

/** Replace *frame*'s contents, keeping each inner frame's scroll and focus by its `data-scroll` key and returning
 *  keyboard focus to the control with the same `data-focus`, or to the enabled one beside it. */
export function redraw(frame: HTMLElement, ...children: Node[]): void {
  const active = frame.ownerDocument.activeElement as HTMLElement | null;
  const key = active?.dataset?.focus;
  const focusedFrame = frame.contains(active) ? active?.dataset?.scroll : undefined;
  /** An inner frame's `data-scroll` key with its scroll offsets, to put back after the redraw. */
  const scrollOf = (inner: HTMLElement) => [inner.dataset.scroll, [inner.scrollLeft, inner.scrollTop]] as const;
  const scrolled = new Map([...frame.querySelectorAll<HTMLElement>("[data-scroll]")].map(scrollOf));
  frame.replaceChildren(...children);
  for (const inner of frame.querySelectorAll<HTMLElement>("[data-scroll]")) {
    const offsets = scrolled.get(inner.dataset.scroll);
    if (offsets) [inner.scrollLeft, inner.scrollTop] = offsets;
    if (inner.dataset.scroll === focusedFrame) inner.focus({ preventScroll: true });
  }
  const control = key ? frame.querySelector<HTMLButtonElement>(`[data-focus="${key}"]`) : null;
  const beside = [...(control?.parentElement?.querySelectorAll("button") ?? [])].find(sibling => !sibling.disabled);
  (control?.disabled ? beside : control)?.focus();
}
