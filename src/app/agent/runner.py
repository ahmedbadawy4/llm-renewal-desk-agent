from __future__ import annotations

import csv
import io
import json
import logging
import re
import uuid
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from statistics import mean
from threading import Lock
from typing import Any, Dict, Optional

from opentelemetry import trace

from . import schemas
from .exceptions import InjectionDetectedError
from .safety import contains_prompt_injection
from . import validators
from ..core import cache as core_cache
from ..core import debug as core_debug
from ..core import encryption as core_encryption
from ..core import metrics as core_metrics
from ..core.config import Settings
from ..llm.router import ModelRouter
from ..storage import object_store
from ..storage import pdf_parser

DATE_FORMATS = ("%Y-%m-%d", "%b %d %Y", "%B %d %Y", "%d %b %Y", "%d %B %Y")
ContractFields = Dict[str, Any]
COST_PER_1K_TOKENS_USD = 0.0001


class _BudgetTracker:
    def __init__(self) -> None:
        self._lock = Lock()
        self._date = date.today()
        self._spent_usd = 0.0

    def _reset_if_new_day(self) -> None:
        today = date.today()
        if today != self._date:
            self._date = today
            self._spent_usd = 0.0

    def can_spend(self, amount_usd: float, daily_budget_usd: float) -> bool:
        if daily_budget_usd <= 0:
            return True
        with self._lock:
            self._reset_if_new_day()
            return (self._spent_usd + amount_usd) <= daily_budget_usd

    def record(self, amount_usd: float, daily_budget_usd: float) -> float:
        if daily_budget_usd <= 0:
            return 0.0
        with self._lock:
            self._reset_if_new_day()
            self._spent_usd += amount_usd
            return self._spent_usd


_BUDGET_TRACKER = _BudgetTracker()


@dataclass
class InputPaths:
    contract_path: Optional[Path] = None
    invoices_path: Optional[Path] = None
    usage_path: Optional[Path] = None


@dataclass
class SpendSummary:
    annual_spend_usd: Optional[float]
    avg_seats: Optional[float]


@dataclass
class UsageSummary:
    allocated_seats: Optional[int]
    active_seats: Optional[int]
    delta_percent: Optional[float]


