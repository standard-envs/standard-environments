import { beforeEach, describe, expect, it, vi } from "vitest";

import type { Identity } from "@/contracts";

/**
 * The identity store is module-level mutable state behind
 * `useSyncExternalStore`, so every test needs its own copy of the module --
 * otherwise hydration only ever happens once, in whichever test ran first.
 */
type Store = typeof import("./identity-store");

// Imported, never restated -- see the note on the export.
const { STORAGE_KEY } = await import("./identity-store");

async function freshStore(): Promise<Store> {
  vi.resetModules();
  return import("./identity-store");
}

beforeEach(() => {
  window.localStorage.clear();
  for (const name of ["ge-dev-user", "ge-dev-user-3000", "ge-dev-user-3030"]) {
    document.cookie = `${name}=; expires=Thu, 01 Jan 1970 00:00:00 GMT; path=/`;
  }
  vi.unstubAllGlobals();
});

describe("server snapshot", () => {
  it("is the contributor preset and is referentially stable", async () => {
    const store = await freshStore();
    expect(store.getServerSnapshot()).toBe(store.PRESETS.contributor);
    expect(store.getServerSnapshot()).toBe(store.getServerSnapshot());
  });

  /**
   * The whole reason this store exists instead of `useState` + an effect: the
   * server render and the first client render must agree, so the snapshot
   * cannot consult localStorage until after a subscribe.
   */
  it("does not read localStorage before anything subscribes", async () => {
    const stored: Identity = {
      userId: "usr_x",
      displayName: "X",
      role: "admin",
      canReview: true,
    };
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(stored));
    const store = await freshStore();
    expect(store.getSnapshot()).toBe(store.PRESETS.contributor);
  });
});

describe("hydration", () => {
  it("adopts a current stored identity on first subscribe and notifies", async () => {
    const current = (await freshStore()).PRESETS.admin;
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(current));

    const store = await freshStore();
    const listener = vi.fn();
    store.subscribe(listener);

    expect(listener).toHaveBeenCalledTimes(1);
    expect(store.getSnapshot()).toEqual(current);
  });

  it("repairs a stale user id to the current preset for its role", async () => {
    const stored: Identity = {
      userId: "usr_dev_admin",
      displayName: "Old Dev Admin",
      role: "admin",
      canReview: false,
    };
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(stored));

    const store = await freshStore();
    const listener = vi.fn();
    store.subscribe(listener);

    expect(listener).toHaveBeenCalledTimes(1);
    expect(store.getSnapshot()).toBe(store.PRESETS.admin);
    expect(JSON.parse(window.localStorage.getItem(STORAGE_KEY) as string)).toEqual(
      store.PRESETS.admin,
    );
  });

  it("hydrates once, not on every subscribe", async () => {
    window.localStorage.setItem(
      STORAGE_KEY,
      JSON.stringify({ userId: "u", displayName: "U", role: "lab", canReview: false }),
    );
    const store = await freshStore();
    store.subscribe(vi.fn());

    const second = vi.fn();
    store.subscribe(second);
    expect(second).not.toHaveBeenCalled();
  });

  it("keeps the preset when the stored value is malformed", async () => {
    window.localStorage.setItem(STORAGE_KEY, "{not json");
    const store = await freshStore();
    store.subscribe(vi.fn());
    expect(store.getSnapshot()).toBe(store.PRESETS.contributor);
  });

  it("rejects a stored identity whose role is no longer a preset", async () => {
    window.localStorage.setItem(
      STORAGE_KEY,
      JSON.stringify({ userId: "u", displayName: "U", role: "superadmin", canReview: true }),
    );
    const store = await freshStore();
    store.subscribe(vi.fn());
    expect(store.getSnapshot()).toBe(store.PRESETS.contributor);
  });

  it("survives localStorage throwing (private mode)", async () => {
    const spy = vi
      .spyOn(Storage.prototype, "getItem")
      .mockImplementation(() => {
        throw new Error("SecurityError");
      });
    const store = await freshStore();
    expect(() => store.subscribe(vi.fn())).not.toThrow();
    expect(store.getSnapshot()).toBe(store.PRESETS.contributor);
    spy.mockRestore();
  });
});

describe("setIdentity", () => {
  it("persists and notifies every subscriber", async () => {
    const store = await freshStore();
    const a = vi.fn();
    const b = vi.fn();
    store.subscribe(a);
    store.subscribe(b);

    store.setIdentity(store.PRESETS.lab);

    expect(store.getSnapshot()).toBe(store.PRESETS.lab);
    expect(a).toHaveBeenCalled();
    expect(b).toHaveBeenCalled();
    expect(JSON.parse(window.localStorage.getItem(STORAGE_KEY) as string)).toEqual(
      store.PRESETS.lab,
    );
  });

  it("stops notifying after unsubscribe", async () => {
    const store = await freshStore();
    const listener = vi.fn();
    const unsubscribe = store.subscribe(listener);
    listener.mockClear();

    unsubscribe();
    store.setIdentity(store.PRESETS.admin);

    expect(listener).not.toHaveBeenCalled();
    expect(store.getSnapshot()).toBe(store.PRESETS.admin);
  });

  /** A failed write must not cost the switch for this session. */
  it("still applies the change when the write fails", async () => {
    const store = await freshStore();
    const listener = vi.fn();
    store.subscribe(listener);
    listener.mockClear();

    const spy = vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new Error("QuotaExceededError");
    });

    expect(() => store.setIdentity(store.PRESETS.admin)).not.toThrow();
    expect(store.getSnapshot()).toBe(store.PRESETS.admin);
    expect(listener).toHaveBeenCalledTimes(1);
    spy.mockRestore();
  });
});

describe("dev-header bridge cookie (ticket 403)", () => {
  it("writes the selected fixture id to the cookie the /api/ge bridge reads", async () => {
    const store = await freshStore();
    store.setIdentity(store.PRESETS.lab);
    expect(document.cookie).toContain(
      `${store.devUserCookieName(window.location.port)}=dev-lab`,
    );
  });

  it("names the cookie by port, so two local stacks on one host keep their own", async () => {
    const store = await freshStore();
    expect(store.devUserCookieName("3000")).toBe("ge-dev-user-3000");
    expect(store.devUserCookieName("3030")).toBe("ge-dev-user-3030");

    vi.stubGlobal("location", { ...window.location, port: "3030" });
    store.setIdentity(store.PRESETS.admin);

    expect(document.cookie).toContain("ge-dev-user-3030=dev-admin");
    expect(document.cookie).not.toContain("ge-dev-user-3000=");
    expect(document.cookie).not.toMatch(/(^|; )ge-dev-user=/);
  });

  it("backfills the cookie when hydration adopts a stored identity", async () => {
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify((await freshStore()).PRESETS.admin));
    const store = await freshStore();
    store.subscribe(vi.fn());
    expect(document.cookie).toContain(
      `${store.devUserCookieName(window.location.port)}=dev-admin`,
    );
  });
});

describe("presets", () => {
  it("keys every preset by its own role", async () => {
    const store = await freshStore();
    for (const [role, identity] of Object.entries(store.PRESETS)) {
      expect(identity.role).toBe(role);
    }
  });

  it("grants review only to admin", async () => {
    const store = await freshStore();
    expect(store.PRESETS.contributor.canReview).toBe(false);
    expect(store.PRESETS.lab.canReview).toBe(false);
    expect(store.PRESETS.admin.canReview).toBe(true);
  });
});
