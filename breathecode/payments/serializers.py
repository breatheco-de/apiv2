import logging
from typing import Any

from capyc.core.i18n import translation
from capyc.rest_framework.exceptions import ValidationException
from django.core.exceptions import FieldDoesNotExist, ValidationError as DjangoValidationError
from django.core.validators import URLValidator
from django.db import transaction
from django.db.models.query_utils import Q
from rest_framework.exceptions import ValidationError

from breathecode.payments.actions import apply_pricing_ratio, resolve_plan_for_academy
from breathecode.payments.models import (
    AcademyPaymentSettings,
    AcademyService,
    Bag,
    CohortSet,
    Coupon,
    Currency,
    EventTypeSet,
    FinancingOption,
    CreditLedgerEntry,
    MentorshipServiceSet,
    PaymentMethod,
    Plan,
    PlanFeatures,
    PlanOffer,
    PlanOfferTranslation,
    PlanTranslation,
    Service,
    ServiceItem,
    ServiceItemFeature,
    validate_plan_offer_filters,
)
from breathecode.utils import serializers, serpy

logger = logging.getLogger(__name__)


class GetCountrySerializer(serpy.Serializer):
    code = serpy.Field()
    name = serpy.Field()


class GetCurrencySmallSerializer(serpy.Serializer):
    code = serpy.Field()
    name = serpy.Field()


class GetCurrencySerializer(GetCurrencySmallSerializer):
    countries = serpy.MethodField()

    def get_countries(self, obj):
        return GetCountrySerializer(obj.countries.all(), many=True).data


class GetPriceSerializer(serpy.Serializer):
    price = serpy.Field()
    currency = GetCurrencySmallSerializer()


class GetAcademySmallSerializer(serpy.Serializer):
    id = serpy.Field()
    name = serpy.Field()
    slug = serpy.Field()


class GetCohortSerializer(serpy.Serializer):
    id = serpy.Field()
    name = serpy.Field()
    slug = serpy.Field()


class GetSyllabusSmallSerializer(serpy.Serializer):
    id = serpy.Field()
    slug = serpy.Field()
    name = serpy.Field()


class GetLiveClassSmallSerializer(serpy.Serializer):
    id = serpy.Field()
    hash = serpy.Field()
    starting_at = serpy.Field()
    ending_at = serpy.Field()


class GetPermissionSerializer(serpy.Serializer):
    name = serpy.Field()
    codename = serpy.Field()


class GetGroupSerializer(serpy.Serializer):
    name = serpy.Field()
    permissions = serpy.MethodField()

    def get_permissions(self, obj):
        return GetPermissionSerializer(obj.permissions.all(), many=True).data


class GetServiceSmallSerializer(serpy.Serializer):
    id = serpy.Field()
    title = serpy.Field()
    slug = serpy.Field()
    # description = serpy.Field()
    owner = serpy.MethodField()
    icon_url = serpy.Field()
    private = serpy.Field()
    groups = serpy.MethodField()
    type = serpy.Field()
    consumer = serpy.Field()
    session_duration = serpy.Field()

    def get_owner(self, obj):
        if obj.owner:
            return GetAcademySmallSerializer(obj.owner, many=False).data
        return None

    def get_groups(self, obj):
        return GetGroupSerializer(obj.groups.all(), many=True).data


class GetServiceSerializer(serpy.Serializer):
    id = serpy.Field()
    title = serpy.Field()
    slug = serpy.Field()
    description = serpy.Field()

    owner = serpy.MethodField()
    private = serpy.Field()
    groups = serpy.MethodField()
    is_model_service = serpy.Field()

    def get_owner(self, obj):
        if obj.owner:
            return GetAcademySmallSerializer(obj.owner, many=False).data
        return None

    def get_groups(self, obj):
        return GetGroupSerializer(obj.groups.all(), many=True).data


class GetServiceItemSerializer(serpy.Serializer):
    id = serpy.Field()
    unit_type = serpy.Field()
    how_many = serpy.Field()
    sort_priority = serpy.Field()
    service = GetServiceSmallSerializer()
    is_renewable = serpy.Field()
    is_team_allowed = serpy.Field()
    renew_at = serpy.Field()
    renew_at_unit = serpy.Field()


class GetServiceItemFeatureShortSerializer(serpy.Serializer):
    title = serpy.Field()
    description = serpy.Field()
    one_line_desc = serpy.Field()


class GetServiceItemWithFeaturesSerializer(GetServiceItemSerializer):
    features = serpy.MethodField()

    def get_features(self, obj):
        query_args = []
        query_kwargs = {"service_item": obj}
        obj.lang = obj.lang or "en"

        query_args.append(Q(lang=obj.lang) | Q(lang=obj.lang[:2]) | Q(lang__startswith=obj.lang[:2]))

        items = ServiceItemFeature.objects.filter(*query_args, **query_kwargs)
        return GetServiceItemFeatureShortSerializer(items, many=True).data


class GetUserSmallSerializer(serpy.Serializer):
    id = serpy.Field()
    first_name = serpy.Field()
    last_name = serpy.Field()
    email = serpy.Field()


class GetConsumableSerializer(GetServiceItemSerializer):
    user = GetUserSmallSerializer(many=False)
    valid_until = serpy.Field()


class GetConsumableForInvoiceSerializer(serpy.Serializer):
    """Consumable payload for invoice detail (Consumable has service_item, not service)."""

    id = serpy.Field()
    unit_type = serpy.Field()
    how_many = serpy.Field()
    sort_priority = serpy.Field()
    valid_until = serpy.Field()
    user = serpy.MethodField()
    service = serpy.MethodField()
    is_team_allowed = serpy.MethodField()

    def get_user(self, obj):
        if obj.user_id and obj.user:
            return GetUserSmallSerializer(obj.user, many=False).data
        return None

    def get_service(self, obj):
        if obj.service_item_id and obj.service_item:
            return GetServiceSmallSerializer(obj.service_item.service, many=False).data
        return None

    def get_is_team_allowed(self, obj):
        if obj.service_item_id and obj.service_item:
            return obj.service_item.is_team_allowed
        return False


class GetFinancingOptionSerializer(serpy.Serializer):
    id = serpy.Field()
    academy = serpy.MethodField()
    monthly_price = serpy.MethodField()
    discounted_monthly_price = serpy.MethodField()
    how_many_months = serpy.Field()
    pricing_ratio_exceptions = serpy.Field()
    currency = serpy.MethodField()

    def __init__(self, instance=None, many=False, data=None, context=None, **kwargs):
        # Pass instance to super() first
        super().__init__(instance=instance, many=many, data=data, context=context, **kwargs)

        # Access instance data after super().__init__
        # Note: If 'many=True', instance will be a list/queryset.
        # This logic might need adjustment if used with many=True directly,
        # but typically context/cache would be passed externally for 'many'.
        obj_currency = None
        if not many and instance:
            obj_currency = getattr(instance, "currency", None)  # Get currency from the instance being serialized

        self.context = context or {}
        self.lang = self.context.get("lang", "en")  # Use context to get lang
        self.cache = self.context.get("cache", {})  # Use context to get cache

        if obj_currency:  # Check if we got a currency from the object
            slug = obj_currency.code.upper()  # Use code attribute
            if slug not in self.cache:
                self.cache[slug] = obj_currency

    def get_academy(self, obj: FinancingOption):
        if obj.academy:
            return GetAcademySmallSerializer(obj.academy).data
        return None

    def get_currency(self, obj: FinancingOption):
        country_code = self.context.get("country_code")
        if country_code and country_code in obj.pricing_ratio_exceptions:
            currency = obj.currency
            x = obj.pricing_ratio_exceptions[country_code]

            code = x.get("currency")
            if code:
                currency = self.cache.get(code.upper(), Currency.objects.filter(code__iexact=code).first())
                if currency is None:
                    raise ValidationException(
                        translation(
                            self.lang, en="Currency not found", es="Moneda no encontrada", slug="currency-not-found"
                        ),
                        code=404,
                    )

            if currency is None:
                currency, _ = Currency.objects.get_or_create(code="USD", defaults={"name": "US dollar", "decimals": 2})

            return GetCurrencySmallSerializer(currency, many=False).data

        return GetCurrencySmallSerializer(obj.currency, many=False).data

    def get_monthly_price(self, obj):
        if not hasattr(self, "context") or not self.context:
            return obj.monthly_price

        country_code = self.context.get("country_code")
        if not country_code:
            return obj.monthly_price

        price, _, _ = apply_pricing_ratio(obj.monthly_price, country_code, obj, cache=self.cache)
        return price

    def get_discounted_monthly_price(self, obj: FinancingOption):
        """
        Return the monthly price of this financing option after applying:
          - pricing ratio (country_code)
          - coupons that apply to the parent plan (if provided in context)

        This is mainly used in the checking/bag preview response to show
        per-installment prices with discount, similar to bag.discounted_amount_per_month.
        """
        from . import actions

        base_price = self.get_monthly_price(obj)
        if base_price is None:
            return None

        coupons = (self.context or {}).get("coupons") or []
        if not coupons:
            return base_price

        plan = (self.context or {}).get("plan")
        if not plan:
            return base_price

        eligible = actions.get_coupons_for_plan(plan, list(coupons))
        if not eligible:
            return base_price

        return actions.get_discounted_price(base_price, eligible)


