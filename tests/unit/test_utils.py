"""Test exports from source and normalized conditions."""

from disease.schemas import RecordType, SourceName
from disease.utils import get_term_mappings


def test_get_term_mappings_ncit(mock_db, source_diseases):
    mock_db.get_all_records.return_value = [
        (SourceName.DO, source_diseases["DOID:3908"]),
        (SourceName.NCIT, source_diseases["ncit:C167370"]),
    ]
    assert list(get_term_mappings(mock_db, SourceName.NCIT)) == [
        {
            "concept_id": "ncit:C167370",
            "label": "Skin Myoepithelioma",
            "aliases": ["Cutaneous Myoepithelioma"],
            "xrefs": [],
        }
    ]
    mock_db.get_all_records.assert_called_once_with(record_type=RecordType.SOURCE)


def test_get_term_mappings_merger(mock_db, expected_normalized_diseases):
    condition = expected_normalized_diseases["normalize.disease.ncit:C3270"]
    mock_db.get_all_records.return_value = [(SourceName.NCIT, condition)]
    (result,) = get_term_mappings(mock_db, RecordType.MERGER)
    mock_db.get_all_records.assert_called_once_with(record_type=RecordType.MERGER)
    assert result["concept_id"] == "ncit:C3270"
    assert result["label"] == "Neuroblastoma"
    assert "mondo:0005072" in result["xrefs"]


def test_get_term_mappings_cancer(mock_db, source_diseases):
    mock_db.get_all_records.return_value = [
        (SourceName.DO, source_diseases["DOID:3908"]),
        (SourceName.NCIT, source_diseases["ncit:C3270"]),
    ]
    (result,) = get_term_mappings(mock_db, RecordType.SOURCE, cancer_only=True)
    assert result["concept_id"] == "DOID:3908"
    assert result["xrefs"] == [
        "ncit:C2926",
        "efo:0003060",
        "umls:C0007131",
        "mesh:D002289",
        "kegg.disease:05223",
    ]
