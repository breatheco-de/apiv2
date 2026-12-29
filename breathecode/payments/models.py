from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import random
import re
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Awaitable, Optional, Protocol, TypeVar

from asgiref.sync import sync_to_async
from capyc.core.i18n import translation
from capyc.rest_framework.exceptions import ValidationException
from currencies import Currency as CurrencyFormatter
from django import forms
from django.contrib.auth.models import Group, Permission, User
from django.core.handlers.wsgi import WSGIRequest
from django.core.validators import MaxValueValidator
from django.db import models
from django.db.models import Q, QuerySet
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from breathecode.admissions.models import Academy, Cohort, Country
from breathecode.authenticate.actions import get_user_settings
from breathecode.authenticate.models import UserInvite
from breathecode.events.models import EventType
from breathecode.mentorship.models import MentorshipService
from breathecode.payments import signals
from breathecode.utils.validators.language import validate_language_code

# https://devdocs.prestashop-project.org/1.7/webservice/resources/warehouses/

# ⬇⬇⬇⬇⬇⬇⬇⬇⬇⬇⬇⬇⬇⬇⬇⬇⬇⬇⬇⬇⬇⬇⬇⬇⬇⬇⬇⬇⬇⬇⬇⬇⬇⬇⬇⬇⬇⬇⬇⬇⬇⬇⬇⬇⬇⬇⬇⬇⬇⬇⬇⬇⬇ #
# ↕           Remember do not save the card info in the backend            ↕ #
# ⬆⬆⬆⬆⬆⬆⬆⬆⬆⬆⬆⬆⬆⬆⬆⬆⬆⬆⬆⬆⬆⬆⬆⬆⬆⬆⬆⬆⬆⬆⬆⬆⬆⬆⬆⬆⬆⬆⬆⬆⬆⬆⬆⬆⬆⬆⬆⬆⬆⬆⬆⬆⬆ #

logger = logging.getLogger(__name__)

# Type-only helpers for better Pyright inference of Django managers
if TYPE_CHECKING:
    _M = TypeVar("_M", bound=models.Model, covariant=True)

    class TypedQuerySet(Protocol[_M]):
        # Chainable queryset methods
        def filter(self, *args, **kwargs) -> "TypedQuerySet[_M]": ...
        def exclude(self, *args, **kwargs) -> "TypedQuerySet[_M]": ...
        def only(self, *fields: str) -> "TypedQuerySet[_M]": ...
        def defer(self, *fields: str) -> "TypedQuerySet[_M]": ...
        def prefetch_related(self, *lookups: str) -> "TypedQuerySet[_M]": ...
        def select_related(self, *lookups: str) -> "TypedQuerySet[_M]": ...
        def select_for_update(
            self, nowait: bool = ..., skip_locked: bool = ..., of: tuple = ...
        ) -> "TypedQuerySet[_M]": ...
        def order_by(self, *fields: str) -> "TypedQuerySet[_M]": ...
        def distinct(self, *fields: str) -> "TypedQuerySet[_M]": ...
        def annotate(self, *args, **kwargs) -> "TypedQuerySet[_M]": ...
        def all(self) -> "TypedQuerySet[_M]": ...
        def none(self) -> "TypedQuerySet[_M]": ...

        # Evaluation / retrieval
        def get(self, *args, **kwargs) -> _M: ...
        def create(self, *args, **kwargs) -> _M: ...
        def get_or_create(self, *args, **kwargs) -> tuple[_M, bool]: ...
        def update_or_create(self, *args, **kwargs) -> tuple[_M, bool]: ...
        def exists(self) -> bool: ...
        def count(self) -> int: ...
        def first(self) -> _M | None: ...
        def last(self) -> _M | None: ...
        def latest(self, *fields: str) -> _M: ...
        def earliest(self, *fields: str) -> _M: ...

        # Iteration
        def __iter__(self) -> Any: ...
        def __getitem__(self, key: int | slice) -> _M | "TypedQuerySet[_M]": ...

        # Async evaluation / retrieval
        def aget(self, *args, **kwargs) -> Awaitable[_M]: ...
        def acreate(self, *args, **kwargs) -> Awaitable[_M]: ...
        def aget_or_create(self, *args, **kwargs) -> Awaitable[tuple[_M, bool]]: ...
        def aupdate_or_create(self, *args, **kwargs) -> Awaitable[tuple[_M, bool]]: ...
        def aexists(self) -> Awaitable[bool]: ...
        def acount(self) -> Awaitable[int]: ...
        def afirst(self) -> Awaitable[_M | None]: ...
        def alast(self) -> Awaitable[_M | None]: ...

        # Values APIs (coarse types, sufficient for our usages)
        def values(self, *fields: str) -> list[dict[str, Any]]: ...
        def values_list(self, *fields: str, flat: bool = ...) -> list[Any]: ...
    class TypedManager(Protocol[_M]):
        def filter(self, *args, **kwargs) -> TypedQuerySet[_M]: ...
        def all(self) -> TypedQuerySet[_M]: ...
        def get(self, *args, **kwargs) -> _M: ...
        def create(self, *args, **kwargs) -> _M: ...
        def get_or_create(self, *args, **kwargs) -> tuple[_M, bool]: ...
        def update_or_create(self, *args, **kwargs) -> tuple[_M, bool]: ...
        def select_related(self, *fields: str) -> TypedQuerySet[_M]: ...
        def prefetch_related(self, *lookups: str) -> TypedQuerySet[_M]: ...
        def exclude(self, *args, **kwargs) -> TypedQuerySet[_M]: ...
        def order_by(self, *fields: str) -> TypedQuerySet[_M]: ...
        def distinct(self, *fields: str) -> TypedQuerySet[_M]: ...
        def values(self, *fields: str) -> list[dict[str, Any]]: ...
        def values_list(self, *fields: str, flat: bool = ...) -> list[Any]: ...
        def count(self) -> int: ...
        def exists(self) -> bool: ...
        def first(self) -> _M | None: ...
        def last(self) -> _M | None: ...

        # Async counterparts
        def aget(self, *args, **kwargs) -> Awaitable[_M]: ...
        def acreate(self, *args, **kwargs) -> Awaitable[_M]: ...
        def aget_or_create(self, *args, **kwargs) -> Awaitable[tuple[_M, bool]]: ...
        def aupdate_or_create(self, *args, **kwargs) -> Awaitable[tuple[_M, bool]]: ...
        def acount(self) -> Awaitable[int]: ...
        def aexists(self) -> Awaitable[bool]: ...
        def afirst(self) -> Awaitable[_M | None]: ...
        def alast(self) -> Awaitable[_M | None]: ...


class Currency(models.Model):
    """Represents a currency."""

    if TYPE_CHECKING:
        objects: TypedManager["Currency"]

    code = models.CharField(
        max_length=3, unique=True, db_index=True, help_text="ISO 4217 currency code (e.g. USD, EUR, MXN)"
    )
    name = models.CharField(max_length=20, unique=True, help_text="Currency name (e.g. US Dollar, Euro, Mexican Peso)")
    decimals = models.IntegerField(default=0, help_text="Number of decimals (e.g. 2 for USD and EUR, 0 for JPY)")

    countries = models.ManyToManyField(
        Country, blank=True, related_name="currencies", help_text="Countries that use this currency officially"
    )

    def format_price(self, value):
        currency = CurrencyFormatter("USD")
        currency.get_money_currency()
        return currency.get_money_format(value)

    def clean(self) -> None:
        self.code = self.code.upper()
        return super().clean()

    def __str__(self) -> str:
        return f"{self.name} ({self.code})"


class AbstractPriceByUnit(models.Model):
    """This model is used to store the price of a Product or a Service."""

    if TYPE_CHECKING:
        objects: TypedManager["AbstractPriceByUnit"]

    price_per_unit = models.FloatField(default=0, help_text="Price per unit")
    currency = models.ForeignKey(Currency, on_delete=models.CASCADE, help_text="Currency")

    def format_price(self):
        return self.currency.format_price(self.price)

    class Meta:
        abstract = True


class AbstractPriceByTime(models.Model):
    """This model is used to store the price of a Product or a Service."""

    if TYPE_CHECKING:
        objects: TypedManager["AbstractPriceByTime"]

    price_per_month = models.FloatField(default=None, blank=True, null=True, help_text="Price per month")
    price_per_quarter = models.FloatField(default=None, blank=True, null=True, help_text="Price per quarter")
    price_per_half = models.FloatField(default=None, blank=True, null=True, help_text="Price per half")
    price_per_year = models.FloatField(default=None, blank=True, null=True, help_text="Price per year")
    currency = models.ForeignKey(Currency, on_delete=models.CASCADE, help_text="Currency")

    def format_price(self):
        return self.currency.format_price(self.price)

    class Meta:
        abstract = True


class AbstractAmountByTime(models.Model):
    """This model is used to store the price of a Product or a Service."""

    if TYPE_CHECKING:
        objects: TypedManager["AbstractAmountByTime"]

    amount_per_month = models.FloatField(default=0, help_text="Amount per month")
    amount_per_quarter = models.FloatField(default=0, help_text="Amount per quarter")
    amount_per_half = models.FloatField(default=0, help_text="Amount per half")
    amount_per_year = models.FloatField(default=0, help_text="Amount per year")
    currency = models.ForeignKey(Currency, on_delete=models.CASCADE, help_text="Currency")

    def format_price(self):
        return self.currency.format_price(self.price)

    class Meta:
        abstract = True


DAY = "DAY"
WEEK = "WEEK"
MONTH = "MONTH"
YEAR = "YEAR"
PAY_EVERY_UNIT = [
    (DAY, "Day"),
    (WEEK, "Week"),
    (MONTH, "Month"),
    (YEAR, "Year"),
]

STRIPE_CHECKOUT_FULFILLMENT_EVENT_TYPES = (
    "checkout.session.completed",
    "checkout.session.async_payment_succeeded",
)


class AbstractAsset(models.Model):
    """This model represents a product or a service that can be sold."""

    if TYPE_CHECKING:
        objects: TypedManager["AbstractAsset"]

    slug = models.CharField(
        max_length=60,
        unique=True,
        db_index=True,
        help_text="A human-readable identifier, it must be unique and it can only contain letters, "
        "numbers and hyphens",
    )

    title = models.CharField(max_length=60, default=None, null=True, blank=True)

    owner = models.ForeignKey(Academy, on_delete=models.CASCADE, blank=True, null=True, help_text="Academy owner")
    # TODO: visibility and the capacities of disable a asset
    private = models.BooleanField(default=True, help_text="If the asset is private or not", db_index=True)

    trial_duration = models.IntegerField(default=1, help_text="Trial duration (e.g. 1, 2, 3, ...)")
    trial_duration_unit = models.CharField(
        max_length=10,
        choices=PAY_EVERY_UNIT,
        default=MONTH,
        help_text="Trial duration unit (e.g. DAY, WEEK, MONTH or YEAR)",
    )

    icon_url = models.URLField(blank=True, null=True, default=None)

    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True, editable=False)

    class Meta:
        abstract = True


class Service(AbstractAsset):
    """Represents the service that can be purchased by the customer."""

    if TYPE_CHECKING:
        objects: TypedManager["Service"]

    class Type(models.TextChoices):
        COHORT_SET = ("COHORT_SET", "Cohort set")
        MENTORSHIP_SERVICE_SET = ("MENTORSHIP_SERVICE_SET", "Mentorship service set")
        EVENT_TYPE_SET = ("EVENT_TYPE_SET", "Event type set")
        VOID = ("VOID", "Void")
        SEAT = ("SEAT", "Seat")

    class Consumer(models.TextChoices):
        ADD_CODE_REVIEW = ("ADD_CODE_REVIEW", "Add code review")
        LIVE_CLASS_JOIN = ("LIVE_CLASS_JOIN", "Live class join")
        EVENT_JOIN = ("EVENT_JOIN", "Event join")
        JOIN_MENTORSHIP = ("JOIN_MENTORSHIP", "Join mentorship")
        READ_LESSON = ("READ_LESSON", "Read lesson")
        AI_INTERACTION = ("AI_INTERACTION", "AI Interaction")
        VPS_SERVER = ("VPS_SERVER", "VPS server")
        LLM_BUDGET = ("LLM_BUDGET", "LLM budget")
        GITHUB_COPILOT = ("GITHUB_COPILOT", "GitHub Copilot")
        NO_SET = ("NO_SET", "No set")

    groups = models.ManyToManyField(
        Group, blank=True, help_text="Groups that can access the customer that bought this service"
    )

    description = models.CharField(
        max_length=255, default=None, null=True, blank=True, help_text="Description of the service"
    )

    session_duration = models.DurationField(
        default=None, null=True, blank=True, help_text="Session duration, used in consumption sessions"
    )
    type = models.CharField(max_length=22, choices=Type, default=Type.COHORT_SET, help_text="Service type")
    consumer = models.CharField(
        max_length=22,
        choices=Consumer,
        default=Consumer.NO_SET,
        help_text="Several services can consume the same way; choosing a consumer is considered a good practice "
        "to avoid service mismatch behaviors.",
    )
    is_model_service = models.BooleanField(
        default=False,
        help_text="If true, this service will be considered a model service and will be suggested to all academies at setup time",
    )

    def __str__(self):
        return self.slug

    def save(self, *args, **kwargs):
        self.full_clean()

        super().save(*args, **kwargs)


class ServiceTranslation(models.Model):
    service = models.ForeignKey(Service, on_delete=models.CASCADE, help_text="Service")
    lang = models.CharField(
        max_length=5,
        validators=[validate_language_code],
        help_text="ISO 639-1 language code + ISO 3166-1 alpha-2 country code, e.g. en-US",
    )

    if TYPE_CHECKING:
        objects: TypedManager["ServiceTranslation"]

    title = models.CharField(max_length=60, help_text="Title of the service")
    description = models.CharField(max_length=255, help_text="Description of the service")

    def __str__(self) -> str:
        return f"{self.lang}: {self.title}"


UNIT = "UNIT"
SERVICE_UNITS = [
    (UNIT, "Unit"),
]


class AbstractServiceItem(models.Model):
    """Common fields for ServiceItem and Consumable."""

    if TYPE_CHECKING:
        objects: TypedManager["AbstractServiceItem"]

    # the unit between a service and a product are different
    unit_type = models.CharField(
        max_length=10, choices=SERVICE_UNITS, default=UNIT, db_index=True, help_text="Unit type (e.g. UNIT))"
    )
    how_many = models.IntegerField(default=-1, help_text="How many units of this service can be used")
    sort_priority = models.IntegerField(
        default=1, help_text="(e.g. 1, 2, 3, ...) It is going to be used to sort the items on the frontend"
    )

    class Meta:
        abstract = True


