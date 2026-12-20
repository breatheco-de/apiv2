"""
Golden tests for BigQuerySet.

Every case is a query that production clients send to /v2/activity/report today. The SQL and bound
parameters are frozen literals, so any change in how BigQuerySet renders them fails here first.
"""

import os
import pickle
from unittest.mock import MagicMock

import pytest
import zstandard
from django.core.cache import cache
from django.db.models import Avg, Count, Sum
from google.cloud import bigquery

from breathecode.activity.models import ACTIVITY_TABLE_NAME
from breathecode.services.google_cloud.big_query import BigQuerySet, validate_identifier

TABLE = f"`test.4geeks.{ACTIVITY_TABLE_NAME}`"
SCOPE_CLAUSE = "(meta.academy = @scope_academy OR meta.academy IS NULL)"
SCOPE_PARAM = ("scope_academy", "INT64", 1)


def run_report(fields=None, by=None, order=None, limit=None, query=None, academy_id=None):
    """Replicate the call order used by V2AcademyActivityReportView."""

    query = query or {}
    client = MagicMock()
    result = BigQuerySet(ACTIVITY_TABLE_NAME, client, "test", "4geeks")

    if fields is not None:
        result = result.select(*fields.split(","))

    if by is not None:
        result = result.group_by(*by.split(","))

    if order is not None:
        result = result.order_by(*order.split(","))

    if limit is not None:
        result = result.limit_by(limit)

    if "filter" in query:
        result = result.filter(**query["filter"])

    if academy_id is not None:
        result = result.scope_academy(academy_id)

    if "grouping_function" in query:
        grouping_function = query["grouping_function"]
        aggs = []
        for value in grouping_function.get("sum", []):
            aggs.append(Sum(value))

        for value in grouping_function.get("count", []):
            aggs.append(Count(value))

        for value in grouping_function.get("avg", []):
            aggs.append(Avg(value))

        result.aggregate(*aggs)
    else:
        result.build()

    args, kwargs = client.query.call_args
    sql = args[0]
    job_config = kwargs.get("job_config")
    params = [(p.name, p.type_, p.value) for p in job_config.query_parameters] if job_config else []

    return sql, params


# Literal inputs only, no Faker or random values.
GOLDEN_CASES = [
    pytest.param(
        {
            "fields": "kind",
            "by": "kind",
            "query": {
                "filter": {"user_id": 42, "meta.cohort": 7},
                "grouping_function": {"count": ["kind"], "avg": ["meta.score"]},
            },
        },
        (
            f"SELECT kind, COUNT(kind) AS count__kind, AVG(meta.score) AS avg__meta__score FROM {TABLE} "
            "WHERE user_id = @x__user_id AND meta.cohort = @x__meta__cohort GROUP BY kind"
        ),
        [("x__user_id", "INT64", 42), ("x__meta__cohort", "INT64", 7)],
        id="app-student-nps",
    ),
    pytest.param(
        {
            "order": "timestamp",
            "query": {"filter": {"user_id": 42, "kind__like": "event_checkin%"}},
        },
        f"SELECT * FROM {TABLE} WHERE user_id = @x__user_id AND kind LIKE @x__kind ORDER BY timestamp DESC",
        [("x__user_id", "INT64", 42), ("x__kind", "STRING", "event_checkin%")],
        id="app-student-events",
    ),
    pytest.param(
        {
            "query": {
                "filter": {"user_id": 42, "kind": "mentorship_session_checkin"},
                "grouping_function": {"count": ["kind"]},
            },
        },
        f"SELECT COUNT(kind) AS count__kind FROM {TABLE} WHERE user_id = @x__user_id AND kind = @x__kind",
        [("x__user_id", "INT64", 42), ("x__kind", "STRING", "mentorship_session_checkin")],
        id="app-student-mentorships",
    ),
    pytest.param(
        {"fields": "kind", "by": "kind", "query": {"filter": {"meta.academy": 1}}},
        f"SELECT kind FROM {TABLE} WHERE meta.academy = @x__meta__academy GROUP BY kind",
        [("x__meta__academy", "INT64", 1)],
        id="admin-docs-count-by-kind",
    ),
    pytest.param(
        {
            "query": {
                "filter": {"meta.academy": 1},
                "grouping_function": {"count": ["kind"], "sum": ["points"]},
            },
        },
        (
            f"SELECT SUM(points) AS sum__points, COUNT(kind) AS count__kind FROM {TABLE} "
            "WHERE meta.academy = @x__meta__academy"
        ),
        [("x__meta__academy", "INT64", 1)],
        id="admin-docs-aggregated",
    ),
    pytest.param(
        {"limit": 5},
        f"SELECT * FROM {TABLE}  LIMIT 5",
        [],
        id="no-filter-limit",
    ),
]


def add_scope(sql: str) -> str:
    """Insert the academy scope where V2AcademyActivityReportView puts it: last condition of the WHERE."""

    tail_start = len(sql)
    for keyword in (" GROUP BY ", " ORDER BY ", " LIMIT "):
        index = sql.find(keyword)
        if index != -1:
            tail_start = min(tail_start, index)

    head, tail = sql[:tail_start], sql[tail_start:]
    if " WHERE " in head:
        return f"{head} AND {SCOPE_CLAUSE}{tail}"

    return f"{head}WHERE {SCOPE_CLAUSE}{tail}"