def generate_brief(
    vendor_id: str,
    refresh: bool,
    settings: Settings,
    inputs: Optional[InputPaths] = None,
) -> schemas.RenewalBrief:
    # One key per vendor. `refresh` only skips the lookup, so a refreshed brief
    # replaces the cached one that later requests read.
    cache = core_cache.get_cache()
    cache_key = cache.cache_key("brief", vendor_id)

    if not refresh:
        cached = cache.get(cache_key)
        if cached:
            return schemas.RenewalBrief.model_validate(cached)
    tracer = trace.get_tracer(__name__)
    with tracer.start_as_current_span("retrieval") as span:
        paths = inputs or _resolve_inputs(vendor_id, settings)
        contract_text = _read_text(paths.contract_path)
        invoices_text = _read_text(paths.invoices_path)
        usage_text = _read_text(paths.usage_path)
        span.set_attribute("vendor_id", vendor_id)
        span.set_attribute("contract_present", bool(contract_text))
        span.set_attribute("invoices_present", bool(invoices_text))
        span.set_attribute("usage_present", bool(usage_text))

    if not contract_text:
        from ..workers.job_queue import get_job_queue
        job_queue = get_job_queue(settings)
        jobs = job_queue.list_jobs(vendor_id)
        pending_jobs = [j for j in jobs if j.status.value in ["pending", "processing"]]
        
        if pending_jobs:
            job_ids = [j.job_id for j in pending_jobs]
            raise RuntimeError(
                f"Contract text not available yet. Async processing jobs are still running. "
                f"Job IDs: {', '.join(job_ids[:3])}. "
                f"Please wait for jobs to complete or check status at /jobs?vendor_id={vendor_id}"
            )
        elif paths.contract_path:
            raise RuntimeError(
                f"Missing contract text. PDF parsing may have failed for {paths.contract_path}. "
                f"Please check job status at /jobs?vendor_id={vendor_id} or re-ingest the contract."
            )
        else:
            raise RuntimeError("Missing contract text; ingest files before requesting a brief")

    request_id = str(uuid.uuid4())
    contract_doc = str(paths.contract_path) if paths.contract_path else "contract"
    invoices_doc = str(paths.invoices_path) if paths.invoices_path else "invoices"
    usage_doc = str(paths.usage_path) if paths.usage_path else "usage"

    if contains_prompt_injection(contract_text):
        core_metrics.record_agent_completion("injection_detected")
        core_debug.record_trace(
            request_id,
            {
                "vendor_id": vendor_id,
                "retrieved_doc_ids": [contract_doc, invoices_doc, usage_doc],
                "tool_calls": [],
                "tokens": {"in": 0, "out": 0, "total": 0},
                "cost_usd_estimate": None,
                "validation": {"prompt_injection": "blocked"},
            },
        )
        raise InjectionDetectedError()

    contract_fields, contract_evidence = _extract_contract_fields_with_evidence(
        contract_text, paths.contract_path
    )
    invoices_summary = _summarize_invoices(paths.invoices_path)
    licensed_seats = _get_int_field(contract_fields, "licensed_seats")
    usage_summary = _summarize_usage(paths.usage_path, licensed_seats)
    documents = {contract_doc: contract_text, invoices_doc: invoices_text, usage_doc: usage_text}

    synthesis = None
    llm_stats: dict[str, Any] = {"tokens_in": 0, "tokens_out": 0, "cost_usd_estimate": None}
    if settings.llm_provider.strip().lower() == "ollama":
        with tracer.start_as_current_span("llm_call"):
            synthesis, llm_stats = _synthesize_brief_with_ollama(
                vendor_id=vendor_id,
                request_id=request_id,
                contract_text=contract_text,
                invoices_text=invoices_text,
                usage_text=usage_text,
                contract_fields=contract_fields,
                invoices_summary=invoices_summary,
                usage_summary=usage_summary,
                contract_doc=contract_doc,
                invoices_doc=invoices_doc,
                usage_doc=usage_doc,
                settings=settings,
            )

    used_llm = synthesis is not None
    if synthesis is None:
        synthesis = _extracted_synthesis(
            contract_fields=contract_fields,
            contract_evidence=contract_evidence,
            invoices_summary=invoices_summary,
            usage_summary=usage_summary,
            contract_doc=contract_doc,
            invoices_doc=invoices_doc,
            usage_doc=usage_doc,
            invoices_text=invoices_text,
            usage_text=usage_text,
        )

    with tracer.start_as_current_span("validation"):
        # Both paths end here: a citation whose quote is not in its document is dropped,
        # and a section left with no verified citation is blanked.
        synthesis, blanked_sections = validators.verify_and_prune(synthesis, documents)
        for _ in blanked_sections:
            core_metrics.record_validation_failure("citation_quote")
        coverage_ratio = validators.citation_coverage_ratio(synthesis)
        verified_ratio = validators.citation_verified_ratio(synthesis, documents)

    with tracer.start_as_current_span("response_build"):
        pricing = synthesis.pricing
        usage = synthesis.usage
        draft_email, draft_source = _draft_email(
            vendor_id,
            usage_summary,
            invoices_summary,
            pricing,
            usage,
            settings,
        )

        brief = schemas.RenewalBrief(
            vendor_id=vendor_id,
            request_id=request_id,
            renewal_terms=synthesis.renewal_terms,
            pricing=pricing,
            usage=usage,
            risk_flags=synthesis.risk_flags,
            negotiation_plan=synthesis.negotiation_plan,
            draft_email=draft_email,
        )

    core_metrics.record_citation_coverage(coverage_ratio)
    core_metrics.record_citation_verified(verified_ratio)

    cache.set(cache_key, brief.model_dump(), ttl_seconds=3600)

    tokens_in = _estimate_tokens(contract_text, invoices_text, usage_text)
    tokens_out = _estimate_tokens(brief.model_dump_json())
    core_metrics.record_agent_completion("success")
    core_metrics.record_renewal_brief_generated(vendor_id)
    core_metrics.record_vendor_processed()
    core_metrics.record_token_usage("in", tokens_in)
    core_metrics.record_token_usage("out", tokens_out)
    if llm_stats.get("tokens_in"):
        core_metrics.record_llm_token_usage("in", llm_stats["tokens_in"])
    if llm_stats.get("tokens_out"):
        core_metrics.record_llm_token_usage("out", llm_stats["tokens_out"])

    core_debug.record_trace(
        request_id,
        {
            "vendor_id": vendor_id,
            "retrieved_doc_ids": [contract_doc, invoices_doc, usage_doc],
            "tool_calls": [
                "extract_contract_fields",
                "summarize_invoices",
                "summarize_usage",
                "synthesize_brief_llm" if used_llm else "synthesize_brief",
                "build_negotiation_plan" if not used_llm else "llm_negotiation_plan",
                "draft_email_llm" if draft_source == "ollama" else "draft_email",
            ],
            "tokens": {
                "in": tokens_in,
                "out": tokens_out,
                "total": tokens_in + tokens_out,
            },
            "llm_tokens": {
                "in": llm_stats.get("tokens_in", 0),
                "out": llm_stats.get("tokens_out", 0),
            },
            "cost_usd_estimate": llm_stats.get("cost_usd_estimate"),
            "validation": _validation_snapshot(
                brief,
                injection_status="not_detected",
                coverage_ratio=coverage_ratio,
                verified_ratio=verified_ratio,
                blanked_sections=blanked_sections,
            ),
        },
    )

    return brief


def _validation_snapshot(
    brief: schemas.RenewalBrief,
    injection_status: str,
    coverage_ratio: Optional[float] = None,
    verified_ratio: Optional[float] = None,
    blanked_sections: Optional[list[str]] = None,
) -> Dict[str, Any]:
    sections = {
        "renewal_terms": brief.renewal_terms.citations,
        "pricing": brief.pricing.citations,
        "usage": brief.usage.citations,
        "risk_flags": brief.risk_flags.citations,
        "negotiation_plan": brief.negotiation_plan.citations,
    }
    coverage = coverage_ratio
    if coverage is None:
        coverage = sum(1 for citations in sections.values() if citations) / len(sections)
    return {
        "citation_coverage": round(coverage, 2),
        "citation_verified": verified_ratio,
        "sections_blanked_unverified": blanked_sections or [],
        "sections_with_citations": [name for name, cites in sections.items() if cites],
        "sections_missing_citations": [name for name, cites in sections.items() if not cites],
        "prompt_injection": injection_status,
    }