# this class is used as referenced of units of a service can be used
class ServiceItem(AbstractServiceItem):
    """This model is used as referenced of units of a service can be used."""

    if TYPE_CHECKING:
        objects: TypedManager["ServiceItem"]

    service = models.ForeignKey(Service, on_delete=models.CASCADE, help_text="Service")
    is_renewable = models.BooleanField(
        default=False,
        help_text="If it's marked, the consumables will be renewed according to the renew_at and renew_at_unit values.",
    )

    # NEW: team settings
    is_team_allowed = models.BooleanField(default=False, db_index=True, help_text="Allow team seats for this item")

    third_party_billing_cycle = models.BooleanField(
        default=False,
        db_index=True,
        help_text=(
            "If true, consumables for this item depend on a third-party billing period (e.g. VPS vendor). "
            "When the consumable is used (e.g. VPS provisioned) within 12h of that consumable's creation, "
            "internal next_payment_at may be pulled forward so we charge before that vendor cycle."
        ),
    )

    # the below fields are useless when is_renewable=False
    renew_at = models.IntegerField(
        default=1, help_text="Renew at (e.g. 1, 2, 3, ...) it going to be used to build the balance of " "customer"
    )
    renew_at_unit = models.CharField(
        max_length=10, choices=PAY_EVERY_UNIT, default=MONTH, help_text="Renew at unit (e.g. DAY, WEEK, MONTH or YEAR)"
    )

    def clean(self):
        is_test_env = os.getenv("ENV") == "test"
        inside_mixer = hasattr(self, "__mixer__")
        if self.id and (not inside_mixer or (inside_mixer and not is_test_env)):
            # After creation, all fields are read-only except `is_team_allowed`.
            try:
                original: "ServiceItem" = type(self).objects.get(pk=self.pk)
            except type(self).DoesNotExist:  # pragma: no cover - very unlikely
                original = None

            if original is not None:
                immutable_diffs: list[str] = []

                # AbstractServiceItem fields
                if self.unit_type != original.unit_type:
                    immutable_diffs.append("unit_type")
                if self.how_many != original.how_many:
                    immutable_diffs.append("how_many")

                # ServiceItem fields
                if self.service_id != original.service_id:
                    immutable_diffs.append("service")
                if self.is_renewable != original.is_renewable:
                    immutable_diffs.append("is_renewable")
                if self.renew_at != original.renew_at:
                    immutable_diffs.append("renew_at")
                if self.renew_at_unit != original.renew_at_unit:
                    immutable_diffs.append("renew_at_unit")

                # `is_team_allowed` intentionally allowed to change

                if immutable_diffs:
                    raise forms.ValidationError(
                        _("You cannot update the following fields: %(fields)s") % {"fields": ", ".join(immutable_diffs)}
                    )

        if self.service.type == Service.Type.SEAT:
            self.is_team_allowed = True

        # Universal rule: allow -1 (infinite), otherwise must be >= 0
        if self.how_many < -1 or self.how_many == 0:
            raise forms.ValidationError(_("how_many must be -1 (infinite) or greater than 0"))

    def save(self, *args, **kwargs):
        self.full_clean()

        super().save(*args, **kwargs)

    def delete(self):
        raise forms.ValidationError("You cannot delete a service item")

    def __str__(self) -> str:
        # Include a marker if this service item supports teams
        return f"{self.service.slug} ({self.how_many}){' [team]' if self.is_team_allowed else ''}"

    @classmethod
    def get_or_create_for_service(
        cls,
        service: "Service",
        how_many: int,
        unit_type: str = "UNIT",
        is_renewable: bool = False,
        is_team_allowed: bool = False,
        renew_at: int = 1,
        renew_at_unit: str = "MONTH",
        sort_priority: int = 1,
    ) -> tuple["ServiceItem", bool]:
        """
        Get or create a ServiceItem with proper uniqueness constraints.

        This method encapsulates the business logic for what makes a ServiceItem unique.
        Based on the model's clean() method, these fields are immutable after creation:
        - service, how_many, unit_type (core identity)
        - is_renewable, renew_at, renew_at_unit (renewal behavior)
        - is_team_allowed (team vs non-team are different products)

        Note: ALL immutable fields are included in the uniqueness check to properly
        match existing database records, even if some fields are not relevant
        (e.g., renew_at when is_renewable=False).

        **Duplicate Handling:**
        If multiple ServiceItems exist with the same criteria (due to data inconsistencies),
        this method will always return the oldest one (by ID, lowest first). This allows the
        system to gracefully handle existing duplicates while newer duplicates can be
        cleaned up separately.

        Args:
            service: The Service this item belongs to
            how_many: Quantity (-1 for unlimited, must be > 0)
            unit_type: Type of unit (UNIT, CREDIT, DAY, etc.)
            is_renewable: Whether consumables should auto-renew
            is_team_allowed: Whether this supports team seats
            renew_at: Renewal frequency number (only relevant if is_renewable=True)
            renew_at_unit: Renewal frequency unit (DAY, WEEK, MONTH, YEAR)
            sort_priority: Display priority (not part of uniqueness)

        Returns:
            Tuple of (ServiceItem instance, created boolean)

        Example:
            service_item, created = ServiceItem.get_or_create_for_service(
                service=my_service,
                how_many=10,
                is_team_allowed=True
            )
        """
        # Define what makes a ServiceItem unique (based on immutable fields)
        # Include ALL immutable fields to match existing database records
        lookup_fields = {
            "service": service,
            "how_many": how_many,
            "unit_type": unit_type,
            "is_renewable": is_renewable,
            "is_team_allowed": is_team_allowed,
            "renew_at": renew_at,
            "renew_at_unit": renew_at_unit,
        }

        # Try to find existing ServiceItem(s) with these criteria
        # If duplicates exist, always return the oldest one (by id, which is creation order)
        # This gracefully handles existing data inconsistencies
        existing = cls.objects.filter(**lookup_fields).order_by("id").first()

        if existing:
            # Found existing item, reuse it
            return existing, False

        # No existing item found, create new one
        new_item = cls.objects.create(
            **lookup_fields,
            sort_priority=sort_priority,
        )
        return new_item, True

    # Helper methods for team management
    def team_members_qs_for_subscription(self, subscription: "Subscription") -> QuerySet["SubscriptionSeat"]:
        from .models import SubscriptionSeat  # local import to avoid circular

        # Seats are bound via billing team for the subscription (plan-level policy)
        return SubscriptionSeat.objects.filter(billing_team__subscription=subscription)

    def count_team_members_for_subscription(self, subscription: "Subscription") -> int:
        return self.team_members_qs_for_subscription(subscription).count()

    def can_add_team_member_for_subscription(self, subscription: "Subscription", additional: int = 1) -> bool:
        if not self.is_team_allowed:
            return False

        if self.max_team_members is None or self.max_team_members < 0:
            return True

        current = self.count_team_members_for_subscription(subscription)

        # also count pending seats (email reserved without user)
        from .models import SubscriptionSeat

        pending_invites = SubscriptionSeat.objects.filter(
            billing_team__subscription=subscription, user__isnull=True
        ).count()

        return (current + pending_invites + additional) <= self.max_team_members


class ServiceItemFeature(models.Model):
    """This model is used as referenced of units of a service can be used."""

    if TYPE_CHECKING:
        objects: TypedManager["ServiceItemFeature"]

    service_item = models.ForeignKey(ServiceItem, on_delete=models.CASCADE, help_text="Service item")
    lang = models.CharField(
        max_length=5,
        validators=[validate_language_code],
        help_text="ISO 639-1 language code + ISO 3166-1 alpha-2 country code, e.g. en-US",
    )
    title = models.CharField(max_length=64, help_text="Title of the service item", default=None, null=True)
    description = models.CharField(max_length=255, help_text="Description of the service item")
    one_line_desc = models.CharField(max_length=64, help_text="One line description of the service item")

    def __str__(self) -> str:
        return f"{self.lang} {self.service_item.service.slug} ({self.service_item.how_many})"


class FinancingOption(models.Model):
    """This model is used as referenced of units of a service can be used."""

    _lang = "en"

    if TYPE_CHECKING:
        objects: TypedManager["FinancingOption"]

    academy = models.ForeignKey(
        "admissions.Academy",
        on_delete=models.CASCADE,
        help_text="Academy that owns this financing option",
        null=True,
        blank=True,
        default=None,
    )

    monthly_price = models.FloatField(default=1, help_text="Monthly price (e.g. 1, 2, 3, ...)")
    currency = models.ForeignKey(Currency, on_delete=models.CASCADE, help_text="Currency")

    pricing_ratio_exceptions = models.JSONField(
        default=dict, blank=True, help_text="Exceptions to the general pricing ratios per country"
    )

    pricing_hash = models.CharField(
        max_length=64,
        editable=False,
        db_index=True,
        help_text="SHA256 hash of pricing_ratio_exceptions for uniqueness checking",
        default="",
    )

    how_many_months = models.IntegerField(
        default=1, help_text="How many months and installments to collect (e.g. 1, 2, 3, ...)"
    )

    @staticmethod
    def _generate_pricing_hash(pricing_ratio_exceptions: Optional[dict]) -> str:
        """
        Generate a deterministic hash from pricing_ratio_exceptions.

        This ensures that two financing options with different country-specific
        pricing are treated as distinct options.

        Args:
            pricing_ratio_exceptions: Dictionary of country pricing overrides

        Returns:
            SHA256 hash string (64 characters)
        """
        if not pricing_ratio_exceptions:
            # Empty/None pricing gets a consistent hash
            return hashlib.sha256(b"{}").hexdigest()

        # Sort keys to ensure deterministic hash regardless of dict ordering
        normalized = json.dumps(pricing_ratio_exceptions, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(normalized.encode("utf-8")).hexdigest()

    def clean(self) -> None:
        if not self.monthly_price:
            raise forms.ValidationError(
                translation(
                    self._lang,
                    en="Monthly price is required",
                    es="El precio mensual es requerido",
                    slug="monthly-price-required",
                )
            )

        return super().clean()

    def save(self, *args, **kwargs) -> None:
        # Auto-generate pricing_hash before saving
        self.pricing_hash = self._generate_pricing_hash(self.pricing_ratio_exceptions)
        self.full_clean()
        return super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.monthly_price} {self.currency.code} per {self.how_many_months} months"

    @classmethod
    def get_or_create_for_academy(
        cls,
        academy: Optional["Academy"],
        monthly_price: float,
        currency: "Currency",
        how_many_months: int,
        pricing_ratio_exceptions: Optional[dict] = None,
    ) -> tuple["FinancingOption", bool]:
        """
        Get or create a FinancingOption with proper uniqueness constraints.

        This method encapsulates the business logic for what makes a FinancingOption unique:
        - academy (can be None for global financing options)
        - monthly_price
        - currency
        - how_many_months
        - pricing_hash (hash of pricing_ratio_exceptions)

        Using pricing_hash ensures that two financing options with the same base price
        but different country-specific pricing ratios are treated as distinct products.

        **Duplicate Handling:**
        If multiple FinancingOptions exist with the same criteria (due to data
        inconsistencies), this method will always return the oldest one (by ID,
        lowest first). This allows the system to gracefully handle existing
        duplicates while newer duplicates can be cleaned up separately.

        Args:
            academy: Academy owner (None for global financing options)
            monthly_price: Monthly price amount
            currency: Currency instance
            how_many_months: Number of monthly installments
            pricing_ratio_exceptions: Country-specific pricing overrides (optional)

        Returns:
            Tuple of (FinancingOption instance, created boolean)

        Example:
            usd = Currency.objects.get(code="USD")
            financing, created = FinancingOption.get_or_create_for_academy(
                academy=my_academy,
                monthly_price=299.00,
                currency=usd,
                how_many_months=12,
                pricing_ratio_exceptions={"PE": 1.2}
            )
        """
        # Generate hash for the pricing exceptions
        pricing_hash = cls._generate_pricing_hash(pricing_ratio_exceptions)

        # Define what makes a FinancingOption unique (including pricing_hash)
        lookup_fields = {
            "academy": academy,
            "monthly_price": monthly_price,
            "currency": currency,
            "how_many_months": how_many_months,
            "pricing_hash": pricing_hash,
        }

        # Try to find existing FinancingOption(s) with these criteria
        # If duplicates exist, always return the oldest one (by id)
        # This gracefully handles existing data inconsistencies
        existing = cls.objects.filter(**lookup_fields).order_by("id").first()

        if existing:
            return existing, False

        # No existing item found, create new one
        # Note: pricing_hash will be auto-generated in save() method
        new_item = cls.objects.create(
            academy=academy,
            monthly_price=monthly_price,
            currency=currency,
            how_many_months=how_many_months,
            pricing_ratio_exceptions=pricing_ratio_exceptions or {},
        )
        return new_item, True


class CohortSet(models.Model):
    """Cohort set."""

    _lang = "en"

    if TYPE_CHECKING:
        objects: TypedManager["CohortSet"]

    slug = models.SlugField(
        max_length=100,
        unique=True,
        db_index=True,
        help_text="A human-readable identifier, it must be unique and it can only contain letters, "
        "numbers and hyphens",
    )
    academy = models.ForeignKey(Academy, on_delete=models.CASCADE)
    cohorts = models.ManyToManyField(
        Cohort, blank=True, through="CohortSetCohort", through_fields=("cohort_set", "cohort")
    )

    def save(self, *args, **kwargs) -> None:
        self.full_clean()
        return super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.slug} ({self.academy.slug})"


class CohortSetTranslation(models.Model):
    cohort_set = models.ForeignKey(CohortSet, on_delete=models.CASCADE, help_text="Cohort set")
    lang = models.CharField(
        max_length=5,
        validators=[validate_language_code],
        help_text="ISO 639-1 language code + ISO 3166-1 alpha-2 country code, e.g. en-US",
    )

    if TYPE_CHECKING:
        objects: TypedManager["CohortSetTranslation"]

    title = models.CharField(max_length=60, help_text="Title of the cohort set")
    description = models.CharField(max_length=255, help_text="Description of the cohort set")
    short_description = models.CharField(max_length=255, help_text="Short description of the cohort set")


class CohortSetCohort(models.Model):
    """M2M between CohortSet and Cohort."""

    _lang = "en"

    if TYPE_CHECKING:
        objects: TypedManager["CohortSetCohort"]

    cohort_set = models.ForeignKey(CohortSet, on_delete=models.CASCADE, help_text="Cohort set")
    cohort = models.ForeignKey(Cohort, on_delete=models.CASCADE, help_text="Cohort")

    def clean(self) -> None:
        if self.cohort.available_as_saas is False or (
            self.cohort.available_as_saas == None and self.cohort.academy.available_as_saas is False
        ):
            raise forms.ValidationError(
                translation(
                    self._lang,
                    en="Cohort is not available as SaaS",
                    es="El cohort no está disponible como SaaS",
                    slug="cohort-not-available-as-saas",
                )
            )

        if self.cohort_set.academy != self.cohort.academy:
            raise forms.ValidationError(
                translation(
                    self._lang,
                    en="Cohort and cohort set must be from the same academy",
                    es="El cohort y el cohort set deben ser de la misma academia",
                    slug="cohort-and-cohort-set-must-be-from-the-same-academy",
                )
            )

        return super().clean()

    def save(self, *args, **kwargs) -> None:
        self.full_clean()
        return super().save(*args, **kwargs)

    def __str__(self) -> str:
        return self.cohort_set.slug


class MentorshipServiceSet(models.Model):
    """M2M between plan and ServiceItem."""

    if TYPE_CHECKING:
        objects: TypedManager["MentorshipServiceSet"]

    slug = models.SlugField(
        max_length=100,
        unique=True,
        db_index=True,
        help_text="A human-readable identifier, it must be unique and it can only contain letters, "
        "numbers and hyphens",
    )
    academy = models.ForeignKey(Academy, on_delete=models.CASCADE)
    mentorship_services = models.ManyToManyField(MentorshipService, blank=True)

    def __str__(self) -> str:
        return f"{self.slug} ({self.academy.slug})"


class MentorshipServiceSetTranslation(models.Model):
    mentorship_service_set = models.ForeignKey(
        MentorshipServiceSet, on_delete=models.CASCADE, help_text="Mentorship service set"
    )
    lang = models.CharField(
        max_length=5,
        validators=[validate_language_code],
        help_text="ISO 639-1 language code + ISO 3166-1 alpha-2 country code, e.g. en-US",
    )

    if TYPE_CHECKING:
        objects: TypedManager["MentorshipServiceSetTranslation"]

    title = models.CharField(max_length=60, help_text="Title of the mentorship service set")
    description = models.CharField(max_length=255, help_text="Description of the mentorship service set")
    short_description = models.CharField(max_length=255, help_text="Short description of the mentorship service set")


class EventTypeSet(models.Model):
    """M2M between plan and ServiceItem."""

    if TYPE_CHECKING:
        objects: TypedManager["EventTypeSet"]

    slug = models.SlugField(
        max_length=100,
        unique=True,
        db_index=True,
        help_text="A human-readable identifier, it must be unique and it can only contain letters, "
        "numbers and hyphens",
    )
    academy = models.ForeignKey(Academy, on_delete=models.CASCADE, help_text="Academy owner")
    event_types = models.ManyToManyField(EventType, blank=True, help_text="Event types")

    def __str__(self) -> str:
        return f"{self.slug} ({self.academy.slug})"


class EventTypeSetTranslation(models.Model):
    event_type_set = models.ForeignKey(EventTypeSet, on_delete=models.CASCADE, help_text="Event type set")
    lang = models.CharField(
        max_length=5,
        validators=[validate_language_code],
        help_text="ISO 639-1 language code + ISO 3166-1 alpha-2 country code, e.g. en-US",
    )

    if TYPE_CHECKING:
        objects: TypedManager["EventTypeSetTranslation"]

    title = models.CharField(max_length=60, help_text="Title of the event type set")
    description = models.CharField(max_length=255, help_text="Description of the event type set")
    short_description = models.CharField(max_length=255, help_text="Short description of the event type set")


class AcademyService(models.Model):
    _price: float | None = None
    _max_amount: float | None = None
    _currency: Currency | None = None
    _pricing_ratio_explanation: dict | None = None
    if TYPE_CHECKING:
        objects: TypedManager["AcademyService"]
    academy = models.ForeignKey(Academy, on_delete=models.CASCADE, help_text="Academy")
    currency = models.ForeignKey(Currency, on_delete=models.CASCADE, help_text="Currency")
    service = models.ForeignKey(Service, on_delete=models.CASCADE, help_text="Service")

    price_per_unit = models.FloatField(default=1, help_text="Price per unit (e.g. 1, 2, 3, ...)")
    bundle_size = models.FloatField(
        default=1,
        help_text="Minimum unit size allowed to be bought, example: bundle_size=5, then you are "
        "allowed to buy a minimum of 5 units. Related to the discount ratio",
    )

    max_items = models.FloatField(
        default=1, help_text="How many items can be bought in total, it doesn't matter the bundle size"
    )

    max_amount = models.FloatField(default=1, help_text="Limit total amount, it doesn't matter the bundle size")
    discount_ratio = models.FloatField(default=1, help_text="Will be used when calculated by the final price")

    pricing_ratio_exceptions = models.JSONField(
        default=dict, blank=True, help_text="Exceptions to the general pricing ratios per country"
    )

    available_mentorship_service_sets = models.ManyToManyField(
        MentorshipServiceSet,
        blank=True,
        help_text="Available mentorship service sets to be sold in this service and plan",
    )

    available_event_type_sets = models.ManyToManyField(
        EventTypeSet, blank=True, help_text="Available mentorship service sets to be sold in this service and plan"
    )

    available_cohort_sets = models.ManyToManyField(
        CohortSet, blank=True, help_text="Available cohort sets to be sold in this service and plan"
    )

    class Meta:
        unique_together = [["academy", "service"]]

    def __str__(self) -> str:
        return f"{self.academy.slug} -> {self.service.slug}"

    def validate_transaction(
        self, total_items: float, lang: Optional[str] = "en", country_code: Optional[str] = None
    ) -> None:
        if total_items < self.bundle_size:
            raise ValidationException(
                translation(
                    lang,
                    en=f"The amount of items is too low (min {self.bundle_size})",
                    es=f"La cantidad de elementos es demasiado baja (min {self.bundle_size})",
                    slug="the-amount-of-items-is-too-low",
                ),
                code=400,
            )

        if total_items > self.max_items:
            raise ValidationException(
                translation(
                    lang,
                    en=f"The amount of items is too high (max {self.max_items})",
                    es=f"La cantidad de elementos es demasiado alta (máx {self.max_items})",
                    slug="the-amount-of-items-is-too-high",
                ),
                code=400,
            )

        amount, currency, pricing_ratio_explanation = self.get_discounted_price(total_items, country_code)
        max_amount = self.get_max_amount(country_code)

        if amount > max_amount:
            raise ValidationException(
                translation(
                    lang,
                    en=f"The amount of items is too high (max {max_amount})",
                    es=f"La cantidad de elementos es demasiado alta (máx {max_amount})",
                    slug="the-amount-is-too-high",
                ),
                code=400,
            )

        self._price = amount
        self._currency = currency
        self._pricing_ratio_explanation = pricing_ratio_explanation

    def get_max_amount(self, country_code: Optional[str] = None) -> float:
        if self._max_amount is not None:
            return self._max_amount

        return self.pricing_ratio_exceptions.get(country_code, {}).get("max_amount", self.max_amount)

    def get_discounted_price(
        self, num_items: float, country_code: Optional[str] = None, lang: Optional[str] = "en"
    ) -> tuple[float, Currency, dict]:
        from breathecode.payments.actions import apply_pricing_ratio

        if self._price is not None:
            return self._price, self._currency, self._pricing_ratio_explanation

        total_discount_ratio = 0
        current_discount_ratio = self.discount_ratio
        discount_nerf = 0.1
        max_discount = 0.2

        for n in range(math.floor(num_items / self.bundle_size)):
            if n == 0:
                continue

            total_discount_ratio += current_discount_ratio
            current_discount_ratio -= current_discount_ratio * discount_nerf

        if total_discount_ratio > max_discount:
            total_discount_ratio = max_discount

        adjusted_price_per_unit, ratio, c = apply_pricing_ratio(self.price_per_unit, country_code, self, lang=lang)
        currency = c or self.currency
        pricing_ratio_explanation = {"service_items": []}
        if ratio:
            pricing_ratio_explanation["service_items"].append(
                {"service": self.service.slug, "ratio": ratio, "country": country_code}
            )

        amount = adjusted_price_per_unit * num_items
        discount = amount * total_discount_ratio

        return amount - discount, currency, pricing_ratio_explanation

    def clean(self) -> None:
        if (
            self.id
            and len(
                [
                    x
                    for x in [self.available_mentorship_service_sets.count(), self.available_event_type_sets.count()]
                    if x
                ]
            )
            > 1
        ):
            raise forms.ValidationError(
                "Only one of available_mentorship_service_sets or " "available_event_type_sets must be set"
            )

        required_integer_fields = self.service.type in ["MENTORSHIP_SERVICE_SET", "EVENT_TYPE_SET"]

        if required_integer_fields and not self.bundle_size.is_integer():
            raise forms.ValidationError("bundle_size must be an integer")

        if required_integer_fields and not self.max_items.is_integer():
            raise forms.ValidationError("max_items must be an integer")

        if self.id and self.service.type == Service.Type.SEAT:
            try:
                original = type(self).objects.get(pk=self.pk)
                if original.price_per_unit != self.price_per_unit:
                    raise forms.ValidationError(
                        _(
                            "Cannot change price_per_unit for SEAT services. Seat prices are immutable to maintain payment integrity."
                        )
                    )
            except type(self).DoesNotExist:
                pass

        return super().clean()

    def save(self, *args, **kwargs) -> None:
        self.full_clean()
        self._price = None
        self._max_amount = None
        self._currency = None
        self._pricing_ratio_explanation = None
        return super().save(*args, **kwargs)


