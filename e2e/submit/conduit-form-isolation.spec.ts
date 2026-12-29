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

async function signInBrowser(page: Page, user: CreatedUser): Promise<void> {
  await page.goto("/login", { waitUntil: "load" });
  await page.fill('input[name="email"]', user.email);
  await page.fill('input[name="password"]', user.password);
  await page.click('button[type="submit"]');
  await expect(page.locator(`nav a[href="/profile/${user.username}"]`)).toBeVisible();
}

async function markSpaDocument(page: Page, marker: string): Promise<void> {
  await page.evaluate((value) => {
    (window as unknown as Record<string, string>).__formIsolationMarker = value;
  }, marker);
}

async function readSpaDocumentMarker(page: Page): Promise<string | undefined> {
  return page.evaluate(
    () => (window as unknown as Record<string, string | undefined>).__formIsolationMarker,
  );
}

async function flushFrames(page: Page): Promise<void> {
  await page.evaluate(
    () =>
      new Promise<void>((resolve) =>
        requestAnimationFrame(() => requestAnimationFrame(() => resolve())),
      ),
  );
}

test.describe("Issue #289: Isolate Auth, Settings, and Editor form state and in-flight requests", () => {
  test("logout clears Auth fields on /login and /register and clears unsaved Settings password across sessions", async ({
    page,
  }) => {
    const id = uniqueSuffix();
    const username = `t289out_${id}`;
    const email = `${username}@example.test`;
    const password = "password123";

    // Register via the UI so Sign up fields are populated in-app.
    await page.goto("/register", { waitUntil: "load" });
    await markSpaDocument(page, "logout-isolation");
    await page.fill('input[name="username"]', username);
    await page.fill('input[name="email"]', email);
    await page.fill('input[name="password"]', password);
    await page.click('button[type="submit"]');
    await expect(page.locator(`nav a[href="/profile/${username}"]`)).toBeVisible();

    // Visit /settings, type an unsaved password, then log out.
    await page.click('nav a[href="/settings"]');
    await expect(page).toHaveURL(/\/settings$/);
    await expect(page.locator('input[name="username"]')).toHaveValue(username);
    await expect(page.locator('input[name="email"]')).toHaveValue(email);
    await expect(page.locator('input[name="password"]')).toHaveValue("");

    await page.fill('input[name="password"]', "unsaved-secret-password");
    await expect(page.locator('input[name="password"]')).toHaveValue("unsaved-secret-password");

    await page.click('button:has-text("Or click here to logout.")');
    await expect(page).toHaveURL(/\/$/);
    await expect(page.locator('nav a[href="/login"]')).toBeVisible();
    expect(await readSpaDocumentMarker(page)).toBe("logout-isolation");

    // Visiting /login and /register after logout must show completely empty inputs.
    await page.click('nav a[href="/login"]');
    await expect(page).toHaveURL(/\/login$/);
    await expect(page.locator('input[name="email"]')).toHaveValue("");
    await expect(page.locator('input[name="password"]')).toHaveValue("");
    await expect(page.locator(".error-messages")).toHaveCount(0);

    await page.click('.auth-page a[href="/register"]');
    await expect(page).toHaveURL(/\/register$/);
    await expect(page.locator('input[name="username"]')).toHaveValue("");
    await expect(page.locator('input[name="email"]')).toHaveValue("");
    await expect(page.locator('input[name="password"]')).toHaveValue("");
    await expect(page.locator(".error-messages")).toHaveCount(0);

    // Re-login and visit /settings -> password input must still be empty.
    await page.click('.auth-page a[href="/login"]');
    await expect(page).toHaveURL(/\/login$/);
    await page.fill('input[name="email"]', email);
    await page.fill('input[name="password"]', password);
    await page.click('button[type="submit"]');
    await expect(page.locator(`nav a[href="/profile/${username}"]`)).toBeVisible();

    await page.click('nav a[href="/settings"]');
    await expect(page).toHaveURL(/\/settings$/);
    await expect(page.locator('input[name="password"]')).toHaveValue("");
    expect(await readSpaDocumentMarker(page)).toBe("logout-isolation");
  });

  test("navigating between /login and /register starts with empty username, email, and password", async ({
    page,
  }) => {
    await page.goto("/login", { waitUntil: "load" });
    await markSpaDocument(page, "auth-switch");

    await page.fill('input[name="email"]', "alice@example.test");
    await page.fill('input[name="password"]', "typed-login-secret");
    await expect(page.locator('input[name="email"]')).toHaveValue("alice@example.test");
    await expect(page.locator('input[name="password"]')).toHaveValue("typed-login-secret");

    await page.click('a:has-text("Need an account?")');
    await expect(page).toHaveURL(/\/register$/);
    expect(await readSpaDocumentMarker(page)).toBe("auth-switch");
    await expect(page.locator('input[name="username"]')).toHaveValue("");
    await expect(page.locator('input[name="email"]')).toHaveValue("");
    await expect(page.locator('input[name="password"]')).toHaveValue("");

    // Reverse transition: /register -> /login also starts empty.
    await page.fill('input[name="username"]', "bob");
    await page.fill('input[name="email"]', "bob@example.test");
    await page.fill('input[name="password"]', "typed-register-secret");
    await page.click('a:has-text("Have an account?")');
    await expect(page).toHaveURL(/\/login$/);
    expect(await readSpaDocumentMarker(page)).toBe("auth-switch");
    await expect(page.locator('input[name="email"]')).toHaveValue("");
    await expect(page.locator('input[name="password"]')).toHaveValue("");
  });

  test("slow 401 from /login arriving after navigating to /register displays 0 errors on /register", async ({
    page,
  }) => {
    const loginStarted = deferred<void>();
    const releaseLogin = deferred<void>();
    const loginSettled = deferred<void>();

    await page.route("**/api/users/login", async (route) => {
      if (route.request().method() === "POST") {
        loginStarted.resolve();
        await releaseLogin.promise;
        try {
          await route.fulfill({
            status: 401,
            contentType: "application/json",
            body: JSON.stringify({ errors: { "email or password": ["is invalid"] } }),
          });
        } finally {
          loginSettled.resolve();
        }
        return;
      }
      await route.continue();
    });

    await page.goto("/login", { waitUntil: "load" });
    await markSpaDocument(page, "login-401-bleed");
    await page.fill('input[name="email"]', "wrong@example.test");
    await page.fill('input[name="password"]', "wrong-password");
    await page.click('button[type="submit"]');
    await loginStarted.promise;

    await page.click('a:has-text("Need an account?")');
    await expect(page).toHaveURL(/\/register$/);
    expect(await readSpaDocumentMarker(page)).toBe("login-401-bleed");

    const responsePromise = page.waitForResponse(
      (resp) => resp.url().includes("/api/users/login") && resp.request().method() === "POST",
    );
    releaseLogin.resolve();
    const resp = await responsePromise;
    expect(resp.status()).toBe(401);
    await loginSettled.promise;
    await flushFrames(page);

    await expect(page).toHaveURL(/\/register$/);
    await expect(page.locator(".error-messages")).toHaveCount(0);
    await expect(page.locator(".auth-page")).not.toContainText("is invalid");
  });

  test("slow 401 from /login mount 1 arriving after navigating away and returning to /login does not pollute mount 2", async ({
    page,
    request,
  }) => {
    const user = await registerUserApi(request, "t289ret");
    const firstLoginStarted = deferred<void>();
    const releaseFirstLogin = deferred<void>();
    const firstLoginSettled = deferred<void>();
    let loginCalls = 0;

    await page.route("**/api/users/login", async (route) => {
      if (route.request().method() === "POST") {
        loginCalls += 1;
        if (loginCalls === 1) {
          firstLoginStarted.resolve();
          await releaseFirstLogin.promise;
          try {
            await route.fulfill({
              status: 401,
              contentType: "application/json",
              body: JSON.stringify({ errors: { credentials: ["stale mount 1 failure"] } }),
            });
          } finally {
            firstLoginSettled.resolve();
          }
          return;
        }
      }
      await route.continue();
    });

    await page.goto("/login", { waitUntil: "load" });
    await markSpaDocument(page, "login-return-visit");
    await page.fill('input[name="email"]', "bad@example.test");
    await page.fill('input[name="password"]', "bad-password");
    await page.click('button[type="submit"]');
    await firstLoginStarted.promise;

    // Leave /login and return to a fresh /login mount in the same session epoch.
    await page.click("nav a.navbar-brand");
    await expect(page).toHaveURL(/\/$/);
    await page.click('nav a[href="/login"]');
    await expect(page).toHaveURL(/\/login$/);
    expect(await readSpaDocumentMarker(page)).toBe("login-return-visit");

    await expect(page.locator('input[name="email"]')).toHaveValue("");
    await expect(page.locator('input[name="password"]')).toHaveValue("");
    await flushFrames(page);

    const firstResponsePromise = page.waitForResponse(
      (resp) => resp.url().includes("/api/users/login") && resp.request().method() === "POST",
    );
    releaseFirstLogin.resolve();
    const firstResp = await firstResponsePromise;
    expect(firstResp.status()).toBe(401);
    await firstLoginSettled.promise;
    await flushFrames(page);

    await expect(page).toHaveURL(/\/login$/);
    await expect(page.locator(".error-messages")).toHaveCount(0);

    // Mount 2 must still submit cleanly.
    await page.fill('input[name="email"]', user.email);
    await page.fill('input[name="password"]', user.password);
    await page.click('button[type="submit"]');
    await expect(page.locator(`nav a[href="/profile/${user.username}"]`)).toBeVisible();
  });

  test("slow 422 from /settings arriving after navigating to /editor displays 0 errors on /editor", async ({
    page,
    request,
  }) => {
    const user = await registerUserApi(request, "t289set422");
    await signInBrowser(page, user);

    const putStarted = deferred<void>();
    const releasePut = deferred<void>();
    const putSettled = deferred<void>();

    await page.route("**/api/user", async (route) => {
      if (route.request().method() === "PUT") {
        putStarted.resolve();
        await releasePut.promise;
        try {
          await route.fulfill({
            status: 422,
            contentType: "application/json",
            body: JSON.stringify({ errors: { email: ["settings stale validation error"] } }),
          });
        } finally {
          putSettled.resolve();
        }
        return;
      }
      await route.continue();
    });

    await page.click('nav a[href="/settings"]');
    await expect(page).toHaveURL(/\/settings$/);
    await markSpaDocument(page, "settings-422-bleed");
    await page.fill('textarea[name="bio"]', "Updated bio triggering 422");
    await page.click('button[type="submit"]');
    await putStarted.promise;

    await page.click('nav a[href="/editor"]');
    await expect(page).toHaveURL(/\/editor$/);
    expect(await readSpaDocumentMarker(page)).toBe("settings-422-bleed");

    const putResponsePromise = page.waitForResponse(
      (resp) => resp.url().includes("/api/user") && resp.request().method() === "PUT",
    );
    releasePut.resolve();
    const putResp = await putResponsePromise;
    expect(putResp.status()).toBe(422);
    await putSettled.promise;
    await flushFrames(page);

    await expect(page).toHaveURL(/\/editor$/);
    await expect(page.locator(".error-messages")).toHaveCount(0);
    await expect(page.locator(".editor-page")).not.toContainText("settings stale validation error");
  });

  test("slow 422 from /editor arriving after navigating to /settings displays 0 errors on /settings", async ({
    page,
    request,
  }) => {
    const user = await registerUserApi(request, "t289ed422");
    await signInBrowser(page, user);

    const postStarted = deferred<void>();
    const releasePost = deferred<void>();
    const postSettled = deferred<void>();

    await page.route("**/api/articles", async (route) => {
      if (route.request().method() === "POST") {
        postStarted.resolve();
        await releasePost.promise;
        try {
          await route.fulfill({
            status: 422,
            contentType: "application/json",
            body: JSON.stringify({ errors: { title: ["editor stale validation error"] } }),
          });
        } finally {
          postSettled.resolve();
        }
        return;
      }
      await route.continue();
    });

    await page.click('nav a[href="/editor"]');
    await expect(page).toHaveURL(/\/editor$/);
    await markSpaDocument(page, "editor-422-bleed");
    await page.fill('input[name="title"]', "Will fail after navigation");
    await page.fill('input[name="description"]', "Description");
    await page.fill('textarea[name="body"]', "Body");
    await page.click('button:has-text("Publish Article")');
    await postStarted.promise;

    await page.click('nav a[href="/settings"]');
    await expect(page).toHaveURL(/\/settings$/);
    expect(await readSpaDocumentMarker(page)).toBe("editor-422-bleed");

    const postResponsePromise = page.waitForResponse(
      (resp) => resp.url().includes("/api/articles") && resp.request().method() === "POST",
    );
    releasePost.resolve();
    const postResp = await postResponsePromise;
    expect(postResp.status()).toBe(422);
    await postSettled.promise;
    await flushFrames(page);

    await expect(page).toHaveURL(/\/settings$/);
    await expect(page.locator(".error-messages")).toHaveCount(0);
    await expect(page.locator(".settings-page")).not.toContainText("editor stale validation error");
  });

  test("abandoned slow 200 from /login after navigating to /register does not accept session or hijack navigation", async ({
    page,
    request,
  }) => {
    const user = await registerUserApi(request, "t289login200");
    const loginStarted = deferred<void>();
    const releaseLogin = deferred<void>();
    const loginSettled = deferred<void>();

    await page.route("**/api/users/login", async (route) => {
      if (route.request().method() === "POST") {
        loginStarted.resolve();
        await releaseLogin.promise;
        try {
          await route.continue();
        } finally {
          loginSettled.resolve();
        }
        return;
      }
      await route.continue();
    });

    await page.goto("/login", { waitUntil: "load" });
    await markSpaDocument(page, "login-200-hijack");
    await page.fill('input[name="email"]', user.email);
    await page.fill('input[name="password"]', user.password);
    await page.click('button[type="submit"]');
    await loginStarted.promise;

    await page.click('a:has-text("Need an account?")');
    await expect(page).toHaveURL(/\/register$/);
    expect(await readSpaDocumentMarker(page)).toBe("login-200-hijack");

    const loginResponsePromise = page.waitForResponse(
      (resp) => resp.url().includes("/api/users/login") && resp.request().method() === "POST",
    );
    releaseLogin.resolve();
    const loginResp = await loginResponsePromise;
    expect(loginResp.status()).toBe(200);
    await loginSettled.promise;
    await flushFrames(page);

    // Must remain on /register and must not have silently authenticated the user.
    await expect(page).toHaveURL(/\/register$/);
    expect(await readSpaDocumentMarker(page)).toBe("login-200-hijack");
    await expect(page.locator('nav a[href="/login"]')).toBeVisible();
    await expect(page.locator(`nav a[href="/profile/${user.username}"]`)).toHaveCount(0);
    const storedToken = await page.evaluate(() => window.localStorage.getItem("jwtToken"));
    expect(storedToken).toBeNull();
  });

  test("abandoned slow 200 from /settings after navigating to /editor does not hijack navigation, keeps editor draft, and refreshes confirmed user on revisit", async ({
    page,
    request,
  }) => {
    const user = await registerUserApi(request, "t289set200");
    await signInBrowser(page, user);

    const putStarted = deferred<void>();
    const releasePut = deferred<void>();
    const putSettled = deferred<void>();

    await page.route("**/api/user", async (route) => {
      if (route.request().method() === "PUT") {
        putStarted.resolve();
        await releasePut.promise;
        try {
          await route.continue();
        } finally {
          putSettled.resolve();
        }
        return;
      }
      await route.continue();
    });

    await page.click('nav a[href="/settings"]');
    await expect(page).toHaveURL(/\/settings$/);
    await markSpaDocument(page, "settings-200-hijack");
    await page.fill('textarea[name="bio"]', "Updated bio before leaving");
    await page.click('button[type="submit"]');
    await putStarted.promise;

    // Navigate to /editor and start typing a draft while PUT /api/user is still in flight.
    await page.click('nav a[href="/editor"]');
    await expect(page).toHaveURL(/\/editor$/);
    await page.fill('input[name="title"]', "Keep My Editor Draft");

    const putResponsePromise = page.waitForResponse(
      (resp) => resp.url().includes("/api/user") && resp.request().method() === "PUT",
    );
    releasePut.resolve();
    const putResp = await putResponsePromise;
    expect(putResp.status()).toBe(200);
    await putSettled.promise;
    await flushFrames(page);

    await expect(page).toHaveURL(/\/editor$/);
    expect(await readSpaDocumentMarker(page)).toBe("settings-200-hijack");
    await expect(page.locator('input[name="title"]')).toHaveValue("Keep My Editor Draft");

    // Revisiting /settings must populate the confirmed bio rather than stale pre-save SessionUser (VOID-10).
    await page.click('nav a[href="/settings"]');
    await expect(page).toHaveURL(/\/settings$/);
    await expect(page.locator('textarea[name="bio"]')).toHaveValue("Updated bio before leaving");
    await expect(page.locator('input[name="password"]')).toHaveValue("");
  });

  test("abandoned slow 201 from /editor after navigating to /settings does not hijack navigation", async ({
    page,
    request,
  }) => {
    const user = await registerUserApi(request, "t289ed201");
    await signInBrowser(page, user);

    const postStarted = deferred<void>();
    const releasePost = deferred<void>();
    const postSettled = deferred<void>();

    await page.route("**/api/articles", async (route) => {
      if (route.request().method() === "POST") {
        postStarted.resolve();
        await releasePost.promise;
        try {
          await route.continue();
        } finally {
          postSettled.resolve();
        }
        return;
      }
      await route.continue();
    });

    await page.click('nav a[href="/editor"]');
    await expect(page).toHaveURL(/\/editor$/);
    await markSpaDocument(page, "editor-201-hijack");
    await page.fill('input[name="title"]', `Abandoned Publish ${uniqueSuffix()}`);
    await page.fill('input[name="description"]', "Description");
    await page.fill('textarea[name="body"]', "Body text");
    await page.click('button:has-text("Publish Article")');
    await postStarted.promise;

    await page.click('nav a[href="/settings"]');
    await expect(page).toHaveURL(/\/settings$/);

    const postResponsePromise = page.waitForResponse(
      (resp) => resp.url().includes("/api/articles") && resp.request().method() === "POST",
    );
    releasePost.resolve();
    const postResp = await postResponsePromise;
    expect(postResp.status()).toBe(201);
    await postSettled.promise;
    await flushFrames(page);

    await expect(page).toHaveURL(/\/settings$/);
    expect(await readSpaDocumentMarker(page)).toBe("editor-201-hijack");
    await expect(page.locator('input[name="username"]')).toHaveValue(user.username);
  });
});