def _synthesize_brief_with_ollama(
    vendor_id: str,
    request_id: str,
    contract_text: str,
    invoices_text: str,
    usage_text: str,
    contract_fields: ContractFields,
    invoices_summary: SpendSummary,
    usage_summary: UsageSummary,
    contract_doc: str,
    invoices_doc: str,
    usage_doc: str,
    settings: Settings,
) -> tuple[Optional[schemas.RenewalBriefSynthesis], Dict[str, Any]]:
    documents = {contract_doc: contract_text, invoices_doc: invoices_text, usage_doc: usage_text}
    prompt = _build_synthesis_prompt(
        vendor_id=vendor_id,
        request_id=request_id,
        contract_text=contract_text,
        invoices_text=invoices_text,
        usage_text=usage_text,
        contract_fields=contract_fields,
        invoices_summary=invoices_summary,
        usage_summary=usage_summary,
        contract_doc=contract_doc,
        invoices_doc=invoices_doc,
        usage_doc=usage_doc,
    )
    estimated_prompt_tokens = _estimate_tokens(prompt)
    estimated_cost = _estimate_cost_usd(estimated_prompt_tokens)
    if not _BUDGET_TRACKER.can_spend(estimated_cost, settings.daily_budget_usd):
        core_metrics.record_llm_error("budget_exceeded")
        return None, {"tokens_in": 0, "tokens_out": 0, "cost_usd_estimate": None}

    messages = [
        {"role": "system", "content": _load_prompt_base()},
        {"role": "user", "content": prompt},
    ]

    timer = core_metrics.LLMRequestTimer("llm")
    try:
        response = _call_llm(settings, messages, estimated_tokens=int(estimated_prompt_tokens), complexity="medium")
    except Exception:
        core_metrics.record_llm_error("request_failed")
        return None, {"tokens_in": 0, "tokens_out": 0, "cost_usd_estimate": None}
    finally:
        timer.observe()

    content = response.get("message", {}).get("content", "")
    usage = response.get("usage", {})
    tokens_in = float(usage.get("prompt_tokens") or usage.get("prompt_eval_count") or 0)
    tokens_out = float(usage.get("completion_tokens") or usage.get("eval_count") or 0)
    total_tokens = tokens_in + tokens_out
    cost_estimate = _estimate_cost_usd(total_tokens or estimated_prompt_tokens)
    _BUDGET_TRACKER.record(cost_estimate, settings.daily_budget_usd)

    try:
        data = _extract_json_payload(content)
        synthesis = schemas.RenewalBriefSynthesis.model_validate(data)
    except Exception:
        core_metrics.record_validation_failure("schema")
        core_metrics.record_llm_error("invalid_schema")
        return None, {"tokens_in": tokens_in, "tokens_out": tokens_out, "cost_usd_estimate": cost_estimate}

    missing_sections = validators.unverified_sections(synthesis, documents)
    if missing_sections:
        core_metrics.record_validation_failure("citations")
        repaired = _repair_citations_with_ollama(
            synthesis=synthesis,
            missing_sections=missing_sections,
            prompt=prompt,
            documents=documents,
            settings=settings,
        )
        if repaired:
            synthesis = repaired
        else:
            core_metrics.record_llm_error("missing_citations")

    return synthesis, {"tokens_in": tokens_in, "tokens_out": tokens_out, "cost_usd_estimate": cost_estimate}


def _repair_citations_with_ollama(
    synthesis: schemas.RenewalBriefSynthesis,
    missing_sections: list[str],
    prompt: str,
    documents: Dict[str, str],
    settings: Settings,
) -> Optional[schemas.RenewalBriefSynthesis]:
    repair_prompt = (
        "The JSON output has no citation with a quote found in its document for sections: "
        f"{', '.join(missing_sections)}.\n"
        "Return corrected JSON only. Each citation needs a `quote` copied exactly from the "
        "evidence of its doc_id. For any field that cannot be supported by evidence, "
        "set it to null and leave citations empty. Do not add new sections.\n\n"
        f"Original prompt:\n{prompt}\n\n"
        f"Current JSON:\n{synthesis.model_dump_json()}"
    )
    messages = [
        {"role": "system", "content": _load_prompt_base()},
        {"role": "user", "content": repair_prompt},
    ]
    timer = core_metrics.LLMRequestTimer("llm")
    try:
        response = _call_llm(settings, messages, estimated_tokens=500, complexity="simple")
    except Exception:
        core_metrics.record_llm_error("repair_failed")
        return None
    finally:
        timer.observe()

    content = response.get("message", {}).get("content", "")
    try:
        data = _extract_json_payload(content)
        repaired = schemas.RenewalBriefSynthesis.model_validate(data)
    except Exception:
        core_metrics.record_validation_failure("repair_schema")
        return None

    if validators.unverified_sections(repaired, documents):
        return None
    return repaired


QUOTE_HINT = "text copied exactly from that document"


