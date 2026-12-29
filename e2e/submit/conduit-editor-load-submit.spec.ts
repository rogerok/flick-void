import { test, expect, type APIRequestContext, type Page } from "@playwright/test";

const BASE_URL = process.env.BASE_URL ?? "http://127.0.0.1:8039";

interface CreatedUser {
  username: string;
  email: string;
  password: string;
  token: string;
}

interface ArticleFixture {
  slug: string;
  title: string;
  description: string;
  body: string;
  tagList: string[];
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
  spec: { title: string; description: string; body: string; tagList: string[] },
): Promise<ArticleFixture> {
  const resp = await request.post(`${BASE_URL}/api/articles`, {
    headers: { Authorization: `Token ${token}` },
    data: { article: spec },
  });
  expect(resp.status()).toBe(201);
  const json = await resp.json();
  return {
    slug: json.article.slug as string,
    title: json.article.title as string,
    description: json.article.description as string,
    body: json.article.body as string,
    tagList: json.article.tagList as string[],
  };
}

async function getArticleApi(
  request: APIRequestContext,
  token: string,
  slug: string,
): Promise<ArticleFixture> {
  const resp = await request.get(`${BASE_URL}/api/articles/${slug}`, {
    headers: { Authorization: `Token ${token}` },
  });
  expect(resp.status()).toBe(200);
  const json = await resp.json();
  return {
    slug: json.article.slug as string,
    title: json.article.title as string,
    description: json.article.description as string,
    body: json.article.body as string,
    tagList: json.article.tagList as string[],
  };
}

async function signInBrowser(page: Page, user: CreatedUser): Promise<void> {
  await page.goto("/login", { waitUntil: "load" });
  await page.fill('input[name="email"]', user.email);
  await page.fill('input[name="password"]', user.password);
  await page.click('button[type="submit"]');
  await expect(page.locator(`nav a[href="/profile/${user.username}"]`)).toBeVisible();
}

async function triggerArticleFormRequestSubmit(page: Page): Promise<void> {
  const submitted = await page.evaluate(() => {
    const form = document.querySelector<HTMLFormElement>(".editor-page form");
    if (!form) return false;
    form.requestSubmit();
    return true;
  });
  expect(submitted).toBe(true);
}

async function flushFrames(page: Page): Promise<void> {
  await page.evaluate(
    () =>
      new Promise<void>((resolve) =>
        requestAnimationFrame(() => requestAnimationFrame(() => resolve())),
      ),
  );
}

