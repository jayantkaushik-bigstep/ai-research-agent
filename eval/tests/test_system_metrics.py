import asyncio
import json
import re
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from langsmith.types import Run
from pydantic import ValidationError

import system_metrics
from system_metrics import (
    SELECTS,
    MetricsConfig,
    RunRecord,
    acollect,
    child_filter,
    collect,
    compute,
    fetch_runs,
    format_table,
    load_config,
    percentile,
    selection_tags,
    tag_filter,
)

FIXTURE = Path(__file__).parent / "fixtures" / "langsmith_runs.json"
SINCE = datetime(2026, 11, 29, tzinfo=UTC)
# Synthetic prices for the synthetic models in the fixture. Not real provider prices.
CONFIG = MetricsConfig.model_validate(
    {
        "prices": {
            "model-fast": {"input_per_mtok": 1.0, "output_per_mtok": 2.0},
            "model-strong": {"input_per_mtok": 10.0, "output_per_mtok": 20.0},
        },
        "call_kinds": {
            "llm": {"run_types": ["LLM"]},  # upper case: matching lower-cases run types
            "search": {"names": ["search"]},
            "fetch": {"names": ["fetch"]},
        },
    }
)


@pytest.fixture(scope="module")
def raw_runs() -> list[dict]:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))["runs"]


@pytest.fixture(scope="module")
def runs(raw_runs) -> list[RunRecord]:
    return [RunRecord.from_api(r) for r in raw_runs]


@pytest.mark.parametrize(
    ("values", "q", "expected"),
    [
        pytest.param([], 50, None, id="no-runs"),
        pytest.param([7.0], 50, 7.0, id="one-run-p50"),
        pytest.param([7.0], 95, 7.0, id="one-run-p95"),
        pytest.param([3.0, 1.0, 2.0], 50, 2.0, id="odd-unsorted"),
        pytest.param([1.0, 2.0, 3.0, 4.0], 50, 2.5, id="even-interpolates"),
        pytest.param([1.0, 2.0, 3.0, 4.0], 95, 3.85, id="p95-interpolates"),
        pytest.param([1.0, 2.0, 3.0, 4.0], 0, 1.0, id="min"),
        pytest.param([1.0, 2.0, 3.0, 4.0], 100, 4.0, id="max"),
    ],
)
def test_percentile_uses_linear_interpolation(values, q, expected):
    result = percentile(values, q)
    assert result is None if expected is None else result == pytest.approx(expected)


@pytest.mark.parametrize("q", [-1, 101])
def test_percentile_rejects_out_of_range_q(q):
    with pytest.raises(ValueError, match="between 0 and 100"):
        percentile([1.0], q)


def test_v2_metrics_group_traces_by_report_and_aggregate(runs):
    m = compute(runs, CONFIG, tags=selection_tags("v2"))

    # rep-a (2 traces: start + resume), rep-b, and a report with no report_id keyed by trace.
    by_id = {r.report_id: r for r in m.per_run}
    assert set(by_id) == {"rep-a", "rep-b", "trace:t-d1"}
    assert (m.runs, m.traces) == (3, 4)
    assert by_id["rep-a"].traces == 2

    # Latency sums each report's traces; rep-b's comes from start/end; d1 is still running.
    assert by_id["rep-a"].latency_s == pytest.approx(40.0)
    assert by_id["rep-b"].latency_s == pytest.approx(20.0)
    assert by_id["trace:t-d1"].latency_s is None
    assert m.latency_p50_s == pytest.approx(30.0)
    assert m.latency_p95_s == pytest.approx(39.0)
    assert m.runs_missing_latency == 1

    # Tokens: rep-b's unpriced run has no total, so it is prompt + completion (15).
    assert (by_id["rep-a"].total_tokens, by_id["rep-b"].total_tokens) == (450, 95)
    assert (m.prompt_tokens, m.completion_tokens, m.total_tokens) == (310, 155, 545)
    assert m.mean_tokens_per_run == pytest.approx(545 / 3)

    # Calls by kind: LLM by run_type (including a failed attempt), search/fetch by exact name.
    # Roots, other runs (a prompt template) and runs from other traces are not counted.
    assert by_id["rep-a"].calls == {"llm": 4, "search": 1, "fetch": 3}
    assert m.calls == {"llm": 6, "search": 2, "fetch": 3}
    assert m.mean_calls_per_run["fetch"] == pytest.approx(1.0)


