import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { http, HttpResponse } from "msw";
import { afterEach, describe, expect, test, vi } from "vitest";

import { NOT_IN_REPORT_TEXT, type ChatCitation } from "../api/chat";
import { sampleChat, sampleCitations, sseEvent, sseResponse } from "../mocks/chat";
import { sampleReport } from "../mocks/reports";
import { server } from "../mocks/server";
import { renderWithStore } from "../test/render";
import { ChatWindow } from "./ChatWindow";
import { CitationChip } from "./CitationChip";

const MESSAGES = "/api/chats/:chatId/messages";

/** Serves the report as already ingested (or not), as `GET /api/reports/{id}` reports it. */
function reportIngested(kb_ingested: boolean) {
  server.use(
    http.get("/api/reports/:reportId", () => HttpResponse.json({ ...sampleReport, kb_ingested })),
  );
}

/** An SSE response the test writes to chunk by chunk, to see the answer stream in. */
function liveStream() {
  const encoder = new TextEncoder();
  let controller!: ReadableStreamDefaultController<Uint8Array>;
  const stream = new ReadableStream<Uint8Array>({ start: (c) => void (controller = c) });
  return {
    response: () => new HttpResponse(stream, { headers: { "Content-Type": "text/event-stream" } }),
    send: (text: string) => controller.enqueue(encoder.encode(text)),
    close: () => controller.close(),
  };
}

async function ask(question: string) {
  fireEvent.change(await screen.findByRole("textbox", { name: "Your question" }), {
    target: { value: question },
  });
  fireEvent.click(screen.getByRole("button", { name: "Ask" }));
}

const chips = () =>
  screen.queryAllByRole("link", { name: /^Source / }).map((a) => a.getAttribute("aria-label"));

describe("preparing the report", () => {
  test("a report not yet ingested offers to prepare it, then opens the chat", async () => {
    let requested = false;
    let readsAfterRequest = 0;
    server.use(
      http.post("/api/reports/:reportId/kb", () => {
        requested = true;
        return new HttpResponse(null, { status: 202 });
      }),
      // Ingest finishes on the worker: the refetch right after the request still says no,
      // the next poll says yes.
      http.get("/api/reports/:reportId", () => {
        const kb_ingested = requested && ++readsAfterRequest > 1;
        return HttpResponse.json({ ...sampleReport, kb_ingested });
      }),
    );
    renderWithStore(<ChatWindow reportId={sampleReport.id} />);

    fireEvent.click(await screen.findByRole("button", { name: "Prepare for questions" }));

    expect(await screen.findByRole("status")).toHaveTextContent(
      "Preparing the report for questions…",
    );
    expect(screen.getByRole("button", { name: "Prepare for questions" })).toBeDisabled();
    expect(screen.queryByRole("textbox", { name: "Your question" })).not.toBeInTheDocument();
    expect(
      await screen.findByRole("textbox", { name: "Your question" }, { timeout: 4000 }),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Prepare for questions" })).not.toBeInTheDocument();
  });

  test("a refused ingest shows the server's message and can be tried again", async () => {
    server.use(
      http.post("/api/reports/:reportId/kb", () =>
        HttpResponse.json(
          { error: "The report isn't finished yet.", request_id: "req-1" },
          { status: 409 },
        ),
      ),
    );
    renderWithStore(<ChatWindow reportId={sampleReport.id} />);

    fireEvent.click(await screen.findByRole("button", { name: "Prepare for questions" }));

    expect(await screen.findByText("The report isn't finished yet.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Prepare for questions" })).toBeEnabled();
  });
});

