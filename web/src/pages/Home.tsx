import Typography from "@mui/material/Typography";

import { useGetHealthQuery } from "../api/baseApi";

/** Placeholder until the dashboard (T25). Shows whether the API answers. */
export function Home() {
  const { data, isError } = useGetHealthQuery();
  const status = isError ? "unreachable" : (data?.status ?? "checking…");
  return (
    <>
      <Typography variant="h4" component="h1" gutterBottom>
        ResearchPilot
      </Typography>
      <Typography>API: {status}</Typography>
    </>
  );
}
