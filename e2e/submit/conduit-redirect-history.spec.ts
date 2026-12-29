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
        tagList: ["redirect-history"],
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

async function historyLength(page: Page): Promise<number> {
  return page.evaluate(() => window.history.length);
}

async function pathnameWithSearch(page: Page): Promise<string> {
  return page.evaluate(() => window.location.pathname + window.location.search);
}

async function signInViaUi(page: Page, user: CreatedUser): Promise<void> {
  await page.goto("/login", { waitUntil: "load" });
  await page.fill('input[name="email"]', user.email);
  await page.fill('input[name="password"]', user.password);
  await page.click('button[type="submit"]');
  await expect(page).toHaveURL(/\/$/);
  await expect(page.locator(`nav a[href="/profile/${user.username}"]`)).toBeVisible();
}

test.describe("Issue #288: Route.replace prevents browser Back-button redirect traps", () => {
  test("unauthenticated / -> /settings -> /login replaces history so a single Back returns to /", async ({
    page,
  }) => {
    const pageErrors = trackPageErrors(page);

    await page.goto("/", { waitUntil: "load" });
    await expect(page.locator(".feed-toggle")).toBeVisible();
    await expect(page.locator('nav a[href="/login"]')).toBeVisible();
    const lenOnHome = await historyLength(page);

    await page.goto("/settings", { waitUntil: "load" });
    await expect(page).toHaveURL(/\/login$/);
    await expect(page.locator(".auth-page h1")).toContainText("Sign in");
    expect(await historyLength(page)).toBe(lenOnHome + 1);

    await page.goBack({ waitUntil: "load" });
    await expect(page).toHaveURL(/\/$/);
    await expect(page.locator(".feed-toggle")).toBeVisible();
    await expect(page.locator('nav a[href="/login"]')).toBeVisible();
    expect(await pathnameWithSearch(page)).toBe("/");
    expect(pageErrors).toEqual([]);
  });

  test("unauthenticated / -> /editor -> /login replaces history so a single Back returns to /", async ({
    page,
  }) => {
    const pageErrors = trackPageErrors(page);

    await page.goto("/", { waitUntil: "load" });
    await expect(page.locator(".feed-toggle")).toBeVisible();
    const lenOnHome = await historyLength(page);

    await page.goto("/editor", { waitUntil: "load" });
    await expect(page).toHaveURL(/\/login$/);
    await expect(page.locator(".auth-page h1")).toContainText("Sign in");
    expect(await historyLength(page)).toBe(lenOnHome + 1);

    await page.goBack({ waitUntil: "load" });
    await expect(page).toHaveURL(/\/$/);
    await expect(page.locator(".feed-toggle")).toBeVisible();
    expect(await pathnameWithSearch(page)).toBe("/");
    expect(pageErrors).toEqual([]);
  });

  test("unauthenticated / -> /editor/:slug -> /login replaces history so a single Back returns to /", async ({
    page,
  }) => {
    const pageErrors = trackPageErrors(page);

    await page.goto("/", { waitUntil: "load" });
    await expect(page.locator(".feed-toggle")).toBeVisible();
    const lenOnHome = await historyLength(page);

    await page.goto("/editor/some-article-slug", { waitUntil: "load" });
    await expect(page).toHaveURL(/\/login$/);
    await expect(page.locator(".auth-page h1")).toContainText("Sign in");
    expect(await historyLength(page)).toBe(lenOnHome + 1);

    await page.goBack({ waitUntil: "load" });
    await expect(page).toHaveURL(/\/$/);
    await expect(page.locator(".feed-toggle")).toBeVisible();
    expect(await pathnameWithSearch(page)).toBe("/");
    expect(pageErrors).toEqual([]);
  });

  test("unauthenticated / -> /?feed=following -> /login replaces history so a single Back returns to /", async ({
    page,
  }) => {
    const pageErrors = trackPageErrors(page);

    await page.goto("/", { waitUntil: "load" });
    await expect(page.locator(".feed-toggle")).toBeVisible();
    const lenOnHome = await historyLength(page);

    await page.goto("/?feed=following", { waitUntil: "load" });
    await expect(page).toHaveURL(/\/login$/);
    await expect(page.locator(".auth-page h1")).toContainText("Sign in");
    expect(await historyLength(page)).toBe(lenOnHome + 1);

    await page.goBack({ waitUntil: "load" });
    await expect(page).toHaveURL(/\/$/);
    await expect(page.locator(".feed-toggle")).toBeVisible();
    expect(await pathnameWithSearch(page)).toBe("/");
    expect(pageErrors).toEqual([]);
  });

  test("in-SPA unauthenticated redirect replaces history without calling pushState and single Back returns to /", async ({
    page,
  }) => {
    const pageErrors = trackPageErrors(page);

    await page.goto("/", { waitUntil: "load" });
    await expect(page.locator(".feed-toggle")).toBeVisible();
    await expect(page.locator('nav a[href="/login"]')).toBeVisible();
    const lenOnHome = await historyLength(page);

    // Spy on History API before triggering an in-app SPA transition to /settings.
    await page.evaluate(() => {
      const w = window as unknown as {
        __historyLog?: Array<{ method: string; url: string }>;
      };
      w.__historyLog = [];
      const origPush = window.history.pushState.bind(window.history);
      const origReplace = window.history.replaceState.bind(window.history);
      window.history.pushState = (data, unused, url) => {
        w.__historyLog?.push({ method: "pushState", url: String(url ?? "") });
        return origPush(data, unused, url);
      };
      window.history.replaceState = (data, unused, url) => {
        w.__historyLog?.push({ method: "replaceState", url: String(url ?? "") });
        return origReplace(data, unused, url);
      };
      origPush(null, "", "/settings");
      window.dispatchEvent(new PopStateEvent("popstate"));
    });

    await expect(page).toHaveURL(/\/login$/);
    await expect(page.locator(".auth-page h1")).toContainText("Sign in");
    expect(await historyLength(page)).toBe(lenOnHome + 1);

    const log = await page.evaluate(() => {
      const w = window as unknown as {
        __historyLog?: Array<{ method: string; url: string }>;
      };
      return w.__historyLog ?? [];
    });
    expect(log).toEqual([{ method: "replaceState", url: "/login" }]);

    await page.goBack();
    await expect(page).toHaveURL(/\/$/);
    await expect(page.locator(".feed-toggle")).toBeVisible();
    expect(await pathnameWithSearch(page)).toBe("/");
    expect(pageErrors).toEqual([]);
  });

  test("authenticated / -> /settings -> logout -> / replaces /settings so Back does not trap on /login", async ({
    page,
    request,
  }) => {
    const pageErrors = trackPageErrors(page);
    const user = await registerUserApi(request, "logout_home");

    await signInViaUi(page, user);
    await page.click('nav a[href="/settings"]');
    await expect(page).toHaveURL(/\/settings$/);
    await expect(page.locator(".settings-page h1")).toContainText("Your Settings");
    const lenOnSettings = await historyLength(page);

    await page.click('button:has-text("Or click here to logout.")');
    await expect(page).toHaveURL(/\/$/);
    await expect(page.locator('nav a[href="/login"]')).toBeVisible();
    await expect.poll(() => page.evaluate(() => window.localStorage.getItem("jwtToken"))).toBeNull();
    // Logout replaced /settings with / rather than pushing a new entry.
    expect(await historyLength(page)).toBe(lenOnSettings);

    await page.goBack();
    await expect(page).toHaveURL(/\/$/);
    await expect(page.locator(".feed-toggle")).toBeVisible();
    await expect(page.locator('nav a[href="/login"]')).toBeVisible();
    expect(await pathnameWithSearch(page)).toBe("/");
    expect(pageErrors).toEqual([]);
  });

  test("authenticated /article/:slug -> /settings -> logout -> / returns directly to /article/:slug on Back", async ({
    page,
    request,
  }) => {
    const pageErrors = trackPageErrors(page);
    const user = await registerUserApi(request, "logout_article");
    const title = `Logout History Article ${uniqueSuffix()}`;
    const slug = await createArticleApi(request, user.token, title);

    await signInViaUi(page, user);
    await page.locator(".article-preview .preview-link", { hasText: title }).click();
    await expect(page).toHaveURL(new RegExp(`/article/${slug}$`));
    await expect(page.locator(".article-page h1")).toContainText(title);

    await page.click('nav a[href="/settings"]');
    await expect(page).toHaveURL(/\/settings$/);
    await expect(page.locator(".settings-page h1")).toContainText("Your Settings");
    const lenOnSettings = await historyLength(page);

    await page.click('button:has-text("Or click here to logout.")');
    await expect(page).toHaveURL(/\/$/);
    await expect(page.locator('nav a[href="/login"]')).toBeVisible();
    expect(await historyLength(page)).toBe(lenOnSettings);

    // Single Back returns straight to /article/:slug, proving /settings was replaced cleanly.
    await page.goBack();
    await expect(page).toHaveURL(new RegExp(`/article/${slug}$`));
    await expect(page.locator(".article-page h1")).toContainText(title);
    await expect(page.locator('nav a[href="/login"]')).toBeVisible();
    expect(pageErrors).toEqual([]);
  });

  test("normal non-redirect SPA navigation preserves push history and Back/Forward traversal", async ({
    page,
    request,
  }) => {
    const pageErrors = trackPageErrors(page);
    const user = await registerUserApi(request, "normal_nav");
    const title = `Normal Nav Article ${uniqueSuffix()}`;
    const slug = await createArticleApi(request, user.token, title);

    await page.goto("/", { waitUntil: "load" });
    await expect(page.locator(".article-preview", { hasText: title })).toBeVisible();
    const lenOnHome = await historyLength(page);

    await page.locator(".article-preview .preview-link", { hasText: title }).click();
    await expect(page).toHaveURL(new RegExp(`/article/${slug}$`));
    await expect(page.locator(".article-page h1")).toContainText(title);
    expect(await historyLength(page)).toBe(lenOnHome + 1);

    await page.locator(`.article-page .article-meta a.author`).first().click();
    await expect(page).toHaveURL(new RegExp(`/profile/${user.username}$`));
    await expect(page.locator(".profile-page h4")).toContainText(user.username);
    expect(await historyLength(page)).toBe(lenOnHome + 2);

    await page.goBack();
    await expect(page).toHaveURL(new RegExp(`/article/${slug}$`));
    await expect(page.locator(".article-page h1")).toContainText(title);

    await page.goBack();
    await expect(page).toHaveURL(/\/$/);
    await expect(page.locator(".feed-toggle")).toBeVisible();

    await page.goForward();
    await expect(page).toHaveURL(new RegExp(`/article/${slug}$`));
    await expect(page.locator(".article-page h1")).toContainText(title);

    await page.goForward();
    await expect(page).toHaveURL(new RegExp(`/profile/${user.username}$`));
    await expect(page.locator(".profile-page h4")).toContainText(user.username);
    expect(pageErrors).toEqual([]);
  });
});
