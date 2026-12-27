import { execFileSync } from "node:child_process";
import path from "node:path";
import { test, expect, type Locator, type Page } from "@playwright/test";
import { createServer, type ViteDevServer } from "vite";

const REPO_ROOT = path.resolve(import.meta.dirname, "../..");
const BUILD_OUT_DIR = path.join(REPO_ROOT, ".flick", "vite-e2e-build");

let viteServer: ViteDevServer | undefined;
let harnessUrl = "";

async function dispatchSyncInputBurst(
  textarea: Locator,
  values: string[],
  submitInSameTurn = false,
): Promise<void> {
  await textarea.evaluate(
    (el, { vals, trySubmit }) => {
      const ta = el as HTMLTextAreaElement;
      const setter = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")?.set;
      if (!setter) throw new Error("Missing HTMLTextAreaElement.prototype.value setter");
      for (const val of vals) {
        setter.call(ta, val);
        ta.dispatchEvent(new Event("input", { bubbles: true }));
      }
      if (trySubmit) {
        const form = ta.closest("form");
        form?.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
      }
    },
    { vals: values, trySubmit: submitInSameTurn },
  );
}

async function resolveAccessibleDescription(page: Page, selector: string): Promise<string> {
  const cdp = await page.context().newCDPSession(page);
  try {
    await cdp.send("Accessibility.enable");
    const doc = await cdp.send("DOM.getDocument", { depth: -1 });
    const { nodeId } = await cdp.send("DOM.querySelector", {
      nodeId: doc.root.nodeId,
      selector,
    });
    expect(nodeId).toBeGreaterThan(0);
    const { nodes } = await cdp.send("Accessibility.getPartialAXTree", {
      nodeId,
      fetchRelatives: false,
    });
    const axNode = nodes.find((n) => n.role?.value === "textbox") ?? nodes[0];
    return typeof axNode?.description?.value === "string" ? axNode.description.value : "";
  } finally {
    await cdp.detach();
  }
}

