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
): Promise<CreatedArticle> {
  const resp = await request.post(`${BASE_URL}/api/articles`, {
    headers: { Authorization: `Token ${token}` },
    data: {
      article: {
        title,
        description: `Description for ${title}`,
        body: `Body for ${title}`,
        tagList: ["social-feedback"],
      },
    },
  });
  expect(resp.status()).toBe(201);
  const body = await resp.json();
  return { slug: body.article.slug as string, title };
}

async function signInBrowser(page: Page, user: CreatedUser): Promise<void> {
  await page.goto("/login", { waitUntil: "load" });
  await page.fill('input[name="email"]', user.email);
  await page.fill('input[name="password"]', user.password);
  await page.click('button[type="submit"]');
  await expect(page.locator(`nav a[href="/profile/${user.username}"]`)).toBeVisible();
}

async function signOutViaSpa(page: Page): Promise<void> {
  await page.click('nav a[href="/settings"]');
  await expect(page).toHaveURL(/\/settings$/);
  await page.click('button:has-text("Or click here to logout")');
  await expect(page.locator('nav a[href="/login"]')).toBeVisible();
}

async function signInViaSpa(page: Page, user: CreatedUser): Promise<void> {
  await page.click('nav a[href="/login"]');
  await expect(page).toHaveURL(/\/login$/);
  await page.fill('input[name="email"]', user.email);
  await page.fill('input[name="password"]', user.password);
  await page.click('button[type="submit"]');
  await expect(page.locator(`nav a[href="/profile/${user.username}"]`)).toBeVisible();
}

