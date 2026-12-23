# ADR-004 - Return GKM Condition from GET /search, return all matches

## Status

**Proposed**

## Context

Currently `GET /search` returns the best match record for each source, given a query term. It returns these records in a bespoke, nonstandard model.

## Decision

We want to continue our work adopting the GKM Condition as a standard, interoperable data object by returning it from the `search` HTTP endpoint and query method. We also want to update the shape of the API response to include all matches, grouped by source and match type.

Return every matching group in the [ADR-002](002-sssom-mappings.md) source view. Always return metadata for all known sources. A source with no hits has `matches={}`. Reserve `NO_MATCH` for normalization.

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
    BROAD_MAPPING = "BROAD_MAPPING"
    NO_MATCH = "NO_MATCH"


MATCH_TYPE_PRIORITY = (
    MatchType.CONCEPT_ID,
    MatchType.LABEL,
    MatchType.ALIAS,
    MatchType.EXACT_MAPPING,
    MatchType.RELATED_MAPPING,
    MatchType.BROAD_MAPPING,
    MatchType.NO_MATCH,
)
```

For example, `matches["LABEL"]` and `matches[MatchType.LABEL]` access the same list. A condition matching both an alias and an exact mapping appears under both `"ALIAS"` and `"EXACT_MAPPING"`.

Replace the old `Disease.associated_with` category with match types derived from the mapping predicate on the source `Condition`.

| Mapping predicate | Match type |
| --- | --- |
| `skos:exactMatch` | `EXACT_MAPPING` |
| `skos:relatedMatch` | `RELATED_MAPPING` |
| `skos:broadMatch` | `BROAD_MAPPING` |

Mapping types describe how the returned concept relates to the query. Exact and related mappings are symmetric. A broad mapping points from the concept identified by the query to a broader concept.

For example, suppose T-cell leukemia has a `skos:broadMatch` to leukemia. Searching for “T-cell leukemia” returns T-cell leukemia under `LABEL` and leukemia under `BROAD_MAPPING`, each grouped under its own source. Searching for “leukemia” does not return T-cell leukemia on the strength of that assertion. Neither `skos:closeMatch` nor `skos:narrowMatch` produces a lookup entry.

### Normalization priority

The [ADR-003 selector](003-simplify-merge.md#decision) uses `MATCH_TYPE_PRIORITY` from first to last. Related mappings are a fallback after direct and exact matches, followed by broad mappings. Neither adds peers to a normalization group. `NO_MATCH` indicates an empty result. The database API stays as defined in ADR-003.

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

* Retrieval must follow broad mappings from the matched concept to the broader concept in the applicable mapping view. Looking up records that cite the query as a mapping target would reverse this relationship.
* Clients of `GET /search` and `QueryHandler.search` must read lists of conditions grouped by match type and handle empty dictionaries for sources with no hits.
* HTTP clients and Python `QueryHandler` callers, including the VICC Meta-Knowledgebase and VarCat, must handle uppercase string keys in search and string values for normalization's `match_type`. Replace `XREF` with `EXACT_MAPPING` and `ASSOCIATED_WITH` with `RELATED_MAPPING` or `BROAD_MAPPING` according to the predicate. Python callers relying on numeric comparisons or `max()` must use the explicit priority order.
* `GET /normalize` and `QueryHandler.normalize` can return a different concept when related and broad mappings compete.
