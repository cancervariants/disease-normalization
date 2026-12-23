# ADR-004 - Return GKM Condition from GET /search, return all matches

## Status

**Proposed**

## Context

Currently `GET /search` returns all records tied for the strongest match type in each selected source. It returns these records in a bespoke, nonstandard model.

## Decision

We want to continue our work adopting the GKM Condition as a standard, interoperable data object by returning it from the `search` HTTP endpoint and query method. We also want to update the shape of the API response to include all matches, grouped by source and match type.

Return every matching group in the [ADR-002](002-sssom-mappings.md) source view. Remove `incl` and `excl` from `GET /search` and `QueryHandler.search`. Search all loaded sources and return metadata for each one. A source with no hits has `matches={}`. Reserve `NO_MATCH` for normalization.

### Match types

The current `IntEnum` assigns `ALIAS`, `XREF`, and `ASSOCIATED_WITH` the same value of 60. Python treats them as aliases, so a dictionary cannot keep their results separate. Give each match type a distinct uppercase string value and define priority separately.

```python
from enum import StrEnum


class MatchType(StrEnum):
    CONCEPT_ID = "CONCEPT_ID"
    LABEL = "LABEL"
    ALIAS = "ALIAS"
    EXACT_MAPPING = "EXACT_MAPPING"
    RELATED_MAPPING = "RELATED_MAPPING"
    NO_MATCH = "NO_MATCH"


MATCH_TYPE_PRIORITY = (
    MatchType.CONCEPT_ID,
    MatchType.LABEL,
    MatchType.ALIAS,
    MatchType.EXACT_MAPPING,
    MatchType.RELATED_MAPPING,
    MatchType.NO_MATCH,
)
```

For example, `matches["LABEL"]` and `matches[MatchType.LABEL]` access the same list. A condition matching both an alias and an exact mapping appears under both `"ALIAS"` and `"EXACT_MAPPING"`.

Replace the old `Disease.associated_with` category with match types derived from the mapping predicate on the source `Condition`.

| Mapping predicate | Match type |
| --- | --- |
| `skos:exactMatch` | `EXACT_MAPPING` |
| `skos:relatedMatch` | `RELATED_MAPPING` |

Match the query directly against concept identifiers, labels, aliases, and mapping target identifiers. Only explicit assertions with the predicates above produce mapping lookup entries in the applicable view. A mapping match returns the condition asserting the mapping, even if the target concept is absent from the database. Matching a condition does not trigger traversal of its mappings.

For example, if A asserts `A skos:exactMatch B`, searching for B’s identifier returns A under `EXACT_MAPPING`. If B is loaded, it also appears under `CONCEPT_ID`. This assertion alone produces no match for B when searching for A’s identifier and no match for A when searching for B’s label.

### Normalization priority

The [ADR-003 selector](003-simplify-merge.md#decision) uses `MATCH_TYPE_PRIORITY` from first to last. Related mappings are a fallback after direct and exact matches. A related mapping does not add peers to a normalization group. `NO_MATCH` indicates an empty result. The database API stays as defined in ADR-003.

### `GET /search` response structure

Employ schemas like the following:

```python
from ga4gh.va_spec.base import Condition

class SourceSearchMatches(BaseModel):
    """Container for matching information from an individual source."""

    matches: dict[MatchType, list[Condition]]
    source_meta_: SourceMeta

class SearchService(BaseModel):
    """Core response schema containing matches for each source"""

    query: StrictStr
    warnings: dict | None = None
    source_matches: dict[SourceName, SourceSearchMatches]
    service_meta_: ServiceMeta
```

## Consequences

* `disease.schemas.mapcon_to_disease` and `disease.schemas.disease_to_mapcon` will be removed
* Removing `incl` and `excl` breaks source filtering for HTTP clients and Python callers, including the VICC Meta-Knowledgebase and VarCat. Callers that need a subset of sources must filter `source_matches` locally.
* Clients of `GET /search` and `QueryHandler.search` must read lists of conditions grouped by match type and handle empty dictionaries for sources with no hits.
* HTTP clients and Python `QueryHandler` callers, including the VICC Meta-Knowledgebase and VarCat, must handle uppercase string keys in search and string values for normalization's `match_type`. Replace `XREF` with `EXACT_MAPPING` and `ASSOCIATED_WITH` with `RELATED_MAPPING` for related mappings. Python callers relying on numeric comparisons or `max()` must use the explicit priority order.

## Future directions

We may support `skos:broadMatch` as a distinct match type in the future. First decide which direction to look up the mapping and whether broader or narrower concepts are useful candidates for search and normalization. For now, broad mappings may appear in returned conditions but produce no lookup entries for either operation.