class Plan(AbstractPriceByTime):
    """A plan is a group of services that can be purchased by a user."""

    if TYPE_CHECKING:
        objects: TypedManager["Plan"]

    class Status(models.TextChoices):
        DRAFT = ("DRAFT", "Draft")
        ACTIVE = ("ACTIVE", "Active")
        UNLISTED = ("UNLISTED", "Unlisted")
        DELETED = ("DELETED", "Deleted")
        DISCONTINUED = ("DISCONTINUED", "Discontinued")

    class ConsumptionStrategy(models.TextChoices):
        PER_TEAM = "PER_TEAM", "Per team"
        PER_SEAT = "PER_SEAT", "Per seat"
        BOTH = "BOTH", "Both"

    slug = models.CharField(
        max_length=60,
        unique=True,
        db_index=True,
        help_text="A human-readable identifier, it must be unique and it can only contain letters, "
        "numbers and hyphens",
    )

    title = models.CharField(max_length=100, blank=True, null=True, help_text="Plan title, used on checkout process")

    financing_options = models.ManyToManyField(FinancingOption, blank=True, help_text="Available financing options")

    is_renewable = models.BooleanField(
        default=True, help_text="Is if true, it will create a renewable subscription instead of a plan financing"
    )

    exclude_from_referral_program = models.BooleanField(
        default=True, help_text="If is true, referral coupons will not be allowed"
    )

    status = models.CharField(max_length=12, choices=Status, default=Status.DRAFT, help_text="Status")

    discontinued_reason = models.TextField(
        blank=True,
        null=True,
        help_text="Required when transitioning the plan status to DISCONTINUED",
    )

    time_of_life = models.IntegerField(blank=True, null=True, help_text="Plan lifetime (e.g. 1, 2, 3, ...)")
    time_of_life_unit = models.CharField(
        max_length=10,
        choices=PAY_EVERY_UNIT,
        blank=True,
        null=True,
        help_text="Lifetime unit (e.g. DAY, WEEK, MONTH or YEAR)",
    )

    trial_duration = models.IntegerField(default=1, help_text="Trial duration (e.g. 1, 2, 3, ...)")
    trial_duration_unit = models.CharField(
        max_length=10,
        choices=PAY_EVERY_UNIT,
        default=MONTH,
        help_text="Trial duration unit (e.g. DAY, WEEK, MONTH or YEAR)",
    )

    service_items = models.ManyToManyField(
        ServiceItem, blank=True, through="PlanServiceItem", through_fields=("plan", "service_item")
    )

    seat_service_price = models.ForeignKey(
        AcademyService,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        default=None,
        help_text="AcademyService used as seat pricing for per-seat purchases",
        related_name="plans_as_seat_service_price",
    )

    add_ons = models.ManyToManyField(
        AcademyService,
        blank=True,
        help_text="Service item bundles that can be purchased with this plan",
        related_name="plans_with_add_ons",
    )

    plan_addons = models.ManyToManyField(
        "self",
        symmetrical=False,
        blank=True,
        related_name="parent_plans",
        help_text="Addon plans that can be attached to this main plan",
    )

    consumption_strategy = models.CharField(
        max_length=8,
        help_text="Consumption strategy",
        choices=ConsumptionStrategy.choices,
        default=ConsumptionStrategy.PER_SEAT,
    )

    owner = models.ForeignKey(Academy, on_delete=models.CASCADE, blank=True, null=True, help_text="Academy owner")
    is_onboarding = models.BooleanField(
        default=False,
        help_text=(
            "If the plan is tagged for onboarding, the front end will include it in the plans that are meant to be "
            "used as first payment plans for users; other plans focus on upsell or cross-sell so they can be ignored "
            "by first-time users"
        ),
        db_index=True,
    )
    has_waiting_list = models.BooleanField(default=False, help_text="Has waiting list?")

    pricing_ratio_exceptions = models.JSONField(
        default=dict, blank=True, help_text="Exceptions to the general pricing ratios per country"
    )

    cohort_set = models.ForeignKey(
        CohortSet,
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
        default=None,
        help_text="Cohort sets to be sold in this service and plan",
    )

    mentorship_service_set = models.ForeignKey(
        MentorshipServiceSet,
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
        default=None,
        help_text="Mentorship service set to be sold in this service and plan",
    )

    event_type_set = models.ForeignKey(
        EventTypeSet,
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
        default=None,
        help_text="Event type set to be sold in this service and plan",
    )

    invites = models.ManyToManyField(UserInvite, blank=True, help_text="Plan's invites", related_name="plans")

    features = models.ForeignKey(
        "PlanFeatures",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="plans",
        help_text="Shared checkout marketing bullets; multiple plans may reuse the same PlanFeatures",
    )

    def __str__(self) -> str:
        return self.slug

    def clean(self) -> None:
        if self.seat_service_price and self.seat_service_price.service.type != Service.Type.SEAT:
            raise forms.ValidationError("Seat service price must be a seat service")

        have_price = self.price_per_month or self.price_per_year or self.price_per_quarter or self.price_per_half
        free_trial_available = self.trial_duration

        # Renewable plans with price or free trial don't use a fixed lifetime. Clear stale defaults
        # (e.g. time_of_life=1 / MONTH) so admin and partial API updates can save without errors.
        if self.is_renewable and (have_price or (not have_price and free_trial_available)):
            self.time_of_life = None
            self.time_of_life_unit = None

        if not self.is_renewable and (not self.time_of_life or not self.time_of_life_unit):
            raise forms.ValidationError("If the plan is not renewable, you must set time_of_life and time_of_life_unit")

        if (
            self.is_renewable
            and not have_price
            and not free_trial_available
            and (not self.time_of_life or not self.time_of_life_unit)
        ):
            raise forms.ValidationError(
                "If the plan is renewable and a not have free trial available, you must set time_of_life "
                "and time_of_life_unit"
            )

        if self.consumption_strategy == Plan.ConsumptionStrategy.BOTH:
            raise forms.ValidationError("Consumption strategy BOTH is not implemented yet")

        if self.pk:
            has_financing_options = self.financing_options.exists()
            has_plan_addons = self.plan_addons.exists()
            is_effectively_free = not have_price and not has_financing_options

            if is_effectively_free and has_plan_addons:
                raise forms.ValidationError(
                    "Free plans or free trials cannot have plan addons configured; "
                    "please remove plan_addons or set a price/financing option"
                )

        return super().clean()

    def save(self, *args, **kwargs) -> None:
        self.full_clean()
        return super().save(*args, **kwargs)


class PlanTranslation(models.Model):
    plan = models.ForeignKey(Plan, on_delete=models.CASCADE)
    lang = models.CharField(
        max_length=5,
        validators=[validate_language_code],
        help_text="ISO 639-1 language code + ISO 3166-1 alpha-2 country code, e.g. en-US",
    )
    if TYPE_CHECKING:
        objects: TypedManager["PlanTranslation"]
    title = models.CharField(max_length=60, help_text="Title of the plan")
    description = models.CharField(max_length=255, help_text="Description of the plan")

    def save(self, *args, **kwargs):
        self.full_clean()

        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.lang} {self.title}: ({self.plan.slug})"


class PlanFeatures(models.Model):
    """Marketing checkout bullets shared by one or more plans (JSON map of language → list of {title, description})."""

    if TYPE_CHECKING:
        objects: TypedManager["PlanFeatures"]

    bullets = models.JSONField(
        default=dict,
        blank=True,
        help_text='Checkout bullets by language, e.g. {"en": [{"title": "...", "description": "..."}], "es": [...]}',
    )

    def __str__(self) -> str:
        slugs = list(self.plans.values_list("slug", flat=True)[:3])
        if slugs:
            suffix = ", ".join(slugs)
            extra = self.plans.count() - len(slugs)
            if extra > 0:
                suffix = f"{suffix}, +{extra}"
            return f"PlanFeatures({self.id}: {suffix})"
        return f"PlanFeatures({self.id})"


PLAN_OFFER_FILTER_KEYS = {"countries", "cohorts"}
PLAN_OFFER_FILTER_OPERATORS = {"in", "not_in"}
PLAN_OFFER_COUNTRY_CODE_RE = re.compile(r"^[a-z]{2}$")


def _plan_offer_filter_error(lang: str, *, en: str, es: str, slug: str) -> None:
    raise forms.ValidationError(translation(lang or "en", en=en, es=es, slug=slug))


def validate_plan_offer_filters(filters, lang: str = "en") -> None:
    """Validate PlanOffer.filters JSON shape."""
    if filters in (None, {}):
        return

    if not isinstance(filters, dict):
        _plan_offer_filter_error(
            lang,
            en="filters must be an object",
            es="filters debe ser un objeto",
            slug="invalid-plan-offer-filters",
        )

    unknown_keys = set(filters) - PLAN_OFFER_FILTER_KEYS
    if unknown_keys:
        keys = ", ".join(sorted(unknown_keys))
        _plan_offer_filter_error(
            lang,
            en=f"filters contains unsupported keys: {keys}",
            es=f"filters contiene claves no soportadas: {keys}",
            slug="invalid-plan-offer-filter-keys",
        )

    for filter_key, value in filters.items():
        if value in (None, {}):
            continue

        if not isinstance(value, dict):
            _plan_offer_filter_error(
                lang,
                en=f"filters.{filter_key} must be an object",
                es=f"filters.{filter_key} debe ser un objeto",
                slug="invalid-plan-offer-filter-value",
            )

        unknown_operators = set(value) - PLAN_OFFER_FILTER_OPERATORS
        if unknown_operators:
            keys = ", ".join(sorted(unknown_operators))
            _plan_offer_filter_error(
                lang,
                en=f"filters.{filter_key} contains unsupported keys: {keys}",
                es=f"filters.{filter_key} contiene claves no soportadas: {keys}",
                slug="invalid-plan-offer-filter-operators",
            )

        for operator in PLAN_OFFER_FILTER_OPERATORS:
            if operator not in value:
                continue

            entries = value[operator]
            if not isinstance(entries, list) or not all(isinstance(entry, str) for entry in entries):
                _plan_offer_filter_error(
                    lang,
                    en=f"filters.{filter_key}.{operator} must be a list of strings",
                    es=f"filters.{filter_key}.{operator} debe ser una lista de textos",
                    slug="invalid-plan-offer-filter-list",
                )

            if filter_key == "countries":
                for entry in entries:
                    if not PLAN_OFFER_COUNTRY_CODE_RE.fullmatch(entry):
                        _plan_offer_filter_error(
                            lang,
                            en="filters.countries values must be lowercase 2-letter country codes",
                            es="Los valores de filters.countries deben ser códigos de país de 2 letras en minúscula",
                            slug="invalid-plan-offer-country",
                        )
            else:
                for entry in entries:
                    if not entry.strip():
                        _plan_offer_filter_error(
                            lang,
                            en="filters.cohorts values must be non-empty slugs",
                            es="Los valores de filters.cohorts deben ser slugs no vacíos",
                            slug="invalid-plan-offer-cohort",
                        )


class PlanOffer(models.Model):
    if TYPE_CHECKING:
        objects: TypedManager["PlanOffer"]
    original_plan = models.ForeignKey(Plan, on_delete=models.CASCADE, related_name="plan_offer_from")
    suggested_plan = models.ForeignKey(
        Plan,
        related_name="plan_offer_to",
        help_text="Suggested plans",
        null=True,
        blank=True,
        on_delete=models.CASCADE,
    )
    show_modal = models.BooleanField(default=False)
    expires_at = models.DateTimeField(default=None, blank=True, null=True)
    filters = models.JSONField(
        default=dict,
        blank=True,
        help_text="Optional audience filters with countries/cohorts in and not_in lists",
    )

    def clean(self) -> None:
        if self.filters is None:
            self.filters = {}

        validate_plan_offer_filters(self.filters, lang=getattr(self, "_lang", "en"))
        return super().clean()

    def save(self, *args, **kwargs) -> None:
        self.full_clean()

        super().save(*args, **kwargs)


class PlanOfferTranslation(models.Model):
    offer = models.ForeignKey(PlanOffer, on_delete=models.CASCADE, help_text="Plan offer")
    lang = models.CharField(
        max_length=5,
        validators=[validate_language_code],
        help_text="ISO 639-1 language code + ISO 3166-1 alpha-2 country code, e.g. en-US",
    )
    if TYPE_CHECKING:
        objects: TypedManager["PlanOfferTranslation"]
    title = models.CharField(max_length=60, help_text="Title of the plan offer")
    description = models.CharField(max_length=255, help_text="Description of the plan offer")
    short_description = models.CharField(max_length=255, help_text="Short description of the plan offer")


class Seller(models.Model):
    if TYPE_CHECKING:
        objects: TypedManager["Seller"]

    class Partner(models.TextChoices):
        INDIVIDUAL = ("INDIVIDUAL", "Individual")
        BUSINESS = ("BUSINESS", "Business")

    name = models.CharField(max_length=50, help_text="Company name or person name")
    user = models.ForeignKey(
        User, on_delete=models.CASCADE, blank=True, null=True, limit_choices_to={"is_active": True}
    )

    type = models.CharField(max_length=13, choices=Partner, default=Partner.INDIVIDUAL, db_index=True)
    is_active = models.BooleanField(default=True, help_text="Is the seller active to be selected?")

    def clean(self) -> None:
        if self.user and self.__class__.objects.filter(user=self.user).count() > 0:
            raise forms.ValidationError("User already registered as seller")

        if len(self.name) < 3:
            raise forms.ValidationError("Name must be at least 3 characters long")

        if self.type == self.Partner.BUSINESS and self.__class__.objects.filter(name=self.name).count() > 0:
            raise forms.ValidationError("Name already registered as seller")

        return super().clean()

    def save(self, *args, **kwargs):
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return self.name


