"use client";

import { usePathname } from "next/navigation";
import { createContext, useCallback, useContext, useEffect, useRef, useState, useSyncExternalStore, type CSSProperties, type MouseEvent as ReactMouseEvent, type ReactNode } from "react";

import { ConsentRobot } from "@/components/consent-robot";
import { Button } from "@/components/ui/button";
import { clearTrackerCookies, CONSENT_BODY, CONSENT_HEADING, onConsentChange, readConsent, rememberSource, trackingAllowed, writeConsent, type ConsentChoice } from "@/lib/analytics-consent";
import type { AnalyticsSettings } from "@/lib/analytics-settings";
import { restoreVisibleFocus } from "@/lib/modal-focus";
import { SITE_ANALYTICS_URL } from "@/lib/site";
import { fullLoadHref, isPublicGuide, loadTagManager, PUBLIC_GUIDE, stopTagManager, tagManagerLoaded } from "@/lib/tag-manager";
import { cn } from "@/lib/utils";

interface AnalyticsConsent {
  /** Project key for the signed-in app, when configured. */
  readonly posthogKey: string | null;
  /** Whether this deployment has any analytics to ask about. */
  readonly enabled: boolean;
  /** The stored choice; null before one is made, undefined until the browser has read it. */
  readonly choice: ConsentChoice | null | undefined;
  /** Open the bar again. */
  readonly reopen: () => void;
}

const ConsentContext = createContext<AnalyticsConsent>({ enabled: false, choice: undefined, posthogKey: null, reopen: () => undefined });

/** The visitor's analytics choice, for a tracker to follow and a link to change. */
export function useAnalyticsConsent(): AnalyticsConsent {
  return useContext(ConsentContext);
}

/** Ask for the choice on every page, and run Tag Manager on the public guides after Allow. */
export function AnalyticsConsentProvider({ settings, children }: { settings: AnalyticsSettings; children: ReactNode }) {
  const enabled = Object.values(settings).some(Boolean);
  const choice = useSyncExternalStore(onConsentChange, () => readConsent(), () => undefined);
  const [reopened, setReopened] = useState(false);
  const opener = useRef<Element | null>(null);
  const reopen = useCallback(/** Remember what opened the bar, so closing it returns focus there. */ () => {
    opener.current = document.activeElement instanceof HTMLElement && document.activeElement !== document.body ? document.activeElement : null;
    setReopened(true);
  }, []);
  /** Save the choice and close the bar. */
  const choose = (next: ConsentChoice) => {
    // Before the cookies go, since a cookie names the property to switch off.
    if (next !== "allow") stopTagManager();
    writeConsent(next);
    const shouldRestore = reopened;
    setReopened(false);
    if (shouldRestore) restoreVisibleFocus(opener.current instanceof HTMLElement ? opener.current : null, ["[data-mobile-nav-trigger]", "[data-user-menu-trigger]"]);
    opener.current = null;
  };
  // The other site cannot remove this host's cookies, and Google can write one back as its page closes.
  useEffect(() => { if (enabled && choice === "deny") clearTrackerCookies(); }, [enabled, choice]);
  useEffect(/** Keep where the visitor came from, for the account they may make (ADR-0116). */ () => { if (enabled && choice === "allow") rememberSource(); }, [enabled, choice]);
  useGuideTagManager(settings.gtmId, choice);
  return (
    <ConsentContext value={{ enabled, choice, posthogKey: settings.posthogKey, reopen }}>
      {children}
      {enabled && (choice === null || (reopened && choice !== undefined)) && <ConsentBar focused={reopened} onChoose={choose} />}
    </ConsentContext>
  );
}

/**
 * Load the container only in a document that opened on a public guide, and leave that document by a
 * full page load, so Google never shares one with a signed-in page.
 */
function useGuideTagManager(id: string | null, choice: ConsentChoice | null | undefined): void {
  const pathname = usePathname();
  const openedOnGuide = useRef<boolean | null>(null);
  useEffect(/** Follow the choice and the page for as long as the document lives. */ () => {
    // Fixed as the document opens. The address is not enough: a signed-in shell can answer there too.
    openedOnGuide.current ??= document.querySelector(PUBLIC_GUIDE) !== null;
    if (!id || !openedOnGuide.current) return;
    if (choice !== "allow" || !isPublicGuide(pathname)) {
      if (!tagManagerLoaded()) return;
      stopTagManager();
      window.location.reload();
      return;
    }
    if (!trackingAllowed()) return;
    loadTagManager(id);
    /** Replace a client navigation with a page load, before the router sees the click. */
    const onClick = (event: MouseEvent) => {
      const href = fullLoadHref(event);
      if (href === null) return;
      event.preventDefault();
      window.location.assign(href);
    };
    document.addEventListener("click", onClick, { capture: true });
    return /** Stop following clicks. */ () => document.removeEventListener("click", onClick, { capture: true });
  }, [id, choice, pathname]);
}

/**
 * Tell the page's styles how tall the bar is, and give each scrolling pane under it room at its end, so its
 * last controls scroll clear; nothing on screen moves. Returns the undo.
 */
