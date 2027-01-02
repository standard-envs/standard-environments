/* jsdom measures nothing, so React Flow needs these to place nodes and draw edges in a test. */

/** Reports every observed element's size once. */
class MeasuringResizeObserver implements ResizeObserver {
  /** Keep who to tell. */
  constructor(private readonly callback: ResizeObserverCallback) {}
  /** Report the target once, after the mount, as a browser does; React Flow drops a size it gets before that. */
  observe(target: Element) { queueMicrotask(() => this.callback([{ target } as ResizeObserverEntry], this)); }
  /** Nothing is watched after the one report. */
  unobserve() {}
  /** Nothing is watched after the one report. */
  disconnect() {}
}

/** A transform with no zoom. */
class IdentityMatrix {
  readonly m22 = 1;
}

/** Give every element a size and React Flow its browser APIs for this test file. */
export function installReactFlowDom(): void {
  globalThis.ResizeObserver = MeasuringResizeObserver;
  globalThis.DOMMatrixReadOnly = IdentityMatrix as unknown as typeof DOMMatrixReadOnly;
  Object.defineProperties(HTMLElement.prototype, {
    offsetHeight: { configurable: true, get: () => 120 },
    offsetWidth: { configurable: true, get: () => 254 },
  });
  Object.assign(SVGElement.prototype, { getBBox: () => ({ x: 0, y: 0, width: 0, height: 0 }) });
}