class Coupon(models.Model):
    if TYPE_CHECKING:
        objects: TypedManager["Coupon"]

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._how_many_offers = self.how_many_offers

    class Discount(models.TextChoices):
        NO_DISCOUNT = ("NO_DISCOUNT", "No discount")
        PERCENT_OFF = ("PERCENT_OFF", "Percent off")
        FIXED_PRICE = ("FIXED_PRICE", "Fixed price")
        HAGGLING = ("HAGGLING", "Haggling")

    class Referral(models.TextChoices):
        NO_REFERRAL = ("NO_REFERRAL", "No referral")
        PERCENTAGE = ("PERCENTAGE", "Percentage")
        FIXED_PRICE = ("FIXED_PRICE", "Fixed price")

    slug = models.SlugField()
    discount_type = models.CharField(max_length=13, choices=Discount, default=Discount.PERCENT_OFF, db_index=True)
    discount_value = models.FloatField(help_text="if type is PERCENT_OFF it's a percentage (range 0-1)")

    referral_type = models.CharField(max_length=13, choices=Referral, default=Referral.NO_REFERRAL, db_index=True)
    referral_value = models.FloatField(help_text="If set, the seller will receive a reward", default=0)

    auto = models.BooleanField(
        default=False, db_index=True, help_text="Automatically apply this coupon (like a special offer)"
    )

    how_many_offers = models.IntegerField(
        default=-1, help_text="if -1 means no limits in the offers provided, if 0 nobody can't use this coupon"
    )

    seller = models.ForeignKey(
        Seller,
        on_delete=models.CASCADE,
        blank=True,
        null=True,
        limit_choices_to={"is_active": True},
        help_text="Seller",
    )

    referred_buyer = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        blank=True,
        null=True,
        help_text="The person that bought something and activated this reward coupon",
    )

    # Add field to restrict coupon usage to specific users
    allowed_user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        blank=True,
        null=True,
        help_text="If set, only this user can use this coupon",
        related_name="restricted_coupons",
    )

    plans = models.ManyToManyField(
        Plan,
        blank=True,
        help_text="Available plans, if refferal type is not NO_REFERRAL it should keep empty, "
        "so, in this case, all plans will be available",
    )

    offered_at = models.DateTimeField(default=None, null=True, blank=True)
    expires_at = models.DateTimeField(default=None, null=True, blank=True)

    # Statistics tracking fields
    times_used = models.IntegerField(default=0, db_index=True, help_text="Number of times this coupon has been used")
    last_used_at = models.DateTimeField(
        null=True, blank=True, db_index=True, help_text="When this coupon was last used"
    )
    stats = models.JSONField(
        default=dict,
        blank=True,
        null=True,
        help_text="Detailed statistics (only calculated for recently active coupons)",
    )
    stats_updated_at = models.DateTimeField(null=True, blank=True, help_text="When stats were last calculated")

    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True, editable=False)

    def clean(self) -> None:
        if self.discount_value < 0:
            raise forms.ValidationError("Discount value must be positive")

        if self.referral_value < 0:
            raise forms.ValidationError("Referral value must be positive")

        if self.referral_value != 0 and self.referral_type == self.Referral.NO_REFERRAL:
            raise forms.ValidationError("If referral type is NO_REFERRAL, referral value must be None")

        elif self.referral_value is None:
            raise forms.ValidationError("Referral value must be set if referral status is not NO_REFERRAL")

        available_with_slug = self.__class__.objects.filter(
            Q(expires_at=None) | Q(expires_at__gt=timezone.now()), slug=self.slug
        )

        if self.id:
            available_with_slug = available_with_slug.exclude(id=self.id)

        if available_with_slug.count() > 0:
            raise forms.ValidationError("a valid coupon with this name already exists")

        if self.auto and self.discount_type == self.Discount.NO_DISCOUNT:
            raise forms.ValidationError("If auto is True, discount type must not be NO_DISCOUNT")

        if self._how_many_offers != self.how_many_offers or self.offered_at is None:
            self.offered_at = timezone.now()

        return super().clean()

    def save(self, *args, **kwargs) -> None:
        self.full_clean()

        super().save(*args, **kwargs)

        self._how_many_offers = self.how_many_offers

    def __str__(self) -> str:
        return self.slug

    @classmethod
    def generate_coupon_key(cls, length=8, prefix=None):
        """
        Generates a random, readable coupon key (slug).
        Ensures uniqueness in the database.
        Uses an ambiguity-free character set for readability.
        """
        readable_chars = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # No I, O, 0, 1, S, 5, B, 8
        while True:
            key = "".join(random.choices(readable_chars, k=length))
            if prefix:
                key = f"{prefix.upper()}{key}"
            if not cls.objects.filter(slug=key).exists():
                return key


def limit_coupon_choices():
    return Q(
        Q(offered_at=None) | Q(offered_at__lte=timezone.now()),
        Q(expires_at=None) | Q(expires_at__gte=timezone.now()),
        Q(how_many_offers=-1) | Q(how_many_offers__gt=0),
    )


def _default_pricing_ratio_explanation():
    """Default empty pricing ratio explanation structure."""
    return {"plans": [], "service_items": [], "plan_addons": []}


class Bag(AbstractAmountByTime):
    """Represents a credit that can be used by a user to use a service."""

    if TYPE_CHECKING:
        objects: TypedManager["Bag"]

    _coupons_qs: Optional[QuerySet[Coupon]] = None

    class Status(models.TextChoices):
        RENEWAL = ("RENEWAL", "Renewal")
        CHECKING = ("CHECKING", "Checking")
        PAID = ("PAID", "Paid")
        # UNMANAGED = ("UNMANAGED", "Unmanaged")

    class Type(models.TextChoices):
        BAG = ("BAG", "Bag")
        CHARGE = ("CHARGE", "Charge")
        PREVIEW = ("PREVIEW", "Preview")
        INVITED = ("INVITED", "Invited")

    class ChosenPeriod(models.TextChoices):
        NO_SET = ("NO_SET", "No set")
        MONTH = ("MONTH", "Month")
        QUARTER = ("QUARTER", "Quarter")
        HALF = ("HALF", "Half")
        YEAR = ("YEAR", "Year")

    status = models.CharField(
        max_length=8, choices=Status, default=Status.CHECKING, help_text="Bag status", db_index=True
    )
    type = models.CharField(max_length=7, choices=Type, default=Type.BAG, help_text="Bag type")
    chosen_period = models.CharField(
        max_length=7,
        choices=ChosenPeriod,
        default=ChosenPeriod.NO_SET,
        help_text="Chosen period used to calculate the amount and build the subscription",
    )
    how_many_installments = models.IntegerField(
        default=0, help_text="How many installments to collect and build the plan financing"
    )

    coupons = models.ManyToManyField(
        Coupon, blank=True, help_text="Coupons applied during the sale", limit_choices_to=limit_coupon_choices
    )

    academy = models.ForeignKey("admissions.Academy", on_delete=models.CASCADE, help_text="Academy owner")
    user = models.ForeignKey(User, on_delete=models.CASCADE, help_text="Customer")
    service_items = models.ManyToManyField(ServiceItem, blank=True, help_text="Service items")
    plans = models.ManyToManyField(Plan, blank=True, help_text="Plans")
    plan_addons = models.ManyToManyField(
        Plan,
        blank=True,
        related_name="bags_as_addon",
        help_text="Addon plans associated to this bag",
    )

    is_recurrent = models.BooleanField(default=False, help_text="will it be a recurrent payment?")
    was_delivered = models.BooleanField(default=False, help_text="Was it delivered to the user?")
    plan_addons_amount = models.FloatField(
        default=0, help_text="One-shot amount to be charged for all plan addons in this bag"
    )

    pricing_ratio_explanation = models.JSONField(
        default=_default_pricing_ratio_explanation,
        blank=True,
        help_text="Explanation of which exceptions were applied to calculate price",
    )

    token = models.CharField(
        max_length=40, db_index=True, default=None, null=True, blank=True, help_text="Token of the bag"
    )
    expires_at = models.DateTimeField(
        default=None,
        blank=True,
        null=True,
        help_text="Expiration date of the bag, used for preview bag together with the token",
    )

    country_code = models.CharField(
        max_length=2,
        default=None,
        null=True,
        blank=True,
        help_text="Country code used for pricing ratio calculations",
    )
    currency = models.ForeignKey(Currency, on_delete=models.CASCADE, help_text="Currency", null=True, blank=True)

    seat_service_item = models.ForeignKey(
        ServiceItem,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        default=None,
        help_text="ServiceItem used as seat pricing for per-seat purchases",
        related_name="%(class)s_as_seat_service_item",
    )

    @property
    def cached_coupons(self):
        if self._coupons_qs is None:
            self._coupons_qs = self.coupons.all()
        return self._coupons_qs

    def get_discounted_price(self, price: float, multiplier: int = 1) -> float:
        import breathecode.payments.actions as actions

        if not price:
            return None

        return actions.get_discounted_price(price, self.cached_coupons)

    @property
    def discounted_amount_per_month(self):
        return self.get_discounted_price(self.amount_per_month, 1)

    @property
    def discounted_amount_per_quarter(self):
        return self.get_discounted_price(self.amount_per_quarter, 3)

    @property
    def discounted_amount_per_half(self):
        return self.get_discounted_price(self.amount_per_half, 6)

    @property
    def discounted_amount_per_year(self):
        return self.get_discounted_price(self.amount_per_year, 12)

    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True, editable=False)

    def clean(self) -> None:
        if self.seat_service_item and self.seat_service_item.service.type != Service.Type.SEAT:
            raise forms.ValidationError("Seat service item must be a seat service")

        return super().clean()

    def save(self, *args, **kwargs):
        self._coupons_qs = None
        created = self.pk is None
        self.full_clean()
        super().save(*args, **kwargs)

        if created:
            # Lazy import to avoid circular dependency
            import breathecode.activity.tasks as tasks_activity

            tasks_activity.add_activity.delay(
                self.user.id, "bag_created", related_type="payments.Bag", related_id=self.id
            )

    def __str__(self) -> str:
        return f"{self.type} {self.status} {self.chosen_period}"


class PaymentMethod(models.Model):
    """
    Different payment methods of each academy have.
    """

    if TYPE_CHECKING:
        objects: TypedManager["PaymentMethod"]

    class Visibility(models.TextChoices):
        PUBLIC = "PUBLIC", "Public"
        INTERNAL = "INTERNAL", "Internal"
        HIDDEN = "HIDDEN", "Hidden"

    class StripeCheckoutPaymentMethodType(models.TextChoices):
        KLARNA = "klarna", "Klarna"
        AFFIRM = "affirm", "Affirm"

    academy = models.ForeignKey(Academy, on_delete=models.CASCADE, blank=True, null=True, help_text="Academy owner")
    title = models.CharField(max_length=120, null=False, blank=False)
    is_backed = models.BooleanField(
        default=False,
        help_text="if this payment method is backed by real life transaction, usually backed payments are considered real income",
    )

    currency = models.ForeignKey(Currency, on_delete=models.CASCADE, help_text="Currency", null=True, blank=True)
    is_credit_card = models.BooleanField(default=False, null=False, blank=False)
    is_crypto = models.BooleanField(default=False, null=False, blank=False)

    description = models.CharField(max_length=480, help_text="Description of the payment method")
    third_party_link = models.URLField(
        blank=True, null=True, default=None, help_text="Link of a third party payment method"
    )
    qr_url = models.URLField(
        blank=True,
        null=True,
        default=None,
        help_text="Public HTTPS URL of a QR image to display at the bottom of this payment method in checkout",
    )
    logo_urls = models.JSONField(
        default=list,
        blank=True,
        help_text="Public logo URLs to display in checkout for this payment method",
    )
    lang = models.CharField(
        max_length=5,
        validators=[validate_language_code],
        help_text="ISO 639-1 language code + ISO 3166-1 alpha-2 country code, e.g. en-US",
    )
    included_country_codes = models.CharField(
        max_length=255,
        null=False,
        blank=True,
        default="",
        help_text="A list of country codes that represent countries that can use this payment method, comma separated",
    )
    visibility = models.CharField(
        max_length=10,
        choices=Visibility,
        default=Visibility.PUBLIC,
        help_text="Visibility level of the payment method",
        db_index=True,
    )
    plans = models.ManyToManyField(
        Plan,
        blank=True,
        related_name="payment_methods",
        help_text="Plans where this payment method is available. Empty means it works for all plans on this academy.",
    )
    provider_settings = models.JSONField(
        default=dict,
        blank=True,
        help_text=(
            "Provider-specific settings for this payment method. For Stripe Checkout hosted payments, "
            "set {'stripe_payment_method_types': ['klarna', 'affirm']}. Use is_financing_managed_by_provider "
            "for BNPL that finances installments externally."
        ),
    )

    is_financing_managed_by_provider = models.BooleanField(
        default=False,
        help_text=(
            "When paying with plan financing (how_many_installments), charge the full financed total "
            "instead of the first installment. Only applies when provider_settings is non-empty."
        ),
    )
    deprecated = models.BooleanField(
        default=False,
        help_text="If true, this payment method is deprecated and cannot be used for new purchases",
        db_index=True,
    )


    def get_stripe_payment_method_types(self) -> list[str]:
        settings = self.provider_settings if isinstance(self.provider_settings, dict) else {}
        types = settings.get("stripe_payment_method_types", [])
        if not isinstance(types, list):
            return []

        return [value for value in types if isinstance(value, str)]

    def clean(self) -> None:
        stripe_types = self.get_stripe_payment_method_types()

        if stripe_types:
            allowed = ", ".join(sorted(self.StripeCheckoutPaymentMethodType.values))
            for value in stripe_types:
                if value not in self.StripeCheckoutPaymentMethodType.values:
                    raise forms.ValidationError(
                        f"Unsupported stripe_payment_method_types value: {value}. Allowed values: {allowed}"
                    )

        if stripe_types and self.is_credit_card:
            raise forms.ValidationError(
                "A credit card payment method cannot define stripe_payment_method_types in provider_settings."
            )

        if stripe_types and self.is_crypto:
            raise forms.ValidationError(
                "A crypto payment method cannot define stripe_payment_method_types in provider_settings."
            )

        return super().clean()

    def save(self, *args, **kwargs) -> None:
        self.full_clean()
        return super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.title} ({'Credit Card' if self.is_credit_card else 'No Credit Card'})"


class ProofOfPayment(models.Model):
    """Represents a payment made by a user."""

    if TYPE_CHECKING:
        objects: TypedManager["ProofOfPayment"]

    class Status(models.TextChoices):
        PENDING = "PENDING", "Pending"
        DONE = "DONE", "Done"

    provided_payment_details = models.TextField(
        default="", blank=True, help_text="These details are provided by the user as proof of payment"
    )
    confirmation_image_url = models.URLField(
        null=True, blank=True, default=None, help_text="URL of the confirmation image for the payment"
    )
    reference = models.CharField(
        max_length=32, null=True, default=None, blank=True, help_text="Reference for the payment"
    )
    status = models.CharField(
        max_length=8, choices=Status, default=Status.PENDING, help_text="Bag status", db_index=True
    )
    created_by = models.ForeignKey(User, on_delete=models.CASCADE, help_text="User who provided these details")

    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True, editable=False)

    def clean(self) -> None:
        if self.status == self.Status.PENDING and self.confirmation_image_url:
            raise forms.ValidationError("Confirmation image URL mustn't be provided when status is PENDING")

        if self.status == self.Status.DONE and (not self.confirmation_image_url and not self.reference):
            raise forms.ValidationError("Either confirmation_image_url or reference must be provided")

        if self.provided_payment_details is None:
            self.provided_payment_details = ""

        return super().clean()

    def save(self, *args, **kwargs):
        self.full_clean()
        return super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.reference} {self.status}"


class Invoice(models.Model):
    """Represents a payment made by a user."""

    if TYPE_CHECKING:
        objects: TypedManager["Invoice"]

    class Status(models.TextChoices):
        FULFILLED = "FULFILLED", "Fulfilled"
        REJECTED = "REJECTED", "Rejected"
        PENDING = "PENDING", "Pending"
        PARTIALLY_REFUNDED = "PARTIALLY_REFUNDED", "Partially refunded"
        REFUNDED = "REFUNDED", "Refunded"
        DISPUTED_AS_FRAUD = "DISPUTED_AS_FRAUD", "Disputed as fraud"

    class InvoiceKind(models.TextChoices):
        GENERAL = "GENERAL", "General"
        MANUAL_DEPOSIT = "MANUAL_DEPOSIT", "Manual deposit"

    amount = models.FloatField(
        default=0, help_text="If amount is 0, transaction will not be sent to stripe or any other payment processor."
    )
    currency = models.ForeignKey(Currency, on_delete=models.CASCADE, help_text="Currency of the invoice")
    paid_at = models.DateTimeField(help_text="Date when the invoice was paid")
    refunded_at = models.DateTimeField(
        null=True, blank=True, default=None, help_text="Date when the invoice was refunded"
    )
    status = models.CharField(
        max_length=18, choices=Status, default=Status.PENDING, db_index=True, help_text="Invoice status"
    )
    invoice_kind = models.CharField(
        max_length=20,
        choices=InvoiceKind.choices,
        default=InvoiceKind.GENERAL,
        db_index=True,
        help_text="Business origin/classification for this invoice",
    )

    bag = models.ForeignKey("Bag", on_delete=models.CASCADE, help_text="Bag", related_name="invoices")
    externally_managed = models.BooleanField(
        default=False, help_text="If the billing is managed externally outside of the system"
    )
    subscription_billing_team = models.ForeignKey(
        "SubscriptionBillingTeam",
        null=True,
        blank=True,
        default=None,
        on_delete=models.CASCADE,
        help_text="Subscription billing team",
    )
    subscription_seat = models.ForeignKey(
        "SubscriptionSeat",
        null=True,
        blank=True,
        default=None,
        on_delete=models.CASCADE,
        help_text="Subscription seat",
    )

    proof = models.OneToOneField(
        ProofOfPayment,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        help_text="Proof of payment",
    )
    payment_method = models.ForeignKey(
        PaymentMethod,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        help_text="Payment method, null if it uses stripe",
    )

    stripe_id = models.CharField(max_length=255, null=True, default=None, blank=True, help_text="Stripe charge or checkout session id")

    # it has 27 characters right now
    refund_stripe_id = models.CharField(
        max_length=32, null=True, default=None, blank=True, help_text="Stripe id for refunding"
    )

    amount_refunded = models.FloatField(
        default=0, help_text="Amount refunded, this field will only be set when the invoice is refunded"
    )

    amount_breakdown = models.JSONField(
        null=True,
        blank=True,
        default=None,
        help_text="Breakdown of how the invoice amount is divided across plans, plan addons, and service items",
    )
    invoice_notes = models.TextField(
        null=True,
        blank=True,
        default=None,
        help_text="Staff notes or payment context associated with this invoice.",
    )

    coinbase_charge_id = models.CharField(
        max_length=40, null=True, default=None, blank=True, help_text="Coinbase charge id"
    )

    user = models.ForeignKey(User, on_delete=models.CASCADE, help_text="Customer")
    academy = models.ForeignKey(Academy, on_delete=models.CASCADE, help_text="Academy owner")

    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True, editable=False)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["coinbase_charge_id"],
                condition=models.Q(coinbase_charge_id__isnull=False),
                name="unique_coinbase_charge_id",
            )
        ]

    def clean(self) -> None:
        if self.payment_method and self.externally_managed is False:
            raise forms.ValidationError("Payment method cannot be setted if the billing isn't managed externally")

        if (
            self.payment_method
            and self.proof is None
            and self.status == self.Status.FULFILLED
            and not self.payment_method.is_crypto
            and not self.payment_method.is_credit_card
            and not self.payment_method.get_stripe_payment_method_types()
        ):
            raise forms.ValidationError(
                "Proof of payment must be provided when payment method is setted and status is FULFILLED"
            )

        if self.externally_managed and self.payment_method is None:
            raise forms.ValidationError("Payment method must be setted if the billing is managed externally")

        return super().clean()

    def save(self, *args, **kwargs):
        self.full_clean()

        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.user.email} {self.amount} ({self.currency.code})"


