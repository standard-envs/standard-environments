import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import { DatabaseForm } from "@/components/workflow-database";
import type { DatabaseWrite, SavedDatabase } from "@/data/refinement-client";
import { liveWrapper } from "@/lib/live-events.test-support";

const KEY = {
  tailnet_id: "7a000000-0000-4000-8000-000000000001",
  label: "mac",
  saved_at: "2026-12-01T12:00:00Z",
};

const SAVED: SavedDatabase = {
  lane: "",
  host: "box.tail123.ts.net",
  port: 5432,
  database: "lanes",
  login: "lanes_reader",
  tailnet_id: KEY.tailnet_id,
  ca_certificate: null,
};

/** Render the form against a stubbed Tailscale key list and capture each save. */
function mount(saved?: SavedDatabase, isPending = false) {
  const saves: {
    body: DatabaseWrite;
    refused: () => void;
  }[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => new Response(JSON.stringify([KEY]))),
  );
  const save = { reset: vi.fn(), isPending, isError: false, error: null };
  const { Wrapper } = liveWrapper();
  render(
    <DatabaseForm
      saved={saved}
      userId="user-1"
      target={{ workflowId: "wf", workflowName: "Test", lane: "" }}
      save={save}
      onSave={(body, refused) => {
        if ("password" in body) saves.push({ body, refused });
      }}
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
  it("prevents replacing a URI while its save is pending", () => {
    mount(undefined, true);
    expect(screen.getByLabelText("Connection string")).toBeDisabled();
    expect(screen.getByRole("button", { name: "Enter fields separately" })).toBeDisabled();
    expect(screen.getByLabelText("Reached by")).toBeDisabled();
  });

  it("prevents replacing separate credentials while their save is pending", () => {
    mount(SAVED, true);
    expect(screen.getByLabelText("Password (optional)")).toBeDisabled();
    expect(screen.getByLabelText("Server name")).toBeDisabled();
    expect(screen.getByRole("button", { name: "Use a connection string" })).toBeDisabled();
  });

  it.each(["new connection", "saved connection", "Server name"])(
    "imports public fields before asking for a password via %s",
    async (path) => {
      const user = userEvent.setup();
      const saves = mount(path === "new connection" ? undefined : SAVED);
      const uri = "postgresql://reader@db.example.com:5433/reports?sslmode=require";
      if (path !== "new connection") {
        fireEvent.change(screen.getByLabelText("Password (optional)"), {
          target: { value: "previous" },
        });
      }
      if (path === "Server name") {
        fireEvent.change(screen.getByLabelText("Server name"), {
          target: { value: uri },
        });
      } else {
        if (path === "saved connection") {
          await user.click(screen.getByRole("button", { name: "Use a connection string" }));
        }
        fireEvent.change(screen.getByLabelText("Connection string"), {
          target: { value: uri },
        });
        await user.click(screen.getByRole("button", { name: "Enter fields separately" }));
      }
      expect(screen.getByLabelText("Server name")).toHaveValue("db.example.com");
      expect(screen.getByLabelText("Port")).toHaveValue(5433);
      expect(screen.getByLabelText("Database name")).toHaveValue("reports");
      expect(screen.getByLabelText("Login")).toHaveValue("reader");
      expect(screen.getByLabelText("Reached by")).toHaveValue("public");
      const password = screen.getByLabelText("Password");
      expect(password).toHaveValue("");
      expect(password).toBeRequired();
      await user.click(screen.getByRole("button", { name: "Save" }));
      expect(saves).toHaveLength(0);
      fireEvent.change(password, { target: { value: "replacement" } });
      await user.click(screen.getByRole("button", { name: "Save" }));
      expect(saves[0].body).toEqual({
        host: "db.example.com",
        port: 5433,
        database: "reports",
        login: "reader",
        password: "replacement",
        tailnet_id: null,
        ca_certificate: null,
      });
    },
  );

  it("masks the URI unless revealed and resets visibility on refusal and mode change", async () => {
    const user = userEvent.setup();
    const saves = mount();
    const input = screen.getByLabelText("Connection string");
    expect(input).toHaveAttribute("type", "password");
    const uri = "postgresql://reader@db.example.com/lanes";
    fireEvent.change(input, {
      target: { value: uri.replace("@", ":example@") + "?pass%77ord=x" },
    });
    await user.click(screen.getByRole("button", { name: "Show", pressed: false }));
    expect(input).toHaveAttribute("type", "text");
    await user.click(screen.getByRole("button", { name: "Hide", pressed: true }));
    expect(input).toHaveAttribute("type", "password");
    expect(saves).toHaveLength(0);

    await user.click(screen.getByRole("button", { name: "Show" }));
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(input).toHaveAttribute("type", "password");
    act(() => saves[0].refused());
    expect(input).toHaveValue(uri);
    expect(input).toHaveAttribute("type", "password");

    await user.click(screen.getByRole("button", { name: "Show" }));
    await user.click(screen.getByRole("button", { name: "Enter fields separately" }));
    await user.click(screen.getByRole("button", { name: "Use a connection string" }));
    expect(screen.getByLabelText("Connection string")).toHaveAttribute("type", "password");
  });

  it("offers a key before saving a Tailscale URI ending in a DNS dot", async () => {
    const user = userEvent.setup();
    const saves = mount();
    fireEvent.change(screen.getByLabelText("Connection string"), {
      target: { value: "postgresql://reader@Box.TS.net./lanes" },
    });
    expect(screen.getByLabelText("Reached by")).toHaveValue("tailscale");
    const key = await screen.findByRole("option", { name: /mac/ });
    await user.selectOptions(screen.getByLabelText("Tailscale key"), key);
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(saves[0].body).toMatchObject({
      host: "box.ts.net.",
      tailnet_id: KEY.tailnet_id,
      password: "",
    });
  });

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
        value: "postgresql://lanes_reader@box.tail123.ts.net:5432/lanes",
      },
    });
    await user.click(screen.getByRole("button", { name: "Save" }));
    // The first click only reveals the key picker; nothing is saved before a key is chosen.
    // Typing the URI already selects Tailscale, so Save is held by the key picker.
    expect(saves).toHaveLength(0);
    expect(screen.getByLabelText("Tailscale key")).toBeInTheDocument();
    const picker = await screen.findByLabelText("Tailscale key");
    expect(picker).toBeInTheDocument();
    await user.selectOptions(picker, KEY.tailnet_id);
    expect(picker).toHaveValue(KEY.tailnet_id);
    await user.click(screen.getByRole("button", { name: "Save" }));
    // The first click saved nothing: the key was not chosen yet, so the browser
    // stopped the form. This click is the one that sends.
    expect(saves.at(-1)?.body).toMatchObject({
      host: "box.tail123.ts.net",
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
    await user.click(
      screen.getByRole("button", { name: "Enter fields separately" }),
    );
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

  it("drops the old password when a replacement URI names another host", async () => {
    const user = userEvent.setup();
    mount();
    await user.click(
      screen.getByRole("button", { name: "Enter fields separately" }),
    );
    fireEvent.change(screen.getByLabelText("Server name"), {
      target: { value: "db.example.com" },
    });
    fireEvent.change(screen.getByLabelText("Password"), {
      target: { value: "old-secret" },
    });
    await user.click(
      screen.getByRole("button", { name: "Use a connection string" }),
    );
    fireEvent.change(screen.getByLabelText("Connection string"), {
      target: { value: "postgresql://lanes_reader@box.tail123.ts.net/lanes" },
    });
    await user.click(
      screen.getByRole("button", { name: "Enter fields separately" }),
    );
    expect(screen.getByLabelText("Server name")).toHaveValue(
      "box.tail123.ts.net",
    );
    expect(screen.getByLabelText("Password (optional)")).toHaveValue("");
  });

  it("sends the typed password after switching a public connection to the string", async () => {
    const user = userEvent.setup();
    const saves = mount();
    await user.click(
      screen.getByRole("button", { name: "Enter fields separately" }),
    );
    fireEvent.change(screen.getByLabelText("Server name"), {
      target: { value: "db.example.com" },
    });
    fireEvent.change(screen.getByLabelText("Database name"), {
      target: { value: "lanes" },
    });
    fireEvent.change(screen.getByLabelText("Login"), {
      target: { value: "reader" },
    });
    fireEvent.change(screen.getByLabelText("Password"), {
      target: { value: "kept" },
    });
    await user.click(
      screen.getByRole("button", { name: "Use a connection string" }),
    );
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(saves.at(-1)?.body).toMatchObject({
      host: "db.example.com",
      password: "kept",
    });
  });

  it("forgets the field password once the connection string is edited", async () => {
    const user = userEvent.setup();
    const saves = mount();
    await user.click(
      screen.getByRole("button", { name: "Enter fields separately" }),
    );
    fireEvent.change(screen.getByLabelText("Server name"), {
      target: { value: "db.example.com" },
    });
    fireEvent.change(screen.getByLabelText("Database name"), {
      target: { value: "lanes" },
    });
    fireEvent.change(screen.getByLabelText("Login"), {
      target: { value: "reader" },
    });
    fireEvent.change(screen.getByLabelText("Password"), {
      target: { value: "old-secret" },
    });
    await user.click(
      screen.getByRole("button", { name: "Use a connection string" }),
    );
    fireEvent.change(screen.getByLabelText("Connection string"), {
      target: { value: "postgresql://lanes_reader@box.tail123.ts.net/lanes" },
    });
    const picker = await screen.findByLabelText("Tailscale key");
    await screen.findByRole("option", { name: /^mac/ });
    await user.selectOptions(picker, KEY.tailnet_id);
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(saves.at(-1)?.body).toMatchObject({
      host: "box.tail123.ts.net",
      password: "",
    });
  });

  it("drops the Tailscale key picker when a passwordless public URI replaces it", async () => {
    const user = userEvent.setup();
    mount();
    fireEvent.change(screen.getByLabelText("Connection string"), {
      target: { value: "postgresql://lanes_reader@box.tail123.ts.net/lanes" },
    });
    expect(await screen.findByLabelText("Tailscale key")).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("Connection string"), {
      target: { value: "postgresql://reader@db.example.com/lanes" },
    });
    expect(screen.queryByLabelText("Tailscale key")).toBeNull();
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(screen.getByRole("alert")).toHaveTextContent("needs a password");
  });

  it("keeps a typed password when the login holds an encoded @", async () => {
    const user = userEvent.setup();
    const saves = mount();
    await user.click(
      screen.getByRole("button", { name: "Enter fields separately" }),
    );
    fireEvent.change(screen.getByLabelText("Server name"), {
      target: { value: "db.example.com" },
    });
    fireEvent.change(screen.getByLabelText("Database name"), {
      target: { value: "lanes" },
    });
    fireEvent.change(screen.getByLabelText("Login"), {
      target: { value: "reader@box" },
    });
    fireEvent.change(screen.getByLabelText("Password"), {
      target: { value: "kept" },
    });
    await user.click(
      screen.getByRole("button", { name: "Use a connection string" }),
    );
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(saves.at(-1)?.body).toMatchObject({
      login: "reader@box",
      password: "kept",
    });
  });

  it("keeps a Tailscale password across an untouched switch to the string", async () => {
    const user = userEvent.setup();
    mount();
    await user.click(
      screen.getByRole("button", { name: "Enter fields separately" }),
    );
    fireEvent.change(screen.getByLabelText("Server name"), {
      target: { value: "box.tail123.ts.net" },
    });
    fireEvent.change(screen.getByLabelText("Database name"), {
      target: { value: "lanes" },
    });
    fireEvent.change(screen.getByLabelText("Login"), {
      target: { value: "lanes_reader" },
    });
    fireEvent.change(screen.getByLabelText("Reached by"), {
      target: { value: "tailscale" },
    });
    fireEvent.change(screen.getByLabelText("Password (optional)"), {
      target: { value: "kept" },
    });
    await user.click(
      screen.getByRole("button", { name: "Use a connection string" }),
    );
    await user.click(
      screen.getByRole("button", { name: "Enter fields separately" }),
    );
    expect(screen.getByLabelText("Password (optional)")).toHaveValue("kept");
  });

  it("submits no string after a field is cleared and the mode switches", async () => {
    const user = userEvent.setup();
    const saves = mount();
    await user.click(
      screen.getByRole("button", { name: "Enter fields separately" }),
    );
    fireEvent.change(screen.getByLabelText("Server name"), {
      target: { value: "db.example.com" },
    });
    fireEvent.change(screen.getByLabelText("Database name"), {
      target: { value: "lanes" },
    });
    fireEvent.change(screen.getByLabelText("Login"), {
      target: { value: "reader" },
    });
    fireEvent.change(screen.getByLabelText("Password"), {
      target: { value: "kept" },
    });
    fireEvent.change(screen.getByLabelText("Login"), { target: { value: "" } });
    await user.click(
      screen.getByRole("button", { name: "Use a connection string" }),
    );
    expect(screen.getByLabelText("Connection string")).toHaveValue("");
    fireEvent.change(screen.getByLabelText("Connection string"), {
      target: { value: "not a connection string" },
    });
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(saves).toHaveLength(0);
    expect(screen.getByRole("alert")).toHaveTextContent(
      "Use a postgresql:// or postgres://",
    );
  });

  it("lets a public URI replace a Tailscale one without picking a key", async () => {
    const user = userEvent.setup();
    const saves = mount();
    fireEvent.change(screen.getByLabelText("Connection string"), {
      target: { value: "postgresql://lanes_reader@box.tail123.ts.net/lanes" },
    });
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(await screen.findByLabelText("Tailscale key")).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("Connection string"), {
      target: { value: "postgresql://reader:kept@db.example.com/lanes" },
    });
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(saves.at(-1)?.body).toMatchObject({
      host: "db.example.com",
      password: "kept",
      tailnet_id: null,
    });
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
