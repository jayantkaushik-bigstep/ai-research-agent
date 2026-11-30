import { render, screen } from "@testing-library/react";
import { createMemoryRouter } from "react-router";
import { expect, test } from "vitest";

import { App } from "./App";
import { routes } from "./app/routes";
import { makeStore } from "./app/store";

test("renders the app shell and the home page with the API status", async () => {
  render(<App store={makeStore()} router={createMemoryRouter(routes)} />);

  expect(screen.getByRole("banner")).toHaveTextContent("ResearchPilot");
  expect(screen.getByRole("heading", { level: 1 })).toHaveTextContent("ResearchPilot");
  // Served by the default MSW handler for /api/health.
  expect(await screen.findByText("API: ok")).toBeInTheDocument();
});
