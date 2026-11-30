import type { RouteObject } from "react-router";

import { AppLayout } from "../components/AppLayout";
import { Home } from "../pages/Home";

export const routes: RouteObject[] = [
  {
    element: <AppLayout />,
    children: [{ index: true, element: <Home /> }],
  },
];
