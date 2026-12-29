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

async function openEditorViaArticlePage(page: Page, slug: string): Promise<void> {
  await page.goto(`/article/${slug}`, { waitUntil: "load" });
  const editLink = page.locator(`a[href="/editor/${slug}"]`).first();
  await expect(editLink).toBeVisible();
  await editLink.click();
  await expect(page).toHaveURL(new RegExp(`/editor/${slug}$`));
}

async function expectEditorValues(
  page: Page,
  expected: { title: string; description: string; body: string; tags: string[] },
): Promise<void> {
  await expect(page.locator('input[name="title"]')).toHaveValue(expected.title);
  await expect(page.locator('input[name="description"]')).toHaveValue(expected.description);
  await expect(page.locator('textarea[name="body"]')).toHaveValue(expected.body);
  const pills = page.locator(".editor-page .tag-list .tag-pill");
  await expect(pills).toHaveCount(expected.tags.length);
  for (let i = 0; i < expected.tags.length; i += 1) {
    await expect(pills.nth(i)).toContainText(expected.tags[i]);
  }
}

async function markSpaDocument(page: Page, marker: string): Promise<void> {
  await page.evaluate((value) => {
    (window as unknown as Record<string, string>).__editorIsolationMarker = value;
  }, marker);
}

async function readSpaDocumentMarker(page: Page): Promise<string | undefined> {
  return page.evaluate(
    () => (window as unknown as Record<string, string | undefined>).__editorIsolationMarker,
  );
}

