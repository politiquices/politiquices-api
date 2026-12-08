"""SPARQL injection: user input pasted into the query text.

Found in the 2026-12 security audit: GET /relationships/Q1/ent1_opposes_ent2/Q2/2100||true/2100
turned FILTER(YEAR(?date)>=2100 ...) into an always-true filter and returned results that
should not exist. Two barriers now: main.py answers bad input with a 422, and sparql.py
refuses to build a query from it anyway (ValueError) -- both are tested here, with
query_sparql replaced so no SPARQL endpoint is needed.
"""

import pytest
from fastapi.testclient import TestClient

import cache
import sparql

INJECTIONS = ["2100||true", "2020)", "2020 } UNION { ?s ?p ?o", "20 20", "", "１９９４", "-2020", "2020.0"]


@pytest.fixture
def no_endpoint(monkeypatch):
    """Record every query instead of sending it; answer with no results."""
    sent = []

    def fake_query_sparql(query, endpoint, max_retries=5):  # pylint: disable=unused-argument
        sent.append(query)
        return {"results": {"bindings": []}}

    monkeypatch.setattr(sparql, "query_sparql", fake_query_sparql)
    return sent


@pytest.fixture
def client(no_endpoint):  # pylint: disable=redefined-outer-name,unused-argument
    # main.py queries SPARQL at import time (latest parties, default network) and logs
    # stats from the json caches; with the endpoint faked, only the stats keys may be
    # missing (CI runs with the stub cache from conftest.py).
    for key in ("nr_all_relationships", "nr_all_articles", "nr_all_relationships_sentiment"):
        cache.stats.setdefault(key, 0)
    import main  # pylint: disable=import-outside-toplevel

    return TestClient(main.app)


class TestGuards:
    @pytest.mark.parametrize("value", ["1994", "2026", 2026])
    def test_year_accepts_four_digits(self, value):
        assert sparql._checked_year(value) == int(value)

    @pytest.mark.parametrize("value", INJECTIONS + [None, "99999"])
    def test_year_rejects_anything_else(self, value):
        with pytest.raises(ValueError):
            sparql._checked_year(value)

    def test_wiki_ids_builds_values_body(self):
        assert sparql._wiki_ids(["Q1", "Q610788"]) == "wd:Q1 wd:Q610788"

    @pytest.mark.parametrize("bad", ["Q1 }", "Q1> . ?s ?p ?o", "q1", "Q", "Q1\n", "", None])
    def test_wiki_ids_rejects_anything_else(self, bad):
        with pytest.raises(ValueError):
            sparql._wiki_ids(["Q1", bad])

    @pytest.mark.parametrize("ok", ["", "wd:Q1", "wd:Q1 wd:Q22 wd:Q333"])
    def test_values_body_accepts_wd_ids(self, ok):
        assert sparql._values_body(ok) == ok

    @pytest.mark.parametrize("bad", ["wd:Q1 }", "wd:Q1  wd:Q2", " wd:Q1", "wd:Q1 } UNION {", "Q1"])
    def test_values_body_rejects_anything_else(self, bad):
        with pytest.raises(ValueError):
            sparql._values_body(bad)


class TestQueryFunctionsRefuseInjection:
    """Second barrier: even when called directly, no query is built from bad input."""

    @pytest.mark.parametrize("bad", INJECTIONS)
    def test_relationship_functions(self, no_endpoint, bad):  # pylint: disable=redefined-outer-name
        calls = [
            lambda: sparql.get_relationship_between_two_persons("Q1", "Q2", "all_sentiment", bad, "2020"),
            lambda: sparql.get_relationship_between_two_persons("Q1", "Q2", "all_sentiment", "1994", bad),
            lambda: sparql.get_relationship_between_party_and_person("Q1", "Q2", "all_sentiment", bad, "2020"),
            lambda: sparql.get_relationship_between_person_and_party("Q1", "Q2", "all_sentiment", "1994", bad),
            lambda: sparql.get_relationship_between_parties("wd:Q1", "wd:Q2", "all_sentiment", bad, "2020"),
            lambda: sparql.get_timeline_personalities(["Q1"], False, False, bad, "2020"),
        ]
        for call in calls:
            with pytest.raises(ValueError):
                call()
        assert not any(bad and bad in q for q in no_endpoint)

    def test_timeline_refuses_bad_wiki_id(self, no_endpoint):  # pylint: disable=redefined-outer-name
        with pytest.raises(ValueError):
            sparql.get_timeline_personalities(["Q1", "Q2} UNION {?s ?p ?o"], False, False, "1994", "2020")
        assert not no_endpoint

    def test_parties_refuse_bad_values_body(self, no_endpoint):  # pylint: disable=redefined-outer-name
        with pytest.raises(ValueError):
            sparql.get_relationship_between_parties("wd:Q1 } UNION {", "wd:Q2", "all_sentiment", "1994", "2020")
        assert not no_endpoint

    def test_valid_input_builds_the_expected_filter(self, no_endpoint):  # pylint: disable=redefined-outer-name
        sparql.get_timeline_personalities(["Q1", "Q2"], False, False, "1994", "2020")
        assert "VALUES ?person {wd:Q1 wd:Q2}" in no_endpoint[-1]
        assert "YEAR(?date)>=1994 && YEAR(?date)<=2020" in no_endpoint[-1]


