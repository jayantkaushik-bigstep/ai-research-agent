import { renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";

import { FakeEventSource } from "../test/fakeEventSource";
import { INITIAL_RUN_STATE, useRunEvents } from "./useRunEvents";

beforeEach(() => {
  FakeEventSource.install();
});

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

test("opens the report's stream and applies typed events in order", () => {
  const { result } = renderHook(() => useRunEvents("r1"));
  const source = FakeEventSource.latest();
  expect(source.url).toBe("/api/reports/r1/events");
  expect(result.current.connection).toBe("connecting");

  source.open();
  source.emit("status", { status: "planning" }, 1);
  source.emit("status", { status: "researching" }, 2);
  source.emit("progress", { stage: "researching", completed: 2, total: 5 }, 3);

  expect(result.current.connection).toBe("open");
  expect(result.current.run).toEqual({
    status: "researching",
    stage: "researching",
    completed: 2,
    total: 5,
    error: null,
    analysis: null,
    lastEventId: 3,
  });

  source.emit("status", { status: "failed" }, 4);
  source.emit("failure", { message: "Search providers are down" }, 5);
  // A failure keeps the step it happened in; the next status clears the error.
  expect(result.current.run).toMatchObject({
    status: "failed",
    stage: "researching",
    error: "Search providers are down",
  });
  expect(result.current.connection).toBe("open");
  source.emit("status", { status: "researching" }, 6);
  expect(result.current.run).toMatchObject({ status: "researching", error: null });

  // Analysis outcomes (RP-37) are kept with their event id and leave the report status alone.
  source.emit("analysis", { status: "failed", message: "The analysis could not be completed." }, 7);
  expect(result.current.run).toMatchObject({
    status: "researching",
    analysis: { eventId: 7, status: "failed", message: "The analysis could not be completed." },
  });
  source.emit("analysis", { status: "done", analysis_id: "an-2" }, 8);
  expect(result.current.run.analysis).toEqual({ eventId: 8, status: "done", analysisId: "an-2" });
});

describe("after a dropped connection", () => {
  test("reopens with the last event id and backoff, and skips replayed events", () => {
    vi.useFakeTimers();
    const { result } = renderHook(() => useRunEvents("r1"));
    const first = FakeEventSource.latest();
    first.open();
    first.emit("status", { status: "researching" }, 1);
    first.emit("progress", { stage: "researching", completed: 1, total: 4 }, 3);

    first.drop();
    expect(result.current.connection).toBe("reconnecting");
    expect(first.readyState).toBe(FakeEventSource.CLOSED);
    vi.advanceTimersByTime(999);
    expect(FakeEventSource.instances).toHaveLength(1);
    vi.advanceTimersByTime(1);

    const second = FakeEventSource.latest();
    expect(second.url).toBe("/api/reports/r1/events?last_event_id=3");
    // The second attempt fails before opening: the backoff doubles.
    second.drop();
    vi.advanceTimersByTime(1999);
    expect(FakeEventSource.instances).toHaveLength(2);
    vi.advanceTimersByTime(1);

    const third = FakeEventSource.latest();
    expect(third.url).toBe("/api/reports/r1/events?last_event_id=3");
    third.open();
    expect(result.current.connection).toBe("open");
    // The server's replay overlaps what was already seen: id 3 must not be applied twice.
    third.emit("progress", { stage: "researching", completed: 1, total: 4 }, 3);
    third.emit("progress", { stage: "researching", completed: 2, total: 4 }, 4);
    expect(result.current.run).toMatchObject({ completed: 2, total: 4, lastEventId: 4 });

    // Opening reset the backoff to 1 s.
    third.drop();
    vi.advanceTimersByTime(1000);
    expect(FakeEventSource.latest().url).toBe("/api/reports/r1/events?last_event_id=4");
  });

  test("leaves reconnecting to the browser while it retries with Last-Event-ID itself", () => {
    vi.useFakeTimers();
    const { result } = renderHook(() => useRunEvents("r1"));
    const source = FakeEventSource.latest();
    source.open();
    source.emit("status", { status: "planning" }, 1);

    source.drop({ retrying: true });
    vi.advanceTimersByTime(60_000);

    expect(result.current.connection).toBe("reconnecting");
    expect(FakeEventSource.instances).toHaveLength(1);
    source.open();
    expect(result.current.connection).toBe("open");
  });
});

describe("closing the stream", () => {
  test("closes it on unmount and cancels a pending reconnect", () => {
    vi.useFakeTimers();
    const { unmount } = renderHook(() => useRunEvents("r1"));
    const source = FakeEventSource.latest();
    source.open();
    source.drop();

    unmount();
    vi.advanceTimersByTime(60_000);

    expect(source.readyState).toBe(FakeEventSource.CLOSED);
    expect(FakeEventSource.instances).toHaveLength(1);
  });

  test("closes the old stream and starts fresh when the report changes", () => {
    const { result, rerender } = renderHook(({ id }) => useRunEvents(id), {
      initialProps: { id: "r1" },
    });
    const first = FakeEventSource.latest();
    first.open();
    first.emit("status", { status: "done" }, 9);

    rerender({ id: "r2" });

    expect(first.readyState).toBe(FakeEventSource.CLOSED);
    expect(FakeEventSource.latest().url).toBe("/api/reports/r2/events");
    expect(result.current).toEqual({ run: INITIAL_RUN_STATE, connection: "connecting" });
  });

  test("closes it once the report is done and does not reconnect", () => {
    vi.useFakeTimers();
    const { result } = renderHook(() => useRunEvents("r1"));
    const source = FakeEventSource.latest();
    source.open();
    source.emit("status", { status: "done" }, 1);

    expect(source.readyState).toBe(FakeEventSource.CLOSED);
    expect(result.current.connection).toBe("closed");
    expect(result.current.run).toMatchObject({ status: "done", stage: "ready" });
    vi.advanceTimersByTime(60_000);
    expect(FakeEventSource.instances).toHaveLength(1);
  });

  test("keeps it open after done when asked, for later analysis events", () => {
    const { result } = renderHook(() => useRunEvents("r1", { closeWhenDone: false }));
    const source = FakeEventSource.latest();
    source.open();
    source.emit("status", { status: "done" }, 1);
    source.emit("analysis", { status: "done", analysis_id: "an-1" }, 2);

    expect(source.readyState).toBe(FakeEventSource.OPEN);
    expect(result.current.connection).toBe("open");
    expect(result.current.run.analysis).toEqual({ eventId: 2, status: "done", analysisId: "an-1" });
  });
});

test.each([
  ["invalid JSON", "status", "{not json", 2],
  ["a non-object payload", "status", '"researching"', 2],
  ["an unknown status", "status", { status: "exploded" }, 2],
  ["an unknown progress stage", "progress", { stage: "writing", completed: 1, total: 2 }, 2],
  ["completed above total", "progress", { stage: "researching", completed: 3, total: 2 }, 2],
  ["a negative count", "progress", { stage: "researching", completed: -1, total: 2 }, 2],
  ["a fractional count", "progress", { stage: "researching", completed: 0.5, total: 2 }, 2],
  ["a failure without a message", "failure", { detail: "x" }, 2],
  ["an analysis without its id", "analysis", { status: "done" }, 2],
  ["a failed analysis without a message", "analysis", { status: "failed" }, 2],
  ["an unknown analysis status", "analysis", { status: "running" }, 2],
  // Also reaches EventSource.onerror, which must not take it for a dropped connection.
  ["a server event named error", "error", { message: "x" }, 2],
  ["a missing event id", "status", { status: "researching" }, ""],
  ["a non-numeric event id", "status", { status: "researching" }, "abc"],
  ["an older event id", "status", { status: "researching" }, 1],
])("ignores a malformed event: %s", (_case, type, data, id) => {
  const { result } = renderHook(() => useRunEvents("r1"));
  const source = FakeEventSource.latest();
  source.open();
  source.emit("status", { status: "planning" }, 1);
  const before = result.current.run;

  source.emit(type, data, id);
  expect(result.current.run).toBe(before);
  expect(result.current.connection).toBe("open");

  // The stream keeps working after a bad event.
  source.emit("status", { status: "researching" }, 3);
  expect(result.current.run).toMatchObject({ status: "researching", lastEventId: 3 });
});
