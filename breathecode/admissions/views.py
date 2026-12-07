import csv
import json
import logging
import math

import pytz
from adrf.decorators import api_view
from capyc.core.i18n import translation
from capyc.rest_framework.exceptions import ValidationException
from django.contrib.auth.models import AnonymousUser, User
from django.db.models import F, FloatField, Max, Q, Value
from django.http import HttpResponse
from django.shortcuts import render
from django.utils import timezone
from rest_framework import status
from rest_framework.decorators import permission_classes
from rest_framework.exceptions import ParseError, PermissionDenied, ValidationError
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from slugify import slugify

from breathecode.admissions import tasks
from breathecode.admissions.caches import CohortCache, CohortUserCache, SyllabusVersionCache, TeacherCache, UserCache
from breathecode.admissions.services.skills import get_syllabus_skills
from breathecode.authenticate.actions import get_user_language
from breathecode.authenticate.models import ProfileAcademy
from breathecode.configurable_settings import deep_merge_dict, extract_allowed_tree, is_path_allowed, iter_leaf_paths
from breathecode.utils import (
    APIViewExtensions,
    DatetimeInteger,
    GenerateLookupsMixin,
    HeaderLimitOffsetPagination,
    capable_of,
    localize_query,
)
from breathecode.utils.decorators import has_permission
from breathecode.utils.find_by_full_name import query_like_by_full_name
from breathecode.utils.views import render_message

from .actions import find_asset_on_json, resolve_syllabus_json, test_syllabus, update_asset_on_json
from .actions import academy_student_progress_report_rows
from .models import (
    DELETED,
    STUDENT,
    Academy,
    City,
    Cohort,
    CohortTimeSlot,
    CohortUser,
    Country,
    Syllabus,
    SyllabusSchedule,
    SyllabusScheduleTimeSlot,
    SyllabusVersion,
)
from .serializers import (
    AcademyPOSTSerializer,
    AcademyReportSerializer,
    AcademySerializer,
    CitySerializer,
    CohortPUTSerializer,
    CohortSerializer,
    CohortTimeSlotSerializer,
    CohortUserPUTSerializer,
    CohortUserSerializer,
    CountrySerializer,
    GetAcademyWithStatusSerializer,
    GetBigAcademySerializer,
    GetCohortSerializer,
    GETCohortTimeSlotSerializer,
    GetCohortUserPlansSerializer,
    GetCohortUserSerializer,
    GetCohortUserBigSerializer,
    GetCohortUserTasksSerializer,
    GetPublicCohortUserSerializer,
    GetSyllabusScheduleSerializer,
    GETSyllabusScheduleTimeSlotSerializer,
    GetSyllabusSerializer,
    GetSyllabusSmallSerializer,
    GetSyllabusVersionSerializer,
    GetTeacherAcademySmallSerializer,
    PublicCohortSerializer,
    SyllabusSchedulePUTSerializer,
    SyllabusScheduleSerializer,
    SyllabusScheduleTimeSlotSerializer,
    SyllabusSerializer,
    SyllabusVersionPutSerializer,
    SyllabusVersionSerializer,
    UserDJangoRestSerializer,
    UserMeSerializer,
)
from .utils import CohortLog

logger = logging.getLogger(__name__)


@api_view(["GET"])
@permission_classes([AllowAny])
def render_syllabus_preview(request, syllabus_id, version):

    syllabus_slug = None
    if not syllabus_id.isnumeric():
        syllabus_slug = syllabus_id
        syllabus_id = None

    syllabus_version = None
    if version == "latest":
        syllabus_version = (
            SyllabusVersion.objects.filter(
                Q(syllabus__id=syllabus_id) | Q(syllabus__slug=syllabus_slug),
            )
            .latest("created_at")
            .first()
        )
    else:
        syllabus_version = (
            SyllabusVersion.objects.filter(
                Q(syllabus__id=syllabus_id) | Q(syllabus__slug=syllabus_slug),
            )
            .filter(version=version)
            .first()
        )

    # Block DEPRECATED/DELETED unless explicitly requested via status param
    if syllabus_version is not None:
        requested_statuses_param = request.GET.get("status", None)
        requested_statuses = set()
        if requested_statuses_param is not None:
            requested_statuses = set(s.strip().upper() for s in requested_statuses_param.split(","))

        if syllabus_version.status in {"DEPRECATED", "DELETED"} and syllabus_version.status not in requested_statuses:
            return render_message(request, f"Syllabus Version {syllabus_id} {version} has been deprecated/deleted")

    if syllabus_version is None:
        return render_message(request, f"Syllabus Version {syllabus_id} {version} not found")

    payload = GetSyllabusVersionSerializer(syllabus_version).data
    response = render(
        request,
        "syllabus.html",
        {
            **payload,
            "code": json.dumps(payload["json"], indent=4),
            "theme": request.GET.get("theme", "light"),
            "plain": request.GET.get("plain", "false"),
        },
    )

    # Set Content-Security-Policy header
    response["Content-Security-Policy"] = "frame-ancestors 'self' https://learn.4geeks.com"

    return response


@api_view(["GET"])
@permission_classes([AllowAny])
def get_timezones(request, id=None):
    # timezones = [(x, x) for x in pytz.common_timezones]
    return Response(pytz.common_timezones)


@api_view(["GET"])
@permission_classes([AllowAny])
def get_countries(request):
    """Get all countries available in the system."""
    countries = Country.objects.all().order_by("name")
    serializer = CountrySerializer(countries, many=True)
    return Response(serializer.data)


@api_view(["GET"])
@permission_classes([AllowAny])
def get_cities(request):
    """Get all cities available in the system, optionally filtered by country."""
    cities = City.objects.all().select_related("country")

    # Filter by country code/id if provided (country uses code as primary key)
    country = request.GET.get("country")
    if country:
        cities = cities.filter(country__pk=country)

    cities = cities.order_by("name")
    serializer = CitySerializer(cities, many=True)
    return Response(serializer.data)


class AcademyListView(APIView):
    """
    List all academies or create a new academy.

    GET: List all academies (public)
    POST: Create a new academy (requires 'manage_organizations' permission)
    """

    permission_classes = [AllowAny]

    def get(self, request):
        """List all academies with optional filters."""
        items = Academy.objects.all()

        status_filter = request.GET.get("status")
        if status_filter:
            items = items.filter(status__in=status_filter.upper().split(","))

        academy_ids = request.GET.get("academy_id")
        if academy_ids:
            items = items.filter(id__in=academy_ids.split(","))

        serializer = AcademySerializer(items, many=True)
        return Response(serializer.data)

    @has_permission("manage_organizations")
    def post(self, request):
        """Create a new academy."""
        lang = get_user_language(request)

        serializer = AcademyPOSTSerializer(data=request.data, context={"request": request, "lang": lang})

        if serializer.is_valid():
            # Set the creator as the owner before saving
            # The academy_saved signal will automatically create ProfileAcademy with admin role
            academy = serializer.save(owner=request.user)

            # Return the created academy with the standard serializer
            response_serializer = GetBigAcademySerializer(academy)
            return Response(response_serializer.data, status=status.HTTP_201_CREATED)

        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


@api_view(["GET"])
@permission_classes([AllowAny])
def get_all_academies(request, id=None):
    items = Academy.objects.all()

    status = request.GET.get("status")
    if status:
        items = items.filter(status__in=status.upper().split(","))

    academy_ids = request.GET.get("academy_id")
    if academy_ids:
        items = items.filter(id__in=academy_ids.split(","))

    serializer = AcademySerializer(items, many=True)
    return Response(serializer.data)


@api_view(["GET"])
@permission_classes([AllowAny])
def get_single_academy(request, academy_id=None):
    item = Academy.objects.filter(id=academy_id).first()
    if item is None:
        raise ValidationException(f"Academy {academy_id} not found", slug="academy-not-found")

    serializer = GetBigAcademySerializer(item)
    return Response(serializer.data)


class AcademyTeacherView(APIView, GenerateLookupsMixin):
    """List all snippets, or create a new snippet."""

    extensions = APIViewExtensions(cache=TeacherCache, paginate=True)

    @capable_of("read_member")
    def get(self, request, academy_id):
        handler = self.extensions(request)

        cache = handler.cache.get()
        if cache is not None:
            return cache

        items = ProfileAcademy.objects.filter(
            academy__id=academy_id, role__slug__in=["teacher", "assistant", "geek_creator"]
        ).exclude(user__email__contains="@token.com")

        roles = request.GET.get("roles", None)
        if roles is not None:
            items = items.filter(role__slug__in=roles.split(","))

        _status = request.GET.get("status", None)
        if _status is not None:
            items = items.filter(status__iexact=_status)

        cohort_stage = request.GET.get("cohort_stage", None)
        no_sort = []
        if cohort_stage is not None:
            no_sort.append("cohort_stage")
            items = items.filter(user__cohortuser__cohort__stage__iexact=cohort_stage).distinct("user")

        like = request.GET.get("like", None)
        if like is not None:
            items = query_like_by_full_name(like=like, items=items)

        sort = request.GET.get("sort", None)
        if (sort is None or sort == "") and len(no_sort) == 0:
            sort = "-first_name"

        if len(no_sort) > 0 and sort:
            raise ValidationException(
                "No sorting allowed when following filters are applied: " + ",".join(no_sort), slug="no-sorting-allowed"
            )
        elif "latest_cohorts" in sort:
            items = items.annotate(latest_cohorts=Max("user__cohortuser__cohort__ending_date"))

        if sort is not None:
            items = items.order_by(sort)

        items = handler.queryset(items)
        serializer = GetTeacherAcademySmallSerializer(items, many=True)
        return handler.response(serializer.data)


@api_view(["POST"])
@permission_classes([AllowAny])
def handle_test_syllabus(request):
    try:
        ignore = request.GET.get("ignore", "")
        academy_id = request.GET.get("academy_id")
        syllabus_log = test_syllabus(
            request.data,
            validate_assets=True,
            ignore=ignore.lower().split(","),
            academy_id=int(academy_id) if academy_id and academy_id.isnumeric() else None,
        )
        return Response(syllabus_log.serialize(), status=syllabus_log.http_status())
    except Exception as e:
        return Response({"details": str(e)}, status=400)


@api_view(["GET"])
@permission_classes([AllowAny])
def get_public_syllabus(request, id=None):
    items = Syllabus.objects.filter(private=False)

    slug = request.GET.get("slug", None)
    if slug is not None:
        items = items.filter(slug__in=slug.split(","))

    like = request.GET.get("like", None)
    if like is not None:
        items = items.filter(Q(name__icontains=like) | Q(slug__icontains=slugify(like)))

    serializer = GetSyllabusSmallSerializer(items, many=True)
    return Response(serializer.data)


class PublicCohortView(APIView):
    permission_classes = [AllowAny]
    extensions = APIViewExtensions(cache=CohortCache, paginate=True, sort="-kickoff_date")

    def get(self, request, id=None):
        handler = self.extensions(request)

        cache = handler.cache.get()
        if cache is not None:
            return cache

        items = Cohort.objects.filter(private=False).select_related("syllabus_version__syllabus")

        items = items.annotate(
            longitude=Value(None, output_field=FloatField()), latitude=Value(None, output_field=FloatField())
        )

        upcoming = request.GET.get("upcoming", None)
        if upcoming == "true":
            now = timezone.now()
            items = items.filter(Q(kickoff_date__gte=now) | Q(never_ends=True))
        elif upcoming == "false":
            now = timezone.now()
            items = items.filter(kickoff_date__lt=now, never_ends=False)

        never_ends = request.GET.get("never_ends", None)
        if never_ends == "false":
            items = items.filter(never_ends=False)

        academy = request.GET.get("academy", None)
        if academy is not None:
            items = items.filter(academy__slug__in=academy.split(","))

        location = request.GET.get("location", None)
        if location is not None:
            items = items.filter(academy__slug__in=location.split(","))

        ids = request.GET.get("id", None)
        if ids is not None:
            items = items.filter(id__in=ids.split(","))

        slugs = request.GET.get("slug", None)
        if slugs is not None:
            items = items.filter(slug__in=slugs.split(","))

        stage = request.GET.get("stage")
        if stage:
            items = items.filter(stage__in=stage.upper().split(","))
        else:
            items = items.exclude(stage="DELETED")

        if coordinates := request.GET.get("coordinates", ""):
            try:
                latitude, longitude = coordinates.split(",")
                latitude = float(latitude)
                longitude = float(longitude)
            except Exception:
                raise ValidationException("Bad coordinates, the format is latitude,longitude", slug="bad-coordinates")

            if latitude > 90 or latitude < -90:
                raise ValidationException("Bad latitude", slug="bad-latitude")

            if longitude > 180 or longitude < -180:
                raise ValidationException("Bad longitude", slug="bad-longitude")

            items = items.annotate(longitude=Value(longitude, FloatField()), latitude=Value(latitude, FloatField()))

        saas = request.GET.get("saas", "").lower()
        if saas == "true":
            items = items.filter(academy__available_as_saas=True)

        elif saas == "false":
            items = items.filter(academy__available_as_saas=False)

        syllabus_slug = request.GET.get("syllabus_slug", "")
        if syllabus_slug:
            items = items.filter(syllabus_version__syllabus__slug__in=syllabus_slug.split(","))

        syllabus_slug_like = request.GET.get("syllabus_slug_like", "")
        if syllabus_slug_like:
            items = items.filter(syllabus_version__syllabus__slug__icontains=slugify(syllabus_slug_like))

        # Filter by syllabus version number (comma-separated)
        syllabus_version = request.GET.get("syllabus_version", None)
        if syllabus_version is not None:
            try:
                versions = [int(x.strip()) for x in syllabus_version.split(",")]
                items = items.filter(syllabus_version__version__in=versions)
            except ValueError:
                raise ValidationException(
                    "Invalid syllabus_version format. Must be comma-separated integers.",
                    slug="invalid-syllabus-version-format",
                )

        plan = request.GET.get("plan", "")
        if plan == "true":
            items = items.filter(academy__main_currency__isnull=False, cohortset__isnull=False).distinct()

        elif plan == "false":
            items = items.filter().exclude(cohortset__isnull=True).distinct()

        elif plan:
            kwargs = {}

            if isinstance(plan, int) or plan.isnumeric():
                kwargs["cohortset__plan__id"] = plan
            else:
                kwargs["cohortset__plan__slug"] = plan

            items = items.filter(**kwargs).distinct()

        items = handler.queryset(items)
        serializer = PublicCohortSerializer(items, many=True)
        data = sorted(serializer.data, key=lambda x: x["distance"] or float("inf")) if coordinates else serializer.data

        return handler.response(data)


