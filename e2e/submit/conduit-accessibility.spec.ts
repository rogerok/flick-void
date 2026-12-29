import {
  test,
  expect,
  type APIRequestContext,
  type BrowserContext,
  type Page,
} from "@playwright/test";

const BASE_URL = process.env.BASE_URL ?? "http://127.0.0.1:8039";

interface CreatedUser {
  username: string;
  email: string;
  password: string;
  token: string;
}

interface AxNode {
  ignored?: boolean;
  role?: { value?: string };
  name?: { value?: string };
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
  tags: string[],
): Promise<string> {
  const resp = await request.post(`${BASE_URL}/api/articles`, {
    headers: { Authorization: `Token ${token}` },
    data: {
      article: {
        title,
        description: `Description for ${title}`,
        body: `Body content for ${title}`,
        tagList: tags,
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

async function signInBrowser(page: Page, user: CreatedUser): Promise<void> {
  await page.goto("/login", { waitUntil: "load" });
  await page.fill('input[name="email"]', user.email);
  await page.fill('input[name="password"]', user.password);
  await page.click('button[type="submit"]');
  await expect(page.locator(`nav a[href="/profile/${user.username}"]`)).toBeVisible();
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

async function auditRouteAccessibility(
  context: BrowserContext,
  page: Page,
  routeLabel: string,
): Promise<void> {
  // 1. Main landmark must exist in DOM and AX tree.
  const mainCount = await page.locator('main, [role="main"]').count();
  expect(mainCount, `${routeLabel}: expected a <main> or [role="main"] landmark`).toBeGreaterThanOrEqual(
    1,
  );

  // 2. DOM check for unlabeled inputs/textareas, unnamed buttons, and empty-name links.
  const domAudit = await page.evaluate(() => {
    const unlabeledInputs: string[] = [];
    for (const el of Array.from(document.querySelectorAll("input, textarea"))) {
      if (el instanceof HTMLInputElement && el.type === "hidden") continue;
      const ariaLabel = el.getAttribute("aria-label")?.trim() ?? "";
      const ariaLabelledBy = el.getAttribute("aria-labelledby")?.trim() ?? "";
      const id = el.getAttribute("id");
      const hasLabelFor = Boolean(id && document.querySelector(`label[for="${CSS.escape(id)}"]`));
      const insideLabel = Boolean(el.closest("label"));
      if (!ariaLabel && !ariaLabelledBy && !hasLabelFor && !insideLabel) {
        unlabeledInputs.push(el.outerHTML.slice(0, 140));
      }
    }

    const unnamedButtons: string[] = [];
    for (const btn of Array.from(document.querySelectorAll("button"))) {
      const ariaLabel = btn.getAttribute("aria-label")?.trim() ?? "";
      const ariaLabelledBy = btn.getAttribute("aria-labelledby")?.trim() ?? "";
      const text = btn.textContent?.trim() ?? "";
      if (!ariaLabel && !ariaLabelledBy && !text) {
        unnamedButtons.push(btn.outerHTML.slice(0, 140));
      }
    }

    const emptyLinks: string[] = [];
    for (const link of Array.from(document.querySelectorAll("a[href]"))) {
      const ariaHidden = link.getAttribute("aria-hidden") === "true";
      if (ariaHidden) continue;
      const ariaLabel = link.getAttribute("aria-label")?.trim() ?? "";
      const ariaLabelledBy = link.getAttribute("aria-labelledby")?.trim() ?? "";
      const text = link.textContent?.trim() ?? "";
      const imgAlt = Array.from(link.querySelectorAll("img"))
        .map((img) => img.getAttribute("alt")?.trim() ?? "")
        .find(Boolean);
      if (!ariaLabel && !ariaLabelledBy && !text && !imgAlt) {
        emptyLinks.push(link.outerHTML.slice(0, 140));
      }
    }

    return { unlabeledInputs, unnamedButtons, emptyLinks };
  });

  expect(domAudit.unlabeledInputs, `${routeLabel}: unlabeled inputs`).toEqual([]);
  expect(domAudit.unnamedButtons, `${routeLabel}: unnamed buttons`).toEqual([]);
  expect(domAudit.emptyLinks, `${routeLabel}: empty-name links`).toEqual([]);

  // 3. Chromium CDP Accessibility.getFullAXTree verification.
  const cdp = await context.newCDPSession(page);
  try {
    const result = (await cdp.send("Accessibility.getFullAXTree")) as { nodes: AxNode[] };
    const activeNodes = result.nodes.filter((n) => !n.ignored);
    const hasMainLandmark = activeNodes.some((n) => n.role?.value === "main");
    expect(hasMainLandmark, `${routeLabel}: AX tree should include a main landmark`).toBe(true);

    const unnamedTextboxes = activeNodes.filter((n) => {
      const role = n.role?.value ?? "";
      return (
        (role === "textbox" || role === "searchbox" || role === "combobox") &&
        !(n.name?.value ?? "").trim()
      );
    });
    const unnamedAxButtons = activeNodes.filter(
      (n) => n.role?.value === "button" && !(n.name?.value ?? "").trim(),
    );
    const unnamedAxLinks = activeNodes.filter(
      (n) => n.role?.value === "link" && !(n.name?.value ?? "").trim(),
    );

    expect(unnamedTextboxes, `${routeLabel}: AX unnamed textboxes`).toEqual([]);
    expect(unnamedAxButtons, `${routeLabel}: AX unnamed buttons`).toEqual([]);
    expect(unnamedAxLinks, `${routeLabel}: AX unnamed links`).toEqual([]);
  } finally {
    await cdp.detach();
  }
}

test.describe("Issue #296: Conduit App accessibility and UX guarantees", () => {
  test("all 7 routes expose a main landmark and zero unlabeled inputs, unnamed buttons, or empty-name links", async ({
    browser,
    request,
  }) => {
    const author = await registerUserApi(request, "a11y_author");
    const reader = await registerUserApi(request, "a11y_reader");
    const title = `A11y Audit Article ${uniqueSuffix()}`;
    const slug = await createArticleApi(request, author.token, title, ["a11y-audit"]);
    await postCommentApi(request, author.token, slug, "Author comment for AX tree audit");
    await postCommentApi(request, reader.token, slug, "Reader comment for AX tree audit");

    // Guest routes: Login, Register, Home
    const guestContext = await browser.newContext({ baseURL: BASE_URL });
    const guestPage = await guestContext.newPage();
    try {
      await guestPage.goto("/login", { waitUntil: "load" });
      await expect(guestPage.locator("h1")).toContainText("Sign in");
      await auditRouteAccessibility(guestContext, guestPage, "Login");

      await guestPage.goto("/register", { waitUntil: "load" });
      await expect(guestPage.locator("h1")).toContainText("Sign up");
      await auditRouteAccessibility(guestContext, guestPage, "Register");

      await guestPage.goto("/", { waitUntil: "load" });
      await expect(guestPage.locator(".article-preview", { hasText: title })).toBeVisible();
      await auditRouteAccessibility(guestContext, guestPage, "Home (guest)");
    } finally {
      await guestContext.close();
    }

    // Signed-in reader routes: Home, Article (follow + favorite + comments), Profile
    const readerContext = await browser.newContext({ baseURL: BASE_URL });
    const readerPage = await readerContext.newPage();
    try {
      await signInBrowser(readerPage, reader);

      await readerPage.goto("/", { waitUntil: "load" });
      await expect(readerPage.locator(".article-preview", { hasText: title })).toBeVisible();
      await auditRouteAccessibility(readerContext, readerPage, "Home (signed-in)");

      await readerPage.goto(`/article/${slug}`, { waitUntil: "load" });
      await expect(readerPage.locator(".article-page h1")).toContainText(title);
      await expect(
        readerPage.locator(".card:not(.comment-form)", {
          hasText: "Reader comment for AX tree audit",
        }),
      ).toBeVisible();
      await auditRouteAccessibility(readerContext, readerPage, "Article (reader)");

      await readerPage.goto(`/profile/${author.username}`, { waitUntil: "load" });
      await expect(readerPage.locator(".profile-page .user-info h4")).toContainText(
        author.username,
      );
      await expect(readerPage.locator(".article-preview", { hasText: title })).toBeVisible();
      await auditRouteAccessibility(readerContext, readerPage, "Profile (other user)");
    } finally {
      await readerContext.close();
    }

    // Signed-in author routes: Settings (pre-filled visible labels), Editor (new + edit with tags), Article (author)
    const authorContext = await browser.newContext({ baseURL: BASE_URL });
    const authorPage = await authorContext.newPage();
    try {
      await signInBrowser(authorPage, author);

      await authorPage.goto("/settings", { waitUntil: "load" });
      await expect(authorPage.locator('input[name="username"]')).toHaveValue(author.username);
      for (const labelText of [
        "URL of profile picture",
        "Your Name",
        "Short bio about you",
        "Email",
        "New Password",
      ]) {
        await expect(
          authorPage.locator(".settings-page .form-label", { hasText: labelText }),
        ).toBeVisible();
      }
      await auditRouteAccessibility(authorContext, authorPage, "Settings");

      await authorPage.goto(`/editor/${slug}`, { waitUntil: "load" });
      await expect(authorPage.locator('input[name="title"]')).toHaveValue(title);
      for (const labelText of [
        "Article Title",
        "What's this article about?",
        "Write your article (in markdown)",
        "Enter tags",
      ]) {
        await expect(
          authorPage.locator(".editor-page .form-label", { hasText: labelText }),
        ).toBeVisible();
      }
      await auditRouteAccessibility(authorContext, authorPage, "Editor (edit pre-filled)");

      await authorPage.goto("/editor", { waitUntil: "load" });
      await expect(authorPage.locator('input[name="title"]')).toBeVisible();
      await auditRouteAccessibility(authorContext, authorPage, "Editor (create)");

      await authorPage.goto(`/article/${slug}`, { waitUntil: "load" });
      await expect(authorPage.locator(".article-page h1")).toContainText(title);
      await auditRouteAccessibility(authorContext, authorPage, "Article (author)");
    } finally {
      await authorContext.close();
    }
  });

  test("Editor tag-remove button has Remove tag aria-label and >= 24x24px clickable box offline", async ({
    browser,
    request,
  }) => {
    const user = await registerUserApi(request, "a11y_tags");
    const context = await browser.newContext({ baseURL: BASE_URL });
    const page = await context.newPage();
    const blocked = await blockExternalRequests(page);

    try {
      await signInBrowser(page, user);
      await page.goto("/editor", { waitUntil: "load" });

      const tagInput = page.locator('input[name="tags"]');
      await expect(tagInput).toHaveAttribute("aria-label", "Enter tags");
      await tagInput.fill("offline-a11y");
      await tagInput.press("Enter");

      const tagPill = page.locator(".editor-page .tag-list .tag-pill", {
        hasText: "offline-a11y",
      });
      await expect(tagPill).toBeVisible();

      const removeBtn = tagPill.locator("button");
      await expect(removeBtn).toHaveAttribute("aria-label", "Remove tag offline-a11y");
      await expect(tagPill.locator("i.ion-close-round")).toHaveAttribute("aria-hidden", "true");

      const box = await removeBtn.boundingBox();
      expect(box).not.toBeNull();
      expect(box!.width).toBeGreaterThanOrEqual(24);
      expect(box!.height).toBeGreaterThanOrEqual(24);

      await removeBtn.click();
      await expect(tagPill).toHaveCount(0);
      expect(blocked).toEqual([]);
    } finally {
      await context.close();
    }
  });

  test("compact favorite button and follow button expose aria-label and toggle aria-pressed", async ({
    browser,
    request,
  }) => {
    const author = await registerUserApi(request, "a11y_social_author");
    const reader = await registerUserApi(request, "a11y_social_reader");
    const title = `A11y Social Toggle ${uniqueSuffix()}`;
    const slug = await createArticleApi(request, author.token, title, ["a11y-social"]);

    const context = await browser.newContext({ baseURL: BASE_URL });
    const page = await context.newPage();
    try {
      await signInBrowser(page, reader);

      // Compact feed favorite button on Home
      await page.goto("/", { waitUntil: "load" });
      const card = page.locator(".article-preview", { hasText: title });
      const compactFav = card.locator(".article-meta button");
      await expect(compactFav).toHaveAttribute("aria-pressed", "false");
      await expect(compactFav).toHaveAttribute("aria-label", `Favorite ${title} (0)`);
      await expect(compactFav.locator("i.ion-heart")).toHaveAttribute("aria-hidden", "true");

      await compactFav.click();
      await expect(compactFav).toHaveAttribute("aria-pressed", "true");
      await expect(compactFav).toHaveAttribute("aria-label", `Unfavorite ${title} (1)`);
      await expect(compactFav).toContainText("1");

      await compactFav.click();
      await expect(compactFav).toHaveAttribute("aria-pressed", "false");
      await expect(compactFav).toHaveAttribute("aria-label", `Favorite ${title} (0)`);
      await expect(compactFav).toContainText("0");

      // Follow button and detail favorite button on Article
      await page.goto(`/article/${slug}`, { waitUntil: "load" });
      const followBtn = page.locator(".article-page .banner button", {
        hasText: `Follow ${author.username}`,
      });
      await expect(followBtn).toHaveAttribute("aria-pressed", "false");
      await expect(followBtn.locator("i.ion-plus-round")).toHaveAttribute("aria-hidden", "true");

      await followBtn.click();
      const unfollowBtn = page.locator(".article-page .banner button", {
        hasText: `Unfollow ${author.username}`,
      });
      await expect(unfollowBtn).toHaveAttribute("aria-pressed", "true");

      await unfollowBtn.click();
      await expect(followBtn).toHaveAttribute("aria-pressed", "false");

      const detailFav = page.locator(".article-page .banner button", {
        hasText: "Favorite Article",
      });
      await expect(detailFav).toHaveAttribute("aria-pressed", "false");
      await expect(detailFav).toHaveAttribute("aria-label", `Favorite ${title} (0)`);
      await detailFav.click();
      const detailUnfav = page.locator(".article-page .banner button", {
        hasText: "Unfavorite Article",
      });
      await expect(detailUnfav).toHaveAttribute("aria-pressed", "true");
      await expect(detailUnfav).toHaveAttribute("aria-label", `Unfavorite ${title} (1)`);
    } finally {
      await context.close();
    }
  });

  test("Login and Settings alerts use role=alert, disable submit while in flight, and clear prior errors on retry start", async ({
    browser,
    request,
  }) => {
    const user = await registerUserApi(request, "a11y_pending");
    const context = await browser.newContext({ baseURL: BASE_URL });
    const page = await context.newPage();

    try {
      // --- 1. Login: error role=alert, disable submit in-flight, clear prior error on retry start ---
      let loginCalls = 0;
      let releaseSecondLogin: (() => void) | null = null;
      let notifySecondLoginStarted: () => void = () => {};
      const secondLoginStarted = new Promise<void>((resolve) => {
        notifySecondLoginStarted = resolve;
      });

      await page.route("**/api/users/login", async (route) => {
        loginCalls += 1;
        if (loginCalls === 1) {
          await route.fulfill({
            status: 422,
            contentType: "application/json",
            body: JSON.stringify({ errors: { "email or password": ["is invalid"] } }),
          });
          return;
        }
        notifySecondLoginStarted();
        await new Promise<void>((resolve) => {
          releaseSecondLogin = resolve;
        });
        await route.continue();
      });

      await page.goto("/login", { waitUntil: "load" });
      await page.fill('input[name="email"]', user.email);
      await page.fill('input[name="password"]', user.password);

      const loginSubmit = page.locator('button[type="submit"]');
      await loginSubmit.click();

      const loginAlert = page.locator(".error-messages");
      await expect(loginAlert).toBeVisible();
      await expect(loginAlert).toHaveAttribute("role", "alert");
      await expect(loginAlert).toHaveAttribute("aria-live", "assertive");
      await expect(loginAlert).toContainText("email or password is invalid");

      // Retry submit: button disables and prior error alert clears before response settles
      await loginSubmit.click();
      await secondLoginStarted;
      await expect(loginSubmit).toBeDisabled();
      await expect(page.locator(".error-messages")).toHaveCount(0);

      releaseSecondLogin!();
      await expect(page.locator(`nav a[href="/profile/${user.username}"]`)).toBeVisible();
      await page.unroute("**/api/users/login");

      // --- 2. Settings: error role=alert, disable submit in-flight, clear prior error on retry start ---
      let settingsCalls = 0;
      let releaseSecondSave: (() => void) | null = null;
      let notifySecondSaveStarted: () => void = () => {};
      const secondSaveStarted = new Promise<void>((resolve) => {
        notifySecondSaveStarted = resolve;
      });

      await page.route("**/api/user", async (route) => {
        if (route.request().method() !== "PUT") {
          await route.continue();
          return;
        }
        settingsCalls += 1;
        if (settingsCalls === 1) {
          await route.fulfill({
            status: 422,
            contentType: "application/json",
            body: JSON.stringify({ errors: { email: ["has already been taken"] } }),
          });
          return;
        }
        notifySecondSaveStarted();
        await new Promise<void>((resolve) => {
          releaseSecondSave = resolve;
        });
        await route.continue();
      });

      await page.goto("/settings", { waitUntil: "load" });
      await expect(page.locator('input[name="username"]')).toHaveValue(user.username);
      const settingsSubmit = page.locator('button[type="submit"]');
      await page.fill('textarea[name="bio"]', "Accessible settings bio");
      await settingsSubmit.click();

      const settingsAlert = page.locator(".error-messages");
      await expect(settingsAlert).toBeVisible();
      await expect(settingsAlert).toHaveAttribute("role", "alert");
      await expect(settingsAlert).toHaveAttribute("aria-live", "assertive");
      await expect(settingsAlert).toContainText("email has already been taken");

      // Retry save: button disables and prior error clears before response settles
      await settingsSubmit.click();
      await secondSaveStarted;
      await expect(settingsSubmit).toBeDisabled();
      await expect(page.locator(".error-messages")).toHaveCount(0);

      releaseSecondSave!();
      await expect(page).toHaveURL(new RegExp(`/profile/${user.username}$`));
      await expect(page.locator(".user-info")).toContainText("Accessible settings bio");
    } finally {
      await context.close();
    }
  });

  test("focus styles on inputs, buttons, and comment textarea avoid outline-style: none for forced-colors", async ({
    browser,
    request,
  }) => {
    const user = await registerUserApi(request, "a11y_focus");
    const slug = await createArticleApi(request, user.token, `Focus Check ${uniqueSuffix()}`, [
      "focus",
    ]);

    const context = await browser.newContext({ baseURL: BASE_URL });
    const page = await context.newPage();
    try {
      await page.goto("/login", { waitUntil: "load" });
      const emailInput = page.locator('input[name="email"]');
      await emailInput.focus();
      const inputOutline = await emailInput.evaluate((el) => {
        const cs = getComputedStyle(el);
        return { style: cs.outlineStyle, width: cs.outlineWidth };
      });
      expect(inputOutline.style).not.toBe("none");
      expect(inputOutline.width).toBe("2px");

      const submitBtn = page.locator('button[type="submit"]');
      await submitBtn.focus();
      const btnOutline = await submitBtn.evaluate((el) => {
        const cs = getComputedStyle(el);
        return { style: cs.outlineStyle, width: cs.outlineWidth };
      });
      expect(btnOutline.style).not.toBe("none");
      expect(btnOutline.width).toBe("2px");

      await signInBrowser(page, user);
      await page.goto(`/article/${slug}`, { waitUntil: "load" });
      const commentBox = page.locator('textarea[placeholder="Write a comment..."]');
      await expect(commentBox).toBeVisible();
      await commentBox.focus();
      const commentOutline = await commentBox.evaluate((el) => {
        const cs = getComputedStyle(el);
        return { style: cs.outlineStyle, width: cs.outlineWidth };
      });
      expect(commentOutline.style).not.toBe("none");
      expect(commentOutline.width).toBe("2px");
    } finally {
      await context.close();
    }
  });
});
