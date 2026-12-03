"""Test database classes.

A lot of these tests are slightly more roundabout than they need to be until the
migration to VA-Spec for everything is complete.
"""

from collections import defaultdict
from collections.abc import Generator
from unittest.mock import Mock

import pytest
from ga4gh.core.models import ConceptMapping, Relation
from ga4gh.va_spec.base import Condition, DataSet

from disease.config import get_config
from disease.database import create_db
from disease.database.database import AbstractDatabase
from disease.database.dynamodb import DynamoDbDatabase
from disease.schemas import (
    PREFIX_LOOKUP,
    MappingJustification,
    RecordType,
    RefType,
    SourceName,
    SssomMapping,
    coding_to_concept_id,
    concept_id_to_coding,
    mapcon_to_disease,
)

IS_DDB = not get_config().db_url.lower().startswith("postgres")
IS_TEST_ENV = get_config().test


@pytest.mark.parametrize("independent_exact_match", [False, True])
def test_dynamodb_indexes_mapping_negation_by_predicate(independent_exact_match):
    subject = "DOID:6032"
    target = "ncit:C4207"
    coding = concept_id_to_coding(target)
    exact_match = ConceptMapping(coding=coding, relation=Relation.EXACT_MATCH)
    disease = Condition(
        id=subject,
        primaryCoding=concept_id_to_coding(subject),
        mappings=[
            exact_match,
            ConceptMapping(coding=coding, relation=Relation.BROAD_MATCH),
        ],
    )
    db = DynamoDbDatabase.__new__(DynamoDbDatabase)
    db.batch = Mock()
    db.add_record(
        disease,
        SourceName.DO,
        supplemental_mappings=[exact_match] if independent_exact_match else [],
        mapping_negations=[
            ConceptMapping(coding=coding, relation=Relation.EXACT_MATCH)
        ],
    )

    items = (call.kwargs["Item"] for call in db.batch.put_item.call_args_list)
    assert [
        (item["label_and_type"], item["is_negated"], item["has_supplemental"])
        for item in items
        if item["item_type"] in {RefType.XREFS, RefType.ASSOCIATED_WITH}
    ] == [
        (f"{target.lower()}##{RefType.XREFS}", True, independent_exact_match),
        (f"{target.lower()}##{RefType.ASSOCIATED_WITH}", False, False),
    ]


