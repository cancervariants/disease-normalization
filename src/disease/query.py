"""Provides query handler class, which receives and responses to user search queries."""

import datetime as dt
import logging
import re

from ga4gh.va_spec.base import Condition

from disease import __version__
from disease.aggregation import aggregate_conditions
from disease.database.database import AbstractDatabase
from disease.schemas import (
    MATCH_TYPE_PRIORITY,
    PREFIX_LOOKUP,
    MatchType,
    NormalizationService,
    SearchService,
    ServiceMeta,
    SourceMeta,
    SourceName,
    SourcePriority,
    SourceSearchMatches,
)

_logger = logging.getLogger(__name__)


class InvalidParameterException(Exception):  # noqa: N818
    """Exception for invalid parameter args provided by the user."""


def select_best_match(
    matches: dict[SourceName, dict[MatchType, list[Condition]]],
) -> tuple[MatchType, Condition | None]:
    """Rank matches by strength, then source priority and ascending concept ID."""
    candidates = (
        (kind, source, record)
        for source, groups in matches.items()
        for kind, records in groups.items()
        for record in records
    )
    winner = min(
        candidates,
        key=lambda item: (
            MATCH_TYPE_PRIORITY.index(item[0]),
            SourcePriority[item[1].name],
            item[2].id,
        ),
        default=None,
    )
    if winner is None:
        return MatchType.NO_MATCH, None
    return winner[0], winner[2]


class QueryHandler:
    """Class for normalizer management. Stores reference to database instance
    and normalizes query input.
    """

    def __init__(self, database: AbstractDatabase) -> None:
        """Initialize QueryHandler instance. Requires a created database object to
        initialize. The most straightforward way to do this is via the
        :py:meth:`~disease.database.database.create_db` method:

        >>> from disease.query import QueryHandler
        >>> from disease.database import create_db
        >>> q = QueryHandler(create_db())

        We'll generally call ``create_db`` without any arguments in code examples, for
        the sake of brevity. See the :py:meth:`~disease.database.database.create_db` API
        description for more details.

        :param database: storage backend to search against
        """
        self.db = database

    def _emit_warnings(self, query_str: str) -> dict | None:
        """Emit warnings if query contains non breaking space characters.
        :param str query_str: query string
        :return: dict keying warning type to warning description
        """
        warnings = None
        nbsp = re.search("\xa0|&nbsp;", query_str)
        if nbsp:
            warnings = {"nbsp": "Query contains non breaking space characters."}
            _logger.warning(
                "Query (%s) contains non breaking space characters.", query_str
            )
        return warnings

    def search(self, query_str: str) -> SearchService:
        """Return all source conditions grouped by source and match type."""
        query = query_str.strip()
        matches = (
            self.db.get_source_records(
                query.lower(),
                include_supplemental_mappings=False,
                apply_mapping_negations=False,
            )
            if query
            else {}
        )
        return SearchService(
            query=query,
            warnings=self._emit_warnings(query),
            source_matches={
                source: SourceSearchMatches(
                    matches=matches.get(source, {}), source_meta_=metadata
                )
                for source in SourceName
                if (metadata := self.db.get_source_metadata(source)) is not None
            },
            service_meta_=ServiceMeta(
                version=__version__, response_datetime=dt.datetime.now(tz=dt.UTC)
            ),
        )

    def _get_normalized_source_meta(
        self, disease: Condition
    ) -> dict[SourceName, SourceMeta]:
        """Get available metadata for sources referenced by the normalized condition."""
        codings = [disease.primaryCoding, *(m.coding for m in disease.mappings or [])]
        sources: dict[SourceName, None] = {}
        for coding in codings:
            if coding.id is None:
                continue
            namespace = re.split(r"[:_]", coding.id, maxsplit=1)[0].lower()
            source = PREFIX_LOOKUP.get(namespace)
            if source is not None:
                sources[SourceName(source)] = None

        source_meta: dict[SourceName, SourceMeta] = {}
        for source_name in sources:
            metadata = self.db.get_source_metadata(source_name)
            if metadata is not None:
                source_meta[source_name] = metadata
        return source_meta

    def normalize(self, query: str) -> NormalizationService:
        """Return normalized concept for query.

        Use to retrieve normalized disease concept records:

        >>> from disease.query import QueryHandler
        >>> from disease.database import create_db
        >>> q = QueryHandler(create_db())
        >>> result = q.normalize("NSCLC")
        >>> result.disease.primaryCoding.id
        'ncit:C2926'

        :param query: String to find normalized concept for
        :return: Normalized disease concept
        """
        warnings = self._emit_warnings(query)
        service_meta = ServiceMeta(
            version=__version__,
            response_datetime=dt.datetime.now(tz=dt.UTC),
        )
        match_type = MatchType.NO_MATCH
        disease: Condition | None = None
        source_meta: dict[SourceName, SourceMeta] | None = None
        if query:
            term = query.lower().strip().removeprefix("normalize.disease.")
            match_type, winner = select_best_match(self.db.get_source_records(term))
            if winner is not None:
                peers = self.db.get_normalization_peers(winner.id)
                disease = aggregate_conditions([winner, *peers])
                source_meta = self._get_normalized_source_meta(disease)

        return NormalizationService(
            query=query,
            warnings=warnings,
            match_type=match_type,
            disease=disease,
            source_meta_=source_meta,
            service_meta_=service_meta,
        )
