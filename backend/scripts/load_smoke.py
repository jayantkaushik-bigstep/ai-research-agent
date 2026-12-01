"""Local limit smoke test (RP-50): 3 concurrent report runs against the real local stack, to
eyeball that limits degrade as designed instead of crashing a run or leaking a job past the
worker's concurrency cap.

Needs the full stack already running with **real** providers (not `LLM_PROVIDER=fake` /
`SEARCH_PROVIDER=fake` — this checks real rate-limit behaviour): `make up`, `make migrate`,
`make dev-api`, `make dev-worker`. Accounts are descoped, so every "user" below is really the one
built-in local user making concurrent requests (`app.deps.LOCAL_USER_ID`); that's what the worker's
`max_jobs=2` and the per-user quotas are being exercised against.

Usage (from backend/):  uv run python scripts/load_smoke.py [--base-url http://localhost:8000]

Checked automatically:
- the 3 concurrent `POST /api/reports` are all accepted (201), not refused, even though the
  worker only runs `max_jobs=2` graphs at a time (ADR 0003) — jobs queue rather than fail;
- a report beyond today's `REPORTS_PER_DAY` cap gets 429 with a `reset_at`, not a crash;
- the worker process' RSS, sampled while the 3 reports plan, stays under `--memory-limit-mb`.

Needs checking by hand afterwards (not observable through this API):
- that a provider 429 during planning fell back to `LLM_FALLBACK_PROVIDER` rather than surfacing
  to the user — check LangSmith, or the worker's JSON logs, for the run ids this script prints.

Quotas persist for the whole UTC day: running this script twice on the same day starts with less
headroom (or none) against `REPORTS_PER_DAY`, which is fine — a 429 on the very first report still
confirms the same thing, just earlier.
"""

import argparse
import asyncio
import contextlib
import sys
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime

import httpx

DEFAULT_BASE_URL = "http://localhost:8000"
DEFAULT_TOPICS = [
    "The history and modern uses of the Antikythera mechanism",
    "How mRNA vaccines are designed and manufactured",
    "The economics of container shipping and global supply chains",
]
DEFAULT_MEMORY_LIMIT_MB = 2500
DEFAULT_POLL_INTERVAL_S = 2.0
DEFAULT_TIMEOUT_S = 600.0
# Planning pauses here; reaching it (or `failed`) ends this script's interest in a report.
SETTLED_STATUSES = {"awaiting_outline", "failed"}


@dataclass
class ReportRun:
    topic: str
    start: float = field(default_factory=time.monotonic)
    accepted: bool = False
    report_id: str | None = None
    error: str | None = None
    status_history: list[tuple[float, str]] = field(default_factory=list)
    settled_status: str | None = None
    settled_at: float | None = None

    def _note_status(self, status: str) -> None:
        if not self.status_history or self.status_history[-1][1] != status:
            self.status_history.append((time.monotonic() - self.start, status))


def _worker_processes() -> list["psutil.Process"]:  # noqa: F821 - imported lazily below
    import psutil

    matches = []
    for proc in psutil.process_iter(["cmdline"]):
        cmdline = " ".join(proc.info.get("cmdline") or [])
        if "arq" in cmdline and "app.worker.main" in cmdline:
            matches.append(proc)
    return matches


async def _create_report(client: httpx.AsyncClient, run: ReportRun) -> None:
    try:
        resp = await client.post("/api/reports", json={"topic": run.topic})
    except httpx.HTTPError as exc:
        run.error = f"request failed: {exc}"
        return
    if resp.status_code == 201:
        body = resp.json()
        run.accepted = True
        run.report_id = body["id"]
        run._note_status(body["status"])
    else:
        run.error = f"{resp.status_code}: {resp.text}"


async def _poll_until_settled(
    client: httpx.AsyncClient, run: ReportRun, *, poll_interval_s: float, deadline: float
) -> None:
    if run.report_id is None:
        return
    while time.monotonic() < deadline:
        resp = await client.get(f"/api/reports/{run.report_id}")
        resp.raise_for_status()
        status = resp.json()["status"]
        run._note_status(status)
        if status in SETTLED_STATUSES:
            run.settled_status = status
            run.settled_at = time.monotonic() - run.start
            return
        await asyncio.sleep(poll_interval_s)
    run.error = f"timed out waiting to settle (last status: {run.status_history[-1][1]})"


