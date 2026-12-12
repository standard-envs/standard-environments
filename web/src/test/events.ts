import { getConfig } from "@testing-library/react";

/** Await *settled* outside `act`, as testing-library's own waits do, so the page's updates in between run as in a browser. */
export function outsideAct<T>(settled: Promise<T>): Promise<T> {
  return getConfig().asyncWrapper(() => settled) as Promise<T>;
}

/** Resolve with what *find* returns once it returns something, checked now and at each change to the document. */
export function appears<T>(find: () => T | null | undefined | false): Promise<T> {
  return outsideAct(new Promise<T>((resolve, reject) => {
    /** Settle on the first truthy answer, or on the error *find* threw. */
    const check = () => {
      try {
        const found = find();
        if (!found) return;
        observer.disconnect();
        resolve(found);
      } catch (error) {
        observer.disconnect();
        reject(error);
      }
    };
    const observer = new MutationObserver(check);
    observer.observe(document.body, { childList: true, subtree: true, characterData: true, attributes: true });
    check();
  }));
}