test.describe("Void.Submit.Ui multi-form IDs (#159) and bounded input saturation (#158)", () => {
  test.beforeAll(async () => {
    execFileSync(
      process.env.FLICK_BIN ?? "flick",
      [
        "build",
        "--package",
        "void-submit-ui",
        "--target",
        "js",
        "--typescript=false",
        "--out-dir",
        BUILD_OUT_DIR,
        "--color",
        "never",
      ],
      { cwd: REPO_ROOT, stdio: "pipe" },
    );
    viteServer = await createServer({
      root: REPO_ROOT,
      configFile: false,
      envFile: false,
      logLevel: "error",
      server: {
        host: "127.0.0.1",
        port: 0,
      },
    });
    await viteServer.listen();
    const addr = viteServer.httpServer?.address();
    if (!addr || typeof addr === "string") {
      throw new Error("Failed to bind ephemeral Vite server for Void.Submit.Ui safety harness");
    }
    harnessUrl = `http://127.0.0.1:${addr.port}/e2e/submit/ui-safety-harness.html`;
  });

  test.afterAll(async () => {
    await viteServer?.close();
  });

  test("#159: two forms on one page keep DOM IDs and accessible error descriptions strictly local", async ({
    page,
  }) => {
    await page.goto(harnessUrl, { waitUntil: "load" });
    await expect(page.locator("#note-a-body")).toBeVisible();
    await expect(page.locator("#note-b-body")).toBeVisible();

    const textareaA = page.locator("#note-a-body");
    const textareaB = page.locator("#note-b-body");
    const sectionA = page.locator(".harness-section-a");
    const sectionB = page.locator(".harness-section-b");

    // Unique textarea IDs, names, visible labels, and derived error container IDs.
    await expect(page.locator("#note-a-body")).toHaveCount(1);
    await expect(page.locator("#note-b-body")).toHaveCount(1);
    await expect(page.locator("#note-a-body-error")).toHaveCount(1);
    await expect(page.locator("#note-b-body-error")).toHaveCount(1);
    await expect(textareaA).toHaveAttribute("name", "note-a");
    await expect(textareaB).toHaveAttribute("name", "note-b");
    await expect(textareaA).toHaveAttribute("aria-describedby", "note-a-body-error");
    await expect(textareaB).toHaveAttribute("aria-describedby", "note-b-body-error");
    await expect(sectionA.locator(".void-submit-label")).toHaveText("Form A Note");
    await expect(sectionB.locator(".void-submit-label")).toHaveText("Form B Note");

    // Keep Form A valid ("Valid A") and trigger validation error on blank Form B.
    await expect(textareaA).toHaveValue("Valid A");
    await sectionB.getByRole("button", { name: "Submit Form B" }).click();

    await expect(textareaA).toHaveAttribute("aria-invalid", "false");
    await expect(textareaB).toHaveAttribute("aria-invalid", "true");
    await expect(page.locator("#note-a-body-error")).toHaveAttribute("aria-hidden", "true");
    await expect(page.locator("#note-b-body-error")).toHaveAttribute("role", "alert");
    await expect(page.locator("#note-b-body-error")).toContainText("Form body can't be blank");

    // Verify Chromium's real accessible description resolves ONLY to Form B's own alert.
    expect(await resolveAccessibleDescription(page, "#note-a-body")).toBe("");
    expect(await resolveAccessibleDescription(page, "#note-b-body")).toBe(
      "Form body can't be blank",
    );

    // Secondary error slot on Form B uses `<field_id>-error-other` without touching Form A.
    await page.getByTestId("add-secondary-b").click();
    await expect(page.locator("#note-b-body-error-other")).toHaveCount(1);
    await expect(page.locator("#note-b-body-error-other")).toHaveAttribute("role", "alert");
    await expect(page.locator("#note-b-body-error-other")).toContainText("Secondary title error");
    await expect(page.locator("#note-a-body-error-other")).toHaveCount(0);

    // Correcting Form B clears its error alert and accessible description cleanly without affecting Form A.
    await textareaB.fill("Corrected B draft");
    await expect(textareaB).toHaveAttribute("aria-invalid", "false");
    await expect(page.locator("#note-b-body-error")).toHaveAttribute("aria-hidden", "true");
    await expect(page.locator("#note-b-body-error-other")).toHaveCount(0);
    expect(await resolveAccessibleDescription(page, "#note-b-body")).toBe("");

    await sectionB.getByRole("button", { name: "Submit Form B" }).click();
    await expect(page.getByTestId("form-b-submit-count")).toHaveText("1");
    await expect(page.getByTestId("form-b-last-submitted")).toHaveText("Corrected B draft");

    // Form A remained valid and untouched throughout.
    await expect(textareaA).toHaveValue("Valid A");
    await expect(page.getByTestId("form-a-submit-count")).toHaveText("0");
    expect(await resolveAccessibleDescription(page, "#note-a-body")).toBe("");
  });

  test("#158: 65 synchronous edits succeed; 66+ edits visibly block submit with zero writes; Sync draft button restores committed draft", async ({
    page,
  }) => {
    await page.goto(harnessUrl, { waitUntil: "load" });
    await page.getByTestId("reset-form-a").click();

    const sectionA = page.locator(".harness-section-a");
    const sectionB = page.locator(".harness-section-b");
    const textareaA = page.locator("#note-a-body");
    const submitA = sectionA.getByRole("button", { name: "Submit Form A" });
    const submitB = sectionB.getByRole("button", { name: "Submit Form B" });

    // Case 1: Exactly 65 distinct synchronous values in one JS turn (1 running + 64 queued) succeed.
    const batch65 = Array.from({ length: 65 }, (_, i) => `v${i + 1}`);
    await dispatchSyncInputBurst(textareaA, batch65);

    await expect(page.getByTestId("form-a-draft")).toHaveText("v65");
    await expect(textareaA).toHaveValue("v65");
    await expect(sectionA.locator('[data-void-role="input-saturation"]')).toHaveCount(0);
    await expect(submitA).toBeEnabled();

    await submitA.click();
    await expect(page.getByTestId("form-a-submit-count")).toHaveText("1");
    await expect(page.getByTestId("form-a-last-submitted")).toHaveText("v65");

    // Reset Form A for Case 2: 66 distinct synchronous values in one JS turn + immediate programmatic submit.
    await page.getByTestId("reset-form-a").click();
    await expect(page.getByTestId("form-a-draft")).toHaveText("");
    await expect(page.getByTestId("form-a-submit-count")).toHaveText("0");

    const batch66 = Array.from({ length: 66 }, (_, i) => `s${i + 1}`);
    await dispatchSyncInputBurst(textareaA, batch66, true);

    // Saturation banner appears with role="alert"; submit is blocked and zero writes happened.
    const satAlertA = sectionA.locator('[data-void-role="input-saturation"]');
    await expect(satAlertA).toBeVisible();
    await expect(satAlertA).toHaveAttribute("role", "alert");
    await expect(satAlertA).toContainText("out of sync with the draft");
    await expect(submitA).toBeDisabled();
    await expect(textareaA).toHaveValue("s66");
    await expect(page.getByTestId("form-a-draft")).toHaveText("s65");
    await expect(page.getByTestId("form-a-submit-count")).toHaveText("0");

    // Programmatic submit while saturated must still fire zero writes.
    await sectionA.locator("form").evaluate((form: HTMLFormElement) => {
      form.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
    });
    await expect(page.getByTestId("form-a-submit-count")).toHaveText("0");

    // Saturation is strictly local to Form A: Form B stays enabled and submits normally.
    await expect(sectionB.locator('[data-void-role="input-saturation"]')).toHaveCount(0);
    await expect(submitB).toBeEnabled();
    await page.locator("#note-b-body").fill("Independent B");
    await submitB.click();
    await expect(page.getByTestId("form-b-submit-count")).toHaveText("1");
    await expect(page.getByTestId("form-b-last-submitted")).toHaveText("Independent B");

    // Recovery path (a): clicking Sync draft restores DOM to committed s65 with ZERO writes.
    const syncBtnA = sectionA.getByRole("button", { name: "Sync draft" });
    await expect(syncBtnA).toBeVisible();
    await syncBtnA.click();

    await expect(satAlertA).toHaveCount(0);
    await expect(textareaA).toHaveValue("s65");
    await expect(page.getByTestId("form-a-draft")).toHaveText("s65");
    await expect(submitA).toBeEnabled();
    await expect(page.getByTestId("form-a-submit-count")).toHaveText("0");

    // Verify React _valueTracker stayed in sync: typing "s66" (the exact pre-sync value) must register.
    await textareaA.fill("s66");
    await expect(page.getByTestId("form-a-draft")).toHaveText("s66");
    await submitA.click();
    await expect(page.getByTestId("form-a-submit-count")).toHaveText("1");
    await expect(page.getByTestId("form-a-last-submitted")).toHaveText("s66");
  });

  test("#158: recovery via subsequent edit, alternating duplicate burst, and 66 separate keystrokes across turns", async ({
    page,
  }) => {
    await page.goto(harnessUrl, { waitUntil: "load" });
    await page.getByTestId("reset-form-a").click();

    const sectionA = page.locator(".harness-section-a");
    const textareaA = page.locator("#note-a-body");
    const submitA = sectionA.getByRole("button", { name: "Submit Form A" });
    const satAlertA = sectionA.locator('[data-void-role="input-saturation"]');

    // Recovery path (b): saturate with 70 synchronous values, then make one subsequent edit after drain.
    const batch70 = Array.from({ length: 70 }, (_, i) => `b${i + 1}`);
    await dispatchSyncInputBurst(textareaA, batch70);

    await expect(satAlertA).toBeVisible();
    await expect(submitA).toBeDisabled();
    await expect(textareaA).toHaveValue("b70");
    await expect(page.getByTestId("form-a-draft")).toHaveText("b65");
    await expect(page.getByTestId("form-a-submit-count")).toHaveText("0");

    // Subsequent edit after queue drain reconciles DOM and draft to exact visible text with zero writes.
    await textareaA.focus();
    await textareaA.evaluate((el: HTMLTextAreaElement) => {
      el.setSelectionRange(el.value.length, el.value.length);
    });
    await page.keyboard.type("!");

    await expect(satAlertA).toHaveCount(0);
    await expect(submitA).toBeEnabled();
    await expect(textareaA).toHaveValue("b70!");
    await expect(page.getByTestId("form-a-draft")).toHaveText("b70!");
    await expect(page.getByTestId("form-a-submit-count")).toHaveText("0");

    await submitA.click();
    await expect(page.getByTestId("form-a-submit-count")).toHaveText("1");
    await expect(page.getByTestId("form-a-last-submitted")).toHaveText("b70!");

    // Alternating duplicate burst (66 alternating "x"/"y") saturates cleanly and recovers on next edit.
    await page.getByTestId("reset-form-a").click();
    const alternating66 = Array.from({ length: 66 }, (_, i) => (i % 2 === 0 ? "x" : "y"));
    await dispatchSyncInputBurst(textareaA, alternating66);

    await expect(satAlertA).toBeVisible();
    await expect(submitA).toBeDisabled();
    await expect(textareaA).toHaveValue("y");
    await expect(page.getByTestId("form-a-draft")).toHaveText("x");

    await textareaA.fill("z");
    await expect(satAlertA).toHaveCount(0);
    await expect(submitA).toBeEnabled();
    await expect(page.getByTestId("form-a-draft")).toHaveText("z");
    await submitA.click();
    await expect(page.getByTestId("form-a-last-submitted")).toHaveText("z");

    // 66 separate keystrokes across turns succeed cleanly with zero saturation.
    await page.getByTestId("reset-form-a").click();
    await textareaA.focus();
    const typed66 = "k".repeat(66);
    await page.keyboard.type(typed66);

    await expect(satAlertA).toHaveCount(0);
    await expect(submitA).toBeEnabled();
    await expect(textareaA).toHaveValue(typed66);
    await expect(page.getByTestId("form-a-draft")).toHaveText(typed66);

    await submitA.click();
    await expect(page.getByTestId("form-a-submit-count")).toHaveText("1");
    await expect(page.getByTestId("form-a-last-submitted")).toHaveText(typed66);
  });
});
