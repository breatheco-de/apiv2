from datetime import timedelta
import json
from typing import Any

from adrf.views import APIView
from capyc.core.i18n import translation
from capyc.core.shorteners import C
from capyc.rest_framework.exceptions import PaymentException, ValidationException
from django.contrib.auth.models import User
from django.core.cache import cache
from django.db import transaction
from django.db.models import CharField, Count, Exists, F, OuterRef, Q, QuerySet, Value
from django.utils import timezone
from django_redis import get_redis_connection
from linked_services.rest_framework.decorators import scope
from linked_services.rest_framework.types import LinkedApp, LinkedHttpRequest, LinkedToken
from redis.exceptions import LockError
from rest_framework import status
from rest_framework.authtoken.models import Token
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.throttling import AnonRateThrottle, UserRateThrottle

import breathecode.activity.tasks as tasks_activity
from breathecode.admissions.models import Academy, Cohort, CohortUser
from breathecode.authenticate.actions import get_academy_from_body, get_user_language, get_user_settings
from breathecode.commission.tasks import register_referral_from_invoice
from breathecode.events.models import EventType
from breathecode.mentorship.models import MentorshipService
from breathecode.payments import actions, tasks
from breathecode.payments.actions import (
    PlanFinder,
    _invoice_breakdown_has_line_items,
    PLAN_ENTITLEMENT_ACTION_CANCEL_IMMEDIATELY,
    VALID_PLAN_ENTITLEMENT_ACTIONS,
    add_items_to_bag,
    apply_pricing_ratio,
    calculate_refund_breakdown,
    ensure_invoice_amount_breakdown,
    filter_consumables,
    filter_void_consumable_balance,
    get_amount,
    get_amount_by_chosen_period,
    get_available_coupons,
    get_balance_by_resource,
    get_discounted_price,
    get_plan_financing_option,
    max_coupons_allowed,
    plan_offer_matches_filters,
    process_refund,
    process_refund_record_external,
    validate_payment_method_for_checkout,
)
from breathecode.payments.caches import PlanFinancingCache, PlanOfferCache, SubscriptionCache
from breathecode.payments.models import (
    AcademyPaymentSettings,
    AcademyService,
    ActiveUsersBill,
    Bag,
    CohortSet,
    Consumable,
    ConsumptionSession,
    Coupon,
    CreditLedgerEntry,
    Currency,
    EventTypeSet,
    FinancialReputation,
    FinancingOption,
    Invoice,
    MentorshipServiceSet,
    PaymentMethod,
    Plan,
    PlanFeatures,
    PlanFinancing,
    PlanFinancingSeat,
    PlanFinancingTeam,
    PlanOffer,
    PlanServiceItem,
    Seller,
    Service,
    ServiceItem,
    Subscription,
    SubscriptionBillingTeam,
    SubscriptionSeat,
    limit_coupon_choices,
)
from breathecode.payments.serializers import (
    AcademyPaymentSettingsPUTSerializer,
    BillingTeamAutoRechargeSerializer,
    CohortSetSerializer,
    CouponSerializer,
    CreditNoteSerializer,
    EventTypeSetSerializer,
    FinancingOptionSerializer,
    GetAbstractIOweYouSmallSerializer,
    GetAcademyServiceSmallSerializer,
    GetBagSerializer,
    GetCohortSerializer,
    GetCohortSetSerializer,
    GetConsumptionSessionSerializer,
    GetAcademyCouponSerializer,
    GetConversionPlanFinancingSerializer,
    GetConversionSubscriptionSerializer,
    GetCouponSerializer,
    GetCouponWithPlansSerializer,
    GetCurrencySerializer,
    GetEventTypeSetSerializer,
    GetEventTypeSetSmallSerializer,
    GetFinancingOptionSerializer,
    GetInvoiceSerializer,
    GetInvoiceSmallSerializer,
    GetActiveUsersBillDetailSerializer,
    GetActiveUsersBillSmallSerializer,
    GetMentorshipServiceSetSerializer,
    GetMentorshipServiceSetSmallSerializer,
    GetPaymentMethod,
    GetAcademyPlanOfferSerializer,
    GetPlanFinancingSerializer,
    GetPlanOfferSerializer,
    GetPlanSerializer,
    GetServiceItemWithFeaturesSerializer,
    GetServiceSerializer,
    GetSubscriptionSerializer,
    GetUserCreditLedgerEntrySerializer,
    MentorshipServiceSetSerializer,
    PaymentMethodSerializer,
    DuplicatePlanSerializer,
    PlanSerializer,
    PlanOfferSerializer,
    PutPlanFeaturesSerializer,
    POSTAcademyServiceSerializer,
    PUTAcademyServiceSerializer,
    ServiceItemSerializer,
    ServiceItemUpdateSerializer,
    ServiceSerializer,
)
from breathecode.payments.services.coinbase import CoinbaseCommerce
from breathecode.payments.services.stripe import Stripe
from breathecode.payments.signals import reimburse_service_units
from breathecode.payments.utils import parse_date_range_from_request
from breathecode.utils import APIViewExtensions, CONVERSION_INFO_KEYS, getLogger, validate_conversion_info
from breathecode.utils.decorators.capable_of import capable_of
from breathecode.utils.decorators.consume import discount_consumption_sessions
from breathecode.utils.redis import Lock

logger = getLogger(__name__)

IS_DJANGO_REDIS = hasattr(cache, "fake") is False


class PlanView(APIView):
    permission_classes = [AllowAny]
    extensions = APIViewExtensions(sort="-id", paginate=True)

    def get(self, request, plan_slug=None, service_slug=None):

        def is_onboarding(value: str):
            if filtering:
                return Q()

            return Q(is_onboarding=value.lower() == "true")

        handler = self.extensions(request)
        lang = get_user_language(request)
        country_code = request.GET.get("country_code")

        if plan_slug:
            item = Plan.objects.filter(slug=plan_slug).first()
            if not item:
                raise ValidationException(
                    translation(lang, en="Plan not found", es="Plan no existe", slug="not-found"), code=404
                )

            serializer = GetPlanSerializer(
                item,
                many=False,
                lang=lang,
                context={"academy_id": request.GET.get("academy"), "country_code": country_code, "lang": lang},
                select=request.GET.get("select"),
            )
            return handler.response(serializer.data)

        filtering = "cohort" in request.GET or "syllabus" in request.GET
        query = handler.lookup.build(
            lang,
            strings={
                "exact": [
                    "service_items__service__slug",
                    "currency__code",
                ],
            },
            overwrite={
                "service_slug": "service_items__service__slug",
            },
            custom_fields={"is_onboarding": is_onboarding},
        )

        if filtering:
            items = PlanFinder(request, query=query).get_plans_belongs_from_request().exclude(status="DELETED")

        else:
            items = Plan.objects.filter(query).exclude(status="DELETED")

        items = handler.queryset(items)
        serializer = GetPlanSerializer(
            items,
            many=True,
            lang=lang,
            context={"academy_id": request.GET.get("academy"), "country_code": country_code, "lang": lang},
            select=request.GET.get("select"),
        )

        return handler.response(serializer.data)


class AcademyPlanView(APIView):
    extensions = APIViewExtensions(sort="-id", paginate=True)

    @capable_of("read_subscription")
    def get(self, request, plan_id=None, plan_slug=None, service_slug=None, academy_id=None):

        def is_onboarding(value: str):
            if filtering:
                return Q()

            return Q(is_onboarding=value.lower() == "true")

        handler = self.extensions(request)
        lang = get_user_language(request)

        if plan_id or plan_slug:
            item = (
                Plan.objects.filter(
                    Q(id=plan_id) | Q(slug=plan_slug, slug__isnull=False), Q(owner__id=academy_id) | Q(owner=None)
                )
                .exclude(status="DELETED")
                .first()
            )
            if not item:
                raise ValidationException(
                    translation(lang, en="Plan not found", es="Plan no existe", slug="not-found"), code=404
                )

            serializer = GetPlanSerializer(
                item,
                many=False,
                lang=lang,
                context={"academy_id": academy_id, "country_code": request.GET.get("country_code"), "lang": lang},
                select=request.GET.get("select"),
            )
            return handler.response(serializer.data)

        filtering = "cohort" in request.GET or "syllabus" in request.GET
        query = handler.lookup.build(
            lang,
            strings={
                "exact": [
                    "service_items__service__slug",
                    "currency__code",
                ],
            },
            overwrite={
                "service_slug": "service_items__service__slug",
            },
            custom_fields={"is_onboarding": is_onboarding},
        )

        if filtering:
            items = (
                PlanFinder(request, query=query)
                .get_plans_belongs_from_request()
                .filter(Q(owner__id=academy_id) | Q(owner=None))
                .exclude(status="DELETED")
            )

        else:
            items = Plan.objects.filter(query, Q(owner__id=academy_id) | Q(owner=None)).exclude(status="DELETED")

        # Add "like" search filter for slug or title
        if like := request.GET.get("like"):
            items = items.filter(Q(slug__icontains=like) | Q(title__icontains=like))

        items = handler.queryset(items)
        serializer = GetPlanSerializer(
            items,
            many=True,
            lang=lang,
            context={"academy_id": academy_id, "country_code": request.GET.get("country_code"), "lang": lang},
            select=request.GET.get("select"),
        )

        return handler.response(serializer.data)

    @capable_of("crud_subscription")
    def post(self, request, academy_id=None):
        lang = get_user_language(request)

        data = {}

        for key in request.data:
            if key in ["owner", "owner_id", "currency"]:
                continue

            data[key] = request.data[key]

        data = request.data
        if not "owner" in data or data["owner"] is not None:
            data["owner"] = academy_id

        currency = data.get("currency", "")
        if currency and (currency := Currency.objects.filter(code=currency).first()):
            data["currency"] = currency.id

        else:
            raise ValidationException(
                translation(lang, en="Currency not found", es="Divisa no encontrada", slug="currency-not-found"),
                code=400,
            )

        serializer = PlanSerializer(data=data)
        serializer.is_valid(raise_exception=True)
        serializer.save()

        return Response(serializer.data, status=201)

    @capable_of("crud_subscription")
    def put(self, request, plan_id=None, plan_slug=None, academy_id=None):
        lang = get_user_language(request)

        plan = (
            Plan.objects.filter(Q(id=plan_id) | Q(slug=plan_slug), Q(owner__id=academy_id) | Q(owner=None))
            .exclude(status="DELETED")
            .first()
        )
        if not plan:
            raise ValidationException(
                translation(lang, en="Plan not found", es="El plan no existe", slug="not-found"), code=404
            )

        data = {}

        if plan.currency:
            data["currency"] = plan.currency.id

        # Include slug from URL or existing plan to satisfy serializer requirement
        if plan_slug:
            data["slug"] = plan_slug
        elif plan.slug:
            data["slug"] = plan.slug

        for key in request.data:
            if key in ["owner", "owner_id"]:
                continue

            data[key] = request.data[key]

        serializer = PlanSerializer(plan, data=data)
        if serializer.is_valid():
            serializer.save()
            return Response(serializer.data)

        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    @capable_of("crud_subscription")
    def delete(self, request, plan_id=None, plan_slug=None, academy_id=None):
        lang = get_user_language(request)

        plan = (
            Plan.objects.filter(Q(id=plan_id) | Q(slug=plan_slug), Q(owner__id=academy_id) | Q(owner=None), id=plan_id)
            .exclude(status="DELETED")
            .first()
        )
        if not plan:
            raise ValidationException(
                translation(lang, en="Plan not found", es="Plan no existe", slug="not-found"), code=404
            )

        plan.status = "DELETED"
        plan.save()

        return Response(status=status.HTTP_204_NO_CONTENT)


class AcademyPlanDuplicateView(APIView):
    @capable_of("crud_subscription")
    def post(self, request, plan_id=None, plan_slug=None, academy_id=None):
        lang = get_user_language(request)
        plan = (
            Plan.objects.filter(
                Q(id=plan_id) | Q(slug=plan_slug, slug__isnull=False),
                Q(owner__id=academy_id) | Q(owner=None),
            )
            .exclude(status=Plan.Status.DELETED)
            .first()
        )
        if not plan:
            raise ValidationException(
                translation(lang, en="Plan not found", es="Plan no existe", slug="not-found"),
                code=404,
            )

        serializer = DuplicatePlanSerializer(data=request.data, lang=lang)
        serializer.is_valid(raise_exception=True)
        duplicated_plan = actions.duplicate_plan(plan, **serializer.validated_data)
        return Response(PlanSerializer(duplicated_plan).data, status=status.HTTP_201_CREATED)


class AcademyPlanFeaturesView(APIView):
    """
    GET: Return PlanFeatures for a plan (full multi-language bullets + plans sharing it).
    PUT: Create, attach, update or fork PlanFeatures for any plan (any academy).

    PlanFeatures are global marketing bullets: they can be linked to plans across academies.
    The Academy header is only required for staff capability checks, not for plan ownership.

    PUT body modes:
      - {"bullets": {...}}                         → create if plan has none, else update shared
      - {"bullets": {...}, "mode": "create"}       → always create a new PlanFeatures and assign
      - {"plan_features_id": <id>}                 → reuse/attach existing PlanFeatures
      - {"bullets": {...}, "fork": true}           → create unique PlanFeatures for this plan only
    """

    def _get_plan(self, academy_id, plan_id=None, plan_slug=None, lang="en"):
        plan = (
            Plan.objects.filter(Q(id=plan_id) | Q(slug=plan_slug, slug__isnull=False))
            .exclude(status="DELETED")
            .first()
        )
        if not plan:
            raise ValidationException(
                translation(lang, en="Plan not found", es="Plan no existe", slug="not-found"),
                code=404,
            )
        return plan

    def _serialize(self, plan_features: PlanFeatures) -> dict[str, Any]:
        plans = list(plan_features.plans.order_by("id").values("id", "slug", "owner_id"))
        return {
            "id": plan_features.id,
            "bullets": plan_features.bullets or {},
            "plans": plans,
        }

    @capable_of("read_subscription")
    def get(self, request, plan_id=None, plan_slug=None, academy_id=None):
        lang = get_user_language(request)
        plan = self._get_plan(academy_id, plan_id=plan_id, plan_slug=plan_slug, lang=lang)

        plan_features = plan.features
        if not plan_features:
            raise ValidationException(
                translation(
                    lang,
                    en="Plan features not found",
                    es="Features del plan no existen",
                    slug="plan-features-not-found",
                ),
                code=404,
            )

        return Response(self._serialize(plan_features), status=status.HTTP_200_OK)

    @capable_of("crud_subscription")
    def put(self, request, plan_id=None, plan_slug=None, academy_id=None):
        lang = get_user_language(request)
        plan = self._get_plan(academy_id, plan_id=plan_id, plan_slug=plan_slug, lang=lang)

        serializer = PutPlanFeaturesSerializer(data=request.data, lang=lang)
        serializer.is_valid(raise_exception=True)
        plan_features = serializer.save(plan=plan)

        return Response(self._serialize(plan_features), status=status.HTTP_200_OK)


class AcademyPlanFeaturesListView(APIView):
    """GET: Global catalog of PlanFeatures available to reuse (id, bullets, plans)."""

    @capable_of("read_subscription")
    def get(self, request, academy_id=None):
        items = PlanFeatures.objects.prefetch_related("plans").order_by("id")
        data = [
            {
                "id": item.id,
                "bullets": item.bullets or {},
                "plans": list(item.plans.order_by("id").values("id", "slug", "owner_id")),
            }
            for item in items
        ]
        return Response(data, status=status.HTTP_200_OK)


class AcademyPlanSyncFinancingExpirationView(APIView):
    """
    POST: Recalculate plan_expires_at for all PlanFinancings linked to the given plan
    based on the plan's current time_of_life / time_of_life_unit.

    Use this endpoint to fix users whose consumables stopped renewing because an admin
    changed the plan's time_of_life / time_of_life_unit after PlanFinancings were already
    created.

    For each affected PlanFinancing the endpoint will:
      1. Recalculate plan_expires_at = first_invoice.paid_at + delta(time_of_life, time_of_life_unit).
      2. If the financing was wrongly marked EXPIRED and the new expiration is in the future,
         reactivate it to ACTIVE.
      3. Enqueue build_service_stock_scheduler_from_plan_financing so consumables are rebuilt.

    Required permission: crud_subscription
    """

    @capable_of("crud_subscription")
    def post(self, request, plan_id=None, plan_slug=None, academy_id=None):
        lang = get_user_language(request)

        plan = (
            Plan.objects.filter(
                Q(id=plan_id) | Q(slug=plan_slug, slug__isnull=False),
                Q(owner__id=academy_id) | Q(owner__isnull=True),
            )
            .exclude(status="DELETED")
            .first()
        )
        if not plan:
            raise ValidationException(
                translation(lang, en="Plan not found", es="Plan no existe", slug="not-found"),
                code=404,
            )

        if not plan.time_of_life or not plan.time_of_life_unit:
            raise ValidationException(
                translation(
                    lang,
                    en="Plan does not have time_of_life and time_of_life_unit set, cannot sync expiration",
                    es="El plan no tiene time_of_life y time_of_life_unit configurados, no se puede sincronizar la expiración",
                    slug="plan-missing-time-of-life",
                ),
                code=400,
            )

        delta = actions.calculate_relative_delta(plan.time_of_life, plan.time_of_life_unit)
        utc_now = timezone.now()

        exclude_statuses = [
            PlanFinancing.Status.CANCELLED,
            PlanFinancing.Status.DEPRECATED,
        ]

        financings = PlanFinancing.objects.filter(plans=plan).exclude(status__in=exclude_statuses)

        updated = []
        reactivated = []
        charged = []
        consumables_renewed = []

        for financing in financings:
            first_invoice = financing.invoices.order_by("paid_at").first()
            if not first_invoice or not first_invoice.paid_at:
                continue

            new_plan_expires_at = first_invoice.paid_at + delta

            was_expired = financing.status == PlanFinancing.Status.EXPIRED
            had_wrong_expires_at = financing.plan_expires_at is not None and financing.plan_expires_at < utc_now
            financing.plan_expires_at = new_plan_expires_at

            if was_expired and new_plan_expires_at > utc_now:
                financing.status = PlanFinancing.Status.ACTIVE
                reactivated.append(financing.id)

            financing.save()
            updated.append(financing.id)

            if (was_expired or had_wrong_expires_at) and new_plan_expires_at > utc_now:
                if financing.next_payment_at <= utc_now:
                    tasks.charge_plan_financing.delay(financing.id)
                    charged.append(financing.id)
                else:
                    tasks.renew_plan_financing_consumables.delay(financing.id)
                    consumables_renewed.append(financing.id)

        return Response(
            {
                "updated_financings": updated,
                "reactivated_financings": reactivated,
                "enqueued_for_charge": charged,
                "enqueued_for_consumable_renewal": consumables_renewed,
            },
            status=status.HTTP_200_OK,
        )


