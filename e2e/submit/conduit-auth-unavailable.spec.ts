import { test, expect, type APIRequestContext, type Page } from "@playwright/test";

const BASE_URL = process.env.BASE_URL ?? "http://127.0.0.1:8039";

interface CreatedUser {
  username: string;
  email: string;
  password: string;
  token: string;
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
        tagList: ["auth-unavailable"],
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

async function settleReactiveTasks(page: Page): Promise<void> {
  await page.evaluate(
    () =>
      new Promise<void>((resolve) => {
        setTimeout(resolve, 150);
      }),
  );
}

test.describe("Issue #323: AuthUnavailable UI, 4xx token clearing, and split-brain prevention", () => {
  test("500 and network abort on /api/user show role=alert banner, non-guest navbar, working Retry without reload, and working Sign out", async ({
    page,
    request,
  }) => {
    const pageErrors = trackPageErrors(page);
    const user = await registerUserApi(request, "unavail_retry");
    const articleTitle = `AuthUnavailable Banner Feed ${uniqueSuffix()}`;
    await createArticleApi(request, user.token, articleTitle);

    await seedStoredJwtToken(page, user.token);

    let failMode: "500" | "abort" | "pass" = "500";
    let userGetCount = 0;
    await page.route("**/api/user", async (route) => {
      if (route.request().method() === "GET") {
        userGetCount += 1;
        if (failMode === "500") {
          await route.fulfill({
            status: 500,
            contentType: "application/json",
            body: JSON.stringify({ errors: { server: ["Internal server error"] } }),
          });
          return;
        }
        if (failMode === "abort") {
          await route.abort("connectionrefused");
          return;
        }
      }
      await route.continue();
    });

    await page.goto("/", { waitUntil: "load" });
    await expect.poll(() => userGetCount).toBe(1);

    // Non-blocking accessible alert banner with Retry and Sign out; public feed stays visible.
    const banner = page.locator('[role="alert"][data-void-role="auth-unavailable-banner"]');
    await expect(banner).toBeVisible();
    await expect(banner.locator('[data-void-action="retry-auth"]')).toBeVisible();
    await expect(banner.locator('[data-void-action="sign-out-unavailable"]')).toBeVisible();
    await expect(page.locator(".article-preview", { hasText: articleTitle })).toBeVisible();

    // Navbar must NOT silently render Guest Sign in / Sign up while jwtToken is retained.
    await expect(page.locator('nav [data-void-auth-status="unavailable"]')).toContainText(
      "Session unavailable",
    );
    await expect(page.locator('nav [data-void-action="nav-sign-out"]')).toBeVisible();
    await expect(page.locator('nav a[href="/login"]')).toHaveCount(0);
    await expect(page.locator('nav a[href="/register"]')).toHaveCount(0);
    expect(await readStoredJwtToken(page)).toBe(user.token);

    // Stamp the SPA document so we can prove Retry recovers without a full page reload.
    const docMarker = `spa-doc-${uniqueSuffix()}`;
    await page.evaluate((marker) => {
      (window as unknown as Record<string, string>).__spaDocMarker = marker;
    }, docMarker);

    // Retry while /api/user aborts (network error) -> remains in AuthUnavailable with token kept.
    failMode = "abort";
    await banner.locator('[data-void-action="retry-auth"]').click();
    await expect.poll(() => userGetCount).toBe(2);
    await expect(banner).toBeVisible();
    expect(await readStoredJwtToken(page)).toBe(user.token);

    // Retry once /api/user returns 200 -> restores AuthAuthenticated without a full page reload.
    failMode = "pass";
    await banner.locator('[data-void-action="retry-auth"]').click();
    await expect.poll(() => userGetCount).toBe(3);
    await expect(page.locator(`nav a[href="/profile/${user.username}"]`)).toBeVisible();
    await expect(page.locator('nav a[href="/settings"]')).toBeVisible();
    await expect(banner).toHaveCount(0);
    expect(await readStoredJwtToken(page)).toBe(user.token);
    expect(
      await page.evaluate(() => (window as unknown as Record<string, string>).__spaDocMarker),
    ).toBe(docMarker);

    // Re-enter AuthUnavailable on reload and verify Sign out clears jwtToken and transitions cleanly to Guest.
    failMode = "500";
    await page.reload({ waitUntil: "load" });
    await expect(banner).toBeVisible();
    expect(await readStoredJwtToken(page)).toBe(user.token);

    await banner.locator('[data-void-action="sign-out-unavailable"]').click();
    await expect.poll(() => readStoredJwtToken(page)).toBeNull();
    await expect(page.locator('nav a[href="/login"]')).toBeVisible();
    await expect(page.locator('nav a[href="/register"]')).toBeVisible();
    await expect(banner).toHaveCount(0);
    await expect(page.locator(".article-preview", { hasText: articleTitle })).toBeVisible();
    expect(pageErrors).toEqual([]);
  });

  test("protected routes (/settings, /editor, /?feed=following) show role=alert panel without redirecting to /login, recover on Retry without reload, and clear token on Sign out", async ({
    page,
    request,
  }) => {
    const pageErrors = trackPageErrors(page);
    const user = await registerUserApi(request, "unavail_guard");

    let failUser = true;
    let userGetCount = 0;
    await page.route("**/api/user", async (route) => {
      if (route.request().method() === "GET") {
        userGetCount += 1;
        if (failUser) {
          await route.fulfill({
            status: 500,
            contentType: "application/json",
            body: JSON.stringify({ errors: { server: ["Unavailable"] } }),
          });
          return;
        }
      }
      await route.continue();
    });

    const panel = page.locator('[role="alert"][data-void-role="auth-unavailable-panel"]');

    // 1. /settings: stays on /settings with preserved jwtToken, then Retry reveals Settings without reload.
    await seedStoredJwtToken(page, user.token);
    await page.goto("/settings", { waitUntil: "load" });
    await expect.poll(() => userGetCount).toBe(1);
    await expect(page).toHaveURL(/\/settings$/);
    await expect(panel).toBeVisible();
    await expect(page.locator('[data-void-role="auth-unavailable-banner"]')).toHaveCount(0);
    await expect(page.locator('nav a[href="/login"]')).toHaveCount(0);
    expect(await readStoredJwtToken(page)).toBe(user.token);

    const settingsMarker = `settings-doc-${uniqueSuffix()}`;
    await page.evaluate((marker) => {
      (window as unknown as Record<string, string>).__spaDocMarker = marker;
    }, settingsMarker);

    failUser = false;
    await panel.locator('[data-void-action="retry-auth"]').click();
    await expect(page.locator(".settings-page h1")).toContainText("Your Settings");
    await expect(page.locator(`nav a[href="/profile/${user.username}"]`)).toBeVisible();
    await expect(panel).toHaveCount(0);
    expect(
      await page.evaluate(() => (window as unknown as Record<string, string>).__spaDocMarker),
    ).toBe(settingsMarker);

    // 2. /editor: stays on /editor with preserved jwtToken, then Retry reveals Editor without reload.
    failUser = true;
    await page.goto("/editor", { waitUntil: "load" });
    await expect(page).toHaveURL(/\/editor$/);
    await expect(panel).toBeVisible();
    expect(await readStoredJwtToken(page)).toBe(user.token);

    const editorMarker = `editor-doc-${uniqueSuffix()}`;
    await page.evaluate((marker) => {
      (window as unknown as Record<string, string>).__spaDocMarker = marker;
    }, editorMarker);

    failUser = false;
    await panel.locator('[data-void-action="retry-auth"]').click();
    await expect(page.locator('button:has-text("Publish Article")')).toBeVisible();
    await expect(page.locator(`nav a[href="/profile/${user.username}"]`)).toBeVisible();
    await expect(panel).toHaveCount(0);
    expect(
      await page.evaluate(() => (window as unknown as Record<string, string>).__spaDocMarker),
    ).toBe(editorMarker);

    // 3. /?feed=following: shows panel without redirecting, and Sign out clears token & lands cleanly as Guest.
    failUser = true;
    await page.goto("/?feed=following", { waitUntil: "load" });
    await expect(page).toHaveURL(/\/\?feed=following$/);
    await expect(panel).toBeVisible();
    expect(await readStoredJwtToken(page)).toBe(user.token);

    await panel.locator('[data-void-action="sign-out-unavailable"]').click();
    await expect.poll(() => readStoredJwtToken(page)).toBeNull();
    await expect(page).toHaveURL(/\/$/);
    await expect(page.locator('nav a[href="/login"]')).toBeVisible();
    await expect(page.locator('nav a[href="/register"]')).toBeVisible();
    await expect(panel).toHaveCount(0);

    expect(pageErrors).toEqual([]);
  });

  test("Favorite, Follow, and public reads send zero Authorization tokens or mutations while AuthUnavailable, then work after Retry", async ({
    page,
    request,
  }) => {
    const pageErrors = trackPageErrors(page);
    const author = await registerUserApi(request, "unavail_author");
    const reader = await registerUserApi(request, "unavail_reader");
    const title = `Split Brain Guard ${uniqueSuffix()}`;
    const slug = await createArticleApi(request, author.token, title);

    await seedStoredJwtToken(page, reader.token);

    let failUser = true;
    await page.route("**/api/user", async (route) => {
      if (route.request().method() === "GET" && failUser) {
        await route.fulfill({
          status: 500,
          contentType: "application/json",
          body: JSON.stringify({ errors: { server: ["Unavailable"] } }),
        });
        return;
      }
      await route.continue();
    });

    const nonUserAuthedRequests: string[] = [];
    const socialMutationRequests: string[] = [];
    page.on("request", (req) => {
      const url = new URL(req.url());
      if (!url.pathname.startsWith("/api/")) return;
      if (url.pathname !== "/api/user" && req.headers()["authorization"]) {
        nonUserAuthedRequests.push(`${req.method()} ${url.pathname}`);
      }
      if (
        (req.method() === "POST" || req.method() === "DELETE") &&
        (url.pathname.endsWith("/favorite") || url.pathname.endsWith("/follow"))
      ) {
        socialMutationRequests.push(`${req.method()} ${url.pathname}`);
      }
    });

    // 1. Visit Home while AuthUnavailable and click Favorite on the article preview.
    await page.goto("/", { waitUntil: "load" });
    const banner = page.locator('[role="alert"][data-void-role="auth-unavailable-banner"]');
    await expect(banner).toBeVisible();
    const preview = page.locator(".article-preview", { hasText: title });
    await expect(preview).toBeVisible();

    await preview.locator("button").click();
    await settleReactiveTasks(page);
    await expect(page).toHaveURL(/\/$/);
    expect(socialMutationRequests).toEqual([]);
    expect(nonUserAuthedRequests).toEqual([]);
    expect(await readStoredJwtToken(page)).toBe(reader.token);

    // 2. Navigate to /article/:slug and click Follow + Favorite while still AuthUnavailable.
    await preview.locator("a.preview-link").click();
    await expect(page).toHaveURL(new RegExp(`/article/${slug}$`));
    await expect(page.locator(".article-page h1")).toHaveText(title);
    await expect(banner).toBeVisible();

    await page
      .locator(".article-page .banner button", { hasText: `Follow ${author.username}` })
      .click();
    await page
      .locator(".article-page .banner button", { hasText: "Favorite Article" })
      .click();
    await settleReactiveTasks(page);
    await expect(page).toHaveURL(new RegExp(`/article/${slug}$`));
    expect(socialMutationRequests).toEqual([]);
    expect(nonUserAuthedRequests).toEqual([]);
    expect(await readStoredJwtToken(page)).toBe(reader.token);

    // 3. Visit /profile/:author and click Follow while still AuthUnavailable.
    await page.goto(`/profile/${author.username}`, { waitUntil: "load" });
    await expect(page.locator(".user-info h4")).toHaveText(author.username);
    await expect(banner).toBeVisible();
    await page
      .locator(".user-info button", { hasText: `Follow ${author.username}` })
      .click();
    await settleReactiveTasks(page);
    await expect(page).toHaveURL(new RegExp(`/profile/${author.username}$`));
    expect(socialMutationRequests).toEqual([]);
    expect(nonUserAuthedRequests).toEqual([]);
    expect(await readStoredJwtToken(page)).toBe(reader.token);

    // 4. Recover via Retry on the article page -> authenticated Favorite now executes normally.
    await page.goto(`/article/${slug}`, { waitUntil: "load" });
    await expect(banner).toBeVisible();
    failUser = false;
    await banner.locator('[data-void-action="retry-auth"]').click();
    await expect(page.locator(`nav a[href="/profile/${reader.username}"]`)).toBeVisible();
    await expect(banner).toHaveCount(0);

    await page
      .locator(".article-page .banner button", { hasText: "Favorite Article" })
      .click();
    await expect(
      page.locator(".article-page .banner button", { hasText: "Unfavorite Article" }),
    ).toBeVisible();
    expect(socialMutationRequests).toEqual([`POST /api/articles/${slug}/favorite`]);
    expect(pageErrors).toEqual([]);
  });

  test("400, 401, 403, and 404 on /api/user clear jwtToken and transition cleanly to Guest (and redirect protected routes)", async ({
    page,
    request,
  }) => {
    const pageErrors = trackPageErrors(page);
    const user = await registerUserApi(request, "boot4xx");

    for (const status of [400, 401, 403, 404]) {
      await seedStoredJwtToken(page, user.token);

      let userGetCount = 0;
      const routeHandler = async (route: Parameters<Parameters<Page["route"]>[1]>[0]) => {
        if (route.request().method() === "GET") {
          userGetCount += 1;
          await route.fulfill({
            status,
            contentType: "application/json",
            body: JSON.stringify({ errors: { user: [`status-${status}`] } }),
          });
          return;
        }
        await route.continue();
      };
      await page.route("**/api/user", routeHandler);

      await page.goto("/", { waitUntil: "load" });
      await expect.poll(() => userGetCount).toBe(1);
      await expect.poll(() => readStoredJwtToken(page)).toBeNull();
      await expect(page.locator('nav a[href="/login"]')).toBeVisible();
      await expect(page.locator('nav a[href="/register"]')).toBeVisible();
      await expect(page.locator('[data-void-role="auth-unavailable-banner"]')).toHaveCount(0);

      await page.unroute("**/api/user", routeHandler);
    }

    // Protected route with any 4xx (400, 401, 403, 404) clears token and redirects cleanly to /login.
    for (const status of [400, 401, 403, 404]) {
      await seedStoredJwtToken(page, user.token);

      const routeHandler = async (route: Parameters<Parameters<Page["route"]>[1]>[0]) => {
        if (route.request().method() === "GET") {
          await route.fulfill({
            status,
            contentType: "application/json",
            body: JSON.stringify({ errors: { user: [`status-${status}`] } }),
          });
          return;
        }
        await route.continue();
      };
      await page.route("**/api/user", routeHandler);

      await page.goto("/settings", { waitUntil: "load" });
      await expect.poll(() => readStoredJwtToken(page)).toBeNull();
      await expect(page).toHaveURL(/\/login$/);
      await expect(page.locator(".auth-page h1")).toContainText("Sign in");

      await page.unroute("**/api/user", routeHandler);
    }

    expect(pageErrors).toEqual([]);
  });

  test("malformed 200 JSON on /api/user enters AuthUnavailable and preserves jwtToken for Retry", async ({
    page,
    request,
  }) => {
    const pageErrors = trackPageErrors(page);
    const user = await registerUserApi(request, "boot_malformed");

    await seedStoredJwtToken(page, user.token);

    let returnMalformed = true;
    await page.route("**/api/user", async (route) => {
      if (route.request().method() === "GET" && returnMalformed) {
        await route.fulfill({
          status: 200,
          contentType: "application/json",
          body: "{ not valid json }}}}",
        });
        return;
      }
      await route.continue();
    });

    await page.goto("/", { waitUntil: "load" });
    const banner = page.locator('[role="alert"][data-void-role="auth-unavailable-banner"]');
    await expect(banner).toBeVisible();
    expect(await readStoredJwtToken(page)).toBe(user.token);

    returnMalformed = false;
    await banner.locator('[data-void-action="retry-auth"]').click();
    await expect(page.locator(`nav a[href="/profile/${user.username}"]`)).toBeVisible();
    await expect(banner).toHaveCount(0);
    expect(pageErrors).toEqual([]);
  });
});
