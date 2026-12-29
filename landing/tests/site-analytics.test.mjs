import assert from "node:assert/strict";
import { test } from "node:test";
import { parseHTML } from "linkedom";
import { mountAnalyticsConsent } from "../src/lib/site-analytics.ts";

/** Replace the browser APIs for this test and restore their descriptors afterward. */
function useBrowser(t, values) {
  for (const [name, value] of Object.entries(values)) {
    const original = Object.getOwnPropertyDescriptor(globalThis, name);
    Object.defineProperty(globalThis, name, { configurable: true, value });
    t.after(/** Restore the environment used by the other tests. */ () => {
      if (original) Object.defineProperty(globalThis, name, original);
      else delete globalThis[name];
    });
  }
}

/** Drive the actual consent controls through a fresh choice, repeat sync and revocation. */
test("the landing consent choices gate one clean view and stop the active tag on revocation", (t) => {
  const { document } = parseHTML(`<!doctype html><html><head><title>Public page</title></head><body>
    <button data-analytics-choices aria-expanded="false" hidden>Analytics choices</button>
    <section data-analytics-consent="GTM-UNIT" hidden>
      <button data-consent-choice="deny">No thanks</button>
      <button data-consent-choice="allow">Allow analytics</button>
    </section>
  </body></html>`);
  let reloads = 0;
  const location = new URL("https://standardenvs.com/privacy/?utm_source=search&utm_campaign=launch&secret=hidden#site-analytics");
  location.reload = /** Count a navigation request without replacing the test document. */ () => { reloads += 1; };
  const window = Object.assign(new EventTarget(), { location });
  const cookies = new Map([["_ga", "old"], ["theme", "dark"]]);
  Object.defineProperties(document, {
    referrer: { value: "https://dev.standardenvs.com/benchmarks/private-id?secret=hidden#details" },
    cookie: {
      /** The values visible to a browser script. */
      get() {
        return [...cookies].map(/** Serialize one visible cookie. */ ([name, value]) => `${name}=${value}`).join("; ");
      },
      /** Emulate a browser expiring or setting a cookie on this document. */
      set(value) {
        const [pair, ...attributes] = value.split("; ");
        const [name, stored] = pair.split("=");
        if (attributes.includes("Max-Age=0")) cookies.delete(name);
        else cookies.set(name, stored);
      },
    },
  });
  useBrowser(t, { document, window, navigator: { webdriver: false, userAgent: "Chrome" } });
  const card = document.querySelector("[data-analytics-consent]");
  const choices = document.querySelector("[data-analytics-choices]");
  const deny = document.querySelector('[data-consent-choice="deny"]');
  const allow = document.querySelector('[data-consent-choice="allow"]');

  mountAnalyticsConsent();
  assert.equal(card.hidden, false);
  assert.equal(choices.hidden, false);
  assert.equal(document.querySelector("script"), null);

  let footerFocused = false;
  choices.addEventListener("focus", /** Observe focus returning to the visible footer after a choice. */ () => {
    footerFocused = card.hidden && !choices.hidden;
  });
  deny.click();
  assert.equal(footerFocused, true, "the first choice must focus the visible footer control");
  assert.equal(card.hidden, true);
  assert.equal(cookies.get("se_consent"), "1.deny");
  assert.equal(cookies.has("_ga"), false);
  assert.equal(document.querySelector("script"), null);
  assert.equal(reloads, 0);

  choices.click();
  assert.equal(choices.getAttribute("aria-expanded"), "true");
  allow.click();
  assert.equal(cookies.get("se_consent"), "1.allow");
  assert.equal(choices.getAttribute("aria-expanded"), "false");
  assert.equal(document.querySelector("script").src, "https://www.googletagmanager.com/gtm.js?id=GTM-UNIT");
  window.dispatchEvent(new Event("pageshow"));
  window.dispatchEvent(new Event("focus"));
  assert.equal(document.querySelectorAll("script").length, 1);
  const commands = window.dataLayer.filter(/** Ignore the GTM bootstrap object. */ (entry) => Object.prototype.toString.call(entry) === "[object Arguments]");
  assert.deepEqual(commands.map(/** Compare each command and payload in order. */ (entry) => [...entry]), [
    ["set", {
      send_page_view: false,
      page_location: "https://standardenvs.com/privacy/",
      page_referrer: "https://dev.standardenvs.com/",
      page_title: "Public page",
      campaign_source: "search",
      campaign_name: "launch",
    }],
    ["event", "page_view", {}],
  ]);

  cookies.set("_ga_UNIT", "current");
  choices.click();
  let leakedClicks = 0;
  document.addEventListener("click", /** Stand in for a tag's delegated click trigger. */ () => {
    leakedClicks += 1;
  });
  deny.click();
  assert.equal(leakedClicks, 0, "revocation click reached a document listener");
  assert.equal(window["ga-disable-G-UNIT"], true);
  assert.equal(reloads, 1);
  assert.deepEqual([...cookies], [["theme", "dark"], ["se_consent", "1.deny"]]);
});
