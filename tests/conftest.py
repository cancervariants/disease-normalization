"""Pytest tst config tools."""

import json
import logging
import os
from collections.abc import Generator
from pathlib import Path
from typing import get_args, get_origin
from unittest.mock import create_autospec

import pytest
from deepdiff import DeepDiff
from ga4gh.va_spec.base import Condition, DataSet
from pydantic import BaseModel

from disease.config import get_config
from disease.database.database import AWS_ENV_VAR_NAME, AbstractDatabase, create_db
from disease.etl.base import Base
from disease.query import QueryHandler
from disease.schemas import (
    SourceName,
)

_logger = logging.getLogger(__name__)


def _normalize_optional_lists(value):
    if isinstance(value, BaseModel):
        updates = {}
        for name, field in type(value).model_fields.items():
            member = getattr(value, name)
            types = get_args(field.annotation)
            if (
                isinstance(member, list)
                and not member
                and type(None) in types
                and any(get_origin(option) is list for option in types)
            ):
                updates[name] = None
            else:
                updates[name] = _normalize_optional_lists(member)
        return value.model_copy(update=updates)
    if isinstance(value, list):
        return [_normalize_optional_lists(item) for item in value]
    if isinstance(value, dict):
        return {key: _normalize_optional_lists(item) for key, item in value.items()}
    return value


@pytest.fixture(scope="session")
def model_diff():
    """Compare models while treating empty and null optional lists as equivalent."""

    def compare(expected, actual, *, report_repetition=False):
        return DeepDiff(
            _normalize_optional_lists(expected),
            _normalize_optional_lists(actual),
            ignore_order=True,
            report_repetition=report_repetition,
        )

    return compare


def pytest_addoption(parser):
    """Add custom commands to pytest invocation.
    See https://docs.pytest.org/en/7.1.x/reference/reference.html#parser
    """
    parser.addoption(
        "--verbose-logs",
        action="store_true",
        default=False,
        help="show noisy module logs",
    )


def pytest_configure(config):
    """Configure pytest setup."""
    if not config.getoption("--verbose-logs"):
        logging.getLogger("botocore").setLevel(logging.ERROR)
        logging.getLogger("boto3").setLevel(logging.ERROR)
        logging.getLogger("urllib3.connectionpool").setLevel(logging.ERROR)


@pytest.fixture(scope="session")
def test_data_dir() -> Path:
    """Provide Path instance pointing to test data directory"""
    return Path(__file__).parent / "data"


def pytest_sessionstart():
    """Wipe DB before testing if in test environment."""
    if get_config().test:
        if os.environ.get(AWS_ENV_VAR_NAME):
            msg = f"Cannot have both DISEASE_NORM_TEST and {AWS_ENV_VAR_NAME} set."
            raise AssertionError(msg)
        db = create_db()
        db.drop_db()
        db.initialize_db()


@pytest.fixture(scope="session")
def is_test_env():
    """If true, currently in test environment (i.e. okay to overwrite DB). Downstream
    users should also make sure to check if in a production environment.

    Provided here to be accessible directly within test modules.
    """
    return get_config().test


@pytest.fixture(scope="module")
def database():
    """Provide a database instance to be used by tests."""
    db = create_db()
    yield db
    db.close_connection()


@pytest.fixture(scope="module")
def test_source(database: AbstractDatabase, is_test_env: bool, test_data_dir: Path):
    """Provide query endpoint for testing sources. If DISEASE_NORM_TEST is set, will try to
    load DB from test data.

    :param database: test database instance
    :param is_test_env: if true, load from test data
    :return: factory function that takes an ETL class instance and returns a query
    endpoint.
    """

    def test_source_factory(EtlClass: Base):  # noqa: N803
        if is_test_env:
            _logger.debug("Reloading DB with data from %s", test_data_dir)
            test_class = EtlClass(database, test_data_dir / EtlClass.__name__.lower())
            test_class.perform_etl(use_existing=True)

        class QueryGetter:
            def __init__(self):
                self.query_handler = QueryHandler(database)
                self._src_name = EtlClass.__name__

            def search(self, query_str: str):
                resp = self.query_handler.search(query_str, incl=self._src_name)
                return resp.source_matches[self._src_name]

        return QueryGetter()

    return test_source_factory


@pytest.fixture
def mock_db():
    """Capture ETL writes using the current database interface."""
    db = create_autospec(AbstractDatabase, instance=True)
    db._added_records = {}
    db._added_sources = {}
    db._added_supplemental_mappings = {}
    db._added_mapping_negations = {}

    def add_record(
        disease, src_name, *, supplemental_mappings=None, mapping_negations=None
    ):
        db._added_records[disease.id] = disease
        db._added_supplemental_mappings[disease.id] = supplemental_mappings or []
        db._added_mapping_negations[disease.id] = mapping_negations or []

    db.add_record.side_effect = add_record
    db.add_source_metadata.side_effect = db._added_sources.__setitem__
    return db


@pytest.fixture
def source_diseases(test_data_dir: Path) -> dict[str, Condition]:
    with (test_data_dir / "source_diseases.json").open() as f:
        data = json.load(f)
    return {k: Condition(**v) for k, v in data.items()}


@pytest.fixture
def expected_normalized_diseases(test_data_dir: Path) -> dict[str, Condition]:
    with (test_data_dir / "expected_normalized_diseases.json").open() as f:
        data = json.load(f)
    return {k: Condition(**v) for k, v in data.items()}


@pytest.fixture
def merged_groups() -> dict[str, list[str]]:
    return {
        "normalize.disease.ncit:C167370": ["ncit:C167370"],
        "normalize.disease.ncit:C3270": [
            "ncit:C3270",
            "mondo:0005072",
            "DOID:769",
            "oncotree:NBL",
        ],
        "normalize.disease.ncit:C2926": [
            "ncit:C2926",
            "mondo:0005233",
            "DOID:3908",
            "oncotree:NSCLC",
        ],
        "normalize.disease.ncit:C35424": ["ncit:C35424", "mondo:0002083", "DOID:1703"],
        "normalize.disease.ncit:C8091": ["ncit:C8091", "mondo:0003587", "DOID:5695"],
        "normalize.disease.ncit:C9012": ["ncit:C9012", "mondo:0004099", "DOID:7079"],
        "normalize.disease.mondo:0010648": ["mondo:0010648", "MIM:309200"],
    }


@pytest.fixture
def sources(test_data_dir: Path) -> dict[str, DataSet]:
    with (test_data_dir / "sources.json").open() as f:
        data = json.load(f)
    return {SourceName(k): DataSet(**v) for k, v in data.items()}


@pytest.fixture
def db() -> Generator[AbstractDatabase, None, None]:
    """A real live db instance (gets overwritten immediately)"""
    db_instance = create_db()
    try:
        db_instance.drop_db()
        db_instance.initialize_db()
        yield db_instance
    finally:
        db_instance.drop_db()
