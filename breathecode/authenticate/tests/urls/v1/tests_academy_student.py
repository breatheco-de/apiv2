"""
Test cases for /academy/student
"""

import os
import datetime
import urllib.parse
from unittest.mock import MagicMock, call, patch

from django.urls.base import reverse_lazy
from django.utils import dateparse, timezone
from rest_framework import status
from dateutil.relativedelta import relativedelta

import breathecode.notify.actions as actions
from breathecode.utils.api_view_extensions.api_view_extension_handlers import APIViewExtensionHandlers

from ...mixins.new_auth_test_case import AuthTestCase

PROFILE_ACADEMY_STATUS = [
    "INVITED",
    "ACTIVE",
]


def generate_user_invite(data: dict) -> dict:
    return {
        "academy_id": None,
        "author_id": None,
        "cohort_id": None,
        "course_id": None,
        "email": None,
        "is_email_validated": False,
        "conversion_info": None,
        "has_marketing_consent": False,
        "event_slug": None,
        "asset_slug": None,
        "first_name": None,
        "id": 0,
        "last_name": None,
        "phone": "",
        "role_id": None,
        "sent_at": None,
        "status": "PENDING",
        "subscription_seat_id": None,
        "syllabus_id": None,
        "token": "",
        "process_message": "",
        "process_status": "PENDING",
        "user_id": None,
        "city": None,
        "country": None,
        "latitude": None,
        "longitude": None,
        "email_quality": None,
        "email_status": None,
        "expires_at": None,
        "student_plan_access": None,
        "created_by_admin": False,
        **data,
    }


UTC_NOW = timezone.now()
UTC_PAST_DATE = timezone.datetime(2024, 1, 1, tzinfo=datetime.timezone.utc)

A_YEAR_AGO = dateparse.parse_date("2014-01-01")


def getrandbits(n):
    return int(n * (10**37) + n)


TOKEN = str(getrandbits(128))


def format_profile_academy(self, profile_academy, role, academy):
    return {
        "academy": {"id": academy.id, "name": academy.name, "slug": academy.slug},
        "address": profile_academy.address,
        "created_at": self.datetime_to_iso(profile_academy.created_at),
        "email": profile_academy.email,
        "first_name": profile_academy.first_name,
        "id": profile_academy.id,
        "last_name": profile_academy.last_name,
        "phone": profile_academy.phone,
        "role": {
            "id": role.slug,
            "display_slug": role.display_slug,
            "name": role.name,
            "slug": role.slug,
        },
        "status": profile_academy.status,
        "user": {
            "email": profile_academy.user.email,
            "first_name": profile_academy.user.first_name,
            "profile": None,
            "id": profile_academy.user.id,
            "last_name": profile_academy.user.last_name,
        },
    }


