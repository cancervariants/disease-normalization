# ADR-003 - Simplify concept merging

## Status

**Proposed**

## Context

Currently, we store source records and merged records. The import builds groups from direct exact-match mappings on MONDO records, then stores the combined properties of each group as a merged record.

* This adds a bunch of time. We effectively have to load data, then download it again, then load it again in a merged fashion.
* This duplicates data. That's less ideal from a defensive programming perspective (data sync issues?)
* This generally means that you have to re-run the aggregation step every time you update any individual source. Ideally, I think you should be able to just update a source and that'd be enough.
* This complicates the database API. The `GET /normalize` endpoint works by taking a query string, trying to locate a source record that best links to it, then finding the merged version of that source record. I think this unnecessarily exposes DB internals to the caller.
  * It also means the DB has to return a dict containing stuff like the `merge_ref` that otherwise doesn't appear in the final response object. That's not the end of the world but it makes me feel like the abstraction is leaking, because that property only gets used to fuel another DB request.

## Decision

Aggregate normalized responses on demand. The database retrieves source records and their peers. `QueryHandler.normalize` coordinates two pure Python functions, `select_best_match` and `aggregate_conditions`, so we can test selection and aggregation independently of storage.

1. Call `get_source_records(term)` in the augmented view. This returns all matching conditions grouped by source and match type.
2. Call `select_best_match(matches)` to get the winning match type and source condition. Rank by [match type priority](004-return-condition-from-search.md#match-types), then source priority, then ascending concept ID. Group membership and size play no role, even in ties. A singleton label beats a grouped alias. If there are no candidates, the selector returns `(MatchType.NO_MATCH, None)` and the handler returns `NO_MATCH` with `disease=None` immediately.
3. Call `get_normalization_peers(winner.id)` to retrieve the other members of the winning record's group.
4. Return `aggregate_conditions([winner, *peers])` as the disease with the winning match type. Aggregation independently chooses the primary concept by source priority and ascending concept ID, so its ID may differ from the winner's.

A normalization group is a connected component of the undirected graph of effective exact-match XREFs. Vertices are loaded source concepts. Apply the supplemental mappings and negations from [ADR-002](002-sssom-mappings.md) before determining whether an edge exists. An XREF to an unloaded concept can remain in a source record's mappings. It cannot connect two loaded concepts. Any member can be used to retrieve the same component, and an isolated concept forms a singleton group.

## Consequences

### Database API

Search and normalization share `get_source_records`. Replace `get_normalization_members(term)` with a peer lookup by source concept ID. Database implementations and direct callers must switch to this contract. The signature of `QueryHandler.normalize` stays the same. [ADR-004](004-return-condition-from-search.md#decision) removes `incl` and `excl` from `QueryHandler.search`. The database retains its optional `sources` filter.

```python
def get_source_records(
    term: str,
    *,
    ref_type: RefType | None = None,
    include_supplemental_mappings: bool = True,
    apply_mapping_negations: bool = True,
    sources: list[SourceName] | None = None,
) -> dict[SourceName, dict[MatchType, list[Condition]]]:
    """Return all matching source Conditions, grouped by source and match type."""

def get_normalization_peers(concept_id: str) -> list[Condition]:
    """Return each other member once in the augmented view, or [] for a singleton."""
```

The flags on `get_source_records` apply both to reference matching and to the mappings in the returned conditions. With `include_supplemental_mappings=False`, exclude references derived from supplemental mappings, including curated additions. With `apply_mapping_negations=True`, exclude references derived from source assertions targeted by curated negations. Setting both flags to `False` gives the source view, including the original XREFs that curation rejects. For example, if a source supplies an exact-match XREF and curation negates it, the XREF can still match with `apply_mapping_negations=False`.

Search sets both flags to `False`. Normalization sets both to `True` and uses the same augmented view for peers. The two calls read the same release because refreshes occur while the service is offline.

Removing the preference for records with peers can change the concept returned by `GET /normalize` and by `QueryHandler.normalize` for the VICC Meta-Knowledgebase and VarCat.

### Loading, replacing, and deleting sources

Updates take place during planned service outages and usually replace all sources together. Treat the selected releases as one batch. A full load starts from an empty dataset. A partial load carries forward the unselected sources and replaces each selected source in full, so records and aliases dropped from a release disappear. Load source metadata, conditions, and their mapping additions and negations before finalizing membership. The source update includes this finalization, so operators can retire the separate `--normalize` step.

Every source concept has one owning `SourceName`. Its references, including those derived from curated assertions about that concept, inherit that owner. A stored membership entry belongs to the source of the concept used as its key. Its peer IDs may span any number of sources. The connected component itself has no owner. For example, if a DO record asserts an XREF to an NCIt ID, DO owns the XREF lookup entry, even when that NCIt ID is the search term.

`delete_source(source)` removes the source's metadata, concepts, references, and stored membership entries. Deleting an absent source is a no-op. References asserted by surviving sources remain searchable, but a deleted concept cannot appear in a normalization group. For example, suppose a DO concept is the only connection between a MONDO concept and an NCIt concept. Deleting DO splits the group into two singletons. Both surviving concepts lose their membership entries even though neither source was reloaded.

Finalize membership against the complete set of surviving and newly loaded concepts and their effective XREFs. This handles joins, splits, and assertions whose targets become available for the first time, regardless of load order. A standalone deletion is a complete update. When deletion is part of replacing a release, finalize once after all replacements have loaded. Publish records, references, and membership together so an interrupted replacement can be retried before service resumes.

### DynamoDB implementation

DynamoDB stores each generation under a distinct partition key prefix. The examples omit that prefix. The source partition supports strongly consistent enumeration during source replacement.

Before writing data, persist a staging marker with the new generation ID and its starting generation. After building the indexes, switch `DATABASE` / `ACTIVE` with a single-item conditional write that checks the starting generation. Record retirement separately so the refresh can run on ScyllaDB Alternator. Remove the staging marker after retirement is recorded. At the start of the next refresh or during explicit pruning, reconcile leftover staging markers against `ACTIVE`. Recovery and refresh both require exclusive write access.

| Item type | Example partition key | Example sort key | Contents |
| --- | --- | --- | --- |
| Source metadata | `SOURCE#mondo` | `METADATA` | The source dataset and its release metadata. |
| Source record | `SOURCE#mondo` | `RECORD#mondo:0007254` | The source `Condition` and its separately stored mapping additions and negations. |
| Reference | `TERM#breast cancer` or `TERM#mondo:0007254` | `label#0##mondo:0007254` or `concept_id#0##mondo:0007254`, respectively | The source concept ID, match type, Boolean attributes `is_supplemental` and `is_negated`, and the owning source. All reference types for a normalized term share its partition. |
| Membership entry | `CONCEPT#mondo:0007254` | `MEMBERSHIP` | The IDs and owning sources of the other members, so each source record can be fetched by primary key. Omit the entry for a singleton. |

Set `is_supplemental` on references from supplemental assertions and `is_negated` on references from source assertions targeted by curated negations. Keep the negated reference items for source-view lookups. When source and supplemental assertions produce the same term, match type, and target, give their reference items distinct sort keys using provenance or assertion suffixes. Apply the flags before deduplicating matches so an eligible assertion can still match when another assertion is filtered out.

`get_source_records` uses two read steps:

1. `Query` the normalized term's reference partition for all applicable matches. Apply the requested source and reference filters and retain the match types.
2. `BatchGetItem` the distinct matching source concept IDs and group the returned conditions by source and match type.

After selection in Python, `get_normalization_peers` uses up to two more data reads.

1. `GetItem` the supplied concept's membership entry. Return an empty list if it is absent.
2. `BatchGetItem` only the peer records. The caller already has the selected condition.

This approach fetches full conditions for all candidates. For a winner with peers it uses four logical data reads instead of three when selecting from references alone. An empty reference lookup stops after the first data read. These counts exclude active generation pointer reads, pagination, batch splitting and retries.

Store `src_name` on every source metadata, record, reference, and membership item so the existing `src_index` can enumerate items by owner. For a full load, build a fresh generation. For a partial replacement or deletion, carry forward the metadata and records owned by unselected sources and regenerate their references. Rebuild the ID-only membership index once from the complete staged dataset. Write a peer list for every member of every multi-record component, including members owned by unchanged sources. Starting with an empty membership index clears obsolete peer lists when groups split or become singletons.

### PostgreSQL implementation

Remove `disease_merged` and `disease_concepts.merge_ref` once reads use the new API.

`get_source_records` resolves a term with a `UNION ALL` over the indexed lookups in `disease_concepts`, `disease_labels`, `disease_aliases`, `disease_xrefs`, and `disease_associations`. Each branch yields a concept ID and match type and applies the relevant reference filters, including the mapping view. For `get_source_records`, join the distinct matching concept IDs to `disease_concepts` and retain the match types for grouping the results.

Use the existing Boolean columns `is_supplemental` and `is_negated` on `disease_xrefs` and `disease_associations` to mark supplemental assertions and source assertions targeted by negations. Preserve those source rows for source-view lookups. Apply `NOT is_supplemental` when supplemental mappings are disabled and `NOT is_negated` when negations are applied. Filter each assertion row before deduplication. Normalization applies the augmented-view filters to both reference matching and XREF traversal.

For `get_normalization_peers`, start a recursive CTE with the supplied concept ID and follow effective exact-match rows in `disease_xrefs` in both directions. Exclude the starting ID from the final join to `disease_concepts` so a singleton returns no rows. Join each XREF target to a loaded concept using the case-insensitive concept ID index. Apply the augmented mapping rules to each assertion before treating it as an edge. Use `UNION` on concept IDs in the recursive CTE so cycles terminate and each member is fetched once. The existing `lower(xref)` index supports incoming lookups. Add an index on `disease_xrefs.concept_id` for outgoing lookups.

Use `disease_concepts.source` for ownership and require every reference row's `concept_id` to identify its owning concept, including rows in `disease_labels`. Delete references by joining through that concept, then delete its source's concepts and metadata. An XREF row belonging to another source survives deletion of its target. Publish the batch in one transaction. The recursive query sees the surviving edges between loaded concepts in its statement snapshot, so membership reflects joins and splits across all sources immediately after commit. Read cost depends on the size of the component and the XREF rows examined during traversal.
