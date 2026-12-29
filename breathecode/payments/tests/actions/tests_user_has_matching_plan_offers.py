"""Tests for user_has_matching_plan_offers."""

from datetime import timedelta

from django.utils import timezone

from breathecode.payments.actions import user_has_matching_plan_offers

from ..mixins import PaymentsTestCase


class UserHasMatchingPlanOffersTestSuite(PaymentsTestCase):

    def _create_offer(self, filters=None, expires_at=None, extra=None):
        plan = {"is_renewable": False, "time_of_life": 1, "time_of_life_unit": "MONTH"}
        kwargs = {
            "user": 1,
            "academy": 1,
            "plan": (2, plan),
            "plan_offer": {
                "original_plan_id": 1,
                "suggested_plan_id": 2,
                "show_modal": True,
                "expires_at": expires_at,
                "filters": filters or {},
            },
        }
        if extra:
            kwargs.update(extra)
        return self.bc.database.create(**kwargs)

    def test_unfiltered_offer_matches(self):
        model = self._create_offer()
        self.assertTrue(user_has_matching_plan_offers(model.plan[0], model.user))

    def test_expired_offer_does_not_match(self):
        model = self._create_offer(expires_at=timezone.now() - timedelta(days=1))
        self.assertFalse(user_has_matching_plan_offers(model.plan[0], model.user))

    def test_country_filter_is_skipped_without_country(self):
        model = self._create_offer(filters={"countries": {"in": ["es"]}})
        self.assertTrue(user_has_matching_plan_offers(model.plan[0], model.user))

    def test_cohort_in_filter_requires_membership(self):
        model = self._create_offer(
            filters={"cohorts": {"in": ["full-stack-es-2026"]}},
            extra={"cohort": {"slug": "full-stack-es-2026"}, "cohort_user": 1},
        )
        self.assertTrue(user_has_matching_plan_offers(model.plan[0], model.user))

        other = self.bc.database.create(user=1)
        self.assertFalse(user_has_matching_plan_offers(model.plan[0], other.user))
