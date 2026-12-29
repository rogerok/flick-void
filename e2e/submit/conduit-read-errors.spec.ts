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
  tagList: string[],
): Promise<string> {
  const resp = await request.post(`${BASE_URL}/api/articles`, {
    headers: { Authorization: `Token ${token}` },
    data: {
      article: {
        title,
        description: `Description for ${title}`,
        body: `Body for ${title}`,
        tagList,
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

test.describe("Issue #293: Typed read failures, Retry recovery, and empty tags state", () => {
  test("Article 404 renders not-found copy without load-error Retry while 500 and network abort render role=alert and recover on Retry", async ({
    page,
    request,
  }) => {
    const pageErrors = trackPageErrors(page);
    const author = await registerUserApi(request, "artread");
    const title = `Article Read Recovery ${uniqueSuffix()}`;
    const slug = await createArticleApi(request, author.token, title, ["read-err-article"]);

    // 1. Genuine 404 renders "The article cannot be found." with no alert and no Retry button.
    await page.goto(`/article/missing-slug-${uniqueSuffix()}`, { waitUntil: "load" });
    await expect(page.locator(".article-page")).toBeVisible();
    await expect(page.locator(".article-page")).toContainText("The article cannot be found.");
    await expect(page.locator('.article-page [role="alert"]')).toHaveCount(0);
    await expect(
      page.locator('.article-page button[data-void-action="retry-article-load"]'),
    ).toHaveCount(0);

    // 2. HTTP 500 renders role="alert" "Unable to load article" (no raw payload, no 404 copy) + working Retry.
    let fail500 = true;
    let articleGetCount = 0;
    const article500Handler = async (route: Parameters<Parameters<Page["route"]>[1]>[0]) => {
      if (route.request().method() === "GET") {
        articleGetCount += 1;
        if (fail500) {
          await route.fulfill({
            status: 500,
            contentType: "application/json",
            body: JSON.stringify({ errors: { server: ["RAW_SQL_TRACE_SECRET_500"] } }),
          });
          return;
        }
      }
      await route.continue();
    };
    await page.route(`**/api/articles/${slug}`, article500Handler);

    await page.goto(`/article/${slug}`, { waitUntil: "load" });
    // Wait for initial boot epoch transition (0 -> 1) and failed article query to settle.
    await expect.poll(() => articleGetCount).toBeGreaterThanOrEqual(2);
    await expect(page.locator(".article-page")).toBeVisible();
    const articleAlert = page.locator('.article-page [role="alert"]');
    await expect(articleAlert).toBeVisible();
    await expect(articleAlert).toContainText("Unable to load article");
    await expect(articleAlert).toContainText("server error (500)");
    await expect(articleAlert).not.toContainText("cannot be found");
    await expect(articleAlert).not.toContainText("RAW_SQL_TRACE_SECRET_500");

    const beforeRetry500 = articleGetCount;
    fail500 = false;
    await page.locator('.article-page button[data-void-action="retry-article-load"]').click();
    await expect.poll(() => articleGetCount).toBe(beforeRetry500 + 1);
    await expect(page.locator(".article-page h1")).toContainText(title);
    await expect(page.locator('.article-page [data-void-role="article-read-error"]')).toHaveCount(0);
    await page.unroute(`**/api/articles/${slug}`, article500Handler);

    // 3. Network abort renders role="alert" "Unable to load article" + "unable to connect" + working Retry.
    let abortArticle = true;
    let abortGetCount = 0;
    const articleAbortHandler = async (route: Parameters<Parameters<Page["route"]>[1]>[0]) => {
      if (route.request().method() === "GET") {
        abortGetCount += 1;
        if (abortArticle) {
          await route.abort("internetdisconnected");
          return;
        }
      }
      await route.continue();
    };
    await page.route(`**/api/articles/${slug}`, articleAbortHandler);

    await page.reload({ waitUntil: "load" });
    await expect.poll(() => abortGetCount).toBeGreaterThanOrEqual(2);
    await expect(articleAlert).toBeVisible();
    await expect(articleAlert).toContainText("Unable to load article");
    await expect(articleAlert).toContainText("unable to connect");
    await expect(articleAlert).not.toContainText("cannot be found");

    const beforeRetryAbort = abortGetCount;
    abortArticle = false;
    await page.locator('.article-page button[data-void-action="retry-article-load"]').click();
    await expect.poll(() => abortGetCount).toBe(beforeRetryAbort + 1);
    await expect(page.locator(".article-page h1")).toContainText(title);
    await page.unroute(`**/api/articles/${slug}`, articleAbortHandler);

    expect(pageErrors).toEqual([]);
  });

  test("Profile 404 renders not-found copy without Retry while Profile 500/network and Profile articles 500 recover on Retry", async ({
    page,
    request,
  }) => {
    const pageErrors = trackPageErrors(page);
    const author = await registerUserApi(request, "profread");
    const title = `Profile Read Recovery ${uniqueSuffix()}`;
    await createArticleApi(request, author.token, title, ["read-err-profile"]);

    // 1. Genuine 404 renders "The profile cannot be found." with no alert and no Retry button.
    await page.goto(`/profile/missing_user_${uniqueSuffix()}`, { waitUntil: "load" });
    await expect(page.locator(".profile-page")).toBeVisible();
    await expect(page.locator(".profile-page")).toContainText("The profile cannot be found.");
    await expect(page.locator('.profile-page [role="alert"]')).toHaveCount(0);
    await expect(
      page.locator('.profile-page button[data-void-action="retry-profile-load"]'),
    ).toHaveCount(0);

    // 2. Profile HTTP 500 renders role="alert" "Unable to load profile" + working Retry.
    let failProfile500 = true;
    let profile500Count = 0;
    const profile500Handler = async (route: Parameters<Parameters<Page["route"]>[1]>[0]) => {
      if (route.request().method() === "GET") {
        profile500Count += 1;
        if (failProfile500) {
          await route.fulfill({
            status: 500,
            contentType: "application/json",
            body: JSON.stringify({ errors: { server: ["PROFILE_INTERNAL_SECRET"] } }),
          });
          return;
        }
      }
      await route.continue();
    };
    await page.route(`**/api/profiles/${author.username}`, profile500Handler);

    await page.goto(`/profile/${author.username}`, { waitUntil: "load" });
    await expect.poll(() => profile500Count).toBeGreaterThanOrEqual(2);
    await expect(page.locator(".profile-page")).toBeVisible();
    const profileAlert = page.locator('.profile-page [data-void-role="profile-read-error"]');
    await expect(profileAlert).toBeVisible();
    await expect(profileAlert).toHaveAttribute("role", "alert");
    await expect(profileAlert).toContainText("Unable to load profile");
    await expect(profileAlert).toContainText("server error (500)");
    await expect(profileAlert).not.toContainText("cannot be found");
    await expect(profileAlert).not.toContainText("PROFILE_INTERNAL_SECRET");

    const beforeProfileRetry500 = profile500Count;
    failProfile500 = false;
    await page.locator('.profile-page button[data-void-action="retry-profile-load"]').click();
    await expect.poll(() => profile500Count).toBe(beforeProfileRetry500 + 1);
    await expect(page.locator(".user-info h4")).toContainText(author.username);
    await expect(page.locator(".article-preview", { hasText: title })).toBeVisible();
    await page.unroute(`**/api/profiles/${author.username}`, profile500Handler);

    // 3. Profile network abort renders role="alert" "Unable to load profile" + working Retry.
    let abortProfile = true;
    let profileAbortCount = 0;
    const profileAbortHandler = async (route: Parameters<Parameters<Page["route"]>[1]>[0]) => {
      if (route.request().method() === "GET") {
        profileAbortCount += 1;
        if (abortProfile) {
          await route.abort("internetdisconnected");
          return;
        }
      }
      await route.continue();
    };
    await page.route(`**/api/profiles/${author.username}`, profileAbortHandler);

    await page.reload({ waitUntil: "load" });
    await expect.poll(() => profileAbortCount).toBeGreaterThanOrEqual(2);
    await expect(profileAlert).toBeVisible();
    await expect(profileAlert).toContainText("Unable to load profile");
    await expect(profileAlert).toContainText("unable to connect");

    const beforeProfileRetryAbort = profileAbortCount;
    abortProfile = false;
    await page.locator('.profile-page button[data-void-action="retry-profile-load"]').click();
    await expect.poll(() => profileAbortCount).toBe(beforeProfileRetryAbort + 1);
    await expect(page.locator(".user-info h4")).toContainText(author.username);
    await page.unroute(`**/api/profiles/${author.username}`, profileAbortHandler);

    // 4. Profile articles list 500 renders role="alert" inside .article-preview + working Retry.
    let failListed500 = true;
    let listed500Count = 0;
    const listed500Handler = async (route: Parameters<Parameters<Page["route"]>[1]>[0]) => {
      if (route.request().method() === "GET") {
        listed500Count += 1;
        if (failListed500) {
          await route.fulfill({
            status: 500,
            contentType: "application/json",
            body: JSON.stringify({ errors: { server: ["LISTED_500_SECRET"] } }),
          });
          return;
        }
      }
      await route.continue();
    };
    await page.route(`**/api/articles?*author=${author.username}*`, listed500Handler);

    await page.reload({ waitUntil: "load" });
    const listedAlert = page.locator(
      '.article-preview [data-void-role="profile-articles-read-error"]',
    );
    await expect(listedAlert).toBeVisible();
    await expect.poll(() => listed500Count).toBeGreaterThanOrEqual(1);
    await expect(listedAlert).toHaveAttribute("role", "alert");
    await expect(listedAlert).toContainText("Unable to load articles");
    await expect(listedAlert).not.toContainText("LISTED_500_SECRET");

    const beforeListedRetry = listed500Count;
    failListed500 = false;
    await page
      .locator('.article-preview button[data-void-action="retry-profile-articles-load"]')
      .click();
    await expect.poll(() => listed500Count).toBe(beforeListedRetry + 1);
    await expect(page.locator(".article-preview", { hasText: title })).toBeVisible();
    await page.unroute(`**/api/articles?*author=${author.username}*`, listed500Handler);

    expect(pageErrors).toEqual([]);
  });

  test("Home feed 500, network abort, and 401 render distinct role=alert messages and recover on Retry", async ({
    page,
    request,
  }) => {
    const pageErrors = trackPageErrors(page);
    const author = await registerUserApi(request, "homeread");
    const title = `Home Feed Recovery ${uniqueSuffix()}`;
    await createArticleApi(request, author.token, title, ["read-err-home"]);

    // 1. Feed 500 -> role="alert" + Retry recovers.
    let failFeed500 = true;
    let feed500Count = 0;
    const feed500Handler = async (route: Parameters<Parameters<Page["route"]>[1]>[0]) => {
      if (route.request().method() === "GET") {
        feed500Count += 1;
        if (failFeed500) {
          await route.fulfill({
            status: 500,
            contentType: "application/json",
            body: JSON.stringify({ errors: { server: ["FEED_500_SECRET"] } }),
          });
          return;
        }
      }
      await route.continue();
    };
    await page.route("**/api/articles*", feed500Handler);

    await page.goto("/", { waitUntil: "load" });
    await expect.poll(() => feed500Count).toBeGreaterThanOrEqual(2);
    const feedAlert = page.locator('.article-preview [data-void-role="feed-read-error"]');
    await expect(feedAlert).toBeVisible();
    await expect(feedAlert).toHaveAttribute("role", "alert");
    await expect(feedAlert).toContainText("Unable to load articles");
    await expect(feedAlert).toContainText("server error (500)");
    await expect(feedAlert).not.toContainText("FEED_500_SECRET");

    const beforeFeedRetry500 = feed500Count;
    failFeed500 = false;
    await page.locator('.article-preview button[data-void-action="retry-feed-load"]').click();
    await expect.poll(() => feed500Count).toBe(beforeFeedRetry500 + 1);
    await expect(page.locator(".article-preview", { hasText: title })).toBeVisible();
    await page.unroute("**/api/articles*", feed500Handler);

    // 2. Feed network abort -> role="alert" + Retry recovers.
    let abortFeed = true;
    let feedAbortCount = 0;
    const feedAbortHandler = async (route: Parameters<Parameters<Page["route"]>[1]>[0]) => {
      if (route.request().method() === "GET") {
        feedAbortCount += 1;
        if (abortFeed) {
          await route.abort("failed");
          return;
        }
      }
      await route.continue();
    };
    await page.route("**/api/articles*", feedAbortHandler);

    await page.reload({ waitUntil: "load" });
    await expect.poll(() => feedAbortCount).toBeGreaterThanOrEqual(2);
    await expect(feedAlert).toBeVisible();
    await expect(feedAlert).toContainText("Unable to load articles");
    await expect(feedAlert).toContainText("unable to connect");

    const beforeFeedRetryAbort = feedAbortCount;
    abortFeed = false;
    await page.locator('.article-preview button[data-void-action="retry-feed-load"]').click();
    await expect.poll(() => feedAbortCount).toBe(beforeFeedRetryAbort + 1);
    await expect(page.locator(".article-preview", { hasText: title })).toBeVisible();
    await page.unroute("**/api/articles*", feedAbortHandler);

    // 3. Feed 401 -> distinct sign-in-required (401) alert + Retry recovers.
    let failFeed401 = true;
    let feed401Count = 0;
    const feed401Handler = async (route: Parameters<Parameters<Page["route"]>[1]>[0]) => {
      if (route.request().method() === "GET") {
        feed401Count += 1;
        if (failFeed401) {
          await route.fulfill({
            status: 401,
            contentType: "application/json",
            body: JSON.stringify({ errors: { message: ["Unauthorized"] } }),
          });
          return;
        }
      }
      await route.continue();
    };
    await page.route("**/api/articles*", feed401Handler);

    await page.reload({ waitUntil: "load" });
    await expect.poll(() => feed401Count).toBeGreaterThanOrEqual(2);
    await expect(feedAlert).toBeVisible();
    await expect(feedAlert).toContainText("Unable to load articles: sign in required (401).");

    const beforeFeedRetry401 = feed401Count;
    failFeed401 = false;
    await page.locator('.article-preview button[data-void-action="retry-feed-load"]').click();
    await expect.poll(() => feed401Count).toBe(beforeFeedRetry401 + 1);
    await expect(page.locator(".article-preview", { hasText: title })).toBeVisible();
    await page.unroute("**/api/articles*", feed401Handler);

    expect(pageErrors).toEqual([]);
  });

  test("Home tags 500 and network abort recover on Retry, and empty tags [] renders explicit empty state", async ({
    page,
    request,
  }) => {
    const pageErrors = trackPageErrors(page);
    const author = await registerUserApi(request, "tagsread");
    const uniqueTag = `tagrec-${uniqueSuffix().slice(0, 10)}`;
    await createArticleApi(request, author.token, `Tags Recovery ${uniqueSuffix()}`, [uniqueTag]);

    // 1. Tags 500 -> role="alert" + Retry recovers.
    let failTags500 = true;
    let tags500Count = 0;
    const tags500Handler = async (route: Parameters<Parameters<Page["route"]>[1]>[0]) => {
      tags500Count += 1;
      if (failTags500) {
        await route.fulfill({
          status: 500,
          contentType: "application/json",
          body: JSON.stringify({ errors: { server: ["TAGS_500_SECRET"] } }),
        });
        return;
      }
      await route.continue();
    };
    await page.route("**/api/tags", tags500Handler);

    await page.goto("/", { waitUntil: "load" });
    await expect.poll(() => tags500Count).toBe(1);
    const tagsAlert = page.locator('.sidebar .tag-list [data-void-role="tags-read-error"]');
    await expect(tagsAlert).toBeVisible();
    await expect(tagsAlert).toHaveAttribute("role", "alert");
    await expect(tagsAlert).toContainText("Unable to load tags");
    await expect(tagsAlert).toContainText("server error (500)");
    await expect(tagsAlert).not.toContainText("TAGS_500_SECRET");

    failTags500 = false;
    await page.locator('.sidebar .tag-list button[data-void-action="retry-tags-load"]').click();
    await expect.poll(() => tags500Count).toBe(2);
    await expect(page.locator(`.sidebar .tag-list .tag-pill:has-text("${uniqueTag}")`)).toBeVisible();
    await page.unroute("**/api/tags", tags500Handler);

    // 2. Tags network abort -> role="alert" + Retry recovers.
    let abortTags = true;
    let tagsAbortCount = 0;
    const tagsAbortHandler = async (route: Parameters<Parameters<Page["route"]>[1]>[0]) => {
      tagsAbortCount += 1;
      if (abortTags) {
        await route.abort("internetdisconnected");
        return;
      }
      await route.continue();
    };
    await page.route("**/api/tags", tagsAbortHandler);

    await page.reload({ waitUntil: "load" });
    await expect.poll(() => tagsAbortCount).toBe(1);
    await expect(tagsAlert).toBeVisible();
    await expect(tagsAlert).toContainText("Unable to load tags");
    await expect(tagsAlert).toContainText("unable to connect");

    abortTags = false;
    await page.locator('.sidebar .tag-list button[data-void-action="retry-tags-load"]').click();
    await expect.poll(() => tagsAbortCount).toBe(2);
    await expect(page.locator(`.sidebar .tag-list .tag-pill:has-text("${uniqueTag}")`)).toBeVisible();
    await page.unroute("**/api/tags", tagsAbortHandler);

    // 3. Tags returning {"tags": []} renders explicit "No tags yet." empty state.
    const emptyTagsHandler = async (route: Parameters<Parameters<Page["route"]>[1]>[0]) => {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({ tags: [] }),
      });
    };
    await page.route("**/api/tags", emptyTagsHandler);

    await page.reload({ waitUntil: "load" });
    await expect(page.locator(".sidebar .tag-list")).toBeVisible();
    await expect(page.locator(".sidebar .tag-list")).toContainText("No tags yet.");
    await expect(page.locator(".sidebar .tag-list .tag-pill")).toHaveCount(0);
    await expect(page.locator('.sidebar .tag-list [role="alert"]')).toHaveCount(0);
    await page.unroute("**/api/tags", emptyTagsHandler);

    expect(pageErrors).toEqual([]);
  });
});
