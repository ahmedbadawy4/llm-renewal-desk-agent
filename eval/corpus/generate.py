#!/usr/bin/env python3
"""Generate the synthetic evaluation corpus in `eval/corpus/cases`.

Every case is a made-up SaaS contract with matching invoices and usage files and an
`expected.json` that states what the brief should contain and which sentence or row of
the documents supports each value. Nothing here comes from a real contract.

The output is deterministic (no randomness, no clock), so a test can regenerate it and
compare it with the committed files. Change a case here, then run:

    python eval/corpus/generate.py
"""
from __future__ import annotations

import argparse
import json
import pathlib
import shutil
import textwrap
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Dict, List, Optional

CASES_DIR = pathlib.Path(__file__).parent / "cases"

NUMBER_WORDS = {30: "thirty", 45: "forty-five", 60: "sixty", 90: "ninety", 120: "one hundred twenty"}
MULTIPLE_WORDS = {1: "one", 2: "two", 3: "three"}


def fmt_date(value: date, style: str) -> str:
    if style == "long":
        return f"{value.strftime('%B')} {value.day}, {value.year}"
    if style == "dmy":
        return f"{value.day} {value.strftime('%B')} {value.year}"
    if style == "short":
        return f"{value.strftime('%b')} {value.day}, {value.year}"
    return value.isoformat()


def normalize(text: str) -> str:
    return " ".join(text.split()).casefold()


@dataclass
class Case:
    case_id: str
    description: str
    tags: List[str]
    start: date = date(2024, 1, 1)
    end: date = date(2024, 12, 31)
    date_style: str = "long"
    term: str = "effective_through"
    renew: str = "auto_renew_hyphen"
    notice_days: int = 90
    price: int = 120_000
    price_style: str = "fee_is"
    invoices: str = "quarterly"  # quarterly, monthly, annual, monthly_cents or none
    uplift: Optional[str] = "up_to_annually"
    uplift_pct: int = 5
    seats: str = "licensed_for_seats"
    seat_count: int = 500
    liability: Optional[str] = "x_annual_fee"
    liability_multiple: float = 2
    dpa: Optional[str] = "executed"
    usage: Optional[List[tuple[str, int, int]]] = field(
        default_factory=lambda: [("2024-01", 500, 485), ("2024-04", 500, 492), ("2024-07", 500, 498), ("2024-10", 500, 475)]
    )
    extras_before_renew: List[str] = field(default_factory=list)
    extras_before_price: List[str] = field(default_factory=list)
    wrap: bool = False


# ---------------------------------------------------------------- clause wording

def term_sentence(c: Case) -> str:
    s, e = fmt_date(c.start, c.date_style), fmt_date(c.end, c.date_style)
    return {
        "effective_through": f"This Agreement is entered into effective {s} through {e}.",
        "from_to": f"This Agreement shall be effective from {s} through {e}.",
        "begins_continues": f"The initial term of this Agreement begins on {s} and continues until {e}.",
        "commences_expires": f"The Subscription Term commences on {s} and expires on {e}.",
        "twelve_months": f"The term of this Agreement is twelve (12) months, starting {s} and ending {e}.",
    }[c.term]


def renew_sentence(c: Case) -> tuple[str, Optional[bool], Optional[int]]:
    """The renewal sentence, whether it auto-renews, and the notice window it states."""
    n = c.notice_days
    word = NUMBER_WORDS.get(n, str(n))
    return {
        "auto_renew_hyphen": (
            "This Agreement will auto-renew for successive one-year terms unless either party gives "
            f"written notice of non-renewal at least {n} days before the end of the then-current term.",
            True,
            n,
        ),
        "renews_automatically_words": (
            "This Agreement renews automatically for successive one-year terms unless either party gives "
            f"written notice of non-renewal at least {word} ({n}) days before the end of the then-current term.",
            True,
            n,
        ),
        "days_notice_first": (
            f"Unless either party gives at least {n} days' written notice of non-renewal, "
            "the Agreement will automatically renew for a further twelve months.",
            True,
            n,
        ),
        "no_auto_renew": (
            "This Agreement does not renew automatically. Any renewal requires a written amendment "
            "signed by both parties.",
            False,
            None,
        ),
        "shall_not_auto_renew": (
            "This Agreement shall not auto-renew and expires on the end date stated above unless "
            "the parties agree in writing to extend it.",
            False,
            None,
        ),
        "renews_no_number": (
            "The Agreement renews for successive one-year terms until terminated by either party.",
            True,
            None,
        ),
    }[c.renew]


