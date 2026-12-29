import hashlib
import logging
import os
import random
import urllib.parse

import capyc.django.serializer as capy
from asgiref.sync import async_to_sync
from capyc.core.i18n import translation
from capyc.rest_framework.exceptions import ValidationException
from dateutil.relativedelta import relativedelta
from django.contrib.auth.models import Permission, User
from django.db.models import Q
from django.utils import timezone
from rest_framework import serializers
from rest_framework.exceptions import ValidationError

import breathecode.notify.actions as notify_actions
from breathecode.admissions.models import Academy, City, Cohort, CohortUser, Country, Syllabus, UP_TO_DATE
from breathecode.authenticate.actions import (
    get_app_url,
    get_invite_url,
    get_user_phone,
    get_user_settings,
    get_welcome_academy_subject,
    sync_with_rigobot,
)
from breathecode.utils.request import get_current_academy
from breathecode.authenticate.tasks import verify_user_invite_email
from breathecode.events.models import Event
from breathecode.registry.models import Asset
from breathecode.services.learnpack.webhook_ignore import LEARNPACK_FEATURES_TELEMETRY_WEBHOOK_IGNORE_KEY
from breathecode.utils import serpy, validate_conversion_info

from .models import (
    AcademyAuthSettings,
    CredentialsGithub,
    GithubAcademyUser,
    GitpodUser,
    Profile,
    ProfileAcademy,
    Role,
    Token,
    UserInvite,
    UserSetting,
)

logger = logging.getLogger(__name__)


def get_welcome_video_for_invite(validated_data, academy):
    """
    Get welcome_video for invite with priority:
    1. From payload (validated_data)
    2. From academy default
    3. None if neither has valid video

    Args:
        validated_data: Serializer validated data
        academy: Academy instance

    Returns:
        dict or None: Welcome video dict with url and preview_image, or None
    """
    # Priority 1: Check if welcome_video is in payload
    payload_video = validated_data.get("welcome_video")
    if payload_video and isinstance(payload_video, dict):
        url = payload_video.get("url", "")
        preview_image = payload_video.get("preview_image", "")
        if url and preview_image:
            return payload_video

    # Priority 2: Check academy default welcome_video
    if academy and academy.welcome_video and isinstance(academy.welcome_video, dict):
        url = academy.welcome_video.get("url", "")
        preview_image = academy.welcome_video.get("preview_image", "")
        if url and preview_image:
            return academy.welcome_video

    return None


class CapyAppUserSerializer(capy.Serializer):
    model = User
    path = "/v1/auth/app/user"
    fields = {
        "default": (
            "id",
            "username",
            "first_name",
            "last_name",
            "email",
        ),
        "timestamps": (
            "date_joined",
            "last_login",
        ),
    }
    filters = (
        "id",
        "username",
        "first_name",
        "last_name",
        "email",
        "date_joined",
        "last_login",
    )


class CapyAppCountrySerializer(capy.Serializer):
    model = Country
    path = "/v1/auth/app/country"
    fields = {
        "default": ("code", "name"),
    }
    filters = (
        "code",
        "name",
    )


class CapyAppCitySerializer(capy.Serializer):
    model = City
    path = "/v1/auth/app/city"
    fields = {"default": ("id", "name", "country"), "country": ("country[]",)}
    filters = ("name",)
    country = CapyAppCountrySerializer()


class CapyAppAcademySerializer(capy.Serializer):
    model = Academy
    path = "/v1/auth/app/academy"
    fields = {
        "default": ("id", "name", "slug", "legal_name", "status"),
        "meta": ("white_labeled", "available_as_saas", "is_hidden_on_prework", "timezone"),
        "marketing": ("active_campaign_slug", "logistical_information"),
        "urls": ("logo_url", "icon_url", "website_url", "white_label_url"),
        "emails": ("marketing_email", "feedback_email"),
        "social": ("linkedin_url", "youtube_url"),
        "location": ("city[]", "country[]", "latitude", "longitude", "zip_code", "street_address"),
        "timestamps": ("created_at", "updated_at"),
    }
    filters = ("name", "slug", "legal_name", "status", "created_at", "available_as_saas")
    country = CapyAppCountrySerializer()
    city = CapyAppCitySerializer()


class CapyAppProfileAcademySerializer(capy.Serializer):
    model = ProfileAcademy
    path = "/v1/auth/app/student"
    fields = {
        "default": (
            "id",
            "first_name",
            "last_name",
            "status",
            "email",
            "phone",
            "user",
            "academy",
        ),
        "address": ("address",),
        "academy": ("academy[]",),
        "user": ("user[]",),
        "timestamps": (
            "created_at",
            "updated_at",
        ),
    }
    filters = ("status", "email", "id")
    academy = CapyAppAcademySerializer()
    user = CapyAppUserSerializer()


class GetSmallCohortSerializer(serpy.Serializer):
    """The serializer schema definition."""

    # Use a Field subclass like IntField if you need more validation.
    id = serpy.Field()
    slug = serpy.Field()
    name = serpy.Field()
    ending_date = serpy.Field()
    stage = serpy.Field()


class GetSmallAcademySerializer(serpy.Serializer):
    """The serializer schema definition."""

    # Use a Field subclass like IntField if you need more validation.
    id = serpy.Field()
    name = serpy.Field()
    slug = serpy.Field()


class UserTinySerializer(serpy.Serializer):
    """The serializer schema definition."""

    # Use a Field subclass like IntField if you need more validation.
    id = serpy.Field()
    username = serpy.Field()
    first_name = serpy.Field()
    last_name = serpy.Field()
    email = serpy.Field()


class UserSmallSerializer(serpy.Serializer):
    """The serializer schema definition - minimal user data (id, email, first_name)."""

    # Use a Field subclass like IntField if you need more validation.
    id = serpy.Field()
    email = serpy.Field()
    first_name = serpy.Field()


class GitpodUserSmallSerializer(serpy.Serializer):
    """The serializer schema definition."""

    # Use a Field subclass like IntField if you need more validation.
    id = serpy.Field()
    github_username = serpy.Field()
    created_at = serpy.Field()
    delete_status = serpy.Field()
    assignee_id = serpy.Field()
    expires_at = serpy.Field()
    user = UserTinySerializer(required=False)
    academy = GetSmallAcademySerializer(required=False)
    target_cohort = GetSmallCohortSerializer(required=False)


class AcademyTinySerializer(serpy.Serializer):
    """The serializer schema definition."""

    # Use a Field subclass like IntField if you need more validation.
    id = serpy.Field()
    slug = serpy.Field()
    name = serpy.Field()
    logo_url = serpy.Field()


class CohortTinySerializer(serpy.Serializer):
    """The serializer schema definition."""

    # Use a Field subclass like IntField if you need more validation.
    id = serpy.Field()
    slug = serpy.Field()
    name = serpy.Field()


class TokenSmallSerializer(serpy.Serializer):
    """The serializer schema definition."""

    # Use a Field subclass like IntField if you need more validation.
    user = UserTinySerializer()
    key = serpy.Field()
    reset_password_url = serpy.MethodField()
    reset_github_url = serpy.MethodField()

    def get_reset_password_url(self, obj):
        return os.getenv("API_URL") + "/v1/auth/password/" + str(obj.key)

    def get_reset_github_url(self, obj):
        return os.getenv("API_URL") + "/v1/auth/github/" + str(obj.key)


class RoleSmallSerializer(serpy.Serializer):
    """The serializer schema definition."""

    id = serpy.MethodField()
    slug = serpy.Field()
    display_slug = serpy.MethodField()
    name = serpy.Field()

    def get_id(self, obj):
        return obj.slug

    def get_display_slug(self, obj):
        return obj.display_slug


class RoleBigSerializer(serpy.Serializer):
    """The serializer schema definition."""

    id = serpy.MethodField()
    slug = serpy.Field()
    display_slug = serpy.MethodField()
    name = serpy.Field()
    capabilities = serpy.MethodField()

    # this id is needed for zapier.com
    def get_id(self, obj):
        return obj.slug

    def get_display_slug(self, obj):
        return obj.display_slug

    def get_capabilities(self, obj):
        return obj.capabilities.all().values_list("slug", flat=True)


