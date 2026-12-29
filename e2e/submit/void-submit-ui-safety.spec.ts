import { execFileSync } from "node:child_process";
import path from "node:path";
import { test, expect, type Locator, type Page } from "@playwright/test";
import { createServer, type ViteDevServer } from "vite";

const REPO_ROOT = path.resolve(import.meta.dirname, "../..");
const BUILD_OUT_DIR = path.join(REPO_ROOT, ".flick", "vite-e2e-build");
const CORE_BUILD_OUT_DIR = path.join(REPO_ROOT, ".flick", "vite-e2e-core-build");

const FIFO_HARNESS_HTML_PATH = "/__void_fifo_harness__.html";
const FIFO_HARNESS_JS_PATH = "/__void_fifo_harness__.js";

const FIFO_HARNESS_HTML = `<!doctype html>
<html lang="en">
  <head>
    <meta charset="utf-8" />
    <meta name="viewport" content="width=device-width, initial-scale=1" />
    <title>Void.Submit.Ui FIFO Harness (#302)</title>
  </head>
  <body>
    <div id="app"></div>
    <script type="module" src="${FIFO_HARNESS_JS_PATH}"></script>
  </body>
</html>
`;

const FIFO_HARNESS_JS = `
import { err, none, ok } from "@flick-lang/runtime/core/data";
import { state } from "@flick-lang/runtime/rt/atoms/registry";
import { READ, registryHere } from "@flick-lang/runtime/rt/atoms/services";
import { atomLayer } from "@flick-lang/runtime/rt/effect/reactivity/Atom";
import { runIn, Suspend } from "@flick-lang/runtime/rt/fiber";
import { operation } from "@flick-lang/runtime/rt/handle";
import { layerRun } from "@flick-lang/runtime/rt/layer";
import { run } from "@flick-lang/runtime/rt/runner/browser";
import {
  uiContainer,
  uiDiv,
  uiFragment,
  uiHeading,
  uiMount,
  uiRender,
  uiSpan,
  uiText,
  uiView,
  uiWithHost,
} from "@flick-lang/runtime/rt/ui";

import * as SubmitContract from "/.flick/vite-e2e-core-build/Void/Submit/Contract.js";
import * as SubmitCore from "/.flick/vite-e2e-core-build/Void/Submit/Core.js";
import * as SubmitUi from "/.flick/vite-e2e-build/Void/Submit/Ui.js";

const readAtomOp = operation(READ, "get", 1);
const readAtom = (atom) => runIn(readAtomOp(atom));

const FieldBody = "Body";
const eqField = { eq: (a) => (b) => a === b };

const emptyHost = {
  id: none,
  class_name: none,
  role: none,
  aria_label: none,
  aria_describedby: none,
  aria_hidden: none,
  aria_invalid: none,
  aria_pressed: none,
  aria_live: none,
  tab_index: none,
  auto_capitalize: none,
  auto_correct: none,
  wrap: none,
  name: none,
  input_type: none,
  data: [],
};

function withTestId(testid, node) {
  return uiWithHost({ ...emptyHost, data: [["testid", testid]] }, node);
}

const binding = {
  initial: { body: "" },
  validate: (draft) => {
    const trimmed = draft.body.trim();
    if (trimmed.length === 0) {
      return err([SubmitContract.field_error(FieldBody)("can't be blank")]);
    }
    return ok(draft.body);
  },
  encode: (validBody) => validBody,
  extract: (wireOut) => wireOut,
  after_success: SubmitContract.ClearIfUnchanged,
};

const params = new URLSearchParams(window.location.search);
const policyParam = params.get("policy") === "allow-edit" ? "allow-edit" : "lock";
const editPolicy =
  policyParam === "allow-edit"
    ? SubmitContract.AllowEditDuringSubmit
    : SubmitContract.LockDuringSubmit;

const formConfig = SubmitUi.form_config(eqField)({
  primary_field: FieldBody,
  field_id: "fifo-body",
  field_name: "fifo-comment",
  read_text: (draft) => draft.body,
  write_text: (text) => (_draft) => ({ body: text }),
  format_op_error: (e) => String(e),
});

function statusName(status) {
  const tag = status && status._tag ? status._tag : "";
  if (tag.startsWith("StatusIdle#")) return "idle";
  if (tag.startsWith("StatusSubmitting#")) return "submitting";
  if (tag.startsWith("StatusReconcilingUncertain#")) return "reconciling";
  if (tag.startsWith("StatusAwaitingUserDecision#")) return "awaiting-decision";
  if (tag.startsWith("StatusRefreshingCommitted#")) return "refreshing";
  return tag;
}

function makeInitial() {
  return {
    model: SubmitCore.init("scope-1")(editPolicy)(binding),
    instanceSeq: 1,
    submitted: [],
    pendingWrites: [],
    trace: [],
  };
}

const harnessAtom = state(makeInitial());
let activeRegistry = null;
let barrierWaiter = null;
let pauseAfterNextDraft = false;

function applyCoreMsg(msg, cur) {
  const tag = msg && msg._tag ? msg._tag : "";
  const nextTrace = [...cur.trace];
  if (tag.startsWith("DraftChanged#")) {
    nextTrace.push("draft:" + msg._0.draft.body);
  } else if (tag.startsWith("SubmitRequested#")) {
    nextTrace.push("submit");
  } else if (tag.startsWith("ContextReset#")) {
    nextTrace.push("reset:" + msg._0.scope_key);
  }
  const tr = SubmitCore.update(eqField)(binding)(msg)(cur.model);
  const nextSubmitted = [...cur.submitted];
  const nextPending = [...cur.pendingWrites];
  for (const eff of tr.effects) {
    if (eff && eff._tag && eff._tag.startsWith("SendWrite#")) {
      nextSubmitted.push({ scope: eff._0.scope_key, payload: eff._0.payload });
      nextPending.push(eff._0);
    }
  }
  return {
    model: tr.model,
    instanceSeq: tag.startsWith("ContextReset#") ? cur.instanceSeq + 1 : cur.instanceSeq,
    submitted: nextSubmitted,
    pendingWrites: nextPending,
    trace: nextTrace,
  };
}

function dispatchExternal(msg) {
  if (!activeRegistry) throw new Error("Harness registry not mounted");
  activeRegistry.update(harnessAtom, (cur) => applyCoreMsg(msg, cur));
}

window.__voidFifoHarness = {
  reset: () => {
    if (!activeRegistry) throw new Error("Harness registry not mounted");
    pauseAfterNextDraft = false;
    if (barrierWaiter) {
      const release = barrierWaiter;
      barrierWaiter = null;
      release();
    }
    activeRegistry.set(harnessAtom, makeInitial());
  },
  pauseAfterNextDraft: () => {
    pauseAfterNextDraft = true;
  },
  isBarrierPaused: () => barrierWaiter !== null,
  releaseBarrier: () => {
    if (!barrierWaiter) return false;
    const release = barrierWaiter;
    barrierWaiter = null;
    release();
    return true;
  },
  switchInstance: (nextScope) => {
    dispatchExternal(SubmitContract.ContextReset({ scope_key: nextScope }));
  },
  settleNextWrite: () => {
    if (!activeRegistry) throw new Error("Harness registry not mounted");
    const cur = activeRegistry.get(harnessAtom);
    if (cur.pendingWrites.length === 0) return false;
    const [req, ...rest] = cur.pendingWrites;
    activeRegistry.update(harnessAtom, (latest) => {
      const updated = applyCoreMsg(
        SubmitContract.WriteCompleted({
          attempt: req.attempt,
          outcome: SubmitContract.Accepted(req.payload),
        }),
        { ...latest, pendingWrites: rest },
      );
      return updated;
    });
    return true;
  },
  snapshot: () => {
    if (!activeRegistry) throw new Error("Harness registry not mounted");
    const cur = activeRegistry.get(harnessAtom);
    const view = SubmitCore.to_view(eqField)(cur.model);
    return {
      policy: policyParam,
      instanceKey: cur.model.scope_key + "#" + cur.instanceSeq,
      draft: view.draft.body,
      status: statusName(view.status),
      fieldErrors: view.field_errors.map((fe) => SubmitContract.field_error_message(fe)),
      submitted: cur.submitted,
      pendingCount: cur.pendingWrites.length,
      trace: cur.trace,
    };
  },
};

const fifoView = uiView(() => {
  const s = readAtom(harnessAtom);
  const view = SubmitCore.to_view(eqField)(s.model);
  const instanceKey = s.model.scope_key + "#" + s.instanceSeq;
  return uiDiv({ class_name: "void-fifo-harness" }, [
    uiHeading([uiText("Void.Submit.Ui FIFO Harness")]),
    uiDiv({ class_name: "fifo-telemetry" }, [
      withTestId("fifo-policy", uiSpan({ class_name: "" }, [uiText(policyParam)])),
      withTestId("fifo-instance", uiSpan({ class_name: "" }, [uiText(instanceKey)])),
      withTestId("fifo-draft", uiSpan({ class_name: "" }, [uiText(view.draft.body)])),
      withTestId("fifo-status", uiSpan({ class_name: "" }, [uiText(statusName(view.status))])),
      withTestId("fifo-submit-count", uiSpan({ class_name: "" }, [uiText(String(s.submitted.length))])),
      withTestId(
        "fifo-last-submitted",
        uiSpan({ class_name: "" }, [
          uiText(s.submitted.length > 0 ? s.submitted[s.submitted.length - 1].payload : ""),
        ]),
      ),
      withTestId(
        "fifo-all-submitted",
        uiSpan({ class_name: "" }, [uiText(JSON.stringify(s.submitted))]),
      ),
    ]),
    SubmitUi.submit_form({
      instance_key: instanceKey,
      view,
      config: formConfig,
      footer_leading: uiFragment([]),
      on_msg: (msg) => {
        registryHere().update(harnessAtom, (cur) => applyCoreMsg(msg, cur));
        if (pauseAfterNextDraft && msg && msg._tag && msg._tag.startsWith("DraftChanged#")) {
          pauseAfterNextDraft = false;
          return new Suspend((resolve) => {
            barrierWaiter = () => resolve(undefined);
            return () => {
              barrierWaiter = null;
            };
          });
        }
        return undefined;
      },
    }),
  ]);
});

function main() {
  const root = uiContainer("app");
  if (!root) throw new Error("Missing #app container");
  return layerRun(atomLayer, () => {
    activeRegistry = registryHere();
    return uiMount(root, () => undefined, uiRender(fifoView, undefined));
  });
}

run(main);
`;

