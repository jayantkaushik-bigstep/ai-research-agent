import { afterEach, expect, test, vi } from "vitest";

import { makeStore } from "../app/store";
import { api } from "./baseApi";

afterEach(() => {
  vi.restoreAllMocks();
});

test("API requests go under /api with the CSRF header and the session cookie", async () => {
  // Spy on fetch itself (calling through to MSW): MSW's Node interceptor rebuilds the
  // request and drops its `credentials` mode, so a handler can't observe it.
  const fetchSpy = vi.spyOn(globalThis, "fetch");

  const result = await makeStore().dispatch(api.endpoints.getHealth.initiate());

  expect(result.data).toEqual({ status: "ok" });
  expect(fetchSpy).toHaveBeenCalledTimes(1);
  const request = fetchSpy.mock.calls[0][0] as Request;
  expect(new URL(request.url).pathname).toBe("/api/health");
  expect(request.headers.get("X-CSRF")).toBe("1");
  expect(request.credentials).toBe("include");
});
