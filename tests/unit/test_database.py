"""Test database classes.

A lot of these tests are slightly more roundabout than they need to be until the
migration to VA-Spec for everything is complete.
"""

from collections import defaultdict
from collections.abc import Generator

import pytest
from ga4gh.core.models import ConceptMapping, Relation
from ga4gh.va_spec.base import Condition, DataSet

from disease.config import get_config
from disease.database import create_db
from disease.database.database import AbstractDatabase
from disease.database.dynamodb import DynamoDbDatabase
from disease.query import QueryHandler
from disease.schemas import (
    PREFIX_LOOKUP,
    MatchType,
    RecordType,
    RefType,
    SourceName,
    coding_to_concept_id,
    concept_id_to_coding,
)

IS_TEST_ENV = get_config().test


@pytest.fixture
def db() -> Generator[AbstractDatabase]:
    """A real live db instance (gets overwritten immediately)"""
    db_instance = create_db()
    try:
        db_instance.drop_db()
        db_instance.complete_write_transaction()
        db_instance.initialize_db()
        yield db_instance
    finally:
        db_instance.drop_db()
        db_instance.complete_write_transaction()


@pytest.mark.skipif(not IS_TEST_ENV, reason="not in test environment")
@pytest.mark.parametrize("published", [False, True])
def test_recover_interrupted_generation(
    db: AbstractDatabase,
    source_diseases: dict[str, Condition],
    monkeypatch: pytest.MonkeyPatch,
    published: bool,
):
    """A fresh client retires flushed data without deleting the active generation."""
    if not isinstance(db, DynamoDbDatabase):
        pytest.skip("DynamoDB generation recovery")

    writer = create_db()
    assert isinstance(writer, DynamoDbDatabase)
    source = SourceName.DO
    original = source_diseases["DOID:769"]
    replacement = source_diseases["DOID:3908"]
    with db.source_update([source]):
        db.add_record(original, source)
    base = db._active_generation()
    assert base is not None

    writer.add_record(replacement, source)
    stage = writer._stage
    assert stage is not None
    if published:
        # Interrupt after writing ACTIVE, before retirement or context cleanup.
        def interrupt_retirement(*_args):
            raise KeyboardInterrupt

        monkeypatch.setattr(writer, "_finish_stage", interrupt_retirement)
        with pytest.raises(KeyboardInterrupt):
            writer._publish()
    else:
        writer._batch.__exit__(None, None, None)

    fresh_db = create_db()
    assert isinstance(fresh_db, DynamoDbDatabase)
    active, abandoned = (stage, base) if published else (base, stage)
    assert fresh_db._active_generation() == active
    abandoned_partition = f"{abandoned}#SOURCE#do"
    assert list(fresh_db._items(abandoned_partition))

    monkeypatch.setattr("disease.database.dynamodb.time", lambda: 100_000)
    fresh_db.prune_retired_generations()
    assert list(fresh_db._items(abandoned_partition))
    assert not list(fresh_db._items("STAGED_GENERATIONS"))
    assert {item["sk"] for item in fresh_db._items("RETIRED_GENERATIONS")} == {
        abandoned
    }

    monkeypatch.setattr("disease.database.dynamodb.time", lambda: 104_000)
    fresh_db.prune_retired_generations()
    assert not list(fresh_db._items(abandoned_partition))
    assert fresh_db._active_generation() == active
    expected_id = replacement.id if published else original.id
    assert expected_id in fresh_db.get_all_concept_ids()


@pytest.mark.skipif(not IS_TEST_ENV, reason="not in test environment")
def test_db_healthchecks(
    db: AbstractDatabase,
    sources: dict[SourceName, DataSet],
    source_diseases: dict[str, Condition],
):
    # this should always pass here but just double-checking
    assert db.check_schema_initialized(), "schema appears un-initialized"
    # db should be empty
    db.drop_db()
    db.initialize_db()
    assert db.check_schema_initialized(), "schema failed to initialize"
    assert not db.check_tables_populated(), "db should be empty here"

    for name in SourceName:
        db.add_source_metadata(name, sources[name])
    for concept_id, disease in source_diseases.items():
        src_name = PREFIX_LOOKUP[concept_id.split(":", 1)[0].lower()]
        db.add_record(disease, SourceName(src_name))
    db.complete_write_transaction()

    assert db.check_tables_populated(), "db should be populated"


