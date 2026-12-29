import {
  automatedBrowser,
  clearTrackerCookies,
  onConsentChange,
  readConsent,
  trackingAllowed,
  writeConsent,
} from "../../../web/src/lib/analytics-consent.ts";
import { loadTagManager, stopTagManager, tagManagerLoaded } from "../../../web/src/lib/tag-manager.ts";

/** Wire the consent card and follow the shared choice for this public document. */
export function mountAnalyticsConsent(): void {
  const card = document.querySelector<HTMLElement>("[data-analytics-consent]");
  const choices = document.querySelector<HTMLButtonElement>("[data-analytics-choices]");
  const gtmId = card?.dataset.analyticsConsent;
  // Every built page uses SiteFooter, which owns the control that reopens the card.
  if (!card || !choices || !gtmId || automatedBrowser()) return;
  let reopened = false;

  /** Keep the card's visibility and the footer control's state in agreement. */
  const showCard = (open: boolean) => {
    card.hidden = !open;
    choices.setAttribute("aria-expanded", String(open));
  };

  /** Close the card and move focus to the footer control. */
  const dismiss = () => {
    showCard(false);
    choices.focus();
    reopened = false;
  };

  /** Apply the stored choice, including one made on the app or in another tab. */
  const sync = () => {
    const choice = readConsent();
    const revoked = choice !== "allow" && tagManagerLoaded();
    // The reload below ends this document. The stored choice prevents Tag Manager
    // from loading in the next document until the visitor chooses Allow again.
    if (revoked) stopTagManager();
    if (choice === "deny") clearTrackerCookies();
    if (revoked) {
      window.location.reload();
      return;
    }
    // ADR-0112 sends the five standard campaign fields through the shared loader.
    if (trackingAllowed()) loadTagManager(gtmId);
    if (!reopened) showCard(choice === null);
  };

  choices.hidden = false;
  choices.addEventListener("click", /** Reopen the card and bring it into the keyboard's focus. */ () => {
    reopened = true;
    showCard(true);
    card.focus();
  });
  card.addEventListener("keydown", /** Let Escape leave a reopened card without saving a choice. */ (event) => {
    if (event.key === "Escape" && readConsent() !== null) dismiss();
  });
  for (const button of card.querySelectorAll<HTMLButtonElement>("[data-consent-choice]")) {
    const choice = button.dataset.consentChoice;
    if (choice !== "allow" && choice !== "deny") continue;
    button.addEventListener("click", /** Dismiss the card and save this button's choice. */ (event) => {
      if (choice === "deny") {
        event.stopPropagation();
        if (tagManagerLoaded()) stopTagManager();
      }
      dismiss();
      writeConsent(choice);
    });
  }

  onConsentChange(sync);
  window.addEventListener("pageshow", sync);
  sync();
}
