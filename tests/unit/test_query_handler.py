"""Regression tests for QueryHandler."""

from unittest.mock import create_autospec

from ga4gh.va_spec.base import Condition, DataSet

from disease.database.database import AbstractDatabase
from disease.query import QueryHandler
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
    database.get_normalization_members.return_value = (
        MatchType.CONCEPT_ID,
        [condition],
    )
    database.get_source_metadata.side_effect = {SourceName.DO: do_metadata}.get

    response = QueryHandler(database).normalize("DOID:3908")

    assert response.match_type == MatchType.CONCEPT_ID
    assert response.disease is not None
    assert response.disease.mappings is not None
    assert ncit_mapping in response.disease.mappings
    assert response.source_meta_ == {SourceName.DO: do_metadata}