class GithubSmallSerializer(serpy.Serializer):
    """The serializer schema definition."""

    # Use a Field subclass like IntField if you need more validation.
    avatar_url = serpy.Field()
    name = serpy.Field()
    username = serpy.Field()


class GithubUserSerializer(serpy.Serializer):
    """The serializer schema definition."""

    # Use a Field subclass like IntField if you need more validation.
    id = serpy.Field()
    academy = GetSmallAcademySerializer(required=False)
    user = UserTinySerializer(required=False)
    username = serpy.Field()

    storage_status = serpy.Field()
    storage_action = serpy.Field()
    storage_log = serpy.Field()
    storage_synch_at = serpy.Field()

    created_at = serpy.Field()

    github = serpy.MethodField()

    def get_github(self, obj):
        github = CredentialsGithub.objects.filter(user=obj.user).first()
        if github is None:
            return None
        return GithubSmallSerializer(github).data


class DiscordUsersSerializer(serpy.Serializer):
    discord_id = serpy.Field()
    username = serpy.Field()
    created_at = serpy.Field()
    user = UserTinySerializer()


class GetProfileSmallSerializer(serpy.Serializer):
    avatar_url = serpy.Field()


class GetProfileSerializer(serpy.Serializer):
    user = UserTinySerializer(many=False)
    avatar_url = serpy.Field()
    bio = serpy.Field()
    phone = serpy.Field()
    show_tutorial = serpy.Field()
    twitter_username = serpy.Field()
    github_username = serpy.Field()
    portfolio_url = serpy.Field()
    linkedin_url = serpy.Field()
    blog = serpy.Field()


class UserInviteShortSerializer(serpy.Serializer):
    id = serpy.Field()
    status = serpy.Field()
    email = serpy.Field()
    phone = serpy.Field()
    sent_at = serpy.Field()
    opened_at = serpy.Field()
    clicked_at = serpy.Field()
    created_at = serpy.Field()


class UserInviteNoUrlSerializer(UserInviteShortSerializer):
    first_name = serpy.Field()
    last_name = serpy.Field()
    token = serpy.Field()
    welcome_video = serpy.Field(required=False)
    academy = AcademyTinySerializer(required=False)
    cohort = CohortTinySerializer(required=False)
    role = RoleSmallSerializer(required=False)
    event_slug = serpy.Field(required=False)
    asset_slug = serpy.Field(required=False)
    conversion_info = serpy.Field(required=False)
    course = serpy.MethodField(required=False)

    def get_course(self, obj):
        if obj.course is None:
            return None

        return {
            "id": obj.course.id,
            "slug": obj.course.slug,
        }


class UserInviteSerializer(UserInviteNoUrlSerializer):
    invite_url = serpy.MethodField()

    def get_invite_url(self, _invite):
        if _invite.token is None:
            return None
        academy = getattr(_invite, "academy", None)
        callback_url = get_app_url(academy=academy) if academy else None
        return get_invite_url(_invite.token, academy=academy, callback_url=callback_url)


class AcademySerializer(serpy.Serializer):
    """The serializer schema definition."""

    # Use a Field subclass like IntField if you need more validation.
    id = serpy.Field()
    name = serpy.Field()
    slug = serpy.Field()
    timezone = serpy.Field()


class UserInviteSmallSerializer(serpy.Serializer):
    id = serpy.Field()
    academy = serpy.MethodField()
    cohort = serpy.MethodField()
    role = serpy.MethodField()
    created_at = serpy.Field()

    def get_role(self, obj):
        return obj.role.slug if obj.role else None

    def get_academy(self, obj):
        return AcademySerializer(obj.academy, many=False).data if obj.academy else None

    def get_cohort(self, obj):
        return GetSmallCohortSerializer(obj.cohort, many=False).data if obj.cohort else None


class ProfileAcademySmallSerializer(serpy.Serializer):
    """The serializer schema definition."""

    # Use a Field subclass like IntField if you need more validation.
    id = serpy.Field()
    academy = AcademySerializer()
    role = serpy.MethodField()
    created_at = serpy.Field()

    def get_role(self, obj):
        return obj.role.slug


class AcademySmallSerializer(serpy.Serializer):
    """The serializer schema definition."""

    # Use a Field subclass like IntField if you need more validation.
    id = serpy.Field()
    name = serpy.Field()
    slug = serpy.Field()


class UserBigSerializer(serpy.Serializer):
    """The serializer schema definition - complete user data (id, email, first_name, last_name, github, profile)."""

    # Use a Field subclass like IntField if you need more validation.
    id = serpy.Field()
    email = serpy.Field()
    first_name = serpy.Field()
    last_name = serpy.Field()
    github = serpy.MethodField()
    profile = serpy.MethodField()

    def get_github(self, obj):
        if not hasattr(obj, "credentialsgithub"):
            return None

        return GithubSmallSerializer(obj.credentialsgithub).data

    def get_profile(self, obj):
        try:
            profile = obj.profile
        except Profile.DoesNotExist:
            return None

        return GetProfileSmallSerializer(profile).data


class UserSuperSmallSerializer(serpy.Serializer):
    """The serializer schema definition."""

    # Use a Field subclass like IntField if you need more validation.
    id = serpy.Field()
    email = serpy.Field()
    first_name = serpy.Field()
    last_name = serpy.Field()
    profile = serpy.MethodField()

    def get_profile(self, obj):
        try:
            profile = obj.profile
        except Profile.DoesNotExist:
            return None

        return GetProfileSmallSerializer(profile).data


class GetProfileAcademySerializer(serpy.Serializer):
    """The serializer schema definition."""

    # Use a Field subclass like IntField if you need more validation.
    id = serpy.Field()
    first_name = serpy.Field()
    last_name = serpy.Field()
    user = UserBigSerializer(required=False)
    academy = AcademySmallSerializer()
    role = RoleSmallSerializer()
    created_at = serpy.Field()
    email = serpy.Field()
    address = serpy.Field()
    phone = serpy.Field()
    status = serpy.Field()
    first_name = serpy.Field()
    last_name = serpy.Field()
    invite_url = serpy.MethodField()

    def get_invite_url(self, _invite):
        return os.getenv("API_URL") + "/v1/auth/academy/html/invite"


class GetProfileAcademySmallSerializer(serpy.Serializer):
    """The serializer schema definition."""

    # Use a Field subclass like IntField if you need more validation.
    id = serpy.Field()
    first_name = serpy.Field()
    last_name = serpy.Field()
    user = UserSuperSmallSerializer(required=False)
    academy = AcademySmallSerializer()
    role = RoleSmallSerializer()
    created_at = serpy.Field()
    email = serpy.Field()
    address = serpy.Field()
    phone = serpy.Field()
    status = serpy.Field()
    first_name = serpy.Field()
    last_name = serpy.Field()


class GetProfileAcademyTinySerializer(serpy.Serializer):
    """The serializer schema definition."""

    # Use a Field subclass like IntField if you need more validation.
    id = serpy.Field()
    first_name = serpy.Field()
    last_name = serpy.Field()
    academy = AcademySmallSerializer()
    created_at = serpy.Field()
    email = serpy.Field()
    phone = serpy.Field()
    status = serpy.Field()


# this not include the content type
class GetPermissionSmallSerializer(serpy.Serializer):
    name = serpy.Field()
    codename = serpy.Field()


class AppUserSerializer(serpy.Serializer):

    # Use a Field subclass like IntField if you need more validation.
    id = serpy.Field()
    email = serpy.Field()
    username = serpy.Field()
    first_name = serpy.Field()
    last_name = serpy.Field()
    date_joined = serpy.Field()
    github = serpy.MethodField()
    profile = serpy.MethodField()

    def get_profile(self, obj):
        try:
            profile = obj.profile
        except Profile.DoesNotExist:
            return None

        return GetProfileSmallSerializer(profile).data

    def get_github(self, obj):
        github = CredentialsGithub.objects.filter(user=obj.id).first()
        if github is None:
            return None
        return GithubSmallSerializer(github).data


