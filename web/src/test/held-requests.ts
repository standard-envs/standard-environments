import { act } from "@testing-library/react";
import { vi } from "vitest";

import { outsideAct } from "./events";

/** One request the page sent and the test has not answered yet. */
type Held = { url: string; signal?: AbortSignal | null; answer: (response: Response) => void };

/** Hold every fetch until the test answers it, recording each address in the order the page sent it. */
export function holdRequests() {
  const held: Held[] = [];
  const urls: string[] = [];
  const waiting = new Set<() => void>();
  vi.stubGlobal("fetch", vi.fn(/** Record the request, keep it open and tell each wait. */ (url: string, init?: RequestInit) => new Promise<Response>((resolve) => {
    urls.push(url);
    held.push({ url, signal: init?.signal, answer: resolve });
    for (const check of [...waiting]) check();
  })));
  /** Resolve once *ready* holds, checked now and as each request is sent. */
  const until = (ready: () => boolean) => outsideAct(new Promise<void>((resolve) => {
    /** Stop waiting once ready. */
    const check = () => {
      if (!ready()) return;
      waiting.delete(check);
      resolve();
    };
    waiting.add(check);
    check();
  }));
  /** Resolve once the page has sent *count* requests in all. */
  const sent = (count: number) => until(() => urls.length >= count);
  /** Answer the oldest open request whose address contains *part*, once the page has sent it. */
  const answer = async (part: string, response: Response) => {
    await until(() => held.some((request) => request.url.includes(part)));
    const [request] = held.splice(held.findIndex((open) => open.url.includes(part)), 1);
    await act(/** Let the page take the answer. */ async () => request!.answer(response));
  };
  /** The tree requests sent so far. */
  const trees = () => urls.filter((url) => url.includes("/tree"));
  /** The file requests sent so far. */
  const files = () => urls.filter((url) => url.includes("/file"));
  return { urls, held, sent, answer, trees, files };
}
