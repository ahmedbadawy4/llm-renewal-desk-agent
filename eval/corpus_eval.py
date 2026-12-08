#!/usr/bin/env python3
"""Score the brief generator on the synthetic corpus in `eval/corpus/cases`.

For every case the generator runs on the contract, invoices and usage files and the
brief is compared with `expected.json`. Each expected field ends in one of three ways:

    correct     the brief states the expected value
    wrong       the brief states another value, or a value where the contract says nothing
    abstained   the brief leaves the field empty although the contract states a value

Cases are in two splits. `dev` cases were used while the extraction code was written and
fixed. `heldout` cases were written afterwards with wording the code was not shaped against;
their score is the one that says how the code does on text it has not been fitted to.

A fourth check covers citations. A field counts as `supported` when a citation of its
section quotes text that is in the cited document and overlaps the sentence or row that
states the value (the `evidence` of the expected field).

Usage:
    PYTHONPATH=. LLM_PROVIDER=mock python eval/corpus_eval.py
    PYTHONPATH=. LLM_PROVIDER=mock python eval/corpus_eval.py --check
    PYTHONPATH=. LLM_PROVIDER=mock python eval/corpus_eval.py --write-baseline --write-md docs/eval-results.md

`--check` fails when a score falls below `eval/corpus/baseline.json`, so a change cannot
make the numbers worse without someone noticing.
"""
from __future__ import annotations

import argparse
import json
import pathlib
import sys
from collections import defaultdict
from datetime import date
from typing import Any, Dict, List, Optional

from src.app.agent import runner, validators
from src.app.core.config import Settings

CORPUS_DIR = pathlib.Path("eval/corpus/cases")
BASELINE_PATH = pathlib.Path("eval/corpus/baseline.json")
REPORT_PATH = pathlib.Path(".reports/corpus-scorecard.json")
FLOAT_TOLERANCE = 0.01
MIN_OVERLAP_CHARS = 12
# A score may move by this much without failing --check (rounding in the baseline).
CHECK_SLACK = 0.005

CORRECT, WRONG, ABSTAINED = "correct", "wrong", "abstained"


def load_cases(corpus_dir: pathlib.Path) -> List[Dict[str, Any]]:
    cases = []
    for expected_path in sorted(corpus_dir.glob("*/*/expected.json")):
        expected = json.loads(expected_path.read_text(encoding="utf-8"))
        expected["dir"] = expected_path.parent
        cases.append(expected)
    return cases


def _values_equal(expected: Any, actual: Any) -> bool:
    if isinstance(actual, date):
        actual = actual.isoformat()
    if isinstance(expected, bool) or isinstance(actual, bool):
        return expected is actual
    if isinstance(expected, (int, float)) and isinstance(actual, (int, float)):
        return abs(float(expected) - float(actual)) <= FLOAT_TOLERANCE
    return bool(expected == actual)


def classify(expected: Any, actual: Any) -> str:
    if expected is None:
        return CORRECT if actual is None else WRONG
    if actual is None:
        return ABSTAINED
    return CORRECT if _values_equal(expected, actual) else WRONG


def _overlaps(quote: str, evidence: str) -> bool:
    q, e = validators.normalize_text(quote), validators.normalize_text(evidence)
    if len(q) < MIN_OVERLAP_CHARS or len(e) < MIN_OVERLAP_CHARS:
        return False
    return q in e or e in q


def run_case(case: Dict[str, Any], settings: Settings) -> Dict[str, Any]:
    case_dir: pathlib.Path = case["dir"]
    paths = {
        "contract": case_dir / "contract.txt",
        "invoices": case_dir / "invoices.csv",
        "usage": case_dir / "usage.csv",
    }
    inputs = runner.InputPaths(
        contract_path=paths["contract"],
        invoices_path=paths["invoices"] if paths["invoices"].exists() else None,
        usage_path=paths["usage"] if paths["usage"].exists() else None,
    )
    documents = {str(path): runner._read_text(path) for path in paths.values() if path.exists()}
    doc_ids = {name: str(path) for name, path in paths.items()}

    result: Dict[str, Any] = {
        "case_id": case["case_id"],
        "split": case["split"],
        "tags": case["tags"],
        "fields": {},
        "error": None,
    }
    brief: Optional[Any] = None
    try:
        brief = runner.generate_brief(case["vendor_id"], refresh=True, settings=settings, inputs=inputs)
    except Exception as exc:  # a failed run scores as all fields abstained
        result["error"] = f"{type(exc).__name__}: {exc}"

    invariant_violations = 0
    if brief is not None:
        statuses = validators.section_citation_statuses(brief, documents)
        invariant_violations = sum(
            1 for found in statuses.values() for status in found if status != validators.CITATION_VERIFIED
        )
        result["verified_ratio"] = validators.citation_verified_ratio(brief, documents)
    result["citation_invariant_violations"] = invariant_violations

    for key, item in case["fields"].items():
        section_name, field_name = key.split(".")
        actual = getattr(getattr(brief, section_name), field_name) if brief is not None else None
        outcome = classify(item["value"], actual)
        supported = None
        if item["evidence"]:
            citations = getattr(brief, section_name).citations if brief is not None else []
            supported = any(
                validators.citation_status(c, documents) == validators.CITATION_VERIFIED
                and any(c.doc_id == doc_ids[ev["doc"]] and _overlaps(c.quote or "", ev["text"]) for ev in item["evidence"])
                for c in citations
            )
        result["fields"][key] = {
            "expected": item["value"],
            "actual": actual.isoformat() if isinstance(actual, date) else actual,
            "outcome": outcome,
            "supported": supported,
        }
    return result