class SmallAppUserAgreementSerializer(serpy.Serializer):

    # Use a Field subclass like IntField if you need more validation.
    app = serpy.MethodField()
    up_to_date = serpy.MethodField()

    def get_app(self, obj):
        return obj.app.slug

    def get_up_to_date(self, obj):
        return obj.agreement_version == obj.app.agreement_version


class SettingsSerializer(serpy.Serializer):
    """The serializer schema definition."""

    # Use a Field subclass like IntField if you need more validation.
    lang = serpy.Field()
    main_currency = serpy.Field()


class UserSerializer(AppUserSerializer):
    """The serializer schema definition."""

    # Use a Field subclass like IntField if you need more validation.
    phone = serpy.MethodField(required=False)
    roles = serpy.MethodField()
    permissions = serpy.MethodField()
    settings = serpy.MethodField()

    def get_phone(self, obj):
        request = getattr(self, "context", {}).get("request")
        if not request or request.GET.get("extended", "").lower() not in ("true", "1", "y"):
            return None

        academy_id = get_current_academy(request, return_id=True)
        return get_user_phone(obj, academy_id=academy_id)

    def get_permissions(self, obj):
        permissions = Permission.objects.none()

        for group in obj.groups.all():
            permissions |= group.permissions.all()

        return GetPermissionSmallSerializer(permissions.distinct().order_by("-id"), many=True).data

    def get_roles(self, obj):
        roles = ProfileAcademy.objects.filter(user=obj.id)
        return ProfileAcademySmallSerializer(roles, many=True).data

    def get_settings(self, obj):
        settings = get_user_settings(obj.id)
        return SettingsSerializer(settings, many=False).data


class GroupSerializer(serpy.Serializer):
    """The serializer schema definition."""

    # Use a Field subclass like IntField if you need more validation.
    id = serpy.Field()
    name = serpy.Field()


class AuthSettingsBigSerializer(serpy.Serializer):
    """The serializer schema definition."""

    # Use a Field subclass like IntField if you need more validation.
    id = serpy.Field()
    academy = AcademyTinySerializer()
    github_username = serpy.Field()
    github_owner = UserBigSerializer(required=False)
    google_cloud_owner = UserBigSerializer(required=False)
    github_default_team_ids = serpy.Field()
    github_is_sync = serpy.Field()
    github_error_log = serpy.Field()

    learnpack_owner = UserTinySerializer(required=False)
    learnpack_features = serpy.Field()
    learnpack_org_id = serpy.Field()


#
# CRUD SERIALIZERS BELOW
#


class AcademyAuthSettingsSerializer(serializers.ModelSerializer):

    class Meta:
        model = AcademyAuthSettings
        exclude = ("academy", "github_error_log")

    def create(self, validated_data):

        return super().create({**validated_data, "academy": Academy.filter(id=self.context["academy_id"]).first()})

    def update(self, instance, validated_data):
        # Preserve LearnPack telemetry ignore rules when PUT omits `telemetry_webhook_ignore` under learnpack_features.
        if "learnpack_features" in validated_data:
            incoming = validated_data["learnpack_features"]
            if not isinstance(incoming, dict):
                incoming = {}
            merged = {**(instance.learnpack_features or {}), **incoming}

            prev = instance.learnpack_features or {}
            if (
                isinstance(prev, dict)
                and LEARNPACK_FEATURES_TELEMETRY_WEBHOOK_IGNORE_KEY in prev
                and LEARNPACK_FEATURES_TELEMETRY_WEBHOOK_IGNORE_KEY not in incoming
            ):
                merged[LEARNPACK_FEATURES_TELEMETRY_WEBHOOK_IGNORE_KEY] = prev[
                    LEARNPACK_FEATURES_TELEMETRY_WEBHOOK_IGNORE_KEY
                ]
            validated_data["learnpack_features"] = merged
        return super().update(instance, validated_data)


class StaffSerializer(serializers.ModelSerializer):

    class Meta:
        model = ProfileAcademy
        fields = ("user", "role", "academy", "first_name", "last_name", "address", "phone", "status")


class UserMeProfileSerializer(serializers.ModelSerializer):

    class Meta:
        model = Profile
        exclude = ()
        read_only_fields = ("user",)


class UserMeSerializer(serializers.ModelSerializer):
    profile = UserMeProfileSerializer(required=False)

    class Meta:
        model = User
        exclude = ("is_active", "is_staff", "password", "username")

    # def create(self, validated_data):
    def update(self, instance, validated_data):

        profile_data = validated_data.pop("profile", None)

        if profile_data:
            serializer = None
            try:
                serializer = UserMeProfileSerializer(
                    self.instance.profile, data={**profile_data, "user": self.instance.id}
                )
            except Profile.DoesNotExist:
                serializer = UserMeProfileSerializer(data={**profile_data, "user": self.instance.id})

            if serializer and serializer.is_valid():
                serializer.save()
            else:
                raise ValidationException("Error saving user profile")

        return super().update(self.instance, validated_data)


class UserSettingsSerializer(serializers.ModelSerializer):

    class Meta:
        model = UserSetting
        exclude = ("user",)


