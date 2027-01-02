import { isDeepStrictEqual } from "node:util";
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
  description: string;
  body: string;
  tag: string;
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
  const description = `Description for ${title}`;
  const bodyText = `Body for ${title}`;
  const resp = await request.post(`${BASE_URL}/api/articles`, {
    headers: { Authorization: `Token ${token}` },
    data: {
      article: {
        title,
        description,
        body: bodyText,
        tagList: [tag],
      },
    },
  });
  expect(resp.status()).toBe(201);
  const json = await resp.json();
  return {
    slug: json.article.slug as string,
    title,
    description,
    body: bodyText,
    tag,
  };
}

async function createCommentApi(
  request: APIRequestContext,
  token: string,
  slug: string,
  body: string,
): Promise<number> {
  const resp = await request.post(`${BASE_URL}/api/articles/${slug}/comments`, {
    headers: { Authorization: `Token ${token}` },
    data: { comment: { body } },
  });
  expect(resp.status()).toBe(201);
  const json = await resp.json();
  return json.comment.id as number;
}

function trackPageErrors(page: Page): string[] {
  const pageErrors: string[] = [];
  page.on("pageerror", (error) => {
    pageErrors.push(error.message);
  });
  return pageErrors;
}

async function signInBrowser(page: Page, user: CreatedUser): Promise<string> {
  await page.goto("/login", { waitUntil: "load" });
  await page.fill('input[name="email"]', user.email);
  await page.fill('input[name="password"]', user.password);
  await page.click('button[type="submit"]');
  await expect(page.locator(`nav a[href="/profile/${user.username}"]`)).toBeVisible();
  const tok = await readStoredJwtToken(page);
  expect(tok).toBeTruthy();
  return tok as string;
}

async function readStoredJwtToken(page: Page): Promise<string | null> {
  return page.evaluate(() => window.localStorage.getItem("jwtToken"));
}

async function flushFrames(page: Page): Promise<void> {
  await page.evaluate(
    () =>
      new Promise<void>((resolve) =>
        requestAnimationFrame(() => requestAnimationFrame(() => resolve())),
      ),
  );
}

