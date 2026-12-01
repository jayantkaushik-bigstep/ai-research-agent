import { createApi, fetchBaseQuery } from "@reduxjs/toolkit/query/react";

import type { components } from "./types";

export type Schemas = components["schemas"];

/**
 * The one RTK Query API. Feature endpoints are added with `api.injectEndpoints` next to the
 * page or component that uses them; response types always come from the generated `./types`.
 */
export const api = createApi({
  reducerPath: "api",
  baseQuery: fetchBaseQuery({
    baseUrl: "/api",
    credentials: "include",
  }),
  endpoints: (build) => ({
    getHealth: build.query<Schemas["Health"], void>({ query: () => "/health" }),
  }),
});

export const { useGetHealthQuery } = api;
