import { test, expect, type APIRequestContext, type Page } from "@playwright/test";

const BASE_URL = process.env.BASE_URL ?? "http://127.0.0.1:8039";
const HARNESS_URL = process.env.HARNESS_URL ?? "http://127.0.0.1:8040";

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
        tagList: ["void-submit"],
      },
    },
  });
  expect(resp.status()).toBe(201);
  const body = await resp.json();
  return body.article.slug as string;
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

test.describe("Void.Submit end-to-end acceptance (T01–T11)", () => {
  test("T01: blank and whitespace drafts show Body error without POST; direct server POST returns 422", async ({
    page,
    request,
  }) => {
    const user = await registerUserApi(request, "t01");
    const slug = await createArticleApi(request, user.token, "T01 Validation Article");

    let postCount = 0;
    await page.route(`**/api/articles/${slug}/comments`, async (route) => {
      if (route.request().method() === "POST") postCount += 1;
      await route.continue();
    });

    await signInBrowser(page, user);
    await openArticle(page, slug);

    const textarea = page.locator('textarea[name="comment"]');
    const submitBtn = page.locator('button:has-text("Post Comment")');

    await submitBtn.click();
    await expect(page.locator('[data-void-role="field-error"]')).toContainText("can't be blank");
    await expect(textarea).toHaveAttribute("aria-invalid", "true");
    expect(postCount).toBe(0);

    await textarea.fill("   \t  ");
    await submitBtn.click();
    await expect(page.locator('[data-void-role="field-error"]')).toContainText("can't be blank");
    await expect(textarea).toHaveValue("   \t  ");
    expect(postCount).toBe(0);

    // Independent API check: invalid whitespace payload sent directly to real server yields 422.
    const rawResp = await request.post(`${BASE_URL}/api/articles/${slug}/comments`, {
      headers: { Authorization: `Token ${user.token}` },
      data: { comment: { body: "   " } },
    });
    expect(rawResp.status()).toBe(422);
    const errJson = await rawResp.json();
    expect(errJson.errors?.body).toContain("can't be blank");
  });

  test("T02 & T03: double submit locks input, sends single POST with Cyrillic text, persists in Postgres across reload", async ({
    page,
    request,
  }) => {
    const user = await registerUserApi(request, "t02");
    const slug = await createArticleApi(request, user.token, "T02 T03 Persistence Article");

    const releasePost = deferred<void>();
    const postSeen = deferred<void>();
    const observedPosts: Array<{ url: string; body: string | null }> = [];

    await page.route(`**/api/articles/${slug}/comments`, async (route) => {
      if (route.request().method() === "POST") {
        observedPosts.push({ url: route.request().url(), body: route.request().postData() });
        postSeen.resolve();
        await releasePost.promise;
        await route.continue();
      } else {
        await route.continue();
      }
    });

    await signInBrowser(page, user);
    await openArticle(page, slug);

    const textarea = page.locator('textarea[name="comment"]');
    const submitBtn = page.locator('button:has-text("Post Comment")');

    await textarea.fill("Первый");
    await submitBtn.click();
    await postSeen.promise;

    await expect(page.locator(".comment-form")).toHaveAttribute("data-void-status", "submitting");
    await expect(textarea).toBeDisabled();
    await expect(submitBtn).toBeDisabled();

    // Force a programmatic submit event while in flight to ensure no duplicate POST fires.
    await page.evaluate(() => {
      const form = document.querySelector(".comment-form form") as HTMLFormElement | null;
      form?.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
    });
    expect(observedPosts).toHaveLength(1);
    expect(observedPosts[0].url).toContain(`/api/articles/${slug}/comments`);
    expect(observedPosts[0].url).not.toContain("/api/api/");
    expect(observedPosts[0].body).toBe(JSON.stringify({ comment: { body: "Первый" } }));

    releasePost.resolve();

    await expect(page.locator('.card:not(.comment-form) .card-block:has-text("Первый")')).toBeVisible();
    await expect(page.locator(".card:not(.comment-form)")).toHaveCount(1);
    await expect(textarea).toHaveValue("");
    await expect(page.locator(".comment-form")).toHaveAttribute("data-void-status", "idle");

    // Independent GET confirms exact PostgreSQL record and server-assigned ID.
    const getResp = await request.get(`${BASE_URL}/api/articles/${slug}/comments`);
    expect(getResp.status()).toBe(200);
    const getBody = await getResp.json();
    expect(getBody.comments).toHaveLength(1);
    expect(typeof getBody.comments[0].id).toBe("number");
    expect(getBody.comments[0].body).toBe("Первый");
    expect(getBody.comments[0].author.username).toBe(user.username);

    // Reload survives PostgreSQL persistence with the exact same comment.
    await page.reload({ waitUntil: "load" });
    await expect(page.locator('.card:not(.comment-form) .card-block:has-text("Первый")')).toBeVisible();
    await expect(page.locator(".card:not(.comment-form)")).toHaveCount(1);
  });

  test("T04: server 422 binds Body error, preserves draft, hides stale error on edit, and allows retry", async ({
    page,
    request,
  }) => {
    const user = await registerUserApi(request, "t04");
    const slug = await createArticleApi(request, user.token, "T04 Server 422 Article");

    let postAttempt = 0;
    await page.route(`**/api/articles/${slug}/comments`, async (route) => {
      if (route.request().method() === "POST") {
        postAttempt += 1;
        if (postAttempt === 1) {
          await route.fulfill({
            status: 422,
            contentType: "application/json",
            body: JSON.stringify({ errors: { body: ["server rejected draft"] } }),
          });
          return;
        }
      }
      await route.continue();
    });

    await signInBrowser(page, user);
    await openArticle(page, slug);

    const textarea = page.locator('textarea[name="comment"]');
    await textarea.fill("initial bad draft");
    await page.click('button:has-text("Post Comment")');

    await expect(page.locator('[data-void-role="field-error"]')).toContainText("server rejected draft");
    await expect(textarea).toHaveValue("initial bad draft");
    await expect(textarea).toBeEnabled();

    await textarea.fill("fixed valid draft");
    await expect(page.locator('[data-void-role="field-error"]')).toHaveCount(0);

    await page.click('button:has-text("Post Comment")');
    await expect(
      page.locator('.card:not(.comment-form) .card-block:has-text("fixed valid draft")'),
    ).toBeVisible();
    expect(postAttempt).toBe(2);
  });

  test("T05: 401 and 404 preserve draft without auto-retry; session switch isolates private draft", async ({
    page,
    request,
  }) => {
    const userA = await registerUserApi(request, "t05a");
    const userB = await registerUserApi(request, "t05b");
    const slug = await createArticleApi(request, userA.token, "T05 Auth & 404 Article");

    let postAttempt = 0;
    await page.route(`**/api/articles/${slug}/comments`, async (route) => {
      if (route.request().method() === "POST") {
        postAttempt += 1;
        if (postAttempt === 1) {
          await route.fulfill({
            status: 401,
            contentType: "application/json",
            body: JSON.stringify({ errors: { token: ["is invalid"] } }),
          });
          return;
        }
        if (postAttempt === 2) {
          await route.fulfill({
            status: 404,
            contentType: "application/json",
            body: JSON.stringify({ errors: { article: ["not found"] } }),
          });
          return;
        }
      }
      await route.continue();
    });

    await signInBrowser(page, userA);
    await openArticle(page, slug);

    const textarea = page.locator('textarea[name="comment"]');
    await textarea.fill("Private userA draft");

    await page.click('button:has-text("Post Comment")');
    await expect(page.locator('[data-void-role="operation-error"]')).toHaveCount(1);
    await expect(page.locator('[data-void-role="operation-error"]')).toContainText("signed in");
    await expect(textarea).toHaveValue("Private userA draft");
    await expect(page.locator(".card:not(.comment-form)")).toHaveCount(0);
    expect(postAttempt).toBe(1);

    await page.click('button:has-text("Post Comment")');
    await expect(page.locator('[data-void-role="operation-error"]')).toHaveCount(1);
    await expect(page.locator('[data-void-role="operation-error"]')).toContainText("Article not found");
    await expect(textarea).toHaveValue("Private userA draft");
    await expect(page.locator(".card:not(.comment-form)")).toHaveCount(0);
    expect(postAttempt).toBe(2);

    // Log out userA and sign in as userB: userA's private draft must never leak.
    await page.goto("/settings", { waitUntil: "load" });
    await page.click('button:has-text("Or click here to logout")');
    await expect(page.locator('a[href="/login"]')).toBeVisible();

    await signInBrowser(page, userB);
    await openArticle(page, slug);
    await expect(page.locator('textarea[name="comment"]')).toHaveValue("");
  });

  test("T06: AllowEditDuringSubmit preserves concurrent edit on 201 and hides stale 422 body error", async ({
    page,
    request,
  }) => {
    const user = await registerUserApi(request, "t06");
    const slug = await createArticleApi(request, user.token, "T06 Concurrent Edit Article");

    // Seed jwtToken on harness origin before mounting submit-harness.html.
    await page.goto(`${HARNESS_URL}/submit-harness.html?slug=${slug}&user=${user.username}`, {
      waitUntil: "load",
    });
    await page.evaluate((tok) => {
      window.localStorage.setItem("jwtToken", tok);
    }, user.token);
    await page.reload({ waitUntil: "load" });
    await expect(page.locator('textarea[name="comment"]')).toBeVisible();

    const gate1 = deferred<void>();
    const post1Seen = deferred<void>();
    const gate2 = deferred<void>();
    const post2Seen = deferred<void>();
    let postCall = 0;

    await page.route(`**/api/articles/${slug}/comments`, async (route) => {
      if (route.request().method() === "POST") {
        postCall += 1;
        if (postCall === 1) {
          post1Seen.resolve();
          await gate1.promise;
          await route.continue();
          return;
        }
        if (postCall === 2) {
          post2Seen.resolve();
          await gate2.promise;
          await route.fulfill({
            status: 422,
            contentType: "application/json",
            body: JSON.stringify({
              errors: {
                body: ["stale error on v2"],
                article: ["unrelated general problem"],
              },
            }),
          });
          return;
        }
      }
      await route.continue();
    });

    const textarea = page.locator('textarea[name="comment"]');
    const submitBtn = page.locator('button:has-text("Post Comment")');

    await textarea.fill("v1 submitted");
    await submitBtn.click();
    await post1Seen.promise;

    await expect(page.locator(".comment-form")).toHaveAttribute("data-void-status", "submitting");
    await expect(page.locator(".comment-form")).toHaveAttribute("data-void-locked", "false");
    await expect(textarea).toBeEnabled();
    await expect(submitBtn).toBeDisabled();

    // Edit while POST #1 is still in flight.
    await textarea.fill("v2 mid-flight");
    gate1.resolve();

    await expect(
      page.locator('.card:not(.comment-form) .card-block:has-text("v1 submitted")'),
    ).toBeVisible();
    await expect(textarea).toHaveValue("v2 mid-flight");

    // Submit v2, edit mid-flight to v3, then deliver 422 for v2:
    // stale body error is hidden while unrelated operation_error remains visible.
    await submitBtn.click();
    await post2Seen.promise;
    await textarea.fill("v3 newer draft");
    gate2.resolve();

    await expect(page.locator(".comment-form")).toHaveAttribute("data-void-status", "idle");
    await expect(textarea).toHaveValue("v3 newer draft");
    await expect(page.locator('[data-void-role="field-error"]')).toHaveCount(0);
    await expect(page.locator('[data-void-role="operation-error"]')).toContainText(
      "unrelated general problem",
    );
  });

  test("T07: UncertainOutcome (network abort & 500) never auto-retries POST, retries GET only, requires explicit user decision", async ({
    page,
    request,
  }) => {
    const user = await registerUserApi(request, "t07");
    const slug = await createArticleApi(request, user.token, "T07 Uncertain Outcome Article");

    let postCount = 0;
    let getAfterPost = 0;
    let mode: "abort" | "500" = "abort";

    await page.route(`**/api/articles/${slug}/comments`, async (route) => {
      const method = route.request().method();
      if (method === "POST") {
        postCount += 1;
        if (mode === "abort") {
          await route.abort("internetdisconnected");
          return;
        }
        await route.fulfill({ status: 500, contentType: "application/json", body: "" });
        return;
      }
      if (method === "GET" && postCount > 0) {
        getAfterPost += 1;
        if (mode === "abort" && getAfterPost === 1) {
          await route.fulfill({ status: 503, contentType: "application/json", body: "" });
          return;
        }
      }
      await route.continue();
    });

    await signInBrowser(page, user);
    await openArticle(page, slug);

    const textarea = page.locator('textarea[name="comment"]');
    await textarea.fill("Uncertain network draft");
    await page.click('button:has-text("Post Comment")');

    // Network drop -> UncertainOutcome -> GET fails (503) -> Retry check only (never auto POST).
    await expect(page.locator(".comment-form")).toHaveAttribute(
      "data-void-status",
      "reconciling-uncertain",
    );
    await expect(page.locator('[data-void-role="operation-error"]')).toContainText("Unable to connect");
    await expect(page.locator('button:has-text("Retry check")')).toBeVisible();
    await expect(textarea).toHaveValue("Uncertain network draft");
    expect(postCount).toBe(1);

    // Retry GET succeeds -> explicit user decision required.
    await page.click('button:has-text("Retry check")');
    await expect(page.locator(".comment-form")).toHaveAttribute(
      "data-void-status",
      "awaiting-user-decision",
    );
    await expect(page.locator('button:has-text("Keep editing draft")')).toBeVisible();
    await expect(page.locator('button:has-text("Discard draft (already saved)")')).toBeVisible();
    expect(postCount).toBe(1);

    // Explicit choice #1: Keep editing draft.
    await page.click('button:has-text("Keep editing draft")');
    await expect(page.locator(".comment-form")).toHaveAttribute("data-void-status", "idle");
    await expect(textarea).toHaveValue("Uncertain network draft");
    await expect(textarea).toBeEnabled();

    // Now test 500 -> UncertainOutcome -> GET succeeds -> explicit choice #2: Discard draft.
    mode = "500";
    await page.click('button:has-text("Post Comment")');
    await expect(page.locator(".comment-form")).toHaveAttribute(
      "data-void-status",
      "awaiting-user-decision",
    );
    expect(postCount).toBe(2);

    await page.click('button:has-text("Discard draft (already saved)")');
    await expect(page.locator(".comment-form")).toHaveAttribute("data-void-status", "idle");
    await expect(textarea).toHaveValue("");
    expect(postCount).toBe(2);
  });

  test("T08: CommittedWithoutPayload (201 with empty body) refreshes via GET without second POST and clears draft", async ({
    page,
    request,
  }) => {
    const user = await registerUserApi(request, "t08");
    const slug = await createArticleApi(request, user.token, "T08 Committed Without Payload");

    let postCount = 0;
    await page.route(`**/api/articles/${slug}/comments`, async (route) => {
      if (route.request().method() === "POST") {
        postCount += 1;
        const real = await route.fetch();
        expect(real.status()).toBe(201);
        await route.fulfill({ status: 201, contentType: "application/json", body: "" });
        return;
      }
      await route.continue();
    });

    await signInBrowser(page, user);
    await openArticle(page, slug);

    const textarea = page.locator('textarea[name="comment"]');
    await textarea.fill("Committed without body");
    await page.click('button:has-text("Post Comment")');

    await expect(
      page.locator('.card:not(.comment-form) .card-block:has-text("Committed without body")'),
    ).toBeVisible();
    await expect(textarea).toHaveValue("");
    await expect(page.locator(".comment-form")).toHaveAttribute("data-void-status", "idle");
    expect(postCount).toBe(1);
  });

  test("T09: two tabs stay isolated and late POST reply after switching articles does not corrupt new article", async ({
    page,
    context,
    request,
  }) => {
    const user = await registerUserApi(request, "t09");
    const slugA = await createArticleApi(request, user.token, "T09 Article Alpha");
    const slugB = await createArticleApi(request, user.token, "T09 Article Beta");

    const gatePostA = deferred<void>();
    const postASeen = deferred<void>();

    await page.route(`**/api/articles/${slugA}/comments`, async (route) => {
      if (route.request().method() === "POST") {
        postASeen.resolve();
        await gatePostA.promise;
        await route.continue();
        return;
      }
      await route.continue();
    });

    await signInBrowser(page, user);
    await openArticle(page, slugA);
    await page.fill('textarea[name="comment"]', "Alpha private draft");

    // Second tab on the same article must NOT receive Tab 1's draft.
    const tab2 = await context.newPage();
    await openArticle(tab2, slugA);
    await expect(tab2.locator('textarea[name="comment"]')).toHaveValue("");
    await tab2.close();

    // Start POST on Article A, navigate client-side to Article B before A finishes.
    await page.click('button:has-text("Post Comment")');
    await postASeen.promise;

    await page.click('a.navbar-brand');
    await expect(page.locator(`.preview-link[href="/article/${slugB}"]`)).toBeVisible();
    await page.click(`.preview-link[href="/article/${slugB}"]`);
    await expect(page).toHaveURL(`/article/${slugB}`);
    await expect(page.locator('textarea[name="comment"]')).toHaveValue("");
    await page.fill('textarea[name="comment"]', "Beta clean draft");

    // Release delayed POST for Article A: Article B's draft and list must remain untouched.
    gatePostA.resolve();
    await page.waitForTimeout(300);

    await expect(page.locator('textarea[name="comment"]')).toHaveValue("Beta clean draft");
    await expect(
      page.locator('.card:not(.comment-form) .card-block:has-text("Alpha private draft")'),
    ).toHaveCount(0);
  });

  test("T10 & T11: stale in-flight GET never rolls back confirmed POST, coalesced reload merges foreign comment, and delete removes by key", async ({
    page,
    request,
  }) => {
    const userA = await registerUserApi(request, "t10a");
    const userB = await registerUserApi(request, "t10b");
    const slug = await createArticleApi(request, userA.token, "T10 T11 Race & Delete Article");

    const gateInitialGet = deferred<void>();
    const initialGetSeen = deferred<void>();
    let getCount = 0;

    await page.route(`**/api/articles/${slug}/comments`, async (route) => {
      if (route.request().method() === "GET") {
        getCount += 1;
        if (getCount === 1) {
          initialGetSeen.resolve();
          await gateInitialGet.promise;
          // Stale snapshot taken before POST: empty list.
          await route.fulfill({
            status: 200,
            contentType: "application/json",
            body: JSON.stringify({ comments: [] }),
          });
          return;
        }
      }
      await route.continue();
    });

    await signInBrowser(page, userA);
    await openArticle(page, slug);
    await initialGetSeen.promise;

    // While initial GET is still in flight, userB posts a foreign comment directly on the server.
    const foreignResp = await request.post(`${BASE_URL}/api/articles/${slug}/comments`, {
      headers: { Authorization: `Token ${userB.token}` },
      data: { comment: { body: "Foreign concurrent comment" } },
    });
    expect(foreignResp.status()).toBe(201);

    // UserA posts their own comment while initial GET is still open (Cold snapshot -> triggers coalesced GET).
    await page.fill('textarea[name="comment"]', "Local confirmed comment");
    await page.click('button:has-text("Post Comment")');
    await expect(page.locator('textarea[name="comment"]')).toHaveValue("");

    // Release the stale initial GET ([]): must be discarded and followed by coalesced fresh GET.
    gateInitialGet.resolve();

    await expect(
      page.locator('.card:not(.comment-form) .card-block:has-text("Local confirmed comment")'),
    ).toBeVisible();
    await expect(
      page.locator('.card:not(.comment-form) .card-block:has-text("Foreign concurrent comment")'),
    ).toBeVisible();
    await expect(page.locator(".card:not(.comment-form)")).toHaveCount(2);
    expect(getCount).toBeGreaterThanOrEqual(2);

    // T11: delete userA's own comment via RemoveComment and confirm reload persistence.
    const ownCard = page.locator(".card:not(.comment-form)", {
      has: page.locator('text="Local confirmed comment"'),
    });
    await ownCard.locator("span.mod-options i.ion-trash-a").click();
    await expect(
      page.locator('.card:not(.comment-form) .card-block:has-text("Local confirmed comment")'),
    ).toHaveCount(0);
    await expect(
      page.locator('.card:not(.comment-form) .card-block:has-text("Foreign concurrent comment")'),
    ).toBeVisible();

    await page.reload({ waitUntil: "load" });
    await expect(
      page.locator('.card:not(.comment-form) .card-block:has-text("Local confirmed comment")'),
    ).toHaveCount(0);
    await expect(
      page.locator('.card:not(.comment-form) .card-block:has-text("Foreign concurrent comment")'),
    ).toBeVisible();
  });
});
