import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import type { ReactNode } from "react";
import { vi } from "vitest";

import { LiveEventsProvider } from "./live-events";

/** A fake EventSource the test drives by hand. */
export class FakeSource {
  static instances: FakeSource[] = [];
  static readonly CLOSED = 2;
  readonly url: string;
  readyState = 1;
  closed = false;
  onmessage: ((event: MessageEvent<string>) => void) | null = null;
  onerror: (() => void) | null = null;
  private readonly listeners = new Map<string, Array<(event: MessageEvent<string>) => void>>();
  /** Record the URL the page opened. */
  constructor(url: string) {
    this.url = url;
    FakeSource.instances.push(this);
  }
  /** Keep a named-event listener. */
  addEventListener(name: string, listener: (event: MessageEvent<string>) => void) {
    this.listeners.set(name, [...(this.listeners.get(name) ?? []), listener]);
  }
  /** Fire a named server event; `ready` lists every asked subject unless `data` says otherwise. */
  emit(name: string, data = name === "ready" ? JSON.stringify(new URL(this.url, "http://localhost").searchParams.getAll("s")) : "{}") {
    for (const listener of this.listeners.get(name) ?? []) listener({ data } as MessageEvent<string>);
  }
  /** Deliver one batch of changed subjects. */
  changed(subjects: string[]) {
    this.onmessage?.({ data: JSON.stringify(subjects) } as MessageEvent<string>);
  }
  /** Close as EventSource does. */
  close() {
    this.closed = true;
    this.readyState = FakeSource.CLOSED;
  }
}

/** Replace the browser's EventSource with `FakeSource` for one test. */
export function installFakeEventSource(): void {
  FakeSource.instances = [];
  vi.stubGlobal("EventSource", FakeSource);
}

/** The query client and the tab's live stream around `children`, as the app mounts them. */
export function LiveQueryProvider({ client, children }: { client: QueryClient; children: ReactNode }) {
  return <QueryClientProvider client={client}><LiveEventsProvider>{children}</LiveEventsProvider></QueryClientProvider>;
}

/** A query client (a fresh one unless given) and a wrapper that mounts the tab's live stream around a hook. */
export function liveWrapper(client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity } } })) {
  /** Mount the query client and the tab's live stream around `children`. */
  const Wrapper = ({ children }: { children: ReactNode }) => <LiveQueryProvider client={client}>{children}</LiveQueryProvider>;
  return { client, Wrapper };
}

/** The subjects the newest open stream asked for. */
export function streamSubjects(): string[] {
  const stream = FakeSource.instances.filter((source) => !source.closed).at(-1);
  return stream ? new URL(stream.url, "http://localhost").searchParams.getAll("s") : [];
}

/** The newest stream the page still holds open. */
function newestStream(): FakeSource {
  const stream = FakeSource.instances.filter((source) => !source.closed).at(-1);
  if (!stream) throw new Error("No live stream is open.");
  return stream;
}

/** Say the server now listens for the listed subjects, or echo the stream's request. */
export function markReady(subjects?: string[]): void {
  newestStream().emit("ready", subjects === undefined ? undefined : JSON.stringify(subjects));
}

/** Deliver one change frame on the newest stream. */
export function emitChange(subjects: string[]): void {
  newestStream().changed(subjects);
}
