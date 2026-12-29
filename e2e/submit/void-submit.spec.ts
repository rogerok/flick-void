import {
  test,
  expect,
  type APIRequestContext,
  type Page,
  type Request,
  type Response,
} from "@playwright/test";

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

async function openAllowEditHarness(
  page: Page,
  slug: string,
  user: CreatedUser,
): Promise<void> {
  await page.goto(`${HARNESS_URL}/submit-harness.html?slug=${slug}&user=${user.username}`, {
    waitUntil: "load",
  });
  await page.evaluate((tok) => {
    window.localStorage.setItem("jwtToken", tok);
  }, user.token);
  await page.reload({ waitUntil: "load" });
  await expect(page.locator('textarea[name="comment"]')).toBeVisible();
  await expect(page.locator(".void-comments-loading")).toHaveCount(0);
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
    await expect(page.locator('.comment-form [role="status"]')).toContainText(
      "Confirming the submitted version clears only unchanged input (newer edits stay)",
    );
    const keepBtn = page.getByRole("button", { name: "Keep editing draft" });
    const confirmBtn = page.getByRole("button", { name: "Confirm submitted version saved" });
    await expect(keepBtn).toBeVisible();
    await expect(confirmBtn).toBeVisible();
    expect(postCount).toBe(1);

    // Explicit choice #1: Keep editing draft.
    await keepBtn.click();
    await expect(page.locator(".comment-form")).toHaveAttribute("data-void-status", "idle");
    await expect(textarea).toHaveValue("Uncertain network draft");
    await expect(textarea).toBeEnabled();
    expect(postCount).toBe(1);

    // Now test 500 -> UncertainOutcome -> GET succeeds -> explicit choice #2: Confirm submitted version saved.
    mode = "500";
    await page.click('button:has-text("Post Comment")');
    await expect(page.locator(".comment-form")).toHaveAttribute(
      "data-void-status",
      "awaiting-user-decision",
    );
    expect(postCount).toBe(2);

    await confirmBtn.click();
    await expect(page.locator(".comment-form")).toHaveAttribute("data-void-status", "idle");
    await expect(textarea).toHaveValue("");
    expect(postCount).toBe(2);
  });

  test("#157: AllowEditDuringSubmit awaiting-decision copy and actions preserve newer edits and clear only unchanged input without extra writes", async ({
    page,
    request,
  }) => {
    const user = await registerUserApi(request, "t157");
    const slug = await createArticleApi(request, user.token, "Issue 157 Confirmation Wording");

    await openAllowEditHarness(page, slug, user);

    let postCount = 0;
    let postSeen = deferred<void>();
    let releasePost = deferred<void>();

    await page.route(`**/api/articles/${slug}/comments`, async (route) => {
      if (route.request().method() === "POST") {
        postCount += 1;
        postSeen.resolve();
        await releasePost.promise;
        await route.fulfill({ status: 500, contentType: "application/json", body: "" });
        return;
      }
      await route.continue();
    });

    const textarea = page.locator('textarea[name="comment"]');
    const submitBtn = page.getByRole("button", { name: "Post Comment" });
    const statusBanner = page.locator('.comment-form [role="status"]');
    const keepBtn = page.getByRole("button", { name: "Keep editing draft" });
    const confirmBtn = page.getByRole("button", { name: "Confirm submitted version saved" });

    // Case 1 (with newer edit): send "one", edit to "two", UncertainOutcome + reload -> Confirm keeps "two".
    await textarea.fill("one");
    await submitBtn.click();
    await postSeen.promise;
    await textarea.fill("two");
    releasePost.resolve();

    await expect(page.locator(".comment-form")).toHaveAttribute(
      "data-void-status",
      "awaiting-user-decision",
    );
    await expect(statusBanner).toContainText(
      "Confirming the submitted version clears only unchanged input (newer edits stay)",
    );
    await expect(keepBtn).toBeVisible();
    await expect(confirmBtn).toBeVisible();
    expect(postCount).toBe(1);

    await confirmBtn.click();
    await expect(page.locator(".comment-form")).toHaveAttribute("data-void-status", "idle");
    await expect(textarea).toHaveValue("two");
    await expect(textarea).toBeEnabled();
    expect(postCount).toBe(1);

    // Case 2 (with newer edit): send "two", edit to "three", UncertainOutcome + reload -> Keep preserves "three".
    postSeen = deferred<void>();
    releasePost = deferred<void>();
    await submitBtn.click();
    await postSeen.promise;
    await textarea.fill("three");
    releasePost.resolve();

    await expect(page.locator(".comment-form")).toHaveAttribute(
      "data-void-status",
      "awaiting-user-decision",
    );
    expect(postCount).toBe(2);

    await keepBtn.click();
    await expect(page.locator(".comment-form")).toHaveAttribute("data-void-status", "idle");
    await expect(textarea).toHaveValue("three");
    await expect(textarea).toBeEnabled();
    expect(postCount).toBe(2);

    // Case 3 (without newer edit): Keep preserves "three"; Confirm clears unchanged "three" to "".
    postSeen = deferred<void>();
    releasePost = deferred<void>();
    await submitBtn.click();
    await postSeen.promise;
    releasePost.resolve();

    await expect(page.locator(".comment-form")).toHaveAttribute(
      "data-void-status",
      "awaiting-user-decision",
    );
    expect(postCount).toBe(3);

    await keepBtn.click();
    await expect(page.locator(".comment-form")).toHaveAttribute("data-void-status", "idle");
    await expect(textarea).toHaveValue("three");
    expect(postCount).toBe(3);

    postSeen = deferred<void>();
    releasePost = deferred<void>();
    await submitBtn.click();
    await postSeen.promise;
    releasePost.resolve();

    await expect(page.locator(".comment-form")).toHaveAttribute(
      "data-void-status",
      "awaiting-user-decision",
    );
    expect(postCount).toBe(4);

    await confirmBtn.click();
    await expect(page.locator(".comment-form")).toHaveAttribute("data-void-status", "idle");
    await expect(textarea).toHaveValue("");
    expect(postCount).toBe(4);
  });

  test("#160 & #162: AllowEditDuringSubmit preserves mid-string caret and focus across render, exposes no private DOM attributes, and handles >64-edit bursts", async ({
    page,
    request,
  }) => {
    const user = await registerUserApi(request, "t160caret");
    const slug = await createArticleApi(request, user.token, "Issue 160 Caret Preservation");

    await openAllowEditHarness(page, slug, user);

    const textarea = page.locator('textarea[name="comment"]');
    const submitBtn = page.getByRole("button", { name: "Post Comment" });

    // #162: private SyncTextarea props must never leak onto the live DOM textarea.
    const attrNames = await textarea.evaluate((el) => el.getAttributeNames());
    expect(attrNames).not.toContain("_voidQueueLimit");
    expect(attrNames).not.toContain("_voidNormalize");
    expect(attrNames).not.toContain("oncompositionstart");
    expect(attrNames).not.toContain("oncompositionend");

    let postCall = 0;
    const post1Seen = deferred<void>();
    const releasePost1 = deferred<void>();
    const post2Seen = deferred<void>();
    const releasePost2 = deferred<void>();

    await page.route(`**/api/articles/${slug}/comments`, async (route) => {
      if (route.request().method() === "POST") {
        postCall += 1;
        if (postCall === 1) {
          post1Seen.resolve();
          await releasePost1.promise;
        } else if (postCall === 2) {
          post2Seen.resolve();
          await releasePost2.promise;
        }
      }
      await route.continue();
    });

    // Submit "abcdef", gate completion, insert "X" after "abc" without unrelated blur.
    await textarea.fill("abcdef");
    await submitBtn.click();
    await post1Seen.promise;

    await expect(page.locator(".comment-form")).toHaveAttribute("data-void-status", "submitting");
    await expect(page.locator(".comment-form")).toHaveAttribute("data-void-locked", "false");
    await expect(textarea).toBeEnabled();
    await expect(submitBtn).toBeDisabled();

    await textarea.focus();
    await textarea.evaluate((el: HTMLTextAreaElement) => {
      el.setSelectionRange(3, 3);
    });
    await page.keyboard.type("X");

    // Wait one animation frame for React layout commit of the mid-flight edit before releasing POST.
    await page.evaluate(
      () => new Promise<void>((resolve) => window.requestAnimationFrame(() => resolve())),
    );
    const duringSubmit = await textarea.evaluate((el: HTMLTextAreaElement) => ({
      focused: document.activeElement === el,
      value: el.value,
      selectionStart: el.selectionStart,
      selectionEnd: el.selectionEnd,
    }));
    expect(duringSubmit).toEqual({
      focused: true,
      value: "abcXdef",
      selectionStart: 4,
      selectionEnd: 4,
    });

    // Deliver 201 success -> triggers re-render back to idle; caret must remain collapsed at 4 (not end 7).
    releasePost1.resolve();
    await expect(
      page.locator('.card:not(.comment-form) .card-block:has-text("abcdef")'),
    ).toBeVisible();
    await expect(page.locator(".comment-form")).toHaveAttribute("data-void-status", "idle");

    const afterSuccess = await textarea.evaluate((el: HTMLTextAreaElement) => ({
      focused: document.activeElement === el,
      value: el.value,
      selectionStart: el.selectionStart,
      selectionEnd: el.selectionEnd,
    }));
    expect(afterSuccess).toEqual({
      focused: true,
      value: "abcXdef",
      selectionStart: 4,
      selectionEnd: 4,
    });

    // #162 queue boundary (> input_queue_limit = 64): type 65 characters mid-flight without losing edits.
    await submitBtn.click();
    await post2Seen.promise;
    await textarea.focus();
    await textarea.evaluate((el: HTMLTextAreaElement) => {
      el.setSelectionRange(el.value.length, el.value.length);
    });
    const burst = "z".repeat(65);
    await page.keyboard.type(burst);
    releasePost2.resolve();

    await expect(
      page.locator('.card:not(.comment-form) .card-block:has-text("abcXdef")'),
    ).toBeVisible();
    await expect(page.locator(".comment-form")).toHaveAttribute("data-void-status", "idle");
    await expect(textarea).toHaveValue(`abcXdef${burst}`);
    const burstFocus = await textarea.evaluate((el: HTMLTextAreaElement) => ({
      focused: document.activeElement === el,
      selectionStart: el.selectionStart,
      selectionEnd: el.selectionEnd,
    }));
    expect(burstFocus).toEqual({
      focused: true,
      selectionStart: 72,
      selectionEnd: 72,
    });
  });

  // Browser-specific IME note (#160): headless Chromium has no OS-level IME candidate window,
  // so part 1 drives native Blink composition via CDP `Input.imeSetComposition` / `Input.insertText`
  // (which emits real `compositionstart`/`compositionupdate`/`input`/`compositionend`).
  // Because Chromium fires `input` alongside `imeSetComposition` (advancing `draft_revision` before
  // POST settles), part 2 additionally dispatches DOM `CompositionEvent`s before an external
  // `ClearIfUnchanged` reset to prove `SyncTextarea` defers DOM replacement while composing and
  // flushes the deferred sync only after `compositionend`.
  test("#160 & #162: IME composition avoids premature replacement across renders and commits text after compositionend", async ({
    page,
    request,
  }) => {
    const user = await registerUserApi(request, "t160ime");
    const slug = await createArticleApi(request, user.token, "Issue 160 IME Composition");

    await openAllowEditHarness(page, slug, user);

    const textarea = page.locator('textarea[name="comment"]');
    const submitBtn = page.getByRole("button", { name: "Post Comment" });

    let postCall = 0;
    const post1Seen = deferred<void>();
    const releasePost1 = deferred<void>();
    const post2Seen = deferred<void>();
    const releasePost2 = deferred<void>();

    await page.route(`**/api/articles/${slug}/comments`, async (route) => {
      if (route.request().method() === "POST") {
        postCall += 1;
        if (postCall === 1) {
          post1Seen.resolve();
          await releasePost1.promise;
        } else if (postCall === 2) {
          post2Seen.resolve();
          await releasePost2.promise;
        }
      }
      await route.continue();
    });

    // Track native composition events on the live textarea without interfering with React handlers.
    await textarea.evaluate((el: HTMLTextAreaElement) => {
      const log: string[] = [];
      (window as unknown as { __imeLog: string[] }).__imeLog = log;
      el.addEventListener("compositionstart", () => log.push("start"));
      el.addEventListener("compositionupdate", (e) => log.push(`update:${e.data}`));
      el.addEventListener("compositionend", (e) => log.push(`end:${e.data}`));
    });

    // Part 1: Native Blink IME composition via CDP across an in-flight POST completion render.
    await textarea.fill("seed ");
    await submitBtn.click();
    await post1Seen.promise;

    await textarea.focus();
    await textarea.evaluate((el: HTMLTextAreaElement) => {
      el.setSelectionRange(el.value.length, el.value.length);
    });

    const cdp = await page.context().newCDPSession(page);
    await cdp.send("Input.imeSetComposition", {
      text: "にほ",
      selectionStart: 2,
      selectionEnd: 2,
    });
    await expect(textarea).toHaveValue("seed にほ");

    // Deliver POST #1 success while composition is active -> forces React re-render back to idle.
    releasePost1.resolve();
    await expect(
      page.locator('.card:not(.comment-form) .card-block:has-text("seed ")'),
    ).toBeVisible();
    await expect(page.locator(".comment-form")).toHaveAttribute("data-void-status", "idle");

    // Preedit text and focus must survive the render without premature replacement.
    const midComposition = await textarea.evaluate((el: HTMLTextAreaElement) => ({
      focused: document.activeElement === el,
      value: el.value,
      log: (window as unknown as { __imeLog: string[] }).__imeLog.slice(),
    }));
    expect(midComposition.focused).toBe(true);
    expect(midComposition.value).toBe("seed にほ");
    expect(midComposition.log).toContain("start");
    expect(midComposition.log).toContain("update:にほ");
    expect(midComposition.log.some((entry) => entry.startsWith("end:"))).toBe(false);

    // Update and commit IME text via CDP `Input.insertText`, firing `compositionend`.
    await cdp.send("Input.imeSetComposition", {
      text: "日本",
      selectionStart: 2,
      selectionEnd: 2,
    });
    await cdp.send("Input.insertText", { text: "日本" });

    const afterCommit = await textarea.evaluate((el: HTMLTextAreaElement) => ({
      focused: document.activeElement === el,
      value: el.value,
      log: (window as unknown as { __imeLog: string[] }).__imeLog.slice(),
    }));
    expect(afterCommit.focused).toBe(true);
    expect(afterCommit.value).toBe("seed 日本");
    expect(afterCommit.log).toContain("end:日本");

    // Part 2: External `ClearIfUnchanged` reset arriving mid-composition is deferred until `compositionend`.
    await submitBtn.click();
    await post2Seen.promise;

    await textarea.focus();
    await textarea.evaluate((el: HTMLTextAreaElement) => {
      el.dispatchEvent(new CompositionEvent("compositionstart", { bubbles: true, data: "" }));
      el.dispatchEvent(new CompositionEvent("compositionupdate", { bubbles: true, data: "仮" }));
    });

    // POST #2 succeeds with unchanged draft -> `ClearIfUnchanged` sets prop `value` to "".
    releasePost2.resolve();
    await expect(
      page.locator('.card:not(.comment-form) .card-block:has-text("seed 日本")'),
    ).toBeVisible();
    await expect(page.locator(".comment-form")).toHaveAttribute("data-void-status", "idle");

    // While composing, SyncTextarea must NOT prematurely overwrite the live DOM value.
    await expect(textarea).toHaveValue("seed 日本");

    // Ending composition flushes the deferred external reset cleanly.
    await textarea.evaluate((el: HTMLTextAreaElement) => {
      el.dispatchEvent(new CompositionEvent("compositionend", { bubbles: true, data: "" }));
    });
    await expect(textarea).toHaveValue("");
    await cdp.detach();
  });

  test("#158: AllowEditDuringSubmit surfaces batched input saturation, blocks stale submit, and recovers via Sync draft or subsequent edit without extra writes", async ({
    page,
    request,
  }) => {
    const user = await registerUserApi(request, "t158sat");
    const slug = await createArticleApi(request, user.token, "Issue 158 Input Saturation");

    await openAllowEditHarness(page, slug, user);

    let postCount = 0;
    const post1Seen = deferred<void>();
    const releasePost1 = deferred<void>();

    await page.route(`**/api/articles/${slug}/comments`, async (route) => {
      if (route.request().method() === "POST") {
        postCount += 1;
        if (postCount === 1) {
          post1Seen.resolve();
          await releasePost1.promise;
        }
      }
      await route.continue();
    });

    const textarea = page.locator('textarea[name="comment"]');
    const submitBtn = page.getByRole("button", { name: "Post Comment" });
    const satAlert = page.locator('[data-void-role="input-saturation"]');

    // Start POST #1 ("seed") and hold it in flight (T06 concurrent editing).
    await textarea.fill("seed");
    await submitBtn.click();
    await post1Seen.promise;
    await expect(page.locator(".comment-form")).toHaveAttribute("data-void-status", "submitting");
    expect(postCount).toBe(1);

    // Fire 66 distinct synchronous onChange events mid-flight in one JS turn.
    await textarea.evaluate((el: HTMLTextAreaElement) => {
      const setter = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")?.set;
      if (!setter) throw new Error("Missing textarea value setter");
      for (let i = 1; i <= 66; i += 1) {
        setter.call(el, `m${i}`);
        el.dispatchEvent(new Event("input", { bubbles: true }));
      }
    });

    // Release POST #1: "seed" persists, status returns to idle, yet saturation stays visible and submit stays blocked.
    releasePost1.resolve();
    await expect(
      page.locator('.card:not(.comment-form) .card-block:has-text("seed")'),
    ).toBeVisible();
    await expect(page.locator(".comment-form")).toHaveAttribute("data-void-status", "idle");
    await expect(satAlert).toBeVisible();
    await expect(satAlert).toHaveAttribute("role", "alert");
    await expect(submitBtn).toBeDisabled();
    await expect(textarea).toHaveValue("m66");

    // Programmatic submit while saturated must never send stale "m65".
    await page.locator(".comment-form form").evaluate((form: HTMLFormElement) => {
      form.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
    });
    expect(postCount).toBe(1);

    // Recovery (a): Sync draft restores DOM to committed "m65" with zero extra writes, then submit persists "m65".
    await page.getByRole("button", { name: "Sync draft" }).click();
    await expect(satAlert).toHaveCount(0);
    await expect(textarea).toHaveValue("m65");
    await expect(submitBtn).toBeEnabled();
    expect(postCount).toBe(1);

    await submitBtn.click();
    await expect(
      page.locator('.card:not(.comment-form) .card-block:has-text("m65")'),
    ).toBeVisible();
    await expect(textarea).toHaveValue("");
    expect(postCount).toBe(2);

    // Recovery (b): Saturate in idle state (n1..n66), then edit to "n66!" -> clears saturation and submits exact "n66!".
    await textarea.evaluate((el: HTMLTextAreaElement) => {
      const setter = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")?.set;
      if (!setter) throw new Error("Missing textarea value setter");
      for (let i = 1; i <= 66; i += 1) {
        setter.call(el, `n${i}`);
        el.dispatchEvent(new Event("input", { bubbles: true }));
      }
    });
    await expect(satAlert).toBeVisible();
    await expect(submitBtn).toBeDisabled();
    await expect(textarea).toHaveValue("n66");
    expect(postCount).toBe(2);

    await textarea.focus();
    await textarea.evaluate((el: HTMLTextAreaElement) => {
      el.setSelectionRange(el.value.length, el.value.length);
    });
    await page.keyboard.type("!");
    await expect(satAlert).toHaveCount(0);
    await expect(submitBtn).toBeEnabled();
    await expect(textarea).toHaveValue("n66!");
    expect(postCount).toBe(2);

    await submitBtn.click();
    await expect(
      page.locator('.card:not(.comment-form) .card-block:has-text("n66!")'),
    ).toBeVisible();
    expect(postCount).toBe(3);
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
    const postARouteReleased = deferred<void>();
    let routeContinueError: unknown;
    const postASettled = deferred<
      { kind: "response"; response: Response } | { kind: "aborted"; errorText: string | undefined }
    >();

    const isPostA = (url: string, method: string): boolean => {
      if (method !== "POST") return false;
      try {
        return new URL(url).pathname === `/api/articles/${slugA}/comments`;
      } catch {
        return false;
      }
    };

    const onResponse = (response: Response) => {
      if (isPostA(response.url(), response.request().method())) {
        postASettled.resolve({ kind: "response", response });
      }
    };
    const onRequestFailed = (failedRequest: Request) => {
      if (isPostA(failedRequest.url(), failedRequest.method())) {
        postASettled.resolve({ kind: "aborted", errorText: failedRequest.failure()?.errorText });
      }
    };

    await page.route(`**/api/articles/${slugA}/comments`, async (route) => {
      if (route.request().method() === "POST") {
        postASeen.resolve();
        await gatePostA.promise;
        try {
          await route.continue();
        } catch (err) {
          // Request may already be aborted when Comments.panel unmounts on navigation.
          routeContinueError = err;
        } finally {
          postARouteReleased.resolve();
        }
        return;
      }
      await route.continue();
    });

    page.on("response", onResponse);
    page.on("requestfailed", onRequestFailed);

    try {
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

      await page.click("a.navbar-brand");
      await expect(page.locator(`.preview-link[href="/article/${slugB}"]`)).toBeVisible();
      await page.click(`.preview-link[href="/article/${slugB}"]`);
      await expect(page).toHaveURL(`/article/${slugB}`);
      await expect(page.locator('textarea[name="comment"]')).toHaveValue("");
      await page.fill('textarea[name="comment"]', "Beta clean draft");

      // Release delayed POST for Article A and deterministically await its terminal
      // network outcome (either a late HTTP 201 response or unmount-triggered abort)
      // before asserting Article B's draft and list remain untouched.
      gatePostA.resolve();
      await postARouteReleased.promise;
      const postAOutcome = await postASettled.promise;
      if (postAOutcome.kind === "response") {
        expect(routeContinueError).toBeUndefined();
        expect(postAOutcome.response.status()).toBe(201);
        expect(await postAOutcome.response.finished()).toBeNull();
      } else {
        expect(postAOutcome.errorText).toBe("net::ERR_ABORTED");
      }
      await page.evaluate(
        () =>
          new Promise<void>((resolve) =>
            window.requestAnimationFrame(() => window.requestAnimationFrame(() => resolve())),
          ),
      );

      await expect(page.locator('textarea[name="comment"]')).toHaveValue("Beta clean draft");
      await expect(
        page.locator('.card:not(.comment-form) .card-block:has-text("Alpha private draft")'),
      ).toHaveCount(0);
    } finally {
      gatePostA.resolve();
      page.off("response", onResponse);
      page.off("requestfailed", onRequestFailed);
    }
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

  test("#245: initial failed GET (503 and transport failure) never implies a write", async ({
    page,
    request,
  }) => {
    const user = await registerUserApi(request, "t245init");
    const slug503 = await createArticleApi(request, user.token, "Issue 245 Initial GET 503");
    const slugNet = await createArticleApi(request, user.token, "Issue 245 Initial GET Abort");

    let postCount = 0;
    await page.route(`**/api/articles/${slug503}/comments`, async (route) => {
      if (route.request().method() === "POST") {
        postCount += 1;
        await route.continue();
        return;
      }
      await route.fulfill({ status: 503, contentType: "application/json", body: "" });
    });
    await page.route(`**/api/articles/${slugNet}/comments`, async (route) => {
      if (route.request().method() === "POST") {
        postCount += 1;
        await route.continue();
        return;
      }
      await route.abort("internetdisconnected");
    });

    await signInBrowser(page, user);

    await openArticle(page, slug503);
    const readError503 = page.locator('[data-void-role="read-error"]');
    await expect(readError503).toBeVisible();
    await expect(readError503).toHaveText("Could not load comments: Server error (503).");
    await expect(readError503).not.toContainText(/write|saved|unconfirmed|draft|verify/i);
    expect(postCount).toBe(0);

    await openArticle(page, slugNet);
    const readErrorNet = page.locator('[data-void-role="read-error"]');
    await expect(readErrorNet).toBeVisible();
    await expect(readErrorNet).toHaveText(
      "Could not load comments: Unable to connect to the server.",
    );
    await expect(readErrorNet).not.toContainText(/write|saved|unconfirmed|draft|verify/i);
    expect(postCount).toBe(0);
  });

  test("#245: confirmed 201 without usable body + failed GET renders saved + refresh failed without unknown-write wording and recovers via GET-only retry", async ({
    page,
    request,
  }) => {
    const user = await registerUserApi(request, "t245cwp");
    const slug = await createArticleApi(request, user.token, "Issue 245 Committed Refresh Fail");

    let postCount = 0;
    let getAfterPost = 0;
    await page.route(`**/api/articles/${slug}/comments`, async (route) => {
      const method = route.request().method();
      if (method === "POST") {
        postCount += 1;
        const real = await route.fetch();
        expect(real.status()).toBe(201);
        await route.fulfill({ status: 201, contentType: "application/json", body: "" });
        return;
      }
      if (method === "GET" && postCount > 0) {
        getAfterPost += 1;
        if (getAfterPost === 1) {
          await route.fulfill({ status: 503, contentType: "application/json", body: "" });
          return;
        }
        if (getAfterPost === 2) {
          await route.abort("internetdisconnected");
          return;
        }
      }
      await route.continue();
    });

    await signInBrowser(page, user);
    await openArticle(page, slug);

    const textarea = page.locator('textarea[name="comment"]');
    const statusBanner = page.locator('.comment-form [role="status"]');
    const retryBtn = page.getByRole("button", { name: "Retry check" });

    await textarea.fill("Confirmed 201 refresh failure");
    await page.getByRole("button", { name: "Post Comment" }).click();

    await expect(page.locator(".comment-form")).toHaveAttribute(
      "data-void-status",
      "refreshing-committed",
    );
    await expect(statusBanner).toHaveText("Saved, but refresh failed: Server error (503).");
    await expect(statusBanner).not.toContainText(
      /write outcome|unconfirmed|verify whether|Could not verify|draft was preserved/i,
    );
    await expect(page.locator('[data-void-role="operation-error"]')).toHaveCount(0);
    await expect(retryBtn).toBeVisible();
    expect(postCount).toBe(1);
    expect(getAfterPost).toBe(1);

    // Retry #1 sends GET only -> transport failure keeps saved + refresh-failed wording.
    await retryBtn.click();
    await expect(page.locator(".comment-form")).toHaveAttribute(
      "data-void-status",
      "refreshing-committed",
    );
    await expect(statusBanner).toHaveText(
      "Saved, but refresh failed: Unable to connect to the server.",
    );
    await expect(statusBanner).not.toContainText(
      /write outcome|unconfirmed|verify whether|Could not verify|draft was preserved/i,
    );
    await expect(page.locator('[data-void-role="operation-error"]')).toHaveCount(0);
    expect(postCount).toBe(1);
    expect(getAfterPost).toBe(2);

    // Retry #2 sends GET only -> succeeds and shows the saved server row once, clearing draft.
    await retryBtn.click();
    await expect(page.locator(".comment-form")).toHaveAttribute("data-void-status", "idle");
    await expect(textarea).toHaveValue("");
    await expect(page.locator(".card:not(.comment-form)")).toHaveCount(1);
    await expect(
      page.locator('.card:not(.comment-form) .card-block:has-text("Confirmed 201 refresh failure")'),
    ).toBeVisible();
    expect(postCount).toBe(1);
    expect(getAfterPost).toBe(3);
  });

  test("#245: unconfirmed POST (500 and abort) + GET 503 retains uncertainty warning and draft, retries GET only, and recovers; delete 503 preserves delete uncertainty", async ({
    page,
    request,
  }) => {
    const user = await registerUserApi(request, "t245unc");
    const slug = await createArticleApi(request, user.token, "Issue 245 Unconfirmed Post");

    let postCount = 0;
    let getAfterPost = 0;
    let postMode: "500" | "abort" | "pass" = "500";
    let failNextGetAfterPost = true;

    await page.route(`**/api/articles/${slug}/comments`, async (route) => {
      const method = route.request().method();
      if (method === "POST") {
        postCount += 1;
        if (postMode === "500") {
          await route.fulfill({ status: 500, contentType: "application/json", body: "" });
          return;
        }
        if (postMode === "abort") {
          await route.abort("internetdisconnected");
          return;
        }
      }
      if (method === "GET" && postCount > 0) {
        getAfterPost += 1;
        if (failNextGetAfterPost) {
          failNextGetAfterPost = false;
          await route.fulfill({ status: 503, contentType: "application/json", body: "" });
          return;
        }
      }
      await route.continue();
    });

    await page.route(`**/api/articles/${slug}/comments/*`, async (route) => {
      if (route.request().method() === "DELETE") {
        await route.fulfill({ status: 503, contentType: "application/json", body: "" });
        return;
      }
      await route.continue();
    });

    await signInBrowser(page, user);
    await openArticle(page, slug);

    const textarea = page.locator('textarea[name="comment"]');
    const statusBanner = page.locator('.comment-form [role="status"]');
    const opError = page.locator('[data-void-role="operation-error"]');
    const retryBtn = page.getByRole("button", { name: "Retry check" });

    // Case 1: POST 500 -> GET 503 retains uncertainty warning + cause + draft; Retry sends GET only.
    await textarea.fill("Uncertain 500 draft");
    await page.getByRole("button", { name: "Post Comment" }).click();

    await expect(page.locator(".comment-form")).toHaveAttribute(
      "data-void-status",
      "reconciling-uncertain",
    );
    await expect(statusBanner).toHaveText(
      "Could not verify whether the write was saved: Server error (503).",
    );
    await expect(opError).toHaveText("Server error (500).");
    await expect(textarea).toHaveValue("Uncertain 500 draft");
    expect(postCount).toBe(1);
    expect(getAfterPost).toBe(1);

    await retryBtn.click();
    await expect(page.locator(".comment-form")).toHaveAttribute(
      "data-void-status",
      "awaiting-user-decision",
    );
    await expect(textarea).toHaveValue("Uncertain 500 draft");
    expect(postCount).toBe(1);
    expect(getAfterPost).toBe(2);

    await page.getByRole("button", { name: "Keep editing draft" }).click();
    await expect(page.locator(".comment-form")).toHaveAttribute("data-void-status", "idle");
    await expect(textarea).toHaveValue("Uncertain 500 draft");
    expect(postCount).toBe(1);

    // Case 2: POST abort -> GET 503 retains uncertainty warning + Unable to connect + draft.
    postMode = "abort";
    failNextGetAfterPost = true;
    await page.getByRole("button", { name: "Post Comment" }).click();

    await expect(page.locator(".comment-form")).toHaveAttribute(
      "data-void-status",
      "reconciling-uncertain",
    );
    await expect(statusBanner).toHaveText(
      "Could not verify whether the write was saved: Server error (503).",
    );
    await expect(opError).toHaveText("Unable to connect to the server.");
    await expect(textarea).toHaveValue("Uncertain 500 draft");
    expect(postCount).toBe(2);
    expect(getAfterPost).toBe(3);

    await retryBtn.click();
    await expect(page.locator(".comment-form")).toHaveAttribute(
      "data-void-status",
      "awaiting-user-decision",
    );
    expect(postCount).toBe(2);
    expect(getAfterPost).toBe(4);

    await page.getByRole("button", { name: "Keep editing draft" }).click();
    await expect(page.locator(".comment-form")).toHaveAttribute("data-void-status", "idle");

    // Case 3: Submit successfully, then DELETE 503 surfaces delete-specific uncertainty copy.
    postMode = "pass";
    await page.getByRole("button", { name: "Post Comment" }).click();
    const card = page.locator(".card:not(.comment-form)", {
      has: page.locator('text="Uncertain 500 draft"'),
    });
    await expect(card).toBeVisible();
    await card.locator("span.mod-options i.ion-trash-a").click();

    const deleteError = page.locator('[data-void-role="delete-error"]');
    await expect(deleteError).toBeVisible();
    await expect(deleteError).toContainText(
      "Could not confirm whether the comment was deleted: Server error (503).",
    );
  });

  test("#278: author comment delete button exposes accessible name, hides decorative icon, and deletes via role locator while absent on other authors' comments", async ({
    page,
    request,
  }) => {
    const userA = await registerUserApi(request, "t278a");
    const userB = await registerUserApi(request, "t278b");
    const slug = await createArticleApi(request, userA.token, "Issue 278 Delete Button Aria");

    const ownResp = await request.post(`${BASE_URL}/api/articles/${slug}/comments`, {
      headers: { Authorization: `Token ${userA.token}` },
      data: { comment: { body: "Author own comment" } },
    });
    expect(ownResp.status()).toBe(201);

    const otherResp = await request.post(`${BASE_URL}/api/articles/${slug}/comments`, {
      headers: { Authorization: `Token ${userB.token}` },
      data: { comment: { body: "Other author comment" } },
    });
    expect(otherResp.status()).toBe(201);

    const deleteSeen = deferred<void>();
    const releaseDelete = deferred<void>();
    let deleteCount = 0;

    await page.route(`**/api/articles/${slug}/comments/*`, async (route) => {
      if (route.request().method() === "DELETE") {
        deleteCount += 1;
        deleteSeen.resolve();
        await releaseDelete.promise;
      }
      await route.continue();
    });

    await signInBrowser(page, userA);
    await openArticle(page, slug);

    const ownCard = page.locator(".card:not(.comment-form)", {
      has: page.locator('text="Author own comment"'),
    });
    const otherCard = page.locator(".card:not(.comment-form)", {
      has: page.locator('text="Other author comment"'),
    });
    await expect(ownCard).toBeVisible();
    await expect(otherCard).toBeVisible();

    // Author's own comment card exposes the delete button by accessible role & name,
    // preserves RealWorld DOM structure, and marks the decorative trash icon aria-hidden.
    const ownDeleteBtn = ownCard.getByRole("button", { name: "Delete comment" });
    await expect(ownDeleteBtn).toHaveCount(1);
    await expect(ownDeleteBtn).toBeVisible();
    await expect(ownDeleteBtn).toBeEnabled();
    await expect(page.getByRole("button", { name: "Delete comment" })).toHaveCount(1);

    const trashIcon = ownCard.locator("span.mod-options > button > i.ion-trash-a");
    await expect(trashIcon).toHaveCount(1);
    await expect(trashIcon).toBeVisible();
    await expect(trashIcon).toHaveAttribute("aria-hidden", "true");

    // Another author's comment card has no Delete comment button.
    await expect(otherCard.getByRole("button", { name: "Delete comment" })).toHaveCount(0);
    await expect(otherCard.locator("span.mod-options")).toHaveCount(0);

    // Activating via accessible role disables the button while pending and removes the comment.
    await ownDeleteBtn.click();
    await deleteSeen.promise;
    await expect(ownDeleteBtn).toBeDisabled();
    expect(deleteCount).toBe(1);

    releaseDelete.resolve();
    await expect(ownCard).toHaveCount(0);
    await expect(otherCard).toBeVisible();
    await expect(page.getByRole("button", { name: "Delete comment" })).toHaveCount(0);

    await page.reload({ waitUntil: "load" });
    await expect(ownCard).toHaveCount(0);
    await expect(otherCard).toBeVisible();
    await expect(otherCard.getByRole("button", { name: "Delete comment" })).toHaveCount(0);
  });
});