class AcademyReportView(APIView):

    @capable_of("academy_reporting")
    def get(self, request, academy_id=None):

        academy = Academy.objects.filter(id=academy_id).first()
        if academy is None:
            raise ValidationError("Academy not found", slug="academy-not-found")

        users = AcademyReportSerializer(academy)
        return Response(users.data)


class AcademyReportCSVView(APIView):
    """
    Academy student progress report in CSV format.

    Output columns:
    - course_name
    - student_full_name
    - student_email
    - enrollment_date
    - student_start_date
    - status (not_started / in_progress / completed / withdrawn)
    - progress_percentage (0-100)
    - completion_date
    - certificate_url
    - comments
    """

    @capable_of("academy_reporting")
    def get(self, request, academy_id=None):
        lang = get_user_language(request)

        academy = Academy.objects.filter(id=academy_id).first()
        if academy is None:
            raise ValidationException(
                translation(
                    lang,
                    en=f"Academy {academy_id} not found",
                    es=f"Academia {academy_id} no encontrada",
                    slug="academy-not-found",
                ),
                slug="academy-not-found",
            )

        response = HttpResponse(content_type="text/csv")
        response["Content-Disposition"] = 'attachment; filename="academy_report.csv"'
        writer = csv.writer(response)
        writer.writerow(
            [
                "course_name",
                "student_full_name",
                "student_email",
                "enrollment_date",
                "student_start_date",
                "status",
                "progress_percentage",
                "completion_date",
                "certificate_url",
                "comments",
            ]
        )

        for row in academy_student_progress_report_rows(academy, lang=lang):
            writer.writerow(row)

        return response


class AcademyCohortReportCSVView(APIView):
    """
    Cohort student report in CSV format (same schema as admissions/report.csv).

    It is intended for integrations that need the report split by cohort.
    """

    @capable_of("academy_reporting")
    def get(self, request, cohort_id: int, academy_id: int):
        lang = get_user_language(request)

        academy = Academy.objects.filter(id=academy_id).first()
        if academy is None:
            raise ValidationException(
                translation(
                    lang,
                    en=f"Academy {academy_id} not found",
                    es=f"Academia {academy_id} no encontrada",
                    slug="academy-not-found",
                ),
                slug="academy-not-found",
            )

        cohort = Cohort.objects.filter(id=cohort_id, academy__id=academy_id).first()
        if cohort is None:
            raise ValidationException(
                translation(
                    lang,
                    en="Cohort not found on this academy",
                    es="Cohorte no encontrada en esta academia",
                    slug="cohort-not-found",
                ),
                code=404,
                slug="cohort-not-found",
            )

        include_micro_cohorts = request.query_params.get("include_micro_cohorts", "false").lower() == "true"

        response = HttpResponse(content_type="text/csv")
        response["Content-Disposition"] = f'attachment; filename="cohort_{cohort.slug}_report.csv"'

        writer = csv.writer(response)
        writer.writerow(
            [
                "course_name",
                "student_full_name",
                "student_email",
                "enrollment_date",
                "student_start_date",
                "status",
                "progress_percentage",
                "completion_date",
                "certificate_url",
                "comments",
            ]
        )

        for row in academy_student_progress_report_rows(
            academy, lang=lang, cohort=cohort, include_micro_cohorts=include_micro_cohorts
        ):
            writer.writerow(row)

        return response


class AcademyActivateView(APIView):

    @capable_of("academy_activate")
    def put(self, request, academy_id=None):

        academy = Academy.objects.filter(id=academy_id).first()

        academy.status = "ACTIVE"
        academy.save()

        serializer = GetAcademyWithStatusSerializer(academy)
        return Response(serializer.data)


class UserMeView(APIView):
    extensions = APIViewExtensions(cache=UserCache, cache_per_user=True)

    def get(self, request, format=None):
        handler = self.extensions(request)

        cache = handler.cache.get()
        if cache is not None:
            return cache

        try:
            if isinstance(request.user, AnonymousUser):
                raise PermissionDenied("There is not user")

        except User.DoesNotExist:
            raise PermissionDenied("You don't have a user")

        serializer = UserMeSerializer(request.user)
        return handler.response(serializer.data)


# Create your views here.


class AcademyView(APIView):
    """List all snippets, or create a new snippet."""

    @capable_of("read_my_academy")
    def get(self, request, format=None, academy_id=None):
        item = Academy.objects.get(id=academy_id)
        serializer = GetBigAcademySerializer(item)
        return Response(serializer.data)

    @capable_of("crud_my_academy")
    def put(self, request, format=None, academy_id=None):
        academy = Academy.objects.get(id=academy_id)
        data = {}

        for key in request.data:
            data[key] = request.data.get(key)

        serializer = AcademySerializer(academy, data=data, partial=True)
        if serializer.is_valid():
            serializer.save()
            # Return full academy data with nested objects for consistency with GET
            response_serializer = GetBigAcademySerializer(academy)
            return Response(response_serializer.data, status=status.HTTP_200_OK)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class AcademyFeatureACLView(APIView):
    """
    Configure per-academy allowlist of academy_features that can be edited by specific academy roles.

    This endpoint is intended for System Admins only (capability: manage_academy_flags).
    Currently only supports configuring the allowlist for the `country_manager` role.
    """

    @capable_of("manage_academy_flags")
    def put(self, request, format=None, academy_id=None):
        academy = Academy.objects.get(id=academy_id)

        editable_paths = request.data.get("editable_paths", None)
        if not isinstance(editable_paths, list) or not all(isinstance(x, str) for x in editable_paths):
            raise ValidationException(
                translation(
                    en="editable_paths must be a list of strings",
                    es="editable_paths debe ser una lista de strings",
                ),
                slug="invalid-editable-paths",
                code=400,
            )

        merged = academy.get_academy_features()
        merged.setdefault("acl", {}).setdefault("editable_paths_by_role", {})["country_manager"] = editable_paths

        academy.academy_features = merged
        academy.save(update_fields=["academy_features"])

        return Response({"acl": merged.get("acl")}, status=status.HTTP_200_OK)


class AcademyFeaturesView(APIView):
    """
    Patch academy_features with per-role allowlist enforcement.

    - System Admins (capability: manage_academy_flags) can patch any academy_features key.
    - Academy Admins (`country_manager`) can patch only paths enabled by System Admin in:
      academy_features.acl.editable_paths_by_role.country_manager
    """

    @capable_of("crud_my_academy")
    def patch(self, request, format=None, academy_id=None):
        academy = Academy.objects.get(id=academy_id)

        if not isinstance(request.data, dict):
            raise ValidationException(
                translation(
                    en="Payload must be a JSON object",
                    es="El payload debe ser un objeto JSON",
                ),
                slug="invalid-payload",
                code=400,
            )

        patch_data = request.data
        changed_paths = list(iter_leaf_paths(patch_data))

        # Determine if the user is a System Admin for this academy by capability
        is_system_admin = ProfileAcademy.objects.filter(
            user=request.user.id,
            academy__id=academy_id,
            role__capabilities__slug="manage_academy_flags",
        ).exists()

        allowed_paths = []
        if not is_system_admin:
            profile = ProfileAcademy.objects.filter(user=request.user.id, academy__id=academy_id).first()
            role_slug = profile.role.slug if profile and profile.role else None

            if role_slug != "country_manager":
                raise ValidationException(
                    translation(
                        en="You are not allowed to edit academy features",
                        es="No tienes permisos para editar los academy features",
                    ),
                    slug="academy-features-not-allowed",
                    code=403,
                )

            cfg = academy.get_academy_features()
            allowed_paths = ((cfg.get("acl") or {}).get("editable_paths_by_role") or {}).get("country_manager") or []

            # Always forbid editing ACL itself for non-system admins
            for path in changed_paths:
                if path.startswith("acl"):
                    raise ValidationException(
                        translation(
                            en="You cannot edit ACL settings",
                            es="No puedes editar la configuración de ACL",
                        ),
                        slug="acl-not-editable",
                        code=403,
                    )

                if not is_path_allowed(path, allowed_paths):
                    raise ValidationException(
                        translation(
                            en=f"You are not allowed to edit '{path}'",
                            es=f"No tienes permisos para editar '{path}'",
                        ),
                        slug="academy-feature-path-not-allowed",
                        code=403,
                    )

        merged = deep_merge_dict(academy.get_academy_features(), patch_data)
        academy.academy_features = merged
        academy.save(update_fields=["academy_features"])

        result = academy.get_academy_features()

        if not is_system_admin:
            allowed_paths = [p for p in allowed_paths if isinstance(p, str) and not p.startswith("acl")]
            result = extract_allowed_tree(result, allowed_paths)
            result.pop("acl", None)

        return Response({"academy_features": result}, status=status.HTTP_200_OK)

    @capable_of("read_my_academy")
    def get(self, request, format=None, academy_id=None):
        academy = Academy.objects.get(id=academy_id)
        cfg = academy.get_academy_features()

        is_system_admin = ProfileAcademy.objects.filter(
            user=request.user.id,
            academy__id=academy_id,
            role__capabilities__slug="manage_academy_flags",
        ).exists()

        if is_system_admin:
            return Response({"academy_features": cfg}, status=status.HTTP_200_OK)

        profile = ProfileAcademy.objects.filter(user=request.user.id, academy__id=academy_id).first()
        role_slug = profile.role.slug if profile and profile.role else None

        if role_slug != "country_manager":
            raise ValidationException(
                translation(
                    en="You are not allowed to read academy features",
                    es="No tienes permisos para leer los academy features",
                ),
                slug="academy-features-not-allowed",
                code=403,
            )

        allowed_paths = ((cfg.get("acl") or {}).get("editable_paths_by_role") or {}).get("country_manager") or []
        allowed_paths = [p for p in allowed_paths if isinstance(p, str) and not p.startswith("acl")]

        filtered = extract_allowed_tree(cfg, allowed_paths)
        # Never expose ACL to non-system admins (even if misconfigured)
        filtered.pop("acl", None)

        return Response({"academy_features": filtered}, status=status.HTTP_200_OK)


class UserView(APIView):
    permission_classes = [IsAuthenticated]

    def put(self, request):
        serializer = UserDJangoRestSerializer(request.user, data=request.data, context={"request": request})
        if serializer.is_valid():
            serializer.save()
            return Response(serializer.data, status=status.HTTP_200_OK)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class CohortUserView(APIView, GenerateLookupsMixin):
    """List all snippets, or create a new snippet."""

    extensions = APIViewExtensions(cache=CohortUserCache, paginate=True)

    def get(self, request):

        handler = self.extensions(request)

        cache = handler.cache.get()
        if cache is not None:
            return cache

        items = CohortUser.objects.all()

        roles = request.GET.get("roles", None)
        if roles is not None:
            items = items.filter(role__in=roles.upper().split(","))

        finantial_status = request.GET.get("finantial_status", None)
        if finantial_status is not None:
            items = items.filter(finantial_status__in=finantial_status.upper().split(","))

        educational_status = request.GET.get("educational_status", None)
        if educational_status is not None:
            items = items.filter(educational_status__in=educational_status.upper().split(","))

        academy = request.GET.get("academy", None)
        if academy is not None:
            items = items.filter(cohort__academy__slug__in=academy.lower().split(","))

        cohorts = request.GET.get("cohorts", None)
        if cohorts is not None:
            items = items.filter(cohort__slug__in=cohorts.split(","))

        users = request.GET.get("users", None)
        if users is not None:
            items = items.filter(user__id__in=users.split(","))

        items = handler.queryset(items)
        serializer = GetCohortUserSerializer(items, many=True)
        return handler.response(serializer.data)

    def post(self, request, cohort_id=None, user_id=None):

        def validate_data(data):
            if user_id:
                data["user"] = user_id

            if cohort_id:
                data["cohort"] = cohort_id

            try:
                data["user"] = int(data["user"])
            except Exception:
                ...

            try:
                data["cohort"] = int(data["cohort"])
            except Exception:
                ...

            if "user" not in data or "cohort" not in data:
                raise ValidationException("Missing cohort or user in the request", code=400)

            if not User.objects.filter(id=int(data["user"])).exists():
                raise ValidationException("User not found", code=400)

            if not Cohort.objects.filter(id=int(data["cohort"])).exists():
                raise ValidationException("Cohort not found", code=400)

            return data

        many = isinstance(request.data, list)
        context = {
            "request": request,
            "index": -1,
        }

        data = [validate_data(data) for data in request.data] if many else validate_data(request.data)

        serializer = CohortUserSerializer(data=data, context=context, many=many)
        if serializer.is_valid():
            instance = serializer.save()
            serializer = GetCohortUserSerializer(instance, many=many)

            return Response(serializer.data, status=status.HTTP_201_CREATED)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    def put(self, request, cohort_id=None, user_id=None):

        def validate_data(data, many):
            validate_data.__dict__["index"] += 1
            instance = None

            if user_id:
                data["user"] = user_id

            if cohort_id:
                data["cohort"] = cohort_id

            if "user" not in data and "cohort" not in data and "id" not in data:
                raise ValidationException("Missing cohort_id, user_id and id", code=400)

            id = data.get("id")

            if isinstance(id, int) and (instance := CohortUser.objects.filter(id=id).first()):
                data["id"] = instance.id
                data["cohort"] = instance.cohort.id
                data["user"] = instance.user.id
                return data, instance

            user = data.get("user")
            cohort = data.get("cohort")

            if not id:
                try:
                    user = int(user)
                    data["user"] = user
                except Exception:
                    raise ValidationException("invalid user_id", code=400)

                try:
                    cohort = int(cohort)
                    data["cohort"] = cohort
                except Exception:
                    raise ValidationException("invalid cohort_id", code=400)

            if instance := CohortUser.objects.filter(cohort__id=cohort, user__id=user).first():
                data["id"] = instance.id
                data["cohort"] = instance.cohort.id
                data["user"] = instance.user.id
                return data, instance

            message = "Cannot determine CohortUser"

            if many:
                message += f" in index {validate_data.__dict__['index']}"

            # many
            raise ValidationException(message)

        validate_data.__dict__["index"] = -1

        many = isinstance(request.data, list)
        context = {
            "request": request,
            "index": -1,
        }

        if many:
            data = []
            # instance = []
            instance = CohortUser.objects.none()

            for c in request.data:
                p1, p2 = validate_data(c, many)

                data.append(p1)
                # instance.append(p2)
                instance |= CohortUser.objects.filter(id=p2.id)

        else:
            data, instance = validate_data(request.data, many)

        serializer = CohortUserPUTSerializer(instance, data=data, context=context, many=many)
        if serializer.is_valid():
            instance = serializer.save()
            serializer = GetCohortUserSerializer(instance, many=many)

            return Response(serializer.data, status=status.HTTP_200_OK)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    def delete(self, request, cohort_id=None, user_id=None):
        lookups = self.generate_lookups(request, many_fields=["id"])

        if lookups and (user_id or cohort_id):
            raise ValidationException(
                "user_id or cohort_id was provided in url " "in bulk mode request, use querystring style instead",
                code=400,
            )

        academy_ids = ProfileAcademy.objects.filter(user=request.user).values_list("academy__id", flat=True)

        if lookups:
            items = CohortUser.objects.filter(**lookups, cohort__academy__id__in=academy_ids)

            for item in items:
                item.delete()

            return Response(None, status=status.HTTP_204_NO_CONTENT)

        if cohort_id is None or user_id is None:
            raise ValidationException("Missing user_id or cohort_id", code=400)

        cu = CohortUser.objects.filter(
            user__id=user_id, cohort__id=cohort_id, cohort__academy__id__in=academy_ids
        ).first()
        if cu is None:
            raise ValidationException("Specified cohort and user could not be found")

        cu.delete()
        return Response(None, status=status.HTTP_204_NO_CONTENT)


