import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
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
        },
      ],
    },
  ],
};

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
            manifest_path: "ge.toml",
            created_at: "2026-10-09T18:00:00Z",
            benchmark_id: null,
            current_import_id: null,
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

  it("says so when GitHub returned no sign-in, and calls nothing", async () => {
    search.value = new URLSearchParams("setup_action=install");
    const fetchMock = vi.fn();
    vi.stubGlobal("fetch", fetchMock);

    render(<GithubCallbackPage />);

    expect(screen.getByRole("alert")).toHaveTextContent(
      "did not return a sign-in",
    );
    expect(fetchMock).not.toHaveBeenCalled();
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
});
