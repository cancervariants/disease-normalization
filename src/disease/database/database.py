"""Provide core database classes and helper methods.

Users shouldn't need to interact with the base class directly, but
:py:meth:`~disease.database.database.create_db` is the recommended way to create a
database connection.
"""

import abc
import sys
from collections.abc import Collection, Generator
from contextlib import AbstractContextManager
from enum import StrEnum
from os import environ

import click
from ga4gh.core.models import ConceptMapping
from ga4gh.va_spec.base import Condition, DataSet

from disease.schemas import (
    MatchType,
    RecordType,
    RefType,
    ServiceEnvironment,
    SourceMeta,
    SourceName,
    coding_to_concept_id,
)


class DatabaseException(Exception):  # noqa: N818
    """Create custom class for handling database exceptions"""


class DatabaseInitializationException(DatabaseException):
    """Create custom exception for errors during DB connection initialization."""


class DatabaseReadException(DatabaseException):
    """Create custom exception for lookup/read errors"""


class DatabaseWriteException(DatabaseException):
    """Create custom exception for write errors"""


class AbstractDatabase(abc.ABC):
    """Define a database interface."""

    @abc.abstractmethod
    def __init__(self, db_url: str | None = None, **db_args) -> None:
        """Initialize database instance.

        :param db_url: endpoint URL for the database
        :param db_args: any DB implementation-specific parameters
        :raise DatabaseInitializationException: if initial setup fails
        """

    @abc.abstractmethod
    def list_tables(self) -> list[str]:
        """Return names of tables in database.

        :return: Table names in database
        """

    @staticmethod
    def _check_delete_okay() -> bool:
        """Check that environmental conditions permit DB deletion, and require
        confirmation.

        :raise DatabaseWriteException: if skip confirmation variable is set -- manual
        approval is required.
        """
        if environ.get(AWS_ENV_VAR_NAME, "") == AwsEnvName.PRODUCTION:
            if environ.get(SKIP_AWS_DB_ENV_NAME, "") == "true":
                msg = f"Must unset {SKIP_AWS_DB_ENV_NAME} env variable to enable drop_db()"
                raise DatabaseWriteException(msg)
            return click.confirm("Are you sure you want to delete existing data?")
        return True

    @abc.abstractmethod
    def drop_db(self) -> None:
        """Initiate total teardown of DB. Useful for quickly resetting the entirety of
        the data. Requires manual confirmation.

        :raise DatabaseWriteException: if called in a protected setting with
            confirmation silenced.
        """

    @abc.abstractmethod
    def check_schema_initialized(self) -> bool:
        """Check if database schema is properly initialized.

        :return: True if DB appears to be fully initialized, False otherwise
        """

    @abc.abstractmethod
    def check_tables_populated(self) -> bool:
        """Perform rudimentary checks to see if tables are populated.
        Emphasis is on rudimentary -- if some fiendish element has deleted half of the
        disease aliases, this method won't pick it up. It just wants to see if a few
        critical tables have at least a small number of records.

        :return: True if queries successful, false if DB appears empty
        """

    @abc.abstractmethod
    def initialize_db(self) -> None:
        """Perform all necessary parts of database setup. Should be tolerant of
        existing content -- ie, this method is also responsible for checking whether
        the DB is already set up.

        :raise DatabaseInitializationException: if initialization fails
        """

    @abc.abstractmethod
    def add_source_metadata(self, source_name: SourceName, source: DataSet) -> None:
        """Add new source metadata entry.

        :param source_name: name of source
        :param source: source dataset description
        :raise DatabaseWriteException: if write fails
        """

    @abc.abstractmethod
    def get_source_metadata(self, src_name: str | SourceName) -> SourceMeta | None:
        """Get license, versioning, data lookup, etc information for a source.

        :param src_name: name of the source to get data for
        :return: source metadata, if lookup is successful
        """

    @abc.abstractmethod
    def add_record(
        self,
        disease: Condition,
        src_name: SourceName,
        *,
        supplemental_mappings: list[ConceptMapping] | None = None,
        mapping_negations: list[ConceptMapping] | None = None,
    ) -> None:
        """Add a source-derived record with separately stored supplemental mappings.

        :param disease: source-derived disease record, including source-provided
            mappings only
        :param src_name: name of source for record
        :param supplemental_mappings: supplemental mappings to store separately from the
            source record. Omitted, None, and empty lists mean no curated mappings.
        :param mapping_negations: curated rejections of source assertions.
        """

    @staticmethod
    def _with_supplemental_mappings(
        concept: Condition, supplemental_mappings: list[ConceptMapping]
    ) -> Condition:
        """Return an augmented copy, retaining mappings with distinct provenance."""
        augmented = concept.model_copy(deep=True)
        combined = list(augmented.mappings or [])
        for mapping in supplemental_mappings:
            if mapping not in combined:
                combined.append(mapping.model_copy(deep=True))
        augmented.mappings = combined or None
        return augmented

    @staticmethod
    def _without_negated_mappings(
        concept: Condition, negations: list[ConceptMapping]
    ) -> Condition:
        """Return a copy with matching source assertions filtered out."""
        rejected = {
            (coding_to_concept_id(mapping.coding).lower(), mapping.relation)
            for mapping in negations
        }
        if not rejected:
            return concept
        mappings = [
            mapping
            for mapping in concept.mappings or []
            if (coding_to_concept_id(mapping.coding).lower(), mapping.relation)
            not in rejected
        ]
        return concept.model_copy(update={"mappings": mappings or None})

    def source_update(self, sources: Collection[SourceName]) -> AbstractContextManager:
        """Replace the selected releases atomically on successful context exit."""
        raise NotImplementedError

    def get_source_records(
        self,
        term: str,
        *,
        ref_type: RefType | None = None,
        include_supplemental_mappings: bool = True,
        apply_mapping_negations: bool = True,
        sources: list[SourceName] | None = None,
    ) -> dict[SourceName, dict[MatchType, list[Condition]]]:
        """Return matching source conditions grouped by source and match type.

        Apply mapping filters to individual assertions before deduplicating matches.
        Apply the same mapping view when constructing the returned conditions.

        :param term: search term, including a source concept ID
        :param ref_type: reference type to match, or None for all match types
        :param include_supplemental_mappings: include supplemental assertions
        :param apply_mapping_negations: exclude source assertions rejected by curation
        :param sources: restrict matches to these sources, or None for all sources
        :return: matching conditions, or an empty dict if no records match
        """
        raise NotImplementedError

    def get_normalization_peers(self, concept_id: str) -> list[Condition]:
        """Return each other member of the source concept's normalization group once.

        Follow exact-match XREFs in either direction between loaded concepts,
        including transitive links. Include supplemental mappings and apply
        negations both when determining membership and in returned conditions.

        :param concept_id: source concept ID selected from get_source_records
        :return: peers excluding the supplied concept, or [] for a singleton
            or an unloaded concept
        """
        raise NotImplementedError

    @abc.abstractmethod
    def get_all_concept_ids(self, source: SourceName | None = None) -> set[str]:
        """Retrieve all available concept IDs for use in generating normalized records.

        :param source: optionally, just get all IDs for a specific source
        :return: Set of concept IDs as strings.
        """

    @abc.abstractmethod
    def get_all_records(
        self,
        record_type: RecordType = RecordType.SOURCE,
        *,
        include_supplemental_mappings: bool = False,
        apply_mapping_negations: bool = False,
    ) -> Generator[tuple[SourceName, Condition], None, None]:
        """Retrieve source records or aggregate published groups.

        :param record_type: select source records or normalized groups.
        :param include_supplemental_mappings: include supplemental assertions in
            source records.
        :param apply_mapping_negations: exclude rejected assertions from source
            records. Normalized groups always use the augmented mapping view.
        :return: Pairs of owning source and condition. For normalized groups,
            the source owns the primary coding.
        """

    @abc.abstractmethod
    def delete_source(self, src_name: SourceName) -> None:
        """Delete all data for a source. Use when updating source data.

        :param src_name: name of source to delete
        :raise DatabaseReadException: if DB client requires separate read calls and
            encounters a failure in the process
        :raise DatabaseWriteException: if deletion call fails
        """

    @abc.abstractmethod
    def complete_write_transaction(self) -> None:
        """Conclude transaction or batch writing if relevant."""

    @abc.abstractmethod
    def close_connection(self) -> None:
        """Perform any manual connection closure procedures if necessary."""