class CreditNote(models.Model):
    """Represents a credit note (nota de crédito) for refunds."""

    if TYPE_CHECKING:
        objects: TypedManager["CreditNote"]

    class Status(models.TextChoices):
        DRAFT = "DRAFT", "Draft"
        ISSUED = "ISSUED", "Issued"
        CANCELLED = "CANCELLED", "Cancelled"

    invoice = models.ForeignKey(
        Invoice,
        on_delete=models.CASCADE,
        related_name="credit_notes",
        help_text="Original invoice being refunded",
    )
    amount = models.FloatField(help_text="Credit note amount")
    currency = models.ForeignKey(Currency, on_delete=models.CASCADE, help_text="Currency of the credit note")
    reason = models.TextField(help_text="Reason for credit note")
    issued_at = models.DateTimeField(auto_now_add=True, help_text="Date when the credit note was issued")
    status = models.CharField(
        max_length=10, choices=Status, default=Status.DRAFT, db_index=True, help_text="Credit note status"
    )
    legal_text = models.TextField(
        blank=True,
        null=True,
        help_text="Country-specific legal text for refunds",
    )
    country_code = models.CharField(
        max_length=2,
        blank=True,
        null=True,
        help_text="Country code for legal compliance",
    )
    breakdown = models.JSONField(
        null=True,
        blank=True,
        help_text="Breakdown of what is being refunded (main_plan, service_items, plan_addons)",
    )
    refund_stripe_id = models.CharField(
        max_length=32, null=True, default=None, blank=True, help_text="Stripe refund id if applicable"
    )
    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True, editable=False)

    class Meta:
        db_table = "payments_credit_note"
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"CreditNote {self.id} for Invoice {self.invoice.id} - {self.amount} {self.currency.code}"


class AbstractIOweYou(models.Model):
    """Common fields for all I owe you."""

    if TYPE_CHECKING:
        objects: TypedManager["AbstractIOweYou"]

    class Status(models.TextChoices):
        FREE_TRIAL = "FREE_TRIAL", "Free trial"
        ACTIVE = "ACTIVE", "Active"
        CANCELLED = "CANCELLED", "Cancelled"
        DEPRECATED = "DEPRECATED", "Deprecated"
        PAYMENT_ISSUE = "PAYMENT_ISSUE", "Payment issue"
        ERROR = "ERROR", "Error"
        FULLY_PAID = "FULLY_PAID", "Fully paid"
        EXPIRED = "EXPIRED", "Expired"

    status = models.CharField(max_length=13, choices=Status, default=Status.ACTIVE, help_text="Status", db_index=True)
    status_message = models.CharField(
        max_length=250, null=True, blank=True, default=None, help_text="Error message if status is ERROR"
    )
    last_status_change_at = models.DateTimeField(
        null=True,
        blank=True,
        default=None,
        help_text="When the status was last changed",
    )

    invoices = models.ManyToManyField(Invoice, blank=True, help_text="Invoices")

    coupons = models.ManyToManyField(
        Coupon, blank=True, help_text="Coupons applied during the sale", limit_choices_to=limit_coupon_choices
    )

    user = models.ForeignKey(User, on_delete=models.CASCADE, help_text="Customer")
    academy = models.ForeignKey(Academy, on_delete=models.CASCADE, help_text="Academy owner")

    externally_managed = models.BooleanField(
        default=False, help_text="If the payment method is different than credit card this will be set to true"
    )

    selected_cohort_set = models.ForeignKey(
        CohortSet,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        default=None,
        help_text="Cohort set which the plans and services is for",
    )
    joined_cohorts = models.ManyToManyField(Cohort, blank=True, help_text="Cohorts those that he/she joined")
    selected_mentorship_service_set = models.ForeignKey(
        MentorshipServiceSet,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        default=None,
        help_text="Mentorship service set which the plans and services is for",
    )
    selected_event_type_set = models.ForeignKey(
        EventTypeSet,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        default=None,
        help_text="Event type set which the plans and services is for",
    )

    # this reminds the plans to change the stock scheduler on change
    plans = models.ManyToManyField(Plan, blank=True, help_text="Plans to be supplied")
    conversion_info = models.JSONField(
        default=None, blank=True, null=True, help_text="UTMs and other conversion information."
    )

    country_code = models.CharField(
        max_length=2,
        null=False,
        blank=True,
        default="",
        help_text="Country code used for pricing ratio calculations",
    )

    seat_service_item = models.ForeignKey(
        ServiceItem,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        default=None,
        help_text="ServiceItem used as seat pricing for per-seat purchases",
        related_name="%(class)s_as_seat_service_item",
    )

    # Auto-recharge settings (applies to subscriptions and plan financing)
    auto_recharge_enabled = models.BooleanField(
        default=False,
        help_text="Enable automatic consumable recharge when balance runs low",
    )
    recharge_threshold_amount = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=10.00,
        help_text="Balance threshold to trigger auto-recharge (in subscription currency)",
    )
    recharge_amount = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=10.00,
        help_text="Amount to recharge when threshold is reached (in subscription currency)",
    )
    max_period_spend = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        null=True,
        blank=True,
        default=None,
        help_text="Maximum spending per monthly period (null = unlimited)",
    )

    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True, editable=False)

    def get_current_monthly_period_dates(self) -> tuple[datetime, datetime]:
        """
        Calculate the current monthly spending period boundaries.

        Spending limits are tracked monthly, starting from paid_at day.
        This is independent of individual service regeneration schedules (which can
        be weekly, monthly, etc. per service).

        Example:
            - Subscription paid_at: Jan 15
            - Monthly periods: Jan 15-Feb 15, Feb 15-Mar 15, Mar 15-Apr 15, etc.
            - Spending limit resets each period regardless of payment frequency

        Returns:
            (period_start, period_end) tuple for current month
        """
        from dateutil.relativedelta import relativedelta

        now = timezone.now()

        # Get paid_at from the instance (works for both Subscription and PlanFinancing)
        paid_at = getattr(self, "paid_at", None)

        if not paid_at:
            # Fallback: use calendar month
            period_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
            period_end = period_start + relativedelta(months=1)
            return period_start, period_end

        # Calculate monthly periods from paid_at day
        # Example: paid_at = Jan 15 → periods are 15th to 15th of each month

        # Calculate how many complete months have passed since paid_at
        months_diff = (now.year - paid_at.year) * 12 + (now.month - paid_at.month)

        # Adjust if we haven't reached the day yet this month
        if now.day < paid_at.day:
            months_diff -= 1

        # Calculate period boundaries
        period_start = paid_at + relativedelta(months=months_diff)
        period_end = period_start + relativedelta(months=1)

        return period_start, period_end

    def get_current_period_spend(
        self,
        service: "Service" = None,
        user: User | None = None,
    ) -> float:
        """
        Compute the amount spent in the current monthly period from paid invoices.

        Period boundaries are derived from the owner's `paid_at` day via
        `get_current_monthly_period_dates()` and invoices are filtered by their
        `paid_at` timestamp within [period_start, period_end).

        Args:
            service: Optional `Service` to filter spending by a single service. When set,
                invoices are filtered using `bag__service_items__service=service`.
            user: Optional user context for the spending calculation. Accepts a `User`
                instance, an integer user ID, or a numeric string ID. If omitted, it
                defaults to `self.user`.

                - When `self` is a `Subscription`, spending includes invoices where:
                  - `invoice.user` is the given user, or
                  - `invoice.subscription_seat.user` is the given user and the seat is active, or
                  - `invoice.user` is null and the given user holds an active seat in the
                    `subscription_billing_team` with `PER_TEAM` consumption strategy.

                - When `self` is a `PlanFinancing`, spending includes only invoices for the
                  given user that are not attributed to any team or seat.

        Returns:
            float: Total amount spent in the current period.

        Raises:
            ValidationException: If `user` is a non-numeric string (slug
                `client-user-id-must-be-an-integer`).

        Notes:
            - Uses `paid_at` to filter invoices in the period window.
            - Independent of payment frequency and service regeneration schedules.
        """
        from django.db.models import Sum

        from breathecode.payments.models import Invoice

        period_start, period_end = self.get_current_monthly_period_dates()
        if not period_start:
            return 0.0

        if user is None:
            user = self.user

        settings = get_user_settings(user.id)
        lang = settings.lang

        # Query invoices for auto-recharge in this monthly period
        # Build dynamic filters targeting the correct user/context
        filter_args = []

        # User
        if isinstance(user, str) and not user.isdigit():
            raise ValidationException(
                translation(
                    lang,
                    en="Client user id must be an integer",
                    es="El id del cliente debe ser un entero",
                    slug="client-user-id-must-be-an-integer",
                )
            )

        is_subscription = isinstance(self, Subscription)

        if is_subscription and isinstance(user, str):
            filter_args.append(
                Q(user__id=int(user))
                | Q(subscription_seat__user__id=int(user), subscription_seat__is_active=True)
                | Q(
                    user__isnull=True,
                    subscription_billing_team__seats__user__id=int(user),
                    subscription_billing_team__seats__is_active=True,
                    subscription_billing_team__consumption_strategy=SubscriptionBillingTeam.ConsumptionStrategy.PER_TEAM,
                )
            )

        elif is_subscription and isinstance(user, int):
            filter_args.append(
                Q(user__id=user)
                | Q(subscription_seat__user__id=user, subscription_seat__is_active=True)
                | Q(
                    user__isnull=True,
                    subscription_billing_team__seats__user__id=user,
                    subscription_billing_team__seats__is_active=True,
                    subscription_billing_team__consumption_strategy=SubscriptionBillingTeam.ConsumptionStrategy.PER_TEAM,
                )
            )

        elif is_subscription and isinstance(user, User):
            filter_args.append(
                Q(user=user)
                | Q(subscription_seat__user=user, subscription_seat__is_active=True)
                | Q(
                    user__isnull=True,
                    subscription_billing_team__seats__user=user,
                    subscription_billing_team__seats__is_active=True,
                    subscription_billing_team__consumption_strategy=SubscriptionBillingTeam.ConsumptionStrategy.PER_TEAM,
                )
            )

        else:
            if isinstance(user, str):
                filter_args.append(Q(user__id=int(user)))
            elif isinstance(user, int):
                filter_args.append(Q(user__id=user))
            elif isinstance(user, User):
                filter_args.append(Q(user=user))
            else:
                filter_args.append(Q(user=user))

        filter_kwargs = {
            "status": Invoice.Status.FULFILLED,
            "paid_at__gte": period_start,
            "paid_at__lt": period_end,
        }

        if service:
            filter_kwargs["bag__service_items__service"] = service

        invoices = self.invoices.filter(*filter_args, **filter_kwargs)

        total = invoices.aggregate(total=Sum("amount"))["total"]
        return float(total) if total else 0.0

    def _stamp_last_status_change_at(self, old_status: str | None, **kwargs) -> dict:
        if old_status is None or old_status != self.status:
            self.last_status_change_at = timezone.now()
            update_fields = kwargs.get("update_fields")
            if update_fields is not None:
                kwargs["update_fields"] = list(set(update_fields) | {"last_status_change_at"})
        return kwargs

    class Meta:
        abstract = True


class PlanFinancing(AbstractIOweYou):
    """Allows to financing a plan."""

    if TYPE_CHECKING:
        objects: TypedManager["PlanFinancing"]

    # in this day the financing needs being paid again
    next_payment_at = models.DateTimeField(help_text="Next payment date")

    next_charge_pull_applied = models.BooleanField(
        default=False,
        db_index=True,
        help_text=(
            "True once next_payment_at was pulled earlier due to a consumable that depends on a "
            "third-party billing (e.g. VPS); "
            "atomic update limits this to once per plan financing even with parallel activations."
        ),
    )

    # in this moment the subscription will be expired
    valid_until = models.DateTimeField(
        help_text="Valid until, before this date each month the customer must pay, after this "
        "date the plan financing will be destroyed and if it is belonging to a cohort, the certificate will "
        "be issued after pay every installments"
    )

    # in this moment the subscription will be expired
    plan_expires_at = models.DateTimeField(
        default=None, null=True, blank=False, help_text="Plan expires at, after this date the plan will not be renewed"
    )

    monthly_price = models.FloatField(
        default=0,
        help_text=(
            "Per-installment amount the user is expected to pay for this financing, frozen at creation time "
            "(not live catalog pricing). For negotiated single-pay purchases, this stores the agreed single payment "
            "amount (legacy name: it is not always monthly)."
        ),
    )
    currency = models.ForeignKey(Currency, on_delete=models.CASCADE, help_text="Currency", null=True, blank=True)

    how_many_installments = models.IntegerField(
        default=0, help_text="How many installments to collect and build the plan financing"
    )

    installments_paid = models.PositiveIntegerField(
        default=0,
        help_text=(
            "Number of billing cycles that have been fully closed, regardless of the payment method "
            "(cash, Stripe, or internal credit). This is the single source of truth for installment "
            "progress. plan_financing.invoices contains only real cash receipts."
        ),
    )

    initial_payment_amount = models.FloatField(
        null=True,
        blank=True,
        default=None,
        help_text=(
            "Optional upfront collected at financing creation that is NOT part of the regular installment schedule "
            "(i.e. a negotiated split: upfront + future installments). Set this only when the first payment amount "
            "differs from the recurring installment amount. Keep it null for standard installment plans (even if the "
            "first installment is paid immediately) and for negotiated single-pay purchases."
        ),
    )
    grace_period_duration = models.PositiveIntegerField(
        default=0,
        help_text="Duration to defer the first future installment after the initial payment.",
    )
    grace_period_duration_unit = models.CharField(
        max_length=10,
        choices=PAY_EVERY_UNIT,
        default=MONTH,
        help_text="Unit used by grace_period_duration.",
    )
    created_by_admin = models.BooleanField(
        default=False,
        db_index=True,
        help_text=(
            "True when staff created this financing (academy POST, invite, or backfill of "
            "plans that had at least one invoice with proof of payment). Runtime logic must "
            "not infer this from invoice proofs."
        ),
    )

    def __str__(self) -> str:
        return f"{self.user.email} ({self.valid_until})"

    def clean(self) -> None:
        settings = get_user_settings(self.user.id)

        if self.seat_service_item and self.seat_service_item.service.type != Service.Type.SEAT:
            raise forms.ValidationError("Seat service item must be a seat service")

        if not self.plan_expires_at:
            raise forms.ValidationError(
                translation(settings.lang, en="Plan expires at is required", es="Plan expires at es requerido")
            )

        if self.status == self.Status.DEPRECATED:
            raise forms.ValidationError(
                translation(
                    settings.lang,
                    en="Plan financing cannot be deprecated",
                    es="Plan financing no puede ser descontinuado",
                )
            )

        if self.pk:
            prior = PlanFinancing.objects.filter(pk=self.pk).only("status").first()
            if prior and prior.status == self.Status.FULLY_PAID and self.status == self.Status.CANCELLED:
                raise forms.ValidationError(
                    translation(
                        settings.lang,
                        en="A fully paid plan financing cannot be cancelled",
                        es="Un plan financiado totalmente pagado no puede cancelarse",
                    )
                )

        return super().clean()

    def _sync_team(self) -> None:
        seats = self.seat_service_item.how_many if self.seat_service_item else 0
        if seats and seats > 0:
            plan = self.plans.first()
            if plan and plan.consumption_strategy == Plan.ConsumptionStrategy.BOTH:
                consumption_strategy = Plan.ConsumptionStrategy.PER_SEAT
            elif plan:
                consumption_strategy = plan.consumption_strategy
            else:
                consumption_strategy = Plan.ConsumptionStrategy.PER_SEAT

            defaults = {
                "name": f"Financing Team {self.id}",
                "additional_seats": seats,
                "consumption_strategy": consumption_strategy,
            }
            team, created = PlanFinancingTeam.objects.get_or_create(financing=self, defaults=defaults)

            update_fields = []
            if not created:
                if team.additional_seats != seats:
                    team.additional_seats = seats
                    update_fields.append("additional_seats")
                if team.consumption_strategy != consumption_strategy:
                    team.consumption_strategy = consumption_strategy
                    update_fields.append("consumption_strategy")
                if team.name != defaults["name"]:
                    team.name = defaults["name"]
                    update_fields.append("name")
                if update_fields:
                    team.save(update_fields=update_fields)

            if self.user_id and self.user.email:
                owner_email = (self.user.email or "").strip().lower()
                seat, seat_created = PlanFinancingSeat.objects.get_or_create(
                    team=team,
                    user=self.user,
                    defaults={
                        "email": owner_email,
                        "is_active": True,
                    },
                )

                seat_update_fields = []
                if not seat_created:
                    if owner_email and seat.email != owner_email:
                        seat.email = owner_email
                        seat_update_fields.append("email")
                    if seat.is_active is False:
                        seat.is_active = True
                        seat_update_fields.append("is_active")
                    if seat_update_fields:
                        seat.save(update_fields=seat_update_fields)

        else:
            PlanFinancingTeam.objects.filter(financing=self).delete()

    def save(self, *args, **kwargs) -> None:
        self.full_clean()
        on_create = self.pk is None
        old_instance = None if on_create else PlanFinancing.objects.get(pk=self.pk)
        old_status = None if on_create else old_instance.status
        kwargs = self._stamp_last_status_change_at(old_status, **kwargs)

        super().save(*args, **kwargs)

        self._sync_team()

        revoke_statuses = [
            self.Status.DEPRECATED,
            self.Status.PAYMENT_ISSUE,
            self.Status.ERROR,
            self.Status.EXPIRED,
        ]

        from .actions import is_plan_financing_paid

        is_paid = is_plan_financing_paid(self)

        # planfinancing_created signal is now handled by m2m_changed receivers
        # in breathecode.notify.receivers to ensure plans and invoices are present
        if on_create and is_paid:
            signals.grant_plan_permissions.send_robust(instance=self, sender=self.__class__)

        if old_instance and old_instance.status != self.status:
            signals.sync_cohort_user_finantial_status.send_robust(instance=self, sender=self.__class__)

            if self.status == self.Status.ACTIVE and is_paid:
                signals.grant_plan_permissions.send_robust(instance=self, sender=self.__class__)

            if self.status == self.Status.CANCELLED:
                # Revoke (and LATE) when the billing tick runs after next_payment_at.
                # If that moment already passed, revoke immediately.
                # CohortUser LATE is gated inside sync_cohort_user_finantial_status_from_plan_financing.
                cutoff = self.next_payment_at
                if not cutoff or cutoff <= timezone.now():
                    signals.revoke_plan_permissions.send_robust(instance=self, sender=self.__class__)

            elif self.status in revoke_statuses:
                signals.revoke_plan_permissions.send_robust(instance=self, sender=self.__class__)

            if self.status in (
                self.Status.EXPIRED,
                self.Status.DEPRECATED,
                self.Status.PAYMENT_ISSUE,
                self.Status.ERROR,
            ):
                # Deprovision external services (e.g. GitHub Copilot) on payment failure, not only when expired.
                service_ids: set[int] = set()
                for plan in self.plans.all():
                    for plan_service_item in PlanServiceItem.objects.select_related("service_item__service").filter(
                        plan=plan
                    ):
                        service = plan_service_item.service_item.service
                        if service.id in service_ids:
                            continue
                        service_ids.add(service.id)
                        signals.deprovision_service.send_robust(
                            sender=Service,
                            instance=service,
                            user_id=self.user.id,
                            context={
                                "academy_id": getattr(self, "academy_id", None),
                                "plan_financing_id": self.id,
                            },
                        )


