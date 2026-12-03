"""Test how source conditions are combined into normalized conditions."""

import pytest
from deepdiff import DeepDiff
from ga4gh.va_spec.base import Condition

from disease.aggregation import aggregate_conditions


@pytest.fixture(
    params=[
        ("ncit:C35424", ["DOID:1703", "mondo:0002083", "ncit:C35424"]),
        ("ncit:C167370", ["ncit:C167370"]),
        ("mondo:0010648", ["MIM:309200", "mondo:0010648"]),
    ],
    ids=["ncit-led-group", "singleton", "mondo-led-group"],
)
def groups_for_aggregation(
    request: pytest.FixtureRequest,
    source_diseases: dict[str, Condition],
    expected_normalized_diseases: dict[str, Condition],
) -> tuple[list[Condition], Condition]:
    primary_id, member_ids = request.param
    members = [source_diseases[member_id] for member_id in member_ids]
    expected = expected_normalized_diseases[f"normalize.disease.{primary_id}"]
    # The JSON fixture omits extensions when there are none.
    if expected.extensions is None:
        expected = expected.model_copy(update={"extensions": []})
    return members, expected


def test_group_aggregation(
    groups_for_aggregation: tuple[list[Condition], Condition],
):
    members, expected = groups_for_aggregation

    actual = aggregate_conditions(members)

    diff = DeepDiff(expected, actual, ignore_order=True, report_repetition=True)
    assert diff == {}, diff.pretty()