function makeRoomFor(card: HTMLElement): () => void {
  const root = document.documentElement;
  const roomy = new Map<HTMLElement, { inline: string; own: number }>();
  let panes: HTMLElement[] | null = null;
  let frame = 0;
  /** Set one pane's room from its own padding and what the bar and its robot cover now, or take the room back. */
  const fit = (pane: HTMLElement) => {
    const { inline, own } = roomy.get(pane) ?? { inline: pane.style.paddingBottom, own: parseFloat(getComputedStyle(pane).paddingBottom) || 0 };
    const box = pane.getBoundingClientRect();
    const bar = card.getBoundingClientRect();
    const covered = box.bottom - (card.querySelector("svg") ?? card).getBoundingClientRect().top;
    // A pane that ends below the window, or inside a pane with room, is brought clear by what scrolls around it.
    const reached = box.bottom > window.innerHeight + 1 || [...roomy.keys()].some(/** Find a pane around this one. */ (outer) => outer !== pane && outer.contains(pane));
    if (covered > 0 && !reached && box.right > bar.left && box.left < bar.right) {
      pane.style.paddingBottom = `${own + covered}px`;
      roomy.set(pane, { inline, own });
      // Room that gives the pane nothing to scroll would only change its shape.
      if (pane.scrollHeight > pane.clientHeight) return;
    }
    if (roomy.delete(pane)) pane.style.paddingBottom = inline;
  };
  /** Fit every scrolling pane again, once for all the changes in a frame; the panes are looked up only when unknown. */
  const refit = () => {
    frame ||= requestAnimationFrame(/** Set the bar's height first, since it moves the panes on a phone. */ () => {
      frame = 0;
      root.style.setProperty("--consent-bar-height", `${card.offsetHeight}px`);
      panes ??= [...document.body.querySelectorAll<HTMLElement>("*")].filter(/** Keep what can scroll. */ (element) => /auto|scroll/.test(getComputedStyle(element).overflowY));
      panes.forEach(fit);
    });
  };
  /** Look the panes up again too, after a change that can add, remove or turn one. */
  const rescan = () => {
    panes = null;
    refit();
  };
  /** Follow a scroll with the panes already known, unless this one is new. */
  const onScroll = ({ target }: Event) => {
    if (target instanceof HTMLElement && !panes?.includes(target)) rescan();
    else refit();
  };
  root.dataset.consentBar = "";
  const sizes = new ResizeObserver(rescan);
  sizes.observe(card);
  const contents = new MutationObserver(rescan);
  contents.observe(document.body, { childList: true, subtree: true });
  window.addEventListener("resize", rescan);
  document.addEventListener("scroll", onScroll, { capture: true, passive: true });
  refit();
  return /** Give every pane its own padding back. */ () => {
    cancelAnimationFrame(frame);
    sizes.disconnect();
    contents.disconnect();
    window.removeEventListener("resize", rescan);
    document.removeEventListener("scroll", onScroll, { capture: true });
    for (const [pane, { inline }] of roomy) pane.style.paddingBottom = inline;
    delete root.dataset.consentBar;
    root.style.removeProperty("--consent-bar-height");
  };
}

const ROBOT_COLORS = {
  "--robot-line": "var(--text)",
  "--robot-body": "var(--elev2)",
  "--robot-screen": "var(--bg)",
  "--robot-paper": "var(--panel)",
  "--robot-accent": "var(--accent)",
} as CSSProperties;

/** The question itself: a card in the corner, or the full width of a phone, over the page and never moving it. */
function ConsentBar({ focused, onChoose }: { focused: boolean; onChoose: (choice: ConsentChoice) => void }) {
  const card = useRef<HTMLElement>(null);
  /** Save No thanks, and keep the click from a tag listening on the page until it reloads. */
  const refuse = (event: ReactMouseEvent<HTMLButtonElement>) => {
    event.nativeEvent.stopImmediatePropagation();
    onChoose("deny");
  };
  useEffect(/** Move focus only for a visitor who asked for the bar. */ () => { if (focused) card.current?.focus(); }, [focused]);
  useEffect(/** Keep what the bar covers reachable while it shows. */ () => makeRoomFor(card.current!), []);
  return (
    <section
      ref={card}
      tabIndex={-1}
      data-analytics-choice
      aria-label="Analytics choices"
      className="fixed inset-x-0 bottom-0 z-40 border-t border-border bg-panel p-4 text-text shadow-2xl outline-none sm:inset-x-auto sm:bottom-4 sm:right-4 sm:w-[380px] sm:rounded-[var(--radius-lg)] sm:border"
      style={ROBOT_COLORS}
    >
      <ConsentRobot className="pointer-events-none absolute bottom-full right-5" />
      <h2 className="text-[15px] font-semibold">{CONSENT_HEADING}</h2>
      <p className="mt-1.5 text-[13px] leading-relaxed text-muted">{CONSENT_BODY}</p>
      <div className="mt-3 flex items-center gap-2">
        <a href={SITE_ANALYTICS_URL} target="_blank" rel="noopener" className="mr-auto text-[13px] text-accent underline-offset-2 hover:underline">Details</a>
        <Button type="button" className="h-9 w-32" onClick={refuse}>No thanks</Button>
        <Button type="button" className="h-9 w-32" onClick={() => onChoose("allow")}>Allow analytics</Button>
      </div>
    </section>
  );
}

/** The link that opens the bar again, for a page footer and Settings; nothing where there is nothing to choose. */
export function AnalyticsChoicesButton({ className, onOpen }: { className?: string; onOpen?: () => void }) {
  const { enabled, reopen } = useAnalyticsConsent();
  if (!enabled) return null;
  return <button type="button" data-analytics-choice onClick={/** Close any enclosing drawer before reopening the consent bar. */ () => { onOpen?.(); reopen(); }} className={cn("text-muted underline-offset-2 hover:text-accent hover:underline", className)}>Analytics choices</button>;
}