class GetPlanSmallTinySerializer(serpy.Serializer):
    title = serpy.Field()
    slug = serpy.Field()
    status = serpy.Field()
    discontinued_reason = serpy.Field(required=False)
    time_of_life = serpy.Field()
    time_of_life_unit = serpy.Field()
    trial_duration = serpy.Field()
    trial_duration_unit = serpy.Field()


class GetPlanSmallSerializer(GetPlanSmallTinySerializer):
    translations = serpy.MethodField()
    service_items = serpy.MethodField()
    financing_options = serpy.MethodField()
    has_available_cohorts = serpy.MethodField()
    cohort_set = serpy.MethodField()
    mentorship_service_set = serpy.MethodField()
    event_type_set = serpy.MethodField()

    def get_has_available_cohorts(self, obj):
        return bool(obj.cohort_set)

    def get_cohort_set(self, obj):
        if not obj.cohort_set:
            return None
        return GetTinyCohortSetSerializer(obj.cohort_set, many=False).data

    def get_mentorship_service_set(self, obj):
        if not obj.mentorship_service_set:
            return None
        return GetMentorshipServiceSetSmallSerializer(obj.mentorship_service_set, many=False).data

    def get_event_type_set(self, obj):
        if not obj.event_type_set:
            return None
        return GetEventTypeSetSmallSerializer(obj.event_type_set, many=False).data

    def get_service_items(self, obj):
        return GetServiceItemSerializer(obj.service_items.all(), many=True).data

    def get_financing_options(self, obj):
        if obj.is_renewable:
            return []

        # Pass country_code and plan context to financing options serializer.
        # Optionally, coupons can be passed (e.g. from a Bag) so that
        # discounted_monthly_price can be computed per financing option.
        context = {"plan": obj}
        if hasattr(self, "context") and self.context:
            context["country_code"] = self.context.get("country_code")
            # coupons is optional and only present when serializing plans from a Bag
            if "coupons" in self.context:
                context["coupons"] = self.context.get("coupons") or []

        return GetFinancingOptionSerializer(obj.financing_options.all(), many=True, context=context).data

    def get_translations(self, obj: Plan):
        qs = PlanTranslation.objects.filter(plan=obj)
        return GetPlanTranslationSerializer(qs, many=True).data


class GetPlanTranslationSerializer(serpy.Serializer):
    lang = serpy.Field()
    title = serpy.Field()
    description = serpy.Field()


class PlanAddOnSmallSerializer(serpy.Serializer):
    slug = serpy.Field()
    title = serpy.Field()
    translations = serpy.MethodField()
    price_before_coupon = serpy.MethodField()
    price_after_coupon = serpy.MethodField()

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.context = kwargs.get("context", {}) or {}

    def get_translations(self, obj: Plan):
        qs = PlanTranslation.objects.filter(plan=obj)
        return GetPlanTranslationSerializer(qs, many=True).data

    def get_price_before_coupon(self, obj: Plan):
        from . import actions

        option = obj.financing_options.filter(how_many_months=1).first()
        if not option:
            return None

        base_price = option.monthly_price or 0
        country_code = self.context.get("country_code")
        if country_code:
            base_price, _, _ = actions.apply_pricing_ratio(base_price, country_code, option, lang="en")

        return base_price

    def get_price_after_coupon(self, obj: Plan):
        from . import actions

        base_price = self.get_price_before_coupon(obj)
        if base_price is None:
            return None

        coupons = self.context.get("coupons") or []
        if not coupons:
            return base_price

        addon_coupons = actions.get_coupons_for_plan(obj, coupons)
        return actions.get_discounted_price(base_price, addon_coupons)


class GetPlanSerializer(GetPlanSmallSerializer):
    price_per_month = serpy.MethodField()
    price_per_quarter = serpy.MethodField()
    price_per_half = serpy.MethodField()
    price_per_year = serpy.MethodField()
    currency = GetCurrencySmallSerializer()
    is_renewable = serpy.Field()
    has_waiting_list = serpy.Field()
    owner = GetAcademySmallSerializer(required=False, many=False)
    id = serpy.Field()
    pricing_ratio_exceptions = serpy.Field()
    currency = serpy.MethodField()
    add_ons = serpy.MethodField()
    plan_addons = serpy.MethodField()
    seat_service_price = serpy.MethodField()
    consumption_strategy = serpy.Field()
    features = serpy.MethodField()

    def get_seat_service_price(self, obj: Plan):
        if not obj.seat_service_price or obj.seat_service_price.service.type != "SEAT":
            return None

        return GetAcademyServiceSmallSerializer(obj.seat_service_price, many=False).data

    def __init__(self, *args, **kwargs):
        self.lang = kwargs.pop("lang", None) or (kwargs.get("context") or {}).get("lang") or "en"
        self.cache = kwargs.pop("cache", {})
        super().__init__(*args, **kwargs)
        self.context = kwargs.get("context", {}) or getattr(self, "context", {}) or {}

    def get_features(self, obj: Plan):
        plan_features = obj.features
        if not plan_features:
            return None

        bullets = plan_features.bullets or {}
        if not isinstance(bullets, dict):
            return None

        lang = self.lang or (self.context or {}).get("lang") or "en"
        keys_to_try = [lang]
        if len(lang) > 2:
            keys_to_try.append(lang[:2].lower())
        if "en" not in keys_to_try:
            keys_to_try.append("en")

        for key in keys_to_try:
            value = bullets.get(key)
            if isinstance(value, list) and value:
                return [
                    {
                        "title": item.get("title"),
                        "description": item.get("description"),
                    }
                    for item in value
                    if isinstance(item, dict)
                ] or None

        return None

    def get_currency(self, obj: Plan):
        country_code = (self.context.get("country_code") or "").lower()
        if country_code and country_code in obj.pricing_ratio_exceptions:
            currency = obj.currency or obj.owner.main_currency
            x = obj.pricing_ratio_exceptions.get(country_code, {})

            code = x.get("currency")
            if code:
                currency = Currency.objects.filter(code__iexact=code).first()
                if currency is None:
                    raise ValidationException(
                        translation(
                            self.lang, en="Currency not found", es="Moneda no encontrada", slug="currency-not-found"
                        ),
                        code=404,
                    )

            if currency is None:
                currency, _ = Currency.objects.get_or_create(code="USD", defaults={"name": "US dollar", "decimals": 2})

            return GetCurrencySmallSerializer(currency, many=False).data

        return GetCurrencySmallSerializer(obj.currency or obj.owner.main_currency, many=False).data

    def get_price_per_month(self, obj: Plan):
        if not hasattr(self, "context") or not self.context:
            return obj.price_per_month

        country_code = self.context.get("country_code")
        if not country_code:
            return obj.price_per_month

        price, _, _ = apply_pricing_ratio(
            obj.price_per_month, country_code, obj, price_attr="price_per_month", cache=self.cache
        )

        return price

    def get_price_per_quarter(self, obj: Plan):
        if not hasattr(self, "context") or not self.context:
            return obj.price_per_quarter

        country_code = self.context.get("country_code")
        if not country_code:
            return obj.price_per_quarter

        price, _, _ = apply_pricing_ratio(
            obj.price_per_quarter, country_code, obj, price_attr="price_per_quarter", cache=self.cache
        )

        return price

    def get_price_per_half(self, obj: Plan):
        if not hasattr(self, "context") or not self.context:
            return obj.price_per_half

        country_code = self.context.get("country_code")
        if not country_code:
            return obj.price_per_half

        price, _, _ = apply_pricing_ratio(
            obj.price_per_half, country_code, obj, price_attr="price_per_half", cache=self.cache
        )

        return price

    def get_price_per_year(self, obj: Plan):
        if not hasattr(self, "context") or not self.context:
            return obj.price_per_year

        country_code = self.context.get("country_code")
        if not country_code:
            return obj.price_per_year

        price, _, _ = apply_pricing_ratio(
            obj.price_per_year, country_code, obj, price_attr="price_per_year", cache=self.cache
        )

        return price

    def get_add_ons(self, obj: Plan):
        context = {}
        if hasattr(self, "context") and self.context:
            context["country_code"] = self.context.get("country_code")

        return GetAcademyServiceSmallReverseSerializer(obj.add_ons.all(), many=True, context=context).data

    def get_plan_addons(self, obj: Plan):
        """
        Expose plan_addons (other Plan objects that can be purchased as one-shot bundles)
        with their marketing information and one-shot pricing (including country ratios).
        """
        addons = obj.plan_addons.all()
        items: list[dict[str, Any]] = []

        for plan in addons:
            data = GetPlanSmallSerializer(plan, many=False, context=self.context).data

            option = plan.financing_options.filter(how_many_months=1).first()
            if option:
                country_code = (self.context.get("country_code") or "").lower()
                base_price = option.monthly_price or 0
                if country_code:
                    price, _, _ = apply_pricing_ratio(
                        base_price, country_code, option, lang=self.lang, cache=self.cache
                    )
                else:
                    price = base_price
                data["one_shot_price"] = price
            else:
                data["one_shot_price"] = None

            items.append(data)

        return items


