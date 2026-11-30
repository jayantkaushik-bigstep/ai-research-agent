import { fireEvent, screen, within } from "@testing-library/react";
import { http, HttpResponse } from "msw";
import { afterEach, describe, expect, test } from "vitest";

import type { ReportClaim, ReportSection, ReportSource } from "../api/reports";
import { sampleReport } from "../mocks/reports";
import { server } from "../mocks/server";
import { renderWithStore } from "../test/render";
import { SectionView } from "./SectionView";

// Stable labels have gaps after revisions (T14): S2 was dropped, S12 exists.
const sources: ReportSource[] = [
  sampleReport.sources[0],
  {
    id: "src-3",
    label: "S3",
    url: "https://tariffs.example.test/tables",
    domain: "tariffs.example.test",
    title: "Grid tariff tables",
  },
  {
    id: "src-12",
    label: "S12",
    url: "https://twelve.example.test/",
    domain: "twelve.example.test",
    title: null,
  },
];
const sourcesByLabel = new Map(sources.map((s) => [s.label, s]));

function section(overrides: Partial<ReportSection>): ReportSection {
  return {
    id: "sec-x",
    position: 0,
    title: "Findings",
    content: "",
    version: 1,
    status: "ready",
    source_labels: ["S1", "S3", "S12"],
    claims: [],
    ...overrides,
  };
}

function claim(
  sentence: string,
  verdict: ReportClaim["verdict"],
  source_label = "S1",
): ReportClaim {
  return { id: `${sentence}-${source_label}`, sentence, source_label, verdict, note: null };
}

function renderSection(s: ReportSection) {
  return renderWithStore(
    <SectionView reportId={sampleReport.id} section={s} sourcesByLabel={sourcesByLabel} />,
  );
}

const citationButtons = () =>
  screen.queryAllByRole("button", { name: /^Citation/ }).map((b) => b.getAttribute("aria-label"));

describe("citations", () => {
  test("[n] opens a popover for source Sn (by label, not position)", async () => {
    renderSection(section({ content: "Tariffs matter [3]. Pumps work [1]." }));

    fireEvent.click(screen.getByRole("button", { name: /Citation 3:/ }));

    const popover = await screen.findByRole("dialog", { name: "Grid tariff tables" });
    expect(popover).toHaveTextContent("S3 · tariffs.example.test");
    const link = within(popover).getByRole("link", { name: "https://tariffs.example.test/tables" });
    expect(link).toHaveAttribute("href", "https://tariffs.example.test/tables");
    expect(link).toHaveAttribute("rel", "noopener noreferrer");
    expect(popover).not.toHaveTextContent("Cold-climate heat pump field study");
  });

  test("a source without a title shows its domain", async () => {
    renderSection(section({ content: "Twelve [12]." }));

    fireEvent.click(screen.getByRole("button", { name: "Citation 12: twelve.example.test" }));

    expect(await screen.findByRole("dialog", { name: "twelve.example.test" })).toBeInTheDocument();
  });

  test("adjacent markers become separate citations, in order", () => {
    renderSection(section({ content: "Both agree [1][3]." }));

    expect(citationButtons()).toEqual([
      "Citation 1: Cold-climate heat pump field study",
      "Citation 3: Grid tariff tables",
    ]);
  });

  test.each([
    ["a label the report doesn't have", "An orphan claim [9].", ["S1", "S3", "S12"]],
    ["a label in a gap", "A dropped source [2].", ["S1", "S3", "S12"]],
    ["a report source this section doesn't cite", "Borrowed [3].", ["S1"]],
  ])("a marker for %s stays plain, flagged text", (_name, content, labels) => {
    renderSection(section({ content, source_labels: labels }));

    expect(citationButtons()).toEqual([]);
    const marker = screen.getByTestId("unknown-citation");
    expect(marker).toHaveTextContent(/^\[\d\] \(citation to an unknown source\)$/);
  });

  test("a reference definition can't turn a marker into a link", () => {
    renderSection(section({ content: "See [1].\n\n[1]: https://evil.example.test" }));

    expect(citationButtons()).toEqual(["Citation 1: Cold-climate heat pump field study"]);
    expect(screen.queryByRole("link")).not.toBeInTheDocument();
  });

  test("[n] inside code is left as code, not a citation", () => {
    renderSection(section({ content: "Use `arr[1]` here." }));

    expect(citationButtons()).toEqual([]);
    expect(screen.getByText("arr[1]").tagName).toBe("CODE");
  });
});

describe("untrusted content renders inert", () => {
  afterEach(() => {
    delete (window as { pwned?: unknown }).pwned;
  });

  test.each([
    ["script tag", "Before <script>window.pwned = 1</script> after [1]."],
    ["block script", "<script>\nwindow.pwned = 1\n</script>"],
    ["img onerror", 'Text <img src="x" onerror="window.pwned = 1"> [1].'],
    ["iframe", '<iframe src="https://evil.example.test"></iframe>'],
    ["html link", '<a href="https://evil.example.test">click me</a>'],
    ["javascript: link", "[click me](javascript:window.pwned=1)"],
    ["external link", "[click me](https://evil.example.test/phish)"],
    ["reference definition hijacking [1]", "See [1].\n\n[1]: https://evil.example.test"],
    ["tracking image", "![pixel](https://evil.example.test/p.png?d=secret)"],
  ])("%s", (_name, content) => {
    const { container } = renderSection(section({ content }));

    const body = container.querySelector("section")!;
    expect(body.querySelector("script, img, iframe, a, object, embed, style")).toBeNull();
    expect(body.innerHTML).not.toContain("evil.example.test");
    expect(body.innerHTML).not.toMatch(/onerror|javascript:/);
    expect((window as { pwned?: unknown }).pwned).toBeUndefined();
  });

  test("link text survives as plain text", () => {
    renderSection(section({ content: "[click me](https://evil.example.test/phish) and more" }));

    expect(screen.getByText(/click me and more/)).toBeInTheDocument();
    expect(screen.queryByRole("link")).not.toBeInTheDocument();
  });
});

