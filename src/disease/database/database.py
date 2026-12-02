"""Provide core database classes and helper methods.

Users shouldn't need to interact with the base class directly, but
:py:meth:`~disease.database.database.create_db` is the recommended way to create a
database connection.
"""

import abc
import sys
from collections.abc import Generator
from enum import StrEnum
from os import environ
from pathlib import Path

import click
from ga4gh.core.models import ConceptMapping
from ga4gh.va_spec.base import Condition, DataSet

from disease.config import get_config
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

        Generally, implementing classes should be able to construct a connection by
        something like a libpq URL. Any additional arguments or DB-specific parameters
        can be passed as keywords.

        :param db_url: address/connection description for database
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
    def get_source_metadata(self, src_name: str | SourceName) -> SourceMeta | None:
        """Get license, versioning, data lookup, etc information for a source.

        :param src_name: name of the source to get data for
        :return: source metadata, if lookup is successful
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

    def get_normalization_members(self, term: str) -> tuple[MatchType, list[Condition]]:
        """Return the winning match type and the source conditions in its group.

        Use the augmented mapping view for reference matching, component membership,
        and returned conditions. The component includes the winning concept, even
        when it has no peers. The caller aggregates the conditions.

        :param term: search term, including a source concept ID
        :return: winning match type and component members, or
            (MatchType.NO_MATCH, []) if no records match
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
        record_type: RecordType,
        *,
        include_supplemental_mappings: bool = False,
        apply_mapping_negations: bool = False,
    ) -> Generator[dict, None, None]:
        """Retrieve all source or normalized records. Either return all source records,
        or all records that qualify as "normalized" (i.e., merged groups + source
        records that are otherwise ungrouped).
        For example,

        .. code-block:: pycon

           >>> from disease.database import create_db
           >>> from disease.schemas import RecordType
           >>> db = create_db()
           >>> for record in db.get_all_records(RecordType.MERGER):
           >>>     pass  # do something

        :param record_type: type of result to return
        :param include_supplemental_mappings: include separately stored supplemental mappings
            for source records only. Stored merged records remain unchanged.
            The legacy dict conversion does not preserve mapping provenance or
            relation detail. Defaults to False.
        :param apply_mapping_negations: filter rejected source assertions. This flag
            and include_supplemental_mappings are temporary until the GKM-only
            retrieval API moves augmented record construction to a shared resolver.
        :return: Generator that lazily provides records as they are retrieved
        """

    @abc.abstractmethod
    def add_source_metadata(self, source_name: SourceName, source: DataSet) -> None:
        """Add new source metadata entry.

        :param source_name: name of source
        :param source: source dataset description
        :raise DatabaseWriteException: if write fails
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

    @abc.abstractmethod
    def load_from_remote(self, url: str | None = None) -> None:
        """Load DB from remote dump. Warning: Deletes all existing data.

        :param url: remote location to retrieve gzipped dump file from
        :raise: NotImplementedError if not supported by DB
        """

    @abc.abstractmethod
    def export_db(self, output_directory: Path) -> None:
        """Dump DB to specified location.

        :param output_directory: path to directory to save DB dump in
        :raise: NotImplementedError if not supported by DB
        """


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
    """Database factory method. Checks environment variables and provided parameters
    and creates a DB instance.

    Generally prefers to return a DynamoDB instance, unless all DDB-relevant
    environment variables are unset and a libpq-compliant URI is passed to
    ``db_url``.

    :param db_url: address to database instance
    :param aws_instance: use hosted DynamoDB instance, not local DB
    :return: constructed Database instance
    """
    aws_env_var_set = AWS_ENV_VAR_NAME in environ
    if aws_env_var_set or aws_instance:
        from disease.database.dynamodb import DynamoDbDatabase  # noqa: PLC0415

        db = DynamoDbDatabase()
    else:
        endpoint_url = db_url or get_config().db_url

        # prefer DynamoDB unless connection explicitly reads like a libpq URI
        if endpoint_url.startswith("postgres"):
            from disease.database.postgresql import PostgresDatabase  # noqa: PLC0415

            db = PostgresDatabase(endpoint_url)
        else:
            from disease.database.dynamodb import DynamoDbDatabase  # noqa: PLC0415

            db = DynamoDbDatabase(endpoint_url)
    return db
