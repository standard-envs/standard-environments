/** Tell the web server which page a signed-in user opened, for the usage charts; a send
 * that fails is dropped, since a page view is telemetry and never blocks the page. */
export function sendPageView(path: string): void {
  fetch("/api/usage/page-views", {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ path }),
    keepalive: true,
  }).catch(() => undefined);
}
