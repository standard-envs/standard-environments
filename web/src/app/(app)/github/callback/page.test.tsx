import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { renderToString } from "react-dom/server";
import { afterEach, describe, expect, it, vi } from "vitest";

import { apiUrl } from "@/data/test-support";

const search = { value: new URLSearchParams() };
vi.mock("next/navigation", () => ({ useSearchParams: () => search.value }));

import GithubCallbackPage from "./page";

/** A fetch Response with this JSON payload and status. */
function response(payload: unknown, status = 200): Response {
  return {
    ok: status >= 200 && status < 300,
    status,
    json: async () => payload,
  } as Response;
}

/** `GithubConnectRead` as `routers/repo_sources.py` returns it. */
const connectionWire = {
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

/** GitHub's return after a repository change on the installation's settings page, as
 *  recorded on 2026-10-29: no `state`. */
const INSTALL_RETURN = "code=c0de&installation_id=169715718&setup_action=update";

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("GitHub callback", () => {
  it("connects with GitHub's code and state, then connects a picked repository", async () => {
    search.value = new URLSearchParams("code=c0de&state=1.abc");
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(response(connectionWire))
      .mockResolvedValueOnce(
        response(
          {
            source_id: "9b2f9c1e-3f0a-4a8e-9a55-2f4f5d0e6c11",
            installation_id: 169715718,
            github_repo_id: 747019986,
            full_name: "davidbzyk/Ollama",
            default_branch: "main",
            manifest_path: "se.toml",
            created_at: "2026-10-09T18:00:00Z",
            benchmarks: [],
          },
          201,
        ),
      );
    vi.stubGlobal("fetch", fetchMock);
    const user = userEvent.setup();

    render(<GithubCallbackPage />);
    await user.click(await screen.findByRole("button", { name: "Connect" }));

    expect(fetchMock.mock.calls[0][0]).toBe(
      apiUrl("/repo-sources/github/connect"),
    );
    expect(JSON.parse(fetchMock.mock.calls[0][1].body)).toEqual({
      code: "c0de",
      state: "1.abc",
    });
    expect(JSON.parse(fetchMock.mock.calls[1][1].body)).toEqual({
      installation_id: 169715718,
      github_repo_id: 747019986,
    });
    expect(
      await screen.findByRole("button", { name: "Connected" }),
    ).toBeDisabled();
  });

  it("lists a connection from an API that does not send `added` yet", async () => {
    search.value = new URLSearchParams("code=c0de&state=1.abc");
    const withoutAdded = {
      installations: [
        {
          ...connectionWire.installations[0],
          repositories: [
            {
              github_repo_id: 747019986,
              full_name: "davidbzyk/Ollama",
              default_branch: "main",
              private: false,
            },
          ],
        },
      ],
    };
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(response(withoutAdded)));

    render(<GithubCallbackPage />);

    expect(
      await screen.findByRole("button", { name: "Connect" }),
    ).toBeInTheDocument();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("pushes a benchmark's pull request when the state names one, not a connection", async () => {
    const benchmark = "6d0c1a52-3f9e-4c47-9a40-6f0f6b1f2a11";
    search.value = new URLSearchParams(`code=c0de&state=pr.${benchmark}.1.mac`);
    const fetchMock = vi.fn().mockResolvedValue(
      response({
        number: 7,
        url: "https://github.com/davidbzyk/code_review_private/pull/7",
        branch: "ge/prompts/6d0c1a52-1234567",
        commit: "c".repeat(40),
        files: ["src/plugin/skills/review-orchestrator/SKILL.md"],
      }),
    );
    vi.stubGlobal("fetch", fetchMock);

    render(<GithubCallbackPage />);

    const link = await screen.findByRole("link", { name: "Pull request #7" });
    expect(link).toHaveAttribute("href", "https://github.com/davidbzyk/code_review_private/pull/7");
    expect(fetchMock.mock.calls[0][0]).toBe(
      apiUrl(`/custom-benchmarks/${benchmark}/prompts/pull-request`),
    );
    expect(JSON.parse(fetchMock.mock.calls[0][1].body)).toEqual({
      code: "c0de",
      state: `pr.${benchmark}.1.mac`,
    });
    expect(screen.getByRole("link", { name: "Back to the benchmark's prompts" })).toHaveAttribute(
      "href",
      `/benchmarks/custom/${benchmark}?view=prompts`,
    );
  });

  it("refuses a pull-request state whose benchmark is not an id, and calls nothing", async () => {
    search.value = new URLSearchParams("code=c0de&state=pr.../../repo-sources.1.mac");
    const fetchMock = vi.fn();
    vi.stubGlobal("fetch", fetchMock);

    render(<GithubCallbackPage />);

    expect(screen.getByRole("alert")).toHaveTextContent("not a pull request sign-in");
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("says so when GitHub returned no sign-in, and calls nothing", async () => {
    search.value = new URLSearchParams("error=access_denied");
    const fetchMock = vi.fn();
    vi.stubGlobal("fetch", fetchMock);

    render(<GithubCallbackPage />);

    expect(screen.getByRole("alert")).toHaveTextContent(
      "did not return a sign-in",
    );
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("says GitHub returned no sign-in on its first render, not checking", () => {
    search.value = new URLSearchParams("error=access_denied");

    const html = renderToString(<GithubCallbackPage />);

    expect(html).toContain("did not return a sign-in");
    expect(html).not.toContain("checking with GitHub");
  });

  it("shows the API's refusal, such as a state from another account", async () => {
    search.value = new URLSearchParams("code=c0de&state=forged");
    vi.stubGlobal(
      "fetch",
      vi
        .fn()
        .mockResolvedValue(
          response(
            { detail: "start connecting GitHub from this account" },
            403,
          ),
        ),
    );

    render(<GithubCallbackPage />);

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "start connecting GitHub from this account",
    );
  });

  it("offers the install when the App is on no account the user uses", async () => {
    search.value = new URLSearchParams("code=c0de&state=1.abc");
    const assign = vi.fn();
    vi.stubGlobal("location", { ...window.location, assign });
    vi.stubGlobal(
      "fetch",
      vi
        .fn()
        .mockResolvedValueOnce(response({ installations: [] }))
        .mockResolvedValueOnce(
          response({
            authorize_url:
              "https://github.com/login/oauth/authorize?client_id=Iv23li&state=2.def",
            install_url:
              "https://github.com/apps/ge-dev/installations/new?state=2.def",
          }),
        ),
    );
    const user = userEvent.setup();

    render(<GithubCallbackPage />);
    await user.click(
      await screen.findByRole("button", { name: "Install on GitHub" }),
    );

    expect(assign).toHaveBeenCalledWith(
      "https://github.com/apps/ge-dev/installations/new?state=2.def",
    );
  });

  it("in the popup, closes once the opener acknowledges the connection", async () => {
    search.value = new URLSearchParams("code=c0de&state=1.abc");
    const close = vi.fn();
    const opener = {
      closed: false,
      postMessage: vi.fn(() =>
        window.dispatchEvent(
          new MessageEvent("message", {
            origin: window.location.origin,
            data: { type: "ge-github-connection-ack" },
          }),
        ),
      ),
    };
    vi.stubGlobal("opener", opener);
    vi.stubGlobal("close", close);
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(response(connectionWire)));

    render(<GithubCallbackPage />);

    await vi.waitFor(() => expect(close).toHaveBeenCalled());
    expect(opener.postMessage).toHaveBeenCalledWith(
      { type: "ge-github-connection", connection: connectionWire },
      window.location.origin,
    );
  });

  it("keeps the popup open with the picker when the opener never answers", async () => {
    search.value = new URLSearchParams("code=c0de&state=1.abc");
    const close = vi.fn();
    vi.stubGlobal("opener", { closed: false, postMessage: vi.fn() });
    vi.stubGlobal("close", close);
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(response(connectionWire)));

    render(<GithubCallbackPage />);

    expect(
      await screen.findByRole("button", { name: "Connect" }, { timeout: 3000 }),
    ).toBeInTheDocument();
    expect(close).not.toHaveBeenCalled();
  });

  it("says the connection is handed over, not still checking, when the browser keeps the popup open", async () => {
    search.value = new URLSearchParams("code=c0de&state=1.abc");
    const opener = {
      closed: false,
      postMessage: vi.fn(() =>
        window.dispatchEvent(
          new MessageEvent("message", {
            origin: window.location.origin,
            data: { type: "ge-github-connection-ack" },
          }),
        ),
      ),
    };
    vi.stubGlobal("opener", opener);
    vi.stubGlobal("close", vi.fn());
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(response(connectionWire)));

    render(<GithubCallbackPage />);

    expect(
      await screen.findByText(/you can close this window/),
    ).toBeInTheDocument();
    expect(screen.queryByText("checking with GitHub…")).toBeNull();
  });

  it("hands an install return to its opener and spends no code", async () => {
    search.value = new URLSearchParams(INSTALL_RETURN);
    const postMessage = vi.fn();
    const opener = { closed: false, postMessage };
    postMessage.mockImplementation(() =>
      window.dispatchEvent(
        new MessageEvent("message", {
          origin: "http://localhost:3011",
          data: { type: "ge-github-installed-ack" },
          source: opener as unknown as Window,
        }),
      ),
    );
    vi.stubGlobal("opener", opener);
    const fetchMock = vi.fn();
    vi.stubGlobal("fetch", fetchMock);

    render(<GithubCallbackPage />);

    expect(
      await screen.findByText(/Back to GitHub sign-in/),
    ).toBeInTheDocument();
    expect(postMessage).toHaveBeenCalledWith(
      { type: "ge-github-installed", installationId: 169715718, setupAction: "update" },
      "*",
    );
    await new Promise((resolve) => setTimeout(resolve, 1200));
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("signs in again in place when no opener takes an install return", async () => {
    search.value = new URLSearchParams(INSTALL_RETURN);
    const assign = vi.fn();
    vi.stubGlobal("location", { ...window.location, assign });
    vi.stubGlobal("opener", { closed: false, postMessage: vi.fn() });
    const fetchMock = vi.fn().mockResolvedValue(
      response({
        authorize_url:
          "https://github.com/login/oauth/authorize?client_id=Iv23li&state=2.def",
        install_url: "https://github.com/apps/ge-dev/installations/new?state=2.def",
      }),
    );
    vi.stubGlobal("fetch", fetchMock);

    render(<GithubCallbackPage />);

    await vi.waitFor(
      () =>
        expect(assign).toHaveBeenCalledWith(
          "https://github.com/login/oauth/authorize?client_id=Iv23li&state=2.def",
        ),
      { timeout: 3000 },
    );
    expect(String(fetchMock.mock.calls[0][0])).toContain("/repo-sources/github/start");
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("drops the sign-in status when the API cannot start the in-place sign-in", async () => {
    search.value = new URLSearchParams(INSTALL_RETURN);
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(response({ detail: "GitHub App is not configured" }, 503)),
    );

    render(<GithubCallbackPage />);

    expect(await screen.findByRole("alert")).toHaveTextContent("GitHub App is not configured");
    expect(screen.queryByText("Back to GitHub sign-in…")).toBeNull();
  });

  it("signs nothing in once the user has left the page before the opener answers", async () => {
    search.value = new URLSearchParams(INSTALL_RETURN);
    const assign = vi.fn();
    vi.stubGlobal("location", { ...window.location, assign });
    vi.stubGlobal("opener", { closed: false, postMessage: vi.fn() });
    const fetchMock = vi.fn();
    vi.stubGlobal("fetch", fetchMock);

    const { unmount } = render(<GithubCallbackPage />);
    unmount();
    await new Promise((resolve) => setTimeout(resolve, 1200));

    expect(fetchMock).not.toHaveBeenCalled();
    expect(assign).not.toHaveBeenCalled();
  });

  it("as a full page, runs GitHub's repository picker in this window and promises a listing", async () => {
    search.value = new URLSearchParams("code=c0de&state=1.abc");
    const assign = vi.fn();
    vi.stubGlobal("location", { ...window.location, assign });
    const open = vi.fn(() => ({ location: { href: "" }, focus: vi.fn(), close: vi.fn() }));
    vi.stubGlobal("open", open);
    vi.stubGlobal(
      "fetch",
      vi
        .fn()
        .mockResolvedValueOnce(response(connectionWire))
        .mockResolvedValueOnce(
          response({
            authorize_url:
              "https://github.com/login/oauth/authorize?client_id=Iv23li&state=2.def",
            install_url: "https://github.com/apps/ge-dev/installations/new?state=2.def",
          }),
        ),
    );
    const user = userEvent.setup();

    render(<GithubCallbackPage />);
    await user.click(
      await screen.findByRole("button", { name: "Choose repositories on GitHub" }),
    );

    expect(
      screen.getByText("Repositories you pick there are listed here when you come back."),
    ).toBeInTheDocument();
    await vi.waitFor(() =>
      expect(assign).toHaveBeenCalledWith(
        "https://github.com/apps/ge-dev/installations/new?state=2.def",
      ),
    );
    expect(open).not.toHaveBeenCalled();
  });

  it("inside the GitHub popup, installs by navigating that window, not re-opening itself", async () => {
    search.value = new URLSearchParams("code=c0de&state=1.abc");
    const assign = vi.fn();
    const open = vi.fn(() => ({
      location: { href: "" },
      focus: vi.fn(),
      close: vi.fn(),
    }));
    vi.stubGlobal("location", { ...window.location, assign });
    vi.stubGlobal("open", open);
    vi.stubGlobal("name", "ge-github");
    vi.stubGlobal(
      "fetch",
      vi
        .fn()
        .mockResolvedValueOnce(response({ installations: [] }))
        .mockResolvedValueOnce(
          response({
            authorize_url:
              "https://github.com/login/oauth/authorize?client_id=Iv23li&state=2.def",
            install_url:
              "https://github.com/apps/ge-dev/installations/new?state=2.def",
          }),
        ),
    );
    const user = userEvent.setup();

    render(<GithubCallbackPage />);
    await user.click(
      await screen.findByRole("button", { name: "Install on GitHub" }),
    );

    await vi.waitFor(() =>
      expect(assign).toHaveBeenCalledWith(
        "https://github.com/apps/ge-dev/installations/new?state=2.def",
      ),
    );
    expect(open).not.toHaveBeenCalled();
  });

  it("sets the Connect GitHub title when a PR state returns without a code", async () => {
    search.value = new URLSearchParams(
      "error=access_denied&state=pr.9b2f9c1e-3f0a-4a8e-9a55-2f4f5d0e6c11.abc",
    );
    document.title = "";

    render(<GithubCallbackPage />);

    expect(
      await screen.findByRole("heading", { name: "Connect GitHub repositories" }),
    ).toBeInTheDocument();
    expect(document.title).toBe("Connect GitHub — Standard Environments");
  });
});