class PlanFinancingTeam(models.Model):
    """Team entity per plan financing."""

    if TYPE_CHECKING:
        objects: TypedManager["PlanFinancingTeam"]

    class ConsumptionStrategy(models.TextChoices):
        PER_TEAM = "PER_TEAM", "Per team"
        PER_SEAT = "PER_SEAT", "Per seat"

    financing = models.OneToOneField(
        PlanFinancing, on_delete=models.CASCADE, related_name="team", help_text="Plan financing"
    )
    name = models.CharField(max_length=80, help_text="Team name")
    seats_log = models.JSONField(
        default=list, blank=True, help_text="Audit log of seat changes for this financing team"
    )
    additional_seats = models.PositiveIntegerField(
        default=0, help_text="Additional seats for this team excluding the owner seat"
    )
    consumption_strategy = models.CharField(
        max_length=8,
        help_text="Consumption strategy",
        choices=ConsumptionStrategy.choices,
        default=ConsumptionStrategy.PER_SEAT,
    )
    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True, editable=False)

    @property
    def seats_limit(self) -> int:
        return self.additional_seats + 1

    def __str__(self) -> str:
        return f"{self.financing_id}:{self.name}"


class PlanFinancingSeat(models.Model):
    """Seat assignment per plan financing."""

    if TYPE_CHECKING:
        objects: TypedManager["PlanFinancingSeat"]

    team = models.ForeignKey(
        PlanFinancingTeam,
        on_delete=models.CASCADE,
        help_text="Plan financing team",
        related_name="seats",
    )
    user = models.ForeignKey(
        User, on_delete=models.CASCADE, help_text="Assigned user", null=True, blank=True, default=None
    )
    email = models.CharField(max_length=150, help_text="Email of the member (normalized)", db_index=True, default="")
    is_active = models.BooleanField(default=True, help_text="if true, this user is able to access the plan financing")

    seat_log = models.JSONField(default=list, blank=True, help_text="Audit log of seat changes for this seat")

    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True, editable=False)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["team", "user"],
                name="uniq_plan_financing_seat_per_user",
                condition=Q(user__isnull=False),
            ),
            models.UniqueConstraint(fields=["team", "email"], name="uniq_plan_financing_seat_per_email"),
        ]

    def __str__(self) -> str:
        return f"{self.team_id}:{self.user_id}"

    def clean(self):
        if self.email:
            self.email = self.email.strip().lower()

        if not self.email:
            raise forms.ValidationError("Email is required for a plan financing seat")

        if self.user_id and getattr(self.user, "email", None):
            if (self.user.email or "").strip().lower() != self.email:
                raise forms.ValidationError("User email does not match seat email")

        return super().clean()

    def save(self, *args, **kwargs):
        self.full_clean()
        return super().save(*args, **kwargs)

    @property
    def billing_team(self) -> PlanFinancingTeam:
        return self.team


class CreditLedgerEntry(models.Model):
    """
    Generic ledger of credit movements for any billable entity (PlanFinancing, Subscription, or global).

    Each row is a signed monetary movement:
    - Positive amount (CREDIT_ADDED): money received that does not close a full installment
      (partial payment or overpayment surplus on an intermediate installment).
    - Negative amount (CREDIT_CONSUMED): credit spent when an installment/charge is closed.

    Overpayment on the last installment is rejected at the API level; no excess entry type is needed.

    Scope rules:
    - PLAN_FINANCING: credit applies only to the linked plan_financing.
    - SUBSCRIPTION: credit applies only to the linked subscription (reserved for future use).
    - GLOBAL: credit applies to any plan or subscription of the user (reserved for future use).

    The current credit balance for a given scope is always computed as SUM(amount) from all
    matching entries. There is no denormalised cache field — the ledger is the single source of truth.
    """

    if TYPE_CHECKING:
        objects: TypedManager["CreditLedgerEntry"]

    class EntryType(models.TextChoices):
        CREDIT_ADDED = "CREDIT_ADDED", "Credit Added"
        CREDIT_CONSUMED = "CREDIT_CONSUMED", "Credit Consumed"

    class Scope(models.TextChoices):
        PLAN_FINANCING = "PLAN_FINANCING", "Plan Financing"
        SUBSCRIPTION = "SUBSCRIPTION", "Subscription"
        GLOBAL = "GLOBAL", "Global"

    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name="credit_entries",
        help_text="User this credit movement belongs to",
    )
    scope = models.CharField(
        max_length=16,
        choices=Scope.choices,
        db_index=True,
        help_text="Scope that determines where this credit can be consumed",
    )
    plan_financing = models.ForeignKey(
        PlanFinancing,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        default=None,
        related_name="credit_entries",
        help_text="Plan financing this credit movement belongs to (when scope is PLAN_FINANCING)",
    )
    subscription = models.ForeignKey(
        "payments.Subscription",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        default=None,
        related_name="credit_entries",
        help_text="Subscription this credit movement belongs to (when scope is SUBSCRIPTION)",
    )
    amount = models.FloatField(
        help_text="Signed amount: positive when credit is added, negative when consumed",
    )
    entry_type = models.CharField(
        max_length=16,
        choices=EntryType.choices,
        db_index=True,
        help_text="Type of credit movement",
    )
    source_invoice = models.ForeignKey(
        Invoice,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        default=None,
        related_name="credit_entries",
        help_text="Invoice that originated this credit movement (manual deposits, automatic adjustments, etc.)",
    )
    notes = models.CharField(
        max_length=250,
        null=True,
        blank=True,
        default=None,
        help_text="Optional notes about this credit movement",
    )
    created_at = models.DateTimeField(auto_now_add=True, editable=False)

    def clean(self) -> None:
        if self.scope == self.Scope.PLAN_FINANCING and self.plan_financing_id is None:
            raise forms.ValidationError(
                translation("en", en="plan_financing is required when scope is PLAN_FINANCING")
            )
        if self.scope == self.Scope.SUBSCRIPTION and self.subscription_id is None:
            raise forms.ValidationError(
                translation("en", en="subscription is required when scope is SUBSCRIPTION")
            )

    def __str__(self) -> str:
        if self.scope == self.Scope.PLAN_FINANCING:
            target = f"PlanFinancing #{self.plan_financing_id}"
        elif self.scope == self.Scope.SUBSCRIPTION:
            target = f"Subscription #{self.subscription_id}"
        else:
            target = f"User #{self.user_id} (global)"
        return f"{self.entry_type} {self.amount:+.2f} → {target}"


# Backwards-compatible alias so existing imports keep working during the transition.


class Subscription(AbstractIOweYou):
    """Allows to create a subscription to a plan and services."""

    _lang = "en"

    if TYPE_CHECKING:
        objects: TypedManager["Subscription"]

    # last time the subscription was paid
    paid_at = models.DateTimeField(help_text="Last time the subscription was paid")
    currency = models.ForeignKey(Currency, on_delete=models.CASCADE, help_text="Currency", null=True, blank=True)

    is_refundable = models.BooleanField(default=True, help_text="Is it refundable?")

    # in this day the subscription needs being paid again
    next_payment_at = models.DateTimeField(help_text="Next payment date")

    next_charge_pull_applied = models.BooleanField(
        default=False,
        db_index=True,
        help_text=(
            "True once next_payment_at was pulled earlier due to a consumable that depends on a "
            "third-party billing (e.g. VPS); "
            "atomic update limits this to once per subscription even with parallel activations."
        ),
    )

    # in this moment the subscription will be expired
    valid_until = models.DateTimeField(
        default=None,
        null=True,
        blank=True,
        db_index=True,
        help_text="Valid until, after this date the subscription will be destroyed",
    )

    # this reminds the service items to change the stock scheduler on change
    # only for consuming single items without having a plan, when you buy consumable quantities
    service_items = models.ManyToManyField(
        ServiceItem,
        blank=True,
        through="SubscriptionServiceItem",
        through_fields=("subscription", "service_item"),
        help_text="Service items to be supplied",
    )

    # remember the chosen period to pay again
    pay_every = models.IntegerField(default=1, help_text="Pay every X units (e.g. 1, 2, 3, ...)")
    pay_every_unit = models.CharField(
        max_length=10, choices=PAY_EVERY_UNIT, default=MONTH, help_text="Pay every unit (e.g. DAY, WEEK, MONTH or YEAR)"
    )

    # flag to indicate this subscription has team management/billing team
    has_billing_team = models.BooleanField(
        default=False, db_index=True, help_text="If true, this subscription has a billing team"
    )

    def __str__(self) -> str:
        return f"{self.user.email} ({self.valid_until})"

    def clean(self) -> None:
        if self.seat_service_item and self.seat_service_item.service.type != Service.Type.SEAT:
            raise forms.ValidationError("Seat service item must be a seat service")

        if self.status == "FULLY_PAID":
            raise forms.ValidationError(
                translation(
                    self._lang,
                    en="Subscription cannot have fully paid as status",
                    es="La suscripción no puede tener pagado como estado",
                    slug="subscription-as-fully-paid",
                )
            )

        return super().clean()

    def save(self, *args, **kwargs) -> None:
        self.full_clean()
        on_create = self.pk is None
        old_instance = None if on_create else Subscription.objects.get(pk=self.pk)
        old_status = None if on_create else old_instance.status
        kwargs = self._stamp_last_status_change_at(old_status, **kwargs)

        super().save(*args, **kwargs)

        revoke_statuses = [
            self.Status.DEPRECATED,
            self.Status.PAYMENT_ISSUE,
            self.Status.ERROR,
            self.Status.EXPIRED,
        ]

        # Check if this is a paid subscription
        from .actions import is_subscription_paid

        is_paid = is_subscription_paid(self)

        # subscription_created signal is now handled by m2m_changed receivers
        # in breathecode.notify.receivers to ensure plans and invoices are present
        if on_create and is_paid:
            signals.grant_plan_permissions.send_robust(instance=self, sender=self.__class__)
        if old_instance and old_instance.status != self.status:
            if self.status == self.Status.ACTIVE and is_paid:
                signals.grant_plan_permissions.send_robust(instance=self, sender=self.__class__)
            if self.status == self.Status.CANCELLED:
                cutoff = self.next_payment_at
                if not cutoff or cutoff <= timezone.now():
                    signals.revoke_plan_permissions.send_robust(instance=self, sender=self.__class__)
            elif self.status in revoke_statuses:
                signals.revoke_plan_permissions.send_robust(instance=self, sender=self.__class__)
            if self.status in (
                self.Status.EXPIRED,
                self.Status.DEPRECATED,
                self.Status.PAYMENT_ISSUE,
                self.Status.ERROR,
            ):
                service_ids: set[int] = set()
                for service_item in self.service_items.select_related("service").all():
                    service = service_item.service
                    if service.id in service_ids:
                        continue
                    service_ids.add(service.id)
                    signals.deprovision_service.send_robust(
                        sender=Service,
                        instance=service,
                        user_id=self.user.id,
                        context={
                            "academy_id": getattr(self, "academy_id", None),
                            "subscription_id": self.id,
                        },
                    )
                for plan in self.plans.all():
                    for plan_service_item in PlanServiceItem.objects.select_related("service_item__service").filter(
                        plan=plan
                    ):
                        service = plan_service_item.service_item.service
                        if service.id in service_ids:
                            continue
                        service_ids.add(service.id)
                        signals.deprovision_service.send_robust(
                            sender=Service,
                            instance=service,
                            user_id=self.user.id,
                            context={
                                "academy_id": getattr(self, "academy_id", None),
                                "subscription_id": self.id,
                            },
                        )


class SubscriptionServiceItem(models.Model):
    if TYPE_CHECKING:
        objects: TypedManager["SubscriptionServiceItem"]
    subscription = models.ForeignKey(Subscription, on_delete=models.CASCADE, help_text="Subscription")
    service_item = models.ForeignKey(ServiceItem, on_delete=models.CASCADE, help_text="Service item")

    cohorts = models.ManyToManyField(Cohort, blank=True, help_text="Cohorts")
    mentorship_service_set = models.ForeignKey(
        MentorshipServiceSet, on_delete=models.CASCADE, blank=True, null=True, help_text="Mentorship service set"
    )

    def clean(self):
        if self.id and self.mentorship_service_set and self.cohorts.count():
            raise forms.ValidationError(
                translation(
                    self._lang,
                    en="You can not set cohorts and mentorship service set at the same time",
                    es="No puedes establecer cohortes y conjunto de servicios de mentoría al mismo tiempo",
                )
            )

    def save(self, *args, **kwargs):
        self.full_clean()

        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return str(self.service_item)


class SubscriptionBillingTeam(models.Model):
    """Team entity per subscription."""

    if TYPE_CHECKING:
        objects: TypedManager["SubscriptionBillingTeam"]

    class ConsumptionStrategy(models.TextChoices):
        PER_TEAM = "PER_TEAM", "Per team"
        PER_SEAT = "PER_SEAT", "Per seat"

    subscription = models.OneToOneField(Subscription, on_delete=models.CASCADE, help_text="Subscription")
    name = models.CharField(max_length=80, help_text="Team name")
    seats_log = models.JSONField(default=list, blank=True, help_text="Audit log of seat changes for this billing team")

    additional_seats = models.PositiveIntegerField(
        default=0, help_text="Additional seats for this team excluding the owner seat"
    )

    @property
    def seats_limit(self):
        return self.additional_seats + 1

    consumption_strategy = models.CharField(
        max_length=8,
        help_text="Consumption strategy",
        choices=ConsumptionStrategy.choices,
        default=ConsumptionStrategy.PER_SEAT,
    )

    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True, editable=False)

    def __str__(self) -> str:
        return f"{self.subscription_id}:{self.name}"

    def get_current_monthly_period_dates(self) -> tuple[datetime, datetime]:
        """
        Proxy to subscription's get_current_monthly_period_dates.

        Returns:
            (period_start, period_end) tuple for current month
        """
        return self.subscription.get_current_monthly_period_dates()

    def get_current_period_spend(self, service: "Service" = None) -> float:
        """
        Calculate actual spending in current monthly period from invoices for this team.

        Returns total amount from paid invoices for auto-recharge in the
        current monthly spending period, filtered by this team.

        Args:
            service: Optional Service to filter spending by specific service.

        Returns:
            Total spending for this team in current period
        """
        from django.db.models import Sum

        from breathecode.payments.models import Invoice

        period_start, period_end = self.get_current_monthly_period_dates()

        if not period_start:
            return 0.0

        # Query invoices for auto-recharge in this monthly period
        # Filter by team to only count this team's spending
        invoices = Invoice.objects.filter(
            user=self.subscription.user,
            status=Invoice.Status.FULFILLED,
            paid_at__gte=period_start,
            subscription_billing_team=self,  # Filter by this team
        )

        if period_end:
            invoices = invoices.filter(paid_at__lt=period_end)

        # Filter by service if provided
        if service:
            # When implemented, filter invoices by service
            # invoices = invoices.filter(service_item__service=service)
            pass

        total = invoices.aggregate(total=Sum("amount"))["total"]
        return float(total) if total else 0.0

    @property
    def auto_recharge_enabled(self) -> bool:
        """Proxy to subscription's auto_recharge_enabled."""
        return self.subscription.auto_recharge_enabled

    @property
    def recharge_threshold_amount(self):
        """Proxy to subscription's recharge_threshold_amount."""
        return self.subscription.recharge_threshold_amount

    @property
    def recharge_amount(self):
        """Proxy to subscription's recharge_amount."""
        return self.subscription.recharge_amount

    @property
    def max_period_spend(self):
        """Proxy to subscription's max_period_spend."""
        return self.subscription.max_period_spend

    def can_auto_recharge(self, amount: float, lang: str = "en") -> tuple[bool, str]:
        """
        Check if auto-recharge is allowed for the given amount.

        Args:
            amount: Amount to recharge in subscription currency
            lang: Language code for error messages (en, es)

        Returns:
            (allowed, reason) tuple
        """
        from capyc.core.i18n import translation

        if not self.auto_recharge_enabled:
            return False, translation(
                lang,
                en="Auto-recharge is disabled",
                es="La recarga automática está deshabilitada",
                slug="auto-recharge-disabled",
            )

        if not self.max_period_spend:
            return True, translation(
                lang,
                en="No spending limit",
                es="Sin límite de gasto",
                slug="no-spending-limit",
            )

        current_spend = self.get_current_period_spend()
        potential_spend = current_spend + amount

        if potential_spend > float(self.max_period_spend):
            available = float(self.max_period_spend) - current_spend
            if available <= 0:
                return False, translation(
                    lang,
                    en=f"Billing period limit reached ({current_spend}/{self.max_period_spend})",
                    es=f"Límite del período de facturación alcanzado ({current_spend}/{self.max_period_spend})",
                    slug="billing-period-limit-reached",
                )
            return False, translation(
                lang,
                en=f"Would exceed limit (available: {available})",
                es=f"Excedería el límite (disponible: {available})",
                slug="would-exceed-limit",
            )

        return True, translation(
            lang,
            en="OK",
            es="OK",
            slug="ok",
        )


