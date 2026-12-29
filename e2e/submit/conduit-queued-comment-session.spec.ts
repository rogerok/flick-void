import {
  test,
  expect,
  type APIRequestContext,
  type Page,
  type Request,
  type Response,
} from "@playwright/test";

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
        tagList: ["queued-session"],
      },
    },
  });
  expect(resp.status()).toBe(201);
  const body = await resp.json();
  return body.article.slug as string;
}

interface PersistedComment {
  id: number;
  body: string;
  author: { username: string };
}

async function listCommentsApi(
  request: APIRequestContext,
  slug: string,
): Promise<PersistedComment[]> {
  const resp = await request.get(`${BASE_URL}/api/articles/${slug}/comments`);
  expect(resp.status()).toBe(200);
  const body = await resp.json();
  return body.comments as PersistedComment[];
}

async function signInBrowser(page: Page, user: CreatedUser): Promise<void> {
  await page.goto("/login", { waitUntil: "load" });
  await page.fill('input[name="email"]', user.email);
  await page.fill('input[name="password"]', user.password);
  await page.click('button[type="submit"]');
  await expect(page.locator(`nav a[href="/profile/${user.username}"]`)).toBeVisible();
}

async function signOutBrowser(page: Page): Promise<void> {
  await page.goto("/settings", { waitUntil: "load" });
  await page.getByRole("button", { name: "Or click here to logout" }).click();
  await expect(page.locator('nav a[href="/login"]')).toBeVisible();
}

async function openArticleForAuthed(page: Page, slug: string): Promise<void> {
  await page.goto(`/article/${slug}`, { waitUntil: "load" });
  await expect(page.locator('textarea[name="comment"]')).toBeVisible();
  await expect(page.locator(".void-comments-loading")).toHaveCount(0);
}

function trackPageErrors(page: Page): string[] {
  const errors: string[] = [];
  page.on("pageerror", (err) => {
    errors.push(err.message);
  });
  return errors;
}

/**
 * Installs a deterministic `storage` event deferral harness on `page` before app code
 * registers its listeners so tests can hold cross-tab `storage` notifications and
 * flush them explicitly via `window.__flushStorageEvents()` without timers.
 */
async function installStorageEventDeferral(page: Page): Promise<void> {
  await page.addInitScript(() => {
    type StorageListener = EventListenerOrEventListenerObject;
    const origAdd = window.addEventListener.bind(window);
    interface ListenerRecord {
      wrapped: EventListener;
      active: boolean;
    }
    const origRemove = window.removeEventListener.bind(window);
    const deferredDeliveries: Array<{ record: ListenerRecord; invoke: () => void }> = [];
    const wrappedMap = new WeakMap<StorageListener, ListenerRecord>();

    const win = window as unknown as {
      __deferStorageEvents?: boolean;
      __deferredStorageCount?: () => number;
      __flushStorageEvents?: () => number;
    };
    win.__deferStorageEvents = false;
    win.__deferredStorageCount = () =>
      deferredDeliveries.filter((entry) => entry.record.active).length;
    win.__flushStorageEvents = () => {
      win.__deferStorageEvents = false;
      const pending = deferredDeliveries.splice(0, deferredDeliveries.length);
      let delivered = 0;
      for (const entry of pending) {
        if (entry.record.active) {
          entry.invoke();
          delivered += 1;
        }
      }
      return delivered;
    };

    window.addEventListener = function (
      type: string,
      listener: EventListenerOrEventListenerObject | null,
      options?: boolean | AddEventListenerOptions,
    ): void {
      if (type !== "storage" || listener === null) {
        origAdd(type, listener as EventListenerOrEventListenerObject, options);
        return;
      }
      const record: ListenerRecord = {
        active: true,
        wrapped: (event: Event) => {
          const invoke = () => {
            if (!record.active) return;
            if (typeof listener === "function") {
              listener.call(window, event);
            } else {
              listener.handleEvent(event);
            }
          };
          if (win.__deferStorageEvents) {
            deferredDeliveries.push({ record, invoke });
          } else {
            invoke();
          }
        },
      };
      wrappedMap.set(listener, record);
      origAdd(type, record.wrapped, options);
    } as typeof window.addEventListener;

    window.removeEventListener = function (
      type: string,
      listener: EventListenerOrEventListenerObject | null,
      options?: boolean | EventListenerOptions,
    ): void {
      if (type === "storage" && listener !== null) {
        const record = wrappedMap.get(listener);
        if (record) {
          record.active = false;
          origRemove(type, record.wrapped, options);
          return;
        }
      }
      origRemove(type, listener as EventListenerOrEventListenerObject, options);
    } as typeof window.removeEventListener;
  });
}

