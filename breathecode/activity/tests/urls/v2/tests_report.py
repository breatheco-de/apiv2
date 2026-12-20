"""
Test /report
"""

import json
from unittest.mock import MagicMock, call, patch
from urllib.parse import urlencode

from django.urls.base import reverse_lazy
from django.utils import timezone
from rest_framework import status

from breathecode.activity.models import ACTIVITY_TABLE_NAME
from breathecode.services.google_cloud.big_query import BigQuery
from breathecode.utils.attr_dict import AttrDict

from ...mixins import MediaTestCase

UTC_NOW = timezone.now()
TABLE = f"`test.4geeks.{ACTIVITY_TABLE_NAME}`"
SCOPE_CLAUSE = "(meta.academy = @scope_academy OR meta.academy IS NULL)"
SCOPE_PARAM = ("scope_academy", "INT64", 1)

# Literal rows so response assertions are deterministic.
ROWS = [
    {
        "id": "c5d8cbc54a894dd0983caae1b8507091",
        "user_id": 1,
        "kind": "nps_answered",
        "related": {"type": "feedback.Answer", "id": 10, "slug": None},
        "meta": {"academy": 1, "score": 9},
        "timestamp": "2026-01-01T10:00:00+00:00",
    },
    {
        "id": "c5d8cbc54a894dd0983caae1b8507092",
        "user_id": 2,
        "kind": "event_checkin_assisted",
        "related": {"type": "events.Event", "id": 20, "slug": None},
        "meta": {"academy": None},
        "timestamp": "2026-01-02T10:00:00+00:00",
    },
]


def bigquery_client_mock(rows):
    result_mock = MagicMock()
    result_mock.result.return_value = [AttrDict(**row) for row in rows]

    client_mock = MagicMock()
    client_mock.query.return_value = result_mock

    return client_mock, result_mock


def sent_params(client_mock):
    job_config = client_mock.query.call_args.kwargs.get("job_config")
    return [(p.name, p.type_, p.value) for p in job_config.query_parameters]


