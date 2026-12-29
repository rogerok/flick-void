import { test, expect, type Page } from "@playwright/test";

const HARNESS_URL = process.env.HARNESS_URL ?? "http://127.0.0.1:8040";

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

interface MockComment {
  id: number;
  createdAt: string;
  updatedAt: string;
  body: string;
  author: {
    username: string;
    bio: string | null;
    image: string | null;
    following: boolean;
  };
}

function makeMockComments(count: number, authorUsername: string): MockComment[] {
  const comments: MockComment[] = [];
  for (let i = 1; i <= count; i += 1) {
    comments.push({
      id: i,
      createdAt: "2026-01-01T00:00:00.000Z",
      updatedAt: "2026-01-01T00:00:00.000Z",
      body: `Mock comment #${i}`,
      author: {
        username: i % 2 === 1 ? authorUsername : "other_author",
        bio: null,
        image: null,
        following: false,
      },
    });
  }
  return comments;
}

interface RenderCounterWindow extends Window {
  __voidRenderCounts?: Record<string, number>;
  __voidTotalCommits?: number;
  __voidResetRenderCounts?: () => void;
}

async function installReactRenderCounter(page: Page): Promise<void> {
  await page.addInitScript(() => {
    const PERFORMED_WORK = 1;
    const counts: Record<string, number> = Object.create(null);
    let totalCommits = 0;
    let prevCommitFibers = new Set<object>();

    function nameOf(fiber: {
      elementType?: { displayName?: string; name?: string; type?: { displayName?: string; name?: string } };
      type?: { displayName?: string; name?: string; type?: { displayName?: string; name?: string } };
    }): string | null {
      const et = fiber.elementType;
      if (et) {
        if (typeof et.displayName === "string" && et.displayName.length > 0) return et.displayName;
        if (et.type && typeof et.type.displayName === "string" && et.type.displayName.length > 0) {
          return et.type.displayName;
        }
      }
      const t = fiber.type;
      if (t) {
        if (typeof t.displayName === "string" && t.displayName.length > 0) return t.displayName;
        if (t.type && typeof t.type.displayName === "string" && t.type.displayName.length > 0) {
          return t.type.displayName;
        }
      }
      return null;
    }

    function walk(fiber: any, nextCommitFibers: Set<object>): void {
      if (!fiber) return;
      nextCommitFibers.add(fiber);
      if (!prevCommitFibers.has(fiber) && (fiber.flags & PERFORMED_WORK) !== 0) {
        const label = nameOf(fiber);
        if (label !== null) {
          counts[label] = (counts[label] ?? 0) + 1;
        }
      }
      walk(fiber.child, nextCommitFibers);
      walk(fiber.sibling, nextCommitFibers);
    }

    const w = window as unknown as RenderCounterWindow & {
      __REACT_DEVTOOLS_GLOBAL_HOOK__?: Record<string, unknown>;
    };
    w.__voidRenderCounts = counts;
    w.__voidTotalCommits = 0;
    w.__voidResetRenderCounts = () => {
      for (const k of Object.keys(counts)) {
        delete counts[k];
      }
      totalCommits = 0;
      w.__voidTotalCommits = 0;
    };

    const existing = w.__REACT_DEVTOOLS_GLOBAL_HOOK__;
    const hook: Record<string, unknown> = existing ?? {
      supportsFiber: true,
      renderers: new Map(),
      inject(renderer: unknown) {
        const id = (hook.renderers as Map<number, unknown>).size + 1;
        (hook.renderers as Map<number, unknown>).set(id, renderer);
        return id;
      },
      onCommitFiberUnmount() {
        // no-op
      },
      onPostCommitFiberRoot() {
        // no-op
      },
    };
    const prevCommit = typeof hook.onCommitFiberRoot === "function" ? hook.onCommitFiberRoot : null;
    hook.onCommitFiberRoot = (id: unknown, root: any, priority: unknown) => {
      totalCommits += 1;
      w.__voidTotalCommits = totalCommits;
      if (root && root.current) {
        const nextCommitFibers = new Set<object>();
        walk(root.current, nextCommitFibers);
        prevCommitFibers = nextCommitFibers;
      }
      if (prevCommit) {
        (prevCommit as (i: unknown, r: unknown, p: unknown) => void)(id, root, priority);
      }
    };
    w.__REACT_DEVTOOLS_GLOBAL_HOOK__ = hook;
  });
}

