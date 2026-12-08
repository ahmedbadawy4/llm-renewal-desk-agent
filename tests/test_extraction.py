from datetime import date

import pytest

from src.app.agent import runner


def _fields(text: str):
    return runner._extract_contract_fields_with_evidence(text)


def test_dates_in_several_formats():
    for sentence, start, end in [
        ("Effective January 1, 2024 through December 31, 2024.", date(2024, 1, 1), date(2024, 12, 31)),
        ("Effective 1 July 2024 through 30 June 2025.", date(2024, 7, 1), date(2025, 6, 30)),
        ("Begins on 2024-01-01 and continues until 2024-12-31.", date(2024, 1, 1), date(2024, 12, 31)),
        ("The term commences on Mar 1, 2025 and expires on Feb 28, 2026.", date(2025, 3, 1), date(2026, 2, 28)),
    ]:
        fields, _ = _fields(sentence)
        assert (fields["term_start"], fields["term_end"]) == (start, end), sentence


@pytest.mark.parametrize(
    "sentence, expected",
    [
        ("This Agreement will auto-renew for one-year terms.", True),
        ("This Agreement renews automatically for one-year terms.", True),
        ("This Agreement shall not auto-renew.", False),
        ("This Agreement does not renew automatically.", False),
    ],
)
def test_auto_renew_reads_negation(sentence, expected):
    assert _fields(sentence)[0]["auto_renew"] is expected


def test_no_renewal_language_leaves_auto_renew_unknown():
    assert "auto_renew" not in _fields("The fee is $100 per year.")[0]


def test_notice_window_is_the_one_in_the_renewal_sentence():
    text = (
        "Upon written notice of a material breach, the breaching party has 30 days to cure it.\n\n"
        "Unless either party gives written notice of non-renewal at least ninety (90) days before the end\n"
        "of the term, this Agreement renews."
    )
    fields, evidence = _fields(text)
    assert fields["notice_window_days"] == 90
    assert "ninety (90) days before the end of the term" in evidence["notice_window_days"]


def test_money_with_a_scale_word_and_the_annual_fee_wins_over_other_amounts():
    text = "Late invoices incur $2,500.\n\nThe annual fee is $1.2 million."
    assert _fields(text)[0]["stated_price"] == 1_200_000


def test_liability_decimal_multiple_and_cap_at_fees_paid():
    assert _fields("Vendor's liability shall not exceed 1.5x the fees paid.")[0]["liability_cap_multiple"] == 1.5
    assert _fields("Vendor's liability is capped at the total fees paid.")[0]["liability_cap_multiple"] == 1.0


@pytest.mark.parametrize(
    "sentence, expected",
    [
        ("The parties have executed a Data Processing Agreement (DPA), attached separately.", "present"),
        ("No Data Processing Agreement is in place; the parties will agree a DPA.", "missing"),
    ],
)
def test_dpa_status(sentence, expected):
    assert _fields(sentence)[0]["dpa_status"] == expected


def test_a_percentage_that_is_a_discount_or_interest_is_not_an_uplift():
    text = "Customer receives a 10% discount.\n\nLate payments accrue interest at 1.5% per month."
    assert "uplift_pct" not in _fields(text)[0]


def test_evidence_is_text_of_the_contract():
    from src.app.agent import validators

    text = "1. FEES\nThe annual fee is\n$120,000.\n\n2. TERM\nOther text here."
    _, evidence = _fields(text)
    assert validators.normalize_text(evidence["stated_price"]) in validators.normalize_text(text)


def test_a_long_all_capitals_clause_is_not_taken_for_a_heading():
    text = "THE TOTAL LIABILITY OF THE VENDOR UNDER THIS AGREEMENT SHALL NOT EXCEED 2X THE FEES PAID BY THE CUSTOMER"
    assert _fields(text)[0]["liability_cap_multiple"] == 2.0
