"""Provide PostgreSQL client."""

import atexit
import datetime as dt
import logging
import os
import tarfile
import tempfile
from collections.abc import Collection, Generator
from contextlib import contextmanager
from contextvars import ContextVar
from itertools import groupby
from pathlib import Path

import psycopg
import requests
from ga4gh.core.models import ConceptMapping, Relation
from ga4gh.va_spec.base import Condition, DataSet
from psycopg.types.json import Jsonb

from disease.aggregation import aggregate_conditions
from disease.config import get_config
from disease.database import AbstractDatabase, DatabaseException, DatabaseWriteException
from disease.schemas import (
    NAMESPACE_LOOKUP,
    PREFIX_LOOKUP,
    DataLicenseAttributes,
    MatchType,
    RecordType,
    RefType,
    SourceDataSet,
    SourceMeta,
    SourceName,
    SourcePriority,
    coding_to_concept_id,
    mapcon_to_disease,
)

_logger = logging.getLogger(__name__)


SCRIPTS_DIR = Path(__file__).parent / "postgresql"


class PostgresDatabase(AbstractDatabase):
    """Disease Normalizer database client for PostgreSQL."""

    def __init__(self, db_url: str | None = None, **db_args) -> None:
        """Initialize Postgres connection.

        .. code-block:: pycon

           >>> from disease.database.postgresql import PostgresDatabase
           >>> db = PostgresDatabase(
           >>>     user="postgres",
           >>>     password="matthew_cannon2",
           >>>     db_name="disease_normalizer"
           >>> )

        :param db_url: libpq compliant database connection URI
        :Keyword Arguments:
            * user: Postgres username
            * password: Postgres password (optional or blank if unneeded)
            * db_name: name of database to connect to
        :raise DatabaseInitializationException: if initial setup fails
        """
        if db_url:
            conninfo = db_url
        # only use config value if it's nondefault
        elif "db_url" in get_config().model_fields_set:
            conninfo = get_config().db_url
        else:
            user = db_args.get("user", "postgres")
            password = db_args.get("password", "")
            db_name = db_args.get("db_name", "disease_normalizer")
            if password:
                conninfo = f"dbname={db_name} user={user} password={password}"
            else:
                conninfo = f"dbname={db_name} user={user}"

        self._conninfo = conninfo
        self.conn = psycopg.connect(conninfo, autocommit=True)
        self._writer = ContextVar("source_update", default=None)
        self.initialize_db()

        atexit.register(self.close_connection)

    _list_tables_query = b"""
    SELECT table_name FROM information_schema.tables
    WHERE table_schema = 'public'
    AND table_type = 'BASE TABLE';
    """

    def list_tables(self) -> list[str]:
        """Return names of tables in database.

        :return: Table names in database
        """
        with self.conn.cursor() as cur:
            cur.execute(self._list_tables_query)
            tables = cur.fetchall()
        return [t[0] for t in tables]

    _drop_db_query = b"""
    DROP VIEW IF EXISTS disease_references, disease_neighbors;
    DROP TABLE IF EXISTS
        disease_aliases,
        disease_associations,
        disease_concepts,
        disease_labels,
        disease_merged,
        disease_sources,
        disease_xrefs;
    """

    def drop_db(self) -> None:
        """Perform complete teardown of DB. Useful for quickly resetting all data or
        reconstructing after apparent schema error. If in a protected environment,
        require confirmation.

        :raise DatabaseWriteException: if called in a protected setting with
            confirmation silenced.
        """
        try:
            if not self._check_delete_okay():
                return
        except DatabaseWriteException:
            _logger.exception("Encountered DB write error when trying to drop DB")
            raise

        with self.conn.cursor() as cur:
            cur.execute(self._drop_db_query)
        _logger.info("Dropped all existing disease normalizer tables.")

    def check_schema_initialized(self) -> bool:
        """Check if database schema is properly initialized.

        :return: True if DB appears to be fully initialized, False otherwise
        """
        return all(self._schema_status())

    def _schema_status(self) -> tuple[bool, bool]:
        references, neighbors, xref_owner, *other_owners = self.conn.execute(
            "SELECT to_regclass('disease_references'), to_regclass('disease_neighbors'), "
            "to_regclass('idx_dx_owner'), to_regclass('idx_dl_owner'), "
            "to_regclass('idx_da_owner'), to_regclass('idx_d_as_owner')"
        ).fetchone()
        return all((references, neighbors, xref_owner)), all(other_owners)

    def check_tables_populated(self) -> bool:
        """Check source metadata and source concepts in the published dataset."""
        return self.conn.execute(
            "SELECT (SELECT count(*) FROM disease_sources) >= %s "
            "AND EXISTS (SELECT 1 FROM disease_concepts)",
            (len(SourceName),),
        ).fetchone()[0]

    def initialize_db(self) -> None:
        """Create the schema or migrate an existing source dataset in one transaction."""
        if self.check_schema_initialized():
            return
        with self.conn.transaction():
            self.conn.execute(
                "SELECT pg_advisory_xact_lock(hashtext('disease_normalizer_schema'))"
            )
            reference_schema_initialized, owner_indexes_initialized = (
                self._schema_status()
            )
            if reference_schema_initialized and owner_indexes_initialized:
                return
            if reference_schema_initialized:
                self.conn.execute((SCRIPTS_DIR / "add_indexes.sql").read_bytes())
                return
            tables = self.list_tables()
            if "disease_concepts" in tables:
                # Earlier releases indexed only supplemental exact matches.
                with self.conn.cursor(name="curated_associations") as rows:
                    rows.execute(
                        "SELECT concept_id, curated_mappings FROM disease_concepts WHERE curated_mappings <> '[]'::jsonb"
                    )
                    for concept_id, mappings in rows:
                        for raw in mappings:
                            mapping = ConceptMapping.model_validate(raw)
                            if mapping.relation != Relation.EXACT_MATCH:
                                self.conn.execute(
                                    self._insert_assoc_query,
                                    (
                                        coding_to_concept_id(mapping.coding),
                                        concept_id,
                                        True,
                                        False,
                                    ),
                                )
                self.conn.execute(
                    "ALTER TABLE disease_concepts DROP COLUMN IF EXISTS merge_ref"
                )
                self.conn.execute("DROP TABLE IF EXISTS disease_merged")
                self.conn.execute(
                    "ALTER TABLE disease_labels ALTER COLUMN concept_id SET NOT NULL"
                )
            else:
                self.conn.execute((SCRIPTS_DIR / "create_tables.sql").read_bytes())
            self.conn.execute((SCRIPTS_DIR / "add_indexes.sql").read_bytes())
            self.conn.execute((SCRIPTS_DIR / "create_views.sql").read_bytes())

    @contextmanager
    def source_update(
        self, sources: Collection[SourceName]
    ) -> Generator[None, None, None]:
        """Publish selected source releases together, rolling back failed imports."""
        with psycopg.connect(self._conninfo) as writer:
            writer.execute("LOCK TABLE disease_sources IN SHARE ROW EXCLUSIVE MODE")
            token = self._writer.set(writer)
            try:
                self._delete_sources(writer, sources)
                yield
            finally:
                self._writer.reset(token)

    _source_metadata_query = b"SELECT * FROM disease_sources WHERE name = %s;"

    def get_source_metadata(self, src_name: str | SourceName) -> SourceMeta | None:
        """Get license, versioning, data lookup, etc information for a source.

        :param src_name: name of the source to get data for
        :return: source metadata, if lookup is successful
        """
        if isinstance(src_name, SourceName):
            src_name = src_name.value

        with self.conn.cursor() as cur:
            cur.execute(self._source_metadata_query, (src_name,))
            metadata_result = cur.fetchone()
            if not metadata_result:
                return None
            dataset = SourceDataSet(**metadata_result[1])

            # transform into old data structure for now
            return SourceMeta(
                data_license=dataset.license.name,
                data_license_url=dataset.get_data_license_url(),
                version=dataset.version,
                data_url=dataset.get_data_url(),
                rdp_url=dataset.get_rdp_url(),
                data_license_attributes=DataLicenseAttributes(
                    **dataset.get_license_attributes()
                ),
            )

    def _condition(
        self,
        data: dict,
        curated: list,
        negated: list,
        supplemental: bool,
        negations: bool,
    ) -> Condition:
        condition = Condition.model_validate(data)
        if negations:
            condition = self._without_negated_mappings(
                condition, [ConceptMapping.model_validate(m) for m in negated]
            )
        if supplemental and curated:
            condition = self._with_supplemental_mappings(
                condition, [ConceptMapping.model_validate(m) for m in curated]
            )
        return condition

    _candidates = b"""
        SELECT concept_id, 'concept_id' AS kind FROM disease_concepts
        WHERE lower(concept_id) = ANY(%(ids)s::text[])
        UNION ALL
        SELECT concept_id, kind FROM disease_references
        WHERE lower(term) = %(term)s
          AND (%(supplemental)s OR NOT is_supplemental)
          AND (NOT %(negations)s OR NOT is_negated)
    """

    @staticmethod
    def _lookup_params(term: str, supplemental: bool, negations: bool) -> dict:
        term = term.strip().lower()
        ids = [
            term,
            *(
                f"{ns}:{term}"
                for prefix, ns in NAMESPACE_LOOKUP.items()
                if term.startswith(prefix)
            ),
        ]
        return {
            "term": term,
            "ids": ids,
            "supplemental": supplemental,
            "negations": negations,
        }

    def get_source_records(
        self,
        term: str,
        *,
        ref_type: RefType | None = None,
        include_supplemental_mappings: bool = True,
        apply_mapping_negations: bool = True,
        sources: list[SourceName] | None = None,
    ) -> dict[SourceName, dict[MatchType, list[Condition]]]:
        """Return matching conditions grouped by source and match strength."""
        params = self._lookup_params(
            term, include_supplemental_mappings, apply_mapping_negations
        )
        params.update(
            kind=ref_type, sources=list(SourceName) if sources is None else sources
        )
        query = (
            b"WITH matches AS ("
            + self._candidates
            + b""")
            SELECT c.source, c.data, c.curated_mappings, c.mapping_negations, array_agg(DISTINCT m.kind)
            FROM (SELECT concept_id, kind FROM matches
                  WHERE %(kind)s::text IS NULL OR kind = %(kind)s) m
            JOIN disease_concepts c USING (concept_id)
            WHERE c.source = ANY(%(sources)s::text[])
            GROUP BY c.concept_id ORDER BY c.concept_id
        """
        )
        result = {}
        for source, data, curated, rejected, kinds in self.conn.execute(query, params):
            condition = self._condition(
                data,
                curated,
                rejected,
                include_supplemental_mappings,
                apply_mapping_negations,
            )
            groups = result.setdefault(SourceName(source), {})
            for strength in {MatchType[kind.upper()] for kind in kinds}:
                groups.setdefault(strength, []).append(condition)
        return result

    def get_normalization_members(self, term: str) -> tuple[MatchType, list[Condition]]:
        """Rank augmented matches and traverse the winning component in one statement."""
        params = self._lookup_params(
            term.strip().lower().removeprefix("normalize.disease."), True, True
        )
        params.update(
            kinds=["concept_id", *(r.value for r in RefType)],
            priorities=[SourceName[p.name].value for p in SourcePriority],
        )
        query = (
            b"WITH RECURSIVE candidates AS ("
            + self._candidates
            + b"""), winner AS (
            SELECT c.concept_id, m.kind FROM candidates m JOIN disease_concepts c USING (concept_id)
            ORDER BY EXISTS (SELECT 1 FROM disease_neighbors e WHERE e.concept_id = c.concept_id) DESC,
                     array_position(%(kinds)s::text[], m.kind),
                     array_position(%(priorities)s::text[], c.source::text), lower(c.concept_id)
            LIMIT 1
        ), members(concept_id) AS (
            SELECT concept_id FROM winner
            UNION
            SELECT e.peer_id FROM members m JOIN disease_neighbors e USING (concept_id)
        )
        SELECT winner.kind, c.data, c.curated_mappings, c.mapping_negations
        FROM members JOIN disease_concepts c USING (concept_id) CROSS JOIN winner
        ORDER BY lower(c.concept_id)
        """
        )
        rows = self.conn.execute(query, params).fetchall()
        if not rows:
            return MatchType.NO_MATCH, []
        return MatchType[rows[0][0].upper()], [
            self._condition(data, curated, negated, True, True)
            for _, data, curated, negated in rows
        ]

    def get_all_concept_ids(self, source: SourceName | None = None) -> set[str]:
        """Return all concept IDs, optionally restricted to a source."""
        return {
            row[0]
            for row in self.conn.execute(
                "SELECT concept_id FROM disease_concepts WHERE %s::text IS NULL OR source = %s",
                (source, source),
            )
        }

    def get_all_records(
        self,
        record_type: RecordType = RecordType.SOURCE,
        *,
        include_supplemental_mappings: bool = False,
        apply_mapping_negations: bool = False,
    ) -> Generator[dict, None, None]:
        """Stream source records or aggregate each connected component once."""
        normalized = record_type == RecordType.MERGER
        if normalized:
            query = b"""
            WITH RECURSIVE reachable(root, concept_id) AS (
                SELECT concept_id, concept_id FROM disease_concepts
                UNION
                SELECT r.root, e.peer_id FROM reachable r JOIN disease_neighbors e USING (concept_id)
            ), groups AS (SELECT concept_id, min(root) AS component FROM reachable GROUP BY concept_id)
            SELECT component, source, data, curated_mappings, mapping_negations
            FROM groups JOIN disease_concepts USING (concept_id) ORDER BY component, concept_id
            """
        else:
            query = b"SELECT concept_id, source, data, curated_mappings, mapping_negations FROM disease_concepts ORDER BY concept_id"
        with self.conn.transaction(), self.conn.cursor(name="disease_export") as cur:
            cur.execute(query)
            for _, group in groupby(cur, key=lambda row: row[0]):
                members = []
                for _, source, data, curated, rejected in group:  # noqa: B007
                    condition = self._condition(
                        data,
                        curated,
                        rejected,
                        normalized or include_supplemental_mappings,
                        normalized or apply_mapping_negations,
                    )
                    members.append(condition)
                record = aggregate_conditions(members) if normalized else members[0]
                yield {
                    **mapcon_to_disease(record).model_dump(),
                    "src_name": PREFIX_LOOKUP[
                        coding_to_concept_id(record.primaryCoding)
                        .split(":", 1)[0]
                        .lower()
                    ]
                    if normalized
                    else source,
                }

    def add_source_metadata(self, source_name: SourceName, source: DataSet) -> None:
        """Write release metadata in the source update transaction."""
        writer = self._writer.get() or self.conn
        writer.execute(
            "INSERT INTO disease_sources(name, data) VALUES (%s, %s) ON CONFLICT (name) DO UPDATE SET data = excluded.data",
            (source_name.value, Jsonb(source.model_dump(mode="json"))),
        )

    _insert_xref_query = b"INSERT INTO disease_xrefs (xref, concept_id, is_supplemental, is_negated) VALUES (%s, %s, %s, %s)"
    _insert_assoc_query = b"INSERT INTO disease_associations (associated_with, concept_id, is_supplemental, is_negated) VALUES (%s, %s, %s, %s)"

    def add_record(
        self,
        disease: Condition,
        src_name: SourceName,
        *,
        supplemental_mappings: list[ConceptMapping] | None = None,
        mapping_negations: list[ConceptMapping] | None = None,
    ) -> None:
        """Store one source condition and its references atomically."""
        concept_id = coding_to_concept_id(disease.primaryCoding)
        writer = self._writer.get() or self.conn
        rejected = {
            (coding_to_concept_id(m.coding).lower(), m.relation)
            for m in mapping_negations or []
        }
        with writer.transaction(), writer.cursor() as cur:
            cur.execute(
                """INSERT INTO disease_concepts (concept_id, source, data, curated_mappings, mapping_negations)
                           VALUES (%s, %s, %s, %s, %s) ON CONFLICT (concept_id) DO NOTHING""",
                (
                    concept_id,
                    src_name.value,
                    Jsonb(disease.model_dump(mode="json")),
                    Jsonb(
                        [m.model_dump(mode="json") for m in supplemental_mappings or []]
                    ),
                    Jsonb([m.model_dump(mode="json") for m in mapping_negations or []]),
                ),
            )
            if not cur.rowcount:
                return
            if disease.name:
                cur.execute(
                    "INSERT INTO disease_labels(label, concept_id) VALUES (%s, %s)",
                    (disease.name.strip(), concept_id),
                )
            cur.executemany(
                "INSERT INTO disease_aliases(alias, concept_id) VALUES (%s, %s)",
                [(alias.strip(), concept_id) for alias in disease.aliases or []],
            )
            for supplemental, mappings in (
                (False, disease.mappings or []),
                (True, supplemental_mappings or []),
            ):
                for m in mappings:
                    term = coding_to_concept_id(m.coding)
                    sql = (
                        self._insert_xref_query
                        if m.relation == Relation.EXACT_MATCH
                        else self._insert_assoc_query
                    )
                    cur.execute(
                        sql,
                        (
                            term,
                            concept_id,
                            supplemental,
                            not supplemental and (term.lower(), m.relation) in rejected,
                        ),
                    )

    @staticmethod
    def _delete_sources(
        writer: psycopg.Connection, sources: Collection[SourceName]
    ) -> None:
        names = list(sources)
        for table in (
            "disease_labels",
            "disease_aliases",
            "disease_xrefs",
            "disease_associations",
        ):
            writer.execute(
                psycopg.sql.SQL(
                    "DELETE FROM {} r USING disease_concepts c WHERE r.concept_id=c.concept_id AND c.source=ANY(%s::text[])"
                ).format(psycopg.sql.Identifier(table)),
                (names,),
            )
        writer.execute(
            "DELETE FROM disease_concepts WHERE source=ANY(%s::text[])", (names,)
        )
        writer.execute(
            "DELETE FROM disease_sources WHERE name=ANY(%s::text[])", (names,)
        )

    def delete_source(self, src_name: SourceName) -> None:
        """Remove records owned by the source, preserving incoming assertions."""
        writer = self._writer.get() or self.conn
        with writer.transaction():
            writer.execute("LOCK TABLE disease_sources IN SHARE ROW EXCLUSIVE MODE")
            self._delete_sources(writer, [src_name])

    def complete_write_transaction(self) -> None:
        """Standalone operations commit immediately. Batch writes publish on context exit."""

    def close_connection(self) -> None:
        """Close the database connection."""
        self.conn.close()

    def load_from_remote(self, url: str | None) -> None:
        """Load DB from remote dump. Warning: Deletes all existing data. If not
        passed as an argument, will try to grab latest release from VICC S3 bucket.

        :param url: location of .tar.gz file created from output of pg_dump
        :raise DatabaseException: if unable to retrieve file from URL or if psql
            command fails
        """
        if not url:
            url = "https://vicc-normalizers.s3.us-east-2.amazonaws.com/disease_normalization/postgresql/disease_norm_latest.sql.tar.gz"
        with tempfile.TemporaryDirectory() as tempdir:
            tempdir_path = Path(tempdir)
            temp_tarfile = tempdir_path / "disease_norm_latest.tar.gz"
            with requests.get(url, stream=True, timeout=30) as r:
                try:
                    r.raise_for_status()
                except requests.HTTPError as e:
                    msg = f"Unable to retrieve PostgreSQL dump file from {url}"
                    raise DatabaseException(msg) from e
                with temp_tarfile.open("wb") as h:
                    for chunk in r.iter_content(chunk_size=8192):
                        if chunk:
                            h.write(chunk)
            tar = tarfile.open(temp_tarfile, "r:gz")  # noqa: SIM115
            tar_dump_file = next(
                f for f in tar.getmembers() if f.name.startswith("disease_norm_")
            )
            tar.extractall(path=tempdir_path, members=[tar_dump_file])  # noqa: S202 RUF100
            dump_file = tempdir_path / tar_dump_file.name

            if self.conn.info.password:
                pw_param = f"-W {self.conn.info.password}"
            else:
                pw_param = "-w"

            self.drop_db()
            system_call = f"psql -d {self.conn.info.dbname} -U {self.conn.info.user} {pw_param} -f {dump_file.absolute()}"
            result = os.system(system_call)  # noqa: S605
        if result != 0:
            msg = f"System call '{result}' returned failing exit code."
            raise DatabaseException(msg)

        self.initialize_db()

    def export_db(self, output_directory: Path) -> None:
        """Dump DB to specified location.

        :param output_directory: path to directory to save DB dump in
        :return: Nothing, but saves results of pg_dump to file named
            ``disease_norm_<date and time>.sql``
        :raise ValueError: if output directory isn't a directory or doesn't exist
        :raise DatabaseException: if psql call fails
        """
        if not output_directory.is_dir() or not output_directory.exists():
            msg = (
                f"Output location {output_directory} isn't a directory or doesn't exist"
            )
            raise ValueError(msg)
        now = dt.datetime.now(tz=dt.UTC).strftime("%Y%m%d%H%M%S")
        output_location = output_directory / f"disease_norm_{now}.sql"
        user = self.conn.info.user
        host = self.conn.info.host
        port = self.conn.info.port
        database_name = self.conn.info.dbname
        pw_param = f"-W {self.conn.info.password}" if self.conn.info.password else "-w"

        system_call = f"pg_dump -E UTF8 -f {output_location} -U {user} {pw_param} -h {host} -p {port} {database_name}"
        _logger.debug("Executing DB dump system call: %s", system_call)
        result = os.system(system_call)  # noqa: S605
        if result != 0:
            msg = f"System call '{system_call}' returned failing exit code."
            raise DatabaseException(msg)
