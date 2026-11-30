import { render } from "@testing-library/react";
import type { ReactElement } from "react";
import { Provider } from "react-redux";

import { makeStore } from "../app/store";

/** Renders a component with its own fresh store, so RTK Query caches never leak between tests. */
export function renderWithStore(ui: ReactElement) {
  const store = makeStore();
  return { store, ...render(<Provider store={store}>{ui}</Provider>) };
}
