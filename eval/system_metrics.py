"""System metrics for traced ResearchPilot runs (T47): latency, tokens, cost and call counts.

    uv run python system_metrics.py --project researchpilot --pipeline v2
    uv run python system_metrics.py --project researchpilot --pipeline v1 --tag exp:2026-12-01 --json

Needs LANGSMITH_API_KEY in the environment. Runs are selected by the tags `run_config()` puts on
every graph run (`researchpilot`, `pipeline:v1|v2`, plus any extra tag such as an experiment
tag). One "run" here is one report: all root traces that share a `report_id` (start, resume
after outline approval, resume after feedback) are added up, since each human-in-the-loop pause
ends the trace and the next resume starts a new one. Latency is therefore compute time, not
the time a human took to approve. The research, analysis and chat graphs all tag runs with the
same `report_id`, so by default a report's numbers cover every graph; pass `root_names` (CLI
`--root-name`) to measure one graph, e.g. the research graph's root run name.

- latency: p50/p95 (linear interpolation, numpy's default) over per-report latency.
- tokens: summed over the LLM runs in each report's traces. Successful LLM runs with no token
  usage are counted, never treated as zero tokens. Runs that report only a total add to the
  total but not to prompt/completion, so those two need not sum to the total.
- cost: from the price table in system_metrics.toml, per model (`ls_model_name`). Calls with
  an unpriced model or no usage make the total partial; it is never silently complete.
  Failed LLM calls (e.g. a 429 before the Gemini fallback) are counted on their own: they
  carry no usage because nothing was billed, so they don't make the cost partial.
- calls: LLM / search / fetch child runs, matched by the rules in system_metrics.toml.

Runs are selected by start time, so a report whose first trace started before `since` (or
whose children started after `until`) is measured from the part inside the window.

`acollect()` (async) and `collect()` (sync wrapper for scripts) return a plain `SystemMetrics`
(call `.to_dict()` for JSON) for the T48 runner. Only ids, names, tags, status, timings, token
counts and metadata are requested from LangSmith, never inputs or outputs. Metadata is reduced
on read to `KEPT_METADATA`, so the hashed user id is dropped and never stored or printed.
"""

import argparse
import asyncio
import json
import math
import sys
import tomllib
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

from pydantic import BaseModel, ConfigDict, Field, NonNegativeFloat, model_validator

CONFIG_FILE = Path(__file__).with_name("system_metrics.toml")
APP_TAG = "researchpilot"  # same tag as backend/app/observability.py
CALL_KINDS = ("llm", "search", "fetch")
# Only what the metrics need. No INPUTS/OUTPUTS (report text, evidence) are pulled.
SELECTS = [
    "ID",
    "NAME",
    "RUN_TYPE",
    "TRACE_ID",
    "IS_ROOT",
    "STATUS",
    "START_TIME",
    "END_TIME",
    "LATENCY_SECONDS",
    "TAGS",
    "METADATA",
    "PROMPT_TOKENS",
    "COMPLETION_TOKENS",
    "TOTAL_TOKENS",
]
# Metadata keys kept from a run. Everything else (notably `user_hash`) is dropped on read.
KEPT_METADATA = ("report_id", "pipeline_version", "ls_model_name", "ls_provider")
_PAGE_SIZE = 1000


# --- config ----------------------------------------------------------------------------------


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Price(_Strict):
    input_per_mtok: NonNegativeFloat
    output_per_mtok: NonNegativeFloat


class KindRule(_Strict):
    run_types: list[str] = Field(default_factory=list)
    names: list[str] = Field(default_factory=list)

    def matches(self, run: "RunRecord") -> bool:
        # Names match exactly, as the server-side filter in `child_filter` does.
        return run.run_type in {t.lower() for t in self.run_types} or run.name in self.names


class MetricsConfig(_Strict):
    prices: dict[str, Price] = Field(default_factory=dict)
    call_kinds: dict[str, KindRule]

    @model_validator(mode="after")
    def _all_kinds(self) -> "MetricsConfig":
        if set(self.call_kinds) != set(CALL_KINDS):
            raise ValueError(f"call_kinds must define exactly {list(CALL_KINDS)}")
        return self


def load_config(path: Path = CONFIG_FILE) -> MetricsConfig:
    return MetricsConfig.model_validate(tomllib.loads(path.read_text(encoding="utf-8")))


