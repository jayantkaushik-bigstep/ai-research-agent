import CssBaseline from "@mui/material/CssBaseline";
import { ThemeProvider } from "@mui/material/styles";
import { Provider } from "react-redux";
import { RouterProvider, type createBrowserRouter } from "react-router";

import type { AppStore } from "./app/store";
import { theme } from "./app/theme";

type Router = ReturnType<typeof createBrowserRouter>;

/** Providers around the router. The store and router are passed in so tests can use their own. */
export function App({ store, router }: { store: AppStore; router: Router }) {
  return (
    <Provider store={store}>
      <ThemeProvider theme={theme}>
        <CssBaseline />
        <RouterProvider router={router} />
      </ThemeProvider>
    </Provider>
  );
}
