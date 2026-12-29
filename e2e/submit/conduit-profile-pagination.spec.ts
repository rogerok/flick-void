import { test, expect, type Page } from "@playwright/test";

interface RecordedArticlesRequest {
  author: string | null;
  favorited: string | null;
  limit: string | null;
  offset: string | null;
}

function makeProfileArticle(tab: "author" | "favorited", username: string, offset: number) {
  const pageNumber = Math.floor(offset / 10) + 1;
  const label = tab === "author" ? "Authored" : "Favorited";
  return {
    slug: `${username}-${tab}-page-${pageNumber}`,
    title: `${label} Article Page ${pageNumber}`,
    description: `${label} synthetic article for offset ${offset}`,
    tagList: ["pagination"],
    createdAt: "2026-01-01T00:00:00.000Z",
    updatedAt: "2026-01-01T00:00:00.000Z",
    favorited: tab === "favorited",
    favoritesCount: tab === "favorited" ? 1 : 0,
    author: {
      username: tab === "author" ? username : "other-author",
      bio: null,
      image: null,
      following: false,
    },
  };
}

async function mockProfileAndArticles(
  page: Page,
  username: string,
  articlesCount: number,
  requests: RecordedArticlesRequest[],
): Promise<void> {
  await page.route(`**/api/profiles/${username}`, async (route) => {
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        profile: {
          username,
          bio: `Bio for ${username}`,
          image: null,
          following: false,
        },
      }),
    });
  });

  await page.route("**/api/articles*", async (route) => {
    const url = new URL(route.request().url());
    const author = url.searchParams.get("author");
    const favorited = url.searchParams.get("favorited");
    const limit = url.searchParams.get("limit");
    const offsetParam = url.searchParams.get("offset");
    requests.push({ author, favorited, limit, offset: offsetParam });

    const offset = Number(offsetParam ?? "0");
    const safeOffset = Number.isFinite(offset) && offset >= 0 ? offset : 0;
    const tab = favorited ? "favorited" : "author";

    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        articles: [makeProfileArticle(tab, username, safeOffset)],
        articlesCount,
      }),
    });
  });
}