def _build_synthesis_prompt(
    vendor_id: str,
    request_id: str,
    contract_text: str,
    invoices_text: str,
    usage_text: str,
    contract_fields: ContractFields,
    invoices_summary: SpendSummary,
    usage_summary: UsageSummary,
    contract_doc: str,
    invoices_doc: str,
    usage_doc: str,
) -> str:
    schema = {
        "renewal_terms": {
            "term_start": "YYYY-MM-DD or null",
            "term_end": "YYYY-MM-DD or null",
            "notice_window_days": "int or null",
            "auto_renew": "bool or null",
            "citations": [{"doc_id": contract_doc, "page": None, "span": "TERM", "quote": QUOTE_HINT}],
        },
        "pricing": {
            "annual_spend_usd": "float or null",
            "uplift_clause_pct": "float or null",
            "citations": [{"doc_id": invoices_doc, "page": None, "span": "PRICING", "quote": QUOTE_HINT}],
        },
        "usage": {
            "allocated_seats": "int or null",
            "active_seats": "int or null",
            "delta_percent": "float or null",
            "citations": [{"doc_id": usage_doc, "page": None, "span": "USAGE", "quote": QUOTE_HINT}],
        },
        "risk_flags": {
            "auto_renew_soon": "bool or null",
            "liability_cap_multiple": "float or null",
            "dpa_status": "string or null",
            "pii_risk": "string or null",
            "citations": [{"doc_id": contract_doc, "page": None, "span": "RISK", "quote": QUOTE_HINT}],
        },
        "negotiation_plan": {
            "target_discount_pct": "float or null",
            "walkaway_delta_pct": "float or null",
            "levers": ["string"],
            "citations": [{"doc_id": contract_doc, "page": None, "span": "NEGOTIATION", "quote": QUOTE_HINT}],
        },
    }

    instructions = (
        "Return JSON only (no markdown). If evidence is missing for a field, set it to null "
        "and leave citations empty for that section. Each populated section must include at least "
        "one citation with doc_id, span and quote. The quote must be copied exactly from the "
        "evidence of that doc_id; a quote that is not found in the document drops the section. "
        "Use spans: TERM, PRICING, USAGE, RISK, NEGOTIATION."
    )

    return (
        f"{instructions}\n"
        f"Vendor: {vendor_id}\n"
        f"Request: {request_id}\n"
        f"Schema example:\n{json.dumps(schema, indent=2)}\n\n"
        "Structured facts (derived from evidence):\n"
        f"Contract fields: {json.dumps(contract_fields, default=str)}\n"
        f"Invoices summary: {json.dumps(invoices_summary.__dict__)}\n"
        f"Usage summary: {json.dumps(usage_summary.__dict__)}\n\n"
        "Evidence:\n"
        f"[contract doc_id={contract_doc}]\n{contract_text}\n\n"
        f"[invoices doc_id={invoices_doc}]\n{invoices_text}\n\n"
        f"[usage doc_id={usage_doc}]\n{usage_text}\n"
    )


def _load_prompt_base() -> str:
    path = Path(__file__).parent / "prompts" / "base.md"
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return "You are a renewal desk assistant. Follow the schema exactly."


def _extract_json_payload(content: str) -> Dict[str, Any]:
    try:
        return json.loads(content)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", content, re.DOTALL)
        if not match:
            raise
        return json.loads(match.group(0))


def _estimate_cost_usd(tokens: float) -> float:
    return round((tokens / 1000.0) * COST_PER_1K_TOKENS_USD, 6)


_router_cache: Dict[str, ModelRouter] = {}


def _get_router(settings: Settings) -> ModelRouter:
    # The model and the output cap are part of the key so a per-request model
    # override gets its own router instead of reusing the first one created.
    cache_key = (
        f"{settings.llm_provider}_{settings.ollama_base_url}_"
        f"{settings.ollama_model}_{settings.max_output_tokens}"
    )
    if cache_key not in _router_cache:
        _router_cache[cache_key] = ModelRouter(settings)
    return _router_cache[cache_key]


def _call_llm(
    settings: Settings,
    messages: list[Dict[str, str]],
    estimated_tokens: int = 0,
    complexity: str = "medium",
) -> Dict[str, Any]:
    router = _get_router(settings)
    budget_available = settings.daily_budget_usd - _BUDGET_TRACKER._spent_usd if settings.daily_budget_usd > 0 else 1.0

    return router.call(
        messages=messages,
        estimated_tokens=estimated_tokens,
        complexity=complexity,
        budget_available=budget_available,
        quality_requirement="standard",
        timeout_seconds=settings.request_timeout_s,
    )


def load_contract_text(vendor_id: str, settings: Settings) -> tuple[str, str]:
    """Return (doc_id, text) of the contract a brief for this vendor is built from. The text is empty when there is none."""
    paths = _resolve_inputs(vendor_id, settings)
    return (str(paths.contract_path) if paths.contract_path else "contract", _read_text(paths.contract_path))


def _resolve_inputs(vendor_id: str, settings: Settings) -> InputPaths:
    manifest = object_store.load_manifest(vendor_id)
    contract = _path_or_none(manifest.get("contract"))
    invoices = _path_or_none(manifest.get("invoices"))
    usage = _path_or_none(manifest.get("usage"))

    examples = Path(settings.examples_dir)
    if not contract or not contract.exists():
        default_contract = examples / "sample_contract.pdf"
        if default_contract.exists():
            contract = default_contract
    if not invoices or not invoices.exists():
        fallback_invoices = examples / "invoices.csv"
        if fallback_invoices.exists():
            invoices = fallback_invoices
    if not usage or not usage.exists():
        fallback_usage = examples / "usage.csv"
        if fallback_usage.exists():
            usage = fallback_usage

    return InputPaths(contract_path=contract, invoices_path=invoices, usage_path=usage)


def _path_or_none(path_str: Optional[str]) -> Optional[Path]:
    if not path_str:
        return None
    return Path(path_str)


def _read_text(path: Optional[Path]) -> str:
    if not path or not path.exists():
        return ""

    if path.suffix.lower() == ".pdf":
        vendor_dir = path.parent
        base_name = path.stem
        parsed_text_path = vendor_dir / "parsed" / f"{base_name}_text.txt"

        if parsed_text_path.exists():
            return pdf_parser.load_parsed_text(parsed_text_path)

        try:
            parse_result = pdf_parser.parse_pdf(path)
            pdf_parser.save_parsed_data(vendor_dir, path, parse_result)
            return parse_result.full_text
        except Exception as e:
            logger = logging.getLogger(__name__)
            logger.warning(f"PDF parsing failed for {path}: {e}. Async job may still be processing.")
            return ""

    return core_encryption.read_text(path)


