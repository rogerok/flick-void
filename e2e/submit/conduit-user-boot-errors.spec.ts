import { test, expect, type APIRequestContext, type Page } from "@playwright/test";

const BASE_URL = process.env.BASE_URL ?? "http://127.0.0.1:8039";

interface CreatedUser {
  username: string;
  email: string;
  password: string;
  token: string;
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
): Promise<string> {
  const resp = await request.post(`${BASE_URL}/api/articles`, {
    headers: { Authorization: `Token ${token}` },
    data: {
      article: {
        title,
        description: `Description for ${title}`,
        body: `Body for ${title}`,
        tagList: ["boot-errors"],
      },
    },
  });
  expect(resp.status()).toBe(201);
  const body = await resp.json();
  return body.article.slug as string;
}

function trackPageErrors(page: Page): string[] {
  const pageErrors: string[] = [];
  page.on("pageerror", (error) => {
    pageErrors.push(error.message);
  });
  return pageErrors;
}

/**
 * Seeds `localStorage.jwtToken` on the app origin without triggering an authenticated
 * `/api/user` boot call before the caller installs its `/api/user` route interceptor.
 */
async function seedStoredJwtToken(page: Page, token: string): Promise<void> {
  await page.goto("/login", { waitUntil: "load" });
  await expect(page.locator('button[type="submit"]')).toBeVisible();
  await page.evaluate((tok) => {
    window.localStorage.setItem("jwtToken", tok);
  }, token);
}

async function readStoredJwtToken(page: Page): Promise<string | null> {
  return page.evaluate(() => window.localStorage.getItem("jwtToken"));
}

