"""Store Disease Normalizer data in DynamoDB as published generations.

Each generation contains source records, metadata, term references, and
normalization memberships under keys scoped to its generation ID. The
``DATABASE`` / ``ACTIVE`` item points to the published generation. Each read
operation resolves that pointer once and uses the same ID for its lookups.

An update stages a new generation, copies forward records and metadata for
sources that were not replaced, and builds references and memberships before
publishing. The pointer changes only if it still matches the update's starting
generation, or is still absent for the first publication. Publication records
the previous generation's retirement in the same transaction. Failed updates
also record their staged generation for cleanup. Retired data stays available
for an hour and can then be pruned by a later publication or an explicit call
to ``prune_retired_generations()``.
"""

import logging
from collections import defaultdict
from collections.abc import Generator, Iterable
from contextlib import contextmanager
from functools import lru_cache
from hashlib import sha256
from os import environ
from time import sleep, time
from uuid import uuid4

import boto3
import click
from boto3.dynamodb.conditions import Key
from botocore.exceptions import BotoCoreError, ClientError
from ga4gh.core.models import ConceptMapping, Relation
from ga4gh.va_spec.base import Condition, DataSet

from disease.aggregation import aggregate_conditions
from disease.config import get_config
from disease.database.database import (
    AWS_ENV_VAR_NAME,
    SKIP_AWS_DB_ENV_NAME,
    VALID_AWS_ENV_NAMES,
    AbstractDatabase,
    AwsEnvName,
    DatabaseException,
    DatabaseReadException,
    DatabaseWriteException,
    confirm_aws_db_use,
)
from disease.schemas import (
    NAMESPACE_LOOKUP,
    DataLicenseAttributes,
    MatchType,
    RecordType,
    RefType,
    SourceDataSet,
    SourceMeta,
    SourceName,
    SourcePriority,
    coding_to_concept_id,
    mapcon_to_disease,
)

_logger = logging.getLogger(__name__)
_MAX_PARTITION_KEY_BYTES = 2048
_GENERATION_GRACE_SECONDS = 3600
_RETIRED_GENERATIONS = "RETIRED_GENERATIONS"


