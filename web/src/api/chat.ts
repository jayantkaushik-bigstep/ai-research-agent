import { api } from "./baseApi";
import type { QuotaExceededBody } from "./reports";

// Report chat (RP-43): knowledge-base ingest and the chat API.
//
// These types are the contract the web lane builds on before the backend exists: they mirror
// what ingest (`POST /api/reports/{id}/kb`, RP-21) and the chat API (RP-42) must return. Switch
// to the generated types in ./types (never hand-edit that file) once those schemas land
// (`npm run gen:api`). The SSE event shapes stay hand-written, as OpenAPI doesn't describe them.

/** The answer the chat graph gives when retrieval finds nothing relevant (`NOT_IN_REPORT`). */
export const NOT_IN_REPORT_TEXT = "This isn't covered in the report.";

/**
 * One citation of an answer, mapped by the chat graph from `[C#]` to the report section the
 * passage came from and the fetched source it cites. Invalid citations are stripped server-side.
 */
export interface ChatCitation {
  section_id: string;
  section_title: string;
  /** Stable report source label, `S1..Sn`. */
  source_label: string;
  source_url: string;
}

/** `POST /api/reports/{id}/chats` → 201. 409 while the report isn't ingested. */
export interface ChatSession {
  id: string;
  report_id: string;
  created_at: string;
}

/** One item of `GET /api/chats/{cid}/messages`, oldest first (`chat_messages` rows). */
export interface ChatMessage {
  id: string;
  role: "user" | "assistant";
  /** Markdown. Untrusted LLM output: rendered without raw HTML, links or images. */
  content: string;
  /** Empty for user messages and not-found answers. */
  citations: ChatCitation[];
  /** True when the answer is `NOT_IN_REPORT` (no relevant passage, or the model declined). */
  not_found: boolean;
  created_at: string;
}

/** `POST /api/chats/{cid}/messages` request body. */
export interface AskBody {
  content: string;
}

/**
 * SSE events of `POST /api/chats/{cid}/messages`, in order: any number of `token` events, then
 * exactly one `citations` event, which ends the answer. A failure mid-stream is a `failure`
 * event instead (not `error`, matching the report progress stream). Errors before the stream
 * starts (404, 409, 429 quota) are ordinary JSON `{error, request_id}` responses.
 */
export interface TokenEvent {
  text: string;
}

export interface CitationsEvent {
  /** Id of the stored assistant message. */
  message_id: string;
  citations: ChatCitation[];
  not_found: boolean;
}

export interface FailureEvent {
  error: string;
  request_id: string | null;
}

const chatApi = api.enhanceEndpoints({ addTagTypes: ["Report"] }).injectEndpoints({
  endpoints: (build) => ({
    // Ingest runs on the worker: 202, then the report's `kb_ingested` turns true. Invalidating
    // the report refetches it, and the chat polls it until then.
    ingestReport: build.mutation<unknown, string>({
      query: (id) => ({ url: `/reports/${encodeURIComponent(id)}/kb`, method: "POST" }),
      invalidatesTags: (_result, _error, id) => [{ type: "Report", id }],
    }),
    createChat: build.mutation<ChatSession, string>({
      query: (reportId) => ({
        url: `/reports/${encodeURIComponent(reportId)}/chats`,
        method: "POST",
      }),
    }),
  }),
});

export const { useIngestReportMutation, useCreateChatMutation } = chatApi;

/** An error from asking a question: an HTTP error before streaming, or a failure mid-stream. */
export class ChatError extends Error {
  /** HTTP status, or null when the stream itself failed. */
  readonly status: number | null;
  /** When a 429 quota resets, if the server said. */
  readonly resetAt: string | null;

  constructor(message: string, status: number | null = null, resetAt: string | null = null) {
    super(message);
    this.name = "ChatError";
    this.status = status;
    this.resetAt = resetAt;
  }
}

interface SseMessage {
  event: string;
  data: string;
}

/** Parses one SSE block (the lines between blank lines). Comments and `id:`/`retry:` are ignored. */
function parseBlock(block: string): SseMessage | null {
  let event = "message";
  const data: string[] = [];
  for (const line of block.split("\n")) {
    if (line === "" || line.startsWith(":")) continue;
    const colon = line.indexOf(":");
    const field = colon === -1 ? line : line.slice(0, colon);
    let value = colon === -1 ? "" : line.slice(colon + 1);
    if (value.startsWith(" ")) value = value.slice(1);
    if (field === "event") event = value;
    else if (field === "data") data.push(value);
  }
  return data.length === 0 ? null : { event, data: data.join("\n") };
}