test.describe("Issue #290: Editor.page isolation by (Session.epoch, slug)", () => {
  test("navigating /editor/article-a -> New Article (/editor) clears title, description, body, pending tag input, and tags", async ({
    page,
    request,
  }) => {
    const user = await registerUserApi(request, "t290clear");
    const articleA = await createArticleApi(request, user.token, {
      title: `Article A Title ${uniqueSuffix()}`,
      description: "Article A description text",
      body: "Article A markdown body content",
      tagList: ["alpha-tag", "beta-tag"],
    });

    await signInBrowser(page, user);
    await openEditorViaArticlePage(page, articleA.slug);
    await expectEditorValues(page, {
      title: articleA.title,
      description: articleA.description,
      body: articleA.body,
      tags: articleA.tagList,
    });

    // Also type into the unsaved tag input to ensure it resets on remount.
    await page.fill('input[name="tags"]', "pending-tag");
    await expect(page.locator('input[name="tags"]')).toHaveValue("pending-tag");

    await markSpaDocument(page, "clear-check");
    await page.click('nav a[href="/editor"]');
    await expect(page).toHaveURL(/\/editor$/);
    expect(await readSpaDocumentMarker(page)).toBe("clear-check");

    await expectEditorValues(page, {
      title: "",
      description: "",
      body: "",
      tags: [],
    });
    await expect(page.locator('input[name="tags"]')).toHaveValue("");
  });

  test("editing /editor and pressing Back to /editor/article-b re-fetches article-b and never overwrites it with the unrelated draft", async ({
    page,
    request,
  }) => {
    const user = await registerUserApi(request, "t290back");
    const articleB = await createArticleApi(request, user.token, {
      title: `Article B Real Title ${uniqueSuffix()}`,
      description: "Article B real description",
      body: "Article B real markdown body",
      tagList: ["bravo-tag", "delta-tag"],
    });

    let getBCount = 0;
    const putPayloads: Array<{ article?: { title?: string; description?: string; body?: string; tagList?: string[] } }> = [];

    await signInBrowser(page, user);
    await page.goto(`/article/${articleB.slug}`, { waitUntil: "load" });
    const editLink = page.locator(`a[href="/editor/${articleB.slug}"]`).first();
    await expect(editLink).toBeVisible();

    await page.route(`**/api/articles/${articleB.slug}`, async (route) => {
      const method = route.request().method();
      if (method === "GET") {
        getBCount += 1;
      } else if (method === "PUT") {
        putPayloads.push(route.request().postDataJSON());
      }
      await route.continue();
    });

    await editLink.click();
    await expect(page).toHaveURL(new RegExp(`/editor/${articleB.slug}$`));
    await expectEditorValues(page, {
      title: articleB.title,
      description: articleB.description,
      body: articleB.body,
      tags: articleB.tagList,
    });
    expect(getBCount).toBe(1);

    await markSpaDocument(page, "back-check");

    // Switch to create mode (/editor) and enter an unrelated draft.
    await page.click('nav a[href="/editor"]');
    await expect(page).toHaveURL(/\/editor$/);
    await expectEditorValues(page, { title: "", description: "", body: "", tags: [] });

    await page.fill('input[name="title"]', "User Draft For New");
    await page.fill('input[name="description"]', "Unrelated new article description");
    await page.fill('textarea[name="body"]', "Unrelated new article body");
    await page.fill('input[name="tags"]', "draft-only-tag");
    await page.locator('input[name="tags"]').press("Enter");
    await expect(page.locator(".editor-page .tag-list .tag-pill")).toHaveCount(1);

    // Navigate Back to /editor/article-b in-place (no full reload).
    await page.goBack();
    await expect(page).toHaveURL(new RegExp(`/editor/${articleB.slug}$`));
    expect(await readSpaDocumentMarker(page)).toBe("back-check");

    // Fresh GET /api/articles/article-b must run and restore Article B's fields.
    await expect.poll(() => getBCount).toBe(2);
    await expectEditorValues(page, {
      title: articleB.title,
      description: articleB.description,
      body: articleB.body,
      tags: articleB.tagList,
    });

    // Clicking Publish must submit Article B's own data, never "User Draft For New".
    await page.click('button:has-text("Publish Article")');
    await expect(page).toHaveURL(new RegExp(`/article/${articleB.slug}$`));
    expect(putPayloads.length).toBe(1);
    expect(putPayloads[0]?.article?.title).toBe(articleB.title);
    expect(putPayloads[0]?.article?.title).not.toBe("User Draft For New");

    const persisted = await getArticleApi(request, user.token, articleB.slug);
    expect(persisted.title).toBe(articleB.title);
    expect(persisted.description).toBe(articleB.description);
    expect(persisted.body).toBe(articleB.body);
    expect(persisted.tagList).toEqual(articleB.tagList);
  });

  test("switching /editor/article-a -> /editor/article-b while GET article-a is delayed does not let late response overwrite article-b (VOID-10)", async ({
    page,
    request,
  }) => {
    const user = await registerUserApi(request, "t290race");
    const articleA = await createArticleApi(request, user.token, {
      title: `Delayed Article A ${uniqueSuffix()}`,
      description: "Delayed A description",
      body: "Delayed A body",
      tagList: ["stale-a"],
    });
    const articleB = await createArticleApi(request, user.token, {
      title: `Target Article B ${uniqueSuffix()}`,
      description: "Target B description",
      body: "Target B body",
      tagList: ["fresh-b"],
    });

    await signInBrowser(page, user);

    // Seed SPA history: /editor/article-b -> / -> /article/article-a -> /editor/article-a
    // so history.go(-3) jumps directly from /editor/article-a to /editor/article-b in one popstate.
    await openEditorViaArticlePage(page, articleB.slug);
    await expectEditorValues(page, {
      title: articleB.title,
      description: articleB.description,
      body: articleB.body,
      tags: articleB.tagList,
    });

    await page.click('nav a.navbar-brand');
    await expect(page).toHaveURL(/\/$/);
    const articleALink = page.locator(`a.preview-link[href="/article/${articleA.slug}"]`).first();
    await expect(articleALink).toBeVisible();
    await articleALink.click();
    await expect(page).toHaveURL(new RegExp(`/article/${articleA.slug}$`));

    const articleAGetStarted = deferred<void>();
    const releaseArticleAGet = deferred<void>();
    const articleAGetSettled = deferred<void>();
    let articleAGetCount = 0;

    await page.route(`**/api/articles/${articleA.slug}`, async (route) => {
      if (route.request().method() === "GET") {
        articleAGetCount += 1;
        articleAGetStarted.resolve();
        await releaseArticleAGet.promise;
        try {
          await route.continue();
        } finally {
          articleAGetSettled.resolve();
        }
        return;
      }
      await route.continue();
    });

    let articleBReloads = 0;
    await page.route(`**/api/articles/${articleB.slug}`, async (route) => {
      if (route.request().method() === "GET") {
        articleBReloads += 1;
      }
      await route.continue();
    });

    await markSpaDocument(page, "race-check");

    // Open /editor/article-a while its GET is paused in flight.
    await page.locator(`a[href="/editor/${articleA.slug}"]`).first().click();
    await expect(page).toHaveURL(new RegExp(`/editor/${articleA.slug}$`));
    await articleAGetStarted.promise;
    expect(articleAGetCount).toBe(1);

    // Jump directly to /editor/article-b while GET /api/articles/article-a is still pending.
    await page.evaluate(() => window.history.go(-3));
    await expect(page).toHaveURL(new RegExp(`/editor/${articleB.slug}$`));
    expect(await readSpaDocumentMarker(page)).toBe("race-check");

    await expect.poll(() => articleBReloads).toBe(1);
    await expectEditorValues(page, {
      title: articleB.title,
      description: articleB.description,
      body: articleB.body,
      tags: articleB.tagList,
    });

    // Release delayed GET /api/articles/article-a and flush browser frames/microtasks.
    releaseArticleAGet.resolve();
    await articleAGetSettled.promise;
    await page.evaluate(
      () =>
        new Promise<void>((resolve) =>
          requestAnimationFrame(() => requestAnimationFrame(() => resolve())),
        ),
    );

    // Article B's form fields must remain untouched by the late article-a response.
    await expectEditorValues(page, {
      title: articleB.title,
      description: articleB.description,
      body: articleB.body,
      tags: articleB.tagList,
    });
  });

  test("switching Session.epoch while on /editor clears the previous user's unsaved draft", async ({
    page,
    request,
  }) => {
    const userA = await registerUserApi(request, "t290usrA");
    const userB = await registerUserApi(request, "t290usrB");

    await signInBrowser(page, userA);
    await page.click('nav a[href="/editor"]');
    await expect(page).toHaveURL(/\/editor$/);

    await page.fill('input[name="title"]', "User A Private Draft");
    await page.fill('input[name="description"]', "Private description");
    await page.fill('textarea[name="body"]', "Private body");
    await page.fill('input[name="tags"]', "private-a");
    await page.locator('input[name="tags"]').press("Enter");
    await expectEditorValues(page, {
      title: "User A Private Draft",
      description: "Private description",
      body: "Private body",
      tags: ["private-a"],
    });

    await markSpaDocument(page, "session-switch-check");

    // Simulate another tab updating jwtToken to userB while staying on /editor.
    await page.evaluate(
      ({ oldToken, newToken }) => {
        window.localStorage.setItem("jwtToken", newToken);
        window.dispatchEvent(
          new StorageEvent("storage", {
            key: "jwtToken",
            oldValue: oldToken,
            newValue: newToken,
            storageArea: window.localStorage,
          }),
        );
      },
      { oldToken: userA.token, newToken: userB.token },
    );

    await expect(page.locator(`nav a[href="/profile/${userB.username}"]`)).toBeVisible();
    await expect(page).toHaveURL(/\/editor$/);
    expect(await readSpaDocumentMarker(page)).toBe("session-switch-check");

    await expectEditorValues(page, {
      title: "",
      description: "",
      body: "",
      tags: [],
    });
    await expect(page.locator('input[name="tags"]')).toHaveValue("");
  });

  test("late publish PUT settlement after navigating away and returning to the same /editor/:slug in the same session epoch does not hijack the new instance (VOID-10)", async ({
    page,
    request,
  }) => {
    const user = await registerUserApi(request, "t290ret");
    const articleA = await createArticleApi(request, user.token, {
      title: `Return Visit Article ${uniqueSuffix()}`,
      description: "Return visit description",
      body: "Return visit body",
      tagList: ["return-a"],
    });

    const putStarted = deferred<void>();
    const releasePut = deferred<void>();
    const putSettled = deferred<void>();
    let putCount = 0;

    await signInBrowser(page, user);
    await openEditorViaArticlePage(page, articleA.slug);
    await expectEditorValues(page, {
      title: articleA.title,
      description: articleA.description,
      body: articleA.body,
      tags: articleA.tagList,
    });

    await page.route(`**/api/articles/${articleA.slug}`, async (route) => {
      if (route.request().method() === "PUT") {
        putCount += 1;
        putStarted.resolve();
        await releasePut.promise;
        try {
          await route.fulfill({
            status: 422,
            contentType: "application/json",
            body: JSON.stringify({ errors: { title: ["stale mount 1 failure"] } }),
          });
        } finally {
          putSettled.resolve();
        }
        return;
      }
      await route.continue();
    });

    await markSpaDocument(page, "return-visit-check");

    // Mount 1: trigger Publish while PUT is paused in flight.
    await page.click('button:has-text("Publish Article")');
    await putStarted.promise;
    expect(putCount).toBe(1);

    // Navigate away and return to the exact same /editor/:slug within the same session epoch.
    await page.click('nav a.navbar-brand');
    await expect(page).toHaveURL(/\/$/);
    const articleLink = page.locator(`a.preview-link[href="/article/${articleA.slug}"]`).first();
    await expect(articleLink).toBeVisible();
    await articleLink.click();
    await expect(page).toHaveURL(new RegExp(`/article/${articleA.slug}$`));
    await page.locator(`a[href="/editor/${articleA.slug}"]`).first().click();
    await expect(page).toHaveURL(new RegExp(`/editor/${articleA.slug}$`));
    expect(await readSpaDocumentMarker(page)).toBe("return-visit-check");

    // Mount 2 loads cleanly and user edits the new instance's title.
    await expectEditorValues(page, {
      title: articleA.title,
      description: articleA.description,
      body: articleA.body,
      tags: articleA.tagList,
    });
    await page.fill('input[name="title"]', "Mount 2 Fresh Draft");

    // Release Mount 1's delayed PUT 422; Mount 2 must ignore the stale error and keep its draft.
    releasePut.resolve();
    await putSettled.promise;
    await page.evaluate(
      () =>
        new Promise<void>((resolve) =>
          requestAnimationFrame(() => requestAnimationFrame(() => resolve())),
        ),
    );

    await expect(page).toHaveURL(new RegExp(`/editor/${articleA.slug}$`));
    await expect(page.locator('input[name="title"]')).toHaveValue("Mount 2 Fresh Draft");
    await expect(page.locator(".error-messages")).toHaveCount(0);
  });
});
