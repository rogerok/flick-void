import { test, expect, type APIRequestContext, type Locator, type Page } from "@playwright/test";

const BASE_URL = process.env.BASE_URL ?? "http://127.0.0.1:8039";
const HARNESS_URL = process.env.HARNESS_URL ?? "http://127.0.0.1:8040";

const CONDUIT_ICON_CLASSES = [
  "ion-compose",
  "ion-gear-a",
  "ion-heart",
  "ion-edit",
  "ion-trash-a",
  "ion-plus-round",
  "ion-close-round",
] as const;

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
        tagList: ["offline-icons"],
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
): Promise<void> {
  const resp = await request.post(`${BASE_URL}/api/articles/${slug}/comments`, {
    headers: { Authorization: `Token ${token}` },
    data: { comment: { body } },
  });
  expect(resp.status()).toBe(201);
}

async function blockExternalRequests(page: Page): Promise<string[]> {
  const blocked: string[] = [];
  await page.route("**/*", async (route) => {
    const url = new URL(route.request().url());
    const isLocalHost = url.hostname === "127.0.0.1" || url.hostname === "localhost";
    const isNetworkScheme = url.protocol === "http:" || url.protocol === "https:";
    if (isNetworkScheme && !isLocalHost) {
      blocked.push(route.request().url());
      await route.abort("blockedbyclient");
      return;
    }
    await route.continue();
  });
  return blocked;
}

async function signInBrowser(page: Page, user: CreatedUser): Promise<void> {
  await page.goto("/login", { waitUntil: "load" });
  await page.fill('input[name="email"]', user.email);
  await page.fill('input[name="password"]', user.password);
  await page.click('button[type="submit"]');
  await expect(page.locator(`nav a[href="/profile/${user.username}"]`)).toBeVisible();
}

async function assertNoExternalLinksInDocument(page: Page): Promise<void> {
  const forbiddenLinks = await page.evaluate(() => {
    return Array.from(document.querySelectorAll("link")).flatMap((link) => {
      const href = link.getAttribute("href") ?? "";
      if (
        href.startsWith("//") ||
        href.includes("ionicframework.com") ||
        /^https?:\/\//i.test(href)
      ) {
        return [href];
      }
      return [];
    });
  });
  expect(forbiddenLinks).toEqual([]);
}

async function assertRenderedIconBox(locator: Locator, label: string): Promise<void> {
  await expect(locator, `${label} should be visible`).toBeVisible();
  const box = await locator.boundingBox();
  expect(box, `${label} should have a bounding box`).not.toBeNull();
  expect(box!.width, `${label} width`).toBeGreaterThanOrEqual(8);
  expect(box!.height, `${label} height`).toBeGreaterThanOrEqual(8);

  const styles = await locator.evaluate((el) => {
    const cs = getComputedStyle(el);
    return {
      color: cs.color,
      backgroundColor: cs.backgroundColor,
      maskImage: cs.maskImage || cs.webkitMaskImage || "",
    };
  });
  expect(styles.maskImage, `${label} should use inline SVG mask`).toContain("data:image/svg+xml");
  expect(styles.backgroundColor, `${label} should not be transparent`).not.toBe("rgba(0, 0, 0, 0)");
  expect(styles.backgroundColor, `${label} should inherit currentColor`).toBe(styles.color);
}

