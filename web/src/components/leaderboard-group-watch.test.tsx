import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { apiUrl } from "@/data/test-support";
import { type GroupOwnerKind } from "@/data/leaderboard-group-owners";
import { GroupWatchToggle } from "./leaderboard-group-watch";

const OWNER = "c01beb85-f6c3-41d8-969c-cd36a344ef8e";
const GROUP = "9dda597c-061c-47e5-8280-c8e062e111c1";
const LABEL = "Analyze new trials when this group's runs finish";

afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

/** A query client with nothing cached and no retries. */
function newClient() {
  return new QueryClient({ defaultOptions: { queries: { retry: false, refetchOnWindowFocus: false } } });
}

/** Mount the switch over a server holding *watched*; a failed write answers *status*. */
function mount(ownerKind: GroupOwnerKind, watched: boolean, status = 200, client = newClient()) {
  const fetchMock = vi.fn<(input: RequestInfo | URL, init?: RequestInit) => Promise<Response>>(async (_input, init) => {
    if (init?.method === "PUT" && status !== 200) return new Response(JSON.stringify({ detail: "this custom benchmark is archived" }), { status, headers: { "content-type": "application/json" } });
    const body = init?.body ? JSON.parse(String(init.body)) as { watched: boolean } : { watched };
    return new Response(JSON.stringify(body), { status: 200, headers: { "content-type": "application/json" } });
  });
  vi.stubGlobal("fetch", fetchMock);
  render(<QueryClientProvider client={client}>
    <GroupWatchToggle ownerKind={ownerKind} ownerId={OWNER} groupId={GROUP} devUserId="owner" />
  </QueryClientProvider>);
  return fetchMock;
}

/** The switch once its read has landed. */
async function box() {
  const found = await screen.findByRole("checkbox", { name: LABEL });
  await waitFor(() => expect(found).toBeEnabled());
  return found;
}

it("shows what the server holds, off by default", async () => {
  const fetchMock = mount("custom", false);

  expect(await box()).not.toBeChecked();
  expect(String(fetchMock.mock.calls[0][0])).toBe(apiUrl(`/custom-benchmarks/${OWNER}/leaderboard/groups/${GROUP}/watch`));
});

it("turns watching on with a write the server keeps", async () => {
  const fetchMock = mount("custom", false);

  fireEvent.click(await box());

  await waitFor(async () => expect(await box()).toBeChecked());
  const [input, init] = fetchMock.mock.calls.at(-1) ?? [];
  expect(String(input)).toBe(apiUrl(`/custom-benchmarks/${OWNER}/leaderboard/groups/${GROUP}/watch`));
  expect(init).toMatchObject({ method: "PUT", body: JSON.stringify({ watched: true }) });
});

it("keeps a write when a read that started before it lands after it", async () => {
  const client = newClient();
  const fetchMock = mount("custom", false, 200, client);
  const found = await box();
  let land: (response: Response) => void = () => undefined;
  fetchMock.mockImplementationOnce(() => new Promise((resolve) => { land = resolve; }));
  void client.invalidateQueries();
  await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));

  fireEvent.click(found);
  await waitFor(async () => expect(await box()).toBeChecked());
  land(new Response(JSON.stringify({ watched: false }), { status: 200, headers: { "content-type": "application/json" } }));
  await new Promise((resolve) => setTimeout(resolve, 20));

  expect(await box()).toBeChecked();
});

it("keeps a write when a read that started during it lands after it", async () => {
  const client = newClient();
  const fetchMock = mount("custom", false, 200, client);
  const found = await box();
  let saved: (response: Response) => void = () => undefined;
  let land: (response: Response) => void = () => undefined;
  fetchMock.mockImplementationOnce(() => new Promise((resolve) => { saved = resolve; }));
  fireEvent.click(found);
  await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));
  fetchMock.mockImplementationOnce(() => new Promise((resolve) => { land = resolve; }));
  void client.invalidateQueries();
  await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(3));

  saved(new Response(JSON.stringify({ watched: true }), { status: 200, headers: { "content-type": "application/json" } }));
  await waitFor(async () => expect(await box()).toBeChecked());
  land(new Response(JSON.stringify({ watched: false }), { status: 200, headers: { "content-type": "application/json" } }));
  await new Promise((resolve) => setTimeout(resolve, 20));

  expect(await box()).toBeChecked();
});

it("uses a dataset group's own route", async () => {
  const fetchMock = mount("dataset", true);

  expect(await box()).toBeChecked();
  expect(String(fetchMock.mock.calls[0][0])).toBe(apiUrl(`/datasets/${OWNER}/leaderboard/groups/${GROUP}/watch`));
});

it("stays as it was and says why when the write is refused", async () => {
  mount("custom", false, 409);

  fireEvent.click(await box());

  expect(await screen.findByRole("alert")).toHaveTextContent("this custom benchmark is archived");
  expect(await box()).not.toBeChecked();
});
