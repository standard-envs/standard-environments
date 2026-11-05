import { API_BASE_URL } from "@/lib/api-base";

/** Tell the API which page a signed-in user opened, for the usage charts; a send that
 * fails is dropped, since a page view is telemetry and never blocks the page. */
export function sendPageView(path: string): void {
  fetch(`${API_BASE_URL}/usage/page-views`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ path }),
    keepalive: true,
  }).catch(() => undefined);
}