_QUOTE_MAX_CHARS = 400

_MONTH = (
    r"(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|June?|July?|Aug(?:ust)?|"
    r"Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)"
)
_DATE_TOKEN = re.compile(
    rf"\d{{4}}-\d{{2}}-\d{{2}}"
    rf"|{_MONTH}\.?\s+\d{{1,2}}(?:st|nd|rd|th)?,?\s+\d{{4}}"
    rf"|\d{{1,2}}(?:st|nd|rd|th)?\s+{_MONTH}\.?,?\s+\d{{4}}",
    re.IGNORECASE,
)
_TERM_WORDS = re.compile(r"effective|term\b|commenc|begin|start|expire|ending|through|until", re.IGNORECASE)
# A heading is a short line of capitals. A long all-capitals line is a clause (liability clauses often are).
_HEADING_LINE = re.compile(r"^[ \t]*(?:\d+\.[ \t]*)?[A-Z][A-Z0-9 &/,\-]{0,59}[ \t]*$", re.MULTILINE)
_SENTENCE_BREAK = re.compile(r"(?<=[.!?;])\s+|\n\s*\n")
_NUMBER_WORDS = {
    "thirty": 30,
    "forty-five": 45,
    "forty five": 45,
    "sixty": 60,
    "ninety": 90,
    "one hundred twenty": 120,
    "one hundred and twenty": 120,
}
_AUTO_RENEW_NO = re.compile(
    r"not\s+(?:auto-?\s?renew|automatically\s+(?:renew|extend)|renew\s+automatically)|no\s+automatic(?:ally)?\s+renew",
    re.IGNORECASE,
)
_AUTO_RENEW_YES = re.compile(
    r"auto-?\s?renew|automatically\s+(?:renew|extend)|renews?\s+automatically|"
    r"renews?\s+for\s+(?:successive|subsequent|additional|further)",
    re.IGNORECASE,
)
_DPA_TOPIC = re.compile(r"\bDPA\b|data\s+processing\s+(?:agreement|addendum)", re.IGNORECASE)
_DPA_NO = re.compile(
    r"\bno\s+data\s+processing|not\s+(?:yet\s+)?(?:in\s+place|signed|executed|agreed)|"
    r"will\s+(?:agree|negotiate|enter)|to\s+be\s+(?:agreed|signed|executed)|(?:has|have)\s+not\s+been|yet\s+to",
    re.IGNORECASE,
)
_DPA_YES = re.compile(r"executed|signed|incorporated|attached|in\s+place|entered\s+into|governs?", re.IGNORECASE)
_MONEY = re.compile(r"(?:\$|USD\s*)\s*([0-9][0-9,]*(?:\.\d+)?)(?:\s*(million|thousand))?", re.IGNORECASE)


def _contract_sentences(text: str) -> list[str]:
    """The sentences of a contract, without heading lines, whitespace collapsed.

    Hard line breaks from a PDF do not split a sentence. Each sentence is the text of the
    contract with its spaces collapsed, so a quote of it is found again by the citation check.
    """
    body = _HEADING_LINE.sub("", text)
    sentences = [" ".join(part.split()) for part in _SENTENCE_BREAK.split(body)]
    clipped = []
    for sentence in sentences:
        if sentence:
            clipped.append(sentence[:_QUOTE_MAX_CHARS] if len(sentence) > _QUOTE_MAX_CHARS else sentence)
    return clipped


def _days_in(sentence: str) -> Optional[int]:
    digits = re.search(r"(\d{1,3})\)?\s+(?:calendar\s+)?days?\b", sentence, re.IGNORECASE)
    if digits:
        return int(digits.group(1))
    words = "|".join(sorted((re.escape(w) for w in _NUMBER_WORDS), key=len, reverse=True))
    spelled = re.search(rf"\b({words})\s+(?:\(\d+\)\s+)?days?\b", sentence, re.IGNORECASE)
    return _NUMBER_WORDS[spelled.group(1).lower()] if spelled else None


def _money_in(sentence: str) -> Optional[float]:
    match = _MONEY.search(sentence)
    if not match:
        return None
    amount = float(match.group(1).replace(",", ""))
    scale = (match.group(2) or "").lower()
    return amount * {"million": 1_000_000, "thousand": 1_000}.get(scale, 1)


def _first(sentences: list[str], accept: Any) -> Optional[tuple[str, Any]]:
    """The first sentence for which `accept(sentence)` returns something other than None."""
    for sentence in sentences:
        value = accept(sentence)
        if value is not None:
            return sentence, value
    return None


def _extract_contract_fields(text: str, contract_path: Optional[Path] = None) -> ContractFields:
    return _extract_contract_fields_with_evidence(text, contract_path)[0]