# can be set to either `Dev`, `Staging`, or `Prod`
# ONLY set when wanting to access aws instance
AWS_ENV_VAR_NAME = "DISEASE_NORM_ENV"

# Set to "true" if want to skip db confirmation check. Should ONLY be used for
# deployment needs
SKIP_AWS_DB_ENV_NAME = "SKIP_AWS_CONFIRMATION"


class AwsEnvName(StrEnum):
    """AWS environment name that is being used"""

    DEVELOPMENT = ServiceEnvironment.DEV.value
    STAGING = ServiceEnvironment.STAGING.value
    PRODUCTION = ServiceEnvironment.PROD.value


VALID_AWS_ENV_NAMES = {v.value for v in AwsEnvName.__members__.values()}


def confirm_aws_db_use(env_name: str) -> None:
    """Check to ensure that AWS instance should actually be used."""
    if click.confirm(
        f"Are you sure you want to use the AWS {env_name} database?", default=False
    ):
        click.echo(f"***DISEASE AWS {env_name.upper()} DATABASE IN USE***")
    else:
        click.echo("Exiting.")
        sys.exit()


def create_db(
    db_url: str | None = None, aws_instance: bool = False
) -> AbstractDatabase:
    """Create a DynamoDB connection.

    :param db_url: endpoint URL for a local DynamoDB-compatible database
    :param aws_instance: defer endpoint selection to the DynamoDB client configuration
    :return: constructed database instance
    """
    from disease.database.dynamodb import DynamoDbDatabase  # noqa: PLC0415

    if AWS_ENV_VAR_NAME in environ or aws_instance:
        return DynamoDbDatabase()
    return DynamoDbDatabase(db_url)
