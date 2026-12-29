import { test, expect, type Page } from "@playwright/test";

interface RecordedListRequest {
  path: string;
  tag: string | null;
  author: string | null;
  favorited: string | null;
  limit: string | null;
  offset: string | null;
}

function makeArticle(slug: string, title: string, tagList: string[] = ["dragons"]) {
  return {
    slug,
    title,
    description: `Synthetic description for ${title}`,
    tagList,
    createdAt: "2026-01-01T00:00:00.000Z",
    updatedAt: "2026-01-01T00:00:00.000Z",
    favorited: false,
    favoritesCount: 0,
    author: {
      username: "alice",
      bio: null,
      image: null,
      following: false,
    },
  };
}

function trackErrors(page: Page): { pageErrors: string[]; consoleErrors: string[] } {
  const pageErrors: string[] = [];
  const consoleErrors: string[] = [];
  page.on("pageerror", (err) => pageErrors.push(err.message));
  page.on("console", (msg) => {
    if (msg.type() === "error") {
      consoleErrors.push(msg.text());
    }
  });
  return { pageErrors, consoleErrors };
}

async function expectRootUrl(page: Page): Promise<void> {
  await expect(page).toHaveURL(/^https?:\/\/[^/]+\/$/);
  const pathAndQuery = await page.evaluate(
    () => window.location.pathname + window.location.search,
  );
  expect(pathAndQuery).toBe("/");
}

async function mockFeedApi(
  page: Page,
  options: {
    articlesCount?: number;
    tags?: string[];
    listRequests: RecordedListRequest[];
    articleDetailRequests?: string[];
    profileRequests?: string[];
  },
): Promise<void> {
  const articlesCount = options.articlesCount ?? 35;
  const tags = options.tags ?? ["dragons", "c#", "a/b", "тег"];

  await page.route("**/api/tags", async (route) => {
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({ tags }),
    });
  });

  await page.route("**/api/articles**", async (route) => {
    const url = new URL(route.request().url());
    const pathname = url.pathname;

    if (pathname === "/api/articles" || pathname === "/api/articles/feed") {
      const tag = url.searchParams.get("tag");
      const author = url.searchParams.get("author");
      const favorited = url.searchParams.get("favorited");
      const limit = url.searchParams.get("limit");
      const offset = url.searchParams.get("offset");
      options.listRequests.push({ path: pathname, tag, author, favorited, limit, offset });

      const label =
        pathname === "/api/articles/feed"
          ? "Following Feed Page"
          : tag !== null
            ? `Tag ${tag} Page`
            : "Global Feed Page";
      const numericOffset = Number(offset ?? "0");
      const pageNum =
        Number.isFinite(numericOffset) && numericOffset >= 0
          ? Math.floor(numericOffset / 10) + 1
          : 1;

      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          articles: [
            makeArticle(
              `synthetic-${pageNum}-${tag ?? "all"}`,
              `${label} ${pageNum}`,
              tag ? [tag] : ["dragons"],
            ),
          ],
          articlesCount,
        }),
      });
      return;
    }

    options.articleDetailRequests?.push(pathname + url.search);
    await route.fulfill({
      status: 404,
      contentType: "application/json",
      body: JSON.stringify({ errors: { article: ["not found"] } }),
    });
  });

  await page.route("**/api/profiles**", async (route) => {
    const url = new URL(route.request().url());
    options.profileRequests?.push(url.pathname + url.search);
    await route.fulfill({
      status: 404,
      contentType: "application/json",
      body: JSON.stringify({ errors: { profile: ["not found"] } }),
    });
  });
}