class MemberPOSTSerializer(serializers.ModelSerializer):
    invite = serializers.BooleanField(write_only=True, required=False)
    cohort = serializers.ListField(
        child=serializers.IntegerField(write_only=True, required=False), write_only=True, required=False
    )
    user = serializers.IntegerField(write_only=True, required=False)
    status = serializers.CharField(read_only=True)
    welcome_video = serializers.JSONField(write_only=True, required=False)

    class Meta:
        model = ProfileAcademy
        fields = (
            "email",
            "role",
            "user",
            "first_name",
            "last_name",
            "address",
            "phone",
            "invite",
            "cohort",
            "status",
            "welcome_video",
        )

    def validate(self, data):
        lang = data.get("lang", "en")

        if "email" in data and data["email"]:
            data["email"] = data["email"].lower()
            user = User.objects.filter(email=data["email"]).first()

            if user:
                data["user"] = user.id

        if "user" not in data:
            if "invite" not in data or data["invite"] != True:
                raise ValidationException("User does not exists, do you want to invite it?", slug="user-not-found")

            elif "email" not in data:
                raise ValidationException("Please specify user id or member email", slug="no-email-or-id")

            already = ProfileAcademy.objects.filter(email=data["email"], academy=self.context["academy_id"]).exists()

            if already:
                raise ValidationException(
                    "There is a member already in this academy with this email, or with invitation to this "
                    "email pending",
                    code=400,
                    slug="already-exists-with-this-email",
                )

        elif "user" in data:
            student_role = Role.objects.filter(slug="student").first()

            already = (
                ProfileAcademy.objects.filter(user=data["user"], academy=self.context["academy_id"])
                .exclude(role=student_role)
                .first()
            )
            if already:
                raise ValidationException(
                    f"This user is already a member of this academy as {str(already.role)}", slug="already-exists"
                )

        academy_id = data["academy"] if "academy" in data else self.context["academy_id"]
        if "user" in data:
            user = User.objects.filter(id=data["user"]).first()
        else:
            user = User.objects.filter(email=data["email"]).first()
        if "user" in data:
            profile_academy = (
                ProfileAcademy.objects.filter(
                    user__id=data["user"], academy__id=academy_id, first_name__isnull=False, last_name__isnull=False
                )
                .exclude(first_name="", last_name="")
                .first()
            )
        else:
            profile_academy = (
                ProfileAcademy.objects.filter(
                    email=data["email"], academy__id=academy_id, first_name__isnull=False, last_name__isnull=False
                )
                .exclude(first_name="", last_name="")
                .first()
            )
        if "first_name" not in data:
            data["first_name"] = ""
        if not data["first_name"] and profile_academy:

            data["first_name"] = profile_academy.first_name
        if not data["first_name"] and user:

            data["first_name"] = user.first_name
        if not data["first_name"]:
            raise ValidationException(
                translation(
                    lang,
                    en="Unable to find first name on this user",
                    es="Imposible encontrar el nombre en este usuario",
                    slug="first-name-not-found",
                ),
                code=400,
            )

        if "last_name" not in data:
            data["last_name"] = ""

        if not data["last_name"] and profile_academy:

            data["last_name"] = profile_academy.last_name

        if not data["last_name"] and user:

            data["last_name"] = user.last_name

        if not data["last_name"]:
            raise ValidationException(
                translation(
                    lang,
                    en="Unable to find last name on this user",
                    es="Imposible encontrar el apellido en este usuario",
                    slug="last-name-not-found",
                ),
                code=400,
            )

        event = data.get("event", None)
        if event is not None:
            try:
                args = {}
                if isinstance(event, int):
                    args["id"] = event
                else:
                    args["slug"] = event

                event = Event.objects.filter(**args).get()
                data["event_slug"] = event.slug

            except Exception:
                raise ValidationException(
                    translation(
                        lang,
                        en="Unable to find the given Event",
                        es="Imposible encontrar el Evento dado",
                        slug="event-not-found",
                    ),
                    code=400,
                )

        asset = data.get("asset", None)
        if asset is not None:
            try:
                args = {}
                if isinstance(asset, int):
                    args["id"] = asset
                else:
                    args["slug"] = asset

                asset = Asset.objects.filter(**args).get()
                data["asset_slug"] = asset.slug

            except Exception:
                raise ValidationException(
                    translation(
                        lang,
                        en="Unable to find the given Asset",
                        es="Imposible encontrar el Asset dado",
                        slug="asset-not-found",
                    ),
                    code=400,
                )

        conversion_info = data.get("conversion_info", None)
        validate_conversion_info(conversion_info, lang)

        return data

    def create(self, validated_data):
        academy = Academy.objects.filter(id=self.context.get("academy_id")).first()
        if academy is None:
            raise ValidationException("Academy not found")

        role = validated_data["role"]

        cohort = []
        if "cohort" in validated_data:

            cohort_list = validated_data.pop("cohort")

            for cohort_id in cohort_list:
                cohort_search = Cohort.objects.filter(id=cohort_id).first()
                if cohort_search is None:
                    raise ValidationException("Cohort not found", slug="cohort-not-found")
                cohort.append(cohort_search)

        # Remove 'invite' field as it's not a ProfileAcademy model field
        # It's only used for validation logic
        invite = validated_data.pop("invite", None)

        user = None
        email = None
        status = "INVITED"

        # if the user already exists, we don't consider it and invite, we add the user immediately to the academy.
        if "user" in validated_data:
            user = User.objects.filter(id=validated_data["user"]).first()
            if user is None:
                raise ValidationException("User not found", code=400, slug="user-not-found")

            email = user.email
            status = "ACTIVE"

            student_role = Role.objects.filter(slug="student").first()
            already_as_student = ProfileAcademy.objects.filter(user=user, academy=academy.id, role=student_role).first()
            # avoid double students on the same academy and cohort
            if already_as_student is not None:
                return super().update(
                    already_as_student,
                    {
                        **validated_data,
                        "email": email,
                        "user": user,
                        "academy": academy,
                        "role": role,
                        "status": status,
                    },
                )

        # if there is not user (first time) it will be considere an invite
        if "user" not in validated_data:
            email = validated_data["email"].lower()

            if len(cohort) == 0:
                cohort = [None]

            for single_cohort in cohort:
                query = {
                    "cohort": single_cohort,
                    "email__iexact": email,
                    "author": self.context.get("request").user,
                }

                # if the cohort is not specified, process to find if the user was invite ignoring the cohort
                if not single_cohort:
                    del query["cohort"]

                invite = UserInvite.objects.filter(**query).first()

                # avoid double invite
                if invite is not None:
                    raise ValidationException(
                        "You already invited this user, check for previous invites and resend",
                        code=400,
                        slug="already-invited",
                    )

            for single_cohort in cohort:
                # prevent duplicate token (very low probability)
                while True:
                    token = random.getrandbits(128)
                    if not UserInvite.objects.filter(token=token).exists():
                        break

                welcome_video = get_welcome_video_for_invite(validated_data, academy)

                invite = UserInvite(
                    email=email,
                    first_name=validated_data["first_name"],
                    last_name=validated_data["last_name"],
                    phone=validated_data.get("phone", ""),
                    academy=academy,
                    cohort=single_cohort,
                    role=role,
                    author=self.context.get("request").user,
                    token=token,
                    welcome_video=welcome_video,
                )
                invite.save()

                logger.debug("Sending invite email to " + email)

                callback_url = get_app_url(academy=academy)
                url = get_invite_url(invite.token, academy=academy, callback_url=callback_url)

                email_data = {
                    "email": email,
                    "subject": get_welcome_academy_subject(academy),
                    "LINK": url,
                    "FIRST_NAME": validated_data["first_name"],
                    "TRACKER_URL": f"{os.getenv('API_URL', '')}/v1/auth/invite/track/open/{invite.id}",
                }

                # Add welcome video if available
                if invite.welcome_video:
                    welcome_video = (
                        invite.welcome_video.copy() if isinstance(invite.welcome_video, dict) else invite.welcome_video
                    )
                    email_data["WELCOME_VIDEO"] = welcome_video

                notify_actions.send_email_message(
                    "welcome_academy",
                    email,
                    email_data,
                    academy=academy,
                )

        # Remove welcome_video from validated_data as it's not a ProfileAcademy field
        if "welcome_video" in validated_data:
            del validated_data["welcome_video"]

        # add member to the academy (the cohort is inside validated_data
        return super().create(
            {
                **validated_data,
                "email": email,
                "user": user,
                "academy": academy,
                "role": role,
                "status": status,
            }
        )


# This method is almost repeated but now for students instead of academy members.
class StudentPOSTListSerializer(serializers.ListSerializer):

    def create(self, validated_data):
        result = [self.child.create(attrs) for attrs in validated_data]
        return result