class SubscriptionSeat(models.Model):
    """Seat assignment per subscription and service item (add-on).

    This model maps users to the number of seats consumed within a subscription
    for a given seat-bearing service item. Billing remains on the subscription owner;
    this is used to distribute access/consumables to members.
    """

    if TYPE_CHECKING:
        objects: TypedManager["SubscriptionSeat"]

    billing_team = models.ForeignKey(
        SubscriptionBillingTeam,
        on_delete=models.CASCADE,
        help_text="Subscription billing team",
        null=True,
        blank=True,
        default=None,
        related_name="seats",
    )
    user = models.ForeignKey(
        User, on_delete=models.CASCADE, help_text="Assigned user", null=True, blank=True, default=None
    )
    email = models.CharField(max_length=150, help_text="Email of the member (normalized)", db_index=True, default="")
    is_active = models.BooleanField(default=True, help_text="if true, this user is able to access the subscription")

    seat_log = models.JSONField(default=list, blank=True, help_text="Audit log of seat changes for this seat")

    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True, editable=False)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["billing_team", "user"],
                name="uniq_subscription_seat_per_user",
                condition=Q(user__isnull=False),
            ),
            models.UniqueConstraint(fields=["billing_team", "email"], name="uniq_subscription_seat_per_email"),
        ]

    def __str__(self) -> str:
        return f"{self.billing_team_id}:{self.user_id}"

    def clean(self):
        # normalize email
        if self.email:
            self.email = self.email.strip().lower()

        # email is mandatory
        if not self.email:
            raise forms.ValidationError("Email is required for a subscription seat")

        # if user is provided, ensure it matches the email
        if self.user_id and getattr(self.user, "email", None):
            if (self.user.email or "").strip().lower() != self.email:
                raise forms.ValidationError("User email does not match seat email")

        return super().clean()

    def save(self, *args, **kwargs):
        self.full_clean()
        return super().save(*args, **kwargs)


# SubscriptionSeatInvite has been removed; pending seats are managed via SubscriptionSeat with user=None and email set


class Consumable(AbstractServiceItem):
    """This model is used to represent the units of a service that can be consumed."""

    if TYPE_CHECKING:
        objects: TypedManager["Consumable"]

    service_item = models.ForeignKey(
        ServiceItem,
        on_delete=models.CASCADE,
        help_text="Service item, we remind the service item to know how many units was issued",
    )

    # if null, this is valid until resources are exhausted
    user = models.ForeignKey(User, on_delete=models.CASCADE, help_text="Customer", null=True, blank=True, default=None)
    # to be able to get consumables and consume them by billing team
    subscription_billing_team = models.ForeignKey(
        SubscriptionBillingTeam,
        on_delete=models.CASCADE,
        help_text="Subscription billing team",
        null=True,
        blank=True,
        default=None,
    )
    subscription = models.ForeignKey(
        Subscription,
        on_delete=models.CASCADE,
        default=None,
        blank=True,
        null=True,
        help_text="Subscription that generated this consumable",
    )
    plan_financing = models.ForeignKey(
        PlanFinancing,
        on_delete=models.CASCADE,
        default=None,
        blank=True,
        null=True,
        help_text="PlanFinancing that generated this consumable",
    )

    # link to team membership (optional)
    subscription_seat = models.ForeignKey(
        SubscriptionSeat,
        on_delete=models.SET_NULL,
        null=True,
        default=None,
        blank=True,
        help_text="Subscription seat associated to this consumable (if any)",
        db_index=True,
    )
    plan_financing_team = models.ForeignKey(
        PlanFinancingTeam,
        on_delete=models.CASCADE,
        help_text="Plan financing team associated to this consumable (if any)",
        null=True,
        blank=True,
        default=None,
    )
    plan_financing_seat = models.ForeignKey(
        PlanFinancingSeat,
        on_delete=models.SET_NULL,
        null=True,
        default=None,
        blank=True,
        help_text="Plan financing seat associated to this consumable (if any)",
        db_index=True,
    )

    # this could be used for the queries on the consumer, to recognize which resource is belong the consumable
    cohort_set = models.ForeignKey(
        CohortSet,
        on_delete=models.CASCADE,
        default=None,
        blank=True,
        null=True,
        help_text="Cohort set which the consumable belongs to",
    )
    event_type_set = models.ForeignKey(
        EventTypeSet,
        on_delete=models.CASCADE,
        default=None,
        blank=True,
        null=True,
        help_text="Event type set which the consumable belongs to",
    )
    mentorship_service_set = models.ForeignKey(
        MentorshipServiceSet,
        on_delete=models.CASCADE,
        default=None,
        blank=True,
        null=True,
        help_text="Mentorship service set which the consumable belongs to",
    )

    standalone_invoice = models.ForeignKey(
        "Invoice",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        default=None,
        related_name="standalone_consumables",
        help_text="Invoice that generated this consumable when it was bought or granted standalone (e.g. user consumable checkout or staff grant). Null for consumables created from subscription or plan renewal.",
    )

    valid_until = models.DateTimeField(
        null=True,
        blank=True,
        default=None,
        help_text="Valid until, this is null if the consumable is valid until resources are exhausted",
    )

    @classmethod
    def list(
        cls,
        *,
        user: User | str | int,
        lang: str = "en",
        service: Optional[Service | str | int] = None,
        service_type: Optional[str] = None,
        permission: Optional[Permission | str | int] = None,
        subscription_billing_team: Optional["SubscriptionBillingTeam" | int] = None,
        subscription_seat: Optional["SubscriptionSeat" | int] = None,
        plan_financing_team: Optional["PlanFinancingTeam" | int] = None,
        plan_financing_seat: Optional["PlanFinancingSeat" | int] = None,
        extra: Optional[dict] = None,
        include_zero_balance: bool = False,
    ) -> QuerySet["Consumable"]:
        if extra is None:
            extra = {}

        args = []
        param = {}
        utc_now = timezone.now()

        # User
        if isinstance(user, str) and not user.isdigit():
            raise ValidationException(
                translation(
                    lang,
                    en="Client user id must be an integer",
                    es="El id del cliente debe ser un entero",
                    slug="client-user-id-must-be-an-integer",
                )
            )

        if isinstance(user, str):
            args.append(
                Q(user__id=int(user))
                | Q(subscription_seat__user__id=int(user), subscription_seat__is_active=True)
                | Q(plan_financing_seat__user__id=int(user), plan_financing_seat__is_active=True)
                | Q(
                    user__isnull=True,
                    subscription_billing_team__seats__user__id=int(user),
                    subscription_billing_team__seats__is_active=True,
                    subscription_billing_team__consumption_strategy=SubscriptionBillingTeam.ConsumptionStrategy.PER_TEAM,
                )
                | Q(
                    user__isnull=True,
                    plan_financing_team__seats__user__id=int(user),
                    plan_financing_team__seats__is_active=True,
                    plan_financing_team__consumption_strategy=PlanFinancingTeam.ConsumptionStrategy.PER_TEAM,
                )
            )

        elif isinstance(user, int):
            args.append(
                Q(user__id=user)
                | Q(subscription_seat__user__id=user, subscription_seat__is_active=True)
                | Q(plan_financing_seat__user__id=user, plan_financing_seat__is_active=True)
                | Q(
                    user__isnull=True,
                    subscription_billing_team__seats__user__id=user,
                    subscription_billing_team__seats__is_active=True,
                    subscription_billing_team__consumption_strategy=SubscriptionBillingTeam.ConsumptionStrategy.PER_TEAM,
                )
                | Q(
                    user__isnull=True,
                    plan_financing_team__seats__user__id=user,
                    plan_financing_team__seats__is_active=True,
                    plan_financing_team__consumption_strategy=PlanFinancingTeam.ConsumptionStrategy.PER_TEAM,
                )
            )

        elif isinstance(user, User):
            args.append(
                Q(user=user)
                | Q(subscription_seat__user=user, subscription_seat__is_active=True)
                | Q(plan_financing_seat__user=user, plan_financing_seat__is_active=True)
                | Q(
                    user__isnull=True,
                    subscription_billing_team__seats__user=user,
                    subscription_billing_team__seats__is_active=True,
                    subscription_billing_team__consumption_strategy=SubscriptionBillingTeam.ConsumptionStrategy.PER_TEAM,
                )
                | Q(
                    user__isnull=True,
                    plan_financing_team__seats__user=user,
                    plan_financing_team__seats__is_active=True,
                    plan_financing_team__consumption_strategy=PlanFinancingTeam.ConsumptionStrategy.PER_TEAM,
                )
            )

        # Service
        if service and isinstance(service, str) and not service.isdigit():
            if "_" in service:
                param["service_item__service__consumer"] = service.upper()
            else:
                param["service_item__service__slug"] = service

        elif service and isinstance(service, str) and service.isdigit():
            param["service_item__service__id"] = int(service)

        elif service and isinstance(service, int):
            param["service_item__service__id"] = service

        elif isinstance(service, Service):
            param["service_item__service"] = service

        if service_type and isinstance(service_type, str):
            param["service_item__service__type"] = service_type.upper()

        # Permission
        if permission and isinstance(permission, str) and not permission.isdigit():
            param["service_item__service__groups__permissions__codename"] = permission

        elif permission and isinstance(permission, str) and permission.isdigit():
            param["service_item__service__groups__permissions__id"] = int(permission)

        elif permission and isinstance(permission, int):
            param["service_item__service__groups__permissions__id"] = permission

        elif isinstance(permission, Permission):
            param["service_item__service__groups__permissions"] = permission

        # Subscription Billing Team
        if subscription_billing_team and isinstance(subscription_billing_team, int):
            param["subscription_billing_team__id"] = subscription_billing_team
        elif subscription_billing_team:
            param["subscription_billing_team"] = subscription_billing_team

        # Subscription Seat
        if subscription_seat and isinstance(subscription_seat, int):
            param["subscription_seat__id"] = subscription_seat
        elif subscription_seat:
            param["subscription_seat"] = subscription_seat

        if plan_financing_team and isinstance(plan_financing_team, int):
            param["plan_financing_team__id"] = plan_financing_team
        elif plan_financing_team:
            param["plan_financing_team"] = plan_financing_team

        if plan_financing_seat and isinstance(plan_financing_seat, int):
            param["plan_financing_seat__id"] = plan_financing_seat
        elif plan_financing_seat:
            param["plan_financing_seat"] = plan_financing_seat

        invalid_statuses = [
            Subscription.Status.EXPIRED,
            Subscription.Status.DEPRECATED,
            Subscription.Status.PAYMENT_ISSUE,
            Subscription.Status.ERROR,
        ]

        queryset = cls.objects.filter(*args, Q(valid_until__gte=utc_now) | Q(valid_until=None), **{**param, **extra})

        if not include_zero_balance:
            queryset = queryset.exclude(how_many=0)

        return queryset.exclude(
            Q(subscription__status__in=invalid_statuses) | Q(plan_financing__status__in=invalid_statuses)
        ).order_by("id")

    @classmethod
    @sync_to_async
    def alist(
        cls,
        *,
        user: User | str | int,
        lang: str = "en",
        service: Optional[Service | str | int] = None,
        service_type: Optional[str] = None,
        permission: Optional[Permission | str | int] = None,
        subscription_billing_team: Optional["SubscriptionBillingTeam" | int] = None,
        subscription_seat: Optional["SubscriptionSeat" | int] = None,
        extra: dict = None,
        include_zero_balance: bool = False,
    ) -> QuerySet["Consumable"]:

        return cls.list(
            user=user,
            lang=lang,
            service=service,
            service_type=service_type,
            permission=permission,
            subscription_billing_team=subscription_billing_team,
            subscription_seat=subscription_seat,
            extra=extra,
            include_zero_balance=include_zero_balance,
        )

    @classmethod
    def get(
        cls,
        *,
        user: User | str | int,
        lang: str = "en",
        service: Optional[Service | str | int] = None,
        service_type: Optional[str] = None,
        permission: Optional[Permission | str | int] = None,
        subscription_billing_team: Optional["SubscriptionBillingTeam" | int] = None,
        subscription_seat: Optional["SubscriptionSeat" | int] = None,
        extra: Optional[dict] = None,
    ) -> Consumable | None:

        if extra is None:
            extra = {}

        return cls.list(
            user=user,
            lang=lang,
            service=service,
            service_type=service_type,
            permission=permission,
            subscription_billing_team=subscription_billing_team,
            subscription_seat=subscription_seat,
            extra=extra,
        ).first()

    @classmethod
    @sync_to_async
    def aget(
        cls,
        *,
        user: User | str | int,
        lang: str = "en",
        service: Optional[Service | str | int] = None,
        service_type: Optional[str] = None,
        permission: Optional[Permission | str | int] = None,
        subscription_billing_team: Optional["SubscriptionBillingTeam" | int] = None,
        subscription_seat: Optional["SubscriptionSeat" | int] = None,
        extra: Optional[dict] = None,
    ) -> Consumable | None:
        return cls.get(
            user=user,
            lang=lang,
            service=service,
            service_type=service_type,
            permission=permission,
            subscription_billing_team=subscription_billing_team,
            subscription_seat=subscription_seat,
            extra=extra,
        )

    def clean(self) -> None:
        resources = [self.event_type_set, self.mentorship_service_set, self.cohort_set]
        parent_entities = [self.subscription, self.plan_financing]
        # support user-owned and team-owned consumables
        owners = [self.user, self.subscription_billing_team, self.plan_financing_team]
        # derive settings lang safely even if user is None (team-owned)
        if self.user_id:
            settings = get_user_settings(self.user.id)
        elif self.subscription_id and getattr(self.subscription, "user_id", None):
            settings = get_user_settings(self.subscription.user.id)
        else:

            class _Settings:
                lang = "en"

            settings = _Settings()

        how_many_resources_are_set = len([r for r in resources if r])
        how_many_parent_entities_are_set = len([p for p in parent_entities if p])
        how_many_owners_are_set = len([o for o in owners if o])

        if how_many_owners_are_set == 0:
            raise forms.ValidationError(
                translation(
                    settings.lang,
                    en="A consumable must be associated with one owner (user, subscription billing team or plan financing team)",
                    es="Un consumible debe estar asociado con un propietario (usuario, equipo de facturación de suscripción o equipo de plan financiado)",
                )
            )

        if how_many_resources_are_set > 1:
            raise forms.ValidationError(
                translation(
                    settings.lang,
                    en="A consumable can only be associated with one resource",
                    es="Un consumible solo se puede asociar con un recurso",
                )
            )

        if how_many_parent_entities_are_set > 1:
            raise forms.ValidationError(
                translation(
                    settings.lang,
                    en="A consumable can only be associated with one parent entity (subscription or plan_financing)",
                    es="Un consumible solo se puede asociar con una entidad padre (suscripción o plan de financiamiento)",
                )
            )

        if self.service_item is None:
            raise forms.ValidationError(
                translation(
                    settings.lang,
                    en="A consumable must be associated with a service item",
                    es="Un consumible debe estar asociado con un artículo de un servicio",
                )
            )

        if self.how_many < 0 and self.service_item.how_many >= 0:
            self.how_many = 0

        # Align subscription_billing_team with seat if present
        if self.subscription_seat:
            seat_team = self.subscription_seat.billing_team
            if self.subscription_billing_team is None:
                # default to the seat billing team
                self.subscription_billing_team = seat_team
            elif self.subscription_billing_team_id != seat_team.id:
                raise forms.ValidationError(
                    translation(
                        settings.lang,
                        en="Subscription billing team does not match seat billing team",
                        es="El equipo de facturación de la suscripción no coincide con el equipo del asiento",
                    )
                )

        # Team checks using subscription seat / billing team
        if (self.subscription_seat) and self.service_item.is_team_allowed:
            # ensure user matches seat user when seat is present
            if (
                self.subscription_seat
                and self.subscription_seat.user_id
                and self.subscription_seat.user_id != self.user_id
            ):
                raise forms.ValidationError(
                    translation(
                        settings.lang,
                        en="Subscription seat does not match consumable user",
                        es="El asiento de la suscripción no coincide con el usuario del consumible",
                    )
                )

        return super().clean()

    def save(self, *args, **kwargs):
        self.full_clean()

        created = not self.id

        if created and self.how_many != 0:
            signals.grant_service_permissions.send_robust(instance=self, sender=self.__class__)

        super().save(*args, **kwargs)

    def __str__(self):
        # Be robust: user can be None (team-owned consumable) and relations may be missing in edge cases
        if self.user_id and getattr(self.user, "email", None):
            owner = self.user.email
        elif self.subscription_billing_team_id:
            owner = f"Team {self.subscription_billing_team_id}"
        else:
            owner = "Unassigned"

        service_slug = getattr(getattr(self.service_item, "service", None), "slug", None)
        if not service_slug:
            service_slug = f"service_item:{self.service_item_id or 'unknown'}"

        return f"{owner}: {service_slug} ({self.how_many})"


