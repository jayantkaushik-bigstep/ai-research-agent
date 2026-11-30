"""Compare the v1 and v2 eval results (T48) and write docs/eval_report.md.

    uv run python compare.py                       # results/v1.json + results/v2.json
    uv run python compare.py --v1 a.json --v2 b.json --out /tmp/report.md

Reads the results files written by run_eval.py; nothing is computed that isn't in them. v1 runs
the pipeline with the verify step off, v2 with it on; every delta is v2 - v1. Means are over the
scores that exist: a `None` score (judge failed, or the metric doesn't apply) is counted in its
own column, never averaged in as 0 or 1. A missing results file shows as "n/a".
"""

import argparse
import json
import sys
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path
from statistics import mean
from typing import Any

from run_eval import RESULTS_DIR

OUT_FILE = Path(__file__).resolve().parents[1] / "docs" / "eval_report.md"
NA = "n/a"

Results = dict[str, Any] | None


# ---------------------------------------------------------------- extraction


def _done(data: Results) -> list[dict[str, Any]]:
    return [t for t in (data or {}).get("topics", {}).values() if t.get("done")]


def report_scores(data: Results) -> dict[str, list[float | None]]:
    """Feedback key -> one score per done report (None kept)."""
    out: dict[str, list[float | None]] = {}
    for t in _done(data):
        for r in t["scores"]["report"]:
            out.setdefault(r["key"], []).append(r["score"])
    return out


def chat_scores(data: Results) -> dict[str, list[float | None]]:
    """Feedback key -> one score per scored chat turn (None kept)."""
    out: dict[str, list[float | None]] = {}
    for t in _done(data):
        for results in t["scores"]["chat"].values():
            for r in results:
                out.setdefault(r["key"], []).append(r["score"])
    return out


def edits(data: Results) -> list[dict[str, Any]]:
    return [t["report"]["edit"] for t in _done(data)]


def _mean(values: Iterable[float | None]) -> float | None:
    xs = [v for v in values if v is not None]
    return mean(xs) if xs else None


def _share(flags: list[bool]) -> float | None:
    return sum(flags) / len(flags) if flags else None


# ---------------------------------------------------------------- formatting


def fmt(value: float | None, digits: int = 3) -> str:
    return NA if value is None else f"{value:.{digits}f}"


def delta(a: float | None, b: float | None, digits: int = 3) -> str:
    return NA if a is None or b is None else f"{b - a:+.{digits}f}"


