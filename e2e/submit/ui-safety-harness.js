import { none, some } from "@flick-lang/runtime/core/data";
import { state } from "@flick-lang/runtime/rt/atoms/registry";
import { READ, registryHere } from "@flick-lang/runtime/rt/atoms/services";
import { atomLayer } from "@flick-lang/runtime/rt/effect/reactivity/Atom";
import { runIn } from "@flick-lang/runtime/rt/fiber";
import { operation } from "@flick-lang/runtime/rt/handle";
import { layerRun } from "@flick-lang/runtime/rt/layer";
import { run } from "@flick-lang/runtime/rt/runner/browser";
import {
  actionExhaust,
  actionWith,
  uiButton,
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

import * as SubmitContract from "../../.flick/vite-e2e-build/Void/Submit/Contract.js";
import * as SubmitUi from "../../.flick/vite-e2e-build/Void/Submit/Ui.js";

const readAtomOp = operation(READ, "get", 1);
const readAtom = (atom) => runIn(readAtomOp(atom));

const FieldBody = "Body";
const FieldTitle = "Title";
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

function initialState(text) {
  return {
    view: {
      draft: { body: text },
      status: SubmitContract.StatusIdle,
      field_errors: [],
      operation_error: none,
      is_input_locked: false,
      can_submit: true,
      recovery_actions: [],
    },
    submit_count: 0,
    last_submitted: "",
  };
}

const baseConfig = SubmitUi.form_config(eqField)({
  primary_field: FieldBody,
  field_id: "note-a-body",
  field_name: "note-a",
  read_text: (draft) => draft.body,
  write_text: (text) => (_draft) => ({ body: text }),
  format_op_error: (err) => String(err),
});

const formAConfig = {
  ...baseConfig,
  labels: {
    ...baseConfig.labels,
    field_label: "Form A Note",
    placeholder: "Write note A...",
    submit_label: "Submit Form A",
  },
};

const formBConfig = {
  ...SubmitUi.with_field_name("note-b")(SubmitUi.with_field_id("note-b-body")(baseConfig)),
  labels: {
    ...baseConfig.labels,
    field_label: "Form B Note",
    placeholder: "Write note B...",
    submit_label: "Submit Form B",
  },
};

function applyMsg(msg, current) {
  if (msg._tag && msg._tag.startsWith("DraftChanged#")) {
    return {
      ...current,
      view: {
        ...current.view,
        draft: msg._0.draft,
        field_errors: [],
      },
    };
  }
  if (msg._tag && msg._tag.startsWith("SubmitRequested#")) {
    const body = current.view.draft.body;
    if (body.trim().length === 0) {
      return {
        ...current,
        view: {
          ...current.view,
          field_errors: [SubmitContract.field_error(FieldBody)("Form body can't be blank")],
        },
      };
    }
    return {
      view: { ...current.view, field_errors: [] },
      submit_count: current.submit_count + 1,
      last_submitted: body,
    };
  }
  return current;
}

const stateA = state(initialState("Valid A"));
const stateB = state(initialState(""));

const resetAction = actionExhaust(([[atom, text]]) => () => {
  registryHere().set(atom, initialState(text));
  return undefined;
});

const addSecondaryErrorAction = actionExhaust(([[atom]]) => () => {
  registryHere().update(atom, (current) => ({
    ...current,
    view: {
      ...current.view,
      field_errors: [
        ...current.view.field_errors,
        SubmitContract.field_error(FieldTitle)("Secondary title error"),
      ],
    },
  }));
  return undefined;
});

function renderTelemetry(prefix, s) {
  return uiDiv({ class_name: "harness-telemetry" }, [
    withTestId(`${prefix}-draft`, uiSpan({ class_name: "" }, [uiText(s.view.draft.body)])),
    withTestId(`${prefix}-submit-count`, uiSpan({ class_name: "" }, [uiText(String(s.submit_count))])),
    withTestId(`${prefix}-last-submitted`, uiSpan({ class_name: "" }, [uiText(s.last_submitted)])),
  ]);
}

const harnessView = uiView(() => {
  const a = readAtom(stateA);
  const b = readAtom(stateB);
  return uiDiv({ class_name: "void-ui-safety-harness" }, [
    uiHeading([uiText("Void.Submit.Ui Safety Harness")]),
    uiDiv({ class_name: "harness-section-a" }, [
      renderTelemetry("form-a", a),
      withTestId(
        "reset-form-a",
        uiButton({ disabled: false, on_click: actionWith(resetAction, [stateA, ""]) }, [
          uiText("Reset Form A"),
        ]),
      ),
      SubmitUi.submit_form({
        instance_key: "harness-form-a",
        view: a.view,
        config: formAConfig,
        footer_leading: uiFragment([]),
        on_msg: (msg) => {
          registryHere().update(stateA, (cur) => applyMsg(msg, cur));
          return undefined;
        },
      }),
    ]),
    uiDiv({ class_name: "harness-section-b" }, [
      renderTelemetry("form-b", b),
      withTestId(
        "add-secondary-b",
        uiButton({ disabled: false, on_click: actionWith(addSecondaryErrorAction, [stateB]) }, [
          uiText("Add Secondary Error B"),
        ]),
      ),
      SubmitUi.submit_form({
        instance_key: "harness-form-b",
        view: b.view,
        config: formBConfig,
        footer_leading: uiFragment([]),
        on_msg: (msg) => {
          registryHere().update(stateB, (cur) => applyMsg(msg, cur));
          return undefined;
        },
      }),
    ]),
  ]);
});

function main() {
  const root = uiContainer("app");
  if (!root) throw new Error("Missing #app container");
  return layerRun(atomLayer, () =>
    uiMount(root, () => undefined, uiRender(harnessView, undefined)),
  );
}

run(main);
