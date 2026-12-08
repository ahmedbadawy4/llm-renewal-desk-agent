import filecmp
import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def _load(name: str, relative: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / relative)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module  # dataclasses look the module up by name
    spec.loader.exec_module(module)
    return module


corpus_eval = _load("corpus_eval", "eval/corpus_eval.py")
generate = _load("corpus_generate", "eval/corpus/generate.py")


def _same_tree(left: Path, right: Path) -> bool:
    comparison = filecmp.dircmp(left, right)
    if comparison.left_only or comparison.right_only or comparison.diff_files or comparison.funny_files:
        return False
    return all(_same_tree(left / sub, right / sub) for sub in comparison.common_dirs)


def test_committed_corpus_matches_the_generator(tmp_path):
    out = tmp_path / "cases"
    generate.generate(out)
    assert _same_tree(out, generate.CASES_DIR), "run: python eval/corpus/generate.py"


def test_every_expected_value_has_its_evidence_in_the_documents():
    # The generator asserts this while writing; this keeps the committed files honest too.
    from src.app.agent import validators

    for case in corpus_eval.load_cases(generate.CASES_DIR):
        texts = {
            "contract": (case["dir"] / "contract.txt").read_text(),
            "invoices": (case["dir"] / "invoices.csv").read_text() if (case["dir"] / "invoices.csv").exists() else "",
            "usage": (case["dir"] / "usage.csv").read_text() if (case["dir"] / "usage.csv").exists() else "",
        }
        for key, item in case["fields"].items():
            for evidence in item["evidence"]:
                assert validators.normalize_text(evidence["text"]) in validators.normalize_text(texts[evidence["doc"]]), (
                    case["case_id"],
                    key,
                )


@pytest.mark.parametrize(
    "expected, actual, outcome",
    [
        ("2024-01-01", None, "abstained"),
        ("2024-01-01", "2024-01-01", "correct"),
        (None, None, "correct"),
        (None, 5.0, "wrong"),
        (90, 30, "wrong"),
        (2.0, 2, "correct"),
        (2.0, 2.004, "correct"),
        (2.0, 2.5, "wrong"),
        (False, False, "correct"),
        (False, True, "wrong"),
        (True, None, "abstained"),
        ("present", "missing", "wrong"),
    ],
)
def test_classify(expected, actual, outcome):
    assert corpus_eval.classify(expected, actual) == outcome


def test_scoring_a_case_leaves_no_unverified_citation():
    from src.app.core.config import Settings

    case = next(c for c in corpus_eval.load_cases(generate.CASES_DIR) if c["case_id"] == "std_01_baseline")
    result = corpus_eval.run_case(case, Settings(llm_provider="mock"))
    assert result["error"] is None
    assert result["citation_invariant_violations"] == 0
    assert result["fields"]["pricing.annual_spend_usd"]["outcome"] == "correct"
    assert result["fields"]["pricing.annual_spend_usd"]["supported"] is True


def test_scorecard_file_is_current():
    from src.app.core.config import Settings

    settings = Settings(llm_provider="mock")
    results = [corpus_eval.run_case(case, settings) for case in corpus_eval.load_cases(generate.CASES_DIR)]
    summary = corpus_eval.summarize(results)
    splits = corpus_eval.summarize_splits(results)
    scorecard = corpus_eval.render_markdown(summary, splits, "mock", settings.ollama_model)
    committed = (ROOT / "docs" / "eval-results.md").read_text()
    assert scorecard == committed, "run: python eval/corpus_eval.py --write-md docs/eval-results.md"