@pytest.mark.parametrize("request_args,expected_sql,expected_params", GOLDEN_CASES)
def test_unscoped_query_is_byte_identical(request_args, expected_sql, expected_params):
    sql, params = run_report(**request_args)

    assert sql == expected_sql
    assert params == expected_params


@pytest.mark.parametrize("request_args,expected_sql,expected_params", GOLDEN_CASES)
def test_scoped_query_only_adds_the_academy_clause(request_args, expected_sql, expected_params):
    sql, params = run_report(**request_args, academy_id=1)

    assert sql == add_scope(expected_sql)
    assert params == expected_params + [SCOPE_PARAM]


def test_scoped_sql_literals():
    """Spot-check add_scope against hand-written SQL so the helper cannot hide a regression."""

    sql, _ = run_report(limit=5, academy_id=1)
    assert sql == f"SELECT * FROM {TABLE} WHERE {SCOPE_CLAUSE} LIMIT 5"

    sql, _ = run_report(fields="kind", by="kind", query={"filter": {"meta.academy": 1}}, academy_id=1)
    assert sql == (f"SELECT kind FROM {TABLE} WHERE meta.academy = @x__meta__academy AND {SCOPE_CLAUSE} GROUP BY kind")


@pytest.mark.parametrize("request_args,expected_sql,expected_params", GOLDEN_CASES)
def test_param_names_are_unique(request_args, expected_sql, expected_params):
    _, params = run_report(**request_args, academy_id=1)
    names = [name for name, _, _ in params]

    assert len(names) == len(set(names))


def test_user_academy_filter_cannot_collide_with_scope():
    _, params = run_report(query={"filter": {"meta.academy": 2, "meta__academy__gte": 2}}, academy_id=1)
    names = [name for name, _, _ in params]

    assert len(names) == len(set(names))
    assert params[-1] == SCOPE_PARAM


def test_range_filter_on_one_column_gets_distinct_params():
    sql, params = run_report(
        query={"filter": {"timestamp__gte": "2026-01-01", "timestamp__lte": "2026-01-31"}},
        academy_id=1,
    )

    assert sql == (
        f"SELECT * FROM {TABLE} WHERE timestamp >= @x__timestamp AND timestamp <= @x__timestamp_2 AND {SCOPE_CLAUSE}"
    )
    assert params == [
        ("x__timestamp", "STRING", "2026-01-01"),
        ("x__timestamp_2", "STRING", "2026-01-31"),
        SCOPE_PARAM,
    ]


def test_empty_fields_fall_back_to_select_all():
    sql, _ = run_report(fields="", by="", order="")

    assert sql == f"SELECT * FROM {TABLE} "


# Every identifier found in activity/models.py, activity/tasks.py, the app frontend and the academy-admin docs.
VALID_IDENTIFIERS = [
    "id",
    "user_id",
    "kind",
    "timestamp",
    "related.type",
    "related.id",
    "related.slug",
    "meta.cohort",
    "meta.score",
    "meta.academy",
    "meta.survey",
    "points",
]

INVALID_IDENTIFIERS = [
    "kind;DROP",
    "(SELECT 1)",
    "kind DESC--",
    "a`b",
    "a b",
    "*",
    "1abc",
    "meta..x",
    "",
    None,
    1,
]


@pytest.mark.parametrize("name", VALID_IDENTIFIERS)
def test_valid_identifiers(name):
    assert validate_identifier(name) == name


@pytest.mark.parametrize("name", INVALID_IDENTIFIERS)
def test_invalid_identifiers(name):
    with pytest.raises(ValueError):
        validate_identifier(name)


@pytest.mark.parametrize(
    "request_args",
    [
        {"fields": "kind;DROP"},
        {"by": "(SELECT 1)"},
        {"order": "kind DESC--"},
        {"limit": "5;"},
        {"limit": "0"},
        {"query": {"grouping_function": {"count": ["a b"]}}},
        {"query": {"filter": {"a`b": 1}}},
    ],
)
def test_malicious_input_is_rejected_before_querying(request_args):
    with pytest.raises(ValueError):
        run_report(**request_args, academy_id=1)


def test_meta_academy_is_stored_as_int64(db, monkeypatch):
    """The INT64 scope parameter must match the column type add_activity creates for meta.academy."""

    from breathecode.activity import actions
    from breathecode.activity.tasks import add_activity

    monkeypatch.setattr("breathecode.activity.actions.get_activity_meta", MagicMock(return_value={"academy": 1}))
    monkeypatch.setattr("breathecode.activity.actions.get_workers_amount", lambda: 1)
    cache.set("workers", {0: [{"pid": os.getpid(), "created_at": None}]})

    add_activity.delay(1, "nps_answered", related_type="auth.User", related_id=1)

    assert actions.get_activity_meta.call_count == 1
    data = pickle.loads(zstandard.decompress(cache.get("activity:worker-0")))
    meta_schema = next(field for field in data[0]["schema"] if field.name == "meta")

    assert [(f.name, f.field_type) for f in meta_schema.fields] == [("academy", bigquery.enums.SqlTypeNames.INT64)]
