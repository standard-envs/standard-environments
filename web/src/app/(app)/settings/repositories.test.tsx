import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { githubCallbackQuery } from "@/lib/github-callback";
import { act } from "@testing-library/react";
import * as identityStore from "@/lib/identity-store";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import { repoImportKeys } from "@/components/repo-imports";
import { customBenchmarkKeys } from "@/data/custom-benchmarks-hooks";
import { apiUrl } from "@/data/test-support";
import { loads, visitFresh } from "@/test/beacons";
import { markCases } from "@/test/mark-cases";
import { queryMarkStates, type ReadMode } from "@/test/query-mark-states";

import { Repositories } from "./repositories";

const SOURCE = "9b2f9c1e-3f0a-4a8e-9a55-2f4f5d0e6c11";

/** A fetch Response with this JSON payload and status. */
function response(payload: unknown, status = 200): Response {
  return {
    ok: status >= 200 && status < 300,
    status,
    json: async () => payload,
  } as Response;
}

/** `RepoSourceRead` as `routers/repo_sources.py` returns it. */
const sourceWire = {
  source_id: SOURCE,
  installation_id: 169715718,
  github_repo_id: 747019986,
  full_name: "davidbzyk/Ollama",
  default_branch: "main",
  manifest_path: "se.toml",
  created_at: "2026-10-09T18:00:00Z",
  benchmarks: [],
};

/** `RepoImportRead` as `routers/repo_sources.py` returns it. */
function importWire(state: "running" | "done", read: number, manifest_path = "se.toml") {
  return {
    import_id: "5d1e2f3a-0b4c-4d5e-8f60-718293a4b5c6",
    source_id: SOURCE,
    manifest_path,
    commit_sha: "4b3c2d1e0f9a8b7c6d5e4f3a2b1c0d9e8f7a6b5c",
    state,
    reason: null,
    created_at: "2026-10-10T18:00:00Z",
    finished_at: state === "done" ? "2026-10-10T18:01:00Z" : null,
    tasks: ["alpha", "beta"].map((name, index) => ({
      path: `evals/tasks/${name}`,
      state: index < read ? "done" : "pending",
      task_id: index < read ? `0000000${index}-0000-4000-8000-000000000000` : null,
      trusted: index === 0 && index < read,
      reason: index === 1 && index < read ? "the local validity gate did not pass: nop did not score 0.0" : null,
    })),
  };
}

/** A fetch that answers by URL, recording every call. */
function routes(table: Record<string, () => Response>) {
  // Each row reads its imports; a test that is not about them sees none yet.
  const planned: Record<string, () => Response> = {
    [`GET ${apiUrl(`/repo-sources/${SOURCE}/imports`)}`]: () => response([]),
    ...table,
  };
  const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
    const key = `${init?.method ?? "GET"} ${url}`;
    // An import cell asks for its own set; the route answers whatever set is asked.
    const answer = planned[key] ?? planned[key.replace(/\?manifest_path=[^&]*$/, "")];
    if (!answer) throw new Error(`unplanned ${key}`);
    return answer();
  });
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

/** Repositories under a fresh QueryClient, ready to render. */
function open() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return { ui: <QueryClientProvider client={client}><Repositories /></QueryClientProvider>, client };
}

