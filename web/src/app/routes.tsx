import type { RouteObject } from "react-router";

import { AppLayout } from "../components/AppLayout";
import { Dashboard } from "../pages/Dashboard";
import { Report } from "../pages/Report";

export const routes: RouteObject[] = [
  {
    element: <AppLayout />,
    // No login: the app opens straight to the dashboard (accounts descoped, RP-24 canceled).
    children: [
      { index: true, element: <Dashboard /> },
      { path: "reports/:reportId", element: <Report /> },
    ],
  },
];