test.describe("Issue #326: /api/user boot error handling", () => {
  test("401 on /api/user clears stale jwtToken, recovers cleanly as Guest, and keeps public feed usable", async ({
    page,
    request,
  }) => {
    const pageErrors = trackPageErrors(page);
    const user = await registerUserApi(request, "boot401");
    const articleTitle = `Boot 401 Public Feed ${uniqueSuffix()}`;
    await createArticleApi(request, user.token, articleTitle);

    await seedStoredJwtToken(page, user.token);

    let userGetCount = 0;
    await page.route("**/api/user", async (route) => {
      if (route.request().method() === "GET") {
        userGetCount += 1;
        await route.fulfill({
          status: 401,
          contentType: "application/json",
          body: JSON.stringify({ errors: { message: ["Token is invalid or expired"] } }),
        });
        return;
      }
      await route.continue();
    });

    await page.goto("/", { waitUntil: "load" });

    await expect.poll(() => userGetCount).toBeGreaterThanOrEqual(1);
    await expect.poll(() => readStoredJwtToken(page)).toBeNull();

    await expect(page.locator("nav.navbar")).toBeVisible();
    await expect(page.locator('nav a[href="/login"]')).toContainText("Sign in");
    await expect(page.locator('nav a[href="/register"]')).toContainText("Sign up");
    await expect(page.locator(`nav a[href="/profile/${user.username}"]`)).toHaveCount(0);

    // Unrelated public content still loads cleanly after 401 recovery.
    await expect(page.locator(".article-preview", { hasText: articleTitle })).toBeVisible();
    expect(pageErrors).toEqual([]);
  });

  test("401 on /api/user redirects protected routes (/settings and /editor) to /login after clearing token", async ({
    page,
    request,
  }) => {
    const pageErrors = trackPageErrors(page);
    const user = await registerUserApi(request, "boot401guard");

    for (const protectedRoute of ["/settings", "/editor"]) {
      await seedStoredJwtToken(page, user.token);

      let userGetCount = 0;
      const routeHandler = async (route: Parameters<Parameters<Page["route"]>[1]>[0]) => {
        if (route.request().method() === "GET") {
          userGetCount += 1;
          await route.fulfill({
            status: 401,
            contentType: "application/json",
            body: JSON.stringify({ errors: { message: ["Unauthorized"] } }),
          });
          return;
        }
        await route.continue();
      };
      await page.route("**/api/user", routeHandler);

      await page.goto(protectedRoute, { waitUntil: "load" });

      await expect.poll(() => userGetCount).toBeGreaterThanOrEqual(1);
      await expect.poll(() => readStoredJwtToken(page)).toBeNull();
      await expect(page).toHaveURL(/\/login$/);
      await expect(page.locator(".auth-page h1")).toContainText("Sign in");
      await expect(page.locator("nav.navbar")).toBeVisible();

      await page.unroute("**/api/user", routeHandler);
    }

    expect(pageErrors).toEqual([]);
  });

  test("403 on /api/user clears jwtToken and transitions cleanly to Guest (matches Session.verify_auth_token; other 4xx tracked in #323)", async ({
    page,
    request,
  }) => {
    const pageErrors = trackPageErrors(page);
    const user = await registerUserApi(request, "boot403");

    await seedStoredJwtToken(page, user.token);

    let userGetCount = 0;
    await page.route("**/api/user", async (route) => {
      if (route.request().method() === "GET") {
        userGetCount += 1;
        await route.fulfill({
          status: 403,
          contentType: "application/json",
          body: JSON.stringify({ errors: { message: ["Access forbidden"] } }),
        });
        return;
      }
      await route.continue();
    });

    await page.goto("/", { waitUntil: "load" });

    await expect.poll(() => userGetCount).toBeGreaterThanOrEqual(1);
    await expect.poll(() => readStoredJwtToken(page)).toBeNull();
    await expect(page.locator("nav.navbar")).toBeVisible();
    await expect(page.locator('nav a[href="/login"]')).toBeVisible();
    await expect(page.locator('nav a[href="/register"]')).toBeVisible();
    await expect(page.locator(`nav a[href="/profile/${user.username}"]`)).toHaveCount(0);
    expect(pageErrors).toEqual([]);
  });

  test("500 on /api/user preserves jwtToken, keeps app stable without pageerrors, and recovers on reload once server recovers (#323 tracks dedicated AuthUnavailable retry UI)", async ({
    page,
    request,
  }) => {
    const pageErrors = trackPageErrors(page);
    const user = await registerUserApi(request, "boot500");
    const articleTitle = `Boot 500 Feed ${uniqueSuffix()}`;
    await createArticleApi(request, user.token, articleTitle);

    await seedStoredJwtToken(page, user.token);

    let userGetCount = 0;
    let articlesGetCount = 0;
    const first500Served = deferred<void>();
    const failWith500 = async (route: Parameters<Parameters<Page["route"]>[1]>[0]) => {
      if (route.request().method() === "GET") {
        userGetCount += 1;
        await route.fulfill({
          status: 500,
          contentType: "application/json",
          body: JSON.stringify({ errors: { server: ["Internal server error"] } }),
        });
        first500Served.resolve();
        return;
      }
      await route.continue();
    };
    const countArticlesGets = async (route: Parameters<Parameters<Page["route"]>[1]>[0]) => {
      if (route.request().method() === "GET") {
        articlesGetCount += 1;
      }
      await route.continue();
    };
    await page.route("**/api/user", failWith500);
    await page.route("**/api/articles*", countArticlesGets);

    await page.goto("/", { waitUntil: "load" });
    await first500Served.promise;
    // Wait for `verify_auth_token` to finish its 500 branch and settle `AuthUnavailable`,
    // which mounts `Home.page` once for a single GET /api/articles.
    await expect.poll(() => articlesGetCount).toBe(1);

    await expect(page.locator("nav.navbar")).toBeVisible();
    await expect(page.locator(".article-preview", { hasText: articleTitle })).toBeVisible();
    expect(articlesGetCount).toBe(1);
    // Transient 500 must NOT silently log the user out by deleting jwtToken.
    expect(await readStoredJwtToken(page)).toBe(user.token);

    // Reload while /api/user still returns 500 -> token remains preserved and app remains interactive.
    const articlesBeforeReload = articlesGetCount;
    await page.reload({ waitUntil: "load" });
    await expect.poll(() => userGetCount).toBeGreaterThanOrEqual(2);
    await expect.poll(() => articlesGetCount).toBe(articlesBeforeReload + 1);
    await expect(page.locator(".article-preview", { hasText: articleTitle })).toBeVisible();
    expect(articlesGetCount).toBe(articlesBeforeReload + 1);
    expect(await readStoredJwtToken(page)).toBe(user.token);

    // Once transient server error clears, reloading recovers the authenticated session using the preserved token.
    await page.unroute("**/api/user", failWith500);
    await page.unroute("**/api/articles*", countArticlesGets);
    await page.reload({ waitUntil: "load" });
    await expect(page.locator(`nav a[href="/profile/${user.username}"]`)).toBeVisible();
    expect(await readStoredJwtToken(page)).toBe(user.token);
    expect(pageErrors).toEqual([]);
  });

  test("network failure on /api/user preserves jwtToken, emits zero pageerrors, and recovers on reload once connectivity returns", async ({
    page,
    request,
  }) => {
    const pageErrors = trackPageErrors(page);
    const user = await registerUserApi(request, "bootnet");
    const articleTitle = `Boot Network Feed ${uniqueSuffix()}`;
    await createArticleApi(request, user.token, articleTitle);

    await seedStoredJwtToken(page, user.token);

    let userAbortCount = 0;
    let articlesGetCount = 0;
    const firstAbortSeen = deferred<void>();
    const abortUserFetch = async (route: Parameters<Parameters<Page["route"]>[1]>[0]) => {
      if (route.request().method() === "GET") {
        userAbortCount += 1;
        await route.abort("connectionrefused");
        firstAbortSeen.resolve();
        return;
      }
      await route.continue();
    };
    const countArticlesGets = async (route: Parameters<Parameters<Page["route"]>[1]>[0]) => {
      if (route.request().method() === "GET") {
        articlesGetCount += 1;
      }
      await route.continue();
    };
    await page.route("**/api/user", abortUserFetch);
    await page.route("**/api/articles*", countArticlesGets);

    await page.goto("/", { waitUntil: "load" });
    await firstAbortSeen.promise;

    await expect.poll(() => userAbortCount).toBeGreaterThanOrEqual(1);
    await expect.poll(() => articlesGetCount).toBe(1);
    await expect(page.locator("nav.navbar")).toBeVisible();
    await expect(page.locator(".article-preview", { hasText: articleTitle })).toBeVisible();
    expect(articlesGetCount).toBe(1);
    expect(await readStoredJwtToken(page)).toBe(user.token);

    // Restore network and reload -> preserved token restores signed-in navbar without re-login.
    await page.unroute("**/api/user", abortUserFetch);
    await page.unroute("**/api/articles*", countArticlesGets);
    await page.reload({ waitUntil: "load" });
    await expect(page.locator(`nav a[href="/profile/${user.username}"]`)).toBeVisible();
    expect(await readStoredJwtToken(page)).toBe(user.token);
    expect(pageErrors).toEqual([]);
  });
});