async function getRenderCounts(page: Page): Promise<{
  counts: Record<string, number>;
  commits: number;
}> {
  return page.evaluate(() => {
    const w = window as unknown as RenderCounterWindow;
    return {
      counts: { ...(w.__voidRenderCounts ?? {}) },
      commits: w.__voidTotalCommits ?? 0,
    };
  });
}

async function resetRenderCounts(page: Page): Promise<void> {
  await page.evaluate(() => {
    const w = window as unknown as RenderCounterWindow;
    w.__voidResetRenderCounts?.();
  });
}

async function waitForNextFrame(page: Page): Promise<void> {
  await page.evaluate(
    () => new Promise<void>((resolve) => requestAnimationFrame(() => requestAnimationFrame(() => resolve()))),
  );
}

test.describe("Issue #279: Isolate comment card rendering from draft keystrokes", () => {
  test("N=1000 mocked comments: typing 20 draft characters triggers 0 comment_card renders", async ({
    page,
  }) => {
    const slug = "perf-1000-comments";
    const user = "alice";
    const mockComments = makeMockComments(1000, user);

    await installReactRenderCounter(page);

    await page.route(`**/api/articles/${slug}/comments`, async (route) => {
      if (route.request().method() === "GET") {
        await route.fulfill({
          status: 200,
          contentType: "application/json",
          body: JSON.stringify({ comments: mockComments }),
        });
        return;
      }
      await route.continue();
    });

    await page.goto(`${HARNESS_URL}/submit-harness.html?slug=${slug}&user=${user}`, {
      waitUntil: "load",
    });

    const cards = page.locator(".card:not(.comment-form)");
    await expect(cards).toHaveCount(1000);
    await expect(page.locator(".void-comments-loading")).toHaveCount(0);
    await waitForNextFrame(page);

    // Sanity check: the DevTools hook MUST have observed all 1000 initial comment_card renders.
    const initial = await getRenderCounts(page);
    expect(initial.counts["Conduit.App.Comments.comment_card"]).toBe(1000);

    const textarea = page.locator('textarea[name="comment"]');
    await textarea.click();
    await resetRenderCounts(page);

    const sample = "abcdefghijklmnopqrst";
    const startMs = Date.now();
    await page.keyboard.type(sample, { delay: 0 });
    await expect(textarea).toHaveValue(sample);
    await waitForNextFrame(page);
    const elapsedMs = Date.now() - startMs;

    const afterTyping = await getRenderCounts(page);
    const cardRenders = afterTyping.counts["Conduit.App.Comments.comment_card"] ?? 0;
    const listRenders = afterTyping.counts["Conduit.App.Comments.comments_list"] ?? 0;
    const panelRenders = afterTyping.counts["Conduit.App.Comments.panel"] ?? 0;

    console.log(
      `[issue-279 N=1000 20-keystrokes] comment_card=${cardRenders} comments_list=${listRenders} panel=${panelRenders} commits=${afterTyping.commits} elapsed_ms=${elapsedMs}`,
    );

    expect(afterTyping.commits).toBeGreaterThan(0);
    expect(cardRenders).toBe(0);
    expect(listRenders).toBe(0);
    expect(panelRenders).toBe(0);
  });

  test("append, per-card pending delete, delete failure banner, delete removal, and reload update only affected keyed cards", async ({
    page,
  }) => {
    const slug = "perf-keyed-mutations";
    const user = "alice";
    const initialCount = 100;
    let serverComments = makeMockComments(initialCount, user);

    const deleteHoldSeen = deferred<void>();
    const releaseDeleteHold = deferred<void>();
    let deleteAttempts = 0;
    let postAttempts = 0;

    await installReactRenderCounter(page);

    await page.route(`**/api/articles/${slug}/comments`, async (route) => {
      const method = route.request().method();
      if (method === "GET") {
        await route.fulfill({
          status: 200,
          contentType: "application/json",
          body: JSON.stringify({ comments: serverComments }),
        });
        return;
      }
      if (method === "POST") {
        postAttempts += 1;
        const parsed = JSON.parse(route.request().postData() ?? "{}");
        if (postAttempts === 1) {
          const created: MockComment = {
            id: 1001,
            createdAt: "2026-01-02T00:00:00.000Z",
            updatedAt: "2026-01-02T00:00:00.000Z",
            body: parsed.comment.body,
            author: { username: user, bio: null, image: null, following: false },
          };
          serverComments = [...serverComments, created];
          await route.fulfill({
            status: 201,
            contentType: "application/json",
            body: JSON.stringify({ comment: created }),
          });
          return;
        }
        // Second POST returns 500 (UncertainOutcome) so coordinator triggers a fresh GET reload.
        serverComments = [
          { ...serverComments[0], body: "Reloaded comment #1" },
          ...serverComments.slice(1),
          {
            id: 1002,
            createdAt: "2026-01-03T00:00:00.000Z",
            updatedAt: "2026-01-03T00:00:00.000Z",
            body: parsed.comment.body,
            author: { username: user, bio: null, image: null, following: false },
          },
        ];
        await route.fulfill({ status: 500, contentType: "application/json", body: "" });
        return;
      }
      await route.continue();
    });

    await page.route(`**/api/articles/${slug}/comments/1001`, async (route) => {
      if (route.request().method() === "DELETE") {
        deleteAttempts += 1;
        if (deleteAttempts === 1) {
          deleteHoldSeen.resolve();
          await releaseDeleteHold.promise;
          await route.fulfill({ status: 500, contentType: "application/json", body: "" });
          return;
        }
        serverComments = serverComments.filter((c) => c.id !== 1001);
        await route.fulfill({ status: 204, body: "" });
        return;
      }
      await route.continue();
    });

    await page.goto(`${HARNESS_URL}/submit-harness.html?slug=${slug}&user=${user}`, {
      waitUntil: "load",
    });

    const cards = page.locator(".card:not(.comment-form)");
    await expect(cards).toHaveCount(initialCount);
    await waitForNextFrame(page);

    // Tag every mounted card DOM element to prove unchanged keyed cards stay mounted in place.
    await page.evaluate(() => {
      const nodes = document.querySelectorAll(".card:not(.comment-form)");
      nodes.forEach((el, idx) => {
        (el as HTMLElement & { __voidCardIndex?: number }).__voidCardIndex = idx + 1;
      });
    });

    // 1. Append a new comment: only the 1 new card renders; all 100 existing cards skip render & stay mounted.
    const textarea = page.locator('textarea[name="comment"]');
    const submitBtn = page.getByRole("button", { name: "Post Comment" });
    await textarea.fill("Newly appended comment");
    await waitForNextFrame(page);
    await resetRenderCounts(page);

    await submitBtn.click();
    await expect(cards).toHaveCount(initialCount + 1);
    const appendedCard = page.locator(".card:not(.comment-form)", {
      hasText: "Newly appended comment",
    });
    await expect(appendedCard).toBeVisible();
    await waitForNextFrame(page);

    const afterAppend = await getRenderCounts(page);
    expect(afterAppend.counts["Conduit.App.Comments.comment_card"] ?? 0).toBe(1);
    expect(postAttempts).toBe(1);

    const intactAfterAppend = await page.evaluate((n) => {
      const nodes = document.querySelectorAll(".card:not(.comment-form)");
      for (let i = 0; i < n; i += 1) {
        if ((nodes[i] as HTMLElement & { __voidCardIndex?: number }).__voidCardIndex !== i + 1) {
          return false;
        }
      }
      return true;
    }, initialCount);
    expect(intactAfterAppend).toBe(true);

    // 2. Start DELETE on card #1001 and hold in flight: ONLY card #1001 re-renders to disable its button.
    await resetRenderCounts(page);
    const deleteBtn1001 = appendedCard.locator(".mod-options button");
    const deleteBtn1 = cards.first().locator(".mod-options button");
    await deleteBtn1001.click();
    await deleteHoldSeen.promise;
    await expect(deleteBtn1001).toBeDisabled();
    await expect(deleteBtn1).toBeEnabled();
    await waitForNextFrame(page);

    const afterPending = await getRenderCounts(page);
    expect(afterPending.counts["Conduit.App.Comments.comment_card"] ?? 0).toBe(1);
    expect(afterPending.counts["Conduit.App.Comments.comments_list"] ?? 0).toBe(0);

    // 3. Fail DELETE with 500: error banner appears, ONLY card #1001 re-renders to re-enable button.
    await resetRenderCounts(page);
    releaseDeleteHold.resolve();
    const deleteError = page.locator('[data-void-role="delete-error"]');
    await expect(deleteError).toBeVisible();
    await expect(deleteError).toContainText(
      "Could not confirm whether the comment was deleted: Server error (500).",
    );
    await expect(deleteBtn1001).toBeEnabled();
    await waitForNextFrame(page);

    const afterDeleteFail = await getRenderCounts(page);
    expect(afterDeleteFail.counts["Conduit.App.Comments.comment_card"] ?? 0).toBe(1);
    expect(afterDeleteFail.counts["Conduit.App.Comments.comments_list"] ?? 0).toBe(0);

    // 4. Retry DELETE with 204: card #1001 unmounts cleanly, error banner clears, 0 remaining cards re-render.
    await resetRenderCounts(page);
    await deleteBtn1001.click();
    await expect(cards).toHaveCount(initialCount);
    await expect(deleteError).toHaveCount(0);
    await waitForNextFrame(page);

    const afterDeleteOk = await getRenderCounts(page);
    // At most 1 render for card #1001 entering DeleteInFlight before 204 removes it; 0 renders of remaining 100 cards.
    expect(afterDeleteOk.counts["Conduit.App.Comments.comment_card"] ?? 0).toBeLessThanOrEqual(1);

    const intactAfterDelete = await page.evaluate((n) => {
      const nodes = document.querySelectorAll(".card:not(.comment-form)");
      if (nodes.length !== n) return false;
      for (let i = 0; i < n; i += 1) {
        if ((nodes[i] as HTMLElement & { __voidCardIndex?: number }).__voidCardIndex !== i + 1) {
          return false;
        }
      }
      return true;
    }, initialCount);
    expect(intactAfterDelete).toBe(true);

    // 5. Reload via UncertainOutcome (POST 500 -> fresh GET): keyed DOM nodes update in place & new card mounts.
    await textarea.fill("Uncertain reload comment");
    await submitBtn.click();
    await expect(cards).toHaveCount(initialCount + 1);
    await expect(cards.first()).toContainText("Reloaded comment #1");
    await expect(cards.last()).toContainText("Uncertain reload comment");
    await expect(page.locator(".comment-form")).toHaveAttribute(
      "data-void-status",
      "awaiting-user-decision",
    );
    expect(postAttempts).toBe(2);

    const firstCardKeptDomNode = await page.evaluate(() => {
      const first = document.querySelector(".card:not(.comment-form)") as
        | (HTMLElement & { __voidCardIndex?: number })
        | null;
      return first?.__voidCardIndex === 1;
    });
    expect(firstCardKeptDomNode).toBe(true);
  });
});