describe("claims", () => {
  test("unverified claims are marked inline and listed; supported ones are not", () => {
    const { container } = renderSection(
      section({
        content: "Pumps work below freezing [1]. Running costs depend on tariffs [1].",
        claims: [
          claim("Pumps work below freezing.", "supported"),
          // One row per cited source: the same sentence twice is still one claim.
          claim("Running costs depend on tariffs.", "unverified", "S1"),
          claim("Running costs depend on tariffs.", "unverified", "S3"),
        ],
      }),
    );

    const marks = container.querySelectorAll("mark");
    expect(marks).toHaveLength(1);
    expect(marks[0]).toHaveTextContent("Running costs depend on tariffs (unverified claim)");
    const alert = screen.getByRole("note");
    expect(alert).toHaveTextContent("1 claim in this section could not be verified");
    expect(alert).toHaveTextContent("Running costs depend on tariffs.");
    expect(alert).not.toHaveTextContent("Pumps work below freezing");
  });

  test("when one unverified sentence is a prefix of another, the longer one is marked", () => {
    const { container } = renderSection(
      section({
        content: "Costs rose sharply in 2024 [1].",
        claims: [
          claim("Costs rose.", "unverified"),
          claim("Costs rose sharply in 2024.", "unverified"),
        ],
      }),
    );

    expect(container.querySelector("mark")).toHaveTextContent(
      "Costs rose sharply in 2024 (unverified claim)",
    );
  });

  test("an unverified sentence split by formatting is still listed", () => {
    const { container } = renderSection(
      section({
        content: "Costs are **very** high [1].",
        claims: [claim("Costs are very high.", "unverified")],
      }),
    );

    expect(container.querySelector("mark")).toBeNull();
    expect(screen.getByRole("note")).toHaveTextContent("Costs are very high.");
  });
});

describe("section states", () => {
  test("an empty section shows a placeholder", () => {
    renderSection(section({ content: "   " }));

    expect(screen.getByText("No content yet.")).toBeInTheDocument();
  });

  test("insufficient_sources shows a visible note", () => {
    renderSection(section({ content: "", status: "insufficient_sources" }));

    expect(screen.getByText(/Not enough usable sources/)).toBeInTheDocument();
  });
});

describe("version history", () => {
  const costs = sampleReport.sections.find((s) => s.id === "sec-2")!;

  test("the diff shows what changed between versions", async () => {
    renderSection(costs);

    fireEvent.click(screen.getByRole("button", { name: "Version history for Costs" }));

    const diff = await screen.findByTestId("version-diff");
    expect(screen.getByText("Changes from version 1 to 2")).toBeInTheDocument();
    expect(screen.getByText("Requested change: Add running costs")).toBeInTheDocument();
    const added = [...diff.querySelectorAll("ins")].map((el) => el.textContent).join(" ");
    const removed = [...diff.querySelectorAll("del")].map((el) => el.textContent).join(" ");
    expect(added).toContain("vary widely by region");
    expect(added).toContain("Running costs depend on tariffs");
    expect(removed).toContain("are high");
    // Unchanged words are neither added nor removed.
    expect(added + removed).not.toContain("Installation");
  });

  test("the first version has nothing to diff against", async () => {
    renderSection(costs);
    fireEvent.click(screen.getByRole("button", { name: "Version history for Costs" }));

    fireEvent.click(await screen.findByRole("button", { name: /Version 1/ }));

    expect(screen.getByText("Version 1 (first version)")).toBeInTheDocument();
    expect(screen.queryByTestId("version-diff")).not.toBeInTheDocument();
    expect(screen.getByText("Installation costs are high [2].")).toBeInTheDocument();
  });

  test("closing and reopening starts again on the latest version", async () => {
    renderSection(costs);
    fireEvent.click(screen.getByRole("button", { name: "Version history for Costs" }));
    fireEvent.click(await screen.findByRole("button", { name: /Version 1/ }));
    expect(screen.getByText("Version 1 (first version)")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Close version history" }));
    fireEvent.click(screen.getByRole("button", { name: "Version history for Costs" }));

    expect(await screen.findByText("Changes from version 1 to 2")).toBeInTheDocument();
  });

  test("a failed history request shows an error", async () => {
    server.use(
      http.get("/api/reports/:reportId/sections/:sectionId/versions", () =>
        HttpResponse.json({ error: "boom", request_id: null }, { status: 500 }),
      ),
    );
    renderSection(costs);

    fireEvent.click(screen.getByRole("button", { name: "Version history for Costs" }));

    expect(await screen.findByText("Could not load the version history.")).toBeInTheDocument();
  });
});