class GetPlanOfferTranslationSerializer(serpy.Serializer):
    lang = serpy.Field()
    title = serpy.Field()
    description = serpy.Field()
    short_description = serpy.Field()


class GetPlanOfferSerializer(serpy.Serializer):
    original_plan = serpy.MethodField()
    suggested_plan = serpy.MethodField()
    details = serpy.MethodField()
    show_modal = serpy.Field()
    expires_at = serpy.Field()
    filters = serpy.Field()

    def get_original_plan(self, obj: PlanOffer):
        if not obj.original_plan:
            return None
        context = getattr(self, "context", {}) or {}
        return GetPlanSerializer(obj.original_plan, many=False, context=context).data

    def get_suggested_plan(self, obj: PlanOffer):
        if not obj.suggested_plan:
            return None
        context = getattr(self, "context", {}) or {}
        return GetPlanSerializer(obj.suggested_plan, many=False, context=context).data

    def get_details(self, obj):
        query_args = []
        query_kwargs = {"offer": obj}
        obj.lang = obj.lang or "en"

        query_args.append(Q(lang=obj.lang) | Q(lang=obj.lang[:2]) | Q(lang__startswith=obj.lang[:2]))

        item = PlanOfferTranslation.objects.filter(*query_args, **query_kwargs).first()
        if item:
            return GetPlanOfferTranslationSerializer(item, many=False).data

        return None


class GetAcademyPlanOfferSerializer(serpy.Serializer):
    id = serpy.Field()
    original_plan = serpy.MethodField()
    suggested_plan = serpy.MethodField()
    translations = serpy.MethodField()
    show_modal = serpy.Field()
    expires_at = serpy.Field()
    filters = serpy.Field()

    def get_original_plan(self, obj: PlanOffer):
        if not obj.original_plan:
            return None
        context = getattr(self, "context", {}) or {}
        return GetPlanSerializer(obj.original_plan, many=False, context=context).data

    def get_suggested_plan(self, obj: PlanOffer):
        if not obj.suggested_plan:
            return None
        context = getattr(self, "context", {}) or {}
        return GetPlanSerializer(obj.suggested_plan, many=False, context=context).data

    def get_translations(self, obj: PlanOffer):
        items = PlanOfferTranslation.objects.filter(offer=obj).order_by("lang")
        return GetPlanOfferTranslationSerializer(items, many=True).data


class PlanOfferTranslationSerializer(serializers.ModelSerializer):
    class Meta:
        model = PlanOfferTranslation
        fields = ["lang", "title", "description", "short_description"]


class PlanOfferSerializer(serializers.Serializer):
    show_modal = serializers.BooleanField(required=False, default=False)
    expires_at = serializers.DateTimeField(required=False, allow_null=True)
    translations = PlanOfferTranslationSerializer(many=True, required=False)
    filters = serializers.JSONField(required=False)

    def _resolve_plan_field(
        self,
        field_name: str,
        attrs: dict,
        *,
        require_academy_owned: bool,
        allow_global: bool,
        allow_other_academy: bool = False,
    ):
        if field_name not in self.initial_data:
            return

        value = self.initial_data.get(field_name)
        if value is None:
            attrs[field_name] = None
            return

        academy_id = self.context["academy_id"]
        lang = self.context.get("lang", "en")
        attrs[field_name] = resolve_plan_for_academy(
            value,
            academy_id,
            lang,
            require_academy_owned=require_academy_owned,
            allow_global=allow_global,
            allow_other_academy=allow_other_academy,
        )

    def validate(self, attrs):
        lang = self.context.get("lang", "en")
        is_create = self.instance is None

        if is_create:
            if "original_plan" not in self.initial_data:
                raise ValidationException(
                    translation(lang, en="original_plan is required", es="original_plan es requerido", slug="original-plan-required"),
                    code=400,
                )
            self._resolve_plan_field("original_plan", attrs, require_academy_owned=True, allow_global=False)
        elif "original_plan" in self.initial_data:
            self._resolve_plan_field("original_plan", attrs, require_academy_owned=True, allow_global=False)

        self._resolve_plan_field(
            "suggested_plan",
            attrs,
            require_academy_owned=False,
            allow_global=True,
            allow_other_academy=True,
        )

        translations = attrs.get("translations")
        if is_create and not translations:
            raise ValidationException(
                translation(
                    lang,
                    en="At least one translation is required",
                    es="Se requiere al menos una traducción",
                    slug="translations-required",
                ),
                code=400,
            )

        if "filters" in attrs:
            try:
                validate_plan_offer_filters(attrs.get("filters"), lang=lang)
            except DjangoValidationError as e:
                raise self._filters_validation_exception(e) from e

        return attrs

    def _filters_validation_exception(self, exc: DjangoValidationError) -> ValidationException:
        lang = self.context.get("lang", "en")
        messages = list(getattr(exc, "messages", []) or [])
        message = messages[0] if messages else translation(
            lang,
            en="Invalid plan offer filters",
            es="Los filtros de la oferta de plan no son válidos",
            slug="invalid-plan-offer-filters",
        )
        return ValidationException(message, code=400)

    def create(self, validated_data):
        translations_data = validated_data.pop("translations", [])
        original_plan = validated_data.pop("original_plan")
        suggested_plan = validated_data.pop("suggested_plan", None)

        try:
            with transaction.atomic():
                offer = PlanOffer(
                    original_plan=original_plan,
                    suggested_plan=suggested_plan,
                    show_modal=validated_data.get("show_modal", False),
                    expires_at=validated_data.get("expires_at"),
                    filters=validated_data.get("filters") or {},
                )
                offer._lang = self.context.get("lang", "en")
                offer.save()

                for item in translations_data:
                    PlanOfferTranslation.objects.create(offer=offer, **item)

                return offer
        except DjangoValidationError as e:
            raise self._filters_validation_exception(e) from e

    def update(self, instance, validated_data):
        translations_data = validated_data.pop("translations", None)
        original_plan = validated_data.pop("original_plan", None)
        suggested_plan = validated_data.pop("suggested_plan", None)

        if original_plan is not None:
            instance.original_plan = original_plan
        if "suggested_plan" in self.initial_data:
            instance.suggested_plan = suggested_plan

        for key, value in validated_data.items():
            setattr(instance, key, value)

        instance._lang = self.context.get("lang", "en")

        try:
            with transaction.atomic():
                instance.save()

                if translations_data is not None:
                    for item in translations_data:
                        PlanOfferTranslation.objects.update_or_create(
                            offer=instance,
                            lang=item["lang"],
                            defaults={
                                "title": item["title"],
                                "description": item["description"],
                                "short_description": item["short_description"],
                            },
                        )

                return instance
        except DjangoValidationError as e:
            raise self._filters_validation_exception(e) from e


class GetPaymentMethodSmallSerializer(serpy.Serializer):
    """Minimal payment method for invoice list (id, title, is_backed)."""

    id = serpy.Field()
    title = serpy.Field()
    is_backed = serpy.Field()


class GetProofOfPaymentSerializer(serpy.Serializer):
    """Proof of payment for invoice detail (staff/externally-managed invoices)."""

    id = serpy.Field()
    reference = serpy.Field()
    status = serpy.Field()
    confirmation_image_url = serpy.Field()
    provided_payment_details = serpy.Field()
    created_at = serpy.Field()
    created_by = GetUserSmallSerializer(many=False, required=False)


class GetInvoiceSmallSerializer(serpy.Serializer):
    id = serpy.Field()
    amount = serpy.Field()
    currency = GetCurrencySmallSerializer(many=False)
    paid_at = serpy.Field()
    status = serpy.Field()
    invoice_kind = serpy.Field()
    invoice_notes = serpy.Field()
    user = GetUserSmallSerializer(many=False)
    standalone_consumables = serpy.MethodField()
    payment_method = GetPaymentMethodSmallSerializer(required=False, many=False)
    created_at = serpy.Field()

    def get_standalone_consumables(self, obj):
        return list(obj.standalone_consumables.values_list("id", flat=True))


class GetMentorshipServiceSerializer(serpy.Serializer):

    id = serpy.Field()
    slug = serpy.Field()
    name = serpy.Field()
    description = serpy.Field()
    logo_url = serpy.Field()
    duration = serpy.Field()
    max_duration = serpy.Field()
    language = serpy.Field()
    missed_meeting_duration = serpy.Field()
    status = serpy.Field()
    academy = GetAcademySmallSerializer(many=False)


class GetSellerSerializer(serpy.Serializer):

    name = serpy.Field()
    user = GetUserSmallSerializer(many=False, required=False)
    is_hidden = serpy.Field()
    is_active = serpy.Field()