# --- runs --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class RunRecord:
    """The fields of one LangSmith run that the metrics use."""

    id: str
    trace_id: str
    name: str
    run_type: str  # lower-case: llm, chain, tool, ...
    is_root: bool
    status: str  # lower-case: success, error, pending, ...
    latency_s: float | None
    prompt_tokens: int | None
    completion_tokens: int | None
    total_tokens: int | None
    tags: frozenset[str]
    metadata: Mapping[str, str]

    @classmethod
    def from_api(cls, run: Mapping[str, Any]) -> "RunRecord":
        """Build from a run as returned by `client.runs.query_v2` (`model_dump()`) or a fixture."""
        latency = run.get("latency_seconds")
        start, end = _as_datetime(run.get("start_time")), _as_datetime(run.get("end_time"))
        if latency is None and start is not None and end is not None:
            latency = (end - start).total_seconds()
        metadata = run.get("metadata") or {}
        return cls(
            id=str(run["id"]),
            trace_id=str(run["trace_id"]),
            name=run.get("name") or "",
            run_type=(run.get("run_type") or "").lower(),
            is_root=bool(run.get("is_root")),
            status=(run.get("status") or "").lower(),
            latency_s=float(latency) if latency is not None else None,
            prompt_tokens=run.get("prompt_tokens"),
            completion_tokens=run.get("completion_tokens"),
            total_tokens=run.get("total_tokens"),
            tags=frozenset(run.get("tags") or ()),
            metadata={k: str(metadata[k]) for k in KEPT_METADATA if metadata.get(k) is not None},
        )


def _as_datetime(value: Any) -> datetime | None:
    if value is None or isinstance(value, datetime):
        return value
    return datetime.fromisoformat(str(value))


def selection_tags(
    pipeline_version: str | None = None, extra_tags: Sequence[str] = ()
) -> list[str]:
    """Tags a root run must carry: the app tag, the pipeline tag and any extra tags."""
    tags = [APP_TAG]
    if pipeline_version:
        tags.append(f"pipeline:{pipeline_version}")
    tags.extend(t for t in extra_tags if t not in tags)
    return tags


def tag_filter(tags: Sequence[str]) -> str:
    """LangSmith filter expression requiring every tag."""
    clauses = [f"has(tags, {json.dumps(t)})" for t in tags]
    return clauses[0] if len(clauses) == 1 else f"and({', '.join(clauses)})"


def child_filter(config: MetricsConfig) -> str:
    """Run-level filter keeping only the child runs some call kind counts."""
    clauses = [
        f"eq({field_name}, {json.dumps(value)})"
        for rule in config.call_kinds.values()
        for field_name, values in (("run_type", rule.run_types), ("name", rule.names))
        for value in (v.lower() if field_name == "run_type" else v for v in values)
    ]
    clauses = list(dict.fromkeys(clauses))
    return clauses[0] if len(clauses) == 1 else f"or({', '.join(clauses)})"


# --- metrics -----------------------------------------------------------------------------------


@dataclass
class RunMetrics:
    """Metrics for one report (all root traces sharing its report_id)."""

    report_id: str
    pipeline_version: str | None
    traces: int
    latency_s: float | None
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    llm_calls_missing_usage: int = 0
    llm_calls_failed: int = 0
    estimated_cost_usd: float = 0.0
    unpriced_llm_calls: int = 0
    calls: dict[str, int] = field(default_factory=lambda: dict.fromkeys(CALL_KINDS, 0))


@dataclass
class SystemMetrics:
    root_names: list[str]  # empty: every graph sharing a report_id
    runs: int
    traces: int
    latency_p50_s: float | None
    latency_p95_s: float | None
    runs_missing_latency: int
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    mean_tokens_per_run: float | None
    llm_calls_missing_usage: int
    llm_calls_failed: int
    estimated_cost_usd: float | None
    cost_complete: bool
    unpriced_models: list[str]
    calls: dict[str, int]
    mean_calls_per_run: dict[str, float | None]
    per_run: list[RunMetrics]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def percentile(values: Iterable[float], q: float) -> float | None:
    """q-th percentile with linear interpolation between ranks (numpy's default). None if empty."""
    if not 0 <= q <= 100:
        raise ValueError("q must be between 0 and 100")
    xs = sorted(values)
    if not xs:
        return None
    h = (len(xs) - 1) * q / 100
    lo = math.floor(h)
    hi = min(lo + 1, len(xs) - 1)
    return xs[lo] + (h - lo) * (xs[hi] - xs[lo])


