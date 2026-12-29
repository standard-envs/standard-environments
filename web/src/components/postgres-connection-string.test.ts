import { describe, expect, it } from "vitest";

import {
  parsePostgresConnectionString,
  tailscaleHostOf,
  withFieldPassword,
  withoutPassword,
} from "@/components/postgres-connection-string";

describe("parsePostgresConnectionString", () => {
  it("removes repeated password keys after decoding and keeps options and fragment", () => {
    const uri = "postgresql://reader@db.example.com/lanes";
    expect(
      withoutPassword(
        `${uri}?opt=a&pass%77ord=x&%50assword=y&password=z&opt=b#mark`,
      ),
    ).toBe(`${uri}?opt=a&opt=b#mark`);
  });

  it.each(["postgres://reader@", "postgres:invalid", "https://db.example.com"])(
    "clears an unusable URI on refusal (%s)",
    (value) => {
      expect(withoutPassword(value)).toBe("");
    },
  );

  it("recognizes a terminal DNS dot while leaving it for API validation", () => {
    const uri = "postgres://reader@Box.TS.net./lanes";
    expect(parsePostgresConnectionString(uri)).toMatchObject({
      host: "box.ts.net.",
      tailscale: true,
      password: "",
    });
    expect(tailscaleHostOf("postgres://reader@db.example.com./lanes")).toBe(false);
    expect(tailscaleHostOf("postgres://reader@box.ts.net../lanes")).toBe(false);
  });

  it("accepts a Tailscale URI with no password", () => {
    expect(
      parsePostgresConnectionString(
        "postgresql://lanes_reader@box.tail123.ts.net:5432/lanes",
      ),
    ).toEqual({
      host: "box.tail123.ts.net",
      port: 5432,
      database: "lanes",
      login: "lanes_reader",
      password: "",
      tailscale: true,
    });
  });

  it("decodes a percent-encoded password and defaults the port", () => {
    expect(
      parsePostgresConnectionString(
        "postgres://lanes_reader:p%40ss%3A%2F%3F%23@box.example.com/lanes",
      ),
    ).toEqual({
      host: "box.example.com",
      port: 5432,
      database: "lanes",
      login: "lanes_reader",
      password: "p@ss:/?#",
      tailscale: false,
    });
  });

  it("drops the query and the fragment from the database name", () => {
    expect(
      parsePostgresConnectionString(
        "postgresql://reader:pw@db.example.com:5433/lanes?sslmode=require#mark",
      ),
    ).toMatchObject({ database: "lanes", port: 5433, password: "pw" });
  });

  it("refuses a public host with no password", () => {
    expect(
      parsePostgresConnectionString("postgresql://reader@db.example.com/lanes"),
    ).toEqual({
      error:
        "The connection string needs a password. Add :password after the login.",
    });
  });

  it("treats a mixed-case Tailscale host as Tailscale", () => {
    expect(
      parsePostgresConnectionString("postgresql://reader@BOX.TS.NET/lanes"),
    ).toMatchObject({
      host: "box.ts.net",
      tailscale: true,
      password: "",
    });
  });

  it("reads the host before the password is typed", () => {
    expect(tailscaleHostOf("postgresql://reader@db.example.com/lanes")).toBe(
      false,
    );
    expect(
      tailscaleHostOf("postgresql://reader@box.tail123.ts.net/lanes"),
    ).toBe(true);
    expect(tailscaleHostOf("postgresql://reader@")).toBeNull();
  });

  it("adds a password at the authority separator", async () => {
    const secret = ["ke", "pt"].join("");
    expect(
      withFieldPassword(
        "postgresql://reader%40box@db.example.com:5432/lanes",
        secret,
      ),
    ).toBe(`postgresql://reader%40box:${secret}@db.example.com:5432/lanes`);
    const held = ["h", "as"].join("");
    const uri = `postgresql://reader:${held}@db.example.com/lanes`;
    expect(withFieldPassword(uri, secret)).toBe(uri);
    const joined = withFieldPassword("postgres://reader@db.example.com/lanes", "%2F@");
    expect(parsePostgresConnectionString(joined)).toMatchObject({ password: "%2F@" });
  });

  it("removes the password, encoded or not", () => {
    const secret = ["super", "secret"].join("-");
    expect(
      withoutPassword(
        `postgresql://reader:${secret}@db.example.com:5432/lanes`,
      ),
    ).toBe("postgresql://reader@db.example.com:5432/lanes");
    expect(
      withoutPassword("postgresql://reader:p%40ss@db.example.com/lanes"),
    ).toBe("postgresql://reader@db.example.com/lanes");
    expect(
      withoutPassword("  postgresql://reader:pw@db.example.com/lanes"),
    ).toBe("postgresql://reader@db.example.com/lanes");
    expect(
      withoutPassword(
        "postgresql://reader:pw@db.example.com/lanes?opt=a@b#c@d",
      ),
    ).toBe("postgresql://reader@db.example.com/lanes?opt=a@b#c@d");
    const raw = ["p", "ss"].join("@");
    expect(
      withoutPassword(`postgresql://reader:${raw}@db.example.com/lanes`),
    ).toBe("postgresql://reader@db.example.com/lanes");
    const querySecret = ["top", "secret"].join("-");
    expect(
      withoutPassword(
        `postgresql://reader@db.example.com/lanes?Password=${querySecret}&opt=a`,
      ),
    ).toBe("postgresql://reader@db.example.com/lanes?opt=a");
    expect(
      withoutPassword("postgresql://reader:pw@db.example.com/lanes#mark"),
    ).toBe("postgresql://reader@db.example.com/lanes#mark");
    expect(
      withoutPassword(
        `postgresql://reader@db.example.com/lanes?password=${querySecret}#mark`,
      ),
    ).toBe("postgresql://reader@db.example.com/lanes#mark");
    expect(
      withoutPassword(
        `postgresql://db.example.com/lanes?password=${querySecret}&opt=a`,
      ),
    ).toBe("postgresql://db.example.com/lanes?opt=a");
  });

  it("names a broken percent encoding", () => {
    expect(
      parsePostgresConnectionString(
        "postgresql://reader:p%zz@db.example.com/lanes",
      ),
    ).toEqual({
      error:
        "The connection string has a percent sign that is not an encoding.",
    });
  });

  it.each([
    [
      "mysql://reader:pw@db.example.com/lanes",
      "Use a postgresql:// or postgres:// connection string.",
    ],
    [
      "postgresql://reader:pw@:5432/lanes",
      "The connection string needs a host.",
    ],
    [
      "postgresql://reader:pw@db.example.com",
      "The connection string needs a database name.",
    ],
    [
      "postgresql://:pw@db.example.com/lanes",
      "The connection string needs a login.",
    ],
    [
      "postgresql://reader:pw@db.example.com:0/lanes",
      "The connection string's port is not between 1 and 65535.",
    ],
    [
      "postgresql://reader:pw@db.example.com:99999/lanes",
      "The connection string's port is not between 1 and 65535.",
    ],
  ])("refuses %s", (value, error) => {
    expect(parsePostgresConnectionString(value)).toEqual({ error });
  });
});