/** Render Repositories under a fresh QueryClient, returning it. */
function mount() {
  const { ui, client } = open();
  render(ui);
  return client;
}

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("Repositories", () => {
  it("imports a repository's evals and shows each read and trusted folder", async () => {
    let imported = false;
    const fetchMock = routes({
      [`GET ${apiUrl("/repo-sources")}?limit=200`]: () => response([sourceWire]),
      [`GET ${apiUrl(`/repo-sources/${SOURCE}/manifest`)}`]: () =>
        response({
          status: "missing",
          commit: null,
          reason: "se.toml is not in davidbzyk/Ollama",
          manifest: null,
          sets: [{ path: "se.toml", status: "missing", reason: "se.toml is not in davidbzyk/Ollama" }],
          full_name: "davidbzyk/Ollama",
          default_branch: "main",
        }),
      [`GET ${apiUrl(`/repo-sources/${SOURCE}/imports`)}`]: () =>
        response(imported ? [importWire("done", 2)] : []),
      [`POST ${apiUrl(`/repo-sources/${SOURCE}/imports`)}`]: () => {
        imported = true;
        return response(importWire("running", 0), 202);
      },
    });
    const user = userEvent.setup();
    const client = mount();
    const invalidate = vi.spyOn(client, "invalidateQueries");

    const row = (await screen.findByText("davidbzyk/Ollama")).closest("tr")!;
    expect(await within(row).findByText("no se.toml: evals/ is read")).toBeInTheDocument();
    expect(await within(row).findByText("not imported yet")).toBeInTheDocument();
    await user.click(within(row).getByRole("button", { name: "Import evals" }));

    expect(await within(row).findByText("2 of 2 read")).toBeInTheDocument();
    // The versions it wrote show in My tasks without waiting for its cache to age.
    await vi.waitFor(() =>
      expect(invalidate).toHaveBeenCalledWith({
        queryKey: ["tasks", identityStore.getSnapshot().userId],
      }),
    );
    expect(
      fetchMock.mock.calls.some(
        ([url, init]) =>
          url === apiUrl(`/repo-sources/${SOURCE}/imports`) && init?.method === "POST",
      ),
    ).toBe(true);
  });

  it("gives each eval set its own row and imports the set whose button was pressed", async () => {
    const plugins = ["packages/plugins/code-review/se.toml", "packages/plugins/run-analysis/se.toml"];
    const fetchMock = routes({
      [`GET ${apiUrl("/repo-sources")}?limit=200`]: () => response([sourceWire]),
      [`GET ${apiUrl(`/repo-sources/${SOURCE}/manifest`)}`]: () =>
        response({
          status: "found",
          commit: "4b3c2d1e0f9a8b7c6d5e4f3a2b1c0d9e8f7a6b5c",
          reason: null,
          manifest: null,
          path: null,
          sets: plugins.map((path) => ({ path, status: "found", reason: null })),
          full_name: "davidbzyk/Ollama",
          default_branch: "main",
        }),
      [`GET ${apiUrl(`/repo-sources/${SOURCE}/imports`)}`]: () =>
        response([importWire("done", 2, plugins[0])]),
      [`POST ${apiUrl(`/repo-sources/${SOURCE}/imports`)}`]: () =>
        response(importWire("running", 0, plugins[1]), 202),
    });
    const user = userEvent.setup();
    mount();

    const first = (await screen.findByText(plugins[0])).closest("tr")!;
    const second = screen.getByText(plugins[1]).closest("tr")!;
    expect(await within(first).findByText("2 of 2 read")).toBeInTheDocument();
    expect(within(second).getByText("not imported yet")).toBeInTheDocument();
    await user.click(within(second).getByRole("button", { name: "Import evals" }));

    const post = fetchMock.mock.calls.find(([, init]) => init?.method === "POST");
    expect(JSON.parse(String(post?.[1]?.body))).toEqual({ manifest_path: plugins[1] });
    // Each row reads its own set's newest imports, so a busy set never crowds out another.
    const listed = fetchMock.mock.calls
      .map(([url, init]) => (init?.method ?? "GET") === "GET" && String(url))
      .filter((url) => typeof url === "string" && url.includes("/imports?"));
    expect(new Set(listed.map((url) => new URL(url as string, "http://localhost").searchParams.get("manifest_path"))))
      .toEqual(new Set(plugins));
  });

  it("names where a se.toml found away from the root was read", async () => {
    routes({
      [`GET ${apiUrl("/repo-sources")}?limit=200`]: () => response([sourceWire]),
      [`GET ${apiUrl(`/repo-sources/${SOURCE}/manifest`)}`]: () =>
        response({
          status: "found",
          commit: "4b3c2d1e0f9a8b7c6d5e4f3a2b1c0d9e8f7a6b5c",
          reason: null,
          manifest: null,
          path: "packages/plugins/code-review/se.toml",
          sets: [{ path: "packages/plugins/code-review/se.toml", status: "found", reason: null }],
          full_name: "davidbzyk/Ollama",
          default_branch: "main",
        }),
      [`GET ${apiUrl(`/repo-sources/${SOURCE}/imports`)}`]: () => response([]),
    });
    mount();

    const row = (await screen.findByText("davidbzyk/Ollama")).closest("tr")!;
    expect(await within(row).findByText("se.toml found")).toBeInTheDocument();
    expect(within(row).getByText("packages/plugins/code-review/se.toml")).toBeInTheDocument();
  });

  it("shows a lab user the newest import without an Import evals they cannot run", async () => {
    const before = identityStore.getSnapshot();
    identityStore.setIdentity(identityStore.PRESETS.lab);
    try {
      routes({
        [`GET ${apiUrl("/repo-sources")}?limit=200`]: () => response([sourceWire]),
        [`GET ${apiUrl(`/repo-sources/${SOURCE}/manifest`)}`]: () =>
          response({
            status: "found",
            commit: "4b3c2d1e0f9a8b7c6d5e4f3a2b1c0d9e8f7a6b5c",
            reason: null,
            manifest: null,
            sets: [{ path: "se.toml", status: "found", reason: null }],
            full_name: "davidbzyk/Ollama",
            default_branch: "main",
          }),
        [`GET ${apiUrl(`/repo-sources/${SOURCE}/imports`)}`]: () =>
          response([importWire("done", 2)]),
      });
      mount();

      const row = (await screen.findByText("davidbzyk/Ollama")).closest("tr")!;
      expect(await within(row).findByText("2 of 2 read")).toBeInTheDocument();
      expect(within(row).queryByRole("button", { name: "Import evals" })).toBeNull();
    } finally {
      act(() => identityStore.setIdentity(before));
    }
  });

  it("names each folder a one-off import could not read or trust, with its reason", async () => {
    routes({
      [`GET ${apiUrl("/repo-sources")}?limit=200`]: () => response([sourceWire]),
      [`GET ${apiUrl(`/repo-sources/${SOURCE}/manifest`)}`]: () =>
        response({
          status: "missing",
          commit: null,
          reason: "se.toml is not in davidbzyk/Ollama",
          manifest: null,
          sets: [{ path: "se.toml", status: "missing", reason: "se.toml is not in davidbzyk/Ollama" }],
          full_name: "davidbzyk/Ollama",
          default_branch: "main",
        }),
      [`GET ${apiUrl(`/repo-sources/${SOURCE}/imports`)}`]: () =>
        response([importWire("done", 2)]),
    });
    mount();

    const row = (await screen.findByText("davidbzyk/Ollama")).closest("tr")!;
    expect(
      await within(row).findByText("evals/tasks/beta: the local validity gate did not pass: nop did not score 0.0"),
    ).toBeInTheDocument();
  });

  it("says when a repository's import history could not be read, with a Retry", async () => {
    let failed = false;
    routes({
      [`GET ${apiUrl("/repo-sources")}?limit=200`]: () => response([sourceWire]),
      [`GET ${apiUrl(`/repo-sources/${SOURCE}/manifest`)}`]: () =>
        response({
          status: "missing",
          commit: null,
          reason: "se.toml is not in davidbzyk/Ollama",
          manifest: null,
          sets: [{ path: "se.toml", status: "missing", reason: "se.toml is not in davidbzyk/Ollama" }],
          full_name: "davidbzyk/Ollama",
          default_branch: "main",
        }),
      [`GET ${apiUrl(`/repo-sources/${SOURCE}/imports`)}`]: () => {
        if (failed) return response([importWire("done", 2)]);
        failed = true;
        return response({ detail: "unavailable" }, 503);
      },
    });
    const user = userEvent.setup();
    mount();

    const row = (await screen.findByText("davidbzyk/Ollama")).closest("tr")!;
    const alert = await within(row).findByRole("alert");
    expect(alert).toHaveTextContent("The import history could not be read.");
    await user.click(within(alert).getByRole("button", { name: "Retry" }));
    expect(await within(row).findByText("2 of 2 read")).toBeInTheDocument();
  });

  it("says when GitHub no longer lets the owner read the repository", async () => {
    routes({
      [`GET ${apiUrl("/repo-sources")}?limit=200`]: () =>
        response([sourceWire]),
      [`GET ${apiUrl(`/repo-sources/${SOURCE}/manifest`)}`]: () =>
        response({
          status: "no-access",
          commit: null,
          reason:
            "the owner no longer has access to davidbzyk/Ollama on GitHub",
          manifest: null,
          sets: [],
          full_name: "davidbzyk/Ollama",
          default_branch: "main",
        }),
    });

    mount();

    const row = (await screen.findByText("davidbzyk/Ollama")).closest("tr")!;
    expect(
      await within(row).findByText("you no longer have access on GitHub"),
    ).toBeInTheDocument();
  });

  it("lists connected repositories with what their se.toml says", async () => {
    routes({
      [`GET ${apiUrl("/repo-sources")}?limit=200`]: () =>
        response([sourceWire]),
      [`GET ${apiUrl(`/repo-sources/${SOURCE}/manifest`)}`]: () =>
        response({
          status: "invalid",
          commit: "871cadc",
          reason: "schema: Input should be 1",
          sets: [{ path: "se.toml", status: "invalid", reason: "schema: Input should be 1" }],
          full_name: "davidbzyk/Ollama",
          default_branch: "main",
        }),
    });

    mount();

    const row = (await screen.findByText("davidbzyk/Ollama")).closest("tr")!;
    expect(within(row).getByText("main")).toBeInTheDocument();
    expect(
      await within(row).findByText("se.toml is invalid"),
    ).toBeInTheDocument();
    expect(
      within(row).getByText("schema: Input should be 1"),
    ).toBeInTheDocument();
  });

  const startWire = {
    authorize_url:
      "https://github.com/login/oauth/authorize?client_id=Iv23li&state=1.abc",
    install_url: "https://github.com/apps/ge-dev/installations/new?state=1.abc",
  };

  it("opens the popup on the click itself, then sends it to the signed sign-in URL", async () => {
    const order: string[] = [];
    const popup = { location: { href: "" }, focus: vi.fn(), close: vi.fn() };
    const open = vi.fn(() => {
      order.push("open");
      return popup;
    });
    const assign = vi.fn();
    vi.stubGlobal("open", open);
    vi.stubGlobal("location", { ...window.location, assign });
    const fetchMock = routes({
      [`GET ${apiUrl("/repo-sources")}?limit=200`]: () => response([]),
      [`GET ${apiUrl(`/repo-sources/github/start?${githubCallbackQuery()}`)}`]: () => {
        order.push("start");
        return response(startWire);
      },
    });
    const user = userEvent.setup();
    mount();

    expect(
      await screen.findByText("No repositories connected yet."),
    ).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Connect GitHub" }));

    // Safari only counts a window.open made before any await as user-initiated.
    expect(order).toEqual(["open", "start"]);
    expect(open).toHaveBeenCalledWith(
      "about:blank",
      "ge-github",
      expect.stringContaining("popup"),
    );
    await vi.waitFor(() =>
      expect(popup.location.href).toBe(startWire.authorize_url),
    );
    expect(assign).not.toHaveBeenCalled();
    expect(fetchMock).toHaveBeenCalled();
  });

  /** The hand-back a callback page posts when GitHub returns from its install page. */
  const installedWire = {
    type: "ge-github-installed",
    installationId: 169715718,
    setupAction: "update",
  };

  /** Click Connect GitHub with a popup that records where it is sent, returning it. */
  async function openPopup(user: ReturnType<typeof userEvent.setup>) {
    const popup = {
      location: { href: "" },
      focus: vi.fn(),
      close: vi.fn(),
      postMessage: vi.fn(),
    };
    vi.stubGlobal("open", vi.fn(() => popup));
    await user.click(
      await screen.findByRole("button", { name: "Connect GitHub" }),
    );
    await vi.waitFor(() =>
      expect(popup.location.href).toBe(startWire.authorize_url),
    );
    return popup;
  }

  it("signs its own popup in again on an install hand-back, and ignores other windows", async () => {
    const fetchMock = routes({
      [`GET ${apiUrl("/repo-sources")}?limit=200`]: () => response([]),
      [`GET ${apiUrl(`/repo-sources/github/start?${githubCallbackQuery()}`)}`]: () =>
        response(startWire),
    });
    const user = userEvent.setup();
    mount();
    const popup = await openPopup(user);
    popup.location.href = "https://github.com/settings/installations/169715718";
    /** How many sign-ins this page has asked the API to start. */
    const starts = () =>
      fetchMock.mock.calls.filter(([url]) => String(url).includes("/github/start")).length;

    window.dispatchEvent(
      new MessageEvent("message", {
        origin: "https://dev.standardenvs.com",
        data: installedWire,
        source: { postMessage: vi.fn() } as unknown as Window,
      }),
    );
    expect(starts()).toBe(1);
    window.dispatchEvent(
      new MessageEvent("message", {
        origin: "https://dev.standardenvs.com",
        data: installedWire,
        source: popup as unknown as Window,
      }),
    );

    await vi.waitFor(() =>
      expect(popup.location.href).toBe(startWire.authorize_url),
    );
    expect(starts()).toBe(2);
    expect(popup.postMessage).toHaveBeenCalledWith(
      { type: "ge-github-installed-ack" },
      "https://dev.standardenvs.com",
    );
  });

  it("connects nothing on a fresh Connect GitHub after an abandoned hand-back sign-in", async () => {
    const fetchMock = routes({
      [`GET ${apiUrl("/repo-sources")}?limit=200`]: () => response([]),
      [`GET ${apiUrl(`/repo-sources/github/start?${githubCallbackQuery()}`)}`]: () =>
        response(startWire),
    });
    const user = userEvent.setup();
    mount();
    const popup = await openPopup(user);
    window.dispatchEvent(
      new MessageEvent("message", {
        origin: window.location.origin,
        data: installedWire,
        source: popup as unknown as Window,
      }),
    );
    await vi.waitFor(() => expect(popup.postMessage).toHaveBeenCalled());

    await user.click(screen.getByRole("button", { name: "Connect GitHub" }));
    window.dispatchEvent(
      new MessageEvent("message", {
        origin: window.location.origin,
        data: {
          type: "ge-github-connection",
          connection: {
            installations: [
              {
                installation_id: 169715718,
                account_login: "davidbzyk",
                account_type: "User",
                repositories: [
                  { github_repo_id: 749491727, full_name: "davidbzyk/py-trading-bot", default_branch: "main", private: false, added: true },
                ],
              },
            ],
          },
        },
        source: popup as unknown as Window,
      }),
    );

    await screen.findByText("davidbzyk/py-trading-bot");
    expect(fetchMock.mock.calls.filter(([, init]) => init?.method === "POST")).toEqual([]);
  });

  it("closes its popup and says why when the API cannot start the hand-back's sign-in", async () => {
    let starts = 0;
    routes({
      [`GET ${apiUrl("/repo-sources")}?limit=200`]: () => response([]),
      [`GET ${apiUrl(`/repo-sources/github/start?${githubCallbackQuery()}`)}`]: () =>
        (starts += 1) === 1
          ? response(startWire)
          : response({ detail: "GitHub App is not configured" }, 503),
    });
    const user = userEvent.setup();
    mount();
    const popup = await openPopup(user);

    window.dispatchEvent(
      new MessageEvent("message", {
        origin: window.location.origin,
        data: installedWire,
        source: popup as unknown as Window,
      }),
    );

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "GitHub App is not configured",
    );
    expect(popup.close).toHaveBeenCalled();
  });

  it("connects the repositories picked on GitHub once the hand-back's sign-in arrives", async () => {
    const fetchMock = routes({
      [`GET ${apiUrl("/repo-sources")}?limit=200`]: () => response([]),
      [`GET ${apiUrl(`/repo-sources/github/start?${githubCallbackQuery()}`)}`]: () =>
        response(startWire),
      [`POST ${apiUrl("/repo-sources")}`]: () =>
        response(
          { ...sourceWire, github_repo_id: 749491727, full_name: "davidbzyk/py-trading-bot" },
          201,
        ),
    });
    const user = userEvent.setup();
    mount();
    const popup = await openPopup(user);
    /** A connection where py-trading-bot and another account's repository are new. */
    const connection = {
      installations: [
        {
          installation_id: 169715718,
          account_login: "davidbzyk",
          account_type: "User",
          repositories: [
            { github_repo_id: 747019986, full_name: "davidbzyk/Ollama", default_branch: "main", private: false, added: false },
            { github_repo_id: 749491727, full_name: "davidbzyk/py-trading-bot", default_branch: "main", private: false, added: true },
          ],
        },
        {
          installation_id: 170000001,
          account_login: "general-environments",
          account_type: "Organization",
          repositories: [
            { github_repo_id: 812000001, full_name: "general-environments/evals", default_branch: "main", private: true, added: true },
          ],
        },
      ],
    };
    /** The bodies of every source this page asked the API to add. */
    const posts = () =>
      fetchMock.mock.calls
        .filter(([, init]) => init?.method === "POST")
        .map(([, init]) => JSON.parse(String(init?.body)));
    /** The popup's sign-in posting its connection to this page. */
    const deliver = () =>
      window.dispatchEvent(
        new MessageEvent("message", {
          origin: window.location.origin,
          data: { type: "ge-github-connection", connection },
          source: popup as unknown as Window,
        }),
      );

    deliver();
    await screen.findByText("davidbzyk/py-trading-bot");
    expect(posts()).toEqual([]);
    window.dispatchEvent(
      new MessageEvent("message", {
        origin: window.location.origin,
        data: installedWire,
        source: popup as unknown as Window,
      }),
    );
    await vi.waitFor(() => expect(popup.postMessage).toHaveBeenCalled());
    deliver();

    await vi.waitFor(() =>
      expect(posts()).toEqual([
        { installation_id: 169715718, github_repo_id: 749491727 },
      ]),
    );
  });

  it("drops an earlier auto-connect failure once the next hand-back starts", async () => {
    let adds = 0;
    routes({
      [`GET ${apiUrl("/repo-sources")}?limit=200`]: () => response([]),
      [`GET ${apiUrl(`/repo-sources/github/start?${githubCallbackQuery()}`)}`]: () =>
        response(startWire),
      [`POST ${apiUrl("/repo-sources")}`]: () =>
        (adds += 1) === 1
          ? response(
              { detail: "connect GitHub again: you no longer have access to that repository" },
              403,
            )
          : response(
              { ...sourceWire, github_repo_id: 749491727, full_name: "davidbzyk/py-trading-bot" },
              201,
            ),
    });
    const user = userEvent.setup();
    mount();
    const popup = await openPopup(user);
    const connection = {
      installations: [
        {
          installation_id: 169715718,
          account_login: "davidbzyk",
          account_type: "User",
          repositories: [
            { github_repo_id: 749491727, full_name: "davidbzyk/py-trading-bot", default_branch: "main", private: false, added: true },
          ],
        },
      ],
    };
    /** One hand-back from the popup, then the sign-in's connection. */
    async function roundTrip() {
      window.dispatchEvent(
        new MessageEvent("message", {
          origin: window.location.origin,
          data: installedWire,
          source: popup as unknown as Window,
        }),
      );
      await vi.waitFor(() => expect(popup.postMessage).toHaveBeenCalled());
      popup.postMessage.mockClear();
      window.dispatchEvent(
        new MessageEvent("message", {
          origin: window.location.origin,
          data: { type: "ge-github-connection", connection },
          source: popup as unknown as Window,
        }),
      );
    }

    await roundTrip();
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "davidbzyk/py-trading-bot: connect GitHub again",
    );
    await roundTrip();

    await vi.waitFor(() => expect(adds).toBe(2));
    await vi.waitFor(() => expect(screen.queryByRole("alert")).toBeNull());
  });

  it("falls back to a full redirect when the popup is blocked", async () => {
    const assign = vi.fn();
    vi.stubGlobal(
      "open",
      vi.fn(() => null),
    );
    vi.stubGlobal("location", { ...window.location, assign });
    routes({
      [`GET ${apiUrl("/repo-sources")}?limit=200`]: () => response([]),
      [`GET ${apiUrl(`/repo-sources/github/start?${githubCallbackQuery()}`)}`]: () =>
        response(startWire),
    });
    const user = userEvent.setup();
    mount();

    await user.click(
      await screen.findByRole("button", { name: "Connect GitHub" }),
    );

    await vi.waitFor(() =>
      expect(assign).toHaveBeenCalledWith(startWire.authorize_url),
    );
  });

  it("closes the blank popup when the API cannot start the sign-in", async () => {
    const popup = { location: { href: "" }, focus: vi.fn(), close: vi.fn() };
    vi.stubGlobal(
      "open",
      vi.fn(() => popup),
    );
    routes({
      [`GET ${apiUrl("/repo-sources")}?limit=200`]: () => response([]),
      [`GET ${apiUrl(`/repo-sources/github/start?${githubCallbackQuery()}`)}`]: () =>
        response({ detail: "GitHub App is not configured" }, 503),
    });
    const user = userEvent.setup();
    mount();

    await user.click(
      await screen.findByRole("button", { name: "Connect GitHub" }),
    );

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "GitHub App is not configured",
    );
    expect(popup.close).toHaveBeenCalled();
  });

  it("shows the picker for a connection its own popup posts, and ignores other origins", async () => {
    routes({
      [`GET ${apiUrl("/repo-sources")}?limit=200`]: () => response([]),
    });
    mount();
    await screen.findByText("No repositories connected yet.");
    const connection = {
      installations: [
        {
          installation_id: 169715718,
          account_login: "davidbzyk",
          account_type: "User",
          repositories: [
            {
              github_repo_id: 747019986,
              full_name: "davidbzyk/Ollama",
              default_branch: "main",
              private: false,
              added: false,
            },
          ],
        },
      ],
    };

    window.dispatchEvent(
      new MessageEvent("message", {
        origin: "https://evil.example",
        data: { type: "ge-github-connection", connection },
      }),
    );
    expect(screen.queryByText("davidbzyk/Ollama")).toBeNull();
    window.dispatchEvent(
      new MessageEvent("message", {
        origin: window.location.origin,
        data: { type: "ge-github-connection", connection },
      }),
    );

    expect(await screen.findByText("davidbzyk/Ollama")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Connect" })).toBeInTheDocument();
  });

  it("answers its popup so it can close, and connects a repository once per click", async () => {
    let resolveAdd!: (value: Response) => void;
    const fetchMock = routes({
      [`GET ${apiUrl("/repo-sources")}?limit=200`]: () => response([]),
      [`POST ${apiUrl("/repo-sources")}`]: () => {
        throw new Error("replaced below");
      },
    });
    fetchMock.mockImplementation(async (url: string, init?: RequestInit) => {
      if (init?.method === "POST")
        return new Promise<Response>((resolve) => (resolveAdd = resolve));
      return response([]);
    });
    const user = userEvent.setup();
    mount();
    await screen.findByText("No repositories connected yet.");
    const popup = { postMessage: vi.fn() };

    window.dispatchEvent(
      new MessageEvent("message", {
        origin: window.location.origin,
        data: {
          type: "ge-github-connection",
          connection: {
            installations: [
              {
                installation_id: 169715718,
                account_login: "davidbzyk",
                account_type: "User",
                repositories: [
                  {
                    github_repo_id: 747019986,
                    full_name: "davidbzyk/Ollama",
                    default_branch: "main",
                    private: false,
                    added: false,
                  },
                ],
              },
            ],
          },
        },
        source: popup as unknown as Window,
      }),
    );
    const connect = await screen.findByRole("button", { name: "Connect" });
    await user.click(connect);
    await user.click(connect);

    expect(popup.postMessage).toHaveBeenCalledWith(
      { type: "ge-github-connection-ack" },
      window.location.origin,
    );
    expect(
      fetchMock.mock.calls.filter(([, init]) => init?.method === "POST"),
    ).toHaveLength(1);
    resolveAdd(response({ ...sourceWire }, 201));
  });

  it("marks repositories that are already connected", async () => {
    routes({
      [`GET ${apiUrl("/repo-sources")}?limit=200`]: () =>
        response([sourceWire]),
      [`GET ${apiUrl(`/repo-sources/${SOURCE}/manifest`)}`]: () =>
        response({
          status: "missing",
          commit: "871cadc",
          reason: "se.toml is not in",
          sets: [{ path: "se.toml", status: "missing", reason: "se.toml is not in" }],
          full_name: "davidbzyk/Ollama",
          default_branch: "main",
        }),
    });
    mount();
    await screen.findByText("main");

    window.dispatchEvent(
      new MessageEvent("message", {
        origin: window.location.origin,
        data: {
          type: "ge-github-connection",
          connection: {
            installations: [
              {
                installation_id: 169715718,
                account_login: "davidbzyk",
                account_type: "User",
                repositories: [
                  {
                    github_repo_id: 747019986,
                    full_name: "davidbzyk/Ollama",
                    default_branch: "main",
                    private: false,
                    added: false,
                  },
                ],
              },
            ],
          },
        },
      }),
    );

    expect(
      await screen.findByRole("button", { name: "Connected" }),
    ).toBeDisabled();
  });

  it("removes a repository and refreshes the list and the benchmarks it kept", async () => {
    let listed = [sourceWire];
    const fetchMock = routes({
      [`GET ${apiUrl("/repo-sources")}?limit=200`]: () => response(listed),
      [`GET ${apiUrl(`/repo-sources/${SOURCE}/manifest`)}`]: () =>
        response({
          status: "missing",
          commit: "871cadc",
          reason: "se.toml is not in",
          sets: [{ path: "se.toml", status: "missing", reason: "se.toml is not in" }],
          full_name: "davidbzyk/Ollama",
          default_branch: "main",
        }),
      [`DELETE ${apiUrl(`/repo-sources/${SOURCE}`)}`]: () => {
        listed = [];
        return response(null, 204);
      },
    });
    const user = userEvent.setup();
    const client = mount();
    const benchmark = customBenchmarkKeys.detail(identityStore.getSnapshot().userId, "kept");
    client.setQueryData(benchmark, { hasPrompts: true });

    await user.click(await screen.findByRole("button", { name: "Remove" }));

    expect(
      await screen.findByText("No repositories connected yet."),
    ).toBeInTheDocument();
    expect(
      fetchMock.mock.calls.some(([, init]) => init?.method === "DELETE"),
    ).toBe(true);
    expect(client.getQueryState(benchmark)?.isInvalidated).toBe(true);
  });

  it("offers GitHub's install page beside the list, to add repositories or accounts", async () => {
    routes({
      [`GET ${apiUrl("/repo-sources")}?limit=200`]: () => response([]),
    });
    mount();
    await screen.findByText("No repositories connected yet.");

    window.dispatchEvent(
      new MessageEvent("message", {
        origin: window.location.origin,
        data: {
          type: "ge-github-connection",
          connection: {
            installations: [
              {
                installation_id: 169715718,
                account_login: "davidbzyk",
                account_type: "User",
                repositories: [],
              },
            ],
          },
        },
      }),
    );

    expect(
      await screen.findByRole("button", { name: "Choose repositories on GitHub" }),
    ).toBeInTheDocument();
  });

  it("drops another account's connection when the identity switches", async () => {
    identityStore.setIdentity(identityStore.PRESETS.contributor);
    routes({
      [`GET ${apiUrl("/repo-sources")}?limit=200`]: () => response([]),
    });
    mount();
    await screen.findByText("No repositories connected yet.");
    window.dispatchEvent(
      new MessageEvent("message", {
        origin: window.location.origin,
        data: {
          type: "ge-github-connection",
          connection: {
            installations: [
              {
                installation_id: 169715718,
                account_login: "davidbzyk",
                account_type: "User",
                repositories: [
                  {
                    github_repo_id: 747019986,
                    full_name: "davidbzyk/Ollama",
                    default_branch: "main",
                    private: true,
                    added: false,
                  },
                ],
              },
            ],
          },
        },
      }),
    );
    await screen.findByText("davidbzyk/Ollama");

    act(() => identityStore.setIdentity(identityStore.PRESETS.lab));

    expect(screen.queryByText("davidbzyk/Ollama")).toBeNull();
    act(() => identityStore.setIdentity(identityStore.PRESETS.contributor));
  });

  it("connects nothing for an install return another identity took", async () => {
    const before = identityStore.getSnapshot();
    identityStore.setIdentity(identityStore.PRESETS.contributor);
    const fetchMock = routes({
      [`GET ${apiUrl("/repo-sources")}?limit=200`]: () => response([]),
      [`GET ${apiUrl(`/repo-sources/github/start?${githubCallbackQuery()}`)}`]: () =>
        response(startWire),
    });
    const user = userEvent.setup();
    mount();
    const popup = await openPopup(user);
    window.dispatchEvent(
      new MessageEvent("message", {
        origin: window.location.origin,
        data: installedWire,
        source: popup as unknown as Window,
      }),
    );
    await vi.waitFor(() => expect(popup.postMessage).toHaveBeenCalled());

    act(() => identityStore.setIdentity(identityStore.PRESETS.lab));
    window.dispatchEvent(
      new MessageEvent("message", {
        origin: window.location.origin,
        data: {
          type: "ge-github-connection",
          connection: {
            installations: [
              {
                installation_id: 169715718,
                account_login: "davidbzyk",
                account_type: "User",
                repositories: [
                  { github_repo_id: 749491727, full_name: "davidbzyk/py-trading-bot", default_branch: "main", private: false, added: true },
                ],
              },
            ],
          },
        },
        source: popup as unknown as Window,
      }),
    );

    await screen.findByText("davidbzyk/py-trading-bot");
    expect(fetchMock.mock.calls.filter(([, init]) => init?.method === "POST")).toEqual([]);
    act(() => identityStore.setIdentity(before));
  });

  it("asks for the most sources the API allows and says when it hit the cap", async () => {
    const many = Array.from({ length: 200 }, (_, index) => ({
      ...sourceWire,
      source_id: `00000000-0000-4000-8000-${String(index).padStart(12, "0")}`,
      github_repo_id: index + 1,
      full_name: `davidbzyk/repo-${index}`,
    }));
    const fetchMock = vi.fn(async (url: string) =>
      url.includes("/manifest")
        ? response({
            status: "missing",
            commit: null,
            reason: "no se.toml",
            sets: [{ path: "se.toml", status: "missing", reason: "no se.toml" }],
            full_name: "davidbzyk/Ollama",
            default_branch: "main",
          })
        : response(many),
    );
    vi.stubGlobal("fetch", fetchMock);
    mount();

    expect(
      await screen.findByText(
        "Showing the newest 200 repositories; remove some to see older ones.",
      ),
    ).toBeInTheDocument();
    expect(fetchMock.mock.calls[0][0]).toBe(
      `${apiUrl("/repo-sources")}?limit=200`,
    );
  });

  it("says why a removal failed instead of doing nothing", async () => {
    routes({
      [`GET ${apiUrl("/repo-sources")}?limit=200`]: () =>
        response([sourceWire]),
      [`GET ${apiUrl(`/repo-sources/${SOURCE}/manifest`)}`]: () =>
        response({
          status: "missing",
          commit: "871cadc",
          reason: "se.toml is not in",
          manifest: null,
          sets: [{ path: "se.toml", status: "missing", reason: "se.toml is not in" }],
          full_name: "davidbzyk/Ollama",
          default_branch: "main",
        }),
      [`DELETE ${apiUrl(`/repo-sources/${SOURCE}`)}`]: () =>
        response({ detail: "database unavailable" }, 503),
    });
    const user = userEvent.setup();
    mount();

    const row = (await screen.findByText("davidbzyk/Ollama")).closest("tr")!;
    await user.click(within(row).getByRole("button", { name: "Remove" }));

    expect(await within(row).findByRole("alert")).toHaveTextContent(
      "database unavailable",
    );
  });

  it("offers Connect again for a repository whose App was reinstalled", async () => {
    routes({
      [`GET ${apiUrl("/repo-sources")}?limit=200`]: () =>
        response([{ ...sourceWire, installation_id: 1 }]),
      [`GET ${apiUrl(`/repo-sources/${SOURCE}/manifest`)}`]: () =>
        response({
          status: "disconnected",
          commit: null,
          reason: "App removed",
          manifest: null,
          sets: [],
          full_name: "davidbzyk/Ollama",
          default_branch: "main",
        }),
    });
    mount();
    await screen.findByText("App removed on GitHub");

    window.dispatchEvent(
      new MessageEvent("message", {
        origin: window.location.origin,
        data: {
          type: "ge-github-connection",
          connection: {
            installations: [
              {
                installation_id: 169715718,
                account_login: "davidbzyk",
                account_type: "User",
                repositories: [
                  {
                    github_repo_id: 747019986,
                    full_name: "davidbzyk/Ollama",
                    default_branch: "main",
                    private: false,
                    added: false,
                  },
                ],
              },
            ],
          },
        },
      }),
    );

    expect(
      await screen.findByRole("button", { name: "Connect" }),
    ).toBeEnabled();
  });

  it("refreshes the list when a manifest read finds the repository renamed", async () => {
    const fetchMock = routes({
      [`GET ${apiUrl("/repo-sources")}?limit=200`]: () =>
        response([sourceWire]),
      [`GET ${apiUrl(`/repo-sources/${SOURCE}/manifest`)}`]: () =>
        response({
          status: "missing",
          commit: "871cadc",
          reason: "no se.toml",
          manifest: null,
          sets: [{ path: "se.toml", status: "missing", reason: "no se.toml" }],
          full_name: "davidbzyk/ollama-v2",
          default_branch: "trunk",
        }),
    });
    mount();
    await screen.findByText("no se.toml: evals/ is read");

    await vi.waitFor(() =>
      expect(
        fetchMock.mock.calls.filter(
          ([url]) => url === `${apiUrl("/repo-sources")}?limit=200`,
        ),
      ).toHaveLength(2),
    );
  });

  it("marks my orgs stale once a GitHub connection arrives, since grants changed", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => response([])));
    const client = mount();
    await screen.findByText("No repositories connected yet.");
    const invalidate = vi.spyOn(client, "invalidateQueries");

    act(() => {
      window.dispatchEvent(
        new MessageEvent("message", {
          origin: window.location.origin,
          data: {
            type: "ge-github-connection",
            connection: { installations: [] },
          },
        }),
      );
    });

    expect(invalidate).toHaveBeenCalledWith({
      queryKey: ["orgs", identityStore.getSnapshot().userId],
    });
  });

  it("keeps cached repositories and shows an alert when a refresh fails", async () => {
    let fail = false;
    routes({
      [`GET ${apiUrl("/repo-sources")}?limit=200`]: () =>
        fail ? response({ detail: "Server error" }, 500) : response([sourceWire]),
      [`GET ${apiUrl(`/repo-sources/${SOURCE}/manifest`)}`]: () =>
        response({
          status: "found",
          commit: "871cadc",
          reason: null,
          manifest: null,
          sets: [{ path: "se.toml", status: "found", reason: null }],
          full_name: "davidbzyk/Ollama",
          default_branch: "main",
        }),
    });
    const client = mount();
    expect(await screen.findByText("davidbzyk/Ollama")).toBeInTheDocument();

    fail = true;
    await act(async () => {
      await client.refetchQueries({
        queryKey: repoImportKeys.sources(identityStore.getSnapshot().userId),
      });
    });

    expect(screen.getByText("davidbzyk/Ollama")).toBeInTheDocument();
    expect(await screen.findByRole("alert")).toHaveTextContent("Server error");
  });

  it("keeps the empty-list notice and shows an alert when refreshing an empty list fails", async () => {
    let fail = false;
    routes({
      [`GET ${apiUrl("/repo-sources")}?limit=200`]: () =>
        fail ? response({ detail: "Server error" }, 500) : response([]),
    });
    const client = mount();
    expect(await screen.findByText("No repositories connected yet.")).toBeInTheDocument();

    fail = true;
    await act(async () => {
      await client.refetchQueries({
        queryKey: repoImportKeys.sources(identityStore.getSnapshot().userId),
      });
    });

    expect(screen.getByText("No repositories connected yet.")).toBeInTheDocument();
    expect(await screen.findByRole("alert")).toHaveTextContent("Server error");
  });

  it("keeps cached manifest and import history beside their alerts when refreshes fail", async () => {
    let failManifest = false;
    let failImports = false;
    routes({
      [`GET ${apiUrl("/repo-sources")}?limit=200`]: () => response([sourceWire]),
      [`GET ${apiUrl(`/repo-sources/${SOURCE}/manifest`)}`]: () =>
        failManifest
          ? response({ detail: "Manifest refresh failed" }, 500)
          : response({
              status: "found",
              commit: "871cadc",
              reason: null,
              manifest: null,
              sets: [{ path: "se.toml", status: "found", reason: null }],
              full_name: "davidbzyk/Ollama",
              default_branch: "main",
            }),
      [`GET ${apiUrl(`/repo-sources/${SOURCE}/imports`)}`]: () =>
        failImports
          ? response({ detail: "unavailable" }, 503)
          : response([importWire("done", 2)]),
    });
    const client = mount();
    const row = (await screen.findByText("davidbzyk/Ollama")).closest("tr")!;
    expect(await within(row).findByText("se.toml found")).toBeInTheDocument();
    expect(await within(row).findByText("2 of 2 read")).toBeInTheDocument();

    failManifest = true;
    failImports = true;
    await act(async () => {
      await client.refetchQueries({
        queryKey: ["repo-manifest", identityStore.getSnapshot().userId, SOURCE],
      });
      await client.refetchQueries({
        queryKey: repoImportKeys.imports(identityStore.getSnapshot().userId, SOURCE),
      });
    });

    expect(within(row).getByText("se.toml found")).toBeInTheDocument();
    expect(within(row).getByText("2 of 2 read")).toBeInTheDocument();
    const alerts = await within(row).findAllByRole("alert");
    expect(alerts.map((node) => node.textContent)).toEqual(
      expect.arrayContaining([
        expect.stringContaining("Manifest refresh failed"),
        expect.stringContaining("The import history could not be read."),
      ]),
    );
  });
});