test.describe("Issue #294: Profile pagination on My Articles and Favorited Articles tabs", () => {
  test("paginates My Articles and Favorited Articles with canonical page 1 and tab-switch URLs", async ({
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

    const requests: RecordedArticlesRequest[] = [];
    await mockProfileAndArticles(page, "alice", 35, requests);

    // My Articles page 1 (canonical /profile/alice).
    await page.goto("/profile/alice", { waitUntil: "load" });
    await expect(page.locator("h4")).toHaveText("alice");
    await expect(page.locator(".article-preview h1")).toHaveText("Authored Article Page 1");

    const pageItems = page.locator(".pagination .page-item");
    await expect(pageItems).toHaveCount(4);
    await expect(pageItems.locator(".page-link")).toHaveText(["1", "2", "3", "4"]);
    await expect(page.locator(".pagination .page-item.active .page-link")).toHaveText("1");
    await expect(page.locator(".pagination a.page-link", { hasText: /^1$/ })).toHaveAttribute(
      "href",
      "/profile/alice",
    );
    await expect(page.locator(".pagination a.page-link", { hasText: /^2$/ })).toHaveAttribute(
      "href",
      "/profile/alice?page=2",
    );
    expect(requests).toContainEqual({
      author: "alice",
      favorited: null,
      limit: "10",
      offset: "0",
    });

    // Click page 2 on My Articles -> /profile/alice?page=2 & offset=10.
    await page.locator(".pagination a.page-link", { hasText: /^2$/ }).click();
    await expect(page).toHaveURL(/\/profile\/alice\?page=2$/);
    await expect(page.locator(".article-preview h1")).toHaveText("Authored Article Page 2");
    await expect(page.locator(".pagination .page-item.active .page-link")).toHaveText("2");
    expect(requests).toContainEqual({
      author: "alice",
      favorited: null,
      limit: "10",
      offset: "10",
    });

    // Click back to page 1 -> canonical /profile/alice without ?page=.
    await page.locator(".pagination a.page-link", { hasText: /^1$/ }).click();
    await expect(page).toHaveURL(/\/profile\/alice$/);
    await expect(page.locator(".article-preview h1")).toHaveText("Authored Article Page 1");
    await expect(page.locator(".pagination .page-item.active .page-link")).toHaveText("1");

    // Navigate to page 2 again, then switch to Favorited Articles tab -> canonical /profile/alice/favorites (no stale ?page=).
    await page.locator(".pagination a.page-link", { hasText: /^2$/ }).click();
    await expect(page).toHaveURL(/\/profile\/alice\?page=2$/);

    await page.locator(".articles-toggle a.nav-link", { hasText: "Favorited Articles" }).click();
    await expect(page).toHaveURL(/\/profile\/alice\/favorites$/);
    await expect(page.locator(".article-preview h1")).toHaveText("Favorited Article Page 1");
    await expect(pageItems).toHaveCount(4);
    await expect(page.locator(".pagination .page-item.active .page-link")).toHaveText("1");
    await expect(page.locator(".pagination a.page-link", { hasText: /^1$/ })).toHaveAttribute(
      "href",
      "/profile/alice/favorites",
    );
    await expect(page.locator(".pagination a.page-link", { hasText: /^2$/ })).toHaveAttribute(
      "href",
      "/profile/alice/favorites?page=2",
    );
    expect(requests).toContainEqual({
      author: null,
      favorited: "alice",
      limit: "10",
      offset: "0",
    });

    // Click page 2 on Favorited Articles -> /profile/alice/favorites?page=2 & offset=10.
    await page.locator(".pagination a.page-link", { hasText: /^2$/ }).click();
    await expect(page).toHaveURL(/\/profile\/alice\/favorites\?page=2$/);
    await expect(page.locator(".article-preview h1")).toHaveText("Favorited Article Page 2");
    await expect(page.locator(".pagination .page-item.active .page-link")).toHaveText("2");
    expect(requests).toContainEqual({
      author: null,
      favorited: "alice",
      limit: "10",
      offset: "10",
    });

    // Click back to page 1 on Favorited Articles -> canonical /profile/alice/favorites.
    await page.locator(".pagination a.page-link", { hasText: /^1$/ }).click();
    await expect(page).toHaveURL(/\/profile\/alice\/favorites$/);
    await expect(page.locator(".article-preview h1")).toHaveText("Favorited Article Page 1");
    await expect(page.locator(".pagination .page-item.active .page-link")).toHaveText("1");

    // Go to favorited page 2, then switch back to My Articles -> canonical /profile/alice without ?page=.
    await page.locator(".pagination a.page-link", { hasText: /^2$/ }).click();
    await expect(page).toHaveURL(/\/profile\/alice\/favorites\?page=2$/);
    await page.locator(".articles-toggle a.nav-link", { hasText: "My Articles" }).click();
    await expect(page).toHaveURL(/\/profile\/alice$/);
    await expect(page.locator(".article-preview h1")).toHaveText("Authored Article Page 1");
    await expect(page.locator(".pagination .page-item.active .page-link")).toHaveText("1");

    expect(pageErrors).toEqual([]);
    expect(consoleErrors).toEqual([]);
  });

  test("clamps non-positive ?page=0 and ?page=-2 to offset=0 and highlights page 1", async ({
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

    const requests: RecordedArticlesRequest[] = [];
    await mockProfileAndArticles(page, "alice", 35, requests);

    await page.goto("/profile/alice?page=0", { waitUntil: "load" });
    await expect(page.locator(".article-preview h1")).toHaveText("Authored Article Page 1");
    await expect(page.locator(".pagination .page-item.active .page-link")).toHaveText("1");
    expect(requests).toContainEqual({
      author: "alice",
      favorited: null,
      limit: "10",
      offset: "0",
    });

    requests.length = 0;
    await page.goto("/profile/alice/favorites?page=-2", { waitUntil: "load" });
    await expect(page.locator(".article-preview h1")).toHaveText("Favorited Article Page 1");
    await expect(page.locator(".pagination .page-item.active .page-link")).toHaveText("1");
    expect(requests).toContainEqual({
      author: null,
      favorited: "alice",
      limit: "10",
      offset: "0",
    });

    expect(pageErrors).toEqual([]);
    expect(consoleErrors).toEqual([]);
  });

  test("reuses windowed View.pagination when profile articlesCount is large", async ({ page }) => {
    const pageErrors: string[] = [];
    const consoleErrors: string[] = [];
    page.on("pageerror", (err) => pageErrors.push(err.message));
    page.on("console", (msg) => {
      if (msg.type() === "error") {
        consoleErrors.push(msg.text());
      }
    });

    const requests: RecordedArticlesRequest[] = [];
    await mockProfileAndArticles(page, "alice", 100_000, requests);

    await page.goto("/profile/alice?page=5000", { waitUntil: "load" });
    await expect(page.locator(".article-preview h1")).toHaveText("Authored Article Page 5000");

    const pageItems = page.locator(".pagination .page-item");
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
    expect(requests).toContainEqual({
      author: "alice",
      favorited: null,
      limit: "10",
      offset: "49990",
    });

    expect(pageErrors).toEqual([]);
    expect(consoleErrors).toEqual([]);
  });
});