@pytest.mark.skipif(not IS_TEST_ENV, reason="not in test environment")
def test_crud_source_metadata(db: AbstractDatabase, sources: dict[SourceName, DataSet]):
    for name in SourceName:
        db.add_source_metadata(name, sources[name])

    for name in SourceName:
        result = db.get_source_metadata(name)
        assert result is not None
        expected = sources[name]

        # TODO:
        # these checks are preliminary -- should check for exact equality once API migration is done
        assert result.version == expected.version
        assert result.data_license == expected.license.name
        assert result.data_license_url == expected.license.primaryCoding.iris[0].root


@pytest.mark.skipif(not IS_TEST_ENV, reason="not in test environment")
def test_crud_source_records(
    db: AbstractDatabase,
    source_diseases: dict[str, Condition],
    sources: dict[SourceName, DataSet],
):
    for name in SourceName:
        db.add_source_metadata(name, sources[name])
    for concept_id, disease in source_diseases.items():
        src_name = PREFIX_LOOKUP[concept_id.split(":", 1)[0].lower()]
        db.add_record(disease, SourceName(src_name))
    db.complete_write_transaction()

    for concept_id, disease in source_diseases.items():
        source = SourceName(PREFIX_LOOKUP[concept_id.split(":", 1)[0].lower()])
        for term in (concept_id, concept_id.lower(), concept_id.upper()):
            result = db.get_source_records(
                term,
                include_supplemental_mappings=False,
                apply_mapping_negations=False,
            )
            assert result[source][MatchType.CONCEPT_ID] == [disease]


@pytest.mark.skipif(not IS_TEST_ENV, reason="not in test environment")
def test_get_normalization_peers(
    db: AbstractDatabase,
    source_diseases: dict[str, Condition],
    sources: dict[SourceName, DataSet],
):
    records = {
        SourceName.MONDO: source_diseases["mondo:0005072"],
        SourceName.NCIT: source_diseases["ncit:C3270"],
    }
    with db.source_update(list(records)):
        for source, record in records.items():
            db.add_source_metadata(source, sources[source])
            db.add_record(record, source)

    mondo, ncit = records.values()
    assert db.get_normalization_peers(mondo.id) == [ncit]
    assert db.get_normalization_peers(ncit.id) == [mondo]


@pytest.mark.skipif(not IS_TEST_ENV, reason="not in test environment")
def test_get_all_concept_ids(
    db: AbstractDatabase,
    source_diseases: dict[str, Condition],
    sources: dict[SourceName, DataSet],
):
    for name in SourceName:
        db.add_source_metadata(name, sources[name])
    for concept_id, disease in source_diseases.items():
        src_name = PREFIX_LOOKUP[concept_id.split(":", 1)[0].lower()]
        db.add_record(disease, SourceName(src_name))

    # all sources
    result = db.get_all_concept_ids()
    assert result == set(source_diseases)

    # by source
    grouped = defaultdict(set)
    for curie in source_diseases:
        prefix = curie.split(":", 1)[0]
        grouped[prefix].add(curie)
    for src_prefix, concept_ids in grouped.items():
        src = SourceName(PREFIX_LOOKUP[src_prefix.lower()])
        result = db.get_all_concept_ids(src)
        assert set(result) == concept_ids


