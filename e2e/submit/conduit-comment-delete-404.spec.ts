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
        tagList: ["comment-delete-404"],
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

test.describe("Issue #277: Comment delete 404 classification and per-ID pending guard", () => {
  test("double-click while DELETE is in flight disables only that card, sends one DELETE, keeps other cards and form usable, and removes card cleanly", async ({
    page,
    request,
  }) => {
    const user = await registerUserApi(request, "t277dbl");
    const slug = await createArticleApi(request, user.token, "Issue 277 Double Click Delete");
    const idA = await postCommentApi(request, user.token, slug, "Comment A delayed delete");
    await postCommentApi(request, user.token, slug, "Comment B independent delete");

    const deleteASeen = deferred<void>();
    const releaseDeleteA = deferred<void>();
    let deleteACount = 0;

    await page.route(`**/api/articles/${slug}/comments/${idA}`, async (route) => {
      if (route.request().method() === "DELETE") {
        deleteACount += 1;
        deleteASeen.resolve();
        await releaseDeleteA.promise;
      }
      await route.continue();
    });

    await signInBrowser(page, user);
    await openArticle(page, slug);

    const cardA = page.locator(".card:not(.comment-form)", {
      hasText: "Comment A delayed delete",
    });
    const cardB = page.locator(".card:not(.comment-form)", {
      hasText: "Comment B independent delete",
    });
    await expect(cardA).toBeVisible();
    await expect(cardB).toBeVisible();

    const deleteBtnA = cardA.locator(".mod-options button");
    const deleteBtnB = cardB.locator(".mod-options button");
    const textarea = page.locator('textarea[name="comment"]');
    const submitBtn = page.getByRole("button", { name: "Post Comment" });

    // Start DELETE on Comment A and hold it in flight.
    await deleteBtnA.click();
    await deleteASeen.promise;

    await expect(deleteBtnA).toBeDisabled();
    // Programmatic duplicate click while in flight must be ignored (at most 1 DELETE).
    await deleteBtnA.evaluate((el) =>
      el.dispatchEvent(new MouseEvent("click", { bubbles: true })),
    );
    expect(deleteACount).toBe(1);

    // Other comment cards and the comment form remain completely usable while A is pending.
    await expect(deleteBtnB).toBeEnabled();
    await expect(textarea).toBeEnabled();
    await expect(submitBtn).toBeEnabled();

    await textarea.fill("Comment C posted during delete");
    await submitBtn.click();
    const cardC = page.locator(".card:not(.comment-form)", {
      hasText: "Comment C posted during delete",
    });
    await expect(cardC).toBeVisible();

    await deleteBtnB.click();
    await expect(cardB).toHaveCount(0);
    await expect(cardA).toBeVisible();
    await expect(deleteBtnA).toBeDisabled();

    // Release Comment A's real 204 response -> card A removed cleanly with zero error banner.
    releaseDeleteA.resolve();
    await expect(cardA).toHaveCount(0);
    await expect(cardC).toBeVisible();
    await expect(page.locator('[data-void-role="delete-error"]')).toHaveCount(0);
    expect(deleteACount).toBe(1);

    // Independent server oracle confirms only Comment C remains persisted.
    const apiResp = await request.get(`${BASE_URL}/api/articles/${slug}/comments`);
    expect(apiResp.status()).toBe(200);
    const apiBody = await apiResp.json();
    expect(apiBody.comments).toHaveLength(1);
    expect(apiBody.comments[0].body).toBe("Comment C posted during delete");
  });

  test("stale card receiving server 404 comment not found removes card without Article not found banner or extra GET", async ({
    page,
    request,
  }) => {
    const user = await registerUserApi(request, "t277stale");
    const slug = await createArticleApi(request, user.token, "Issue 277 Stale Comment Card");
    const staleId = await postCommentApi(request, user.token, slug, "Stale comment deleted elsewhere");
    await postCommentApi(request, user.token, slug, "Remaining comment stays visible");

    await signInBrowser(page, user);
    await openArticle(page, slug);

    const staleCard = page.locator(".card:not(.comment-form)", {
      hasText: "Stale comment deleted elsewhere",
    });
    const remainingCard = page.locator(".card:not(.comment-form)", {
      hasText: "Remaining comment stays visible",
    });
    await expect(staleCard).toBeVisible();
    await expect(remainingCard).toBeVisible();

    // Delete the comment out-of-band via API (simulating another tab/session).
    const outOfBandDelete = await request.delete(
      `${BASE_URL}/api/articles/${slug}/comments/${staleId}`,
      { headers: { Authorization: `Token ${user.token}` } },
    );
    expect(outOfBandDelete.status()).toBe(204);

    let getCountAfterDelete = 0;
    let observedDeleteStatus: number | null = null;
    let observedDeleteBody: { errors?: Record<string, string[]> } | null = null;

    await page.route(`**/api/articles/${slug}/comments`, async (route) => {
      if (route.request().method() === "GET") {
        getCountAfterDelete += 1;
      }
      await route.continue();
    });
    await page.route(`**/api/articles/${slug}/comments/${staleId}`, async (route) => {
      if (route.request().method() === "DELETE") {
        const real = await route.fetch();
        observedDeleteStatus = real.status();
        const text = await real.text();
        observedDeleteBody = JSON.parse(text);
        await route.fulfill({
          status: real.status(),
          contentType: "application/json",
          body: text,
        });
        return;
      }
      await route.continue();
    });

    await staleCard.locator(".mod-options button").click();

    await expect(staleCard).toHaveCount(0);
    await expect(remainingCard).toBeVisible();
    await expect(page.locator('[data-void-role="delete-error"]')).toHaveCount(0);
    await expect(page.locator("body")).not.toContainText("Article not found.");
    expect(observedDeleteStatus).toBe(404);
    expect(observedDeleteBody).toEqual({ errors: { comment: ["not found"] } });
    expect(getCountAfterDelete).toBe(0);
  });

  test("article-level 404 keeps comment card visible, shows Article not found banner, and re-enables delete button", async ({
    page,
    request,
  }) => {
    const user = await registerUserApi(request, "t277art404");
    const slug = await createArticleApi(request, user.token, "Issue 277 Article Deleted Out Of Band");
    const commentId = await postCommentApi(
      request,
      user.token,
      slug,
      "Comment whose parent article was deleted",
    );

    await signInBrowser(page, user);
    await openArticle(page, slug);

    const card = page.locator(".card:not(.comment-form)", {
      hasText: "Comment whose parent article was deleted",
    });
    await expect(card).toBeVisible();

    // Delete the parent article out-of-band so the real server returns 404 {"errors":{"article":["not found"]}}.
    const deleteArticleResp = await request.delete(`${BASE_URL}/api/articles/${slug}`, {
      headers: { Authorization: `Token ${user.token}` },
    });
    expect(deleteArticleResp.status()).toBe(204);

    let observedDeleteStatus: number | null = null;
    let observedDeleteBody: { errors?: Record<string, string[]> } | null = null;

    await page.route(`**/api/articles/${slug}/comments/${commentId}`, async (route) => {
      if (route.request().method() === "DELETE") {
        const real = await route.fetch();
        observedDeleteStatus = real.status();
        const text = await real.text();
        observedDeleteBody = JSON.parse(text);
        await route.fulfill({
          status: real.status(),
          contentType: "application/json",
          body: text,
        });
        return;
      }
      await route.continue();
    });

    const deleteBtn = card.locator(".mod-options button");
    await deleteBtn.click();

    const errorBanner = page.locator('[data-void-role="delete-error"]');
    await expect(errorBanner).toBeVisible();
    await expect(errorBanner).toContainText("Article not found.");
    await expect(card).toBeVisible();
    await expect(deleteBtn).toBeEnabled();
    expect(observedDeleteStatus).toBe(404);
    expect(observedDeleteBody).toEqual({ errors: { article: ["not found"] } });
  });
});