interface WritePauseController {
  paused: Promise<void>;
  release: () => Promise<void>;
}

/**
 * Installs the opt-in pre-credential-lookup pause hook (`window.__voidCommentDispatchHook`)
 * on `page` for the next queued `"write"` command. Resolves `paused` via an explicit
 * callback as soon as the runner fiber pauses strictly after enqueue and before
 * `Session.read_credential_snapshot ()`.
 */
async function installNextWritePauseHook(
  page: Page,
  hookId: string,
): Promise<WritePauseController> {
  const paused = deferred<void>();
  const notifyName = `__voidNotifyPaused_${hookId}`;

  await page.exposeFunction(notifyName, (kind: string) => {
    if (kind === "write") {
      paused.resolve();
    }
  });

  await page.evaluate((cbName) => {
    const win = window as unknown as {
      __voidCommentDispatchHook?: (kind: string) => Promise<void> | void;
      __voidReleasePausedWrite?: () => void;
      [key: string]: unknown;
    };
    let armed = true;
    win.__voidReleasePausedWrite = undefined;
    win.__voidCommentDispatchHook = (kind: string) => {
      if (!armed || kind !== "write") {
        return;
      }
      armed = false;
      return new Promise<void>((resolve) => {
        win.__voidReleasePausedWrite = () => {
          win.__voidReleasePausedWrite = undefined;
          win.__voidCommentDispatchHook = undefined;
          resolve();
        };
        const notify = win[cbName];
        if (typeof notify === "function") {
          void (notify as (k: string) => Promise<void>)(kind);
        }
      });
    };
  }, notifyName);

  return {
    paused: paused.promise,
    release: async () => {
      await page.evaluate(() => {
        const win = window as unknown as {
          __voidCommentDispatchHook?: (kind: string) => Promise<void> | void;
          __voidReleasePausedWrite?: () => void;
        };
        win.__voidCommentDispatchHook = undefined;
        win.__voidReleasePausedWrite?.();
      });
    },
  };
}

/**
 * Counts comment `POST` requests across all pages in `context` without ever
 * inspecting or recording `Authorization` headers or tokens (`VOID-04`).
 */
function countCommentPosts(pages: Page[], slug: string): { getCount: () => number } {
  let posts = 0;
  const targetPath = `/api/articles/${slug}/comments`;
  for (const p of pages) {
    p.on("request", (req) => {
      if (req.method() !== "POST") return;
      try {
        if (new URL(req.url()).pathname === targetPath) {
          posts += 1;
        }
      } catch {
        // Ignore malformed non-HTTP URLs.
      }
    });
  }
  return { getCount: () => posts };
}

