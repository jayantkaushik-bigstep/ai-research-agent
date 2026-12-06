import CssBaseline from "@mui/material/CssBaseline";
import { ThemeProvider } from "@mui/material/styles";
import useMediaQuery from "@mui/material/useMediaQuery";
import { useMemo } from "react";
import { Provider } from "react-redux";
import { RouterProvider, type createBrowserRouter } from "react-router";

import type { AppStore } from "./app/store";
import { makeTheme } from "./app/theme";

type Router = ReturnType<typeof createBrowserRouter>;

/**
 * Providers around the router. The store and router are passed in so tests can use their own.
 * The theme follows the system's light/dark setting.
 */
export function App({ store, router }: { store: AppStore; router: Router }) {
  const dark = useMediaQuery("(prefers-color-scheme: dark)");
  const theme = useMemo(() => makeTheme(dark ? "dark" : "light"), [dark]);
  return (
    <Provider store={store}>
      <ThemeProvider theme={theme}>
        <CssBaseline />
        <RouterProvider router={router} />
      </ThemeProvider>
    </Provider>
  );
}