@pytest.mark.skipif(not IS_TEST_ENV, reason="not in test environment")
def test_get_all_records(
    db: AbstractDatabase,
    source_diseases: dict[str, Condition],
    sources: dict[SourceName, DataSet],
):
    for name in SourceName:
        db.add_source_metadata(name, sources[name])
    for concept_id, disease in source_diseases.items():
        src_name = PREFIX_LOOKUP[concept_id.split(":", 1)[0].lower()]
        db.add_record(disease, SourceName(src_name))

    result = list(db.get_all_records(RecordType.SOURCE))
    assert len(result) == len(source_diseases)
    for source, condition in result:
        assert isinstance(source, SourceName)
        assert source == PREFIX_LOOKUP[condition.id.split(":")[0].lower()]
        assert condition == source_diseases[condition.id]
    assert {condition.id for _, condition in result} == set(source_diseases)
    merged = list(db.get_all_records(RecordType.MERGER))
    assert merged
    for source, condition in merged:
        assert isinstance(source, SourceName)
        assert (
            source
            == PREFIX_LOOKUP[
                coding_to_concept_id(condition.primaryCoding).split(":")[0].lower()
            ]
        )


@pytest.mark.skipif(not IS_TEST_ENV, reason="not in test environment")
def test_delete_source(
    db: AbstractDatabase,
    source_diseases: dict[str, Condition],
    sources: dict[SourceName, DataSet],
):
    for name in SourceName:
        db.add_source_metadata(name, sources[name])
    for concept_id, disease in source_diseases.items():
        src_name = PREFIX_LOOKUP[concept_id.split(":", 1)[0].lower()]
        db.add_record(disease, SourceName(src_name))

    db.complete_write_transaction()

    concept_ids = {
        SourceName.DO: "DOID:769",
        SourceName.ONCOTREE: "oncotree:NBL",
        SourceName.MONDO: "mondo:0005072",
        SourceName.NCIT: "ncit:C3270",
        SourceName.OMIM: "MIM:613065",
    }

    def assert_remaining_sources(remaining_sources: set[SourceName]) -> None:
        for source, concept_id in concept_ids.items():
            matches = db.get_source_records(concept_id)
            records = matches.get(source, {}).get(MatchType.CONCEPT_ID, [])
            assert [record.id for record in records] == (
                [concept_id] if source in remaining_sources else []
            )

    remaining_sources = set(concept_ids)
    assert_remaining_sources(remaining_sources)
    for source in (
        SourceName.OMIM,
        SourceName.NCIT,
        SourceName.NCIT,  # Deleting the same source twice is safe.
        SourceName.MONDO,
        SourceName.ONCOTREE,
        SourceName.DO,
    ):
        db.delete_source(source)
        remaining_sources.discard(source)
        assert_remaining_sources(remaining_sources)


@pytest.mark.skipif(not IS_TEST_ENV, reason="requires a test database")
def test_cross_source_membership(
    db: AbstractDatabase,
    source_diseases: dict[str, Condition],
    sources: dict[SourceName, DataSet],
):
    """A curated edge can bridge two unchanged sources until its owner is deleted."""
    left = source_diseases["mondo:0005072"].model_copy(update={"mappings": []})
    right = source_diseases["ncit:C3270"].model_copy(update={"mappings": []})
    left_xref = ConceptMapping(coding=left.primaryCoding, relation=Relation.EXACT_MATCH)
    right_xref = ConceptMapping(
        coding=right.primaryCoding, relation=Relation.EXACT_MATCH
    )
    bridge = source_diseases["DOID:769"].model_copy(
        update={"mappings": [left_xref, right_xref]}
    )
    with db.source_update([SourceName.MONDO, SourceName.NCIT, SourceName.DO]):
        for source in (SourceName.MONDO, SourceName.NCIT, SourceName.DO):
            db.add_source_metadata(source, sources[source])
        db.add_record(left, SourceName.MONDO)
        db.add_record(right, SourceName.NCIT)
        db.add_record(bridge, SourceName.DO, mapping_negations=[right_xref])

    assert db.get_source_records(right.id, ref_type=RefType.XREFS) == {}
    assert db.get_source_records(
        right.id,
        ref_type=RefType.XREFS,
        apply_mapping_negations=False,
        include_supplemental_mappings=False,
    )[SourceName.DO][MatchType.EXACT_MAPPING] == [bridge]
    assert db.get_normalization_peers(right.id) == []
    augmented_bridge = bridge.model_copy(update={"mappings": [left_xref]})
    assert db.get_normalization_peers(left.id) == [augmented_bridge]

    with db.source_update([SourceName.DO]):
        db.add_source_metadata(SourceName.DO, sources[SourceName.DO])
        db.add_record(
            bridge,
            SourceName.DO,
            mapping_negations=[right_xref],
            supplemental_mappings=[right_xref],
        )
        db.complete_write_transaction()
        assert db.get_normalization_peers(right.id) == []

    group = {left.id, bridge.id, right.id}
    for concept_id in group:
        peers = db.get_normalization_peers(concept_id)
        assert sorted(peer.id for peer in peers) == sorted(group - {concept_id})
    assert db.get_source_records(right.id) == {
        SourceName.NCIT: {MatchType.CONCEPT_ID: [right]},
        SourceName.DO: {MatchType.EXACT_MAPPING: [bridge]},
    }
    assert (
        db.get_source_records(
            right.id, ref_type=RefType.XREFS, include_supplemental_mappings=False
        )
        == {}
    )

    db.delete_source(SourceName.DO)
    for concept_id in group:
        assert db.get_normalization_peers(concept_id) == []


