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
        tagList: ["session-bootstrap"],
      },
    },
  });
  expect(resp.status()).toBe(201);
  const body = await resp.json();
  return body.article.slug as string;
}

async function createCommentApi(
  request: APIRequestContext,
  token: string,
  slug: string,
  bodyText: string,
): Promise<void> {
  const resp = await request.post(`${BASE_URL}/api/articles/${slug}/comments`, {
    headers: { Authorization: `Token ${token}` },
    data: { comment: { body: bodyText } },
  });
  expect(resp.status()).toBe(201);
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

async function settleReactiveTasks(page: Page): Promise<void> {
  await page.evaluate(
    () =>
      new Promise<void>((resolve) => {
        setTimeout(resolve, 150);
      }),
  );
}

test.describe("Issue #286: Session bootstrap deduplication and post-login AuthLoading fix", () => {
  test("cold anonymous / fires exactly 1x GET /api/articles and 0x GET /api/user", async ({
    page,
    request,
  }) => {
    const pageErrors = trackPageErrors(page);
    const author = await registerUserApi(request, "coldhome");
    const title = `Cold Home ${uniqueSuffix()}`;
    await createArticleApi(request, author.token, title);

    let articlesGetCount = 0;
    let userGetCount = 0;
    page.on("request", (req) => {
      if (req.method() !== "GET") return;
      const pathname = new URL(req.url()).pathname;
      if (pathname === "/api/articles") articlesGetCount += 1;
      if (pathname === "/api/user") userGetCount += 1;
    });

    await page.goto("/", { waitUntil: "load" });
    await expect(page.locator(".article-preview", { hasText: title })).toBeVisible();
    await expect(page.locator('nav a[href="/login"]')).toBeVisible();
    await settleReactiveTasks(page);

    expect(articlesGetCount).toBe(1);
    expect(userGetCount).toBe(0);
    expect(pageErrors).toEqual([]);
  });

  test("cold anonymous / with malformed stored jwtToken clears storage without bumping epoch or duplicating GET /api/articles", async ({
    page,
    request,
  }) => {
    const pageErrors = trackPageErrors(page);
    const author = await registerUserApi(request, "malformedtok");
    const title = `Malformed Token Feed ${uniqueSuffix()}`;
    await createArticleApi(request, author.token, title);

    await seedStoredJwtToken(page, "bad\ntoken");

    let articlesGetCount = 0;
    let userGetCount = 0;
    page.on("request", (req) => {
      if (req.method() !== "GET") return;
      const pathname = new URL(req.url()).pathname;
      if (pathname === "/api/articles") articlesGetCount += 1;
      if (pathname === "/api/user") userGetCount += 1;
    });

    await page.goto("/", { waitUntil: "load" });
    await expect(page.locator(".article-preview", { hasText: title })).toBeVisible();
    await expect
      .poll(() => page.evaluate(() => window.localStorage.getItem("jwtToken")))
      .toBeNull();
    await settleReactiveTasks(page);

    expect(articlesGetCount).toBe(1);
    expect(userGetCount).toBe(0);
    expect(pageErrors).toEqual([]);
  });

  test("cold anonymous /article/:slug fires exactly 1x article GET, 1x comments GET, and 0x GET /api/user", async ({
    page,
    request,
  }) => {
    const pageErrors = trackPageErrors(page);
    const author = await registerUserApi(request, "coldart");
    const title = `Cold Article ${uniqueSuffix()}`;
    const slug = await createArticleApi(request, author.token, title);
    await createCommentApi(request, author.token, slug, "Cold anonymous comment");

    let articleGetCount = 0;
    let commentsGetCount = 0;
    let userGetCount = 0;
    page.on("request", (req) => {
      if (req.method() !== "GET") return;
      const pathname = new URL(req.url()).pathname;
      if (pathname === `/api/articles/${slug}`) articleGetCount += 1;
      if (pathname === `/api/articles/${slug}/comments`) commentsGetCount += 1;
      if (pathname === "/api/user") userGetCount += 1;
    });

    await page.goto(`/article/${slug}`, { waitUntil: "load" });
    await expect(page.locator(".article-page h1")).toHaveText(title);
    await expect(page.locator(".card-text", { hasText: "Cold anonymous comment" })).toBeVisible();
    await expect(page.locator(".article-page")).toContainText(
      "Sign up or sign in to add comments on this article.",
    );
    await settleReactiveTasks(page);

    expect(articleGetCount).toBe(1);
    expect(commentsGetCount).toBe(1);
    expect(userGetCount).toBe(0);
    expect(pageErrors).toEqual([]);
  });

  test("login, register, and settings save trigger 0x redundant GET /api/user, 1x GET /api/articles, and no guest-navbar flash", async ({
    page,
    request,
  }) => {
    const pageErrors = trackPageErrors(page);
    const existing = await registerUserApi(request, "login286");
    const title = `Login Dedup Feed ${uniqueSuffix()}`;
    await createArticleApi(request, existing.token, title);

    // --- 1. Login ---
    await page.goto("/login", { waitUntil: "load" });
    await expect(page.locator('button[type="submit"]')).toBeVisible();

    let articlesGetCount = 0;
    let userGetCount = 0;
    page.on("request", (req) => {
      if (req.method() !== "GET") return;
      const pathname = new URL(req.url()).pathname;
      if (pathname === "/api/articles") articlesGetCount += 1;
      if (pathname === "/api/user") userGetCount += 1;
    });

    await page.evaluate((username) => {
      const state = { sawAuthed: false, regressedToGuest: false, sawShellLoading: false };
      (window as unknown as Record<string, unknown>).__loginFlash = state;
      const check = () => {
        const nav = document.querySelector("nav.navbar");
        const hasAuthed = Boolean(nav?.querySelector(`a[href="/profile/${username}"]`));
        const hasGuest = Boolean(nav?.querySelector('a[href="/login"]'));
        if (hasAuthed) state.sawAuthed = true;
        if (state.sawAuthed && hasGuest) state.regressedToGuest = true;
        const container = document.querySelector("#app > .container.page");
        if (state.sawAuthed && container?.textContent?.trim() === "Loading...") {
          state.sawShellLoading = true;
        }
      };
      const obs = new MutationObserver(check);
      obs.observe(document.body, { childList: true, subtree: true, characterData: true });
      (window as unknown as Record<string, unknown>).__loginObs = obs;
    }, existing.username);

    await page.fill('input[name="email"]', existing.email);
    await page.fill('input[name="password"]', existing.password);
    await page.click('button[type="submit"]');

    await expect(page.locator(`nav a[href="/profile/${existing.username}"]`)).toBeVisible();
    await expect(page.locator(".article-preview", { hasText: title })).toBeVisible();
    await settleReactiveTasks(page);

    const loginFlash = await page.evaluate(() => {
      const w = window as unknown as Record<string, unknown>;
      (w.__loginObs as MutationObserver | undefined)?.disconnect();
      return w.__loginFlash as {
        sawAuthed: boolean;
        regressedToGuest: boolean;
        sawShellLoading: boolean;
      };
    });
    expect(loginFlash).toEqual({
      sawAuthed: true,
      regressedToGuest: false,
      sawShellLoading: false,
    });
    expect(userGetCount).toBe(0);
    expect(articlesGetCount).toBe(1);

    // --- 2. Settings save (including password change / token refresh) ---
    await page.click('nav a[href="/settings"]');
    await expect(page.locator(".settings-page h1")).toContainText("Your Settings");
    userGetCount = 0;

    await page.evaluate((username) => {
      const state = { regressedToGuest: false, sawShellLoading: false };
      (window as unknown as Record<string, unknown>).__settingsFlash = state;
      const check = () => {
        const nav = document.querySelector("nav.navbar");
        const hasGuest = Boolean(nav?.querySelector('a[href="/login"]'));
        const hasAuthed = Boolean(nav?.querySelector(`a[href="/profile/${username}"]`));
        if (hasGuest || !hasAuthed) state.regressedToGuest = true;
        const container = document.querySelector("#app > .container.page");
        if (container?.textContent?.trim() === "Loading...") state.sawShellLoading = true;
      };
      const obs = new MutationObserver(check);
      obs.observe(document.body, { childList: true, subtree: true, characterData: true });
      (window as unknown as Record<string, unknown>).__settingsObs = obs;
    }, existing.username);

    const updatedBio = `Updated bio ${uniqueSuffix()}`;
    await page.fill('textarea[name="bio"]', updatedBio);
    await page.fill('input[name="password"]', "newpassword456");
    await page.click('button[type="submit"]');

    await expect(page).toHaveURL(new RegExp(`/profile/${existing.username}$`));
    await expect(page.locator(".user-info")).toContainText(updatedBio);
    await settleReactiveTasks(page);

    const settingsFlash = await page.evaluate(() => {
      const w = window as unknown as Record<string, unknown>;
      (w.__settingsObs as MutationObserver | undefined)?.disconnect();
      return w.__settingsFlash as { regressedToGuest: boolean; sawShellLoading: boolean };
    });
    expect(settingsFlash).toEqual({ regressedToGuest: false, sawShellLoading: false });
    expect(userGetCount).toBe(0);

    // --- 3. Logout from /settings -> exactly 1x GET /api/articles on / (never 2x) ---
    await page.click('nav a[href="/settings"]');
    await expect(page.locator(".settings-page h1")).toContainText("Your Settings");
    articlesGetCount = 0;
    userGetCount = 0;

    await page.click('button:has-text("Or click here to logout.")');
    await expect(page.locator('nav a[href="/login"]')).toBeVisible();
    await expect(page.locator(".article-preview", { hasText: title })).toBeVisible();
    await settleReactiveTasks(page);

    expect(articlesGetCount).toBe(1);
    expect(userGetCount).toBe(0);
    expect(await page.evaluate(() => window.localStorage.getItem("jwtToken"))).toBeNull();

    // --- 4. Register ---
    await page.click('nav a[href="/register"]');
    await expect(page.locator(".auth-page h1")).toContainText("Sign up");
    articlesGetCount = 0;
    userGetCount = 0;

    const regId = uniqueSuffix();
    const regUser = `reg286_${regId}`;
    await page.fill('input[name="username"]', regUser);
    await page.fill('input[name="email"]', `${regUser}@example.test`);
    await page.fill('input[name="password"]', "password123");
    await page.click('button[type="submit"]');

    await expect(page.locator(`nav a[href="/profile/${regUser}"]`)).toBeVisible();
    await expect(page.locator(".article-preview", { hasText: title })).toBeVisible();
    await settleReactiveTasks(page);

    expect(userGetCount).toBe(0);
    expect(articlesGetCount).toBe(1);
    expect(pageErrors).toEqual([]);
  });

  test("500 on GET /api/user before and after login never overwrites AuthAuthenticated or kicks user back to /login", async ({
    page,
    request,
  }) => {
    const pageErrors = trackPageErrors(page);
    const user = await registerUserApi(request, "login500");

    let userGetCount = 0;
    await page.route("**/api/user", async (route) => {
      if (route.request().method() === "GET") {
        userGetCount += 1;
        await route.fulfill({
          status: 500,
          contentType: "application/json",
          body: JSON.stringify({ errors: { server: ["Internal server error"] } }),
        });
        return;
      }
      await route.continue();
    });

    await page.goto("/login", { waitUntil: "load" });
    await page.fill('input[name="email"]', user.email);
    await page.fill('input[name="password"]', user.password);
    await page.click('button[type="submit"]');

    await expect(page.locator(`nav a[href="/profile/${user.username}"]`)).toBeVisible();
    await settleReactiveTasks(page);

    // Navigating to a protected route stays authenticated and never redirects back to /login.
    await page.click('nav a[href="/settings"]');
    await expect(page).toHaveURL(/\/settings$/);
    await expect(page.locator(".settings-page h1")).toContainText("Your Settings");
    await expect(page.locator(`nav a[href="/profile/${user.username}"]`)).toBeVisible();

    expect(userGetCount).toBe(0);
    expect(await page.evaluate(() => window.localStorage.getItem("jwtToken"))).toBeTruthy();
    expect(pageErrors).toEqual([]);
  });

  test("authenticated deep link /article/:slug fires exactly 1x article GET and 1x comments GET with Token header and zero guest Sign up flash", async ({
    page,
    request,
  }) => {
    const pageErrors = trackPageErrors(page);
    const user = await registerUserApi(request, "deeplink");
    const title = `Deep Link Article ${uniqueSuffix()}`;
    const slug = await createArticleApi(request, user.token, title);
    await createCommentApi(request, user.token, slug, "Deep link comment body");

    await seedStoredJwtToken(page, user.token);

    const articleAuthHeaders: Array<string | undefined> = [];
    const commentsAuthHeaders: Array<string | undefined> = [];
    let userGetCount = 0;

    page.on("request", (req) => {
      if (req.method() !== "GET") return;
      const pathname = new URL(req.url()).pathname;
      if (pathname === "/api/user") userGetCount += 1;
      if (pathname === `/api/articles/${slug}`) {
        articleAuthHeaders.push(req.headers()["authorization"]);
      }
      if (pathname === `/api/articles/${slug}/comments`) {
        commentsAuthHeaders.push(req.headers()["authorization"]);
      }
    });

    await page.addInitScript(() => {
      const state = { sawGuestCommentPrompt: false };
      (window as unknown as Record<string, unknown>).__deepLinkFlash = state;
      const check = () => {
        const articlePage = document.querySelector(".article-page");
        if (!articlePage) return;
        const text = articlePage.textContent ?? "";
        if (
          text.includes("to add comments on this article") ||
          articlePage.querySelector('a[href="/register"]')
        ) {
          state.sawGuestCommentPrompt = true;
        }
      };
      const start = () => {
        check();
        const obs = new MutationObserver(check);
        obs.observe(document.documentElement, {
          childList: true,
          subtree: true,
          characterData: true,
        });
      };
      if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", start, { once: true });
      } else {
        start();
      }
    });

    await page.goto(`/article/${slug}`, { waitUntil: "load" });
    await expect(page.locator(".article-page h1")).toHaveText(title);
    await expect(page.locator(`nav a[href="/profile/${user.username}"]`)).toBeVisible();
    await expect(page.locator('textarea[placeholder="Write a comment..."]')).toBeVisible();
    await expect(page.locator(".card-text", { hasText: "Deep link comment body" })).toBeVisible();
    await settleReactiveTasks(page);

    const flash = await page.evaluate(
      () =>
        (window as unknown as Record<string, unknown>).__deepLinkFlash as {
          sawGuestCommentPrompt: boolean;
        },
    );
    expect(flash.sawGuestCommentPrompt).toBe(false);
    expect(userGetCount).toBe(1);
    expect(articleAuthHeaders).toEqual([`Token ${user.token}`]);
    expect(commentsAuthHeaders).toEqual([`Token ${user.token}`]);
    expect(pageErrors).toEqual([]);
  });

  test("cross-tab storage synchronization handles login, user switch (Alice -> Bob), and logout across two pages", async ({
    context,
    request,
  }) => {
    const alice = await registerUserApi(request, "xtab_alice");
    const bob = await registerUserApi(request, "xtab_bob");

    const tabA = await context.newPage();
    const tabB = await context.newPage();
    const errorsA = trackPageErrors(tabA);
    const errorsB = trackPageErrors(tabB);

    // 1. Tab A starts cold anonymous on /.
    await tabA.goto("/", { waitUntil: "load" });
    await expect(tabA.locator('nav a[href="/login"]')).toBeVisible();

    // 2. Tab B logs in as Alice -> Tab A syncs via real browser storage event.
    await tabB.goto("/login", { waitUntil: "load" });
    await tabB.fill('input[name="email"]', alice.email);
    await tabB.fill('input[name="password"]', alice.password);
    await tabB.click('button[type="submit"]');
    await expect(tabB.locator(`nav a[href="/profile/${alice.username}"]`)).toBeVisible();
    await expect(tabA.locator(`nav a[href="/profile/${alice.username}"]`)).toBeVisible();

    // 3. Direct cross-tab user switch Alice -> Bob without intermediate logout.
    await tabB.evaluate((bobToken) => {
      window.localStorage.setItem("jwtToken", bobToken);
    }, bob.token);
    await expect(tabA.locator(`nav a[href="/profile/${bob.username}"]`)).toBeVisible();
    await expect(tabA.locator(`nav a[href="/profile/${alice.username}"]`)).toHaveCount(0);

    // 4. Tab B logs out (removes jwtToken) -> Tab A syncs back to Guest.
    await tabB.evaluate(() => {
      window.localStorage.removeItem("jwtToken");
    });
    await expect(tabA.locator('nav a[href="/login"]')).toBeVisible();
    await expect(tabA.locator(`nav a[href="/profile/${bob.username}"]`)).toHaveCount(0);

    await tabA.close();
    await tabB.close();
    expect(errorsA).toEqual([]);
    expect(errorsB).toEqual([]);
  });
});