# This method is almost repeated but now for students instead of academy memebers.
class StudentPOSTSerializer(serializers.ModelSerializer):
    invite = serializers.BooleanField(write_only=True, required=False)
    cohort = serializers.ListField(
        child=serializers.IntegerField(write_only=True, required=False), write_only=True, required=False
    )
    plans = serializers.ListField(
        child=serializers.IntegerField(write_only=True, required=False), write_only=True, required=False
    )
    payment_method = serializers.IntegerField(write_only=True, required=False, allow_null=True)
    user = serializers.IntegerField(write_only=True, required=False)
    status = serializers.CharField(read_only=True)
    welcome_video = serializers.JSONField(write_only=True, required=False)
    conversion_info = serializers.JSONField(write_only=True, required=False, allow_null=True)
    country = serializers.CharField(write_only=True, required=False, allow_null=True, allow_blank=True)
    city = serializers.CharField(write_only=True, required=False, allow_null=True, allow_blank=True)
    syllabus_slug = serializers.CharField(write_only=True, required=False, allow_null=True, allow_blank=False)
    how_many_installments = serializers.IntegerField(write_only=True, required=False, min_value=1)
    initial_payment_amount = serializers.FloatField(write_only=True, required=False, allow_null=True)
    initial_payment_notes = serializers.CharField(write_only=True, required=False, allow_null=True, allow_blank=True)
    unique_payment_negotiated_amount = serializers.FloatField(write_only=True, required=False, allow_null=True)
    grace_period_duration = serializers.IntegerField(write_only=True, required=False, min_value=0)
    grace_period_duration_unit = serializers.CharField(write_only=True, required=False, allow_blank=True)
    financing_option_id = serializers.IntegerField(write_only=True, required=False, min_value=1)

    id = serializers.IntegerField(read_only=True)

    class Meta:
        model = ProfileAcademy
        fields = (
            "email",
            "user",
            "first_name",
            "last_name",
            "address",
            "phone",
            "invite",
            "cohort",
            "status",
            "plans",
            "payment_method",
            "id",
            "welcome_video",
            "conversion_info",
            "country",
            "city",
            "syllabus_slug",
            "how_many_installments",
            "initial_payment_amount",
            "initial_payment_notes",
            "unique_payment_negotiated_amount",
            "grace_period_duration",
            "grace_period_duration_unit",
            "financing_option_id",
        )
        list_serializer_class = StudentPOSTListSerializer

    def validate(self, data):
        request = self.context.get("request")
        lang = getattr(request, "LANG", None) if request else None
        lang = lang or self.context.get("lang", "en") if isinstance(self.context.get("lang"), str) else "en"

        if "email" in data and data["email"]:
            data["email"] = data["email"].lower()
            user = User.objects.filter(email=data["email"]).first()

            if user:
                data["user"] = user.id

        # Clean phone number (strip whitespace)
        if "phone" in data and data["phone"]:
            data["phone"] = data["phone"].strip()

        # Clean location fields
        if "country" in data and isinstance(data["country"], str):
            data["country"] = data["country"].strip()

        if "city" in data and isinstance(data["city"], str):
            data["city"] = data["city"].strip()

        conversion_info = data.get("conversion_info", None)
        validate_conversion_info(conversion_info, lang)

        syllabus_slug = data.get("syllabus_slug", None)
        if syllabus_slug:
            syllabus = Syllabus.objects.filter(slug=syllabus_slug).first()
            if syllabus is None:
                raise ValidationException(
                    translation(
                        lang,
                        en="Syllabus not found",
                        es="Syllabus no encontrado",
                    ),
                    slug="syllabus-not-found",
                    code=400,
                )

            data["syllabus"] = syllabus
            data.pop("syllabus_slug", None)

        # Validate payment_method if provided
        if "payment_method" in data and data["payment_method"] is not None:
            from breathecode.payments.models import PaymentMethod

            academy_id = self.context.get("academy_id")
            payment_method = PaymentMethod.objects.filter(id=data["payment_method"], academy_id=academy_id).first()

            if payment_method is None:
                raise ValidationException(
                    translation(
                        en="Payment method not found or does not belong to this academy",
                        es="Método de pago no encontrado o no pertenece a esta academia",
                    ),
                    slug="payment-method-not-found",
                    code=404,
                )

        if "user" not in data:
            if "invite" not in data or data["invite"] != True:
                raise ValidationException("User does not exists, do you want to invite it?", slug="user-not-found")
            elif "email" not in data:
                raise ValidationException("Please specify user id or student email", slug="no-email-or-id")

            already = ProfileAcademy.objects.filter(email=data["email"], academy=self.context["academy_id"]).first()
            if already:
                raise ValidationException(
                    "There is a student already in this academy, or with invitation pending",
                    slug="already-exists-with-this-email",
                )

        elif "user" in data:
            already = ProfileAcademy.objects.filter(user=data["user"], academy=self.context["academy_id"]).first()
            if already:
                if already.role_id != "student":
                    raise ValidationException(
                        translation(
                            lang,
                            en="This user is already a member of this academy with a non-student role",
                            es="Este usuario ya es miembro de esta academia con un rol diferente al de estudiante",
                        ),
                        code=400,
                        slug="already-exists-with-non-student-role",
                    )
                data["_existing_profile_academy_id"] = already.id

        financing_field_names = (
            "how_many_installments",
            "initial_payment_amount",
            "initial_payment_notes",
            "unique_payment_negotiated_amount",
            "grace_period_duration",
            "grace_period_duration_unit",
            "financing_option_id",
        )
        financing_request_keys = financing_field_names + ("negotiated_invoice_amount",)
        has_financing_fields = any(k in data for k in financing_request_keys)
        if has_financing_fields and not data.get("plans"):
            raise ValidationException(
                translation(
                    lang,
                    en="Financing options require at least one plan in plans",
                    es="Las opciones de financiamiento requieren al menos un plan en plans",
                ),
                slug="plan-access-requires-plans",
                code=400,
            )

        student_plan_access = None
        if data.get("plans"):
            from breathecode.payments.actions import validate_student_invite_plan_access_config
            from breathecode.payments.models import Plan

            plans_loaded = []
            for plan_id in data["plans"]:
                p = Plan.objects.filter(id=plan_id).first()
                if p is None:
                    raise ValidationException("Plan not found", slug="plan-not-found")
                plans_loaded.append(p)

            how_many = data.get("how_many_installments", 1)
            initial_amt = data.get("initial_payment_amount", None)
            if "initial_payment_amount" not in data:
                initial_amt = None
            initial_notes = data.get("initial_payment_notes", None)
            unique_amt = data.get("unique_payment_negotiated_amount", None)
            if "unique_payment_negotiated_amount" not in data and "negotiated_invoice_amount" in data:
                unique_amt = data.get("negotiated_invoice_amount", None)
            elif "unique_payment_negotiated_amount" not in data:
                unique_amt = None
            grace_dur = data.get("grace_period_duration", 0)
            if grace_dur is None:
                grace_dur = 0
            grace_unit = data.get("grace_period_duration_unit") or "MONTH"
            if isinstance(grace_unit, str) and grace_unit.strip() == "":
                grace_unit = "MONTH"
            financing_option_id = data.get("financing_option_id")

            student_plan_access = validate_student_invite_plan_access_config(
                plans=plans_loaded,
                how_many_installments=how_many,
                initial_payment_amount=initial_amt,
                initial_payment_notes=initial_notes,
                unique_payment_negotiated_amount=unique_amt,
                grace_period_duration=int(grace_dur),
                grace_period_duration_unit=grace_unit,
                financing_option_id=financing_option_id,
                lang=lang,
                note_author_user_id=(self.context.get("request").user.id if self.context.get("request") else None),
            )

            if initial_amt is not None and float(initial_amt) > 0 and not data.get("payment_method"):
                raise ValidationException(
                    translation(
                        lang,
                        en="initial_payment_amount greater than zero requires payment_method",
                        es="initial_payment_amount mayor que cero requiere payment_method",
                    ),
                    slug="initial-payment-requires-payment-method",
                    code=400,
                )

            if unique_amt is not None and float(unique_amt) > 0 and not data.get("payment_method"):
                raise ValidationException(
                    translation(
                        lang,
                        en="unique_payment_negotiated_amount greater than zero requires payment_method",
                        es="unique_payment_negotiated_amount mayor que cero requiere payment_method",
                    ),
                    slug="unique-payment-negotiated-requires-payment-method",
                    code=400,
                )

        for k in financing_field_names:
            data.pop(k, None)
        data.pop("negotiated_invoice_amount", None)

        if student_plan_access is not None:
            data["_student_plan_access_payload"] = student_plan_access

        from breathecode.payments.actions import parse_optional_bool

        raw_created_by_admin = None
        if hasattr(self, "initial_data"):
            raw_created_by_admin = self.initial_data.get("created_by_admin")
        data.pop("created_by_admin", None)
        data["_created_by_admin"] = parse_optional_bool(
            raw_created_by_admin,
            default=True,
            lang=lang,
            field_name="created_by_admin",
        )

        return data

    def create(self, validated_data):
        from breathecode.payments.models import Plan

        student_plan_access = validated_data.pop("_student_plan_access_payload", None)
        created_by_admin = validated_data.pop("_created_by_admin", True)
        existing_profile_academy_id = validated_data.pop("_existing_profile_academy_id", None)

        academy = Academy.objects.filter(id=self.context.get("academy_id")).first()
        if academy is None:
            raise ValidationException("Academy not found")

        role = Role.objects.filter(slug="student").first()
        if role is None:
            raise ValidationException("Role student not found", slug="role-not-found")

        cohort = []
        if "cohort" in validated_data:

            cohort_list = validated_data.pop("cohort")

            for cohort_id in cohort_list:
                cohort_search = Cohort.objects.filter(id=cohort_id).first()
                if cohort_search is None:
                    raise ValidationException("Cohort not found", slug="cohort-not-found")
                cohort.append(cohort_search)

        user = None
        email = None
        status = "INVITED"
        conversion_info = validated_data.pop("conversion_info", None)
        country = validated_data.pop("country", None)
        city = validated_data.pop("city", None)
        syllabus = validated_data.pop("syllabus", None)
        if "user" in validated_data:
            user = User.objects.filter(id=validated_data["user"]).first()
            if user is None:
                raise ValidationException("User not found", slug="user-not-found")

            email = user.email
            token, created = Token.get_or_create(user, token_type="short")
            querystr = urllib.parse.urlencode(
                {"callback": get_app_url() + f"?utm_medium=academy&utm_source={academy.slug}", "token": token}
            )
            url = os.getenv("API_URL") + "/v1/auth/academy/html/invite?" + querystr

            if "invite" in validated_data:
                del validated_data["invite"]

            plans_for_user = []
            if "plans" in validated_data and validated_data["plans"]:
                plan_list = validated_data.pop("plans")
                for plan_id in plan_list:
                    plan = Plan.objects.filter(id=plan_id).first()
                    if plan is None:
                        raise ValidationException("Plan not found", slug="plan-not-found")
                    plans_for_user.append(plan)

            payment_method_for_plans = None
            if "payment_method" in validated_data:
                pm_id = validated_data.pop("payment_method")
                if pm_id is not None:
                    from breathecode.payments.models import PaymentMethod

                    payment_method_for_plans = PaymentMethod.objects.filter(
                        id=pm_id,
                        academy_id=academy.id,
                    ).first()

            profile_academy_extra_fields = ("welcome_video", "cohorts")
            for _f in profile_academy_extra_fields:
                validated_data.pop(_f, None)

            if existing_profile_academy_id:
                profile_academy = ProfileAcademy.objects.filter(id=existing_profile_academy_id).first()
                if profile_academy is None:
                    raise ValidationException("Profile academy not found", slug="profile-academy-not-found")
            else:
                profile_academy = ProfileAcademy.objects.create(
                    **{
                        **validated_data,
                        "email": email,
                        "user": user,
                        "academy": academy,
                        "role": role,
                        "status": status,
                    }
                )
                profile_academy.save()

            for c in cohort:
                CohortUser.objects.get_or_create(
                    cohort=c,
                    user=user,
                    defaults={"role": "STUDENT", "finantial_status": UP_TO_DATE},
                )

            if plans_for_user:
                from breathecode.payments.actions import create_invited_plan_financing_for_user

                author = self.context.get("request").user if self.context.get("request") else None
                request = self.context.get("request")
                lang = getattr(request, "LANG", None) if request else None
                lang = lang or self.context.get("lang", "en") if isinstance(self.context.get("lang"), str) else "en"
                primary_cohort = cohort[0] if cohort else None
                extra_cohorts = cohort[1:] if len(cohort) > 1 else None
                financing_kwargs = {}
                if student_plan_access:
                    financing_kwargs.update(student_plan_access)
                financing_kwargs.pop("created_by_admin", None)
                for plan in plans_for_user:
                    create_invited_plan_financing_for_user(
                        user=user,
                        plan=plan,
                        academy=academy,
                        cohort=primary_cohort,
                        payment_method=payment_method_for_plans,
                        author=author,
                        lang=lang,
                        conversion_info=conversion_info,
                        joined_cohorts=extra_cohorts,
                        created_by_admin=created_by_admin,
                        **financing_kwargs,
                    )

            if not existing_profile_academy_id:
                notify_actions.send_email_message(
                    "academy_invite",
                    email,
                    {
                        "subject": f"Invitation to study at {academy.name}",
                        "invites": [ProfileAcademySmallSerializer(profile_academy).data],
                        "user": UserBigSerializer(user).data,
                        "LINK": url,
                    },
                    academy=academy,
                )
            return profile_academy

        plans: list[Plan] = []
        if "plans" in validated_data:
            plan_list = validated_data.pop("plans")
            for plan_id in plan_list:
                plan = Plan.objects.filter(id=plan_id).first()
                if plan is None:
                    raise ValidationException("Plan not found", slug="plan-not-found")
                plans.append(plan)

        # Extract payment_method if provided
        payment_method = None
        if "payment_method" in validated_data:
            payment_method_id = validated_data.pop("payment_method")
            if payment_method_id is not None:
                from breathecode.payments.models import PaymentMethod

                payment_method = PaymentMethod.objects.filter(id=payment_method_id).first()

        if "user" not in validated_data:
            validated_data.pop("invite")  # the front end sends invite=true so we need to remove it
            email = validated_data["email"].lower()

            if len(cohort) == 0:
                cohort = [None]

            for single_cohort in cohort:
                query = {
                    "cohort": single_cohort,
                    "email__iexact": email,
                    "author": self.context.get("request").user,
                }

                # if the cohort is not specified, process to find if the user was invite ignoring the cohort
                if not single_cohort:
                    del query["cohort"]

                invite = UserInvite.objects.filter(**query).first()
                if invite is not None:
                    raise ValidationException("You already invited this user", code=400, slug="already-invited")

            if len(cohort) == 0:
                cohort = [None]

            user, _ = User.objects.get_or_create(
                email=email,
                username=email,
                defaults={
                    "first_name": validated_data["first_name"],
                    "last_name": validated_data["last_name"],
                },
            )

            invites_created = []
            for single_cohort in cohort:
                # prevent duplicate token (very low probability)
                while True:
                    token = random.getrandbits(128)
                    if not UserInvite.objects.filter(token=token).exists():
                        break

                now = timezone.now()

                welcome_video = get_welcome_video_for_invite(validated_data, academy)

                invite = UserInvite(
                    user=user,
                    email=email,
                    first_name=validated_data["first_name"],
                    last_name=validated_data["last_name"],
                    phone=validated_data.get("phone", ""),
                    academy=academy,
                    cohort=single_cohort,
                    role=role,
                    author=self.context.get("request").user,
                    token=token,
                    expires_at=now + relativedelta(months=6),
                    payment_method=payment_method,
                    welcome_video=welcome_video,
                    conversion_info=conversion_info,
                    country=country,
                    city=city,
                    syllabus=syllabus,
                    student_plan_access=(student_plan_access if plans else None),
                    created_by_admin=created_by_admin,
                )
                invite.save()
                invites_created.append(invite)

                logger.debug("Sending invite email to " + email)

                # Log academy info for debugging white label
                logger.info(
                    f"DEBUG create_invite - Academy: {academy.slug}, white_labeled={academy.white_labeled}, website_url={academy.website_url}"
                )

                callback_url = get_app_url(academy=academy)
                logger.info(f"DEBUG create_invite - Callback URL: {callback_url}")

                url = get_invite_url(invite.token, academy=academy, callback_url=callback_url)
                logger.info(f"DEBUG create_invite - Full invite URL: {url}")

                email_data = {
                    "email": email,
                    "subject": get_welcome_academy_subject(academy),
                    "LINK": url,
                    "FIRST_NAME": validated_data["first_name"],
                    "TRACKER_URL": f"{os.getenv('API_URL', '')}/v1/auth/invite/track/open/{invite.id}",
                }

                # Add welcome video if available
                if invite.welcome_video:
                    welcome_video = (
                        invite.welcome_video.copy() if isinstance(invite.welcome_video, dict) else invite.welcome_video
                    )
                    email_data["WELCOME_VIDEO"] = welcome_video

                notify_actions.send_email_message(
                    "welcome_academy",
                    email,
                    email_data,
                    academy=academy,
                )

            for plan in plans:
                for invite in invites_created:
                    plan.invites.add(invite)

            if "plans" in validated_data:
                del validated_data["plans"]

            if "welcome_video" in validated_data:
                del validated_data["welcome_video"]

            return ProfileAcademy.objects.create(
                **{
                    **validated_data,
                    "email": email,
                    "user": user,
                    "academy": academy,
                    "role": role,
                    "status": status,
                }
            )


