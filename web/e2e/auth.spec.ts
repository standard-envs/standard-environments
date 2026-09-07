import { expect, test } from "@playwright/test";

test("protected page starts login without writing cookies during render", async ({ request }) => {
  const response = await request.get("/tasks?tab=mine", { maxRedirects: 0 });
  expect(response.status()).toBe(307);
  const location = response.headers().location;
  expect(location).toContain("/auth/sign-in?returnTo=");
  expect(decodeURIComponent(location)).toContain("/tasks?tab=mine");
});

for (const spoofed of ["/tasks/other?private=true", "https://attacker.invalid/stolen", "/auth/callback?code=forged"]) {
  test(`protected deep link overrides spoofed return headers: ${spoofed}`, async ({ request }) => {
    const path = "/tasks/123?tab=history&filter=a%2Fb";
    const response = await request.get(path, {
      maxRedirects: 0,
      headers: { "x-ge-return-to": spoofed, "x-url": spoofed },
    });
    expect(response.status()).toBe(307);
    const location = new URL(response.headers().location, "http://localhost");
    expect(location.pathname).toBe("/auth/sign-in");
    expect(location.searchParams.get("returnTo")).toBe(path);
    expect(response.headers()["x-ge-return-to"]).toBeUndefined();
  });
}

test("login redirects to WorkOS with PKCE and a local callback", async ({ request, baseURL }) => {
  const response = await request.get("/auth/sign-in?returnTo=%2Ftasks", { maxRedirects: 0 });
  expect(response.status()).toBe(307);
  const url = new URL(response.headers().location);
  expect(url.origin).toBe("https://api.workos.com");
  expect(url.searchParams.get("redirect_uri")).toBe(`${baseURL}/auth/callback`);
  expect(url.searchParams.get("code_challenge_method")).toBe("S256");
  expect(url.searchParams.get("state")).toBeTruthy();
  expect(response.headers()["set-cookie"]).toContain("HttpOnly");
});

test("missing or forged sessions cannot call protected APIs", async ({ request }) => {
  const cases: Record<string, string>[] = [{}, { "x-workos-session": "forged", "x-workos-middleware": "true", "x-dev-user": "dev-admin", cookie: "wos-session=forged" }];
  for (const headers of cases) {
    const response = await request.get("/api/ge/identity/current", { headers, maxRedirects: 0 });
    expect(response.status()).toBe(401);
    expect(response.headers()["cache-control"].split(/,\s*/)).toContain("no-store");
  }
});

test("invalid callback fails without reflecting credentials", async ({ request }) => {
  const response = await request.get("/auth/callback?code=synthetic-sensitive-code&state=invalid", { maxRedirects: 0 });
  expect(response.status()).toBe(400);
  expect(await response.text()).not.toContain("synthetic-sensitive-code");
});

test("signed-out screen offers login and explains running work", async ({ page }) => {
  await page.goto("/auth/signed-out");
  await expect(page.getByRole("heading", { name: "You’re signed out" })).toBeVisible();
  await expect(page.getByRole("link", { name: "Sign in" })).toHaveAttribute("href", "/auth/sign-in");
  await expect(page.getByText("Already authorized runs continue.", { exact: false })).toBeVisible();
});