class AcademyFinancingOptionView(APIView):
    """Manage financing options for academy plans"""

    extensions = APIViewExtensions(sort="-id", paginate=True)

    @capable_of("read_subscription")
    def get(self, request, financing_option_id=None, academy_id=None):
        handler = self.extensions(request)
        lang = get_user_language(request)

        if financing_option_id:
            # Only return if owned by this academy OR is global (academy=None)
            item = FinancingOption.objects.filter(
                Q(academy__id=academy_id) | Q(academy=None), id=financing_option_id
            ).first()
            if not item:
                raise ValidationException(
                    translation(
                        lang,
                        en="Financing option not found or does not belong to this academy",
                        es="Opción de financiamiento no encontrada o no pertenece a esta academia",
                        slug="not-found",
                    ),
                    code=404,
                )

            serializer = GetFinancingOptionSerializer(
                item, many=False, context={"lang": lang, "country_code": request.GET.get("country_code")}
            )
            return Response(serializer.data)

        # List financing options for this academy and global ones
        items = FinancingOption.objects.filter(Q(academy__id=academy_id) | Q(academy=None))

        # Filter by currency if provided
        currency_code = request.GET.get("currency")
        if currency_code:
            items = items.filter(currency__code__iexact=currency_code)

        # Filter by months if provided
        how_many_months = request.GET.get("how_many_months")
        if how_many_months:
            items = items.filter(how_many_months=int(how_many_months))

        items = handler.queryset(items)
        serializer = GetFinancingOptionSerializer(
            items, many=True, context={"lang": lang, "country_code": request.GET.get("country_code")}
        )

        return handler.response(serializer.data)

    @capable_of("crud_subscription")
    def post(self, request, academy_id=None):
        lang = get_user_language(request)

        # Validate and convert currency code to ID
        data = request.data.copy()
        currency_code = data.get("currency", "")

        if currency_code:
            currency = Currency.objects.filter(code__iexact=currency_code).first()
            if not currency:
                raise ValidationException(
                    translation(lang, en="Currency not found", es="Divisa no encontrada", slug="currency-not-found"),
                    code=400,
                )
            data["currency"] = currency.id
        else:
            raise ValidationException(
                translation(lang, en="Currency is required", es="Divisa es requerida", slug="currency-required"),
                code=400,
            )

        serializer = FinancingOptionSerializer(data=data)
        serializer.is_valid(raise_exception=True)

        # Set academy ownership
        financing_option = serializer.save(academy_id=academy_id)

        # Return using GET serializer for consistent response
        response_serializer = GetFinancingOptionSerializer(financing_option, many=False, context={"lang": lang})

        return Response(response_serializer.data, status=status.HTTP_201_CREATED)

    @capable_of("crud_subscription")
    def put(self, request, financing_option_id=None, academy_id=None):
        lang = get_user_language(request)

        # Only allow updating financing options owned by this academy (not global ones)
        financing_option = FinancingOption.objects.filter(academy__id=academy_id, id=financing_option_id).first()
        if not financing_option:
            raise ValidationException(
                translation(
                    lang,
                    en="Financing option not found or does not belong to this academy",
                    es="Opción de financiamiento no encontrada o no pertenece a esta academia",
                ),
                slug="not-found",
                code=404,
            )

        # Validate and convert currency code to ID if provided
        data = request.data.copy()
        if "currency" in data and isinstance(data["currency"], str):
            currency = Currency.objects.filter(code__iexact=data["currency"]).first()
            if not currency:
                raise ValidationException(
                    translation(lang, en="Currency not found", es="Divisa no encontrada", slug="currency-not-found"),
                    code=400,
                )
            data["currency"] = currency.id

        serializer = FinancingOptionSerializer(financing_option, data=data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()

        # Return using GET serializer for consistent response
        response_serializer = GetFinancingOptionSerializer(serializer.instance, many=False, context={"lang": lang})

        return Response(response_serializer.data, status=status.HTTP_200_OK)

    @capable_of("crud_subscription")
    def delete(self, request, financing_option_id=None, academy_id=None):
        lang = get_user_language(request)

        # Only allow deleting financing options owned by this academy
        financing_option = FinancingOption.objects.filter(academy__id=academy_id, id=financing_option_id).first()
        if not financing_option:
            raise ValidationException(
                translation(
                    lang,
                    en="Financing option not found or does not belong to this academy",
                    es="Opción de financiamiento no encontrada o no pertenece a esta academia",
                ),
                slug="not-found",
                code=404,
            )

        # Check if financing option is being used by any plans
        plans_using = Plan.objects.filter(financing_options=financing_option).count()
        if plans_using > 0:
            raise ValidationException(
                translation(
                    lang,
                    en=f"Cannot delete financing option. It is being used by {plans_using} plan(s)",
                    es=f"No se puede eliminar la opción de financiamiento. Está siendo usada por {plans_using} plan(es)",
                ),
                slug="financing-option-in-use",
                code=400,
            )

        financing_option.delete()

        return Response(status=status.HTTP_204_NO_CONTENT)


class AcademyCohortSetView(APIView):
    """Manage CohortSets for an academy."""

    extensions = APIViewExtensions(sort="-id", paginate=True)

    @capable_of("crud_plan")
    def get(self, request, cohort_set_id=None, cohort_set_slug=None, academy_id=None):
        """Get all cohort sets or a specific one."""
        handler = self.extensions(request)
        lang = get_user_language(request)

        if cohort_set_id or cohort_set_slug:
            # Get specific cohort set
            cohort_set = CohortSet.objects.filter(
                Q(id=cohort_set_id) | Q(slug=cohort_set_slug), academy__id=academy_id
            ).first()
            if not cohort_set:
                raise ValidationException(
                    translation(lang, en="CohortSet not found", es="CohortSet no encontrado", slug="not-found"),
                    code=404,
                )

            serializer = GetCohortSetSerializer(cohort_set, many=False)
            return handler.response(serializer.data)

        # Get all cohort sets
        items = CohortSet.objects.filter(academy__id=academy_id)
        items = handler.queryset(items)
        serializer = GetCohortSetSerializer(items, many=True)

        return handler.response(serializer.data)

    @capable_of("crud_plan")
    def post(self, request, academy_id=None):
        """
        Create a new CohortSet.

        - slug: Slug for the cohort set
        Optional parameters:
        - plan_to_clone: Clone cohort set from a plan and add additional cohorts (requires cohort_ids)
        - cohort_ids: Cohort IDs to add to the cohort set
        """
        lang = get_user_language(request)

        data = request.data.copy()
        data["academy"] = academy_id

        cohort_ids = request.data.get("cohort_ids")

        # Parameter to clone a cohort set of a plan with additional cohorts
        plan_to_clone = request.data.get("plan_to_clone")

        if plan_to_clone and not cohort_ids:
            raise ValidationException(
                translation(
                    lang,
                    en="Both plan and additional cohorts are required to clone a cohort set",
                    es="Se requiere tanto el plan como las cohortes adicionales para clonar un cohort set",
                ),
                slug="missing-clone-params",
                code=400,
            )

        plan = None
        if plan_to_clone:
            plan = Plan.objects.filter(id=plan_to_clone, owner__id=academy_id).first()
            if not plan:
                raise ValidationException(
                    translation(
                        lang,
                        en="Plan not found",
                        es="Plan no encontrado",
                    ),
                    slug="plan-not-found",
                    code=404,
                )

        cohorts_to_add = None
        if cohort_ids:
            ids = [int(x.strip()) for x in cohort_ids.split(",")] if isinstance(cohort_ids, str) else cohort_ids
            cohorts_to_add = Cohort.objects.filter(id__in=ids, academy__id=academy_id)
            if not cohorts_to_add.exists() or cohorts_to_add.count() != len(ids):
                raise ValidationException(
                    translation(
                        lang,
                        en=f"One or more cohorts don't exist or don't belong to academy {academy_id}",
                        es=f"Una o más de las cohortes no existen o no pertenecen a la academia {academy_id}",
                    ),
                    slug="cohort-not-in-academy",
                    code=400,
                )

        serializer = CohortSetSerializer(data=data)
        if serializer.is_valid():
            with transaction.atomic():
                cohort_set = serializer.save()

                if plan:
                    if plan.cohort_set and plan_to_clone:
                        cohort_set.cohorts.set(plan.cohort_set.cohorts.all())
                    plan.cohort_set = cohort_set
                    plan.save()
                if cohorts_to_add:
                    cohort_set.cohorts.add(*cohorts_to_add)

                return Response(GetCohortSetSerializer(cohort_set, many=False).data, status=201)

        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    @capable_of("crud_plan")
    def put(self, request, cohort_set_id=None, cohort_set_slug=None, academy_id=None):
        """Update a CohortSet."""
        lang = get_user_language(request)

        cohort_set = CohortSet.objects.filter(
            Q(id=cohort_set_id) | Q(slug=cohort_set_slug), academy__id=academy_id
        ).first()
        if not cohort_set:
            raise ValidationException(
                translation(lang, en="CohortSet not found", es="CohortSet no encontrado", slug="not-found"), code=404
            )

        serializer = CohortSetSerializer(cohort_set, data=request.data)
        if serializer.is_valid():
            serializer.save()
            # Fetch the updated cohort set with relationships
            cohort_set = CohortSet.objects.get(id=cohort_set.id)
            return Response(GetCohortSetSerializer(cohort_set, many=False).data)

        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    @capable_of("crud_plan")
    def delete(self, request, cohort_set_id=None, cohort_set_slug=None, academy_id=None):
        """Delete a CohortSet."""
        lang = get_user_language(request)

        cohort_set = CohortSet.objects.filter(
            Q(id=cohort_set_id) | Q(slug=cohort_set_slug), academy__id=academy_id
        ).first()
        if not cohort_set:
            raise ValidationException(
                translation(lang, en="CohortSet not found", es="CohortSet no encontrado", slug="not-found"), code=404
            )

        cohort_set.delete()

        return Response(status=status.HTTP_204_NO_CONTENT)


class AcademyCohortSetCohortView(APIView):
    """Manage cohorts in a CohortSet."""

    extensions = APIViewExtensions(sort="-id", paginate=True)

    @capable_of("crud_plan")
    def get(self, request, cohort_set_id=None, cohort_set_slug=None, academy_id=None):
        """Get all cohorts in a CohortSet."""
        handler = self.extensions(request)
        lang = get_user_language(request)

        cohort_set = CohortSet.objects.filter(
            Q(id=cohort_set_id) | Q(slug=cohort_set_slug), academy__id=academy_id
        ).first()
        if not cohort_set:
            raise ValidationException(
                translation(lang, en="CohortSet not found", es="CohortSet no encontrado", slug="not-found"), code=404
            )

        cohorts = cohort_set.cohorts.all()
        cohorts = handler.queryset(cohorts)
        serializer = GetCohortSerializer(cohorts, many=True)

        return handler.response(serializer.data)

    @capable_of("crud_plan")
    def put(self, request, cohort_set_id=None, cohort_set_slug=None, academy_id=None):
        """Add cohorts to a CohortSet."""
        lang = get_user_language(request)

        errors = []
        cohort_set = CohortSet.objects.filter(
            Q(id=cohort_set_id) | Q(slug=cohort_set_slug), academy__id=academy_id
        ).first()
        if not cohort_set:
            errors.append(
                C(translation(lang, en="CohortSet not found", es="CohortSet no encontrado", slug="not-found"))
            )

        # Build query for cohorts
        cohort_ids = request.GET.get("id")
        cohort_slugs = request.GET.get("slug")

        query = Q()
        if cohort_ids:
            # Handle comma-separated IDs or single ID
            ids = [int(x.strip()) for x in cohort_ids.split(",")] if "," in cohort_ids else [int(cohort_ids)]
            query |= Q(id__in=ids)

        if cohort_slugs:
            # Handle comma-separated slugs or single slug
            slugs = (
                [x.strip().lower() for x in cohort_slugs.split(",")] if "," in cohort_slugs else [cohort_slugs.lower()]
            )
            query |= Q(slug__in=slugs)

        if not query:
            errors.append(
                C(
                    translation(
                        lang,
                        en="Missing id or slug parameter",
                        es="Falta el parámetro id o slug",
                        slug="missing-params",
                    )
                )
            )

        if errors:
            raise ValidationException(errors, code=400)

        # Filter cohorts by academy
        items = Cohort.objects.filter(query, academy__id=academy_id)

        if not items.exists():
            errors.append(
                C(translation(lang, en="Cohort not found", es="Cohort no encontrada", slug="cohort-not-found"))
            )

        if errors:
            raise ValidationException(errors, code=404)

        to_add = set()
        for item in items:
            if item not in cohort_set.cohorts.all():
                to_add.add(item)

        if to_add:
            cohort_set.cohorts.add(*to_add)

        return Response({"status": "ok"}, status=status.HTTP_201_CREATED if to_add else status.HTTP_200_OK)

    @capable_of("crud_plan")
    def delete(self, request, cohort_set_id=None, cohort_set_slug=None, academy_id=None):
        """Remove cohorts from a CohortSet."""
        lang = get_user_language(request)

        errors = []
        cohort_set = CohortSet.objects.filter(
            Q(id=cohort_set_id) | Q(slug=cohort_set_slug), academy__id=academy_id
        ).first()
        if not cohort_set:
            errors.append(
                C(translation(lang, en="CohortSet not found", es="CohortSet no encontrado", slug="not-found"))
            )

        # Build query for cohorts
        cohort_ids = request.GET.get("id")
        cohort_slugs = request.GET.get("slug")

        query = Q()
        if cohort_ids:
            # Handle comma-separated IDs or single ID
            ids = [int(x.strip()) for x in cohort_ids.split(",")] if "," in cohort_ids else [int(cohort_ids)]
            query |= Q(id__in=ids)

        if cohort_slugs:
            # Handle comma-separated slugs or single slug
            slugs = (
                [x.strip().lower() for x in cohort_slugs.split(",")] if "," in cohort_slugs else [cohort_slugs.lower()]
            )
            query |= Q(slug__in=slugs)

        if not query:
            errors.append(
                C(
                    translation(
                        lang,
                        en="Missing id or slug parameter",
                        es="Falta el parámetro id o slug",
                        slug="missing-params",
                    )
                )
            )

        if errors:
            raise ValidationException(errors, code=400)

        # Filter cohorts by academy
        items = Cohort.objects.filter(query, academy__id=academy_id)

        if not items.exists():
            errors.append(
                C(translation(lang, en="Cohort not found", es="Cohort no encontrada", slug="cohort-not-found"))
            )

        if errors:
            raise ValidationException(errors, code=404)

        cohort_set.cohorts.remove(*items)

        return Response({"status": "ok"})


class AcademyMentorshipServiceSetView(APIView):
    """Manage MentorshipServiceSets for an academy."""

    extensions = APIViewExtensions(sort="-id", paginate=True)

    @capable_of("crud_plan")
    def get(self, request, mentorship_service_set_id=None, mentorship_service_set_slug=None, academy_id=None):
        """Get all mentorship service sets or a specific one."""
        handler = self.extensions(request)
        lang = get_user_language(request)

        if mentorship_service_set_id or mentorship_service_set_slug:
            # Get specific mentorship service set
            mentorship_service_set = MentorshipServiceSet.objects.filter(
                Q(id=mentorship_service_set_id) | Q(slug=mentorship_service_set_slug), academy__id=academy_id
            ).first()
            if not mentorship_service_set:
                raise ValidationException(
                    translation(
                        lang,
                        en="MentorshipServiceSet not found",
                        es="MentorshipServiceSet no encontrado",
                        slug="not-found",
                    ),
                    code=404,
                )

            serializer = GetMentorshipServiceSetSerializer(mentorship_service_set, many=False)
            return handler.response(serializer.data)

        # Get all mentorship service sets
        items = MentorshipServiceSet.objects.filter(academy__id=academy_id)
        items = handler.queryset(items)
        serializer = GetMentorshipServiceSetSerializer(items, many=True)

        return handler.response(serializer.data)

    @capable_of("crud_plan")
    def post(self, request, academy_id=None):
        """
        Create a new MentorshipServiceSet.

        slug: Slug for the mentorship service set
        Optional parameters:
        - plan_to_clone: Clone mentorship service set from a plan and add additional services (requires mentorship_service_ids)
        - mentorship_service_ids: Mentorship service IDs to add to the set
        """
        lang = get_user_language(request)

        data = request.data.copy()
        data["academy"] = academy_id

        mentorship_service_ids = request.data.get("mentorship_service_ids")

        # Parameter to clone a mentorship service set of a plan with additional services
        plan_to_clone = request.data.get("plan_to_clone")

        if plan_to_clone and not mentorship_service_ids:
            raise ValidationException(
                translation(
                    lang,
                    en="Both plan and additional mentorship services are required to clone a mentorship service set",
                    es="Se requiere tanto el plan como los servicios de mentoría adicionales para clonar un mentorship service set",
                ),
                slug="missing-clone-params",
                code=400,
            )

        plan = None
        if plan_to_clone:
            plan = Plan.objects.filter(id=plan_to_clone, owner__id=academy_id).first()
            if not plan:
                raise ValidationException(
                    translation(
                        lang,
                        en="Plan not found",
                        es="Plan no encontrado",
                    ),
                    slug="plan-not-found",
                    code=404,
                )

        services_to_add = None
        if mentorship_service_ids:
            ids = (
                [int(x.strip()) for x in mentorship_service_ids.split(",")]
                if isinstance(mentorship_service_ids, str)
                else mentorship_service_ids
            )
            services_to_add = MentorshipService.objects.filter(id__in=ids, academy__id=academy_id)
            if not services_to_add.exists() or services_to_add.count() != len(ids):
                raise ValidationException(
                    translation(
                        lang,
                        en=f"One or more mentorship services don't exist or don't belong to academy {academy_id}",
                        es=f"Uno o más servicios de mentoría no existen o no pertenecen a la academia {academy_id}",
                    ),
                    slug="mentorship-service-not-in-academy",
                    code=400,
                )

        serializer = MentorshipServiceSetSerializer(data=data)
        if serializer.is_valid():
            with transaction.atomic():
                mentorship_service_set = serializer.save()

                if plan:
                    if plan.mentorship_service_set and plan_to_clone:
                        mentorship_service_set.mentorship_services.set(
                            plan.mentorship_service_set.mentorship_services.all()
                        )
                    plan.mentorship_service_set = mentorship_service_set
                    plan.save()

                if services_to_add:
                    mentorship_service_set.mentorship_services.add(*services_to_add)

                return Response(GetMentorshipServiceSetSerializer(mentorship_service_set, many=False).data, status=201)

        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    @capable_of("crud_plan")
    def put(self, request, mentorship_service_set_id=None, mentorship_service_set_slug=None, academy_id=None):
        """Add mentorship services to a MentorshipServiceSet."""
        lang = get_user_language(request)

        errors = []
        mentorship_service_set = MentorshipServiceSet.objects.filter(
            Q(id=mentorship_service_set_id) | Q(slug=mentorship_service_set_slug), academy__id=academy_id
        ).first()
        if not mentorship_service_set:
            errors.append(
                C(
                    translation(
                        lang,
                        en="MentorshipServiceSet not found",
                        es="MentorshipServiceSet no encontrado",
                        slug="not-found",
                    )
                )
            )

        # Build query for mentorship services
        service_ids = request.GET.get("id")
        service_slugs = request.GET.get("slug")

        query = Q()
        if service_ids:
            ids = [int(x.strip()) for x in service_ids.split(",")] if "," in service_ids else [int(service_ids)]
            query |= Q(id__in=ids)

        if service_slugs:
            slugs = (
                [x.strip().lower() for x in service_slugs.split(",")]
                if "," in service_slugs
                else [service_slugs.lower()]
            )
            query |= Q(slug__in=slugs)

        if not query:
            errors.append(
                C(
                    translation(
                        lang,
                        en="Missing id or slug parameter",
                        es="Falta el parámetro id o slug",
                        slug="missing-params",
                    )
                )
            )

        if errors:
            raise ValidationException(errors, code=400)

        # Filter mentorship services by academy
        items = MentorshipService.objects.filter(query, academy__id=academy_id)

        if not items.exists():
            errors.append(
                C(
                    translation(
                        lang,
                        en="MentorshipService not found",
                        es="Servicio de mentoría no encontrado",
                        slug="mentorship-service-not-found",
                    )
                )
            )

        if errors:
            raise ValidationException(errors, code=404)

        to_add = set()
        for item in items:
            if item not in mentorship_service_set.mentorship_services.all():
                to_add.add(item)

        if to_add:
            mentorship_service_set.mentorship_services.add(*to_add)

        return Response({"status": "ok"}, status=status.HTTP_201_CREATED if to_add else status.HTTP_200_OK)


class AcademyEventTypeSetView(APIView):
    """Manage EventTypeSets for an academy."""

    extensions = APIViewExtensions(sort="-id", paginate=True)

    @capable_of("crud_plan")
    def get(self, request, event_type_set_id=None, event_type_set_slug=None, academy_id=None):
        """Get all event type sets or a specific one."""
        handler = self.extensions(request)
        lang = get_user_language(request)

        if event_type_set_id or event_type_set_slug:
            # Get specific event type set
            event_type_set = EventTypeSet.objects.filter(
                Q(id=event_type_set_id) | Q(slug=event_type_set_slug), academy__id=academy_id
            ).first()
            if not event_type_set:
                raise ValidationException(
                    translation(
                        lang,
                        en="EventTypeSet not found",
                        es="EventTypeSet no encontrado",
                        slug="not-found",
                    ),
                    code=404,
                )

            serializer = GetEventTypeSetSerializer(event_type_set, many=False)
            return handler.response(serializer.data)

        # Get all event type sets
        items = EventTypeSet.objects.filter(academy__id=academy_id)
        items = handler.queryset(items)
        serializer = GetEventTypeSetSerializer(items, many=True)

        return handler.response(serializer.data)

    @capable_of("crud_plan")
    def post(self, request, academy_id=None):
        """
        Create a new EventTypeSet.

        slug: Slug for the event type set
        Optional parameters:
        - plan_to_clone: Clone event type set from a plan and add additional event types (requires event_type_ids)
        - event_type_ids: Event type IDs to add to the set
        """
        lang = get_user_language(request)

        data = request.data.copy()
        data["academy"] = academy_id

        event_type_ids = request.data.get("event_type_ids")

        # Parameter to clone an event type set of a plan with additional event types
        plan_to_clone = request.data.get("plan_to_clone")

        if plan_to_clone and not event_type_ids:
            raise ValidationException(
                translation(
                    lang,
                    en="Both plan and additional event types are required to clone an event type set",
                    es="Se requiere tanto el plan como los tipos de evento adicionales para clonar un event type set",
                ),
                slug="missing-clone-params",
                code=400,
            )

        plan = None
        if plan_to_clone:
            plan = Plan.objects.filter(id=plan_to_clone, owner__id=academy_id).first()
            if not plan:
                raise ValidationException(
                    translation(
                        lang,
                        en="Plan not found",
                        es="Plan no encontrado",
                    ),
                    slug="plan-not-found",
                    code=404,
                )

        event_types_to_add = None
        if event_type_ids:
            ids = (
                [int(x.strip()) for x in event_type_ids.split(",")]
                if isinstance(event_type_ids, str)
                else event_type_ids
            )
            # Allow event types the academy owns, or has access to (shared or via visibility)
            event_type_access_q = (
                Q(academy__id=academy_id)
                | Q(allow_shared_creation=True)
                | Q(visibility_settings__academy_id=academy_id)
            )
            event_types_to_add = EventType.objects.filter(id__in=ids).filter(event_type_access_q).distinct()
            if not event_types_to_add.exists() or event_types_to_add.count() != len(ids):
                raise ValidationException(
                    translation(
                        lang,
                        en="One or more event types don't exist or you don't have access to them",
                        es="Uno o más tipos de evento no existen o no tienes acceso a ellos",
                    ),
                    slug="event-type-not-in-academy",
                    code=400,
                )

        serializer = EventTypeSetSerializer(data=data)
        if serializer.is_valid():
            with transaction.atomic():
                event_type_set = serializer.save()

                if plan:
                    if plan.event_type_set and plan_to_clone:
                        event_type_set.event_types.set(plan.event_type_set.event_types.all())
                    plan.event_type_set = event_type_set
                    plan.save()

                if event_types_to_add:
                    event_type_set.event_types.add(*event_types_to_add)

                return Response(GetEventTypeSetSerializer(event_type_set, many=False).data, status=201)

        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    @capable_of("crud_plan")
    def put(self, request, event_type_set_id=None, event_type_set_slug=None, academy_id=None):
        """Add event types to an EventTypeSet."""
        lang = get_user_language(request)

        errors = []
        event_type_set = EventTypeSet.objects.filter(
            Q(id=event_type_set_id) | Q(slug=event_type_set_slug), academy__id=academy_id
        ).first()
        if not event_type_set:
            errors.append(
                C(translation(lang, en="EventTypeSet not found", es="EventTypeSet no encontrado", slug="not-found"))
            )

        # Build query for event types
        event_type_ids = request.GET.get("id")
        event_type_slugs = request.GET.get("slug")

        query = Q()
        if event_type_ids:
            ids = (
                [int(x.strip()) for x in event_type_ids.split(",")] if "," in event_type_ids else [int(event_type_ids)]
            )
            query |= Q(id__in=ids)

        if event_type_slugs:
            slugs = (
                [x.strip().lower() for x in event_type_slugs.split(",")]
                if "," in event_type_slugs
                else [event_type_slugs.lower()]
            )
            query |= Q(slug__in=slugs)

        if not query:
            errors.append(
                C(
                    translation(
                        lang,
                        en="Missing id or slug parameter",
                        es="Falta el parámetro id o slug",
                        slug="missing-params",
                    )
                )
            )

        if errors:
            raise ValidationException(errors, code=400)

        # Event types the academy has access to: owns, shared, or visible via visibility_settings
        event_type_access_q = (
            Q(academy__id=academy_id) | Q(allow_shared_creation=True) | Q(visibility_settings__academy_id=academy_id)
        )
        items = EventType.objects.filter(query).filter(event_type_access_q).distinct()

        if not items.exists():
            errors.append(
                C(
                    translation(
                        lang, en="EventType not found", es="Tipo de evento no encontrado", slug="event-type-not-found"
                    )
                )
            )

        if errors:
            raise ValidationException(errors, code=404)

        to_add = set()
        for item in items:
            if item not in event_type_set.event_types.all():
                to_add.add(item)

        if to_add:
            event_type_set.event_types.add(*to_add)

        return Response({"status": "ok"}, status=status.HTTP_201_CREATED if to_add else status.HTTP_200_OK)


class ServiceView(APIView):
    permission_classes = [AllowAny]
    extensions = APIViewExtensions(sort="-id", paginate=True)

    def get(self, request, service_slug=None):
        handler = self.extensions(request)

        lang = get_user_language(request)

        # Check if user has read_service capability to view private services
        can_view_private = False
        if request.user and request.user.is_authenticated:
            academy_id = request.GET.get("academy")
            if academy_id and str(academy_id).isdigit():
                from breathecode.authenticate.models import ProfileAcademy

                capable = ProfileAcademy.objects.filter(
                    user=request.user.id, academy__id=int(academy_id), role__capabilities__slug="read_service"
                )
                can_view_private = capable.exists()

        if service_slug:
            # Filter by private status if user doesn't have capability
            if can_view_private:
                item = Service.objects.filter(slug=service_slug).first()
            else:
                item = Service.objects.filter(slug=service_slug, private=False).first()

            if not item:
                raise ValidationException(
                    translation(lang, en="Service not found", es="No existe el Servicio", slug="not-found"), code=404
                )

            serializer = GetServiceSerializer(
                item, many=False, context={"academy_id": request.GET.get("academy")}, select=request.GET.get("select")
            )
            return handler.response(serializer.data)

        # Filter services based on capability
        if can_view_private:
            items = Service.objects.filter()
        else:
            items = Service.objects.filter(private=False)

        # Add optional academy owner filter
        if academy_id := request.GET.get("academy"):
            if str(academy_id).isdigit():
                items = items.filter(Q(owner__id=int(academy_id)) | Q(owner=None))

        if group := request.GET.get("group"):
            items = items.filter(groups__name=group)

        if cohort_slug := request.GET.get("cohort_slug"):
            items = items.filter(cohorts__slug=cohort_slug)

        if mentorship_service_slug := request.GET.get("mentorship_service_slug"):
            items = items.filter(mentorship_services__slug=mentorship_service_slug)

        # Add "like" search filter for slug or title
        if like := request.GET.get("like"):
            items = items.filter(Q(slug__icontains=like) | Q(title__icontains=like))

        items = handler.queryset(items)
        serializer = GetServiceSerializer(
            items, many=True, context={"academy_id": request.GET.get("academy")}, select=request.GET.get("select")
        )

        return handler.response(serializer.data)


class ModelServiceView(APIView):
    extensions = APIViewExtensions(sort="-id", paginate=True)

    @capable_of("read_invite")
    def get(self, request, academy_id=None):
        """
        Get all model services that are suggested to all academies at setup time.
        This endpoint requires the read_invite capability in any academy.
        The academy_id can be provided via URL, header, or query param, but any academy where
        the user has the read_invite capability will work.
        """
        handler = self.extensions(request)
        # lang = get_user_language(request)

        # Get all services marked as model services
        # Model services ignore the private field - they are always visible
        items = Service.objects.filter(is_model_service=True)

        # Add optional academy owner filter
        # Use academy_id from decorator, or fall back to query param
        filter_academy_id = request.GET.get("academy", False)
        if filter_academy_id and str(filter_academy_id).isdigit():
            items = items.filter(Q(owner__id=int(filter_academy_id)) | Q(owner=None))

        # Add "like" search filter for slug or title
        if like := request.GET.get("like"):
            items = items.filter(Q(slug__icontains=like) | Q(title__icontains=like))

        items = handler.queryset(items)
        serializer = GetServiceSerializer(
            items,
            many=True,
            context={"academy_id": academy_id or request.GET.get("academy")},
            select=request.GET.get("select"),
        )

        return handler.response(serializer.data)


class AcademyServiceView(APIView):
    extensions = APIViewExtensions(sort="-id", paginate=True)

    @capable_of("read_service")
    def get(self, request, service_slug=None, academy_id=None):
        handler = self.extensions(request)
        lang = get_user_language(request)

        if service_slug:
            item = Service.objects.filter(
                Q(owner__id=academy_id) | Q(owner=None) | Q(private=False), slug=service_slug
            ).first()

            if not item:
                raise ValidationException(
                    translation(lang, en="Service not found", es="No existe el Servicio", slug="not-found"), code=404
                )

            serializer = GetServiceSerializer(
                item, many=False, context={"academy_id": academy_id}, select=request.GET.get("select")
            )
            return handler.response(serializer.data)

        items = Service.objects.filter(Q(owner__id=academy_id) | Q(owner=None) | Q(private=False))

        if group := request.GET.get("group"):
            items = items.filter(groups__name=group)

        if cohort_slug := request.GET.get("cohort_slug"):
            items = items.filter(cohorts__slug=cohort_slug)

        if mentorship_service_slug := request.GET.get("mentorship_service_slug"):
            items = items.filter(mentorship_services__slug=mentorship_service_slug)

        # Add "like" search filter for slug or title
        if like := request.GET.get("like"):
            items = items.filter(Q(slug__icontains=like) | Q(title__icontains=like))

        items = handler.queryset(items)
        serializer = GetServiceSerializer(
            items, many=True, context={"academy_id": academy_id}, select=request.GET.get("select")
        )

        return handler.response(serializer.data)

    @capable_of("crud_service")
    def post(self, request, academy_id=None):
        data = request.data
        if not "owner" in data or data["owner"] is not None:
            data["owner"] = academy_id

        serializer = ServiceSerializer(data=request.data)
        if serializer.is_valid():
            serializer.save()
            return Response(serializer.data, status=status.HTTP_201_CREATED)

        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    @capable_of("crud_service")
    def put(self, request, service_slug=None, academy_id=None):
        service = Service.objects.filter(Q(owner__id=academy_id) | Q(owner=None), slug=service_slug).first()
        lang = get_user_language(request)

        if not service:
            raise ValidationException(
                translation(lang, en="Service not found", es="No existe el Servicio", slug="not-found"), code=404
            )

        data = request.data
        if not "owner" in data or data["owner"] is not None:
            data["owner"] = academy_id

        serializer = ServiceSerializer(service, data=data)
        if serializer.is_valid():
            serializer.save()
            return Response(serializer.data)

        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class AcademyAcademyServiceView(APIView):
    extensions = APIViewExtensions(sort="-id", paginate=True)

    @capable_of("read_academyservice")
    def get(self, request, academy_id=None, service_slug=None):
        handler = self.extensions(request)
        lang = get_user_language(request)
        country_code = request.GET.get("country_code")
        query = handler.lookup.build(
            lang,
            strings={
                "exact": [
                    "currency__code",
                ],
            },
        )

        if service_slug is not None:
            item = AcademyService.objects.filter(query, academy__id=academy_id, service__slug=service_slug).first()
            if item is None:
                raise ValidationException(
                    translation(
                        lang,
                        en="There is no Academy Service with that service slug for the specified currency",
                        es="No existe ningún Academy Service con ese slug de Service para la moneda especificada",
                        slug="academy-service-not-found-for-currency",
                    ),
                    code=404,
                )

            serializer = GetAcademyServiceSmallSerializer(item, context={"country_code": country_code})
            return handler.response(serializer.data)

        items = AcademyService.objects.filter(query, academy__id=academy_id)

        if mentorship_service_set := request.GET.get("mentorship_service_set"):
            items = items.filter(available_mentorship_service_sets__slug__exact=mentorship_service_set)

        if event_type_set := request.GET.get("event_type_set"):
            items = items.filter(available_event_type_sets__slug__exact=event_type_set)

        # Add "like" search filter for service slug or title
        if like := request.GET.get("like"):
            items = items.filter(Q(service__slug__icontains=like) | Q(service__title__icontains=like))

        items = handler.queryset(items)
        serializer = GetAcademyServiceSmallSerializer(items, many=True, context={"country_code": country_code})

        return handler.response(serializer.data)

    @capable_of("crud_academyservice")
    def post(self, request, academy_id=None):
        lang = get_user_language(request)
        data = request.data.copy()

        data["academy"] = academy_id

        # Convert currency code to ID
        currency_code = data.get("currency", "")
        if currency_code:
            currency = Currency.objects.filter(code__iexact=currency_code).first()
            if not currency:
                raise ValidationException(
                    translation(lang, en="Currency not found", es="Divisa no encontrada", slug="currency-not-found"),
                    code=400,
                )
            data["currency"] = currency.id
        else:
            raise ValidationException(
                translation(lang, en="Currency is required", es="Divisa es requerida", slug="currency-required"),
                code=400,
            )

        serializer = POSTAcademyServiceSerializer(data=data)
        if serializer.is_valid():
            serializer.save()
            return Response(serializer.data, status=status.HTTP_201_CREATED)

        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    @capable_of("crud_academyservice")
    def put(self, request, service_slug=None, academy_id=None):
        service = Service.objects.filter(slug=service_slug).first()
        lang = get_user_language(request)

        if not service:
            raise ValidationException(
                translation(lang, en="Service not found", es="No existe el Servicio", slug="service-not-found"),
                code=404,
            )

        academyservice = AcademyService.objects.filter(service=service.id, academy__id=academy_id).first()

        if not academyservice:
            raise ValidationException(
                translation(
                    lang,
                    en="Academy Service not found",
                    es="No existe el Academy Service",
                    slug="academyservice-not-found",
                ),
                code=404,
            )

        serializer = PUTAcademyServiceSerializer(academyservice, data=request.data)
        if serializer.is_valid():
            serializer.save()
            return Response(serializer.data)

        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class ServiceItemView(APIView):
    permission_classes = [AllowAny]
    extensions = APIViewExtensions(sort="-id", paginate=True)

    def get(self, request, service_slug=None):
        handler = self.extensions(request)
        lang = get_user_language(request)

        items = ServiceItem.objects.none()

        if plan := request.GET.get("plan"):
            args = {"id": int(plan)} if plan.isnumeric() else {"slug": plan}

            p = Plan.objects.filter(**args).first()
            if not p:
                raise ValidationException(
                    translation(lang, en="Plan not found", es="No existe el Plan", slug="not-found"), code=404
                )

            items |= p.service_items.all()
            items = items.distinct()

        else:
            items = ServiceItem.objects.filter()

        if service_slug:
            items = items.filter(service__slug=service_slug)

        if unit_type := request.GET.get("unit_type"):
            items = items.filter(unit_type__in=unit_type.split(","))

        items = items.annotate(lang=Value(lang, output_field=CharField()))

        items = handler.queryset(items)
        serializer = GetServiceItemWithFeaturesSerializer(items, many=True)

        return handler.response(serializer.data)


class AcademyServiceItemView(APIView):
    """
    Academy endpoint to manage ServiceItems.
    GET: List and filter service items
    POST: Create new service items
    PUT: Update mutable fields (is_team_allowed, sort_priority) on an existing service item
    """

    extensions = APIViewExtensions(sort="-id", paginate=True)

    @capable_of("read_service")
    def get(self, request, academy_id=None):
        """
        List and filter ServiceItems for an academy.

        Query Parameters:
        - service: Filter by service ID or slug
        - is_renewable: Filter by renewable status (true/false)
        - is_team_allowed: Filter by team allowed status (true/false)
        - renew_at: Filter by renewal period number
        - renew_at_unit: Filter by renewal unit (DAY/WEEK/MONTH/YEAR)
        - how_many: Filter by quantity (use -1 for unlimited)
        - unit_type: Filter by unit type (UNIT/CREDIT/other)
        - how_many_gt: Filter items with how_many greater than value
        - how_many_lt: Filter items with how_many less than value
        """
        handler = self.extensions(request)
        lang = get_user_language(request)

        # Start with service items from services owned by the academy or global services
        items = ServiceItem.objects.filter(Q(service__owner__id=academy_id) | Q(service__owner=None))

        # Filter by service (ID or slug)
        if service := request.GET.get("service"):
            if service.isdigit():
                items = items.filter(service__id=int(service))
            else:
                items = items.filter(service__slug=service)

        # Filter by boolean fields
        if is_renewable := request.GET.get("is_renewable"):
            items = items.filter(is_renewable=is_renewable.lower() == "true")

        if is_team_allowed := request.GET.get("is_team_allowed"):
            items = items.filter(is_team_allowed=is_team_allowed.lower() == "true")

        # Filter by renewal parameters
        if renew_at := request.GET.get("renew_at"):
            if renew_at.isdigit():
                items = items.filter(renew_at=int(renew_at))

        if renew_at_unit := request.GET.get("renew_at_unit"):
            items = items.filter(renew_at_unit=renew_at_unit.upper())

        # Filter by how_many (quantity)
        if how_many := request.GET.get("how_many"):
            if how_many.lstrip("-").isdigit():
                items = items.filter(how_many=int(how_many))

        # Range filters for how_many
        if how_many_gt := request.GET.get("how_many_gt"):
            if how_many_gt.lstrip("-").isdigit():
                items = items.filter(how_many__gt=int(how_many_gt))

        if how_many_lt := request.GET.get("how_many_lt"):
            if how_many_lt.lstrip("-").isdigit():
                items = items.filter(how_many__lt=int(how_many_lt))

        # Filter by unit_type
        if unit_type := request.GET.get("unit_type"):
            items = items.filter(unit_type__in=unit_type.upper().split(","))

        # Add language annotation for serializer
        items = items.annotate(lang=Value(lang, output_field=CharField()))

        items = handler.queryset(items)
        serializer = GetServiceItemWithFeaturesSerializer(items, many=True)

        return handler.response(serializer.data)

    @capable_of("crud_service")
    def post(self, request, academy_id=None):
        """
        Create a new ServiceItem.

        Required fields:
        - service: Service ID
        - how_many: Number of units (-1 for unlimited, must be > 0)

        Optional fields:
        - unit_type: Default "UNIT"
        - sort_priority: Default 1
        - is_renewable: Default False
        - is_team_allowed: Default False (auto-set to True for SEAT type services)
        - renew_at: Default 1 (relevant only if is_renewable=True)
        - renew_at_unit: Default "MONTH" (relevant only if is_renewable=True)
        """
        lang = get_user_language(request)

        # Validate service exists
        service_id = request.data.get("service")
        if not service_id:
            raise ValidationException(
                translation(lang, en="service is required", es="service es requerido", slug="service-required"),
                code=400,
            )

        service = Service.objects.filter(id=service_id).first()
        if not service:
            raise ValidationException(
                translation(
                    lang,
                    en=f"Service with id {service_id} not found",
                    es=f"No se encontró el servicio con id {service_id}",
                    slug="service-not-found",
                ),
                code=404,
            )

        # Create ServiceItem
        serializer = ServiceItemSerializer(data=request.data)
        if serializer.is_valid():
            service_item = serializer.save()

            # Return with features if available
            service_item.lang = lang
            response_serializer = GetServiceItemWithFeaturesSerializer(service_item)
            return Response(response_serializer.data, status=status.HTTP_201_CREATED)

        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    @capable_of("crud_service")
    def put(self, request, service_item_id=None, academy_id=None):
        """
        Update mutable fields on an existing ServiceItem.

        Allowed fields:
        - is_team_allowed (boolean)
        - sort_priority (integer)

        At least one allowed field must be provided.

        Service items are shared catalog resources: any academy staff with crud_service
        can update by id, regardless of the linked service owner (same as linking items to plans).
        """
        lang = get_user_language(request)

        if service_item_id is None:
            raise ValidationException(
                translation(
                    lang,
                    en="Service item id is required",
                    es="El id del service item es requerido",
                    slug="service-item-id-required",
                ),
                code=400,
            )

        service_item = ServiceItem.objects.filter(id=service_item_id).select_related("service").first()

        if not service_item:
            raise ValidationException(
                translation(
                    lang,
                    en="Service item not found",
                    es="Service item no encontrado",
                    slug="service-item-not-found",
                ),
                code=404,
            )

        serializer = ServiceItemUpdateSerializer(service_item, data=request.data, partial=True)
        if serializer.is_valid():
            service_item = serializer.save()
            service_item.lang = lang
            response_serializer = GetServiceItemWithFeaturesSerializer(service_item)
            return Response(response_serializer.data, status=status.HTTP_200_OK)

        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class MeConsumableView(APIView):

    def get(self, request):
        items = Consumable.list(user=request.user, include_zero_balance=True)

        mentorship_services = MentorshipServiceSet.objects.none()
        mentorship_services = filter_consumables(request, items, mentorship_services, "mentorship_service_set")

        cohorts = CohortSet.objects.none()
        cohorts = filter_consumables(request, items, cohorts, "cohort_set")

        event_types = EventTypeSet.objects.none()
        event_types = filter_consumables(request, items, event_types, "event_type_set")

        balance = {
            "mentorship_service_sets": get_balance_by_resource(mentorship_services, "mentorship_service_set"),
            "cohort_sets": get_balance_by_resource(cohorts, "cohort_set"),
            "event_type_sets": get_balance_by_resource(event_types, "event_type_set"),
            "voids": filter_void_consumable_balance(request, items),
        }

        if request.GET.get("virtual") in ["true", "1", "y"]:
            actions.set_virtual_balance(balance, request.user)

        return Response(balance)


class AppConsumableView(MeConsumableView):
    permission_classes = [AllowAny]

    # created for mocking purposes
    def get_user(self, request: LinkedHttpRequest):
        return request.get_user()

    @scope(["read:consumable"])
    def get(self, request: LinkedHttpRequest, app: LinkedApp, token: LinkedToken):
        request.user = self.get_user(request)
        if request.user is None or request.user.is_anonymous:
            raise ValidationException("User not provided", code=400)

        return super().get(request)


class AcademyConsumableView(APIView):
    """
    Academy endpoint to view consumables for users in the academy.
    Filters by academy_id (from request header) and allows filtering by users and service slugs.
    """

    @capable_of("read_consumable")
    def get(self, request, academy_id=None):
        lang = get_user_language(request)
        utc_now = timezone.now()

        # Include how_many=0: user still holds the consumable during its valid period
        items = Consumable.objects.filter(
            Q(valid_until__gte=utc_now) | Q(valid_until=None),
            Q(subscription__academy_id=academy_id)
            | Q(plan_financing__academy_id=academy_id)
            | Q(standalone_invoice__bag__academy_id=academy_id),
        )

        # Filter by users if provided (comma-separated list of user IDs)
        if users := request.GET.get("users"):
            try:
                user_ids = [int(x.strip()) for x in users.split(",") if x.strip()]
                items = items.filter(user_id__in=user_ids)
            except ValueError:
                raise ValidationException(
                    translation(
                        lang,
                        en="users parameter must contain comma-separated integers",
                        es="El parámetro users debe contener enteros separados por comas",
                        slug="invalid-users-param",
                    ),
                    code=400,
                )

        # Filter by service slugs if provided (comma-separated list)
        if service_slugs := request.GET.get("service"):
            slugs = [s.strip() for s in service_slugs.split(",") if s.strip()]
            items = items.filter(service_item__service__slug__in=slugs)

        # Group by resource types
        mentorship_services = MentorshipServiceSet.objects.none()
        mentorship_services = filter_consumables(request, items, mentorship_services, "mentorship_service_set")

        cohorts = CohortSet.objects.none()
        cohorts = filter_consumables(request, items, cohorts, "cohort_set")

        event_types = EventTypeSet.objects.none()
        event_types = filter_consumables(request, items, event_types, "event_type_set")

        balance = {
            "mentorship_service_sets": get_balance_by_resource(mentorship_services, "mentorship_service_set"),
            "cohort_sets": get_balance_by_resource(cohorts, "cohort_set"),
            "event_type_sets": get_balance_by_resource(event_types, "event_type_set"),
            "voids": filter_void_consumable_balance(request, items),
        }

        return Response(balance)


class AcademyServiceStockStatusView(APIView):
    """
    Academy GET endpoint to debug service stock (scheduler) status for a user.
    Returns schedulers that should issue consumables, their health/diagnosis, and optional balance.
    """

    @capable_of("read_service_stock_status")
    def get(self, request, user_id, academy_id=None):
        lang = get_user_language(request)
        include_balance = request.GET.get("include_balance", "").lower() in ("true", "1", "y")
        data = actions.get_service_stock_status_for_user(
            user_id=user_id,
            academy_id=academy_id,
            include_balance=include_balance,
            request=request if include_balance else None,
        )
        if data is None:
            raise ValidationException(
                translation(
                    lang,
                    en="User not found or has no link to this academy",
                    es="Usuario no encontrado o no tiene vínculo con esta academia",
                    slug="user-not-found",
                ),
                code=404,
            )
        return Response(data)


class AcademyServiceStockRegenerateView(APIView):
    """
    Academy POST endpoint to regenerate service stock schedulers and consumables immediately.
    It supports one target per request: plan_financing_id or subscription_id.
    """

    @capable_of("crud_consumable")
    def post(self, request, academy_id=None):
        lang = get_user_language(request)

        plan_financing_id = request.data.get("plan_financing_id")
        subscription_id = request.data.get("subscription_id")
        seat_id = request.data.get("seat_id")

        def parse_int(value, field_name):
            if value is None:
                return None

            if isinstance(value, int):
                return value

            if isinstance(value, str) and value.isdigit():
                return int(value)

            raise ValidationException(
                translation(
                    lang,
                    en=f"{field_name} must be an integer",
                    es=f"{field_name} debe ser un entero",
                    slug=f"invalid-{field_name}",
                ),
                code=400,
            )

        plan_financing_id = parse_int(plan_financing_id, "plan_financing_id")
        subscription_id = parse_int(subscription_id, "subscription_id")
        seat_id = parse_int(seat_id, "seat_id")

        try:
            data = actions.regenerate_service_stock_for_target(
                academy_id=academy_id,
                plan_financing_id=plan_financing_id,
                subscription_id=subscription_id,
                seat_id=seat_id,
            )
        except ValidationException:
            raise
        except Exception as error:
            raise ValidationException(
                translation(
                    lang,
                    en=f"Could not regenerate service stock schedulers: {error}",
                    es=f"No se pudieron regenerar los service stock schedulers: {error}",
                    slug="service-stock-regeneration-failed",
                ),
                code=500,
            )

        return Response(data)


class AcademyServiceStockConsumableRegenerateView(APIView):
    """
    Academy POST endpoint to regenerate consumables for one service stock scheduler immediately.
    """

    @capable_of("crud_consumable")
    def post(self, request, academy_id=None):
        lang = get_user_language(request)
        service_stock_scheduler_id = request.data.get("service_stock_scheduler_id")

        if service_stock_scheduler_id is None:
            raise ValidationException(
                translation(
                    lang,
                    en="service_stock_scheduler_id is required",
                    es="service_stock_scheduler_id es requerido",
                    slug="missing-service-stock-scheduler-id",
                ),
                code=400,
            )

        if isinstance(service_stock_scheduler_id, int):
            scheduler_id = service_stock_scheduler_id
        elif isinstance(service_stock_scheduler_id, str) and service_stock_scheduler_id.isdigit():
            scheduler_id = int(service_stock_scheduler_id)
        else:
            raise ValidationException(
                translation(
                    lang,
                    en="service_stock_scheduler_id must be an integer",
                    es="service_stock_scheduler_id debe ser un entero",
                    slug="invalid-service-stock-scheduler-id",
                ),
                code=400,
            )

        try:
            data = actions.regenerate_consumable_for_service_stock_scheduler(
                academy_id=academy_id,
                service_stock_scheduler_id=scheduler_id,
            )
        except ValidationException:
            raise
        except Exception as error:
            raise ValidationException(
                translation(
                    lang,
                    en=f"Could not regenerate consumables for service stock scheduler: {error}",
                    es=f"No se pudieron regenerar los consumables para el service stock scheduler: {error}",
                    slug="service-stock-consumable-regeneration-failed",
                ),
                code=500,
            )

        response_status = status.HTTP_200_OK if data.get("status") == "success" else status.HTTP_409_CONFLICT
        return Response(data, status=response_status)


class AcademyPlanServiceStockSchedulersRegenerateView(APIView):
    """
      Academy POST (manage_service_stock_schedulers): for a given plan, enqueue service stock
      scheduler rebuild for every related subscription or plan financing in this academy with
      status ACTIVE or FULLY_PAID.

    Body:
      - services (required): non-empty list of service ids (int) or slugs (str) that belong to the plan.
    """

    @capable_of("manage_service_stock_schedulers")
    def post(self, request, academy_id=None, plan_id=None, plan_slug=None):
        lang = get_user_language(request)

        if plan_id is not None:
            lookup = Q(id=plan_id)
        elif plan_slug is not None:
            lookup = Q(slug=plan_slug)
        else:
            raise ValidationException(
                translation(
                    lang,
                    en="Plan id or slug is required",
                    es="Se requiere id o slug del plan",
                    slug="missing-plan-key",
                ),
                code=400,
            )

        plan = (
            Plan.objects.filter(lookup, Q(owner__id=academy_id) | Q(owner__isnull=True))
            .exclude(status="DELETED")
            .first()
        )
        if not plan:
            raise ValidationException(
                translation(lang, en="Plan not found", es="Plan no existe", slug="not-found"),
                code=404,
            )

        service_ids = actions.resolve_plan_regeneration_service_ids(
            plan_id=plan.id,
            services=request.data.get("services"),
            lang=lang,
        )
        data = actions.enqueue_service_stock_regeneration_for_plan(
            academy_id=academy_id,
            plan_id=plan.id,
            service_ids=service_ids,
        )
        return Response(data)


class MentorshipServiceSetView(APIView):
    permission_classes = [AllowAny]
    extensions = APIViewExtensions(sort="-id", paginate=True)

    def get(self, request, mentorship_service_set_id=None):
        handler = self.extensions(request)

        lang = get_user_language(request)

        if mentorship_service_set_id:
            item = MentorshipServiceSet.objects.filter(id=mentorship_service_set_id).first()
            if not item:
                raise ValidationException(
                    translation(
                        lang,
                        en="Mentorship Service Set not found",
                        es="No existe el Servicio de Mentoría",
                        slug="not-found",
                    ),
                    code=404,
                )

            serializer = GetMentorshipServiceSetSerializer(item, many=False)

            return handler.response(serializer.data)

        query = handler.lookup.build(
            lang,
            slugs=[
                "",
                "academy",
                "mentorship_services",
            ],
            overwrite={
                "mentorship_service": "mentorship_services",
            },
        )

        items = MentorshipServiceSet.objects.filter(query)

        items = handler.queryset(items)
        serializer = GetMentorshipServiceSetSmallSerializer(items, many=True)

        return handler.response(serializer.data)


class EventTypeSetView(APIView):
    permission_classes = [AllowAny]
    extensions = APIViewExtensions(sort="-id", paginate=True)

    def get(self, request, event_type_set_id=None):
        handler = self.extensions(request)

        lang = get_user_language(request)

        if event_type_set_id:
            item = EventTypeSet.objects.filter(id=event_type_set_id).first()
            if not item:
                raise ValidationException(
                    translation(
                        lang, en="Event type set not found", es="No existe el tipo de evento", slug="not-found"
                    ),
                    code=404,
                )
            serializer = GetEventTypeSetSerializer(item, many=False)

            return handler.response(serializer.data)

        query = handler.lookup.build(
            lang,
            strings={"exact": ["event_types__lang"]},
            slugs=[
                "",
                "academy",
                "event_types",
            ],
            overwrite={
                "event_type": "event_types",
                "lang": "event_types__lang",
            },
        )

        items = EventTypeSet.objects.filter(query)

        items = handler.queryset(items)
        serializer = GetEventTypeSetSmallSerializer(items, many=True)

        return Response(serializer.data)


# TODO: this view is not cachable yet.
class MeSubscriptionView(APIView):
    # this cannot support cache because the cache does not support associated two models to a response yet
    extensions = APIViewExtensions(sort="-id")

    def get_lookup(self, key, value):
        args = ()
        kwargs = {}
        slug_key = f"{key}__slug__in"
        pk_key = f"{key}__id__in"

        for v in value.split(","):
            if slug_key not in kwargs and not v.isnumeric():
                kwargs[slug_key] = []

            if pk_key not in kwargs and v.isnumeric():
                kwargs[pk_key] = []

            if v.isnumeric():
                kwargs[pk_key].append(int(v))

            else:
                kwargs[slug_key].append(v)

        if len(kwargs) > 1:
            args = (Q(**{slug_key: kwargs[slug_key]}) | Q(**{pk_key: kwargs[pk_key]}),)
            kwargs = {}

        return args, kwargs

    def get(self, request):
        handler = self.extensions(request)

        now = timezone.now()

        subscriptions = Subscription.objects.filter(
            Q(user=request.user)
            | Q(
                id__in=SubscriptionSeat.objects.filter(user=request.user, is_active=True).values_list(
                    "billing_team__subscription_id", flat=True
                )
            )
        )

        # NOTE: this is before feature/add-plan-duration branch, this will be outdated
        plan_financings = PlanFinancing.objects.filter(
            Q(user=request.user)
            | Q(
                id__in=PlanFinancingSeat.objects.filter(user=request.user, is_active=True).values_list(
                    "team__financing_id", flat=True
                )
            )
        )

        if subscription := request.GET.get("subscription"):
            subscriptions = subscriptions.filter(id=int(subscription))

        if plan_financing := request.GET.get("plan-financing"):
            plan_financings = plan_financings.filter(id=int(plan_financing))

        if subscription and not plan_financing:
            plan_financings = PlanFinancing.objects.none()

        if not subscription and plan_financing:
            subscriptions = Subscription.objects.none()

        if status := request.GET.get("status"):
            subscriptions = subscriptions.filter(status__in=status.split(","))
            plan_financings = plan_financings.filter(status__in=status.split(","))
        else:
            subscriptions = (
                subscriptions.exclude(status="DEPRECATED")
                .exclude(status="PAYMENT_ISSUE")
                .exclude(status="ERROR")
                .exclude(status="EXPIRED")
                .exclude(Q(status="CANCELLED") & (Q(next_payment_at__lt=now) | Q(valid_until__lt=now)))
            )
            plan_financings = (
                plan_financings.exclude(status="DEPRECATED")
                .exclude(status="PAYMENT_ISSUE")
                .exclude(status="ERROR")
                .exclude(status="EXPIRED")
                .exclude(Q(status="CANCELLED") & (Q(next_payment_at__lt=now) | Q(valid_until__lt=now)))
            )

        if invoice := request.GET.get("invoice"):
            ids = [int(x) for x in invoice.split(",") if x.isnumeric()]
            subscriptions = subscriptions.filter(invoices__id__in=ids)
            plan_financings = plan_financings.filter(invoices__id__in=ids)

        # Filter by academy (accepts id(s) or slug(s))
        if academy := request.GET.get("academy"):
            args, kwargs = self.get_lookup("academy", academy)
            subscriptions = subscriptions.filter(*args, **kwargs)
            plan_financings = plan_financings.filter(*args, **kwargs)

        if service := request.GET.get("service"):
            service_items_args, service_items_kwargs = self.get_lookup("service_items__service", service)
            plans_args, plans_kwargs = self.get_lookup("plans__service_items__service", service)

            if service_items_args:
                subscriptions = subscriptions.filter(Q(*service_items_args) | Q(*plans_args))
                plan_financings = plan_financings.filter(*plans_args)

            else:
                subscriptions = subscriptions.filter(Q(**plans_kwargs) | Q(**service_items_kwargs))
                plan_financings = plan_financings.filter(**plans_kwargs)

        if plan := request.GET.get("plan"):
            args, kwargs = self.get_lookup("plans", plan)
            subscriptions = subscriptions.filter(*args, **kwargs)
            plan_financings = plan_financings.filter(*args, **kwargs)

        if selected_cohort_set := (request.GET.get("cohort-set-selected") or request.GET.get("cohort-set-selected")):
            args, kwargs = self.get_lookup("selected_cohort_set", selected_cohort_set)
            subscriptions = subscriptions.filter(*args, **kwargs)
            plan_financings = plan_financings.filter(*args, **kwargs)

        if selected_mentorship_service_set := (
            request.GET.get("mentorship-service-set-selected") or request.GET.get("selected-mentorship-service-set")
        ):
            args, kwargs = self.get_lookup("selected_mentorship_service_set", selected_mentorship_service_set)
            subscriptions = subscriptions.filter(*args, **kwargs)
            plan_financings = plan_financings.filter(*args, **kwargs)

        if selected_event_type_set := (
            request.GET.get("event-type-set-selected") or request.GET.get("selected-event-type-set")
        ):
            args, kwargs = self.get_lookup("selected_event_type_set", selected_event_type_set)
            subscriptions = subscriptions.filter(*args, **kwargs)
            plan_financings = plan_financings.filter(*args, **kwargs)

        only_valid = request.GET.get("only_valid")
        if only_valid == True or only_valid == "true":
            subscriptions = subscriptions.filter(Q(valid_until__gte=now) | Q(valid_until=None))
            plan_financings = plan_financings.filter(valid_until__gte=now)

        subscriptions = handler.queryset(subscriptions.distinct())
        include_billing = request.GET.get("include_billing", "").lower() in ("1", "true", "yes")
        subscription_serializer = GetSubscriptionSerializer(
            subscriptions,
            many=True,
            include_billing=include_billing,
        )

        plan_financings = handler.queryset(plan_financings.distinct())
        plan_financing_serializer = GetPlanFinancingSerializer(
            plan_financings,
            many=True,
            include_billing=include_billing,
        )

        return handler.response(
            {
                "subscriptions": subscription_serializer.data,
                "plan_financings": plan_financing_serializer.data,
            }
        )


class MeSubscriptionChargeView(APIView):
    extensions = APIViewExtensions(sort="-id", paginate=True)

    def put(self, request, subscription_id):
        utc_now = timezone.now()

        if not (subscription := Subscription.objects.filter(id=subscription_id, user=request.user).first()):
            raise ValidationException(
                translation(
                    request.user.language, en="Subscription not found", es="No existe la suscripción", slug="not-found"
                ),
                code=404,
            )

        if subscription.status != "PAYMENT_ISSUE" and subscription.status == "ERROR":
            raise ValidationException(
                translation(
                    request.user.language,
                    en="Nothing to charge too",
                    es="No hay nada que cobrar",
                    slug="nothing-to-charge",
                ),
                code=400,
            )

        if subscription.next_payment_at - timedelta(days=1) > utc_now:
            raise ValidationException(
                translation(
                    request.user.language,
                    en="The subscription time is not over",
                    es="El tiempo de la suscripción no ha terminado",
                    slug="time-not-over",
                ),
                code=400,
            )

        tasks.charge_subscription.delay(subscription_id)

        return Response({"status": "loading"}, status=status.HTTP_202_ACCEPTED)


class MeSubscriptionCancelView(APIView):
    extensions = APIViewExtensions(sort="-id", paginate=True)

    def put(self, request, subscription_id):
        lang = get_user_language(request)

        if not (subscription := Subscription.objects.filter(id=subscription_id, user=request.user).first()):
            raise ValidationException(
                translation(lang, en="Subscription not found", es="No existe la suscripción", slug="not-found"),
                code=404,
            )

        if subscription.status == "CANCELLED":
            raise ValidationException(
                translation(
                    lang,
                    en="Subscription already cancelled",
                    es="La suscripción ya está cancelada",
                    slug="already-cancelled",
                ),
                code=400,
            )

        if subscription.status == "DEPRECATED":
            raise ValidationException(
                translation(
                    lang,
                    en="This subscription is deprecated, so is already cancelled",
                    es="Esta suscripción está obsoleta, por lo que ya está cancelada",
                    slug="deprecated",
                ),
                code=400,
            )

        subscription.status = "CANCELLED"
        subscription.save()

        serializer = GetSubscriptionSerializer(subscription)

        return Response(serializer.data, status=status.HTTP_200_OK)


class MeSubscriptionReactivateView(APIView):
    extensions = APIViewExtensions(sort="-id", paginate=True)

    def put(self, request, subscription_id):
        lang = get_user_language(request)
        utc_now = timezone.now()

        if not (subscription := Subscription.objects.filter(id=subscription_id, user=request.user).first()):
            raise ValidationException(
                translation(lang, en="Subscription not found", es="No existe la suscripción", slug="not-found"),
                code=404,
            )

        if subscription.status == "ACTIVE":
            raise ValidationException(
                translation(
                    lang,
                    en="Subscription already active",
                    es="La suscripción ya está activa",
                    slug="already-active",
                ),
                code=400,
            )

        # Check if subscription can still be reactivated based on dates
        if subscription.next_payment_at and subscription.next_payment_at < utc_now:
            raise ValidationException(
                translation(
                    lang,
                    en=f"The reactivation period was until {subscription.next_payment_at.strftime('%Y-%m-%d %H:%M:%S')}, then user should buy a new subscription",
                    es=f"El período de reactivación fue hasta {subscription.next_payment_at.strftime('%Y-%m-%d %H:%M:%S')}, entonces el usuario debe comprar una nueva suscripción",
                    slug="reactivation-period-expired",
                ),
                code=400,
            )

        if subscription.valid_until and subscription.valid_until < utc_now:
            raise ValidationException(
                translation(
                    lang,
                    en=f"The reactivation period was until {subscription.valid_until.strftime('%Y-%m-%d %H:%M:%S')}, then user should buy a new subscription",
                    es=f"El período de reactivación fue hasta {subscription.valid_until.strftime('%Y-%m-%d %H:%M:%S')}, entonces el usuario debe comprar una nueva suscripción",
                    slug="reactivation-period-expired",
                ),
                code=400,
            )

        subscription.status = "ACTIVE"
        subscription.save()

        serializer = GetSubscriptionSerializer(subscription)

        return Response(serializer.data, status=status.HTTP_200_OK)


class MePlanFinancingChargeView(APIView):
    extensions = APIViewExtensions(sort="-id", paginate=True)

    def put(self, request, plan_financing_id):
        utc_now = timezone.now()

        if not (subscription := PlanFinancing.objects.filter(id=plan_financing_id, user=request.user).first()):
            raise ValidationException(
                translation(
                    request.user.language, en="Subscription not found", es="No existe la suscripción", slug="not-found"
                ),
                code=404,
            )

        if subscription.status != "PAYMENT_ISSUE" and subscription.status == "ERROR":
            raise ValidationException(
                translation(
                    request.user.language,
                    en="Nothing to charge too",
                    es="No hay nada que cobrar",
                    slug="nothing-to-charge",
                ),
                code=400,
            )

        if subscription.next_payment_at - timedelta(days=1) > utc_now:
            raise ValidationException(
                translation(
                    request.user.language,
                    en="Your current installment is not due yet",
                    es="Tu cuota actual no está vencida",
                    slug="installment-is-not-due",
                ),
                code=400,
            )

        tasks.charge_plan_financing.delay(plan_financing_id)

        return Response({"status": "loading"}, status=status.HTTP_202_ACCEPTED)


class AcademySubscriptionView(APIView):

    extensions = APIViewExtensions(sort="-id", paginate=True, cache=SubscriptionCache, cache_per_user=True)

    @capable_of("read_subscription")
    def get(self, request, subscription_id=None, academy_id=None):
        handler = self.extensions(request)
        lang = get_user_language(request)

        # Bypass cache when date range params are present (ad-hoc range queries)
        has_date_range = "date_start" in request.GET or "date_end" in request.GET
        if not has_date_range:
            cache = handler.cache.get()
            if cache is not None:
                return cache

        now = timezone.now()

        if subscription_id:
            item = (
                Subscription.objects.filter(
                    Q(valid_until__gte=now) | Q(valid_until=None),
                    id=subscription_id,
                    academy_id=academy_id,
                )
                .exclude(status="DEPRECATED")
                .exclude(status="PAYMENT_ISSUE")
                .exclude(status="ERROR")
                .exclude(status="EXPIRED")
                .exclude(Q(status="CANCELLED") & (Q(next_payment_at__lt=now) | Q(valid_until__lt=now)))
                .select_related("subscriptionbillingteam")
                .prefetch_related("subscriptionbillingteam__seats")
                .first()
            )

            if not item:
                raise ValidationException(
                    translation(lang, en="Subscription not found", es="No existe el suscripción", slug="not-found"),
                    code=404,
                )

            serializer = GetSubscriptionSerializer(item, many=False)
            return handler.response(serializer.data)

        items = Subscription.objects.filter(Q(valid_until__gte=now) | Q(valid_until=None), academy_id=academy_id)

        if status := request.GET.get("status"):
            items = items.filter(status__in=status.split(","))
        else:
            items = (
                items.exclude(status="DEPRECATED")
                .exclude(status="PAYMENT_ISSUE")
                .exclude(status="ERROR")
                .exclude(status="EXPIRED")
                .exclude(Q(status="CANCELLED") & (Q(next_payment_at__lt=now) | Q(valid_until__lt=now)))
            )

        if invoice_param := request.GET.get("invoice"):
            values = invoice_param.split(",")
            # Check if all values are numeric (IDs) or strings (slugs)
            if all(v.strip().isdigit() for v in values):
                items = items.filter(invoices__id__in=[int(v) for v in values])
            else:
                items = items.filter(invoices__slug__in=values)

        if service_param := request.GET.get("service"):
            values = service_param.split(",")
            # Check if all values are numeric (IDs) or strings (slugs)
            if all(v.strip().isdigit() for v in values):
                items = items.filter(services__id__in=[int(v) for v in values])
            else:
                items = items.filter(services__slug__in=values)

        if plan_param := request.GET.get("plan"):
            values = plan_param.split(",")
            # Check if all values are numeric (IDs) or strings (slugs)
            if all(v.strip().isdigit() for v in values):
                items = items.filter(plans__id__in=[int(v) for v in values])
            else:
                items = items.filter(plans__slug__in=values)

        if user_id := request.GET.get("users"):
            items = items.filter(user__id=int(user_id))

        date_start, date_end = parse_date_range_from_request(request, lang)
        if date_start is not None:
            items = items.filter(paid_at__gte=date_start)
        if date_end is not None:
            items = items.filter(paid_at__lte=date_end)

        # Optimize query to include billing team for seat information
        items = items.select_related("subscriptionbillingteam").prefetch_related("subscriptionbillingteam__seats")

        items = handler.queryset(items)

        serializer = GetAbstractIOweYouSmallSerializer(items, many=True)

        return handler.response(serializer.data)

    @capable_of("crud_subscription")
    def put(self, request, subscription_id, academy_id=None):
        lang = get_user_language(request)

        if not (
            subscription := Subscription.objects.filter(id=subscription_id, academy_id=academy_id).first()
        ):
            raise ValidationException(
                translation(lang, en="Subscription not found", es="No existe la suscripción", slug="not-found"),
                code=404,
            )

        def update_subscription(subscription, data):
            valid_statuses = [choice[0] for choice in Subscription._meta.get_field("status").choices]
            allowed_fields = ["status", "valid_until", "plan"]

            for field, value in data.items():
                if field == "status" and value not in valid_statuses:
                    raise ValidationException(
                        translation(
                            lang,
                            en=f"{field}: '{value}' is not a valid choice.",
                            es=f"{field}: '{value}' no es una opción válida.",
                            slug="invalid-choice",
                        ),
                        code=400,
                    )
                if field in allowed_fields:
                    setattr(subscription, field, value)

        if isinstance(request.data, list):
            for data in request.data:
                update_subscription(subscription, data)
        else:
            update_subscription(subscription, request.data)

        subscription.save()

        return Response({"detail": "Subscription updated successfully"}, status=status.HTTP_200_OK)


class AcademyPlanFinancingView(APIView):

    extensions = APIViewExtensions(sort="-id", paginate=True, cache=PlanFinancingCache, cache_per_user=True)

    @capable_of("read_subscription")
    def get(self, request, financing_id=None, academy_id=None):
        handler = self.extensions(request)
        lang = get_user_language(request)

        # Bypass cache when date range params are present (ad-hoc range queries)
        has_date_range = "date_start" in request.GET or "date_end" in request.GET
        if not has_date_range:
            cache = handler.cache.get()
            if cache is not None:
                logger.info(f"AcademyPlanFinancingView: Returning cached data for user {request.user.id}")
                return cache

        now = timezone.now()

        if financing_id:
            item = (
                PlanFinancing.objects.filter(id=financing_id, academy_id=academy_id)
                .annotate(fulfilled_invoices_count=Count("invoices", filter=Q(invoices__status="FULFILLED")))
                .filter(
                    Q(valid_until__gte=now)
                    | Q(fulfilled_invoices_count__gte=F("how_many_installments"))
                    | Q(installments_paid__gte=F("how_many_installments"))
                    | Q(status=PlanFinancing.Status.FULLY_PAID)
                )
                .first()
            )

            if not item:
                raise ValidationException(
                    translation(
                        lang, en="Plan financing not found", es="No existe el plan de financiamiento", slug="not-found"
                    ),
                    code=404,
                )

            serializer = GetPlanFinancingSerializer(item, many=False)
            return handler.response(serializer.data)

        # Optimize query with select_related and prefetch_related
        items = (
            PlanFinancing.objects.select_related("user", "plan", "currency")
            .prefetch_related("invoices")
            .annotate(fulfilled_invoices_count=Count("invoices", filter=Q(invoices__status="FULFILLED")))
            .filter(
                Q(valid_until__gte=now) | Q(fulfilled_invoices_count__gte=F("how_many_installments")),
                academy_id=academy_id,
            )
        )

        if user_id := request.GET.get("users"):
            items = items.filter(user__id=int(user_id))

        if invoice_param := request.GET.get("invoice"):
            values = invoice_param.split(",")
            # Check if all values are numeric (IDs) or strings (slugs)
            if all(v.strip().isdigit() for v in values):
                items = items.filter(invoices__id__in=[int(v) for v in values])
            else:
                items = items.filter(invoices__slug__in=values)

        if plan_param := request.GET.get("plan"):
            values = plan_param.split(",")
            # Check if all values are numeric (IDs) or strings (slugs)
            if all(v.strip().isdigit() for v in values):
                items = items.filter(plans__id__in=[int(v) for v in values])
            else:
                items = items.filter(plans__slug__in=values)

        date_start, date_end = parse_date_range_from_request(request, lang)
        if date_start is not None:
            items = items.filter(created_at__gte=date_start)
        if date_end is not None:
            items = items.filter(created_at__lte=date_end)

        # Apply pagination and sorting
        items = handler.queryset(items)

        serializer = GetAbstractIOweYouSmallSerializer(items, many=True)

        return handler.response(serializer.data)

    @capable_of("crud_subscription")
    def put(self, request, financing_id, academy_id=None):
        lang = get_user_language(request)

        if not financing_id:
            raise ValidationException(
                translation(lang, en="Missing financing_id", es="Falta el ID del financiamiento", slug="missing-id"),
                code=400,
            )

        financing = PlanFinancing.objects.filter(id=financing_id, academy_id=academy_id).first()

        if not financing:
            raise ValidationException(
                translation(
                    lang, en="Plan financing not found", es="No existe el plan de financiamiento", slug="not-found"
                ),
                code=404,
            )

        allowed_fields = [
            "next_payment_at",
            "valid_until",
            "plan_expires_at",
            "monthly_price",
            "how_many_installments",
            "status",
            "selected_cohort_set",
        ]

        def update_financing(financing, data):
            for field, value in data.items():
                if field in allowed_fields:
                    setattr(financing, field, value)

        if isinstance(request.data, list):
            for data in request.data:
                update_financing(financing, data)
        else:
            update_financing(financing, request.data)

        financing.save()

        return Response({"detail": "Plan financing updated successfully"}, status=status.HTTP_200_OK)


class AcademyConversionView(APIView):
    """List academy subscriptions and plan financings filtered by conversion_info fields."""

    extensions = APIViewExtensions(sort="-id", paginate=True)

    def _apply_has_conversion_keys(self, queryset, request, lang):
        """
        Require conversion_info to contain all listed keys (AND).

        Example: ?has=utm_referrer,utm_source
        """
        has_param = request.GET.get("has")
        if not has_param:
            return queryset

        keys = [key.strip() for key in has_param.split(",") if key.strip()]
        if not keys:
            return queryset

        invalid_keys = [key for key in keys if key not in CONVERSION_INFO_KEYS]
        if invalid_keys:
            raise ValidationException(
                translation(
                    lang,
                    en=f"Invalid conversion_info key(s) in has: {', '.join(invalid_keys)}",
                    es=f"Clave(s) inválida(s) de conversion_info en has: {', '.join(invalid_keys)}",
                    slug="conversion-info-has-invalid-key",
                ),
                code=400,
            )

        queryset = queryset.exclude(conversion_info=None).exclude(conversion_info={})
        return queryset.filter(conversion_info__has_keys=keys)

    def _apply_conversion_info_filters(self, queryset, request, lang):
        # `plan` is reserved for filtering the plans M2M (same as other academy endpoints).
        # `has` is reserved for requiring conversion_info keys to exist.
        reserved = {"sort", "limit", "offset", "page", "page_size", "plan", "has"}
        for key, value in request.GET.items():
            if key in reserved:
                continue
            if key not in CONVERSION_INFO_KEYS:
                continue
            if value in (None, ""):
                continue
            if key == "sale":
                raise ValidationException(
                    translation(
                        lang,
                        en="Filtering by sale is not supported; use a top-level conversion_info key",
                        es="Filtrar por sale no está soportado; usa una clave de primer nivel de conversion_info",
                        slug="conversion-info-sale-filter-unsupported",
                    ),
                    code=400,
                )
            queryset = queryset.filter(**{f"conversion_info__{key}": value})
        return queryset

    @capable_of("read_subscription")
    def get(self, request, academy_id=None):
        handler = self.extensions(request)
        lang = get_user_language(request)

        subscriptions = Subscription.objects.filter(academy_id=academy_id).prefetch_related("invoices", "plans")
        plan_financings = PlanFinancing.objects.filter(academy_id=academy_id).prefetch_related("invoices", "plans")

        subscriptions = self._apply_has_conversion_keys(subscriptions, request, lang)
        plan_financings = self._apply_has_conversion_keys(plan_financings, request, lang)

        subscriptions = self._apply_conversion_info_filters(subscriptions, request, lang)
        plan_financings = self._apply_conversion_info_filters(plan_financings, request, lang)

        if plan_param := request.GET.get("plan"):
            values = plan_param.split(",")
            if all(v.strip().isdigit() for v in values):
                plan_filter = {"plans__id__in": [int(v) for v in values]}
            else:
                plan_filter = {"plans__slug__in": values}
            subscriptions = subscriptions.filter(**plan_filter)
            plan_financings = plan_financings.filter(**plan_filter)

        subscriptions = handler.queryset(subscriptions.distinct())
        plan_financings = handler.queryset(plan_financings.distinct())

        return handler.response(
            {
                "subscriptions": GetConversionSubscriptionSerializer(subscriptions, many=True).data,
                "plan_financings": GetConversionPlanFinancingSerializer(plan_financings, many=True).data,
            }
        )


class AcademyPlanFinancingPaymentScheduleView(APIView):
    @capable_of("read_invoice")
    def get(self, request, financing_id, academy_id=None):
        lang = get_user_language(request)
        plan_financing = (
            PlanFinancing.objects.select_related("currency")
            .prefetch_related("invoices", "credit_entries", "plans")
            .filter(id=financing_id, academy_id=academy_id)
            .first()
        )
        if not plan_financing:
            raise ValidationException(
                translation(
                    lang,
                    en="Plan financing not found",
                    es="No existe el plan de financiamiento",
                    slug="not-found",
                ),
                code=404,
            )

        payload = actions.get_plan_financing_payment_schedule(plan_financing, lang=lang)
        return Response(payload, status=status.HTTP_200_OK)


class MeInvoiceView(APIView):
    extensions = APIViewExtensions(sort="-id", paginate=True)

    def get(self, request, invoice_id=None):
        handler = self.extensions(request)
        lang = get_user_language(request)

        if invoice_id:
            item = (
                Invoice.objects.select_related("proof", "proof__created_by", "payment_method")
                .filter(id=invoice_id, user=request.user)
                .first()
            )

            if not item:
                raise ValidationException(
                    translation(lang, en="Invoice not found", es="La factura no existe", slug="not-found"), code=404
                )

            serializer = GetInvoiceSerializer(item, many=False)
            return handler.response(serializer.data)

        items = Invoice.objects.filter(user=request.user)

        if status := request.GET.get("status"):
            items = items.filter(status__in=status.split(","))

        items = items.select_related("payment_method")
        items = handler.queryset(items)
        serializer = GetInvoiceSmallSerializer(items, many=True)

        return handler.response(serializer.data)


class UserCouponView(APIView):
    extensions = APIViewExtensions(sort="-id", paginate=True)

    def get(self, request):
        try:
            user = request.user
            lang = get_user_language(request)

            # Check if the user already has coupons as a seller
            seller = Seller.objects.filter(user=user).first()

            if not seller:
                # Create a new seller for this user
                seller = Seller(
                    name=f"{user.first_name}".strip() or f"User {user.id}",
                    user=user,
                    type=Seller.Partner.INDIVIDUAL,
                    is_active=True,
                )
                seller.save()

            # Get existing coupons for this seller
            coupons = Coupon.objects.filter(seller=seller)

            # If no coupons exist, create one
            if not coupons.exists():

                # Create a unique slug for the coupon
                slug = f"{Coupon.generate_coupon_key(prefix=f"referral")}-{user.id}"

                coupon = Coupon(
                    slug=slug,
                    discount_type=Coupon.Discount.PERCENT_OFF,
                    discount_value=0.1,  # 10% discount
                    referral_type=Coupon.Referral.PERCENTAGE,
                    referral_value=0.1,  # 10% commission
                    auto=False,
                    how_many_offers=-1,  # No limit
                    seller=seller,
                )
                coupon.save()
                # Note: Since we don't specify plans, all plans are available for this
                # coupon, so, for referrals, we control each plan with the bool "exclude_from_referral_program"

                # Reload the coupons
                coupons = Coupon.objects.filter(seller=seller)

            serializer = GetCouponWithPlansSerializer(coupons, many=True)
            return Response(serializer.data)
        except Exception as e:
            print(e)
            raise ValidationException(
                translation(
                    lang, en="Error getting coupons", es="Error al obtener los cupones", slug="error-getting-coupons"
                ),
                code=500,
            )


class MeUserCouponsView(APIView):
    """Get coupons available to the current user (including user-restricted coupons)."""

    extensions = APIViewExtensions(sort="-id", paginate=True)

    def get(self, request):
        """Get all coupons that the current user can use, with validity status."""
        handler = self.extensions(request)
        user = request.user
        utc_now = timezone.now()

        # Get coupons restricted to this user
        user_restricted_coupons = Coupon.objects.filter(
            Q(offered_at=None) | Q(offered_at__lte=utc_now),
            Q(expires_at=None) | Q(expires_at__gte=utc_now),
            allowed_user=user,
        ).exclude(how_many_offers=0)

        plan = request.GET.get("plan")
        if plan:
            plan = Plan.objects.get(slug=plan)
        else:
            # NO_REFERRAL coupons doesn't should have any plans because it works for all of them, so use any
            plan = Plan.objects.first()
        slugs = list(user_restricted_coupons.values_list("slug", flat=True))

        valid_coupons = get_available_coupons(plan=plan, coupons=slugs, user=user, only_sent_coupons=True)
        valid_coupon_ids = {coupon.id for coupon in valid_coupons}

        coupons = handler.queryset(user_restricted_coupons)
        # Mark each coupon as valid or invalid
        for coupon in coupons:
            coupon._is_valid = coupon.id in valid_coupon_ids
        # Convert to list to ensure evaluation
        coupons_list = list(coupons)
        serializer = GetCouponSerializer(coupons_list, many=True)

        # Add is_valid field to each coupon in the response
        for i, coupon_data in enumerate(serializer.data):
            coupon_data["is_valid"] = getattr(coupons_list[i], "_is_valid", False)

        return handler.response(serializer.data)

    def put(self, request, coupon_slug):
        """Activate automatic application of a user's coupon."""
        lang = get_user_language(request)
        user = request.user

        # Buscar el cupón del usuario
        coupon = Coupon.objects.filter(slug=coupon_slug, allowed_user=user).first()

        if not coupon:
            raise ValidationException(
                translation(
                    lang,
                    en=f"Coupon {coupon_slug} not found",
                    es=f"Cupón {coupon_slug} no encontrado",
                    slug="coupon-not-found",
                ),
                code=404,
            )
        coupon.auto = not coupon.auto
        coupon.save()

        return Response(
            {
                "coupon_slug": coupon.slug,
                "auto": coupon.auto,
            }
        )


class AcademyInvoiceView(APIView):
    extensions = APIViewExtensions(sort="-id", paginate=True)

    @capable_of("read_invoice")
    def get(self, request, invoice_id=None, academy_id=None):
        handler = self.extensions(request)
        lang = get_user_language(request)

        if invoice_id:
            item = (
                Invoice.objects.select_related("proof", "proof__created_by", "payment_method")
                .filter(id=invoice_id, academy__id=academy_id)
                .first()
            )

            if not item:
                raise ValidationException(
                    translation(lang, en="Invoice not found", es="La factura no existe", slug="not-found"), code=404
                )

            serializer = GetInvoiceSerializer(item, many=False)
            return handler.response(serializer.data)

        items = Invoice.objects.filter(academy__id=academy_id)

        if user_param := request.GET.get("user"):
            if user_param.isdigit():
                user = User.objects.filter(id=int(user_param)).first()
            else:
                user = User.objects.filter(email=user_param).first()
            if not user:
                raise ValidationException(
                    translation(
                        lang,
                        en="User not found",
                        es="Usuario no encontrado",
                        slug="user-not-found",
                    ),
                    code=404,
                )
            items = items.filter(user=user)

        if status := request.GET.get("status"):
            items = items.filter(status__in=status.split(","))

        date_start, date_end = parse_date_range_from_request(request, lang)
        if date_start is not None:
            items = items.filter(paid_at__gte=date_start)
        if date_end is not None:
            items = items.filter(paid_at__lte=date_end)

        items = items.select_related("payment_method")
        items = handler.queryset(items)
        serializer = GetInvoiceSmallSerializer(items, many=True)

        return handler.response(serializer.data)


class AcademyUserCreditLedgerView(APIView):
    extensions = APIViewExtensions(sort="-created_at", paginate=True)

    @capable_of("read_invoice")
    def get(self, request, user_id, academy_id=None):
        handler = self.extensions(request)
        lang = get_user_language(request)

        user = User.objects.filter(id=user_id).first()
        if not user:
            raise ValidationException(
                translation(lang, en="User not found", es="Usuario no encontrado", slug="user-not-found"),
                code=404,
            )

        items = CreditLedgerEntry.objects.select_related(
            "user",
            "plan_financing",
            "source_invoice",
            "subscription",
        ).prefetch_related("plan_financing__plans")
        items = items.filter(user_id=user_id)

        # Keep academy scope for academy endpoints.
        items = items.filter(
            Q(plan_financing__academy_id=academy_id)
            | Q(subscription__academy_id=academy_id)
            | Q(source_invoice__academy_id=academy_id)
        ).distinct()

        if scope := request.GET.get("scope"):
            items = items.filter(scope=scope)

        if financing_id := request.GET.get("plan_financing"):
            items = items.filter(plan_financing_id=financing_id)

        if invoice_id := request.GET.get("invoice"):
            items = items.filter(source_invoice_id=invoice_id)

        date_start, date_end = parse_date_range_from_request(request, lang)
        if date_start is not None:
            items = items.filter(created_at__gte=date_start)
        if date_end is not None:
            items = items.filter(created_at__lte=date_end)

        items = handler.queryset(items)
        serializer = GetUserCreditLedgerEntrySerializer(items, many=True)
        return handler.response(serializer.data)


def _parse_and_validate_refund_request(
    request, invoice: Invoice, lang: str
) -> tuple[float, dict[str, float], str, dict[str, Any] | None, str]:
    already_refunded = invoice.amount_refunded or 0
    available_to_refund = invoice.amount - already_refunded

    if already_refunded >= invoice.amount:
        raise ValidationException(
            translation(
                lang,
                en=f"Invoice has already been fully refunded. Total refunded: {already_refunded}, Invoice amount: {invoice.amount}",
                es=f"La factura ya ha sido completamente reembolsada. Total reembolsado: {already_refunded}, Monto de la factura: {invoice.amount}",
                slug="invoice-already-fully-refunded",
            ),
            code=400,
        )

    refund_amount = request.data.get("refund_amount")
    if refund_amount is None:
        raise ValidationException(
            translation(
                lang,
                en="refund_amount is required",
                es="refund_amount es requerido",
                slug="refund-amount-required",
            ),
            code=400,
        )

    try:
        refund_amount = float(refund_amount)
        if refund_amount <= 0:
            raise ValidationException(
                translation(
                    lang,
                    en="Refund amount must be greater than 0",
                    es="El monto del reembolso debe ser mayor que 0",
                    slug="invalid-refund-amount",
                ),
                code=400,
            )
        if refund_amount > available_to_refund:
            raise ValidationException(
                translation(
                    lang,
                    en=f"Refund amount ({refund_amount}) exceeds available amount to refund ({available_to_refund}). "
                    f"Already refunded: {already_refunded}, Invoice total: {invoice.amount}",
                    es=f"El monto del reembolso ({refund_amount}) excede el monto disponible para reembolsar ({available_to_refund}). "
                    f"Ya reembolsado: {already_refunded}, Total de la factura: {invoice.amount}",
                    slug="refund-amount-exceeds-available",
                ),
                code=400,
            )
    except ValueError:
        raise ValidationException(
            translation(
                lang,
                en="Invalid refund_amount. Must be a number.",
                es="refund_amount inválido. Debe ser un número.",
                slug="invalid-refund-amount",
            ),
            code=400,
        )

    reason = request.data.get("reason", "")

    items_to_refund = request.data.get("items_to_refund")
    if items_to_refund is None:
        raise ValidationException(
            translation(
                lang,
                en="items_to_refund is required. Must be an object mapping slugs to refund amounts (e.g., {'plan-slug': 100, 'service-slug': 50})",
                es="items_to_refund es requerido. Debe ser un objeto que mapee slugs a montos de reembolso (ej: {'plan-slug': 100, 'service-slug': 50})",
                slug="items-to-refund-required",
            ),
            code=400,
        )

    if not isinstance(items_to_refund, dict):
        raise ValidationException(
            translation(
                lang,
                en="items_to_refund must be an object mapping slugs to refund amounts (e.g., {'plan-slug': 100, 'service-slug': 50})",
                es="items_to_refund debe ser un objeto que mapee slugs a montos de reembolso (ej: {'plan-slug': 100, 'service-slug': 50})",
                slug="invalid-items-to-refund",
            ),
            code=400,
        )

    if len(items_to_refund) == 0:
        raise ValidationException(
            translation(
                lang,
                en="items_to_refund cannot be empty. Must contain at least one slug with its refund amount",
                es="items_to_refund no puede estar vacío. Debe contener al menos un slug con su monto de reembolso",
                slug="items-to-refund-empty",
            ),
            code=400,
        )

    for slug, amount in items_to_refund.items():
        try:
            amount_float = float(amount)
            if amount_float <= 0:
                raise ValidationException(
                    translation(
                        lang,
                        en=f"Refund amount for '{slug}' must be greater than 0, got {amount}",
                        es=f"El monto del reembolso para '{slug}' debe ser mayor que 0, se obtuvo {amount}",
                        slug="invalid-refund-amount-for-item",
                    ),
                    code=400,
                )
        except (ValueError, TypeError):
            raise ValidationException(
                translation(
                    lang,
                    en=f"Refund amount for '{slug}' must be a number, got {type(amount).__name__}",
                    es=f"El monto del reembolso para '{slug}' debe ser un número, se obtuvo {type(amount).__name__}",
                    slug="invalid-refund-amount-type",
                ),
                code=400,
            )

    total_items_refund = sum(float(amount) for amount in items_to_refund.values())
    if abs(refund_amount - total_items_refund) > 0.01:
        raise ValidationException(
            translation(
                lang,
                en=f"Refund amount ({refund_amount}) does not match the sum of items_to_refund amounts ({total_items_refund}). "
                f"Items to refund: {items_to_refund}",
                es=f"El monto del reembolso ({refund_amount}) no coincide con la suma de los montos de items_to_refund ({total_items_refund}). "
                f"Items a reembolsar: {items_to_refund}",
                slug="refund-amount-mismatch",
            ),
            code=400,
        )

    ensure_invoice_amount_breakdown(invoice, lang)

    refund_breakdown = None
    breakdown = invoice.amount_breakdown or {}
    if _invoice_breakdown_has_line_items(breakdown) and refund_amount is not None:
        refund_breakdown = calculate_refund_breakdown(invoice, refund_amount, items_to_refund, lang=lang)

    plan_entitlement_action = request.data.get("plan_entitlement_action", PLAN_ENTITLEMENT_ACTION_CANCEL_IMMEDIATELY)
    if plan_entitlement_action not in VALID_PLAN_ENTITLEMENT_ACTIONS:
        raise ValidationException(
            translation(
                lang,
                en=("plan_entitlement_action must be one of: cancel_immediately, " "cancel_at_period_end, keep"),
                es=("plan_entitlement_action debe ser uno de: cancel_immediately, " "cancel_at_period_end, keep"),
                slug="invalid-plan-entitlement-action",
            ),
            code=400,
        )

    return refund_amount, items_to_refund, reason, refund_breakdown, plan_entitlement_action


class AcademyInvoiceRecalculateBreakdownView(APIView):
    """
    Recalculate and persist amount_breakdown for an invoice using its bag.
    """

    @capable_of("issue_refund")
    def post(self, request, invoice_id, academy_id=None):
        lang = get_user_language(request)
        invoice = (
            Invoice.objects.select_related("bag", "currency", "academy")
            .filter(id=invoice_id, academy__id=academy_id)
            .first()
        )

        if not invoice:
            raise ValidationException(
                translation(lang, en="Invoice not found", es="La factura no existe", slug="not-found"), code=404
            )

        if not invoice.bag_id:
            raise ValidationException(
                translation(
                    lang,
                    en="Invoice does not have a bag associated",
                    es="La factura no tiene un bag asociado",
                    slug="invoice-has-no-bag",
                ),
                code=400,
            )

        bag = invoice.bag
        invoice.amount_breakdown = actions.calculate_invoice_breakdown(
            bag,
            invoice,
            lang,
            chosen_period=bag.chosen_period,
            how_many_installments=bag.how_many_installments,
        )
        invoice.save(update_fields=["amount_breakdown"])

        serializer = GetInvoiceSerializer(invoice, many=False)
        return Response(serializer.data, status=status.HTTP_200_OK)


class AcademyInvoiceRefundView(APIView):
    """
    Process a refund for an invoice.
    Creates a credit note and processes the refund through Stripe if applicable.
    """

    @capable_of("issue_refund")
    def post(self, request, invoice_id, academy_id=None):
        lang = get_user_language(request)
        invoice = Invoice.objects.filter(id=invoice_id, academy__id=academy_id).first()

        if not invoice:
            raise ValidationException(
                translation(lang, en="Invoice not found", es="La factura no existe", slug="not-found"), code=404
            )

        refund_amount, items_to_refund, reason, refund_breakdown, plan_entitlement_action = (
            _parse_and_validate_refund_request(request, invoice, lang)
        )

        credit_note = process_refund(
            invoice=invoice,
            amount=refund_amount,
            breakdown=refund_breakdown,
            items_to_refund=items_to_refund,
            reason=reason,
            country_code=invoice.bag.country_code if invoice.bag else None,
            lang=lang,
            plan_entitlement_action=plan_entitlement_action,
        )

        serializer = CreditNoteSerializer(credit_note, many=False)
        return Response(serializer.data, status=status.HTTP_201_CREATED)


class AcademyInvoiceRecordRefundView(APIView):
    """
    Record a refund that was issued outside this API without calling Stripe.
    """

    @capable_of("issue_refund")
    def post(self, request, invoice_id, academy_id=None):
        lang = get_user_language(request)
        invoice = Invoice.objects.filter(id=invoice_id, academy__id=academy_id).first()

        if not invoice:
            raise ValidationException(
                translation(lang, en="Invoice not found", es="La factura no existe", slug="not-found"), code=404
            )

        refund_amount, items_to_refund, reason, refund_breakdown, plan_entitlement_action = (
            _parse_and_validate_refund_request(request, invoice, lang)
        )

        external_reference = request.data.get("external_reference")
        if not isinstance(external_reference, str) or not external_reference.strip():
            raise ValidationException(
                translation(
                    lang,
                    en="external_reference is required and must be a non-empty string",
                    es="external_reference es requerido y debe ser un texto no vacío",
                    slug="external-reference-required",
                ),
                code=400,
            )

        stripe_refund_id = request.data.get("stripe_refund_id")
        if stripe_refund_id is not None:
            if not isinstance(stripe_refund_id, str):
                raise ValidationException(
                    translation(
                        lang,
                        en="stripe_refund_id must be a string",
                        es="stripe_refund_id debe ser un texto",
                        slug="invalid-stripe-refund-id",
                    ),
                    code=400,
                )
            if len(stripe_refund_id) > 32:
                raise ValidationException(
                    translation(
                        lang,
                        en="stripe_refund_id must be 32 characters or fewer",
                        es="stripe_refund_id debe tener 32 caracteres o menos",
                        slug="stripe-refund-id-too-long",
                    ),
                    code=400,
                )

        credit_note = process_refund_record_external(
            invoice=invoice,
            amount=refund_amount,
            breakdown=refund_breakdown,
            items_to_refund=items_to_refund,
            reason=reason,
            country_code=invoice.bag.country_code if invoice.bag else None,
            external_reference=external_reference.strip(),
            stripe_refund_id=stripe_refund_id,
            lang=lang,
            plan_entitlement_action=plan_entitlement_action,
        )

        serializer = CreditNoteSerializer(credit_note, many=False)
        return Response(serializer.data, status=status.HTTP_201_CREATED)


class AcademyCouponView(APIView):
    """Manage coupons for an academy."""

    extensions = APIViewExtensions(sort="-id", paginate=True)

    def _parse_include_referral(self, request) -> bool:
        return str(request.GET.get("include_referral", "")).lower() in ("true", "1", "yes")

    def _coupons_queryset(self, *, only_offered: bool = True, include_referral: bool = False):
        """
        Base coupon queryset for academy admin.

        - only_offered: currently offered (offered_at/expires_at/how_many_offers)
        - include_referral: when False, excludes referral coupons
        """
        items = Coupon.objects.all().prefetch_related("plans")
        if only_offered:
            items = items.filter(limit_coupon_choices())
        if not include_referral:
            items = items.filter(referral_type=Coupon.Referral.NO_REFERRAL)
        return items

    @capable_of("read_subscription")
    def get(self, request, coupon_slug=None, academy_id=None):
        handler = self.extensions(request)
        lang = get_user_language(request)
        _academy_id = int(academy_id) if academy_id is not None else None
        include_referral = self._parse_include_referral(request)

        # List: currently offered by default. Detail/edit: allow non-offered via path slug.
        # status=all on list returns coupons regardless of offer window / remaining uses.
        only_offered = True
        if coupon_slug or request.GET.get("status") == "all":
            only_offered = False

        items = self._coupons_queryset(only_offered=only_offered, include_referral=include_referral)

        # Optional: filter coupons associated with a plan (by slug)
        plan_filter = request.GET.get("plan")
        if plan_filter:
            plan = Plan.objects.filter(slug=plan_filter).first()
            if not plan and plan_filter.isdigit():
                plan = Plan.objects.filter(id=int(plan_filter)).first()

            if not plan:
                raise ValidationException(
                    translation(lang, en="Plan not found", es="Plan no encontrado", slug="plan-not-found"), code=404
                )

            if plan.owner_id is not None and _academy_id is not None and plan.owner_id != _academy_id:
                raise ValidationException(
                    translation(
                        lang,
                        en=f"Plan {plan_filter} does not belong to this academy",
                        es=f"El plan {plan_filter} no pertenece a esta academia",
                        slug="plan-not-belonging-to-academy",
                    ),
                    code=403,
                )

            items = items.filter(plans__id=plan.id).distinct()

        if coupon_slug:
            item = items.filter(slug=coupon_slug).first()
            if not item:
                raise ValidationException(
                    translation(lang, en="Coupon not found", es="Cupón no encontrado", slug="not-found"), code=404
                )

            serializer = GetAcademyCouponSerializer(item, many=False)
            return handler.response(serializer.data)

        if like := request.GET.get("like"):
            items = items.filter(slug__icontains=like)

        items = handler.queryset(items)
        serializer = GetAcademyCouponSerializer(items, many=True)

        return handler.response(serializer.data)

    @capable_of("read_subscription")
    def head(self, request, coupon_slug, academy_id=None):
        """
        Check if a coupon slug exists (checks globally, not just academy-specific).
        Returns 200 if exists, 404 if not.
        """
        lang = get_user_language(request)

        # Check globally (any academy, not filtered by academy_id)
        coupon_exists = Coupon.objects.filter(slug=coupon_slug).exists()

        if not coupon_exists:
            raise ValidationException(
                translation(lang, en="Coupon not found", es="Cupón no encontrado", slug="not-found"), code=404
            )

        return Response(status=status.HTTP_200_OK)

    @capable_of("crud_subscription")
    def post(self, request, academy_id=None):
        lang = get_user_language(request)
        data = request.data.copy()
        _academy_id = int(academy_id) if academy_id is not None else None

        # Validate plans if provided
        plans_data = data.get("plans", [])
        if plans_data:
            # Convert plan IDs/slugs to Plan objects and validate they belong to academy
            plan_objects = []
            for plan_identifier in plans_data:
                plan_kwargs = {}
                if isinstance(plan_identifier, int):
                    plan_kwargs["id"] = plan_identifier
                elif isinstance(plan_identifier, str):
                    if plan_identifier.isdigit():
                        plan_kwargs["id"] = int(plan_identifier)
                    else:
                        plan_kwargs["slug"] = plan_identifier
                else:
                    raise ValidationException(
                        translation(
                            lang,
                            en="Invalid plan identifier. Must be an ID or slug",
                            es="Identificador de plan inválido. Debe ser un ID o slug",
                            slug="invalid-plan-identifier",
                        ),
                        code=400,
                    )

                plan = Plan.objects.filter(**plan_kwargs).first()
                if not plan:
                    raise ValidationException(
                        translation(
                            lang,
                            en=f"Plan not found: {plan_identifier}",
                            es=f"Plan no encontrado: {plan_identifier}",
                            slug="plan-not-found",
                        ),
                        code=404,
                    )

                # Validate plan belongs to academy or is global
                if plan.owner_id is not None and _academy_id is not None and plan.owner_id != _academy_id:
                    raise ValidationException(
                        translation(
                            lang,
                            en=f"Plan {plan_identifier} does not belong to this academy",
                            es=f"El plan {plan_identifier} no pertenece a esta academia",
                            slug="plan-not-belonging-to-academy",
                        ),
                        code=403,
                    )

                plan_objects.append(plan)

            data["plans"] = [p.id for p in plan_objects]

        # Validate referral type rules
        referral_type = data.get("referral_type", Coupon.Referral.NO_REFERRAL)
        if referral_type != Coupon.Referral.NO_REFERRAL and plans_data:
            raise ValidationException(
                translation(
                    lang,
                    en="If referral_type is not NO_REFERRAL, plans must be empty",
                    es="Si referral_type no es NO_REFERRAL, plans debe estar vacío",
                    slug="invalid-referral-coupon-with-plans",
                ),
                code=400,
            )

        serializer = CouponSerializer(data=data)
        serializer.is_valid(raise_exception=True)

        # Create coupon (serializer handles ManyToMany relationships)
        coupon = serializer.save()

        response_serializer = GetAcademyCouponSerializer(coupon, many=False)
        return Response(response_serializer.data, status=status.HTTP_201_CREATED)

    @capable_of("crud_subscription")
    def put(self, request, coupon_slug=None, academy_id=None):
        lang = get_user_language(request)
        # Mutations can target non-offered coupons; referral coupons stay out of this admin view
        coupon = self._coupons_queryset(only_offered=False, include_referral=False).filter(slug=coupon_slug).first()

        if not coupon:
            raise ValidationException(
                translation(lang, en="Coupon not found", es="Cupón no encontrado", slug="not-found"), code=404
            )

        data = request.data.copy()

        # Validate plans if provided. PUT allows plans from any academy (or global)
        # so a coupon can be linked to plans that should accept it across academies.
        plans_data = data.get("plans")
        if plans_data is not None:
            plan_objects = []
            for plan_identifier in plans_data:
                plan_kwargs = {}
                if isinstance(plan_identifier, int):
                    plan_kwargs["id"] = plan_identifier
                elif isinstance(plan_identifier, str):
                    if plan_identifier.isdigit():
                        plan_kwargs["id"] = int(plan_identifier)
                    else:
                        plan_kwargs["slug"] = plan_identifier
                else:
                    raise ValidationException(
                        translation(
                            lang,
                            en="Invalid plan identifier. Must be an ID or slug",
                            es="Identificador de plan inválido. Debe ser un ID o slug",
                            slug="invalid-plan-identifier",
                        ),
                        code=400,
                    )

                plan = Plan.objects.filter(**plan_kwargs).first()
                if not plan:
                    raise ValidationException(
                        translation(
                            lang,
                            en=f"Plan not found: {plan_identifier}",
                            es=f"Plan no encontrado: {plan_identifier}",
                            slug="plan-not-found",
                        ),
                        code=404,
                    )

                plan_objects.append(plan)

            data["plans"] = [p.id for p in plan_objects]

        # Validate referral type rules
        referral_type = data.get("referral_type")
        if referral_type is None:
            referral_type = coupon.referral_type

        if referral_type != Coupon.Referral.NO_REFERRAL and plans_data and len(plans_data) > 0:
            raise ValidationException(
                translation(
                    lang,
                    en="If referral_type is not NO_REFERRAL, plans must be empty",
                    es="Si referral_type no es NO_REFERRAL, plans debe estar vacío",
                    slug="invalid-referral-coupon-with-plans",
                ),
                code=400,
            )

        serializer = CouponSerializer(coupon, data=data, partial=True)
        serializer.is_valid(raise_exception=True)
        # Serializer handles ManyToMany relationships
        serializer.save()

        # Refresh from DB to get updated relationships
        coupon.refresh_from_db()

        response_serializer = GetAcademyCouponSerializer(coupon, many=False)
        return Response(response_serializer.data, status=status.HTTP_200_OK)

    @capable_of("crud_subscription")
    def delete(self, request, coupon_slug=None, academy_id=None):
        lang = get_user_language(request)
        coupon = self._coupons_queryset(only_offered=False, include_referral=False).filter(slug=coupon_slug).first()

        if not coupon:
            raise ValidationException(
                translation(lang, en="Coupon not found", es="Cupón no encontrado", slug="not-found"), code=404
            )

        coupon.delete()

        return Response(status=status.HTTP_204_NO_CONTENT)


class CardView(APIView):
    extensions = APIViewExtensions(sort="-id", paginate=True)

    def post(self, request):
        lang = get_user_language(request)
        academy = get_academy_from_body(request.data, lang=lang, raise_exception=True)

        s = Stripe(academy=academy)
        s.set_language(lang)
        s.add_contact(request.user)

        token = request.data.get("token")
        card_number = request.data.get("card_number")
        exp_month = request.data.get("exp_month")
        exp_year = request.data.get("exp_year")
        cvc = request.data.get("cvc")

        if not ((card_number and exp_month and exp_year and cvc) or token):
            raise ValidationException(
                translation(
                    lang,
                    en="Missing card information",
                    es="Falta la información de la tarjeta",
                    slug="missing-card-information",
                ),
                code=404,
            )

        try:
            if not token:
                token = s.create_card_token(card_number, exp_month, exp_year, cvc)

            s.add_payment_method(request.user, token)

        except ValidationException as e:
            raise e

        except PaymentException as e:
            raise e

        except Exception as e:
            raise ValidationException(str(e), code=400)

        return Response({"status": "ok"})


class V2CardView(APIView):
    extensions = APIViewExtensions(sort="-id", paginate=True)

    def get(self, request):
        """
        Get payment method information for the authenticated user.

        Query Parameters:
            - academy_id (required): Academy to check payment method for.

        Returns:
            200: Payment method information
            {
                "has_payment_method": true,
                "card_last4": "4242",
                "card_brand": "Visa",
                "card_exp_month": 12,
                "card_exp_year": 2025
            }
        """
        lang = get_user_language(request)
        academy = get_academy_from_body(request.query_params.dict(), lang=lang, raise_exception=False)

        if not academy:
            raise ValidationException(
                translation(
                    lang,
                    en="An academy organization must be specified in order to retrieve payment information for the contact",
                    es="Se debe especificar una organización de academia para recuperar la información de pago del contacto",
                    slug="academy-required",
                ),
                code=400,
            )

        # Return info for specific academy
        s = Stripe(academy=academy)
        s.set_language(lang)
        info = s.get_payment_method_info(request.user)

        if info:
            return Response(info)
        return Response({"has_payment_method": False})

    def post(self, request):
        lang = get_user_language(request)
        academy = get_academy_from_body(request.data, lang=lang, raise_exception=False)

        s = Stripe(academy=academy)
        s.set_language(lang)

        token = request.data.get("token")

        if not token:
            raise ValidationException(
                translation(
                    lang,
                    en="Missing token",
                    es="Falta el token",
                    slug="missing-token",
                ),
                code=404,
            )

        if academy:
            s.add_contact(request.user)

        try:
            error, details = s.add_payment_method(request.user, token)

            if error:
                raise ValidationException(
                    translation(
                        lang,
                        en="Failed to update payment method",
                        es="Error al actualizar el método de pago",
                        slug="payment-method-update-failed",
                    ),
                    code=400,
                )

        except ValidationException as e:
            raise e
        except PaymentException as e:
            raise e
        except Exception as e:
            raise ValidationException(str(e), code=400)

        return Response({"status": "ok", "details": details})


class AcademyPublishableKeyView(APIView):
    """
    Endpoint to get the Stripe publishable key for a specific academy.
    This key is safe to expose publicly as it's designed for client-side use.
    Note: This endpoint is public (AllowAny) as it's needed for frontend payment initialization.
    """

    permission_classes = [AllowAny]

    def get(self, request):
        """
        Get Stripe publishable key for the specified academy.

        Query Parameters:
            - academy (required): ID of the academy

        OR Header:
            - Academy (required): ID of the academy

        Returns:
            200: Academy publishable key configuration
            {
                "academy_id": 1,
                "academy_name": "4Geeks.com",
                "academy_slug": "4geeks",
                "stripe_publishable_key": "pk_test_xxx...",
            }

            404: Academy or payment settings not found

        Example:
            GET /v1/payments/academy/publishable-key?academy=1
            GET /v1/payments/academy/publishable-key (with header Academy: 1)
        """
        lang = get_user_language(request)

        # Get academy_id from query parameter or header (same as capable_of decorator)
        academy_id = request.GET.get("academy")

        if not academy_id:
            raise ValidationException(
                translation(
                    lang,
                    en="Missing academy parameter expected in query string or 'Academy' header",
                    es="Falta el parámetro academy esperado en la query string o el header 'Academy'",
                    slug="missing-academy-id",
                ),
                code=400,
            )

        academy = Academy.objects.filter(id=academy_id).first()
        if not academy:
            raise ValidationException(
                translation(
                    lang,
                    en="Academy not found",
                    es="Academia no encontrada",
                    slug="academy-not-found",
                ),
                code=404,
            )

        # Get payment settings for this academy
        payment_settings = AcademyPaymentSettings.objects.filter(academy__id=academy_id).first()
        if not payment_settings:
            raise ValidationException(
                translation(
                    lang,
                    en="Payment settings not configured for this academy",
                    es="Configuración de pago no configurada para esta academia",
                    slug="payment-settings-not-found",
                ),
                code=404,
            )

        # Validate publishable key exists
        if not payment_settings.stripe_publishable_key:
            raise ValidationException(
                translation(
                    lang,
                    en="Stripe publishable key not configured for this academy",
                    es="Clave publicable de Stripe no configurada para esta academia",
                    slug="publishable-key-not-configured",
                ),
                code=404,
            )

        return Response(
            {
                "academy_id": academy.id,
                "academy_name": academy.name,
                "academy_slug": academy.slug,
                "stripe_publishable_key": payment_settings.stripe_publishable_key,
            }
        )


class ServiceBlocked(APIView):

    def get(self, request):
        user = request.user

        # mentorship_services = MentorshipService.objects.all()
        from breathecode.payments.flags import blocked_user_ids

        fields = ["from_academy", "from_cohort", "from_mentorship_service"]

        blocked_services = {
            "mentorship-service": {
                "from_everywhere": False,
                "from_academy": [],
                "from_cohort": [],
                "from_mentorship_service": [],
            }
        }

        blocked_services["mentorship-service"]["from_everywhere"] = (
            True if user.id in blocked_user_ids["mentorship-service"]["from_everywhere"] else False
        )

        for field in fields:
            blocked_ids = blocked_user_ids["mentorship-service"][field]
            blocked_services["mentorship-service"][field] = [slug for id_, slug in blocked_ids if id_ == user.id]

        return Response(blocked_services, status=status.HTTP_200_OK)


class ConsumeView(APIView):
    extensions = APIViewExtensions(sort="-id", paginate=True)

    def get(self, request, service_slug):
        handler = self.extensions(request)
        lang = get_user_language(request)

        if not (service := Service.objects.filter(slug=service_slug).first()):
            raise ValidationException(
                translation(lang, en="Service not found", es="Servicio no encontrado", slug="service-not-found"),
                code=404,
            )

        items = ConsumptionSession.objects.filter(consumable__service_item__service=service, user=request.user)

        if status := request.GET.get("status"):
            items = items.filter(status__in=status.split(","))

        items = handler.queryset(items)
        serializer = GetConsumptionSessionSerializer(items, many=True)

        return Response(serializer.data)

    def put(self, request, service_slug, hash=None):
        lang = get_user_language(request)

        force_create = hash is None

        if force_create is False:
            session = ConsumptionSession.get_session(request)
            if session:
                return Response({"id": session.id, "status": "ok"}, status=status.HTTP_200_OK)

        consumables = Consumable.list(user=request.user, lang=lang, service=service_slug, service_type="VOID")

        consumables = discount_consumption_sessions(consumables)
        if consumables.count() == 0:
            raise PaymentException(
                translation(lang, en="Insuficient credits", es="Créditos insuficientes", slug="insufficient-credits")
            )

        consumable = consumables.first()

        session_duration = consumable.service_item.service.session_duration or timedelta(minutes=1)
        session = ConsumptionSession.build_session(
            request,
            consumable,
            session_duration,
            operation_code="unsafe-consume-service-set",
            force_create=force_create,
        )

        session.will_consume(1)

        return Response({"id": session.id, "status": "ok"}, status=status.HTTP_201_CREATED)


class AppConsumeView(ConsumeView):
    permission_classes = [AllowAny]

    # created for mocking purposes
    def get_user(self, request: LinkedHttpRequest):
        return request.get_user()

    @scope(["read:consumable"])
    def put(self, request: LinkedHttpRequest, app: LinkedApp, token: LinkedToken, service_slug, hash=None):
        request.user = self.get_user(request)
        if request.user is None or request.user.is_anonymous:
            raise ValidationException("User not provided", code=400)

        return super().put(request, service_slug, hash)


class CancelConsumptionView(APIView):

    def put(self, request, service_slug, consumptionsession_id):
        lang = get_user_language(request)

        session = (
            ConsumptionSession.objects.filter(
                id=consumptionsession_id,
                consumable__user=request.user,
                consumable__service_item__service__type=Service.Type.VOID,
            )
            .exclude(status="CANCELLED")
            .first()
        )
        if session is None:
            raise ValidationException(
                translation(lang, en="Session not found", es="Sesión no encontrada", slug="session-not-found"),
                code=status.HTTP_404_NOT_FOUND,
            )

        how_many = session.how_many
        consumable = session.consumable
        reimburse_service_units.send_robust(instance=consumable, sender=consumable.__class__, how_many=how_many)

        session.status = session.Status.CANCELLED
        session.save()

        return Response({"id": session.id, "status": "reversed"}, status=status.HTTP_200_OK)


class AppCancelConsumptionView(CancelConsumptionView):
    permission_classes = [AllowAny]

    # created for mocking purposes
    def get_user(self, request: LinkedHttpRequest):
        return request.get_user()

    @scope(["read:consumable"])
    def put(self, request: LinkedHttpRequest, app: LinkedApp, token: LinkedToken, service_slug, consumptionsession_id):
        request.user = self.get_user(request)
        if request.user is None or request.user.is_anonymous:
            raise ValidationException("User not provided", code=400)

        return super().put(request, service_slug, consumptionsession_id)


class PlanOfferView(APIView):
    permission_classes = [AllowAny]
    extensions = APIViewExtensions(cache=PlanOfferCache, cache_per_user=True, sort="-id", paginate=True)

    def get_lookup(self, key, value):
        args = ()
        kwargs = {}
        slug_key = f"{key}__slug__in"
        pk_key = f"{key}__id__in"

        for v in value.split(","):
            if slug_key not in kwargs and not v.isnumeric():
                kwargs[slug_key] = []

            if pk_key not in kwargs and v.isnumeric():
                kwargs[pk_key] = []

            if v.isnumeric():
                kwargs[pk_key].append(int(v))

            else:
                kwargs[slug_key].append(v)

        if len(kwargs) > 1:
            args = (Q(**{slug_key: kwargs[slug_key]}) | Q(**{pk_key: kwargs[pk_key]}),)
            kwargs = {}

        return args, kwargs

    def filter_by_original_plan_like(self, items, like: str):
        return items.filter(Q(original_plan__slug__icontains=like) | Q(original_plan__title__icontains=like))

    def get(self, request):
        handler = self.extensions(request)

        cache = handler.cache.get()
        if cache is not None:
            return cache

        lang = get_user_language(request)
        utc_now = timezone.now()

        # do no show the bags of type preview they are build
        items = PlanOffer.objects.filter(Q(expires_at=None) | Q(expires_at__gt=utc_now))

        if suggested_plan := request.GET.get("suggested_plan"):
            args, kwargs = self.get_lookup("suggested_plan", suggested_plan)
            items = items.filter(*args, **kwargs)

        if original_plan := request.GET.get("original_plan"):
            args, kwargs = self.get_lookup("original_plan", original_plan)
            items = items.filter(*args, **kwargs)

        if like := request.GET.get("like"):
            items = self.filter_by_original_plan_like(items, like)

        country_code = request.GET.get("country_code")
        cohort_slugs = []
        if request.user and request.user.is_authenticated:
            cohort_slugs = list(
                CohortUser.objects.filter(user=request.user).values_list("cohort__slug", flat=True)
            )
        matching_ids = [
            offer.id
            for offer in items.distinct()
            if plan_offer_matches_filters(
                offer,
                country_code=country_code or "",
                cohort_slugs=cohort_slugs,
            )
        ]
        items = PlanOffer.objects.filter(id__in=matching_ids)
        items = handler.queryset(items)
        items = items.annotate(lang=Value(lang, output_field=CharField()))

        serializer = GetPlanOfferSerializer(items, many=True, context={"country_code": country_code})

        return handler.response(serializer.data)


class AcademyPlanOfferView(APIView):
    """Manage plan upgrade offers for academy-owned plans."""

    extensions = APIViewExtensions(sort="-id", paginate=True)

    def get_academy_plan_offers(self, academy_id):
        return PlanOffer.objects.filter(original_plan__owner_id=academy_id).select_related(
            "original_plan", "suggested_plan"
        )

    def get_lookup(self, key, value):
        args = ()
        kwargs = {}
        slug_key = f"{key}__slug__in"
        pk_key = f"{key}__id__in"

        for v in value.split(","):
            if slug_key not in kwargs and not v.isnumeric():
                kwargs[slug_key] = []

            if pk_key not in kwargs and v.isnumeric():
                kwargs[pk_key] = []

            if v.isnumeric():
                kwargs[pk_key].append(int(v))

            else:
                kwargs[slug_key].append(v)

        if len(kwargs) > 1:
            args = (Q(**{slug_key: kwargs[slug_key]}) | Q(**{pk_key: kwargs[pk_key]}),)
            kwargs = {}

        return args, kwargs

    def filter_by_original_plan_like(self, items, like: str):
        return items.filter(Q(original_plan__slug__icontains=like) | Q(original_plan__title__icontains=like))

    def get_response_context(self, request, academy_id):
        return {
            "academy_id": academy_id,
            "country_code": request.GET.get("country_code"),
        }

    @capable_of("read_subscription")
    def get(self, request, plan_offer_id=None, academy_id=None):
        handler = self.extensions(request)
        lang = get_user_language(request)
        items = self.get_academy_plan_offers(academy_id)

        if plan_offer_id:
            item = items.filter(id=plan_offer_id).first()
            if not item:
                raise ValidationException(
                    translation(lang, en="Plan offer not found", es="Oferta de plan no encontrada", slug="not-found"),
                    code=404,
                )

            serializer = GetAcademyPlanOfferSerializer(
                item, many=False, context=self.get_response_context(request, academy_id)
            )
            return handler.response(serializer.data)

        if suggested_plan := request.GET.get("suggested_plan"):
            args, kwargs = self.get_lookup("suggested_plan", suggested_plan)
            items = items.filter(*args, **kwargs)

        if original_plan := request.GET.get("original_plan"):
            args, kwargs = self.get_lookup("original_plan", original_plan)
            items = items.filter(*args, **kwargs)

        if like := request.GET.get("like"):
            items = self.filter_by_original_plan_like(items, like)

        items = handler.queryset(items.distinct())
        serializer = GetAcademyPlanOfferSerializer(
            items, many=True, context=self.get_response_context(request, academy_id)
        )
        return handler.response(serializer.data)

    @capable_of("crud_subscription")
    def post(self, request, academy_id=None):
        lang = get_user_language(request)
        serializer = PlanOfferSerializer(
            data=request.data,
            context={"academy_id": int(academy_id), "lang": lang},
        )
        serializer.is_valid(raise_exception=True)
        offer = serializer.save()
        PlanOfferCache.clear()

        response_serializer = GetAcademyPlanOfferSerializer(
            offer, many=False, context=self.get_response_context(request, academy_id)
        )
        return Response(response_serializer.data, status=status.HTTP_201_CREATED)

    @capable_of("crud_subscription")
    def put(self, request, plan_offer_id=None, academy_id=None):
        lang = get_user_language(request)
        offer = self.get_academy_plan_offers(academy_id).filter(id=plan_offer_id).first()
        if not offer:
            raise ValidationException(
                translation(lang, en="Plan offer not found", es="Oferta de plan no encontrada", slug="not-found"),
                code=404,
            )

        serializer = PlanOfferSerializer(
            offer,
            data=request.data,
            partial=True,
            context={"academy_id": int(academy_id), "lang": lang},
        )
        serializer.is_valid(raise_exception=True)
        offer = serializer.save()
        PlanOfferCache.clear()

        response_serializer = GetAcademyPlanOfferSerializer(
            offer, many=False, context=self.get_response_context(request, academy_id)
        )
        return Response(response_serializer.data, status=status.HTTP_200_OK)

    @capable_of("crud_subscription")
    def delete(self, request, plan_offer_id=None, academy_id=None):
        lang = get_user_language(request)
        offer = self.get_academy_plan_offers(academy_id).filter(id=plan_offer_id).first()
        if not offer:
            raise ValidationException(
                translation(lang, en="Plan offer not found", es="Oferta de plan no encontrada", slug="not-found"),
                code=404,
            )

        offer.delete()
        PlanOfferCache.clear()
        return Response(status=status.HTTP_204_NO_CONTENT)


class CouponBaseView(APIView):

    def get_coupons(self, only_sent_coupons: bool = False) -> list[Coupon]:
        plan_pk: str = self.request.GET.get("plan")
        if not plan_pk:
            raise ValidationException(
                translation(
                    get_user_language(self.request),
                    en="Missing plan in query string",
                    es="Falta el plan en la consulta",
                    slug="missing-plan",
                ),
                code=404,
            )

        extra = {}
        if plan_pk.isnumeric():
            extra["id"] = int(plan_pk)

        else:
            extra["slug"] = plan_pk

        plan = Plan.objects.filter(**extra).first()
        if not plan:
            raise ValidationException(
                translation(
                    get_user_language(self.request), en="Plan not found", es="El plan no existe", slug="plan-not-found"
                ),
                code=404,
            )

        coupon_codes = self.request.GET.get("coupons", "")
        if coupon_codes:
            coupon_codes = coupon_codes.split(",")
        else:
            coupon_codes = []

        return get_available_coupons(
            plan, coupons=coupon_codes, user=self.request.user, only_sent_coupons=only_sent_coupons
        )


class CouponView(CouponBaseView):
    permission_classes = [AllowAny]

    def get(self, request):
        coupons = self.get_coupons()
        serializer = GetCouponSerializer(coupons, many=True)

        return Response(serializer.data)


class BagCouponView(CouponBaseView):

    def put(self, request, bag_id):
        lang = get_user_language(request)
        coupons = self.get_coupons(only_sent_coupons=True)

        # do no show the bags of type preview they are build
        client = None
        if IS_DJANGO_REDIS:
            client = get_redis_connection("default")

        try:
            with Lock(client, f"lock:bag:user-{request.user.email}", timeout=30, blocking_timeout=30):
                bag = Bag.objects.filter(
                    id=bag_id, user=request.user, status="CHECKING", type__in=["BAG", "PREVIEW"]
                ).first()
                if bag is None:
                    raise ValidationException(
                        translation(lang, en="Bag not found", es="Bolsa no encontrada", slug="bag-not-found"),
                        code=status.HTTP_404_NOT_FOUND,
                    )

                bag.coupons.set(coupons)

        except LockError:
            raise ValidationException(
                translation(
                    lang,
                    en="Timeout reached, operation timed out.",
                    es="Tiempo de espera alcanzado, operación agotada.",
                    slug="timeout",
                ),
                code=408,
            )

        serializer = GetBagSerializer(bag, many=False)
        return Response(serializer.data, status=status.HTTP_200_OK)


class BagByIdView(APIView):
    def get(self, request, bag_id):
        lang = get_user_language(request)

        # Get bag and ensure it belongs to the authenticated user
        bag = Bag.objects.filter(id=bag_id, user=request.user).first()

        if not bag:
            raise ValidationException(
                translation(lang, en="Bag not found", es="Bolsa no encontrada", slug="bag-not-found"),
                code=status.HTTP_404_NOT_FOUND,
            )

        serializer = GetBagSerializer(bag, many=False)
        return Response(serializer.data, status=status.HTTP_200_OK)


class AcademyBagByIdView(APIView):
    @capable_of("read_subscription")
    def get(self, request, bag_id, academy_id=None):
        lang = get_user_language(request)

        # Get bag and ensure it belongs to the academy
        bag = Bag.objects.filter(id=bag_id, academy__id=academy_id).first()

        if not bag:
            raise ValidationException(
                translation(lang, en="Bag not found", es="Bolsa no encontrada", slug="bag-not-found"),
                code=status.HTTP_404_NOT_FOUND,
            )

        serializer = GetBagSerializer(bag, many=False)
        return Response(serializer.data, status=status.HTTP_200_OK)


class BagView(APIView):
    extensions = APIViewExtensions(sort="-id", paginate=True)

    def get(self, request):
        handler = self.extensions(request)

        # do no show the bags of type preview they are build
        items = Bag.objects.filter(user=request.user, type="BAG")

        if status := request.GET.get("status"):
            items = items.filter(status__in=status.split(","))
        else:
            items = items.filter(status="CHECKING")

        items = handler.queryset(items)
        serializer = GetBagSerializer(items, many=True)

        return handler.response(serializer.data)

    def put(self, request):
        lang = get_user_language(request)
        academy = get_academy_from_body(request.data, lang=lang, raise_exception=True)

        s = Stripe(academy=academy)
        s.set_language(lang)
        s.add_contact(request.user)

        if "coupons" in request.data and not isinstance(request.data["coupons"], list):
            raise ValidationException(
                translation(
                    lang,
                    en="Coupons must be a list of strings",
                    es="Cupones debe ser una lista de cadenas",
                    slug="invalid-coupons",
                ),
                code=400,
            )

        if "coupons" in request.data and len(request.data["coupons"]) > (max := max_coupons_allowed()):
            raise ValidationException(
                translation(
                    lang,
                    en=f"Too many coupons (max {max})",
                    es=f"Demasiados cupones (max {max})",
                    slug="too-many-coupons",
                ),
                code=400,
            )

        # do no show the bags of type preview they are build
        client = None
        if IS_DJANGO_REDIS:
            client = get_redis_connection("default")

        try:
            with Lock(client, f"lock:bag:user-{request.user.email}", timeout=30, blocking_timeout=30):
                bag, _ = Bag.objects.get_or_create(user=request.user, status="CHECKING", type="BAG")

        except LockError:
            raise ValidationException(
                translation(
                    lang,
                    en="Timeout reached, operation timed out.",
                    es="Tiempo de espera alcanzado, operación agotada.",
                    slug="timeout",
                ),
                code=408,
            )

        add_items_to_bag(request, bag, lang)

        plan = bag.plans.first()
        is_free_trial = plan.trial_duration > 0 if plan else False

        # free trial took
        if is_free_trial and Subscription.objects.filter(user=request.user, plans__in=bag.plans.all()).exists():
            is_free_trial = False

        is_free_plan = (
            plan.price_per_month == 0
            and plan.price_per_quarter == 0
            and plan.price_per_half == 0
            and plan.price_per_year == 0
            if plan
            else False
        )
        recurrent = request.data.get("recurrent")

        if is_free_trial:
            bag.is_recurrent = False
        elif is_free_plan or plan:
            bag.is_recurrent = True
        else:
            bag.is_recurrent = recurrent or False

        bag.save()

        if plan and bag.coupons.count() == 0:
            coupons = get_available_coupons(plan, request.data.get("coupons", []), user=request.user)
            bag.coupons.set(coupons)

        # actions.check_dependencies_in_bag(bag, lang)

        serializer = GetBagSerializer(bag, many=False)
        return Response(serializer.data)

    def delete(self, request):
        # do no show the bags of type preview they are build
        Bag.objects.filter(user=request.user, status="CHECKING", type="BAG").delete()
        return Response(status=204)


class CheckingView(APIView):
    extensions = APIViewExtensions(sort="-id", paginate=True)

    def put(self, request):
        bag_type = request.data.get("type", "BAG").upper()
        created = False
        country_code = request.data.get("country_code")

        lang = get_user_language(request)

        # Validate supported bag types early to avoid using an uninitialized 'bag'
        if bag_type not in {"BAG", "PREVIEW"}:
            raise ValidationException(
                translation(
                    lang,
                    en="Invalid type. Allowed values are 'BAG' or 'PREVIEW'",
                    es="Tipo inválido. Los valores permitidos son 'BAG' o 'PREVIEW'",
                    slug="invalid-bag-type",
                ),
                code=400,
            )

        client = None
        if IS_DJANGO_REDIS:
            client = get_redis_connection("default")

        try:
            # the lock must wrap the transaction
            with Lock(client, f"lock:bag:user-{request.user.email}", timeout=30, blocking_timeout=30):
                with transaction.atomic():
                    sid = transaction.savepoint()
                    try:
                        if bag_type == "BAG" and not (
                            bag := Bag.objects.filter(user=request.user, status="CHECKING", type=bag_type).first()
                        ):
                            raise ValidationException(
                                translation(lang, en="Bag not found", es="Bolsa no encontrada", slug="not-found"),
                                code=404,
                            )
                        if bag_type == "PREVIEW":

                            academy = request.data.get("academy")
                            kwargs = {}

                            if academy and (isinstance(academy, int) or academy.isnumeric()):
                                kwargs["id"] = int(academy)
                            else:
                                kwargs["slug"] = academy

                            academy = Academy.objects.filter(main_currency__isnull=False, **kwargs).first()

                            if not academy:
                                cohort = request.data.get("cohort")

                                kwargs = {}

                                if cohort and (isinstance(cohort, int) or cohort.isnumeric()):
                                    kwargs["id"] = int(cohort)
                                else:
                                    kwargs["slug"] = cohort

                                cohort = Cohort.objects.filter(academy__main_currency__isnull=False, **kwargs).first()
                                if cohort:
                                    academy = cohort.academy
                                    request.data["cohort"] = cohort.id

                            if not academy and (plans := request.data.get("plans")) and len(plans) == 1:
                                kwargs = {}
                                pk = plans[0]
                                if isinstance(pk, int):
                                    kwargs["id"] = int(pk)

                                else:
                                    kwargs["slug"] = pk

                                plan = Plan.objects.filter(owner__main_currency__isnull=False, **kwargs).first()

                                if plan:
                                    academy = plan.owner

                            if not academy:
                                raise ValidationException(
                                    translation(
                                        lang,
                                        en="Academy not found or not configured properly",
                                        es="Academia no encontrada o no configurada correctamente",
                                        slug="not-found",
                                    ),
                                    code=404,
                                )

                            if "coupons" in request.data and not isinstance(request.data["coupons"], list):
                                raise ValidationException(
                                    translation(
                                        lang,
                                        en="Coupons must be a list of strings",
                                        es="Cupones debe ser una lista de cadenas",
                                        slug="invalid-coupons",
                                    ),
                                    code=400,
                                )

                            if "coupons" in request.data and len(request.data["coupons"]) > (
                                max := max_coupons_allowed()
                            ):
                                raise ValidationException(
                                    translation(
                                        lang,
                                        en=f"Too many coupons (max {max})",
                                        es=f"Demasiados cupones (max {max})",
                                        slug="too-many-coupons",
                                    ),
                                    code=400,
                                )

                            bag, created = Bag.objects.get_or_create(
                                user=request.user,
                                status="CHECKING",
                                type=bag_type,
                                academy=academy,
                                currency=academy.main_currency,
                            )

                            add_items_to_bag(request, bag, lang)

                            plan = bag.plans.first()
                            is_free_trial = plan.trial_duration > 0 if plan else False

                            # free trial took
                            if (
                                is_free_trial
                                and Subscription.objects.filter(user=request.user, plans__in=bag.plans.all()).exists()
                            ):
                                is_free_trial = False

                            is_free_plan = (
                                plan.price_per_month == 0
                                and plan.price_per_quarter == 0
                                and plan.price_per_half == 0
                                and plan.price_per_year == 0
                                if plan
                                else False
                            )
                            recurrent = request.data.get("recurrent")

                            if is_free_trial:
                                bag.is_recurrent = False
                            elif is_free_plan or plan:
                                bag.is_recurrent = True
                            else:
                                bag.is_recurrent = recurrent or False

                            bag.save()

                            if plan and bag.coupons.count() == 0:
                                coupons = get_available_coupons(
                                    plan, request.data.get("coupons", []), user=request.user
                                )
                                bag.coupons.set(coupons)
                            # actions.check_dependencies_in_bag(bag, lang)

                        utc_now = timezone.now()

                        bag.token = Token.generate_key()
                        bag.expires_at = utc_now + timedelta(minutes=60)

                        currency = bag.academy.main_currency
                        if plan.currency != currency:
                            currency = plan.currency

                        plan = bag.plans.filter(status="CHECKING").first()

                        # Initialize pricing_ratio_explanation
                        pricing_ratio_explanation = {"plans": [], "service_items": []}

                        # FIXME: the service items should be bought without renewals
                        if not plan or plan.is_renewable:
                            bag.country_code = country_code
                            bag.amount_per_month, bag.amount_per_quarter, bag.amount_per_half, bag.amount_per_year = (
                                get_amount(bag, currency, lang)
                            )

                        else:
                            # FIXME
                            actions.ask_to_add_plan_and_charge_it_in_the_bag(bag, request.user, lang)

                        # Save pricing ratio explanation if any ratios were applied
                        if pricing_ratio_explanation["plans"] or pricing_ratio_explanation["service_items"]:
                            bag.pricing_ratio_explanation = pricing_ratio_explanation

                        amount = (
                            bag.amount_per_month or bag.amount_per_quarter or bag.amount_per_half or bag.amount_per_year
                        )
                        plans = bag.plans.all()
                        if not amount and plans.filter(financing_options__id__gte=1):
                            amount = 1

                        if amount == 0 and Subscription.objects.filter(user=request.user, plans__in=plans).count():
                            raise ValidationException(
                                translation(
                                    lang,
                                    en="Your free trial was already took",
                                    es="Tu prueba gratuita ya fue tomada",
                                    slug="your-free-trial-was-already-took",
                                ),
                                code=400,
                            )

                        bag.save()
                        transaction.savepoint_commit(sid)

                        serializer = GetBagSerializer(bag, many=False)
                        return Response(
                            serializer.data, status=status.HTTP_201_CREATED if created else status.HTTP_200_OK
                        )

                    except Exception as e:
                        transaction.savepoint_rollback(sid)
                        raise e

        except LockError:
            raise ValidationException(
                translation(
                    lang,
                    en="Timeout reached, operation timed out.",
                    es="Tiempo de espera alcanzado, operación agotada.",
                    slug="timeout",
                ),
                code=408,
            )


class ConsumableCheckoutView(APIView):
    extensions = APIViewExtensions(sort="-id", paginate=True)

    def post(self, request):
        lang = get_user_language(request)

        service = request.data.get("service")
        total_items = request.data.get("how_many")
        academy = request.data.get("academy")
        country_code = request.data.get("country_code")
        is_team_allowed = request.data.get("is_team_allowed")
        if is_team_allowed is None:
            is_team_allowed = True

        if not service:
            raise ValidationException(
                translation(lang, en="Service is required", es="El servicio es requerido", slug="service-is-required"),
                code=400,
            )
        query = {}
        if service and isinstance(service, int):
            query["id"] = service
        elif service and isinstance(service, str):
            query["slug"] = service

        if not query or not (service := Service.objects.filter(**query).first()):
            raise ValidationException(
                translation(lang, en="Service not found", es="El servicio no fue encontrado", slug="service-not-found")
            )

        if not total_items:
            raise ValidationException(
                translation(
                    lang, en="How many is required", es="La cantidad es requerida", slug="how-many-is-required"
                ),
                code=400,
            )

        if not (isinstance(total_items, int) or isinstance(total_items, float)) or total_items <= 0:
            raise ValidationException(
                translation(
                    lang,
                    en="How many is not valid",
                    es="La cantidad de paquetes no es válida",
                    slug="how-many-is-not-valid",
                ),
                code=400,
            )

        if not academy:
            raise ValidationException(
                translation(lang, en="Academy is required", es="La academia es requerida", slug="academy-is-required"),
                code=400,
            )

        if not Academy.objects.filter(id=academy).exists():
            raise ValidationException(
                translation(lang, en="Academy not found", es="La academia no fue encontrada", slug="academy-not-found")
            )

        mentorship_service_set = request.data.get("mentorship_service_set")
        event_type_set = request.data.get("event_type_set")

        if mentorship_service_set is not None and event_type_set is not None:
            raise ValidationException(
                translation(
                    lang,
                    en="Just can pass Mentorship service set or event type set is required, not both",
                    es="Solo puede pasar Mentoría o tipo de evento, no ambos",
                    slug="mentorship-service-set-or-event-type-set-is-required",
                ),
                code=400,
            )

        if service.type == "MENTORSHIP_SERVICE_SET" and not mentorship_service_set:
            raise ValidationException(
                translation(
                    lang,
                    en="This service is type mentorship service set, but you provided other type of resource",
                    es="Este servicio es de tipo mentoría, pero usted proporcionó otro tipo de recurso",
                    slug="bad-service-type-mentorship-service-set",
                ),
                code=400,
            )

        elif service.type == "EVENT_TYPE_SET" and not event_type_set:
            raise ValidationException(
                translation(
                    lang,
                    en="This service is type event type set, but you provided other type of resource",
                    es="Este servicio es de tipo tipo de evento, pero usted proporcionó otro tipo de recurso",
                    slug="bad-service-type-event-type-set",
                ),
                code=400,
            )

        elif service.type not in ["MENTORSHIP_SERVICE_SET", "EVENT_TYPE_SET", "VOID", "SEAT"]:
            raise ValidationException(
                translation(
                    lang,
                    en="This service can't be bought here yet",
                    es="Este servicio no se puede comprar aquí todavía",
                    slug="service-type-no-implemented",
                ),
                code=400,
            )

        kwargs = {}
        if mentorship_service_set:
            kwargs["available_mentorship_service_sets"] = mentorship_service_set

        elif event_type_set:
            kwargs["available_event_type_sets"] = event_type_set

        academy_service = AcademyService.objects.filter(academy_id=academy, service=service, **kwargs).first()
        if not academy_service and service.type != "SEAT":
            raise ValidationException(
                translation(
                    lang,
                    en="Academy service not found",
                    es="Servicio de academia no encontrado",
                    slug="academy-service-not-found",
                ),
                code=404,
            )

        if is_team_allowed not in [True, False]:
            raise ValidationException(
                translation(
                    lang,
                    en="is_team_allowed must be a boolean",
                    es="is_team_allowed debe ser un booleano",
                    slug="is_team_allowed-must-be-a-boolean",
                ),
                code=400,
            )

        # Seats purchase flow: increase team seats for an existing subscription
        if service.type == "SEAT":
            seats = total_items

            subscription_id = request.data.get("subscription")
            if not subscription_id or not isinstance(subscription_id, int):
                raise ValidationException(
                    translation(
                        lang,
                        en="Subscription is required",
                        es="La suscripción es requerida",
                        slug="subscription-is-required",
                    ),
                    code=400,
                )

            subscription = Subscription.objects.filter(id=subscription_id).first()
            if not subscription:
                raise ValidationException(
                    translation(
                        lang,
                        en="Subscription not found",
                        es="Suscripción no encontrada",
                        slug="subscription-not-found",
                    ),
                    code=404,
                )

            if subscription.user_id != request.user.id:
                raise ValidationException(
                    translation(
                        lang,
                        en="Only the owner can manage seats",
                        es="Solo el dueño puede gestionar asientos",
                        slug="only-owner-allowed",
                    ),
                    code=403,
                )

            plan = subscription.plans.first()
            if not plan or not plan.seat_service_price:
                raise ValidationException(
                    translation(
                        lang,
                        en="Plan does not support team seats",
                        es="Plan no soporta asientos de equipo",
                        slug="plan-does-not-support-team-seats",
                    ),
                    code=400,
                )

            if seats is None:
                raise ValidationException(
                    translation(
                        lang,
                        en="Seats is required to update team capacity",
                        es="Se requieren asientos para actualizar la capacidad del equipo",
                        slug="seats-required",
                    ),
                    code=400,
                )

            created_team = False
            team = SubscriptionBillingTeam.objects.filter(subscription=subscription).first()
            current_limit = team.additional_seats if team else 0
            desired_limit = seats
            delta = desired_limit - current_limit

            if delta <= 0:
                # TODO: in a future you should decrease the seats limit and return a invoice with no amount
                raise ValidationException(
                    translation(
                        lang,
                        en="Desired seats must be greater than current seats",
                        es="Los asientos deseados deben ser mayores que los asientos actuales",
                        slug="desired-seats-must-be-greater",
                    ),
                    code=400,
                )

            # use seat service pricing set on plan
            academy_service = plan.seat_service_price

            # price seats delta with pricing ratios
            amount, currency, pricing_ratio_explanation = academy_service.get_discounted_price(delta, country_code)

            if amount <= 0.5:
                raise ValidationException(
                    translation(
                        lang,
                        en="The amount is too low",
                        es="El monto es muy bajo",
                        slug="the-amount-is-too-low",
                    ),
                    code=400,
                )

            academy = subscription.academy
            s = Stripe(academy=academy)

            invoice = None
            with transaction.atomic():
                sid = transaction.savepoint()
                try:
                    s.set_language(lang)
                    s.add_contact(request.user)

                    # keeps this inside a transaction
                    bag = Bag(
                        type="CHARGE",
                        status="PAID",
                        was_delivered=True,
                        user=request.user,
                        currency=currency,
                        academy=academy,
                        is_recurrent=False,
                        country_code=country_code,
                        pricing_ratio_explanation=pricing_ratio_explanation,
                    )
                    if pricing_ratio_explanation and pricing_ratio_explanation.get("service_items"):
                        bag.pricing_ratio_explanation = pricing_ratio_explanation

                    bag.save()

                    description = f"Increase team seats by {int(delta)} (to {int(desired_limit)})"
                    invoice = s.pay(
                        request.user,
                        bag,
                        amount,
                        currency=bag.currency.code.lower(),
                        description=description,
                        subscription_billing_team=team,
                    )

                    # Ensure billing team exists and update seats limit
                    if not team:
                        created_team = True
                        # Add +1 seat for owner (first seat is free)
                        team = SubscriptionBillingTeam.objects.create(
                            subscription=subscription,
                            name=f"Team {subscription.id}",
                            additional_seats=desired_limit,
                            consumption_strategy=(
                                plan.consumption_strategy
                                if plan.consumption_strategy != Plan.ConsumptionStrategy.BOTH
                                else Plan.ConsumptionStrategy.PER_SEAT
                            ),
                        )

                        service_item, _ = ServiceItem.get_or_create_for_service(
                            service=service,
                            how_many=desired_limit,
                            is_team_allowed=True,
                        )

                        # mark subscription has billing team
                        subscription.has_billing_team = True
                        subscription.seat_service_item = service_item
                        subscription.save(update_fields=["has_billing_team", "seat_service_item"])

                        # add owner as first seat
                        seat, _ = SubscriptionSeat.objects.get_or_create(
                            billing_team=team,
                            user=subscription.user,
                            email=(subscription.user.email or "").strip().lower(),
                            defaults={"is_active": True},
                        )

                        # migrate existing consumables with support for team seats
                        existing_consumables = Consumable.objects.filter(
                            subscription=subscription,
                            user=subscription.user,
                            service_item__is_team_allowed=True,
                        )

                        if plan.consumption_strategy == Plan.ConsumptionStrategy.PER_TEAM:
                            existing_consumables.update(
                                user=None,
                                subscription_billing_team=team,
                            )

                        else:
                            existing_consumables.update(
                                subscription_seat=seat,
                                subscription_billing_team=team,
                            )

                    else:
                        # update seats limit and log
                        try:
                            seats_log = team.seats_log or []
                        except Exception:
                            seats_log = []
                        seats_log.append(
                            {
                                "action": "LIMIT_UPDATED",
                                "from": int(current_limit),
                                "to": int(desired_limit),
                                "created_at": timezone.now().isoformat().replace("+00:00", "Z"),
                            }
                        )
                        team.seats_log = seats_log
                        team.additional_seats = desired_limit
                        team.consumption_strategy = (
                            plan.consumption_strategy
                            if plan.consumption_strategy != Plan.ConsumptionStrategy.BOTH
                            else Plan.ConsumptionStrategy.PER_SEAT
                        )
                        team.save(update_fields=["seats_log", "additional_seats", "consumption_strategy"])

                    if created_team:
                        tasks.build_service_stock_scheduler_from_subscription.delay(subscription.id)

                    tasks_activity.add_activity.delay(
                        request.user.id,
                        "checkout_completed",
                        related_type="payments.Invoice",
                        related_id=invoice.id,
                    )

                except Exception as e:
                    if invoice:
                        s.set_language(lang)
                        s.refund_payment(invoice)

                    transaction.savepoint_rollback(sid)
                    raise e

                transaction.savepoint_commit(sid)

            serializer = GetInvoiceSerializer(invoice, many=False)
            return Response(serializer.data, status=201)

        # Default flow: buy consumables for mentorship/events
        academy_service.validate_transaction(total_items, lang)
        amount, currency, pricing_ratio_explanation = academy_service.get_discounted_price(total_items, country_code)

        if amount <= 0.5:
            raise ValidationException(
                translation(lang, en="The amount is too low", es="El monto es muy bajo", slug="the-amount-is-too-low"),
                code=400,
            )

        academy = get_academy_from_body(request.data, lang=lang, raise_exception=True)
        s = Stripe(academy=academy)

        invoice = None
        with transaction.atomic():
            sid = transaction.savepoint()
            try:
                s.set_language(lang)
                s.add_contact(request.user)
                service_item, _ = ServiceItem.get_or_create_for_service(
                    service=service, how_many=total_items, is_team_allowed=is_team_allowed
                )

                # keeps this inside a transaction
                bag = Bag(
                    type="CHARGE",
                    status="PAID",
                    was_delivered=True,
                    user=request.user,
                    currency=currency,
                    academy=academy,
                    is_recurrent=False,
                    country_code=country_code,  # Store the country code for future reference
                    pricing_ratio_explanation=pricing_ratio_explanation,
                )

                # Store pricing ratio explanation if any ratios were applied
                if pricing_ratio_explanation["service_items"]:
                    bag.pricing_ratio_explanation = pricing_ratio_explanation

                bag.save()

                if mentorship_service_set:
                    mentorship_service_set = MentorshipServiceSet.objects.filter(id=mentorship_service_set).first()

                if event_type_set:
                    event_type_set = EventTypeSet.objects.filter(id=event_type_set).first()

                bag.service_items.add(service_item)

                if mentorship_service_set:
                    description = f"Can join to {int(total_items)} mentorships"

                else:
                    description = f"Can join to {int(total_items)} events"

                invoice = s.pay(request.user, bag, amount, currency=bag.currency.code.lower(), description=description)

                consumable = Consumable(
                    service_item=service_item,
                    user=request.user,
                    how_many=total_items,
                    mentorship_service_set=mentorship_service_set,
                    event_type_set=event_type_set,
                    standalone_invoice=invoice,
                )

                consumable.save()

                tasks_activity.add_activity.delay(
                    request.user.id,
                    "checkout_completed",
                    related_type="payments.Invoice",
                    related_id=invoice.id,
                )

            except Exception as e:
                if invoice:
                    s.set_language(lang)
                    s.refund_payment(invoice)

                transaction.savepoint_rollback(sid)
                raise e

        serializer = GetInvoiceSerializer(invoice, many=False)
        return Response(serializer.data, status=201)


class PayView(APIView):
    extensions = APIViewExtensions(sort="-id", paginate=True)

    def post(self, request):
        utc_now = timezone.now()
        lang = get_user_language(request)

        conversion_info = request.data["conversion_info"] if "conversion_info" in request.data else None
        validate_conversion_info(conversion_info, lang)

        conversion_info = str(conversion_info) if conversion_info is not None else ""

        with transaction.atomic():
            sid = transaction.savepoint()
            try:

                reputation, _ = FinancialReputation.objects.get_or_create(user=request.user)

                current_reputation = reputation.get_reputation()
                if current_reputation == "FRAUD" or current_reputation == "BAD":
                    raise PaymentException(
                        translation(
                            lang,
                            en="The payment could not be completed because you have a bad reputation on this platform",
                            es="No se pudo completar el pago porque tienes mala reputación en esta plataforma",
                        ),
                        slug="fraud-or-bad-reputation",
                        silent=True,
                    )

                # do no show the bags of type preview they are build
                # type = request.data.get('type', 'BAG').upper()
                token = request.data.get("token")
                if not token:
                    raise ValidationException(
                        translation(
                            lang, en="Invalid bag token", es="El token de la bolsa es inválido", slug="missing-token"
                        ),
                        code=404,
                    )

                recurrent = request.data.get("recurrent", False)
                bag = Bag.objects.filter(
                    user=request.user,
                    status="CHECKING",
                    token=token,
                    academy__main_currency__isnull=False,
                    expires_at__gte=utc_now,
                ).first()

                if not bag:
                    raise ValidationException(
                        translation(
                            lang,
                            en="Bag not found, maybe you need to renew the checking",
                            es="Bolsa no encontrada, quizás necesitas renovar el checking",
                            slug="not-found-or-without-checking",
                        ),
                        code=404,
                    )

                if bag.service_items.count() == 0 and bag.plans.count() == 0:
                    raise ValidationException(
                        translation(lang, en="Bag is empty", es="La bolsa esta vacía", slug="bag-is-empty"), code=400
                    )

                how_many_installments = request.data.get("how_many_installments")
                chosen_period = request.data.get("chosen_period", "").upper()
                financing_option_id = request.data.get("financing_option_id")
                has_plan_addons = bag.plan_addons.exists()

                available_for_free_trial = False
                available_free = False
                if not how_many_installments and not chosen_period:
                    available_for_free_trial = (
                        bag.amount_per_month == 0
                        and bag.amount_per_quarter == 0
                        and bag.amount_per_half == 0
                        and bag.amount_per_year == 0
                    )

                    plan = bag.plans.first()
                    available_for_free_trial = available_for_free_trial and (
                        not plan.financing_options.filter().exists() if plan else False
                    )

                    available_free = available_for_free_trial and not plan.trial_duration
                    available_for_free_trial = available_for_free_trial and plan.trial_duration

                if (
                    not available_for_free_trial
                    and not available_free
                    and not how_many_installments
                    and not chosen_period
                ):
                    raise ValidationException(
                        translation(
                            lang,
                            en="Missing chosen period",
                            es="Falta el periodo elegido",
                            slug="missing-chosen-period",
                        ),
                        code=400,
                    )

                available_chosen_periods = ["MONTH", "QUARTER", "HALF", "YEAR"]
                if (
                    not available_for_free_trial
                    and not available_free
                    and not how_many_installments
                    and chosen_period not in available_chosen_periods
                ):
                    raise ValidationException(
                        translation(
                            lang,
                            en=f"Invalid chosen period ({', '.join(available_chosen_periods)})",
                            es=f"Periodo elegido inválido ({', '.join(available_chosen_periods)})",
                            slug="invalid-chosen-period",
                        ),
                        code=400,
                    )

                if (
                    not available_for_free_trial
                    and not available_free
                    and not chosen_period
                    and (not isinstance(how_many_installments, int) or how_many_installments <= 0)
                ):
                    raise ValidationException(
                        translation(
                            lang,
                            en="how_many_installments must be a positive number greather than 0",
                            es="how_many_installments debe ser un número positivo mayor a 0",
                            slug="invalid-how-many-installments",
                        ),
                        code=400,
                    )

                if "coupons" in request.data and not isinstance(request.data["coupons"], list):
                    raise ValidationException(
                        translation(
                            lang,
                            en="Coupons must be a list of strings",
                            es="Cupones debe ser una lista de cadenas",
                            slug="invalid-coupons",
                        ),
                        code=400,
                    )

                if not available_for_free_trial and not available_free and not chosen_period and how_many_installments:
                    bag.how_many_installments = how_many_installments

                coupons = bag.coupons.all()
                recurring_amount = None
                plan_addons_amount = 0.0

                if not available_for_free_trial and not available_free and bag.how_many_installments > 0:
                    try:
                        plan = bag.plans.filter().first()
                        option = get_plan_financing_option(
                            plan,
                            bag.how_many_installments,
                            financing_option_id=financing_option_id,
                            lang=lang,
                        )
                        original_price = option.monthly_price
                        # Apply pricing ratio first
                        adjusted_price, _, c = apply_pricing_ratio(original_price, bag.country_code, option)
                        if c and c.code != bag.currency.code:
                            bag.currency = c
                            bag.save()

                        if bag.seat_service_item and bag.seat_service_item.how_many > 0:
                            academy_service = AcademyService.objects.filter(
                                service=bag.seat_service_item.service,
                                academy=bag.academy,
                            ).first()
                            if not academy_service:
                                raise ValidationException(
                                    translation(
                                        lang,
                                        en="Price are not configured for per-seat purchases",
                                        es="Precio no configurado para compras por asiento",
                                        slug="price-not-configured-for-per-seat-purchases",
                                    ),
                                    code=400,
                                )
                            seat_cost = academy_service.price_per_unit * bag.seat_service_item.how_many
                            adjusted_price += seat_cost
                            original_price += seat_cost

                        add_ons_amount = 0
                        if request.data.get("add_ons"):
                            add_ons_amount = actions.manage_plan_financing_add_ons(request, bag, lang)

                        adjusted_price += add_ons_amount

                        base_coupons = actions.get_coupons_for_plan(plan, list(coupons))
                        recurring_amount = get_discounted_price(adjusted_price, base_coupons)

                        addons_before_total, plan_addons_amount = (
                            actions.get_plan_addons_amounts_with_coupons(bag, list(coupons), lang)
                            if has_plan_addons
                            else (0.0, 0.0)
                        )

                        original_price = adjusted_price + addons_before_total
                        amount = recurring_amount + plan_addons_amount

                    except Exception:
                        raise ValidationException(
                            translation(
                                lang,
                                en="Bag bad configured, related to financing option",
                                es="La bolsa esta mal configurada, relacionado a la opción de financiamiento",
                                slug="invalid-bag-configured-by-installments",
                            ),
                            code=500,
                        )

                elif not available_for_free_trial and not available_free:
                    base_amount = get_amount_by_chosen_period(bag, chosen_period, lang)
                    plan = bag.plans.first()

                    # Apply coupons only to the base subscription plan
                    base_coupons = actions.get_coupons_for_plan(plan, list(coupons)) if plan else list(coupons)
                    base_after = get_discounted_price(base_amount, base_coupons)

                    # Apply coupons per addon, respecting coupon.plan scope
                    addons_before_total, plan_addons_amount = (
                        actions.get_plan_addons_amounts_with_coupons(bag, list(coupons), lang)
                        if has_plan_addons
                        else (0.0, 0.0)
                    )

                    original_price = base_amount + addons_before_total
                    amount = base_after + plan_addons_amount

                else:
                    original_price = 0
                    amount = 0

                if (
                    original_price == 0
                    and Subscription.objects.filter(user=request.user, plans__in=bag.plans.all()).count()
                ):
                    raise ValidationException(
                        translation(
                            lang,
                            en="Your free trial was already took",
                            es="Tu prueba gratuita ya fue tomada",
                            slug="your-free-trial-was-already-took",
                        ),
                        code=500,
                    )

                # actions.check_dependencies_in_bag(bag, lang)

                if (
                    original_price == 0
                    and not available_free
                    and available_for_free_trial
                    and not bag.plans.filter(plan_offer_from__id__gte=1).exists()
                ):
                    raise ValidationException(
                        translation(
                            lang,
                            en="The plan was chosen does not have a pricing setup, it's not ready to be sold",
                            es="El plan elegido no tiene una configuracion de precios, no esta listo para venderse",
                            slug="the-plan-was-chosen-is-not-ready-too-be-sold",
                        )
                    )

                payment_method_id = request.data.get("payment_method_id")
                selected_payment_method = None
                if amount > 0:
                    if not payment_method_id:
                        raise ValidationException(
                            translation(
                                lang,
                                en="Payment method is required",
                                es="El método de pago es requerido",
                                slug="payment-method-required",
                            ),
                            code=400,
                        )

                    selected_payment_method = PaymentMethod.objects.filter(
                        Q(academy=bag.academy) | Q(academy__isnull=True),
                        id=payment_method_id,
                    ).first()

                    if not selected_payment_method:
                        raise ValidationException(
                            translation(
                                lang,
                                en="Payment method not found",
                                es="Método de pago no encontrado",
                                slug="payment-method-not-found",
                            ),
                            code=404,
                        )

                    validate_payment_method_for_checkout(selected_payment_method, bag, lang)

                    provider_settings = selected_payment_method.provider_settings
                    if (
                        selected_payment_method.is_financing_managed_by_provider
                        and isinstance(provider_settings, dict)
                        and provider_settings
                        and bag.how_many_installments > 0
                        and recurring_amount is not None
                    ):
                        amount = recurring_amount * bag.how_many_installments + plan_addons_amount

                    stripe_payment_method_types = selected_payment_method.get_stripe_payment_method_types()

                    if stripe_payment_method_types:
                        if amount < 0.50:
                            raise ValidationException(
                                translation(
                                    lang, en="Amount is too low", es="El monto es muy bajo", slug="amount-is-too-low"
                                ),
                                code=400,
                            )

                        return_url = request.data.get("return_url")
                        cancel_url = request.data.get("cancel_url")

                        if not return_url:
                            raise ValidationException(
                                translation(
                                    lang,
                                    en="Return url is required",
                                    es="Return url es requerido",
                                    slug="return-url-required",
                                ),
                                code=400,
                            )

                        if not cancel_url:
                            raise ValidationException(
                                translation(
                                    lang,
                                    en="Cancel url is required",
                                    es="Cancel url es requerido",
                                    slug="cancel-url-required",
                                ),
                                code=400,
                            )

                        s = Stripe(academy=bag.academy)
                        s.set_language(lang)

                        metadata = {
                            "bag_id": str(bag.id),
                            "user_id": str(request.user.id),
                            "payment_method_id": str(selected_payment_method.id),
                            "amount": str(amount),
                            "original_price": str(original_price),
                            "chosen_period": chosen_period or bag.chosen_period or "",
                            "how_many_installments": str(bag.how_many_installments or 0),
                            "financing_option_id": "" if financing_option_id is None else str(financing_option_id),
                            "selected_cohort": request.GET.get("selected_cohort") or "",
                            "user_email": request.user.email,
                            "fulfillment_snapshot": json.dumps(
                                {
                                    "plan_ids": list(bag.plans.values_list("id", flat=True)),
                                    "plan_addon_ids": list(bag.plan_addons.values_list("id", flat=True)),
                                    "coupon_ids": list(bag.coupons.values_list("id", flat=True)),
                                },
                                separators=(",", ":"),
                            ),
                        }

                        session_id, checkout_url = s.create_checkout_session(
                            user=request.user,
                            bag=bag,
                            amount=amount,
                            currency=bag.currency.code,
                            payment_method_types=stripe_payment_method_types,
                            success_url=return_url,
                            cancel_url=cancel_url,
                            metadata=metadata,
                        )

                        transaction.savepoint_commit(sid)

                        # Stop the flow here, a webhook will finish the process and create the invoice
                        logger.info(
                            "PayView: Stripe checkout session created - session_id=%s, bag_id=%s",
                            session_id,
                            bag.id,
                        )
                        return Response(
                            {"checkout_url": checkout_url, "session_id": session_id},
                            status=status.HTTP_201_CREATED,
                        )

                    elif selected_payment_method.is_crypto:
                        if amount < 0.001:
                            raise ValidationException(
                                translation(
                                    lang,
                                    en="Coinbase doesn't process amounts lower than 0.001",
                                    es="Coinbase no procesa montos menores a 0.001",
                                    slug="amount-is-too-low",
                                ),
                                code=400,
                            )

                        return_url = request.data.get("return_url")

                        if not return_url:
                            logger.warning(
                                f"Missing return_url for Coinbase payment - user_id={request.user.id}, bag_id={bag.id}"
                            )
                            raise ValidationException(
                                translation(
                                    lang,
                                    en="Return url is required",
                                    es="Return url es requerido",
                                    slug="return-url-required",
                                ),
                                code=400,
                            )

                        coinbase = CoinbaseCommerce(academy=bag.academy)
                        coinbase.set_language(lang)
                        charge = coinbase.create_charge(
                            bag=bag,
                            amount=amount,
                            metadata={
                                "bag_id": bag.id,
                                "user_id": request.user.id,
                                "amount": str(amount),
                                "chosen_period": chosen_period,
                                "how_many_installments": bag.how_many_installments,
                                "is_recurrent": recurrent,
                                "original_price": original_price,
                                "selected_cohort": request.GET.get("selected_cohort"),
                                "user_email": request.user.email,
                            },
                            return_url=return_url,
                        )

                        # Stop the flow here, a webhook will finish the process and create the invoice
                        logger.info(
                            f"PayView: Coinbase charge created - charge_id={charge['id']}, hosted_url={charge.get('hosted_url')}"
                        )
                        return Response(
                            {"hosted_url": charge.get("hosted_url"), "charge_id": charge.get("id")},
                            status=status.HTTP_201_CREATED,
                        )

                    elif not selected_payment_method.is_credit_card:
                        raise ValidationException(
                            translation(
                                lang,
                                en="Payment method not supported",
                                es="Método de pago no soportado",
                                slug="payment-method-not-supported",
                            ),
                            code=400,
                        )

                if amount >= 0.50:
                    s = Stripe(academy=bag.academy)
                    s.set_language(lang)
                    invoice = s.pay(request.user, bag, amount, currency=bag.currency.code)
                    invoice.refresh_from_db()

                elif amount == 0:
                    invoice = Invoice(
                        user=request.user,
                        amount=0,
                        paid_at=utc_now,
                        bag=bag,
                        status="FULFILLED",
                        currency=bag.currency,
                        academy=bag.academy,
                    )
                    invoice.save()

                else:
                    raise ValidationException(
                        translation(lang, en="Amount is too low", es="El monto es muy bajo", slug="amount-is-too-low"),
                        code=400,
                    )

                invoice.amount_breakdown = actions.calculate_invoice_breakdown(
                    bag,
                    invoice,
                    lang,
                    chosen_period=chosen_period,
                    how_many_installments=how_many_installments,
                    financing_option_id=financing_option_id,
                )
                invoice.save(update_fields=["amount_breakdown"])

                # Calculate is_recurrent based on:
                # 1. If it's a free trial -> False
                # 2. If it's a free plan -> True
                # 3. If it has paid plans -> True
                # 4. If only service items -> use user's choice (recurrent parameter)
                is_free_trial = available_for_free_trial
                is_free_plan = available_free
                has_plans = bag.plans.exists()
                plan = bag.plans.first() if has_plans else None

                if is_free_trial:
                    bag.is_recurrent = False
                elif (is_free_plan and plan) or has_plans:
                    bag.is_recurrent = True
                else:
                    bag.is_recurrent = recurrent

                bag.chosen_period = chosen_period or "NO_SET"
                bag.status = "PAID"
                bag.token = None
                bag.expires_at = None
                bag.save()

                # Create reward coupons for sellers if coupons were used
                if coupons.exists() and original_price > 0:
                    actions.create_seller_reward_coupons(list(coupons), original_price, request.user)

                transaction.savepoint_commit(sid)

                if original_price == 0:
                    tasks.build_free_subscription.delay(bag.id, invoice.id, conversion_info=conversion_info)

                elif bag.how_many_installments > 0:
                    tasks.build_plan_financing.delay(
                        bag.id,
                        invoice.id,
                        conversion_info=conversion_info,
                        principal_amount=recurring_amount,
                    )
                    if has_plan_addons:
                        actions.build_plan_addons_financings(bag, invoice, lang, conversion_info=conversion_info)

                else:
                    tasks.build_subscription.delay(bag.id, invoice.id, conversion_info=conversion_info)
                    if has_plan_addons:
                        actions.build_plan_addons_financings(bag, invoice, lang, conversion_info=conversion_info)

                if plans := bag.plans.all():
                    for plan in plans:
                        actions.grant_student_capabilities(
                            request.user, plan, selected_cohort=request.GET.get("selected_cohort")
                        )

                has_referral_coupons = False
                if invoice.status == Invoice.Status.FULFILLED and invoice.amount > 0:
                    has_referral_coupons = coupons.exclude(referral_type="NO_REFERRAL").exists()

                if has_referral_coupons:
                    transaction.on_commit(lambda inv_id=invoice.id: register_referral_from_invoice.delay(inv_id))

                serializer = GetInvoiceSerializer(invoice, many=False)

                tasks_activity.add_activity.delay(
                    request.user.id,
                    "checkout_completed",
                    related_type="payments.Invoice",
                    related_id=serializer.instance.id,
                )

                data = serializer.data
                # Convert coupons QuerySet to list before serialization to avoid stale QuerySet issues
                serializer = GetCouponSerializer(list(coupons), many=True)
                data["coupons"] = serializer.data

                return Response(data, status=201)

            except Exception as e:
                try:
                    transaction.savepoint_rollback(sid)
                except Exception:
                    pass
                raise e


class CoinbaseChargeView(APIView):

    def get(self, request, charge_id):
        lang = get_user_language(request)
        academy_id = request.GET.get("academy")
        academy = None

        if academy_id:
            academy = Academy.objects.filter(id=academy_id).first()
            if not academy:
                raise ValidationException(
                    translation(
                        lang,
                        en="Academy not found",
                        es="Academia no encontrada",
                    ),
                    code=404,
                    slug="academy-not-found",
                )

        coinbase = CoinbaseCommerce(academy=academy)
        coinbase.set_language(lang)

        try:
            charge = coinbase.get_charge(charge_id)
            return Response(charge, status=status.HTTP_200_OK)

        except Exception as e:
            raise ValidationException(
                translation(
                    lang,
                    en=f"Error retrieving charge: {str(e)}",
                    es=f"Error obteniendo cargo: {str(e)}",
                ),
                code=500,
                slug="charge-retrieval-error",
            )

    def handle_paid_charge(self, request):
        """
        Handles successful charge events (pending/confirmed).
        Updates PENDING invoice to FULFILLED and delivers service.
        """

        from django.utils import timezone

        lang = get_user_language(request)
        event_data = request.data.get("event", {})
        charge_data = event_data.get("data", {})
        charge_id = charge_data.get("id")
        metadata = charge_data.get("metadata", {})
        utc_now = timezone.now()

        invoice = Invoice.objects.filter(coinbase_charge_id=charge_id).first()
        if not invoice:
            raise ValidationException(
                translation(
                    lang,
                    en="Invoice not found",
                    es="Invoice no encontrado",
                ),
                code=404,
                slug="invoice-not-found",
            )

        # Check if already FULFILLED
        if invoice.status == "FULFILLED":
            return Response({"message": "Payment already processed"}, status=200)

        with transaction.atomic():
            sid = transaction.savepoint()

            try:
                updated_count = Invoice.objects.filter(id=invoice.id, status="PENDING").update(
                    status="FULFILLED", paid_at=utc_now
                )

                # Avoid problems with duplicated webhooks calls at the same time
                if updated_count == 0:
                    transaction.savepoint_rollback(sid)
                    return Response(
                        {"message": "Payment already processed by another webhook"},
                        status=200,
                    )

                # Refresh to get updated invoice
                invoice.refresh_from_db()

                bag = invoice.bag

                subscription_id = metadata.get("subscription_id")
                plan_financing_id = metadata.get("plan_financing_id")

                is_renewal = subscription_id or plan_financing_id

                if not bag:
                    raise ValidationException(
                        "Bag not found",
                        code=404,
                        slug="bag-not-found",
                    )
                bag.status = "PAID"
                bag.save()

                # Calculate invoice breakdown after transaction is complete
                how_many_installments = metadata.get("how_many_installments", 0)
                how_many_installments = int(float(how_many_installments)) if how_many_installments else 0
                chosen_period = metadata.get("chosen_period")
                if chosen_period and chosen_period not in ["MONTH", "QUARTER", "HALF", "YEAR", "NO_SET"]:
                    chosen_period = None

                invoice.amount_breakdown = actions.calculate_invoice_breakdown(
                    bag, invoice, lang, chosen_period=chosen_period, how_many_installments=how_many_installments
                )
                invoice.save(update_fields=["amount_breakdown"])

                coupons = bag.coupons.all()

                if is_renewal:
                    subscription = None
                    plan_financing = None

                    if subscription_id:
                        try:
                            subscription = Subscription.objects.get(id=int(float(subscription_id)))
                        except Subscription.DoesNotExist:
                            subscription = None
                    elif plan_financing_id:
                        try:
                            plan_financing = PlanFinancing.objects.get(id=int(float(plan_financing_id)))

                        except PlanFinancing.DoesNotExist:
                            plan_financing = None

                    # Fallback: search by user and plans if not found via metadata
                    if not subscription and not plan_financing:
                        subscription = (
                            Subscription.objects.filter(
                                user=invoice.user,
                                plans__in=bag.plans.all(),
                            )
                            .exclude(status__in=["EXPIRED", "CANCELLED", "DEPRECATED"])
                            .first()
                        )
                        plan_financing = (
                            PlanFinancing.objects.filter(
                                user=invoice.user,
                                plans__in=bag.plans.all(),
                            )
                            .exclude(status__in=["EXPIRED", "CANCELLED", "DEPRECATED"])
                            .first()
                        )

                    if subscription:
                        # Determine if charge_subscription should be called immediately
                        should_charge_now = (
                            utc_now >= subscription.next_payment_at
                            and subscription.status == Subscription.Status.PAYMENT_ISSUE
                        )

                        transaction.savepoint_commit(sid)

                        transaction.on_commit(lambda: subscription.invoices.add(invoice))

                        if should_charge_now:
                            transaction.on_commit(lambda: tasks.charge_subscription.delay(subscription.id))

                    elif plan_financing:
                        # Determine if charge_plan_financing should be called immediately
                        should_charge_now = (
                            utc_now >= plan_financing.next_payment_at
                            and plan_financing.status == PlanFinancing.Status.PAYMENT_ISSUE
                        )

                        transaction.savepoint_commit(sid)

                        transaction.on_commit(lambda: plan_financing.invoices.add(invoice))

                        if should_charge_now:
                            transaction.on_commit(lambda: tasks.charge_plan_financing.delay(plan_financing.id))

                    else:
                        # RENEWAL detected but no Subscription or PlanFinancing found

                        transaction.savepoint_commit(sid)

                        # Send error email to user
                        transaction.on_commit(
                            lambda inv_id=invoice.id: tasks.send_coinbase_error_email.delay(
                                inv_id,
                                "subscription_not_found",
                                "Payment successful but subscription/plan_financing not found",
                            )
                        )

                    return Response(status=status.HTTP_200_OK)
                else:
                    # Extract original_price from metadata
                    original_price = metadata.get("original_price")
                    if original_price is None:
                        raise ValidationException(
                            translation(
                                lang,
                                en="Error processing payment: missing original_price",
                                es="Error procesando pago: falta original_price",
                            ),
                            code=500,
                            slug="payment-processing-error",
                        )
                    original_price = float(original_price)

                    # Dispatch appropriate tasks based on bag configuration
                    if bag:
                        # Extract how_many_installments with default
                        how_many_installments = metadata.get("how_many_installments", 0)
                        how_many_installments = int(float(how_many_installments)) if how_many_installments else 0

                        chosen_period = metadata.get("chosen_period")

                        if chosen_period and chosen_period not in ["MONTH", "QUARTER", "HALF", "YEAR", "NO_SET"]:
                            chosen_period = None

                        bag.chosen_period = chosen_period or "NO_SET"
                        bag.how_many_installments = how_many_installments
                        bag.token = None
                        bag.expires_at = None
                        bag.save()

                        if coupons.exists() and original_price:
                            try:
                                if original_price > 0:
                                    actions.create_seller_reward_coupons(list(coupons), original_price, invoice.user)
                            except Exception:
                                pass

                        transaction.savepoint_commit(sid)

                        has_plan_addons = bag.plan_addons.exists()

                        if original_price == 0:
                            tasks.build_free_subscription.delay(bag.id, invoice.id, conversion_info="")

                        elif bag.how_many_installments > 0:
                            tasks.build_plan_financing.delay(
                                bag.id, invoice.id, conversion_info="", externally_managed=True
                            )
                            if has_plan_addons:
                                actions.build_plan_addons_financings(bag, invoice, lang, conversion_info="")

                        else:
                            tasks.build_subscription.delay(
                                bag.id, invoice.id, conversion_info="", externally_managed=True
                            )
                            if has_plan_addons:
                                actions.build_plan_addons_financings(bag, invoice, lang, conversion_info="")

                    if plans := bag.plans.all():
                        for plan in plans:
                            actions.grant_student_capabilities(
                                invoice.user,
                                plan,
                                selected_cohort=metadata.get(
                                    "selected_cohort"
                                ),  # No selected_cohort in webhook context
                            )

                    has_referral_coupons = (
                        invoice.status == Invoice.Status.FULFILLED
                        and invoice.amount > 0
                        and coupons.exclude(referral_type="NO_REFERRAL").exists()
                    )

                    if has_referral_coupons:
                        # Use on_commit to ensure everything is saved first (same as PayView)
                        transaction.on_commit(
                            lambda inv_id=invoice.id: actions.register_referral_from_invoice.delay(inv_id)
                        )
                    tasks_activity.add_activity.delay(
                        invoice.user.id,
                        "checkout_completed",
                        related_type="payments.Invoice",
                        related_id=invoice.id,
                    )

                    return Response(status=status.HTTP_200_OK)

            except Exception as e:
                transaction.savepoint_rollback(sid)

                # Send email to user (with Redis lock to prevent duplicates)
                try:
                    tasks.send_coinbase_error_email.delay(
                        invoice_id=invoice.id,
                        error_type="processing_error",
                        error_summary=str(e)[:200],
                    )
                except Exception:
                    pass

                raise

    def handle_failed_charge(self, request):
        event_data = request.data.get("event", {})
        charge_data = event_data.get("data", {})
        charge_id = charge_data.get("id")
        event_type = event_data.get("type")

        # Find invoice by charge_id
        invoice = Invoice.objects.filter(coinbase_charge_id=charge_id).first()

        if not invoice:
            # Payment failed before invoice was created
            return

        try:
            with transaction.atomic():
                sid = transaction.savepoint()

                try:
                    # Update invoice status to REJECTED
                    Invoice.objects.filter(id=invoice.id).update(
                        status="REJECTED",
                        coinbase_charge_id=charge_id,
                    )
                    invoice.refresh_from_db()

                    # Update bag
                    bag = invoice.bag
                    if bag:
                        # Check if it's a renewal BEFORE changing the status
                        is_renewal = bag.status == "RENEWAL"

                        bag.status = "ERROR"
                        bag.was_delivered = False
                        bag.save()

                        # Only revoke access for NEW PURCHASE, not RENEWAL
                        # For RENEWAL, charge_subscription already handles PAYMENT_ISSUE
                        if not is_renewal:
                            # Revoke access: Mark subscription as ERROR (if it was already created)
                            # Subscription only exists if charge:pending was already processed and build_subscription finished
                            subscription = Subscription.objects.filter(invoices=invoice).first()
                            if subscription:
                                subscription.status = "ERROR"
                                subscription.save()

                                # Send email to user (only if subscription was already created)
                                try:
                                    tasks.send_coinbase_error_email.delay(
                                        invoice_id=invoice.id,
                                        error_type="failed_payment",
                                        error_summary="Payment failed after subscription was created",
                                    )
                                except Exception:
                                    pass

                            # Revoke access: Mark plan financing as ERROR (if it was already created)
                            plan_financing = PlanFinancing.objects.filter(invoices=invoice).first()
                            if plan_financing:
                                plan_financing.status = "ERROR"
                                plan_financing.save()

                    # Log critical activity
                    try:
                        tasks_activity.add_activity.delay(
                            invoice.user.id,
                            "payment_revoked",
                            related_type="payments.Invoice",
                            related_id=invoice.id,
                        )
                    except Exception:
                        pass

                    transaction.savepoint_commit(sid)

                    return Response(
                        {"status": "access_revoked", "event": event_type, "invoice_status": "REJECTED"}, status=200
                    )

                except Exception:
                    transaction.savepoint_rollback(sid)
                    raise

        except Exception:
            raise ValidationException(
                "Error revoking access - manual intervention required",
                code=500,
                slug="revocation-error",
            )


class CoinbaseWebhookView(CoinbaseChargeView):
    permission_classes = [AllowAny]

    def post(self, request):
        try:
            lang = get_user_language(request)
            raw_body = request.body

            signature = request.headers.get("X-CC-Webhook-Signature")
            if not signature:
                raise ValidationException(
                    translation(
                        lang,
                        en="Missing signature",
                        es="Falta la firma",
                        slug="missing-signature",
                    ),
                    code=400,
                )

            event_data = request.data.get("event", {})
            charge_data = event_data.get("data", {})
            metadata = charge_data.get("metadata", {})
            charge_id = charge_data.get("id")
            event_type = event_data.get("type")

            if event_type == "charge:created":
                return Response(status=status.HTTP_200_OK)

            # Extract bag_id from metadata
            bag_id = metadata.get("bag_id")
            if bag_id is None:
                raise ValidationException(
                    translation(
                        lang,
                        en="Invalid webhook: missing bag_id",
                        es="Webhook inválido: falta bag_id",
                    ),
                    code=400,
                    slug="missing-bag-id",
                )
            bag_id = int(float(bag_id))

            bag = Bag.objects.filter(id=bag_id).first()
            if not bag:
                raise ValidationException(
                    translation(
                        lang,
                        en="Bag not found",
                        es="Bolsa no encontrada",
                    ),
                    code=404,
                    slug="bag-not-found",
                )

            coinbase_method = PaymentMethod.objects.filter(is_crypto=True, academy=bag.academy).first()

            # Extract amount from metadata
            amount = metadata.get("amount")
            if amount is None:
                raise ValidationException(
                    translation(
                        lang,
                        en="Invalid webhook: missing amount",
                        es="Webhook inválido: falta amount",
                    ),
                    code=400,
                    slug="missing-amount",
                )
            amount = float(amount)

            utc_now = timezone.now()

            invoice = Invoice.objects.filter(user=bag.user, coinbase_charge_id=charge_id).first()

            if not invoice:
                try:
                    invoice, created = Invoice.objects.get_or_create(
                        coinbase_charge_id=charge_id,
                        defaults={
                            "bag": bag,
                            "user": bag.user,
                            "amount": amount,
                            "currency": bag.currency,
                            "status": "PENDING",
                            "externally_managed": True,
                            "academy": bag.academy,
                            "paid_at": utc_now,
                            "payment_method": coinbase_method,
                        },
                    )
                except Invoice.MultipleObjectsReturned:
                    invoice = Invoice.objects.filter(coinbase_charge_id=charge_id).first()

            coinbase = CoinbaseCommerce(academy=invoice.academy)
            coinbase.set_language(lang)

            if not coinbase.verify_webhook_signature(signature, raw_body):
                raise ValidationException(
                    translation(
                        lang,
                        en="Invalid webhook signature",
                        es="Firma de webhook inválida",
                    ),
                    slug="invalid-webhook-signature",
                )

            if event_type == "charge:pending":
                return self.handle_paid_charge(request)

            if event_type == "charge:confirmed":
                if invoice.status == Invoice.Status.FULFILLED:
                    return Response(status=status.HTTP_200_OK)

                return self.handle_paid_charge(request)

            if event_type == "charge:failed":
                if invoice.status == Invoice.Status.FULFILLED:
                    return self.handle_failed_charge(request)
                return Response(status=status.HTTP_200_OK)

            # Unknown or unhandled event type
            return Response(status=status.HTTP_200_OK)
        except ValidationException:
            raise
        except PaymentException:
            raise
        except Exception as e:
            # Try to get invoice to send error email
            try:
                event_data = request.data.get("event", {})
                charge_data = event_data.get("data", {})
                charge_id = charge_data.get("id")
                invoice = Invoice.objects.filter(coinbase_charge_id=charge_id).first()

                if invoice:
                    tasks.send_coinbase_error_email.delay(
                        invoice_id=invoice.id,
                        error_type="webhook_error",
                        error_summary=str(e)[:200],
                    )
            except Exception:
                pass

            raise ValidationException(f"Webhook processing failed: {str(e)}", code=500, slug="webhook-error")


class RenewSubscriptionView(APIView):
    """
    Renewal view for subscriptions, called from the renew view in the frontend.
    """

    def post(self, request):
        lang = get_user_language(request)
        settings = get_user_settings(request.user.id)
        subscription_id = request.data.get("subscription")
        payment_method_id = request.data.get("payment_method_id")

        if not payment_method_id:
            raise ValidationException(
                translation(lang, en="Payment method is required", es="El método de pago es requerido"),
                slug="payment-method-required",
                code=404,
            )

        if not subscription_id:
            raise ValidationException(
                translation(lang, en="Subscription is required", es="La suscripción es requerida"),
                slug="subscription-required",
                code=400,
            )

        subscription = Subscription.objects.filter(id=subscription_id, user=request.user).first()

        if not subscription:
            raise ValidationException(
                translation(lang, en="Subscription not found", es="Suscripción no encontrada"),
                slug="subscription-not-found",
                code=404,
            )

        utc_now = timezone.now()

        if subscription.status in [
            Subscription.Status.CANCELLED,
            Subscription.Status.EXPIRED,
            Subscription.Status.DEPRECATED,
        ]:
            raise ValidationException(
                translation(
                    lang,
                    en=f"Cannot renew: subscription is {subscription.status.lower()}",
                    es=f"No se puede renovar: la suscripción está {subscription.status.lower()}",
                ),
                slug="subscription-not-renewable",
                code=400,
            )

        if subscription.plans.filter(status=Plan.Status.DISCONTINUED).exists():
            raise ValidationException(
                translation(
                    lang,
                    en="This plan has been discontinued. We will send you the migrating options soon.",
                    es="Este plan ha sido discontinuado. Te enviaremos las opciones de migración pronto.",
                ),
                slug="plan-discontinued",
                code=400,
            )

        if subscription.valid_until and subscription.valid_until < utc_now:
            raise ValidationException(
                translation(
                    lang,
                    en="This subscription has expired permanently",
                    es="Esta suscripción ha expirado permanentemente",
                ),
                slug="subscription-expired-permanently",
                code=400,
            )

        payment_settings = AcademyPaymentSettings.objects.filter(academy=subscription.academy).first()
        if not payment_settings or not payment_settings.early_renewal_window_days:
            raise ValidationException(
                translation(
                    lang,
                    en="Academy payment settings not configured. Please contact support.",
                    es="Configuración de pagos de la academia no configurada. Por favor contacta a soporte.",
                ),
                slug="payment-settings-not-configured",
                code=500,
            )

        early_renewal_window_days = payment_settings.early_renewal_window_days

        renewal_window_start = subscription.next_payment_at - timedelta(days=early_renewal_window_days)
        if utc_now < subscription.next_payment_at:
            if early_renewal_window_days == 0:
                raise ValidationException(
                    translation(
                        lang,
                        en=f"Cannot renew before payment due date. Your next payment is due on {subscription.next_payment_at.strftime('%B %d, %Y')}.",
                        es=f"No se puede renovar antes de la fecha de vencimiento. Tu próximo pago vence el {subscription.next_payment_at.strftime('%B %d, %Y')}.",
                    ),
                    slug="no-early-renewal-allowed",
                    code=400,
                )

            if utc_now < renewal_window_start:
                raise ValidationException(
                    translation(lang, en="Too early to renew", es="Muy temprano para renovar"),
                    slug="too-early-to-renew",
                    code=400,
                )

        if utc_now <= subscription.next_payment_at or subscription.status == Subscription.Status.PAYMENT_ISSUE:
            check_until = (
                utc_now if subscription.status == Subscription.Status.PAYMENT_ISSUE else subscription.next_payment_at
            )

            recent_payment = (
                subscription.invoices.filter(
                    status="FULFILLED",
                    bag__was_delivered=False,
                    paid_at__gte=renewal_window_start,
                    paid_at__lte=check_until,
                )
                .order_by("-paid_at")
                .first()
            )

            if recent_payment:
                raise ValidationException(
                    translation(
                        lang,
                        en=f"This subscription was already renewed on {recent_payment.paid_at.strftime('%B %d, %Y')}. "
                        f"Your next payment is due on {subscription.next_payment_at.strftime('%B %d, %Y')}.",
                        es=f"Esta suscripción ya fue renovada el {recent_payment.paid_at.strftime('%B %d, %Y')}. "
                        f"Tu próximo pago vence el {subscription.next_payment_at.strftime('%B %d, %Y')}.",
                    ),
                    slug="already-renewed",
                    code=400,
                )

        try:
            with transaction.atomic():
                plan = subscription.plans.first()

                existing_bag = (
                    Bag.objects.filter(
                        user=subscription.user,
                        status="RENEWAL",
                        plans=plan,
                        amount_per_month=plan.price_per_month if plan else 0,
                        amount_per_quarter=plan.price_per_quarter if plan else 0,
                        amount_per_half=plan.price_per_half if plan else 0,
                        amount_per_year=plan.price_per_year if plan else 0,
                        was_delivered=False,
                        created_at__gte=utc_now - timedelta(hours=24),
                    )
                    .order_by("-created_at")
                    .first()
                )

                bag = existing_bag or actions.get_bag_from_subscription(subscription, settings)

                if not bag:
                    raise ValidationException(
                        translation(lang, en="Error getting bag", es="Error al obtener la bolsa"),
                        slug="error-getting-bag",
                        code=404,
                    )

                original_price = actions.get_amount_by_chosen_period(bag, bag.chosen_period, lang)
                amount = original_price

                coupons = bag.coupons.all()
                if coupons:
                    amount = actions.get_discounted_price(amount, list(coupons))

                selected_payment_method = PaymentMethod.objects.filter(
                    Q(academy=subscription.academy) | Q(academy__isnull=True),
                    id=payment_method_id,
                ).first()

                if not selected_payment_method:
                    raise ValidationException(
                        translation(
                            lang,
                            en="Payment method not found",
                            es="Método de pago no encontrado",
                            slug="payment-method-not-found",
                        ),
                        code=404,
                    )

                validate_payment_method_for_checkout(selected_payment_method, bag, lang)

                stripe_payment_method_types = selected_payment_method.get_stripe_payment_method_types()
                if stripe_payment_method_types:
                    if amount < 0.50:
                        raise ValidationException(
                            translation(
                                lang, en="Amount is too low", es="El monto es muy bajo", slug="amount-is-too-low"
                            ),
                            code=400,
                        )

                    return_url = request.data.get("return_url")
                    cancel_url = request.data.get("cancel_url")

                    if not return_url:
                        raise ValidationException(
                            translation(
                                lang,
                                en="Return url is required",
                                es="Return url es requerido",
                                slug="return-url-required",
                            ),
                            code=400,
                        )

                    if not cancel_url:
                        raise ValidationException(
                            translation(
                                lang,
                                en="Cancel url is required",
                                es="Cancel url es requerido",
                                slug="cancel-url-required",
                            ),
                            code=400,
                        )

                    s = Stripe(academy=subscription.academy)
                    s.set_language(lang)

                    metadata = {
                        "bag_id": str(bag.id),
                        "subscription_id": str(subscription.id),
                        "payment_method_id": str(selected_payment_method.id),
                        "amount": str(amount),
                        "original_price": str(original_price),
                        "chosen_period": bag.chosen_period or "",
                        "how_many_installments": "0",
                        "fulfillment_snapshot": json.dumps(
                            {
                                "plan_ids": list(bag.plans.values_list("id", flat=True)),
                                "plan_addon_ids": list(bag.plan_addons.values_list("id", flat=True)),
                                "coupon_ids": list(bag.coupons.values_list("id", flat=True)),
                            },
                            separators=(",", ":"),
                        ),
                    }

                    session_id, checkout_url = s.create_checkout_session(
                        user=request.user,
                        bag=bag,
                        amount=amount,
                        currency=bag.currency.code,
                        payment_method_types=stripe_payment_method_types,
                        success_url=return_url,
                        cancel_url=cancel_url,
                        metadata=metadata,
                    )

                    subscription.externally_managed = True
                    subscription.save()

                    return Response(
                        {"checkout_url": checkout_url, "session_id": session_id},
                        status=status.HTTP_201_CREATED,
                    )

                if selected_payment_method.is_crypto:
                    return_url = request.data.get("return_url")

                    coinbase = CoinbaseCommerce(academy=subscription.academy)
                    coinbase.set_language(lang)
                    charge = coinbase.create_charge(
                        bag=bag,
                        amount=amount,
                        metadata={
                            "bag_id": bag.id,
                            "user_id": request.user.id,
                            "amount": str(amount),
                            "chosen_period": bag.chosen_period,
                            "is_recurrent": True,
                            "subscription_id": subscription.id,
                            "user_email": request.user.email,
                        },
                        return_url=return_url,
                    )

                    subscription.externally_managed = True
                    subscription.save()

                    return Response(
                        {
                            "hosted_url": charge["hosted_url"],
                            "charge_id": charge["id"],
                        },
                        status=status.HTTP_200_OK,
                    )

                if selected_payment_method.is_credit_card:
                    try:
                        s = Stripe(academy=subscription.academy)
                        s.set_language(lang)
                        invoice = s.pay(
                            request.user,
                            bag,
                            amount,
                            currency=bag.currency or subscription.academy.main_currency,
                        )
                    except Exception:
                        raise ValidationException(
                            translation(lang, en="Error paying with Stripe", es="Error al pagar con Stripe"),
                            slug="error-paying-with-stripe",
                            code=500,
                        )

                    subscription.invoices.add(invoice)
                    subscription.externally_managed = False
                    subscription.save()

                    should_charge_now = (
                        utc_now >= subscription.next_payment_at
                        and subscription.status == Subscription.Status.PAYMENT_ISSUE
                    )

                    if should_charge_now:
                        transaction.on_commit(lambda: tasks.charge_subscription.delay(subscription.id))

                    serializer = GetInvoiceSerializer(invoice, many=False)

                    tasks_activity.add_activity.delay(
                        request.user.id,
                        "checkout_completed",
                        related_type="payments.Invoice",
                        related_id=serializer.instance.id,
                    )

                    data = serializer.data
                    if coupons:
                        serializer = GetCouponSerializer(coupons, many=True)
                        data["coupons"] = serializer.data

                    return Response(data, status=201)

                raise ValidationException(
                    translation(
                        lang,
                        en="Payment method not supported",
                        es="Método de pago no soportado",
                        slug="payment-method-not-supported",
                    ),
                    code=400,
                )
        except ValidationException:
            raise
        except Exception as e:
            raise ValidationException(
                translation(lang, en=f"Payment failed: {str(e)}", es=f"Pago falló: {str(e)}"),
                slug="payment-failed",
                code=500,
            )


class RenewPlanFinancingView(APIView):
    """
    Renewal view for plan financings.
    Supports both Stripe (synchronous) and Coinbase (asynchronous) payments.
    """

    def post(self, request):
        lang = get_user_language(request)
        settings = get_user_settings(request.user.id)
        plan_financing_id = request.data.get("planfinancing")
        payment_method_id = request.data.get("payment_method_id")

        if not payment_method_id:
            raise ValidationException(
                translation(lang, en="Payment method is required", es="El método de pago es requerido"),
                slug="payment-method-required",
                code=400,
            )

        if not plan_financing_id:
            raise ValidationException(
                translation(
                    lang,
                    en="Plan financing is required",
                    es="El financiamiento es requerido",
                ),
                slug="planfinancing-required",
                code=400,
            )

        plan_financing = PlanFinancing.objects.filter(id=plan_financing_id, user=request.user).first()

        if not plan_financing:
            raise ValidationException(
                translation(lang, en="Plan financing not found", es="Financiamiento no encontrado"),
                slug="plan-financing-not-found",
                code=404,
            )

        utc_now = timezone.now()

        statuses = [
            PlanFinancing.Status.ERROR,
            PlanFinancing.Status.ACTIVE,
            PlanFinancing.Status.PAYMENT_ISSUE,
            PlanFinancing.Status.FULLY_PAID,
        ]

        no_charge_statuses = [
            PlanFinancing.Status.CANCELLED,
            PlanFinancing.Status.DEPRECATED,
            PlanFinancing.Status.EXPIRED,
        ]

        if plan_financing.status in no_charge_statuses:
            raise ValidationException(
                translation(
                    lang,
                    en=f"Cannot renew: plan financing is {plan_financing.status.lower()}",
                    es=f"No se puede renovar: el financiamiento está {plan_financing.status.lower()}",
                ),
                slug="plan-financing-not-renewable",
                code=400,
            )

        if plan_financing.plans.filter(status=Plan.Status.DISCONTINUED).exists():
            raise ValidationException(
                translation(
                    lang,
                    en="This plan has been discontinued. We will send you the migrating options soon.",
                    es="Este plan ha sido discontinuado. Te enviaremos las opciones de migración pronto.",
                ),
                slug="plan-discontinued",
                code=400,
            )

        if plan_financing.status in statuses and (
            plan_financing.plan_expires_at < utc_now and plan_financing.valid_until < utc_now
        ):
            raise ValidationException(
                translation(
                    lang,
                    en="Plan financing with id {plan_financing_id} has expired permanently",
                    es="El financiamiento con id {plan_financing_id} ha expirado permanentemente",
                ),
                slug="plan-financing-expired-permanently",
                code=400,
            )

        payment_settings = AcademyPaymentSettings.objects.filter(academy=plan_financing.academy).first()
        if not payment_settings:
            raise ValidationException(
                translation(
                    lang,
                    en="Academy payment settings not configured. Please contact support.",
                    es="Configuración de pagos de la academia no configurada. Por favor contacta a soporte.",
                ),
                slug="payment-settings-not-configured",
                code=500,
            )

        early_renewal_window_days = payment_settings.early_renewal_window_days

        renewal_window_start = plan_financing.next_payment_at - timedelta(days=early_renewal_window_days)

        if utc_now < plan_financing.next_payment_at:
            if early_renewal_window_days == 0:
                raise ValidationException(
                    translation(
                        lang,
                        en=f"Cannot renew before payment due date. Your next payment is due on {plan_financing.next_payment_at.strftime('%B %d, %Y')}.",
                        es=f"No se puede renovar antes de la fecha de vencimiento. Tu próximo pago vence el {plan_financing.next_payment_at.strftime('%B %d, %Y')}.",
                    ),
                    slug="no-early-renewal-allowed",
                    code=400,
                )

            if utc_now < renewal_window_start:
                raise ValidationException(
                    translation(
                        lang,
                        en="Too early to renew",
                        es="Muy temprano para renovar",
                    ),
                    slug="too-early-to-renew",
                    code=400,
                )

        invoices = plan_financing.invoices.order_by("created_at")
        first_invoice = invoices.first()

        if first_invoice is None:
            raise ValidationException(
                translation(
                    lang,
                    en=f"No invoices found for plan financing with id {plan_financing_id}",
                    es=f"No se encontraron facturas para el financiamiento con id {plan_financing_id}",
                ),
                slug="no-invoices-found-for-plan-financing",
                code=404,
            )

        if utc_now <= plan_financing.next_payment_at or plan_financing.status == PlanFinancing.Status.PAYMENT_ISSUE:
            check_until = (
                utc_now
                if plan_financing.status == PlanFinancing.Status.PAYMENT_ISSUE
                else plan_financing.next_payment_at
            )

            # Look for FULFILLED payments within the renewal window
            recent_payment = (
                plan_financing.invoices.filter(
                    status="FULFILLED",
                    paid_at__gte=renewal_window_start,
                    paid_at__lte=check_until,
                )
                .order_by("-paid_at")
                .first()
            )

            if recent_payment:
                raise ValidationException(
                    translation(
                        lang,
                        en=f"This installment was already paid on {recent_payment.paid_at.strftime('%B %d, %Y')}. "
                        f"Your next payment is due on {plan_financing.next_payment_at.strftime('%B %d, %Y')}.",
                        es=f"Esta cuota ya fue pagada el {recent_payment.paid_at.strftime('%B %d, %Y')}. "
                        f"Tu próximo pago vence el {plan_financing.next_payment_at.strftime('%B %d, %Y')}.",
                    ),
                    slug="already-renewed",
                    code=400,
                )

        installments = first_invoice.bag.how_many_installments
        remaining_installments = installments - invoices.count()
        if remaining_installments == 0:
            raise ValidationException(
                translation(lang, en="All installments have been paid", es="Todas las cuotas han sido pagadas"),
                slug="all-installments-paid",
                code=400,
            )

        # Derive the display price per installment from the first invoice amount, but exclude reward coupons
        amount = first_invoice.amount
        coupons = first_invoice.bag.coupons.all() if first_invoice.bag else []

        reward_coupons = [
            coupon
            for coupon in coupons
            if coupon and coupon.allowed_user_id is not None and coupon.referral_type == Coupon.Referral.NO_REFERRAL
        ]

        for coupon in reward_coupons:
            v = coupon.discount_value or 0

            if coupon.discount_type == Coupon.Discount.PERCENT_OFF:
                factor = 1 - v
                if factor > 0:
                    amount /= factor
            elif coupon.discount_type == Coupon.Discount.FIXED_PRICE:
                amount += v

        try:
            with transaction.atomic():
                selected_payment_method = PaymentMethod.objects.filter(
                    Q(academy=plan_financing.academy) | Q(academy__isnull=True),
                    id=payment_method_id,
                ).first()

                if not selected_payment_method:
                    raise ValidationException(
                        translation(
                            lang,
                            en="Payment method not found",
                            es="Método de pago no encontrado",
                            slug="payment-method-not-found",
                        ),
                        code=404,
                    )

                if selected_payment_method.is_financing_managed_by_provider:
                    raise ValidationException(
                        translation(
                            lang,
                            en="Payment method not supported for plan financing renewal",
                            es="Método de pago no soportado para renovación de financiamiento",
                            slug="payment-method-not-supported",
                        ),
                        code=400,
                    )

                stripe_payment_method_types = selected_payment_method.get_stripe_payment_method_types()
                if stripe_payment_method_types:
                    bag = actions.get_bag_from_plan_financing(plan_financing, settings)

                    if not bag:
                        raise ValidationException(
                            translation(lang, en="Error getting bag", es="Error al obtener la bolsa"),
                            slug="error-getting-bag",
                            code=404,
                        )

                    validate_payment_method_for_checkout(selected_payment_method, bag, lang)

                    if amount < 0.50:
                        raise ValidationException(
                            translation(
                                lang, en="Amount is too low", es="El monto es muy bajo", slug="amount-is-too-low"
                            ),
                            code=400,
                        )

                    return_url = request.data.get("return_url")
                    cancel_url = request.data.get("cancel_url")

                    if not return_url:
                        raise ValidationException(
                            translation(
                                lang,
                                en="Return url is required",
                                es="Return url es requerido",
                                slug="return-url-required",
                            ),
                            code=400,
                        )

                    if not cancel_url:
                        raise ValidationException(
                            translation(
                                lang,
                                en="Cancel url is required",
                                es="Cancel url es requerido",
                                slug="cancel-url-required",
                            ),
                            code=400,
                        )

                    s = Stripe(academy=plan_financing.academy)
                    s.set_language(lang)

                    metadata = {
                        "bag_id": str(bag.id),
                        "plan_financing_id": str(plan_financing.id),
                        "payment_method_id": str(selected_payment_method.id),
                        "amount": str(amount),
                        "original_price": str(first_invoice.amount),
                        "chosen_period": bag.chosen_period or "",
                        "how_many_installments": "0",
                        "fulfillment_snapshot": json.dumps(
                            {
                                "plan_ids": list(bag.plans.values_list("id", flat=True)),
                                "plan_addon_ids": list(bag.plan_addons.values_list("id", flat=True)),
                                "coupon_ids": list(bag.coupons.values_list("id", flat=True)),
                            },
                            separators=(",", ":"),
                        ),
                    }

                    session_id, checkout_url = s.create_checkout_session(
                        user=request.user,
                        bag=bag,
                        amount=amount,
                        currency=bag.currency.code,
                        payment_method_types=stripe_payment_method_types,
                        success_url=return_url,
                        cancel_url=cancel_url,
                        metadata=metadata,
                    )

                    plan_financing.externally_managed = True
                    plan_financing.save()

                    return Response(
                        {"checkout_url": checkout_url, "session_id": session_id},
                        status=status.HTTP_201_CREATED,
                    )

                if selected_payment_method.is_crypto:
                    existing_bag = (
                        Bag.objects.filter(
                            user=plan_financing.user,
                            status="RENEWAL",
                            plans=plan_financing.plans.first(),
                            amount_per_month=plan_financing.plans.first().price_per_month,
                            amount_per_quarter=plan_financing.plans.first().price_per_quarter,
                            amount_per_half=plan_financing.plans.first().price_per_half,
                            amount_per_year=plan_financing.plans.first().price_per_year,
                            was_delivered=False,
                            created_at__gte=utc_now - timedelta(hours=24),
                        )
                        .order_by("-created_at")
                        .first()
                    )

                    if existing_bag:
                        bag = existing_bag
                    else:
                        bag = actions.get_bag_from_plan_financing(plan_financing, settings)

                    if not bag:
                        raise ValidationException(
                            translation(lang, en="Error getting bag", es="Error al obtener la bolsa"),
                            slug="error-getting-bag",
                            code=404,
                        )

                    validate_payment_method_for_checkout(selected_payment_method, bag, lang)

                    return_url = request.data.get("return_url")

                    coinbase = CoinbaseCommerce(academy=plan_financing.academy)
                    coinbase.set_language(lang)
                    charge = coinbase.create_charge(
                        bag=bag,
                        amount=amount,
                        metadata={
                            "bag_id": bag.id,
                            "user_id": request.user.id,
                            "amount": str(amount),
                            "chosen_period": bag.chosen_period,
                            "is_recurrent": True,
                            "plan_financing_id": plan_financing.id,
                            "user_email": request.user.email,
                        },
                        return_url=return_url,
                    )

                    plan_financing.externally_managed = True
                    plan_financing.save()

                    return Response(
                        {
                            "hosted_url": charge["hosted_url"],
                            "charge_id": charge["id"],
                        },
                        status=status.HTTP_200_OK,
                    )

                if selected_payment_method.is_credit_card:
                    bag = actions.get_bag_from_plan_financing(plan_financing, settings)

                    validate_payment_method_for_checkout(selected_payment_method, bag, lang)

                    s = Stripe(academy=plan_financing.academy)
                    s.set_language(lang)

                    invoice = s.pay(
                        request.user, bag, amount, currency=bag.currency or plan_financing.academy.main_currency
                    )

                    plan_financing.invoices.add(invoice)
                    plan_financing.externally_managed = False
                    plan_financing.save()

                    # Determine if charge_plan_financing should be called immediately
                    should_charge_now = (
                        utc_now >= plan_financing.next_payment_at
                        and plan_financing.status == PlanFinancing.Status.PAYMENT_ISSUE
                    )

                    if should_charge_now:
                        transaction.on_commit(lambda: tasks.charge_plan_financing.delay(plan_financing.id))

                    serializer = GetInvoiceSerializer(invoice, many=False)

                    tasks_activity.add_activity.delay(
                        request.user.id,
                        "checkout_completed",
                        related_type="payments.Invoice",
                        related_id=serializer.instance.id,
                    )

                    return Response(serializer.data, status=201)

                raise ValidationException(
                    translation(
                        lang,
                        en="Payment method not supported",
                        es="Método de pago no soportado",
                        slug="payment-method-not-supported",
                    ),
                    code=400,
                )

        except ValidationException:
            raise
        except Exception as e:
            raise ValidationException(
                translation(lang, en=f"Payment failed: {str(e)}", es=f"Pago falló: {str(e)}"),
                slug="payment-failed",
                code=500,
            )


class AcademyPlanSubscriptionView(APIView):
    """
    Staff POST to assign a plan financing. Optional body field ``created_by_admin``
    (boolean, default true) is stored on the PlanFinancing and is the only runtime
    signal that staff created it. Proof of payment is not used to infer this.
    """

    extensions = APIViewExtensions(sort="-id", paginate=True)

    @capable_of("crud_subscription")
    def post(self, request, plan_slug: str, academy_id: int):
        lang = get_user_language(request)
        proof = actions.validate_and_create_proof_of_payment(request, request.user, academy_id, lang)

        request.data["plans"] = [plan_slug]

        try:
            invoice, coupons = actions.validate_and_create_subscriptions(request, request.user, proof, academy_id, lang)

        except Exception as e:
            proof.delete()
            raise e

        s1 = GetInvoiceSerializer(invoice, many=False)
        s2 = GetCouponSerializer(coupons, many=True)

        data = s1.data
        data["coupons"] = s2.data

        return Response(data)


class AcademyGrantConsumableView(APIView):
    """
    Academy-only POST to grant consumables to a user.
    Requires crud_consumable, proof of payment (file or reference), and a non-card/non-crypto payment method.
    """

    @capable_of("crud_consumable")
    def post(self, request, academy_id=None):
        lang = get_user_language(request)
        proof = actions.validate_and_create_proof_of_payment(request, request.user, academy_id, lang)
        try:
            invoice = actions.grant_consumables_for_user(request, proof, academy_id, lang)
        except Exception as e:
            proof.delete()
            raise e
        serializer = GetInvoiceSerializer(invoice, many=False)
        return Response(serializer.data, status=status.HTTP_201_CREATED)


class AcademyStudentDepositView(APIView):
    """
    Academy-only POST to register a manual payment and apply it toward a plan financing installment.

    ``amount`` can be any positive value:
    - Equal to monthly_price: closes the current installment.
    - Greater than monthly_price: closes the installment and records the surplus as credit.
    - Less than monthly_price: records partial credit; the installment is NOT closed and a warning
      is returned indicating that the full amount must be paid before next_payment_at.

    On the last installment, overpayment is rejected with a validation error.
    """

    @capable_of("crud_subscription")
    def post(self, request, academy_id=None):
        lang = get_user_language(request)
        proof = actions.validate_and_create_proof_of_payment(request, request.user, academy_id, lang)
        try:
            result = actions.register_student_deposit(request, proof, academy_id, lang)
        except Exception as e:
            proof.delete()
            raise e

        alloc = result.allocation
        credit_entry_data = None
        if alloc.credit_entry_type is not None:
            credit_entry_data = {
                "amount": alloc.credit_entry_amount,
                "entry_type": alloc.credit_entry_type,
            }

        response_data = {
            "invoice": GetInvoiceSmallSerializer(result.invoice, many=False).data,
            "installment_applied": alloc.installment_applied,
            "credit_entry": credit_entry_data,
            "credit_entries": alloc.credit_entries,
            "credit_added": alloc.credit_added,
            "credit_consumed": alloc.credit_consumed,
            "credit_balance": result.credit_balance,
            "remaining_installments": result.remaining_installments,
            "warning": result.warning,
        }
        return Response(response_data, status=status.HTTP_201_CREATED)


class CurrencyView(APIView):
    """
    Get all available currencies.
    """

    extensions = APIViewExtensions(sort="code", paginate=True)
    permission_classes = [AllowAny]

    def get(self, request, currency_code=None):
        """
        Get currency or list of currencies.

        Query parameters:
        - code: Filter by currency code (e.g., USD, EUR)
        - name: Filter by currency name
        """
        handler = self.extensions(request)
        lang = get_user_language(request)

        # If specific currency code is requested
        if currency_code:
            currency = Currency.objects.filter(code=currency_code.upper()).first()
            if not currency:
                raise ValidationException(
                    translation(
                        lang,
                        en="Currency not found",
                        es="Moneda no encontrada",
                        slug="currency-not-found",
                    ),
                    code=404,
                )
            serializer = GetCurrencySerializer(currency, many=False)
            return Response(serializer.data)

        # List currencies with optional filters
        query = handler.lookup.build(
            lang,
            strings={
                "exact": ["code"],
                "icontains": ["name"],
            },
        )

        currencies = Currency.objects.filter(query)
        currencies = handler.queryset(currencies)
        serializer = GetCurrencySerializer(currencies, many=True)

        return handler.response(serializer.data)


class PaymentMethodView(APIView):
    extensions = APIViewExtensions(sort="-id", paginate=True)
    permission_classes = [AllowAny]

    def get(self, request):
        handler = self.extensions(request)
        lang = get_user_language(request)

        # Define the custom filter function for country_code
        def country_code_filter(value: str):
            if not value:
                return Q()
            return Q(included_country_codes__exact="") | Q(included_country_codes__icontains=value)

        query = handler.lookup.build(
            lang,
            strings={
                "exact": [
                    "currency_code",
                    "lang",
                    "academy_id",
                    "visibility",
                ],
            },
            # Use the custom field handler
            custom_fields={"country_code": country_code_filter},
        )

        items = PaymentMethod.objects.filter(query).prefetch_related("plans")

        if plan_slug := request.GET.get("plan"):
            plan = Plan.objects.filter(slug=plan_slug).first()
            if not plan:
                raise ValidationException(
                    translation(lang, en="Plan not found", es="No existe el Plan", slug="not-found"),
                    code=404,
                )

            # PaymentMethod.plans empty means all plans; otherwise only list methods linked to this plan.
            items = (
                items.annotate(_plan_count=Count("plans", distinct=True))
                .filter(Q(_plan_count=0) | Q(plans=plan))
                .distinct()
            )

            # Prefer plan-specific methods over generics with the same title for this academy.
            rows = list(items.values("id", "title", "academy_id", "_plan_count"))
            groups: dict[tuple[str, int | None], list[dict]] = {}
            for row in rows:
                key = (row["title"].lower(), row["academy_id"])
                groups.setdefault(key, []).append(row)

            keep_ids: set[int] = set()
            for group_rows in groups.values():
                has_specific = any(r["_plan_count"] > 0 for r in group_rows)
                for r in group_rows:
                    if has_specific and r["_plan_count"] == 0:
                        continue
                    keep_ids.add(r["id"])

            items = items.filter(id__in=keep_ids)

        items = handler.queryset(items)
        serializer = GetPaymentMethod(items, many=True)

        return handler.response(serializer.data)


class AcademyPaymentMethodView(APIView):
    extensions = APIViewExtensions(sort="-id", paginate=True)

    @capable_of("read_paymentmethod")
    def get(self, request, paymentmethod_id=None, academy_id=None):
        """
        Get payment methods for the academy.
        Returns both academy-specific and global payment methods (where academy=null).
        """
        handler = self.extensions(request)
        lang = get_user_language(request)

        if paymentmethod_id:
            # Get specific payment method
            method = (
                PaymentMethod.objects.filter(Q(academy__id=academy_id) | Q(academy__isnull=True), id=paymentmethod_id)
                .prefetch_related("plans")
                .first()
            )

            if not method:
                raise ValidationException(
                    translation(
                        lang,
                        en="Payment method not found",
                        es="Método de pago no encontrado",
                        slug="payment-method-not-found",
                    ),
                    code=404,
                )

            serializer = GetPaymentMethod(method, many=False)
            return Response(serializer.data)

        # List payment methods for this academy and global ones
        items = PaymentMethod.objects.filter(Q(academy__id=academy_id) | Q(academy__isnull=True)).prefetch_related(
            "plans"
        )

        # Optional filters
        visibility = request.GET.get("visibility")
        if visibility:
            items = items.filter(visibility=visibility)

        currency_code = request.GET.get("currency_code")
        if currency_code:
            items = items.filter(currency__code__iexact=currency_code)

        lang_filter = request.GET.get("lang")
        if lang_filter:
            items = items.filter(lang=lang_filter)

        deprecated = request.GET.get("deprecated")
        if deprecated is not None:
            items = items.filter(deprecated=deprecated.lower() in ["true", "1", "yes"])

        items = handler.queryset(items)
        serializer = GetPaymentMethod(items, many=True)

        return handler.response(serializer.data)

    @capable_of("crud_paymentmethod")
    def post(self, request, academy_id):
        academy = Academy.objects.filter(id=academy_id).first()

        serializer = PaymentMethodSerializer(data={**request.data, "academy": academy.id})
        if serializer.is_valid():
            serializer.save(academy=academy)
            return Response(serializer.data, status=status.HTTP_201_CREATED)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    @capable_of("crud_paymentmethod")
    def put(self, request, academy_id, paymentmethod_id):
        lang = get_user_language(request)
        method = PaymentMethod.objects.filter(id=paymentmethod_id, academy__id=academy_id).first()
        if not method:
            raise ValidationException(
                translation(
                    lang,
                    en="Payment method not found for this academy",
                    es="Método de pago no encontrado para esta academia",
                    slug="payment-method-not-found",
                ),
                code=404,
            )

        serializer = PaymentMethodSerializer(method, data=request.data, partial=True)
        if serializer.is_valid():
            serializer.save()
            return Response(serializer.data, status=status.HTTP_200_OK)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    @capable_of("crud_paymentmethod")
    def delete(self, request, academy_id, paymentmethod_id):
        lang = get_user_language(request)
        method = PaymentMethod.objects.filter(id=paymentmethod_id, academy__id=academy_id).first()
        if not method:
            raise ValidationException(
                translation(
                    lang,
                    en="Payment method not found for this academy",
                    es="Método de pago no encontrado para esta academia",
                    slug="payment-method-not-found",
                ),
                code=404,
            )

        method.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class AcademyPlanServiceItemView(APIView):
    extensions = APIViewExtensions(sort="-id", paginate=True)

    @capable_of("crud_plan")
    def post(self, request, academy_id=None):
        logger.info(f"AcademyPlanServiceItemView.post called by user {request.user.id}")
        lang = get_user_language(request)
        handler = self.extensions(request)

        try:
            request_data = request.data
        except Exception as e:
            raise ValidationException(
                translation(
                    lang,
                    en=f"Invalid JSON format: {str(e)}",
                    es=f"Formato JSON inválido: {str(e)}",
                    slug="invalid-json-format",
                ),
                code=400,
            )

        plan = request_data.get("plan")
        if not plan:
            raise ValidationException(
                translation(
                    lang,
                    en="plan is required",
                    es="plan es requerido",
                    slug="plan-required",
                ),
                code=400,
            )

        plan_kwargs = {}
        if plan and isinstance(plan, int):
            plan_kwargs["id"] = plan
        elif plan and isinstance(plan, str):
            plan_kwargs["slug"] = plan

        plan = Plan.objects.filter(**plan_kwargs).first()

        if not plan:
            raise ValidationException(
                translation(
                    lang,
                    en="Plan not found",
                    es="Plan no encontrado",
                    slug="plan-not-found",
                ),
                code=404,
            )

        service_item = request_data.get("service_item")
        if not service_item:
            raise ValidationException(
                translation(
                    lang,
                    en="service_item_id(s) is required",
                    es="service_item_id(s) es requerido",
                    slug="service-item-required",
                ),
                code=400,
            )

        # Handle different input formats for service_item
        if isinstance(service_item, int):
            service_item_ids = [service_item]
        elif isinstance(service_item, str):
            if "," in service_item:
                service_item_ids = [int(x.strip()) for x in service_item.split(",") if x.strip().isdigit()]
            else:
                service_item_ids = [int(service_item)]
        elif isinstance(service_item, list):
            # Validate that list doesn't contain null values
            if None in service_item or any(x is None for x in service_item):
                raise ValidationException(
                    translation(
                        lang,
                        en="service_item array cannot contain null values. Use an empty array [] or omit the field if you don't want to add service items.",
                        es="El array service_item no puede contener valores null. Use un array vacío [] u omita el campo si no desea agregar service items.",
                        slug="service-item-contains-null",
                    ),
                    code=400,
                )

            # Validate that all items are valid integers
            service_item_ids = []
            for x in service_item:
                try:
                    service_item_ids.append(int(x))
                except (ValueError, TypeError):
                    raise ValidationException(
                        translation(
                            lang,
                            en=f"Invalid service_item value: {x}. All values must be valid integers.",
                            es=f"Valor service_item inválido: {x}. Todos los valores deben ser enteros válidos.",
                            slug="invalid-service-item-value",
                        ),
                        code=400,
                    )
        else:
            raise ValidationException(
                translation(
                    lang,
                    en="service_item must be an integer, string, or list",
                    es="service_item debe ser un entero, cadena o lista",
                    slug="invalid-service-item-format",
                ),
                code=400,
            )

        service_items = ServiceItem.objects.filter(id__in=service_item_ids)
        if len(service_items) != len(service_item_ids):
            found_ids = [item.id for item in service_items]
            missing_ids = [id for id in service_item_ids if id not in found_ids]
            raise ValidationException(
                translation(
                    lang,
                    en=f"Service items not found: {missing_ids}",
                    es=f"Service items no encontrados: {missing_ids}",
                    slug="service-item-not-found",
                ),
                code=404,
            )

        created_items = []
        for service_item in service_items:
            psi, created = PlanServiceItem.objects.get_or_create(plan=plan, service_item=service_item)
            created_items.append(
                {"plan_service_item_id": psi.id, "service_item_id": service_item.id, "created": created}
            )

        return handler.response(
            {
                "status": "ok",
                "created_items": created_items,
                "total_created": len([item for item in created_items if item["created"]]),
            }
        )

    @capable_of("crud_plan")
    def delete(self, request, academy_id=None):
        lang = get_user_language(request)
        handler = self.extensions(request)

        try:
            request_data = request.data
        except Exception as e:
            raise ValidationException(
                translation(
                    lang,
                    en=f"Invalid JSON format: {str(e)}",
                    es=f"Formato JSON inválido: {str(e)}",
                    slug="invalid-json-format",
                ),
                code=400,
            )

        plan_service_item = request_data.get("plan_service_item")
        if not plan_service_item:
            raise ValidationException(
                translation(
                    lang,
                    en="plan_service_item_id(s) is required",
                    es="plan_service_item_id(s) es requerido",
                    slug="plan-service-item-id-required",
                ),
                code=400,
            )

        if isinstance(plan_service_item, int):
            plan_service_item_ids = [plan_service_item]
        elif isinstance(plan_service_item, str):
            if "," in plan_service_item:
                plan_service_item_ids = [int(x.strip()) for x in plan_service_item.split(",") if x.strip().isdigit()]
            else:
                plan_service_item_ids = [int(plan_service_item)]

        plan_service_items = PlanServiceItem.objects.filter(id__in=plan_service_item_ids)
        if len(plan_service_items) != len(plan_service_item_ids):
            found_ids = [item.id for item in plan_service_items]
            missing_ids = [id for id in plan_service_item_ids if id not in found_ids]
            raise ValidationException(
                translation(
                    lang,
                    en=f"Plan service items not found: {missing_ids}",
                    es=f"Plan service items no encontrados: {missing_ids}",
                    slug="plan-service-item-not-found",
                ),
                code=404,
            )

        deleted_count = plan_service_items.count()
        plan_service_items.delete()

        return handler.response(
            {"status": "ok", "deleted": True, "deleted_count": deleted_count, "deleted_ids": plan_service_item_ids}
        )


class AcademyPlanSpecificServiceItemView(APIView):
    @capable_of("crud_plan")
    def delete(self, request, academy_id=None, plan_id=None, service_item_id=None):

        plan = (
            Plan.objects.filter(id=plan_id)
            .filter(Q(owner__id=academy_id) | Q(owner=None))
            .exclude(status=Plan.Status.DELETED)
            .first()
        )
        if not plan:
            raise ValidationException(
                translation(en="Plan not found", es="Plan no encontrado", slug="plan-not-found"),
                code=404,
            )

        plan_service_item = PlanServiceItem.objects.filter(plan=plan, service_item_id=service_item_id).first()
        if not plan_service_item:
            raise ValidationException(
                translation(
                    en="This service item is not attached to the selected plan",
                    es="Este service item no está asociado al plan seleccionado",
                    slug="plan-service-item-not-found",
                ),
                code=404,
            )

        plan_service_item_id = plan_service_item.id
        plan_service_item.delete()

        return Response(
            {
                "status": "ok",
                "deleted": True,
                "plan_id": plan.id,
                "service_item_id": service_item_id,
                "plan_service_item_id": plan_service_item_id,
            }
        )


# ------------------------------
# Team member endpoints (scaffold)
# ------------------------------


class SubscriptionBillingTeamView(APIView):
    """Manage Subscription's billing team (create/update/show)."""

    throttle_classes = [UserRateThrottle, AnonRateThrottle]
    extensions = APIViewExtensions(sort="-id")

    def _serializer(self, team: SubscriptionBillingTeam) -> dict[str, Any]:
        subscription = team.subscription
        period_start, period_end = team.get_current_monthly_period_dates()
        return {
            "id": team.id,
            "subscription": subscription.id,
            "name": team.name,
            "seats_limit": team.seats_limit,
            "additional_seats": team.additional_seats,
            "seats_count": team.seats.filter(is_active=True).count(),
            "seats_log": team.seats_log,
            "consumption_strategy": team.consumption_strategy,
            # Auto-recharge settings
            "auto_recharge_enabled": team.auto_recharge_enabled,
            "recharge_threshold_amount": str(team.recharge_threshold_amount),
            "recharge_amount": str(team.recharge_amount),
            "max_period_spend": str(team.max_period_spend) if team.max_period_spend else None,
            # Current spending (calculated from invoices)
            "current_period_spend": team.get_current_period_spend(),
            # Virtual attributes for current period
            "period_start": period_start.isoformat().replace("+00:00", "T") if period_start else None,
            "period_end": period_end.isoformat().replace("+00:00", "T") if period_end else None,
            # Subscription currency
            "currency": subscription.currency.code if subscription.currency else None,
        }

    def get(self, request, subscription_id: int):
        lang = get_user_language(request)

        subscription = Subscription.objects.filter(id=subscription_id).first()
        if not subscription:
            raise ValidationException(
                translation(
                    lang, en="Subscription not found", es="Suscripción no encontrada", slug="subscription-not-found"
                ),
                code=404,
            )

        if request.user.id != subscription.user_id:
            raise ValidationException(
                translation(
                    lang,
                    en="Only the owner can manage team",
                    es="Solo el dueño puede gestionar el equipo",
                    slug="only-owner-allowed",
                ),
                code=403,
            )

        team = SubscriptionBillingTeam.objects.filter(subscription=subscription).first()
        if not team:
            raise ValidationException(
                translation(
                    lang,
                    en="Billing team not found",
                    es="Equipo de facturación no encontrado",
                    slug="billing-team-not-found",
                ),
                code=404,
            )

        data = self._serializer(team)
        return Response(data, status=status.HTTP_200_OK)

    def put(self, request, subscription_id: int):
        """Update billing team auto-recharge settings."""
        lang = get_user_language(request)

        subscription = Subscription.objects.filter(id=subscription_id).first()
        if not subscription:
            raise ValidationException(
                translation(
                    lang, en="Subscription not found", es="Suscripción no encontrada", slug="subscription-not-found"
                ),
                code=404,
            )

        if request.user.id != subscription.user_id:
            raise ValidationException(
                translation(
                    lang,
                    en="Only the owner can manage team",
                    es="Solo el dueño puede gestionar el equipo",
                    slug="only-owner-allowed",
                ),
                code=403,
            )

        team = SubscriptionBillingTeam.objects.filter(subscription=subscription).first()
        if not team:
            raise ValidationException(
                translation(
                    lang,
                    en="Billing team not found",
                    es="Equipo de facturación no encontrado",
                    slug="billing-team-not-found",
                ),
                code=404,
            )

        # Validate input
        serializer = BillingTeamAutoRechargeSerializer(data=request.data)
        if not serializer.is_valid():
            raise ValidationException(serializer.errors, code=400)

        # Update only the billing-related fields
        update_fields = []
        validated_data = serializer.validated_data

        if "auto_recharge_enabled" in validated_data:
            team.auto_recharge_enabled = validated_data["auto_recharge_enabled"]
            update_fields.append("auto_recharge_enabled")

        if "recharge_threshold_amount" in validated_data:
            team.recharge_threshold_amount = validated_data["recharge_threshold_amount"]
            update_fields.append("recharge_threshold_amount")

        if "recharge_amount" in validated_data:
            team.recharge_amount = validated_data["recharge_amount"]
            update_fields.append("recharge_amount")

        if "max_period_spend" in validated_data:
            team.max_period_spend = validated_data["max_period_spend"]
            update_fields.append("max_period_spend")

        if update_fields:
            team.save(update_fields=update_fields)

        data = self._serializer(team)
        return Response(data, status=status.HTTP_200_OK)


class SubscriptionSeatView(APIView):
    """CRUD for SubscriptionSeat under a subscription's billing team."""

    throttle_classes = [UserRateThrottle, AnonRateThrottle]

    def _get_subscription(self, subscription_id: int, lang: str):
        subscription = Subscription.objects.filter(id=subscription_id).first()
        if not subscription:
            raise ValidationException(
                translation(
                    lang, en="Subscription not found", es="Suscripción no encontrada", slug="subscription-not-found"
                ),
                code=404,
            )

        return subscription

    def _get_plan(self, subscription: Subscription, lang: str):
        plan = subscription.plans.first()
        if not plan:
            raise ValidationException(
                translation(lang, en="Plan not found", es="Plan no encontrado", slug="plan-not-found"),
                code=404,
            )

        if not plan.seat_service_price:
            raise ValidationException(
                translation(
                    lang,
                    en="Plan does not support team",
                    es="Plan no soporta equipo",
                    slug="plan-does-not-support-team-seats",
                ),
                code=400,
            )

        return plan

    def _get_team(self, subscription: Subscription, lang: str):
        team = SubscriptionBillingTeam.objects.filter(subscription=subscription).first()
        if not team:
            raise ValidationException(
                translation(lang, en="Team not found", es="Equipo no encontrado", slug="team-not-found"),
                code=404,
            )
        return team

    def _get_seats(self, team: SubscriptionBillingTeam) -> QuerySet[SubscriptionSeat] | list[SubscriptionSeat]:
        return SubscriptionSeat.objects.filter(billing_team=team)

    # it's using a serializer like this because serpy doesn't support async code
    def _serialize_seat(self, seat: SubscriptionSeat) -> dict[str, Any]:
        return {
            "id": seat.id,
            "email": seat.email,
            "user": seat.user_id,
            "is_active": seat.is_active,
            "seat_log": seat.seat_log,
        }

    def get(self, request, subscription_id: int, seat_id: int = None):
        lang = get_user_language(request)

        subscription = self._get_subscription(subscription_id, lang)
        team = self._get_team(subscription, lang)
        qs = self._get_seats(team)
        if seat_id:
            seat = qs.filter(id=seat_id).first()
            if not seat:
                raise ValidationException(
                    translation(lang, en="Seat not found", es="Asiento no encontrado", slug="seat-not-found"),
                    code=404,
                )
            data = self._serialize_seat(seat)
            return Response(data, status=status.HTTP_200_OK)

        items = [self._serialize_seat(s) for s in qs]
        return Response(items, status=status.HTTP_200_OK)

    def _get_user(self, email: str):
        user = User.objects.filter(email_iexact=email).first()
        return user

    def put(self, request, subscription_id: int):
        lang = get_user_language(request)
        data = request.data or {}

        subscription = self._get_subscription(subscription_id, lang)

        if request.user.id != subscription.user_id:
            raise ValidationException(
                translation(
                    lang,
                    en="Only the owner can manage team members",
                    es="Solo el dueño puede gestionar miembros del equipo",
                    slug="only-owner-allowed",
                ),
                code=403,
            )

        add_seats = actions.normalize_add_seats(data.get("add_seats", []))
        replace_seats = actions.normalize_replace_seat(data.get("replace_seats", []))

        if not add_seats and not replace_seats:
            raise ValidationException(
                translation(
                    lang,
                    en="Add seats or replace seats are required",
                    es="Agregar asientos o reemplazar asientos son requeridos",
                    slug="add-or-replace-seats-required",
                ),
                code=400,
            )

        subscription = self._get_subscription(subscription_id, lang)
        team = self._get_team(subscription, lang)

        actions.validate_seats_limit(team, add_seats, replace_seats, lang)

        result: list[SubscriptionSeat] = []
        errors: list[ValidationException] = []

        for seat in add_seats:
            try:
                plan = subscription.plans.first()
                cohort = actions.validate_seat_cohort_for_owner(
                    request.user, plan, subscription, seat.get("cohort_id"), lang
                )
                result.append(actions.create_seat(seat["email"], seat["user"], team, lang, cohort))
            except ValidationException as e:
                errors.append(e)

        for seat in replace_seats:
            try:
                s = SubscriptionSeat.objects.filter(billing_team=team, email=seat["from_email"]).first()
                if not s:
                    raise ValidationException(
                        translation(
                            lang,
                            en="Seat not found",
                            es="Asiento no encontrado",
                            slug="seat-not-found",
                        ),
                        code=404,
                    )
                u = None
                if seat["to_user"]:
                    u = User.objects.filter(id=seat["to_user"]).first()
                    if not u:
                        raise ValidationException(
                            translation(
                                lang,
                                en="User not found",
                                es="Usuario no encontrado",
                                slug="user-not-found",
                            ),
                            code=404,
                        )

                elif seat["to_email"]:
                    u = User.objects.filter(email=seat["to_email"]).first()

                result.append(actions.replace_seat(seat["from_email"], seat["to_email"], u, s, lang))
            except ValidationException as e:
                errors.append(e)

        return Response(
            {
                "data": [self._serialize_seat(seat) for seat in result],
                "errors": [
                    {
                        "message": getattr(e, "detail", str(e)),
                        "code": getattr(e, "code", 400),
                    }
                    for e in errors
                ],
            },
            status=status.HTTP_207_MULTI_STATUS,
        )

    def delete(self, request, subscription_id: int, seat_id: int):
        lang = get_user_language(request)
        subscription = self._get_subscription(subscription_id, lang)

        if request.user.id != subscription.user_id:
            raise ValidationException(
                translation(
                    lang,
                    en="Only the owner can manage team members",
                    es="Solo el dueño puede gestionar miembros del equipo",
                    slug="only-owner-allowed",
                ),
                code=403,
            )

        seat = SubscriptionSeat.objects.filter(
            billing_team__subscription=subscription, id=seat_id, is_active=True
        ).first()
        if not seat:
            raise ValidationException(
                translation(lang, en="Seat not found", es="Asiento no encontrado", slug="seat-not-found"), code=404
            )
        seat.user = None
        seat.is_active = False
        seat.save(update_fields=["is_active", "user"])

        Consumable.objects.filter(subscription_seat_id=seat.id).update(user=None)

        return Response(status=status.HTTP_204_NO_CONTENT)


class PlanFinancingTeamView(APIView):
    """Manage PlanFinancing team (read-only for now)."""

    throttle_classes = [UserRateThrottle, AnonRateThrottle]

    def _serializer(self, team: PlanFinancingTeam) -> dict[str, Any]:
        financing = team.financing
        return {
            "id": team.id,
            "plan_financing": financing.id,
            "name": team.name,
            "additional_seats": team.additional_seats,
            "seats_limit": team.seats_limit,
            "consumption_strategy": team.consumption_strategy,
            "seats_count": team.seats.filter(is_active=True).count(),
            "seats_log": team.seats_log,
            "currency": financing.currency.code if financing.currency else None,
        }

    def get(self, request, plan_financing_id: int):
        lang = get_user_language(request)
        plan_financing = PlanFinancing.objects.filter(id=plan_financing_id).first()
        if not plan_financing:
            raise ValidationException(
                translation(
                    lang,
                    en="Plan financing not found",
                    es="Plan financiado no encontrado",
                    slug="plan-financing-not-found",
                ),
                code=404,
            )

        if request.user.id != plan_financing.user_id:
            raise ValidationException(
                translation(
                    lang,
                    en="Only the owner can manage financing seats",
                    es="Solo el dueño puede gestionar los asientos del financiamiento",
                    slug="only-owner-allowed",
                ),
                code=403,
            )

        team = getattr(plan_financing, "team", None)
        if not team:
            raise ValidationException(
                translation(
                    lang,
                    en="Financing team not found",
                    es="Equipo del financiamiento no encontrado",
                    slug="plan-financing-team-not-found",
                ),
                code=404,
            )

        return Response(self._serializer(team), status=status.HTTP_200_OK)


class PlanFinancingSeatView(APIView):
    """CRUD for PlanFinancing seats."""

    throttle_classes = [UserRateThrottle, AnonRateThrottle]

    def _get_plan_financing(self, plan_financing_id: int, lang: str) -> PlanFinancing:
        financing = PlanFinancing.objects.filter(id=plan_financing_id).first()
        if not financing:
            raise ValidationException(
                translation(
                    lang,
                    en="Plan financing not found",
                    es="Plan financiado no encontrado",
                    slug="plan-financing-not-found",
                ),
                code=404,
            )
        return financing

    def _get_team(self, financing: PlanFinancing, lang: str) -> PlanFinancingTeam:
        team = getattr(financing, "team", None)
        if not team:
            raise ValidationException(
                translation(
                    lang,
                    en="Financing team not found",
                    es="Equipo del financiamiento no encontrado",
                    slug="plan-financing-team-not-found",
                ),
                code=404,
            )
        return team

    def _get_seats(self, team: PlanFinancingTeam) -> QuerySet[PlanFinancingSeat]:
        return PlanFinancingSeat.objects.filter(team=team)

    def _serialize_seat(self, seat: PlanFinancingSeat) -> dict[str, Any]:
        return {
            "id": seat.id,
            "email": seat.email,
            "user": seat.user_id,
            "is_active": seat.is_active,
            "seat_log": seat.seat_log,
        }

    def get(self, request, plan_financing_id: int, seat_id: int = None):
        lang = get_user_language(request)

        financing = self._get_plan_financing(plan_financing_id, lang)
        if request.user.id != financing.user_id:
            raise ValidationException(
                translation(
                    lang,
                    en="Only the owner can manage financing seats",
                    es="Solo el dueño puede gestionar los asientos del financiamiento",
                    slug="only-owner-allowed",
                ),
                code=403,
            )

        team = self._get_team(financing, lang)
        qs = self._get_seats(team)

        if seat_id:
            seat = qs.filter(id=seat_id).first()
            if not seat:
                raise ValidationException(
                    translation(
                        lang,
                        en="Seat not found",
                        es="Asiento no encontrado",
                        slug="seat-not-found",
                    ),
                    code=404,
                )
            return Response(self._serialize_seat(seat), status=status.HTTP_200_OK)

        items = [self._serialize_seat(s) for s in qs]
        return Response(items, status=status.HTTP_200_OK)

    def put(self, request, plan_financing_id: int):
        lang = get_user_language(request)
        data = request.data or {}

        financing = self._get_plan_financing(plan_financing_id, lang)
        if request.user.id != financing.user_id:
            raise ValidationException(
                translation(
                    lang,
                    en="Only the owner can manage financing seats",
                    es="Solo el dueño puede gestionar los asientos del financiamiento",
                    slug="only-owner-allowed",
                ),
                code=403,
            )

        add_seats = actions.normalize_add_seats(data.get("add_seats", []))
        replace_seats = actions.normalize_replace_seat(data.get("replace_seats", []))

        if not add_seats and not replace_seats:
            raise ValidationException(
                translation(
                    lang,
                    en="Add seats or replace seats are required",
                    es="Agregar asientos o reemplazar asientos son requeridos",
                    slug="add-or-replace-seats-required",
                ),
                code=400,
            )

        team = self._get_team(financing, lang)

        actions.validate_seats_limit(team, add_seats, replace_seats, lang)

        result: list[PlanFinancingSeat] = []
        errors: list[ValidationException] = []

        for seat in add_seats:
            try:
                new_user = None
                if seat.get("user"):
                    new_user = User.objects.filter(id=seat["user"]).first()
                    if not new_user:
                        raise ValidationException(
                            translation(
                                lang,
                                en="User not found",
                                es="Usuario no encontrado",
                                slug="user-not-found",
                            ),
                            code=404,
                        )
                result.append(
                    actions.create_plan_financing_seat(
                        seat["email"],
                        new_user,
                        team,
                        lang,
                        actions.validate_seat_cohort_for_owner(
                            request.user,
                            financing.plans.first(),
                            financing,
                            seat.get("cohort_id"),
                            lang,
                        ),
                        seat.get("first_name", ""),
                        seat.get("last_name", ""),
                    )
                )
            except ValidationException as e:
                errors.append(e)

        for seat in replace_seats:
            try:
                financing_seat = PlanFinancingSeat.objects.filter(team=team, email=seat["from_email"]).first()
                if not financing_seat:
                    raise ValidationException(
                        translation(
                            lang,
                            en="Seat not found",
                            es="Asiento no encontrado",
                            slug="seat-not-found",
                        ),
                        code=404,
                    )
                new_user = None
                if seat["to_user"]:
                    new_user = User.objects.filter(id=seat["to_user"]).first()
                    if not new_user:
                        raise ValidationException(
                            translation(
                                lang,
                                en="User not found",
                                es="Usuario no encontrado",
                                slug="user-not-found",
                            ),
                            code=404,
                        )
                elif seat["to_email"]:
                    new_user = User.objects.filter(email=seat["to_email"]).first()

                result.append(
                    actions.replace_plan_financing_seat(
                        seat["from_email"],
                        seat["to_email"],
                        new_user,
                        financing_seat,
                        lang,
                        seat.get("first_name", ""),
                        seat.get("last_name", ""),
                    )
                )
            except ValidationException as e:
                errors.append(e)

        return Response(
            {
                "data": [self._serialize_seat(seat) for seat in result],
                "errors": [
                    {
                        "message": getattr(e, "detail", str(e)),
                        "code": getattr(e, "code", 400),
                    }
                    for e in errors
                ],
            },
            status=status.HTTP_207_MULTI_STATUS,
        )

    def delete(self, request, plan_financing_id: int, seat_id: int):
        lang = get_user_language(request)

        financing = self._get_plan_financing(plan_financing_id, lang)
        if request.user.id != financing.user_id:
            raise ValidationException(
                translation(
                    lang,
                    en="Only the owner can manage financing seats",
                    es="Solo el dueño puede gestionar los asientos del financiamiento",
                    slug="only-owner-allowed",
                ),
                code=403,
            )

        team = self._get_team(financing, lang)
        seat = PlanFinancingSeat.objects.filter(team=team, id=seat_id, is_active=True).first()
        if not seat:
            raise ValidationException(
                translation(lang, en="Seat not found", es="Asiento no encontrado", slug="seat-not-found"), code=404
            )

        actions.deactivate_plan_financing_seat(seat)
        return Response(status=status.HTTP_204_NO_CONTENT)


class AcademyPaymentSettingsView(APIView):
    @capable_of("crud_academy_payment_settings")
    def put(self, request, academy_id=None):
        """
        Update payment settings for an academy.
        Allows partial updates of payment gateway configuration. Only provided fields will be updated.
        If payment settings don't exist for the academy, they will be created automatically.

        Args:
            academy_id: Academy ID (injected automatically by @capable_of decorator from URL or Academy header)

        Request Body (all optional):
            stripe_api_key (str): Stripe secret API key (e.g., "sk_test_...")
            stripe_webhook_secret (str): Stripe webhook secret for signature verification (e.g., "whsec_...")
            stripe_publishable_key (str): Stripe publishable key for frontend (e.g., "pk_test_...")
            coinbase_api_key (str): Coinbase Commerce API key
            coinbase_webhook_secret (str): Coinbase webhook secret for signature verification
        """

        payment_settings, created = AcademyPaymentSettings.objects.get_or_create(
            academy_id=academy_id,
            defaults={
                "stripe_api_key": "",
                "stripe_webhook_secret": "",
                "stripe_publishable_key": "",
                "coinbase_api_key": None,
                "coinbase_webhook_secret": None,
            },
        )

        serializer = AcademyPaymentSettingsPUTSerializer(payment_settings, data=request.data, partial=True)

        if serializer.is_valid():
            serializer.save()
            return Response(serializer.data, status=status.HTTP_200_OK)

        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class AcademyActiveUsersBillView(APIView):
    """List and retrieve daily ActiveUsersBill for an academy."""

    extensions = APIViewExtensions(sort="-billing_date", paginate=True)

    @capable_of("read_active_users_bill")
    def get(self, request, academy_id=None, bill_id=None):
        handler = self.extensions(request)
        lang = get_user_language(request)

        if bill_id is not None:
            bill = (
                ActiveUsersBill.objects.filter(id=bill_id, academy_id=academy_id)
                .prefetch_related("items", "items__cohort")
                .select_related("academy")
                .first()
            )
            if bill is None:
                raise ValidationException(
                    translation(
                        lang,
                        en="Active users bill not found",
                        es="Factura de usuarios activos no encontrada",
                        slug="active-users-bill-not-found",
                    ),
                    code=404,
                )
            serializer = GetActiveUsersBillDetailSerializer(bill, many=False)
            return Response(serializer.data)

        items = ActiveUsersBill.objects.filter(academy_id=academy_id).select_related("academy")

        if status_param := request.GET.get("status"):
            items = items.filter(status__in=status_param.upper().split(","))

        if year := request.GET.get("year"):
            items = items.filter(billing_date__year=int(year))
        if month := request.GET.get("month"):
            items = items.filter(billing_date__month=int(month))

        items = handler.queryset(items)
        serializer = GetActiveUsersBillSmallSerializer(items, many=True)
        return handler.response(serializer.data)


class AcademyActiveUsersBillMonthView(APIView):
    """Month invoice: high-water mark peak day with that day's cohort items."""

    @capable_of("read_active_users_bill")
    def get(self, request, academy_id=None):
        lang = get_user_language(request)

        year = request.GET.get("year")
        month = request.GET.get("month")
        if not year or not month:
            raise ValidationException(
                translation(
                    lang,
                    en="year and month query params are required",
                    es="Los parámetros year y month son requeridos",
                    slug="year-month-required",
                ),
                code=400,
            )

        try:
            year_i = int(year)
            month_i = int(month)
        except ValueError:
            raise ValidationException(
                translation(
                    lang,
                    en="year and month must be integers",
                    es="year y month deben ser enteros",
                    slug="year-month-invalid",
                ),
                code=400,
            )

        academy = Academy.objects.filter(id=academy_id).first()
        if academy is None:
            raise ValidationException(
                translation(lang, en="Academy not found", es="Academia no encontrada", slug="academy-not-found"),
                code=404,
            )

        payload = actions.get_active_users_month_invoice(academy, year_i, month_i, lang=lang)
        return Response(payload)
