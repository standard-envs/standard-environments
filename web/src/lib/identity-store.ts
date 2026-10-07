import type { Identity, Role } from "@/contracts";

/**
 * The dev identity, held outside React.
 *
 * localStorage is an external mutable source, so it is subscribed to via
 * `useSyncExternalStore` rather than mirrored into state with an effect.
 * Hydration happens on first subscribe — after commit, never during render —
 * so the server and the first client render agree and React is told about the
 * change through the normal store path.
 */

/**
 * Exported so tests read the key rather than restating it. A duplicated string
 * literal is exactly what broke here: the `ng` -> `ge` rename (R30) moved this
 * value and the test kept asserting against the old one, so hydration looked
 * broken when only the key had drifted.
 */
export const STORAGE_KEY = "ge.dev-identity";

/**
 * Read by the `/api/ge` dev bridge (403), which attaches `X-Dev-User` server-side.
 * A local fixture id, not a secret; named by port because a browser shares cookies across ports.
 */
export function devUserCookieName(port: string): string {
  return `ge-dev-user-${port || "default"}`;
}

/** Write this page's dev identity to the cookie its own port's bridge reads. */
function writeDevUserCookie(userId: string) {
  try {
    const name = devUserCookieName(window.location.port);
    document.cookie = `${name}=${encodeURIComponent(userId)}; path=/; samesite=lax`;
  } catch {
    /* private mode — the bridge falls back to its own default fixture */
  }
}

export const PRESETS: Record<Role, Identity> = {
  contributor: {
    userId: "dev-contributor",
    displayName: "Dev Contributor",
    role: "contributor",
    canReview: false,
  },
  lab: {
    userId: "dev-lab",
    displayName: "Dev Lab",
    role: "lab",
    canReview: false,
  },
  dev: {
    userId: "dev-dev",
    displayName: "Dev Friend",
    role: "dev",
    canReview: false,
  },
  admin: {
    userId: "dev-admin",
    displayName: "Dev Admin",
    role: "admin",
    canReview: true,
  },
};

const SERVER_SNAPSHOT: Identity = PRESETS.contributor;

let current: Identity = SERVER_SNAPSHOT;
let hydrated = false;
const listeners = new Set<() => void>();

function emit() {
  for (const listener of listeners) listener();
}

function hydrate() {
  hydrated = true;
  try {
    const raw = window.localStorage.getItem(STORAGE_KEY);
    if (!raw) return;
    const stored = JSON.parse(raw) as Identity;
    if (stored && typeof stored.userId === "string" && stored.role in PRESETS) {
      const preset = PRESETS[stored.role];
      current = preset;
      if (stored.userId !== preset.userId) {
        window.localStorage.setItem(STORAGE_KEY, JSON.stringify(preset));
      }
      writeDevUserCookie(preset.userId);
      emit();
    }
  } catch {
    /* first run, private mode, or a stale shape — the preset default holds */
  }
}

export function subscribe(listener: () => void): () => void {
  listeners.add(listener);
  if (!hydrated) hydrate();
  return () => {
    listeners.delete(listener);
  };
}

export function getSnapshot(): Identity {
  return current;
}

export function getServerSnapshot(): Identity {
  return SERVER_SNAPSHOT;
}

export function setIdentity(next: Identity) {
  current = next;
  try {
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(next));
  } catch {
    /* private mode — the switch still applies for this session */
  }
  writeDevUserCookie(next.userId);
  emit();
}
