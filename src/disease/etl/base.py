"""Provides abstract base classes for source ETL procedures.

Generally, users shouldn't ever have to work directly with the classes contained within.
"""

import logging
from abc import ABC, abstractmethod
from pathlib import Path

import click
from ga4gh.va_spec.base import Condition
from owlready2.rdflib_store import TripleLiteRDFlibGraph as RDFGraph
from wags_tails import CustomData, DataSource, DoData, MondoData, NcitData, OncoTreeData

from disease.database import AbstractDatabase
from disease.etl.curated_mappings import EtlMappings, get_etl_mappings
from disease.schemas import DISEASE_CONCEPT_TYPE, SourceName, coding_to_concept_id

DATA_DISPATCH = {
    SourceName.NCIT: NcitData,
    SourceName.ONCOTREE: OncoTreeData,
    SourceName.MONDO: MondoData,
    SourceName.DO: DoData,
}

_logger = logging.getLogger(__name__)


# Use for checking whether to pull IDs for merge group generation
SOURCES_FOR_MERGE = {SourceName.MONDO}


class DiseaseNormalizerEtlError(Exception):
    """Basic ETL exception."""


class Base(ABC):
    """The ETL base class."""

    def __init__(
        self,
        database: AbstractDatabase,
        data_path: Path | None = None,
        silent: bool = True,
    ) -> None:
        """Extract from sources.

        :param database: database client
        :param data_path: location of data directory
        :param silent: if True, don't print ETL results to console
        """
        self._silent = silent
        self._src_name = SourceName(self.__class__.__name__)
        self._data_source: NcitData | OncoTreeData | MondoData | DoData | CustomData = (
            self._get_data_handler(data_path)
        )
        self._database = database
        self.store_ids = self.__class__.__name__ in SOURCES_FOR_MERGE

    def _get_data_handler(self, data_path: Path | None = None) -> DataSource:
        """Construct data handler instance for source. Overwrite for edge-case sources.

        :param data_path: location of data storage
        :return: instance of wags_tails.DataSource to manage source file(s)
        """
        return DATA_DISPATCH[self._src_name](data_dir=data_path, silent=self._silent)

    def perform_etl(
        self,
        use_existing: bool = False,
        *,
        curated_mappings: EtlMappings | None = None,
    ) -> list[str]:
        """Public-facing method to begin ETL procedures on given data.

        :param use_existing: if True, use local data instead of retrieving most recent
            version
        :param curated_mappings: Run-specific curation, or None for the bundled TSV.
        :return: List of concept IDs to be added to merge generation.
        """
        self._added_ids: list[str] = []
        if curated_mappings is None:
            curated_mappings = get_etl_mappings()
        self._supplemental_mappings = curated_mappings.curated_mappings
        self._mapping_negations = curated_mappings.mapping_negations
        self._extract_data(use_existing)
        self._load_meta()
        if not self._silent:
            click.echo("Transforming and loading data to DB...")
        self._transform_data()
        self._database.complete_write_transaction()
        return self._added_ids

    def _extract_data(self, use_existing: bool = False) -> None:
        """Get source file from data directory.
        :param use_existing: if True, use local data regardless of whether it's up to
            date
        """
        self._data_file, self._version = self._data_source.get_latest(
            from_local=use_existing
        )

    @abstractmethod
    def _transform_data(self, *args, **kwargs) -> None:
        raise NotImplementedError

    @abstractmethod
    def _load_meta(self, *args, **kwargs) -> None:
        raise NotImplementedError

    def _load_disease(self, disease: Condition) -> None:
        """Load individual disease record.

        * drop case duplicates (take alphabetically prior alias)
        * drop all if > 20 aliases
        """
        if disease.conceptType != DISEASE_CONCEPT_TYPE:
            raise ValueError
        concept_id: str = disease.id

        if disease.aliases is not None:
            if not disease.aliases:
                disease.aliases = None
            else:
                new_aliases = []
                seen = set()
                for a in sorted(disease.aliases):
                    a_cf = a.casefold()
                    if a_cf == disease.name.casefold() or a_cf in seen:
                        continue
                    new_aliases.append(a)
                    seen.add(a_cf)
                if len(disease.aliases) > 20:  # noqa: PLR2004
                    _logger.debug("%s has > 20 aliases.", concept_id)
                    disease.aliases = None
                else:
                    disease.aliases = new_aliases
        if disease.mappings is not None:
            if not disease.mappings:
                disease.mappings = None
            else:
                disease.mappings = list(
                    {
                        coding_to_concept_id(m.coding): m for m in disease.mappings
                    }.values()
                )

        self._database.add_record(
            disease,
            self._src_name,
            supplemental_mappings=self._supplemental_mappings.get(concept_id),
            mapping_negations=self._mapping_negations.get(concept_id),
        )
        self._added_ids.append(concept_id)


class OWLBase(Base):
    """Base class for sources that use OWL files."""

    def _get_subclasses(self, uri: str, graph: RDFGraph) -> set[str]:
        """Retrieve URIs for all terms that are subclasses of given URI.

        :param uri: URI for class
        :param graph: RDFLib graph of ontology default world
        :return: Set of URIs (strings) for all subclasses of `uri`
        """
        query = f"""
            SELECT ?c WHERE {{
                ?c rdfs:subClassOf* <{uri}>
            }}
            """
        return {item.c.toPython() for item in graph.query(query)}

    def _get_by_property_value(
        self, prop: str, value: str, graph: RDFGraph
    ) -> set[str]:
        """Get all classes with given value for a specific property.

        :param prop: property URI
        :param value: property value
        :param graph: RDFLib graph of ontology default world
        :return: Set of URIs (as strings) matching given property/value
        """
        query = f"""
            SELECT ?c WHERE {{
                ?c <{prop}>
                "{value}"
            }}
            """
        return {item.c.toPython() for item in graph.query(query)}
