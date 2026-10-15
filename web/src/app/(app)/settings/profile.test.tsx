import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { apiUrl } from "@/data/test-support";
import * as identityStore from "@/lib/identity-store";

import { Profile } from "./profile";

const SAVED = {
  profile_complete: true,
  first_name: "Ada",
  last_name: "Lovelace",
  github_username: "ada",
  linkedin_url: "https://www.linkedin.com/in/ada",
  website_url: "https://ada.example",
  display_name: "Ada Lovelace",
  email: "ada@example.com",
  role: "contributor",
};
const EMPTY = {
  profile_complete: false,
  first_name: null,
  last_name: null,
  github_username: null,
  linkedin_url: null,
  website_url: null,
  display_name: null,
  email: null,
  role: "contributor",
};

function response(payload: unknown, status = 200): Response {
  return {
    ok: status >= 200 && status < 300,
    status,
    json: async () => payload,
  } as Response;
}

type Answer = (init: RequestInit | undefined) => Response;

/** Routes each request by method and path, and records every call. */
function stubApi(routes: Record<string, Answer>) {
  const calls: { key: string; body: unknown }[] = [];
  const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
    const method = init?.method ?? "GET";
    const key = `${method} ${url.replace(apiUrl(""), "")}`;
    calls.push({ key, body: init?.body ? JSON.parse(init.body as string) : undefined });
    const answer = routes[key];
    if (!answer) throw new Error(`unexpected request: ${key}`);
    return answer(init);
  });
  vi.stubGlobal("fetch", fetchMock);
  return calls;
}

