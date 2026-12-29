import { test, expect, type Page } from "@playwright/test";

function makeArticlePreview(offset: number) {
  const pageNumber = Math.floor(offset / 10) + 1;
  return {
    slug: `perf-article-page-${pageNumber}`,
    title: `Perf Article Page ${pageNumber}`,
    description: `Synthetic article for offset ${offset}`,
    tagList: ["tag-001"],
    createdAt: "2026-01-01T00:00:00.000Z",
    updatedAt: "2026-01-01T00:00:00.000Z",
    favorited: false,
    favoritesCount: 0,
    author: {
      username: "perf-author",
      bio: null,
      image: null,
      following: false,
    },
  };
}

function makeTags(count: number): string[] {
  return Array.from({ length: count }, (_, idx) => `tag-${String(idx + 1).padStart(3, "0")}`);
}

async function mockArticlesAndTags(
  page: Page,
  articlesCount: number,
  tagCount: number,
): Promise<void> {
  const tags = makeTags(tagCount);
  await page.route("**/api/articles*", async (route) => {
    const url = new URL(route.request().url());
    const offset = Number(url.searchParams.get("offset") ?? "0");
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        articles: [makeArticlePreview(Number.isFinite(offset) ? offset : 0)],
        articlesCount,
      }),
    });
  });

  await page.route("**/api/tags", async (route) => {
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({ tags }),
    });
  });
}

test.describe("Issue #299: Windowed View.pagination and bounded Home.sidebar tags", () => {
  test("windows 100000-article pagination to <= 11 items and bounds 200 sidebar tags with expand/collapse", async ({
    page,
  }) => {
    const pageErrors: string[] = [];
    const consoleErrors: string[] = [];
    page.on("pageerror", (err) => pageErrors.push(err.message));
    page.on("console", (msg) => {
      if (msg.type() === "error") {
        consoleErrors.push(msg.text());
      }
    });

    await mockArticlesAndTags(page, 100_000, 200);

    // Page 1: bounded pagination + bounded initial sidebar tags.
    await page.goto("/", { waitUntil: "load" });
    await expect(page.locator(".article-preview h1")).toHaveText("Perf Article Page 1");

    const pageItems = page.locator(".pagination .page-item");
    await expect(pageItems).toHaveCount(5);
    expect(await pageItems.count()).toBeLessThanOrEqual(11);
    await expect(pageItems.locator(".page-link")).toHaveText(["1", "2", "3", "...", "10000"]);
    await expect(page.locator(".pagination .page-item.active .page-link")).toHaveText("1");

    const disabledItems = page.locator(".pagination .page-item.disabled");
    await expect(disabledItems).toHaveCount(1);
    await expect(disabledItems.locator("a")).toHaveCount(0);
    await expect(disabledItems.locator('span.page-link[aria-hidden="true"]')).toHaveText("...");

    // Sidebar starts collapsed to 30 tags with an accessible expand toggle.
    const tagPills = page.locator(".sidebar .tag-list .tag-pill");
    await expect(tagPills).toHaveCount(30);
    await expect(tagPills.first()).toHaveText("tag-001");
    await expect(tagPills.last()).toHaveText("tag-030");

    const toggleButton = page.locator(".sidebar button[data-sidebar-tags-toggle]");
    await expect(toggleButton).toBeVisible();
    await expect(toggleButton).toHaveAttribute("type", "button");
    await expect(toggleButton).toHaveAttribute("aria-pressed", "false");
    await expect(toggleButton).toHaveText("Show more tags (170)");

    // Expand to all 200 tags, then collapse back to 30.
    await toggleButton.click();
    await expect(tagPills).toHaveCount(200);
    await expect(tagPills.last()).toHaveText("tag-200");
    await expect(toggleButton).toHaveAttribute("aria-pressed", "true");
    await expect(toggleButton).toHaveText("Show fewer tags");

    await toggleButton.click();
    await expect(tagPills).toHaveCount(30);
    await expect(toggleButton).toHaveAttribute("aria-pressed", "false");
    await expect(toggleButton).toHaveText("Show more tags (170)");

    // Middle page 5000: first, left ellipsis, 4998..5002, right ellipsis, last (9 <= 11 items).
    await page.goto("/?page=5000", { waitUntil: "load" });
    await expect(page.locator(".article-preview h1")).toHaveText("Perf Article Page 5000");
    await expect(pageItems).toHaveCount(9);
    expect(await pageItems.count()).toBeLessThanOrEqual(11);
    await expect(pageItems.locator(".page-link")).toHaveText([
      "1",
      "...",
      "4998",
      "4999",
      "5000",
      "5001",
      "5002",
      "...",
      "10000",
    ]);
    await expect(page.locator(".pagination .page-item.active .page-link")).toHaveText("5000");
    await expect(disabledItems).toHaveCount(2);

    // Clicking neighbor page 5001 navigates via SPA route link and shifts window.
    await page.locator('.pagination a.page-link', { hasText: /^5001$/ }).click();
    await expect(page).toHaveURL(/\/\?page=5001$/);
    await expect(page.locator(".article-preview h1")).toHaveText("Perf Article Page 5001");
    await expect(page.locator(".pagination .page-item.active .page-link")).toHaveText("5001");
    await expect(pageItems.locator(".page-link")).toHaveText([
      "1",
      "...",
      "4999",
      "5000",
      "5001",
      "5002",
      "5003",
      "...",
      "10000",
    ]);

    // Last page 10000: 5 items (<= 11).
    await page.goto("/?page=10000", { waitUntil: "load" });
    await expect(page.locator(".article-preview h1")).toHaveText("Perf Article Page 10000");
    await expect(pageItems).toHaveCount(5);
    await expect(pageItems.locator(".page-link")).toHaveText(["1", "...", "9998", "9999", "10000"]);
    await expect(page.locator(".pagination .page-item.active .page-link")).toHaveText("10000");

    expect(pageErrors).toEqual([]);
    expect(consoleErrors).toEqual([]);
  });

  test("preserves unwindowed pagination and omits tag toggle for small datasets", async ({
    page,
  }) => {
    await mockArticlesAndTags(page, 50, 5);

    await page.goto("/", { waitUntil: "load" });
    await expect(page.locator(".article-preview h1")).toHaveText("Perf Article Page 1");

    const pageItems = page.locator(".pagination .page-item");
    await expect(pageItems).toHaveCount(5);
    await expect(pageItems.locator(".page-link")).toHaveText(["1", "2", "3", "4", "5"]);
    await expect(page.locator(".pagination .page-item.disabled")).toHaveCount(0);

    await expect(page.locator(".sidebar .tag-list .tag-pill")).toHaveCount(5);
    await expect(page.locator(".sidebar button[data-sidebar-tags-toggle]")).toHaveCount(0);
  });
});