test.describe("Issue #326: Core non-comment 500 and network failure resilience", () => {
  test("GET /api/articles 500 and network failure render fallback without unhandled pageerrors and keep navigation interactive", async ({
    page,
  }) => {
    const pageErrors = trackPageErrors(page);

    // 1. HTTP 500 on articles feed
    let status500Count = 0;
    const failArticles500 = async (route: Parameters<Parameters<Page["route"]>[1]>[0]) => {
      if (route.request().method() === "GET") {
        status500Count += 1;
        await route.fulfill({
          status: 500,
          contentType: "application/json",
          body: JSON.stringify({ errors: { server: ["Internal server error"] } }),
        });
        return;
      }
      await route.continue();
    };
    await page.route("**/api/articles*", failArticles500);

    await page.goto("/", { waitUntil: "load" });
    await expect.poll(() => status500Count).toBeGreaterThanOrEqual(1);
    await expect(page.locator("nav.navbar")).toBeVisible();
    await expect(page.locator(".banner")).toBeVisible();
    await expect(page.locator('.article-preview [role="alert"]')).toContainText(
      "Unable to load articles",
    );
    await expect(page.locator(".article-preview button", { hasText: "Retry" })).toBeVisible();

    // App stays mounted and interactive after feed 500.
    await page.click('nav a[href="/login"]');
    await expect(page).toHaveURL(/\/login$/);
    await expect(page.locator('button[type="submit"]')).toBeVisible();

    await page.unroute("**/api/articles*", failArticles500);

    // 2. Network abort on articles feed
    let abortCount = 0;
    const abortArticles = async (route: Parameters<Parameters<Page["route"]>[1]>[0]) => {
      if (route.request().method() === "GET") {
        abortCount += 1;
        await route.abort("failed");
        return;
      }
      await route.continue();
    };
    await page.route("**/api/articles*", abortArticles);

    await page.goto("/", { waitUntil: "load" });
    await expect.poll(() => abortCount).toBeGreaterThanOrEqual(1);
    await expect(page.locator("nav.navbar")).toBeVisible();
    await expect(page.locator('.article-preview [role="alert"]')).toContainText(
      "Unable to load articles",
    );
    await expect(page.locator(".article-preview button", { hasText: "Retry" })).toBeVisible();

    expect(pageErrors).toEqual([]);
  });

  test("GET /api/tags 500 and network failure degrade sidebar gracefully while Global Feed still loads", async ({
    page,
    request,
  }) => {
    const pageErrors = trackPageErrors(page);
    const user = await registerUserApi(request, "tagsfail");
    const articleTitle = `Tags Resilience Article ${uniqueSuffix()}`;
    await createArticleApi(request, user.token, articleTitle);

    // 1. HTTP 500 on /api/tags
    let tags500Count = 0;
    const failTags500 = async (route: Parameters<Parameters<Page["route"]>[1]>[0]) => {
      tags500Count += 1;
      await route.fulfill({
        status: 500,
        contentType: "application/json",
        body: JSON.stringify({ errors: { server: ["Database error"] } }),
      });
    };
    await page.route("**/api/tags", failTags500);

    await page.goto("/", { waitUntil: "load" });
    await expect.poll(() => tags500Count).toBeGreaterThanOrEqual(1);
    await expect(page.locator("nav.navbar")).toBeVisible();
    await expect(page.locator(".feed-toggle")).toBeVisible();
    await expect(page.locator('.sidebar .tag-list [role="alert"]')).toContainText(
      "Unable to load tags",
    );
    await expect(page.locator(".sidebar .tag-list button", { hasText: "Retry" })).toBeVisible();
    await expect(page.locator(".article-preview", { hasText: articleTitle })).toBeVisible();

    await page.unroute("**/api/tags", failTags500);

    // 2. Network abort on /api/tags
    let tagsAbortCount = 0;
    const abortTags = async (route: Parameters<Parameters<Page["route"]>[1]>[0]) => {
      tagsAbortCount += 1;
      await route.abort("internetdisconnected");
    };
    await page.route("**/api/tags", abortTags);

    await page.reload({ waitUntil: "load" });
    await expect.poll(() => tagsAbortCount).toBeGreaterThanOrEqual(1);
    await expect(page.locator('.sidebar .tag-list [role="alert"]')).toContainText(
      "Unable to load tags",
    );
    await expect(page.locator(".sidebar .tag-list button", { hasText: "Retry" })).toBeVisible();
    await expect(page.locator(".article-preview", { hasText: articleTitle })).toBeVisible();

    expect(pageErrors).toEqual([]);
  });

  test("POST /api/users/login 500 and network failure show visible error feedback and recover on retry", async ({
    page,
    request,
  }) => {
    const pageErrors = trackPageErrors(page);
    const user = await registerUserApi(request, "loginfail");

    // 1. HTTP 500 on POST /api/users/login
    let login500Count = 0;
    const failLogin500 = async (route: Parameters<Parameters<Page["route"]>[1]>[0]) => {
      if (route.request().method() === "POST") {
        login500Count += 1;
        await route.fulfill({
          status: 500,
          contentType: "application/json",
          body: JSON.stringify({ errors: { server: ["Internal server error"] } }),
        });
        return;
      }
      await route.continue();
    };
    await page.route("**/api/users/login", failLogin500);

    await page.goto("/login", { waitUntil: "load" });
    await page.fill('input[name="email"]', user.email);
    await page.fill('input[name="password"]', user.password);
    await page.click('button[type="submit"]');

    await expect.poll(() => login500Count).toBe(1);
    await expect(page.locator(".error-messages")).toBeVisible();
    await expect(page.locator(".error-messages")).toContainText("Server error (500).");
    await expect(page.locator(".error-messages")).not.toContainText("Unable to connect");
    await expect(page.locator(".error-messages")).not.toContainText("Internal server error");
    await expect(page.locator(".error-messages")).not.toContainText("{");
    await expect(page).toHaveURL(/\/login$/);
    await expect(page.locator('button[type="submit"]')).toBeEnabled();

    await page.unroute("**/api/users/login", failLogin500);

    // 2. Network abort on POST /api/users/login (fresh /login reload guarantees no stale 500 banner)
    await page.goto("/login", { waitUntil: "load" });
    await expect(page.locator(".error-messages")).toHaveCount(0);

    let loginAbortCount = 0;
    const abortLogin = async (route: Parameters<Parameters<Page["route"]>[1]>[0]) => {
      if (route.request().method() === "POST") {
        loginAbortCount += 1;
        await route.abort("internetdisconnected");
        return;
      }
      await route.continue();
    };
    await page.route("**/api/users/login", abortLogin);

    await page.fill('input[name="email"]', user.email);
    await page.fill('input[name="password"]', user.password);
    await page.click('button[type="submit"]');

    await expect.poll(() => loginAbortCount).toBe(1);
    await expect(page.locator(".error-messages")).toBeVisible();
    await expect(page.locator(".error-messages")).toContainText("Unable to connect to the server.");
    await expect(page.locator(".error-messages")).not.toContainText("status 0");
    await expect(page.locator(".error-messages")).not.toContainText("Failed to fetch");
    await expect(page).toHaveURL(/\/login$/);

    // 3. After removing the mock, the same form submits cleanly and signs in.
    await page.unroute("**/api/users/login", abortLogin);
    await page.click('button[type="submit"]');
    await expect(page.locator(`nav a[href="/profile/${user.username}"]`)).toBeVisible();
    expect(pageErrors).toEqual([]);
  });
});