function mount() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  render(
    <QueryClientProvider client={queryClient}>
      <Profile />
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

describe("Profile", () => {
  it("fills the five fields from a saved profile and shows the email as text", async () => {
    const calls = stubApi({ "GET /settings/profile": () => response(SAVED) });
    mount();

    expect(await screen.findByDisplayValue("Ada")).toBe(screen.getByLabelText("First name"));
    expect(screen.getByLabelText("Last name")).toHaveValue("Lovelace");
    expect(screen.getByLabelText("GitHub")).toHaveValue("ada");
    expect(screen.getByLabelText("LinkedIn")).toHaveValue("https://www.linkedin.com/in/ada");
    expect(screen.getByLabelText("Website")).toHaveValue("https://ada.example");
    expect(screen.getByText("ada@example.com")).toBeInTheDocument();
    expect(screen.queryByDisplayValue("ada@example.com")).not.toBeInTheDocument();
    expect(calls.map((call) => call.key)).toEqual(["GET /settings/profile"]);
  });

  it("says where the name is shown, beside the name fields", async () => {
    stubApi({ "GET /settings/profile": () => response(SAVED) });
    mount();

    expect(
      await screen.findByText(
        /shown to every signed-in member: on runs you launch and on dataset leaderboards/,
      ),
    ).toBeInTheDocument();
  });

  it("saves the five typed fields, never an email, and sends a cleared field as blank", async () => {
    const calls = stubApi({
      "GET /settings/profile": () => response(SAVED),
      "PUT /settings/profile": () =>
        response({ ...SAVED, first_name: "Augusta", github_username: null }),
    });
    const user = userEvent.setup();
    mount();

    const save = await screen.findByRole("button", { name: "Save" });
    await screen.findByDisplayValue("Ada");
    expect(save).toBeDisabled();
    await user.clear(screen.getByLabelText("First name"));
    await user.type(screen.getByLabelText("First name"), "Augusta");
    await user.clear(screen.getByLabelText("GitHub"));
    await user.click(save);

    expect(await screen.findByDisplayValue("Augusta")).toBeInTheDocument();
    expect(calls.at(-1)).toEqual({
      key: "PUT /settings/profile",
      body: {
        first_name: "Augusta",
        last_name: "Lovelace",
        github_username: "",
        linkedin_url: "https://www.linkedin.com/in/ada",
        website_url: "https://ada.example",
      },
    });
    await waitFor(() => expect(screen.getByRole("button", { name: "Save" })).toBeDisabled());
  });

  it("shows a refusal beside the field the API names and keeps what was typed", async () => {
    stubApi({
      "GET /settings/profile": () => response(SAVED),
      "PUT /settings/profile": () =>
        response(
          {
            detail: [
              {
                loc: ["body", "website_url"],
                msg: "Website must be a link that starts with https://",
              },
            ],
          },
          422,
        ),
    });
    const user = userEvent.setup();
    mount();

    const website = await screen.findByLabelText("Website");
    await screen.findByDisplayValue("https://ada.example");
    await user.clear(website);
    await user.type(website, "javascript:alert(1)");
    await user.click(screen.getByRole("button", { name: "Save" }));

    const refusal = await screen.findByText("Website must be a link that starts with https://");
    expect(website).toHaveAccessibleDescription(refusal.textContent ?? "");
    expect(website).toHaveValue("javascript:alert(1)");
    expect(screen.getByLabelText("First name")).toHaveValue("Ada");
  });

  it("shows the email the profile read returns and makes no other request", async () => {
    const calls = stubApi({
      "GET /settings/profile": () => response({ ...EMPTY, email: "friend@example.com" }),
    });
    mount();

    expect(await screen.findByText("friend@example.com")).toBeInTheDocument();
    expect(calls.map((call) => call.key)).toEqual(["GET /settings/profile"]);
  });

  it("says no email is available when none is stored, and keeps the form usable", async () => {
    const calls = stubApi({ "GET /settings/profile": () => response(EMPTY) });
    const user = userEvent.setup();
    mount();

    expect(await screen.findByText("No email is available for this account.")).toBeInTheDocument();
    await user.type(screen.getByLabelText("First name"), "Ada");
    expect(screen.getByRole("button", { name: "Save" })).toBeEnabled();
    expect(calls.filter((call) => call.key.startsWith("POST"))).toHaveLength(0);
  });

  it("starts over for another account: no carried edits, and its own profile read", async () => {
    const calls = stubApi({ "GET /settings/profile": () => response(EMPTY) });
    const user = userEvent.setup();
    mount();

    await screen.findByText("No email is available for this account.");
    await user.type(screen.getByLabelText("First name"), "Zed");
    act(() => identityStore.setIdentity(identityStore.PRESETS.admin));

    await waitFor(() => expect(screen.getByLabelText("First name")).toHaveValue(""));
    await waitFor(() =>
      expect(calls.filter((call) => call.key === "GET /settings/profile")).toHaveLength(2),
    );
  });

  it("marks names and leaderboard credits stale after a save", async () => {
    stubApi({
      "GET /settings/profile": () => response(SAVED),
      "PUT /settings/profile": () => response({ ...SAVED, first_name: "Augusta" }),
    });
    const user = userEvent.setup();
    const queryClient = mount();
    const names = ["person-names", "dev-admin"];
    const leaderboard = ["dataset", "3ca16ac3", "dev-contributor", "leaderboard", 20];
    queryClient.setQueryData(names, new Map());
    queryClient.setQueryData(leaderboard, null);

    await screen.findByDisplayValue("Ada");
    await user.type(screen.getByLabelText("First name"), "x");
    await user.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() => expect(queryClient.getQueryState(names)?.isInvalidated).toBe(true));
    expect(queryClient.getQueryState(leaderboard)?.isInvalidated).toBe(true);
  });
});


it("requires first and last name before submitting the profile, and only them", async () => {
  // Browser validation stops incomplete profiles before the save request.
  const calls = stubApi({ "GET /settings/profile": () => {
    // Start with a profile that still needs the required identity fields.
    return response(EMPTY);
  } });
  const user = userEvent.setup();
  mount();
  await screen.findByText("No email is available for this account.");
  expect(screen.getByLabelText("First name")).toBeRequired();
  expect(screen.getByLabelText("Last name")).toBeRequired();
  expect(screen.getByLabelText("LinkedIn")).not.toBeRequired();
  expect(screen.getByLabelText("GitHub")).not.toBeRequired();
  await user.type(screen.getByLabelText("First name"), "Ada");
  await user.click(screen.getByRole("button", { name: "Save" }));
  expect(calls.filter((call) => {
    // Count only attempted writes, excluding the initial profile read.
    return call.key.startsWith("PUT");
  })).toHaveLength(0);
});