def test_missing_usage_and_unpriced_calls_make_cost_partial(runs):
    m = compute(runs, CONFIG, tags=selection_tags("v2"))
    by_id = {r.report_id: r for r in m.per_run}

    # rep-a: fast (100*1 + 50*2) + strong (200*10 + 100*20) per million tokens.
    assert by_id["rep-a"].estimated_cost_usd == pytest.approx(0.0042)
    # A run without usage is counted, never treated as zero tokens or zero cost.
    assert by_id["rep-a"].llm_calls_missing_usage == 1
    assert by_id["rep-a"].unpriced_llm_calls == 1
    # A failed call (429 before fallback) has no usage because nothing was billed: it is
    # counted apart and doesn't count as missing usage.
    assert by_id["rep-a"].llm_calls_failed == 1
    assert m.llm_calls_failed == 1
    # rep-b: a total-only run can't be split into input/output; the other model has no price.
    assert by_id["rep-b"].unpriced_llm_calls == 2
    assert m.llm_calls_missing_usage == 1
    assert m.estimated_cost_usd == pytest.approx(0.0042)
    assert m.cost_complete is False
    assert m.unpriced_models == ["model-unpriced"]
    assert "(partial)" in format_table(m)


@pytest.mark.parametrize(
    ("pipeline", "extra_tags", "root_names", "reports", "total_tokens", "p50"),
    [
        pytest.param("v1", [], [], {"rep-c"}, 1520, 7.0, id="v1-research-and-chat"),
        pytest.param("v1", [], ["research"], {"rep-c"}, 1500, 5.0, id="v1-research-only"),
        pytest.param("v1", [], ["Research"], set(), 0, None, id="root-name-is-exact"),
        pytest.param("v2", ["exp:smoke"], [], {"trace:t-d1"}, 0, None, id="experiment-tag"),
        pytest.param(None, [], [], {"rep-a", "rep-b", "rep-c", "trace:t-d1"}, 2065, 20.0, id="all"),
        pytest.param("v2", ["exp:none"], [], set(), 0, None, id="no-match"),
    ],
)
def test_runs_are_selected_by_tags_and_root_name(
    runs, pipeline, extra_tags, root_names, reports, total_tokens, p50
):
    m = compute(runs, CONFIG, tags=selection_tags(pipeline, extra_tags), root_names=root_names)

    assert {r.report_id for r in m.per_run} == reports
    assert m.total_tokens == total_tokens
    assert m.latency_p50_s == (pytest.approx(p50) if p50 is not None else None)
    assert m.root_names == sorted(root_names)
    table = format_table(m)
    assert ("all sharing a report_id" in table) is (not root_names)
    if not reports:
        assert m.mean_tokens_per_run is None
        assert m.mean_calls_per_run == {"llm": None, "search": None, "fetch": None}
        assert m.estimated_cost_usd is None
        assert re.search(r"^estimated cost \(USD\)\s+n/a$", table, re.MULTILINE)


@pytest.mark.parametrize(
    ("prices", "expected_cost", "complete"),
    [
        pytest.param(None, pytest.approx(0.002), True, id="priced"),
        pytest.param({}, None, False, id="empty-price-table"),
    ],
)
def test_cost_uses_the_configured_price_table(runs, prices, expected_cost, complete):
    config = CONFIG if prices is None else CONFIG.model_copy(update={"prices": prices})
    m = compute(runs, config, tags=selection_tags("v1"), root_names=["research"])

    assert m.estimated_cost_usd == expected_cost
    assert m.cost_complete is complete
    if expected_cost is None:
        assert m.unpriced_models == ["model-fast"]
        assert "n/a (no priced LLM calls)" in format_table(m)


def _report(*llm_runs: dict) -> list[RunRecord]:
    root = {"id": "r", "trace_id": "t", "name": "research", "run_type": "CHAIN", "is_root": True}
    root |= {"latency_seconds": 1.0, "tags": ["researchpilot"], "metadata": {"report_id": "x"}}
    children = [
        {"id": f"l{i}", "trace_id": "t", "name": "ChatModel", "run_type": "LLM"} | r
        for i, r in enumerate(llm_runs)
    ]
    return [RunRecord.from_api(r) for r in [root, *children]]


FAST = {"metadata": {"ls_model_name": "model-fast"}}