def _table(header: list[str], rows: list[list[str]]) -> str:
    lines = ["| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
    lines += ["| " + " | ".join(row) + " |" for row in rows]
    return "\n".join(lines)


def _score_table(v1: dict[str, list], v2: dict[str, list]) -> str:
    keys = list(dict.fromkeys([*v1, *v2]))
    if not keys:
        return "_No scores yet._"
    rows = []
    for key in keys:
        a, b = v1.get(key, []), v2.get(key, [])
        ma, mb = _mean(a), _mean(b)
        rows.append(
            [
                f"`{key}`",
                fmt(ma),
                fmt(mb),
                delta(ma, mb),
                f"{sum(x is not None for x in a)} / {sum(x is not None for x in b)}",
                f"{a.count(None)} / {b.count(None)}",
            ]
        )
    header = ["metric", "v1", "v2", "delta", "scored (v1 / v2)", "None (v1 / v2)"]
    return _table(header, rows)


def _experiment(data: Results, kind: str) -> str:
    if data is None:
        return NA
    exp = data.get("experiments", {})
    entry = exp.get(kind)
    if entry and entry.get("url"):
        return f"[{entry['name']}]({entry['url']})"
    reason = (entry or {}).get("skipped") or exp.get("skipped") or exp.get("error")
    return f"not published: {reason}" if reason else "not published"


def _runs_table(v1: Results, v2: Results) -> str:
    def row(name: str, f) -> list[str]:
        return [name] + [NA if d is None else f(d) for d in (v1, v2)]

    return _table(
        ["", "v1", "v2"],
        [
            row("verify step", lambda d: "on" if d["verify_enabled"] else "off"),
            row("dataset version", lambda d: str(d["dataset_version"])),
            row("topics done", lambda d: f"{len(_done(d))} of {len(d['topics'])} started"),
            row("run tag", lambda d: f"`{d['run_tag']}`"),
            row("started", lambda d: d["started_at"]),
            row("report experiment", lambda d: _experiment(d, "report")),
            row("chat experiment", lambda d: _experiment(d, "chat")),
        ],
    )


def _edit_table(v1: Results, v2: Results) -> str:
    def stats(data: Results) -> dict[str, float | None]:
        applied = [e for e in edits(data) if "skipped" not in e]
        return {
            "edits applied": len(applied) if data else None,
            "edits skipped": len(edits(data)) - len(applied) if data else None,
            "target section changed (share)": _share([e["target_changed"] for e in applied]),
            "other sections byte-identical (share)": _share(
                [e["others_unchanged"] for e in applied]
            ),
            "source labels stable (share)": _share([e["labels_stable"] for e in applied]),
            "edit time, mean (s)": _mean(e["seconds"] for e in applied),
        }

    a, b = stats(v1), stats(v2)
    rows = []
    for name in a:
        digits = 0 if name.startswith("edits") else 1 if "(s)" in name else 3
        rows.append(
            [name, fmt(a[name], digits), fmt(b[name], digits), delta(a[name], b[name], digits)]
        )
    return _table(["", "v1", "v2", "delta"], rows)


def _chat_skips(data: Results) -> str:
    if data is None:
        return NA
    reasons = [t["chat"]["skipped"] for t in _done(data) if "skipped" in t.get("chat", {})]
    if not reasons:
        return "0"
    return f"{len(reasons)} ({'; '.join(sorted(set(reasons)))})"


_SYSTEM_ROWS = [
    ("reports measured", lambda m: m["runs"], 0),
    ("latency p50 (s)", lambda m: m["latency_p50_s"], 1),
    ("latency p95 (s)", lambda m: m["latency_p95_s"], 1),
    ("tokens per report, mean", lambda m: m["mean_tokens_per_run"], 0),
    ("estimated cost (USD)", lambda m: m["estimated_cost_usd"], 4),
    ("LLM calls per report", lambda m: m["mean_calls_per_run"]["llm"], 1),
    ("search calls per report", lambda m: m["mean_calls_per_run"]["search"], 1),
    ("fetch calls per report", lambda m: m["mean_calls_per_run"]["fetch"], 1),
    ("LLM calls failed", lambda m: m["llm_calls_failed"], 0),
]


def _metrics(data: Results) -> dict[str, Any] | None:
    m = (data or {}).get("system_metrics")
    return m if m and "runs" in m else None


def _system_table(v1: Results, v2: Results) -> str:
    ma, mb = _metrics(v1), _metrics(v2)
    rows = []
    for name, get, digits in _SYSTEM_ROWS:
        a = get(ma) if ma else None
        b = get(mb) if mb else None
        rows.append([name, fmt(a, digits), fmt(b, digits), delta(a, b, digits)])
    notes = []
    for version, data, m in (("v1", v1, ma), ("v2", v2, mb)):
        if m is None:
            raw = (data or {}).get("system_metrics") or {}
            reason = raw.get("skipped") or raw.get("error") or "no results"
            notes.append(f"- {version}: not collected ({reason}).")
        elif not m["cost_complete"]:
            notes.append(
                f"- {version}: cost is partial (unpriced: {', '.join(m['unpriced_models'])})."
            )
    table = _table(["", "v1", "v2", "delta"], rows)
    return table + ("\n\n" + "\n".join(notes) if notes else "")


def _wall_clock_table(v1: Results, v2: Results) -> str:
    def stat(data: Results, step: str) -> float | None:
        return _mean(t[step]["seconds"] for t in _done(data))

    rows = []
    for name, step in (("report step, mean (s)", "report"), ("ingest step, mean (s)", "ingest")):
        a, b = stat(v1, step), stat(v2, step)
        rows.append([name, fmt(a, 1), fmt(b, 1), delta(a, b, 1)])
    return _table(["", "v1", "v2", "delta"], rows)


def build_report(v1: Results, v2: Results, generated_at: datetime) -> str:
    return "\n".join(
        [
            "# ResearchPilot evaluation: v1 vs v2",
            "",
            (
                f"Generated by `eval/compare.py` on {generated_at.strftime('%Y-%m-%d %H:%M UTC')} "
                "from `eval/results/v1.json` and `v2.json`; don't edit by hand. v1 runs the research "
                "pipeline with the verify step off, v2 with it on. Delta is v2 - v1. Means are over "
                "the scores that exist; `None` (judge failed, or the metric doesn't apply) is "
                "counted apart, never as 0 or 1."
            ),
            "",
            "## Runs",
            "",
            _runs_table(v1, v2),
            "",
            "## Report quality (one score per report)",
            "",
            _score_table(report_scores(v1), report_scores(v2)),
            "",
            "## Section edit (one scripted edit per report)",
            "",
            (
                "Whether the edit changed its section and left every other section and source "
                "label as it was (Contract 2)."
            ),
            "",
            _edit_table(v1, v2),
            "",
            "## Chat quality (one score per question)",
            "",
            f"Topics with chat skipped: v1 {_chat_skips(v1)}; v2 {_chat_skips(v2)}.",
            "",
            _score_table(chat_scores(v1), chat_scores(v2)),
            "",
            "## System metrics (LangSmith, research graph)",
            "",
            _system_table(v1, v2),
            "",
            "## Wall-clock time (runner, includes rate-limit waits)",
            "",
            _wall_clock_table(v1, v2),
            "",
        ]
    )


def _read(path: Path) -> Results:
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--v1", type=Path, default=RESULTS_DIR / "v1.json")
    parser.add_argument("--v2", type=Path, default=RESULTS_DIR / "v2.json")
    parser.add_argument("--out", type=Path, default=OUT_FILE)
    args = parser.parse_args(argv)
    v1, v2 = _read(args.v1), _read(args.v2)
    if v1 is None and v2 is None:
        raise SystemExit(f"no results: neither {args.v1} nor {args.v2} exists")
    args.out.write_text(build_report(v1, v2, datetime.now(UTC)), encoding="utf-8")
    print(f"wrote {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