class AcademyCohortUserView(APIView, GenerateLookupsMixin):
    extensions = APIViewExtensions(cache=CohortUserCache, paginate=True)

    @capable_of("read_all_cohort")
    def get(self, request, format=None, cohort_id=None, user_id=None, cohort_user_id=None, academy_id=None):

        handler = self.extensions(request)

        cache = handler.cache.get()
        if cache is not None:
            return cache

        skip_completion = request.GET.get("completion", "").strip().lower() in {"0", "false"}

        # Handle direct cohort_user_id lookup
        if cohort_user_id is not None:
            item = (
                CohortUser.objects.filter(id=cohort_user_id, cohort__academy__id=academy_id)
                .select_related("cohort", "user")
                .first()
            )
            if item is None:
                raise ValidationException("Cohort user not found", 404)

            if skip_completion:
                item._skip_completion = True
            serializer = GetCohortUserBigSerializer(item, many=False)
            return Response(serializer.data)

        if user_id is not None:
            item = (
                CohortUser.objects.filter(cohort__academy__id=academy_id, user__id=user_id, cohort__id=cohort_id)
                .select_related("cohort", "user", "source_macro_cohort")
                .first()
            )
            if item is None:
                raise ValidationException("Cohort user not found", 404)
            tasks = request.GET.get("tasks", None)
            if skip_completion:
                item._skip_completion = True
            if tasks is not None and tasks == "True":
                serializer = GetCohortUserTasksSerializer(item, many=False)
            else:
                serializer = GetCohortUserSerializer(item, many=False)
            return Response(serializer.data)

        items = CohortUser.objects.filter(cohort__academy__id=academy_id)

        try:
            roles = request.GET.get("roles", None)
            if roles is not None:
                items = items.filter(role__in=roles.upper().split(","))

            finantial_status = request.GET.get("finantial_status", None)
            if finantial_status is not None:
                items = items.filter(finantial_status__in=finantial_status.upper().split(","))

            educational_status = request.GET.get("educational_status", None)
            if educational_status is not None:
                items = items.filter(educational_status__in=educational_status.upper().split(","))

            cohorts = request.GET.get("cohorts", None)
            if cohorts is not None:
                items = items.filter(cohort__slug__in=cohorts.split(","))

            watching = request.GET.get("watching", None)
            if watching is not None:
                items = items.filter(watching=watching.lower() == "true")

            if "cohort" in self.request.GET:
                param = self.request.GET.get("cohort")
                items = items.filter(cohort__name__icontains=param)

            like = request.GET.get("like", None)
            if like is not None:
                items = query_like_by_full_name(like=like, items=items, prefix="user__")

            syllabus = request.GET.get("syllabus", None)
            if syllabus is not None:
                items = items.filter(cohort__syllabus_version__syllabus__slug__in=syllabus.split(","))

            distinct = request.GET.get("distinct", None)
            if distinct is not None and distinct == "true":
                ids = items.distinct("user__id").order_by("user__id").values_list("id", flat=True)
                items = items.filter(id__in=ids)

            users = request.GET.get("users", None)
            if users is not None:
                items = items.filter(user__id__in=users.split(","))

            items = items.order_by(request.GET.get("sort", "-created_at"))

        except Exception as e:
            raise ValidationException(str(e), 400)

        tasks = request.GET.get("tasks", None)

        plans = request.GET.get("plans", None)
        items = handler.queryset(items)
        if skip_completion:
            items = list(items)
            for row in items:
                row._skip_completion = True

        if plans is not None:
            serializer = GetCohortUserPlansSerializer(items, many=True)
        elif tasks is not None:
            serializer = GetCohortUserTasksSerializer(items, many=True)
        else:
            serializer = GetCohortUserSerializer(items, many=True)

        return handler.response(serializer.data)

    @capable_of("crud_cohort")
    def post(self, request, cohort_id=None, academy_id=None, user_id=None):

        def validate_data(data):
            if user_id:
                data["user"] = user_id

            if cohort_id:
                data["cohort"] = cohort_id

            if "user" not in data or "cohort" not in data:
                raise ValidationException("Missing cohort_id or user_id", code=400)

            if not isinstance(data["user"], int) or not User.objects.filter(id=int(data["user"])).exists():
                raise ValidationException("invalid user_id", code=400)

            if not isinstance(data["cohort"], int) or not Cohort.objects.filter(id=int(data["cohort"])).exists():
                raise ValidationException("invalid cohort_id", code=400)

            return data

        many = isinstance(request.data, list)
        context = {
            "request": request,
            "index": -1,
            "skip_pending_tasks_on_graduation": True,
        }

        data = [validate_data(data) for data in request.data] if many else validate_data(request.data)

        serializer = CohortUserSerializer(data=data, context=context, many=many)
        if serializer.is_valid():
            instance = serializer.save()
            serializer = GetCohortUserSerializer(instance, many=many)

            return Response(serializer.data, status=status.HTTP_201_CREATED)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    @capable_of("crud_cohort")
    def put(self, request, cohort_id=None, user_id=None, academy_id=None):

        def validate_data(data, many):
            validate_data.__dict__["index"] += 1
            instance = None

            if user_id:
                data["user"] = user_id

            if cohort_id:
                data["cohort"] = cohort_id

            if "user" not in data and "cohort" not in data and "id" not in data:
                raise ValidationException("Missing cohort_id, user_id and id", code=400)

            id = data.get("id")

            if isinstance(id, int) and (instance := CohortUser.objects.filter(id=id).first()):
                data["id"] = instance.id
                data["cohort"] = instance.cohort.id
                data["user"] = instance.user.id
                return data, instance

            user = data.get("user")
            cohort = data.get("cohort")

            if not id:
                try:
                    user = int(user)
                    data["user"] = user
                except Exception:
                    raise ValidationException("invalid user_id", code=400)

                try:
                    cohort = int(cohort)
                    data["cohort"] = cohort
                except Exception:
                    raise ValidationException("invalid cohort_id", code=400)

            if instance := CohortUser.objects.filter(cohort__id=cohort, user__id=user).first():
                data["id"] = instance.id
                data["cohort"] = instance.cohort.id
                data["user"] = instance.user.id
                return data, instance

            message = "Cannot determine CohortUser"

            if many:
                message += f" in index {validate_data.__dict__['index']}"

            # many
            raise ValidationException(message)

        validate_data.__dict__["index"] = -1

        many = isinstance(request.data, list)
        context = {
            "request": request,
            "index": -1,
            "skip_pending_tasks_on_graduation": True,
        }

        if many:
            data = []
            # instance = []
            instance = CohortUser.objects.none()

            for c in request.data:
                p1, p2 = validate_data(c, many)

                data.append(p1)
                # instance.append(p2)
                instance |= CohortUser.objects.filter(id=p2.id)

        else:
            data, instance = validate_data(request.data, many)

        serializer = CohortUserPUTSerializer(instance, data=data, context=context, many=many)
        if serializer.is_valid():
            instance = serializer.save()
            serializer = GetCohortUserSerializer(instance, many=many)

            return Response(serializer.data, status=status.HTTP_200_OK)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    @capable_of("crud_cohort")
    def delete(self, request, cohort_id=None, user_id=None, academy_id=None):
        lookups = self.generate_lookups(request, many_fields=["id"])

        if lookups and (user_id or cohort_id):
            raise ValidationException(
                "user_id or cohort_id was provided in url " "in bulk mode request, use querystring style instead",
                code=400,
            )

        if lookups:
            items = CohortUser.objects.filter(**lookups, cohort__academy__id__in=academy_id)

            for item in items:
                item.delete()

            return Response(None, status=status.HTTP_204_NO_CONTENT)

        if cohort_id is None or user_id is None:
            raise ValidationException("Missing user_id or cohort_id", code=400)

        cu = CohortUser.objects.filter(
            user__id=user_id, cohort__id=cohort_id, cohort__academy__id__in=academy_id
        ).first()
        if cu is None:
            raise ValidationException("Specified cohort and user could not be found")

        cu.delete()
        return Response(None, status=status.HTTP_204_NO_CONTENT)


class AcademyCohortTimeSlotView(APIView, GenerateLookupsMixin):

    @capable_of("read_all_cohort")
    def get(self, request, cohort_id=None, timeslot_id=None, academy_id=None):

        if timeslot_id is not None:
            item = CohortTimeSlot.objects.filter(
                cohort__academy__id=academy_id, cohort__id=cohort_id, id=timeslot_id
            ).first()

            if item is None:
                raise ValidationException("Time slot not found", 404, slug="time-slot-not-found")

            serializer = GETCohortTimeSlotSerializer(item, many=False)
            return Response(serializer.data)

        items = CohortTimeSlot.objects.filter(cohort__academy__id=academy_id, cohort__id=cohort_id)

        recurrency_type = request.GET.get("recurrency_type")
        if recurrency_type:
            items = items.filter(recurrency_type__in=recurrency_type.upper().split(","))

        serializer = GETCohortTimeSlotSerializer(items, many=True)
        return Response(serializer.data)

    @capable_of("crud_cohort")
    def post(self, request, cohort_id=None, academy_id=None):
        if "cohort" in request.data or "cohort_id" in request.data:
            raise ValidationException("Cohort can't be passed in the body", 400, slug="cohort-in-body")

        cohort = Cohort.objects.filter(id=cohort_id, academy__id=academy_id).first()

        if cohort_id and not cohort:
            raise ValidationException("Cohort not found", 404, slug="cohort-not-found")

        timezone = Academy.objects.filter(id=academy_id).values_list("timezone", flat=True).first()
        if not timezone:
            raise ValidationException("Academy doesn't have a timezone assigned", slug="academy-without-timezone")

        data = {
            **request.data,
            "cohort": cohort.id,
            "timezone": timezone,
        }

        if "starting_at" in data:
            data["starting_at"] = DatetimeInteger.from_iso_string(timezone, data["starting_at"])

        if "ending_at" in data:
            data["ending_at"] = DatetimeInteger.from_iso_string(timezone, data["ending_at"])

        serializer = CohortTimeSlotSerializer(data=data, many=False)
        if serializer.is_valid():
            serializer.save()
            return Response(serializer.data, status=status.HTTP_201_CREATED)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    @capable_of("crud_cohort")
    def put(self, request, cohort_id=None, timeslot_id=None, academy_id=None):
        if "cohort" in request.data or "cohort_id" in request.data:
            raise ValidationException("Cohort can't be passed in the body", 400)

        cohort = Cohort.objects.filter(id=cohort_id, academy__id=academy_id).first()

        if cohort_id and not cohort:
            raise ValidationException("Cohort not found", 404, slug="cohort-not-found")

        item = CohortTimeSlot.objects.filter(
            cohort__academy__id=academy_id, cohort__id=cohort_id, id=timeslot_id
        ).first()

        if not item:
            raise ValidationException("Time slot not found", 404, slug="time-slot-not-found")

        timezone = cohort.timezone or Academy.objects.filter(id=academy_id).values_list("timezone", flat=True).first()
        if not timezone:
            raise ValidationException("Academy doesn't have a timezone assigned", slug="academy-without-timezone")

        # Extract force_generation flag before preparing data
        force_generation = request.data.pop("force_generation", False)

        data = {
            **request.data,
            "id": timeslot_id,
            "cohort": cohort.id,
            "timezone": timezone,
        }

        if "starting_at" in data:
            data["starting_at"] = DatetimeInteger.from_iso_string(timezone, data["starting_at"])

        if "ending_at" in data:
            data["ending_at"] = DatetimeInteger.from_iso_string(timezone, data["ending_at"])

        # Set temporary attribute before saving
        item._force_generation = force_generation

        serializer = CohortTimeSlotSerializer(item, data=data)
        if serializer.is_valid():
            serializer.save()
            # Clear the attribute after save
            if hasattr(item, "_force_generation"):
                delattr(item, "_force_generation")
            return Response(serializer.data, status=status.HTTP_200_OK)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    @capable_of("crud_cohort")
    def delete(self, request, cohort_id=None, timeslot_id=None, academy_id=None):
        item = CohortTimeSlot.objects.filter(
            cohort__academy__id=academy_id, cohort__id=cohort_id, id=timeslot_id
        ).first()

        if not item:
            raise ValidationException("Time slot not found", 404, slug="time-slot-not-found")

        item.delete()

        return Response(None, status=status.HTTP_204_NO_CONTENT)