async def _sample_memory(limit_mb: int, stop: asyncio.Event, peak_mb: list[float]) -> None:
    try:
        import psutil  # noqa: F401
    except ImportError:
        print("psutil not installed: skipping the worker memory check.", file=sys.stderr)
        return
    while not stop.is_set():
        for proc in _worker_processes():
            with contextlib.suppress(Exception):  # the process may have exited mid-sample
                rss_mb = proc.memory_info().rss / (1024 * 1024)
                peak_mb[0] = max(peak_mb[0], rss_mb)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=2.0)
    if peak_mb[0] == 0:
        print("Didn't find a running `arq app.worker.main` process to sample.", file=sys.stderr)
    elif peak_mb[0] > limit_mb:
        print(f"WORKER MEMORY: peak {peak_mb[0]:.0f} MB, over the {limit_mb} MB limit.")
    else:
        print(f"Worker memory: peak {peak_mb[0]:.0f} MB (limit {limit_mb} MB). OK.")


async def _check_quota_cap(client: httpx.AsyncClient) -> None:
    resp = await client.post("/api/reports", json={"topic": "One report too many, on purpose"})
    if resp.status_code == 429:
        body = resp.json()
        reset_at = body.get("reset_at")
        print(f"Quota cap: got 429 with reset_at={reset_at!r}. OK.")
    elif resp.status_code == 201:
        print(
            "Quota cap: a 4th report was accepted (REPORTS_PER_DAY not reached yet today); "
            "run this script again today to see the 429."
        )
    else:
        print(f"QUOTA CAP: unexpected {resp.status_code}: {resp.text}")


def _print_summary(runs: list[ReportRun]) -> bool:
    ok = True
    print("\n--- report runs ---")
    for run in runs:
        print(f"topic: {run.topic!r}")
        if not run.accepted:
            print(f"  NOT ACCEPTED: {run.error}")
            ok = False
            continue
        print(f"  report_id: {run.report_id}")
        for elapsed, status in run.status_history:
            print(f"  +{elapsed:6.1f}s  {status}")
        if run.settled_at is None:
            print(f"  DID NOT SETTLE: {run.error}")
            ok = False
        elif run.settled_status == "failed":
            print(f"  FAILED after {run.settled_at:.1f}s — check the worker logs for this run.")
            ok = False
        else:
            print(f"  reached {run.settled_status!r} after {run.settled_at:.1f}s. OK.")
    return ok


async def _run(args: argparse.Namespace) -> bool:
    print(f"{datetime.now(UTC).isoformat()}  base_url={args.base_url}")
    runs = [ReportRun(topic=topic) for topic in args.topics]
    stop = asyncio.Event()
    peak_mb = [0.0]
    memory_task = asyncio.create_task(_sample_memory(args.memory_limit_mb, stop, peak_mb))

    async with httpx.AsyncClient(base_url=args.base_url, timeout=30.0) as client:
        print(f"Firing {len(runs)} concurrent report creations...")
        await asyncio.gather(*(_create_report(client, run) for run in runs))

        deadline = time.monotonic() + args.timeout
        await asyncio.gather(
            *(
                _poll_until_settled(
                    client, run, poll_interval_s=args.poll_interval, deadline=deadline
                )
                for run in runs
                if run.accepted
            )
        )

        stop.set()
        await memory_task

        print()
        await _check_quota_cap(client)

    ok = _print_summary(runs)
    print(
        "\nStill to confirm by hand: that a provider 429 during planning fell back to "
        "LLM_FALLBACK_PROVIDER rather than reaching a user — check LangSmith or the worker's "
        "JSON logs for the report ids above."
    )
    return ok


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL)
    parser.add_argument("--topics", nargs="+", default=DEFAULT_TOPICS)
    parser.add_argument("--memory-limit-mb", type=int, default=DEFAULT_MEMORY_LIMIT_MB)
    parser.add_argument("--poll-interval", type=float, default=DEFAULT_POLL_INTERVAL_S)
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_S)
    args = parser.parse_args(argv)
    ok = asyncio.run(_run(args))
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