def _extract_contract_fields_with_evidence(
    text: str, contract_path: Optional[Path] = None
) -> tuple[ContractFields, Dict[str, str]]:
    """Pull the deterministic facts out of the contract text.

    Returns the fields and, per field, the sentence of the contract the value came from.
    A field the contract does not state is left out. Values read from PDF tables have no sentence.
    """
    result: ContractFields = {}
    evidence: Dict[str, str] = {}

    if contract_path and contract_path.suffix.lower() == ".pdf":
        vendor_dir = contract_path.parent
        base_name = contract_path.stem
        parsed_tables_path = vendor_dir / "parsed" / f"{base_name}_tables.json"

        if parsed_tables_path.exists():
            tables = pdf_parser.load_parsed_tables(parsed_tables_path)
            _extract_from_tables(tables, result)

    sentences = _contract_sentences(text)

    def found(field: str, hit: Optional[tuple[str, Any]], key: Optional[str] = None) -> None:
        if hit:
            result[key or field] = hit[1]
            evidence[field] = hit[0]

    def term_dates(sentence: str) -> Optional[tuple[Optional[date], Optional[date]]]:
        tokens = _DATE_TOKEN.findall(sentence)
        if len(tokens) < 2 or not _TERM_WORDS.search(sentence):
            return None
        return _parse_date(tokens[0]), _parse_date(tokens[1])

    terms = _first(sentences, term_dates)
    if terms:
        result["term_start"], result["term_end"] = terms[1]
        evidence["term_start"] = evidence["term_end"] = terms[0]

    renewal = [s for s in sentences if re.search(r"renew", s, re.IGNORECASE)]
    found("notice_window_days", _first([s for s in renewal if re.search(r"notice", s, re.IGNORECASE)], _days_in))

    def auto_renew(sentence: str) -> Optional[bool]:
        if _AUTO_RENEW_NO.search(sentence):
            return False
        return True if _AUTO_RENEW_YES.search(sentence) else None

    found("auto_renew", _first(sentences, auto_renew))

    def uplift(sentence: str) -> Optional[float]:
        if not re.search(r"increase|uplift|escalat|capped|consumer price", sentence, re.IGNORECASE):
            return None
        if re.search(r"discount|interest", sentence, re.IGNORECASE):
            return None
        pct = re.search(r"(\d{1,2}(?:\.\d+)?)\s*%", sentence)
        return float(pct.group(1)) if pct else None

    found("uplift_pct", _first(sentences, uplift))

    def annual_fee(sentence: str) -> Optional[float]:
        if re.search(r"annual|yearly|per\s+year", sentence, re.IGNORECASE) and re.search(
            r"fee|price|subscription|license", sentence, re.IGNORECASE
        ):
            return _money_in(sentence)
        return None

    found("stated_price", _first(sentences, annual_fee) or _first(sentences, _money_in))

    def seats(sentence: str) -> Optional[int]:
        match = (
            re.search(r"licensed\s+for\s+(\d+)\s+seats?", sentence, re.IGNORECASE)
            or re.search(r"up\s+to\s+(\d+)\s+(?:named\s+)?users?", sentence, re.IGNORECASE)
            or re.search(r"(\d+)\s+(?:user\s+licenses?|named\s+users?|seats?)\b", sentence, re.IGNORECASE)
        )
        return int(match.group(1)) if match else None

    found("licensed_seats", _first(sentences, seats))

    def liability(sentence: str) -> Optional[float]:
        if not re.search(r"liability", sentence, re.IGNORECASE):
            return None
        multiple = re.search(r"(\d+(?:\.\d+)?)\s*x\b", sentence, re.IGNORECASE) or re.search(
            r"\((\d+(?:\.\d+)?)\)\s+times", sentence, re.IGNORECASE
        )
        if multiple:
            return float(multiple.group(1))
        if re.search(r"(?:capped|limited)\s+(?:at|to)\s+(?:the\s+)?(?:total\s+)?(?:amounts?|fees)\s+paid", sentence, re.IGNORECASE):
            return 1.0
        return None

    found("liability_cap_multiple", _first(sentences, liability))

    def dpa(sentence: str) -> Optional[str]:
        if not _DPA_TOPIC.search(sentence):
            return None
        if _DPA_NO.search(sentence):
            return "missing"
        return "present" if _DPA_YES.search(sentence) else None

    found("dpa_status", _first(sentences, dpa))

    return result, evidence


def _extract_from_tables(tables: list[pdf_parser.ExtractedTable], result: ContractFields) -> None:
    for table in tables:
        table_text = " ".join([" ".join(row) for row in table.data])
        table_lower = table_text.lower()

        if "price" in table_lower or "cost" in table_lower or "$" in table_text:
            for row in table.data:
                for cell in row:
                    price_match = re.search(r"\$([0-9,]+)", str(cell))
                    if price_match and "stated_price" not in result:
                        try:
                            result["stated_price"] = float(price_match.group(1).replace(",", ""))
                        except ValueError:
                            pass

        if "seat" in table_lower or "license" in table_lower:
            for row in table.data:
                for cell in row:
                    seats_match = re.search(r"(\d+)\s*seat", str(cell), re.IGNORECASE)
                    if seats_match and "licensed_seats" not in result:
                        try:
                            result["licensed_seats"] = int(seats_match.group(1))
                        except ValueError:
                            pass

        if "term" in table_lower or "date" in table_lower:
            for row in table.data:
                row_text = " ".join(str(cell) for cell in row)
                term_match = re.search(
                    r"effective\s+([\w\s,]+?)\s+(?:through|to)\s+([\w\s,]+?)",
                    row_text,
                    re.IGNORECASE,
                )
                if term_match:
                    start_date = _parse_date(term_match.group(1).strip())
                    end_date = _parse_date(term_match.group(2).strip())
                    if start_date and "term_start" not in result:
                        result["term_start"] = start_date
                    if end_date and "term_end" not in result:
                        result["term_end"] = end_date


def _parse_date(value: str) -> Optional[date]:
    cleaned = re.sub(r"(?<=\d)(?:st|nd|rd|th)\b", "", value.replace(",", "").replace(".", "")).strip()
    cleaned = re.sub(r"\bSept\b", "Sep", cleaned, flags=re.IGNORECASE)
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(cleaned, fmt).date()
        except ValueError:
            continue
    return None