class AcademyCohortTimeSlotLiveClassesView(APIView):
    @capable_of("crud_cohort")
    def delete(self, request, cohort_id=None, timeslot_id=None, academy_id=None):
        from breathecode.events.models import LiveClass

        lang = get_user_language(request)

        # Validate timeslot exists and belongs to academy/cohort
        timeslot = CohortTimeSlot.objects.filter(
            cohort__academy__id=academy_id, cohort__id=cohort_id, id=timeslot_id
        ).first()

        if not timeslot:
            raise ValidationException(
                translation(
                    lang,
                    en="Time slot not found",
                    es="Horario no encontrado",
                    slug="time-slot-not-found",
                ),
                404,
            )

        # Delete all live classes associated with this timeslot
        deleted_count, _ = LiveClass.objects.filter(cohort_time_slot=timeslot).delete()

        return Response({"deleted": deleted_count}, status=status.HTTP_200_OK)


class AcademySyncCohortTimeSlotView(APIView, GenerateLookupsMixin):

    @capable_of("crud_cohort")
    def post(self, request, academy_id=None):
        cohort_ids = request.GET.get("cohort", "")
        if not cohort_ids:
            raise ValidationException("Missing cohort in querystring", 400, slug="missing-cohort-in-querystring")

        cohort_ids = cohort_ids.split(",")
        cohorts = Cohort.objects.filter(id__in=cohort_ids)

        if len(cohorts) != len(cohort_ids):
            raise ValidationException("Cohort not found", 404, slug="cohort-not-found")

        for cohort in cohorts:
            if not cohort.schedule:
                raise ValidationException("Cohort doesn't have any schedule", 400, slug="cohort-without-specialty-mode")

        academy = Academy.objects.filter(id=academy_id).first()
        if not academy.timezone:
            raise ValidationException("Academy doesn't have any timezone assigned", slug="without-timezone")

        CohortTimeSlot.objects.filter(cohort__id__in=cohort_ids).delete()

        data = []
        for cohort in cohorts:
            schedule_id = cohort.schedule.id
            syllabus_schedule_timeslots = SyllabusScheduleTimeSlot.objects.filter(
                schedule__academy__id=academy_id, schedule__id=schedule_id
            )

            for syllabus_schedule_timeslot in syllabus_schedule_timeslots:
                data.append(
                    {
                        "cohort": cohort.id,
                        "starting_at": syllabus_schedule_timeslot.starting_at,
                        "ending_at": syllabus_schedule_timeslot.ending_at,
                        "recurrent": syllabus_schedule_timeslot.recurrent,
                        "recurrency_type": syllabus_schedule_timeslot.recurrency_type,
                        "timezone": cohort.timezone or academy.timezone,
                    }
                )

        serializer = CohortTimeSlotSerializer(data=data, many=True)
        if serializer.is_valid():
            serializer.save()
            return Response(serializer.data, status=status.HTTP_201_CREATED)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class AcademySyllabusScheduleTimeSlotView(APIView, GenerateLookupsMixin):

    @capable_of("read_certificate")
    def get(self, request, schedule_id=None, timeslot_id=None, academy_id=None):
        if timeslot_id:
            item = SyllabusScheduleTimeSlot.objects.filter(
                schedule__academy__id=academy_id, schedule__id=schedule_id, id=timeslot_id
            ).first()

            if item is None:
                raise ValidationException("Time slot not found", 404, slug="time-slot-not-found")

            serializer = GETSyllabusScheduleTimeSlotSerializer(item, many=False)
            return Response(serializer.data)

        items = SyllabusScheduleTimeSlot.objects.filter(schedule__academy__id=academy_id, schedule__id=schedule_id)

        recurrency_type = request.GET.get("recurrency_type")
        if recurrency_type:
            items = items.filter(recurrency_type__in=recurrency_type.upper().split(","))

        serializer = GETSyllabusScheduleTimeSlotSerializer(items, many=True)
        return Response(serializer.data)

    @capable_of("crud_cohort")
    def post(self, request, schedule_id=None, academy_id=None):
        if "certificate" in request.data or "certificate_id" in request.data or "schedule" in request.data:
            raise ValidationException("Schedule can't be passed in the body", 400, slug="schedule-in-body")

        syllabus_schedule = SyllabusSchedule.objects.filter(id=schedule_id, academy__id=academy_id).first()

        if schedule_id and not syllabus_schedule:
            raise ValidationException("Schedule not found", 404, slug="certificate-not-found")

        timezone = Academy.objects.filter(id=academy_id).values_list("timezone", flat=True).first()
        if not timezone:
            raise ValidationException("Academy doesn't have a timezone assigned", slug="academy-without-timezone")

        data = {
            **request.data,
            "academy": academy_id,
            "schedule": syllabus_schedule.id,
            "timezone": timezone,
        }

        if "starting_at" in data:
            data["starting_at"] = DatetimeInteger.from_iso_string(timezone, data["starting_at"])

        if "ending_at" in data:
            data["ending_at"] = DatetimeInteger.from_iso_string(timezone, data["ending_at"])

        serializer = SyllabusScheduleTimeSlotSerializer(data=data, many=False)
        if serializer.is_valid():
            serializer.save()
            return Response(serializer.data, status=status.HTTP_201_CREATED)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    @capable_of("crud_cohort")
    def put(self, request, schedule_id=None, timeslot_id=None, academy_id=None):
        if "certificate" in request.data or "certificate_id" in request.data or "schedule" in request.data:
            raise ValidationException("Schedule can't be passed in the body", 400, slug="schedule-in-body")

        syllabus_schedule = SyllabusSchedule.objects.filter(id=schedule_id, academy__id=academy_id).first()

        if schedule_id and not syllabus_schedule:
            raise ValidationException("Schedule not found", 404, slug="certificate-not-found")

        item = SyllabusScheduleTimeSlot.objects.filter(schedule__id=schedule_id, id=timeslot_id).first()

        if not item:
            raise ValidationException("Time slot not found", 404, slug="time-slot-not-found")

        timezone = Academy.objects.filter(id=academy_id).values_list("timezone", flat=True).first()
        if not timezone:
            raise ValidationException("Academy doesn't have a timezone assigned", slug="academy-without-timezone")

        data = {
            **request.data,
            "id": timeslot_id,
            "academy": academy_id,
            "schedule": syllabus_schedule.id,
            "timezone": timezone,
        }

        if "starting_at" in data:
            data["starting_at"] = DatetimeInteger.from_iso_string(timezone, data["starting_at"])

        if "ending_at" in data:
            data["ending_at"] = DatetimeInteger.from_iso_string(timezone, data["ending_at"])

        serializer = SyllabusScheduleTimeSlotSerializer(item, data=data)
        if serializer.is_valid():
            serializer.save()
            return Response(serializer.data, status=status.HTTP_200_OK)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    @capable_of("crud_cohort")
    def delete(self, request, schedule_id=None, timeslot_id=None, academy_id=None):
        item = SyllabusScheduleTimeSlot.objects.filter(
            schedule__academy__id=academy_id, schedule__id=schedule_id, id=timeslot_id
        ).first()

        if not item:
            raise ValidationException("Time slot not found", 404, slug="time-slot-not-found")

        item.delete()

        return Response(None, status=status.HTTP_204_NO_CONTENT)


class CohortMeView(APIView, GenerateLookupsMixin):
    """List all snippets, or create a new snippet."""

    extensions = APIViewExtensions(cache=CohortCache, cache_per_user=True, sort="-kickoff_date", paginate=True)

    @capable_of("read_single_cohort")
    def get(self, request, cohort_id=None, academy_id=None):
        handler = self.extensions(request)

        cache = handler.cache.get()
        if cache is not None:
            return cache

        if cohort_id is not None:
            if cohort_id.isnumeric():
                cohort_user = CohortUser.objects.filter(
                    user=request.user, academy__id=academy_id, cohort__id=cohort_id
                ).first()
            else:
                cohort_user = CohortUser.objects.filter(
                    user=request.user, academy__id=academy_id, cohort__slug=cohort_id
                ).first()

            if not cohort_user or not cohort_user.cohort:
                return Response(status=status.HTTP_404_NOT_FOUND)

            serializer = GetCohortSerializer(cohort_user.cohort, many=False)
            return Response(serializer.data, status=status.HTTP_200_OK)

        cohorts_of_student = CohortUser.objects.filter(user=request.user).values_list("cohort__id", flat=True)
        items = Cohort.objects.filter(academy__id=academy_id, id__in=cohorts_of_student)

        upcoming = request.GET.get("upcoming", None)
        if upcoming == "true":
            now = timezone.now()
            items = items.filter(kickoff_date__gte=now)
        elif upcoming == "false":
            now = timezone.now()
            items = items.filter(kickoff_date__lt=now)

        stage = request.GET.get("stage", None)
        if stage is not None:
            items = items.filter(stage__in=stage.upper().split(","))
        else:
            items = items.exclude(stage="DELETED")

        like = request.GET.get("like", None)
        if like is not None:
            items = items.filter(Q(name__icontains=like) | Q(slug__icontains=slugify(like)))

        # Filter by live cohorts (has online_meeting_url)
        live = request.GET.get("live", None)
        if live is not None:
            if live.lower() == "true":
                items = items.filter(online_meeting_url__isnull=False)
            elif live.lower() == "false":
                items = items.filter(online_meeting_url__isnull=True)

        # Filter by remote available cohorts
        remote = request.GET.get("remote", None)
        if remote is not None:
            if remote.lower() == "true":
                items = items.filter(remote_available=True)
            elif remote.lower() == "false":
                items = items.filter(remote_available=False)

        # Filter by available_as_saas (defaults to academy.available_as_saas if not specified)
        available_as_saas = request.GET.get("available_as_saas", None)
        if available_as_saas is not None:
            if available_as_saas.lower() == "true":
                items = items.filter(available_as_saas=True)
            elif available_as_saas.lower() == "false":
                items = items.filter(available_as_saas=False)
        else:
            # Default to academy's available_as_saas setting
            # If academy.available_as_saas=True, show only cohorts with available_as_saas=True
            # If academy.available_as_saas=False, show only cohorts with available_as_saas=False
            items = items.filter(available_as_saas=F("academy__available_as_saas"))

        items = handler.queryset(items)
        serializer = GetCohortSerializer(items, many=True)

        return handler.response(serializer.data)


