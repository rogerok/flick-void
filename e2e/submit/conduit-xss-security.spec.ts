import { test, expect, type APIRequestContext, type Locator, type Page } from "@playwright/test";

const BASE_URL = process.env.BASE_URL ?? "http://127.0.0.1:8039";

interface CreatedUser {
  username: string;
  email: string;
  password: string;
  token: string;
}

interface XssWatch {
  dialogs: string[];
  pageErrors: string[];
  assertClean: (contextLabel: string) => Promise<void>;
}

let seq = 0;
function uniqueSuffix(): string {
  seq += 1;
  return `${Date.now()}-${seq}-${Math.random().toString(36).slice(2, 6)}`;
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

async function updateUserImageApi(
  request: APIRequestContext,
  token: string,
  image: string,
): Promise<void> {
  const resp = await request.put(`${BASE_URL}/api/user`, {
    headers: { Authorization: `Token ${token}` },
    data: { user: { image } },
  });
  expect(resp.status()).toBe(200);
  const body = await resp.json();
  expect(body.user.image).toBe(image);
}

async function createArticleApi(
  request: APIRequestContext,
  token: string,
  article: { title: string; description: string; body: string; tagList?: string[] },
): Promise<string> {
  const resp = await request.post(`${BASE_URL}/api/articles`, {
    headers: { Authorization: `Token ${token}` },
    data: {
      article: {
        title: article.title,
        description: article.description,
        body: article.body,
        tagList: article.tagList ?? ["xss-security"],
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

/**
 * Installs execution detectors (`dialog`, `pageerror`, and `window.__xssTriggered` canary)
 * and deterministically aborts external non-local network requests so broken image URLs
 * immediately attempt error dispatch without relying on external DNS.
 */
async function installXssWatch(page: Page): Promise<XssWatch> {
  const dialogs: string[] = [];
  const pageErrors: string[] = [];

  await page.addInitScript(() => {
    delete (window as unknown as Record<string, unknown>).__xssTriggered;
  });

  page.on("dialog", async (dialog) => {
    dialogs.push(`${dialog.type()}: ${dialog.message()}`);
    await dialog.dismiss();
  });

  page.on("pageerror", (error) => {
    pageErrors.push(error.message);
  });

  await page.route("**/*", async (route) => {
    const url = new URL(route.request().url());
    const isLocalHost = url.hostname === "127.0.0.1" || url.hostname === "localhost";
    const isNetworkScheme = url.protocol === "http:" || url.protocol === "https:";
    if (isNetworkScheme && !isLocalHost) {
      await route.fulfill({ status: 404, body: "" });
      return;
    }
    await route.continue();
  });

  return {
    dialogs,
    pageErrors,
    async assertClean(contextLabel: string): Promise<void> {
      const triggered = await page.evaluate(
        () => (window as unknown as Record<string, unknown>).__xssTriggered,
      );
      expect(triggered, `${contextLabel}: window.__xssTriggered must remain undefined`).toBeUndefined();
      expect(dialogs, `${contextLabel}: unexpected browser dialog`).toEqual([]);
      expect(pageErrors, `${contextLabel}: unexpected unhandled pageerror`).toEqual([]);
    },
  };
}

async function signInBrowser(page: Page, user: CreatedUser): Promise<void> {
  await page.goto("/login", { waitUntil: "load" });
  await page.fill('input[name="email"]', user.email);
  await page.fill('input[name="password"]', user.password);
  await page.click('button[type="submit"]');
  await expect(page.locator(`nav a[href="/profile/${user.username}"]`)).toBeVisible();
}

interface DomXssAudit {
  scriptCount: number;
  iframeCount: number;
  eventHandlerAttrs: Array<{ tag: string; attr: string; value: string }>;
  dangerousUrls: Array<{ tag: string; attr: string; value: string }>;
}

/**
 * Audits a rendered DOM subtree for injected executable markup:
 * - zero `<script>` and `<iframe>` elements
 * - zero inline `on*` event handler attributes (e.g., `onerror`, `onload`, `onmouseover`)
 * - zero `javascript:`, `vbscript:`, or `data:text/html` URL attributes (`href`, `src`, etc.)
 */
async function auditContainerForXssDom(container: Locator, label: string): Promise<void> {
  await expect(container, `${label}: container should be visible`).toBeVisible();
  const audit: DomXssAudit = await container.evaluate((root) => {
    const elements = [root, ...Array.from(root.querySelectorAll("*"))];
    const eventHandlerAttrs: Array<{ tag: string; attr: string; value: string }> = [];
    const dangerousUrls: Array<{ tag: string; attr: string; value: string }> = [];
    const urlAttrs = ["href", "src", "xlink:href", "action", "formaction", "srcdoc"];

    for (const el of elements) {
      for (const attr of el.getAttributeNames()) {
        const lowerAttr = attr.toLowerCase();
        const rawValue = el.getAttribute(attr) ?? "";
        if (lowerAttr.startsWith("on")) {
          eventHandlerAttrs.push({ tag: el.tagName.toLowerCase(), attr, value: rawValue });
        }
        if (urlAttrs.includes(lowerAttr)) {
          if (lowerAttr === "srcdoc") {
            dangerousUrls.push({ tag: el.tagName.toLowerCase(), attr, value: rawValue });
            continue;
          }
          const normalized = rawValue.replace(/[\u0000-\u0020]+/g, "").toLowerCase();
          if (
            normalized.startsWith("javascript:") ||
            normalized.startsWith("vbscript:") ||
            normalized.startsWith("data:text/html")
          ) {
            dangerousUrls.push({ tag: el.tagName.toLowerCase(), attr, value: rawValue });
          }
        }
      }
    }

    return {
      scriptCount: root.querySelectorAll("script").length,
      iframeCount: root.querySelectorAll("iframe").length,
      eventHandlerAttrs,
      dangerousUrls,
    };
  });

  expect(audit.scriptCount, `${label}: injected <script> elements`).toBe(0);
  expect(audit.iframeCount, `${label}: injected <iframe> elements`).toBe(0);
  expect(audit.eventHandlerAttrs, `${label}: injected on* event handlers`).toEqual([]);
  expect(audit.dangerousUrls, `${label}: dangerous URL attributes`).toEqual([]);
}

const MARKDOWN_XSS_PAYLOADS = [
  {
    name: "raw script tag",
    payload: "<script>window.__xssTriggered=1</script>",
  },
  {
    name: "img onerror handler",
    payload: '<img src="x" onerror="window.__xssTriggered=1">',
  },
  {
    name: "svg onload handler",
    payload: '<svg onload="window.__xssTriggered=1"></svg>',
  },
  {
    name: "iframe srcdoc script",
    payload: '<iframe srcdoc="<script>window.__xssTriggered=1</script>"></iframe>',
  },
  {
    name: "raw anchor javascript href",
    payload: '<a href="javascript:window.__xssTriggered=1">raw-js-link</a>',
  },
  {
    name: "markdown link javascript href",
    payload: "[md-js-link](javascript:window.__xssTriggered=1)",
  },
  {
    name: "markdown link mixed-case javascript href",
    payload: "[md-mixed-js-link](JaVaScRiPt:window.__xssTriggered=1)",
  },
  {
    name: "markdown link data text/html href",
    payload: "[md-data-link](data:text/html,<script>window.__xssTriggered=1</script>)",
  },
  {
    name: "div onmouseover handler",
    payload: '<div onmouseover="window.__xssTriggered=1">hover-probe</div>',
  },
] as const;

const AVATAR_XSS_PAYLOADS = [
  {
    name: "javascript protocol alert",
    payload: "javascript:alert(1)",
    expectFallbackAvatar: true,
  },
  {
    name: "javascript protocol canary",
    payload: "javascript:window.__xssTriggered=1",
    expectFallbackAvatar: true,
  },
  {
    name: "data text/html script URI",
    payload: "data:text/html,<script>window.__xssTriggered=1</script>",
    expectFallbackAvatar: true,
  },
  {
    name: "onerror attribute breakout",
    payload: 'https://example.test/avatar.png"onerror="window.__xssTriggered=1',
    expectFallbackAvatar: false,
  },
  {
    name: "onload attribute breakout",
    payload: 'https://example.test/avatar.png"onload="window.__xssTriggered=1',
    expectFallbackAvatar: false,
  },
] as const;

test.describe("Issue #326: Browser XSS security regressions (CI fullstack coverage)", () => {
  test("Markdown article body neutralizes script, event-handler, iframe, and javascript: href payloads on /article/:slug", async ({
    page,
    request,
  }) => {
    const watch = await installXssWatch(page);
    const author = await registerUserApi(request, "xssmd");
    const sentinel = `md-sentinel-${uniqueSuffix()}`;

    const markdownBody = [
      `Before ${sentinel}`,
      "",
      "**Safe bold markdown** and [safe-https-link](https://example.test/safe)",
      "",
      ...MARKDOWN_XSS_PAYLOADS.map(({ name, payload }) => `- ${name}: ${payload}`),
      "",
      `After ${sentinel}`,
    ].join("\n");

    const slug = await createArticleApi(request, author.token, {
      title: `Markdown XSS ${sentinel}`,
      description: "Markdown sanitization regression",
      body: markdownBody,
    });

    await page.goto(`/article/${slug}`, { waitUntil: "load" });
    const articleContent = page.locator(".article-content");
    await expect(articleContent).toBeVisible();
    await expect(articleContent).toContainText(`Before ${sentinel}`);
    await expect(articleContent).toContainText(`After ${sentinel}`);
    await expect(articleContent.locator("strong")).toContainText("Safe bold markdown");
    await expect(
      articleContent.locator('a[href="https://example.test/safe"]'),
    ).toContainText("safe-https-link");

    await auditContainerForXssDom(articleContent, "article Markdown body");

    // Verify markdown-parsed link labels rendered without dangerous hrefs.
    await expect(articleContent).toContainText("md-js-link");
    await expect(articleContent).toContainText("md-mixed-js-link");
    await expect(articleContent).toContainText("md-data-link");
    const renderedLinks = articleContent.locator("a");
    const linkCount = await renderedLinks.count();
    for (let i = 0; i < linkCount; i += 1) {
      const href = (await renderedLinks.nth(i).getAttribute("href")) ?? "";
      const normalized = href.replace(/[\u0000-\u0020]+/g, "").toLowerCase();
      expect(normalized.startsWith("javascript:")).toBe(false);
      expect(normalized.startsWith("data:text/html")).toBe(false);
    }

    await watch.assertClean("Markdown article body");
  });

  test("Article title and description neutralize XSS payloads on home feed, profile feed, and article detail banner", async ({
    page,
    request,
  }) => {
    const watch = await installXssWatch(page);
    const author = await registerUserApi(request, "xsstitle");
    const sentinel = `meta_sentinel_${uniqueSuffix()}`;

    const rawTitle = `Title ${sentinel} <script>window.__xssTriggered=1</script> <img src=x onerror="window.__xssTriggered=1">`;
    const rawDescription =
      `Desc ${sentinel} <script>window.__xssTriggered=1</script> ` +
      `<img src=x onerror="window.__xssTriggered=1"> ` +
      `<svg onload="window.__xssTriggered=1"></svg> ` +
      `<a href="javascript:window.__xssTriggered=1">click</a>`;

    const slug = await createArticleApi(request, author.token, {
      title: rawTitle,
      description: rawDescription,
      body: "Plain body text.",
    });

    // 1. Home global feed preview list
    await page.goto("/", { waitUntil: "load" });
    const homePreview = page.locator(".article-preview", { hasText: sentinel }).first();
    await expect(homePreview).toBeVisible();
    await expect(homePreview.locator("h1")).toContainText("<script>window.__xssTriggered=1</script>");
    await expect(homePreview.locator("p")).toContainText('<img src=x onerror="window.__xssTriggered=1">');
    await auditContainerForXssDom(homePreview, "home feed article preview");
    await watch.assertClean("home feed title and description");

    // 2. Profile page preview list
    await page.goto(`/profile/${author.username}`, { waitUntil: "load" });
    const profilePreview = page.locator(".article-preview", { hasText: sentinel }).first();
    await expect(profilePreview).toBeVisible();
    await expect(profilePreview.locator("p")).toContainText(sentinel);
    await auditContainerForXssDom(profilePreview, "profile article preview");
    await watch.assertClean("profile feed title and description");

    // 3. Article detail banner
    await page.goto(`/article/${slug}`, { waitUntil: "load" });
    const banner = page.locator(".article-page .banner");
    await expect(banner.locator("h1")).toContainText("<script>window.__xssTriggered=1</script>");
    await auditContainerForXssDom(banner, "article detail banner");
    await watch.assertClean("article detail title banner");
  });

  test("Comment body neutralizes XSS payloads on /article/:slug", async ({ page, request }) => {
    const watch = await installXssWatch(page);
    const author = await registerUserApi(request, "xsscomment");
    const sentinel = `comment_sentinel_${uniqueSuffix()}`;
    const slug = await createArticleApi(request, author.token, {
      title: `Comment XSS ${sentinel}`,
      description: "Comment XSS check",
      body: "Article body for comment XSS test.",
    });

    const commentPayload =
      `Comment ${sentinel} <script>window.__xssTriggered=1</script> ` +
      `<img src=x onerror="window.__xssTriggered=1"> ` +
      `<svg onload="window.__xssTriggered=1"></svg> ` +
      `<a href="javascript:window.__xssTriggered=1">click</a>`;
    await postCommentApi(request, author.token, slug, commentPayload);

    await page.goto(`/article/${slug}`, { waitUntil: "load" });
    const commentCard = page.locator(".card:not(.comment-form)", { hasText: sentinel });
    await expect(commentCard).toBeVisible();
    await expect(commentCard.locator(".card-text")).toContainText(
      "<script>window.__xssTriggered=1</script>",
    );
    await expect(commentCard.locator(".card-text")).toContainText(
      '<img src=x onerror="window.__xssTriggered=1">',
    );

    await auditContainerForXssDom(commentCard, "rendered comment card");
    await watch.assertClean("comment body");
  });

  for (const { name, payload, expectFallbackAvatar } of AVATAR_XSS_PAYLOADS) {
    test(`Avatar URL (${name}) renders safely across navbar, article banner, comment form/card, and profile`, async ({
      page,
      request,
    }) => {
      const watch = await installXssWatch(page);
      const user = await registerUserApi(request, "xssavatar");
      await updateUserImageApi(request, user.token, payload);

      const sentinel = `avatar_sentinel_${uniqueSuffix()}`;
      const slug = await createArticleApi(request, user.token, {
        title: `Avatar XSS ${sentinel}`,
        description: "Avatar URL XSS check",
        body: "Avatar URL safety verification.",
      });
      await postCommentApi(request, user.token, slug, `Avatar comment ${sentinel}`);

      await signInBrowser(page, user);

      // Wait for an image element to settle its load/error lifecycle so any injected
      // onload/onerror handler would have fired before assertions run.
      const waitForImageSettled = async (img: Locator, label: string): Promise<void> => {
        await expect(img, `${label}: avatar visible`).toBeVisible();
        await expect
          .poll(() => img.evaluate((el) => (el as HTMLImageElement).complete), {
            message: `${label}: avatar image load/error did not settle`,
          })
          .toBe(true);
      };

      // 1. Navbar user avatar
      const navbar = page.locator("nav.navbar");
      const navAvatar = navbar.locator("img.user-pic");
      await waitForImageSettled(navAvatar, `navbar avatar (${name})`);
      if (expectFallbackAvatar) {
        await expect(navAvatar).toHaveAttribute("src", "/default-avatar.svg");
      }
      await auditContainerForXssDom(navbar, `navbar avatar (${name})`);

      // 2. Home feed preview author avatar
      const homePreview = page.locator(".article-preview", { hasText: sentinel }).first();
      const homePreviewAvatar = homePreview.locator(".article-meta img").first();
      await waitForImageSettled(homePreviewAvatar, `home preview avatar (${name})`);
      if (expectFallbackAvatar) {
        await expect(homePreviewAvatar).toHaveAttribute("src", "/default-avatar.svg");
      }
      await auditContainerForXssDom(homePreview, `home preview avatar (${name})`);

      // 3. Article banner author avatar, comment form avatar, and comment author avatar
      await page.goto(`/article/${slug}`, { waitUntil: "load" });
      const bannerAvatar = page.locator(".article-page .banner .article-meta img").first();
      await waitForImageSettled(bannerAvatar, `article banner avatar (${name})`);
      const commentFormAvatar = page.locator(".comment-form img.comment-author-img");
      await waitForImageSettled(commentFormAvatar, `comment form avatar (${name})`);
      const commentCard = page.locator(".card:not(.comment-form)", { hasText: sentinel });
      const commentAuthorAvatar = commentCard.locator("img.comment-author-img");
      await waitForImageSettled(commentAuthorAvatar, `comment author avatar (${name})`);

      if (expectFallbackAvatar) {
        await expect(bannerAvatar).toHaveAttribute("src", "/default-avatar.svg");
        await expect(commentFormAvatar).toHaveAttribute("src", "/default-avatar.svg");
        await expect(commentAuthorAvatar).toHaveAttribute("src", "/default-avatar.svg");
      }

      await auditContainerForXssDom(page.locator(".article-page"), `article page avatars (${name})`);

      // 4. Profile page user avatar
      await page.goto(`/profile/${user.username}`, { waitUntil: "load" });
      const profileAvatar = page.locator(".profile-page .user-info img.user-img");
      await waitForImageSettled(profileAvatar, `profile avatar (${name})`);
      if (expectFallbackAvatar) {
        await expect(profileAvatar).toHaveAttribute("src", "/default-avatar.svg");
      }
      await auditContainerForXssDom(
        page.locator(".profile-page .user-info"),
        `profile avatar (${name})`,
      );

      await watch.assertClean(`avatar URL (${name})`);
    });
  }
});
