import { test, expect, type APIRequestContext, type Page } from "@playwright/test";

const BASE_URL = process.env.BASE_URL ?? "http://127.0.0.1:8039";

interface CreatedUser {
  username: string;
  email: string;
  password: string;
  token: string;
}

interface CreatedArticle {
  slug: string;
  title: string;
  tag: string;
}

interface Deferred<T> {
  promise: Promise<T>;
  resolve: (value: T) => void;
}

function deferred<T>(): Deferred<T> {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((res) => {
    resolve = res;
  });
  return { promise, resolve };
}

let seq = 0;
function uniqueSuffix(): string {
  seq += 1;
  return `${Date.now()}_${seq}_${Math.random().toString(36).slice(2, 6)}`;
}

async function registerUserApi(request: APIRequestContext, prefix: string): Promise<CreatedUser> {
  const id = uniqueSuffix();
  const username = `${prefix}_${id}`;
  const email = `${username}@example.test`;
  const password = "password123";
  const resp = await request.post(`${BASE_URL}/api/users`, {
    data: { user: { username, email, password } },
  });
  expect(resp.status()).toBe(201);
  const body = await resp.json();
  return { username, email, password, token: body.user.token as string };
}

async function createArticleApi(
  request: APIRequestContext,
  token: string,
  title: string,
  tag: string,
): Promise<CreatedArticle> {
  const resp = await request.post(`${BASE_URL}/api/articles`, {
    headers: { Authorization: `Token ${token}` },
    data: {
      article: {
        title,
        description: `Description for ${title}`,
        body: `Body for ${title}`,
        tagList: [tag],
      },
    },
  });
  expect(resp.status()).toBe(201);
  const body = await resp.json();
  return { slug: body.article.slug as string, title, tag };
}

async function signInBrowser(page: Page, user: CreatedUser): Promise<void> {
  await page.goto("/login", { waitUntil: "load" });
  await page.fill('input[name="email"]', user.email);
  await page.fill('input[name="password"]', user.password);
  await page.click('button[type="submit"]');
  await expect(page.locator(`nav a[href="/profile/${user.username}"]`)).toBeVisible();
}