class AcademyCohortView(APIView, GenerateLookupsMixin):
    """List all snippets, or create a new snippet."""

    permission_classes = [IsAuthenticated]
    extensions = APIViewExtensions(cache=CohortCache, sort="-kickoff_date", paginate=True)

    @capable_of("read_all_cohort")
    def get(self, request, cohort_id=None, academy_id=None):
        handler = self.extensions(request)

        cache = handler.cache.get()
        if cache is not None:
            return cache

        if cohort_id is not None:
            item = None
            if cohort_id.isnumeric():
                item = Cohort.objects.filter(id=int(cohort_id), academy__id=academy_id).first()
            else:
                item = Cohort.objects.filter(slug=cohort_id, academy__id=academy_id).first()

            if item is None:
                raise ValidationException(f"Cohort {cohort_id} not found", code=status.HTTP_404_NOT_FOUND)

            serializer = GetCohortSerializer(item, many=False)
            return handler.response(serializer.data)

        items = Cohort.objects.filter(academy__id=academy_id)

        upcoming = request.GET.get("upcoming", None)
        if upcoming == "true":
            now = timezone.now()
            items = items.filter(kickoff_date__gte=now)
        elif upcoming == "false":
            now = timezone.now()
            items = items.filter(kickoff_date__lt=now)

        academy = request.GET.get("academy", None)
        if academy is not None:
            items = items.filter(academy__slug__in=academy.split(","))

        location = request.GET.get("location", None)
        if location is not None:
            items = items.filter(academy__slug__in=location.split(","))

        stage = request.GET.get("stage", None)
        if stage is not None:
            items = items.filter(stage__in=stage.upper().split(","))
        else:
            items = items.exclude(stage="DELETED")

        like = request.GET.get("like", None)
        if like is not None:
            items = items.filter(Q(name__icontains=like) | Q(slug__icontains=slugify(like)))

        specialty = request.GET.get("specialty", None)
        if specialty is not None:
            # Filter by specialty slug through syllabuses (ManyToMany)
            items = items.filter(
                syllabus_version__syllabus__specialties_with_many_syllabus__slug__in=specialty.split(",")
            )

        syllabus = request.GET.get("syllabus", None)
        if syllabus is not None:
            # Filter by syllabus slug
            items = items.filter(syllabus_version__syllabus__slug__in=syllabus.split(","))

        # Filter by syllabus version ID (comma-separated)
        syllabus_version_id = request.GET.get("syllabus_version_id", None)
        if syllabus_version_id is not None:
            try:
                version_ids = [int(x.strip()) for x in syllabus_version_id.split(",")]
                items = items.filter(syllabus_version__id__in=version_ids)
            except ValueError:
                lang = get_user_language(request)
                raise ValidationException(
                    translation(
                        lang,
                        en="Invalid syllabus_version_id format. Must be comma-separated integers.",
                        es="Formato de syllabus_version_id inválido. Debe ser enteros separados por comas.",
                        slug="invalid-syllabus-version-id-format",
                    ),
                    slug="invalid-syllabus-version-id-format",
                )

        # Filter by syllabus version number (comma-separated)
        syllabus_version = request.GET.get("syllabus_version", None)
        if syllabus_version is not None:
            try:
                versions = [int(x.strip()) for x in syllabus_version.split(",")]
                items = items.filter(syllabus_version__version__in=versions)
            except ValueError:
                lang = get_user_language(request)
                raise ValidationException(
                    translation(
                        lang,
                        en="Invalid syllabus_version format. Must be comma-separated integers.",
                        es="Formato de syllabus_version inválido. Debe ser enteros separados por comas.",
                        slug="invalid-syllabus-version-format",
                    ),
                    slug="invalid-syllabus-version-format",
                )

        # Filter by live cohorts (has online_meeting_url)
        live = request.GET.get("live", None)
        if live is not None:
            if live.lower() == "true":
                items = items.filter(online_meeting_url__isnull=False)
            elif live.lower() == "false":
                items = items.filter(online_meeting_url__isnull=True)

        # Filter by remote available cohorts
        remote = request.GET.get("remote", None)
        if remote is not None:
            if remote.lower() == "true":
                items = items.filter(remote_available=True)
            elif remote.lower() == "false":
                items = items.filter(remote_available=False)

        # Filter by available_as_saas (defaults to academy.available_as_saas if not specified)
        available_as_saas = request.GET.get("available_as_saas", None)
        if available_as_saas is not None:
            if available_as_saas.lower() == "true":
                items = items.filter(available_as_saas=True)
            elif available_as_saas.lower() == "false":
                items = items.filter(available_as_saas=False)

        # Filter by kickoff_date
        kickoff_date = request.GET.get("kickoff_date", None)
        if kickoff_date is not None:
            items = items.filter(kickoff_date=kickoff_date)

        # Filter by ending_date_isnull (true/false) or exact ending_date (ending_date=null still supported)
        ending_date_isnull = request.GET.get("ending_date_isnull", None)
        if ending_date_isnull is not None:
            val = ending_date_isnull.lower() in ("true", "1", "yes")
            items = items.filter(ending_date__isnull=val)
        else:
            ending_date = request.GET.get("ending_date", None)
            if ending_date is not None:
                if ending_date.lower() == "null":
                    items = items.filter(ending_date__isnull=True)
                else:
                    items = items.filter(ending_date=ending_date)

        items = handler.queryset(items)
        serializer = GetCohortSerializer(items, many=True)

        return handler.response(serializer.data)

    @capable_of("crud_cohort")
    def post(self, request, academy_id=None):
        if request.data.get("academy") or request.data.get("academy_id"):
            raise ParseError(detail="academy and academy_id field is not allowed", slug="academy-in-body")

        academy = Academy.objects.filter(id=academy_id).first()
        if academy is None:
            raise ValidationException(f"Academy {academy_id} not found", slug="academy-not-found")

        syllabus = request.data.get("syllabus")
        if syllabus is None:
            raise ValidationException("syllabus field is missing", slug="missing-syllabus-field")

        # schedule = request.data.get('schedule')
        # if schedule is None:
        #     raise ValidationException('specialty mode field is missing', slug='specialty-mode-field')

        if request.data.get("current_day"):
            raise ValidationException("current_day field is not allowed", slug="current-day-not-allowed")

        data = {
            "academy": academy,
            "current_day": 0,
        }

        for key in request.data:
            data[key] = request.data.get(key)

        if "timezone" not in data:
            data["timezone"] = academy.timezone

        if "syllabus_version" in data:
            del data["syllabus_version"]

        serializer = CohortSerializer(data=data, context={"request": request, "academy": academy})
        if serializer.is_valid():

            serializer.save()
            return Response(serializer.data, status=status.HTTP_201_CREATED)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    @capable_of("crud_cohort")
    def put(self, request, cohort_id=None, academy_id=None):
        if request.data.get("academy") or request.data.get("academy_id"):
            raise ParseError(detail="academy and academy_id field is not allowed")

        academy = Academy.objects.filter(id=academy_id).first()
        if academy is None:
            raise ValidationError(f"Academy {academy_id} not found")

        if cohort_id is None:
            raise ValidationException("Missing cohort_id", code=400)

        cohort = Cohort.objects.filter(id=cohort_id, academy__id=academy_id)
        # only from this academy
        cohort = localize_query(cohort, request).first()
        if cohort is None:
            logger.debug("Cohort not be found in related academies")
            raise ValidationException("Specified cohort not be found")

        data = {}

        for key in request.data:
            data[key] = request.data.get(key)

        if "syllabus_version" in data:
            del data["syllabus_version"]

        serializer = CohortPUTSerializer(
            cohort,
            data=data,
            context={
                "request": request,
                "cohort_id": cohort_id,
                "academy": academy,
            },
        )
        if serializer.is_valid():
            serializer.save()

            serializer = GetCohortSerializer(cohort, many=False)
            return Response(serializer.data, status=status.HTTP_200_OK)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    @capable_of("crud_cohort")
    def delete(self, request, cohort_id=None, academy_id=None):
        lookups = self.generate_lookups(request, many_fields=["id"])

        if lookups and cohort_id:
            raise ValidationException(
                "cohort_id was provided in url " "in bulk mode request, use querystring style instead", code=400
            )

        if lookups:
            items = Cohort.objects.filter(**lookups, academy__id=academy_id)

            for item in items:
                item_users = CohortUser.objects.filter(role=STUDENT, cohort__id=item.id)

                if item_users.count() > 0:
                    raise ValidationException(
                        "Please remove all students before trying to delete cohort", slug="cohort-has-students"
                    )

            for item in items:
                item.stage = DELETED
                item.save()

            return Response(None, status=status.HTTP_204_NO_CONTENT)

        if cohort_id is None:
            raise ValidationException("Missing cohort_id", code=400)

        try:
            cohort = Cohort.objects.get(id=cohort_id, academy__id=academy_id)
        except Cohort.DoesNotExist:
            raise ValidationException("Cohort doesn't exist", code=400)

        # Student
        cohort_users = CohortUser.objects.filter(role=STUDENT, cohort__id=cohort_id)

        # Check if cohort has students before deleting
        if cohort_users.count() > 0:
            raise ValidationException(
                "Please remove all students before trying to delete cohort", slug="cohort-has-students"
            )

        cohort.stage = DELETED
        cohort.save()

        return Response(None, status=status.HTTP_204_NO_CONTENT)


class SyllabusScheduleView(APIView):
    extensions = APIViewExtensions(paginate=True)

    def get(self, request):
        handler = self.extensions(request)

        items = SyllabusSchedule.objects.filter(academy__isnull=False)

        syllabus_id = request.GET.get("syllabus_id")
        if syllabus_id:
            items = items.filter(syllabus__id__in=syllabus_id.split(","))

        syllabus_slug = request.GET.get("syllabus_slug")
        if syllabus_slug:
            items = items.filter(syllabus__slug__in=syllabus_slug.split(","))

        academy_id = request.GET.get("academy_id")
        if academy_id:
            items = items.filter(academy__id__in=academy_id.split(","))

        academy_slug = request.GET.get("academy_slug")
        if academy_slug:
            items = items.filter(academy__slug__in=academy_slug.split(","))

        items = handler.queryset(items)
        serializer = GetSyllabusScheduleSerializer(items, many=True)

        return handler.response(serializer.data)


class AcademySyllabusScheduleView(APIView, HeaderLimitOffsetPagination, GenerateLookupsMixin):

    @capable_of("read_certificate")
    def get(self, request, academy_id=None, schedule_id=None):
        if schedule_id is not None:
            schedule = SyllabusSchedule.objects.filter(id=schedule_id, academy__id=academy_id).first()
            if not schedule:
                raise ValidationException("Schedule not found", code=404, slug="specialty-mode-not-found")

            serializer = GetSyllabusScheduleSerializer(schedule, many=False)
            return Response(serializer.data, status=status.HTTP_200_OK)

        items = SyllabusSchedule.objects.filter(academy__id=academy_id)

        syllabus_id = request.GET.get("syllabus_id")
        if syllabus_id:
            items = items.filter(syllabus__id__in=syllabus_id.split(","))

        syllabus_slug = request.GET.get("syllabus_slug")
        if syllabus_slug:
            items = items.filter(syllabus__slug__in=syllabus_slug.split(","))

        schedule_type = request.GET.get("schedule_type")
        if schedule_type:
            items = items.filter(schedule_type__in=schedule_type.upper().split(","))

        page = self.paginate_queryset(items, request)
        serializer = GetSyllabusScheduleSerializer(page, many=True)

        if self.is_paginate(request):
            return self.get_paginated_response(serializer.data)
        else:
            return Response(serializer.data, status=status.HTTP_200_OK)

    @capable_of("crud_certificate")
    def post(self, request, academy_id=None):
        if "syllabus" not in request.data:
            raise ValidationException("Missing syllabus in the request", slug="missing-syllabus-in-request")

        syllabus = Syllabus.objects.filter(id=request.data["syllabus"]).exists()
        if not syllabus:
            raise ValidationException("Syllabus not found", code=404, slug="syllabus-not-found")

        if "academy" not in request.data:
            raise ValidationException("Missing academy in the request", slug="missing-academy-in-request")

        academy = Academy.objects.filter(id=request.data["academy"]).exists()
        if not academy:
            raise ValidationException("Academy not found", code=404, slug="academy-not-found")

        serializer = SyllabusScheduleSerializer(data=request.data)

        if serializer.is_valid():
            serializer.save()
            return Response(serializer.data, status=status.HTTP_201_CREATED)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    @capable_of("crud_certificate")
    def put(self, request, schedule_id=None, academy_id=None):
        schedule = SyllabusSchedule.objects.filter(id=schedule_id).first()
        if not schedule:
            raise ValidationException("Schedule not found", code=404, slug="specialty-mode-not-found")

        if schedule.academy.id != int(academy_id):
            raise ValidationException(
                "You can't edit a schedule of other academy", code=404, slug="syllabus-schedule-of-other-academy"
            )

        if (
            "syllabus" in request.data
            and not Syllabus.objects.filter(
                Q(academy_owner__id=academy_id) | Q(private=False),
                id=request.data["syllabus"],
            ).exists()
        ):
            raise ValidationException("Syllabus not found", code=404, slug="syllabus-not-found")

        serializer = SyllabusSchedulePUTSerializer(schedule, data=request.data)

        if serializer.is_valid():
            serializer.save()
            return Response(serializer.data, status=status.HTTP_200_OK)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    @capable_of("crud_certificate")
    def delete(self, request, academy_id=None, schedule_id=None):
        if schedule_id is not None:
            schedule = SyllabusSchedule.objects.filter(id=schedule_id, academy__id=academy_id).first()
            if not schedule:
                raise ValidationException("Schedule not found", code=404, slug="specialty-mode-not-found")

            schedule.delete()
            return Response(None, status=status.HTTP_204_NO_CONTENT)

        lookups = self.generate_lookups(request, many_fields=["id"])

        if not lookups:
            raise ValidationException("Missing parameters in the querystring", code=400)

        ids = SyllabusSchedule.objects.filter(academy__id=academy_id).values_list("id", flat=True)

        items = SyllabusSchedule.objects.filter(**lookups).filter(id__in=ids)

        for item in items:
            item.delete()

        return Response(None, status=status.HTTP_204_NO_CONTENT)


@api_view(["GET"])
def get_schedule(request, schedule_id):
    certificates = SyllabusSchedule.objects.filter(id=schedule_id).first()
    if certificates is None:
        raise ValidationException("Schedule not found", slug="schedule-not-found", code=404)
    serializer = GetSyllabusScheduleSerializer(certificates, many=False)
    return Response(serializer.data, status=status.HTTP_200_OK)


class SyllabusView(APIView):
    """List all snippets, or create a new snippet."""

    extensions = APIViewExtensions(paginate=True)

    @capable_of("read_syllabus")
    def get(self, request, syllabus_id=None, syllabus_slug=None, academy_id=None):
        handler = self.extensions(request)

        if syllabus_id:
            syllabus = Syllabus.objects.filter(
                Q(academy_owner__id=academy_id) | Q(private=False),
                id=syllabus_id,
            ).first()

            if not syllabus:
                raise ValidationException("Syllabus not found", code=404, slug="syllabus-not-found")

            serializer = GetSyllabusSerializer(syllabus, many=False)
            return Response(serializer.data, status=status.HTTP_200_OK)

        if syllabus_slug:
            syllabus = Syllabus.objects.filter(
                Q(academy_owner__id=academy_id) | Q(private=False),
                slug=syllabus_slug,
            ).first()

            if not syllabus:
                raise ValidationException("Syllabus not found", code=404, slug="syllabus-not-found")

            serializer = GetSyllabusSerializer(syllabus, many=False)
            return Response(serializer.data, status=status.HTTP_200_OK)

        items = Syllabus.objects.filter(Q(academy_owner__id=academy_id) | Q(private=False)).exclude(
            academy_owner__isnull=True
        )

        like = request.GET.get("like", None)
        if like is not None:
            items = items.filter(Q(name__icontains=like) | Q(slug__icontains=slugify(like)))

        owner_filter = request.GET.get("owner", None)
        if owner_filter is not None:
            # If owner=true/me/current, filter to academy_id; if owner=<id>, filter to that id
            if owner_filter.lower() in ["true", "me", "current"]:
                items = items.filter(academy_owner__id=academy_id)
            else:
                try:
                    owner_id = int(owner_filter)
                    items = items.filter(academy_owner__id=owner_id)
                except ValueError:
                    pass  # Invalid owner value, ignore filter

        items = handler.queryset(items)
        serializer = GetSyllabusSerializer(items, many=True)

        return handler.response(serializer.data)

    @capable_of("crud_syllabus")
    def post(self, request, academy_id=None):
        if not request.data.get("slug"):
            raise ValidationException("Missing slug in request", slug="missing-slug")

        if not request.data.get("name"):
            raise ValidationException("Missing name in request", slug="missing-name")

        data = {
            **request.data,
            "academy_owner": academy_id,
        }

        serializer = SyllabusSerializer(data=data)

        if serializer.is_valid():
            serializer.save()
            return Response(serializer.data, status=status.HTTP_201_CREATED)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    @capable_of("crud_syllabus")
    def put(self, request, syllabus_id=None, syllabus_slug=None, academy_id=None):
        if "slug" in request.data and not request.data["slug"]:
            raise ValidationException("slug can't be empty", slug="empty-slug")

        if "name" in request.data and not request.data["name"]:
            raise ValidationException("name can't be empty", slug="empty-name")

        syllabus = Syllabus.objects.filter(
            Q(id=syllabus_id) | Q(slug=syllabus_slug),
            academy_owner__id=academy_id,
        ).first()
        data = {
            **request.data,
            "academy_owner": academy_id,
        }

        if not syllabus:
            raise ValidationException(
                "Syllabus not found, maybe it exists in another academy?", code=404, slug="syllabus-not-found"
            )

        serializer = SyllabusSerializer(syllabus, data=data, many=False)
        if serializer.is_valid():
            serializer.save()
            return Response(serializer.data, status=status.HTTP_200_OK)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    @capable_of("crud_syllabus")
    def delete(self, request, syllabus_id=None, syllabus_slug=None, academy_id=None):
        lang = get_user_language(request)

        # Resolve syllabus by id or slug and enforce ownership
        syllabus = (
            Syllabus.objects.filter(Q(id=syllabus_id) | Q(slug=syllabus_slug, slug__isnull=False))
            .filter(academy_owner__id=academy_id)
            .first()
        )
        if not syllabus:
            raise ValidationException(
                translation(
                    lang,
                    en="Syllabus not found for this academy",
                    es="Syllabus no encontrado para esta academia",
                    slug="syllabus-not-found",
                ),
                code=404,
            )

        # Block delete if any cohort uses any version of this syllabus
        if Cohort.objects.filter(syllabus_version__syllabus=syllabus).exists():
            raise ValidationException(
                translation(
                    lang,
                    en="Cannot delete: syllabus is in use by one or more cohorts",
                    es="No se puede eliminar: el syllabus está en uso por uno o más cohortes",
                    slug="syllabus-in-use",
                ),
                code=400,
            )

        syllabus.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class SyllabusAssetView(APIView, HeaderLimitOffsetPagination):

    permission_classes = [IsAuthenticated]

    @capable_of("read_syllabus")
    def get(self, request, asset_slug=None, academy_id=None):

        if asset_slug is None or asset_slug == "":
            raise ValidationException("Please specify the asset slug you want to search", slug="invalid-asset-slug")

        findings = find_asset_on_json(
            asset_slug=asset_slug, asset_type=request.GET.get("asset_type", None), user=request.user
        )

        return Response(findings, status=status.HTTP_200_OK)

    @capable_of("crud_syllabus")
    def put(self, request, asset_slug=None, academy_id=None):

        if asset_slug is None or asset_slug == "":
            raise ValidationException("Please specify the asset slug you want to replace", slug="invalid-asset-slug")
        asset = request.data
        if "slug" not in asset or asset["slug"] == "":
            raise ValidationException("Missing or invalid slug", slug="invalid-asset-slug")
        if "type" not in asset or asset["type"] == "":
            raise ValidationException("Missing or invalid asset type", slug="invalid-asset-type")

        simulate = True
        if "simulate" in asset and asset["simulate"] == False:
            simulate = False

        findings = update_asset_on_json(
            from_slug=asset_slug, to_slug=asset["slug"], asset_type=asset["type"], simulate=simulate
        )

        return Response(findings, status=status.HTTP_200_OK)


