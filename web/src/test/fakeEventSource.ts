import { act } from "@testing-library/react";
import { vi } from "vitest";

type Listener = (event: MessageEvent) => void;

/**
 * Stand-in for the browser's EventSource (jsdom has none). Install with `FakeEventSource.install()`
 * in `beforeEach`; every constructed stream is recorded in `instances`, and the helpers below drive
 * it the way a server or the network would.
 */
export class FakeEventSource {
  static readonly CONNECTING = 0;
  static readonly OPEN = 1;
  static readonly CLOSED = 2;
  static instances: FakeEventSource[] = [];

  static install() {
    FakeEventSource.instances = [];
    vi.stubGlobal("EventSource", FakeEventSource);
  }

  static latest(): FakeEventSource {
    const source = FakeEventSource.instances.at(-1);
    if (!source) throw new Error("no EventSource was opened");
    return source;
  }

  readonly url: string;
  readyState = FakeEventSource.CONNECTING;
  onopen: ((event: Event) => void) | null = null;
  onerror: ((event: Event) => void) | null = null;
  private listeners = new Map<string, Set<Listener>>();

  constructor(url: string | URL) {
    this.url = String(url);
    FakeEventSource.instances.push(this);
  }

  addEventListener(type: string, listener: Listener) {
    if (!this.listeners.has(type)) this.listeners.set(type, new Set());
    this.listeners.get(type)!.add(listener);
  }

  removeEventListener(type: string, listener: Listener) {
    this.listeners.get(type)?.delete(listener);
  }

  close() {
    this.readyState = FakeEventSource.CLOSED;
  }

  // --- test helpers ---

  /** The connection opens. */
  open() {
    act(() => {
      this.readyState = FakeEventSource.OPEN;
      this.onopen?.(new Event("open"));
    });
  }

  /** The server sends a named event. Objects are JSON-encoded; strings are sent as-is. */
  emit(type: string, data: unknown, id: number | string) {
    if (this.readyState === FakeEventSource.CLOSED) return;
    const event = new MessageEvent(type, {
      data: typeof data === "string" ? data : JSON.stringify(data),
      lastEventId: String(id),
    });
    act(() => {
      this.listeners.get(type)?.forEach((listener) => listener(event));
      // As in a browser, a server event named `error` also reaches the `onerror` handler.
      if (type === "error") this.onerror?.(event);
    });
  }

  /** The connection drops. `retrying`: the browser reconnects itself; otherwise it gives up. */
  drop({ retrying = false } = {}) {
    act(() => {
      this.readyState = retrying ? FakeEventSource.CONNECTING : FakeEventSource.CLOSED;
      this.onerror?.(new Event("error"));
    });
  }
}
