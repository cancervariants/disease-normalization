from pathlib import Path

from ga4gh.va_spec.base import Condition, DataSet

from disease.database import AbstractDatabase
from disease.etl.omim import OMIM
from disease.schemas import SourceName


def test_omim_etl(
    model_diff,
    mock_db_class: type[AbstractDatabase],
    test_data_dir: Path,
    source_diseases: dict[str, Condition],
    sources: dict[str, DataSet],
):
    db = mock_db_class()
    etl = OMIM(db, test_data_dir / "omim")
    etl.perform_etl(use_existing=True)

    added_records = db._added_records
    for id_key in ("MIM:309200", "MIM:613065", "MIM:247640"):
        expected = source_diseases[id_key]
        assert (
            model_diff(
                added_records[id_key],
                expected,
                report_repetition=True,
            )
            == {}
        )

    assert len(db._added_sources) == 1
    assert (
        model_diff(
            db._added_sources[SourceName.OMIM],
            sources[SourceName.OMIM],
        )
        == {}
    )