class StudentGetTestSuite(AuthTestCase):
    """Authentication test suite"""

    def test_academy_student_without_auth(self):
        """Test /academy/student without auth"""
        url = reverse_lazy("authenticate:academy_student")
        response = self.client.get(url)
        json = response.json()

        self.assertEqual(
            json,
            {
                "detail": "Authentication credentials were not provided.",
                "status_code": status.HTTP_401_UNAUTHORIZED,
            },
        )
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_academy_student_without_capability(self):
        """Test /academy/student"""
        self.headers(academy=1)
        self.bc.database.create(authenticate=True)
        url = reverse_lazy("authenticate:academy_student")
        response = self.client.get(url)
        json = response.json()

        self.assertEqual(
            json,
            {"detail": "You (user: 1) don't have this capability: read_student " "for academy 1", "status_code": 403},
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_academy_student_without_academy(self):
        """Test /academy/student"""
        self.headers(academy=1)
        role = "konan"
        self.bc.database.create(authenticate=True, role=role, capability="read_student")
        url = reverse_lazy("authenticate:academy_student")
        response = self.client.get(url)
        json = response.json()

        self.assertEqual(
            json,
            {"detail": "You (user: 1) don't have this capability: read_student " "for academy 1", "status_code": 403},
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_academy_student_without_student(self):
        """Test /academy/student"""
        self.headers(academy=1)
        role = "konan"
        model = self.bc.database.create(authenticate=True, role=role, capability="read_student", profile_academy=True)
        url = reverse_lazy("authenticate:academy_student")
        response = self.client.get(url)
        json = response.json()

        self.assertEqual(json, [])
        self.assertEqual(
            self.all_profile_academy_dict(),
            [
                {
                    "academy_id": 1,
                    "address": None,
                    "email": None,
                    "first_name": None,
                    "id": 1,
                    "last_name": None,
                    "phone": "",
                    "role_id": "konan",
                    "status": "INVITED",
                    "user_id": 1,
                }
            ],
        )

    def test_academy_student(self):
        """Test /academy/student"""
        self.headers(academy=1)
        role = "student"
        model = self.bc.database.create(authenticate=True, role=role, capability="read_student", profile_academy=True)
        url = reverse_lazy("authenticate:academy_student")
        response = self.client.get(url)
        json = response.json()
        expected = [
            {
                "academy": {
                    "id": model["profile_academy"].academy.id,
                    "name": model["profile_academy"].academy.name,
                    "slug": model["profile_academy"].academy.slug,
                },
                "address": model["profile_academy"].address,
                "created_at": self.datetime_to_iso(model["profile_academy"].created_at),
                "email": model["profile_academy"].email,
                "first_name": model["profile_academy"].first_name,
                "id": model["profile_academy"].id,
                "last_name": model["profile_academy"].last_name,
                "phone": model["profile_academy"].phone,
                "role": {"id": "student", "display_slug": "student", "name": "student", "slug": "student"},
                "status": "INVITED",
                "user": {
                    "email": model["profile_academy"].user.email,
                    "first_name": model["profile_academy"].user.first_name,
                    "profile": None,
                    "id": model["profile_academy"].user.id,
                    "last_name": model["profile_academy"].user.last_name,
                },
            }
        ]

        self.assertEqual(json, expected)
        self.assertEqual(
            self.all_profile_academy_dict(),
            [
                {
                    "academy_id": 1,
                    "address": None,
                    "email": None,
                    "first_name": None,
                    "id": 1,
                    "last_name": None,
                    "phone": "",
                    "role_id": "student",
                    "status": "INVITED",
                    "user_id": 1,
                }
            ],
        )

    """
    🔽🔽🔽 With profile
    """

    def test_academy_student__with_profile(self):
        """Test /academy/student"""
        self.headers(academy=1)
        role = "student"
        model = self.bc.database.create(
            authenticate=True, role=role, capability="read_student", profile_academy=True, profile=True
        )
        url = reverse_lazy("authenticate:academy_student")
        response = self.client.get(url)
        json = response.json()
        expected = [
            {
                "academy": {
                    "id": model["profile_academy"].academy.id,
                    "name": model["profile_academy"].academy.name,
                    "slug": model["profile_academy"].academy.slug,
                },
                "address": model["profile_academy"].address,
                "created_at": self.datetime_to_iso(model["profile_academy"].created_at),
                "email": model["profile_academy"].email,
                "first_name": model["profile_academy"].first_name,
                "id": model["profile_academy"].id,
                "last_name": model["profile_academy"].last_name,
                "phone": model["profile_academy"].phone,
                "role": {"id": "student", "display_slug": "student", "name": "student", "slug": "student"},
                "status": "INVITED",
                "user": {
                    "email": model["profile_academy"].user.email,
                    "first_name": model["profile_academy"].user.first_name,
                    "profile": {"avatar_url": None},
                    "id": model["profile_academy"].user.id,
                    "last_name": model["profile_academy"].user.last_name,
                },
            }
        ]

        self.assertEqual(json, expected)
        self.assertEqual(
            self.all_profile_academy_dict(),
            [
                {
                    "academy_id": 1,
                    "address": None,
                    "email": None,
                    "first_name": None,
                    "id": 1,
                    "last_name": None,
                    "phone": "",
                    "role_id": "student",
                    "status": "INVITED",
                    "user_id": 1,
                }
            ],
        )

    """
    🔽🔽🔽 GET query like
    """

    def test_academy_student_query_like_full_name(self):
        """Test /academy/student"""
        self.headers(academy=1)
        base = self.bc.database.create(authenticate=True, role="student", capability="read_student")

        profile_academy_kwargs = {
            "email": "b@b.com",
            "first_name": "Rene",
            "last_name": "Descartes",
        }
        profile_academy_kwargs_2 = {
            "email": "a@a.com",
            "first_name": "Rene",
            "last_name": "Lopez",
        }
        model_1 = self.bc.database.create(
            profile_academy=True, profile_academy_kwargs=profile_academy_kwargs, models=base
        )

        model_2 = self.bc.database.create(
            profile_academy=True, profile_academy_kwargs=profile_academy_kwargs_2, models=base
        )

        base_url = reverse_lazy("authenticate:academy_student")
        url = f"{base_url}?like=Rene Descartes"

        response = self.client.get(url)
        json = response.json()
        expected = [
            {
                "academy": {
                    "id": model_1["profile_academy"].academy.id,
                    "name": model_1["profile_academy"].academy.name,
                    "slug": model_1["profile_academy"].academy.slug,
                },
                "address": model_1["profile_academy"].address,
                "created_at": self.datetime_to_iso(model_1["profile_academy"].created_at),
                "email": model_1["profile_academy"].email,
                "first_name": model_1["profile_academy"].first_name,
                "id": model_1["profile_academy"].id,
                "last_name": model_1["profile_academy"].last_name,
                "phone": model_1["profile_academy"].phone,
                "role": {"id": "student", "display_slug": "student", "name": "student", "slug": "student"},
                "status": "INVITED",
                "user": {
                    "email": model_1["profile_academy"].user.email,
                    "first_name": model_1["profile_academy"].user.first_name,
                    "profile": None,
                    "id": model_1["profile_academy"].user.id,
                    "last_name": model_1["profile_academy"].user.last_name,
                },
            }
        ]

        self.assertEqual(json, expected)
        self.assertEqual(
            self.all_profile_academy_dict(),
            [
                {
                    "academy_id": 1,
                    "address": model_1["profile_academy"].address,
                    "email": model_1["profile_academy"].email,
                    "first_name": model_1["profile_academy"].first_name,
                    "id": 1,
                    "last_name": model_1["profile_academy"].last_name,
                    "phone": model_1["profile_academy"].phone,
                    "role_id": "student",
                    "status": "INVITED",
                    "user_id": 1,
                },
                {
                    "academy_id": 2,
                    "address": model_2["profile_academy"].address,
                    "email": model_2["profile_academy"].email,
                    "first_name": model_2["profile_academy"].first_name,
                    "id": 2,
                    "last_name": model_2["profile_academy"].last_name,
                    "phone": model_2["profile_academy"].phone,
                    "role_id": "student",
                    "status": "INVITED",
                    "user_id": 1,
                },
            ],
        )

    def test_academy_student_query_like_first_name(self):
        """Test /academy/student"""
        self.headers(academy=1)
        base = self.bc.database.create(authenticate=True, role="student", capability="read_student")

        profile_academy_kwargs = {
            "email": "b@b.com",
            "first_name": "Rene",
            "last_name": "Descartes",
        }
        profile_academy_kwargs_2 = {
            "email": "a@a.com",
            "first_name": "Michael",
            "last_name": "Jordan",
        }
        model_1 = self.bc.database.create(
            profile_academy=True, profile_academy_kwargs=profile_academy_kwargs, models=base
        )

        model_2 = self.bc.database.create(
            profile_academy=True, profile_academy_kwargs=profile_academy_kwargs_2, models=base
        )

        base_url = reverse_lazy("authenticate:academy_student")
        url = f"{base_url}?like=Rene"

        response = self.client.get(url)
        json = response.json()
        expected = [
            {
                "academy": {
                    "id": model_1["profile_academy"].academy.id,
                    "name": model_1["profile_academy"].academy.name,
                    "slug": model_1["profile_academy"].academy.slug,
                },
                "address": model_1["profile_academy"].address,
                "created_at": self.datetime_to_iso(model_1["profile_academy"].created_at),
                "email": model_1["profile_academy"].email,
                "first_name": model_1["profile_academy"].first_name,
                "id": model_1["profile_academy"].id,
                "last_name": model_1["profile_academy"].last_name,
                "phone": model_1["profile_academy"].phone,
                "role": {"id": "student", "display_slug": "student", "name": "student", "slug": "student"},
                "status": "INVITED",
                "user": {
                    "email": model_1["profile_academy"].user.email,
                    "first_name": model_1["profile_academy"].user.first_name,
                    "profile": None,
                    "id": model_1["profile_academy"].user.id,
                    "last_name": model_1["profile_academy"].user.last_name,
                },
            }
        ]

        self.assertEqual(json, expected)
        self.assertEqual(
            self.all_profile_academy_dict(),
            [
                {
                    "academy_id": 1,
                    "address": model_1["profile_academy"].address,
                    "email": model_1["profile_academy"].email,
                    "first_name": model_1["profile_academy"].first_name,
                    "id": 1,
                    "last_name": model_1["profile_academy"].last_name,
                    "phone": model_1["profile_academy"].phone,
                    "role_id": "student",
                    "status": "INVITED",
                    "user_id": 1,
                },
                {
                    "academy_id": 2,
                    "address": model_2["profile_academy"].address,
                    "email": model_2["profile_academy"].email,
                    "first_name": model_2["profile_academy"].first_name,
                    "id": 2,
                    "last_name": model_2["profile_academy"].last_name,
                    "phone": model_2["profile_academy"].phone,
                    "role_id": "student",
                    "status": "INVITED",
                    "user_id": 1,
                },
            ],
        )

    def test_academy_student_query_like_last_name(self):
        """Test /academy/student"""
        self.headers(academy=1)
        base = self.bc.database.create(authenticate=True, role="student", capability="read_student")

        profile_academy_kwargs = {
            "email": "b@b.com",
            "first_name": "Rene",
            "last_name": "Descartes",
        }
        profile_academy_kwargs_2 = {
            "email": "a@a.com",
            "first_name": "Michael",
            "last_name": "Jordan",
        }
        model_1 = self.bc.database.create(
            profile_academy=True, profile_academy_kwargs=profile_academy_kwargs, models=base
        )

        model_2 = self.bc.database.create(
            profile_academy=True, profile_academy_kwargs=profile_academy_kwargs_2, models=base
        )

        base_url = reverse_lazy("authenticate:academy_student")
        url = f"{base_url}?like=Descartes"

        response = self.client.get(url)
        json = response.json()
        expected = [
            {
                "academy": {
                    "id": model_1["profile_academy"].academy.id,
                    "name": model_1["profile_academy"].academy.name,
                    "slug": model_1["profile_academy"].academy.slug,
                },
                "address": model_1["profile_academy"].address,
                "created_at": self.datetime_to_iso(model_1["profile_academy"].created_at),
                "email": model_1["profile_academy"].email,
                "first_name": model_1["profile_academy"].first_name,
                "id": model_1["profile_academy"].id,
                "last_name": model_1["profile_academy"].last_name,
                "phone": model_1["profile_academy"].phone,
                "role": {"id": "student", "display_slug": "student", "name": "student", "slug": "student"},
                "status": "INVITED",
                "user": {
                    "email": model_1["profile_academy"].user.email,
                    "first_name": model_1["profile_academy"].user.first_name,
                    "profile": None,
                    "id": model_1["profile_academy"].user.id,
                    "last_name": model_1["profile_academy"].user.last_name,
                },
            }
        ]

        self.assertEqual(json, expected)
        self.assertEqual(
            self.all_profile_academy_dict(),
            [
                {
                    "academy_id": 1,
                    "address": model_1["profile_academy"].address,
                    "email": model_1["profile_academy"].email,
                    "first_name": model_1["profile_academy"].first_name,
                    "id": 1,
                    "last_name": model_1["profile_academy"].last_name,
                    "phone": model_1["profile_academy"].phone,
                    "role_id": "student",
                    "status": "INVITED",
                    "user_id": 1,
                },
                {
                    "academy_id": 2,
                    "address": model_2["profile_academy"].address,
                    "email": model_2["profile_academy"].email,
                    "first_name": model_2["profile_academy"].first_name,
                    "id": 2,
                    "last_name": model_2["profile_academy"].last_name,
                    "phone": model_2["profile_academy"].phone,
                    "role_id": "student",
                    "status": "INVITED",
                    "user_id": 1,
                },
            ],
        )

    def test_academy_student_query_like_email(self):
        """Test /academy/student"""
        self.headers(academy=1)
        base = self.bc.database.create(authenticate=True, role="student", capability="read_student")

        profile_academy_kwargs = {
            "email": "b@b.com",
            "first_name": "Rene",
            "last_name": "Descartes",
        }
        profile_academy_kwargs_2 = {
            "email": "a@a.com",
            "first_name": "Michael",
            "last_name": "Jordan",
        }
        model_1 = self.bc.database.create(
            profile_academy=True, profile_academy_kwargs=profile_academy_kwargs, models=base
        )

        model_2 = self.bc.database.create(
            profile_academy=True, profile_academy_kwargs=profile_academy_kwargs_2, models=base
        )

        base_url = reverse_lazy("authenticate:academy_student")
        url = f"{base_url}?like=b@b.com"

        response = self.client.get(url)
        json = response.json()
        expected = [
            {
                "academy": {
                    "id": model_1["profile_academy"].academy.id,
                    "name": model_1["profile_academy"].academy.name,
                    "slug": model_1["profile_academy"].academy.slug,
                },
                "address": model_1["profile_academy"].address,
                "created_at": self.datetime_to_iso(model_1["profile_academy"].created_at),
                "email": model_1["profile_academy"].email,
                "first_name": model_1["profile_academy"].first_name,
                "id": model_1["profile_academy"].id,
                "last_name": model_1["profile_academy"].last_name,
                "phone": model_1["profile_academy"].phone,
                "role": {"id": "student", "display_slug": "student", "name": "student", "slug": "student"},
                "status": "INVITED",
                "user": {
                    "email": model_1["profile_academy"].user.email,
                    "first_name": model_1["profile_academy"].user.first_name,
                    "profile": None,
                    "id": model_1["profile_academy"].user.id,
                    "last_name": model_1["profile_academy"].user.last_name,
                },
            }
        ]

        self.assertEqual(json, expected)
        self.assertEqual(
            self.all_profile_academy_dict(),
            [
                {
                    "academy_id": 1,
                    "address": model_1["profile_academy"].address,
                    "email": model_1["profile_academy"].email,
                    "first_name": model_1["profile_academy"].first_name,
                    "id": 1,
                    "last_name": model_1["profile_academy"].last_name,
                    "phone": model_1["profile_academy"].phone,
                    "role_id": "student",
                    "status": "INVITED",
                    "user_id": 1,
                },
                {
                    "academy_id": 2,
                    "address": model_2["profile_academy"].address,
                    "email": model_2["profile_academy"].email,
                    "first_name": model_2["profile_academy"].first_name,
                    "id": 2,
                    "last_name": model_2["profile_academy"].last_name,
                    "phone": model_2["profile_academy"].phone,
                    "role_id": "student",
                    "status": "INVITED",
                    "user_id": 1,
                },
            ],
        )

    """
    🔽🔽🔽 GET query status
    """

    def test_academy_student__query_status__bad_status(self):
        base = self.bc.database.create(user=1, role="student", capability="read_student")
        for status in PROFILE_ACADEMY_STATUS:
            bad_status = [x for x in PROFILE_ACADEMY_STATUS if status != x][0]
            profile_academy = {"status": status}

            model = self.bc.database.create(profile_academy=(2, profile_academy), models=base)
            self.bc.request.set_headers(academy=model.academy.id)
            self.client.force_authenticate(model.user)

            url = reverse_lazy("authenticate:academy_student") + f"?status={bad_status}"
            response = self.client.get(url)

            json = response.json()
            expected = []

            self.assertEqual(json, expected)
            self.assertEqual(
                self.bc.database.list_of("authenticate.ProfileAcademy"), self.bc.format.to_dict(model.profile_academy)
            )

            self.bc.database.delete("authenticate.ProfileAcademy")

    def test_academy_student__query_status__one_status__uppercase(self):
        base = self.bc.database.create(user=1, role="student", capability="read_student")
        for status in PROFILE_ACADEMY_STATUS:
            profile_academy = {"status": status}

            model = self.bc.database.create(profile_academy=(2, profile_academy), models=base)
            self.client.force_authenticate(model.user)

            url = reverse_lazy("authenticate:academy_student") + f"?status={status.upper()}"
            response = self.client.get(url, headers={"academy": model.academy.id})

            json = response.json()
            expected = [
                format_profile_academy(self, profile_academy, model.role, model.academy)
                for profile_academy in reversed(model.profile_academy)
            ]

            self.assertEqual(json, expected)
            self.assertEqual(
                self.bc.database.list_of("authenticate.ProfileAcademy"), self.bc.format.to_dict(model.profile_academy)
            )

            self.bc.database.delete("authenticate.ProfileAcademy")

    def test_academy_student__query_status__one_status__lowercase(self):
        base = self.bc.database.create(user=1, role="student", capability="read_student")
        for status in PROFILE_ACADEMY_STATUS:
            profile_academy = {"status": status}

            model = self.bc.database.create(profile_academy=(2, profile_academy), models=base)
            self.client.force_authenticate(model.user)

            url = reverse_lazy("authenticate:academy_student") + f"?status={status.lower()}"
            response = self.client.get(url, headers={"academy": model.academy.id})

            json = response.json()
            expected = [
                format_profile_academy(self, profile_academy, model.role, model.academy)
                for profile_academy in reversed(model.profile_academy)
            ]

            self.assertEqual(json, expected)
            self.assertEqual(
                self.bc.database.list_of("authenticate.ProfileAcademy"), self.bc.format.to_dict(model.profile_academy)
            )

            self.bc.database.delete("authenticate.ProfileAcademy")

    """
    🔽🔽🔽 GET query users
    """

    def test_academy_student__query_users(self):
        profile_academies = [{"user_id": n} for n in range(1, 4)]
        model = self.bc.database.create(
            user=3, role="student", capability="read_student", profile_academy=profile_academies
        )
        self.client.force_authenticate(model.user[0])

        url = reverse_lazy("authenticate:academy_student") + "?users=2,3"
        response = self.client.get(url, headers={"academy": model.academy.id})

        json = response.json()
        expected = [
            format_profile_academy(self, profile_academy, model.role, model.academy)
            for profile_academy in reversed(model.profile_academy[1:])
        ]

        self.assertEqual(json, expected)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_academy_student__query_users__ignores_non_numeric_ids(self):
        profile_academies = [{"user_id": n} for n in range(1, 4)]
        model = self.bc.database.create(
            user=3, role="student", capability="read_student", profile_academy=profile_academies
        )
        self.client.force_authenticate(model.user[0])

        url = reverse_lazy("authenticate:academy_student") + "?users=2,abc, ,"
        response = self.client.get(url, headers={"academy": model.academy.id})

        json = response.json()
        expected = [format_profile_academy(self, model.profile_academy[1], model.role, model.academy)]

        self.assertEqual(json, expected)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_academy_student__query_users__other_academy(self):
        model = self.bc.database.create(
            user=2,
            academy=2,
            role="student",
            capability="read_student",
            profile_academy=[{"user_id": 1, "academy_id": 1}, {"user_id": 2, "academy_id": 2}],
        )
        self.client.force_authenticate(model.user[0])

        url = reverse_lazy("authenticate:academy_student") + "?users=2"
        response = self.client.get(url, headers={"academy": 1})

        self.assertEqual(response.json(), [])
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    """
    🔽🔽🔽 Spy the extensions
    """

    @patch.object(APIViewExtensionHandlers, "_spy_extensions", MagicMock())
    def test_academy_student__spy_extensions(self):
        """Test /academy/student"""
        self.headers(academy=1)
        role = "konan"
        model = self.bc.database.create(authenticate=True, role=role, capability="read_student", profile_academy=True)

        url = reverse_lazy("authenticate:academy_student")
        self.client.get(url)

        self.assertEqual(
            APIViewExtensionHandlers._spy_extensions.call_args_list,
            [
                call(["LanguageExtension", "LookupExtension", "PaginationExtension", "SortExtension"]),
            ],
        )

    @patch.object(APIViewExtensionHandlers, "_spy_extension_arguments", MagicMock())
    def test_academy_student__spy_extension_arguments(self):
        """Test /academy/student"""
        self.headers(academy=1)
        role = "konan"
        model = self.bc.database.create(authenticate=True, role=role, capability="read_student", profile_academy=True)

        url = reverse_lazy("authenticate:academy_student")
        self.client.get(url)

        self.assertEqual(
            APIViewExtensionHandlers._spy_extension_arguments.call_args_list,
            [
                call(paginate=True, sort="-created_at"),
            ],
        )


class StudentPostTestSuite(AuthTestCase):

    @patch("breathecode.notify.actions.send_email_message", MagicMock())
    def test_academy_student__post__no_user__invite_is_false(self):
        """Test /academy/:id/member"""
        role = "konan"

        model = self.bc.database.create(authenticate=True, role=role, capability="crud_student", profile_academy=True)
        url = reverse_lazy("authenticate:academy_student")
        data = {"role": role, "invite": False}
        response = self.client.post(url, data, headers={"academy": 1})
        json = response.json()
        expected = {"detail": "user-not-found", "status_code": 400}

        self.assertEqual(json, expected)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            self.bc.database.list_of("authenticate.ProfileAcademy"),
            [
                {
                    "academy_id": 1,
                    "address": None,
                    "email": None,
                    "first_name": None,
                    "id": 1,
                    "last_name": None,
                    "phone": "",
                    "role_id": role,
                    "status": "INVITED",
                    "user_id": 1,
                }
            ],
        )

        assert actions.send_email_message.call_args_list == []
        self.assertEqual(self.bc.database.list_of("payments.Plan"), [])

    @patch("breathecode.notify.actions.send_email_message", MagicMock())
    def test_academy_student__post__no_invite(self):
        """Test /academy/:id/member"""
        role = "konan"

        model = self.bc.database.create(authenticate=True, role=role, capability="crud_student", profile_academy=True)
        url = reverse_lazy("authenticate:academy_student")
        data = {"role": role, "invite": True}
        response = self.client.post(url, data, headers={"academy": 1})
        json = response.json()
        expected = {"detail": "no-email-or-id", "status_code": 400}

        self.assertEqual(json, expected)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            self.bc.database.list_of("authenticate.ProfileAcademy"),
            [
                {
                    "academy_id": 1,
                    "address": None,
                    "email": None,
                    "first_name": None,
                    "id": 1,
                    "last_name": None,
                    "phone": "",
                    "role_id": role,
                    "status": "INVITED",
                    "user_id": 1,
                }
            ],
        )

        assert actions.send_email_message.call_args_list == []
        self.assertEqual(self.bc.database.list_of("payments.Plan"), [])

    @patch("breathecode.notify.actions.send_email_message", MagicMock())
    def test_academy_student__post__exists_profile_academy_with_this_email__is_none(self):
        """Test /academy/:id/member"""
        role = "student"

        profile_academy = {"email": None}
        model = self.bc.database.create(
            authenticate=True, role=role, capability="crud_student", profile_academy=profile_academy
        )
        url = reverse_lazy("authenticate:academy_student")

        data = {
            "first_name": "Kenny",
            "last_name": "McKornick",
            "invite": True,
            "email": model.profile_academy.email,
        }

        response = self.client.post(url, data, format="json", headers={"academy": 1})
        json = response.json()
        expected = {"detail": "already-exists-with-this-email", "status_code": 400}

        self.assertEqual(json, expected)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            self.bc.database.list_of("authenticate.ProfileAcademy"), [self.bc.format.to_dict(model.profile_academy)]
        )

        assert actions.send_email_message.call_args_list == []
        self.assertEqual(self.bc.database.list_of("payments.Plan"), [])

    @patch("breathecode.notify.actions.send_email_message", MagicMock())
    def test_academy_student__post__exists_profile_academy_with_this_email__with_email(self):
        """Test /academy/:id/member"""
        role = "student"

        profile_academy = {"email": "dude@dude.dude"}
        model = self.bc.database.create(
            authenticate=True, role=role, capability="crud_student", profile_academy=profile_academy
        )
        url = reverse_lazy("authenticate:academy_student")

        data = {
            "first_name": "Kenny",
            "last_name": "McKornick",
            "invite": True,
            "email": model.profile_academy.email,
        }

        response = self.client.post(url, data, format="json", headers={"academy": 1})
        json = response.json()
        expected = {"detail": "already-exists-with-this-email", "status_code": 400}

        self.assertEqual(json, expected)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            self.bc.database.list_of("authenticate.ProfileAcademy"), [self.bc.format.to_dict(model.profile_academy)]
        )

        assert actions.send_email_message.call_args_list == []
        self.assertEqual(self.bc.database.list_of("payments.Plan"), [])

    @patch("breathecode.notify.actions.send_email_message", MagicMock())
    def test_academy_student__post__user_with_not_student_role(self):
        """Test /academy/:id/member"""
        role = "konan"

        model = self.bc.database.create(authenticate=True, role=role, capability="crud_student", profile_academy=True)
        url = reverse_lazy("authenticate:academy_student")
        data = {"role": role, "user": model["user"].id, "first_name": "Kenny", "last_name": "McKornick"}
        response = self.client.post(url, data, headers={"academy": 1})
        json = response.json()
        expected = {"detail": "already-exists-with-non-student-role", "status_code": 400}

        self.assertEqual(json, expected)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            self.bc.database.list_of("authenticate.ProfileAcademy"),
            [
                {
                    "academy_id": 1,
                    "address": None,
                    "email": None,
                    "first_name": None,
                    "id": 1,
                    "last_name": None,
                    "phone": "",
                    "role_id": role,
                    "status": "INVITED",
                    "user_id": 1,
                }
            ],
        )

        assert actions.send_email_message.call_args_list == []
        self.assertEqual(self.bc.database.list_of("payments.Plan"), [])

    """
    🔽🔽🔽 Without Role student
    """

    @patch("breathecode.notify.actions.send_email_message", MagicMock())
    @patch("random.getrandbits", MagicMock(side_effect=getrandbits))
    def test_academy_student__post__without_role_student(self):
        """Test /academy/:id/member"""

        role = "hitman"

        model = self.bc.database.create(authenticate=True, role=role, capability="crud_student", profile_academy=1)

        url = reverse_lazy("authenticate:academy_student")
        data = {
            "first_name": "Kenny",
            "last_name": "McKornick",
            "invite": True,
            "email": "dude@dude.dude",
        }

        response = self.client.post(url, data, format="json", headers={"academy": 1})
        json = response.json()
        expected = {"detail": "role-not-found", "status_code": 400}

        self.assertEqual(json, expected)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            self.bc.database.list_of("authenticate.ProfileAcademy"),
            [
                self.bc.format.to_dict(model.profile_academy),
            ],
        )

        self.assertEqual(self.bc.database.list_of("authenticate.UserInvite"), [])
        assert actions.send_email_message.call_args_list == []
        self.assertEqual(self.bc.database.list_of("payments.Plan"), [])

    """
    🔽🔽🔽 POST with Cohort in body
    """

    @patch("breathecode.notify.actions.send_email_message", MagicMock())
    @patch("random.getrandbits", MagicMock(side_effect=getrandbits))
    def test_academy_student__post__with_cohort_in_body(self):
        """Test /academy/:id/member"""

        role = "student"

        model = self.bc.database.create(
            authenticate=True, role=role, skip_cohort=True, capability="crud_student", profile_academy=1
        )

        url = reverse_lazy("authenticate:academy_student")
        data = {
            "first_name": "Kenny",
            "last_name": "McKornick",
            "invite": True,
            "email": "dude@dude.dude",
            "cohort": [1],
        }

        response = self.client.post(url, data, format="json", headers={"academy": 1})
        json = response.json()
        expected = {"detail": "cohort-not-found", "status_code": 400}

        self.assertEqual(json, expected)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            self.bc.database.list_of("authenticate.ProfileAcademy"),
            [
                self.bc.format.to_dict(model.profile_academy),
            ],
        )

        self.assertEqual(self.bc.database.list_of("authenticate.UserInvite"), [])
        assert actions.send_email_message.call_args_list == []
        self.assertEqual(self.bc.database.list_of("payments.Plan"), [])

    """
    🔽🔽🔽 POST data with user but not found
    """

    @patch("breathecode.notify.actions.send_email_message", MagicMock())
    @patch("random.getrandbits", MagicMock(side_effect=getrandbits))
    def test_academy_student__post__with_user_but_not_found(self):
        """Test /academy/:id/member"""

        role = "student"

        model = self.bc.database.create(authenticate=True, role=role, capability="crud_student", profile_academy=1)

        url = reverse_lazy("authenticate:academy_student")
        data = {
            "first_name": "Kenny",
            "last_name": "McKornick",
            "invite": True,
            "email": "dude@dude.dude",
            "user": 2,
        }

        response = self.client.post(url, data, format="json", headers={"academy": 1})
        json = response.json()
        expected = {"detail": "user-not-found", "status_code": 400}

        self.assertEqual(json, expected)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            self.bc.database.list_of("authenticate.ProfileAcademy"),
            [
                self.bc.format.to_dict(model.profile_academy),
            ],
        )

        self.assertEqual(self.bc.database.list_of("authenticate.UserInvite"), [])
        assert actions.send_email_message.call_args_list == []
        self.assertEqual(self.bc.database.list_of("payments.Plan"), [])

    """
    🔽🔽🔽 POST data with User and Cohort in body
    """

    @patch("breathecode.notify.actions.send_email_message", MagicMock())
    @patch("random.getrandbits", MagicMock(side_effect=getrandbits))
    @patch("django.utils.timezone.now", MagicMock(return_value=UTC_NOW))
    def test_academy_student__post__with_user_and_cohort_in_data(self):
        """Test /academy/:id/member"""

        roles = [{"name": "konan", "slug": "konan"}, {"name": "student", "slug": "student"}]

        model = self.bc.database.create(role=roles, user=2, cohort=1, capability="crud_student", profile_academy=1)

        self.bc.request.authenticate(model.user[0])

        url = reverse_lazy("authenticate:academy_student")
        data = {
            "first_name": "Kenny",
            "last_name": "McKornick",
            "invite": True,
            "email": "dude@dude.dude",
            "user": 2,
            "cohort": [1],
        }

        response = self.client.post(url, data, format="json", headers={"academy": 1})
        json = response.json()

        created_at = UTC_NOW.replace(tzinfo=None).isoformat(timespec="microseconds") + "Z"
        expected = {
            "address": None,
            "email": model.user[1].email,
            "first_name": "Kenny",
            "last_name": "McKornick",
            "phone": "",
            "status": "INVITED",
            "id": 2,
            "created_at": created_at,
            "role": {
                "id": "student",
                "display_slug": "student",
                "slug": "student",
                "name": "student",
            },
            "user": {
                "id": model.user[1].id,
                "email": model.user[1].email,
                "first_name": model.user[1].first_name,
                "last_name": model.user[1].last_name,
                "profile": None,
            },
            "academy": {
                "id": model.academy.id,
                "name": model.academy.name,
                "slug": model.academy.slug,
            },
        }

        self.assertEqual(json, expected)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(
            self.bc.database.list_of("authenticate.ProfileAcademy"),
            [
                self.bc.format.to_dict(model.profile_academy),
                {
                    "academy_id": 1,
                    "address": None,
                    "email": model.user[1].email,
                    "first_name": "Kenny",
                    "id": 2,
                    "last_name": "McKornick",
                    "phone": "",
                    "role_id": "student",
                    "status": "INVITED",
                    "user_id": 2,
                },
            ],
        )

        token = self.bc.database.get("authenticate.Token", 1, dict=False)
        querystr = urllib.parse.urlencode(
            {
                "callback": os.getenv("APP_URL", "")[:-1]
                + f'?{urllib.parse.urlencode(
            {
                "utm_medium": "academy",
                "utm_source": model.academy.slug,
            }
        )}',
                "token": token,
            }
        )
        url = os.getenv("API_URL") + "/v1/auth/academy/html/invite?" + querystr

        self.assertEqual(self.bc.database.list_of("authenticate.UserInvite"), [])
        assert actions.send_email_message.call_args_list == [
            call(
                "academy_invite",
                model.user[1].email,
                {
                    "subject": f"Invitation to study at {model.academy.name}",
                    "invites": [
                        {
                            "id": 2,
                            "academy": {
                                "id": 1,
                                "name": model.academy.name,
                                "slug": model.academy.slug,
                                "timezone": None,
                            },
                            "role": "student",
                            "created_at": UTC_NOW,
                        }
                    ],
                    "user": {
                        "id": 2,
                        "email": model.user[1].email,
                        "first_name": model.user[1].first_name,
                        "last_name": model.user[1].last_name,
                        "github": None,
                        "profile": None,
                    },
                    "LINK": url,
                },
                academy=model.academy,
            ),
        ]
        self.assertEqual(self.bc.database.list_of("payments.Plan"), [])

    """
    🔽🔽🔽 POST data with User and Cohort in body
    """

    @patch("breathecode.payments.tasks.build_plan_financing.delay", MagicMock())
    @patch("breathecode.notify.actions.send_email_message", MagicMock())
    @patch("random.getrandbits", MagicMock(side_effect=getrandbits))
    @patch("django.utils.timezone.now", MagicMock(return_value=UTC_NOW))
    def test_academy_student__post__with_user_and_plans_creates_bag_and_plan_financing(self):
        """Test that adding plans to existing user creates Bag and PlanFinancing (no longer raises)."""

        roles = [{"name": "konan", "slug": "konan"}, {"name": "student", "slug": "student"}]

        model = self.bc.database.create(
            role=roles,
            user=2,
            cohort={"available_as_saas": True},
            capability="crud_student",
            profile_academy=1,
            currency=1,
            cohort_set=1,
            cohort_set_cohort=1,
            financing_option={"how_many_months": 1, "monthly_price": 1},
            plan={"is_renewable": False, "time_of_life": 1, "time_of_life_unit": "MONTH", "status": "ACTIVE"},
        )
        plan = self.bc.database.get("payments.Plan", 1, dict=False)
        self.bc.request.authenticate(model.user[0])

        url = reverse_lazy("authenticate:academy_student")
        data = {
            "first_name": "Kenny",
            "last_name": "McKornick",
            "invite": True,
            "email": "dude@dude.dude",
            "user": 2,
            "cohort": [1],
            "plans": [plan.id],
        }

        response = self.client.post(url, data, format="json", headers={"academy": 1})
        json = response.json()

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertIn("id", json)
        self.assertEqual(json["email"], model.user[1].email)

        from breathecode.payments.models import Bag, Invoice

        bags = Bag.objects.filter(user=model.user[1], type="INVITED")
        self.assertEqual(bags.count(), 1)
        invoices = Invoice.objects.filter(bag=bags.first())
        self.assertEqual(invoices.count(), 1)

    @patch("breathecode.payments.tasks.build_plan_financing.delay", MagicMock())
    @patch("breathecode.notify.actions.send_email_message", MagicMock())
    @patch("random.getrandbits", MagicMock(side_effect=getrandbits))
    @patch("django.utils.timezone.now", MagicMock(return_value=UTC_NOW))
    def test_academy_student__post__with_user_and_zero_initial_payment_plan_financing(self):
        roles = [{"name": "konan", "slug": "konan"}, {"name": "student", "slug": "student"}]

        model = self.bc.database.create(
            role=roles,
            user=2,
            cohort={"available_as_saas": True},
            capability="crud_student",
            profile_academy=1,
            currency=1,
            cohort_set=1,
            cohort_set_cohort=1,
            financing_option={"how_many_months": 1, "monthly_price": 1200},
            plan={"is_renewable": False, "time_of_life": 1, "time_of_life_unit": "MONTH", "status": "ACTIVE"},
        )
        from breathecode.payments.models import PaymentMethod

        payment_method = PaymentMethod.objects.create(
            academy=model.academy,
            currency=model.currency,
            title="Manual transfer",
            description="Manual transfer",
            lang="en",
        )
        self.bc.request.authenticate(model.user[0])

        url = reverse_lazy("authenticate:academy_student")
        data = {
            "first_name": "Kenny",
            "last_name": "McKornick",
            "invite": True,
            "email": model.user[1].email,
            "user": model.user[1].id,
            "cohort": [model.cohort.id],
            "plans": [model.plan.id],
            "payment_method": payment_method.id,
            "how_many_installments": 1,
            "initial_payment_amount": 0,
            "initial_payment_notes": "Prework paid at course start",
            "grace_period_duration": 2,
            "grace_period_duration_unit": "WEEK",
            "financing_option_id": model.financing_option.id,
        }

        response = self.client.post(url, data, format="json", headers={"academy": 1})
        json = response.json()

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertIn("id", json)

        from breathecode.payments import tasks
        from breathecode.payments.models import Bag, Invoice

        bag = Bag.objects.filter(user=model.user[1], type="INVITED").first()
        invoice = Invoice.objects.filter(bag=bag).first()
        self.assertEqual(invoice.amount, 0)
        self.assertEqual(invoice.invoice_notes, "Note made by user 1: Prework paid at course start")
        tasks.build_plan_financing.delay.assert_called_once_with(
            bag.id,
            invoice.id,
            is_free=False,
            conversion_info=None,
            cohorts=[model.cohort.slug],
            grace_period_duration=2,
            grace_period_duration_unit="WEEK",
            initial_payment_notes="Note made by user 1: Prework paid at course start",
            principal_amount=1200,
            initial_payment_amount=0,
            created_by_admin=True,
        )

    @patch("breathecode.payments.tasks.build_plan_financing.delay", MagicMock())
    @patch("breathecode.notify.actions.send_email_message", MagicMock())
    @patch("random.getrandbits", MagicMock(side_effect=getrandbits))
    @patch("django.utils.timezone.now", MagicMock(return_value=UTC_NOW))
    def test_academy_student__post__created_by_admin_false_is_passed(self):
        roles = [{"name": "konan", "slug": "konan"}, {"name": "student", "slug": "student"}]

        model = self.bc.database.create(
            role=roles,
            user=2,
            cohort={"available_as_saas": True},
            capability="crud_student",
            profile_academy=1,
            currency=1,
            cohort_set=1,
            cohort_set_cohort=1,
            financing_option={"how_many_months": 1, "monthly_price": 1},
            plan={"is_renewable": False, "time_of_life": 1, "time_of_life_unit": "MONTH", "status": "ACTIVE"},
        )
        self.bc.request.authenticate(model.user[0])

        url = reverse_lazy("authenticate:academy_student")
        data = {
            "first_name": "Kenny",
            "last_name": "McKornick",
            "invite": True,
            "email": model.user[1].email,
            "user": model.user[1].id,
            "cohort": [model.cohort.id],
            "plans": [model.plan.id],
            "created_by_admin": False,
        }

        response = self.client.post(url, data, format="json", headers={"academy": 1})
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        from breathecode.payments import tasks
        from breathecode.payments.models import Bag, Invoice

        bag = Bag.objects.filter(user=model.user[1], type="INVITED").first()
        invoice = Invoice.objects.filter(bag=bag).first()
        tasks.build_plan_financing.delay.assert_called_once_with(
            bag.id,
            invoice.id,
            is_free=False,
            created_by_admin=False,
            cohorts=[model.cohort.slug],
        )

    @patch("breathecode.notify.actions.send_email_message", MagicMock())
    @patch("random.getrandbits", MagicMock(side_effect=getrandbits))
    @patch("django.utils.timezone.now", MagicMock(return_value=UTC_NOW))
    def test_academy_student__post__created_by_admin_invalid_value(self):
        roles = [{"name": "konan", "slug": "konan"}, {"name": "student", "slug": "student"}]
        model = self.bc.database.create(
            role=roles,
            user=2,
            capability="crud_student",
            profile_academy=1,
        )
        self.bc.request.authenticate(model.user[0])

        url = reverse_lazy("authenticate:academy_student")
        data = {
            "first_name": "Kenny",
            "last_name": "McKornick",
            "invite": True,
            "email": model.user[1].email,
            "user": model.user[1].id,
            "created_by_admin": "maybe",
        }

        response = self.client.post(url, data, format="json", headers={"academy": 1})
        json = response.json()
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(json["detail"], "invalid-created-by-admin")

    @patch("breathecode.notify.actions.send_email_message", MagicMock())
    @patch("random.getrandbits", MagicMock(side_effect=getrandbits))
    @patch("django.utils.timezone.now", MagicMock(return_value=UTC_PAST_DATE))
    def test_academy_student__post__without_user_persists_created_by_admin_on_invite(self):
        role = "student"
        model = self.bc.database.create(authenticate=True, role=role, capability="crud_student", profile_academy=1)

        url = reverse_lazy("authenticate:academy_student")
        data = {
            "first_name": "Kenny",
            "last_name": "McKornick",
            "invite": True,
            "email": "dude@dude.dude",
        }

        response = self.client.post(url, data, format="json", headers={"academy": 1})
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        from breathecode.authenticate.models import UserInvite

        invite = UserInvite.objects.filter(email="dude@dude.dude").first()
        self.assertIsNotNone(invite)
        self.assertTrue(invite.created_by_admin)

    @patch("breathecode.notify.actions.send_email_message", MagicMock())
    @patch("random.getrandbits", MagicMock(side_effect=getrandbits))
    @patch("django.utils.timezone.now", MagicMock(return_value=UTC_PAST_DATE))
    def test_academy_student__post__without_user_created_by_admin_false_on_invite(self):
        role = "student"
        model = self.bc.database.create(authenticate=True, role=role, capability="crud_student", profile_academy=1)

        url = reverse_lazy("authenticate:academy_student")
        data = {
            "first_name": "Kenny",
            "last_name": "McKornick",
            "invite": True,
            "email": "dude@dude.dude",
            "created_by_admin": False,
        }

        response = self.client.post(url, data, format="json", headers={"academy": 1})
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        from breathecode.authenticate.models import UserInvite

        invite = UserInvite.objects.filter(email="dude@dude.dude").first()
        self.assertIsNotNone(invite)
        self.assertFalse(invite.created_by_admin)

    @patch("breathecode.payments.tasks.build_plan_financing.delay", MagicMock())
    @patch("breathecode.notify.actions.send_email_message", MagicMock())
    @patch("random.getrandbits", MagicMock(side_effect=getrandbits))
    @patch("django.utils.timezone.now", MagicMock(return_value=UTC_NOW))
    def test_academy_student__post__with_initial_payment_requires_notes(self):
        roles = [{"name": "konan", "slug": "konan"}, {"name": "student", "slug": "student"}]

        model = self.bc.database.create(
            role=roles,
            user=2,
            cohort={"available_as_saas": True},
            capability="crud_student",
            profile_academy=1,
            currency=1,
            cohort_set=1,
            cohort_set_cohort=1,
            financing_option={"how_many_months": 1, "monthly_price": 1200},
            plan={"is_renewable": False, "time_of_life": 1, "time_of_life_unit": "MONTH", "status": "ACTIVE"},
        )
        from breathecode.payments.models import PaymentMethod

        payment_method = PaymentMethod.objects.create(
            academy=model.academy,
            currency=model.currency,
            title="Manual transfer",
            description="Manual transfer",
            lang="en",
        )
        self.bc.request.authenticate(model.user[0])

        url = reverse_lazy("authenticate:academy_student")
        data = {
            "first_name": "Kenny",
            "last_name": "McKornick",
            "invite": True,
            "email": model.user[1].email,
            "user": model.user[1].id,
            "cohort": [model.cohort.id],
            "plans": [model.plan.id],
            "payment_method": payment_method.id,
            "how_many_installments": 1,
            "initial_payment_amount": 0,
            "grace_period_duration": 2,
            "grace_period_duration_unit": "WEEK",
            "financing_option_id": model.financing_option.id,
        }

        response = self.client.post(url, data, format="json", headers={"academy": 1})
        json = response.json()

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(json, {"detail": "initial-payment-notes-required", "status_code": 400})

        from breathecode.payments import tasks
        from breathecode.payments.models import Bag, Invoice

        self.assertEqual(Bag.objects.filter(user=model.user[1], type="INVITED").count(), 0)
        self.assertEqual(Invoice.objects.filter(user=model.user[1]).count(), 0)
        self.assertEqual(tasks.build_plan_financing.delay.call_args_list, [])

    """
    🔽🔽🔽 POST data without user
    """

    @patch("breathecode.notify.actions.send_email_message", MagicMock())
    @patch("random.getrandbits", MagicMock(side_effect=getrandbits))
    @patch("django.utils.timezone.now", MagicMock(return_value=UTC_PAST_DATE))
    def test_academy_student__post__without_user_in_data(self):
        """Test /academy/:id/member"""

        role = "student"

        model = self.bc.database.create(authenticate=True, role=role, capability="crud_student", profile_academy=1)

        url = reverse_lazy("authenticate:academy_student")
        data = {
            "first_name": "Kenny",
            "last_name": "McKornick",
            "invite": True,
            "email": "dude@dude.dude",
        }

        response = self.client.post(url, data, format="json", headers={"academy": 1})
        json = response.json()
        created_at = UTC_PAST_DATE.isoformat(timespec="seconds").replace("+00:00", "Z")
        expected = {
            "address": None,
            "email": "dude@dude.dude",
            "first_name": "Kenny",
            "last_name": "McKornick",
            "phone": "",
            "status": "INVITED",
            "id": 2,
            "created_at": created_at,
            "role": {
                "id": "student",
                "display_slug": "student",
                "slug": "student",
                "name": "student",
            },
            "user": {
                "id": 2,
                "email": "dude@dude.dude",
                "first_name": "Kenny",
                "last_name": "McKornick",
                "profile": None,
            },
            "academy": {
                "id": model.academy.id,
                "name": model.academy.name,
                "slug": model.academy.slug,
            },
        }

        self.assertEqual(json, expected)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(
            self.bc.database.list_of("authenticate.ProfileAcademy"),
            [
                self.bc.format.to_dict(model.profile_academy),
                {
                    "academy_id": 1,
                    "address": None,
                    "email": "dude@dude.dude",
                    "first_name": "Kenny",
                    "id": 2,
                    "last_name": "McKornick",
                    "phone": "",
                    "role_id": "student",
                    "status": "INVITED",
                    "user_id": 2,
                },
            ],
        )

        invite = self.bc.database.get("authenticate.UserInvite", 1, dict=False)
        params = {"callback": os.getenv("APP_URL", "")[:-1]}
        querystr = urllib.parse.urlencode(params)
        url = os.getenv("API_URL") + "/v1/auth/member/invite/" + str(TOKEN) + "?" + querystr

        self.assertEqual(
            self.bc.database.list_of("authenticate.UserInvite"),
            [
                generate_user_invite(
                    {
                        "id": 1,
                        "academy_id": 1,
                        "author_id": 1,
                        "email": "dude@dude.dude",
                        "first_name": "Kenny",
                        "last_name": "McKornick",
                        "role_id": "student",
                        "token": TOKEN,
                        "syllabus_id": None,
                        "expires_at": UTC_PAST_DATE + relativedelta(months=6),
                        "user_id": 2,
                        "created_by_admin": True,
                    }
                ),
            ],
        )
        assert actions.send_email_message.call_args_list == [
            call(
                "welcome_academy",
                "dude@dude.dude",
                {
                    "email": "dude@dude.dude",
                    "subject": f"{model.academy.name} is inviting you to {os.getenv('APP_URL', 'https://4geeks.com').removeprefix('https://').removeprefix('http://').rstrip('/')}",
                    "LINK": url,
                    "FIRST_NAME": "Kenny",
                },
                academy=model.academy,
            )
        ]
        self.assertEqual(self.bc.database.list_of("payments.Plan"), [])

    """
    🔽🔽🔽 POST data without user, provided plan not found
    """

    @patch("breathecode.notify.actions.send_email_message", MagicMock())
    @patch("random.getrandbits", MagicMock(side_effect=getrandbits))
    def test_academy_student__post__without_user_in_data__plan_not_found(self):
        """Test /academy/:id/member"""

        role = "student"

        model = self.bc.database.create(authenticate=True, role=role, capability="crud_student", profile_academy=1)

        url = reverse_lazy("authenticate:academy_student")
        data = {
            "first_name": "Kenny",
            "last_name": "McKornick",
            "invite": True,
            "email": "dude@dude.dude",
            "plans": [1],
        }

        response = self.client.post(url, data, format="json", headers={"academy": 1})
        json = response.json()
        expected = {"detail": "plan-not-found", "status_code": 400}

        self.assertEqual(json, expected)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            self.bc.database.list_of("authenticate.ProfileAcademy"),
            [
                self.bc.format.to_dict(model.profile_academy),
            ],
        )

        invite = self.bc.database.get("authenticate.UserInvite", 1, dict=False)
        params = {"callback": ""}
        querystr = urllib.parse.urlencode(params)
        url = os.getenv("API_URL") + "/v1/auth/member/invite/" + str(TOKEN) + "?" + querystr

        self.assertEqual(self.bc.database.list_of("authenticate.UserInvite"), [])
        assert actions.send_email_message.call_args_list == []
        self.assertEqual(self.bc.database.list_of("payments.Plan"), [])

    """
    🔽🔽🔽 POST data without user, provided plan not found
    """

    @patch("breathecode.notify.actions.send_email_message", MagicMock())
    @patch("random.getrandbits", MagicMock(side_effect=getrandbits))
    @patch("django.utils.timezone.now", MagicMock(return_value=UTC_PAST_DATE))
    def test_academy_student__post__without_user_in_data__with_plan(self):
        """Test /academy/:id/member"""

        role = "student"

        plan = {"time_of_life": None, "time_of_life_unit": None}
        model = self.bc.database.create(
            authenticate=True, role=role, capability="crud_student", profile_academy=1, plan=plan
        )

        url = reverse_lazy("authenticate:academy_student")
        data = {
            "first_name": "Kenny",
            "last_name": "McKornick",
            "invite": True,
            "email": "dude@dude.dude",
            "plans": [1],
        }

        response = self.client.post(url, data, format="json", headers={"academy": 1})
        json = response.json()

        created_at = UTC_PAST_DATE.isoformat(timespec="seconds").replace("+00:00", "Z")
        expected = {
            "address": None,
            "email": "dude@dude.dude",
            "first_name": "Kenny",
            "last_name": "McKornick",
            "phone": "",
            "id": 2,
            "status": "INVITED",
            "created_at": created_at,
            "role": {
                "id": "student",
                "display_slug": "student",
                "slug": "student",
                "name": "student",
            },
            "user": {
                "id": 2,
                "email": "dude@dude.dude",
                "first_name": "Kenny",
                "last_name": "McKornick",
                "profile": None,
            },
            "academy": {
                "id": model.academy.id,
                "name": model.academy.name,
                "slug": model.academy.slug,
            },
        }

        self.assertEqual(json, expected)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(
            self.bc.database.list_of("authenticate.ProfileAcademy"),
            [
                self.bc.format.to_dict(model.profile_academy),
                {
                    "academy_id": 1,
                    "address": None,
                    "email": "dude@dude.dude",
                    "first_name": "Kenny",
                    "id": 2,
                    "last_name": "McKornick",
                    "phone": "",
                    "role_id": "student",
                    "status": "INVITED",
                    "user_id": 2,
                },
            ],
        )

        invite = self.bc.database.get("authenticate.UserInvite", 1, dict=False)
        params = {"callback": os.getenv("APP_URL", "")[:-1]}
        querystr = urllib.parse.urlencode(params)
        url = os.getenv("API_URL") + "/v1/auth/member/invite/" + str(TOKEN) + "?" + querystr

        self.assertEqual(
            self.bc.database.list_of("authenticate.UserInvite"),
            [
                generate_user_invite(
                    {
                        "id": 1,
                        "user_id": 2,
                        "academy_id": 1,
                        "author_id": 1,
                        "email": "dude@dude.dude",
                        "first_name": "Kenny",
                        "last_name": "McKornick",
                        "role_id": "student",
                        "token": TOKEN,
                        "syllabus_id": None,
                        "city": None,
                        "country": None,
                        "latitude": None,
                        "longitude": None,
                        "expires_at": UTC_PAST_DATE + relativedelta(months=6),
                        "created_by_admin": True,
                    }
                ),
            ],
        )
        assert actions.send_email_message.call_args_list == [
            call(
                "welcome_academy",
                "dude@dude.dude",
                {
                    "email": "dude@dude.dude",
                    "subject": f"{model.academy.name} is inviting you to {os.getenv('APP_URL', 'https://4geeks.com').removeprefix('https://').removeprefix('http://').rstrip('/')}",
                    "LINK": url,
                    "FIRST_NAME": "Kenny",
                },
                academy=model.academy,
            ),
        ]
        self.assertEqual(
            self.bc.database.list_of("payments.Plan"),
            [
                self.bc.format.to_dict(model.plan),
            ],
        )

        plan = self.bc.database.get("payments.Plan", 1, dict=False)
        self.bc.check.queryset_with_pks(plan.invites.all(), [1])

    @patch("breathecode.notify.actions.send_email_message", MagicMock())
    def test_academy_student__post__without_user_in_data__invite_already_exists__cohort_none_in_data(self):
        """Test /academy/:id/member"""

        role = "student"

        user = {"email": "dude@dude.dude"}
        user_invite = {"email": "dude2@dude.dude"}
        model = self.bc.database.create(
            authenticate=True,
            user=user,
            user_invite=user_invite,
            role=role,
            capability="crud_student",
            profile_academy=1,
        )

        url = reverse_lazy("authenticate:academy_student")
        data = {
            "first_name": "Kenny",
            "last_name": "McKornick",
            "invite": True,
            "email": "dude2@dude.dude",
        }

        response = self.client.post(url, data, format="json", headers={"academy": 1})
        json = response.json()
        expected = {"detail": "already-invited", "status_code": 400}

        self.assertEqual(json, expected)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            self.bc.database.list_of("authenticate.ProfileAcademy"),
            [
                self.bc.format.to_dict(model.profile_academy),
            ],
        )

        invite = self.bc.database.get("authenticate.UserInvite", 1, dict=False)
        params = {"callback": ""}
        querystr = urllib.parse.urlencode(params)
        url = os.getenv("API_URL") + "/v1/auth/member/invite/" + str(TOKEN) + "?" + querystr

        self.assertEqual(
            self.bc.database.list_of("authenticate.UserInvite"),
            [
                self.bc.format.to_dict(model.user_invite),
            ],
        )

        assert actions.send_email_message.call_args_list == []

    @patch("breathecode.notify.actions.send_email_message", MagicMock())
    @patch("random.getrandbits", MagicMock(side_effect=getrandbits))
    @patch("django.utils.timezone.now", MagicMock(return_value=UTC_PAST_DATE))
    def test_academy_student__post__without_user_in_data__invite_already_exists__diff_cohort_in_data(self):
        """Test /academy/:id/member"""

        role = "student"

        user = {"email": "dude@dude.dude"}
        user_invite = {"email": "dude2@dude.dude"}
        model = self.bc.database.create(
            authenticate=True,
            user=user,
            user_invite=user_invite,
            cohort=2,
            role=role,
            capability="crud_student",
            profile_academy=1,
        )

        url = reverse_lazy("authenticate:academy_student")
        data = {
            "first_name": "Kenny",
            "last_name": "McKornick",
            "cohort": [2],
            "invite": True,
            "email": "dude2@dude.dude",
        }

        response = self.client.post(url, data, format="json", headers={"academy": 1})
        json = response.json()
        created_at = UTC_PAST_DATE.isoformat(timespec="seconds").replace("+00:00", "Z")
        expected = {
            "address": None,
            "email": "dude2@dude.dude",
            "first_name": "Kenny",
            "last_name": "McKornick",
            "phone": "",
            "id": 2,
            "status": "INVITED",
            "created_at": created_at,
            "role": {
                "id": "student",
                "display_slug": "student",
                "slug": "student",
                "name": "student",
            },
            "user": {
                "id": 2,
                "email": "dude2@dude.dude",
                "first_name": "Kenny",
                "last_name": "McKornick",
                "profile": None,
            },
            "academy": {
                "id": model.academy.id,
                "name": model.academy.name,
                "slug": model.academy.slug,
            },
        }

        self.assertEqual(json, expected)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(
            self.bc.database.list_of("authenticate.ProfileAcademy"),
            [
                self.bc.format.to_dict(model.profile_academy),
                {
                    "academy_id": 1,
                    "address": None,
                    "email": "dude2@dude.dude",
                    "first_name": "Kenny",
                    "id": 2,
                    "last_name": "McKornick",
                    "phone": "",
                    "role_id": "student",
                    "status": "INVITED",
                    "user_id": 2,
                },
            ],
        )

        params = {"callback": os.getenv("APP_URL", "")[:-1]}
        querystr = urllib.parse.urlencode(params)
        url = os.getenv("API_URL") + "/v1/auth/member/invite/" + str(TOKEN) + "?" + querystr

        self.assertEqual(
            self.bc.database.list_of("authenticate.UserInvite"),
            [
                generate_user_invite(
                    {
                        "id": 1,
                        "cohort_id": 1,
                        "academy_id": 1,
                        "author_id": 1,
                        "email": "dude2@dude.dude",
                        "role_id": "student",
                        "token": model.user_invite.token,
                        "syllabus_id": None,
                        "expires_at": None,
                    }
                ),
                generate_user_invite(
                    {
                        "id": 2,
                        "cohort_id": 2,
                        "academy_id": 1,
                        "author_id": 1,
                        "email": "dude2@dude.dude",
                        "first_name": "Kenny",
                        "last_name": "McKornick",
                        "role_id": "student",
                        "token": TOKEN,
                        "syllabus_id": None,
                        "expires_at": UTC_PAST_DATE + relativedelta(months=6),
                        "user_id": 2,
                        "created_by_admin": True,
                    }
                ),
            ],
        )

        assert actions.send_email_message.call_args_list == [
            call(
                "welcome_academy",
                "dude2@dude.dude",
                {
                    "email": "dude2@dude.dude",
                    "subject": f"{model.academy.name} is inviting you to {os.getenv('APP_URL', 'https://4geeks.com').removeprefix('https://').removeprefix('http://').rstrip('/')}",
                    "LINK": url,
                    "FIRST_NAME": "Kenny",
                },
                academy=model.academy,
            )
        ]
        self.assertEqual(self.bc.database.list_of("payments.Plan"), [])

    @patch("breathecode.notify.actions.send_email_message", MagicMock())
    def test_academy_student__post__without_user_in_data__user_already_exists(self):
        """Test /academy/:id/member"""

        role = "student"

        user = {"email": "dude@dude.dude"}
        model = self.bc.database.create(
            authenticate=True, user=user, user_invite=user, role=role, capability="crud_student", profile_academy=1
        )

        url = reverse_lazy("authenticate:academy_student")
        data = {
            "first_name": "Kenny",
            "last_name": "McKornick",
            "invite": True,
            "email": "dude@dude.dude",
        }

        response = self.client.post(url, data, format="json", headers={"academy": 1})
        json = response.json()
        expected = {"detail": "already-exists", "status_code": 400}

        self.assertEqual(json, expected)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            self.bc.database.list_of("authenticate.ProfileAcademy"),
            [
                self.bc.format.to_dict(model.profile_academy),
            ],
        )

        invite = self.bc.database.get("authenticate.UserInvite", 1, dict=False)
        params = {"callback": ""}
        querystr = urllib.parse.urlencode(params)
        url = os.getenv("API_URL") + "/v1/auth/member/invite/" + str(TOKEN) + "?" + querystr

        self.assertEqual(
            self.bc.database.list_of("authenticate.UserInvite"),
            [
                self.bc.format.to_dict(model.user_invite),
            ],
        )

        assert actions.send_email_message.call_args_list == []
        self.assertEqual(self.bc.database.list_of("payments.Plan"), [])


