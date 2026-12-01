"""
Test POST /academy/survey/study/<study_id>/send_emails
"""

from unittest.mock import MagicMock, patch

from django.urls import reverse_lazy
from rest_framework import status

from breathecode.feedback.models import SurveyConfiguration, SurveyResponse, SurveyStudy

from ..mixins import FeedbackTestCase


def create_study(academy, created_by):
    config = SurveyConfiguration.objects.create(
        trigger_type=None,
        questions={
            "questions": [
                {
                    "id": "q1",
                    "type": "open_question",
                    "title": {"en": "What would you improve?"},
                    "config": {"max_length": 300},
                }
            ]
        },
        is_active=True,
        academy=academy,
        created_by=created_by,
    )
    study = SurveyStudy.objects.create(
        slug=f"manual-cohort-{academy.id}-{created_by.id}",
        title="Manual cohort survey",
        academy=academy,
        status=SurveyStudy.Status.ACTIVE,
    )
    study.survey_configurations.add(config)
    return study


class SurveyStudySendEmailsTestSuite(FeedbackTestCase):
    """Test /academy/survey/study/<study_id>/send_emails"""

    @patch("django.db.models.signals.pre_delete.send_robust", MagicMock(return_value=None))
    @patch("breathecode.admissions.signals.student_edu_status_updated.send_robust", MagicMock(return_value=None))
    @patch("breathecode.feedback.tasks.send_survey_response_email.delay", MagicMock(return_value=None))
    def test_send_emails__stores_cohort_id_from_cohort_ids(self):
        """Recipients loaded from cohort_ids keep that cohort_id on trigger_context."""
        self.headers(academy=1)
        model = self.bc.database.create(
            authenticate=True,
            academy=True,
            profile_academy=True,
            role="crud_survey",
            capability="crud_survey",
            cohort=True,
            cohort_user=True,
        )
        study = create_study(model.academy, model.user)

        url = reverse_lazy("feedback:academy_survey_study_send_emails", kwargs={"study_id": study.id})
        response = self.client.post(url, {"cohort_ids": [model.cohort.id], "dry_run": False}, format="json")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        survey_response = SurveyResponse.objects.get(survey_study=study, user=model.user)
        self.assertEqual(survey_response.trigger_context["source"], "study_email")
        self.assertEqual(survey_response.trigger_context["cohort_id"], model.cohort.id)

    @patch("django.db.models.signals.pre_delete.send_robust", MagicMock(return_value=None))
    @patch("breathecode.admissions.signals.student_edu_status_updated.send_robust", MagicMock(return_value=None))
    @patch("breathecode.feedback.tasks.send_survey_response_email.delay", MagicMock(return_value=None))
    def test_send_emails__user_ids_do_not_invent_a_cohort(self):
        """Recipients passed only as user_ids are stored without a cohort_id."""
        self.headers(academy=1)
        model = self.bc.database.create(
            authenticate=True,
            academy=True,
            profile_academy=True,
            role="crud_survey",
            capability="crud_survey",
        )
        study = create_study(model.academy, model.user)

        url = reverse_lazy("feedback:academy_survey_study_send_emails", kwargs={"study_id": study.id})
        response = self.client.post(url, {"user_ids": [model.user.id], "dry_run": False}, format="json")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        survey_response = SurveyResponse.objects.get(survey_study=study, user=model.user)
        self.assertEqual(survey_response.trigger_context["source"], "study_email")
        self.assertNotIn("cohort_id", survey_response.trigger_context)
