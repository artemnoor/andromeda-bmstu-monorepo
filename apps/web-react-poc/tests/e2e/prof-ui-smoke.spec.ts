import { expect, test, type Page } from "@playwright/test";

const BASE_RELEASE = "bmstu-2026";

function sharedResultUrl(releaseKey: string, interests: readonly string[]): string {
  const payload = {
    version: 1,
    releaseKey,
    answers: { interests, activity: "practice_hours", avoid: [], comparisons: [] },
  };
  const encoded = Buffer.from(JSON.stringify(payload), "utf8").toString("base64url");
  return `/discover/?result=${encoded}`;
}

async function expectNoHorizontalOverflow(page: Page, label: string) {
  await expect.poll(async () => {
    const dimensions = await page.evaluate(() => ({
      viewport: document.documentElement.clientWidth,
      document: document.documentElement.scrollWidth,
    }));
    return dimensions.document <= dimensions.viewport ? 0 : dimensions.document - dimensions.viewport;
  }, { message: `${label}: horizontal overflow` }).toBe(0);
}

test("prof-test result, preference view, compare and shared-link smoke", async ({ page, request }) => {
  test.setTimeout(180_000);
  const browserErrors: string[] = [];
  page.on("pageerror", (error) => browserErrors.push(error.message));
  page.on("requestfailed", (request) => {
    if (!request.url().includes("favicon")) browserErrors.push(`${request.method()} ${request.url()} ${request.failure()?.errorText ?? ""}`);
  });

  const releaseResponse = await request.get("/api/v1/release");
  expect(releaseResponse.ok()).toBeTruthy();
  const releaseKey = (await releaseResponse.json()).release_key as string;
  expect(releaseKey.startsWith(BASE_RELEASE)).toBeTruthy();

  // 360px: first question opens and the "unsure" option is selectable by keyboard.
  // Use the trailing-slash prerender file on preview; the non-slash fallback has
  // a known React #418 hydration artefact that the published nginx route avoids.
  await page.setViewportSize({ width: 360, height: 900 });
  await page.goto("/discover/");
  await expect(page.getByRole("heading", { name: "Что тебе интересно изучать?" })).toBeVisible({ timeout: 45_000 });
  expect(browserErrors).toEqual([]);
  await expectNoHorizontalOverflow(page, "360 first question");
  const unsure = page.getByRole("button", { name: /Пока трудно выбрать/ });
  await unsure.focus();
  await page.keyboard.press("Enter");
  await expect(unsure).toHaveAttribute("aria-pressed", "true");

  // 1440px: the same first question stays within the viewport.
  await page.setViewportSize({ width: 1440, height: 900 });
  await expectNoHorizontalOverflow(page, "1440 first question");

  // Real shared result for interests 01 and 03 from the live API.
  await page.goto(sharedResultUrl(releaseKey, ["01", "03"]));
  await expect(page.getByText(/Открыт результат по ссылке/)).toBeVisible();
  await expect(page.getByRole("heading", { level: 2, name: "Лучшие совпадения" })).toBeVisible();
  await expectNoHorizontalOverflow(page, "1440 shared result");

  // Preference view: answers, existing searchable program list, local back.
  await page.getByRole("button", { name: "Посмотреть все предпочтения" }).click();
  await expect(page).toHaveURL(/view=preferences/);
  expect(new URL(page.url()).searchParams.has("result")).toBeTruthy();
  await expect(page.getByRole("heading", { level: 2, name: "Твои предпочтения" })).toBeVisible();
  const search = page.getByRole("searchbox", { name: "Найти программу в результатах" });
  await expect(search).toBeVisible();
  const list = page.getByRole("list", { name: "Все программы с учебными планами" });
  const firstRow = list.getByRole("listitem").first();
  const firstCode = (await firstRow.locator("span").first().innerText()).trim().split(/\s+/)[0] ?? "";
  expect(firstCode.length).toBeGreaterThan(0);
  await search.fill(firstCode);
  await expect(list.getByRole("listitem")).toHaveCount(1);

  await page.setViewportSize({ width: 360, height: 900 });
  await expectNoHorizontalOverflow(page, "360 preference view");
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.getByRole("button", { name: /Назад к рекомендациям/ }).click();
  await expect(page).not.toHaveURL(/view=preferences/);
  expect(new URL(page.url()).searchParams.has("result")).toBeTruthy();
  await expect(page.getByRole("heading", { level: 2, name: "Лучшие совпадения" })).toBeVisible();

  // The short link, QR and PDF are one share panel; the old ?result link still restores.
  const share = page.locator('[data-qa="result-share"]');
  await expect(share).toBeVisible();
  await expect(share.getByRole("button", { name: "Скопировать ссылку" })).toBeVisible();
  await expect(share.getByRole("button", { name: "Скачать PDF" })).toBeVisible();
  await expect(share.getByRole("img", { name: /QR-код/ })).toBeVisible();
  const compareLink = page.getByRole("link", { name: "Сравнить рекомендации" });
  await expect(compareLink).toHaveCount(1);
  await compareLink.click();
  await expect(page).toHaveURL(/\/compare\?/);
  const compareParams = new URL(page.url()).searchParams;
  expect(compareParams.get("shared")).toBe("1");
  const programKeys = compareParams.getAll("program");
  expect(programKeys).toHaveLength(3);
  for (const key of programKeys) expect(key.startsWith("program:")).toBeTruthy();
  await expectNoHorizontalOverflow(page, "compare page");

  // One department code keeps the same palette variable in catalogue, detail and comparison.
  await page.goto("/programs/");
  const card = page.locator("[data-program-key]").first();
  const cardKey = await card.getAttribute("data-program-key");
  expect(cardKey).toBeTruthy();
  const department = card.locator("[data-department-family]").first();
  const departmentCode = (await department.locator("span").first().innerText()).trim();
  const catalogColor = (await department.evaluate((element) => getComputedStyle(element).getPropertyValue("--department-color"))).trim();
  expect(catalogColor.length).toBeGreaterThan(0);

  await card.getByRole("link", { name: /Подробнее/ }).click();
  await expect(page).toHaveURL(/\/programs\/.+/);
  const detailDepartment = page.locator("[data-department-family]").first();
  await expect(detailDepartment.locator("span").first()).toHaveText(departmentCode);
  const detailColor = (await detailDepartment.evaluate((element) => getComputedStyle(element).getPropertyValue("--department-color"))).trim();

  await page.goto(`/compare?shared=1&program=${encodeURIComponent(cardKey!)}`);
  const compareDepartment = page.locator("[data-department-family]").first();
  await expect(compareDepartment.locator("span").first()).toHaveText(departmentCode);
  const compareColor = (await compareDepartment.evaluate((element) => getComputedStyle(element).getPropertyValue("--department-color"))).trim();

  expect(detailColor).toBe(catalogColor);
  expect(compareColor).toBe(catalogColor);
});