test.describe("Issue #291: Article.remove error feedback and concurrent Delete deduplication", () => {
  test("clicking both Delete Article buttons while in flight sends at most 1 DELETE, disables both, and 204 navigates home and invalidates articles and tags", async ({
    page,
    request,
  }) => {
    const user = await registerUserApi(request, "t291dedup");
    const uniqueTag = `deltag${uniqueSuffix()}`;
    const article = await createArticleApi(
      request,
      user.token,
      `Dedup Delete Article ${uniqueSuffix()}`,
      uniqueTag,
    );

    await signInBrowser(page, user);
    // Warm the home feed & tags cache first so invalidation after delete is observable.
    await page.goto("/", { waitUntil: "load" });
    await expect(page.locator(".article-preview", { hasText: article.title })).toBeVisible();
    await expect(page.locator(".sidebar .tag-list", { hasText: uniqueTag })).toBeVisible();

    await page.locator(".article-preview a.preview-link", { hasText: article.title }).click();
    await expect(page).toHaveURL(new RegExp(`/article/${article.slug}$`));
    await expect(page.locator(".article-page h1")).toHaveText(article.title);

    const deleteButtons = page.locator('button:has-text("Delete Article")');
    await expect(deleteButtons).toHaveCount(2);
    const bannerDelete = page.locator('.banner button:has-text("Delete Article")');
    const footerDelete = page.locator('.article-actions button:has-text("Delete Article")');
    await expect(bannerDelete.locator("i.ion-trash-a")).toHaveCount(1);
    await expect(footerDelete.locator("i.ion-trash-a")).toHaveCount(1);

    const deleteSeen = deferred<void>();
    const releaseDelete = deferred<void>();
    let deleteCount = 0;
    let articlesGetAfterDelete = 0;
    let tagsGetAfterDelete = 0;
    let deleteStarted = false;

    await page.route("**/api/articles?*", async (route) => {
      if (deleteStarted && route.request().method() === "GET") {
        articlesGetAfterDelete += 1;
      }
      await route.continue();
    });
    await page.route("**/api/tags", async (route) => {
      if (deleteStarted && route.request().method() === "GET") {
        tagsGetAfterDelete += 1;
      }
      await route.continue();
    });
    await page.route(`**/api/articles/${article.slug}`, async (route) => {
      if (route.request().method() === "DELETE") {
        deleteCount += 1;
        deleteStarted = true;
        deleteSeen.resolve();
        await releaseDelete.promise;
      }
      await route.continue();
    });

    // Click top banner Delete Article button and hold DELETE in flight.
    await bannerDelete.click();
    await deleteSeen.promise;

    // Both banner and bottom .article-actions Delete buttons disable together.
    await expect(bannerDelete).toBeDisabled();
    await expect(footerDelete).toBeDisabled();

    // Dispatching clicks on BOTH buttons while in flight must never trigger a 2nd DELETE.
    await footerDelete.evaluate((el) =>
      el.dispatchEvent(new MouseEvent("click", { bubbles: true })),
    );
    await bannerDelete.evaluate((el) =>
      el.dispatchEvent(new MouseEvent("click", { bubbles: true })),
    );
    expect(deleteCount).toBe(1);

    // Release real 204 response -> navigates to "/" and invalidates ["articles", "tags"].
    releaseDelete.resolve();
    await expect(page).toHaveURL(/\/$/);
    await expect(page.locator(".article-preview", { hasText: article.title })).toHaveCount(0);
    await expect(page.locator(".sidebar .tag-list", { hasText: uniqueTag })).toHaveCount(0);
    expect(deleteCount).toBe(1);
    expect(articlesGetAfterDelete).toBeGreaterThanOrEqual(1);
    expect(tagsGetAfterDelete).toBeGreaterThanOrEqual(1);

    // Independent server oracle confirms the article is actually deleted.
    const apiCheck = await request.get(`${BASE_URL}/api/articles/${article.slug}`);
    expect(apiCheck.status()).toBe(404);
  });

  test("403, 404, 500, and network abort render visible role=alert without auto-retry and clear cleanly on revisit", async ({
    page,
    request,
  }) => {
    const user = await registerUserApi(request, "t291err");
    const article = await createArticleApi(
      request,
      user.token,
      `Error Feedback Article ${uniqueSuffix()}`,
      `errtag${uniqueSuffix()}`,
    );

    await signInBrowser(page, user);
    await page.goto(`/article/${article.slug}`, { waitUntil: "load" });
    await expect(page.locator(".article-page h1")).toHaveText(article.title);

    let mode: "403" | "404" | "500" | "abort" = "403";
    let deleteCount = 0;

    await page.route(`**/api/articles/${article.slug}`, async (route) => {
      if (route.request().method() === "DELETE") {
        deleteCount += 1;
        if (mode === "403") {
          await route.fulfill({
            status: 403,
            contentType: "application/json",
            body: JSON.stringify({ errors: { article: ["forbidden"] } }),
          });
          return;
        }
        if (mode === "404") {
          await route.fulfill({
            status: 404,
            contentType: "application/json",
            body: JSON.stringify({ errors: { article: ["not found"] } }),
          });
          return;
        }
        if (mode === "500") {
          await route.fulfill({
            status: 500,
            contentType: "application/json",
            body: "",
          });
          return;
        }
        await route.abort("internetdisconnected");
        return;
      }
      await route.continue();
    });

    const bannerDelete = page.locator('.banner button:has-text("Delete Article")');
    const footerDelete = page.locator('.article-actions button:has-text("Delete Article")');
    const alert = page.locator('[role="alert"][data-void-role="article-delete-error"]');

    // 1. 403 Forbidden
    await bannerDelete.click();
    await expect(alert).toHaveCount(1);
    await expect(alert).toBeVisible();
    await expect(alert).toHaveText("You do not have permission to delete this article.");
    await expect(page).toHaveURL(new RegExp(`/article/${article.slug}$`));
    await expect(bannerDelete).toBeEnabled();
    await expect(footerDelete).toBeEnabled();
    expect(deleteCount).toBe(1);

    // 2. 404 NotFound (clicked from bottom .article-actions button)
    mode = "404";
    await footerDelete.click();
    await expect(alert).toHaveCount(1);
    await expect(alert).toHaveText("This article has already been deleted or could not be found.");
    await expect(page).toHaveURL(new RegExp(`/article/${article.slug}$`));
    await expect(bannerDelete).toBeEnabled();
    await expect(footerDelete).toBeEnabled();
    expect(deleteCount).toBe(2);

    // 3. 500 Internal Server Error -> uncertain outcome advising refresh, zero auto-retry, no raw DecodeError
    mode = "500";
    await bannerDelete.click();
    await expect(alert).toHaveCount(1);
    await expect(alert).toHaveText(
      "Could not confirm whether the article was deleted. Please refresh and try again.",
    );
    await expect(alert).not.toContainText(user.token);
    await expect(page).toHaveURL(new RegExp(`/article/${article.slug}$`));
    await expect(bannerDelete).toBeEnabled();
    await expect(footerDelete).toBeEnabled();
    expect(deleteCount).toBe(3);

    // 4. Network abort -> uncertain outcome advising refresh, zero auto-retry
    mode = "abort";
    await footerDelete.click();
    await expect(alert).toHaveCount(1);
    await expect(alert).toHaveText(
      "Could not confirm whether the article was deleted. Please refresh and try again.",
    );
    await expect(page).toHaveURL(new RegExp(`/article/${article.slug}$`));
    await expect(bannerDelete).toBeEnabled();
    await expect(footerDelete).toBeEnabled();
    expect(deleteCount).toBe(4);

    // Navigating away and returning to the same article clears the stale alert cleanly.
    await page.locator('nav a:has-text("Home")').click();
    await expect(page).toHaveURL(/\/$/);
    await page.locator(".article-preview a.preview-link", { hasText: article.title }).click();
    await expect(page).toHaveURL(new RegExp(`/article/${article.slug}$`));
    await expect(alert).toHaveCount(0);
  });

  test("stale 401 after navigation does not hijack the active article, while active 401 clears stale auth and redirects to /login", async ({
    page,
    request,
  }) => {
    const user = await registerUserApi(request, "t291auth");
    const articleA = await createArticleApi(
      request,
      user.token,
      `Stale Nav Article A ${uniqueSuffix()}`,
      `authtag${uniqueSuffix()}`,
    );
    const articleB = await createArticleApi(
      request,
      user.token,
      `Active Auth Article B ${uniqueSuffix()}`,
      `authtag${uniqueSuffix()}`,
    );

    await signInBrowser(page, user);
    const signedInToken = await page.evaluate(() => window.localStorage.getItem("jwtToken"));
    expect(signedInToken).toBeTruthy();
    await page.goto(`/article/${articleA.slug}`, { waitUntil: "load" });
    await expect(page.locator(".article-page h1")).toHaveText(articleA.title);

    const deleteASeen = deferred<void>();
    const releaseDeleteA = deferred<void>();

    await page.route(`**/api/articles/${articleA.slug}`, async (route) => {
      if (route.request().method() === "DELETE") {
        deleteASeen.resolve();
        await releaseDeleteA.promise;
        await route.fulfill({
          status: 401,
          contentType: "application/json",
          body: JSON.stringify({ errors: { user: ["unauthorized"] } }),
        });
        return;
      }
      await route.continue();
    });

    await page.route(`**/api/articles/${articleB.slug}`, async (route) => {
      if (route.request().method() === "DELETE") {
        await route.fulfill({
          status: 401,
          contentType: "application/json",
          body: JSON.stringify({ errors: { user: ["unauthorized"] } }),
        });
        return;
      }
      await route.continue();
    });

    // Start DELETE on article A, then navigate away to Home -> article B before it settles.
    const deleteARespPromise = page.waitForResponse(
      (resp) =>
        resp.request().method() === "DELETE" &&
        resp.url().includes(`/api/articles/${articleA.slug}`),
    );
    await page.locator('.banner button:has-text("Delete Article")').click();
    await deleteASeen.promise;

    await page.locator('nav a:has-text("Home")').click();
    await expect(page).toHaveURL(/\/$/);
    await page.locator(".article-preview a.preview-link", { hasText: articleB.title }).click();
    await expect(page).toHaveURL(new RegExp(`/article/${articleB.slug}$`));
    await expect(page.locator(".article-page h1")).toHaveText(articleB.title);

    // Article B's Delete buttons are enabled even while article A's abandoned DELETE is in flight.
    const bannerDeleteB = page.locator('.banner button:has-text("Delete Article")');
    await expect(bannerDeleteB).toBeEnabled();

    // Release article A's late 401 -> must be dropped as stale (no auth clear, no redirect, no alert).
    releaseDeleteA.resolve();
    const deleteAResp = await deleteARespPromise;
    expect(deleteAResp.status()).toBe(401);
    expect(await deleteAResp.finished()).toBeNull();
    await expect(page).toHaveURL(new RegExp(`/article/${articleB.slug}$`));
    await expect(page.locator(`nav a[href="/profile/${user.username}"]`)).toBeVisible();
    await expect(page.locator('[role="alert"]')).toHaveCount(0);
    const tokenWhileOnB = await page.evaluate(() => window.localStorage.getItem("jwtToken"));
    expect(tokenWhileOnB).toBe(signedInToken);

    // Now click Delete on active article B -> active 401 clears stale auth and redirects to /login.
    await bannerDeleteB.click();
    await expect(page).toHaveURL(/\/login$/);
    await expect(page.locator('nav a[href="/login"]')).toBeVisible();
    const tokenAfter401 = await page.evaluate(() => window.localStorage.getItem("jwtToken"));
    expect(tokenAfter401).toBeNull();
  });

  test("late 204 after navigating away still invalidates articles and tags without hijacking navigation", async ({
    page,
    request,
  }) => {
    const user = await registerUserApi(request, "t291late204");
    const uniqueTag = `late204tag${uniqueSuffix()}`;
    const articleA = await createArticleApi(
      request,
      user.token,
      `Late 204 Article A ${uniqueSuffix()}`,
      uniqueTag,
    );

    await signInBrowser(page, user);
    await page.goto("/", { waitUntil: "load" });
    await expect(page.locator(".article-preview", { hasText: articleA.title })).toBeVisible();
    await expect(page.locator(".sidebar .tag-list", { hasText: uniqueTag })).toBeVisible();

    await page.locator(".article-preview a.preview-link", { hasText: articleA.title }).click();
    await expect(page).toHaveURL(new RegExp(`/article/${articleA.slug}$`));

    const deleteSeen = deferred<void>();
    const releaseDelete = deferred<void>();

    await page.route(`**/api/articles/${articleA.slug}`, async (route) => {
      if (route.request().method() === "DELETE") {
        deleteSeen.resolve();
        await releaseDelete.promise;
      }
      await route.continue();
    });

    await page.locator('.banner button:has-text("Delete Article")').click();
    await deleteSeen.promise;

    // Navigate away to Home while DELETE is still in flight -> article & tag are still cached.
    await page.locator('nav a:has-text("Home")').click();
    await expect(page).toHaveURL(/\/$/);
    await expect(page.locator(".article-preview", { hasText: articleA.title })).toBeVisible();

    // Release real 204 -> invalidates ["articles", "tags"] so deleted article and tag disappear.
    releaseDelete.resolve();
    await expect(page.locator(".article-preview", { hasText: articleA.title })).toHaveCount(0);
    await expect(page.locator(".sidebar .tag-list", { hasText: uniqueTag })).toHaveCount(0);
  });
});