class StudentDeleteTestSuite(AuthTestCase):

    def test_academy_student_delete_without_auth(self):
        """Test /cohort/:id/user without auth"""
        url = reverse_lazy("authenticate:academy_student")
        response = self.client.delete(url)
        json = response.json()
        expected = {"detail": "Authentication credentials were not provided.", "status_code": 401}

        self.assertEqual(json, expected)
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertEqual(self.all_profile_academy_dict(), [])

    def test_academy_student_delete_without_header(self):
        """Test /cohort/:id/user without auth"""
        model = self.bc.database.create(authenticate=True)
        url = reverse_lazy("authenticate:academy_student")
        response = self.client.delete(url)
        json = response.json()
        expected = {
            "detail": "Missing academy_id parameter expected for the endpoint url or 'Academy' header",
            "status_code": 403,
        }

        self.assertEqual(json, expected)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(self.all_profile_academy_dict(), [])

    def test_academy_student_delete_without_capability(self):
        """Test /cohort/:id/user without auth"""
        self.headers(academy=1)
        model = self.bc.database.create(authenticate=True)
        url = reverse_lazy("authenticate:academy_student")
        response = self.client.delete(url)
        json = response.json()
        expected = {
            "detail": "You (user: 1) don't have this capability: crud_student for academy 1",
            "status_code": 403,
        }

        self.assertEqual(json, expected)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(self.all_profile_academy_dict(), [])

    def test_academy_student_delete_without_args_in_url_or_bulk(self):
        """Test /cohort/:id/user without auth"""
        self.headers(academy=1)
        model = self.bc.database.create(
            authenticate=True, profile_academy=True, capability="crud_student", role="student"
        )
        url = reverse_lazy("authenticate:academy_student")
        response = self.client.delete(url)
        json = response.json()
        expected = {"detail": "delete-is-forbidden", "status_code": 403}

        self.assertEqual(json, expected)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(
            self.all_profile_academy_dict(),
            [
                {
                    **self.model_to_dict(model, "profile_academy"),
                }
            ],
        )