test.describe("Issue #292: Editor load guard, unified submit lock, and /editor/ canonicalization", () => {
  test("GET 500 on /editor/:slug shows sanitized role=alert with working Retry, blocks PUT while loading/failed, and allows PUT after Retry succeeds", async ({
    page,
    request,
  }) => {
    const user = await registerUserApi(request, "t292get500");
    const article = await createArticleApi(request, user.token, {
      title: `Existing Title ${uniqueSuffix()}`,
      description: "Existing description",
      body: "Existing markdown body",
      tagList: ["original-tag"],
    });

    await signInBrowser(page, user);

    let getCount = 0;
    let putCount = 0;
    const firstGetStarted = deferred<void>();
    const releaseFirstGet = deferred<void>();

    await page.route(`**/api/articles/${article.slug}`, async (route) => {
      const method = route.request().method();
      if (method === "GET") {
        getCount += 1;
        if (getCount === 1) {
          firstGetStarted.resolve();
          await releaseFirstGet.promise;
          await route.fulfill({
            status: 500,
            contentType: "text/html",
            body: "<html><body>RAW_INTERNAL_500_TOKEN_LEAK</body></html>",
          });
          return;
        }
        await route.continue();
        return;
      }
      if (method === "PUT") {
        putCount += 1;
      }
      await route.continue();
    });

    await page.goto(`/editor/${article.slug}`, { waitUntil: "load" });
    await firstGetStarted.promise;

    // While LoadingArticle: loading status is visible, editable inputs are withheld,
    // Publish is disabled, and requestSubmit fires 0 PUTs.
    await expect(page.locator('[role="status"]')).toContainText("Loading article");
    await expect(page.locator('input[name="title"]')).toHaveCount(0);
    const publishButton = page.locator('button:has-text("Publish Article")');
    await expect(publishButton).toBeDisabled();
    await triggerArticleFormRequestSubmit(page);
    await flushFrames(page);
    expect(putCount).toBe(0);

    // Release GET 500 -> LoadFailed with sanitized role="alert", withheld inputs, and working Retry.
    releaseFirstGet.resolve();
    const alert = page.locator('[role="alert"]');
    await expect(alert).toBeVisible();
    await expect(alert).not.toContainText("RAW_INTERNAL_500_TOKEN_LEAK");
    await expect(alert).not.toContainText("<html>");
    await expect(page.locator('input[name="title"]')).toHaveCount(0);
    await expect(publishButton).toBeDisabled();

    // Even programmatic form.requestSubmit() must fire 0 PUTs in LoadFailed.
    await triggerArticleFormRequestSubmit(page);
    await flushFrames(page);
    expect(putCount).toBe(0);

    // Click Retry -> GET 200 populates fields, clears alert, enables Publish, and allows PUT.
    const retryButton = page.locator('button:has-text("Retry")');
    await expect(retryButton).toBeVisible();
    await retryButton.click();

    await expect.poll(() => getCount).toBe(2);
    await expect(alert).toHaveCount(0);
    await expect(page.locator('input[name="title"]')).toHaveValue(article.title);
    await expect(page.locator('input[name="description"]')).toHaveValue(article.description);
    await expect(page.locator('textarea[name="body"]')).toHaveValue(article.body);
    await expect(page.locator(".editor-page .tag-list .tag-pill")).toHaveCount(1);
    await expect(publishButton).toBeEnabled();

    const updatedTitle = `Updated After Retry ${uniqueSuffix()}`;
    await page.fill('input[name="title"]', updatedTitle);
    await Promise.all([
      page.waitForURL(new RegExp(`/article/`)),
      publishButton.click(),
    ]);
    expect(putCount).toBe(1);

    const newSlug = page.url().split("/article/")[1];
    const persisted = await getArticleApi(request, user.token, newSlug);
    expect(persisted.title).toBe(updatedTitle);
    expect(persisted.body).toBe(article.body);
  });

  test("GET 404 on /editor/:slug shows distinct role=alert error and blocks PUT completely", async ({
    page,
    request,
  }) => {
    const user = await registerUserApi(request, "t292get404");
    await signInBrowser(page, user);

    const missingSlug = `missing-article-${uniqueSuffix()}`;
    let putCount = 0;

    await page.route(`**/api/articles/${missingSlug}`, async (route) => {
      if (route.request().method() === "PUT") {
        putCount += 1;
      }
      await route.continue();
    });

    await page.goto(`/editor/${missingSlug}`, { waitUntil: "load" });

    const alert = page.locator('[role="alert"]');
    await expect(alert).toBeVisible();
    await expect(alert).toContainText(/not be found/i);
    await expect(page.locator('input[name="title"]')).toHaveCount(0);

    const publishButton = page.locator('button:has-text("Publish Article")');
    await expect(publishButton).toBeDisabled();

    // Programmatic submit must still fire 0 PUT requests.
    await triggerArticleFormRequestSubmit(page);
    await flushFrames(page);
    expect(putCount).toBe(0);
    await expect(page).toHaveURL(new RegExp(`/editor/${missingSlug}$`));
  });

  test("combined form.requestSubmit() and clicking Publish Article while POST is in flight sends at most 1 POST and recovers cleanly after error", async ({
    page,
    request,
  }) => {
    const user = await registerUserApi(request, "t292post");
    await signInBrowser(page, user);

    await page.goto("/editor", { waitUntil: "load" });
    await page.fill('input[name="title"]', `Single Post ${uniqueSuffix()}`);
    await page.fill('input[name="description"]', "Description for single post");
    await page.fill('textarea[name="body"]', "Body for single post");

    let postCount = 0;
    const firstPostStarted = deferred<void>();
    const releaseFirstPost = deferred<void>();

    await page.route("**/api/articles", async (route) => {
      if (route.request().method() === "POST") {
        postCount += 1;
        if (postCount === 1) {
          firstPostStarted.resolve();
          await releaseFirstPost.promise;
          await route.fulfill({
            status: 422,
            contentType: "application/json",
            body: JSON.stringify({ errors: { title: ["temporary failure"] } }),
          });
          return;
        }
      }
      await route.continue();
    });

    // Fire BOTH form.requestSubmit() AND button.click() in the same turn.
    await page.evaluate(() => {
      const titleInput = document.querySelector<HTMLInputElement>('input[name="title"]');
      const publishBtn = Array.from(document.querySelectorAll("button")).find((btn) =>
        btn.textContent?.includes("Publish Article"),
      );
      titleInput?.form?.requestSubmit();
      publishBtn?.click();
      titleInput?.form?.requestSubmit();
    });

    await firstPostStarted.promise;
    const publishButton = page.locator('button:has-text("Publish Article")');
    await expect(publishButton).toBeDisabled();

    // Another requestSubmit while in flight must also be ignored.
    await triggerArticleFormRequestSubmit(page);
    await flushFrames(page);
    expect(postCount).toBe(1);

    // Release 422 error -> SubmitPhase resets to SubmitIdle, error renders, button re-enables.
    releaseFirstPost.resolve();
    await expect(page.locator(".error-messages")).toContainText("temporary failure");
    await expect(publishButton).toBeEnabled();

    // Second submit succeeds cleanly with real backend.
    await Promise.all([
      page.waitForURL(/\/article\/.+/),
      publishButton.click(),
    ]);
    expect(postCount).toBe(2);
  });

  test("combined form.requestSubmit() and clicking Publish Article while PUT is in flight sends at most 1 PUT", async ({
    page,
    request,
  }) => {
    const user = await registerUserApi(request, "t292put");
    const article = await createArticleApi(request, user.token, {
      title: `Single Put ${uniqueSuffix()}`,
      description: "Initial put description",
      body: "Initial put body",
      tagList: ["put-tag"],
    });

    await signInBrowser(page, user);
    await page.goto(`/editor/${article.slug}`, { waitUntil: "load" });
    await expect(page.locator('input[name="title"]')).toHaveValue(article.title);
    const publishButton = page.locator('button:has-text("Publish Article")');
    await expect(publishButton).toBeEnabled();

    let putCount = 0;
    const putStarted = deferred<void>();
    const releasePut = deferred<void>();

    await page.route(`**/api/articles/${article.slug}`, async (route) => {
      if (route.request().method() === "PUT") {
        putCount += 1;
        putStarted.resolve();
        await releasePut.promise;
      }
      await route.continue();
    });

    await page.fill('textarea[name="body"]', "Updated body sent once");

    // Fire BOTH click and requestSubmit simultaneously.
    await page.evaluate(() => {
      const titleInput = document.querySelector<HTMLInputElement>('input[name="title"]');
      const publishBtn = Array.from(document.querySelectorAll("button")).find((btn) =>
        btn.textContent?.includes("Publish Article"),
      );
      publishBtn?.click();
      titleInput?.form?.requestSubmit();
    });

    await putStarted.promise;
    await expect(publishButton).toBeDisabled();
    await triggerArticleFormRequestSubmit(page);
    await flushFrames(page);
    expect(putCount).toBe(1);

    const navPromise = page.waitForURL(new RegExp(`/article/${article.slug}$`));
    releasePut.resolve();
    await navPromise;
    expect(putCount).toBe(1);

    const persisted = await getArticleApi(request, user.token, article.slug);
    expect(persisted.body).toBe("Updated body sent once");
  });

  test("visiting /editor/ canonicalizes URL to /editor without GET /api/articles and creates article cleanly", async ({
    page,
    request,
  }) => {
    const user = await registerUserApi(request, "t292canon");
    await signInBrowser(page, user);

    const articleGets: string[] = [];
    let postCount = 0;
    await page.route("**/api/articles**", async (route) => {
      const req = route.request();
      if (req.method() === "GET") {
        articleGets.push(req.url());
      } else if (req.method() === "POST") {
        postCount += 1;
      }
      await route.continue();
    });

    await page.goto("/editor/", { waitUntil: "load" });
    await expect(page).toHaveURL(/\/editor$/);
    await expect(page.locator('[role="alert"]')).toHaveCount(0);
    await expect(page.locator('button:has-text("Publish Article")')).toBeEnabled();
    expect(articleGets).toEqual([]);

    const title = `Canonical Editor Article ${uniqueSuffix()}`;
    await page.fill('input[name="title"]', title);
    await page.fill('input[name="description"]', "Canonical description");
    await page.fill('textarea[name="body"]', "Canonical markdown body");
    expect(articleGets).toEqual([]);

    await Promise.all([
      page.waitForURL(/\/article\/.+/),
      page.click('button:has-text("Publish Article")'),
    ]);
    expect(postCount).toBe(1);
    const createdSlug = page.url().split("/article/")[1];
    expect(articleGets.every((u) => u.endsWith(`/api/articles/${createdSlug}`))).toBe(true);
  });

  test("pressing Enter in input[name=tags] adds tags without submitting the article", async ({
    page,
    request,
  }) => {
    const user = await registerUserApi(request, "t292tags");
    await signInBrowser(page, user);

    const postedBodies: Array<{ article?: { tagList?: string[] } }> = [];
    await page.route("**/api/articles", async (route) => {
      if (route.request().method() === "POST") {
        postedBodies.push(route.request().postDataJSON());
      }
      await route.continue();
    });

    await page.goto("/editor", { waitUntil: "load" });
    await page.fill('input[name="title"]', `Tag Enter Article ${uniqueSuffix()}`);
    await page.fill('input[name="description"]', "Tag enter description");
    await page.fill('textarea[name="body"]', "Tag enter body");

    const tagInput = page.locator('input[name="tags"]');
    await tagInput.fill("flick");
    await tagInput.press("Enter");
    await expect(tagInput).toHaveValue("");

    await tagInput.fill("void-submit");
    await tagInput.press("Enter");
    await expect(tagInput).toHaveValue("");

    await flushFrames(page);
    expect(postedBodies).toHaveLength(0);
    await expect(page).toHaveURL(/\/editor$/);

    const pills = page.locator(".editor-page .tag-list .tag-pill");
    await expect(pills).toHaveCount(2);
    await expect(pills.nth(0)).toContainText("flick");
    await expect(pills.nth(1)).toContainText("void-submit");

    // Publishing afterward sends a single POST carrying both tags.
    await Promise.all([
      page.waitForURL(/\/article\/.+/),
      page.click('button:has-text("Publish Article")'),
    ]);
    expect(postedBodies).toHaveLength(1);
    expect(postedBodies[0]?.article?.tagList).toEqual(["flick", "void-submit"]);
  });
});