class GetCouponSerializer(serpy.Serializer):

    slug = serpy.Field()
    discount_type = serpy.Field()
    discount_value = serpy.Field()
    referral_type = serpy.Field()
    referral_value = serpy.Field()
    auto = serpy.Field()
    allowed_user = GetUserSmallSerializer(many=False, required=False)
    offered_at = serpy.Field()
    expires_at = serpy.Field()
    times_used = serpy.Field()
    last_used_at = serpy.Field(required=False)
    stats = serpy.Field(required=False)
    stats_updated_at = serpy.Field(required=False)


class GetAcademyCouponSerializer(serpy.Serializer):
    """Serializer for academy coupon admin (includes plans and usage limits)."""

    slug = serpy.Field()
    discount_type = serpy.Field()
    discount_value = serpy.Field()
    referral_type = serpy.Field()
    referral_value = serpy.Field()
    auto = serpy.Field()
    how_many_offers = serpy.Field()
    allowed_user = GetUserSmallSerializer(many=False, required=False)
    plans = serpy.MethodField()
    offered_at = serpy.Field()
    expires_at = serpy.Field()
    times_used = serpy.Field()
    last_used_at = serpy.Field(required=False)
    stats = serpy.Field(required=False)
    stats_updated_at = serpy.Field(required=False)

    def get_plans(self, obj):
        return GetPlanSmallTinySerializer(obj.plans.all(), many=True).data


class GetCouponWithPlansSerializer(serpy.Serializer):

    slug = serpy.Field()
    discount_type = serpy.Field()
    discount_value = serpy.Field()
    referral_type = serpy.Field()
    referral_value = serpy.Field()
    auto = serpy.Field()
    plans = serpy.MethodField()
    offered_at = serpy.Field()
    expires_at = serpy.Field()

    def get_plans(self, obj):
        return GetPlanSmallSerializer(obj.plans.all(), many=True).data


class GetAcademyServiceSmallReverseSerializer(serpy.Serializer):
    id = serpy.Field()
    academy = GetAcademySmallSerializer()
    service = GetServiceSmallSerializer()
    price_per_unit = serpy.MethodField()
    bundle_size = serpy.Field()
    max_items = serpy.Field()
    max_amount = serpy.Field()
    discount_ratio = serpy.Field()
    pricing_ratio_exceptions = serpy.Field()
    currency = serpy.MethodField()

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.context = kwargs.get("context", {})
        self.lang = kwargs.get("lang", "en")
        self.cache = kwargs.get("cache", {})

    def get_currency(self, obj: Plan):
        country_code = self.context.get("country_code")
        if country_code and country_code in obj.pricing_ratio_exceptions:
            currency = obj.currency
            x = obj.pricing_ratio_exceptions[country_code]

            code = x.get("currency")
            if code:
                currency = Currency.objects.filter(code__iexact=code).first()
                if currency is None:
                    raise ValidationException(
                        translation(
                            self.lang, en="Currency not found", es="Moneda no encontrada", slug="currency-not-found"
                        ),
                        code=404,
                    )

            if currency is None:
                currency, _ = Currency.objects.get_or_create(code="USD", defaults={"name": "US dollar", "decimals": 2})

            return GetCurrencySmallSerializer(currency, many=False).data

        return GetCurrencySmallSerializer(obj.currency, many=False).data

    def get_price_per_unit(self, obj):
        if not hasattr(self, "context") or not self.context:
            return obj.price_per_unit

        country_code = self.context.get("country_code")
        if not country_code:
            return obj.price_per_unit

        price, _, _ = apply_pricing_ratio(obj.price_per_unit, country_code, obj)
        return price


class GetAcademyServiceSmallSerializer(GetAcademyServiceSmallReverseSerializer):
    available_mentorship_service_sets = serpy.MethodField()
    available_event_type_sets = serpy.MethodField()

    def get_available_mentorship_service_sets(self, obj):
        items = obj.available_mentorship_service_sets.all()
        from breathecode.payments.serializers import GetMentorshipServiceSetSmallSerializer

        return GetMentorshipServiceSetSmallSerializer(items, many=True).data

    def get_available_event_type_sets(self, obj):
        items = obj.available_event_type_sets.all()
        from breathecode.payments.serializers import GetEventTypeSetSmallSerializer

        return GetEventTypeSetSmallSerializer(items, many=True).data


class POSTAcademyServiceSerializer(serializers.ModelSerializer):

    class Meta:
        model = AcademyService
        exclude = ()

    def validate(self, data):
        if "price_per_unit" not in data:
            raise ValidationError("You must specify a price per unit")

        return data

    def create(self, validated_data):
        academy_service = super().create(validated_data)

        return academy_service


class PUTAcademyServiceSerializer(serializers.ModelSerializer):
    currency = serializers.PrimaryKeyRelatedField(read_only=True)
    academy = serializers.PrimaryKeyRelatedField(read_only=True)
    service = serializers.PrimaryKeyRelatedField(read_only=True)

    class Meta:
        model = AcademyService
        fields = "__all__"

    def validate(self, data):

        return data

    def update(self, instance, validated_data):

        academy_service = super().update(instance, validated_data)

        return academy_service


class GetMentorshipServiceSetSmallSerializer(serpy.Serializer):
    id = serpy.Field()
    slug = serpy.Field()
    academy = GetAcademySmallSerializer(many=False)
    mentorship_services = serpy.MethodField()

    def get_mentorship_services(self, obj):
        return GetMentorshipServiceSerializer(obj.mentorship_services.filter(), many=True).data


class GetMentorshipServiceSetSerializer(GetMentorshipServiceSetSmallSerializer):
    academy_services = serpy.MethodField()
    plans = serpy.MethodField()

    def get_academy_services(self, obj):
        items = AcademyService.objects.filter(available_mentorship_service_sets=obj)
        return GetAcademyServiceSmallReverseSerializer(items, many=True).data

    def get_plans(self, obj):
        return GetPlanSmallTinySerializer(obj.plan_set.all(), many=True).data


class GetCohortSetSerializer(serpy.Serializer):
    id = serpy.Field()
    slug = serpy.Field()
    academy = GetAcademySmallSerializer(many=False)
    cohorts = serpy.MethodField()
    plans = serpy.MethodField()

    def get_cohorts(self, obj):
        return GetCohortSerializer(obj.cohorts.filter(), many=True).data

    def get_plans(self, obj):
        return GetPlanSmallTinySerializer(obj.plan_set.all(), many=True).data


class GetTinyCohortSetSerializer(serpy.Serializer):
    id = serpy.Field()
    slug = serpy.Field()
    cohorts = serpy.MethodField()

    def get_cohorts(self, obj):
        return GetCohortSerializer(obj.cohorts.filter(), many=True).data


class CohortSetSerializer(serializers.ModelSerializer):
    """Serializer for creating and updating CohortSet."""

    class Meta:
        model = CohortSet
        fields = ("slug", "academy")


class MentorshipServiceSetSerializer(serializers.ModelSerializer):
    """Serializer for creating and updating MentorshipServiceSet."""

    class Meta:
        model = MentorshipServiceSet
        fields = ("slug", "academy")


class EventTypeSetSerializer(serializers.ModelSerializer):
    """Serializer for creating and updating EventTypeSet."""

    class Meta:
        model = EventTypeSet
        fields = ("slug", "academy")


class GetEventTypeSerializer(serpy.Serializer):

    id = serpy.Field()
    slug = serpy.Field()
    name = serpy.Field()
    description = serpy.Field()
    icon_url = serpy.Field()
    lang = serpy.Field()
    allow_shared_creation = serpy.Field()


class GetEventTypeSetSmallSerializer(serpy.Serializer):

    id = serpy.Field()
    slug = serpy.Field()
    academy = GetAcademySmallSerializer(many=False)
    event_types = serpy.MethodField()

    def get_event_types(self, obj):
        return GetEventTypeSerializer(obj.event_types.filter(), many=True).data


class GetEventTypeSetSerializer(GetEventTypeSetSmallSerializer):
    academy_services = serpy.MethodField()
    plans = serpy.MethodField()

    def get_academy_services(self, obj):
        items = AcademyService.objects.filter(available_event_type_sets=obj)
        return GetAcademyServiceSmallReverseSerializer(items, many=True).data

    def get_plans(self, obj):
        return GetPlanSmallTinySerializer(obj.plan_set.all(), many=True).data


class GetAbstractIOweYouSmallSerializer(serpy.Serializer):
    id = serpy.Field()
    status = serpy.Field()
    user = GetUserSmallSerializer(many=False)
    plans = serpy.ManyToManyField(GetPlanSmallTinySerializer(attr="plans", many=True))
    selected_cohort_set = GetCohortSetSerializer(many=False, required=False)


class GetConversionInvoiceSerializer(serpy.Serializer):
    """Invoice fields needed to calculate commissions on the frontend."""

    id = serpy.Field()
    amount = serpy.Field()
    amount_refunded = serpy.Field()
    currency = GetCurrencySmallSerializer(many=False)
    paid_at = serpy.Field()
    status = serpy.Field()
    refunded_at = serpy.Field()