@pytest.mark.skipif(not IS_TEST_ENV, reason="not in test environment")
@pytest.mark.parametrize("independent_exact_match", [False, True])
def test_mapping_negation_views(db, diseases, sources, independent_exact_match):
    subject = "DOID:6032"
    target = "ncit:C4207"
    coding = concept_id_to_coding(target)
    supplemental = [ConceptMapping(coding=coding, relation=Relation.BROAD_MATCH)]
    if independent_exact_match:
        supplemental.append(
            ConceptMapping(coding=coding, relation=Relation.EXACT_MATCH)
        )
    db.add_source_metadata(SourceName.DO, sources[SourceName.DO])
    db.add_record(
        diseases[subject],
        SourceName.DO,
        supplemental_mappings=supplemental,
        mapping_negations=[
            ConceptMapping(coding=coding, relation=Relation.EXACT_MATCH)
        ],
    )
    db.complete_write_transaction()

    expected_augmented = [subject] if independent_exact_match else []
    assert db.get_refs_by_type(target, RefType.XREFS) == expected_augmented
    assert (
        db.get_refs_by_type(target, RefType.XREFS, include_supplemental=True)
        == expected_augmented
    )
    assert db.get_refs_by_type(target, RefType.XREFS, include_supplemental=False) == [
        subject
    ]
    assert target in db.get_record_by_id(subject)["xrefs"]
    assert (
        target
        not in db.get_record_by_id(subject, apply_mapping_negations=True)["xrefs"]
    )
    corrected = db.get_record_by_id(
        subject,
        apply_mapping_negations=True,
        include_supplemental_mappings=True,
        as_condition=True,
    )
    assert [
        mapping.relation
        for mapping in corrected.mappings
        if mapping.coding.id == target
    ] == [mapping.relation for mapping in supplemental]
    (bulk_record,) = db.get_all_records(
        RecordType.IDENTITY, apply_mapping_negations=True
    )
    assert target not in bulk_record["xrefs"]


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
def test_db_healthchecks(
    db: AbstractDatabase,
    sources: dict[SourceName, DataSet],
    diseases: dict[str, Condition],
    merged_diseases: dict[str, Condition],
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
    for concept_id, disease in diseases.items():
        src_name = PREFIX_LOOKUP[concept_id.split(":", 1)[0].lower()]
        db.add_record(disease, SourceName(src_name))
    for record in merged_diseases.values():
        db.add_merged_record(record)
    db.complete_write_transaction()

    assert db.check_tables_populated(), "db should be populated"


@pytest.mark.skipif(not IS_TEST_ENV, reason="not in test environment")
def test_crud_source_metadata(db: AbstractDatabase, sources: dict[SourceName, DataSet]):
    for name in SourceName:
        db.add_source_metadata(name, sources[name])

    for name in SourceName:
        result = db.get_source_metadata(name)
        expected = sources[name]

        # TODO:
        # these checks are preliminary -- should check for exact equality once API migration is done
        assert result.version == expected.version
        assert result.data_license == expected.license.name
        assert result.data_license_url == expected.license.primaryCoding.iris[0].root


@pytest.mark.skipif(not IS_TEST_ENV, reason="not in test environment")
def test_crud_source_records(
    db: AbstractDatabase,
    diseases: dict[str, Condition],
    sources: dict[SourceName, DataSet],
):
    for name in SourceName:
        db.add_source_metadata(name, sources[name])
    for concept_id, disease in diseases.items():
        src_name = PREFIX_LOOKUP[concept_id.split(":", 1)[0].lower()]
        db.add_record(disease, SourceName(src_name))
    db.complete_write_transaction()

    for concept_id, disease_mapcon in diseases.items():
        expected = mapcon_to_disease(disease_mapcon).model_dump()
        expected["merge_ref"] = None
        expected["src_name"] = PREFIX_LOOKUP[concept_id.split(":", 1)[0].lower()]
        expected["item_type"] = "identity"
        result = db.get_record_by_id(concept_id)
        assert result == expected

    # check case sensitivity
    for concept_id, disease_mapcon in diseases.items():
        expected = mapcon_to_disease(disease_mapcon).model_dump()
        expected["merge_ref"] = None
        expected["src_name"] = PREFIX_LOOKUP[concept_id.split(":", 1)[0].lower()]
        expected["item_type"] = "identity"
        result = db.get_record_by_id(concept_id.lower(), case_sensitive=False)
        assert result == expected

        result = db.get_record_by_id(concept_id.upper(), case_sensitive=False)
        assert result == expected


@pytest.mark.skipif(not IS_TEST_ENV, reason="not in test environment")
def test_get_all_concept_ids(
    db: AbstractDatabase,
    diseases: dict[str, Condition],
    sources: dict[SourceName, DataSet],
):
    for name in SourceName:
        db.add_source_metadata(name, sources[name])
    for concept_id, disease in diseases.items():
        src_name = PREFIX_LOOKUP[concept_id.split(":", 1)[0].lower()]
        db.add_record(disease, SourceName(src_name))

    # all sources
    result = db.get_all_concept_ids()
    assert result == set(diseases)

    # by source
    grouped = defaultdict(set)
    for curie in diseases:
        prefix = curie.split(":", 1)[0]
        grouped[prefix].add(curie)
    for src_prefix, concept_ids in grouped.items():
        src = SourceName(PREFIX_LOOKUP[src_prefix.lower()])
        result = db.get_all_concept_ids(src)
        assert set(result) == concept_ids


@pytest.mark.skipif(not IS_TEST_ENV, reason="not in test environment")
def test_supplemental_mappings_inclusion(
    db: AbstractDatabase,
    diseases: dict[str, Condition],
    sources: dict[SourceName, DataSet],
):
    concept_id = "DOID:769"
    curated_target = "ncit:C4207"
    curated_mapping = SssomMapping(
        subject_id=concept_id,
        predicate_id=Relation.EXACT_MATCH,
        object_id=curated_target,
        mapping_justification=MappingJustification.MANUAL_MAPPING_CURATION,
        author_id=None,
    ).to_concept_mapping()
    db.add_source_metadata(SourceName.DO, sources[SourceName.DO])
    db.add_record(
        diseases[concept_id],
        SourceName.DO,
        supplemental_mappings=[curated_mapping],
    )
    db.complete_write_transaction()

    assert db.get_refs_by_type(curated_target, RefType.XREFS) == [concept_id]
    assert db.get_refs_by_type(
        curated_target, RefType.XREFS, include_supplemental=True
    ) == [concept_id]
    assert (
        db.get_refs_by_type(curated_target, RefType.XREFS, include_supplemental=False)
        == []
    )

    source = db.get_record_by_id(concept_id)
    assert source is not None
    assert curated_target not in source["xrefs"]
    expected_augmented = {**source, "xrefs": [*source["xrefs"], curated_target]}
    augmented = db.get_record_by_id(
        concept_id, include_supplemental_mappings=True, as_condition=True
    )
    (stored_mapping,) = (
        mapping for mapping in augmented.mappings if mapping.coding.id == curated_target
    )
    assert stored_mapping.relation == Relation.EXACT_MATCH
    assert {ext.name: ext.value for ext in stored_mapping.extensions} == {
        "mapping_justification": "semapv:ManualMappingCuration",
    }
    assert (
        db.get_record_by_id(concept_id, include_supplemental_mappings=True)
        == expected_augmented
    )

    assert list(db.get_all_records(RecordType.IDENTITY)) == [source]
    assert list(
        db.get_all_records(RecordType.IDENTITY, include_supplemental_mappings=True)
    ) == [expected_augmented]
    assert db.get_record_by_id(concept_id) == source


@pytest.mark.skipif(not IS_TEST_ENV, reason="not in test environment")
def test_get_all_records(
    db: AbstractDatabase,
    diseases: dict[str, Condition],
    sources: dict[SourceName, DataSet],
):
    for name in SourceName:
        db.add_source_metadata(name, sources[name])
    for concept_id, disease in diseases.items():
        src_name = PREFIX_LOOKUP[concept_id.split(":", 1)[0].lower()]
        db.add_record(disease, SourceName(src_name))

    result = list(db.get_all_records(RecordType.IDENTITY))
    assert len(result) == len(diseases)
    assert {r["concept_id"] for r in result} == set(diseases)


@pytest.mark.skipif(not IS_TEST_ENV, reason="not in test environment")
def test_get_all_merged_records(
    db: AbstractDatabase,
    merged_diseases: dict[str, Condition],
):
    for record in merged_diseases.values():
        db.add_merged_record(record)

    results = list(db.get_all_records(RecordType.MERGER))
    assert len(results) == len(merged_diseases)
    grouped_results = {r["concept_id"]: r for r in results}
    for merged_disease in merged_diseases.values():
        key_id = coding_to_concept_id(merged_disease.primaryCoding)
        expected = mapcon_to_disease(merged_disease).model_dump(exclude_none=True)
        expected["item_type"] = RecordType.MERGER.value
        assert grouped_results[key_id] == expected


@pytest.mark.skipif(not IS_TEST_ENV, reason="not in test environment")
def test_get_refs_by_type(
    db: AbstractDatabase,
    diseases: dict[str, Condition],
    sources: dict[SourceName, DataSet],
):
    for name in SourceName:
        db.add_source_metadata(name, sources[name])
    for concept_id, disease in diseases.items():
        src_name = PREFIX_LOOKUP[concept_id.split(":", 1)[0].lower()]
        db.add_record(disease, SourceName(src_name))

    # label
    results = db.get_refs_by_type("neuroblastoma", RefType.LABEL)
    assert set(results) == {"oncotree:NBL", "DOID:769", "mondo:0005072", "ncit:C3270"}
    results = db.get_refs_by_type("Intracholecystic Papillary Neoplasm", RefType.LABEL)
    assert set(results) == {"oncotree:ICPN"}

    # alias
    results = db.get_refs_by_type("nsclc", RefType.ALIASES)
    assert set(results) == {
        "ncit:C2926",
        "mondo:0005233",
        "oncotree:NSCLC",
        "DOID:3908",
    }
    results = db.get_refs_by_type("MAFD2", RefType.ALIASES)
    assert set(results) == {"MIM:309200", "mondo:0010648"}

    # xrefs
    results = db.get_refs_by_type("ncit:C3270", RefType.XREFS)
    assert set(results) == {"oncotree:NBL", "DOID:769", "mondo:0005072"}
    results = db.get_refs_by_type("DOID:5695", RefType.XREFS)
    assert set(results) == {"mondo:0003587"}

    # assoc with
    results = db.get_refs_by_type("orphanet:635", RefType.ASSOCIATED_WITH)
    assert set(results) == {"DOID:769", "mondo:0005072"}
    results = db.get_refs_by_type("umls:C0349631", RefType.ASSOCIATED_WITH)
    assert set(results) == {"DOID:1703", "mondo:0002083", "ncit:C35424"}


@pytest.mark.skipif(not IS_TEST_ENV, reason="not in test environment")
def test_merged_crud(
    db: AbstractDatabase,
    diseases: dict[str, Condition],
    merged_diseases: dict[str, Condition],
    merged_groups: dict[str, list[str]],
    sources: dict[SourceName, DataSet],
):
    for name in SourceName:
        db.add_source_metadata(name, sources[name])
    for concept_id, disease in diseases.items():
        src_name = PREFIX_LOOKUP[concept_id.split(":", 1)[0].lower()]
        db.add_record(disease, SourceName(src_name))
    for merged_id, merged_disease in merged_diseases.items():
        db.add_merged_record(merged_disease)
        for grp_member_id in merged_groups[merged_id]:
            db.update_merge_ref(grp_member_id, merged_id)

    for merged_id in merged_diseases:
        for grp_member_id in merged_groups[merged_id]:
            result = db.get_record_by_id(grp_member_id)
            assert result["merge_ref"] == merged_id

    for merged_id, merged_disease in merged_diseases.items():
        expected = mapcon_to_disease(merged_disease).model_dump(exclude_none=True)
        expected["item_type"] = RecordType.MERGER.value
        assert db.get_record_by_id(merged_id, merge=True) == expected
        assert (
            db.get_record_by_id(merged_id.upper(), case_sensitive=False, merge=True)
            == expected
        )

    db.delete_normalized_concepts()
    for merged_id in merged_diseases:
        for grp_member_id in merged_groups[merged_id]:
            result = db.get_record_by_id(grp_member_id)
            assert result.get("merge_ref") is None


@pytest.mark.skipif(not IS_TEST_ENV, reason="not in test environment")
def test_delete_source(
    db: AbstractDatabase,
    diseases: dict[str, Condition],
    sources: dict[SourceName, DataSet],
):
    for name in SourceName:
        db.add_source_metadata(name, sources[name])
    for concept_id, disease in diseases.items():
        src_name = PREFIX_LOOKUP[concept_id.split(":", 1)[0].lower()]
        db.add_record(disease, SourceName(src_name))

    assert db.get_record_by_id("DOID:769")
    assert db.get_record_by_id("oncotree:NBL")
    assert db.get_record_by_id("mondo:0005072")
    assert db.get_record_by_id("ncit:C3270")
    assert db.get_record_by_id("MIM:613065")
    db.delete_source(SourceName.OMIM)
    assert db.get_record_by_id("DOID:769")
    assert db.get_record_by_id("oncotree:NBL")
    assert db.get_record_by_id("mondo:0005072")
    assert db.get_record_by_id("ncit:C3270")
    assert not db.get_record_by_id("MIM:613065")
    db.delete_source(SourceName.NCIT)
    db.delete_source(SourceName.NCIT)  # check idempotency, why not
    assert db.get_record_by_id("DOID:769")
    assert db.get_record_by_id("oncotree:NBL")
    assert db.get_record_by_id("mondo:0005072")
    assert not db.get_record_by_id("ncit:C3270")
    assert not db.get_record_by_id("MIM:613065")
    db.delete_source(SourceName.MONDO)
    assert db.get_record_by_id("DOID:769")
    assert db.get_record_by_id("oncotree:NBL")
    assert not db.get_record_by_id("mondo:0005072")
    assert not db.get_record_by_id("ncit:C3270")
    assert not db.get_record_by_id("MIM:613065")
    db.delete_source(SourceName.ONCOTREE)
    assert db.get_record_by_id("DOID:769")
    assert not db.get_record_by_id("oncotree:NBL")
    assert not db.get_record_by_id("mondo:0005072")
    assert not db.get_record_by_id("ncit:C3270")
    assert not db.get_record_by_id("MIM:613065")
    db.delete_source(SourceName.DO)
    assert not db.get_record_by_id("DOID:769")
    assert not db.get_record_by_id("oncotree:NBL")
    assert not db.get_record_by_id("mondo:0005072")
    assert not db.get_record_by_id("ncit:C3270")
    assert not db.get_record_by_id("MIM:613065")


@pytest.mark.skipif(not IS_TEST_ENV, reason="not in test environment")
def test_stored_mapping_negation(db: AbstractDatabase, sources):
    subject = "DOID:6032"
    target = "ncit:C4207"
    coding = concept_id_to_coding(target)
    exact = ConceptMapping(coding=coding, relation=Relation.EXACT_MATCH)
    broad = ConceptMapping(coding=coding, relation=Relation.BROAD_MATCH)
    concept = Condition(
        id=subject,
        name="a disease",
        primaryCoding=concept_id_to_coding(subject),
        mappings=[exact, broad],
    )
    db.add_source_metadata(SourceName.DO, sources[SourceName.DO])
    db.add_record(concept, SourceName.DO, mapping_negations=[exact])
    db.complete_write_transaction()

    original = db.get_record_by_id(subject, as_condition=True)
    corrected = db.get_record_by_id(
        subject, as_condition=True, apply_mapping_negations=True
    )
    assert original.mappings == [exact, broad]
    assert corrected.mappings == [broad]
