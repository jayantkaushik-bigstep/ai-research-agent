import { render, screen } from "@testing-library/react";
import { createMemoryRouter } from "react-router";
import { expect, test } from "vitest";

import { App } from "./App";
import { routes } from "./app/routes";
import { makeStore } from "./app/store";

test("opens straight to the dashboard inside the app shell, with no login", async () => {
  render(<App store={makeStore()} router={createMemoryRouter(routes)} />);

  expect(screen.getByRole("banner")).toHaveTextContent("ResearchPilot");
  expect(screen.getByRole("heading", { level: 1 })).toHaveTextContent("What would you like to research?");
  // Served by the default MSW handler for /api/reports.
  expect(
    await screen.findByText("Battery swapping for electric scooters in India"),
  ).toBeInTheDocument();
});
