"""compare.py (T48): the v1 vs v2 report is computed only from the results files.

Cases: per-metric means skip `None` scores, which are counted apart, and deltas are v2 - v1;
topics not done are left out; experiment links are shown, or why they weren't published; edit
shares and chat skip reasons are reported; system metrics show their numbers or why they weren't
collected; a missing results file shows n/a, never a number; the CLI writes the report and
refuses when there are no results at all.
"""

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from compare import build_report, main

NOW = datetime(2026, 12, 1, 9, 30, tzinfo=UTC)


def topic(
    groundedness: float | None, *, edit: dict | None = None, chat: dict | None = None
) -> dict[str, Any]:
    return {
        "done": True,
        "report": {
            "report_id": "r",
            "seconds": 100.0,
            "edit": edit
            or {
                "target_changed": True,
                "others_unchanged": True,
                "labels_stable": True,
                "seconds": 20.0,
            },
        },
        "ingest": {"chunks": 3, "seconds": 2.0},
        "chat": chat or {"skipped": "chat graph not available (RP-41 not merged)"},
        "scores": {
            "report": [
                {"key": "groundedness", "score": groundedness, "comment": None},
                {"key": "readability", "score": 4, "comment": None},
            ],
            "chat": {},
        },
    }


def results(version: str, topics: dict[str, dict], **extra: Any) -> dict[str, Any]:
    return {
        "version": version,
        "verify_enabled": version == "v2",
        "dataset_version": 1,
        "run_tag": f"eval:{version}-20261201T000000Z",
        "started_at": "2026-12-01T00:00:00+00:00",
        "topics": topics,
        "experiments": {},
        "system_metrics": None,
    } | extra


METRICS = {
    "runs": 2,
    "latency_p50_s": 120.0,
    "latency_p95_s": 180.0,
    "mean_tokens_per_run": 50000.0,
    "estimated_cost_usd": 0.5,
    "cost_complete": False,
    "unpriced_models": ["model-x"],
    "mean_calls_per_run": {"llm": 40.0, "search": 6.0, "fetch": 30.0},
    "llm_calls_failed": 1,
}

V1 = results(
    "v1",
    {
        "a": topic(0.5),
        "b": topic(None),  # judge failed: counted apart, not averaged
        "c": {"report": {"report_id": "r"}, "error": "429"},  # not done: left out
    },
    experiments={"skipped": "LangSmith tracing not configured (LANGSMITH_API_KEY unset)"},
    system_metrics={"skipped": "LangSmith tracing not configured (LANGSMITH_API_KEY unset)"},
)
V2 = results(
    "v2",
    {
        "a": topic(0.75, edit={"skipped": "no drafted section to edit"}),
        "b": topic(
            1.0,
            edit={
                "target_changed": True,
                "others_unchanged": False,
                "labels_stable": True,
                "seconds": 30.0,
            },
            chat={"turns": {}},
        ),
    },
    experiments={
        "report": {"name": "researchpilot-v2-report-1", "url": "https://smith.example/e/1"},
        "chat": {"skipped": "no chat turns"},
    },
    system_metrics=METRICS,
)


def row(report: str, name: str) -> list[str]:
    line = next(line for line in report.splitlines() if line.startswith(f"| {name} |"))
    return [cell.strip() for cell in line.strip("|").split("|")][1:]


def test_report_tables_means_deltas_and_none_counts() -> None:
    report = build_report(V1, V2, NOW)

    assert "2026-12-01 09:30 UTC" in report
    assert row(report, "`groundedness`") == ["0.500", "0.875", "+0.375", "1 / 2", "1 / 0"]
    assert row(report, "`readability`") == ["4.000", "4.000", "+0.000", "2 / 2", "0 / 0"]
    assert row(report, "verify step") == ["off", "on"]
    assert row(report, "topics done") == ["2 of 3 started", "2 of 2 started"]
    assert row(report, "report experiment") == [
        "not published: LangSmith tracing not configured (LANGSMITH_API_KEY unset)",
        "[researchpilot-v2-report-1](https://smith.example/e/1)",
    ]
    assert row(report, "chat experiment")[1] == "not published: no chat turns"

    assert row(report, "edits applied") == ["2", "1", "-1"]
    assert row(report, "edits skipped") == ["0", "1", "+1"]
    assert row(report, "other sections byte-identical (share)") == ["1.000", "0.000", "-1.000"]
    assert row(report, "edit time, mean (s)") == ["20.0", "30.0", "+10.0"]
    assert (
        "Topics with chat skipped: v1 2 (chat graph not available (RP-41 not merged)); v2 1 "
        in report
    )
    assert "## Chat quality" in report and "_No scores yet._" in report

    assert row(report, "latency p95 (s)") == ["n/a", "180.0", "n/a"]
    assert "- v1: not collected (LangSmith tracing not configured" in report
    assert "- v2: cost is partial (unpriced: model-x)." in report
    assert row(report, "report step, mean (s)") == ["100.0", "100.0", "+0.0"]


def test_a_missing_results_file_shows_na_not_numbers() -> None:
    report = build_report(V1, None, NOW)
    assert row(report, "`groundedness`") == ["0.500", "n/a", "n/a", "1 / 0", "1 / 0"]
    assert row(report, "edits applied") == ["2", "n/a", "n/a"]
    assert row(report, "topics done") == ["2 of 3 started", "n/a"]
    assert "- v2: not collected (no results)." in report


def test_cli_writes_the_report(tmp_path: Path) -> None:
    v1, v2, out = tmp_path / "v1.json", tmp_path / "v2.json", tmp_path / "report.md"
    v1.write_text(json.dumps(V1), encoding="utf-8")
    v2.write_text(json.dumps(V2), encoding="utf-8")
    assert main(["--v1", str(v1), "--v2", str(v2), "--out", str(out)]) == 0
    assert out.read_text(encoding="utf-8").startswith("# ResearchPilot evaluation: v1 vs v2")

    with pytest.raises(SystemExit, match="no results"):
        main(["--v1", str(tmp_path / "x.json"), "--v2", str(tmp_path / "y.json")])
