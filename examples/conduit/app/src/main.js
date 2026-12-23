import "./theme.css";

import { hotCarry, hotDispose, run } from "@flick-lang/runtime/rt/runner/browser";

import { main } from "./Conduit/App/Main.fl";

if (import.meta.hot) {
  hotCarry(import.meta.hot.data.states);
  import.meta.hot.dispose((data) => {
    data.states = hotDispose();
  });
  import.meta.hot.accept();
}

run(main);