class SyllabusVersionView(APIView):
    extensions = APIViewExtensions(cache=SyllabusVersionCache, paginate=True)

    @capable_of("read_syllabus")
    def get(self, request, syllabus_id=None, syllabus_slug=None, version=None, academy_id=None):
        handler = self.extensions(request)

        cache = handler.cache.get()
        if cache is not None:
            return cache

        if academy_id is None:
            raise ValidationException("Missing academy id", slug="missing-academy-id")

        if version is not None:
            syllabus_version = None
            if version == "latest":
                syllabus_version = (
                    SyllabusVersion.objects.filter(
                        Q(syllabus__id=syllabus_id) | Q(syllabus__slug=syllabus_slug),
                        Q(syllabus__academy_owner__id=academy_id) | Q(syllabus__private=False),
                    )
                    .filter(status="PUBLISHED")
                    .order_by("-version")
                    .first()
                )

            if syllabus_version is None and version is not None and version != "latest":
                syllabus_version = SyllabusVersion.objects.filter(
                    Q(syllabus__id=syllabus_id) | Q(syllabus__slug=syllabus_slug),
                    Q(syllabus__academy_owner__id=academy_id) | Q(syllabus__private=False),
                    version=version,
                ).first()

            # If a specific version is requested and exists, block DEPRECATED/DELETED unless explicitly requested
            if syllabus_version is not None and version != "latest":
                requested_statuses_param = request.GET.get("status", None)
                requested_statuses = set()
                if requested_statuses_param is not None:
                    requested_statuses = set(s.strip().upper() for s in requested_statuses_param.split(","))

                if (
                    syllabus_version.status in {"DEPRECATED", "DELETED"}
                    and syllabus_version.status not in requested_statuses
                ):
                    raise ValidationException(
                        f'Syllabus version "{version}" not found', code=404, slug="syllabus-version-not-found"
                    )

            if syllabus_version is None:
                raise ValidationException(
                    f'Syllabus version "{version}" not found or is a draft', code=404, slug="syllabus-version-not-found"
                )

            serializer = GetSyllabusVersionSerializer(syllabus_version, many=False)
            data = serializer.data

            macro_cohort_slug = request.GET.get("macro-cohort")
            if macro_cohort_slug:
                macro_cohort = (
                    Cohort.objects.filter(academy__id=academy_id, slug=macro_cohort_slug)
                    .select_related("syllabus_version")
                    .first()
                )

                if macro_cohort is None:
                    raise ValidationException(
                        f'Macro cohort "{macro_cohort_slug}" not found',
                        code=404,
                        slug="macro-cohort-not-found",
                    )

                if macro_cohort.syllabus_version is None:
                    raise ValidationException(
                        f'Macro cohort "{macro_cohort_slug}" has no syllabus version assigned',
                        code=400,
                        slug="macro-cohort-missing-syllabus-version",
                    )

                data["json"] = resolve_syllabus_json(
                    syllabus_version.json,
                    macro_syllabus_json=macro_cohort.syllabus_version.json,
                    syllabus_slug=syllabus_version.syllabus.slug,
                    syllabus_version=syllabus_version.version,
                )

            return handler.response(data)

        items = SyllabusVersion.objects.filter(
            Q(syllabus__id=syllabus_id) | Q(syllabus__slug=syllabus_slug),
            Q(syllabus__academy_owner__id=academy_id) | Q(syllabus__private=False),
        ).order_by("version")

        # Optional filter: only show versions owned by the academy (exclude public versions from other academies)
        owner_filter = request.GET.get("owner", None)
        if owner_filter is not None:
            # If owner=true/me/current, filter to academy_id; if owner=<id>, filter to that id
            if owner_filter.lower() in ["true", "me", "current"]:
                items = items.filter(syllabus__academy_owner__id=academy_id)
            else:
                try:
                    owner_id = int(owner_filter)
                    items = items.filter(syllabus__academy_owner__id=owner_id)
                except ValueError:
                    pass  # Invalid owner value, ignore filter

        _status = request.GET.get("status", None)
        if _status is not None:
            items = items.filter(status__in=_status.upper().split(","))
        else:
            # Exclude DEPRECATED/DELETED by default unless explicitly requested via status param
            items = items.exclude(status__in=["DEPRECATED", "DELETED"])

        items = handler.queryset(items)
        serializer = GetSyllabusVersionSerializer(items, many=True)

        return handler.response(serializer.data)

    @capable_of("crud_syllabus")
    def post(self, request, syllabus_id=None, syllabus_slug=None, academy_id=None):
        syllabus = None
        if syllabus_id or syllabus_slug:
            syllabus = (
                Syllabus.objects.filter(Q(id=syllabus_id) | Q(slug=syllabus_slug, slug__isnull=False))
                .filter(academy_owner__id=academy_id)
                .first()
            )

            if not syllabus:
                raise ValidationException("Syllabus not found for this academy", code=404, slug="syllabus-not-found")

        if not syllabus and "syllabus" not in request.data:
            raise ValidationException("Missing syllabus in the request", slug="missing-syllabus-in-request")

        if not syllabus:
            syllabus = Syllabus.objects.filter(id=request.data["syllabus"]).first()

        if not syllabus:
            raise ValidationException("Syllabus not found for this academy", code=404, slug="syllabus-not-found")

        academy = Academy.objects.filter(id=academy_id).first()
        if academy is None:
            raise ValidationException(f"Invalid academy {str(academy_id)}")

        if syllabus:
            request.data["syllabus"] = syllabus.id

        serializer = SyllabusVersionSerializer(
            data=request.data, context={"request": request, "academy": academy, "syllabus": syllabus}
        )

        if serializer.is_valid():
            serializer.save()
            return Response(serializer.data, status=status.HTTP_201_CREATED)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    @capable_of("crud_syllabus")
    def put(self, request, syllabus_id=None, syllabus_slug=None, version=None, academy_id=None):

        if not version:
            raise ValidationException("Missing syllabus version", code=400)
        elif not version.isnumeric():
            raise ValidationException(f'Syllabus version must be a number, received "{version}"', code=400)

        syllabus_version = SyllabusVersion.objects.filter(
            Q(syllabus__id=syllabus_id) | Q(syllabus__slug=syllabus_slug),
            syllabus__academy_owner__id=academy_id,
            version=version,
        ).first()

        if not syllabus_version:
            raise ValidationException(
                "Syllabus version not found for this academy", code=400, slug="syllabus-not-found"
            )

        serializer = SyllabusVersionPutSerializer(
            syllabus_version,
            data=request.data,
            many=False,
            context={"request": request, "academy": syllabus_version.syllabus.academy_owner},
        )
        if serializer.is_valid():
            serializer.save()
            return Response(serializer.data, status=status.HTTP_200_OK)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    @capable_of("crud_syllabus")
    def delete(self, request, syllabus_id=None, syllabus_slug=None, version=None, academy_id=None):
        lang = get_user_language(request)

        # Require a specific version to delete
        if version is None:
            raise ValidationException(
                translation(
                    lang,
                    en="You must specify a version to delete",
                    es="Debes especificar una versión para eliminar",
                    slug="missing-version",
                ),
                code=400,
            )

        # Resolve syllabus by id or slug and enforce ownership
        syllabus = (
            Syllabus.objects.filter(Q(id=syllabus_id) | Q(slug=syllabus_slug, slug__isnull=False))
            .filter(academy_owner__id=academy_id)
            .first()
        )
        if not syllabus:
            raise ValidationException(
                translation(
                    lang,
                    en="Syllabus not found for this academy",
                    es="Syllabus no encontrado para esta academia",
                    slug="syllabus-not-found",
                ),
                code=404,
            )

        sv = SyllabusVersion.objects.filter(syllabus=syllabus, version=version).first()
        if not sv:
            raise ValidationException(
                translation(
                    lang,
                    en="Syllabus version not found",
                    es="Versión de syllabus no encontrada",
                    slug="syllabus-version-not-found",
                ),
                code=404,
            )

        # Block delete if any cohort uses this version
        if Cohort.objects.filter(syllabus_version=sv).exists():
            raise ValidationException(
                translation(
                    lang,
                    en="Cannot delete: syllabus version is in use by one or more cohorts",
                    es="No se puede eliminar: la versión del syllabus está en uso por uno o más cohortes",
                    slug="syllabus-version-in-use",
                ),
                code=400,
            )

        sv.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class SyllabusVersionCSVView(APIView):

    @capable_of("read_syllabus")
    def get(self, request, syllabus_id, version, academy_id):
        lang = get_user_language(request)
        if "class_days_per_week" not in request.GET:
            raise ValidationException(
                translation(
                    lang,
                    en="Missing class_days_per_week in query parameters",
                    es="Falta class_days_per_week en los parámetros de consulta",
                    slug="missing-class-days-per-week",
                )
            )

        class_days_per_week = int(request.GET.get("class_days_per_week"))

        syllabus_slug = None
        if not syllabus_id.isnumeric():
            syllabus_slug = syllabus_id
            syllabus_id = None

        syllabus_version = None
        if version == "latest":
            syllabus_version = SyllabusVersion.objects.filter(
                Q(syllabus__id=syllabus_id) | Q(syllabus__slug=syllabus_slug),
                Q(syllabus__academy_owner__id=academy_id) | Q(syllabus__private=False),
            ).latest("created_at")

        if syllabus_version is None and version is not None and version != "latest":
            syllabus_version = SyllabusVersion.objects.filter(
                Q(syllabus__id=syllabus_id) | Q(syllabus__slug=syllabus_slug),
                Q(syllabus__academy_owner__id=academy_id) | Q(syllabus__private=False),
                version=version,
            ).first()

        # Block DEPRECATED/DELETED unless explicitly requested via status param
        if syllabus_version is None:
            raise ValidationException(
                translation(
                    lang,
                    en="Syllabus version not found",
                    es="Versión del syllabus no encontrada",
                    slug="syllabus-version-not-found",
                ),
                code=404,
            )

        requested_statuses_param = request.GET.get("status", None)
        requested_statuses = set()
        if requested_statuses_param is not None:
            requested_statuses = set(s.strip().upper() for s in requested_statuses_param.split(","))

        if syllabus_version.status in {"DEPRECATED", "DELETED"} and syllabus_version.status not in requested_statuses:
            raise ValidationException(
                translation(
                    lang,
                    en="Syllabus version not found or was deprecated/deleted",
                    es="Versión del syllabus no encontrada o fue desaprobada/eliminada",
                    slug="syllabus-version-not-found",
                ),
                code=404,
            )

        # Create an HTTP response object and set the content type to CSV
        response = HttpResponse(content_type="text/csv")
        response["Content-Disposition"] = 'attachment; filename="syllabus_{syllabus_slug}.csv"'

        # Create a CSV writer object
        writer = csv.writer(response)

        # Write the header row based on language
        if lang == "es":
            writer.writerow(["Semana", "Días", "Temas a impartir", "Descripción", "Recursos", "Objetivos"])
        else:
            writer.writerow(["Week", "Day", "Topics", "Description", "Resources", "Objectives"])

        # Initialize cumulative day counter
        cumulative_days = 1

        # Write the data rows for each day
        effective_json = resolve_syllabus_json(syllabus_version.json)
        for day in sorted(effective_json["days"], key=lambda x: x.get("position", 0)):
            week_number = math.ceil(cumulative_days / class_days_per_week)
            if "technologies" not in day:
                day["technologies"] = []

            # Handle optional language keys for day label.
            label = day["label"]
            if isinstance(label, dict):
                # Try the desired language, then fallback to English, then to an empty string.
                label = label.get(lang, label.get("en", ""))

            # Handle optional language keys for day description.
            description = day.get("description", "")
            if isinstance(description, dict):
                description = description.get(lang, description.get("en", ""))

            # Write out the CSV row based on the language
            if lang == "es":
                writer.writerow(
                    [
                        f"Semana {week_number}",
                        f"Día {day['id']}: {label}",
                        ", ".join([lesson["title"] for lesson in day["lessons"]]),
                        description,
                        ", ".join([tech["title"] if isinstance(tech, dict) else tech for tech in day["technologies"]]),
                        day.get("teacher_instructions", ""),
                    ]
                )
            else:
                writer.writerow(
                    [
                        f"Week {week_number}",
                        f"Day {day['id']}: {label}",
                        ", ".join([lesson["title"] for lesson in day["lessons"]]),
                        description,
                        ", ".join([tech["title"] if isinstance(tech, dict) else tech for tech in day["technologies"]]),
                        day.get("teacher_instructions", ""),
                    ]
                )
            cumulative_days += day["duration_in_days"] if "duration_in_days" in day else 1

        return response


