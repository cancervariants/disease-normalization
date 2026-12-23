"""Test end-to-end results of data ingest to querying"""

from datetime import datetime

import pytest
from ga4gh.va_spec.base import Condition

from disease.database import AbstractDatabase
from disease.query import QueryHandler
from disease.schemas import MatchType, SourceName


@pytest.fixture(scope="module")
def query_handler(populated_db: AbstractDatabase) -> QueryHandler:
    """Build query handler test fixture"""
    return QueryHandler(populated_db)


@pytest.fixture
def compare_disease(model_diff):
    """Verify correctness of returned Disease core object against test fixture."""

    def compare(response, expected):
        diff = model_diff(expected, response.disease)
        assert diff == {}, diff.pretty()

    return compare


def test_query(query_handler: QueryHandler):
    """Test that query returns properly-structured response."""
    resp = query_handler.search("Neuroblastoma")
    assert resp.query == "Neuroblastoma"
    matches = resp.source_matches
    assert isinstance(matches, dict)
    assert len(matches) == 5
    ncit = matches["NCIt"]
    (record,) = ncit.matches[MatchType.LABEL]
    assert isinstance(record, Condition)
    assert record.name == "Neuroblastoma"


@pytest.mark.parametrize("term", ["  ", "this-will-not-normalize"])
def test_empty_search(query_handler: QueryHandler, term: str):
    response = query_handler.search(term)
    assert set(response.source_matches) == set(SourceName)
    for source in response.source_matches.values():
        assert source.matches == {}
        assert source.source_meta_.version


def test_normalize_query(
    query_handler: QueryHandler,
    expected_normalized_diseases: dict[str, Condition],
    compare_disease,
):
    response = query_handler.normalize("Neuroblastoma")
    assert response.match_type == MatchType.LABEL
    assert response.warnings is None
    compare_disease(
        response, expected_normalized_diseases["normalize.disease.ncit:C3270"]
    )
    assert len(response.source_meta_) == 4
    assert SourceName.NCIT in response.source_meta_
    assert SourceName.DO in response.source_meta_
    assert SourceName.MONDO in response.source_meta_
    assert SourceName.ONCOTREE in response.source_meta_

    response = query_handler.normalize("MAFD2")
    assert response.match_type == MatchType.ALIAS
    assert response.warnings is None
    compare_disease(
        response, expected_normalized_diseases["normalize.disease.mondo:0010648"]
    )
    assert len(response.source_meta_) == 2
    assert SourceName.MONDO in response.source_meta_


def test_normalize_non_mondo(
    query_handler: QueryHandler,
    expected_normalized_diseases: dict[str, Condition],
    compare_disease,
):
    """Test that normalize endpoint returns records not in Mondo groups."""
    response = query_handler.normalize("Skin Myoepithelioma")
    assert response.match_type == MatchType.LABEL
    assert len(response.source_meta_) == 1
    compare_disease(
        response, expected_normalized_diseases["normalize.disease.ncit:C167370"]
    )
    assert SourceName.NCIT in response.source_meta_

    response = query_handler.normalize("Cutaneous Myoepithelioma")
    assert response.match_type == MatchType.ALIAS
    assert len(response.source_meta_) == 1
    compare_disease(
        response, expected_normalized_diseases["normalize.disease.ncit:C167370"]
    )
    assert SourceName.NCIT in response.source_meta_

    for concept_id in ("ncit:C167370", "NCIT:c167370"):
        response = query_handler.normalize(concept_id)
        assert response.match_type == MatchType.CONCEPT_ID
        assert response.warnings is None
        assert len(response.source_meta_) == 1
        compare_disease(
            response, expected_normalized_diseases["normalize.disease.ncit:C167370"]
        )
        assert SourceName.NCIT in response.source_meta_

    response = query_handler.normalize("orphanet:635")
    assert response.match_type == MatchType.RELATED_MAPPING
    assert len(response.source_meta_) == 4
    compare_disease(
        response, expected_normalized_diseases["normalize.disease.ncit:C3270"]
    )
    assert SourceName.NCIT in response.source_meta_
    assert SourceName.DO in response.source_meta_
    assert SourceName.MONDO in response.source_meta_
    assert SourceName.ONCOTREE in response.source_meta_


def test_service_meta(query_handler: QueryHandler):
    """Test service meta info in response."""
    test_query = "glioma"

    response = query_handler.search(test_query)
    service_meta = response.service_meta_
    assert service_meta.name == "disease-normalizer"
    assert service_meta.version
    assert isinstance(service_meta.response_datetime, datetime)
    assert service_meta.url == "https://github.com/cancervariants/disease-normalization"

    response = query_handler.normalize(test_query)
    service_meta = response.service_meta_
    assert service_meta.name == "disease-normalizer"
    assert service_meta.version
    assert isinstance(service_meta.response_datetime, datetime)
    assert service_meta.url == "https://github.com/cancervariants/disease-normalization"

    response = query_handler.search("this-will-not-normalize")
    service_meta = response.service_meta_
    assert service_meta.name == "disease-normalizer"
    assert service_meta.version
    assert isinstance(service_meta.response_datetime, datetime)
    assert service_meta.url == "https://github.com/cancervariants/disease-normalization"

    response = query_handler.normalize("this-will-not-normalize")
    service_meta = response.service_meta_
    assert service_meta.name == "disease-normalizer"
    assert service_meta.version
    assert isinstance(service_meta.response_datetime, datetime)
    assert service_meta.url == "https://github.com/cancervariants/disease-normalization"