def compute(
    runs: Iterable[RunRecord],
    config: MetricsConfig,
    *,
    tags: Sequence[str] = (APP_TAG,),
    root_names: Sequence[str] = (),
) -> SystemMetrics:
    """Aggregate system metrics over the reports whose root runs carry every tag in `tags`."""
    runs = list({r.id: r for r in runs}.values())  # a run listed twice counts once
    wanted = set(tags)
    names = set(root_names)
    roots = [r for r in runs if r.is_root and wanted <= r.tags and (not names or r.name in names)]
    root_by_trace = {r.trace_id: r for r in roots}

    per_report: dict[str, RunMetrics] = {}
    for root in roots:
        key = _report_key(root)
        m = per_report.get(key)
        if m is None:
            m = per_report[key] = RunMetrics(
                report_id=key,
                pipeline_version=root.metadata.get("pipeline_version"),
                traces=0,
                latency_s=0.0,
            )
        m.traces += 1
        if m.latency_s is None or root.latency_s is None:
            m.latency_s = None  # a trace still running or without timings: latency unknown
        else:
            m.latency_s += root.latency_s

    unpriced_models: set[str] = set()
    for run in runs:
        root = root_by_trace.get(run.trace_id)
        if root is None or run.is_root:
            continue
        m = per_report[_report_key(root)]
        for kind, rule in config.call_kinds.items():
            if rule.matches(run):
                m.calls[kind] += 1
        if config.call_kinds["llm"].matches(run):
            _add_llm_usage(m, run, config, unpriced_models)

    reports = list(per_report.values())
    latencies = [m.latency_s for m in reports if m.latency_s is not None]
    total_tokens = sum(m.total_tokens for m in reports)
    calls = {k: sum(m.calls[k] for m in reports) for k in CALL_KINDS}
    unpriced = sum(m.unpriced_llm_calls for m in reports)
    failed = sum(m.llm_calls_failed for m in reports)
    priced = calls["llm"] - unpriced - failed
    return SystemMetrics(
        root_names=sorted(names),
        runs=len(reports),
        traces=len(roots),
        latency_p50_s=percentile(latencies, 50),
        latency_p95_s=percentile(latencies, 95),
        runs_missing_latency=len(reports) - len(latencies),
        prompt_tokens=sum(m.prompt_tokens for m in reports),
        completion_tokens=sum(m.completion_tokens for m in reports),
        total_tokens=total_tokens,
        mean_tokens_per_run=total_tokens / len(reports) if reports else None,
        llm_calls_missing_usage=sum(m.llm_calls_missing_usage for m in reports),
        llm_calls_failed=failed,
        # None when there is nothing to measure, or LLM calls of which none could be priced.
        estimated_cost_usd=(
            sum(m.estimated_cost_usd for m in reports)
            if reports and (priced or not calls["llm"] - failed)
            else None
        ),
        cost_complete=unpriced == 0,
        unpriced_models=sorted(unpriced_models),
        calls=calls,
        mean_calls_per_run={k: v / len(reports) if reports else None for k, v in calls.items()},
        per_run=reports,
    )


def _report_key(root: RunRecord) -> str:
    return root.metadata.get("report_id") or f"trace:{root.trace_id}"


def _add_llm_usage(
    m: RunMetrics, run: RunRecord, config: MetricsConfig, unpriced_models: set[str]
) -> None:
    if run.status == "error":
        m.llm_calls_failed += 1  # nothing billed; counted apart, not as missing usage
        return
    model = run.metadata.get("ls_model_name")
    price = config.prices.get(model) if model else None
    if price is None:
        unpriced_models.add(model or "<unknown model>")

    prompt, completion = run.prompt_tokens, run.completion_tokens
    total = run.total_tokens
    if total is None and prompt is not None and completion is not None:
        total = prompt + completion
    if total is None:
        m.llm_calls_missing_usage += 1
        m.unpriced_llm_calls += 1
        return
    m.total_tokens += total
    m.prompt_tokens += prompt or 0
    m.completion_tokens += completion or 0

    if price is None:
        m.unpriced_llm_calls += 1
    elif prompt is None or completion is None:
        m.unpriced_llm_calls += 1  # only a total: can't split input and output prices
    else:
        m.estimated_cost_usd += (
            prompt * price.input_per_mtok + completion * price.output_per_mtok
        ) / 1_000_000


# --- LangSmith ---------------------------------------------------------------------------------


class _RunsResource(Protocol):
    def query_v2(self, **kwargs: Any) -> Any: ...  # async-iterable of runs


class RunsClient(Protocol):
    """The part of `langsmith.Client` used here."""

    def read_project(self, *, project_name: str) -> Any: ...

    @property
    def runs(self) -> _RunsResource: ...


async def fetch_runs(
    client: RunsClient,
    project_name: str,
    tags: Sequence[str],
    *,
    since: datetime,
    until: datetime | None = None,
    children: str | None = None,
) -> list[RunRecord]:
    """Root runs carrying every tag, plus the runs inside those roots' traces.

    `children` is an optional run-level filter for the non-root runs (see `child_filter`), so
    only the runs that get counted are paged in, not every node/prompt/parser run.

    `since` is required: the runs API only looks back one day when no start bound is given.
    """
    project = client.read_project(project_name=project_name)
    expr = tag_filter(tags)
    common: dict[str, Any] = {
        "project_ids": [str(project.id)],
        "min_start_time": since,
        "selects": SELECTS,
        "page_size": _PAGE_SIZE,
    }
    if until is not None:
        common["max_start_time"] = until
    records = []
    child_query: dict[str, Any] = {"trace_filter": expr, "is_root": False}
    if children is not None:
        child_query["filter"] = children
    # Roots by their own tags; children by the tags of the root of their trace.
    for query in ({"filter": expr, "is_root": True}, child_query):
        async for run in client.runs.query_v2(**query, **common):
            records.append(RunRecord.from_api(_as_mapping(run)))
    return records