class SyllabusVersionSkillsView(APIView):
    """Skills taught by a syllabus version: the union of the skills of every asset it references."""

    @capable_of("read_syllabus")
    def get(self, request, syllabus_id, version, academy_id=None):
        lang = get_user_language(request)

        syllabus_slug = None
        if not syllabus_id.isnumeric():
            syllabus_slug = syllabus_id
            syllabus_id = None

        items = SyllabusVersion.objects.filter(
            Q(syllabus__id=syllabus_id) | Q(syllabus__slug=syllabus_slug),
            Q(syllabus__academy_owner__id=academy_id) | Q(syllabus__private=False),
        ).select_related("syllabus")

        if version == "latest":
            syllabus_version = items.filter(status="PUBLISHED").order_by("-version").first()
        elif version.isnumeric():
            syllabus_version = items.filter(version=version).first()
        else:
            syllabus_version = None

        if syllabus_version is None:
            raise ValidationException(
                translation(
                    lang,
                    en="Syllabus version not found",
                    es="Versión del syllabus no encontrada",
                    slug="syllabus-version-not-found",
                ),
                code=404,
            )

        requested_statuses_param = request.GET.get("status", None)
        requested_statuses = set()
        if requested_statuses_param is not None:
            requested_statuses = set(s.strip().upper() for s in requested_statuses_param.split(","))

        if syllabus_version.status in {"DEPRECATED", "DELETED"} and syllabus_version.status not in requested_statuses:
            raise ValidationException(
                translation(
                    lang,
                    en="Syllabus version not found or was deprecated/deleted",
                    es="Versión del syllabus no encontrada o fue desaprobada/eliminada",
                    slug="syllabus-version-not-found",
                ),
                code=404,
            )

        return Response(get_syllabus_skills(syllabus_version), status=status.HTTP_200_OK)


class SyllabusVersionForkView(APIView):
    """Create a new syllabus by forking from an existing syllabus/version."""

    @capable_of("crud_syllabus")
    def post(self, request, syllabus_id, version, academy_id=None):
        lang = get_user_language(request)

        # Resolve original syllabus by id or slug
        original_syllabus = Syllabus.objects.filter(Q(id=syllabus_id) | Q(slug=syllabus_id)).first()
        if not original_syllabus:
            raise ValidationException(
                translation(lang, en="Syllabus not found", es="Syllabus no encontrado", slug="syllabus-not-found"),
                code=404,
            )

        # Resolve baseline original version from path
        if version == "latest":
            original_version = SyllabusVersion.objects.filter(syllabus=original_syllabus).order_by("-version").first()
        else:
            if not str(version).isnumeric():
                raise ValidationException(
                    translation(
                        lang,
                        en="Version must be numeric or 'latest'",
                        es="La versión debe ser numérica o 'latest'",
                        slug="bad-version",
                    ),
                    code=400,
                )
            original_version = SyllabusVersion.objects.filter(syllabus=original_syllabus, version=int(version)).first()

        if not original_version:
            raise ValidationException(
                translation(
                    lang,
                    en="Syllabus version not found",
                    es="Versión de syllabus no encontrada",
                    slug="syllabus-version-not-found",
                ),
                code=404,
            )

        payload = request.data or {}

        # Split payload into syllabus and version parts (both optional except slug/name for syllabus)
        syllabus_payload = payload.get("syllabus", {}) if isinstance(payload.get("syllabus"), dict) else {}
        version_payload = payload.get("version", {}) if isinstance(payload.get("version"), dict) else {}

        # Allow flat payload too; merge any top-level syllabus fields if provided
        flat_fields = {
            k: v
            for k, v in payload.items()
            if k
            in {
                "slug",
                "title",
                "name",
                "main_technologies",
                "duration_in_hours",
                "duration_in_days",
                "week_hours",
                "logo",
                "private",
                "is_documentation",
                "academy_owner",
            }
        }
        syllabus_payload = {**syllabus_payload, **flat_fields}

        # Validate required fields for syllabus
        new_slug = syllabus_payload.get("slug")
        new_title = syllabus_payload.get("title") or syllabus_payload.get("name")
        if not new_slug or not new_title:
            raise ValidationException(
                translation(
                    lang,
                    en="Missing slug or title in syllabus payload",
                    es="Falta slug o título en el payload de syllabus",
                    slug="missing-syllabus-fields",
                ),
                code=400,
            )

        # Resolve target academy (the requester's academy) and assign as owner of the fork
        if not academy_id:
            raise ValidationException(
                translation(
                    lang,
                    en="Missing academy id in request",
                    es="Falta el id de la academia en la solicitud",
                    slug="missing-academy-id",
                )
            )

        target_academy = Academy.objects.filter(id=academy_id).first()
        if not target_academy:
            raise ValidationException(
                translation(
                    lang,
                    en=f"Academy {academy_id} not found",
                    es=f"Academia {academy_id} no encontrada",
                    slug="academy-not-found",
                ),
                code=404,
            )

        # Check if syllabus with this slug already exists for this academy
        existing_syllabus = Syllabus.objects.filter(slug=new_slug, academy_owner=target_academy).first()

        if existing_syllabus:
            # Update the existing syllabus with new data
            existing_syllabus.name = new_title
            existing_syllabus.main_technologies = syllabus_payload.get(
                "main_technologies", existing_syllabus.main_technologies
            )
            existing_syllabus.duration_in_hours = syllabus_payload.get(
                "duration_in_hours", existing_syllabus.duration_in_hours
            )
            existing_syllabus.duration_in_days = syllabus_payload.get(
                "duration_in_days", existing_syllabus.duration_in_days
            )
            existing_syllabus.week_hours = syllabus_payload.get("week_hours", existing_syllabus.week_hours)
            existing_syllabus.logo = syllabus_payload.get("logo", existing_syllabus.logo)
            existing_syllabus.private = syllabus_payload.get("private", existing_syllabus.private)
            existing_syllabus.is_documentation = syllabus_payload.get(
                "is_documentation", existing_syllabus.is_documentation
            )
            existing_syllabus.save()
            new_syllabus = existing_syllabus
        else:
            # Build new syllabus (academy owner is the requester's academy)
            new_syllabus = Syllabus(
                slug=new_slug,
                name=new_title,
                main_technologies=syllabus_payload.get("main_technologies", original_syllabus.main_technologies),
                github_url=None,  # force null per spec
                duration_in_hours=syllabus_payload.get("duration_in_hours", original_syllabus.duration_in_hours),
                duration_in_days=syllabus_payload.get("duration_in_days", original_syllabus.duration_in_days),
                week_hours=syllabus_payload.get("week_hours", original_syllabus.week_hours),
                logo=syllabus_payload.get("logo", original_syllabus.logo),
                private=syllabus_payload.get("private", True),
                is_documentation=syllabus_payload.get("is_documentation", original_syllabus.is_documentation),
                academy_owner=target_academy,
                forked_from=original_syllabus,
            )
            new_syllabus.save()

        # Determine the source version for JSON/integrity inheritance
        source_version = original_version
        requested_source_version = version_payload.get("version")
        if requested_source_version is not None and "json" not in version_payload:
            if not str(requested_source_version).isnumeric():
                raise ValidationException(
                    translation(
                        lang,
                        en="Version must be numeric when provided in payload",
                        es="La versión debe ser numérica cuando se provee en el payload",
                        slug="bad-payload-version",
                    ),
                    code=400,
                )
            _src = SyllabusVersion.objects.filter(
                syllabus=original_syllabus, version=int(requested_source_version)
            ).first()
            if not _src:
                raise ValidationException(
                    translation(
                        lang,
                        en="Specified source version not found",
                        es="Versión fuente especificada no encontrada",
                        slug="payload-version-not-found",
                    ),
                    code=404,
                )
            source_version = _src

        # Calculate next version number for this syllabus
        latest_version = SyllabusVersion.objects.filter(syllabus=new_syllabus).order_by("-version").first()
        next_version_number = 1 if latest_version is None else latest_version.version + 1

        # Build new version (inherits from source_version)
        # Handle both formats: version.json or version.days (flatten days into json)
        version_json = source_version.json
        if "json" in version_payload:
            version_json = version_payload["json"]
        elif "days" in version_payload:
            # Merge days into the source json structure
            version_json = {**source_version.json, "days": version_payload["days"]}

        new_version = SyllabusVersion(
            syllabus=new_syllabus,
            version=next_version_number,
            json=version_json,
            status=version_payload.get("status", source_version.status),
            change_log_details=None,
            integrity_status=source_version.integrity_status,
            integrity_check_at=source_version.integrity_check_at,
            integrity_report=source_version.integrity_report,
            forked_from=source_version,
        )
        new_version.save()

        # Respond with the new syllabus version payload
        data = GetSyllabusVersionSerializer(new_version, many=False).data
        return Response(data, status=status.HTTP_201_CREATED)


class AllSyllabusVersionsView(APIView):
    """List all snippets, or create a new snippet."""

    permission_classes = [AllowAny]

    def get(self, request):

        items = SyllabusVersion.objects.all()
        lookup = {}

        if "version" in self.request.GET:
            param = self.request.GET.get("version")
            lookup["version"] = param

        if "slug" in self.request.GET:
            param = self.request.GET.get("slug")
            lookup["syllabus__slug"] = param

        if "academy" in self.request.GET:
            param = self.request.GET.get("academy")
            lookup["syllabus__academy_owner__id__in"] = [p for p in param.split(",")]

        # Backwards/alias support: allow filtering by owner (academy_owner)
        if "owner" in self.request.GET:
            param = self.request.GET.get("owner")
            lookup["syllabus__academy_owner__id__in"] = [p for p in param.split(",")]

        if "is_documentation" in self.request.GET:
            param = self.request.GET.get("is_documentation")
            if param == "True":
                lookup["syllabus__is_documentation"] = True

        items = items.filter(syllabus__private=False, **lookup).order_by("version")

        # Respect status filter: exclude DEPRECATED/DELETED by default unless explicitly requested
        _status = request.GET.get("status", None)
        if _status is not None:
            items = items.filter(status__in=_status.upper().split(","))
        else:
            items = items.exclude(status__in=["DEPRECATED", "DELETED"])

        serializer = GetSyllabusVersionSerializer(items, many=True)
        return Response(serializer.data, status=status.HTTP_200_OK)


class PublicCohortUserView(APIView, GenerateLookupsMixin):
    """List all snippets, or create a new snippet."""

    extensions = APIViewExtensions(cache=CohortUserCache, paginate=True)
    permission_classes = [AllowAny]

    def get(self, request):

        handler = self.extensions(request)

        cache = handler.cache.get()
        if cache is not None:
            return cache

        items = CohortUser.objects.all()

        cohort_id = request.GET.get("cohort_id", None)
        if cohort_id is not None:
            items = items.filter(cohort__id=cohort_id)

        roles = request.GET.get("roles", None)
        if roles is not None:
            items = items.filter(role__in=roles.upper().split(","))

        finantial_status = request.GET.get("finantial_status", None)
        if finantial_status is not None:
            items = items.filter(finantial_status__in=finantial_status.upper().split(","))

        educational_status = request.GET.get("educational_status", None)
        if educational_status is not None:
            items = items.filter(educational_status__in=educational_status.upper().split(","))

        syllabus = request.GET.get("syllabus", None)
        if syllabus is not None:
            items = items.filter(cohort__syllabus_version__syllabus__slug__in=syllabus.split(","))

        users = request.GET.get("users", None)
        if users is not None:
            items = items.filter(user__id__in=users.split(","))

        items = handler.queryset(items)
        serializer = GetPublicCohortUserSerializer(items, many=True)
        return handler.response(serializer.data)


class AcademyCohortHistoryView(APIView):
    """List all snippets, or create a new snippet."""

    @capable_of("read_cohort_log")
    def get(self, request, cohort_id, academy_id):

        item = None
        if cohort_id.isnumeric():
            item = Cohort.objects.filter(id=int(cohort_id), academy__id=academy_id).first()
        else:
            item = Cohort.objects.filter(slug=cohort_id, academy__id=academy_id).first()

        if item is None:
            raise ValidationException("Cohort not found on this academy", code=404, slug="cohort-not-found")

        return Response(CohortLog(item).serialize())

    @capable_of("crud_cohort_log")
    def put(self, request, cohort_id, academy_id):

        item = None
        if cohort_id.isnumeric():
            item = Cohort.objects.filter(id=int(cohort_id), academy__id=academy_id).first()
        else:
            item = Cohort.objects.filter(slug=cohort_id, academy__id=academy_id).first()

        if item is None:
            raise ValidationException("Cohort not found on this academy", code=404, slug="cohort-not-found")

        day = None
        try:
            payload = {**request.data}

            if "day" in payload:
                day = payload["day"]
                del payload["day"]

            cohort_log = CohortLog(item)
            cohort_log.log_day(payload, day)
            cohort_log.save()
        except Exception as e:
            if day is None:
                day = "current day"
            else:
                day = "day " + str(day)

            logger.exception(f"Error logging {day} into the cohort")
            raise ValidationException(str(e))

        return Response(cohort_log.serialize())