class GetConversionIOweYouSerializer(serpy.Serializer):
    """Subscription / PlanFinancing payload for conversion attribution reporting."""

    id = serpy.Field()
    status = serpy.Field()
    status_message = serpy.Field()
    user = GetUserSmallSerializer(many=False)
    academy = GetAcademySmallSerializer(many=False)
    plans = serpy.ManyToManyField(GetPlanSmallTinySerializer(attr="plans", many=True))
    conversion_info = serpy.Field()
    invoices = serpy.MethodField()
    next_payment_at = serpy.Field()
    valid_until = serpy.Field()
    created_at = serpy.Field()

    def get_invoices(self, obj):
        return GetConversionInvoiceSerializer(obj.invoices.all().order_by("paid_at"), many=True).data


class GetConversionSubscriptionSerializer(GetConversionIOweYouSerializer):
    paid_at = serpy.Field()
    pay_every = serpy.Field()
    pay_every_unit = serpy.Field()


class GetConversionPlanFinancingSerializer(GetConversionIOweYouSerializer):
    plan_expires_at = serpy.Field()
    monthly_price = serpy.Field()
    how_many_installments = serpy.Field()
    installments_paid = serpy.Field()
    initial_payment_amount = serpy.Field()


class GetBagSerializer(serpy.Serializer):
    id = serpy.Field()
    service_items = serpy.MethodField()
    plans = serpy.MethodField()
    plan_addons = serpy.MethodField()
    coupons = serpy.MethodField()
    status = serpy.Field()
    type = serpy.Field()
    is_recurrent = serpy.Field()
    was_delivered = serpy.Field()
    amount_per_month = serpy.Field()
    amount_per_quarter = serpy.Field()
    amount_per_half = serpy.Field()
    amount_per_year = serpy.Field()
    plan_addons_amount = serpy.Field()
    discounted_plan_addons_amount = serpy.MethodField()
    discounted_amount_per_month = serpy.Field()
    discounted_amount_per_quarter = serpy.Field()
    discounted_amount_per_half = serpy.Field()
    discounted_amount_per_year = serpy.Field()

    token = serpy.Field()
    seat_service_item = serpy.MethodField()
    expires_at = serpy.Field()

    def get_service_items(self, obj):
        return GetServiceItemSerializer(obj.service_items.filter(), many=True).data

    def get_seat_service_item(self, obj: Bag):
        if not obj.seat_service_item or obj.seat_service_item.service.type != "SEAT":
            return None

        return GetServiceItemSerializer(obj.seat_service_item, many=False).data

    def get_plans(self, obj):
        # When serializing plans from a Bag, we can pass extra context so nested
        # financing options know about country_code and bag coupons, allowing
        # them to expose discounted_monthly_price.
        context = {
            "country_code": getattr(obj, "country_code", None),
            "coupons": list(obj.coupons.all()),
        }

        return GetPlanSmallSerializer(obj.plans.filter(), many=True, context=context).data

    def get_plan_addons(self, obj):
        context = {
            "country_code": getattr(obj, "country_code", None),
            "coupons": list(obj.coupons.all()),
        }

        return PlanAddOnSmallSerializer(obj.plan_addons.all(), many=True, context=context).data

    def get_coupons(self, obj: Bag):
        """
        Return coupons enriched with the bag context, including where
        (which plans / plan_addons inside this bag) each coupon is applied.

        This allows the frontend to show more detailed information about
        the scope of each discount.
        """
        from . import actions

        coupons = list(obj.coupons.all())
        if not coupons:
            return []

        coupon_map: dict[int, dict] = {}
        for coupon in coupons:
            data = GetCouponSerializer(coupon, many=False).data

            data["applied_plans"] = []
            data["applied_plan_addons"] = []
            coupon_map[coupon.id] = data

        bag_plans = list(obj.plans.all())
        for plan in bag_plans:
            eligible = actions.get_coupons_for_plan(plan, coupons)
            if not eligible:
                continue

            for coupon in eligible:
                slug = plan.slug
                applied = coupon_map[coupon.id]["applied_plans"]
                if slug not in applied:
                    applied.append(slug)

        bag_plan_addons = list(obj.plan_addons.all())
        for addon in bag_plan_addons:
            eligible = actions.get_coupons_for_plan(addon, coupons)
            if not eligible:
                continue

            for coupon in eligible:
                slug = addon.slug
                applied = coupon_map[coupon.id]["applied_plan_addons"]
                if slug not in applied:
                    applied.append(slug)

        return list(coupon_map.values())

    def get_discounted_plan_addons_amount(self, obj: Bag):
        from . import actions

        coupons = list(obj.coupons.all())
        _, total_after = actions.get_plan_addons_amounts_with_coupons(obj, coupons, lang="en")
        return total_after


class CreditNoteSerializer(serpy.Serializer):
    id = serpy.Field()
    amount = serpy.Field()
    currency = GetCurrencySmallSerializer()
    reason = serpy.Field()
    issued_at = serpy.Field()
    status = serpy.Field()
    legal_text = serpy.Field()
    country_code = serpy.Field()
    breakdown = serpy.Field()
    refund_stripe_id = serpy.Field()
    created_at = serpy.Field()
    updated_at = serpy.Field()
    invoice = GetInvoiceSmallSerializer(many=False)
    invoice_credit_notes = serpy.MethodField()

    def get_invoice_credit_notes(self, obj):
        """Return all credit notes for the invoice associated with this credit note."""
        if not obj.invoice:
            return []

        try:
            # Get all credit notes for this invoice, ordered by creation date
            credit_notes = obj.invoice.credit_notes.all().order_by("created_at")
            return CreditNoteSerializer(credit_notes, many=True).data
        except Exception:
            return []


class CreditLedgerEntrySerializer(serpy.Serializer):
    id = serpy.Field()
    scope = serpy.Field()
    amount = serpy.Field()
    entry_type = serpy.Field()
    notes = serpy.Field()
    created_at = serpy.Field()
    user_id = serpy.Field()
    plan_financing_id = serpy.Field()
    subscription_id = serpy.Field()
    source_invoice_id = serpy.Field()


class GetUserCreditLedgerEntrySerializer(CreditLedgerEntrySerializer):
    user = GetUserSmallSerializer(many=False)
    source_invoice = GetInvoiceSmallSerializer(many=False, required=False)
    plan_financing = serpy.MethodField()
    plans = serpy.MethodField()

    def get_plan_financing(self, obj):
        if not obj.plan_financing:
            return None
        return {
            "id": obj.plan_financing.id,
            "status": obj.plan_financing.status,
            "how_many_installments": obj.plan_financing.how_many_installments,
            "installments_paid": obj.plan_financing.installments_paid,
            "next_payment_at": obj.plan_financing.next_payment_at,
        }

    def get_plans(self, obj):
        if not obj.plan_financing:
            return []
        return GetPlanSmallTinySerializer(obj.plan_financing.plans.all(), many=True).data


# Backwards-compatible alias.


class GetInvoiceSerializer(GetInvoiceSmallSerializer):
    id = serpy.Field()
    amount = serpy.Field()
    paid_at = serpy.Field()
    status = serpy.Field()
    externally_managed = serpy.Field()
    currency = GetCurrencySmallSerializer()
    bag = GetBagSerializer(many=False)

    amount_refunded = serpy.Field()
    stripe_id = serpy.Field()
    refund_stripe_id = serpy.Field()
    refunded_at = serpy.Field()
    amount_breakdown = serpy.Field()
    credit_notes = serpy.MethodField()
    credit_entries = serpy.MethodField()
    standalone_consumables = serpy.MethodField()
    payment_method = serpy.MethodField()
    proof = serpy.MethodField()

    def get_credit_notes(self, obj):
        import logging

        logger = logging.getLogger(__name__)

        # Refresh invoice to avoid stale RelatedManager issues
        if hasattr(obj, "refresh_from_db"):
            try:
                logger.debug(f"GetInvoiceSerializer.get_credit_notes: Refreshing Invoice(id={obj.id})")
                obj.refresh_from_db()
            except Exception as e:
                logger.warning(f"GetInvoiceSerializer.get_credit_notes: Failed to refresh Invoice(id={obj.id}): {e}")

        try:
            credit_notes_list = list(obj.credit_notes.all())
            return CreditNoteSerializer(credit_notes_list, many=True).data
        except TypeError as e:
            logger.error(
                f"GetInvoiceSerializer.get_credit_notes: RelatedManager error for Invoice(id={obj.id}).credit_notes: {e}"
            )
            return []

    def get_standalone_consumables(self, obj):
        consumables_qs = obj.standalone_consumables.select_related("service_item__service", "user")
        consumables = list(consumables_qs)
        return GetConsumableForInvoiceSerializer(consumables, many=True).data

    def get_credit_entries(self, obj):
        return CreditLedgerEntrySerializer(obj.credit_entries.order_by("created_at"), many=True).data

    def get_payment_method(self, obj):
        if obj.payment_method_id and obj.payment_method:
            return GetPaymentMethod(obj.payment_method, many=False).data
        return None

    def get_proof(self, obj):
        if getattr(obj, "proof_id", None) and getattr(obj, "proof", None):
            return GetProofOfPaymentSerializer(obj.proof, many=False).data
        return None