test.describe("Issue #287: Clear expired/revoked jwtToken on fail-closed 401 across SPA routes", () => {
  test("Public Home, Tag, Article, and Profile recover automatically as Guest on expired-token 401, while Following redirects to /login", async ({
    page,
    request,
  }) => {
    const pageErrors = trackPageErrors(page);
    const author = await registerUserApi(request, "exp287author");
    const viewer = await registerUserApi(request, "exp287viewer");
    const uniqueTag = `exp287tag${uniqueSuffix()}`;
    const article = await createArticleApi(
      request,
      author.token,
      `Expired Token Public Recovery ${uniqueSuffix()}`,
      uniqueTag,
    );
    const commentText = `Public comment ${uniqueSuffix()}`;
    await createCommentApi(request, author.token, article.slug, commentText);

    // Track whichever token is currently revoked: requests carrying `Token <revokedToken>`
    // fail closed with 401 (matching Conduit's MaybeAuthed server contract), whereas
    // anonymous requests without Authorization continue to the real server and return 200.
    let revokedToken: string | null = null;
    await page.route("**/api/**", async (route) => {
      const authHeader = route.request().headers()["authorization"] ?? "";
      if (revokedToken !== null && authHeader === `Token ${revokedToken}`) {
        await route.fulfill({
          status: 401,
          contentType: "application/json",
          body: JSON.stringify({ errors: { token: ["is expired"] } }),
        });
        return;
      }
      await route.continue();
    });

    // 1. Public Home (/) recovers as Guest when dead token hits 401 on GET /api/articles.
    let activeToken = await signInBrowser(page, viewer);
    await expect(page.locator(".article-preview", { hasText: article.title })).toBeVisible();
    // Navigate to Tag first with valid token, then revoke token and click Home via SPA.
    revokedToken = activeToken;
    await page.locator('nav a:has-text("Home")').click();
    // Clicking Tag pill fires a fresh authenticated GET /api/articles?tag=... with the revoked token.
    await page.locator(".sidebar .tag-list a", { hasText: uniqueTag }).click();
    await expect(page).toHaveURL(new RegExp(`/tag/${uniqueTag}$`));
    await expect(page.locator('nav a[href="/login"]')).toBeVisible();
    await expect(page.locator('nav a[href="/register"]')).toBeVisible();
    expect(await readStoredJwtToken(page)).toBeNull();
    await expect(page.locator(".article-preview", { hasText: article.title })).toBeVisible();
    await expect(page.locator('[data-void-role="feed-read-error"]')).toHaveCount(0);

    // 2. Public Global Home (/) from signed-in /settings via SPA link recovers cleanly as Guest.
    revokedToken = null;
    activeToken = await signInBrowser(page, viewer);
    await page.locator('nav a[href="/settings"]').click();
    await expect(page).toHaveURL(/\/settings$/);
    revokedToken = activeToken;
    // Navigate via SPA Home link (no full reload -> no /api/user boot check; Home feed itself hits 401).
    await page.locator('nav a:has-text("Home")').click();
    await expect(page).toHaveURL(/\/$/);
    await expect(page.locator('nav a[href="/login"]')).toBeVisible();
    expect(await readStoredJwtToken(page)).toBeNull();
    await expect(page.locator(".article-preview", { hasText: article.title })).toBeVisible();
    await expect(page.locator('[data-void-role="feed-read-error"]')).toHaveCount(0);

    // 3. Public Article (/article/:slug) recovers cleanly as Guest (article + comments visible, no 404/error).
    revokedToken = null;
    activeToken = await signInBrowser(page, viewer);
    await expect(page.locator(".article-preview", { hasText: article.title })).toBeVisible();
    revokedToken = activeToken;
    await page.locator(".article-preview a.preview-link", { hasText: article.title }).click();
    await expect(page).toHaveURL(new RegExp(`/article/${article.slug}$`));
    await expect(page.locator('nav a[href="/login"]')).toBeVisible();
    expect(await readStoredJwtToken(page)).toBeNull();
    await expect(page.locator(".article-page h1")).toHaveText(article.title);
    await expect(page.locator(".card .card-text", { hasText: commentText })).toBeVisible();
    await expect(page.locator('[data-void-role="article-read-error"]')).toHaveCount(0);

    // 4. Public Profile (/profile/:author) recovers cleanly as Guest.
    revokedToken = null;
    activeToken = await signInBrowser(page, viewer);
    await expect(page.locator(".article-preview", { hasText: article.title })).toBeVisible();
    revokedToken = activeToken;
    await page
      .locator(".article-preview", { hasText: article.title })
      .locator(`a.author[href="/profile/${author.username}"]`)
      .click();
    await expect(page).toHaveURL(new RegExp(`/profile/${author.username}$`));
    await expect(page.locator('nav a[href="/login"]')).toBeVisible();
    expect(await readStoredJwtToken(page)).toBeNull();
    await expect(page.locator(".user-info h4")).toHaveText(author.username);
    await expect(page.locator(".article-preview", { hasText: article.title })).toBeVisible();
    await expect(page.locator('[data-void-role="profile-read-error"]')).toHaveCount(0);
    await expect(page.locator('[data-void-role="profile-articles-read-error"]')).toHaveCount(0);

    // 5. Profile.listed 401 (e.g. clicking Favorited Articles after profile header loaded 200) recovers as Guest.
    revokedToken = null;
    activeToken = await signInBrowser(page, viewer);
    await page.goto(`/profile/${author.username}`, { waitUntil: "load" });
    await expect(page.locator(".user-info h4")).toHaveText(author.username);
    await expect(page.locator(".article-preview", { hasText: article.title })).toBeVisible();
    revokedToken = activeToken;
    await page.locator('.articles-toggle a:has-text("Favorited Articles")').click();
    await expect(page).toHaveURL(new RegExp(`/profile/${author.username}/favorites$`));
    await expect(page.locator('nav a[href="/login"]')).toBeVisible();
    expect(await readStoredJwtToken(page)).toBeNull();
    await expect(page.locator(".user-info h4")).toHaveText(author.username);
    await expect(page.locator('[data-void-role="profile-articles-read-error"]')).toHaveCount(0);

    // 6. Protected Following feed (/?feed=following) clears token and redirects cleanly to /login.
    revokedToken = null;
    activeToken = await signInBrowser(page, viewer);
    await expect(page.locator('a:has-text("Your Feed")')).toBeVisible();
    revokedToken = activeToken;
    await page.locator('a:has-text("Your Feed")').click();
    await expect(page).toHaveURL(/\/login$/);
    await expect(page.locator('nav a[href="/login"]')).toBeVisible();
    expect(await readStoredJwtToken(page)).toBeNull();

    expect(pageErrors).toEqual([]);
  });

  test("Follow, Favorite, and Article Delete 401 clear jwtToken, update navbar to Guest, and replace route with /login", async ({
    page,
    request,
  }) => {
    const pageErrors = trackPageErrors(page);
    const author = await registerUserApi(request, "mut287author");
    const viewer = await registerUserApi(request, "mut287viewer");
    const article = await createArticleApi(
      request,
      author.token,
      `Mutation 401 Article ${uniqueSuffix()}`,
      `mut287tag${uniqueSuffix()}`,
    );

    // 1. Follow 401 on Profile page clears jwtToken, shows Guest navbar, and navigates to /login.
    await signInBrowser(page, viewer);
    const followHandler = async (route: Parameters<Parameters<Page["route"]>[1]>[0]) => {
      if (route.request().method() === "POST") {
        await route.fulfill({
          status: 401,
          contentType: "application/json",
          body: JSON.stringify({ errors: { token: ["is expired"] } }),
        });
        return;
      }
      await route.continue();
    };
    await page.route(`**/api/profiles/${author.username}/follow`, followHandler);

    await page.goto(`/profile/${author.username}`, { waitUntil: "load" });
    await page.locator(".user-info button", { hasText: `Follow ${author.username}` }).click();
    await expect(page).toHaveURL(/\/login$/);
    await expect(page.locator('nav a[href="/login"]')).toBeVisible();
    expect(await readStoredJwtToken(page)).toBeNull();
    await page.unroute(`**/api/profiles/${author.username}/follow`, followHandler);

    // 2. Favorite 401 on Article page clears jwtToken, shows Guest navbar, and navigates to /login.
    await signInBrowser(page, viewer);
    const favHandler = async (route: Parameters<Parameters<Page["route"]>[1]>[0]) => {
      if (route.request().method() === "POST") {
        await route.fulfill({
          status: 401,
          contentType: "application/json",
          body: JSON.stringify({ errors: { token: ["is expired"] } }),
        });
        return;
      }
      await route.continue();
    };
    await page.route(`**/api/articles/${article.slug}/favorite`, favHandler);

    await page.goto(`/article/${article.slug}`, { waitUntil: "load" });
    await page.locator(".banner button", { hasText: "Favorite Article" }).click();
    await expect(page).toHaveURL(/\/login$/);
    await expect(page.locator('nav a[href="/login"]')).toBeVisible();
    expect(await readStoredJwtToken(page)).toBeNull();
    await page.unroute(`**/api/articles/${article.slug}/favorite`, favHandler);

    // 3. Article Delete 401 clears jwtToken, shows Guest navbar, and navigates to /login.
    await signInBrowser(page, author);
    const delHandler = async (route: Parameters<Parameters<Page["route"]>[1]>[0]) => {
      if (route.request().method() === "DELETE") {
        await route.fulfill({
          status: 401,
          contentType: "application/json",
          body: JSON.stringify({ errors: { token: ["is expired"] } }),
        });
        return;
      }
      await route.continue();
    };
    await page.route(`**/api/articles/${article.slug}`, delHandler);

    await page.goto(`/article/${article.slug}`, { waitUntil: "load" });
    await page.locator('.banner button:has-text("Delete Article")').click();
    await expect(page).toHaveURL(/\/login$/);
    await expect(page.locator('nav a[href="/login"]')).toBeVisible();
    expect(await readStoredJwtToken(page)).toBeNull();
    await page.unroute(`**/api/articles/${article.slug}`, delHandler);

    expect(pageErrors).toEqual([]);
  });

  test("Comment POST 401 and DELETE 401 preserve unsent draft (T05) and expose actionable Sign in button", async ({
    page,
    request,
  }) => {
    const pageErrors = trackPageErrors(page);
    const user = await registerUserApi(request, "cmt287user");
    const article = await createArticleApi(
      request,
      user.token,
      `Comment 401 Recovery ${uniqueSuffix()}`,
      `cmt287tag${uniqueSuffix()}`,
    );
    const existingComment = `Existing comment ${uniqueSuffix()}`;
    await createCommentApi(request, user.token, article.slug, existingComment);

    // 1. Comment POST 401 preserves draft and token (T05) and shows actionable Sign in button.
    const postToken = await signInBrowser(page, user);
    const post401Handler = async (route: Parameters<Parameters<Page["route"]>[1]>[0]) => {
      if (route.request().method() === "POST") {
        await route.fulfill({
          status: 401,
          contentType: "application/json",
          body: JSON.stringify({ errors: { token: ["is expired"] } }),
        });
        return;
      }
      await route.continue();
    };
    await page.route(`**/api/articles/${article.slug}/comments`, post401Handler);

    await page.goto(`/article/${article.slug}`, { waitUntil: "load" });
    await expect(page.locator(".card .card-text", { hasText: existingComment })).toBeVisible();

    const textarea = page.locator('textarea[name="comment"]');
    await textarea.fill("Draft preserved after comment POST 401");
    await page.click('button:has-text("Post Comment")');

    await expect(page.locator('[data-void-role="operation-error"]')).toContainText("signed in");
    await expect(textarea).toHaveValue("Draft preserved after comment POST 401");
    expect(await readStoredJwtToken(page)).toBe(postToken);

    const postSignInBtn = page.locator('[data-void-role="session-expired-signin"]');
    await expect(postSignInBtn).toBeVisible();
    await postSignInBtn.click();

    await expect(page).toHaveURL(/\/login$/);
    await expect(page.locator('nav a[href="/login"]')).toBeVisible();
    expect(await readStoredJwtToken(page)).toBeNull();
    await page.unroute(`**/api/articles/${article.slug}/comments`, post401Handler);

    // 2. Comment DELETE 401 preserves active draft and exposes actionable Sign in button.
    const delToken = await signInBrowser(page, user);
    const del401Handler = async (route: Parameters<Parameters<Page["route"]>[1]>[0]) => {
      if (route.request().method() === "DELETE") {
        await route.fulfill({
          status: 401,
          contentType: "application/json",
          body: JSON.stringify({ errors: { token: ["is expired"] } }),
        });
        return;
      }
      await route.continue();
    };
    await page.route(`**/api/articles/${article.slug}/comments/*`, del401Handler);

    await page.goto(`/article/${article.slug}`, { waitUntil: "load" });
    await expect(page.locator(".card .card-text", { hasText: existingComment })).toBeVisible();
    await textarea.fill("Draft preserved after comment DELETE 401");
    await page.locator('button[aria-label="Delete comment"]').first().click();

    await expect(page.locator('[data-void-role="delete-error"]')).toContainText("signed in");
    await expect(textarea).toHaveValue("Draft preserved after comment DELETE 401");
    expect(await readStoredJwtToken(page)).toBe(delToken);

    const delSignInBtn = page.locator('[data-void-role="session-expired-signin"]');
    await expect(delSignInBtn).toBeVisible();
    await delSignInBtn.click();

    await expect(page).toHaveURL(/\/login$/);
    await expect(page.locator('nav a[href="/login"]')).toBeVisible();
    expect(await readStoredJwtToken(page)).toBeNull();
    await page.unroute(`**/api/articles/${article.slug}/comments/*`, del401Handler);

    expect(pageErrors).toEqual([]);
  });

  test("Editor initial GET 401 redirects to /login; Editor POST/PUT 401 preserve draft fields, block retries, and recover via Sign in", async ({
    page,
    request,
  }) => {
    const pageErrors = trackPageErrors(page);
    const author = await registerUserApi(request, "ed287author");
    const article = await createArticleApi(
      request,
      author.token,
      `Editor 401 Article ${uniqueSuffix()}`,
      `ed287tag${uniqueSuffix()}`,
    );

    // 1. Initial GET /api/articles/:slug 401 on /editor/:slug clears jwtToken and redirects to /login.
    await signInBrowser(page, author);
    const editGet401Handler = async (route: Parameters<Parameters<Page["route"]>[1]>[0]) => {
      if (route.request().method() === "GET") {
        await route.fulfill({
          status: 401,
          contentType: "application/json",
          body: JSON.stringify({ errors: { token: ["is expired"] } }),
        });
        return;
      }
      await route.continue();
    };
    await page.route(`**/api/articles/${article.slug}`, editGet401Handler);

    await page.goto(`/editor/${article.slug}`, { waitUntil: "load" });
    await expect(page).toHaveURL(/\/login$/);
    await expect(page.locator('nav a[href="/login"]')).toBeVisible();
    expect(await readStoredJwtToken(page)).toBeNull();
    await page.unroute(`**/api/articles/${article.slug}`, editGet401Handler);

    // 2. Editor create POST 401 preserves title, description, body, and tags, blocks dead retries, and recovers via Sign in.
    await signInBrowser(page, author);
    const posts: unknown[] = [];
    const post401Handler = async (route: Parameters<Parameters<Page["route"]>[1]>[0]) => {
      if (route.request().method() === "POST") {
        posts.push(route.request().postDataJSON());
        await route.fulfill({
          status: 401,
          contentType: "application/json",
          body: JSON.stringify({ errors: { token: ["is expired"] } }),
        });
        return;
      }
      await route.continue();
    };
    await page.route("**/api/articles", post401Handler);

    await page.goto("/editor", { waitUntil: "load" });
    await page.fill('input[name="title"]', "Unsent Article Title");
    await page.fill('input[name="description"]', "Unsent Article Description");
    await page.fill('textarea[name="body"]', "Unsent Article Markdown Body");
    await page.fill('input[name="tags"]', "kept-tag");
    await page.locator('input[name="tags"]').press("Enter");
    await expect(page.locator(".editor-page .tag-list .tag-pill", { hasText: "kept-tag" })).toBeVisible();

    const publishBtn = page.locator('button:has-text("Publish Article")');
    await publishBtn.click();

    await expect.poll(() => posts.length).toBe(1);
    expect(isDeepStrictEqual(posts[0], {
      article: {
        title: "Unsent Article Title",
        description: "Unsent Article Description",
        body: "Unsent Article Markdown Body",
        tagList: ["kept-tag"],
      },
    }), "POST sends the complete draft and its tags").toBe(true);
    await expect(page).toHaveURL(/\/editor$/);
    const editorAlert = page.locator('.editor-session-expired [role="alert"][data-void-role="session-expired-alert"]');
    await expect(editorAlert).toBeVisible();
    await expect(editorAlert).toHaveAttribute("aria-live", "assertive");
    await expect(editorAlert).toContainText("Your article draft is preserved here");
    const editorSignIn = editorAlert.getByRole("button", { name: "Sign in again", exact: true });
    await expect(editorSignIn).toHaveAttribute("data-void-role", "session-expired-signin");
    await expect(page.locator('input[name="title"]')).toHaveValue("Unsent Article Title");
    await expect(page.locator('input[name="description"]')).toHaveValue("Unsent Article Description");
    await expect(page.locator('textarea[name="body"]')).toHaveValue("Unsent Article Markdown Body");
    await expect(page.locator(".editor-page .tag-list .tag-pill", { hasText: "kept-tag" })).toBeVisible();
    await expect(publishBtn).toBeDisabled();

    // Even programmatic form.requestSubmit() must not fire a second dead-token POST.
    await page.evaluate(() => {
      document.querySelector<HTMLFormElement>(".editor-page form")?.requestSubmit();
    });
    await flushFrames(page);
    expect(posts.length).toBe(1);
    await expect(page).toHaveURL(/\/editor$/);

    await editorSignIn.click();
    await expect(page).toHaveURL(/\/login$/);
    await expect(page.locator('nav a[href="/login"]')).toBeVisible();
    expect(await readStoredJwtToken(page)).toBeNull();
    await page.unroute("**/api/articles", post401Handler);

    // 3. Editor update PUT 401 preserves edited draft fields, blocks retries, and recovers via Sign in.
    await signInBrowser(page, author);
    const puts: unknown[] = [];
    const put401Handler = async (route: Parameters<Parameters<Page["route"]>[1]>[0]) => {
      if (route.request().method() === "PUT") {
        puts.push(route.request().postDataJSON());
        await route.fulfill({
          status: 401,
          contentType: "application/json",
          body: JSON.stringify({ errors: { token: ["is expired"] } }),
        });
        return;
      }
      await route.continue();
    };
    await page.route(`**/api/articles/${article.slug}`, put401Handler);

    await page.goto(`/editor/${article.slug}`, { waitUntil: "load" });
    await expect(page.locator('input[name="title"]')).toHaveValue(article.title);
    await page.fill('input[name="title"]', "Edited Unsent Title");
    await page.fill('textarea[name="body"]', "Edited Unsent Body");
    await page.getByRole("button", { name: `Remove tag ${article.tag}`, exact: true }).click();
    await expect(page.locator(".editor-page .tag-pill")).toHaveCount(0);
    await publishBtn.click();

    await expect.poll(() => puts.length).toBe(1);
    expect(isDeepStrictEqual(puts[0], {
      article: {
        title: "Edited Unsent Title",
        description: article.description,
        body: "Edited Unsent Body",
        tagList: [],
      },
    }), "PUT sends an empty tag list, not null or omission, after removing the last tag").toBe(true);
    await expect(page).toHaveURL(new RegExp(`/editor/${article.slug}$`));
    await expect(editorAlert).toBeVisible();
    await expect(page.locator('input[name="title"]')).toHaveValue("Edited Unsent Title");
    await expect(page.locator('textarea[name="body"]')).toHaveValue("Edited Unsent Body");
    await expect(page.locator(".editor-page .tag-pill")).toHaveCount(0);
    await expect(publishBtn).toBeDisabled();

    await editorSignIn.click();
    await expect(page).toHaveURL(/\/login$/);
    await expect(page.locator('nav a[href="/login"]')).toBeVisible();
    expect(await readStoredJwtToken(page)).toBeNull();
    await page.unroute(`**/api/articles/${article.slug}`, put401Handler);

    expect(pageErrors).toEqual([]);
  });

  test("Settings PUT 401 preserves unsent profile edits, disables retries, and recovers via Sign in", async ({
    page,
    request,
  }) => {
    const pageErrors = trackPageErrors(page);
    const user = await registerUserApi(request, "set287user");
    await signInBrowser(page, user);

    let putCount = 0;
    await page.route("**/api/user", async (route) => {
      if (route.request().method() === "PUT") {
        putCount += 1;
        await route.fulfill({
          status: 401,
          contentType: "application/json",
          body: JSON.stringify({ errors: { token: ["is expired"] } }),
        });
        return;
      }
      await route.continue();
    });

    await page.goto("/settings", { waitUntil: "load" });
    await expect(page.locator('input[name="username"]')).toHaveValue(user.username);

    await page.fill('input[name="image"]', "https://example.test/unsent-avatar.png");
    await page.fill('textarea[name="bio"]', "Unsent settings bio preserved on 401");
    await page.fill('input[name="password"]', "temporary-secret-pass");

    const updateBtn = page.locator('button[type="submit"]:has-text("Update Settings")');
    await updateBtn.click();

    await expect.poll(() => putCount).toBe(1);
    await expect(page).toHaveURL(/\/settings$/);
    const settingsAlert = page.locator('.settings-session-expired [role="alert"][data-void-role="session-expired-alert"]');
    await expect(settingsAlert).toBeVisible();
    await expect(settingsAlert).toHaveAttribute("aria-live", "assertive");
    await expect(settingsAlert).toContainText("Your edits are preserved here");
    const settingsSignIn = settingsAlert.getByRole("button", { name: "Sign in again", exact: true });
    await expect(settingsSignIn).toHaveAttribute("data-void-role", "session-expired-signin");
    await expect(page.locator('input[name="image"]')).toHaveValue(
      "https://example.test/unsent-avatar.png",
    );
    await expect(page.locator('textarea[name="bio"]')).toHaveValue(
      "Unsent settings bio preserved on 401",
    );
    await expect(page.locator('input[name="username"]')).toHaveValue(user.username);
    await expect(page.locator('input[name="email"]')).toHaveValue(user.email);
    await expect(page.locator('input[name="password"]')).toHaveValue("temporary-secret-pass");
    await expect(updateBtn).toBeDisabled();

    // Programmatic form.requestSubmit() must not send a second dead-token PUT.
    await page.evaluate(() => {
      document.querySelector<HTMLFormElement>(".settings-page form")?.requestSubmit();
    });
    await flushFrames(page);
    expect(putCount).toBe(1);
    await expect(page).toHaveURL(/\/settings$/);

    await settingsSignIn.click();
    await expect(page).toHaveURL(/\/login$/);
    await expect(page.locator('nav a[href="/login"]')).toBeVisible();
    expect(await readStoredJwtToken(page)).toBeNull();

    expect(pageErrors).toEqual([]);
  });

  test("Server MaybeAuthed optional-auth routes remain strictly fail-closed 401 on invalid token", async ({
    request,
  }) => {
    const author = await registerUserApi(request, "fc287author");
    const article = await createArticleApi(
      request,
      author.token,
      `Fail Closed Check ${uniqueSuffix()}`,
      `fc287tag${uniqueSuffix()}`,
    );
    const badHeaders = { Authorization: "Token invalid.expired.jwt" };

    const routes = [
      "/api/articles",
      `/api/articles/${article.slug}`,
      `/api/profiles/${author.username}`,
      `/api/articles/${article.slug}/comments`,
    ];

    for (const path of routes) {
      const badResp = await request.get(`${BASE_URL}${path}`, { headers: badHeaders });
      expect(badResp.status()).toBe(401);

      const anonResp = await request.get(`${BASE_URL}${path}`);
      expect(anonResp.status()).toBe(200);
    }
  });
});