test.describe("Issue #295: Clamp non-positive ?page= queries and redirect empty route segments", () => {
  test("clamps /?page=0 and /?page=-3 to offset=0 and highlights page 1", async ({ page }) => {
    const { pageErrors, consoleErrors } = trackErrors(page);
    const listRequests: RecordedListRequest[] = [];
    await mockFeedApi(page, { listRequests });

    await page.goto("/?page=0", { waitUntil: "load" });
    await expect(page.locator(".article-preview h1")).toHaveText("Global Feed Page 1");
    await expect(page.locator(".pagination .page-item.active .page-link")).toHaveText("1");
    expect(listRequests).toContainEqual({
      path: "/api/articles",
      tag: null,
      author: null,
      favorited: null,
      limit: "10",
      offset: "0",
    });
    expect(listRequests.every((r) => Number(r.offset ?? "0") >= 0)).toBe(true);

    listRequests.length = 0;
    await page.goto("/?page=-3", { waitUntil: "load" });
    await expect(page.locator(".article-preview h1")).toHaveText("Global Feed Page 1");
    await expect(page.locator(".pagination .page-item.active .page-link")).toHaveText("1");
    expect(listRequests).toContainEqual({
      path: "/api/articles",
      tag: null,
      author: null,
      favorited: null,
      limit: "10",
      offset: "0",
    });
    expect(listRequests.every((r) => Number(r.offset ?? "0") >= 0)).toBe(true);

    expect(pageErrors).toEqual([]);
    expect(consoleErrors).toEqual([]);
  });

  test("clamps /tag/dragons?page=0 and /tag/dragons?page=-5 to offset=0 and highlights page 1", async ({
    page,
  }) => {
    const { pageErrors, consoleErrors } = trackErrors(page);
    const listRequests: RecordedListRequest[] = [];
    await mockFeedApi(page, { listRequests });

    await page.goto("/tag/dragons?page=0", { waitUntil: "load" });
    await expect(page.locator(".feed-toggle .nav-link.active")).toHaveText("# dragons");
    await expect(page.locator(".article-preview h1")).toHaveText("Tag dragons Page 1");
    await expect(page.locator(".pagination .page-item.active .page-link")).toHaveText("1");
    expect(listRequests).toContainEqual({
      path: "/api/articles",
      tag: "dragons",
      author: null,
      favorited: null,
      limit: "10",
      offset: "0",
    });
    expect(listRequests.every((r) => Number(r.offset ?? "0") >= 0)).toBe(true);

    listRequests.length = 0;
    await page.goto("/tag/dragons?page=-5", { waitUntil: "load" });
    await expect(page.locator(".feed-toggle .nav-link.active")).toHaveText("# dragons");
    await expect(page.locator(".article-preview h1")).toHaveText("Tag dragons Page 1");
    await expect(page.locator(".pagination .page-item.active .page-link")).toHaveText("1");
    expect(listRequests).toContainEqual({
      path: "/api/articles",
      tag: "dragons",
      author: null,
      favorited: null,
      limit: "10",
      offset: "0",
    });
    expect(listRequests.every((r) => Number(r.offset ?? "0") >= 0)).toBe(true);

    expect(pageErrors).toEqual([]);
    expect(consoleErrors).toEqual([]);
  });

  test("clamps authenticated /?feed=following&page=0 to offset=0 and highlights page 1", async ({
    page,
  }) => {
    const { pageErrors, consoleErrors } = trackErrors(page);
    const listRequests: RecordedListRequest[] = [];
    await mockFeedApi(page, { listRequests });

    await page.route("**/api/user", async (route) => {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          user: {
            email: "alice@example.test",
            token: "fake.jwt.token",
            username: "alice",
            bio: null,
            image: null,
          },
        }),
      });
    });

    await page.addInitScript(() => {
      window.localStorage.setItem("jwtToken", "fake.jwt.token");
    });

    await page.goto("/?feed=following&page=0", { waitUntil: "load" });
    await expect(page.locator(".feed-toggle .nav-link.active")).toHaveText("Your Feed");
    await expect(page.locator(".article-preview h1")).toHaveText("Following Feed Page 1");
    await expect(page.locator(".pagination .page-item.active .page-link")).toHaveText("1");
    expect(listRequests).toContainEqual({
      path: "/api/articles/feed",
      tag: null,
      author: null,
      favorited: null,
      limit: "10",
      offset: "0",
    });
    expect(listRequests.every((r) => Number(r.offset ?? "0") >= 0)).toBe(true);

    expect(pageErrors).toEqual([]);
    expect(consoleErrors).toEqual([]);
  });

  test("/tag/ redirects cleanly to / without rendering a blank # tab or querying tag=", async ({
    page,
  }) => {
    const { pageErrors, consoleErrors } = trackErrors(page);
    const listRequests: RecordedListRequest[] = [];
    await mockFeedApi(page, { listRequests });

    await page.goto("/tag/", { waitUntil: "load" });
    await expectRootUrl(page);
    await expect(page.locator(".feed-toggle .nav-link.active")).toHaveText("Global Feed");
    await expect(page.locator(".feed-toggle .nav-link")).toHaveText(["Global Feed"]);
    await expect(page.locator(".article-preview h1")).toHaveText("Global Feed Page 1");
    expect(listRequests.some((r) => r.tag !== null)).toBe(false);
    expect(listRequests).toContainEqual({
      path: "/api/articles",
      tag: null,
      author: null,
      favorited: null,
      limit: "10",
      offset: "0",
    });

    expect(pageErrors).toEqual([]);
    expect(consoleErrors).toEqual([]);
  });

  test("/article/ and /profile/ redirect cleanly to / without empty-segment API requests", async ({
    page,
  }) => {
    const { pageErrors, consoleErrors } = trackErrors(page);
    const listRequests: RecordedListRequest[] = [];
    const articleDetailRequests: string[] = [];
    const profileRequests: string[] = [];
    await mockFeedApi(page, { listRequests, articleDetailRequests, profileRequests });

    await page.goto("/article/", { waitUntil: "load" });
    await expectRootUrl(page);
    await expect(page.locator(".feed-toggle .nav-link.active")).toHaveText("Global Feed");
    await expect(page.locator(".article-preview h1")).toHaveText("Global Feed Page 1");
    expect(articleDetailRequests).toEqual([]);

    listRequests.length = 0;
    await page.goto("/profile/", { waitUntil: "load" });
    await expectRootUrl(page);
    await expect(page.locator(".feed-toggle .nav-link.active")).toHaveText("Global Feed");
    await expect(page.locator(".article-preview h1")).toHaveText("Global Feed Page 1");
    expect(profileRequests).toEqual([]);
    expect(listRequests.some((r) => r.author !== null || r.favorited !== null)).toBe(false);

    listRequests.length = 0;
    await page.goto("/profile//favorites", { waitUntil: "load" });
    await expectRootUrl(page);
    await expect(page.locator(".feed-toggle .nav-link.active")).toHaveText("Global Feed");
    await expect(page.locator(".article-preview h1")).toHaveText("Global Feed Page 1");
    expect(profileRequests).toEqual([]);
    expect(listRequests.some((r) => r.author !== null || r.favorited !== null)).toBe(false);

    // Unauthenticated /editor/ still redirects to /login cleanly (#292).
    await page.goto("/editor/", { waitUntil: "load" });
    await expect(page).toHaveURL(/\/login$/);
    await expect(page.locator(".auth-page h1")).toContainText("Sign in");
    expect(articleDetailRequests).toEqual([]);

    expect(pageErrors).toEqual([]);
    expect(consoleErrors).toEqual([]);
  });

  test("navigating to Unicode and special-character tags renders # <tag> cleanly and queries that tag", async ({
    page,
  }) => {
    const { pageErrors, consoleErrors } = trackErrors(page);
    const listRequests: RecordedListRequest[] = [];
    await mockFeedApi(page, { listRequests });

    // Direct navigation to Unicode Cyrillic tag URL.
    await page.goto("/tag/%D1%82%D0%B5%D0%B3", { waitUntil: "load" });
    await expect(page.locator(".feed-toggle .nav-link.active")).toHaveText("# тег");
    await expect(page.locator(".article-preview h1")).toHaveText("Tag тег Page 1");
    expect(listRequests).toContainEqual({
      path: "/api/articles",
      tag: "тег",
      author: null,
      favorited: null,
      limit: "10",
      offset: "0",
    });

    // Direct navigation to encoded special-char tag "c#".
    listRequests.length = 0;
    await page.goto("/tag/c%23", { waitUntil: "load" });
    await expect(page.locator(".feed-toggle .nav-link.active")).toHaveText("# c#");
    await expect(page.locator(".article-preview h1")).toHaveText("Tag c# Page 1");
    expect(listRequests).toContainEqual({
      path: "/api/articles",
      tag: "c#",
      author: null,
      favorited: null,
      limit: "10",
      offset: "0",
    });

    // In-app sidebar navigation to tag containing a slash ("a/b").
    listRequests.length = 0;
    await page.locator(".sidebar .tag-list a.tag-pill", { hasText: /^a\/b$/ }).click();
    await expect(page).toHaveURL(/\/tag\/a%2Fb$/);
    await expect(page.locator(".feed-toggle .nav-link.active")).toHaveText("# a/b");
    await expect(page.locator(".article-preview h1")).toHaveText("Tag a/b Page 1");
    expect(listRequests).toContainEqual({
      path: "/api/articles",
      tag: "a/b",
      author: null,
      favorited: null,
      limit: "10",
      offset: "0",
    });

    expect(pageErrors).toEqual([]);
    expect(consoleErrors).toEqual([]);
  });
});
