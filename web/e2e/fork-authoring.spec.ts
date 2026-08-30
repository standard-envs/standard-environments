import { expect, test } from "@playwright/test";

const API = process.env.GE_P1_109_API_URL as string;
const CONTRIBUTOR = process.env.GE_P1_109_CONTRIBUTOR_ID as string;

test("discovers, forks, opens, and edits one exact draft revision", async ({
  page,
  request,
}) => {
  await page.goto("/tasks");
  await expect(page.getByText("Contributor Private")).toBeVisible();

  await page.getByRole("button", { name: "Fork harness/contributor-private" }).click();
  await page.getByLabel("Fork name").fill("browser-fork");
  await page.getByRole("button", { name: "Create fork" }).click();

  await expect(page).toHaveURL(/\/tasks\/drafts\/[0-9a-f-]{36}$/);
  const draftId = page.url().split("/").at(-1);
  expect(draftId).toMatch(/^[0-9a-f-]{36}$/);

  const editor = page.getByPlaceholder("Describe the work the agent must do…");
  await expect(editor).not.toHaveValue("");
  const write = page.waitForResponse(
    (response) =>
      response.request().method() === "PUT" &&
      response.url().endsWith(`/drafts/${draftId}/files/instruction.md`),
  );
  await editor.fill("Browser-updated exact instruction");
  await page.getByText("browser-fork", { exact: true }).click();
  expect((await write).ok()).toBe(true);

  await expect(editor).toHaveValue("Browser-updated exact instruction");
  const workspace = await request.get(`${API}/drafts/${draftId}/workspace`, {
    headers: { "X-Dev-User": CONTRIBUTOR },
  });
  expect(workspace.ok()).toBe(true);
  expect(await workspace.json()).toMatchObject({
    draft: { draft_id: draftId, name: "browser-fork" },
    sequence: 2,
    instruction: "Browser-updated exact instruction",
  });

  await page.getByRole("link", { name: "Compare with parent" }).click();
  await expect(page).toHaveURL(`/tasks/drafts/${draftId}/compare`);
  await expect(
    page.getByRole("heading", { name: "Parent vs fork comparison" }),
  ).toBeVisible();
  const changes = page.getByRole("region", { name: "Bundle changes" });
  await expect(changes.getByText("+ Browser-updated exact instruction")).toBeVisible();
  await expect(changes.getByText(/Task identity .* → harness\/browser-fork/)).toBeVisible();
  const fork = page.getByRole("region", { name: "Fork harness/browser-fork" });
  await expect(fork.getByText("not measured")).toHaveCount(4);
});