class GetAbstractIOweYouSerializer(serpy.Serializer):

    id = serpy.Field()
    status = serpy.Field()
    status_message = serpy.Field()

    user = GetUserSmallSerializer(many=False)
    academy = GetAcademySmallSerializer(many=False)

    selected_cohort_set = GetCohortSetSerializer(many=False, required=False)
    selected_mentorship_service_set = GetMentorshipServiceSetSerializer(many=False, required=False)
    selected_event_type_set = GetEventTypeSetSerializer(many=False, required=False)

    plans = serpy.ManyToManyField(GetPlanSmallSerializer(attr="plans", many=True))
    invoices = serpy.MethodField()
    has_invoice = serpy.MethodField()
    has_paid_invoice = serpy.MethodField()

    next_payment_at = serpy.Field()
    valid_until = serpy.Field()

    def __init__(self, *args, **kwargs):
        # None: callers outside me/subscription keep the invoice list and skip the renewal preview.
        # False: light payload. True: invoices plus the renewal amount.
        if "include_billing" in kwargs:
            self.include_billing = bool(kwargs.pop("include_billing"))
        else:
            self.include_billing = None
        super().__init__(*args, **kwargs)

    def get_invoices(self, obj):
        if self.include_billing is False:
            return []
        return GetInvoiceSerializer(obj.invoices.all(), many=True).data

    def _invoice_amounts(self, obj):
        cache = getattr(self, "_invoice_amount_cache", None)
        if cache is None:
            cache = {}
            self._invoice_amount_cache = cache
        if obj.pk not in cache:
            cache[obj.pk] = list(obj.invoices.values_list("amount", flat=True))
        return cache[obj.pk]

    def get_has_invoice(self, obj):
        if self.include_billing is not False:
            return None
        return any((amount or 0) >= 0 for amount in self._invoice_amounts(obj))

    def get_has_paid_invoice(self, obj):
        if self.include_billing is not False:
            return None
        return any((amount or 0) > 0 for amount in self._invoice_amounts(obj))

    # Billing team and seat information
    has_billing_team = serpy.MethodField()
    seats_count = serpy.MethodField()
    seats_limit = serpy.MethodField()

    def get_has_billing_team(self, obj):
        """Check if this financing/subscription has a billing team."""
        return hasattr(obj, "subscriptionbillingteam") or hasattr(obj, "team")

    def get_seats_count(self, obj):
        """Get number of active seats in the billing team."""
        if hasattr(obj, "subscriptionbillingteam"):
            return obj.subscriptionbillingteam.seats.filter(is_active=True).count()
        if hasattr(obj, "team"):
            return obj.team.seats.filter(is_active=True).count()
        return None

    def get_seats_limit(self, obj):
        """Get total seat limit for the billing team."""
        if hasattr(obj, "subscriptionbillingteam"):
            return obj.subscriptionbillingteam.seats_limit
        if hasattr(obj, "team"):
            return obj.team.seats_limit
        return None


class GetPlanFinancingSerializer(GetAbstractIOweYouSerializer):
    plan_expires_at = serpy.Field()
    monthly_price = serpy.Field()
    how_many_installments = serpy.Field()
    initial_payment_amount = serpy.Field()
    grace_period_duration = serpy.Field()
    grace_period_duration_unit = serpy.Field()
    created_by_admin = serpy.Field()
    credit_balance = serpy.MethodField()
    remaining_installments = serpy.MethodField()
    credit_entries = serpy.MethodField()

    def get_credit_balance(self, obj):
        from breathecode.payments.actions import get_credit_balance

        return get_credit_balance(obj)

    def get_remaining_installments(self, obj):
        from breathecode.payments.actions import get_remaining_installments

        return get_remaining_installments(obj)

    def get_credit_entries(self, obj):
        return CreditLedgerEntrySerializer(obj.credit_entries.order_by("created_at"), many=True).data


class GetSubscriptionHookSerializer(GetAbstractIOweYouSerializer):
    paid_at = serpy.Field()
    last_status_change_at = serpy.Field()
    is_refundable = serpy.Field()

    pay_every = serpy.Field()
    pay_every_unit = serpy.Field()


class GetSubscriptionSerializer(GetAbstractIOweYouSerializer):
    paid_at = serpy.Field()
    created_at = serpy.Field()
    last_status_change_at = serpy.Field()
    is_refundable = serpy.Field()

    pay_every = serpy.Field()
    pay_every_unit = serpy.Field()

    currency = serpy.MethodField()
    next_renewal_amount = serpy.MethodField()
    service_items = serpy.MethodField()

    def get_currency(self, obj):
        currency = obj.currency
        if currency is None:
            last_invoice = obj.invoices.order_by("-paid_at").first()
            if last_invoice:
                currency = last_invoice.currency
        if currency is None:
            return None
        return GetCurrencySmallSerializer(currency, many=False).data

    def get_next_renewal_amount(self, obj):
        if self.include_billing is not True:
            return None

        from breathecode.payments.actions import preview_subscription_renewal_amount

        return preview_subscription_renewal_amount(obj)

    def get_service_items(self, obj):
        return GetServiceItemSerializer(obj.service_items.filter(), many=True).data


class ServiceSerializer(serializers.ModelSerializer):

    class Meta:
        model = Service
        fields = "__all__"

    def validate(self, attrs):
        return attrs


class ServiceItemSerializer(serializers.ModelSerializer):
    status_fields = ["unit_type"]

    class Meta:
        model = ServiceItem
        fields = "__all__"

    def validate(self, attrs):
        return attrs

    def create(self, validated_data):
        # Use the model's get_or_create_for_service method which encapsulates
        # the business logic for ServiceItem uniqueness
        service_item, created = ServiceItem.get_or_create_for_service(
            service=validated_data.get("service"),
            how_many=validated_data.get("how_many"),
            unit_type=validated_data.get("unit_type", "UNIT"),
            is_renewable=validated_data.get("is_renewable", False),
            is_team_allowed=validated_data.get("is_team_allowed", False),
            renew_at=validated_data.get("renew_at", 1),
            renew_at_unit=validated_data.get("renew_at_unit", "MONTH"),
            sort_priority=validated_data.get("sort_priority", 1),
        )
        return service_item


class ServiceItemUpdateSerializer(serializers.ModelSerializer):
    """Update only mutable ServiceItem fields after creation."""

    class Meta:
        model = ServiceItem
        fields = ["is_team_allowed", "sort_priority"]

    def validate(self, attrs):
        allowed_keys = {"is_team_allowed", "sort_priority"}
        if not (allowed_keys & set(self.initial_data.keys())):
            raise ValidationException(
                translation(
                    en="At least one updatable field is required: is_team_allowed, sort_priority",
                    es="Se requiere al menos un campo actualizable: is_team_allowed, sort_priority",
                    slug="no-updatable-fields",
                ),
                code=400,
            )
        return attrs

    def update(self, instance, validated_data):
        for field, value in validated_data.items():
            setattr(instance, field, value)
        instance.save()
        return instance


class DuplicatePlanSerializer(serializers.Serializer):
    slug = serializers.SlugField(required=False, max_length=60)
    title = serializers.CharField(required=False, allow_blank=True, max_length=100)

    def __init__(self, *args, **kwargs):
        self.lang = kwargs.pop("lang", "en")
        super().__init__(*args, **kwargs)

    def validate_slug(self, value):
        if Plan.objects.filter(slug=value).exists():
            raise ValidationException(
                translation(
                    self.lang,
                    en="A plan with this slug already exists",
                    es="Ya existe un plan con este slug",
                    slug="slug-already-exists",
                ),
                code=400,
            )

        return value


class PlanSerializer(serializers.ModelSerializer):
    status_fields = ["status", "renew_every_unit", "trial_duration_unit", "time_of_life_unit"]

    class Meta:
        model = Plan
        fields = "__all__"

    def validate(self, attrs):
        instance = getattr(self, "instance", None)
        old_status = instance.status if instance else None

        incoming_status = attrs.get("status")
        if incoming_status is None:
            incoming_status = old_status if instance else Plan.Status.DRAFT

        transitioning_to_discontinued = incoming_status == Plan.Status.DISCONTINUED and (
            instance is None or old_status != Plan.Status.DISCONTINUED
        )

        if transitioning_to_discontinued:
            reason = attrs.get("discontinued_reason")
            if reason is None and instance is not None and "discontinued_reason" not in attrs:
                reason = instance.discontinued_reason

            if reason is None or (isinstance(reason, str) and not reason.strip()):
                raise ValidationException(
                    translation(
                        en="discontinued_reason is required when setting plan status to DISCONTINUED",
                        es="discontinued_reason es obligatorio al poner el plan en DISCONTINUED",
                    ),
                    slug="discontinued-reason-required",
                    code=400,
                )

        return attrs

    def create(self, validated_data):
        m2m_fields = {}

        for key in list(validated_data.keys()):
            try:
                field = Plan._meta.get_field(key)
            except FieldDoesNotExist:  # pragma: no cover - defensive safeguard
                continue

            if field.many_to_many:
                m2m_fields[key] = validated_data.pop(key)

        instance = Plan.objects.create(**validated_data)

        for key, value in m2m_fields.items():
            relation = getattr(instance, key)

            if value is None:
                relation.clear()
                continue

            relation.set(value)

        return instance

    def update(self, instance, validated_data):
        m2m_updates = {}

        for key, value in validated_data.items():
            try:
                field = instance._meta.get_field(key)
            except FieldDoesNotExist:  # pragma: no cover - defensive safeguard
                setattr(instance, key, value)
                continue

            if field.many_to_many:
                m2m_updates[key] = value
                continue

            setattr(instance, key, value)

        instance.save()

        for key, value in m2m_updates.items():
            relation = getattr(instance, key)

            if value is None:
                relation.clear()
                continue

            relation.set(value)

        return instance


