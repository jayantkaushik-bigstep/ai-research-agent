import { render } from "@testing-library/react";
import type { ReactElement } from "react";
import { Provider } from "react-redux";
import { createMemoryRouter, RouterProvider } from "react-router";

import { makeStore } from "../app/store";

/**
 * Renders a component with its own fresh store, so RTK Query caches never leak between tests.
 * With `router: true` it renders inside a memory router at `/`, for components with links or
 * navigation; `router.state.location` then shows where it went.
 */
export function renderWithStore(ui: ReactElement, { router: withRouter = false } = {}) {
  const store = makeStore();
  const router = withRouter ? createMemoryRouter([{ path: "*", element: ui }]) : null;
  const tree = router ? <RouterProvider router={router} /> : ui;
  return { store, router, ...render(<Provider store={store}>{tree}</Provider>) };
}
