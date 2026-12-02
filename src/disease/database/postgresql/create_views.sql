CREATE VIEW disease_references (concept_id, term, kind, is_supplemental, is_negated) AS
    SELECT concept_id, label, 'label', is_supplemental, false FROM disease_labels
    UNION ALL
    SELECT concept_id, alias, 'alias', is_supplemental, false FROM disease_aliases
    UNION ALL
    SELECT concept_id, xref, 'xref', is_supplemental, is_negated FROM disease_xrefs
    UNION ALL
    SELECT concept_id, associated_with, 'associated_with', is_supplemental, is_negated
    FROM disease_associations;

CREATE VIEW disease_neighbors (concept_id, peer_id) AS
    WITH edges AS NOT MATERIALIZED (
        SELECT x.concept_id, target.concept_id AS peer_id
        FROM disease_xrefs x
        JOIN disease_concepts target ON lower(target.concept_id) = lower(x.xref)
        WHERE NOT x.is_negated AND target.concept_id <> x.concept_id
    )
    SELECT concept_id, peer_id FROM edges
    UNION ALL
    SELECT peer_id, concept_id FROM edges;