class PutPlanSerializer(PlanSerializer):
    status_fields = ["status", "renew_every_unit", "trial_duration_unit", "time_of_life_unit"]

    class Meta:
        model = Plan
        fields = "__all__"


class PutPlanFeaturesSerializer(serializers.Serializer):
    """Create, attach, update or fork shared PlanFeatures for a plan."""

    bullets = serializers.JSONField(required=False)
    plan_features_id = serializers.IntegerField(required=False)
    fork = serializers.BooleanField(required=False, default=False)
    mode = serializers.ChoiceField(choices=["create"], required=False)

    def __init__(self, *args, **kwargs):
        self.lang = kwargs.pop("lang", "en")
        super().__init__(*args, **kwargs)

    def validate_bullets(self, value):
        if not isinstance(value, dict):
            raise ValidationException(
                translation(
                    self.lang,
                    en="bullets must be an object keyed by language code",
                    es="bullets debe ser un objeto con claves de idioma",
                    slug="invalid-bullets-format",
                ),
                code=400,
            )

        cleaned: dict[str, list[dict[str, Any]]] = {}
        for lang_key, items in value.items():
            if not isinstance(lang_key, str) or not lang_key.strip():
                raise ValidationException(
                    translation(
                        self.lang,
                        en="Each bullets key must be a non-empty language code",
                        es="Cada clave de bullets debe ser un código de idioma no vacío",
                        slug="invalid-bullets-language",
                    ),
                    code=400,
                )

            if not isinstance(items, list):
                raise ValidationException(
                    translation(
                        self.lang,
                        en=f'bullets["{lang_key}"] must be a list',
                        es=f'bullets["{lang_key}"] debe ser una lista',
                        slug="invalid-bullets-list",
                    ),
                    code=400,
                )

            cleaned_items = []
            for index, item in enumerate(items):
                if not isinstance(item, dict):
                    raise ValidationException(
                        translation(
                            self.lang,
                            en=f'bullets["{lang_key}"][{index}] must be an object with title and description',
                            es=f'bullets["{lang_key}"][{index}] debe ser un objeto con title y description',
                            slug="invalid-bullet-item",
                        ),
                        code=400,
                    )

                title = item.get("title")
                description = item.get("description")
                if title is not None and not isinstance(title, str):
                    raise ValidationException(
                        translation(
                            self.lang,
                            en=f'bullets["{lang_key}"][{index}].title must be a string or null',
                            es=f'bullets["{lang_key}"][{index}].title debe ser string o null',
                            slug="invalid-bullet-title",
                        ),
                        code=400,
                    )
                if description is not None and not isinstance(description, str):
                    raise ValidationException(
                        translation(
                            self.lang,
                            en=f'bullets["{lang_key}"][{index}].description must be a string or null',
                            es=f'bullets["{lang_key}"][{index}].description debe ser string o null',
                            slug="invalid-bullet-description",
                        ),
                        code=400,
                    )

                cleaned_items.append({"title": title, "description": description})

            cleaned[lang_key.strip()] = cleaned_items

        return cleaned

    def validate(self, attrs):
        plan_features_id = attrs.get("plan_features_id")
        bullets = attrs.get("bullets")
        fork = attrs.get("fork", False)
        mode = attrs.get("mode")

        if plan_features_id is not None and bullets is not None:
            raise ValidationException(
                translation(
                    self.lang,
                    en="Send either plan_features_id to reuse, or bullets to create/update/fork",
                    es="Envía plan_features_id para reutilizar, o bullets para crear/actualizar/fork",
                    slug="plan-features-conflicting-payload",
                ),
                code=400,
            )

        if plan_features_id is None and bullets is None:
            raise ValidationException(
                translation(
                    self.lang,
                    en="Provide plan_features_id or bullets",
                    es="Proporciona plan_features_id o bullets",
                    slug="plan-features-missing-payload",
                ),
                code=400,
            )

        if fork and plan_features_id is not None:
            raise ValidationException(
                translation(
                    self.lang,
                    en="fork requires bullets, not plan_features_id",
                    es="fork requiere bullets, no plan_features_id",
                    slug="plan-features-invalid-fork",
                ),
                code=400,
            )

        if mode == "create" and bullets is None:
            raise ValidationException(
                translation(
                    self.lang,
                    en='mode "create" requires bullets',
                    es='mode "create" requiere bullets',
                    slug="plan-features-create-requires-bullets",
                ),
                code=400,
            )

        if plan_features_id is not None:
            plan_features = PlanFeatures.objects.filter(id=plan_features_id).first()
            if not plan_features:
                raise ValidationException(
                    translation(
                        self.lang,
                        en="Plan features not found",
                        es="Features del plan no existen",
                        slug="plan-features-not-found",
                    ),
                    code=404,
                )
            attrs["plan_features"] = plan_features

        return attrs

    def save(self, plan: Plan):
        plan_features_id = self.validated_data.get("plan_features_id")
        bullets = self.validated_data.get("bullets")
        fork = self.validated_data.get("fork", False)
        mode = self.validated_data.get("mode")

        # Reuse an existing PlanFeatures
        if plan_features_id is not None:
            plan_features = self.validated_data["plan_features"]
            plan.features = plan_features
            plan.save(update_fields=["features"])
            return plan_features

        # Fork: new PlanFeatures for this plan only
        if fork:
            plan_features = PlanFeatures.objects.create(bullets=bullets)
            plan.features = plan_features
            plan.save(update_fields=["features"])
            return plan_features

        # Force create a new shared record for this plan
        if mode == "create" or not plan.features_id:
            plan_features = PlanFeatures.objects.create(bullets=bullets)
            plan.features = plan_features
            plan.save(update_fields=["features"])
            return plan_features

        # Update bullets on the shared PlanFeatures (affects all linked plans)
        plan_features = plan.features
        plan_features.bullets = bullets
        plan_features.save(update_fields=["bullets"])
        return plan_features


class FinancingOptionSerializer(serializers.ModelSerializer):
    """Serializer for creating and updating FinancingOption"""

    class Meta:
        model = FinancingOption
        fields = ["id", "academy", "monthly_price", "how_many_months", "currency", "pricing_ratio_exceptions"]
        read_only_fields = ["id", "academy"]

    def validate_monthly_price(self, value):
        if value <= 0:
            raise ValidationException(
                translation(
                    en="Monthly price must be greater than 0",
                    es="El precio mensual debe ser mayor que 0",
                ),
                slug="invalid-monthly-price",
                code=400,
            )
        return value

    def validate_how_many_months(self, value):
        if value <= 0:
            raise ValidationException(
                translation(
                    en="Number of months must be greater than 0",
                    es="El número de meses debe ser mayor que 0",
                ),
                slug="invalid-months",
                code=400,
            )
        return value

    def create(self, validated_data):
        from breathecode.admissions.models import Academy

        # Get academy from validated_data or from save() kwargs
        # The view calls serializer.save(academy_id=academy_id)
        academy_id = validated_data.pop("academy_id", None)
        academy = validated_data.get("academy")

        # Convert academy_id to Academy instance if needed
        if academy_id and not academy:
            academy = Academy.objects.filter(id=academy_id).first()
            if not academy:
                raise ValidationException(
                    translation(
                        en="Academy not found",
                        es="Academia no encontrada",
                    ),
                    slug="academy-not-found",
                    code=404,
                )

        # Use the model's get_or_create_for_academy method which encapsulates
        # the business logic for FinancingOption uniqueness
        financing_option, created = FinancingOption.get_or_create_for_academy(
            academy=academy,
            monthly_price=validated_data.get("monthly_price"),
            currency=validated_data.get("currency"),
            how_many_months=validated_data.get("how_many_months"),
            pricing_ratio_exceptions=validated_data.get("pricing_ratio_exceptions"),
        )
        return financing_option

    def update(self, instance, validated_data):
        for key in validated_data:
            setattr(instance, key, validated_data[key])
        instance.save()
        return instance