describe("asking", () => {
  test("the view follows the newest text as the answer streams", async () => {
    reportIngested(true);
    const scrollIntoView = vi.fn();
    Element.prototype.scrollIntoView = scrollIntoView;
    const stream = liveStream();
    server.use(
      http.post("/api/reports/:reportId/chats", () => HttpResponse.json(sampleChat, { status: 201 })),
      http.post(MESSAGES, () => stream.response(), { once: true }),
    );
    renderWithStore(<ChatWindow reportId={sampleReport.id} />);
    await ask("How much?");
    await waitFor(() => expect(scrollIntoView).toHaveBeenCalled());
    scrollIntoView.mockClear();

    stream.send('event: token\ndata: {"text": "Costs"}\n\n');
    await screen.findByText("Costs");
    await waitFor(() => expect(scrollIntoView).toHaveBeenCalled());
    stream.close();
  });

  test("the answer streams in, then ends with its citation chips", async () => {
    reportIngested(true);
    let chatsCreated = 0;
    const requests: Request[] = [];
    const stream = liveStream();
    server.use(
      http.post("/api/reports/:reportId/chats", () => {
        chatsCreated += 1;
        return HttpResponse.json(sampleChat, { status: 201 });
      }),
      http.post(
        MESSAGES,
        ({ request }) => {
          requests.push(request.clone());
          return stream.response();
        },
        { once: true },
      ),
    );
    renderWithStore(<ChatWindow reportId={sampleReport.id} />);

    await ask("  How much does installation cost?  ");
    // One event split across two network chunks.
    stream.send('event: token\ndata: {"text": "Installation ');
    stream.send('costs "}\n\n');

    const answer = await screen.findByTestId("answer");
    await within(answer).findByText("Installation costs");
    expect(within(answer).getByRole("status")).toHaveTextContent("Answering…");
    expect(screen.getByRole("textbox", { name: "Your question" })).toBeDisabled();
    expect(chips()).toEqual([]);

    stream.send(sseEvent("token", { text: "vary widely by region." }));
    await within(answer).findByText("Installation costs vary widely by region.");
    stream.send(
      sseEvent("citations", {
        message_id: "msg-2",
        // A repeated (section, source) pair shows once.
        citations: [...sampleCitations, sampleCitations[0]],
        not_found: false,
      }),
    );
    stream.close();

    await within(answer).findByRole("link", { name: /^Source S2/ });
    expect(chips()).toEqual([
      "Source S2 (section Costs), opens costs.example.test in a new tab",
      "Source S1 (section Performance), opens energy.example.test in a new tab",
    ]);
    expect(within(answer).queryByRole("status")).not.toBeInTheDocument();
    expect(screen.getByText("You asked").nextSibling).toHaveTextContent(
      "How much does installation cost?",
    );

    const request = requests[0];
    expect(request.url).toMatch(/\/api\/chats\/chat-1\/messages$/);
    expect(await request.json()).toEqual({ content: "How much does installation cost?" });

    // A follow-up stays in the same chat session.
    await ask("And running costs?");
    await waitFor(() => expect(chips()).toHaveLength(4));
    expect(screen.getAllByTestId("answer")).toHaveLength(2);
    expect(chatsCreated).toBe(1);
  });

  test("CRLF line endings, comments and multi-line data still parse", async () => {
    reportIngested(true);
    server.use(
      http.post(MESSAGES, () =>
        sseResponse([
          ": keep-alive\r\n\r\n",
          'event: token\r\ndata: {"text":\r\ndata: "Parsed."}\r\n\r\n',
          sseEvent("citations", { message_id: "m", citations: [], not_found: false }),
        ]),
      ),
    );
    renderWithStore(<ChatWindow reportId={sampleReport.id} />);

    await ask("Anything?");

    expect(await screen.findByText("Parsed.")).toBeInTheDocument();
  });

  test("a not-found answer shows a distinct 'Not in the report' note without sources", async () => {
    reportIngested(true);
    server.use(
      http.post(MESSAGES, () =>
        sseResponse([
          sseEvent("token", { text: NOT_IN_REPORT_TEXT }),
          // Even if citations slipped through, a not-found answer shows none.
          sseEvent("citations", { message_id: "m", citations: sampleCitations, not_found: true }),
        ]),
      ),
    );
    renderWithStore(<ChatWindow reportId={sampleReport.id} />);

    await ask("What is the capital of France?");

    const note = await screen.findByTestId("not-in-report");
    expect(note).toHaveAttribute("role", "note");
    expect(note).toHaveClass("MuiAlert-standardInfo");
    expect(note).toHaveTextContent(`Not in the report${NOT_IN_REPORT_TEXT}`);
    expect(screen.queryByTestId("answer")).not.toBeInTheDocument();
    expect(screen.queryByRole("link")).not.toBeInTheDocument();
  });

  test.each([
    [
      "a quota refusal",
      MESSAGES,
      () =>
        HttpResponse.json(
          { error: "quota_exceeded", request_id: "r", reset_at: "2026-12-01T00:00:00Z" },
          { status: 429 },
        ),
      /You've used today's question limit. You can ask again after/,
    ],
    [
      "a failure mid-stream",
      MESSAGES,
      () =>
        sseResponse([
          sseEvent("token", { text: "Half an answer" }),
          sseEvent("failure", { error: "The answer model is unavailable.", request_id: "r" }),
        ]),
      /^The answer model is unavailable\.$/,
    ],
    [
      "a stream that ends without its citations",
      MESSAGES,
      () => sseResponse([sseEvent("token", { text: "Half an answer" })]),
      /^The answer was cut off\. Please ask again\.$/,
    ],
    [
      "a report that isn't ingested",
      "/api/reports/:reportId/chats",
      () =>
        HttpResponse.json(
          { error: "Prepare the report for questions first.", request_id: "r" },
          { status: 409 },
        ),
      /^Prepare the report for questions first\.$/,
    ],
  ])("%s shows an error and gives the question back", async (_name, path, reply, message) => {
    reportIngested(true);
    server.use(http.post(path, reply));
    renderWithStore(<ChatWindow reportId={sampleReport.id} />);

    await ask("How much does it cost?");

    expect(await screen.findByText(message)).toBeInTheDocument();
    expect(screen.queryByText("Half an answer")).not.toBeInTheDocument();
    expect(screen.queryByRole("log")).not.toBeInTheDocument();
    expect(screen.getByRole("textbox", { name: "Your question" })).toHaveValue(
      "How much does it cost?",
    );
    expect(screen.getByRole("button", { name: "Ask" })).toBeEnabled();
  });
});

