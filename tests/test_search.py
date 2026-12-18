from fastapi.testclient import TestClient

from src.app.main import create_app
from src.app.rag import passage_search

CONTRACT = """SOFTWARE LICENSE AGREEMENT
This Software License Agreement is entered into effective January 1, 2024.

1. TERM AND RENEWAL
This Agreement will auto-renew for successive one-year terms unless either party provides
written notice of non-renewal at least 90 days prior to the expiration date.

2. LICENSE AND SEATS
Customer is licensed for 500 seats of the Software.

4. LIABILITY
Vendor's total liability under this Agreement shall not exceed 2x the annual license fee.
"""


def test_split_passages_joins_wrapped_lines_and_keeps_headings():
    passages = passage_search.split_passages(CONTRACT)
    term = next(p for p in passages if p.heading == "1. TERM AND RENEWAL")
    assert "written notice of non-renewal at least 90 days" in term.text
    assert "\n" not in term.text


def test_search_ranks_the_matching_clause_first():
    hits = passage_search.search_passages(CONTRACT, "liability cap", top_k=3)
    assert hits
    assert hits[0].passage.heading == "4. LIABILITY"
    assert all(h.score > 0 for h in hits)


def test_search_matches_on_the_heading():
    hits = passage_search.search_passages(CONTRACT, "renewal")
    assert hits[0].passage.heading == "1. TERM AND RENEWAL"


def test_search_returns_nothing_when_no_term_matches():
    assert passage_search.search_passages(CONTRACT, "quantum blockchain") == []


def test_search_ignores_stopword_only_difference_and_empty_text():
    assert passage_search.search_passages("", "liability") == []
    assert passage_search.search_passages(CONTRACT, "!!") == []


def test_top_k_limits_results():
    assert len(passage_search.search_passages(CONTRACT, "agreement", top_k=1)) == 1


def test_long_paragraph_is_split_into_passages():
    sentence = "The customer shall pay all fees when due. "
    passages = passage_search.split_passages(sentence * 40)
    assert len(passages) > 1
    assert all(len(p.text) <= 700 for p in passages)


def test_search_endpoint_returns_passages_from_the_bundled_contract():
    client = TestClient(create_app())
    resp = client.get("/search", params={"vendor_id": "vendor_search_test", "query": "liability", "top_k": 2})
    assert resp.status_code == 200
    body = resp.json()
    assert body["vendor_id"] == "vendor_search_test"
    assert body["doc_id"].endswith("sample_contract.pdf")
    assert 1 <= len(body["results"]) <= 2
    assert "2x the annual license fee" in body["results"][0]["text"]
    assert body["results"][0]["heading"] == "4. LIABILITY"


def test_search_endpoint_validates_input():
    client = TestClient(create_app())
    assert client.get("/search", params={"vendor_id": "v", "query": "x"}).status_code == 422
    assert client.get("/search", params={"vendor_id": "v", "query": "fees", "top_k": 99}).status_code == 422
    assert client.get("/search", params={"query": "fees"}).status_code == 422


def test_search_endpoint_404_without_contract_text(monkeypatch):
    from src.app.agent import runner

    monkeypatch.setattr(runner, "load_contract_text", lambda vendor_id, settings: ("contract", ""))
    client = TestClient(create_app())
    assert client.get("/search", params={"vendor_id": "v", "query": "fees"}).status_code == 404