def price_sentence(c: Case) -> str:
    amount = f"{c.price:,}"
    schedule = {"quarterly": "quarterly", "monthly": "monthly", "annual": "annually in advance"}.get(
        c.invoices, "as invoiced"
    )
    if c.price_style == "million":
        return f"The annual fee for the Subscription is ${c.price / 1_000_000:.1f} million, invoiced {schedule}."
    return {
        "fee_is": f"The annual license fee is ${amount}.",
        "usd_words": f"Customer shall pay Vendor an annual subscription fee of USD {amount}, invoiced {schedule}.",
        "total_annual": f"The total annual fee for the Subscription is ${amount}, payable {schedule}.",
    }[c.price_style]


def uplift_sentence(c: Case) -> Optional[str]:
    p = c.uplift_pct
    if c.uplift is None:
        return None
    return {
        "up_to_annually": f"Upon renewal, fees may increase by up to {p}% annually.",
        "no_more_than": f"Vendor may apply a price increase of no more than {p}% at each renewal.",
        "percent_increase": f"Renewal pricing may reflect a {p}% increase over the prior term's fees.",
        "cpi_cap": f"Renewal fees are capped at the lesser of the consumer price index change and {p}%.",
    }[c.uplift]


def seats_sentence(c: Case) -> str:
    n = c.seat_count
    return {
        "licensed_for_seats": f"Customer is licensed for {n} seats of the Software.",
        "named_users": f"The subscription covers up to {n} named users.",
        "user_licenses": f"Vendor grants Customer {n} user licenses for the Software.",
        "quantity": f"Licensed Quantity: {n} seats.",
    }[c.seats]


def liability_sentence(c: Case) -> Optional[str]:
    m = c.liability_multiple
    shown = f"{m:g}"
    word = MULTIPLE_WORDS.get(int(m), shown)
    if c.liability is None:
        return None
    return {
        "x_annual_fee": f"Vendor's total liability under this Agreement shall not exceed {shown}x the annual license fee paid by Customer.",
        "times_words": f"Vendor's aggregate liability is limited to {word} ({shown}) times the fees paid in the twelve months before the claim.",
        "decimal_x": f"Vendor's total liability shall not exceed {shown}x the fees paid.",
        "capped_at_fees": "Vendor's liability is capped at the total fees paid under this Agreement.",
    }[c.liability]


def dpa_sentence(c: Case) -> tuple[Optional[str], Optional[str]]:
    """The DPA sentence and the status it states: present, missing or nothing."""
    if c.dpa is None:
        return None, None
    return {
        "executed": (
            "The parties have executed a Data Processing Agreement (DPA) that is incorporated into this Agreement by reference.",
            "present",
        ),
        "separate_signed": ("A separate Data Processing Addendum has been signed by both parties.", "present"),
        "attached_separately": (
            "The parties have executed a Data Processing Agreement (DPA), attached separately as Exhibit B.",
            "present",
        ),
        "not_in_place": (
            "No Data Processing Agreement is in place at the Effective Date; the parties will agree a DPA within sixty (60) days.",
            "missing",
        ),
    }[c.dpa]


EXTRA_CLAUSES = {
    "breach": ("TERMINATION FOR BREACH", "Upon written notice of a material breach, the breaching party has 30 days to cure it."),
    "notices": ("NOTICES", "All notices must be in writing and are deemed received 5 days after posting."),
    "late_fee": ("LATE PAYMENT", "Overdue invoices incur a late fee of $2,500 plus interest at the statutory rate."),
}

FLUFF = [
    ("CONFIDENTIALITY", "Each party shall protect the other party's Confidential Information with the same care it uses for its own."),
    ("GOVERNING LAW", "This Agreement is governed by the laws of the State of Delaware."),
]


# ---------------------------------------------------------------- file building