class ConsumptionSession(models.Model):
    class Status(models.TextChoices):
        PENDING = "PENDING", "Pending"
        DONE = "DONE", "Done"
        CANCELLED = "CANCELLED", "Cancelled"

    if TYPE_CHECKING:
        objects: TypedManager["ConsumptionSession"]

    operation_code = models.SlugField(
        default="default", help_text="Code that identifies the operation, it could be repeated"
    )
    consumable = models.ForeignKey(Consumable, on_delete=models.CASCADE, help_text="Consumable")
    user = models.ForeignKey("auth.User", on_delete=models.CASCADE, help_text="Customer")
    eta = models.DateTimeField(help_text="Estimated time of arrival")
    duration = models.DurationField(blank=False, default=timedelta, help_text="Duration of the session")
    how_many = models.FloatField(default=0, help_text="How many units of this service can be used")
    status = models.CharField(max_length=12, choices=Status, default=Status.PENDING, help_text="Status of the session")
    was_discounted = models.BooleanField(default=False, help_text="Was it discounted")

    request = models.JSONField(
        default=dict,
        blank=True,
        help_text="Request parameters, it's used to remind and recover and consumption session",
    )

    # this should be used to get
    path = models.CharField(max_length=200, blank=True, help_text="Path of the request")
    related_id = models.IntegerField(default=None, blank=True, null=True, help_text="Related id")
    related_slug = models.CharField(
        max_length=200,
        default=None,
        blank=True,
        null=True,
        help_text="Related slug, it's human-readable identifier, it must be unique and it can only contain "
        "letters, numbers and hyphens",
    )

    def clean(self):
        self.request = self.sort_dict(self.request or {})

    def save(self, *args, **kwargs):
        self.full_clean()

        super().save(*args, **kwargs)

    @classmethod
    def sort_dict(cls, d):
        if isinstance(d, dict):
            return {k: cls.sort_dict(v) for k, v in sorted(d.items())}

        elif isinstance(d, list):
            return [cls.sort_dict(x) for x in d]

        return d

    @classmethod
    def build_session(
        cls,
        request: WSGIRequest,
        consumable: Consumable,
        delta: timedelta,
        user: Optional[User] = None,
        operation_code: Optional[str] = None,
        force_create: bool = False,
    ) -> "ConsumptionSession":
        assert request, "You must provide a request"
        assert consumable, "You must provide a consumable"
        assert delta, "You must provide a delta"

        if operation_code is None:
            operation_code = "default"

        utc_now = timezone.now()

        resource = (
            consumable.mentorship_service_set
            or consumable.event_type_set
            or consumable.cohort_set
            or consumable.service_item.service
        )
        id = resource.id if resource else 0
        slug = resource.slug if resource else ""

        path = resource.__class__._meta.app_label + "." + resource.__class__.__name__ if resource else ""
        user = user or request.user

        if hasattr(request, "parser_context"):
            args = request.parser_context["args"]
            kwargs = request.parser_context["kwargs"]
        else:
            args = request.resolver_match.args
            kwargs = request.resolver_match.kwargs

        data = {
            "args": args,
            "kwargs": kwargs,
            "headers": {"academy": request.META.get("HTTP_ACADEMY")},
            "user": user.id,
        }

        # assert path, 'You must provide a path'
        assert delta, "You must provide a delta"

        session = None
        if force_create is False:
            session = (
                cls.objects.filter(
                    eta__gte=utc_now,
                    request=data,
                    path=path,
                    duration=delta,
                    related_id=id,
                    related_slug=slug,
                    operation_code=operation_code,
                    user=user,
                )
                .exclude(eta__lte=utc_now)
                .first()
            )

        if session:
            return session

        return cls.objects.create(
            request=data,
            consumable=consumable,
            eta=utc_now + delta,
            path=path,
            duration=delta,
            related_id=id,
            related_slug=slug,
            operation_code=operation_code,
            user=user,
        )

    @classmethod
    @sync_to_async
    def abuild_session(
        cls,
        request: WSGIRequest,
        consumable: Consumable,
        delta: timedelta,
        user: Optional[User] = None,
        operation_code: Optional[str] = None,
    ) -> "ConsumptionSession":
        return cls.build_session(request, consumable, delta, user, operation_code)

    @classmethod
    def get_session(cls, request: WSGIRequest) -> "ConsumptionSession":
        if not request.user.id:
            return None

        utc_now = timezone.now()
        if hasattr(request, "parser_context"):
            args = request.parser_context["args"]
            kwargs = request.parser_context["kwargs"]
        else:
            args = request.resolver_match.args
            kwargs = request.resolver_match.kwargs

        data = {
            "args": list(args),
            "kwargs": kwargs,
            "headers": {"academy": request.META.get("HTTP_ACADEMY")},
            "user": request.user.id,
        }

        data = cls.sort_dict(data)
        return cls.objects.filter(eta__gte=utc_now, request=data, user=request.user).first()

    @classmethod
    @sync_to_async
    def aget_session(cls, request: WSGIRequest) -> "ConsumptionSession":
        return cls.get_session(request)

    def will_consume(self, how_many: float = 1.0) -> None:
        # avoid dependency circle
        from breathecode.payments.tasks import end_the_consumption_session

        self.how_many = how_many
        self.save()

        end_the_consumption_session.apply_async(args=(self.id, how_many), eta=self.eta)

    @sync_to_async
    def awill_consume(self, how_many: float = 1.0) -> None:
        return self.will_consume(how_many)


class PlanServiceItem(models.Model):
    """M2M between plan and ServiceItem."""

    if TYPE_CHECKING:
        objects: TypedManager["PlanServiceItem"]

    _lang = "en"

    plan = models.ForeignKey(Plan, on_delete=models.CASCADE, help_text="Plan")
    service_item = models.ForeignKey(ServiceItem, on_delete=models.CASCADE, help_text="Service item")


class PlanServiceItemHandler(models.Model):
    """M2M between plan and ServiceItem."""

    if TYPE_CHECKING:
        objects: TypedManager["PlanServiceItemHandler"]

    handler = models.ForeignKey(PlanServiceItem, on_delete=models.CASCADE, help_text="Plan service item")

    # resources associated to this service item, one is required
    subscription = models.ForeignKey(
        Subscription, on_delete=models.CASCADE, null=True, blank=True, default=None, help_text="Subscription"
    )
    plan_financing = models.ForeignKey(
        PlanFinancing, on_delete=models.CASCADE, null=True, blank=True, default=None, help_text="Plan financing"
    )

    def clean(self) -> None:
        resources = [self.subscription, self.plan_financing]
        how_many_resources_are_set = len([r for r in resources if r is not None])

        if how_many_resources_are_set == 0:
            raise forms.ValidationError("A PlanServiceItem must be associated with one resource")

        if how_many_resources_are_set != 1:
            raise forms.ValidationError("A PlanServiceItem can only be associated with one resource")

        return super().clean()

    def save(self, *args, **kwargs):
        self.full_clean()

        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return str(self.subscription or self.plan_financing or "Unset")


class ServiceStockScheduler(models.Model):
    """This model is used to represent the units of a service that can be consumed."""

    if TYPE_CHECKING:
        objects: TypedManager["ServiceStockScheduler"]

    # all this section are M2M service items, in the first case we have a query with subscription and service
    # item for schedule the renovations
    subscription_handler = models.ForeignKey(
        SubscriptionServiceItem,
        on_delete=models.CASCADE,
        default=None,
        blank=True,
        null=True,
        help_text="Subscription service item",
    )
    # if the scheduler is for a seat, we need to know which seat it is
    subscription_seat = models.ForeignKey(
        SubscriptionSeat,
        on_delete=models.CASCADE,
        default=None,
        blank=True,
        null=True,
        help_text="Subscription seat",
    )
    # it adds support to PER_TEAM consumables
    subscription_billing_team = models.ForeignKey(
        SubscriptionBillingTeam,
        on_delete=models.CASCADE,
        default=None,
        blank=True,
        null=True,
        help_text="Subscription billing team",
    )
    plan_financing_team = models.ForeignKey(
        PlanFinancingTeam,
        on_delete=models.CASCADE,
        default=None,
        blank=True,
        null=True,
        help_text="Plan financing team",
    )
    plan_financing_seat = models.ForeignKey(
        PlanFinancingSeat,
        on_delete=models.CASCADE,
        default=None,
        blank=True,
        null=True,
        help_text="Plan financing seat",
    )

    plan_handler = models.ForeignKey(
        PlanServiceItemHandler,
        on_delete=models.CASCADE,
        default=None,
        blank=True,
        null=True,
        help_text="Plan service item handler",
    )

    # this reminds which scheduler generated the consumable
    consumables = models.ManyToManyField(Consumable, blank=True, help_text="Consumables")
    valid_until = models.DateTimeField(
        null=True, blank=True, default=None, help_text="Valid until, after this date the consumables will be renewed"
    )

    def clean(self) -> None:
        resources = [self.subscription_handler, self.plan_handler]
        how_many_resources_are_set = len([r for r in resources if r is not None])

        if how_many_resources_are_set == 0:
            raise forms.ValidationError("A ServiceStockScheduler must be associated with one resource")

        if how_many_resources_are_set != 1:
            raise forms.ValidationError("A ServiceStockScheduler can only be associated with one resource")

        if self.subscription_seat and self.subscription_billing_team:
            raise forms.ValidationError("A ServiceStockScheduler can only be associated with a seat or a billing team")

        if self.plan_financing_seat and self.plan_financing_team:
            raise forms.ValidationError("A ServiceStockScheduler can only be associated with a seat or a team")

        if self.subscription_seat and self.plan_financing_seat:
            raise forms.ValidationError("A ServiceStockScheduler cannot mix subscription and plan financing seats")

        if self.subscription_billing_team and self.plan_financing_team:
            raise forms.ValidationError("A ServiceStockScheduler cannot mix subscription and plan financing teams")

        return super().clean()

    def save(self, *args, **kwargs):
        self.full_clean()

        super().save(*args, **kwargs)

    def __str__(self) -> str:
        if self.subscription_handler and self.subscription_handler.subscription:
            return f"{self.subscription_handler.subscription.user.email} - {self.subscription_handler.service_item}"

        if self.plan_handler and self.plan_handler.subscription:
            return f"{self.plan_handler.subscription.user.email} - {self.plan_handler.handler.service_item}"

        if self.plan_handler and self.plan_handler.plan_financing:
            return f"{self.plan_handler.plan_financing.user.email} - {self.plan_handler.handler.service_item}"

        return "Unset"


class PaymentContact(models.Model):
    """
    Represents a link between a User and their Stripe Customer ID, potentially
    scoped to a specific Academy.

    This model stores the Stripe Customer ID (`stripe_id`) associated with a
    user. If an `academy` is specified, it implies that the Stripe customer
    record is managed under that academy's Stripe account. If `academy` is
    null, it typically means the customer is managed under a default or
    central Stripe account.
    """

    if TYPE_CHECKING:
        objects: TypedManager["PaymentContact"]

    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name="payment_contacts",
        help_text="The Django User associated with this Stripe contact.",
    )
    stripe_id = models.CharField(
        max_length=255,  # Stripe IDs can be up to 255 chars, e.g., cus_xxxxxxxxxxxxxx
        help_text="The Stripe Customer ID (e.g., cus_xxxxxxxxxxxxxx). This links the user to their record in Stripe.",
    )
    academy = models.ForeignKey(
        Academy,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        default=None,
        help_text=(
            "The Academy associated with this Stripe contact. If null, the contact is typically "
            "managed under a default/central Stripe account. This determines which Stripe account "
            "the customer belongs to."
        ),
    )

    def __str__(self) -> str:
        academy_name = self.academy.name if self.academy else "Default Stripe Account"
        return f"User: {self.user.email}, Stripe ID: {self.stripe_id}, Academy: {academy_name}"


GOOD = "GOOD"
BAD = "BAD"
FRAUD = "FRAUD"
UNKNOWN = "UNKNOWN"
REPUTATION_STATUS = [
    (GOOD, "Good"),
    (BAD, "BAD"),
    (FRAUD, "Fraud"),
    (UNKNOWN, "Unknown"),
]


class FinancialReputation(models.Model):
    """
    Store the reputation of a user.

    If the user has a bad reputation, the user will not be able to buy services.
    """

    if TYPE_CHECKING:
        objects: TypedManager["FinancialReputation"]

    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name="reputation", help_text="Customer")

    in_4geeks = models.CharField(max_length=17, choices=REPUTATION_STATUS, default=GOOD, help_text="4Geeks reputation")
    in_stripe = models.CharField(max_length=17, choices=REPUTATION_STATUS, default=GOOD, help_text="Stripe reputation")

    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True, editable=False)

    def get_reputation(self):
        """Get the worst reputation available made by an user."""

        if self.in_4geeks == FRAUD or self.in_stripe == FRAUD:
            return FRAUD

        if self.in_4geeks == BAD or self.in_stripe == BAD:
            return BAD

        if self.in_4geeks == GOOD or self.in_stripe == GOOD:
            return GOOD

        return UNKNOWN

    def __str__(self) -> str:
        return f"{self.user.email} -> {self.get_reputation()}"


class AcademyPaymentSettings(models.Model):
    """
    Store payment settings for an academy.
    """

    if TYPE_CHECKING:
        objects: TypedManager["AcademyPaymentSettings"]

    academy = models.OneToOneField(
        Academy, on_delete=models.CASCADE, related_name="payment_settings", help_text="Academy"
    )
    stripe_api_key = models.CharField(max_length=255, blank=True, help_text="API key for the POS vendor")
    stripe_webhook_secret = models.CharField(max_length=255, blank=True, help_text="Webhook secret for Stripe")
    stripe_publishable_key = models.CharField(max_length=255, blank=True, help_text="Publishable key for Stripe")
    coinbase_api_key = models.CharField(
        max_length=255, blank=True, null=True, help_text="API key for Coinbase Commerce"
    )
    coinbase_webhook_secret = models.CharField(
        max_length=255, blank=True, null=True, help_text="Webhook secret for Coinbase Commerce"
    )

    early_renewal_window_days = models.PositiveIntegerField(
        default=2,
        validators=[MaxValueValidator(14)],
        help_text="Days before expiration when early renewal is allowed, 0 means it is not allowed",
    )

    feature_flags = models.JSONField(
        default=dict,
        blank=True,
        help_text="Feature flags and configuration settings for academy-specific features",
    )

    internal_billing = models.JSONField(
        default=dict,
        blank=True,
        help_text=(
            "Internal billing settings between 4Geeks and this academy (not student checkout). "
            'Shape: {"active_users_billing": {"enabled": true, "price_per_user": 10.0, '
            '"currency": "USD", "exclude_cohort_slug_patterns": [".*land-a-job-in-tech.*", ".*pt-general.*"]}}. '
            "`enabled` toggles daily billing; `price_per_user` is the unit price; month charge = peak daily "
            "unique users × that price (from the peak day's snapshot); `exclude_cohort_slug_patterns` are "
            "regexes against cohort.slug."
        ),
    )

    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True, editable=False)

    def __str__(self) -> str:
        return f"Payment settings for {self.academy.name}"


ACTIVE_USERS_BILL_DUE = "DUE"
ACTIVE_USERS_BILL_DISPUTED = "DISPUTED"
ACTIVE_USERS_BILL_PAID = "PAID"
ACTIVE_USERS_BILL_IGNORED = "IGNORED"
ACTIVE_USERS_BILL_PENDING = "PENDING"
ACTIVE_USERS_BILL_ERROR = "ERROR"
ACTIVE_USERS_BILL_STATUS = (
    (ACTIVE_USERS_BILL_DUE, "Due"),
    (ACTIVE_USERS_BILL_DISPUTED, "Disputed"),
    (ACTIVE_USERS_BILL_IGNORED, "Ignored"),
    (ACTIVE_USERS_BILL_PENDING, "Pending"),
    (ACTIVE_USERS_BILL_PAID, "Paid"),
    (ACTIVE_USERS_BILL_ERROR, "Error"),
)


class ActiveUsersBill(models.Model):
    """Daily snapshot of billable active students for an academy (4Geeks internal billing)."""

    if TYPE_CHECKING:
        objects: TypedManager["ActiveUsersBill"]

    academy = models.ForeignKey(Academy, on_delete=models.CASCADE, db_index=True, help_text="Academy")
    billing_date = models.DateField(db_index=True, help_text="Calendar day this snapshot represents")
    total_amount = models.DecimalField(
        max_digits=14,
        decimal_places=2,
        default=0,
        help_text="That day's unique_user_count × price_per_user (daily audit, not the month invoice alone)",
    )
    currency_code = models.CharField(max_length=3, default="USD")
    price_per_user = models.DecimalField(
        max_digits=14,
        decimal_places=2,
        default=0,
        help_text="Snapshot of active_users_billing.price_per_user at generation time",
    )
    status = models.CharField(
        max_length=20,
        choices=ACTIVE_USERS_BILL_STATUS,
        default=ACTIVE_USERS_BILL_DUE,
        db_index=True,
    )
    title = models.CharField(max_length=64, blank=True, default="", help_text="e.g. 2026-08-07 active users")
    notes = models.TextField(
        blank=True,
        default="",
        help_text="Bill-level clarifications (duplicates disregarded, cohorts skipped by exclusion patterns)",
    )
    unique_user_count = models.PositiveIntegerField(default=0, help_text="Distinct billable users that day")
    duplicate_user_count = models.PositiveIntegerField(
        default=0, help_text="Enrollment rows skipped as duplicates that day"
    )

    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True, editable=False)

    class Meta:
        unique_together = [["academy", "billing_date"]]
        ordering = ["-billing_date", "-id"]

    def clean(self):
        if self.currency_code:
            self.currency_code = self.currency_code.upper()

    def save(self, *args, **kwargs):
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.academy} {self.billing_date} - {self.unique_user_count} users"


class ActiveUsersBillItem(models.Model):
    """One cohort line on a daily ActiveUsersBill."""

    if TYPE_CHECKING:
        objects: TypedManager["ActiveUsersBillItem"]

    bill = models.ForeignKey(
        ActiveUsersBill, on_delete=models.CASCADE, related_name="items", help_text="Daily active users bill"
    )
    cohort = models.ForeignKey(Cohort, on_delete=models.CASCADE, help_text="Cohort this line represents")
    user_count = models.PositiveIntegerField(
        default=0, help_text="Students attributed to this cohort after same-day dedupe"
    )
    amount = models.DecimalField(
        max_digits=14, decimal_places=2, default=0, help_text="user_count × bill.price_per_user"
    )
    user_ids = models.JSONField(default=list, blank=True, help_text="Billed user ids for this cohort that day")
    notes = models.TextField(blank=True, default="", help_text="Item-level clarifications")

    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True, editable=False)

    class Meta:
        ordering = ["cohort_id"]

    def __str__(self) -> str:
        return f"{self.bill_id} / {self.cohort} - {self.user_count} users"