async function assertAllIconClassesSelfHosted(page: Page): Promise<void> {
  const results = await page.evaluate((classes) => {
    const host = document.createElement("div");
    host.style.fontSize = "16px";
    host.style.position = "fixed";
    host.style.top = "0";
    host.style.left = "0";
    host.style.opacity = "0";
    host.style.pointerEvents = "none";
    document.body.appendChild(host);

    const parser = new DOMParser();
    try {
      return classes.map((cls) => {
        const el = document.createElement("i");
        el.className = cls;
        host.appendChild(el);
        const rect = el.getBoundingClientRect();
        const cs = getComputedStyle(el);
        const maskImage = cs.maskImage || cs.webkitMaskImage || "";
        const match = maskImage.match(/url\((?:(["'])data:image\/svg\+xml,([\s\S]*?)\1|data:image\/svg\+xml,([^)]+))\)/);
        let svgRoot: string | null = null;
        let hasParseError = true;
        const encodedPayload = match ? (match[2] ?? match[3] ?? "") : "";
        if (encodedPayload) {
          const decoded = decodeURIComponent(encodedPayload);
          const doc = parser.parseFromString(decoded, "image/svg+xml");
          svgRoot = doc.documentElement?.tagName ?? null;
          hasParseError = doc.querySelector("parsererror") !== null;
        }
        return {
          cls,
          width: rect.width,
          height: rect.height,
          maskImage,
          backgroundColor: cs.backgroundColor,
          color: cs.color,
          svgRoot,
          hasParseError,
        };
      });
    } finally {
      host.remove();
    }
  }, [...CONDUIT_ICON_CLASSES]);

  for (const item of results) {
    expect(item.width, `${item.cls} width`).toBeGreaterThanOrEqual(8);
    expect(item.height, `${item.cls} height`).toBeGreaterThanOrEqual(8);
    expect(item.maskImage, `${item.cls} maskImage`).toContain("data:image/svg+xml");
    expect(item.backgroundColor, `${item.cls} currentColor`).toBe(item.color);
    expect(item.svgRoot, `${item.cls} SVG root`).toBe("svg");
    expect(item.hasParseError, `${item.cls} valid SVG`).toBe(false);
  }
}

test.describe("Issue #300: Self-hosted local Ionicons offline regression", () => {
  test("built index.html and submit-harness.html serve zero external Ionicons CDN links and bundle all 7 icon classes", async ({
    page,
    request,
  }) => {
    const blocked = await blockExternalRequests(page);

    for (const url of [`${BASE_URL}/`, `${HARNESS_URL}/submit-harness.html`]) {
      const htmlResp = await request.get(url);
      expect(htmlResp.status()).toBe(200);
      const html = await htmlResp.text();
      expect(html).not.toContain("ionicframework.com");
      expect(html).not.toMatch(/<link[^>]+href=["']\/\//i);

      await page.goto(url, { waitUntil: "load" });
      await assertNoExternalLinksInDocument(page);
      await assertAllIconClassesSelfHosted(page);
    }

    expect(blocked).toEqual([]);
  });

  test("all 7 ion-* icons render with non-zero bounding boxes across Conduit routes completely offline", async ({
    browser,
    request,
  }) => {
    const author = await registerUserApi(request, "t300author");
    const reader = await registerUserApi(request, "t300reader");
    const slug = await createArticleApi(request, author.token, "Issue 300 Offline Icons Article");
    await postCommentApi(request, author.token, slug, "Author comment with trash icon");

    const authorContext = await browser.newContext({ baseURL: BASE_URL });
    const authorPage = await authorContext.newPage();
    const authorBlocked = await blockExternalRequests(authorPage);

    try {
      await signInBrowser(authorPage, author);
      await assertNoExternalLinksInDocument(authorPage);

      // Navbar icons: ion-compose and ion-gear-a
      await assertRenderedIconBox(authorPage.locator("nav a.nav-link i.ion-compose"), "navbar ion-compose");
      await assertRenderedIconBox(authorPage.locator("nav a.nav-link i.ion-gear-a"), "navbar ion-gear-a");

      // Home feed favorite button: ion-heart
      await authorPage.goto("/", { waitUntil: "load" });
      const feedArticle = authorPage.locator(".article-preview", {
        hasText: "Issue 300 Offline Icons Article",
      });
      await assertRenderedIconBox(feedArticle.locator("button i.ion-heart"), "home feed ion-heart");

      // Editor tag-remove control: ion-close-round (previously collapsed to 0x0 offline)
      await authorPage.goto("/editor", { waitUntil: "load" });
      const tagInput = authorPage.locator('input[name="tags"]');
      await expect(tagInput).toBeVisible();
      await tagInput.fill("offline-tag");
      await tagInput.press("Enter");
      const tagPill = authorPage.locator(".editor-page .tag-list .tag-pill", {
        hasText: "offline-tag",
      });
      await expect(tagPill).toBeVisible();
      const removeTagBtn = tagPill.locator("button");
      const removeTagBox = await removeTagBtn.boundingBox();
      expect(removeTagBox).not.toBeNull();
      expect(removeTagBox!.width).toBeGreaterThanOrEqual(8);
      expect(removeTagBox!.height).toBeGreaterThanOrEqual(8);
      await assertRenderedIconBox(tagPill.locator("i.ion-close-round"), "editor tag ion-close-round");
      await removeTagBtn.click();
      await expect(tagPill).toHaveCount(0);

      // Article page (as author): ion-edit, ion-trash-a (banner + comment mod-options)
      await authorPage.goto(`/article/${slug}`, { waitUntil: "load" });
      await assertRenderedIconBox(
        authorPage.locator(".article-page .banner a i.ion-edit"),
        "article banner ion-edit",
      );
      await assertRenderedIconBox(
        authorPage.locator(".article-page .banner button i.ion-trash-a"),
        "article banner ion-trash-a",
      );
      const commentCard = authorPage.locator(".card:not(.comment-form)", {
        hasText: "Author comment with trash icon",
      });
      await assertRenderedIconBox(
        commentCard.locator("span.mod-options i.ion-trash-a"),
        "comment mod-options ion-trash-a",
      );

      // Own profile page: ion-gear-a
      await authorPage.goto(`/profile/${author.username}`, { waitUntil: "load" });
      await assertRenderedIconBox(
        authorPage.locator(".profile-page .user-info a.action-btn i.ion-gear-a"),
        "profile settings ion-gear-a",
      );

      expect(authorBlocked).toEqual([]);
    } finally {
      await authorContext.close();
    }

    // Second user viewing author's article & profile: ion-plus-round and ion-heart
    const readerContext = await browser.newContext({ baseURL: BASE_URL });
    const readerPage = await readerContext.newPage();
    const readerBlocked = await blockExternalRequests(readerPage);

    try {
      await signInBrowser(readerPage, reader);
      await readerPage.goto(`/article/${slug}`, { waitUntil: "load" });
      await assertRenderedIconBox(
        readerPage.locator(".article-page .banner button i.ion-plus-round"),
        "article banner follow ion-plus-round",
      );
      await assertRenderedIconBox(
        readerPage.locator(".article-page .banner button i.ion-heart"),
        "article banner favorite ion-heart",
      );

      await readerPage.goto(`/profile/${author.username}`, { waitUntil: "load" });
      await assertRenderedIconBox(
        readerPage.locator(".profile-page .user-info button i.ion-plus-round"),
        "profile follow ion-plus-round",
      );

      expect(readerBlocked).toEqual([]);
    } finally {
      await readerContext.close();
    }
  });
});