@pytest.mark.skipif(not IS_TEST_ENV, reason="requires a test database")
@pytest.mark.parametrize("independent_exact_match", [False, True])
def test_mapping_negation_views(db, source_diseases, sources, independent_exact_match):
    subject = "DOID:6032"
    target = "ncit:C4207"
    coding = concept_id_to_coding(target)
    exact = ConceptMapping(coding=coding, relation=Relation.EXACT_MATCH)
    broad = ConceptMapping(coding=coding, relation=Relation.BROAD_MATCH)
    supplemental = [broad, exact] if independent_exact_match else [broad]
    disease = source_diseases[subject].model_copy(update={"mappings": [exact]})
    with db.source_update([SourceName.DO]):
        db.add_source_metadata(SourceName.DO, sources[SourceName.DO])
        db.add_record(
            disease,
            SourceName.DO,
            supplemental_mappings=supplemental,
            mapping_negations=[exact],
        )

    assert db.get_source_records(
        target,
        ref_type=RefType.XREFS,
        include_supplemental_mappings=False,
        apply_mapping_negations=False,
    ) == {SourceName.DO: {MatchType.EXACT_MAPPING: [disease]}}
    augmented = db.get_source_records(target)
    assert bool(augmented) is independent_exact_match
    corrected = db.get_source_records(subject)[SourceName.DO][MatchType.CONCEPT_ID][0]
    assert corrected.mappings == supplemental
    ((source, bulk_record),) = db.get_all_records(
        RecordType.SOURCE, apply_mapping_negations=True
    )
    assert source == SourceName.DO
    assert not bulk_record.mappings


@pytest.mark.skipif(not IS_TEST_ENV, reason="requires a test database")
def test_search_mapping_groups(db, source_diseases, sources):
    """An unloaded target can match the same condition in several groups."""
    target = "ncit:C4207"
    coding = concept_id_to_coding(target)
    condition = source_diseases["DOID:6032"].model_copy(
        update={
            "aliases": [target],
            "mappings": [
                ConceptMapping(coding=coding, relation=relation)
                for relation in (Relation.EXACT_MATCH, Relation.RELATED_MATCH)
            ],
        }
    )
    with db.source_update([SourceName.DO]):
        db.add_source_metadata(SourceName.DO, sources[SourceName.DO])
        db.add_record(condition, SourceName.DO)

    handler = QueryHandler(db)
    response = handler.search(target)
    assert set(response.source_matches) == {SourceName.DO}
    assert response.source_matches[SourceName.DO].matches == {
        "ALIAS": [condition],
        "EXACT_MAPPING": [condition],
        "RELATED_MAPPING": [condition],
    }
    assert handler.normalize(target).match_type == MatchType.ALIAS