class MediaTestSuite(MediaTestCase):

    def setUp(self):
        super().setUp()
        self.model = self.bc.database.create(user=1, academy=1, profile_academy=1, capability="read_activity", role=1)
        self.client.force_authenticate(self.model.user)
        self.bc.request.set_headers(academy=1)

    def request(self, params, rows=None):
        rows = ROWS if rows is None else rows
        url = reverse_lazy("v2:activity:report")
        if params:
            url = f"{url}?{urlencode(params)}"

        client_mock, result_mock = bigquery_client_mock(rows)

        with patch("breathecode.services.google_cloud.big_query.BigQuery.client") as mock:
            mock.return_value = (client_mock, "test", "4geeks")
            response = self.client.get(url)
            client_calls = BigQuery.client.call_args_list

        return response, client_mock, result_mock, client_calls

    def assert_query(self, params, expected_query, expected_params, rows=None):
        response, client_mock, result_mock, client_calls = self.request(params, rows=rows)

        self.bc.check.calls(client_calls, [call()])
        assert client_mock.query.call_args[0][0] == expected_query
        assert sent_params(client_mock) == expected_params
        self.bc.check.calls(result_mock.result.call_args_list, [call()])

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return response.json()

    def assert_bad_request(self, params):
        response, client_mock, _, _ = self.request(params)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        assert response.json()["detail"] == "invalid-report-query"
        assert client_mock.query.call_args_list == []

    def test_no_auth(self):
        self.client.force_authenticate(None)
        url = reverse_lazy("v2:activity:report")
        response = self.client.get(url)

        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    @patch("django.utils.timezone.now", MagicMock(return_value=UTC_NOW))
    def test_get_all_fields(self):
        data = self.assert_query({}, f"SELECT * FROM {TABLE} WHERE {SCOPE_CLAUSE}", [SCOPE_PARAM])

        self.assertEqual(data, ROWS)

    @patch("django.utils.timezone.now", MagicMock(return_value=UTC_NOW))
    def test_get_all_fields_limit(self):
        data = self.assert_query(
            {"limit": 5}, f"SELECT * FROM {TABLE} WHERE {SCOPE_CLAUSE} LIMIT 5", [SCOPE_PARAM], rows=ROWS[:1]
        )

        self.assertEqual(data, ROWS[:1])

    @patch("django.utils.timezone.now", MagicMock(return_value=UTC_NOW))
    def test_get_group(self):
        rows = [{"kind": "nps_answered"}, {"kind": "event_checkin_assisted"}]
        data = self.assert_query(
            {"by": "kind", "fields": "kind"},
            f"SELECT kind FROM {TABLE} WHERE {SCOPE_CLAUSE} GROUP BY kind",
            [SCOPE_PARAM],
            rows=rows,
        )

        self.assertEqual(data, rows)

    @patch("django.utils.timezone.now", MagicMock(return_value=UTC_NOW))
    def test_get_filters(self):
        cases = [
            ("user_id__lte", "<="),
            ("user_id__lt", "<"),
            ("user_id__gte", ">="),
            ("user_id__gt", ">"),
        ]

        for key, operand in cases:
            data = self.assert_query(
                {"query": json.dumps({"filter": {key: 5}})},
                f"SELECT * FROM {TABLE} WHERE user_id {operand} @x__user_id AND {SCOPE_CLAUSE}",
                [("x__user_id", "INT64", 5), SCOPE_PARAM],
            )

            self.assertEqual(data, ROWS)

    @patch("django.utils.timezone.now", MagicMock(return_value=UTC_NOW))
    def test_get_aggregations(self):
        cases = [
            ("sum", "id", "SUM(id) AS sum__id", {"sum__id": 3}),
            ("count", "kind", "COUNT(kind) AS count__kind", {"count__kind": 2}),
            ("avg", "user_id", "AVG(user_id) AS avg__user_id", {"avg__user_id": 1.5}),
        ]

        for function, attribute, select, row in cases:
            data = self.assert_query(
                {"query": json.dumps({"grouping_function": {function: [attribute]}})},
                f"SELECT {select} FROM {TABLE} WHERE {SCOPE_CLAUSE}",
                [SCOPE_PARAM],
                rows=[row],
            )

            self.assertEqual(data, [row])

    # Exact queries sent by app/src/pages/cohort/[cohortSlug]/student/[studentId]/index.jsx
    @patch("django.utils.timezone.now", MagicMock(return_value=UTC_NOW))
    def test_app_student_page_nps(self):
        query = {
            "filter": {"user_id": 42, "meta.cohort": 7},
            "grouping_function": {"count": ["kind"], "avg": ["meta.score"]},
        }
        rows = [{"kind": "nps_answered", "count__kind": 3, "avg__meta__score": 8.5}]

        data = self.assert_query(
            {"query": json.dumps(query), "by": "kind", "fields": "kind"},
            (
                f"SELECT kind, COUNT(kind) AS count__kind, AVG(meta.score) AS avg__meta__score FROM {TABLE} "
                f"WHERE user_id = @x__user_id AND meta.cohort = @x__meta__cohort AND {SCOPE_CLAUSE} GROUP BY kind"
            ),
            [("x__user_id", "INT64", 42), ("x__meta__cohort", "INT64", 7), SCOPE_PARAM],
            rows=rows,
        )

        self.assertEqual(data, rows)

    @patch("django.utils.timezone.now", MagicMock(return_value=UTC_NOW))
    def test_app_student_page_events(self):
        query = {"filter": {"user_id": 42, "kind__like": "event_checkin%"}}

        data = self.assert_query(
            {"query": json.dumps(query), "order": "timestamp"},
            (
                f"SELECT * FROM {TABLE} WHERE user_id = @x__user_id AND kind LIKE @x__kind AND {SCOPE_CLAUSE} "
                "ORDER BY timestamp DESC"
            ),
            [("x__user_id", "INT64", 42), ("x__kind", "STRING", "event_checkin%"), SCOPE_PARAM],
        )

        self.assertEqual(data, ROWS)

    @patch("django.utils.timezone.now", MagicMock(return_value=UTC_NOW))
    def test_app_student_page_mentorships(self):
        query = {
            "filter": {"user_id": 42, "kind": "mentorship_session_checkin"},
            "grouping_function": {"count": ["kind"]},
        }
        rows = [{"count__kind": 4}]

        data = self.assert_query(
            {"query": json.dumps(query)},
            f"SELECT COUNT(kind) AS count__kind FROM {TABLE} WHERE user_id = @x__user_id AND kind = @x__kind AND {SCOPE_CLAUSE}",
            [("x__user_id", "INT64", 42), ("x__kind", "STRING", "mentorship_session_checkin"), SCOPE_PARAM],
            rows=rows,
        )

        self.assertEqual(data, rows)

    @patch("django.utils.timezone.now", MagicMock(return_value=UTC_NOW))
    def test_user_academy_filter_keeps_scope_and_distinct_params(self):
        self.assert_query(
            {"query": json.dumps({"filter": {"meta.academy": 1}})},
            f"SELECT * FROM {TABLE} WHERE meta.academy = @x__meta__academy AND {SCOPE_CLAUSE}",
            [("x__meta__academy", "INT64", 1), SCOPE_PARAM],
        )

    @patch("django.utils.timezone.now", MagicMock(return_value=UTC_NOW))
    def test_other_academy_filter_cannot_remove_scope(self):
        self.assert_query(
            {"query": json.dumps({"filter": {"meta.academy": 2}})},
            f"SELECT * FROM {TABLE} WHERE meta.academy = @x__meta__academy AND {SCOPE_CLAUSE}",
            [("x__meta__academy", "INT64", 2), SCOPE_PARAM],
        )

    @patch("django.utils.timezone.now", MagicMock(return_value=UTC_NOW))
    def test_empty_fields_selects_all(self):
        self.assert_query({"fields": ""}, f"SELECT * FROM {TABLE} WHERE {SCOPE_CLAUSE}", [SCOPE_PARAM])

    def test_injection_attempts_are_rejected(self):
        cases = [
            {"fields": "kind;DROP"},
            {"by": "(SELECT 1)"},
            {"order": "kind DESC--"},
            {"limit": "5;"},
            {"query": json.dumps({"grouping_function": {"count": ["a b"]}})},
            {"query": json.dumps({"filter": {"a`b": 1}})},
            {"query": "{not json"},
            {"query": "[]"},
        ]

        for params in cases:
            self.assert_bad_request(params)
