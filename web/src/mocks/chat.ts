import { http, HttpResponse } from "msw";

import type { ChatCitation, ChatMessage, ChatSession, CitationsEvent } from "../api/chat";
import { sampleReport } from "./reports";

/** Synthetic chat fixtures for the MSW mocks and tests (chat API, RP-42). */
export const sampleChat: ChatSession = {
  id: "chat-1",
  report_id: sampleReport.id,
  created_at: "2026-11-30T10:00:00Z",
};

export const sampleCitations: ChatCitation[] = [
  {
    section_id: "sec-2",
    section_title: "Costs",
    source_label: "S2",
    source_url: "https://costs.example.test/report",
  },
  {
    section_id: "sec-1",
    section_title: "Performance",
    source_label: "S1",
    source_url: "https://energy.example.test/heat-pumps/cold",
  },
];

export const sampleAnswerTokens = ["Installation costs ", "vary widely ", "by region."];

/** One SSE message on the wire. */
export const sseEvent = (event: string, data: unknown) =>
  `event: ${event}\ndata: ${JSON.stringify(data)}\n\n`;

/** An SSE response whose body is the given chunks, sent as they are (they may split events). */
export function sseResponse(chunks: string[]) {
  const encoder = new TextEncoder();
  const stream = new ReadableStream<Uint8Array>({
    start(controller) {
      for (const chunk of chunks) controller.enqueue(encoder.encode(chunk));
      controller.close();
    },
  });
  return new HttpResponse(stream, { headers: { "Content-Type": "text/event-stream" } });
}

const finalEvent: CitationsEvent = {
  message_id: "msg-2",
  citations: sampleCitations,
  not_found: false,
};

const notFound = () => HttpResponse.json({ error: "not_found", request_id: null }, { status: 404 });

/** Ingest (RP-21) and chat API (RP-42) mocks. Unknown reports and chats are a 404. */
export const chatHandlers = [
  // Ingest is queued on the worker; the report's `kb_ingested` turns true when it finishes.
  http.post("/api/reports/:reportId/kb", ({ params }) =>
    params.reportId === sampleReport.id ? new HttpResponse(null, { status: 202 }) : notFound(),
  ),
  http.post("/api/reports/:reportId/chats", ({ params }) =>
    params.reportId === sampleReport.id
      ? HttpResponse.json(sampleChat, { status: 201 })
      : notFound(),
  ),
  http.get("/api/chats/:chatId/messages", ({ params }) =>
    params.chatId === sampleChat.id ? HttpResponse.json<ChatMessage[]>([]) : notFound(),
  ),
  http.post("/api/chats/:chatId/messages", ({ params }) =>
    params.chatId === sampleChat.id
      ? sseResponse([
          ...sampleAnswerTokens.map((text) => sseEvent("token", { text })),
          sseEvent("citations", finalEvent),
        ])
      : notFound(),
  ),
];
