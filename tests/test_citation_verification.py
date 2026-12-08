import json
from pathlib import Path

from src.app.agent import runner, schemas, validators
from src.app.core.config import Settings

CONTRACT = (
    "1. RENEWAL\nThis Agreement will auto-renew for successive one-year terms unless either party\n"
    "gives written notice of non-renewal at least 90 days before the end of the term.\n"
)
DOCS = {"contract.txt": CONTRACT, "usage.csv": "month,vendor_id,allocated_seats,active_seats\n2024-10,v,500,475\n"}


def _citation(**kwargs):
    return schemas.Citation(doc_id=kwargs.pop("doc_id", "contract.txt"), **kwargs)


def test_quote_found_across_line_breaks_and_case():
    quote = "will AUTO-RENEW for successive one-year terms unless either party gives written notice"
    assert validators.citation_status(_citation(quote=quote), DOCS) == validators.CITATION_VERIFIED


def test_quote_not_in_document_is_not_found():
    quote = "This Agreement renews for five years at a fixed price."
    assert validators.citation_status(_citation(quote=quote), DOCS) == validators.CITATION_NOT_FOUND


def test_missing_or_short_quote_is_unquoted():
    assert validators.citation_status(_citation(), DOCS) == validators.CITATION_UNQUOTED
    assert validators.citation_status(_citation(quote="90 days"), DOCS) == validators.CITATION_UNQUOTED


def test_unknown_document():
    quote = "gives written notice of non-renewal"
    assert (
        validators.citation_status(_citation(doc_id="other.txt", quote=quote), DOCS)
        == validators.CITATION_UNKNOWN_DOCUMENT
    )


def test_quote_from_the_wrong_document_is_not_found():
    quote = "gives written notice of non-renewal"
    assert validators.citation_status(_citation(doc_id="usage.csv", quote=quote), DOCS) == validators.CITATION_NOT_FOUND


def _synthesis(**sections):
    return schemas.RenewalBriefSynthesis(
        renewal_terms=sections.get("renewal_terms", schemas.RenewalTerms()),
        pricing=sections.get("pricing", schemas.Pricing()),
        usage=sections.get("usage", schemas.UsageInsights()),
        risk_flags=sections.get("risk_flags", schemas.RiskFlags()),
        negotiation_plan=sections.get("negotiation_plan", schemas.NegotiationPlan()),
    )


def test_verify_and_prune_drops_bad_citations_and_blanks_unsupported_sections():
    good = _citation(span="TERM", quote="gives written notice of non-renewal at least 90 days")
    bad = _citation(span="TERM", quote="the fee rises by forty percent every single year")
    synthesis = _synthesis(
        renewal_terms=schemas.RenewalTerms(notice_window_days=90, citations=[good, bad]),
        pricing=schemas.Pricing(annual_spend_usd=1.0, citations=[bad]),
        usage=schemas.UsageInsights(),  # claims nothing, so nothing to blank
    )
    checked, blanked = validators.verify_and_prune(synthesis, DOCS)

    assert blanked == ["pricing"]
    assert checked.renewal_terms.notice_window_days == 90
    assert checked.renewal_terms.citations == [good]
    assert checked.pricing == schemas.Pricing()
    assert validators.citation_verified_ratio(checked, DOCS) == 0.2


def test_unquoted_citation_does_not_support_a_claim():
    synthesis = _synthesis(
        renewal_terms=schemas.RenewalTerms(notice_window_days=90, citations=[_citation(span="TERM")])
    )
    assert validators.unverified_sections(synthesis, DOCS) == ["renewal_terms"]


def test_brief_from_the_example_files_cites_only_text_that_is_in_the_documents():
    paths = runner.InputPaths(
        contract_path=Path("examples/sample_contract.txt"),
        invoices_path=Path("examples/invoices.csv"),
        usage_path=Path("examples/usage.csv"),
    )
    brief = runner.generate_brief("vendor_cites", refresh=True, settings=Settings(llm_provider="mock"), inputs=paths)
    documents = {str(p): runner._read_text(p) for p in (paths.contract_path, paths.invoices_path, paths.usage_path)}

    statuses = validators.section_citation_statuses(brief, documents)
    assert all(s == validators.CITATION_VERIFIED for found in statuses.values() for s in found)
    assert validators.citation_verified_ratio(brief, documents) == 1.0
    assert "auto-renew" in (brief.renewal_terms.citations[1].quote or "")


def _fake_model(synthesis_json: dict):
    def call(settings, messages, estimated_tokens=0, complexity="medium"):
        user = messages[-1]["content"]
        if "renewal outreach email" in user:
            return {"message": {"content": json.dumps({"subject": "Renewal", "body": "Hello"})}}
        return {"message": {"content": json.dumps(synthesis_json)}}

    return call


def test_model_answer_with_an_invented_quote_is_blanked(monkeypatch):
    contract = Path("examples/sample_contract.txt")
    doc = str(contract)
    synthesis_json = {
        "renewal_terms": {
            "notice_window_days": 90,
            "auto_renew": True,
            "citations": [{"doc_id": doc, "span": "TERM", "quote": "at least 90 days prior to the expiration date"}],
        },
        "pricing": {
            "annual_spend_usd": 999999.0,
            "citations": [{"doc_id": doc, "span": "PRICING", "quote": "The annual license fee is $999,999."}],
        },
        "usage": {},
        "risk_flags": {},
        "negotiation_plan": {},
    }
    monkeypatch.setattr(runner, "_call_llm", _fake_model(synthesis_json))
    brief = runner.generate_brief(
        "vendor_llm",
        refresh=True,
        settings=Settings(llm_provider="ollama", daily_budget_usd=0),
        inputs=runner.InputPaths(contract_path=contract),
    )

    assert brief.renewal_terms.notice_window_days == 90
    assert brief.pricing.annual_spend_usd is None  # the quoted fee is not in the contract
    assert brief.pricing.citations == []