class MemberPUTSerializer(serializers.ModelSerializer):

    class Meta:
        model = ProfileAcademy
        fields = ("user", "role", "academy", "first_name", "last_name", "phone", "address")

    def validate(self, data):
        lang = data.get("lang", "en")

        profile_academy = ProfileAcademy.objects.filter(user=data["user"], academy=data["academy"]).first()
        if not profile_academy:
            raise ValidationError("User not found on this particular academy")

        if "first_name" not in data:
            data["first_name"] = ""

        if not data["first_name"] and profile_academy:

            data["first_name"] = profile_academy.first_name

        if not data["first_name"]:

            data["first_name"] = data["user"].first_name

        if not data["first_name"]:
            raise ValidationException(
                translation(
                    lang,
                    en="Unable to find first name on this user",
                    es="Imposible encontrar el nombre en este usuario",
                    slug="first-name-not-founded",
                ),
                code=400,
            )

        if "last_name" not in data:
            data["last_name"] = ""

        if not data["last_name"] and profile_academy:

            data["last_name"] = profile_academy.last_name

        if not data["last_name"]:

            data["last_name"] = data["user"].last_name

        if not data["last_name"]:
            raise ValidationException(
                translation(
                    lang,
                    en="Unable to find last name on this user",
                    es="Imposible encontrar el apellido en este usuario",
                    slug="last-name-not-founded",
                ),
                code=400,
            )

        return data

    def update(self, instance, validated_data):

        user_updated = False

        if "first_name" in validated_data:
            instance.user.first_name = validated_data["first_name"]
            user_updated = True
        elif instance.user.first_name is None or instance.user.first_name == "":
            instance.user.first_name = instance.first_name or ""
            user_updated = True

        if "last_name" in validated_data:
            instance.user.last_name = validated_data["last_name"]
            user_updated = True
        elif instance.user.last_name is None or instance.user.last_name == "":
            instance.user.last_name = instance.last_name or ""
            user_updated = True

        if user_updated:
            instance.user.save()

        return super().update(instance, validated_data)


