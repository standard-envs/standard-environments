import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import {
  DatabaseForm,
  type DatabaseSavePayload,
} from "@/components/workflow-database";
import type { SavedDatabase } from "@/data/refinement-client";
import { liveWrapper } from "@/lib/live-events.test-support";

const KEY = {
  tailnet_id: "7a000000-0000-4000-8000-000000000001",
  label: "mac",
  saved_at: "2026-12-01T12:00:00Z",
};

const SAVED: SavedDatabase = {
  lane: "",
  host: "davids-macbook-pro-2.tail4e125c.ts.net",
  port: 5432,
  database: "lanes",
  login: "lanes_reader",
  tailnet_id: KEY.tailnet_id,
  ca_certificate: null,
};

/** Render the form against a stubbed Tailscale key list and capture each save. */
function mount(saved?: SavedDatabase) {
  const saves: {
    body: DatabaseSavePayload & { password: string };
    refused: () => void;
  }[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => new Response(JSON.stringify([KEY]))),
  );
  const save = { isPending: false, isError: false, error: null };
  const { Wrapper } = liveWrapper();
  render(
    <DatabaseForm
      saved={saved}
      userId="user-1"
      save={save}
      onSave={(body, refused) => saves.push({ body, refused })}
      onCancel={() => undefined}
    />,
    { wrapper: Wrapper },
  );
  return saves;
}

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("DatabaseForm connection string", () => {
  it("opens a fresh form on one connection string", () => {
    mount();
    expect(screen.getByLabelText("Connection string")).toBeInTheDocument();
    expect(screen.queryByLabelText("Server name")).toBeNull();
    expect(screen.queryByLabelText("Password")).toBeNull();
  });

  it("submits a Tailscale URI with no password and selects Tailscale", async () => {
    const user = userEvent.setup();
    const saves = mount();
    fireEvent.change(screen.getByLabelText("Connection string"), {
      target: {
        value:
          "postgresql://lanes_reader@davids-macbook-pro-2.tail4e125c.ts.net:5432/lanes",
      },
    });
    await user.click(screen.getByRole("button", { name: "Save" }));
    // The first click only reveals the key picker; nothing is saved before a key is chosen.
    expect(saves).toHaveLength(0);
    expect(screen.getByRole("alert")).toHaveTextContent("Choose the Tailscale key");
    const picker = await screen.findByLabelText("Tailscale key");
    expect(picker).toBeInTheDocument();
    await user.selectOptions(picker, KEY.tailnet_id);
    expect(picker).toHaveValue(KEY.tailnet_id);
    await user.click(screen.getByRole("button", { name: "Save" }));
    // The first click saved nothing: the key was not chosen yet, so the browser
    // stopped the form. This click is the one that sends.
    expect(saves.at(-1)?.body).toMatchObject({
      host: "davids-macbook-pro-2.tail4e125c.ts.net",
      port: 5432,
      database: "lanes",
      login: "lanes_reader",
      password: "",
      tailnet_id: KEY.tailnet_id,
    });
  });

  it("asks for a password on a public host and strips it after a refusal", async () => {
    const user = userEvent.setup();
    const saves = mount();
    const input = screen.getByLabelText("Connection string");
    fireEvent.change(input, {
      target: { value: "postgresql://reader@db.example.com:5432/lanes" },
    });
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "needs a password",
    );
    expect(saves).toHaveLength(0);

    const secret = ["super", "secret"].join("-");
    fireEvent.change(input, {
      target: {
        value: `postgresql://reader:${secret}@db.example.com:5432/lanes`,
      },
    });
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(saves[0].body.password).toBe(secret);
    act(() => saves[0].refused());
    expect(screen.getByLabelText("Connection string")).toHaveValue(
      "postgresql://reader@db.example.com:5432/lanes",
    );
    expect(
      (screen.getByLabelText("Connection string") as HTMLInputElement).value,
    ).not.toContain(secret);
  });

  it("keeps the parsed values when switching to separate fields and back", async () => {
    const user = userEvent.setup();
    mount();
    fireEvent.change(screen.getByLabelText("Connection string"), {
      target: { value: "postgresql://reader:pw@db.example.com:5433/lanes" },
    });
    await user.click(
      screen.getByRole("button", { name: "Enter fields separately" }),
    );
    expect(screen.getByLabelText("Server name")).toHaveValue("db.example.com");
    expect(screen.getByLabelText("Port")).toHaveValue(5433);
    expect(screen.getByLabelText("Database name")).toHaveValue("lanes");
    expect(screen.getByLabelText("Login")).toHaveValue("reader");
    expect(screen.getByLabelText("Password")).toHaveValue("pw");
    await user.click(
      screen.getByRole("button", { name: "Use a connection string" }),
    );
    expect(screen.getByLabelText("Connection string")).toHaveValue(
      "postgresql://reader@db.example.com:5433/lanes",
    );
    // The password stays in the field and comes back, never in the shown string.
    await user.click(screen.getByRole("button", { name: "Enter fields separately" }));
    expect(screen.getByLabelText("Password")).toHaveValue("pw");
  });

  it("fills every field when a URI is pasted into Server name", async () => {
    const user = userEvent.setup();
    mount();
    await user.click(
      screen.getByRole("button", { name: "Enter fields separately" }),
    );
    fireEvent.change(screen.getByLabelText("Server name"), {
      target: {
        value: "postgresql://lanes_reader@box.tail123.ts.net:5432/lanes",
      },
    });
    expect(screen.getByLabelText("Server name")).toHaveValue(
      "box.tail123.ts.net",
    );
    expect(screen.getByLabelText("Database name")).toHaveValue("lanes");
    expect(screen.getByLabelText("Login")).toHaveValue("lanes_reader");
    expect(screen.getByLabelText("Reached by")).toHaveValue("tailscale");
    expect(screen.getByLabelText("Password (optional)")).toHaveValue("");
  });

  it("opens a saved connection on its fields and saves it again with no password over Tailscale", async () => {
    const user = userEvent.setup();
    const saves = mount(SAVED);
    expect(screen.queryByLabelText("Connection string")).toBeNull();
    expect(screen.getByLabelText("Server name")).toHaveValue(SAVED.host);
    expect(screen.getByLabelText("Password (optional)")).toHaveValue("");
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(saves[0].body).toMatchObject({
      host: SAVED.host,
      password: "",
      tailnet_id: KEY.tailnet_id,
    });
  });
});
