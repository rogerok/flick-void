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
        tagList: ["cold-comment-retry"],
      },
    },
  });
  expect(resp.status()).toBe(201);
  const body = await resp.json();
  return body.article.slug as string;
}

async function postCommentApi(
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

async function signInBrowser(page: Page, user: CreatedUser): Promise<void> {
  await page.goto("/login", { waitUntil: "load" });
  await page.fill('input[name="email"]', user.email);
  await page.fill('input[name="password"]', user.password);
  await page.click('button[type="submit"]');
  await expect(page.locator(`nav a[href="/profile/${user.username}"]`)).toBeVisible();
}

async function openArticle(page: Page, slug: string): Promise<void> {
  await page.goto(`/article/${slug}`, { waitUntil: "load" });
  await expect(page.locator('textarea[placeholder="Write a comment..."]')).toBeVisible();
}

test.describe("Issue #246: Cold comment thread retry after confirmed post", () => {
  test("confirmed 201 on cold thread across stale GET + 503 preserves confirmation and new draft, retries GET-only via keyboard, and loads saved ID once plus foreign comment", async ({
    page,
    request,
  }) => {
    const userA = await registerUserApi(request, "t246a");
    const userB = await registerUserApi(request, "t246b");
    const slug = await createArticleApi(request, userA.token, "Issue 246 Cold Comment Retry");

    const initialGetSeen = deferred<void>();
    const releaseInitialGet = deferred<void>();
    const freshGetFailed = deferred<void>();
    const retryGetSeen = deferred<void>();
    const releaseRetryGet = deferred<void>();

    let getCount = 0;
    let postCount = 0;

    await page.route(`**/api/articles/${slug}/comments`, async (route) => {
      const method = route.request().method();
      if (method === "POST") {
        postCount += 1;
        await route.continue();
        return;
      }
      if (method === "GET") {
        getCount += 1;
        if (getCount === 1) {
          initialGetSeen.resolve();
          await releaseInitialGet.promise;
          await route.fulfill({
            status: 200,
            contentType: "application/json",
            body: JSON.stringify({ comments: [] }),
          });
          return;
        }
        if (getCount === 2) {
          await route.fulfill({
            status: 503,
            contentType: "application/json",
            body: "",
          });
          freshGetFailed.resolve();
          return;
        }
        if (getCount === 3) {
          retryGetSeen.resolve();
          await releaseRetryGet.promise;
          await route.continue();
          return;
        }
      }
      await route.continue();
    });

    await signInBrowser(page, userA);
    await openArticle(page, slug);
    await initialGetSeen.promise;

    // Another author posts while userA's initial GET is still in flight.
    const foreignId = await postCommentApi(
      request,
      userB.token,
      slug,
      "Other author concurrent comment",
    );

    const textarea = page.locator('textarea[name="comment"]');
    const submitBtn = page.getByRole("button", { name: "Post Comment" });
    const readError = page.locator('[data-void-role="read-error"]');
    const coldLoading = page.locator('[data-void-role="cold-commit-loading"]');
    const retryBtn = page.getByRole("button", { name: "Retry loading comments" });

    // Step 2: Receive complete 201 while initial GET is still pending (Cold thread).
    await textarea.fill("Saved on cold thread");
    await submitBtn.click();

    await expect(page.locator(".comment-form")).toHaveAttribute("data-void-status", "idle");
    await expect(textarea).toHaveValue("");
    expect(postCount).toBe(1);
    // Cold thread must NOT treat the single returned comment as a complete Warm snapshot.
    await expect(page.locator(".card:not(.comment-form)")).toHaveCount(0);
    await expect(coldLoading).toHaveText("Your comment was saved. Loading comments...");

    // Step 3: Deliver earlier empty GET (v1 superseded), then fail required fresh GET (v2) with 503.
    releaseInitialGet.resolve();
    await freshGetFailed.promise;

    await expect(readError).toBeVisible();
    await expect(readError).toHaveAttribute("role", "alert");
    await expect(readError).toHaveText(
      "Your comment was saved, but the comment list could not be loaded: Server error (503).",
    );
    await expect(readError).not.toContainText(
      /write outcome|unconfirmed|verify whether|Could not verify|draft was preserved/i,
    );
    await expect(page.locator(".card:not(.comment-form)")).toHaveCount(0);
    await expect(retryBtn).toBeVisible();
    await expect(retryBtn).toHaveAttribute("type", "button");
    await expect(retryBtn).toHaveAttribute("aria-label", "Retry loading comments");
    await expect(page.getByRole("button", { name: "Retry check" })).toHaveCount(0);
    expect(getCount).toBe(2);
    expect(postCount).toBe(1);

    // Type a new draft and activate list-level retry via keyboard.
    await textarea.fill("Follow-up draft kept across retry");
    await retryBtn.focus();
    await page.keyboard.press("Enter");
    await retryGetSeen.promise;

    // While retry GET is in flight: retry button is hidden, confirmation stays visible, draft is untouched, 0 POSTs.
    await expect(retryBtn).toHaveCount(0);
    await expect(coldLoading).toHaveText("Your comment was saved. Loading comments...");
    await expect(textarea).toHaveValue("Follow-up draft kept across retry");
    expect(getCount).toBe(3);
    expect(postCount).toBe(1);

    // Release retry GET -> Warm list with saved comment once + other author's comment, draft preserved.
    releaseRetryGet.resolve();
    await expect(readError).toHaveCount(0);
    await expect(coldLoading).toHaveCount(0);
    await expect(retryBtn).toHaveCount(0);
    await expect(page.locator(".card:not(.comment-form)")).toHaveCount(2);
    await expect(
      page.locator('.card:not(.comment-form) .card-block:has-text("Saved on cold thread")'),
    ).toHaveCount(1);
    await expect(
      page.locator(
        '.card:not(.comment-form) .card-block:has-text("Other author concurrent comment")',
      ),
    ).toHaveCount(1);
    await expect(textarea).toHaveValue("Follow-up draft kept across retry");
    expect(getCount).toBe(3);
    expect(postCount).toBe(1);

    // Independent server oracle confirms exact two persisted comments with distinct IDs.
    const apiResp = await request.get(`${BASE_URL}/api/articles/${slug}/comments`);
    expect(apiResp.status()).toBe(200);
    const apiBody = await apiResp.json();
    expect(apiBody.comments).toHaveLength(2);
    const ids = apiBody.comments.map((c: { id: number }) => c.id);
    expect(new Set(ids).size).toBe(2);
    expect(ids).toContain(foreignId);
  });

  test("T08 CommittedWithoutPayload on cold thread suppresses duplicate list-level retry alongside Retry check", async ({
    page,
    request,
  }) => {
    const user = await registerUserApi(request, "t246nodup");
    const slug = await createArticleApi(request, user.token, "Issue 246 No Duplicate Retry");

    const initialGetSeen = deferred<void>();
    const releaseInitialGet = deferred<void>();
    let getCount = 0;
    let postCount = 0;

    await page.route(`**/api/articles/${slug}/comments`, async (route) => {
      const method = route.request().method();
      if (method === "POST") {
        postCount += 1;
        const real = await route.fetch();
        expect(real.status()).toBe(201);
        await route.fulfill({ status: 201, contentType: "application/json", body: "" });
        return;
      }
      if (method === "GET") {
        getCount += 1;
        if (getCount === 1) {
          initialGetSeen.resolve();
          await releaseInitialGet.promise;
          await route.fulfill({
            status: 200,
            contentType: "application/json",
            body: JSON.stringify({ comments: [] }),
          });
          return;
        }
        if (getCount === 2) {
          await route.fulfill({ status: 503, contentType: "application/json", body: "" });
          return;
        }
      }
      await route.continue();
    });

    await signInBrowser(page, user);
    await openArticle(page, slug);
    await initialGetSeen.promise;

    await page.locator('textarea[name="comment"]').fill("No body cold submit");
    await page.getByRole("button", { name: "Post Comment" }).click();
    await expect(page.locator(".comment-form")).toHaveAttribute(
      "data-void-status",
      "refreshing-committed",
    );

    releaseInitialGet.resolve();

    await expect(page.getByRole("button", { name: "Retry check" })).toBeVisible();
    await expect(page.locator('[data-void-action="retry-thread-load"]')).toHaveCount(0);
    await expect(page.getByRole("button", { name: "Retry loading comments" })).toHaveCount(0);
    expect(postCount).toBe(1);
    expect(getCount).toBe(2);
  });

  test("navigating to another article clears cold-commit retry state and ignores late replies", async ({
    page,
    request,
  }) => {
    const userA = await registerUserApi(request, "t246navA");
    const userB = await registerUserApi(request, "t246navB");
    const slugA = await createArticleApi(request, userA.token, "Issue 246 Scope Article A");
    const slugB = await createArticleApi(request, userA.token, "Issue 246 Scope Article B");
    await postCommentApi(request, userB.token, slugB, "Article B clean comment");

    const initialGetASeen = deferred<void>();
    const releaseInitialGetA = deferred<void>();
    const retryGetASeen = deferred<void>();
    const releaseRetryGetA = deferred<void>();
    const retryGetASettled = deferred<void>();
    let getACount = 0;

    await page.route(`**/api/articles/${slugA}/comments`, async (route) => {
      if (route.request().method() === "GET") {
        getACount += 1;
        if (getACount === 1) {
          initialGetASeen.resolve();
          await releaseInitialGetA.promise;
          await route.fulfill({
            status: 200,
            contentType: "application/json",
            body: JSON.stringify({ comments: [] }),
          });
          return;
        }
        if (getACount === 2) {
          await route.fulfill({ status: 503, contentType: "application/json", body: "" });
          return;
        }
        if (getACount === 3) {
          retryGetASeen.resolve();
          await releaseRetryGetA.promise;
          try {
            await route.continue();
          } catch {
            // Request may already be aborted by panel unmount on navigation.
          } finally {
            retryGetASettled.resolve();
          }
          return;
        }
      }
      await route.continue();
    });

    await signInBrowser(page, userA);
    await openArticle(page, slugA);
    await initialGetASeen.promise;

    await page.locator('textarea[name="comment"]').fill("Article A cold comment");
    await page.getByRole("button", { name: "Post Comment" }).click();
    await expect(page.locator(".comment-form")).toHaveAttribute("data-void-status", "idle");

    releaseInitialGetA.resolve();
    const retryBtn = page.getByRole("button", { name: "Retry loading comments" });
    await expect(retryBtn).toBeVisible();

    // Start retry GET for Article A and hold it in flight, then navigate client-side to Article B.
    await retryBtn.click();
    await retryGetASeen.promise;

    await page.click("a.navbar-brand");
    await expect(page.locator(`.preview-link[href="/article/${slugB}"]`)).toBeVisible();
    await page.click(`.preview-link[href="/article/${slugB}"]`);
    await expect(page).toHaveURL(`/article/${slugB}`);

    await expect(
      page.locator('.card:not(.comment-form) .card-block:has-text("Article B clean comment")'),
    ).toBeVisible();
    await expect(page.locator('[data-void-role="read-error"]')).toHaveCount(0);
    await expect(page.locator('[data-void-role="cold-commit-loading"]')).toHaveCount(0);
    await expect(page.locator('[data-void-action="retry-thread-load"]')).toHaveCount(0);

    // Release delayed Article A retry GET and wait for it to settle: Article B must remain clean.
    releaseRetryGetA.resolve();
    await retryGetASettled.promise;
    await page.evaluate(() => new Promise<void>((resolve) => requestAnimationFrame(() => resolve())));

    await expect(page.locator(".card:not(.comment-form)")).toHaveCount(1);
    await expect(
      page.locator('.card:not(.comment-form) .card-block:has-text("Article B clean comment")'),
    ).toBeVisible();
    await expect(
      page.locator('.card:not(.comment-form) .card-block:has-text("Article A cold comment")'),
    ).toHaveCount(0);
    await expect(page.locator('[data-void-role="read-error"]')).toHaveCount(0);
  });
});