class PUTGithubUserSerializer(serializers.ModelSerializer):

    class Meta:
        model = GithubAcademyUser
        exclude = ("storage_status", "user", "academy", "storage_log", "storage_synch_at", "username")

    # def validate(self, data):

    #     already = ProfileAcademy.objects.filter(user=data['user'], academy=data['academy']).first()
    #     if not already:
    #         raise ValidationError('User not found on this particular academy')

    #     return data

    def update(self, instance, validated_data):

        if instance.storage_action != validated_data["storage_action"] or instance.storage_action == "ADD":
            # manually ignoring a contact is synched immediately
            if validated_data["storage_action"] == "IGNORE":
                validated_data["storage_status"] = "SYNCHED"
            # anything else has to be processed later
            else:
                validated_data["storage_status"] = "PENDING"
            validated_data["storage_log"] = [
                GithubAcademyUser.create_log("User was manually scheduled to be " + validated_data["storage_action"])
            ]

        return super().update(instance, validated_data)


class POSTGithubUserSerializer(serializers.ModelSerializer):

    class Meta:
        model = GithubAcademyUser
        exclude = ("storage_status", "academy", "storage_log", "storage_synch_at", "username")

    def validate(self, data):

        academy_id = self.context.get("academy_id")
        already = GithubAcademyUser.objects.filter(user=data["user"], academy=academy_id).first()
        if already:
            raise ValidationError("User already belongs to the organization")

        github = CredentialsGithub.objects.filter(user=data["user"]).first()
        if github is None:
            raise ValidationError("No github credentials found for user")

        return {**data, "username": github.username}

    def create(self, validated_data):

        # anything else has to be processed later
        validated_data["storage_action"] = "ADD"
        validated_data["storage_status"] = "PENDING"
        validated_data["storage_log"] = [GithubAcademyUser.create_log("User was manually added")]

        return super().create(
            {**validated_data, "academy": Academy.objects.filter(id=self.context["academy_id"]).first()}
        )


class AuthSerializer(serializers.Serializer):
    email = serializers.EmailField(label="Email")
    password = serializers.CharField(label="Password", style={"input_type": "password"}, trim_whitespace=False)

    def validate(self, attrs):
        email = attrs.get("email")
        password = attrs.get("password")

        if email and password:
            email = email.lower()
            user = User.objects.filter(Q(email__iexact=email) | Q(username=email)).first()
            if not user:
                msg = "Unable to log in with provided credentials."
                raise serializers.ValidationError(msg, code=403)
            if user.check_password(password) != True:
                msg = "Unable to log in with provided credentials."
                raise serializers.ValidationError(msg, code=403)
            # The authenticate call simply returns None for is_active=False
            # users. (Assuming the default ModelBackend authentication
            # backend.)
        else:
            msg = 'Must include "username" and "password".'
            raise serializers.ValidationError(msg, code=403)

        if (
            user
            and not UserInvite.objects.filter(email__iexact=email, status="ACCEPTED", is_email_validated=True).exists()
        ):
            invites = UserInvite.objects.filter(
                email__iexact=email, status="ACCEPTED", is_email_validated=False
            ).order_by("-id")

            data = UserInviteNoUrlSerializer(invites, many=True).data
            raise ValidationException(
                "You need to validate your email first", slug="email-not-validated", silent=True, code=403, data=data
            )

        if user is None:
            msg = "Unable to log in with provided credentials."
            raise serializers.ValidationError(msg, code=403)

        attrs["user"] = user
        return attrs


class UserInvitePUTSerializer(serializers.ModelSerializer):

    class Meta:
        model = UserInvite
        fields = ("status", "id")

    def validate(self, data):

        if "status" not in data:
            raise ValidationException("Missing status on invite")

        return data


class GetGitpodUserSerializer(serializers.ModelSerializer):

    class Meta:
        model = GitpodUser
        exclude = (
            "updated_at",
            "created_at",
            "user",
            "academy",
            "assignee_id",
            "github_username",
            "position_in_gitpod_team",
            "delete_status",
        )


class ProfileSerializer(serializers.ModelSerializer):

    class Meta:
        model = Profile
        exclude = ()


