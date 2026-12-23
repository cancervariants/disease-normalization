"""Regression tests for QueryHandler."""

from unittest.mock import create_autospec

from ga4gh.va_spec.base import Condition, DataSet

from disease.database.database import AbstractDatabase
from disease.query import QueryHandler, select_best_match
from disease.schemas import (
    DataLicenseAttributes,
    MatchType,
    SourceDataSet,
    SourceMeta,
    SourceName,
)


def test_normalize_preserves_mapping_when_source_metadata_is_missing(
    source_diseases: dict[str, Condition], sources: dict[str, DataSet]
):
    """A surviving DO condition retains its NCIt mapping without NCIt metadata."""
    condition = source_diseases["DOID:3908"]
    assert condition.mappings is not None
    ncit_mapping = next(
        mapping for mapping in condition.mappings if mapping.coding.id == "ncit:C2926"
    )
    dataset = SourceDataSet.model_validate(sources[SourceName.DO].model_dump())
    do_metadata = SourceMeta(
        data_license=dataset.license.name,
        data_license_url=dataset.get_data_license_url(),
        version=dataset.version,
        data_url=dataset.get_data_url(),
        rdp_url=dataset.get_rdp_url(),
        data_license_attributes=DataLicenseAttributes(
            **dataset.get_license_attributes()
        ),
    )
    database = create_autospec(AbstractDatabase, instance=True)
    database.get_source_records.return_value = {
        SourceName.DO: {MatchType.CONCEPT_ID: [condition]}
    }
    database.get_normalization_peers.return_value = []
    database.get_source_metadata.side_effect = {SourceName.DO: do_metadata}.get

    response = QueryHandler(database).normalize("DOID:3908")

    assert response.match_type == MatchType.CONCEPT_ID
    assert response.disease is not None
    assert response.disease.mappings is not None
    assert ncit_mapping in response.disease.mappings
    assert response.source_meta_ == {SourceName.DO: do_metadata}


def test_select_best_match(source_diseases):
    """Match strength precedes source priority, then ascending concept ID."""
    do = source_diseases["DOID:3908"]
    ncit = source_diseases["ncit:C3270"]
    other = source_diseases["ncit:C8091"]
    matches = {
        SourceName.DO: {MatchType.LABEL: [do]},
        SourceName.NCIT: {MatchType.ALIAS: [other, ncit]},
    }
    assert select_best_match(matches) == (MatchType.LABEL, do)
    mappings = {MatchType.RELATED_MAPPING: [other], MatchType.EXACT_MAPPING: [ncit]}
    assert select_best_match({SourceName.NCIT: mappings}) == (
        MatchType.EXACT_MAPPING,
        ncit,
    )
    matches[SourceName.NCIT] = {MatchType.LABEL: [other, ncit]}
    assert select_best_match(matches) == (MatchType.LABEL, ncit)


def test_normalize_no_match():
    """Skip the membership read when no reference matches."""
    database = create_autospec(AbstractDatabase, instance=True)
    database.get_source_records.return_value = {}
    response = QueryHandler(database).normalize("unknown")
    assert response.match_type == MatchType.NO_MATCH
    assert response.disease is None
    database.get_normalization_peers.assert_not_called()
