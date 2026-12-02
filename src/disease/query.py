"""Provides query handler class, which receives and responses to user search queries."""

import datetime as dt
import logging
import re

from disease import __version__
from disease.aggregation import aggregate_conditions
from disease.database.database import AbstractDatabase
from disease.schemas import (
    PREFIX_LOOKUP,
    SOURCES_LOWER_LOOKUP,
    MatchType,
    NormalizationService,
    SearchService,
    ServiceMeta,
    SourceName,
    mapcon_to_disease,
)

_logger = logging.getLogger(__name__)


class InvalidParameterException(Exception):  # noqa: N818
    """Exception for invalid parameter args provided by the user."""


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

    def _fill_no_matches(self, resp: dict[str, dict]) -> dict:
        """Fill all empty source_matches slots with NO_MATCH results.

        :param Dict[str, Dict] resp: incoming response object
        :return: response object with empty source slots filled with
                NO_MATCH results and corresponding source metadata
        """
        for src_name in resp["source_matches"]:
            if resp["source_matches"][src_name] is None:
                resp["source_matches"][src_name] = {
                    "match_type": MatchType.NO_MATCH,
                    "records": [],
                    "source_meta_": self.db.get_source_metadata(src_name),
                }
        return resp

    def _get_search_response(self, query: str, sources: set[str]) -> dict:
        """Return response as dict where key is source name and value is a list of
        records.

        :param str query: string to match against
        :param Set[str] sources: sources to match from
        :return: completed response object to return to client
        """
        response = {
            "query": query,
            "warnings": self._emit_warnings(query),
            "source_matches": dict.fromkeys(sources),
        }
        if query == "":
            return self._fill_no_matches(response)
        query = query.lower()

        matches = self.db.get_source_records(
            query,
            sources=[SourceName(src) for src in sources],
            include_supplemental_mappings=False,
            apply_mapping_negations=False,
        )
        for src, groups in matches.items():
            best = max(groups)
            response["source_matches"][src] = {
                "match_type": best,
                "records": [mapcon_to_disease(record) for record in groups[best]],
                "source_meta_": self.db.get_source_metadata(src),
            }
        return self._fill_no_matches(response)

    def search(self, query_str: str, incl: str = "", excl: str = "") -> SearchService:
        """Return highest match for each source.

        >>> from disease.query import QueryHandler
        >>> from disease.database import create_db
        >>> q = QueryHandler(create_db())
        >>> result = q.search("NSCLC")
        >>> result.source_matches["Mondo"].records[0].concept_id
        'mondo:0005233'

        :param str query_str: query, a string, to search for
        :param str incl: str containing comma-separated names of sources to
            use. Will exclude all other sources. Case-insensitive.
        :param str excl: str containing comma-separated names of source to
            exclude. Will include all other source. Case-insensitive.
        :return: dict containing all matches found in sources.
        :rtype: dict
        :raises InvalidParameterException: if both incl and excl args are
            provided, or if invalid source names are given.
        """
        with self.db.read_snapshot():
            return self._search(query_str, incl, excl)

    def _search(self, query_str: str, incl: str, excl: str) -> SearchService:
        sources = {
            k: v
            for k, v in SOURCES_LOWER_LOOKUP.items()
            if self.db.get_source_metadata(v)
        }

        if not incl and not excl:
            query_sources = set(sources.values())
        elif incl and excl:
            detail = "Cannot request both source inclusions and exclusions."
            raise InvalidParameterException(detail)
        elif incl:
            req_sources = [n.strip() for n in incl.split(",")]
            invalid_sources = []
            query_sources = set()
            for source in req_sources:
                if source.lower() in sources:
                    query_sources.add(sources[source.lower()])
                else:
                    invalid_sources.append(source)
            if invalid_sources:
                detail = f"Invalid source name(s): {invalid_sources}"
                raise InvalidParameterException(detail)
        else:
            req_exclusions = [n.strip() for n in excl.lower().split(",")]
            req_excl_dict = {r.lower(): r for r in req_exclusions}
            invalid_sources = []
            query_sources = set()
            for req_l, req in req_excl_dict.items():
                if req_l not in sources:
                    invalid_sources.append(req)
            for src_l, src in sources.items():
                if src_l not in req_excl_dict:
                    query_sources.add(src)
            if invalid_sources:
                detail = f"Invalid source name(s): {invalid_sources}"
                raise InvalidParameterException(detail)

        query_str = query_str.strip()

        response = self._get_search_response(query_str, query_sources)

        response["service_meta_"] = ServiceMeta(
            version=__version__,
            response_datetime=dt.datetime.now(tz=dt.UTC),
        ).model_dump()
        return SearchService(**response)

    def _add_merged_meta(self, response: dict) -> dict:
        """Add source metadata to response object.

        :param Dict response: in-progress response object
        :return: completed response object.
        """

        def _get_src_prefix(identifier: str) -> str | None:
            """Get source name prefix for an identifier

            :param identifier: Identifier for a given system
            :return: Source name prefix, if it's a source we ingest (in `PREFIX_LOOKUP`)
            """
            ns = re.split(r"[:_]", identifier, maxsplit=1)[0].lower()
            return PREFIX_LOOKUP.get(ns)

        sources_meta = {}
        disease = response["disease"]

        sources = [_get_src_prefix(disease.primaryCoding.id)]
        for m in disease.mappings or []:
            m_src = _get_src_prefix(m.coding.id)
            if m_src:
                sources.append(m_src)

        for src in sources:
            if src not in sources_meta:
                sources_meta[src] = self.db.get_source_metadata(src)
        response["source_meta_"] = sources_meta
        return response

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
        # prepare basic response
        response = {
            "match_type": MatchType.NO_MATCH,
            "query": query,
            "warnings": self._emit_warnings(query),
            "service_meta_": ServiceMeta(
                version=__version__,
                response_datetime=dt.datetime.now(tz=dt.UTC),
            ),
        }
        if query == "":
            return NormalizationService(**response)
        query_str = query.lower().strip()

        with self.db.read_snapshot():
            match_type, members = self.db.get_normalization_members(query_str)
            if members:
                response["match_type"] = match_type
                response["disease"] = aggregate_conditions(members)
                response = self._add_merged_meta(response)
        return NormalizationService(**response)