def _summarize_invoices(path: Optional[Path]) -> SpendSummary:
    if not path or not path.exists():
        return SpendSummary(annual_spend_usd=None, avg_seats=None)
    rows = list(csv.DictReader(io.StringIO(core_encryption.read_text(path))))
    if not rows:
        return SpendSummary(annual_spend_usd=None, avg_seats=None)
    total = sum(float(row.get("amount_usd", 0) or 0) for row in rows)
    seats = [float(row.get("seats", 0) or 0) for row in rows if row.get("seats")]
    avg_seats = mean(seats) if seats else None
    return SpendSummary(annual_spend_usd=total, avg_seats=avg_seats)


def _latest_usage_row_index(rows: list[Dict[str, str]]) -> int:
    """Index of the row of the latest month. Without a month column, the last row."""
    months = [row.get("month") or "" for row in rows]
    if not any(months):
        return len(rows) - 1
    return max(range(len(rows)), key=lambda i: months[i])


def _summarize_usage(path: Optional[Path], fallback_allocated: Optional[int]) -> UsageSummary:
    if not path or not path.exists():
        return UsageSummary(
            allocated_seats=fallback_allocated,
            active_seats=None,
            delta_percent=None,
        )

    rows = list(csv.DictReader(io.StringIO(core_encryption.read_text(path))))
    if not rows:
        return UsageSummary(
            allocated_seats=fallback_allocated,
            active_seats=None,
            delta_percent=None,
        )

    last = rows[_latest_usage_row_index(rows)]
    allocated = float(last.get("allocated_seats", fallback_allocated or 0) or 0)
    active = float(last.get("active_seats", 0) or 0)
    delta_percent = None
    if allocated:
        delta_percent = round(((active - allocated) / allocated) * 100, 2)

    allocated_int = int(allocated) if allocated else fallback_allocated
    active_int = int(active) if active else None

    return UsageSummary(
        allocated_seats=allocated_int,
        active_seats=active_int,
        delta_percent=delta_percent,
    )


def _auto_renew_risk(notice_window_days: Optional[int]) -> Optional[bool]:
    # Unknown when the contract states no notice window: no value is better than a made-up False.
    if notice_window_days is None:
        return None
    return notice_window_days <= 60


def _build_negotiation_plan(
    contract_fields: ContractFields,
    usage_summary: UsageSummary,
    citations: list[schemas.Citation],
) -> schemas.NegotiationPlan:
    delta = usage_summary.delta_percent or 0
    target_discount = 10 if delta < -10 else 5
    walkaway = target_discount + 5
    levers = ["Usage below contracted seats" if delta < 0 else "Usage steady"]
    if contract_fields.get("uplift_pct"):
        levers.append("Seek uplift waiver")
    levers.append("Consider multi-year stabilization")

    return schemas.NegotiationPlan(
        target_discount_pct=target_discount,
        walkaway_delta_pct=walkaway,
        levers=levers,
        citations=citations,
    )


def _draft_email(
    vendor_id: str,
    usage_summary: UsageSummary,
    invoices_summary: SpendSummary,
    pricing: schemas.Pricing,
    usage: schemas.UsageInsights,
    settings: Settings,
) -> tuple[schemas.DraftEmail, str]:
    if settings.llm_provider.strip().lower() == "ollama":
        llm_email = _draft_email_with_ollama(vendor_id, usage_summary, invoices_summary, pricing, usage, settings)
        if llm_email:
            return llm_email, "ollama"
    return _draft_email_fallback(vendor_id, usage_summary, invoices_summary, pricing, usage), "heuristic"


def _draft_email_fallback(
    vendor_id: str,
    usage_summary: UsageSummary,
    invoices_summary: SpendSummary,
    pricing: schemas.Pricing,
    usage: schemas.UsageInsights,
) -> schemas.DraftEmail:
    spend = pricing.annual_spend_usd
    if spend is None:
        spend = invoices_summary.annual_spend_usd or 0
    delta = usage.delta_percent
    if delta is None:
        delta = usage_summary.delta_percent or 0
    subject = f"{vendor_id} renewal discussion"
    body = (
        f"Hi {vendor_id.title()} team,\n\n"
        f"We're preparing for the upcoming renewal. Current annual spend is ${spend:,.0f}"
        f" and usage is {abs(delta):.1f}% {'below' if delta < 0 else 'above'} contracted seats.\n"
        "We'd like to explore a pricing refresh that aligns with actual adoption while keeping the partnership strong.\n\n"
        "Let us know a good time to connect in the next week.\n\nThanks,\nRenewal Desk"
    )
    return schemas.DraftEmail(subject=subject, body=body)


def _draft_email_with_ollama(
    vendor_id: str,
    usage_summary: UsageSummary,
    invoices_summary: SpendSummary,
    pricing: schemas.Pricing,
    usage: schemas.UsageInsights,
    settings: Settings,
) -> Optional[schemas.DraftEmail]:
    spend = pricing.annual_spend_usd
    if spend is None:
        spend = invoices_summary.annual_spend_usd or 0
    delta = usage.delta_percent
    if delta is None:
        delta = usage_summary.delta_percent or 0
    direction = "below" if delta < 0 else "above"
    prompt = (
        "Write a concise renewal outreach email. Return JSON with keys "
        '`{"subject": "...", "body": "..."}` only.\n\n'
        f"Vendor: {vendor_id}\n"
        f"Annual spend: ${spend:,.0f}\n"
        f"Usage delta vs contracted seats: {abs(delta):.1f}% {direction}\n"
        "Tone: professional, collaborative, and action-oriented."
    )
    messages = [
        {"role": "system", "content": "You are a renewal desk assistant."},
        {"role": "user", "content": prompt},
    ]
    try:
        response = _call_llm(settings, messages, estimated_tokens=200, complexity="simple")
        content = response.get("message", {}).get("content", "")
        data = json.loads(content)
        subject = data.get("subject")
        body = data.get("body")
        if not subject or not body:
            return None
        return schemas.DraftEmail(subject=subject, body=body)
    except Exception:
        return None