class GetPaymentMethod(serpy.Serializer):
    id = serpy.Field()
    title = serpy.Field()
    is_backed = serpy.Field()
    lang = serpy.Field()
    is_credit_card = serpy.Field()
    is_crypto = serpy.Field()
    is_financing_managed_by_provider = serpy.Field()
    description = serpy.Field()
    third_party_link = serpy.Field()
    qr_url = serpy.Field()
    logo_urls = serpy.Field()
    provider_settings = serpy.Field()
    academy = GetAcademySmallSerializer(required=False, many=False)
    currency = GetCurrencySmallSerializer(required=False, many=False)
    included_country_codes = serpy.Field()
    visibility = serpy.Field()
    deprecated = serpy.Field()
    plans = serpy.ManyToManyField(GetPlanSmallTinySerializer(attr="plans", many=True))


class PaymentMethodSerializer(serializers.ModelSerializer):
    currency = serializers.SlugRelatedField(
        slug_field="code",
        queryset=Currency.objects.all(),
        required=False,
        allow_null=True,
    )
    academy = serializers.PrimaryKeyRelatedField(read_only=True)
    plans = serializers.PrimaryKeyRelatedField(queryset=Plan.objects.all(), many=True, required=False)

    class Meta:
        model = PaymentMethod
        fields = (
            "id",
            "title",
            "description",
            "third_party_link",
            "qr_url",
            "logo_urls",
            "provider_settings",
            "plans",
            "is_backed",
            "lang",
            "is_credit_card",
            "is_crypto",
            "is_financing_managed_by_provider",
            "currency",
            "academy",
            "included_country_codes",
            "visibility",
            "deprecated",
        )

    def validate_qr_url(self, value):
        if value in (None, ""):
            return None

        url = value.strip() if isinstance(value, str) else value
        url_validator = URLValidator(schemes=["https"])
        try:
            url_validator(url)
        except DjangoValidationError:
            raise serializers.ValidationError("qr_url must be a valid HTTPS URL")

        return url

    def validate_logo_urls(self, value):
        if value in (None, ""):
            return []

        if not isinstance(value, list):
            raise serializers.ValidationError("logo_urls must be a list")

        if len(value) > 10:
            raise serializers.ValidationError("logo_urls cannot contain more than 10 items")

        url_validator = URLValidator()
        validated_urls = []

        for item in value:
            if not isinstance(item, str) or not item.strip():
                raise serializers.ValidationError("Each logo URL must be a non-empty string")

            url = item.strip()
            try:
                url_validator(url)
            except DjangoValidationError:
                raise serializers.ValidationError(f"Invalid logo URL: {url}")

            validated_urls.append(url)

        return validated_urls

    def validate_provider_settings(self, value):
        if value in (None, ""):
            return {}

        if not isinstance(value, dict):
            raise serializers.ValidationError("provider_settings must be a JSON object")

        stripe_types = value.get("stripe_payment_method_types")
        if stripe_types is None:
            return value

        if not isinstance(stripe_types, list):
            raise serializers.ValidationError("stripe_payment_method_types must be a list")

        allowed = ", ".join(sorted(PaymentMethod.StripeCheckoutPaymentMethodType.values))
        for item in stripe_types:
            if not isinstance(item, str) or item not in PaymentMethod.StripeCheckoutPaymentMethodType.values:
                raise serializers.ValidationError(
                    f"Unsupported stripe_payment_method_types value. Allowed values: {allowed}"
                )

        return value

    def validate(self, attrs):
        provider_settings = attrs.get("provider_settings", getattr(self.instance, "provider_settings", {}))
        is_credit_card = attrs.get("is_credit_card", getattr(self.instance, "is_credit_card", False))
        is_crypto = attrs.get("is_crypto", getattr(self.instance, "is_crypto", False))

        if isinstance(provider_settings, dict):
            stripe_types = provider_settings.get("stripe_payment_method_types", [])
            if stripe_types and is_credit_card:
                raise serializers.ValidationError(
                    "Credit card payment methods cannot define stripe_payment_method_types."
                )
            if stripe_types and is_crypto:
                raise serializers.ValidationError("Crypto payment methods cannot define stripe_payment_method_types.")

        return attrs


class GetConsumptionSessionSerializer(serpy.Serializer):
    id = serpy.Field()
    operation_code = serpy.Field()
    eta = serpy.Field()
    duration = serpy.Field()
    how_many = serpy.Field()
    status = serpy.Field()
    was_discounted = serpy.Field()
    request = serpy.Field()
    path = serpy.Field()
    related_id = serpy.Field()
    related_slug = serpy.Field()
    user = GetUserSmallSerializer(required=False)


class BillingTeamAutoRechargeSerializer(serializers.Serializer):
    """
    Input serializer for updating billing team auto-recharge settings.

    Used for PUT /v2/payments/subscription/{id}/billing-team
    """

    auto_recharge_enabled = serializers.BooleanField(required=False)
    recharge_threshold_amount = serializers.DecimalField(
        max_digits=10,
        decimal_places=2,
        required=False,
        min_value=0,
        help_text="Balance threshold to trigger recharge (in subscription currency)",
    )
    recharge_amount = serializers.DecimalField(
        max_digits=10,
        decimal_places=2,
        required=False,
        min_value=0,
        help_text="Amount to recharge when threshold is reached",
    )
    max_period_spend = serializers.DecimalField(
        max_digits=10,
        decimal_places=2,
        required=False,
        allow_null=True,
        min_value=0,
        help_text="Maximum spending per monthly period (null = unlimited)",
    )


class AcademyPaymentSettingsPUTSerializer(serializers.ModelSerializer):
    """
    Serializer for updating academy payment settings.

    Allows updating payment-related configuration for an academy including
    Stripe and Coinbase API keys, webhook secrets, and publishable keys.
    """

    class Meta:
        model = AcademyPaymentSettings
        fields = [
            "stripe_api_key",
            "stripe_webhook_secret",
            "stripe_publishable_key",
            "coinbase_api_key",
            "coinbase_webhook_secret",
        ]
        extra_kwargs = {
            "stripe_api_key": {"required": False, "allow_blank": True},
            "stripe_webhook_secret": {"required": False, "allow_blank": True},
            "stripe_publishable_key": {"required": False, "allow_blank": True},
            "coinbase_api_key": {"required": False, "allow_blank": True, "allow_null": True},
            "coinbase_webhook_secret": {"required": False, "allow_blank": True, "allow_null": True},
        }


class CouponSerializer(serializers.ModelSerializer):
    """Serializer for creating and updating Coupon"""

    class Meta:
        model = Coupon
        fields = [
            "slug",
            "discount_type",
            "discount_value",
            "referral_type",
            "referral_value",
            "auto",
            "how_many_offers",
            "plans",
            "offered_at",
            "expires_at",
            "allowed_user",
            "seller",
            "referred_buyer",
        ]
        extra_kwargs = {
            "slug": {"required": True},
            "discount_type": {"required": True},
            "discount_value": {"required": True},
            "offered_at": {"required": False, "allow_null": True},
            "expires_at": {"required": False, "allow_null": True},
            "allowed_user": {"required": False, "allow_null": True},
            "seller": {"required": False, "allow_null": True},
            "referred_buyer": {"required": False, "allow_null": True},
        }

    def validate(self, attrs):
        return attrs

    def create(self, validated_data):
        m2m_fields = {}

        for key in list(validated_data.keys()):
            try:
                field = Coupon._meta.get_field(key)
            except FieldDoesNotExist:  # pragma: no cover - defensive safeguard
                continue

            if field.many_to_many:
                m2m_fields[key] = validated_data.pop(key)

        instance = Coupon.objects.create(**validated_data)

        for key, value in m2m_fields.items():
            relation = getattr(instance, key)

            if value is None:
                relation.clear()
                continue

            relation.set(value)

        return instance

    def update(self, instance, validated_data):
        m2m_updates = {}

        for key, value in validated_data.items():
            try:
                field = instance._meta.get_field(key)
            except FieldDoesNotExist:  # pragma: no cover - defensive safeguard
                setattr(instance, key, value)
                continue

            if field.many_to_many:
                m2m_updates[key] = value
                continue

            setattr(instance, key, value)

        instance.save()

        for key, value in m2m_updates.items():
            relation = getattr(instance, key)

            if value is None:
                relation.clear()
                continue

            relation.set(value)

        return instance


class GetActiveUsersBillItemSerializer(serpy.Serializer):
    id = serpy.Field()
    cohort = GetCohortSerializer()
    user_count = serpy.Field()
    amount = serpy.Field()
    user_ids = serpy.Field()
    notes = serpy.Field()


class GetActiveUsersBillSmallSerializer(serpy.Serializer):
    id = serpy.Field()
    academy = GetAcademySmallSerializer()
    billing_date = serpy.Field()
    title = serpy.Field()
    status = serpy.Field()
    currency_code = serpy.Field()
    price_per_user = serpy.Field()
    unique_user_count = serpy.Field()
    duplicate_user_count = serpy.Field()
    total_amount = serpy.Field()
    notes = serpy.Field()
    created_at = serpy.Field()


class GetActiveUsersBillDetailSerializer(GetActiveUsersBillSmallSerializer):
    items = serpy.MethodField()

    def get_items(self, obj):
        return GetActiveUsersBillItemSerializer(obj.items.all().order_by("cohort_id"), many=True).data