def _rate(part: int, whole: int) -> float:
    return round(part / whole, 4) if whole else 0.0


def summarize(results: List[Dict[str, Any]]) -> Dict[str, Any]:
    fields = [f for r in results for f in r["fields"].values()]
    with_evidence = [f for f in fields if f["supported"] is not None]
    correct = [f for f in fields if f["outcome"] == CORRECT]
    summary: Dict[str, Any] = {
        "cases": len(results),
        "fields": len(fields),
        "field_accuracy": _rate(len(correct), len(fields)),
        "wrong_rate": _rate(sum(1 for f in fields if f["outcome"] == WRONG), len(fields)),
        "abstain_rate": _rate(sum(1 for f in fields if f["outcome"] == ABSTAINED), len(fields)),
        "citation_supported_rate": _rate(sum(1 for f in with_evidence if f["supported"]), len(with_evidence)),
        "correct_and_supported_rate": _rate(
            sum(1 for f in correct if f["supported"] is not False), len(correct)
        ),
        "citation_invariant_violations": sum(r["citation_invariant_violations"] for r in results),
        "cases_with_error": sum(1 for r in results if r["error"]),
        "cases_all_correct": sum(1 for r in results if all(f["outcome"] == CORRECT for f in r["fields"].values())),
    }

    per_field: Dict[str, Dict[str, int]] = defaultdict(lambda: {CORRECT: 0, WRONG: 0, ABSTAINED: 0, "supported": 0, "with_evidence": 0})
    per_tag: Dict[str, Dict[str, int]] = defaultdict(lambda: {"correct": 0, "total": 0})
    for r in results:
        for key, f in r["fields"].items():
            per_field[key][f["outcome"]] += 1
            if f["supported"] is not None:
                per_field[key]["with_evidence"] += 1
                per_field[key]["supported"] += 1 if f["supported"] else 0
            for tag in r["tags"]:
                per_tag[tag]["total"] += 1
                per_tag[tag]["correct"] += 1 if f["outcome"] == CORRECT else 0
    summary["per_field"] = {k: dict(v) for k, v in sorted(per_field.items())}
    summary["per_tag"] = {k: dict(v) for k, v in sorted(per_tag.items())}
    return summary


