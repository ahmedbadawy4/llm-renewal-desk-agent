from __future__ import annotations

from typing import Any, Mapping

from . import schemas

# Outcome of checking one citation against the documents of the request.
CITATION_VERIFIED = "verified"  # the quote is in the cited document
CITATION_UNQUOTED = "unquoted"  # no quote, or one too short to be evidence
CITATION_UNKNOWN_DOCUMENT = "unknown_document"  # doc_id is not one of the supplied documents
CITATION_NOT_FOUND = "not_found"  # the quote is not in the cited document

# A shorter quote could match almost anything, so it does not count as evidence.
MIN_QUOTE_CHARS = 12

SECTION_NAMES = ("renewal_terms", "pricing", "usage", "risk_flags", "negotiation_plan")


def missing_citation_sections(brief: schemas.RenewalBriefSynthesis | schemas.RenewalBrief) -> list[str]:
    sections = {
        "renewal_terms": brief.renewal_terms,
        "pricing": brief.pricing,
        "usage": brief.usage,
        "risk_flags": brief.risk_flags,
        "negotiation_plan": brief.negotiation_plan,
    }
    missing = []
    for name, section in sections.items():
        citations = getattr(section, "citations", [])
        if not citations:
            missing.append(name)
    return missing


def citation_coverage_ratio(brief: schemas.RenewalBriefSynthesis | schemas.RenewalBrief) -> float:
    missing = missing_citation_sections(brief)
    total = 5
    coverage = (total - len(missing)) / total
    return round(coverage, 2)


def fail_closed_section(section_name: str) -> schemas.RenewalTerms | schemas.Pricing | schemas.UsageInsights | schemas.RiskFlags | schemas.NegotiationPlan:
    if section_name == "renewal_terms":
        return schemas.RenewalTerms()
    if section_name == "pricing":
        return schemas.Pricing()
    if section_name == "usage":
        return schemas.UsageInsights()
    if section_name == "risk_flags":
        return schemas.RiskFlags()
    if section_name == "negotiation_plan":
        return schemas.NegotiationPlan()
    raise ValueError(f"Unknown section: {section_name}")


def apply_fail_closed(
    brief: schemas.RenewalBriefSynthesis,
    missing_sections: list[str],
) -> schemas.RenewalBriefSynthesis:
    data = brief.model_dump()
    for name in missing_sections:
        data[name] = fail_closed_section(name).model_dump()
    return schemas.RenewalBriefSynthesis.model_validate(data, strict=True)


def validate_brief(brief: schemas.RenewalBrief) -> bool:
    return not missing_citation_sections(brief)


def normalize_text(text: str) -> str:
    """Collapse whitespace and case so a quote survives the line breaks of a PDF."""
    return " ".join(text.split()).casefold()


def citation_status(citation: schemas.Citation, documents: Mapping[str, str]) -> str:
    """Check one citation: is its quote in the document it names?"""
    document = documents.get(citation.doc_id)
    if document is None:
        return CITATION_UNKNOWN_DOCUMENT
    quote = normalize_text(citation.quote or "")
    if len(quote) < MIN_QUOTE_CHARS:
        return CITATION_UNQUOTED
    if quote in normalize_text(document):
        return CITATION_VERIFIED
    return CITATION_NOT_FOUND


def _sections(brief: schemas.RenewalBriefSynthesis | schemas.RenewalBrief) -> dict[str, Any]:
    return {name: getattr(brief, name) for name in SECTION_NAMES}


def section_is_empty(section: Any) -> bool:
    """True when the section claims nothing: every value is unset and no list has entries."""
    for field, value in section:
        if field == "citations":
            continue
        if value not in (None, [], ""):
            return False
    return True


def section_citation_statuses(
    brief: schemas.RenewalBriefSynthesis | schemas.RenewalBrief,
    documents: Mapping[str, str],
) -> dict[str, list[str]]:
    """The status of every citation, per section."""
    return {
        name: [citation_status(c, documents) for c in section.citations]
        for name, section in _sections(brief).items()
    }


def unverified_sections(
    brief: schemas.RenewalBriefSynthesis | schemas.RenewalBrief,
    documents: Mapping[str, str],
) -> list[str]:
    """Sections that claim something but have no citation whose quote is in the document."""
    statuses = section_citation_statuses(brief, documents)
    return [
        name
        for name, section in _sections(brief).items()
        if not section_is_empty(section) and CITATION_VERIFIED not in statuses[name]
    ]


def citation_verified_ratio(
    brief: schemas.RenewalBriefSynthesis | schemas.RenewalBrief,
    documents: Mapping[str, str],
) -> float:
    """Share of the five sections with at least one verified citation."""
    statuses = section_citation_statuses(brief, documents)
    verified = sum(1 for found in statuses.values() if CITATION_VERIFIED in found)
    return round(verified / len(SECTION_NAMES), 2)


def verify_and_prune(
    brief: schemas.RenewalBriefSynthesis,
    documents: Mapping[str, str],
) -> tuple[schemas.RenewalBriefSynthesis, list[str]]:
    """Keep verified citations only, and blank a section that has none left.

    A citation whose quote is missing from its document is dropped. A section that
    claims something and has no verified citation after that is replaced by an empty
    section (fail closed). Returns the checked brief and the names of the blanked sections.
    """
    data = brief.model_dump()
    blanked: list[str] = []
    for name, section in _sections(brief).items():
        kept = [c for c in section.citations if citation_status(c, documents) == CITATION_VERIFIED]
        if kept:
            data[name]["citations"] = [c.model_dump() for c in kept]
        elif not section_is_empty(section):
            data[name] = fail_closed_section(name).model_dump()
            blanked.append(name)
        else:
            data[name]["citations"] = []
    return schemas.RenewalBriefSynthesis.model_validate(data, strict=True), blanked
