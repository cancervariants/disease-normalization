"""Aggregate a normalization component using source priority."""

from ga4gh.core.models import ConceptMapping, Relation
from ga4gh.va_spec.base import Condition

from disease.schemas import (
    DISEASE_CONCEPT_TYPE,
    PREFIX_LOOKUP,
    SourcePriority,
    coding_to_concept_id,
)


def aggregate_conditions(records: list[Condition]) -> Condition:
    """Combine the properties of a nonempty group without modifying its members.

    :param records: Source conditions belonging to one normalization group.
    :return: A normalized condition with the highest-priority member's primary
        coding and name, and the group's combined aliases, mappings, and extensions.
    """

    def priority(record: Condition) -> tuple[int, str]:
        concept_id = coding_to_concept_id(record.primaryCoding)
        source = PREFIX_LOOKUP[concept_id.split(":", 1)[0].lower()]
        return SourcePriority[source.upper()], concept_id

    primary, *peers = sorted(records, key=priority)
    aliases = list(primary.aliases or [])
    mappings = list(primary.mappings or [])
    extensions = list(primary.extensions or [])
    for peer in peers:
        aliases.extend(peer.aliases or [])
        mappings.extend(peer.mappings or [])
        mappings.append(
            ConceptMapping(coding=peer.primaryCoding, relation=Relation.EXACT_MATCH)
        )
        extensions.extend(peer.extensions or [])

    unique_mappings = []
    for mapping in mappings:
        if (
            mapping.coding.id != primary.primaryCoding.id
            and mapping not in unique_mappings
        ):
            unique_mappings.append(mapping)
    return Condition(
        id=f"normalize.disease.{coding_to_concept_id(primary.primaryCoding)}",
        conceptType=DISEASE_CONCEPT_TYPE,
        primaryCoding=primary.primaryCoding,
        name=primary.name,
        aliases=list(dict.fromkeys(aliases)),
        mappings=unique_mappings or None,
        extensions=list({e.name: e for e in extensions}.values()),
    )
