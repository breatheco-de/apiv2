"""
Test GET /v1/feedback/academy/survey/response
"""

from django.contrib.auth.models import User
from django.urls import reverse_lazy
from rest_framework import status

from breathecode.feedback.models import SurveyConfiguration, SurveyResponse, SurveyStudy

from ..mixins import FeedbackTestCase


def create_response(academy, created_by, student, study=None):
    config = SurveyConfiguration.objects.create(
        trigger_type=None,
        questions={
            "questions": [
                {
                    "id": "q1",
                    "type": "likert_scale",
                    "title": {"en": "How likely are you to recommend this program?"},
                    "config": {"scale": 10},
                }
            ]
        },
        is_active=True,
        academy=academy,
        created_by=created_by,
    )
    return SurveyResponse.objects.create(
        survey_config=config,
        survey_study=study,
        user=student,
        trigger_context={"cohort_id": 345},
        answers={"q1": 9},
        status=SurveyResponse.Status.ANSWERED,
    )


class AcademySurveyResponseTestSuite(FeedbackTestCase):
    """Test /academy/survey/response"""

    def test_returns_user_and_study_names(self):
        """List and detail include the respondent name and the study title."""
        self.headers(academy=1)
        model = self.generate_models(authenticate=True, profile_academy=True, capability="read_survey", role="potato")
        student = User.objects.create(username="ana", email="ana@example.com", first_name="Ana", last_name="Lopez")
        study = SurveyStudy.objects.create(
            slug="nps-q2-2026",
            title="NPS Campaign Q2 2026",
            academy=model.academy,
            status=SurveyStudy.Status.ACTIVE,
        )
        survey_response = create_response(model.academy, model.user, student, study=study)

        list_url = reverse_lazy("feedback:academy_survey_response")
        list_response = self.client.get(list_url)

        self.assertEqual(list_response.status_code, status.HTTP_200_OK)
        payload = list_response.json()["results"]
        self.assertEqual(len(payload), 1)
        self.assertEqual(payload[0]["survey_config"], survey_response.survey_config_id)
        self.assertEqual(payload[0]["user"], {"id": student.id, "first_name": "Ana", "last_name": "Lopez"})
        self.assertEqual(
            payload[0]["survey_study"],
            {"id": study.id, "slug": "nps-q2-2026", "title": "NPS Campaign Q2 2026"},
        )

        detail_url = reverse_lazy("feedback:academy_survey_response_id", kwargs={"response_id": survey_response.id})
        detail_response = self.client.get(detail_url)

        self.assertEqual(detail_response.status_code, status.HTTP_200_OK)
        detail = detail_response.json()
        self.assertEqual(detail["user"], {"id": student.id, "first_name": "Ana", "last_name": "Lopez"})
        self.assertEqual(
            detail["survey_study"],
            {"id": study.id, "slug": "nps-q2-2026", "title": "NPS Campaign Q2 2026"},
        )

    def test_study_is_null_when_missing(self):
        """A response without a study returns survey_study as null."""
        self.headers(academy=1)
        model = self.generate_models(authenticate=True, profile_academy=True, capability="read_survey", role="potato")
        student = User.objects.create(username="luis", email="luis@example.com", first_name="Luis", last_name="Perez")
        create_response(model.academy, model.user, student, study=None)

        url = reverse_lazy("feedback:academy_survey_response")
        response = self.client.get(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        payload = response.json()["results"]
        self.assertIsNone(payload[0]["survey_study"])
        self.assertEqual(payload[0]["user"]["first_name"], "Luis")
        self.assertEqual(payload[0]["user"]["last_name"], "Perez")