def summarize_splits(results: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    splits = sorted({r["split"] for r in results})
    return {name: summarize([r for r in results if r["split"] == name]) for name in splits}


def failures(results: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    rows = []
    for r in results:
        for key, f in r["fields"].items():
            if f["outcome"] != CORRECT:
                rows.append({"case_id": r["case_id"], "split": r["split"], "field": key, **f})
    return rows


def pct(value: float) -> str:
    return f"{value * 100:.1f}%"


def render_markdown(
    summary: Dict[str, Any], splits: Dict[str, Dict[str, Any]], provider: str, model: str
) -> str:
    out: List[str] = []
    out.append(f"Provider `{provider}`" + (f", model `{model}`" if provider == "ollama" else " (no model call: the brief is built from the extracted facts)"))
    out.append("")
    names = list(splits)
    out.append("| Measure | " + " | ".join(names) + " | All |")
    out.append("| --- | " + " | ".join("---" for _ in names) + " | --- |")
    rows = [
        ("Cases", lambda s: str(s["cases"])),
        ("Fields scored", lambda s: str(s["fields"])),
        ("Field accuracy", lambda s: pct(s["field_accuracy"])),
        ("Wrong value", lambda s: pct(s["wrong_rate"])),
        ("Left empty although the contract states it", lambda s: pct(s["abstain_rate"])),
        ("Fields with a citation quoting the right text", lambda s: pct(s["citation_supported_rate"])),
        ("Cases with every field correct", lambda s: f"{s['cases_all_correct']} of {s['cases']}"),
    ]
    for label, render in rows:
        out.append(f"| {label} | " + " | ".join(render(splits[n]) for n in names) + f" | {render(summary)} |")
    out.append("")
    out.append("| Field | " + " | ".join(f"{n} correct" for n in names) + " |")
    out.append("| --- | " + " | ".join("---" for _ in names) + " |")
    for key in summary["per_field"]:
        cells = []
        for n in names:
            f = splits[n]["per_field"][key]
            total = f[CORRECT] + f[WRONG] + f[ABSTAINED]
            cells.append(f"{f[CORRECT]} of {total}")
        out.append(f"| `{key}` | " + " | ".join(cells) + " |")
    out.append("")
    out.append("| Case type | Correct fields |")
    out.append("| --- | --- |")
    for tag, f in summary["per_tag"].items():
        out.append(f"| {tag} | {f['correct']} of {f['total']} ({pct(_rate(f['correct'], f['total']))}) |")
    return "\n".join(out) + "\n"


def render_failures(rows: List[Dict[str, Any]]) -> str:
    lines = ["| Split | Case | Field | Expected | Got | Result |", "| --- | --- | --- | --- | --- | --- |"]
    for row in rows:
        lines.append(
            f"| {row['split']} | `{row['case_id']}` | `{row['field']}` | {json.dumps(row['expected'])} | "
            f"{json.dumps(row['actual'])} | {row['outcome']} |"
        )
    return "\n".join(lines) + "\n"


def check_against_baseline(summary: Dict[str, Any], splits: Dict[str, Dict[str, Any]], provider: str) -> List[str]:
    if not BASELINE_PATH.exists():
        return [f"no baseline at {BASELINE_PATH}; create it with --write-baseline"]
    baseline = json.loads(BASELINE_PATH.read_text(encoding="utf-8"))
    if baseline.get("provider") != provider:
        return [f"the baseline was recorded with provider {baseline.get('provider')!r}, this run used {provider!r}"]
    problems = []
    for name, recorded in baseline["splits"].items():
        current = splits.get(name)
        if current is None:
            problems.append(f"split {name!r} is in the baseline but has no cases")
            continue
        for key in ("field_accuracy", "citation_supported_rate"):
            if current[key] < recorded[key] - CHECK_SLACK:
                problems.append(f"{name}: {key} fell from {recorded[key]} to {current[key]}")
        if current["wrong_rate"] > recorded["wrong_rate"] + CHECK_SLACK:
            problems.append(f"{name}: wrong_rate rose from {recorded['wrong_rate']} to {current['wrong_rate']}")
    if summary["citation_invariant_violations"]:
        problems.append(f"{summary['citation_invariant_violations']} citations in a brief are not verified")
    if summary["cases_with_error"]:
        problems.append(f"{summary['cases_with_error']} cases ended in an error")
    return problems


def _no_trace_storage() -> None:
    # Traces go to PostgreSQL. The scorer needs no database, and waiting for one to
    # answer would add the connection timeout to every case.
    runner.core_debug.record_trace = lambda *args, **kwargs: None  # type: ignore[assignment]


def main() -> int:
    parser = argparse.ArgumentParser(description="Score the brief generator on the synthetic corpus")
    parser.add_argument("--corpus", type=pathlib.Path, default=CORPUS_DIR)
    parser.add_argument("--check", action="store_true", help="fail when a score is below the baseline")
    parser.add_argument("--write-baseline", action="store_true", help="save this run as the baseline")
    parser.add_argument("--write-md", type=pathlib.Path, help="write the scorecard as a Markdown file")
    parser.add_argument("--list-failures", action="store_true", help="print every field that is not correct")
    args = parser.parse_args()

    _no_trace_storage()
    settings = Settings()
    provider = settings.llm_provider.strip().lower()
    cases = load_cases(args.corpus)
    if not cases:
        print(f"no cases found in {args.corpus}", file=sys.stderr)
        return 2

    results = [run_case(case, settings) for case in cases]
    summary = summarize(results)
    splits = summarize_splits(results)
    summary["provider"] = provider
    summary["model"] = settings.ollama_model if provider == "ollama" else None

    REPORT_PATH.parent.mkdir(exist_ok=True)
    REPORT_PATH.write_text(
        json.dumps({"summary": summary, "splits": splits, "results": results}, indent=2, default=str), encoding="utf-8"
    )

    scorecard = render_markdown(summary, splits, provider, settings.ollama_model)
    print(scorecard)
    if args.list_failures:
        print(render_failures(failures(results)))
    for r in results:
        if r["error"]:
            print(f"ERROR {r['case_id']}: {r['error']}")

    if args.write_md:
        args.write_md.write_text(scorecard, encoding="utf-8")
    if args.write_baseline:
        baseline = {
            "provider": provider,
            "splits": {
                name: {
                    "cases": split["cases"],
                    "fields": split["fields"],
                    "field_accuracy": split["field_accuracy"],
                    "wrong_rate": split["wrong_rate"],
                    "abstain_rate": split["abstain_rate"],
                    "citation_supported_rate": split["citation_supported_rate"],
                }
                for name, split in splits.items()
            },
        }
        BASELINE_PATH.write_text(json.dumps(baseline, indent=2) + "\n", encoding="utf-8")
        print(f"Wrote baseline to {BASELINE_PATH}")
    if args.check:
        problems = check_against_baseline(summary, splits, provider)
        for problem in problems:
            print(f"FAIL: {problem}", file=sys.stderr)
        return 1 if problems else 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