describe("untrusted answer text renders inert", () => {
  afterEach(() => {
    delete (window as { pwned?: unknown }).pwned;
  });

  test.each([
    ["script tag", "Before <script>window.pwned = 1</script> after."],
    ["img onerror", 'Text <img src="x" onerror="window.pwned = 1">.'],
    ["markdown link", "[click me](https://evil.example.test/phish)"],
    ["javascript: link", "[click me](javascript:window.pwned=1)"],
    ["reference definition", "See [1].\n\n[1]: https://evil.example.test"],
    ["tracking image", "![pixel](https://evil.example.test/p.png?d=secret)"],
  ])("%s", async (_name, text) => {
    reportIngested(true);
    server.use(
      http.post(MESSAGES, () =>
        sseResponse([
          sseEvent("token", { text }),
          sseEvent("citations", { message_id: "m", citations: [], not_found: false }),
        ]),
      ),
    );
    renderWithStore(<ChatWindow reportId={sampleReport.id} />);

    await ask("Question?");

    const answer = await screen.findByTestId("answer");
    await within(answer).findByText("Answer");
    expect(within(answer).queryByRole("status")).not.toBeInTheDocument();
    expect(answer.querySelector("script, img, iframe, a, object, embed, style")).toBeNull();
    expect(answer.innerHTML).not.toContain("evil.example.test");
    expect(answer.innerHTML).not.toMatch(/onerror|javascript:/);
    expect((window as { pwned?: unknown }).pwned).toBeUndefined();
  });
});

describe("citation chip", () => {
  const citation: ChatCitation = sampleCitations[0];

  test("shows the section and source number, and opens the source in a new tab", () => {
    render(<CitationChip citation={citation} />);

    const chip = screen.getByRole("link", { name: /^Source S2 \(section Costs\)/ });
    expect(chip).toHaveTextContent("Costs · [2]");
    expect(chip).toHaveAttribute("href", "https://costs.example.test/report");
    expect(chip).toHaveAttribute("target", "_blank");
    expect(chip).toHaveAttribute("rel", "noopener noreferrer");
  });

  test("a source URL that isn't http(s) is not a link", () => {
    render(<CitationChip citation={{ ...citation, source_url: "javascript:alert(1)" }} />);

    expect(screen.queryByRole("link")).not.toBeInTheDocument();
    expect(screen.getByText("Costs · [2]")).toBeInTheDocument();
  });
});
