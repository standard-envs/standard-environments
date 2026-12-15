import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { emitChange, installFakeEventSource, liveWrapper, markReady, streamSubjects } from "@/lib/live-events.test-support";

import { ApiKeyRunCalls } from "./api-key-run-calls";

/** One wire record matching `GatewayCallRecordRead` from `/settings/gateway-calls/records`. */
function wireRecord(overrides: Record<string, unknown> = {}) {
  return {
    call_id: "call-1",
    key_kind: "se",
    se_key_prefix: "one",
    job_id: null,
    trial_id: null,
    saved_key: "anthro_main",
    session: "sess-1",
    agent: null,
    parent_agent: null,
    trace_id: "tr-1",
    traceparent: null,
    model: "claude-sonnet-5-5",
    provider: "anthropic",
    status: "success",
    error_code: null,
    started_at: "2026-12-15T01:00:00Z",
    first_token_at: "2026-12-15T01:00:00.250Z",
    ended_at: "2026-12-15T01:00:01.500Z",
    duration_ms: 1500,
    prompt_tokens: 1200,
    completion_tokens: 340,
    cache_read_tokens: 800,
    cache_write_tokens: 50,
    cost_usd: 0.0042,
    size_bytes: 2048,
    created_at: "2026-12-15T01:00:02Z",
    ...overrides,
  };
}

/** One wire page matching `GatewayCallRecordPage`. */
function wirePage(items: ReturnType<typeof wireRecord>[], nextCursor: string | null = null) {
  return Response.json({ items, limit: 50, next_cursor: nextCursor });
}

afterEach(() => { vi.unstubAllGlobals(); });

it("loads a run's calls in order, updates on gateway_calls live wakes, and pages via next_cursor", async () => {
  installFakeEventSource();
  let pageOneItems = [
    wireRecord({ call_id: "c1", model: "claude-sonnet-5-5", status: "success", cost_usd: 0.0042, duration_ms: 1500 }),
    wireRecord({
      call_id: "c2", model: "gpt-6.1", status: "failure", error_code: "429",
      first_token_at: null, duration_ms: null, prompt_tokens: null, completion_tokens: null,
      cache_read_tokens: null, cache_write_tokens: null, cost_usd: null,
    }),
  ];
  const fetchMock = vi.fn(async (input: string | URL | Request) => {
    const url = new URL(String(input), "http://localhost");
    if (url.searchParams.get("cursor") === "cur-2") {
      return wirePage([wireRecord({ call_id: "c3", model: "gemini-4", status: "client_disconnected", duration_ms: 450, cost_usd: 0.015 })]);
    }
    return wirePage(pageOneItems, pageOneItems.length > 0 ? "cur-2" : null);
  });
  vi.stubGlobal("fetch", fetchMock);
  const { Wrapper } = liveWrapper();

  render(<ApiKeyRunCalls userId="alice" prefix="one" runId="run-abc" />, { wrapper: Wrapper });

  await waitFor(() => expect(screen.getByText("claude-sonnet-5-5")).toBeInTheDocument());
  const firstUrl = new URL(String(fetchMock.mock.calls[0][0]), "http://localhost");
  expect(firstUrl.pathname).toMatch(/\/settings\/gateway-calls\/records$/);
  expect(firstUrl.searchParams.get("se_key_prefix")).toBe("one");
  expect(firstUrl.searchParams.get("run_summary_id")).toBe("run-abc");
  expect(firstUrl.searchParams.get("order")).toBe("asc");
  expect(firstUrl.searchParams.get("limit")).toBe("50");
  await waitFor(() => expect(streamSubjects()).toEqual(["gateway_call_deletion:alice", "gateway_calls:alice"]));

  const bodyRows = screen.getAllByRole("row").slice(1);
  expect(bodyRows).toHaveLength(2);
  expect(screen.queryByRole("columnheader", { name: "#" })).not.toBeInTheDocument();
  expect(within(bodyRows[0]).getByText("claude-sonnet-5-5")).toBeInTheDocument();
  expect(within(bodyRows[0]).getByText("success")).toHaveClass("text-ok");
  expect(within(bodyRows[0]).getByText("1,200")).toBeInTheDocument();
  expect(within(bodyRows[0]).getByText("340")).toBeInTheDocument();
  expect(within(bodyRows[0]).getByText("800")).toBeInTheDocument();
  expect(within(bodyRows[0]).getByText("50")).toBeInTheDocument();
  expect(within(bodyRows[0]).getByText("$0.0042")).toBeInTheDocument();
  expect(within(bodyRows[0]).getByText("250ms")).toBeInTheDocument();
  expect(within(bodyRows[0]).getByText("1.5s")).toBeInTheDocument();

  expect(within(bodyRows[1]).getByText("gpt-6.1")).toBeInTheDocument();
  expect(within(bodyRows[1]).getByText("failure (429)")).toHaveClass("text-err");
  expect(screen.queryByText(/subscription/i)).not.toBeInTheDocument();
  expect(screen.queryByText(/prompt|reply|tool|body|bodies/i)).not.toBeInTheDocument();

  // Live wake appends newly recorded call without polling.
  act(() => markReady());
  await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));
  pageOneItems = [
    ...pageOneItems,
    wireRecord({ call_id: "c2b", model: "claude-opus-5-5", status: "success" }),
  ];
  act(() => emitChange(["gateway_calls:alice"]));
  await waitFor(() => expect(screen.getByText("claude-opus-5-5")).toBeInTheDocument());

  // Cursor pagination appends the next page in order.
  fireEvent.click(screen.getByRole("button", { name: "Load more calls" }));
  await waitFor(() => expect(screen.getByText("gemini-4")).toBeInTheDocument());
  const modelsAfterPageTwo = screen.getAllByRole("row").slice(1).map((row) => within(row).getAllByRole("cell")[0].textContent);
  expect(modelsAfterPageTwo).toEqual(["claude-sonnet-5-5", "gpt-6.1", "claude-opus-5-5", "gemini-4"]);
  expect(screen.getByText("client_disconnected")).toHaveClass("text-warn");
  // Deletion cutoff wake immediately clears rows before worker cleanup runs.
  pageOneItems = [];
  act(() => emitChange(["gateway_call_deletion:alice"]));
  await waitFor(() => expect(screen.getByText("No calls recorded.")).toBeInTheDocument());
});