@pytest.mark.parametrize(
    ("llm_run", "tokens", "cost", "unpriced_models", "counts"),
    [
        pytest.param(
            {"prompt_tokens": 10, "completion_tokens": 5},
            15,
            None,
            ["<unknown model>"],
            (0, 0, 1),
            id="no-model-name",
        ),
        pytest.param(
            FAST | {"prompt_tokens": 10, "total_tokens": 30},
            30,
            None,
            [],
            (0, 0, 1),
            id="prompt-only-cannot-be-split",
        ),
        pytest.param(
            {"metadata": {"ls_model_name": "model-x"}},
            0,
            None,
            ["model-x"],
            (1, 0, 1),
            id="unpriced-model-without-usage-is-listed",
        ),
        pytest.param(
            FAST | {"status": "ERROR"}, 0, 0.0, [], (0, 1, 0), id="only-failed-calls-cost-zero"
        ),
        pytest.param(
            FAST | {"status": "SUCCESS", "prompt_tokens": 1000, "completion_tokens": 0},
            1000,
            pytest.approx(0.001),
            [],
            (0, 0, 0),
            id="priced",
        ),
    ],
)
def test_llm_usage_edge_cases(llm_run, tokens, cost, unpriced_models, counts):
    m = compute(_report(llm_run), CONFIG)

    assert m.total_tokens == tokens
    assert m.estimated_cost_usd == cost
    assert m.unpriced_models == unpriced_models
    missing, failed, unpriced = counts
    assert (m.llm_calls_missing_usage, m.llm_calls_failed) == (missing, failed)
    assert m.per_run[0].unpriced_llm_calls == unpriced
    assert m.cost_complete is (unpriced == 0)


def test_reports_without_llm_calls_cost_zero(runs):
    m = compute(runs, CONFIG, tags=selection_tags("v2", ["exp:smoke"]))
    assert (m.estimated_cost_usd, m.cost_complete) == (0.0, True)


def test_duplicate_runs_count_once(runs):
    once = compute(runs, CONFIG, tags=selection_tags("v2"))
    twice = compute(runs + runs, CONFIG, tags=selection_tags("v2"))
    assert twice.to_dict() == once.to_dict()


def test_run_record_keeps_only_needed_metadata(raw_runs):
    root = RunRecord.from_api(next(r for r in raw_runs if r["id"] == "a1"))
    assert root.run_type == "chain"
    assert dict(root.metadata) == {"report_id": "rep-a", "pipeline_version": "v2"}

    output = json.dumps(compute([root], CONFIG, tags=selection_tags("v2")).to_dict())
    assert "user_hash" not in output
    assert "0123456789abcdef" not in output


def test_selection_tags_and_filter_expression():
    assert selection_tags("v2", ["exp:1", "researchpilot"]) == [
        "researchpilot",
        "pipeline:v2",
        "exp:1",
    ]
    assert tag_filter(["researchpilot"]) == 'has(tags, "researchpilot")'
    assert tag_filter(["researchpilot", 'say "hi"']) == (
        'and(has(tags, "researchpilot"), has(tags, "say \\"hi\\""))'
    )


def test_child_filter_covers_every_call_kind():
    assert child_filter(CONFIG) == (
        'or(eq(run_type, "llm"), eq(name, "search"), eq(name, "fetch"))'
    )
    same_rule = {k: {"run_types": ["llm"]} for k in system_metrics.CALL_KINDS}
    assert child_filter(MetricsConfig(call_kinds=same_rule)) == 'eq(run_type, "llm")'


class FakeRuns:
    def __init__(self, raw_runs):
        self.raw_runs = raw_runs
        self.calls: list[dict] = []

    def query_v2(self, **kwargs):
        self.calls.append(kwargs)
        is_root = kwargs["is_root"]
        matching = [r for r in self.raw_runs if r["is_root"] == is_root]

        async def pages():
            for r in matching:
                yield Run.model_validate(r)  # the SDK's own model: datetimes, enum casing

        return pages()


class FakeClient:
    def __init__(self, raw_runs):
        self.runs = FakeRuns(raw_runs)
        self.project_id = uuid.UUID(int=1)
        self.read_projects: list[str] = []

    def read_project(self, *, project_name):
        self.read_projects.append(project_name)
        return SimpleNamespace(id=self.project_id)