def _as_mapping(run: Any) -> Mapping[str, Any]:
    return run if isinstance(run, Mapping) else run.model_dump()


async def acollect(
    project_name: str,
    *,
    pipeline_version: str | None = None,
    extra_tags: Sequence[str] = (),
    root_names: Sequence[str] = (),
    since: datetime,
    until: datetime | None = None,
    config: MetricsConfig | None = None,
    client: RunsClient | None = None,
) -> SystemMetrics:
    """Fetch the selected runs from LangSmith and compute their system metrics.

    A `langsmith.Client` caches an async HTTP client bound to the event loop it was first used
    on, so reuse one `client` only within one event loop.
    """
    if client is None:
        from langsmith import Client

        client = Client()
    config = config or load_config()
    tags = selection_tags(pipeline_version, extra_tags)
    runs = await fetch_runs(
        client, project_name, tags, since=since, until=until, children=child_filter(config)
    )
    return compute(runs, config, tags=tags, root_names=root_names)


def collect(project_name: str, **kwargs: Any) -> SystemMetrics:
    """Sync wrapper around `acollect` for scripts. Not callable from a running event loop."""
    return asyncio.run(acollect(project_name, **kwargs))


# --- CLI ---------------------------------------------------------------------------------------


def _fmt(value: float | None, digits: int = 2) -> str:
    return "n/a" if value is None else f"{value:,.{digits}f}"


def format_table(metrics: SystemMetrics) -> str:
    if metrics.estimated_cost_usd is None:
        cost = "n/a (no priced LLM calls)" if metrics.runs else "n/a"
    else:
        cost = f"${metrics.estimated_cost_usd:,.4f}"
        if not metrics.cost_complete:
            cost += " (partial)"
    rows = [
        ("graphs measured", ", ".join(metrics.root_names) or "all sharing a report_id"),
        ("runs (reports)", str(metrics.runs)),
        ("traces", str(metrics.traces)),
        ("latency p50 (s)", _fmt(metrics.latency_p50_s)),
        ("latency p95 (s)", _fmt(metrics.latency_p95_s)),
        ("runs missing latency", str(metrics.runs_missing_latency)),
        ("tokens total", f"{metrics.total_tokens:,}"),
        (
            "tokens prompt / completion",
            f"{metrics.prompt_tokens:,} / {metrics.completion_tokens:,}",
        ),
        ("tokens per run (mean)", _fmt(metrics.mean_tokens_per_run, 0)),
        ("LLM calls missing usage", str(metrics.llm_calls_missing_usage)),
        ("LLM calls failed", str(metrics.llm_calls_failed)),
        ("estimated cost (USD)", cost),
        ("unpriced models", ", ".join(metrics.unpriced_models) or "-"),
    ]
    for kind in CALL_KINDS:
        mean = _fmt(metrics.mean_calls_per_run[kind], 1)
        rows.append((f"{kind} calls (total / per run)", f"{metrics.calls[kind]} / {mean}"))
    width = max(len(name) for name, _ in rows)
    return "\n".join(f"{name.ljust(width)}  {value}" for name, value in rows)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--project", required=True, help="LangSmith tracing project name")
    parser.add_argument("--pipeline", choices=["v1", "v2"], help="only runs tagged pipeline:vN")
    parser.add_argument(
        "--tag", action="append", default=[], help="extra required tag (repeatable)"
    )
    parser.add_argument(
        "--root-name", action="append", default=[], help="only root runs with this exact name"
    )
    parser.add_argument("--days", type=float, default=14, help="look back this many days")
    parser.add_argument("--config", type=Path, default=CONFIG_FILE, help="price/kind config")
    parser.add_argument("--json", action="store_true", help="print JSON instead of a table")
    args = parser.parse_args(argv)

    metrics = collect(
        args.project,
        pipeline_version=args.pipeline,
        extra_tags=args.tag,
        root_names=args.root_name,
        since=datetime.now(UTC) - timedelta(days=args.days),
        config=load_config(args.config),
    )
    print(json.dumps(metrics.to_dict(), indent=2) if args.json else format_table(metrics))
    return 0


if __name__ == "__main__":
    sys.exit(main())