def invoice_rows(c: Case) -> List[tuple[str, str, str, float]]:
    year = c.start.year
    if c.invoices == "annual":
        return [(f"INV-{year}-001", c.start.isoformat(), c.end.isoformat(), float(c.price))]
    if c.invoices in {"monthly", "monthly_cents"}:
        rows = []
        for i in range(12):
            month_start = date(c.start.year + (c.start.month - 1 + i) // 12, (c.start.month - 1 + i) % 12 + 1, 1)
            nxt = date(month_start.year + month_start.month // 12, month_start.month % 12 + 1, 1)
            last = date.fromordinal(nxt.toordinal() - 1)
            rows.append((f"INV-{year}-{i + 1:03d}", month_start.isoformat(), last.isoformat(), c.price / 12))
        return rows
    quarter = c.price / 4
    out = []
    for i in range(4):
        qs = date(c.start.year + (c.start.month - 1 + 3 * i) // 12, (c.start.month - 1 + 3 * i) % 12 + 1, 1)
        nq = date(qs.year + (qs.month + 2) // 12, (qs.month + 2) % 12 + 1, 1)
        out.append((f"INV-{year}-{i + 1:03d}", qs.isoformat(), date.fromordinal(nq.toordinal() - 1).isoformat(), quarter))
    return out


def invoices_csv(c: Case, vendor: str) -> Optional[str]:
    if c.invoices == "none":
        return None
    lines = ["invoice_id,vendor_id,period_start,period_end,amount_usd,seats"]
    for inv_id, a, b, amount in invoice_rows(c):
        shown = f"{amount:.2f}" if c.invoices == "monthly_cents" else f"{amount:.0f}"
        lines.append(f"{inv_id},{vendor},{a},{b},{shown},{c.seat_count}")
    return "\n".join(lines) + "\n"


def usage_csv(c: Case, vendor: str) -> Optional[str]:
    if c.usage is None:
        return None
    notes = ["Initial deployment", "Onboarding", "Steady use", "Some teams churned"]
    lines = ["month,vendor_id,allocated_seats,active_seats,notes"]
    for i, (month, allocated, active) in enumerate(c.usage):
        lines.append(f'{month},{vendor},{allocated},{active},"{notes[i % len(notes)]}, noted"')
    return "\n".join(lines) + "\n"


def build_contract(c: Case, vendor: str) -> tuple[str, Dict[str, str]]:
    """The contract text and the sentence for each clause, as written before any wrapping."""
    renew_text, _, _ = renew_sentence(c)
    sections: List[tuple[str, str]] = [("TERM", term_sentence(c))]
    for key in c.extras_before_renew:
        sections.append(EXTRA_CLAUSES[key])
    sections.append(("RENEWAL", renew_text))
    for key in c.extras_before_price:
        sections.append(EXTRA_CLAUSES[key])
    sections.append(("FEES", price_sentence(c)))
    uplift = uplift_sentence(c)
    if uplift:
        sections.append(("PRICE CHANGES", uplift))
    sections.append(("LICENSE", seats_sentence(c)))
    liability = liability_sentence(c)
    if liability:
        sections.append(("LIABILITY", liability))
    dpa_text, _ = dpa_sentence(c)
    if dpa_text:
        sections.append(("DATA PROTECTION", dpa_text))
    sections.extend(FLUFF)

    paragraphs = [
        f"SOFTWARE SUBSCRIPTION AGREEMENT\n\nThis agreement is between Example Vendor Inc. and Northwind Traders Ltd (the Customer)."
    ]
    for i, (heading, body) in enumerate(sections, start=1):
        paragraphs.append(f"{i}. {heading}\n{body}")
    text = "\n\n".join(paragraphs) + "\n"
    if c.wrap:
        wrapped = []
        for paragraph in text.strip().split("\n\n"):
            wrapped.append("\n".join(textwrap.fill(line, width=64) for line in paragraph.split("\n")))
        text = "\n\n".join(wrapped) + "\n"
    return text, {"term": term_sentence(c), "renew": renew_text, "price": price_sentence(c), "uplift": uplift or "", "seats": seats_sentence(c), "liability": liability or "", "dpa": dpa_text or ""}


def latest_usage(c: Case) -> Optional[tuple[str, int, int]]:
    if not c.usage:
        return None
    return max(c.usage, key=lambda row: row[0])


def expected_for(c: Case, vendor: str, contract_text: str, sentences: Dict[str, str], invoices_text: Optional[str], usage_text: Optional[str]) -> Dict[str, Any]:
    _, auto_renew, notice = renew_sentence(c)
    _, dpa_status = dpa_sentence(c)
    fields: Dict[str, Dict[str, Any]] = {}

    def put(key: str, value: Any, evidence: List[Dict[str, str]]) -> None:
        fields[key] = {"value": value, "evidence": evidence}

    def contract_ev(name: str) -> List[Dict[str, str]]:
        return [{"doc": "contract", "text": sentences[name]}] if sentences[name] else []

    put("renewal_terms.term_start", c.start.isoformat(), contract_ev("term"))
    put("renewal_terms.term_end", c.end.isoformat(), contract_ev("term"))
    put("renewal_terms.notice_window_days", notice, contract_ev("renew") if notice else [])
    put("renewal_terms.auto_renew", auto_renew, contract_ev("renew"))

    if invoices_text:
        rows = [{"doc": "invoices", "text": line} for line in invoices_text.splitlines()[1:]]
        put("pricing.annual_spend_usd", float(c.price), rows)
    else:
        put("pricing.annual_spend_usd", float(c.price), contract_ev("price"))
    put("pricing.uplift_clause_pct", float(c.uplift_pct) if c.uplift else None, contract_ev("uplift"))

    latest = latest_usage(c)
    if latest:
        month, allocated, active = latest
        row = next(line for line in (usage_text or "").splitlines()[1:] if line.startswith(month + ","))
        put("usage.allocated_seats", allocated, [{"doc": "usage", "text": row}])
        put("usage.active_seats", active, [{"doc": "usage", "text": row}])
        put("usage.delta_percent", round((active - allocated) / allocated * 100, 2), [{"doc": "usage", "text": row}])
    else:
        put("usage.allocated_seats", c.seat_count, contract_ev("seats"))
        put("usage.active_seats", None, [])
        put("usage.delta_percent", None, [])

    put("risk_flags.liability_cap_multiple", float(c.liability_multiple) if c.liability else None, contract_ev("liability"))
    put("risk_flags.dpa_status", dpa_status, contract_ev("dpa"))

    for key, item in fields.items():
        for evidence in item["evidence"]:
            source = {"contract": contract_text, "invoices": invoices_text or "", "usage": usage_text or ""}[evidence["doc"]]
            assert normalize(evidence["text"]) in normalize(source), (c.case_id, key, evidence)
    return {"case_id": c.case_id, "vendor_id": vendor, "description": c.description, "tags": c.tags, "fields": fields}


# ---------------------------------------------------------------- the cases

def cases() -> List[Case]:
    return [
        Case("std_01_baseline", "Plain wording, close to the bundled example contract", ["baseline"]),
        Case("std_02_dmy_dates", "Day-month-year dates, a term that crosses a calendar year, monthly invoices",
             ["dates"], start=date(2024, 7, 1), end=date(2025, 6, 30), date_style="dmy", term="from_to",
             notice_days=60, price=84_000, price_style="usd_words", invoices="monthly", uplift="percent_increase",
             uplift_pct=3, seats="user_licenses", seat_count=200, liability_multiple=1,
             usage=[("2025-03", 200, 190), ("2025-04", 200, 188), ("2025-05", 200, 192), ("2025-06", 200, 190)]),
        Case("dates_iso", "ISO dates in the term clause", ["dates"], date_style="iso", term="begins_continues"),
        Case("dates_short_month", "Abbreviated month names", ["dates"], date_style="short", term="commences_expires",
             start=date(2025, 3, 1), end=date(2026, 2, 28), invoices="annual",
             usage=[("2025-03", 500, 300), ("2025-09", 500, 410), ("2026-01", 500, 455)]),
        Case("renew_automatically_words", "Renews automatically, the notice window written in words and digits",
             ["renewal"], renew="renews_automatically_words", notice_days=90),
        Case("renew_days_before_notice", "The number of days comes before the word notice", ["renewal"],
             renew="days_notice_first", notice_days=60),
        Case("renew_not_automatic", "No automatic renewal and no notice window", ["renewal", "negation"],
             renew="no_auto_renew"),
        Case("renew_shall_not_auto_renew", "Says the Agreement shall not auto-renew", ["renewal", "negation"],
             renew="shall_not_auto_renew"),
        Case("renew_without_number", "Renews until terminated, no notice period stated", ["renewal"], renew="renews_no_number"),
        Case("trap_breach_notice_first", "A cure period after notice of breach comes before the renewal clause",
             ["renewal", "distractor"], extras_before_renew=["breach"]),
        Case("trap_notices_clause_first", "A boilerplate notices clause with a number of days comes before the renewal clause",
             ["renewal", "distractor"], extras_before_renew=["notices"], renew="renews_automatically_words", notice_days=45),
        Case("uplift_no_more_than", "Price increase capped at a percentage per renewal", ["pricing"], uplift="no_more_than", uplift_pct=7),
        Case("uplift_cpi_cap", "Increase capped at the lesser of an index and a percentage", ["pricing"], uplift="cpi_cap", uplift_pct=4),
        Case("uplift_none", "No price increase clause", ["pricing"], uplift=None),
        Case("seats_named_users", "Seats described as named users", ["usage"], seats="named_users", seat_count=250,
             usage=[("2024-10", 250, 201)], price=60_000),
        Case("seats_quantity_label", "Seats given as a Licensed Quantity line", ["usage"], seats="quantity", seat_count=1000,
             usage=[("2024-04", 1000, 700), ("2024-10", 1000, 640)], price=200_000),
        Case("liability_times_words", "Liability limit written as two (2) times the fees", ["risk"], liability="times_words"),
        Case("liability_decimal", "Liability limit of 1.5x the fees paid", ["risk"], liability="decimal_x", liability_multiple=1.5),
        Case("liability_capped_at_fees", "Liability capped at the total fees paid, no multiple written", ["risk"],
             liability="capped_at_fees", liability_multiple=1),
        Case("liability_absent", "No liability clause", ["risk"], liability=None),
        Case("dpa_separate_addendum", "A separate Data Processing Addendum was signed", ["risk"], dpa="separate_signed"),
        Case("dpa_attached_separately", "A Data Processing Agreement is signed and attached separately", ["risk"], dpa="attached_separately"),
        Case("dpa_not_in_place", "No Data Processing Agreement exists yet", ["risk"], dpa="not_in_place"),
        Case("dpa_absent", "The contract does not mention data processing", ["risk"], dpa=None),
        Case("layout_wrapped_lines", "Baseline wording with hard line breaks like text taken from a PDF", ["layout"], wrap=True),
        Case("layout_wrapped_mixed", "Hard line breaks, words for numbers, a decimal multiple", ["layout"], wrap=True,
             renew="renews_automatically_words", notice_days=30, liability="decimal_x", liability_multiple=2.5,
             date_style="dmy", term="begins_continues"),
        Case("fee_without_invoices", "No invoices file, a late fee is mentioned before the annual fee", ["pricing", "distractor"],
             invoices="none", extras_before_price=["late_fee"], price_style="total_annual", price=96_000),
        Case("fee_million_without_invoices", "No invoices file, the fee is written as $1.2 million", ["pricing"],
             invoices="none", price_style="million", price=1_200_000, seat_count=2000,
             usage=[("2024-10", 2000, 1760)]),
        Case("usage_file_missing", "No usage file: allocated seats come from the contract, the rest is unknown",
             ["usage"], usage=None, seat_count=350, price=70_000),
        Case("usage_rows_unsorted", "Usage rows are not in date order, the newest month is first", ["usage"],
             usage=[("2024-10", 500, 475), ("2024-01", 500, 485), ("2024-04", 500, 492), ("2024-07", 500, 498)]),
        Case("usage_true_up", "The usage file shows more seats than the contract grants", ["usage"],
             seat_count=500, usage=[("2024-07", 500, 498), ("2024-10", 550, 521)]),
        Case("invoices_monthly_cents", "Twelve monthly invoices with cents", ["pricing"], invoices="monthly_cents",
             price=96_000, price_style="total_annual"),
        Case("hard_everything", "Wrapped lines, ISO dates, words, decimal multiple, a missing DPA and a cure period before the renewal clause",
             ["hard"], wrap=True, date_style="iso", term="twelve_months", renew="renews_automatically_words",
             notice_days=30, liability="decimal_x", liability_multiple=1.5, dpa="not_in_place",
             extras_before_renew=["breach"], uplift="cpi_cap", uplift_pct=3, seats="named_users", seat_count=120,
             price=36_000, price_style="usd_words", invoices="monthly",
             usage=[("2024-12", 120, 131), ("2024-06", 120, 90)]),
    ]


def write_case(c: Case, out_dir: pathlib.Path) -> None:
    vendor = f"vendor_{c.case_id}"
    contract_text, sentences = build_contract(c, vendor)
    invoices_text = invoices_csv(c, vendor)
    usage_text = usage_csv(c, vendor)
    expected = expected_for(c, vendor, contract_text, sentences, invoices_text, usage_text)
    case_dir = out_dir / c.case_id
    case_dir.mkdir(parents=True)
    (case_dir / "contract.txt").write_text(contract_text, encoding="utf-8")
    if invoices_text:
        (case_dir / "invoices.csv").write_text(invoices_text, encoding="utf-8")
    if usage_text:
        (case_dir / "usage.csv").write_text(usage_text, encoding="utf-8")
    (case_dir / "expected.json").write_text(json.dumps(expected, indent=2) + "\n", encoding="utf-8")


def generate(out_dir: pathlib.Path) -> int:
    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True)
    all_cases = cases()
    ids = [c.case_id for c in all_cases]
    assert len(ids) == len(set(ids)), "duplicate case ids"
    for c in all_cases:
        write_case(c, out_dir)
    return len(all_cases)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=pathlib.Path, default=CASES_DIR)
    args = parser.parse_args()
    print(f"Wrote {generate(args.out)} cases to {args.out}")