class UserInviteWaitingListSerializer(serializers.ModelSerializer):
    access_token = serializers.SerializerMethodField()
    plans = serializers.SerializerMethodField()
    plan = serializers.ReadOnlyField()
    status = serializers.ReadOnlyField()
    user = serializers.PrimaryKeyRelatedField(queryset=User.objects.all(), required=False)

    class Meta:
        model = UserInvite
        fields = (
            "id",
            "email",
            "first_name",
            "last_name",
            "phone",
            "course",
            "cohort",
            "syllabus",
            "access_token",
            "plan",
            "plans",
            "user",
            "country",
            "city",
            "latitude",
            "longitude",
            "status",
            "conversion_info",
            "asset_slug",
            "event_slug",
            "has_marketing_consent",
            "academy",
        )

    def validate(self, data: dict[str, str]):
        from breathecode.marketing.models import Course
        from breathecode.payments.models import Plan

        lang = self.context.get("lang", "en")
        if "email" not in data:
            raise ValidationException(
                translation(lang, en="Email is required", es="El email es requerido", slug="without-email")
            )

        data["email"] = data["email"].lower()

        extra = {}

        plan = None
        if plan_pk := self.context.get("plan"):
            try:
                kwargs = {}
                if isinstance(plan_pk, int):
                    kwargs["id"] = plan_pk
                else:
                    kwargs["slug"] = plan_pk

                plan = Plan.objects.filter(**kwargs).get()
                extra["plans"] = plan

            except Exception:
                raise ValidationException(
                    translation(lang, en="Plan not found", es="Plan no encontrado", slug="plan-not-found")
                )

        course = None
        if course_pk := self.context.get("course"):
            try:
                kwargs = {}
                if isinstance(course_pk, int):
                    kwargs["id"] = course_pk
                else:
                    kwargs["slug"] = course_pk

                course = Course.objects.filter(**kwargs).get()
                extra["courses"] = course

            except Exception:
                raise ValidationException(
                    translation(lang, en="Course not found", es="Curso no encontrado", slug="course-not-found")
                )

        cohort = data.get("cohort")
        if cohort:
            extra["cohort"] = cohort

        syllabus = data.get("syllabus")
        if syllabus:
            extra["syllabus"] = syllabus

        have_pending_invites = UserInvite.objects.filter(
            Q(academy__available_as_saas=False) | Q(cohort__academy__available_as_saas=False),
            email=data["email"],
            status="PENDING",
        )
        have_accepted_invites = UserInvite.objects.filter(email=data["email"], status="ACCEPTED").first()

        if not have_accepted_invites and have_pending_invites:
            names = [x.academy.name if x.academy else x.cohort.academy.name for x in have_pending_invites]
            raise ValidationException(
                translation(
                    lang,
                    en=f'You have a pending invites from {", ".join(names)} that you need to accept before '
                    "being able to log in. Check your email inbox to accept it or speak to your program "
                    "manager.",
                    es=f'Tienes una invitación pendiente de parte de {", ".join(names)} que debes aceptar '
                    "antes de poder registrarte. Revisa tu buzón de correo electrónico o habla con el "
                    "coordinador del curso para conseguir el link a la invitación.",
                ),
                slug="invite-exists",
            )

        invites = UserInvite.objects.filter(email=data["email"], **extra)

        if not self.instance and invites.filter(status="WAITING_LIST").exists():

            raise ValidationException(
                translation(
                    lang,
                    en="User already exists in the waiting list",
                    es="El usuario ya existe en la lista de espera",
                    slug="user-invite-exists",
                )
            )

        if not self.instance and invites.filter(status="PENDING").exists():
            raise ValidationException(
                translation(
                    lang,
                    en="Check your email! You have a pending invitation link that needs to be accepted",
                    es="¡Revisa tu correo! Tienes un link con una invitación pendiente que debe ser aceptada",
                    slug="user-invite-exists-status-pending",
                )
            )

        if not self.instance and invites.filter(status="ACCEPTED").exists():
            raise ValidationException(
                translation(
                    lang,
                    en="You are already a member, go ahead and log in",
                    es="Ya eres miembro, inicia sesión en su lugar",
                ),
                silent=True,
                slug="user-invite-exists-status-accepted",
            )

        user = User.objects.filter(email=data["email"]).first()

        if user:
            valid_email = invites.filter(status="ACCEPTED", is_email_validated=True).exists()
            for i in UserInvite.objects.filter(
                user__isnull=True, email=data["email"], status="ACCEPTED", is_email_validated=valid_email
            ):
                i.user = user
                i.save()

        request_user = self.context.get("request_user")
        is_request_user = bool(user and request_user and request_user.is_authenticated and request_user.id == user.id)

        # Without proof of ownership (the user's own token), an existing account must log in instead;
        # issuing an invite or a token here would hand the account to anyone who knows the email.
        if not self.instance and user and not is_request_user:
            raise ValidationException(
                translation(
                    lang,
                    en="User already exists, go ahead and log in instead.",
                    es="El usuario ya existe, inicie sesión en su lugar.",
                ),
                slug="user-exists",
                silent=True,
            )

        self.withhold_access_token = not self.instance and user is not None
        self.user = user
        self.email = data["email"]
        self.plan = plan
        self.course = course

        if course and syllabus and not course.syllabus.filter(id=syllabus.id).exists():
            raise ValidationException(
                translation(
                    lang,
                    en="The syllabus does not belong to the course",
                    es="El syllabus no pertenece al curso",
                    slug="syllabus-not-belong-to-course",
                )
            )

        if course:
            data["course"] = course
            if not data.get("academy"):
                data["academy"] = course.academy
            if syllabus:
                data["syllabus"] = syllabus

        if cohort:
            data["cohort"] = cohort
            if not data.get("academy"):
                data["academy"] = cohort.academy

        if plan and plan.has_waiting_list == False:
            data["status"] = "ACCEPTED"
            data["process_status"] = "DONE"
        elif course and course.has_waiting_list == True:
            data["status"] = "WAITING_LIST"
            data["syllabus"] = syllabus
            data["process_status"] = "PENDING"
        elif course and course.has_waiting_list == False:
            data["status"] = "ACCEPTED"
            data["syllabus"] = syllabus
            data["process_status"] = "DONE"
        elif cohort:
            data["status"] = "ACCEPTED"
            data["process_status"] = "DONE"

        elif syllabus and Cohort.objects.filter(syllabus_version__syllabus=syllabus).exists():
            data["syllabus"] = syllabus
            data["status"] = "ACCEPTED"
            data["process_status"] = "DONE"

        else:
            data["status"] = "ACCEPTED"
            data["process_status"] = "DONE"

        self.cohort = cohort
        self.syllabus = syllabus

        if not self.instance:
            data["token"] = hashlib.sha512((data["email"]).encode("UTF-8") + os.urandom(64)).hexdigest()

        event = data.get("event", None)
        if event is not None:
            try:
                args = {}
                if isinstance(event, int):
                    args["id"] = event
                else:
                    args["slug"] = event

                event = Event.objects.filter(**args).get()
                data["event_slug"] = event.slug

            except Exception:
                raise ValidationException(
                    translation(
                        lang,
                        en="Unable to find the given Event",
                        es="Imposible encontrar el Evento dado",
                        slug="event-not-found",
                    ),
                    code=400,
                )

        asset = data.get("asset", None)
        if asset is not None:
            try:
                args = {}
                if isinstance(asset, int):
                    args["id"] = asset
                else:
                    args["slug"] = asset

                asset = Asset.objects.filter(**args).get()
                data["asset_slug"] = asset.slug

            except Exception:
                raise ValidationException(
                    translation(
                        lang,
                        en="Unable to find the given Asset",
                        es="Imposible encontrar el Asset dado",
                        slug="asset-not-found",
                    ),
                    code=400,
                )

        conversion_info = data.get("conversion_info", None)
        validate_conversion_info(conversion_info, lang)

        return data

    def create(self, *args, **kwargs):
        instance = super().create(*args, **kwargs)

        if self.plan:
            self.plan.invites.add(instance)

        if self.course:
            self.course.invites.add(instance)

        # if self.user:
        #     tasks_activity.add_activity.delay(self.user.id,
        #                                       'invite_created',
        #                                       related_type='auth.UserInvite',
        #                                       related_id=instance.id)

        return instance

    def update(self, *args, **kwargs):
        instance = super().update(*args, **kwargs)

        if self.plan:
            self.plan.invites.add(instance)

        if self.course:
            self.course.invites.add(instance)

        return instance

    def get_access_token(self, obj: UserInvite):
        lang = self.context.get("lang", "en")

        if obj.status != "ACCEPTED":
            return None

        # Determine organization based on academy slug
        organization = "4geeks"  # default
        if obj.academy and obj.academy.slug == "learnpack":
            organization = "learnpack"

        # if should be created within the signal
        if not self.user:
            self.user = User.objects.filter(email=self.email).first()

        if not self.user:
            self.user = User(
                email=obj.email,
                username=obj.email,
                first_name=obj.first_name,
                last_name=obj.last_name,
                is_staff=False,
                is_active=True,
            )
            self.user.save()

            # create default settings for user
            settings = get_user_settings(self.user.id)
            settings.lang = lang
            settings.save()

            args = (obj.id,)
            verify_user_invite_email.delay(*args)

        self.instance.user = self.user
        self.instance.save()

        if getattr(self, "withhold_access_token", False):
            return None

        token, _ = Token.get_or_create(user=self.user, token_type="login")
        async_to_sync(sync_with_rigobot)(token.key, organization=organization)
        return token.key

    def get_plans(self, obj: UserInvite):
        from breathecode.payments.serializers import GetPlanSmallSerializer

        return GetPlanSmallSerializer(obj.plans.all(), many=True).data
