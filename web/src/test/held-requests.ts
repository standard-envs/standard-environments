import { act, waitFor } from "@testing-library/react";
import { expect, vi } from "vitest";

/** One request the page sent and the test has not answered yet. */
type Held = { url: string; signal?: AbortSignal | null; answer: (response: Response) => void };

/** Hold every fetch until the test answers it, recording each address in the order the page sent it. */
export function holdRequests() {
  const held: Held[] = [];
  const urls: string[] = [];
  vi.stubGlobal("fetch", vi.fn(/** Record the request and keep it open. */ (url: string, init?: RequestInit) => new Promise<Response>((resolve) => {
    urls.push(url);
    held.push({ url, signal: init?.signal, answer: resolve });
  })));
  /** Answer the oldest open request whose address contains *part*, once the page has sent it. */
  const answer = async (part: string, response: Response) => {
    await waitFor(/** Wait for the page to send it. */ () => expect(held.some((request) => request.url.includes(part))).toBe(true));
    const [request] = held.splice(held.findIndex((open) => open.url.includes(part)), 1);
    await act(/** Let the page take the answer. */ async () => request!.answer(response));
  };
  /** The tree requests sent so far. */
  const trees = () => urls.filter((url) => url.includes("/tree"));
  /** The file requests sent so far. */
  const files = () => urls.filter((url) => url.includes("/file"));
  return { urls, held, answer, trees, files };
}