/** Yields the SSE messages of a response body, however the network splits it into chunks. */
async function* readSse(body: ReadableStream<Uint8Array>): AsyncGenerator<SseMessage> {
  const reader = body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  try {
    for (;;) {
      const { value, done } = await reader.read();
      if (done) break;
      // `stream: true` keeps a multi-byte character split across chunks intact.
      buffer = (buffer + decoder.decode(value, { stream: true })).replace(/\r\n?/g, "\n");
      let end;
      while ((end = buffer.indexOf("\n\n")) !== -1) {
        const message = parseBlock(buffer.slice(0, end));
        buffer = buffer.slice(end + 2);
        if (message) yield message;
      }
    }
  } finally {
    // Also closes the connection when the caller stops early, after the final event.
    await reader.cancel().catch(() => {});
  }
}

function parseJson(data: string): Record<string, unknown> | null {
  try {
    const value: unknown = JSON.parse(data);
    return typeof value === "object" && value !== null && !Array.isArray(value)
      ? (value as Record<string, unknown>)
      : null;
  } catch {
    return null;
  }
}

const isCitation = (value: unknown): value is ChatCitation => {
  const c = value as Partial<ChatCitation> | null;
  return (
    typeof c === "object" &&
    c !== null &&
    typeof c.section_id === "string" &&
    typeof c.section_title === "string" &&
    typeof c.source_label === "string" &&
    typeof c.source_url === "string"
  );
};

async function httpError(response: Response): Promise<ChatError> {
  const body = (await response.json().catch(() => null)) as Partial<QuotaExceededBody> | null;
  const message =
    typeof body?.error === "string" && body.error
      ? body.error
      : `The server returned an error (${response.status}).`;
  const resetAt = typeof body?.reset_at === "string" ? body.reset_at : null;
  return new ChatError(message, response.status, resetAt);
}

/**
 * Asks a question and streams the answer: `onToken` gets each piece of text as it arrives, and
 * the promise resolves with the final `citations` event.
 *
 * This is a POST, so it can't use `EventSource` (GET only, as the report progress stream in
 * useRunEvents does): it reads the response body with `fetch` and parses SSE itself. It sends
 * the same credentials and `X-CSRF` header as the RTK Query base API. A dropped stream is not
 * retried: re-sending would ask (and bill) the question twice.
 */
export async function askQuestion(
  chatId: string,
  content: string,
  { onToken, signal }: { onToken: (text: string) => void; signal?: AbortSignal },
): Promise<CitationsEvent> {
  const request = new Request(`/api/chats/${encodeURIComponent(chatId)}/messages`, {
    method: "POST",
    credentials: "include",
    headers: {
      "Content-Type": "application/json",
      Accept: "text/event-stream",
      "X-CSRF": "1",
    },
    body: JSON.stringify({ content } satisfies AskBody),
    signal,
  });
  let response: Response;
  try {
    response = await fetch(request);
  } catch (error) {
    if (signal?.aborted) throw error;
    throw new ChatError("Can't reach the server. Is the API running?");
  }
  if (!response.ok) throw await httpError(response);
  if (!response.body) throw new ChatError("The answer was cut off. Please ask again.");

  for await (const { event, data } of readSse(response.body)) {
    const payload = parseJson(data);
    if (!payload) continue;
    if (event === "token" && typeof payload.text === "string") {
      onToken(payload.text);
    } else if (event === "citations") {
      // One chip per (section, source), however often the answer cited it.
      const seen = new Set<string>();
      const citations = (Array.isArray(payload.citations) ? payload.citations : [])
        .filter(isCitation)
        .filter((c) => {
          const key = `${c.section_id}\u0000${c.source_label}`;
          if (seen.has(key)) return false;
          seen.add(key);
          return true;
        });
      return {
        message_id: typeof payload.message_id === "string" ? payload.message_id : "",
        citations,
        not_found: payload.not_found === true,
      };
    } else if (event === "failure") {
      const message = typeof payload.error === "string" && payload.error ? payload.error : null;
      throw new ChatError(message ?? "Something went wrong while answering.");
    }
  }
  throw new ChatError("The answer was cut off. Please ask again.");
}