let viteServer: ViteDevServer | undefined;
let viteBaseUrl = "";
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

test.describe("Void.Submit.Ui multi-form IDs (#159), bounded saturation (#158), and FIFO submit ordering (#302)", () => {
  test.beforeAll(async () => {
    const flickBin = process.env.FLICK_BIN ?? "flick";
    execFileSync(
      flickBin,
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
    execFileSync(
      flickBin,
      [
        "build",
        "--package",
        "void-submit-core",
        "--target",
        "js",
        "--typescript=false",
        "--out-dir",
        CORE_BUILD_OUT_DIR,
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
      plugins: [
        {
          name: "void-fifo-harness",
          resolveId(id) {
            if (id === FIFO_HARNESS_JS_PATH) return "\0void-fifo-harness.js";
            return null;
          },
          load(id) {
            if (id === "\0void-fifo-harness.js") return FIFO_HARNESS_JS;
            return null;
          },
          configureServer(server) {
            server.middlewares.use((req, res, next) => {
              const pathname = (req.url ?? "").split("?")[0];
              if (pathname === FIFO_HARNESS_HTML_PATH) {
                res.statusCode = 200;
                res.setHeader("Content-Type", "text/html; charset=utf-8");
                res.end(FIFO_HARNESS_HTML);
                return;
              }
              next();
            });
          },
        },
      ],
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
    viteBaseUrl = `http://127.0.0.1:${addr.port}`;
    harnessUrl = `${viteBaseUrl}/e2e/submit/ui-safety-harness.html`;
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

  for (const policy of ["lock", "allow-edit"] as const) {
    test(`#302 (${policy}): N=2 and N=65 same-turn submits, ["   ", "valid"], and ["oops", ""] preserve strict FIFO order`, async ({
      page,
    }) => {
      const pageErrors: string[] = [];
      page.on("pageerror", (e) => pageErrors.push(e.message));

      await page.goto(`${viteBaseUrl}${FIFO_HARNESS_HTML_PATH}?policy=${policy}`, {
        waitUntil: "load",
      });
      const textarea = page.locator("#fifo-body");
      await expect(textarea).toBeVisible();
      await expect(page.getByTestId("fifo-policy")).toHaveText(policy);

      // 1. N=2 (["a", "ab"]) + same-turn submit -> submits "ab", never stale "a".
      await dispatchSyncInputBurst(textarea, ["a", "ab"], true);
      await expect(page.getByTestId("fifo-submit-count")).toHaveText("1");
      await expect(page.getByTestId("fifo-last-submitted")).toHaveText("ab");
      await expect(page.getByTestId("fifo-status")).toHaveText("submitting");
      await expect(page.locator('[data-void-role="input-saturation"]')).toHaveCount(0);

      // Settle write -> ClearIfUnchanged clears textarea cleanly in both policies (no fake mid-flight edit!).
      const settled1 = await page.evaluate(() =>
        (window as unknown as { __voidFifoHarness: { settleNextWrite: () => boolean } })
          .__voidFifoHarness.settleNextWrite(),
      );
      expect(settled1).toBe(true);
      await expect(page.getByTestId("fifo-status")).toHaveText("idle");
      await expect(page.getByTestId("fifo-draft")).toHaveText("");
      await expect(textarea).toHaveValue("");

      // 2. N=65 (["v1".."v65"]) + same-turn submit -> submits "v65", zero saturation, zero overflow.
      const batch65 = Array.from({ length: 65 }, (_, i) => `v${i + 1}`);
      await dispatchSyncInputBurst(textarea, batch65, true);
      await expect(page.getByTestId("fifo-submit-count")).toHaveText("2");
      await expect(page.getByTestId("fifo-last-submitted")).toHaveText("v65");
      await expect(page.getByTestId("fifo-draft")).toHaveText("v65");
      await expect(page.locator('[data-void-role="input-saturation"]')).toHaveCount(0);

      await page.evaluate(() =>
        (window as unknown as { __voidFifoHarness: { settleNextWrite: () => boolean } })
          .__voidFifoHarness.settleNextWrite(),
      );
      await expect(page.getByTestId("fifo-status")).toHaveText("idle");
      await expect(textarea).toHaveValue("");

      // 3. ["   ", "valid"] + same-turn submit -> posts "valid" (never silently swallowed).
      await dispatchSyncInputBurst(textarea, ["   ", "valid"], true);
      await expect(page.getByTestId("fifo-submit-count")).toHaveText("3");
      await expect(page.getByTestId("fifo-last-submitted")).toHaveText("valid");
      await expect(page.getByTestId("fifo-status")).toHaveText("submitting");
      await expect(page.locator("#fifo-body-error")).toHaveAttribute("aria-hidden", "true");

      await page.evaluate(() =>
        (window as unknown as { __voidFifoHarness: { settleNextWrite: () => boolean } })
          .__voidFifoHarness.settleNextWrite(),
      );
      await expect(page.getByTestId("fifo-status")).toHaveText("idle");
      await expect(textarea).toHaveValue("");

      // 4. ["oops", ""] + same-turn submit -> does NOT post deleted "oops"; shows validation error with 0 new POSTs.
      await dispatchSyncInputBurst(textarea, ["oops", ""], true);
      await expect(page.locator("#fifo-body-error")).toHaveAttribute("role", "alert");
      await expect(page.locator("#fifo-body-error")).toContainText("can't be blank");
      await expect(textarea).toHaveAttribute("aria-invalid", "true");
      await expect(page.getByTestId("fifo-submit-count")).toHaveText("3");
      await expect(page.getByTestId("fifo-status")).toHaveText("idle");
      await expect(textarea).toHaveValue("");

      // 5. N=65 + two back-to-back same-turn submits -> deduplicated in SyncForm before on_msg,
      //    submits "d65" once with zero Bridge overflow.
      const submitTracesBeforeDup65 = await page.evaluate(() => {
        const snap = (window as unknown as { __voidFifoHarness: { snapshot: () => { trace: string[] } } })
          .__voidFifoHarness.snapshot();
        return snap.trace.filter((ev) => ev === "submit").length;
      });
      const dup65 = Array.from({ length: 65 }, (_, i) => `d${i + 1}`);
      await textarea.evaluate((el, vals) => {
        const ta = el as HTMLTextAreaElement;
        const setter = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")?.set;
        if (!setter) throw new Error("Missing value setter");
        for (const val of vals) {
          setter.call(ta, val);
          ta.dispatchEvent(new Event("input", { bubbles: true }));
        }
        const form = ta.closest("form");
        form?.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
        form?.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
      }, dup65);
      await expect(page.getByTestId("fifo-submit-count")).toHaveText("4");
      await expect(page.getByTestId("fifo-last-submitted")).toHaveText("d65");
      await expect(page.locator('[data-void-role="input-saturation"]')).toHaveCount(0);
      const submitTracesAfterDup65 = await page.evaluate(() => {
        const snap = (window as unknown as { __voidFifoHarness: { snapshot: () => { trace: string[] } } })
          .__voidFifoHarness.snapshot();
        return snap.trace.filter((ev) => ev === "submit").length;
      });
      expect(submitTracesAfterDup65 - submitTracesBeforeDup65).toBe(1);

      expect(pageErrors).toEqual([]);
    });

    test(`#302 (${policy}): real button.click() and queueMicrotask(() => btn.click()) observe latest queued draft`, async ({
      page,
    }) => {
      const pageErrors: string[] = [];
      page.on("pageerror", (e) => pageErrors.push(e.message));

      await page.goto(`${viteBaseUrl}${FIFO_HARNESS_HTML_PATH}?policy=${policy}`, {
        waitUntil: "load",
      });
      const textarea = page.locator("#fifo-body");
      await expect(textarea).toBeVisible();

      // 1. Real button.click() after ["first", "first second"] -> posts "first second".
      await textarea.evaluate((el) => {
        const ta = el as HTMLTextAreaElement;
        const setter = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")?.set;
        if (!setter) throw new Error("Missing value setter");
        for (const val of ["first", "first second"]) {
          setter.call(ta, val);
          ta.dispatchEvent(new Event("input", { bubbles: true }));
        }
        const btn = ta.closest("form")?.querySelector('button[type="submit"]') as HTMLButtonElement | null;
        if (!btn) throw new Error("Missing submit button");
        btn.click();
      });
      await expect(page.getByTestId("fifo-submit-count")).toHaveText("1");
      await expect(page.getByTestId("fifo-last-submitted")).toHaveText("first second");

      await page.evaluate(() =>
        (window as unknown as { __voidFifoHarness: { settleNextWrite: () => boolean } })
          .__voidFifoHarness.settleNextWrite(),
      );
      await expect(page.getByTestId("fifo-status")).toHaveText("idle");
      await expect(textarea).toHaveValue("");

      // 2. queueMicrotask(() => btn.click()) after ["m1", "m2", "m3"] -> posts "m3".
      await textarea.evaluate((el) => {
        const ta = el as HTMLTextAreaElement;
        const setter = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")?.set;
        if (!setter) throw new Error("Missing value setter");
        for (const val of ["m1", "m2", "m3"]) {
          setter.call(ta, val);
          ta.dispatchEvent(new Event("input", { bubbles: true }));
        }
        const btn = ta.closest("form")?.querySelector('button[type="submit"]') as HTMLButtonElement | null;
        if (!btn) throw new Error("Missing submit button");
        queueMicrotask(() => btn.click());
      });
      await expect(page.getByTestId("fifo-submit-count")).toHaveText("2");
      await expect(page.getByTestId("fifo-last-submitted")).toHaveText("m3");

      // Verify private SyncForm/SyncTextarea attributes never leak onto DOM elements.
      const leakedAttrs = await page.evaluate(() => {
        const form = document.querySelector("form");
        const ta = document.querySelector("#fifo-body");
        const names = [
          ...(form ? form.getAttributeNames() : []),
          ...(ta ? ta.getAttributeNames() : []),
        ];
        return names.filter((n) => n.startsWith("_void"));
      });
      expect(leakedAttrs).toEqual([]);
      expect(pageErrors).toEqual([]);
    });
  }

  test("#302 (VOID-10): instance_key switch drops queued submit from old form instance and never submits into new instance", async ({
    page,
  }) => {
    const pageErrors: string[] = [];
    page.on("pageerror", (e) => pageErrors.push(e.message));

    await page.goto(`${viteBaseUrl}${FIFO_HARNESS_HTML_PATH}?policy=lock`, {
      waitUntil: "load",
    });
    const textarea = page.locator("#fifo-body");
    await expect(textarea).toBeVisible();
    await expect(page.getByTestId("fifo-instance")).toHaveText("scope-1#1");

    // Hold the first DraftChanged fiber at a deterministic barrier while 19 more edits + submit
    // sit queued in scope-1's per-form FIFO slot.
    await page.evaluate(() => {
      (window as unknown as { __voidFifoHarness: { pauseAfterNextDraft: () => void } })
        .__voidFifoHarness.pauseAfterNextDraft();
    });
    await textarea.evaluate((el) => {
      const ta = el as HTMLTextAreaElement;
      const setter = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")?.set;
      if (!setter) throw new Error("Missing value setter");
      for (let i = 1; i <= 20; i += 1) {
        setter.call(ta, `old-${i}`);
        ta.dispatchEvent(new Event("input", { bubbles: true }));
      }
      const form = ta.closest("form");
      form?.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
    });

    await expect
      .poll(() =>
        page.evaluate(() =>
          (window as unknown as { __voidFifoHarness: { isBarrierPaused: () => boolean } })
            .__voidFifoHarness.isBarrierPaused(),
        ),
      )
      .toBe(true);
    await expect(page.getByTestId("fifo-draft")).toHaveText("old-1");
    await expect(page.getByTestId("fifo-submit-count")).toHaveText("0");

    // Switch instance_key to scope-2 while old-2..old-20 + SubmitRequested remain queued on scope-1.
    await page.evaluate(() => {
      (window as unknown as { __voidFifoHarness: { switchInstance: (s: string) => void } })
        .__voidFifoHarness.switchInstance("scope-2");
    });
    await expect(page.getByTestId("fifo-instance")).toHaveText("scope-2#2");
    await expect(page.getByTestId("fifo-draft")).toHaveText("");

    // Release the old-1 fiber barrier and verify none of old-2..old-20 or old SubmitRequested fire.
    const released = await page.evaluate(() =>
      (window as unknown as { __voidFifoHarness: { releaseBarrier: () => boolean } })
        .__voidFifoHarness.releaseBarrier(),
    );
    expect(released).toBe(true);

    // Confirm zero writes fired for either scope and new instance stays clean.
    await expect(page.getByTestId("fifo-draft")).toHaveText("");
    await expect(page.locator("#fifo-body")).toHaveValue("");
    await expect(page.getByTestId("fifo-submit-count")).toHaveText("0");
    await expect(page.getByTestId("fifo-status")).toHaveText("idle");

    // New instance accepts fresh edits and submits cleanly into scope-2.
    await dispatchSyncInputBurst(page.locator("#fifo-body"), ["new-1", "new-final"], true);
    await expect(page.getByTestId("fifo-submit-count")).toHaveText("1");
    await expect(page.getByTestId("fifo-all-submitted")).toHaveText(
      JSON.stringify([{ scope: "scope-2", payload: "new-final" }]),
    );
    expect(pageErrors).toEqual([]);
  });

  test("#302 (LockDuringSubmit): edit dispatched after submit in same turn does not overtake submit and is rejected once locked", async ({
    page,
  }) => {
    const pageErrors: string[] = [];
    page.on("pageerror", (e) => pageErrors.push(e.message));

    await page.goto(`${viteBaseUrl}${FIFO_HARNESS_HTML_PATH}?policy=lock`, {
      waitUntil: "load",
    });
    const textarea = page.locator("#fifo-body");
    await expect(textarea).toBeVisible();

    await textarea.evaluate((el) => {
      const ta = el as HTMLTextAreaElement;
      const setter = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")?.set;
      if (!setter) throw new Error("Missing value setter");
      setter.call(ta, "a");
      ta.dispatchEvent(new Event("input", { bubbles: true }));
      setter.call(ta, "ab");
      ta.dispatchEvent(new Event("input", { bubbles: true }));
      const form = ta.closest("form");
      form?.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
      setter.call(ta, "abc");
      ta.dispatchEvent(new Event("input", { bubbles: true }));
    });

    await expect(page.getByTestId("fifo-submit-count")).toHaveText("1");
    await expect(page.getByTestId("fifo-last-submitted")).toHaveText("ab");
    await expect(page.getByTestId("fifo-draft")).toHaveText("ab");
    await expect(textarea).toBeDisabled();
    await expect(textarea).toHaveValue("ab");
    expect(pageErrors).toEqual([]);
  });
});