class AcademyCohortAttendanceReportView(APIView):
    """Generate attendance reports from cohort history_log in CSV or JSON format."""

    @capable_of("read_cohort_log")
    def get(self, request, cohort_id, academy_id):
        lang = get_user_language(request)

        # Fetch cohort by ID or slug
        item = None
        if str(cohort_id).isnumeric():
            item = Cohort.objects.filter(id=int(cohort_id), academy__id=academy_id).first()
        else:
            item = Cohort.objects.filter(slug=cohort_id, academy__id=academy_id).first()

        if item is None:
            raise ValidationException(
                translation(
                    lang,
                    en="Cohort not found on this academy",
                    es="Cohorte no encontrada en esta academia",
                    slug="cohort-not-found",
                ),
                code=404,
            )

        # Get all students in the cohort
        students = (
            CohortUser.objects.filter(cohort=item, role=STUDENT)
            .select_related("user")
            .order_by("user__first_name", "user__last_name")
        )

        if not students.exists():
            raise ValidationException(
                translation(
                    lang,
                    en="No students found in this cohort",
                    es="No se encontraron estudiantes en esta cohorte",
                    slug="no-students-found",
                ),
                code=404,
            )

        # Parse history_log
        history_log = item.history_log or {}
        if not isinstance(history_log, dict):
            raise ValidationException(
                translation(
                    lang,
                    en="Invalid history log format",
                    es="Formato de historial inválido",
                    slug="invalid-history-log",
                ),
                code=400,
            )

        # Determine format from request path
        request_path = request.path
        if request_path.endswith(".csv"):
            return self._generate_csv_response(item, students, history_log)
        elif request_path.endswith(".json"):
            return self._generate_json_response(item, students, history_log)
        else:
            raise ValidationException(
                translation(
                    lang,
                    en="Invalid format. Use .csv or .json",
                    es="Formato inválido. Use .csv o .json",
                    slug="invalid-format",
                ),
                code=400,
            )

    def _generate_csv_response(self, cohort, students, history_log):
        """Generate CSV response with students as rows and days as columns."""
        response = HttpResponse(content_type="text/csv")
        response["Content-Disposition"] = f'attachment; filename="cohort_{cohort.slug}_attendance.csv"'

        writer = csv.writer(response)

        # Get all day numbers from history_log and sort them
        day_numbers = sorted([int(day) for day in history_log.keys() if day.isdigit()], key=int)

        # Build header row
        headers = ["Student Name", "Email"]
        headers.extend([f"Day {day}" for day in day_numbers])
        writer.writerow(headers)

        # Build attendance matrix: student_id -> {day: status}
        attendance_matrix = {}
        for day_str, day_data in history_log.items():
            if not day_str.isdigit():
                continue
            day = int(day_str)
            attendance_ids = day_data.get("attendance_ids", [])
            unattendance_ids = day_data.get("unattendance_ids", [])

            # Mark all students as not recorded initially
            for student in students:
                if student.user.id not in attendance_matrix:
                    attendance_matrix[student.user.id] = {}
                attendance_matrix[student.user.id][day] = "?"

            # Mark present students
            for user_id in attendance_ids:
                if user_id in attendance_matrix:
                    attendance_matrix[user_id][day] = "✓"

            # Mark absent students
            for user_id in unattendance_ids:
                if user_id in attendance_matrix:
                    attendance_matrix[user_id][day] = "✗"

        # Write student rows
        for student in students:
            user = student.user
            student_name = f"{user.first_name or ''} {user.last_name or ''}".strip() or user.email
            row = [student_name, user.email]

            # Add attendance status for each day
            for day in day_numbers:
                status = attendance_matrix.get(user.id, {}).get(day, "?")
                row.append(status)

            writer.writerow(row)

        return response

    def _generate_json_response(self, cohort, students, history_log):
        """Generate JSON response with days array structure."""
        # Get all day numbers from history_log and sort them
        day_numbers = sorted([int(day) for day in history_log.keys() if day.isdigit()], key=int)

        # Build days array
        days_data = []
        for day in day_numbers:
            day_str = str(day)
            day_data = history_log.get(day_str, {})
            attendance_ids = set(day_data.get("attendance_ids", []))
            unattendance_ids = set(day_data.get("unattendance_ids", []))

            # Build students list for this day
            students_list = []
            for student in students:
                user = student.user
                user_id = user.id

                # Determine status
                if user_id in attendance_ids:
                    status = "present"
                elif user_id in unattendance_ids:
                    status = "absent"
                else:
                    status = "not_recorded"

                student_name = f"{user.first_name or ''} {user.last_name or ''}".strip() or user.email

                students_list.append(
                    {
                        "user_id": user_id,
                        "name": student_name,
                        "email": user.email,
                        "status": status,
                    }
                )

            days_data.append(
                {
                    "day": day,
                    "updated_at": day_data.get("updated_at", ""),
                    "current_module": day_data.get("current_module"),
                    "teacher_comments": day_data.get("teacher_comments", ""),
                    "students": students_list,
                }
            )

        return Response(days_data)


class MeCohortUserHistoryView(APIView):
    """List all snippets, or create a new snippet."""

    def get(self, request, cohort_id=None):

        if cohort_id:
            cohort_user = CohortUser.objects.filter(user=request.user, cohort__id=cohort_id).first()
            if not cohort_user:
                raise ValidationException("Cohort user not found", code=404, slug="cohort-user-not-found")

            return Response(
                {
                    "cohort": {
                        "id": cohort_user.cohort.id,
                        "slug": cohort_user.cohort.slug,
                    },
                    "history_log": cohort_user.history_log,
                }
            )

        items = CohortUser.objects.filter(user=request.user)

        data = [
            {
                "cohort": {
                    "id": cohort_user.cohort.id,
                    "slug": cohort_user.cohort.slug,
                },
                "history_log": cohort_user.history_log,
            }
            for cohort_user in items
        ]

        return Response(data)


class CohortJoinView(APIView):
    extensions = APIViewExtensions(cache=CohortUserCache, paginate=True)

    def post(self, request, cohort_id=None):
        from breathecode.payments.models import PlanFinancing, Subscription
        from breathecode.payments.serializers import GetAbstractIOweYouSerializer

        lang = get_user_language(request)

        cohort = Cohort.objects.filter(
            Q(ending_date=None, never_ends=True) | Q(ending_date__gte=timezone.now(), never_ends=False), id=cohort_id
        ).first()

        if not cohort:
            raise ValidationException(
                translation(lang, en="Cohort not found", es="Cohorte no encontrada", slug="not-found"), code=404
            )

        if CohortUser.objects.filter(cohort__id=cohort_id, user__id=request.user.id).count():
            raise ValidationException(
                translation(
                    lang,
                    en="You are already part of this cohort",
                    es="Ya eres parte de esta cohorte",
                    slug="already-joined-to-cohort",
                ),
                code=400,
            )

        resource_available_now = Q(valid_until=None) | Q(valid_until__gte=timezone.now())
        resource_belongs_to_user = Q(user__id=request.user.id, selected_cohort_set__cohorts=cohort)
        excludes = Q(status="ERROR") | Q(status="CANCELED") | Q(status="PAYMENT_ISSUE") | Q(status="EXPIRED")

        # it inherits from the an AbstractIOweYou, so you can apply polymorphism
        resource = (
            Subscription.objects.filter(resource_available_now, resource_belongs_to_user).exclude(excludes).first()
        )

        if not resource:
            resource_available_now = Q(plan_expires_at__gte=timezone.now())
            resource = (
                PlanFinancing.objects.filter(resource_available_now, resource_belongs_to_user).exclude(excludes).first()
            )

        if not resource:
            raise ValidationException(
                translation(
                    lang,
                    en="Your current subscription does not include access to this cohort",
                    es="Tus subscripciones actuales no incluyen poder acceder a esta cohort",
                    slug="not-subscribed",
                ),
                code=400,
            )

        if resource.joined_cohorts.filter(id=cohort.id).count():
            raise ValidationException(
                translation(
                    lang,
                    en="You have already joined to this cohort",
                    es="Ya te has unido a esta cohorte",
                    slug="already-joined",
                ),
                code=400,
            )

        bad_stages = ["DELETED", "ENDED"]
        cohort = Cohort.objects.filter(id=cohort_id).exclude(stage__in=bad_stages).first()
        if not cohort:
            raise ValidationException(
                translation(
                    lang,
                    en=f"No cohorts found with a valid stage (not in {bad_stages}) for id={cohort_id}",
                    es=f"No se encontraron cohortes con un stage correcto (no en {bad_stages}) para id={cohort_id}",
                    slug="cohort-not-found",
                ),
                code=404,
            )

        if cohort.never_ends == False and resource.joined_cohorts.filter(never_ends=False).count() > 0:
            raise ValidationException(
                translation(
                    lang,
                    en="You can't join to this cohort because you are already subscribed to another cohort",
                    es="No puedes unirte a esta cohorte porque ya estás suscrito a otra cohorte",
                    slug="already-joined-to-another-cohort",
                ),
                code=400,
            )

        resource.joined_cohorts.add(cohort)

        tasks.build_cohort_user.delay(cohort.id, request.user.id, "STUDENT")
        tasks.build_profile_academy.delay(cohort.academy.id, request.user.id, "student")

        serializer = GetAbstractIOweYouSerializer(resource, many=False)

        return Response(serializer.data, status=status.HTTP_201_CREATED)


class UserMicroCohortsSyncView(APIView):
    """
    API endpoint for users to sync themselves to missing micro-cohorts.

    Also creates missing syllabus Tasks on each micro and restores DONE progress
    (and LearnPack telemetry for exercises) from other cohorts when the same
    asset slug is already completed.
    """

    permission_classes = [IsAuthenticated]

    def post(self, request, macro_cohort_slug):
        """
        Sync the authenticated user to all missing micro-cohorts
        from a specific macro-cohort, then restore task progress when possible.
        """
        user = request.user
        lang = get_user_language(request)

        if not macro_cohort_slug:
            raise ValidationException(
                translation(
                    lang,
                    en="macro_cohort_slug is required",
                    es="macro_cohort_slug es requerido",
                    slug="macro-cohort-slug-required",
                )
            )

        macro_cohort = Cohort.objects.filter(slug=macro_cohort_slug).first()

        if not macro_cohort:
            raise ValidationException(
                translation(
                    lang,
                    en=f"Macro-cohort with slug '{macro_cohort_slug}' not found",
                    es=f"Macro-cohort con slug '{macro_cohort_slug}' no encontrada",
                    slug="macro-cohort-not-found",
                )
            )

        user_macro_cohort = CohortUser.objects.filter(user=user, cohort=macro_cohort).first()

        if not user_macro_cohort:
            raise ValidationException(
                translation(
                    lang,
                    en=f"You are not enrolled in the macro-cohort '{macro_cohort.name}'",
                    es=f"No estás inscrito en la macro-cohort '{macro_cohort.name}'",
                    slug="not-enrolled-in-macro-cohort",
                )
            )

        micro_cohorts = macro_cohort.micro_cohorts.all()

        if not micro_cohorts.exists():
            return Response(
                {
                    "detail": translation(
                        lang,
                        en=f"Macro-cohort '{macro_cohort.name}' has no micro-cohorts",
                        es=f"La macro-cohort '{macro_cohort.name}' no tiene micro-cohorts",
                        slug="no-micro-cohorts",
                    )
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        from breathecode.assignments.actions import restore_cohort_user_task_progress

        added_count = 0
        updated_count = 0
        already_existing_count = 0
        micro_cohorts_added = []
        progress_restored = {
            "tasks_created": 0,
            "copied": 0,
            "telemetry_done": 0,
            "telemetry_linked": 0,
            "unchanged": 0,
        }

        for micro_cohort in micro_cohorts:
            micro_cohort_user = CohortUser.objects.filter(user=user, cohort=micro_cohort).first()

            if micro_cohort_user:
                fields_to_update: list[str] = []

                if micro_cohort_user.role != user_macro_cohort.role:
                    micro_cohort_user.role = user_macro_cohort.role
                    fields_to_update.append("role")

                if micro_cohort_user.finantial_status != user_macro_cohort.finantial_status:
                    micro_cohort_user.finantial_status = user_macro_cohort.finantial_status
                    fields_to_update.append("finantial_status")

                if micro_cohort_user.educational_status != user_macro_cohort.educational_status:
                    micro_cohort_user.educational_status = user_macro_cohort.educational_status
                    fields_to_update.append("educational_status")

                if fields_to_update:
                    micro_cohort_user.save(update_fields=fields_to_update + ["updated_at"])
                    updated_count += 1
                    logger.info(
                        "Updated user %s in micro-cohort %s (fields: %s)",
                        user.email,
                        micro_cohort.name,
                        ", ".join(fields_to_update),
                    )
                else:
                    already_existing_count += 1
            else:
                micro_cohort_user = CohortUser.objects.create(
                    user=user,
                    cohort=micro_cohort,
                    role=user_macro_cohort.role,
                    finantial_status=user_macro_cohort.finantial_status,
                    educational_status=user_macro_cohort.educational_status,
                    source_macro_cohort=macro_cohort,
                )
                added_count += 1
                micro_cohorts_added.append(
                    {
                        "id": micro_cohort.id,
                        "name": micro_cohort.name,
                        "slug": micro_cohort.slug,
                        "role": micro_cohort_user.role,
                    }
                )
                logger.info(f"Added user {user.email} to micro-cohort {micro_cohort.name}")

            # Create missing syllabus tasks and restore DONE progress / LearnPack telemetry
            # only from cohorts related to this macro (not other programs).
            heal = restore_cohort_user_task_progress(
                micro_cohort_user,
                create_missing_tasks=True,
                macro_cohort=macro_cohort,
            )
            for key, value in heal.items():
                progress_restored[key] = progress_restored.get(key, 0) + value

        return Response(
            {
                "detail": translation(
                    lang,
                    en=(
                        f"Successfully added to {added_count} micro-cohorts from '{macro_cohort.name}'. "
                        f"{updated_count} were updated and {already_existing_count} were already enrolled."
                    ),
                    es=(
                        f"Agregado exitosamente a {added_count} micro-cohorts de '{macro_cohort.name}'. "
                        f"{updated_count} fueron actualizados y {already_existing_count} ya estaban inscritos."
                    ),
                    slug="micro-cohorts-sync-success",
                ),
                "macro_cohort": {
                    "id": macro_cohort.id,
                    "name": macro_cohort.name,
                    "slug": macro_cohort.slug,
                },
                "added_count": added_count,
                "updated_count": updated_count,
                "already_existing_count": already_existing_count,
                "micro_cohorts_added": micro_cohorts_added,
                "progress_restored": progress_restored,
            },
            status=status.HTTP_200_OK,
        )