test.describe("Conduit social action feedback and scoped refresh (#239)", () => {
  test("Successful writes reconcile requested targets and invalidate only dependent reads", async ({
    page,
    request,
  }) => {
    const author = await registerUserApi(request, "sf_author");
    const reader = await registerUserApi(request, "sf_reader");
    const article = await createArticleApi(request, author.token, `Social ${uniqueSuffix()}`);
    const response = await request.get(`${BASE_URL}/api/articles/${article.slug}`);
    expect(response.status()).toBe(200);
    const { article: original } = await response.json();

    await signInBrowser(page, reader);
    await page.goto(`/profile/${author.username}`);
    const follow = page.locator(".user-info button", { hasText: author.username });
    const favorite = page.locator(".article-preview button.pull-xs-right");
    await expect(follow).toHaveText(`Follow ${author.username}`);
    await expect(favorite).toHaveText("0");

    // Leave backing GETs unchanged so a reload cannot mask a snapshot keyed by the response.
    const profilePath = `/api/profiles/${author.username}`;
    const favoritePath = `/api/articles/${article.slug}/favorite`;
    const followReplies = [true, true, false];
    await page.route(`**${profilePath}/follow`, async (route) => {
      const following = followReplies.shift();
      await route.fulfill({
        json: { profile: { ...original.author, username: reader.username, following } },
      });
    });
    await page.route(`**${favoritePath}`, async (route) => {
      const favoritesCount = route.request().method() === "POST" ? 37 : 52;
      await route.fulfill({
        json: {
          article: { ...original, slug: "another-article", favorited: true, favoritesCount },
        },
      });
    });

    const calls: string[] = [];
    page.on("request", (req) => {
      const { pathname } = new URL(req.url());
      if (pathname.startsWith("/api/")) calls.push(`${req.method()} ${pathname}`);
    });

    // The first DELETE contradicts the intent; the second must replace the POST snapshot.
    for (const [method, label] of [
      ["POST", "Unfollow"],
      ["DELETE", "Unfollow"],
      ["DELETE", "Follow"],
    ]) {
      await follow.click();
      await expect.poll(() => calls.length).toBe(3);
      await expect(follow).toHaveText(`${label} ${author.username}`);
      expect(calls[0]).toBe(`${method} ${profilePath}/follow`);
      expect(calls.slice(1).sort()).toEqual(["GET /api/articles", `GET ${profilePath}`]);
      calls.length = 0;
    }

    // DELETE still reports favorited, but its new count distinguishes it from a stale POST.
    for (const [method, count] of [
      ["POST", "37"],
      ["DELETE", "52"],
    ]) {
      await favorite.click();
      await expect.poll(() => calls.length).toBe(2);
      await expect(favorite).toHaveAttribute("aria-label", `Unfavorite ${article.title} (${count})`);
      await expect(favorite).toHaveText(count);
      expect(calls).toEqual([`${method} ${favoritePath}`, "GET /api/articles"]);
      calls.length = 0;
    }
  });

  test("Profile follow/unfollow: 404, 500 before & after commit, lost response, refresh failure & keyboard recovery without unrelated reloads", async ({
    page,
    request,
  }) => {
    const author = await registerUserApi(request, "sf_author");
    const reader = await registerUserApi(request, "sf_reader");
    await createArticleApi(request, author.token, `Profile Social ${uniqueSuffix()}`);

    await signInBrowser(page, reader);
    await page.goto(`/profile/${author.username}`, { waitUntil: "load" });
    await expect(page.locator(".user-info h4")).toHaveText(author.username);
    await expect(page.locator(".article-preview")).toHaveCount(1);

    let followPostCount = 0;
    let unfollowDeleteCount = 0;
    let profileGetMode: "pass" | "404" | "500-once" = "pass";
    let followPostMode: "404" | "500-before" | "500-after" = "404";
    let unfollowMode: "abort-after" = "abort-after";
    let tagsRequests = 0;
    let articlesRequests = 0;

    await page.route("**/api/tags", async (route) => {
      tagsRequests += 1;
      await route.continue();
    });
    await page.route("**/api/articles*", async (route) => {
      articlesRequests += 1;
      await route.continue();
    });
    await page.route(`**/api/profiles/${author.username}/follow`, async (route) => {
      const method = route.request().method();
      if (method === "POST") {
        followPostCount += 1;
        if (followPostMode === "404") {
          await route.fulfill({
            status: 404,
            contentType: "application/json",
            body: JSON.stringify({ errors: { profile: ["not found"] } }),
          });
          return;
        }
        if (followPostMode === "500-before") {
          await route.fulfill({ status: 500, contentType: "application/json", body: "" });
          return;
        }
        if (followPostMode === "500-after") {
          const realResp = await route.fetch();
          expect(realResp.status()).toBe(200);
          await route.fulfill({ status: 500, contentType: "application/json", body: "" });
          return;
        }
      }
      if (method === "DELETE") {
        unfollowDeleteCount += 1;
        if (unfollowMode === "abort-after") {
          const realResp = await route.fetch();
          expect(realResp.status()).toBe(200);
          await route.abort("internetdisconnected");
          return;
        }
      }
      await route.continue();
    });
    await page.route(`**/api/profiles/${author.username}`, async (route) => {
      if (route.request().method() === "GET") {
        if (profileGetMode === "404") {
          await route.fulfill({
            status: 404,
            contentType: "application/json",
            body: JSON.stringify({ errors: { profile: ["not found"] } }),
          });
          return;
        }
        if (profileGetMode === "500-once") {
          profileGetMode = "pass";
          await route.fulfill({ status: 500, contentType: "application/json", body: "" });
          return;
        }
      }
      await route.continue();
    });

    const followBtn = page.locator(".user-info button", { hasText: author.username });
    const alert = page.locator('.user-info [role="alert"]');
    const refreshBtn = page.getByRole("button", {
      name: `Refresh follow status for ${author.username}`,
    });

    // 1. 404 TargetMissing on follow + 404 on Refresh never claims recovery or collapses page.
    await followBtn.click();
    await expect(alert).toBeVisible();
    await expect(alert).toContainText(`Could not follow ${author.username}: profile not found.`);
    await expect(followBtn).toContainText(`Follow ${author.username}`);
    expect(followPostCount).toBe(1);

    profileGetMode = "404";
    await refreshBtn.click();
    await expect(alert).toContainText(`Could not follow ${author.username}: profile not found.`);
    await expect(page.locator(".user-info h4")).toHaveText(author.username);
    expect(followPostCount).toBe(1);

    // 2. 500 BEFORE applying change -> unknown outcome, no guessed flag, Refresh recovers unchanged state.
    profileGetMode = "pass";
    followPostMode = "500-before";
    await followBtn.click();
    await expect(alert).toContainText(
      `Could not confirm whether following ${author.username} succeeded`,
    );
    await expect(followBtn).toContainText(`Follow ${author.username}`);
    expect(followPostCount).toBe(2);

    await refreshBtn.click();
    await expect(alert).toHaveCount(0);
    await expect(followBtn).toContainText(`Follow ${author.username}`);
    expect(followPostCount).toBe(2);
    expect(tagsRequests).toBe(0);
    expect(articlesRequests).toBe(0);

    // 3. 500 AFTER applying change -> server persisted follow, no guessed flag, Refresh reconciles to Unfollow.
    followPostMode = "500-after";
    await followBtn.click();
    await expect(alert).toContainText(
      `Could not confirm whether following ${author.username} succeeded`,
    );
    await expect(followBtn).toContainText(`Follow ${author.username}`);
    expect(followPostCount).toBe(3);

    await refreshBtn.click();
    await expect(alert).toHaveCount(0);
    await expect(followBtn).toContainText(`Unfollow ${author.username}`);
    expect(followPostCount).toBe(3);
    expect(tagsRequests).toBe(0);
    expect(articlesRequests).toBe(0);

    // 4. Unfollow lost response (abort after server persisted) + Refresh 500 failure + keyboard Enter recovery.
    await followBtn.click();
    await expect(alert).toContainText(
      `Could not confirm whether unfollowing ${author.username} succeeded`,
    );
    await expect(followBtn).toContainText(`Unfollow ${author.username}`);
    expect(unfollowDeleteCount).toBe(1);

    profileGetMode = "500-once";
    await refreshBtn.click();
    await expect(page.locator(".user-info h4")).toHaveText(author.username);
    await expect(alert).toContainText("Refresh failed");
    await expect(alert).toContainText(`unfollowing ${author.username}`);
    await expect(refreshBtn).toBeEnabled();
    expect(unfollowDeleteCount).toBe(1);

    // Keyboard activation of Refresh via focus + Enter reconciles to Follow and clears feedback.
    await refreshBtn.focus();
    await page.keyboard.press("Enter");
    await expect(alert).toHaveCount(0);
    await expect(followBtn).toContainText(`Follow ${author.username}`);
    expect(unfollowDeleteCount).toBe(1);
    expect(tagsRequests).toBe(0);
    expect(articlesRequests).toBe(0);
  });

  test("Home feed favorite/unfavorite: per-target concurrency, 500 after commit, refresh failure & keyboard recovery, 404, zero /api/tags or feed reloads", async ({
    page,
    request,
  }) => {
    const author = await registerUserApi(request, "sf_feed_author");
    const reader = await registerUserApi(request, "sf_feed_reader");
    const articleA = await createArticleApi(request, author.token, `Feed Card A ${uniqueSuffix()}`);
    const articleB = await createArticleApi(request, author.token, `Feed Card B ${uniqueSuffix()}`);

    await signInBrowser(page, reader);
    await page.goto("/", { waitUntil: "load" });

    const cardA = page.locator(".article-preview", { hasText: articleA.title });
    const cardB = page.locator(".article-preview", { hasText: articleB.title });
    await expect(cardA).toBeVisible();
    await expect(cardB).toBeVisible();
    await expect(page.locator(".sidebar .tag-list .tag-default").first()).toBeVisible();

    const favASeen = deferred<void>();
    const releaseFavA = deferred<void>();
    let postACount = 0;
    let deleteACount = 0;
    let tagsReloads = 0;
    let feedListReloads = 0;
    let getAMode: "500-once" | "pass" = "500-once";

    await page.route("**/api/tags", async (route) => {
      tagsReloads += 1;
      await route.continue();
    });
    await page.route("**/api/articles?*", async (route) => {
      feedListReloads += 1;
      await route.continue();
    });
    await page.route(`**/api/articles/${articleA.slug}/favorite`, async (route) => {
      const method = route.request().method();
      if (method === "POST") {
        postACount += 1;
        favASeen.resolve();
        await releaseFavA.promise;
        const realResp = await route.fetch();
        expect(realResp.status()).toBe(200);
        await route.fulfill({ status: 500, contentType: "application/json", body: "" });
        return;
      }
      if (method === "DELETE") {
        deleteACount += 1;
        await route.fulfill({
          status: 404,
          contentType: "application/json",
          body: JSON.stringify({ errors: { article: ["not found"] } }),
        });
        return;
      }
      await route.continue();
    });
    await page.route(`**/api/articles/${articleA.slug}`, async (route) => {
      if (route.request().method() === "GET" && getAMode === "500-once") {
        getAMode = "pass";
        await route.fulfill({ status: 500, contentType: "application/json", body: "" });
        return;
      }
      await route.continue();
    });

    const favBtnA = cardA.locator("button.pull-xs-right");
    const favBtnB = cardB.locator("button.pull-xs-right");

    // Click A -> disabled while in flight; programmatic second click is ignored (1 write per intent).
    await favBtnA.click();
    await favASeen.promise;
    await expect(favBtnA).toBeDisabled();
    await favBtnA.evaluate((el) => el.dispatchEvent(new MouseEvent("click", { bubbles: true })));
    expect(postACount).toBe(1);

    // Click independent card B while A is still in flight -> NOT dropped; succeeds immediately!
    await favBtnB.click();
    await expect(favBtnB).toHaveClass(/btn-primary/);
    await expect(favBtnB).toContainText("1");
    expect(tagsReloads).toBe(0);

    // Reset feedListReloads counter (B's successful write intentionally invalidated ["articles"]).
    feedListReloads = 0;

    // Release A's 500-after-commit response -> A shows OutcomeUnknown alert without guessing count.
    releaseFavA.resolve();
    const alertA = cardA.locator('[role="alert"]');
    const refreshA = page.getByRole("button", {
      name: `Refresh favorite status for ${articleA.title}`,
    });
    await expect(alertA).toBeVisible();
    await expect(alertA).toContainText(`favoriting "${articleA.title}"`);
    await expect(cardB.locator('[role="alert"]')).toHaveCount(0);
    expect(postACount).toBe(1);

    // First Refresh fails with 500 -> Home feed stays visible, alert shows Refresh failed.
    await refreshA.click();
    await expect(cardA).toBeVisible();
    await expect(cardB).toBeVisible();
    await expect(alertA).toContainText("Refresh failed");
    await expect(refreshA).toBeEnabled();
    expect(postACount).toBe(1);

    // Second Refresh via keyboard Enter recovers to persisted server count 1 without reloading /api/tags or feed list!
    await refreshA.focus();
    await page.keyboard.press("Enter");
    await expect(alertA).toHaveCount(0);
    await expect(favBtnA).toHaveClass(/btn-primary/);
    await expect(favBtnA).toContainText("1");
    expect(postACount).toBe(1);
    expect(tagsReloads).toBe(0);
    expect(feedListReloads).toBe(0);

    // Unfavorite 404 shows action-specific missing-article copy with 1 write and no replay.
    await favBtnA.click();
    await expect(alertA).toContainText(
      `Could not unfavorite "${articleA.title}": article not found.`,
    );
    await expect(favBtnA).toContainText("1");
    expect(deleteACount).toBe(1);
  });

  test("Article detail page: dual action bars disable together, single live region, polite Refreshing status, and recovery", async ({
    page,
    request,
  }) => {
    const author = await registerUserApi(request, "sf_art_author");
    const reader = await registerUserApi(request, "sf_art_reader");
    const article = await createArticleApi(request, author.token, `Detail Social ${uniqueSuffix()}`);

    await signInBrowser(page, reader);
    await page.goto(`/article/${article.slug}`, { waitUntil: "load" });
    await expect(page.locator(".article-page h1")).toHaveText(article.title);

    const favSeen = deferred<void>();
    const releaseFav = deferred<void>();
    const refreshSeen = deferred<void>();
    const releaseRefresh = deferred<void>();
    let favPosts = 0;

    await page.route(`**/api/articles/${article.slug}/favorite`, async (route) => {
      if (route.request().method() === "POST") {
        favPosts += 1;
        favSeen.resolve();
        await releaseFav.promise;
        const realResp = await route.fetch();
        expect(realResp.status()).toBe(200);
        await route.fulfill({ status: 500, contentType: "application/json", body: "" });
        return;
      }
      await route.continue();
    });
    await page.route(`**/api/articles/${article.slug}`, async (route) => {
      if (route.request().method() === "GET") {
        refreshSeen.resolve();
        await releaseRefresh.promise;
      }
      await route.continue();
    });

    const bannerFav = page.locator(".banner button", { hasText: "Favorite Article" });
    const footerFav = page.locator(".article-actions button", { hasText: "Favorite Article" });

    await bannerFav.click();
    await favSeen.promise;

    // Both banner and bottom action bars disable together for the same target.
    await expect(bannerFav).toBeDisabled();
    await expect(footerFav).toBeDisabled();
    expect(favPosts).toBe(1);

    // Release 500 after commit -> strictly ONE alert live region and ONE Refresh button on the page.
    releaseFav.resolve();
    const alerts = page.locator('[role="alert"]');
    await expect(alerts).toHaveCount(1);
    await expect(alerts).toContainText(`favoriting "${article.title}"`);
    await expect(bannerFav).toContainText("Favorite Article 0");
    await expect(footerFav).toContainText("Favorite Article 0");

    // Start Refresh -> polite role="status" with "Refreshing..." and disabled Refresh + Favorite buttons.
    const refreshBtn = page.getByRole("button", {
      name: `Refresh favorite status for ${article.title}`,
    });
    await expect(refreshBtn).toHaveCount(1);
    await refreshBtn.click();
    await refreshSeen.promise;

    const status = page.locator('[role="status"][data-social-feedback="favorite"]');
    await expect(status).toBeVisible();
    await expect(status).toHaveAttribute("aria-live", "polite");
    await expect(status).toContainText(`Refreshing favorite status for "${article.title}"`);
    await expect(refreshBtn).toHaveText("Refreshing...");
    await expect(refreshBtn).toBeDisabled();
    await expect(bannerFav).toBeDisabled();
    await expect(footerFav).toBeDisabled();

    // Complete Refresh -> both action bars update to Unfavorite Article 1 and feedback clears.
    releaseRefresh.resolve();
    await expect(page.locator('[data-social-feedback="favorite"]')).toHaveCount(0);
    await expect(page.locator(".banner button", { hasText: "Unfavorite Article 1" })).toBeVisible();
    await expect(
      page.locator(".article-actions button", { hasText: "Unfavorite Article 1" }),
    ).toBeVisible();
    expect(favPosts).toBe(1);
  });

  test("Navigation, late replies, and independent reader switch clear stale feedback and show true reader-specific flags", async ({
    page,
    request,
  }) => {
    const author = await registerUserApi(request, "sf_iso_author");
    const readerA = await registerUserApi(request, "sf_iso_reader_a");
    const readerB = await registerUserApi(request, "sf_iso_reader_b");
    const article1 = await createArticleApi(request, author.token, `Iso One ${uniqueSuffix()}`);
    const article2 = await createArticleApi(request, author.token, `Iso Two ${uniqueSuffix()}`);

    await signInBrowser(page, readerA);
    await page.goto(`/article/${article1.slug}`, { waitUntil: "load" });
    await expect(page.locator(".article-page h1")).toHaveText(article1.title);

    // 1. Start favorite write on article1 (commits on server), navigate to article2 before 500 arrives.
    const writeSeen = deferred<void>();
    const releaseWrite = deferred<void>();
    let interceptPost = true;
    await page.route(`**/api/articles/${article1.slug}/favorite`, async (route) => {
      if (route.request().method() === "POST" && interceptPost) {
        interceptPost = false;
        const realResp = await route.fetch();
        expect(realResp.status()).toBe(200);
        writeSeen.resolve();
        await releaseWrite.promise;
        await route.fulfill({ status: 500, contentType: "application/json", body: "" });
        return;
      }
      if (route.request().method() === "DELETE") {
        await route.fulfill({ status: 500, contentType: "application/json", body: "" });
        return;
      }
      await route.continue();
    });

    await page.locator(".banner button", { hasText: "Favorite Article 0" }).click();
    await writeSeen.promise;

    // Navigate away via SPA links (no full page reload) while readerA's write is still in flight.
    await page.click('nav a[href="/"]');
    await expect(page.locator(".article-preview h1", { hasText: article2.title })).toBeVisible();
    await page.locator(".article-preview h1", { hasText: article2.title }).click();
    await expect(page).toHaveURL(new RegExp(`/article/${article2.slug}$`));
    await expect(page.locator(".article-page h1")).toHaveText(article2.title);

    // Deliver late 500 for article1 in the SAME JS runtime -> dropped cleanly with zero stale alerts.
    releaseWrite.resolve();
    await page.waitForTimeout(150);
    await expect(page.locator('[data-social-feedback]')).toHaveCount(0);

    // 2. Navigate back to article1 via SPA -> sees persisted Unfavorite Article 1; trigger 500 on Unfavorite + gate Refresh.
    await page.click('nav a[href="/"]');
    await expect(page.locator(".article-preview h1", { hasText: article1.title })).toBeVisible();
    await page.locator(".article-preview h1", { hasText: article1.title }).click();
    await expect(page).toHaveURL(new RegExp(`/article/${article1.slug}$`));
    await expect(page.locator(".banner button", { hasText: "Unfavorite Article 1" })).toBeVisible();

    await page.locator(".banner button", { hasText: "Unfavorite Article 1" }).click();
    await expect(page.locator('[role="alert"][data-social-feedback="favorite"]')).toBeVisible();

    const lateRefreshSeen = deferred<void>();
    const releaseLateRefresh = deferred<void>();
    let holdNextGet = true;
    await page.route(`**/api/articles/${article1.slug}`, async (route) => {
      if (route.request().method() === "GET" && holdNextGet) {
        holdNextGet = false;
        const realResp = await route.fetch();
        const body = await realResp.text();
        lateRefreshSeen.resolve();
        await releaseLateRefresh.promise;
        await route.fulfill({
          status: realResp.status(),
          contentType: "application/json",
          body,
        });
        return;
      }
      await route.continue();
    });

    await page
      .getByRole("button", { name: `Refresh favorite status for ${article1.title}` })
      .click();
    await lateRefreshSeen.promise;

    // Switch to independent readerB via SPA navigation while readerA's Refresh GET is still in flight!
    await signOutViaSpa(page);
    await signInViaSpa(page, readerB);
    await expect(page.locator(".article-preview h1", { hasText: article1.title })).toBeVisible();
    await page.locator(".article-preview h1", { hasText: article1.title }).click();
    await expect(page).toHaveURL(new RegExp(`/article/${article1.slug}$`));
    await expect(page.locator(".article-page h1")).toHaveText(article1.title);

    // Release readerA's late refresh (carrying favorited=true for readerA) in the SAME JS runtime!
    releaseLateRefresh.resolve();
    await page.waitForTimeout(150);

    await expect(page.locator('[data-social-feedback]')).toHaveCount(0);
    await expect(page.locator(".banner button", { hasText: "Favorite Article 1" })).toBeVisible();
    await expect(page.locator(".banner button", { hasText: "Unfavorite Article" })).toHaveCount(0);
    await expect(
      page.locator(".banner button", { hasText: `Follow ${author.username}` }),
    ).toBeVisible();
  });

  test("Preserves Register navigation for guests and Login navigation on 401 Unauthorized", async ({
    page,
    request,
  }) => {
    const author = await registerUserApi(request, "sf_auth_author");
    const reader = await registerUserApi(request, "sf_auth_reader");
    const article = await createArticleApi(request, author.token, `Auth Social ${uniqueSuffix()}`);

    // Guest click on Follow redirects to /register with zero write calls.
    let writeCalls = 0;
    await page.route(`**/api/profiles/${author.username}/follow`, async (route) => {
      writeCalls += 1;
      await route.fulfill({
        status: 401,
        contentType: "application/json",
        body: JSON.stringify({ errors: { token: ["is invalid"] } }),
      });
    });

    await page.goto(`/article/${article.slug}`, { waitUntil: "load" });
    await page.locator(".banner button", { hasText: `Follow ${author.username}` }).click();
    await expect(page).toHaveURL(/\/register$/);
    expect(writeCalls).toBe(0);

    // Signed-in user getting 401 on Follow redirects to /login and leaves zero stale feedback.
    await signInBrowser(page, reader);
    await page.goto(`/profile/${author.username}`, { waitUntil: "load" });
    await page.locator(".user-info button", { hasText: `Follow ${author.username}` }).click();
    await expect(page).toHaveURL(/\/login$/);
    await expect(page.locator('[data-social-feedback]')).toHaveCount(0);
    expect(writeCalls).toBe(1);
  });
});