it("keeps loaded calls and allows retrying when loading the next page fails", async () => {
  installFakeEventSource();
  let nextPageAttempt = 0;
  const fetchMock = vi.fn(async (input: string | URL | Request) => {
    const url = new URL(String(input), "http://localhost");
    if (url.searchParams.get("cursor") === "cur-2") {
      nextPageAttempt += 1;
      if (nextPageAttempt === 1) return Response.json({ detail: "temporary timeout" }, { status: 503 });
      return wirePage([wireRecord({ call_id: "c2", model: "gemini-4" })], null);
    }
    return wirePage([wireRecord({ call_id: "c1", model: "claude-sonnet-5-5" })], "cur-2");
  });
  vi.stubGlobal("fetch", fetchMock);
  const { Wrapper } = liveWrapper();

  render(<ApiKeyRunCalls userId="alice" prefix="one" runId="run-retry" />, { wrapper: Wrapper });
  await waitFor(() => expect(screen.getByText("claude-sonnet-5-5")).toBeInTheDocument());

  fireEvent.click(screen.getByRole("button", { name: "Load more calls" }));
  await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent("temporary timeout"));
  expect(screen.getByText("claude-sonnet-5-5")).toBeInTheDocument();

  fireEvent.click(screen.getByRole("button", { name: "Load more calls" }));
  await waitFor(() => expect(screen.getByText("gemini-4")).toBeInTheDocument());
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
});

it("shows refresh error alongside empty state when live refresh fails after empty load", async () => {
  installFakeEventSource();
  let attempt = 0;
  const fetchMock = vi.fn(async () => {
    attempt += 1;
    if (attempt === 1) return wirePage([]);
    return Response.json({ detail: "refresh failed" }, { status: 503 });
  });
  vi.stubGlobal("fetch", fetchMock);
  const { Wrapper } = liveWrapper();

  render(<ApiKeyRunCalls userId="alice" prefix="one" runId="empty-err" />, { wrapper: Wrapper });
  await waitFor(() => expect(screen.getByText("No calls recorded.")).toBeInTheDocument());

  act(() => emitChange(["gateway_calls:alice"]));
  await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent("refresh failed"));
  expect(screen.getByText("No calls recorded.")).toBeInTheDocument();
});

it("disables Load more calls while a live refresh is in flight", async () => {
  installFakeEventSource();
  let releaseRefresh!: (response: Response) => void;
  let calls = 0;
  const fetchMock = vi.fn(() => {
    calls += 1;
    if (calls === 1) return Promise.resolve(wirePage([wireRecord({ call_id: "c1", model: "claude-sonnet-5-5" })], "cur-2"));
    return new Promise<Response>((resolve) => { releaseRefresh = resolve; });
  });
  vi.stubGlobal("fetch", fetchMock);
  const { Wrapper } = liveWrapper();

  render(<ApiKeyRunCalls userId="alice" prefix="one" runId="live-busy" />, { wrapper: Wrapper });
  const loadMore = await screen.findByRole("button", { name: "Load more calls" });
  expect(loadMore).not.toBeDisabled();

  act(() => emitChange(["gateway_calls:alice"]));
  await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));
  expect(loadMore).toBeDisabled();

  await act(async () => releaseRefresh(wirePage([wireRecord({ call_id: "c1", model: "claude-sonnet-5-5" })], "cur-2")));
  await waitFor(() => expect(loadMore).not.toBeDisabled());
});

it("shows empty and error states", async () => {
  installFakeEventSource();
  vi.stubGlobal("fetch", vi.fn(async () => wirePage([])));
  const { Wrapper } = liveWrapper();
  render(<ApiKeyRunCalls userId="alice" prefix="one" runId="empty-run" />, { wrapper: Wrapper });
  await waitFor(() => expect(screen.getByText("No calls recorded.")).toBeInTheDocument());

  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ detail: "reader unavailable" }, { status: 503 })));
  const second = liveWrapper();
  render(<ApiKeyRunCalls userId="alice" prefix="one" runId="err-run" />, { wrapper: second.Wrapper });
  await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent("reader unavailable"));
});
