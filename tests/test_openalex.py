import json
from email.message import Message
from io import BytesIO
from pathlib import Path
import sys
import unittest
from urllib.error import HTTPError
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lci-factor-skill" / "scripts"))
import openalex


def work(identity, title, doi=None, **fields):
    return {
        "id": f"https://openalex.org/{identity}",
        "title": title,
        "doi": f"https://doi.org/{doi}" if doi else None,
        "publication_year": 2024,
        **fields,
    }


class OpenAlexTests(unittest.TestCase):
    def test_doi_normalization_and_validation(self):
        self.assertEqual(openalex.normalize_doi("HTTPS://doi.org/10.1234/A%23B?utm=x"), "10.1234/a#b")
        self.assertEqual(openalex.normalize_doi(" DOI: 10.1234/AbC "), "10.1234/abc")
        with self.assertRaises(ValueError):
            openalex.normalize_doi("https://example.org/10.1234/foo")

    def test_default_search_retains_only_open_pdf_links_and_rank_signals(self):
        closed = {"is_oa": False, "pdf_url": "https://example.org/closed.pdf"}
        opened = {
            "is_oa": True,
            "pdf_url": "https://example.org/open.pdf",
            "landing_page_url": "https://example.org/article",
            "version": "acceptedVersion",
            "license": "cc-by",
        }
        results = [
            work("W1", "A systematic review of steel LCA", type="review"),
            work("W2", "Life cycle inventory of steel", "10.1234/A",
                 best_oa_location=opened, locations=[closed, opened],
                 open_access={"is_oa": True, "oa_status": "green"},
                 abstract_inverted_index={"Supporting": [0], "Information": [1]}),
        ]
        with patch.object(openalex, "_get_json", return_value={"results": results}) as request:
            docs, logs = openalex.discover(queries=["steel LCA"], dois=[], limit=1, from_year=2020)
        self.assertEqual(docs[0]["doi"], "10.1234/a")
        self.assertEqual(docs[0]["open_pdf_locations"], [{
            "url": opened["pdf_url"], "version": "acceptedVersion", "license": "cc-by",
        }])
        self.assertEqual(docs[0]["relevance_tags"], ["lci_data", "possible_supplement"])
        self.assertEqual(docs[0]["open_access"], "green")
        self.assertEqual(logs[0]["query"], "steel LCA")
        self.assertEqual(logs[0]["count"], 2)
        self.assertIn("from_publication_date:2020-01-01", request.call_args.args[1]["filter"])
        self.assertIsNone(request.call_args.args[2])

    def test_doi_failure_continues_and_keeps_explicit_input_and_queries(self):
        hit = work("W1", "Steel process LCI", "10.1234/good")
        with patch.object(openalex, "_get_json", side_effect=[
            openalex.OpenAlexError("openalex_http_404", 404), hit, {"results": [hit]},
        ]):
            docs, logs = openalex.discover(
                queries=["steel"], dois=["10.1234/missing", "10.1234/good", "DOI:10.1234/GOOD"],
                limit=1,
            )
        self.assertEqual([doc["doi"] for doc in docs], ["10.1234/missing", "10.1234/good"])
        self.assertEqual(docs[0]["metadata_status"], "not_found")
        self.assertEqual(docs[1]["queries"], ["steel"])
        self.assertEqual([log["status"] for log in logs], ["not_found", "ok", "ok"])

    def test_title_year_fallback_does_not_merge_distinct_dois(self):
        results = [
            work("W1", "Steel: life-cycle inventory"),
            work("W2", "STEEL life cycle inventory", "10.1234/first"),
            work("W3", "Steel life cycle inventory", "10.1234/second"),
        ]
        with patch.object(openalex, "_get_json", return_value={"results": results}):
            docs, _ = openalex.discover(queries=["steel"], dois=[], limit=5)
        self.assertEqual({doc["doi"] for doc in docs}, {None, "10.1234/first", "10.1234/second"})
        with patch.object(openalex, "_get_json", return_value={"results": results[:2]}):
            docs, _ = openalex.discover(queries=["steel"], dois=[], limit=5)
        self.assertEqual([doc["doi"] for doc in docs], ["10.1234/first"])

    def test_partial_search_keeps_first_page_and_records_later_failure(self):
        records = [work(f"W{i}", f"Steel process {i}") for i in range(100)]
        with patch.object(openalex, "_get_json", side_effect=[
            {"results": records, "meta": {"count": 250}},
            openalex.OpenAlexError("openalex_http_429", 429),
        ]) as request:
            docs, logs = openalex.discover(queries=["steel"], dois=[], limit=110)
        self.assertEqual(len(docs), 100)
        self.assertEqual(request.call_args.args[1]["page"], 2)
        self.assertEqual(logs[0]["status"], "partial")
        self.assertEqual(logs[0]["reason"], "openalex_http_429")

    def test_bounded_retry_uses_secret_header_and_not_url(self):
        headers = Message()
        headers["Retry-After"] = "1"
        rate_limit = HTTPError("https://api.openalex.org/works", 429, "limited", headers, BytesIO())
        with patch.object(openalex, "urlopen", side_effect=[rate_limit, BytesIO(b'{"results": []}')]) as send:
            with patch.object(openalex, "sleep") as wait:
                result = openalex._get_json("/works", {"search": "LCI"}, "test-secret")
        self.assertEqual(result, {"results": []})
        self.assertEqual(send.call_count, 2)
        wait.assert_called_once_with(1)
        request = send.call_args.args[0]
        self.assertNotIn("test-secret", request.full_url)
        self.assertEqual(request.get_header("Authorization"), "Bearer test-secret")
        self.assertNotIn("Authorization", request.headers)
        self.assertNotIn("test-secret", json.dumps(result))


if __name__ == "__main__":
    unittest.main()
