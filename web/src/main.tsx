import "@fontsource-variable/inter";
import "@fontsource/instrument-serif";
import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { createBrowserRouter } from "react-router";

import { App } from "./App";
import { routes } from "./app/routes";
import { makeStore } from "./app/store";

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <App store={makeStore()} router={createBrowserRouter(routes)} />
  </StrictMode>,
);