@pytest.mark.parametrize("until", [None, datetime(2026, 11, 30, tzinfo=UTC)])
def test_fetch_runs_queries_roots_by_tag_and_children_by_root_tag(raw_runs, until):
    client = FakeClient(raw_runs)
    tags = selection_tags("v2")

    records = asyncio.run(
        fetch_runs(client, "rp-eval", tags, since=SINCE, until=until, children="eq(x, 1)")
    )

    assert client.read_projects == ["rp-eval"]
    roots_q, children_q = client.runs.calls
    expr = tag_filter(tags)
    assert roots_q["filter"] == expr and roots_q["is_root"] is True
    assert children_q["trace_filter"] == expr and children_q["is_root"] is False
    assert children_q["filter"] == "eq(x, 1)"
    for q in client.runs.calls:
        assert q["project_ids"] == [str(client.project_id)]
        # The runs API looks back only one day unless told otherwise.
        assert q["min_start_time"] == SINCE
        assert q.get("max_start_time") == until
        assert q["selects"] == SELECTS
    assert not {"INPUTS", "OUTPUTS", "EXTRA"} & set(SELECTS)
    assert len(records) == len(raw_runs)
    # Real SDK runs come back with datetimes and upper-case enums; both are normalised.
    b1 = next(r for r in records if r.id == "b1")
    assert (b1.run_type, b1.status, b1.latency_s) == ("chain", "success", pytest.approx(20.0))
    assert "user_hash" not in b1.metadata


def test_collect_fetches_and_computes(raw_runs):
    expected = compute(
        [RunRecord.from_api(r) for r in raw_runs], CONFIG, tags=selection_tags("v2")
    ).to_dict()
    client = FakeClient(raw_runs)

    m = collect("rp-eval", pipeline_version="v2", since=SINCE, config=CONFIG, client=client)
    assert m.to_dict() == expected
    assert client.runs.calls[1]["filter"] == child_filter(CONFIG)

    # T48 drives async graphs, so it awaits acollect from inside its own event loop.
    async def runner():
        return await acollect(
            "rp-eval", pipeline_version="v2", since=SINCE, config=CONFIG, client=client
        )

    assert asyncio.run(runner()).to_dict() == expected


def test_shipped_config_prices_the_app_models():
    config = load_config()
    assert set(config.call_kinds) == set(system_metrics.CALL_KINDS)
    # Filled from each provider's pricing page (dates in the .toml); an unpublished price
    # (the strong Gemini fallback) stays out, so its calls make the cost partial.
    assert set(config.prices) == {
        "openai/gpt-oss-120b",
        "openai/gpt-oss-20b",
        "gemini-3.5-flash-lite",
    }


@pytest.mark.parametrize(
    ("data", "error"),
    [
        pytest.param({"call_kinds": {"llm": {}}}, "call_kinds must define", id="missing-kind"),
        pytest.param(
            {
                "prices": {"m": {"input_per_mtok": -1, "output_per_mtok": 1}},
                "call_kinds": {k: {} for k in system_metrics.CALL_KINDS},
            },
            "greater than or equal to 0",
            id="negative-price",
        ),
        pytest.param(
            {"call_kinds": {k: {"regex": "x"} for k in system_metrics.CALL_KINDS}},
            "Extra inputs are not permitted",
            id="unknown-field",
        ),
    ],
)
def test_invalid_config_is_rejected(data, error):
    with pytest.raises(ValidationError, match=error):
        MetricsConfig.model_validate(data)


def test_cli_prints_table_and_json(raw_runs, monkeypatch, capsys, tmp_path):
    config_file = tmp_path / "metrics.toml"
    config_file.write_text(
        '[prices]\n"model-fast" = { input_per_mtok = 1.0, output_per_mtok = 2.0 }\n'
        '[call_kinds.llm]\nrun_types = ["llm"]\n[call_kinds.search]\nnames = ["search"]\n'
        '[call_kinds.fetch]\nnames = ["fetch"]\n',
        encoding="utf-8",
    )
    real_collect = system_metrics.collect

    seen = {}

    def fake_collect(*args, **kwargs):
        seen.update(kwargs)
        return real_collect(*args, **kwargs, client=FakeClient(raw_runs))

    monkeypatch.setattr(system_metrics, "collect", fake_collect)
    args = ["--project", "rp-eval", "--pipeline", "v1", "--root-name", "research"]
    args += ["--config", str(config_file), "--days", "3"]

    assert system_metrics.main(args) == 0
    assert seen["since"] == pytest.approx(
        datetime.now(UTC) - timedelta(days=3), abs=timedelta(minutes=1)
    )
    table = capsys.readouterr().out
    assert "latency p50 (s)" in table and "5.00" in table
    assert "$0.0020" in table

    assert system_metrics.main([*args, "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["runs"] == 1 and data["total_tokens"] == 1500
    assert data["per_run"][0]["report_id"] == "rep-c"