def _csv_data_lines(text: str) -> list[str]:
    """The data rows of a CSV text as written, without the header line."""
    return [line.strip() for line in text.splitlines()[1:] if line.strip()]


def _quote_citations(doc_id: str, span: str, quotes: list[Optional[str]]) -> list[schemas.Citation]:
    """One citation per distinct quote, each carrying the quoted text."""
    seen: list[str] = []
    for quote in quotes:
        if quote and quote not in seen:
            seen.append(quote)
    return [schemas.Citation(doc_id=doc_id, span=span, quote=quote) for quote in seen]


def _extracted_synthesis(
    contract_fields: ContractFields,
    contract_evidence: Dict[str, str],
    invoices_summary: SpendSummary,
    usage_summary: UsageSummary,
    contract_doc: str,
    invoices_doc: str,
    usage_doc: str,
    invoices_text: str,
    usage_text: str,
) -> schemas.RenewalBriefSynthesis:
    """The brief built from the extracted facts alone, each section citing the text it came from."""
    stated_price = _get_float_field(contract_fields, "stated_price")
    annual_spend = invoices_summary.annual_spend_usd or stated_price
    invoice_rows = _csv_data_lines(invoices_text) if invoices_summary.annual_spend_usd else []
    usage_rows = _csv_data_lines(usage_text)
    usage_records = list(csv.DictReader(io.StringIO(usage_text))) if usage_text else []
    last_usage_row = (
        [usage_rows[_latest_usage_row_index(usage_records)]]
        if usage_rows and len(usage_rows) == len(usage_records)
        else []
    )
    notice_days = _get_int_field(contract_fields, "notice_window_days")

    renewal_terms = schemas.RenewalTerms(
        term_start=_get_date_field(contract_fields, "term_start"),
        term_end=_get_date_field(contract_fields, "term_end"),
        notice_window_days=notice_days,
        auto_renew=_get_bool_field(contract_fields, "auto_renew"),
        citations=_quote_citations(
            contract_doc,
            "TERM",
            [
                contract_evidence.get("term_start"),
                contract_evidence.get("notice_window_days"),
                contract_evidence.get("auto_renew"),
            ],
        ),
    )

    pricing = schemas.Pricing(
        annual_spend_usd=annual_spend,
        uplift_clause_pct=_get_float_field(contract_fields, "uplift_pct"),
        citations=_quote_citations(invoices_doc, "PRICING", list(invoice_rows))
        + _quote_citations(
            contract_doc,
            "PRICING",
            [
                None if invoice_rows else contract_evidence.get("stated_price"),
                contract_evidence.get("uplift_pct"),
            ],
        ),
    )

    usage = schemas.UsageInsights(
        allocated_seats=usage_summary.allocated_seats,
        active_seats=usage_summary.active_seats,
        delta_percent=usage_summary.delta_percent,
        citations=_quote_citations(usage_doc, "USAGE", list(last_usage_row))
        + _quote_citations(
            contract_doc,
            "USAGE",
            [None if last_usage_row else contract_evidence.get("licensed_seats")],
        ),
    )

    risk_flags = schemas.RiskFlags(
        auto_renew_soon=_auto_renew_risk(notice_days),
        liability_cap_multiple=_get_float_field(contract_fields, "liability_cap_multiple"),
        dpa_status=_get_str_field(contract_fields, "dpa_status"),
        citations=_quote_citations(
            contract_doc,
            "RISK",
            [
                contract_evidence.get("liability_cap_multiple"),
                contract_evidence.get("dpa_status"),
                contract_evidence.get("notice_window_days"),
            ],
        ),
    )

    negotiation_plan = _build_negotiation_plan(
        contract_fields,
        usage_summary,
        _quote_citations(usage_doc, "NEGOTIATION", list(last_usage_row))
        + _quote_citations(contract_doc, "NEGOTIATION", [contract_evidence.get("uplift_pct")]),
    )

    return schemas.RenewalBriefSynthesis(
        renewal_terms=renewal_terms,
        pricing=pricing,
        usage=usage,
        risk_flags=risk_flags,
        negotiation_plan=negotiation_plan,
    )


def _estimate_tokens(*texts: Optional[str]) -> float:
    total = 0.0
    for text in texts:
        if not text:
            continue
        total += max(1, len(text.split()))
    return total


def _get_date_field(fields: ContractFields, key: str) -> Optional[date]:
    value = fields.get(key)
    return value if isinstance(value, date) else None


def _get_int_field(fields: ContractFields, key: str) -> Optional[int]:
    value = fields.get(key)
    if isinstance(value, bool):
        return None
    return int(value) if isinstance(value, int) else None


def _get_bool_field(fields: ContractFields, key: str) -> Optional[bool]:
    value = fields.get(key)
    return value if isinstance(value, bool) else None


def _get_float_field(fields: ContractFields, key: str) -> Optional[float]:
    value = fields.get(key)
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    return None


def _get_str_field(fields: ContractFields, key: str) -> Optional[str]:
    value = fields.get(key)
    return value if isinstance(value, str) else None