/** Answer the sources read as *mode* says; the page keeps cached rows beside a failure alert. */
function serveRead(mode: ReadMode) {
  if (mode === "pending") {
    vi.stubGlobal("fetch", vi.fn(() => new Promise<Response>(() => undefined)));
    return;
  }
  let answered = false;
  routes({
    [`GET ${apiUrl("/repo-sources")}?limit=200`]: () => {
      const fail = mode === "failed" || (mode === "answered-then-failed" && answered);
      answered = true;
      return fail ? response({ detail: "Server error" }, 500) : response([sourceWire]);
    },
    [`GET ${apiUrl(`/repo-sources/${SOURCE}/manifest`)}`]: () => response({ status: "found", commit: null, reason: null, manifest: null, sets: [], full_name: "davidbzyk/Ollama", default_branch: "main" }),
  });
}

/** How each row of the shared mark table puts the sources read in its state. */
const MARK_STATES = queryMarkStates({
  serve: serveRead,
  open,
  key: repoImportKeys.sources(identityStore.PRESETS.contributor.userId),
  url: "/settings?section=repositories",
  loaded: () => screen.findByText("davidbzyk/Ollama"),
  failed: () => screen.findByText("Server error"),
});

it("has an arrangement for every settings-repositories row of the mark table", () => {
  expect(Object.keys(MARK_STATES).sort()).toEqual(markCases("settings-repositories").map((row) => row.state).sort());
});

it.each(markCases("settings-repositories"))("sends $marks page_load with $state", async ({ state, marks }) => {
  identityStore.setIdentity(identityStore.PRESETS.contributor);
  visitFresh("/settings?section=repositories");
  await MARK_STATES[state]!();
  if (marks) await waitFor(() => expect(loads()).toHaveLength(marks));
  else expect(loads()).toEqual([]);
});
