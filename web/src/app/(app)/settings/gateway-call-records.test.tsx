import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { apiUrl } from "@/data/test-support";
import * as identityStore from "@/lib/identity-store";

import { GatewayCallRecords } from "./gateway-call-records";

/** A fetch response stub with the given JSON body and status. */
function response(payload: unknown, status = 200): Response {
  return { ok: status >= 200 && status < 300, status, json: async () => payload } as Response;
}

/** Keep the existing recording assertions separate from the deletion status read. */
function stubRecordingFetch(recording: (url: string, init?: RequestInit) => unknown) {
  vi.stubGlobal("fetch", (url: string, init?: RequestInit) => url.endsWith("/gateway-calls/deletion")
    ? Promise.resolve(response({ requested: false, pending: false, generation: null })) : recording(url, init));
}

/** Renders the switch in a fresh query client with retries off, and returns the client. */
function mount() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  render(
    <QueryClientProvider client={queryClient}>
      <GatewayCallRecords />
    </QueryClientProvider>,
  );
  return queryClient;
}

beforeEach(() => {
  identityStore.setIdentity(identityStore.PRESETS.contributor);
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("GatewayCallRecords", () => {
  it("shows recording on, and turns it off with one button", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(response({ record: true }))
      .mockResolvedValueOnce(response({ record: false }));
    stubRecordingFetch(fetchMock);
    const user = userEvent.setup();
    mount();

    expect(await screen.findByRole("status")).toHaveTextContent("Recording your gateway calls");
    expect(fetchMock.mock.calls[0][0]).toBe(apiUrl("/settings/gateway-calls"));
    await user.click(screen.getByRole("button", { name: "Stop recording" }));

    expect(await screen.findByText("Not recording your gateway calls")).toBeInTheDocument();
    expect(fetchMock.mock.calls[1][0]).toBe(apiUrl("/settings/gateway-calls"));
    const init = fetchMock.mock.calls[1][1] as RequestInit;
    expect(init.method).toBe("PUT");
    expect(JSON.parse(init.body as string)).toEqual({ record: false });
    expect(screen.getByRole("button", { name: "Start recording" })).toBeInTheDocument();
  });

  it("keeps the saved state when an older read lands after the save", async () => {
    let releaseOldRead: (value: Response) => void = () => {};
    const oldRead = new Promise<Response>((resolve) => {
      releaseOldRead = resolve;
    });
    stubRecordingFetch(
      vi
        .fn()
        .mockResolvedValueOnce(response({ record: true }))
        .mockReturnValueOnce(oldRead)
        .mockResolvedValueOnce(response({ record: false })),
    );
    const user = userEvent.setup();
    const queryClient = mount();
    expect(await screen.findByRole("status")).toHaveTextContent("Recording your gateway calls");

    void queryClient.invalidateQueries();
    await user.click(screen.getByRole("button", { name: "Stop recording" }));
    expect(await screen.findByText("Not recording your gateway calls")).toBeInTheDocument();
    releaseOldRead(response({ record: true }));
    await waitFor(() => expect(queryClient.isFetching()).toBe(0));
    await new Promise((resolve) => setTimeout(resolve, 10));

    expect(queryClient.getQueryData(["record-gateway-calls", "dev-contributor"])).toBe(false);
    expect(screen.getByRole("status")).toHaveTextContent("Not recording your gateway calls");
    expect(screen.getByRole("button", { name: "Start recording" })).toBeInTheDocument();
  });

  it("names a failure without an API detail as a settings failure", async () => {
    stubRecordingFetch(
      vi.fn().mockResolvedValueOnce(response({ record: true })).mockResolvedValueOnce(response(null, 500)),
    );
    const user = userEvent.setup();
    mount();

    await user.click(await screen.findByRole("button", { name: "Stop recording" }));

    expect(await screen.findByRole("alert")).toHaveTextContent("Settings request failed with HTTP 500");
  });

  it("names a refused change and keeps the saved state", async () => {
    stubRecordingFetch(
      vi
        .fn()
        .mockResolvedValueOnce(response({ record: false }))
        .mockResolvedValueOnce(response({ detail: "this account has no profile" }, 404)),
    );
    const user = userEvent.setup();
    mount();

    await user.click(await screen.findByRole("button", { name: "Start recording" }));

    expect(await screen.findByRole("alert")).toHaveTextContent("this account has no profile");
    expect(screen.getByRole("status")).toHaveTextContent("Not recording your gateway calls");
  });
});


it("confirms and submits one deletion, then follows the durable status", async () => {
  let pending = false;
  const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
    if (url === apiUrl("/settings/gateway-calls")) return response({ record: true });
    if (init?.method === "POST") pending = true;
    return response({ requested: pending, pending, generation: pending ? 0 : null });
  });
  vi.stubGlobal("fetch", fetchMock);
  const user = userEvent.setup();
  const client = mount();
  const button = await screen.findByRole("button", { name: "Delete saved call records…" });
  await waitFor(() => expect(button).toBeEnabled());
  await user.click(button);
  await user.click(screen.getByRole("button", { name: "Cancel" }));
  expect(fetchMock.mock.calls.filter(([, init]) => init?.method === "POST")).toHaveLength(0);
  await user.click(screen.getByRole("button", { name: "Delete saved call records…" }));
  await user.dblClick(screen.getByRole("button", { name: "Delete call records" }));
  expect(await screen.findByText("Deleting saved call records…")).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Delete saved call records…" })).toBeDisabled();
  expect(fetchMock.mock.calls.filter(([, init]) => init?.method === "POST")).toHaveLength(1);
  act(() => client.setQueryData(["gateway-call-deletion", "dev-contributor"], { requested: true, pending: false, generation: 1 }));
  expect(await screen.findByText("Deletion complete")).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Delete saved call records…" })).toBeEnabled();
  expect(screen.getByText("Recording your gateway calls")).toBeInTheDocument();
});

it("shows a refused deletion and does not claim completion", async () => {
  vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
    if (url === apiUrl("/settings/gateway-calls")) return response({ record: true });
    if (init?.method === "POST") return response({ detail: "Deletion unavailable" }, 503);
    return response({ requested: false, pending: false, generation: null });
  }));
  const user = userEvent.setup();
  mount();
  const button = await screen.findByRole("button", { name: "Delete saved call records…" });
  await waitFor(() => expect(button).toBeEnabled());
  await user.click(button);
  await user.click(screen.getByRole("button", { name: "Delete call records" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("Deletion unavailable");
  expect(screen.queryByText("Deletion complete")).not.toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Delete saved call records…" })).toBeEnabled();
});