test.describe("Issue #44: Session-bound queued comment commands (two-tab regression)", () => {
  test("A -> B with delayed storage notification sends 0 stale POSTs, persists 0 rows, preserves B draft, and lets B submit", async ({
    context,
    request,
  }) => {
    const userA = await registerUserApi(request, "q44a_del");
    const userB = await registerUserApi(request, "q44b_del");
    const slug = await createArticleApi(request, userA.token, "Issue 44 A to B Delayed");

    const pageA = await context.newPage();
    const pageB = await context.newPage();
    const errorsA = trackPageErrors(pageA);
    const errorsB = trackPageErrors(pageB);
    const postCounter = countCommentPosts([pageA, pageB], slug);

    try {
      await installStorageEventDeferral(pageA);
      await signInBrowser(pageA, userA);
      await openArticleForAuthed(pageA, slug);

      await pageB.goto("/", { waitUntil: "load" });
      await expect(pageB.locator(`nav a[href="/profile/${userA.username}"]`)).toBeVisible();

      // Defer cross-tab storage notifications in Tab A and pause next queued write before credential lookup.
      await pageA.evaluate(() => {
        (window as unknown as { __deferStorageEvents?: boolean }).__deferStorageEvents = true;
      });
      const writeGate = await installNextWritePauseHook(pageA, "ab_delayed");

      await pageA.fill('textarea[name="comment"]', "Alice stale comment (delayed storage)");
      await pageA.getByRole("button", { name: "Post Comment" }).click();
      await writeGate.paused;
      expect(postCounter.getCount()).toBe(0);

      // Tab B switches session A -> B while Tab A's storage event is still held.
      await signOutBrowser(pageB);
      await signInBrowser(pageB, userB);

      // Confirm Tab A has not yet processed the delayed storage notification.
      await expect(pageA.locator(`nav a[href="/profile/${userA.username}"]`)).toBeVisible();

      // Release Tab A's queued write: must see live storage mismatch, send 0 POSTs,
      // and reconcile Tab A cleanly to Bob without wedging the comment form.
      await writeGate.release();
      await expect(pageA.locator(`nav a[href="/profile/${userB.username}"]`)).toBeVisible();
      await expect(pageA.locator('textarea[name="comment"]')).toBeEnabled();
      await expect(pageA.locator('textarea[name="comment"]')).toHaveValue("");
      await expect(pageA.locator(".comment-form")).toHaveAttribute("data-void-status", "idle");

      expect(postCounter.getCount()).toBe(0);
      expect(await listCommentsApi(request, slug)).toEqual([]);

      // Bob starts drafting in Tab A BEFORE the delayed storage events flush;
      // flushing those delayed events must NOT clobber Bob's draft.
      await pageA.fill('textarea[name="comment"]', "Bob draft kept across delayed storage");
      const flushedCount = await pageA.evaluate(() =>
        (window as unknown as { __flushStorageEvents: () => number }).__flushStorageEvents(),
      );
      expect(flushedCount).toBeGreaterThan(0);
      await expect(pageA.locator('textarea[name="comment"]')).toHaveValue(
        "Bob draft kept across delayed storage",
      );

      // Submitting Bob's valid comment succeeds and persists strictly under author B.
      await pageA.getByRole("button", { name: "Post Comment" }).click();
      await expect(
        pageA.locator('.card:not(.comment-form) .card-block', {
          hasText: "Bob draft kept across delayed storage",
        }),
      ).toBeVisible();
      expect(postCounter.getCount()).toBe(1);

      const persisted = await listCommentsApi(request, slug);
      expect(persisted).toHaveLength(1);
      expect(persisted[0].body).toBe("Bob draft kept across delayed storage");
      expect(persisted[0].author.username).toBe(userB.username);
      expect(errorsA).toEqual([]);
      expect(errorsB).toEqual([]);
    } finally {
      await pageA.close();
      await pageB.close();
    }
  });

  test("A -> B with immediate storage notification preserves B's new draft and sends 0 stale POSTs on release", async ({
    context,
    request,
  }) => {
    const userA = await registerUserApi(request, "q44a_imm");
    const userB = await registerUserApi(request, "q44b_imm");
    const slug = await createArticleApi(request, userA.token, "Issue 44 A to B Immediate");

    const pageA = await context.newPage();
    const pageB = await context.newPage();
    const errorsA = trackPageErrors(pageA);
    const errorsB = trackPageErrors(pageB);
    const postCounter = countCommentPosts([pageA, pageB], slug);

    try {
      await signInBrowser(pageA, userA);
      await openArticleForAuthed(pageA, slug);

      const writeGate = await installNextWritePauseHook(pageA, "ab_immediate");
      await pageA.fill('textarea[name="comment"]', "Alice stale comment (immediate)");
      await pageA.getByRole("button", { name: "Post Comment" }).click();
      await writeGate.paused;
      expect(postCounter.getCount()).toBe(0);

      // Tab B switches A -> B; Tab A immediately syncs to Bob.
      await signOutBrowser(pageB);
      await signInBrowser(pageB, userB);
      await expect(pageA.locator(`nav a[href="/profile/${userB.username}"]`)).toBeVisible();
      await expect(pageA.locator('textarea[name="comment"]')).toBeEnabled();
      await expect(pageA.locator('textarea[name="comment"]')).toHaveValue("");

      // Bob writes a fresh draft in Tab A before Alice's paused fiber is released.
      await pageA.fill('textarea[name="comment"]', "Bob fresh draft before release");
      await writeGate.release();

      // Wait two animation frames so any stray queued work would settle, then verify 0 POSTs and draft intact.
      await pageA.evaluate(
        () =>
          new Promise<void>((resolve) =>
            window.requestAnimationFrame(() => window.requestAnimationFrame(() => resolve())),
          ),
      );
      expect(postCounter.getCount()).toBe(0);
      expect(await listCommentsApi(request, slug)).toEqual([]);
      await expect(pageA.locator('textarea[name="comment"]')).toHaveValue(
        "Bob fresh draft before release",
      );

      // Bob submits and persists strictly under author B.
      await pageA.getByRole("button", { name: "Post Comment" }).click();
      await expect(
        pageA.locator('.card:not(.comment-form) .card-block', {
          hasText: "Bob fresh draft before release",
        }),
      ).toBeVisible();
      expect(postCounter.getCount()).toBe(1);

      const persisted = await listCommentsApi(request, slug);
      expect(persisted).toHaveLength(1);
      expect(persisted[0].body).toBe("Bob fresh draft before release");
      expect(persisted[0].author.username).toBe(userB.username);
      expect(errorsA).toEqual([]);
      expect(errorsB).toEqual([]);
    } finally {
      await pageA.close();
      await pageB.close();
    }
  });

  test("A -> logout with delayed storage notification sends 0 POSTs, persists 0 rows, and exits submitting state cleanly", async ({
    context,
    request,
  }) => {
    const userA = await registerUserApi(request, "q44a_out");
    const slug = await createArticleApi(request, userA.token, "Issue 44 A to Logout");

    const pageA = await context.newPage();
    const pageB = await context.newPage();
    const errorsA = trackPageErrors(pageA);
    const errorsB = trackPageErrors(pageB);
    const postCounter = countCommentPosts([pageA, pageB], slug);

    try {
      await installStorageEventDeferral(pageA);
      await signInBrowser(pageA, userA);
      await openArticleForAuthed(pageA, slug);

      await pageA.evaluate(() => {
        (window as unknown as { __deferStorageEvents?: boolean }).__deferStorageEvents = true;
      });
      const writeGate = await installNextWritePauseHook(pageA, "logout_delayed");

      await pageA.fill('textarea[name="comment"]', "Alice stale comment before logout");
      await pageA.getByRole("button", { name: "Post Comment" }).click();
      await writeGate.paused;
      expect(postCounter.getCount()).toBe(0);

      // Tab B signs out Alice while Tab A's storage event is delayed.
      await signOutBrowser(pageB);
      await expect(pageA.locator(`nav a[href="/profile/${userA.username}"]`)).toBeVisible();

      // Release Tab A's paused write: must drop without POST and reconcile Tab A to guest.
      await writeGate.release();
      await expect(pageA.locator('nav a[href="/login"]')).toBeVisible();
      await expect(pageA.locator(".article-page")).toContainText(
        "Sign up or sign in to add comments on this article.",
      );

      await pageA.evaluate(() =>
        (window as unknown as { __flushStorageEvents: () => number }).__flushStorageEvents(),
      );
      expect(postCounter.getCount()).toBe(0);
      expect(await listCommentsApi(request, slug)).toEqual([]);
      expect(errorsA).toEqual([]);
      expect(errorsB).toEqual([]);
    } finally {
      await pageA.close();
      await pageB.close();
    }
  });

  test("A -> logout -> new login as A (same username) with delayed storage notification sends 0 stale POSTs and lets new session A submit", async ({
    context,
    request,
  }) => {
    const userA = await registerUserApi(request, "q44a_relog");
    const slug = await createArticleApi(request, userA.token, "Issue 44 Relogin As A");

    const pageA = await context.newPage();
    const pageB = await context.newPage();
    const errorsA = trackPageErrors(pageA);
    const errorsB = trackPageErrors(pageB);
    const postCounter = countCommentPosts([pageA, pageB], slug);

    try {
      await installStorageEventDeferral(pageA);
      await signInBrowser(pageA, userA);
      await openArticleForAuthed(pageA, slug);

      await pageA.evaluate(() => {
        (window as unknown as { __deferStorageEvents?: boolean }).__deferStorageEvents = true;
      });
      const writeGate = await installNextWritePauseHook(pageA, "relogin_a");

      await pageA.fill('textarea[name="comment"]', "Alice stale comment from previous login");
      await pageA.getByRole("button", { name: "Post Comment" }).click();
      await writeGate.paused;
      expect(postCounter.getCount()).toBe(0);

      // Tab B logs out Alice and logs back in as Alice (same username, new session).
      await signOutBrowser(pageB);
      await signInBrowser(pageB, userA);

      // Release Tab A's paused write: username alone is insufficient, so 0 stale POSTs fire
      // and Tab A resets cleanly to an idle form bound to the new login session.
      await writeGate.release();
      await expect(pageA.locator(`nav a[href="/profile/${userA.username}"]`)).toBeVisible();
      await expect(pageA.locator(".comment-form")).toHaveAttribute("data-void-status", "idle");
      await expect(pageA.locator('textarea[name="comment"]')).toBeEnabled();
      await expect(pageA.locator('textarea[name="comment"]')).toHaveValue("");

      await pageA.evaluate(() =>
        (window as unknown as { __flushStorageEvents: () => number }).__flushStorageEvents(),
      );
      expect(postCounter.getCount()).toBe(0);
      expect(await listCommentsApi(request, slug)).toEqual([]);

      // Submitting a fresh comment in the new Alice session succeeds cleanly.
      await pageA.fill('textarea[name="comment"]', "Alice fresh comment after relogin");
      await pageA.getByRole("button", { name: "Post Comment" }).click();
      await expect(
        pageA.locator('.card:not(.comment-form) .card-block', {
          hasText: "Alice fresh comment after relogin",
        }),
      ).toBeVisible();
      expect(postCounter.getCount()).toBe(1);

      const persisted = await listCommentsApi(request, slug);
      expect(persisted).toHaveLength(1);
      expect(persisted[0].body).toBe("Alice fresh comment after relogin");
      expect(persisted[0].author.username).toBe(userA.username);
      expect(errorsA).toEqual([]);
      expect(errorsB).toEqual([]);
    } finally {
      await pageA.close();
      await pageB.close();
    }
  });

  test("unchanged A (positive control) sends exactly 1 POST after pause release and persists comment with author A", async ({
    context,
    request,
  }) => {
    const userA = await registerUserApi(request, "q44a_same");
    const slug = await createArticleApi(request, userA.token, "Issue 44 Unchanged A Control");

    const pageA = await context.newPage();
    const pageB = await context.newPage();
    const errorsA = trackPageErrors(pageA);
    const errorsB = trackPageErrors(pageB);
    const postCounter = countCommentPosts([pageA, pageB], slug);

    try {
      await signInBrowser(pageA, userA);
      await openArticleForAuthed(pageA, slug);

      // Tab B is open in the same context without changing session.
      await pageB.goto("/", { waitUntil: "load" });
      await expect(pageB.locator(`nav a[href="/profile/${userA.username}"]`)).toBeVisible();

      const writeGate = await installNextWritePauseHook(pageA, "unchanged_a");
      await pageA.fill('textarea[name="comment"]', "Alice unchanged session comment");
      await pageA.getByRole("button", { name: "Post Comment" }).click();
      await writeGate.paused;
      expect(postCounter.getCount()).toBe(0);

      // Release without any session change in Tab B -> dispatches once and persists under A.
      await writeGate.release();
      await expect(
        pageA.locator('.card:not(.comment-form) .card-block', {
          hasText: "Alice unchanged session comment",
        }),
      ).toBeVisible();
      await expect(pageA.locator('textarea[name="comment"]')).toHaveValue("");
      await expect(pageA.locator(".comment-form")).toHaveAttribute("data-void-status", "idle");
      expect(postCounter.getCount()).toBe(1);

      const persisted = await listCommentsApi(request, slug);
      expect(persisted).toHaveLength(1);
      expect(persisted[0].body).toBe("Alice unchanged session comment");
      expect(persisted[0].author.username).toBe(userA.username);
      expect(errorsA).toEqual([]);
      expect(errorsB).toEqual([]);
    } finally {
      await pageA.close();
      await pageB.close();
    }
  });

  test("already-dispatched in-flight POST reply arriving after A -> B switch is ignored without rollback or retry", async ({
    context,
    request,
  }) => {
    const userA = await registerUserApi(request, "q44a_inflight");
    const userB = await registerUserApi(request, "q44b_inflight");
    const slug = await createArticleApi(request, userA.token, "Issue 44 In-Flight Reply After Switch");

    const pageA = await context.newPage();
    const pageB = await context.newPage();
    const errorsA = trackPageErrors(pageA);
    const errorsB = trackPageErrors(pageB);
    const postCounter = countCommentPosts([pageA, pageB], slug);

    const postSeen = deferred<void>();
    const releasePost = deferred<void>();
    const postSettled = deferred<
      { kind: "response"; status: number } | { kind: "aborted"; errorText: string | undefined }
    >();
    const targetPath = `/api/articles/${slug}/comments`;
    const isTargetPost = (url: string, method: string): boolean => {
      if (method !== "POST") return false;
      try {
        return new URL(url).pathname === targetPath;
      } catch {
        return false;
      }
    };

    const onResponse = (response: Response) => {
      if (isTargetPost(response.url(), response.request().method())) {
        postSettled.resolve({ kind: "response", status: response.status() });
      }
    };
    const onRequestFailed = (req: Request) => {
      if (isTargetPost(req.url(), req.method())) {
        postSettled.resolve({ kind: "aborted", errorText: req.failure()?.errorText });
      }
    };

    await pageA.route(`**/api/articles/${slug}/comments`, async (route) => {
      if (route.request().method() === "POST") {
        postSeen.resolve();
        await releasePost.promise;
        try {
          await route.continue();
        } catch {
          // Request may already be aborted if panel unmounted on session transition.
        }
        return;
      }
      await route.continue();
    });

    pageA.on("response", onResponse);
    pageA.on("requestfailed", onRequestFailed);

    try {
      await signInBrowser(pageA, userA);
      await openArticleForAuthed(pageA, slug);

      await pageA.fill('textarea[name="comment"]', "Alice already-dispatched comment");
      await pageA.getByRole("button", { name: "Post Comment" }).click();
      await postSeen.promise;
      expect(postCounter.getCount()).toBe(1);

      // Switch session A -> B in Tab B while Alice's POST is already in flight.
      await signOutBrowser(pageB);
      await signInBrowser(pageB, userB);
      await expect(pageA.locator(`nav a[href="/profile/${userB.username}"]`)).toBeVisible();
      await expect(pageA.locator('textarea[name="comment"]')).toBeEnabled();

      // Bob starts drafting in Tab A before Alice's in-flight POST settles.
      await pageA.fill('textarea[name="comment"]', "Bob clean draft during late reply");

      releasePost.resolve();
      const outcome = await postSettled.promise;
      if (outcome.kind === "response") {
        expect(outcome.status).toBe(201);
        const persisted = await listCommentsApi(request, slug);
        expect(persisted).toHaveLength(1);
        expect(persisted[0].body).toBe("Alice already-dispatched comment");
        expect(persisted[0].author.username).toBe(userA.username);
      } else {
        expect(outcome.errorText).toBe("net::ERR_ABORTED");
      }

      // No retry occurred and Bob's draft in Tab A remains untouched and submittable.
      expect(postCounter.getCount()).toBe(1);
      await expect(pageA.locator('textarea[name="comment"]')).toHaveValue(
        "Bob clean draft during late reply",
      );
      await expect(pageA.locator(".comment-form")).toHaveAttribute("data-void-status", "idle");
      expect(errorsA).toEqual([]);
      expect(errorsB).toEqual([]);
    } finally {
      releasePost.resolve();
      pageA.off("response", onResponse);
      pageA.off("requestfailed", onRequestFailed);
      await pageA.close();
      await pageB.close();
    }
  });
});