class TestApiRejectsInjection:
    """First barrier: the API answers 422 before any query is built."""

    @pytest.mark.parametrize("bad", ["2100||true", "2020)", "20x0", "99999"])
    def test_relationships_path_years(self, client, bad):  # pylint: disable=redefined-outer-name
        r = client.get(f"/relationships/Q1/ent1_opposes_ent2/Q2/{bad}/2020")
        assert r.status_code in (404, 422)  # a "/" or "?" in the value can't reach the route at all
        r = client.get(f"/relationships/Q1/ent1_opposes_ent2/Q2/1994/{bad}")
        assert r.status_code in (404, 422)

    def test_relationships_rel_type_is_anchored(self, client):  # pylint: disable=redefined-outer-name
        r = client.get("/relationships/Q1/xent1_opposes_ent2y/Q2/1994/2020")
        assert r.status_code == 422

    @pytest.mark.parametrize("param", ["start", "end"])
    def test_queries_years(self, client, param):  # pylint: disable=redefined-outer-name
        params = {"ent1": "Q1", "ent2": "Q2", "rel_type": "all_sentiment", "start": "1994", "end": "2020"}
        params[param] = "2100||true"
        assert client.get("/queries", params=params).status_code == 422

    def test_queries_rel_type(self, client):  # pylint: disable=redefined-outer-name
        params = {"ent1": "Q1", "ent2": "Q2", "rel_type": "x') || true || ('", "start": "1994", "end": "2020"}
        assert client.get("/queries", params=params).status_code == 422

    @pytest.mark.parametrize("path", ["/timeline/", "/timeline/raw"])
    def test_timeline_years(self, client, path):  # pylint: disable=redefined-outer-name
        params = {"q": ["Q1"], "selected": False, "sentiment": True, "start": "2100||true", "end": "2020"}
        assert client.get(path, params=params).status_code == 422

    @pytest.mark.parametrize("path", ["/timeline/", "/timeline/raw"])
    def test_timeline_bad_wiki_id(self, client, path):  # pylint: disable=redefined-outer-name
        params = {
            "q": ["Q1", "Q2} UNION {?s ?p ?o"],
            "selected": False,
            "sentiment": True,
            "start": "1994",
            "end": "2020",
        }
        assert client.get(path, params=params).status_code == 422

    @pytest.mark.parametrize("path", ["/timeline/", "/timeline/raw"])
    def test_timeline_too_many_ids(self, client, path):  # pylint: disable=redefined-outer-name
        params = {
            "q": [f"Q{i}" for i in range(201)],
            "selected": False,
            "sentiment": True,
            "start": "1994",
            "end": "2020",
        }
        assert client.get(path, params=params).status_code == 422

    @pytest.mark.parametrize("path", ["/timeline/", "/timeline/raw"])
    def test_timeline_valid_request_still_works(self, client, path):  # pylint: disable=redefined-outer-name
        params = {"q": ["Q1", "Q2"], "selected": False, "sentiment": True, "start": "1994", "end": "2020"}
        assert client.get(path, params=params).status_code == 200

    def test_relationships_valid_request_still_works(self, client):  # pylint: disable=redefined-outer-name
        assert client.get("/relationships/Q1/ent1_opposes_ent2/Q2/1994/2020").status_code == 200


@pytest.mark.parametrize("path", ["/docs", "/redoc", "/openapi.json"])
def test_api_docs_are_not_public(client, path):  # pylint: disable=redefined-outer-name
    assert client.get(path).status_code == 404