class DynamoDbDatabase(AbstractDatabase):
    """Disease Normalizer database client for DynamoDB."""

    def __init__(self, db_url: str | None = None, **db_args) -> None:
        """Initialize Database class.

        :param str db_url: URL endpoint for DynamoDB source
        :Keyword Arguments:
            * region_name: AWS region (defaults to "us-east-2")
        """
        self.disease_table = environ.get("DISEASE_DYNAMO_TABLE", "disease_normalizer")

        region_name = db_args.get("region_name", "us-east-2")

        if AWS_ENV_VAR_NAME in environ:
            if get_config().test:
                msg = f"Cannot have both DISEASE_NORM_TEST and {AWS_ENV_VAR_NAME} set."
                raise DatabaseException(msg)

            aws_env = environ[AWS_ENV_VAR_NAME]
            if aws_env not in VALID_AWS_ENV_NAMES:
                msg = f"{AWS_ENV_VAR_NAME} must be one of {VALID_AWS_ENV_NAMES}"
                raise DatabaseException(msg)

            skip_confirmation = environ.get(SKIP_AWS_DB_ENV_NAME)
            if (not skip_confirmation) or (
                skip_confirmation and skip_confirmation != "true"
            ):
                confirm_aws_db_use(environ[AWS_ENV_VAR_NAME])

            boto_params = {"region_name": region_name}

            if aws_env == AwsEnvName.DEVELOPMENT:
                self.disease_table = environ.get(
                    "DISEASE_DYNAMO_TABLE", "disease_normalizer_nonprod"
                )
        else:
            endpoint_url = db_url or get_config().db_url
            click.echo(f"***Using Disease Database Endpoint: {endpoint_url}***")
            boto_params = {"region_name": region_name, "endpoint_url": endpoint_url}

        self.dynamodb = boto3.resource("dynamodb", **boto_params)
        self.dynamodb_client = boto3.client("dynamodb", **boto_params)

        # Only create tables for local instance
        envs_do_not_create_tables = {AWS_ENV_VAR_NAME, "DISEASE_NORM_TEST"}
        if not set(envs_do_not_create_tables) & set(environ):
            self.initialize_db()

        self.diseases = self.dynamodb.Table(self.disease_table)
        self._base: str | None = None
        self._stage: str | None = None
        self._batch = None
        self._replaced: set[SourceName] = set()
        self._written: set[tuple[SourceName, str]] = set()
        self._managed = False

    def list_tables(self) -> list[str]:
        """Return names of tables in database.

        :return: Table names in DynamoDB
        """
        return [
            name
            for page in self.dynamodb_client.get_paginator("list_tables").paginate()
            for name in page["TableNames"]
        ]

    def drop_db(self) -> None:
        """Delete all tables from database. Requires manual confirmation.

        :raise DatabaseWriteException: if called in a protected setting with
            confirmation silenced.
        """
        try:
            if not self._check_delete_okay():
                return
        except DatabaseWriteException:
            _logger.exception("Encountered DB write error when trying to drop DB")
            raise
        self._reset_update()
        if self.disease_table in self.list_tables():
            table = self.dynamodb.Table(self.disease_table)
            table.delete()
            table.wait_until_not_exists()

    def check_schema_initialized(self) -> bool:
        """Check the primary key and ownership index used by this storage layout."""
        if self.disease_table not in self.list_tables():
            return False
        table = self.dynamodb.Table(self.disease_table)
        return table.key_schema == [
            {"AttributeName": "pk", "KeyType": "HASH"},
            {"AttributeName": "sk", "KeyType": "RANGE"},
        ] and any(
            index["IndexName"] == "src_index"
            and index["KeySchema"] == [{"AttributeName": "src_name", "KeyType": "HASH"}]
            for index in table.global_secondary_indexes or []
        )

    def initialize_db(self) -> None:
        """Create the diseases table, or validate an existing table before use."""
        if self.disease_table in self.list_tables():
            if not self.check_schema_initialized():
                msg = "Incompatible DynamoDB schema."
                raise DatabaseException(msg)
            return
        table = self.dynamodb.create_table(
            TableName=self.disease_table,
            BillingMode="PAY_PER_REQUEST",
            KeySchema=[
                {"AttributeName": "pk", "KeyType": "HASH"},
                {"AttributeName": "sk", "KeyType": "RANGE"},
            ],
            AttributeDefinitions=[
                {"AttributeName": name, "AttributeType": "S"}
                for name in ("pk", "sk", "src_name")
            ],
            GlobalSecondaryIndexes=[
                {
                    "IndexName": "src_index",
                    "KeySchema": [{"AttributeName": "src_name", "KeyType": "HASH"}],
                    "Projection": {"ProjectionType": "KEYS_ONLY"},
                }
            ],
        )
        table.wait_until_exists()

    def _active_generation(self) -> str | None:
        """Read the published generation ID consistently, or return None before publication."""
        item = self.diseases.get_item(
            Key={"pk": "DATABASE", "sk": "ACTIVE"}, ConsistentRead=True
        ).get("Item")
        return item["generation"] if item else None

    @staticmethod
    def _source_key(generation: str, source: str, sk: str) -> dict:
        return {"pk": f"{generation}#SOURCE#{source.lower()}", "sk": sk}

    def _items(self, pk: str, **kwargs) -> Generator[dict, None, None]:
        while True:
            page = self.diseases.query(
                KeyConditionExpression=Key("pk").eq(pk), ConsistentRead=True, **kwargs
            )
            yield from page["Items"]
            if "LastEvaluatedKey" not in page:
                return
            kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]

    def _begin_update(self) -> None:
        if self._stage is None:
            self._base = self._active_generation()
            self._stage = uuid4().hex
            self._batch = self.diseases.batch_writer(overwrite_by_pkeys=["pk", "sk"])

    def _reset_update(self) -> None:
        self._stage = self._base = self._batch = None
        self._written.clear()
        self._replaced.clear()

    @contextmanager
    def source_update(
        self, sources: Iterable[SourceName]
    ) -> Generator[None, None, None]:
        """Replace selected releases and publish their indexes in a single update."""
        if self._stage is not None or self._managed:
            msg = "A source update is already in progress"
            raise RuntimeError(msg)
        self._begin_update()
        self._replaced.update(sources)
        self._managed = True
        try:
            yield
            self._publish()
        except BaseException:
            self._retire_abandoned_stage()
            raise
        finally:
            self._managed = False
            self._reset_update()

    def _put_source_item(self, source: SourceName, sk: str, **attributes) -> None:
        self._begin_update()
        key = self._source_key(self._stage, source, sk)
        self._batch.put_item(Item={**key, "src_name": source.value, **attributes})
        self._written.add((source, sk))

    def add_source_metadata(self, source_name: SourceName, source: DataSet) -> None:
        """Stage source metadata alongside the source's conditions."""
        self._put_source_item(source_name, "METADATA", data=source.model_dump_json())

    def add_record(
        self,
        disease: Condition,
        src_name: SourceName,
        *,
        supplemental_mappings: list[ConceptMapping] | None = None,
        mapping_negations: list[ConceptMapping] | None = None,
    ) -> None:
        """Stage a source condition and its separate curation."""
        concept_id = coding_to_concept_id(disease.primaryCoding)
        corrected = self._without_negated_mappings(disease, mapping_negations or [])
        targets = {
            coding_to_concept_id(m.coding).lower()
            for m in [*(corrected.mappings or []), *(supplemental_mappings or [])]
            if m.relation == Relation.EXACT_MATCH
        }
        self._put_source_item(
            src_name,
            f"RECORD#{concept_id.lower()}",
            concept_id=concept_id,
            exact_targets=sorted(targets),
            data=disease.model_dump_json(exclude_none=True),
            curated_mappings=[m.model_dump_json() for m in supplemental_mappings or []],
            mapping_negations=[m.model_dump_json() for m in mapping_negations or []],
        )

    def delete_source(self, src_name: SourceName) -> None:
        """Remove source-owned data and rebuild peers for surviving records."""
        if self._stage is None:
            base = self._active_generation()
            if base is None or not next(
                self._items(self._source_key(base, src_name, "")["pk"], Limit=1), None
            ):
                return
            # Use the inspected generation in the conditional publication.
            self._begin_update()
            if self._base != base:
                self._reset_update()
                msg = "The published generation changed during source deletion"
                raise DatabaseWriteException(msg)
        self._replaced.add(src_name)
        for source, sk in list(self._written):
            if source == src_name:
                self._batch.delete_item(Key=self._source_key(self._stage, source, sk))
                self._written.remove((source, sk))
        if not self._managed:
            self.complete_write_transaction()

    def complete_write_transaction(self) -> None:
        """Flush staged writes. A managed multi-source update publishes on exit."""
        if self._stage is None:
            return
        if self._managed:
            self._batch.__exit__(None, None, None)
            return
        try:
            self._publish()
        except BaseException:
            self._retire_abandoned_stage()
            raise
        finally:
            self._reset_update()

    def _publish(self) -> None:
        """Finish the staged generation and conditionally make it active."""
        generation = self._stage
        if self._base:
            for source in SourceName:
                if source in self._replaced:
                    continue
                pk = self._source_key(self._base, source, "")["pk"]
                for item in self._items(pk):
                    if (source, item["sk"]) not in self._written:
                        item.update(self._source_key(generation, source, item["sk"]))
                        self._batch.put_item(Item=item)
        self._batch.__exit__(None, None, None)
        self._build_indexes(generation)
        active = {"pk": {"S": "DATABASE"}, "sk": {"S": "ACTIVE"}}
        publication = {
            "TableName": self.disease_table,
            "Item": {**active, "generation": {"S": generation}},
            "ConditionExpression": "attribute_not_exists(pk)",
        }
        if self._base:
            publication.update(
                ConditionExpression="#generation = :base",
                ExpressionAttributeNames={"#generation": "generation"},
                ExpressionAttributeValues={":base": {"S": self._base}},
            )
        writes = [
            {
                "ConditionCheck": {
                    "TableName": self.disease_table,
                    "Key": self._retired_generation_key(generation),
                    "ConditionExpression": "attribute_not_exists(pk)",
                }
            },
            {"Put": publication},
        ]
        if self._base:
            writes.append({"Put": self._retirement(self._base)})
        self.dynamodb_client.transact_write_items(TransactItems=writes)
        try:
            self.prune_retired_generations()
        except (BotoCoreError, ClientError):
            _logger.exception("Could not prune retired DynamoDB generations")

    @staticmethod
    def _retired_generation_key(generation: str) -> dict:
        return {"pk": {"S": _RETIRED_GENERATIONS}, "sk": {"S": generation}}

    def _retirement(self, generation: str) -> dict:
        return {
            "TableName": self.disease_table,
            "Item": {
                **self._retired_generation_key(generation),
                "delete_after": {"N": str(int(time()) + _GENERATION_GRACE_SECONDS)},
            },
            "ConditionExpression": "attribute_not_exists(pk)",
        }

    def _retire_abandoned_stage(self) -> None:
        """Record a failed stage for cleanup, even if publication's outcome is unknown."""
        try:
            self.dynamodb_client.transact_write_items(
                TransactItems=[
                    {
                        "ConditionCheck": {
                            "TableName": self.disease_table,
                            "Key": {"pk": {"S": "DATABASE"}, "sk": {"S": "ACTIVE"}},
                            "ConditionExpression": (
                                "attribute_not_exists(pk) OR #generation <> :stage"
                            ),
                            "ExpressionAttributeNames": {"#generation": "generation"},
                            "ExpressionAttributeValues": {":stage": {"S": self._stage}},
                        }
                    },
                    {"Put": self._retirement(self._stage)},
                ]
            )
        except ClientError as exc:
            # A committed publication or an existing retirement marker needs no work.
            reasons = exc.response.get("CancellationReasons", [])
            if not any(
                reason.get("Code") == "ConditionalCheckFailed" for reason in reasons
            ):
                _logger.exception("Could not retire abandoned DynamoDB generation")
        except BotoCoreError:
            _logger.exception("Could not retire abandoned DynamoDB generation")

    def prune_retired_generations(self) -> None:
        """Delete expired generations after allowing an hour for in-flight reads.

        Publication runs this automatically. It can also be called between updates
        to reclaim space once the grace period has elapsed.
        """
        expired = {
            item["sk"]
            for item in self._items(_RETIRED_GENERATIONS)
            if item["delete_after"] <= time()
        }
        if not expired:
            return
        expired.discard(self._active_generation())
        if not expired:
            return
        pages = self.dynamodb_client.get_paginator("scan").paginate(
            TableName=self.disease_table,
            ConsistentRead=True,
            ProjectionExpression="pk, sk",
        )
        with self.diseases.batch_writer() as writer:
            for page in pages:
                for item in page["Items"]:
                    if item["pk"]["S"].partition("#")[0] in expired:
                        writer.delete_item(
                            Key={"pk": item["pk"]["S"], "sk": item["sk"]["S"]}
                        )
        for generation in expired:
            self.diseases.delete_item(
                Key={"pk": _RETIRED_GENERATIONS, "sk": generation}
            )

    def _condition(self, item: dict, supplemental: bool, negations: bool) -> Condition:
        condition = Condition.model_validate_json(item["data"])
        if negations:
            condition = self._without_negated_mappings(
                condition,
                [
                    ConceptMapping.model_validate_json(m)
                    for m in item["mapping_negations"]
                ],
            )
        if supplemental and item["curated_mappings"]:
            condition = self._with_supplemental_mappings(
                condition,
                [
                    ConceptMapping.model_validate_json(m)
                    for m in item["curated_mappings"]
                ],
            )
        return condition

    def _records(
        self, generation: str, sources: Iterable[SourceName], **kwargs
    ) -> Generator[dict, None, None]:
        for source in sources:
            pk = self._source_key(generation, source, "")["pk"]
            for item in self._items(pk, **kwargs):
                if item["sk"].startswith("RECORD#"):
                    yield item

    @staticmethod
    def _references(
        item: dict,
    ) -> Generator[tuple[str, str, str, bool, bool], None, None]:
        condition = Condition.model_validate_json(item["data"])
        concept_id = item["concept_id"]
        yield concept_id, "concept_id", "", False, False
        namespace, _, local_id = concept_id.lower().partition(":")
        if any(
            namespace == ns and local_id.startswith(prefix)
            for prefix, ns in NAMESPACE_LOOKUP.items()
        ):
            yield local_id, "concept_id", "", False, False
        if condition.name:
            yield condition.name, "label", "", False, False
        for alias in condition.aliases or []:
            yield alias, "alias", "", False, False
        rejected = {
            (coding_to_concept_id(m.coding).lower(), m.relation)
            for m in map(ConceptMapping.model_validate_json, item["mapping_negations"])
        }
        for supplemental, mappings in (
            (False, condition.mappings or []),
            (True, map(ConceptMapping.model_validate_json, item["curated_mappings"])),
        ):
            for mapping in mappings:
                term = coding_to_concept_id(mapping.coding).lower()
                kind = (
                    "xref"
                    if mapping.relation == Relation.EXACT_MATCH
                    else "associated_with"
                )
                negated = not supplemental and (term, mapping.relation) in rejected
                yield (
                    term,
                    kind,
                    Relation(mapping.relation).value,
                    supplemental,
                    negated,
                )

    def _build_indexes(self, generation: str) -> None:
        """Build the undirected graph using effective exact matches between loaded IDs."""
        owners = {}
        edges = defaultdict(set)
        for item in self._records(
            generation,
            SourceName,
            ProjectionExpression="sk, concept_id, src_name, exact_targets",
        ):
            concept = item["concept_id"].lower()
            if concept in owners:
                msg = f"Multiple sources own {concept}"
                raise DatabaseWriteException(msg)
            owners[concept] = item["src_name"]
            edges[concept].update(item["exact_targets"])
        loaded = set(owners)
        for concept in owners:
            edges[concept].intersection_update(loaded)
            for peer in tuple(edges[concept]):
                edges[peer].add(concept)

        grouped = set()
        remaining = loaded
        with self.diseases.batch_writer(overwrite_by_pkeys=["pk", "sk"]) as writer:
            while remaining:
                seed = remaining.pop()
                component = {seed}
                stack = [seed]
                while stack:
                    neighbors = edges[stack.pop()] & remaining
                    remaining.difference_update(neighbors)
                    component.update(neighbors)
                    stack.extend(neighbors)
                if len(component) == 1:
                    continue
                grouped.update(component)
                members = sorted(component)
                for concept in members:
                    writer.put_item(
                        Item={
                            "pk": f"{generation}#CONCEPT#{concept}",
                            "sk": "MEMBERSHIP",
                            "src_name": owners[concept],
                            "peers": {
                                peer: owners[peer]
                                for peer in members
                                if peer != concept
                            },
                        }
                    )
            for item in self._records(generation, SourceName):
                concept = item["concept_id"].lower()
                for term, kind, predicate, supplemental, negated in self._references(
                    item
                ):
                    normalized = term.strip().lower()
                    if not normalized:
                        continue
                    writer.put_item(
                        Item={
                            "pk": self._term_partition(generation, normalized),
                            "sk": f"{kind}#{int(supplemental)}#{predicate}#{concept}",
                            "concept_id": concept,
                            "src_name": item["src_name"],
                            "ref_type": kind,
                            "is_supplemental": supplemental,
                            "is_negated": negated,
                            "grouped": concept in grouped,
                        }
                    )

    def _read_generation(self) -> str | None:
        """Publish pending standalone writes before resolving the generation for a read."""
        if self._stage and not self._managed:
            self.complete_write_transaction()
        return self._active_generation()

    def get_source_metadata(self, src_name: str | SourceName) -> SourceMeta | None:
        """Read metadata from the published generation."""
        generation = self._read_generation()
        if not generation:
            return None
        return self._metadata(generation, src_name)

    @lru_cache(maxsize=32)  # noqa: B019 -- published generations are immutable
    def _metadata(self, generation: str, src_name: str) -> SourceMeta | None:
        item = self.diseases.get_item(
            Key=self._source_key(generation, src_name, "METADATA"), ConsistentRead=True
        ).get("Item")
        if not item:
            return None
        dataset = SourceDataSet.model_validate_json(item["data"])
        return SourceMeta(
            data_license=dataset.license.name,
            data_license_url=dataset.get_data_license_url(),
            version=dataset.version,
            data_url=dataset.get_data_url(),
            rdp_url=dataset.get_rdp_url(),
            data_license_attributes=DataLicenseAttributes(
                **dataset.get_license_attributes()
            ),
        )

    @staticmethod
    def _term_partition(generation: str, term: str) -> str:
        key = f"{generation}#TERM#{term.strip().lower()}"
        if len(key.encode()) <= _MAX_PARTITION_KEY_BYTES:
            return key
        return f"{generation}#LONG_TERM#{sha256(key.encode()).hexdigest()}"

    def _matches(
        self, generation: str | None, term: str, supplemental: bool, negations: bool
    ) -> Generator[dict, None, None]:
        if generation:
            for ref in self._items(self._term_partition(generation, term)):
                if (supplemental or not ref["is_supplemental"]) and (
                    not negations or not ref["is_negated"]
                ):
                    yield ref

    def _fetch(
        self,
        generation: str,
        owners: dict[str, str],
        supplemental: bool,
        negations: bool,
    ) -> dict[str, Condition]:
        keys = [
            self._source_key(generation, source, f"RECORD#{concept}")
            for concept, source in owners.items()
        ]
        records = {}
        for start in range(0, len(keys), 100):
            request = {
                self.disease_table: {
                    "Keys": keys[start : start + 100],
                    "ConsistentRead": True,
                }
            }
            for attempt in range(10):
                page = self.dynamodb.batch_get_item(RequestItems=request)
                for item in page["Responses"].get(self.disease_table, []):
                    records[item["concept_id"].lower()] = self._condition(
                        item, supplemental, negations
                    )
                request = page.get("UnprocessedKeys")
                if not request:
                    break
                sleep(min(0.05 * 2**attempt, 2))
            else:
                msg = "DynamoDB left source records unprocessed"
                raise DatabaseReadException(msg)
        if len(records) != len(owners):
            msg = "Missing source records in the published generation"
            raise DatabaseReadException(msg)
        return records

    def get_source_records(
        self,
        term: str,
        *,
        ref_type: RefType | None = None,
        include_supplemental_mappings: bool = True,
        apply_mapping_negations: bool = True,
        sources: list[SourceName] | None = None,
    ) -> dict[SourceName, dict[MatchType, list[Condition]]]:
        """Return eligible matching conditions grouped by source and match type."""
        generation = self._read_generation()
        if not generation:
            return {}
        matches = defaultdict(set)
        owners = {}
        for ref in self._matches(
            generation, term, include_supplemental_mappings, apply_mapping_negations
        ):
            source = SourceName(ref["src_name"])
            if (sources is not None and source not in sources) or (
                ref_type and ref_type != ref["ref_type"]
            ):
                continue
            concept = ref["concept_id"]
            matches[source, MatchType[ref["ref_type"].upper()]].add(concept)
            owners[concept] = source
        records = self._fetch(
            generation, owners, include_supplemental_mappings, apply_mapping_negations
        )
        result = {}
        for (source, kind), ids in matches.items():
            result.setdefault(source, {})[kind] = [records[i] for i in sorted(ids)]
        return result

    def get_normalization_members(self, term: str) -> tuple[MatchType, list[Condition]]:
        """Resolve the best augmented match and retrieve its connected component."""
        generation = self._read_generation()
        term = term.strip().lower().removeprefix("normalize.disease.")
        kinds = ["concept_id", *(r.value for r in RefType)]
        winner = min(
            self._matches(generation, term, True, True),
            key=lambda r: (
                not r["grouped"],
                kinds.index(r["ref_type"]),
                SourcePriority[r["src_name"].upper()],
                r["concept_id"],
            ),
            default=None,
        )
        if winner is None:
            return MatchType.NO_MATCH, []
        concept = winner["concept_id"]
        owners = self._member_owners(generation, concept, winner["src_name"])
        records = self._fetch(generation, owners, True, True)
        return MatchType[winner["ref_type"].upper()], [
            records[i] for i in sorted(records)
        ]

    def _member_owners(
        self, generation: str, concept: str, source: str
    ) -> dict[str, str]:
        membership = self.diseases.get_item(
            Key={"pk": f"{generation}#CONCEPT#{concept}", "sk": "MEMBERSHIP"},
            ConsistentRead=True,
        ).get("Item", {})
        return {concept: source, **membership.get("peers", {})}

    def get_all_concept_ids(self, source: SourceName | None = None) -> set[str]:
        """List source concept IDs in the published generation."""
        generation = self._read_generation()
        return (
            {
                item["concept_id"]
                for item in self._records(
                    generation, [source] if source else SourceName
                )
            }
            if generation
            else set()
        )

    def get_all_records(
        self,
        record_type: RecordType = RecordType.SOURCE,
        *,
        include_supplemental_mappings: bool = False,
        apply_mapping_negations: bool = False,
    ) -> Generator[dict, None, None]:
        """Iterate source records or aggregate each published component once."""
        generation = self._read_generation()
        if not generation:
            return
        seen = set()
        for item in self._records(generation, SourceName):
            concept = item["concept_id"].lower()
            if concept in seen:
                continue
            if record_type == RecordType.MERGER:
                owners = self._member_owners(generation, concept, item["src_name"])
                seen.update(owners)
                condition = aggregate_conditions(
                    list(self._fetch(generation, owners, True, True).values())
                )
                source = owners[coding_to_concept_id(condition.primaryCoding).lower()]
            else:
                condition = self._condition(
                    item, include_supplemental_mappings, apply_mapping_negations
                )
                source = item["src_name"]
            yield {**mapcon_to_disease(condition).model_dump(), "src_name": source}

    def check_tables_populated(self) -> bool:
        """Check that the published generation has source metadata and conditions."""
        generation = self._read_generation()
        if not generation:
            return False
        for source in SourceName:
            key = self._source_key(generation, source, "METADATA")
            if "Item" not in self.diseases.get_item(Key=key, ConsistentRead=True):
                return False
        return next(self._records(generation, SourceName), None) is not None

    def close_connection(self) -> None:
        """Discard unpublished work and close the underlying clients."""
        self._reset_update()
        self.dynamodb.meta.client.close()
        self.dynamodb_client.close()
