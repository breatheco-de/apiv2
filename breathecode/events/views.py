import logging
import os
import re
import uuid
from datetime import datetime, timedelta
from urllib.parse import urlencode, urlparse

import jwt
import pytz
from capyc.core.i18n import translation
from capyc.rest_framework.exceptions import ValidationException
from django.conf import settings
from django.contrib.auth.models import User
from django.core.cache import cache
from django.db import transaction
from django.db.models.query_utils import Q
from django.http.response import HttpResponse
from django.shortcuts import redirect, render
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime
from icalendar import Calendar as iCalendar
from icalendar import Event as iEvent
from icalendar import vCalAddress, vText
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes, renderer_classes
from rest_framework.permissions import AllowAny, IsAuthenticated

# from django.http import HttpResponse
from rest_framework.response import Response
from rest_framework.views import APIView

import breathecode.activity.tasks as tasks_activity
import breathecode.events.tasks as tasks_events
from breathecode.admissions.models import Academy, Cohort, CohortTimeSlot, CohortUser, Syllabus
from breathecode.authenticate.actions import get_user_language, server_id
from breathecode.authenticate.models import Profile, ProfileAcademy
from breathecode.events import actions
from breathecode.events.caches import EventCache, LiveClassCache
from breathecode.renderers import PlainTextRenderer
from breathecode.services.daily.client import DailyClient
from breathecode.services.eventbrite import Eventbrite
from breathecode.services.luma import Luma
from breathecode.services.livekit.client import LiveKitAdmin
from breathecode.utils import (
    DatetimeInteger,
    GenerateLookupsMixin,
    HeaderLimitOffsetPagination,
    capable_of,
    response_207,
)
from breathecode.utils.api_view_extensions.api_view_extensions import APIViewExtensions
from breathecode.utils.decorators import consume
from breathecode.utils.multi_status_response import MultiStatusResponse
from breathecode.utils.request import get_current_academy
from breathecode.utils.views import private_view, render_message

from .actions import fix_datetime_weekday, update_timeslots_out_of_range  # get_my_event_types,
from .models import (
    ACTIVE,
    FINISHED,
    SUSPENDED,
    AcademyEventSettings,
    Event,
    EventbriteWebhook,
    EventCheckin,
    EventType,
    EventTypeVisibilitySetting,
    LiveClass,
    Organization,
    Organizer,
    Venue,
)
from .permissions.consumers import event_by_url_param, live_class_by_url_param
from .serializers import (
    AcademyEventSmallSerializer,
    EventBigSerializer,
    EventbriteWebhookSerializer,
    EventCheckinSerializer,
    EventCheckinSmallSerializer,
    EventJoinSmallSerializer,
    EventPublicBigSerializer,
    EventPUTSerializer,
    EventSerializer,
    EventSmallSerializer,
    EventSmallSerializerNoAcademy,
    EventTypeBigSerializer,
    EventTypePutSerializer,
    EventTypeSerializer,
    EventTypeVisibilitySettingSerializer,
    GetLiveClassBigSerializer,
    GetLiveClassSerializer,
    LiveClassJoinSerializer,
    LiveClassSerializer,
    OrganizationBigSerializer,
    OrganizationSerializer,
    OrganizerSmallSerializer,
    POSTEventCheckinSerializer,
    PostEventTypeSerializer,
    PostVenueSerializer,
    PUTEventCheckinSerializer,
    VenueSerializer,
)
from .tasks import (
    async_eventbrite_webhook,
    async_luma_webhook,
    mark_live_class_as_started,
    send_event_suspended_notification,
)

logger = logging.getLogger(__name__)
MONDAY = 0
TUESDAY = 1
WEDNESDAY = 2
THURSDAY = 3
FRIDAY = 4
SATURDAY = 5
SUNDAY = 6


def _parse_event_range_param(value, lang, slug):
    """Parse a `start`/`end` query param, returning `(aware_datetime, is_date_only)`."""

    is_date_only = False
    try:
        parsed_date = parse_date(value)
        if parsed_date is not None:
            parsed = datetime(parsed_date.year, parsed_date.month, parsed_date.day)
            is_date_only = True
        else:
            parsed = parse_datetime(value)
    except ValueError:
        parsed = None

    if parsed is None:
        raise ValidationException(
            translation(
                lang,
                en="Invalid date, use YYYY-MM-DD or an ISO 8601 datetime",
                es="Fecha inválida, usa YYYY-MM-DD o una fecha ISO 8601",
                slug=slug,
            ),
            code=400,
        )

    if timezone.is_naive(parsed):
        parsed = parsed.replace(tzinfo=pytz.UTC)

    return parsed, is_date_only


def _parse_ago_ms(value, lang, now):
    """Parse the `ago` query param (milliseconds) and return the window start `now - ago`."""

    try:
        milliseconds = int(value)
        if milliseconds <= 0:
            raise ValueError
        return now - timedelta(milliseconds=milliseconds)
    except (ValueError, OverflowError):
        raise ValidationException(
            translation(
                lang,
                en="The ago param must be a positive integer number of milliseconds",
                es="El parámetro ago debe ser un número entero positivo de milisegundos",
                slug="invalid-ago",
            ),
            code=400,
        ) from None


@api_view(["GET"])
@permission_classes([AllowAny])
def get_events(request):
    items = Event.objects.all()
    lookup = {}

    if "city" in request.GET:
        city = request.GET.get("city")
        lookup["venue__city__iexact"] = city

    if "country" in request.GET:
        value = request.GET.get("country")
        lookup["venue__country__iexact"] = value

    if "type" in request.GET:
        value = request.GET.get("type")
        lookup["event_type__slug"] = value

    if "zip_code" in request.GET:
        value = request.GET.get("zip_code")
        lookup["venue__zip_code"] = value

    if "academy" in request.GET:
        value = request.GET.get("academy")
        lookup["academy__id__in"] = value.split(",")

    if "status" in request.GET:
        value = request.GET.get("status")
        lookup["status__in"] = value.split(",")
    else:
        lookup["status"] = "ACTIVE"

    online_event = request.GET.get("online_event", None)
    if online_event == "true":
        lookup["online_event"] = True
    elif online_event == "false":
        lookup["online_event"] = False

    is_public = request.GET.get("is_public", None)
    if is_public == "true":
        lookup["is_public"] = True
    elif is_public == "false":
        lookup["is_public"] = False

    recording_url = request.GET.get("recording_url", None)
    if recording_url == "true":
        items = items.exclude(Q(recording_url__isnull=True) | Q(recording_url=""))
    elif recording_url == "false":
        items = items.filter(Q(recording_url__isnull=True) | Q(recording_url=""))

    if "technologies" in request.GET:
        values = request.GET.get("technologies").split(",")
        tech_query = Q()
        for value in values:
            tech_query |= Q(event_type__technologies__icontains=value.strip())
        items = items.filter(tech_query)

    lookup["ending_at__gte"] = timezone.now()
    if "past" in request.GET:
        if request.GET.get("past") == "true":
            lookup.pop("ending_at__gte")
            lookup["starting_at__lte"] = timezone.now()

    if "all_time" in request.GET and request.GET.get("all_time") == "true":
        if "ending_at__gte" in lookup:
            lookup.pop("ending_at__gte")
        if "starting_at__lte" in lookup:
            lookup.pop("starting_at__lte")

    start = request.GET.get("start")
    end = request.GET.get("end")
    ago = request.GET.get("ago")

    if start is not None or end is not None or ago is not None:
        lang = get_user_language(request)
        lookup.pop("ending_at__gte", None)
        lookup.pop("starting_at__lte", None)

        if ago is not None:
            if start is not None or end is not None:
                raise ValidationException(
                    translation(
                        lang,
                        en="The ago param cannot be combined with start or end",
                        es="El parámetro ago no se puede combinar con start o end",
                        slug="ago-with-start-or-end",
                    ),
                    code=400,
                )

            now = timezone.now()
            lookup["ending_at__gte"] = _parse_ago_ms(ago, lang, now)

        else:
            start_value = None
            if start is not None:
                start_value, _ = _parse_event_range_param(start, lang, "invalid-start-date")
                lookup["ending_at__gte"] = start_value

            if end is not None:
                end_value, end_is_date_only = _parse_event_range_param(end, lang, "invalid-end-date")
                if end_is_date_only:
                    end_value += timedelta(days=1)
                    lookup["starting_at__lt"] = end_value
                    start_after_end = start_value is not None and start_value >= end_value
                else:
                    lookup["starting_at__lte"] = end_value
                    start_after_end = start_value is not None and start_value > end_value

                if start_after_end:
                    raise ValidationException(
                        translation(
                            lang,
                            en="The start date must be before the end date",
                            es="La fecha de inicio debe ser anterior a la fecha de fin",
                            slug="start-after-end",
                        ),
                        code=400,
                    )

    items = items.filter(**lookup).order_by("starting_at")
    items = actions.exclude_events_denied_for_user(items, request.user)

    serializer = EventSmallSerializer(items, many=True)
    return Response(serializer.data)


class EventPublicView(APIView):

    permission_classes = [AllowAny]

    def get(self, request, event_slug=None, format=None):
        lang = get_user_language(request)

        if event_slug is not None:
            event = Event.objects.filter(slug=event_slug).first()

            if not event:
                raise ValidationException(
                    translation(
                        lang,
                        en="Event not found or you dont have access",
                        es="Evento no encontrado o no tienes acceso",
                        slug="not-found",
                    ),
                    code=404,
                )

            # Keep the public detail visible so the frontend can disable join via denied_plans.
            # Join / live-stream still enforce user_has_denied_plan_for_event.
            # Authenticated denied users get recording_url stripped in the serializer.
            include_context_info = request.query_params.get("context") == "true"
            serializer = EventPublicBigSerializer(
                event,
                many=False,
                context={
                    "include_context": include_context_info,
                    "user": request.user,
                    "request": request,
                },
            )
            return Response(serializer.data)


class EventView(APIView):

    def get(self, request, format=None):

        items = Event.objects.all()
        lookup = {}

        if "city" in self.request.GET:
            city = self.request.GET.get("city")
            lookup["venue__city__iexact"] = city

        if "country" in self.request.GET:
            value = self.request.GET.get("city")
            lookup["venue__country__iexact"] = value

        if "zip_code" in self.request.GET:
            value = self.request.GET.get("city")
            lookup["venue__zip_code"] = value

        lookup["starting_at__gte"] = timezone.now()
        if "past" in self.request.GET:
            if self.request.GET.get("past") == "true":
                lookup.pop("starting_at__gte")
                lookup["starting_at__lte"] = timezone.now()

        items = items.filter(**lookup).order_by("-created_at")

        serializer = EventSmallSerializer(items, many=True)
        return Response(serializer.data)

    def post(self, request, format=None):
        serializer = EventSerializer(data=request.data, context={"academy_id": None})
        if serializer.is_valid():
            serializer.save()
            return Response(serializer.data, status=status.HTTP_201_CREATED)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class UserEventCheckinView(APIView):
    """
    Return future and past events of the user. Accepts query parameters 'upcoming' and 'past' for filtering.
    If no parameters are provided, returns both upcoming and past events.
    """

    def get(self, request):
        user = request.user

        user_checkins = EventCheckin.objects.filter(attendee=user).select_related("event")
        event_ids = user_checkins.values_list("event_id", flat=True)

        events = Event.objects.filter(id__in=event_ids)

        lookup = {}

        if self.request.GET.get("upcoming", "") == "true":
            lookup["ending_at__gte"] = timezone.now()
        elif self.request.GET.get("past", "") == "true":
            lookup["starting_at__lte"] = timezone.now()

        events = events.filter(**lookup)
        events = events.order_by("starting_at")

        serializer = EventSmallSerializer(events, many=True, context={"user": user})
        return Response(serializer.data)


class EventMeView(APIView):
    extensions = APIViewExtensions(cache=EventCache, cache_per_user=True, paginate=True)

    def get(self, request, event_id=None):

        handler = self.extensions(request)

        cache = handler.cache.get()
        if cache is not None:
            return cache

        # items = get_my_event_types(request.user)
        lang = get_user_language(request)

        if event_id is not None:
            # TODO: Add filter by event types again
            # single_event = Event.objects.filter(id=event_id, event_type__in=items).first()
            single_event = Event.objects.filter(id=event_id).first()

            if not single_event:
                raise ValidationException(
                    translation(
                        lang,
                        en="Event not found or you dont have access",
                        es="Evento no encontrado o no tienes acceso",
                        slug="not-found",
                    ),
                    code=404,
                )

            _r = self.request.GET.get("redirect", "false")

            # DEPRECATED: due we have a new endpoint that manages the EventTypeSet consumables
            if _r == "true":
                if single_event is None:
                    return render_message(
                        request, "Event not found or you dont have access", academy=single_event.academy
                    )
                if single_event.live_stream_url is None or single_event.live_stream_url == "":
                    return render_message(request, "Event live stream URL is not found", academy=single_event.academy)
                return redirect(single_event.live_stream_url)

            serializer = EventBigSerializer(
                single_event,
                many=False,
                context={"user": request.user, "request": request},
            )
            return Response(serializer.data)

        # TODO: Add filter for my event types again
        items = Event.objects.filter(status="ACTIVE")
        lookup = {}

        online_event = self.request.GET.get("online_event", "")
        if online_event == "true":
            lookup["online_event"] = True
        elif online_event == "false":
            lookup["online_event"] = False

        if self.request.GET.get("upcoming", "") == "true":
            lookup["ending_at__gte"] = timezone.now()

        elif self.request.GET.get("past", "") == "true":
            lookup["starting_at__lte"] = timezone.now()

        items = items.order_by("starting_at")
        items = items.filter(**lookup)
        items = actions.exclude_events_denied_for_user(items, request.user)
        items = handler.queryset(items)
        serializer = EventBigSerializer(
            items,
            many=True,
            context={"user": request.user, "request": request},
        )

        return handler.response(serializer.data)


class MeLiveClassView(APIView):
    extensions = APIViewExtensions(cache=LiveClassCache, sort="-starting_at", paginate=True)

    def get(self, request):
        handler = self.extensions(request)

        cache = handler.cache.get()
        if cache is not None:
            return cache

        lang = get_user_language(request)

        query = handler.lookup.build(
            lang,
            strings={
                "exact": [
                    "remote_meeting_url",
                ],
            },
            bools={
                "is_null": ["ended_at"],
            },
            datetimes={
                "gte": ["starting_at"],
                "lte": ["ending_at"],
            },
            slugs=[
                "cohort_time_slot__cohort",
                "cohort_time_slot__cohort__academy",
                "cohort_time_slot__cohort__syllabus_version__syllabus",
            ],
            overwrite={
                "cohort": "cohort_time_slot__cohort",
                "academy": "cohort_time_slot__cohort__academy",
                "syllabus": "cohort_time_slot__cohort__syllabus_version__syllabus",
                "start": "starting_at",
                "end": "ending_at",
                "upcoming": "ended_at",
            },
        )

        items = LiveClass.objects.filter(query, cohort_time_slot__cohort__cohortuser__user=request.user)

        items = handler.queryset(items)
        serializer = GetLiveClassSerializer(items, many=True)

        return handler.response(serializer.data)


class PublicLiveClassView(APIView):
    extensions = APIViewExtensions(cache=LiveClassCache, sort="-starting_at", paginate=True)
    permission_classes = [AllowAny]

    def get(self, request):
        handler = self.extensions(request)

        cache = handler.cache.get()
        if cache is not None:
            return cache

        lang = get_user_language(request)

        query = handler.lookup.build(
            lang,
            strings={
                "exact": [
                    "remote_meeting_url",
                ],
            },
            bools={
                "is_null": ["ended_at"],
            },
            datetimes={
                "gte": ["starting_at"],
                "lte": ["ending_at"],
            },
            slugs=[
                "cohort_time_slot__cohort",
                "cohort_time_slot__cohort__academy",
                "cohort_time_slot__cohort__syllabus_version__syllabus",
            ],
            overwrite={
                "cohort": "cohort_time_slot__cohort",
                "academy": "cohort_time_slot__cohort__academy",
                "syllabus": "cohort_time_slot__cohort__syllabus_version__syllabus",
                "start": "starting_at",
                "end": "ending_at",
            },
        )

        items = LiveClass.objects.filter(query)

        # Handle upcoming filter manually to ensure we filter by ending_at >= now
        upcoming = request.GET.get("upcoming", None)
        if upcoming == "true":
            now = timezone.now()
            items = items.filter(ending_at__gte=now)

        items = handler.queryset(items)
        serializer = GetLiveClassSerializer(items, many=True)

        return handler.response(serializer.data)


@private_view()
@consume("live_class_join", consumer=live_class_by_url_param, format="html")
def join_live_class(request, token, live_class, lang):
    now = timezone.now()

    if live_class.starting_at > now:
        obj = {}
        if live_class.cohort_time_slot.cohort.academy:
            obj["COMPANY_INFO_EMAIL"] = live_class.cohort_time_slot.cohort.academy.feedback_email
            obj["COMPANY_LEGAL_NAME"] = (
                live_class.cohort_time_slot.cohort.academy.legal_name or live_class.cohort_time_slot.cohort.academy.name
            )
            obj["COMPANY_LOGO"] = live_class.cohort_time_slot.cohort.academy.logo_url
            obj["COMPANY_NAME"] = live_class.cohort_time_slot.cohort.academy.name

            if "heading" not in obj:
                obj["heading"] = live_class.cohort_time_slot.cohort.academy.name

        return render(
            request,
            "countdown.html",
            {
                "token": token.key,
                "event": LiveClassJoinSerializer(live_class).data,
                **obj,
            },
        )

    is_teacher = CohortUser.objects.filter(
        cohort=live_class.cohort_time_slot.cohort, role__in=["TEACHER", "ASSISTANT"], user=request.user
    ).exists()

    if is_teacher and live_class.started_at is None:
        mark_live_class_as_started.delay(live_class.id)

    return redirect(live_class.cohort_time_slot.cohort.online_meeting_url)


class AcademyLiveClassView(APIView):
    extensions = APIViewExtensions(sort="-starting_at", paginate=True)

    @capable_of("read_liveclass")
    def get(self, request, live_class_id=None, academy_id=None):
        from .models import LiveClass

        lang = get_user_language(request)

        # If live_class_id is provided, return a single live class
        if live_class_id is not None:
            live_class = LiveClass.objects.filter(id=live_class_id).first()

            if not live_class:
                raise ValidationException(
                    translation(
                        lang,
                        en=f"Live class not found for this academy {academy_id}",
                        es=f"Clase en vivo no encontrada para esta academia {academy_id}",
                        slug="not-found",
                    ),
                    404,
                )

            # Check if live class belongs to the academy (either through cohort_time_slot or direct cohort)
            belongs_to_academy = False
            if live_class.cohort_time_slot and live_class.cohort_time_slot.cohort.academy.id == int(academy_id):
                belongs_to_academy = True
            elif live_class.cohort and live_class.cohort.academy.id == int(academy_id):
                belongs_to_academy = True

            if not belongs_to_academy:
                raise ValidationException(
                    translation(
                        lang,
                        en=f"Live class not found for this academy {academy_id}",
                        es=f"Clase en vivo no encontrada para esta academia {academy_id}",
                        slug="not-found",
                    ),
                    404,
                )

            serializer = GetLiveClassBigSerializer(live_class, many=False)
            return Response(serializer.data, status=status.HTTP_200_OK)

        # Otherwise, return list of live classes
        handler = self.extensions(request)

        # Custom handler for cohort querystring to support both paths
        def cohort_filter(value):
            cohort_id = value
            return Q(cohort_time_slot__cohort__id=cohort_id) | Q(cohort__id=cohort_id)

        query = handler.lookup.build(
            lang,
            strings={
                "exact": [
                    "remote_meeting_url",
                    "cohort_time_slot__cohort__cohortuser__user__email",
                ],
            },
            bools={
                "is_null": ["ended_at"],
                "exact": ["is_holiday", "is_skipped"],
            },
            datetimes={
                "gte": ["starting_at"],
                "lte": ["ending_at"],
            },
            slugs=[
                "cohort_time_slot__cohort__cohortuser__user",
                "cohort_time_slot__cohort",
                "cohort_time_slot__cohort__academy",
                "cohort_time_slot__cohort__syllabus_version__syllabus",
                "cohort",  # Add direct cohort field
                "cohort__academy",  # Add cohort academy path
            ],
            overwrite={
                # Removed "cohort" from overwrite so custom_fields handler is used
                "academy": "cohort_time_slot__cohort__academy",
                "syllabus": "cohort_time_slot__cohort__syllabus_version__syllabus",
                "start": "starting_at",
                "end": "ending_at",
                "upcoming": "ended_at",
                "user": "cohort_time_slot__cohort__cohortuser__user",
                "user_email": "cohort_time_slot__cohort__cohortuser__user__email",
                "holiday": "is_holiday",
                "skipped": "is_skipped",
            },
            custom_fields={
                "cohort": cohort_filter,  # Use custom handler for cohort to support both paths
            },
        )

        # Use Q object to include both cohort_time_slot and direct cohort paths for academy filter
        academy_filter = Q(Q(cohort_time_slot__cohort__academy__id=academy_id) | Q(cohort__academy__id=academy_id))
        items = LiveClass.objects.filter(query & academy_filter)

        items = handler.queryset(items)
        serializer = GetLiveClassSerializer(items, many=True)

        return handler.response(serializer.data)

    @capable_of("crud_liveclass")
    def post(self, request, academy_id=None):
        lang = get_user_language(request)

        serializer = LiveClassSerializer(
            data=request.data,
            context={
                "lang": lang,
                "academy_id": academy_id,
            },
        )
        if serializer.is_valid():
            serializer.save()
            response_serializer = GetLiveClassSerializer(serializer.instance)
            return Response(response_serializer.data, status=status.HTTP_200_OK)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    @capable_of("crud_liveclass")
    def put(self, request, live_class_id, academy_id=None):
        lang = get_user_language(request)

        already = LiveClass.objects.filter(id=live_class_id).first()
        if already is None:
            raise ValidationException(
                translation(
                    lang,
                    en=f"Live class not found for this academy {academy_id}",
                    es=f"Clase en vivo no encontrada para esta academia {academy_id}",
                    slug="not-found",
                )
            )

        serializer = LiveClassSerializer(
            already,
            data=request.data,
            partial=True,
            context={
                "lang": lang,
                "academy_id": academy_id,
            },
        )
        if serializer.is_valid():
            serializer.save()
            return Response(serializer.data, status=status.HTTP_200_OK)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    @capable_of("crud_liveclass")
    def delete(self, request, live_class_id, academy_id=None):
        lang = get_user_language(request)

        live_class = LiveClass.objects.filter(id=live_class_id).first()
        if live_class is None:
            raise ValidationException(
                translation(
                    lang,
                    en=f"Live class not found for this academy {academy_id}",
                    es=f"Clase en vivo no encontrada para esta academia {academy_id}",
                    slug="not-found",
                )
            )

        # Check if live class belongs to the academy (either through cohort_time_slot or direct cohort)
        belongs_to_academy = False
        if live_class.cohort_time_slot and live_class.cohort_time_slot.cohort.academy.id == int(academy_id):
            belongs_to_academy = True
        elif live_class.cohort and live_class.cohort.academy.id == int(academy_id):
            belongs_to_academy = True

        if not belongs_to_academy:
            raise ValidationException(
                translation(
                    lang,
                    en=f"Live class not found for this academy {academy_id}",
                    es=f"Clase en vivo no encontrada para esta academia {academy_id}",
                    slug="not-found",
                )
            )

        # Only allow deletion if cohort_time_slot is null
        if live_class.cohort_time_slot is not None:
            raise ValidationException(
                translation(
                    lang,
                    en="Cannot delete live class because it is associated with a cohort timeslot. Live classes associated with timeslots are managed automatically.",
                    es="No se puede eliminar la clase en vivo porque está asociada con un horario de cohorte. Las clases en vivo asociadas con horarios se gestionan automáticamente.",
                    slug="cannot-delete-timeslot-associated",
                )
            )

        live_class.delete()
        return Response(None, status=status.HTTP_204_NO_CONTENT)


class AcademyLiveClassJoinView(APIView):

    @capable_of("start_or_end_class")
    def get(self, request, hash, academy_id=None):
        lang = get_user_language(request)

        live_class = LiveClass.objects.filter(
            cohort_time_slot__cohort__cohortuser__user=request.user,
            cohort_time_slot__cohort__academy__id=int(academy_id),
            hash=hash,
        ).first()

        if not live_class:
            raise ValidationException(
                translation(lang, en="Live class not found", es="Clase en vivo no encontrada", slug="not-found")
            )

        if not live_class.cohort_time_slot.cohort.online_meeting_url:
            message = translation(
                lang,
                en="Live class has no online meeting url",
                es="La clase en vivo no tiene una URL de reunión en línea",
                slug="no-meeting-url",
            )
            return render_message(request, message, status=400, academy=live_class.cohort_time_slot.cohort.academy)

        return redirect(live_class.cohort_time_slot.cohort.online_meeting_url)


class AcademyEventView(APIView, GenerateLookupsMixin):

    extensions = APIViewExtensions(cache=EventCache, sort="-starting_at", paginate=True)

    @capable_of("read_event")
    def get(self, request, academy_id=None, event_id=None):
        handler = self.extensions(request)

        cache = handler.cache.get()
        if cache is not None:
            return cache

        if event_id is not None:
            single_event = Event.objects.filter(id=event_id, academy__id=academy_id).first()
            if single_event is None:
                raise ValidationException("Event not found", 404)

            serializer = AcademyEventSmallSerializer(single_event, many=False)
            return handler.response(serializer.data)

        items = Event.objects.filter(academy__id=academy_id)
        lookup = {}

        city = self.request.GET.get("city")
        if city:
            lookup["venue__city__iexact"] = city

        country = self.request.GET.get("country")
        if country:
            lookup["venue__country__iexact"] = country

        zip_code = self.request.GET.get("zip_code")
        if zip_code:
            lookup["venue__zip_code"] = zip_code

        upcoming = self.request.GET.get("upcoming")
        past = self.request.GET.get("past")

        if upcoming:
            lookup["starting_at__gte"] = timezone.now()
        elif past:
            if "starting_at__gte" in lookup:
                lookup.pop("starting_at__gte")
            if past == "true":
                lookup["starting_at__lte"] = timezone.now()

        status = self.request.GET.get("status")
        if status:
            lookup["status__iexact"] = status

        items = items.filter(**lookup)

        # Handle like filter for event titles (case-insensitive search)
        like = self.request.GET.get("like")
        if like:
            items = items.filter(title__icontains=like)

        # Check if CSV format is requested (detected from URL path)
        if request.path.endswith(".csv"):
            return self._async_export_as_csv(items, academy_id)

        # Default JSON response
        items = handler.queryset(items)
        serializer = EventSmallSerializerNoAcademy(items, many=True)

        return handler.response(serializer.data)

    def _async_export_as_csv(self, queryset, academy_id):
        """Export events to CSV format asynchronously (following AdminExportCsvMixin pattern)"""
        from breathecode.authenticate.actions import get_user_language
        from breathecode.events.models import Event
        from breathecode.monitoring.tasks import async_download_csv

        lang = get_user_language(self.request)
        meta = Event._meta
        ids = list(queryset.values_list("pk", flat=True))

        if not ids:
            raise ValidationException(
                translation(
                    lang,
                    en="No events found to export",
                    es="No se encontraron eventos para exportar",
                    slug="no-events-to-export",
                ),
                404,
            )

        # Use the exact same pattern as AdminExportCsvMixin
        async_download_csv.delay(Event.__module__, meta.object_name, ids, academy_id)

        return Response(
            {
                "message": translation(
                    lang,
                    en="Data is being downloaded, check downloads for status.",
                    es="Los datos se están descargando, revisa downloads para el estado.",
                    slug="csv-export-started",
                ),
                "total_events": len(ids),
            },
            status=202,
        )

    @capable_of("crud_event")
    def post(self, request, format=None, academy_id=None):
        lang = get_user_language(request)

        academy = Academy.objects.filter(id=academy_id).first()
        if academy is None:
            raise ValidationException(
                translation(
                    lang,
                    en=f"Academy {academy_id} not found",
                    es=f"Academia {academy_id} no encontrada",
                    slug="academy-not-found",
                )
            )

        create_meet = request.data.get("create_meet", False)
        if isinstance(create_meet, str):
            create_meet = create_meet.lower() in ["1", "true", "yes"]

        meet_private = request.data.get("meet_private", True)
        if isinstance(meet_private, str):
            meet_private = meet_private.lower() in ["1", "true", "yes"]

        data = {}
        for key in request.data.keys():
            if key in ("create_meet", "meet_private"):
                continue
            data[key] = request.data.get(key)

        data["sync_status"] = "PENDING"

        serializer = EventSerializer(
            data={**data, "academy": academy.id},
            context={
                "lang": lang,
                "academy_id": academy_id,
                "allow_missing_live_stream_url": bool(create_meet),
                "request": request,
            },
        )
        if serializer.is_valid():
            with transaction.atomic():
                event = serializer.save()

                if (
                    create_meet
                    and getattr(event, "online_event", False)
                    and not getattr(event, "live_stream_url", None)
                ):
                    provider = request.data.get("meeting_provider")

                    if not provider:
                        event_settings = AcademyEventSettings.objects.filter(academy=academy).first()
                        if event_settings and event_settings.default_meeting_provider:
                            provider = event_settings.default_meeting_provider
                        else:
                            provider = os.getenv("DEFAULT_MEETING_PROVIDER", "daily")

                    try:
                        if provider == "daily":
                            margin = timedelta(hours=1)
                            target_end = (event.ending_at or (event.starting_at + timedelta(hours=3))) + margin
                            exp_epoch = int(target_end.timestamp())
                            room = DailyClient(academy=academy).create_room(exp_in_epoch=exp_epoch)
                            if room and room.get("url"):
                                event.live_stream_url = room["url"]
                                event.save(update_fields=["live_stream_url"])

                        else:
                            meet_base = (
                                getattr(settings, "LIVEKIT_MEET_URL", os.getenv("LIVEKIT_MEET_URL")) or ""
                            ).rstrip("/")
                            if not meet_base:
                                raise ValidationException(
                                    translation(
                                        lang,
                                        en="LIVEKIT_MEET_URL is not configured",
                                        es="LIVEKIT_MEET_URL no está configurada",
                                    ),
                                    code=500,
                                )
                            event.live_stream_url = f"{meet_base}/rooms/event-{event.id}"
                            event.save(update_fields=["live_stream_url"])

                            if not LiveKitAdmin(academy=academy).validate_credentials():
                                raise ValidationException(
                                    translation(
                                        lang,
                                        en="Failed to validate LiveKit credentials",
                                        es="Falló la validación de las credenciales de LiveKit",
                                    ),
                                    code=500,
                                )
                            tasks_events.create_livekit_room_for_event.delay(event.id)

                        serializer = EventSerializer(event, many=False)
                    except Exception as e:
                        logger.error(
                            f"Failed to auto-create meeting room for event {getattr(event, 'id', None)} in academy {academy_id}: {str(e)}"
                        )
                        raise ValidationException(
                            f"Failed to auto-create meeting room for event {getattr(event, 'id', None)} in academy {academy_id}: {str(e)}"
                        )

                return Response(serializer.data, status=status.HTTP_201_CREATED)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    @capable_of("crud_event")
    def put(self, request, academy_id=None, event_id=None):
        lang = get_user_language(request)

        data_list = request.data
        if not isinstance(request.data, list):

            # make it a list
            data_list = [dict(request.data)]

            if event_id is None:
                raise ValidationException("Missing event_id")

            event = Event.objects.filter(id=event_id, academy__id=academy_id).first()
            if event is None:
                raise ValidationException(
                    translation(
                        lang,
                        en=f"Event not found for this academy {academy_id}",
                        es=f"Evento no encontrado para esta academia {academy_id}",
                        slug="event-not-found",
                    )
                )

            data_list[0]["id"] = event.id

        all_events = []
        for data in data_list:

            if "id" not in data:
                raise ValidationException(
                    translation(
                        lang, en="Event id not found", es="No encontró el id del evento", slug="event-id-not-found"
                    )
                )

            instance = Event.objects.filter(id=data["id"], academy__id=academy_id).first()
            if not instance:
                raise ValidationException(
                    translation(
                        lang,
                        en=f"Event not found for this academy {academy_id}",
                        es=f"Evento no encontrado para esta academia {academy_id}",
                        slug="event-not-found",
                    )
                )
            all_events.append(instance)

        all_serializers = []
        index = -1
        for data in data_list:
            index += 1
            create_meet = data.get("create_meet")
            if isinstance(create_meet, str):
                create_meet = create_meet.lower() in ["1", "true", "yes"]
            meet_private = data.get("meet_private")
            if isinstance(meet_private, str):
                meet_private = meet_private.lower() in ["1", "true", "yes"]

            payload = {k: v for k, v in data.items() if k not in ("create_meet", "meet_private")}

            serializer = EventPUTSerializer(
                all_events[index],
                data=payload,
                context={
                    "lang": lang,
                    "request": request,
                    "academy_id": academy_id,
                    "allow_missing_live_stream_url": bool(create_meet),
                },
            )
            all_serializers.append(serializer)
            if not serializer.is_valid():
                return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        with transaction.atomic():
            all_events_saved = []
            for idx, serializer in enumerate(all_serializers):
                original_starting_at = all_events[idx].starting_at
                original_ending_at = all_events[idx].ending_at
                event = serializer.save()
                all_events_saved.append(event)

                data = data_list[idx] if idx < len(data_list) else {}

                create_meet = data.get("create_meet")
                if isinstance(create_meet, str):
                    create_meet = create_meet.lower() in ["1", "true", "yes"]

                if create_meet and getattr(event, "online_event", False):
                    provider = data.get("meeting_provider")

                    if not provider:
                        event_settings = AcademyEventSettings.objects.filter(academy=event.academy).first()
                        if event_settings and event_settings.default_meeting_provider:
                            provider = event_settings.default_meeting_provider
                        else:
                            provider = os.getenv("DEFAULT_MEETING_PROVIDER", "daily")

                    try:
                        if provider == "daily":
                            margin = timedelta(hours=1)
                            target_end = (event.ending_at or (event.starting_at + timedelta(hours=3))) + margin
                            exp_epoch = int(target_end.timestamp())

                            room = DailyClient(academy=event.academy).create_room(exp_in_epoch=exp_epoch)
                            if room and room.get("url"):
                                event.live_stream_url = room["url"]
                                event.save(update_fields=["live_stream_url"])

                        elif provider == "livekit":
                            meet_base = (
                                getattr(settings, "LIVEKIT_MEET_URL", os.getenv("LIVEKIT_MEET_URL")) or ""
                            ).rstrip("/")
                            if meet_base:
                                event.live_stream_url = f"{meet_base}/rooms/event-{event.id}"
                                event.save(update_fields=["live_stream_url"])
                                tasks_events.create_livekit_room_for_event.delay(event.id)
                    except Exception as e:
                        logger.error(
                            f"Failed to auto-create/extend meeting room on PUT for academy {academy_id}: {str(e)}"
                        )
                        raise ValidationException(
                            f"Failed to auto-create/extend meeting room on PUT for academy {academy_id}: {str(e)}"
                        )
                elif not create_meet and getattr(event, "online_event", False):
                    date_changed = original_starting_at != event.starting_at or original_ending_at != event.ending_at
                    live_stream_url = getattr(event, "live_stream_url", None)
                    if date_changed and live_stream_url and "daily.co" in live_stream_url.lower():
                        try:
                            margin = timedelta(hours=1)
                            target_end = (event.ending_at or (event.starting_at + timedelta(hours=3))) + margin
                            exp_epoch = int(target_end.timestamp())
                            parsed = urlparse(live_stream_url)
                            room_name = parsed.path.strip("/").split("/")[-1]
                            DailyClient(academy=event.academy).extend_room(name=room_name, exp_in_epoch=exp_epoch)
                            logger.info(
                                f"Extended Daily.co room {room_name} for event {event.id} "
                                f"(new expiration: {target_end.isoformat()})"
                                f"(current date: {datetime.now().isoformat()})"
                            )
                        except Exception as extend_error:
                            error_str = str(extend_error)
                            raise ValidationException(
                                translation(
                                    lang,
                                    en=f"Cannot change event date: Failed to extend Daily.co room. "
                                    f"Error: {error_str}",
                                    es=f"No se puede cambiar la fecha del evento: Falló al extender la sala de Daily.co. "
                                    f"Error: {error_str}",
                                    slug="failed-to-extend-room",
                                )
                            )

        if isinstance(request.data, list):
            serializer = EventSerializer(all_events_saved, many=True)
        else:
            serializer = EventSerializer(all_events_saved.pop(), many=False)

        return Response(serializer.data, status=status.HTTP_200_OK)

    @capable_of("crud_event")
    def delete(self, request, academy_id=None, event_id=None):
        lookups = self.generate_lookups(request, many_fields=["id"])

        if not lookups and not event_id:
            raise ValidationException("provide arguments in the url", code=400, slug="without-lookups-and-event-id")

        if lookups and event_id:
            raise ValidationException(
                "event_id in url " "in bulk mode request, use querystring style instead",
                code=400,
                slug="lookups-and-event-id-together",
            )

        if lookups:
            alls = Event.objects.filter(**lookups)
            valids = alls.filter(academy__id=academy_id, status="DRAFT")
            from_other_academy = alls.exclude(academy__id=academy_id)
            not_draft = alls.exclude(status="DRAFT")

            responses = []
            if valids:
                responses.append(MultiStatusResponse(code=204, queryset=valids))

            if from_other_academy:
                responses.append(
                    MultiStatusResponse(
                        "Event doest not exist or does not belong to this academy",
                        code=400,
                        slug="not-found",
                        queryset=from_other_academy,
                    )
                )

            if not_draft:
                responses.append(
                    MultiStatusResponse(
                        "Only draft events can be deleted", code=400, slug="non-draft-event", queryset=not_draft
                    )
                )

            if from_other_academy or not_draft:
                response = response_207(responses, "slug")
                valids.delete()
                return response

            valids.delete()
            return Response(None, status=status.HTTP_204_NO_CONTENT)

        event = Event.objects.filter(academy__id=academy_id, id=event_id).first()
        if event is None:
            raise ValidationException("Event doest not exist or does not belong to this academy", slug="not-found")

        if event.status != "DRAFT":
            raise ValidationException("Only draft events can be deleted", slug="non-draft-event")

        event.delete()
        return Response(None, status=status.HTTP_204_NO_CONTENT)


class AcademyEventJoinView(APIView):

    @capable_of("start_or_end_event")
    def get(self, request, event_id, academy_id=None):
        lang = get_user_language(request)

        event = Event.objects.filter(academy__id=int(academy_id), id=event_id).first()

        if not event:
            raise ValidationException(
                translation(lang, en="Event not found", es="Evento no encontrado", slug="not-found")
            )

        if event.status == SUSPENDED:
            message = translation(
                lang,
                en="This event was suspended for reasons that are out of our hands, contact support if you have any further questions",
                es="Este evento fue suspendido por razones fuera de nuestro control, contacte a soporte si tiene alguna pregunta adicional",
                slug="event-suspended",
            )
            return render_message(request, message, status=400, academy=event.academy)

        if not event.live_stream_url:
            message = translation(
                lang,
                en="Event has no live stream url",
                es="Evento no tiene url de live stream",
                slug="no-live-stream-url",
            )
            return render_message(request, message, status=400, academy=event.academy)

        return redirect(event.live_stream_url)


class AcademyEventSuspendView(APIView):

    @capable_of("crud_event")
    def put(self, request, event_id, academy_id=None):
        lang = get_user_language(request)

        event = Event.objects.filter(academy__id=int(academy_id), id=event_id).first()

        if not event:
            raise ValidationException(
                translation(
                    lang,
                    en=f"Event not found for this academy {academy_id}",
                    es=f"Evento no encontrado para esta academia {academy_id}",
                    slug="event-not-found",
                )
            )

        # Check if event has already started or is in the past
        now = timezone.now()
        if event.starting_at <= now:
            raise ValidationException(
                translation(
                    lang,
                    en="Only events that have not yet started and are scheduled for the future can be suspended",
                    es="Solo se pueden suspender eventos que aún no han comenzado y están programados para el futuro",
                    slug="event-already-started",
                ),
                code=400,
            )

        # Set event status to SUSPENDED
        event.status = SUSPENDED
        # Set live_stream_url to None
        event.live_stream_url = None
        event.save()

        # Extract optional suspension_reason from request payload
        suspension_reason = request.data.get("suspension_reason", None)

        # Queue email notification task with optional reason
        send_event_suspended_notification.delay(event.id, suspension_reason=suspension_reason)

        serializer = EventSerializer(event, many=False)
        return Response(serializer.data, status=status.HTTP_200_OK)


class AcademyEventRecordingView(APIView):

    @capable_of("crud_event")
    def put(self, request, event_id, academy_id=None):
        lang = get_user_language(request)

        event = Event.objects.filter(academy__id=int(academy_id), id=event_id).first()

        if not event:
            raise ValidationException(
                translation(
                    lang,
                    en=f"Event not found for this academy {academy_id}",
                    es=f"Evento no encontrado para esta academia {academy_id}",
                    slug="event-not-found",
                )
            )

        recording_url = request.data.get("recording_url")
        if not recording_url or not str(recording_url).startswith(("http://", "https://")):
            raise ValidationException(
                translation(
                    lang,
                    en="The recording URL must be a valid URL starting with http:// or https://",
                    es="La URL de grabación debe ser una URL válida que comience con http:// o https://",
                    slug="invalid-recording-url",
                ),
                code=400,
            )

        now = timezone.now()
        event_finished = event.status == FINISHED or (event.ending_at is not None and event.ending_at < now)
        if not event_finished:
            raise ValidationException(
                translation(
                    lang,
                    en="The recording can only be published after the event has finished",
                    es="La grabación solo puede publicarse después de que el evento haya terminado",
                    slug="event-not-finished",
                ),
                code=400,
            )

        event.recording_url = recording_url
        event.save()

        serializer = EventSerializer(event, many=False)
        return Response(serializer.data, status=status.HTTP_200_OK)


class AcademyEventHostView(APIView):

    @capable_of("crud_event")
    def post(self, request, event_id, academy_id=None):
        """
        Create an inactive (zombie) user for an event host and assign them to the event.
        Sends an invitation email to the host.
        """
        lang = get_user_language(request)

        # Get the event
        event = Event.objects.filter(academy__id=int(academy_id), id=event_id).first()

        if not event:
            raise ValidationException(
                translation(
                    lang,
                    en=f"Event not found for this academy {academy_id}",
                    es=f"Evento no encontrado para esta academia {academy_id}",
                    slug="event-not-found",
                )
            )

        # Validate required fields
        host_name = request.data.get("host")
        host_email = request.data.get("host_email")

        if not host_name:
            raise ValidationException(
                translation(
                    lang,
                    en="Host name is required",
                    es="El nombre del host es requerido",
                    slug="host-name-required",
                )
            )

        if not host_email:
            raise ValidationException(
                translation(
                    lang,
                    en="Host email is required",
                    es="El email del host es requerido",
                    slug="host-email-required",
                )
            )

        # Get profile data if provided
        profile_data = {}
        profile_fields = [
            "avatar_url",
            "bio",
            "phone",
            "twitter_username",
            "github_username",
            "portfolio_url",
            "linkedin_url",
            "blog",
        ]
        for field in profile_fields:
            if field in request.data:
                profile_data[field] = request.data.get(field)

        # Create zombie user and profile
        host_user = actions.create_external_event_host(
            name=host_name, email=host_email, academy=event.academy, **profile_data
        )

        # Assign host to event
        event.host_user = host_user
        event.host = host_name  # Also update the host name field
        event.save()

        # Create and send invite
        invite = actions.create_event_host_invite(
            user=host_user, event=event, academy=event.academy, author=request.user
        )

        # Refresh user to ensure profile relationship is loaded
        host_user.refresh_from_db()

        # Return the created user and invite info
        from breathecode.authenticate.serializers import UserBigSerializer, UserInviteSerializer

        return Response(
            {
                "user": UserBigSerializer(host_user, many=False).data,
                "invite": UserInviteSerializer(invite, many=False).data,
                "event_id": event.id,
                "message": "Host user created and invitation sent",
            },
            status=status.HTTP_201_CREATED,
        )

    @capable_of("crud_event")
    def put(self, request, event_id, user_id, academy_id=None):
        """
        Update the profile of an event host.
        Only updates profile fields (avatar_url, bio, phone, social media, etc.)
        """
        lang = get_user_language(request)

        # Get the event
        event = Event.objects.filter(academy__id=int(academy_id), id=event_id).first()

        if not event:
            raise ValidationException(
                translation(
                    lang,
                    en=f"Event not found for this academy {academy_id}",
                    es=f"Evento no encontrado para esta academia {academy_id}",
                    slug="event-not-found",
                )
            )

        # Get the user
        user = User.objects.filter(id=user_id).first()
        if not user:
            raise ValidationException(
                translation(
                    lang,
                    en=f"User {user_id} not found",
                    es=f"Usuario {user_id} no encontrado",
                    slug="user-not-found",
                ),
                code=404,
            )

        # Verify the user is the host of this event
        if not event.host_user or event.host_user.id != int(user_id):
            raise ValidationException(
                translation(
                    lang,
                    en=f"User {user_id} is not the host of event {event_id}",
                    es=f"El usuario {user_id} no es el host del evento {event_id}",
                    slug="user-not-event-host",
                ),
                code=403,
            )

        # Verify the user has a ProfileAcademy for this academy (is staff or student)
        profile_academy = ProfileAcademy.objects.filter(user_id=user_id, academy_id=academy_id).first()

        if not profile_academy:
            raise ValidationException(
                translation(
                    lang,
                    en=f"User {user_id} is not a staff or student in this academy",
                    es=f"El usuario {user_id} no es personal o estudiante de esta academia",
                    slug="user-not-in-academy",
                ),
                code=403,
            )

        # Verify the ProfileAcademy is ACTIVE or the user is a zombie (inactive)
        if profile_academy.status != ACTIVE and user.is_active:
            raise ValidationException(
                translation(
                    lang,
                    en="Staff or student has not accepted the invitation to the academy and it's an active user in other academies",
                    es="El personal o estudiante no ha aceptado la invitación a la academia y es un usuario activo en otras academias",
                    slug="user-not-accepted-invitation",
                ),
                code=403,
            )

        profile, created = Profile.objects.get_or_create(user_id=user_id)

        # Update only profile fields (exclude user field from request data)
        profile_data = {}
        profile_fields = [
            "avatar_url",
            "bio",
            "phone",
            "twitter_username",
            "github_username",
            "portfolio_url",
            "linkedin_url",
            "blog",
        ]
        for field in profile_fields:
            if field in request.data:
                profile_data[field] = request.data.get(field)

        # Use ProfileSerializer from authenticate
        from breathecode.authenticate.serializers import GetProfileSerializer, ProfileSerializer

        serializer = ProfileSerializer(profile, data=profile_data, partial=True)
        if serializer.is_valid():
            updated_profile = serializer.save()
            response_serializer = GetProfileSerializer(updated_profile, many=False)
            return Response(response_serializer.data, status=status.HTTP_200_OK)

        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class EventTypeView(APIView):

    def get(self, request, format=None):

        items = EventType.objects.all()
        lookup = {}

        if "academy" in self.request.GET:
            value = self.request.GET.get("academy")
            lookup["academy__slug"] = value

        if "allow_shared_creation" in self.request.GET:
            value = self.request.GET.get("allow_shared_creation", "").lower()
            lookup["allow_shared_creation"] = value == "true"

        if "lang" in self.request.GET:
            value = self.request.GET.get("lang")
            lookup["lang"] = value

        items = items.filter(**lookup).order_by("-created_at")

        serializer = EventTypeSerializer(items, many=True)
        return Response(serializer.data)


class AcademyEventTypeView(APIView):

    @capable_of("read_event_type")
    def get(self, request, academy_id=None, event_type_slug=None):

        if event_type_slug is not None:
            event_type = (
                EventType.objects.filter(academy__id=academy_id, slug=event_type_slug)
                .prefetch_related(
                    "visibility_settings",
                    "visibility_settings__cohort",
                    "visibility_settings__syllabus",
                    "visibility_settings__academy",
                )
                .first()
            )
            if not event_type:
                raise ValidationException("Event Type not found for this academy", slug="event-type-not-found")

            serializer = EventTypeBigSerializer(event_type, many=False)
            return Response(serializer.data)

        items = EventType.objects.filter(Q(academy__id=academy_id) | Q(allow_shared_creation=True))
        lookup = {}

        if "academy" in self.request.GET:
            value = self.request.GET.get("academy")
            lookup["academy__slug"] = value

        if "allow_shared_creation" in self.request.GET:
            value = self.request.GET.get("allow_shared_creation", "").lower()
            lookup["allow_shared_creation"] = value == "true"

        items = (
            items.prefetch_related(
                "visibility_settings",
                "visibility_settings__cohort",
                "visibility_settings__syllabus",
                "visibility_settings__academy",
            )
            .filter(**lookup)
            .order_by("-created_at")
        )

        serializer = EventTypeBigSerializer(items, many=True)
        return Response(serializer.data)

    @capable_of("crud_event_type")
    def post(self, request, academy_id):
        serializer = PostEventTypeSerializer(data=request.data, context={"academy_id": academy_id})
        if serializer.is_valid():
            serializer.save()
            return Response(serializer.data, status=status.HTTP_201_CREATED)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    @capable_of("crud_event_type")
    def put(self, request, academy_id, event_type_slug=None):
        event_type = EventType.objects.filter(academy__id=academy_id, slug=event_type_slug).first()
        if not event_type:
            raise ValidationException("Event Type not found for this academy", slug="event-type-not-found")
        serializer = EventTypePutSerializer(event_type, data=request.data, context={"academy_id": academy_id})
        if serializer.is_valid():
            serializer.save()
            return Response(serializer.data, status=status.HTTP_200_OK)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class EventTypeVisibilitySettingView(APIView):
    """Show the visibility settings of a EventType."""

    extensions = APIViewExtensions(sort="-id")

    @capable_of("read_event_type")
    def get(self, request, event_type_slug, academy_id=None):
        handler = self.extensions(request)
        lang = get_user_language(request)

        event_type = EventType.objects.filter(slug=event_type_slug).first()
        if not event_type:
            raise ValidationException(
                translation(lang, en="Event type not found", es="Tipo de evento no encontrado", slug="not-found"),
            )

        if event_type.allow_shared_creation or event_type.academy.id == academy_id:
            items = event_type.visibility_settings.filter(academy__id=academy_id)

        # avoid show the visibility settings from a other academy if allow_shared_creation is false
        else:
            items = EventTypeVisibilitySetting.objects.none()

        items = handler.queryset(items)
        serializer = EventTypeVisibilitySettingSerializer(items, many=True)
        return handler.response(serializer.data)

    @capable_of("crud_event_type")
    def post(self, request, event_type_slug, academy_id=None):
        lang = get_user_language(request)

        academy = Academy.objects.filter(id=academy_id).first()

        event_type = EventType.objects.filter(slug=event_type_slug, academy=academy_id).first()
        if not event_type:
            raise ValidationException(
                translation(
                    lang, en="Event type not found", es="Tipo de evento no encontrado", slug="event-type-not-found"
                ),
            )

        syllabus = None
        if "syllabus" in request.data:
            syllabus = Syllabus.objects.filter(
                Q(academy_owner__id=academy_id) | Q(private=False), id=request.data["syllabus"]
            ).first()
            if syllabus is None:
                raise ValidationException(
                    translation(lang, en="Syllabus not found", es="Syllabus no encontrado", slug="syllabus-not-found"),
                )

        cohort = None
        if "cohort" in request.data:
            cohort = Cohort.objects.filter(id=request.data["cohort"], academy=academy_id).first()
            if cohort is None:
                raise ValidationException(
                    translation(lang, en="Cohort not found", es="Cohorte no encontrada", slug="cohort-not-found"),
                )

        visibility_setting, created = EventTypeVisibilitySetting.objects.get_or_create(
            syllabus=syllabus, academy=academy, cohort=cohort
        )

        if not event_type.visibility_settings.filter(id=visibility_setting.id).exists():
            event_type.visibility_settings.add(visibility_setting)

        serializer = EventTypeVisibilitySettingSerializer(visibility_setting, many=False)
        return Response(serializer.data, status=status.HTTP_201_CREATED if created else status.HTTP_200_OK)

    @capable_of("crud_event_type")
    def delete(self, request, event_type_slug, visibility_setting_id=None, academy_id=None):
        lang = get_user_language(request)

        event_type = EventType.objects.filter(slug=event_type_slug, academy=academy_id).first()
        if not event_type:
            raise ValidationException(
                translation(
                    lang, en="Event type not found", es="Tipo de evento no encontrado", slug="event-type-not-found"
                ),
            )

        item = EventTypeVisibilitySetting.objects.filter(id=visibility_setting_id, academy=academy_id).first()

        if not item:
            raise ValidationException(
                translation(
                    lang,
                    en="Event type visibility setting not found",
                    es="Configuración de visibilidad no encontrada",
                    slug="event-type-visibility-setting-not-found",
                ),
                code=404,
            )

        other_event_type = (
            EventType.objects.filter(visibility_settings__id=visibility_setting_id, academy=academy_id)
            .exclude(slug=event_type_slug)
            .exists()
        )

        if other_event_type:
            event_type.visibility_settings.remove(item)
            return Response(None, status=status.HTTP_204_NO_CONTENT)

        item.delete()

        return Response(None, status=status.HTTP_204_NO_CONTENT)


@private_view()
@consume("event_join", consumer=event_by_url_param, format="html")
def join_event(request, token, event):
    now = timezone.now()

    if event.status == SUSPENDED:
        lang = get_user_language(request)
        message = translation(
            lang,
            en="This event was suspended for reasons that are out of our hands, contact support if you have any further questions",
            es="Este evento fue suspendido por razones fuera de nuestro control, contacte a soporte si tiene alguna pregunta adicional",
            slug="event-suspended",
        )
        return render_message(request, message, status=400, academy=event.academy)

    if event.starting_at > now:
        obj = {}
        if event.academy:
            obj["COMPANY_INFO_EMAIL"] = event.academy.feedback_email
            obj["COMPANY_LEGAL_NAME"] = event.academy.legal_name or event.academy.name
            obj["COMPANY_LOGO"] = event.academy.logo_url
            obj["COMPANY_NAME"] = event.academy.name

            if "heading" not in obj:
                obj["heading"] = event.academy.name

        return render(
            request,
            "countdown.html",
            {
                "token": token.key,
                "event": EventJoinSmallSerializer(event).data,
                "attendees_preview": actions.get_event_attendees_preview(event),
                **obj,
            },
        )

    # Ensure group membership check-ins exist, then mark attendance on this event only
    if event.event_group:
        actions.register_to_event_or_group(
            {
                "event": event,
                "email": token.user.email,
                "attendee": token.user,
                "first_name": token.user.first_name,
                "last_name": token.user.last_name,
            }
        )

    checkin = EventCheckin.objects.filter(Q(email=token.user.email) | Q(attendee=token.user), event=event).first()
    if checkin is None:
        checkin = EventCheckin(event=event, attendee=token.user, email=token.user.email)

    if checkin.attended_at is None:

        checkin.status = "DONE"
        checkin.attended_at = now
        checkin.save()

        tasks_activity.add_activity.delay(
            checkin.attendee.id, "event_checkin_assisted", related_type="events.EventCheckin", related_id=checkin.id
        )

    try:
        base_url = (event.live_stream_url or "").strip()
        normalized = base_url.lower()
        if base_url and "daily.co" in normalized:
            first = (checkin.attendee.first_name or "").strip()
            last = (checkin.attendee.last_name or "").strip()
            name = f"{first} {last}".strip() or (getattr(checkin.attendee, "email", None) or "")

            data = {
                "subject": event.title or f"Event {event.id}",
                "room_url": event.live_stream_url,
                "userName": name,
                "backup_room_url": "",
                "leave_url": "close",
            }
            return render(request, "daily.html", data)

        if base_url and ("livekit" in normalized or "live-kit" in normalized):
            room = f"event-{event.id}"
            identity = str(checkin.attendee.username)
            first = (checkin.attendee.first_name or "").strip()
            last = (checkin.attendee.last_name or "").strip()
            name = f"{first} {last}".strip() or (getattr(checkin.attendee, "email", None) or "")
            client = LiveKitAdmin(academy=event.academy)

            payload = {
                "iss": client.get_api_key(),
                "sub": identity,
                "name": name,
                "nbf": int((now - timedelta(seconds=5)).timestamp()),
                "exp": int((now + timedelta(minutes=20)).timestamp()),
                "video": {"room": room, "roomJoin": True, "canPublish": True, "canSubscribe": True},
            }
            lk_token = jwt.encode(payload, client.get_api_secret(), algorithm="HS256")
            params = urlencode(
                {
                    "token": lk_token,
                    "serverUrl": client.get_server_url(),
                    "participantName": name,
                }
            )
            return redirect(f"{base_url}?{params}")
    except Exception as e:
        logger.error(f"Error joining livekit event: {str(e)}", exc_info=True)
        raise ValidationException(f"Error joining livekit event: {str(e)}")

    return redirect(event.live_stream_url)


class EventCheckinView(APIView):
    permission_classes = [AllowAny]

    def get(self, request, event_id):
        if event_id is None:
            raise ValidationException("event_id must not be null", status.HTTP_404_NOT_FOUND)

        try:
            event_id = int(event_id)
        except Exception:
            raise ValidationException(f"{event_id} must be am integer", slug="Event must be an integer")

        event_checkins = EventCheckin.objects.filter(event=event_id)

        serializer = EventCheckinSmallSerializer(event_checkins, many=True)

        return Response(serializer.data)


class EventMeCheckinView(APIView):

    def put(self, request, event_id):
        lang = get_user_language(request)
        # items = get_my_event_types(request.user)

        # event = Event.objects.filter(event_type__in=items, id=event_id).first()
        event = Event.objects.filter(id=event_id).first()
        if event is None:
            event = Event.objects.filter(id=event_id).first()
            if event is None or event.event_type is None:
                raise ValidationException(
                    translation(
                        lang,
                        en="This event was not found, or your current plan does not include access to it.",
                        es="El evento no se ha encontrado o tu plan no te permite asistir a este evento",
                        slug="event-not-found",
                    ),
                    code=404,
                )
            else:
                raise ValidationException(
                    translation(
                        lang,
                        en="Tu plan no te permite tener acceso a eventos de este tipo: " + event.event_type.name,
                        es="Your current plan does not include access to this type of events: " + event.event_type.name,
                        slug="event-not-found",
                    ),
                    code=404,
                )

        if actions.user_has_denied_plan_for_event(request.user, event):
            raise ValidationException(
                translation(
                    lang,
                    en="Your current plan does not allow access to this event",
                    es="Tu plan actual no te permite acceder a este evento",
                    slug="event-plan-denied",
                ),
                code=403,
            )

        serializer = PUTEventCheckinSerializer(event, request.data)
        if serializer.is_valid():
            serializer.save()
            return Response(serializer.data, status=status.HTTP_201_CREATED)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    def post(self, request, event_id):
        lang = get_user_language(request)
        # items = get_my_event_types(request.user)

        # event = Event.objects.filter(event_type__in=items, id=event_id).first()
        event = Event.objects.filter(id=event_id).first()
        if event is None:
            event = Event.objects.filter(id=event_id).first()
            if event is None or event.event_type is None:
                raise ValidationException(
                    translation(
                        lang,
                        en="This event was not found, or your current plan does not include access to it.",
                        es="El evento no se ha encontrado o tu plan no te permite asistir a este evento",
                        slug="event-not-found",
                    ),
                    code=404,
                )
            else:
                raise ValidationException(
                    translation(
                        lang,
                        en="Tu plan no te permite tener acceso a eventos de este tipo: " + event.event_type.name,
                        es="Your current plan does not include access to this type of events: " + event.event_type.name,
                        slug="event-not-found",
                    ),
                    code=404,
                )

        if actions.user_has_denied_plan_for_event(request.user, event):
            raise ValidationException(
                translation(
                    lang,
                    en="Your current plan does not allow access to this event",
                    es="Tu plan actual no te permite acceder a este evento",
                    slug="event-plan-denied",
                ),
                code=403,
            )

        serializer = POSTEventCheckinSerializer(
            data={**request.data, "email": request.user.email, "attendee": request.user.id, "event": event.id},
            context={"lang": lang, "user": request.user},
        )
        if serializer.is_valid():
            serializer.save()
            return Response(serializer.data, status=status.HTTP_201_CREATED)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class BulkEventCheckinUploadView(APIView):
    """
    POST /v1/events/academy/event/<event_id>/checkin/bulk: start bulk import (202 + job_id) or soft run (?soft=true).
    GET /v1/events/academy/event/<event_id>/checkin/bulk/<job_id>: poll job status from Redis.
    """

    @capable_of("crud_eventcheckin")
    def get(self, request, event_id=None, academy_id=None, job_id=None):
        from breathecode.events.bulk_event_checkin_manager import get_bulk_job_state

        academy_id = academy_id or get_current_academy(request, return_id=True)
        if not academy_id:
            raise ValidationException(
                "Missing academy_id parameter expected in query string or 'Academy' header",
                code=403,
                slug="missing-academy-id",
            )
        if not job_id:
            raise ValidationException("Missing job_id", code=400, slug="missing-job-id")

        state = get_bulk_job_state(job_id)
        if state is None:
            raise ValidationException("Bulk job not found or expired", code=404, slug="job-not-found")
        if state.get("academy_id") != academy_id:
            raise ValidationException("Job does not belong to this academy", code=404, slug="job-not-found")
        if state.get("event_id") != event_id:
            raise ValidationException("Job does not belong to this event", code=404, slug="job-not-found")

        response_state = {k: v for k, v in state.items() if k != "checkins"}
        return Response(response_state, status=status.HTTP_200_OK)

    @capable_of("crud_eventcheckin")
    def post(self, request, event_id=None, academy_id=None):
        from breathecode.events import tasks as events_tasks
        from breathecode.events.bulk_event_checkin_manager import (
            set_bulk_job_state,
            validate_bulk_event_checkin_row,
        )

        academy_id = academy_id or get_current_academy(request, return_id=True)
        if not academy_id:
            raise ValidationException(
                "Missing academy_id parameter expected in query string or 'Academy' header",
                code=403,
                slug="missing-academy-id",
            )

        event = Event.objects.filter(id=event_id, academy_id=academy_id).first()
        if not event:
            raise ValidationException(
                "Event not found or does not belong to this academy",
                slug="event-not-found",
                code=404,
            )

        data = request.data or {}
        checkins = data.get("checkins") or []
        if not isinstance(checkins, list) or len(checkins) == 0:
            raise ValidationException("checkins must be a non-empty array", code=400, slug="checkins-required")

        for row in checkins:
            if not (row.get("email") or "").strip():
                raise ValidationException("Each check-in must have an email", code=400, slug="email-required")

        run_marketing = bool(data.get("run_marketing"))
        if request.GET.get("run_marketing") == "true":
            run_marketing = True

        soft = request.GET.get("soft") == "true"
        if soft:
            results = []
            for index, row in enumerate(checkins):
                result = validate_bulk_event_checkin_row(
                    event_id=event_id,
                    academy_id=academy_id,
                    row_data=row,
                )
                result["index"] = index
                results.append(result)
            return Response(
                {"total": len(checkins), "results": results},
                status=status.HTTP_200_OK,
            )

        job_id = str(uuid.uuid4())
        set_bulk_job_state(
            job_id=job_id,
            status="pending",
            academy_id=academy_id,
            event_id=event_id,
            total=len(checkins),
            processed=0,
            results=[],
            checkins=checkins,
            author_user_id=request.user.id,
            run_marketing=run_marketing,
        )
        events_tasks.process_bulk_event_checkin_upload.delay(job_id)
        return Response(
            {
                "job_id": job_id,
                "status": "pending",
                "total": len(checkins),
                "message": (
                    f"Bulk check-in import started. Poll GET "
                    f"/v1/events/academy/event/{event_id}/checkin/bulk/{job_id} for status. "
                    "Recommended batch size is 500 rows or fewer per request."
                ),
            },
            status=status.HTTP_202_ACCEPTED,
        )


class AcademyEventCheckinView(APIView):

    extensions = APIViewExtensions(sort="-created_at", paginate=True)

    @capable_of("read_eventcheckin")
    def get(self, request, format=None, academy_id=None):
        handler = self.extensions(request)

        items = EventCheckin.objects.filter(event__academy__id=academy_id)
        lookup = {}

        if "status" in self.request.GET:
            value = self.request.GET.get("status")
            lookup["status"] = value

        if "event" in self.request.GET:
            value = self.request.GET.get("event")
            lookup["event__id"] = value

        if "event_group" in self.request.GET:
            value = self.request.GET.get("event_group")
            lookup["event__event_group"] = value

        like = self.request.GET.get("like")
        if "like" in self.request.GET:
            items = items.filter(
                Q(attendee__first_name__icontains=like)
                | Q(attendee__last_name__icontains=like)
                | Q(attendee__email__icontains=like)
                | Q(email__icontains=like)
                | Q(first_name__icontains=like)
                | Q(last_name__icontains=like)
            )

        start = request.GET.get("start", None)
        if start is not None:
            start_date = datetime.strptime(start, "%Y-%m-%d").date()
            items = items.filter(created_at__gte=start_date)

        end = request.GET.get("end", None)
        if end is not None:
            end_date = datetime.strptime(end, "%Y-%m-%d").date()
            items = items.filter(created_at__lte=end_date)

        items = items.filter(**lookup)

        # Check if CSV format is requested (detected from URL path)
        if request.path.endswith(".csv"):
            return self._async_export_as_csv(items, academy_id)

        # Default JSON response
        items = handler.queryset(items)
        serializer = EventCheckinSerializer(items, many=True)

        return handler.response(serializer.data)

    def _async_export_as_csv(self, queryset, academy_id):
        """Export event checkins to CSV format asynchronously"""
        from breathecode.authenticate.actions import get_user_language
        from breathecode.events.models import EventCheckin
        from breathecode.monitoring.tasks import async_download_csv

        lang = get_user_language(self.request)
        meta = EventCheckin._meta
        ids = list(queryset.values_list("pk", flat=True))

        if not ids:
            raise ValidationException(
                translation(
                    lang,
                    en="No event checkins found to export",
                    es="No se encontraron registros de asistencia para exportar",
                    slug="no-checkins-to-export",
                ),
                404,
            )

        # Use the exact same pattern as AdminExportCsvMixin
        async_download_csv.delay(EventCheckin.__module__, meta.object_name, ids, academy_id)

        return Response(
            {
                "message": translation(
                    lang,
                    en="Data is being downloaded, check downloads for status.",
                    es="Los datos se están descargando, revisa downloads para el estado.",
                    slug="csv-export-started",
                ),
                "total_checkins": len(ids),
            },
            status=202,
        )


@api_view(["POST"])
@permission_classes([AllowAny])
@renderer_classes([PlainTextRenderer])
def luma_webhook(request, organization_id):
    import json

    from django.http import HttpResponseForbidden

    if actions.is_luma_enabled() is False:
        return Response(
            "Luma event processing is disabled, set LUMA_EVENT_PROCESSING=1 to enable (enabled by default)",
            content_type="text/plain",
        )

    raw_body = request.body
    organization = Organization.objects.filter(id=organization_id).first()
    if not organization or not organization.luma_webhook_secret:
        return HttpResponseForbidden("Forbidden")

    signature_header = request.headers.get("Webhook-Signature") or request.META.get("HTTP_WEBHOOK_SIGNATURE")
    if not Luma.verify_webhook_signature(organization.luma_webhook_secret, signature_header, raw_body):
        return HttpResponseForbidden("Forbidden")

    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return HttpResponseForbidden("Forbidden")

    headers = {
        "Webhook-Id": request.headers.get("Webhook-Id") or request.META.get("HTTP_WEBHOOK_ID"),
    }

    webhook = Luma.add_webhook_to_log(payload, organization_id, headers)

    if webhook:
        async_luma_webhook.delay(webhook.id)
    else:
        logger.debug("One request cannot be parsed, maybe you should update `Luma.add_webhook_to_log`")
        logger.debug(payload)

    return Response("ok", content_type="text/plain")


@api_view(["POST"])
@permission_classes([AllowAny])
@renderer_classes([PlainTextRenderer])
def eventbrite_webhook(request, organization_id):
    if actions.is_eventbrite_enabled() is False:
        return Response(
            "Eventbrite integration is disabled, to activate add env variable EVENTBRITE=TRUE",
            content_type="text/plain",
        )

    webhook = Eventbrite.add_webhook_to_log(request.data, organization_id)

    if webhook:
        async_eventbrite_webhook.delay(webhook.id)
    else:
        logger.debug("One request cannot be parsed, maybe you should update `Eventbrite" ".add_webhook_to_log`")
        logger.debug(request.data)

    # async_eventbrite_webhook(request.data)
    return Response("ok", content_type="text/plain")


class AcademyOrganizerView(APIView):

    @capable_of("read_organization")
    def get(self, request, academy_id=None):

        orgs = Organizer.objects.filter(academy__id=academy_id)
        if orgs is None:
            raise ValidationException("Organizers not found for this academy", 404)

        serializer = OrganizerSmallSerializer(orgs, many=True)
        return Response(serializer.data)


# list venues
class AcademyOrganizationOrganizerView(APIView):

    @capable_of("read_organization")
    def get(self, request, academy_id=None):

        org = Organization.objects.filter(academy__id=academy_id).first()
        if org is None:
            raise ValidationException("Organization not found for this academy", 404)

        organizers = Organizer.objects.filter(organization_id=org.id)
        serializer = OrganizerSmallSerializer(organizers, many=True)
        return Response(serializer.data)

    @capable_of("crud_organization")
    def delete(self, request, academy_id=None, organizer_id=None):

        org = Organization.objects.filter(academy__id=academy_id).first()
        if org is None:
            raise ValidationException("Organization not found for this academy", 404)

        organizer = Organizer.objects.filter(organization_id=org.id, id=organizer_id).first()
        if organizer is None:
            raise ValidationException("Organizers not found for this academy organization", 404)

        organizer.academy = None
        organizer.save()

        serializer = OrganizerSmallSerializer(organizer, many=False)
        return Response(serializer.data)


# list venues
class AcademyOrganizationView(APIView):

    @capable_of("read_organization")
    def get(self, request, academy_id=None):

        org = Organization.objects.filter(academy__id=academy_id).first()
        if org is None:
            raise ValidationException("Organization not found for this academy", 404)

        serializer = OrganizationBigSerializer(org, many=False)
        return Response(serializer.data)

    @capable_of("crud_organization")
    def post(self, request, format=None, academy_id=None):

        organization = Organization.objects.filter(academy__id=academy_id).first()
        if organization:
            raise ValidationException("Academy already has an organization asociated", slug="already-created")

        serializer = OrganizationSerializer(data={**request.data, "academy": academy_id})
        if serializer.is_valid():
            serializer.save()
            return Response(serializer.data, status=status.HTTP_201_CREATED)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    @capable_of("crud_organization")
    def put(self, request, format=None, academy_id=None):

        organization = Organization.objects.filter(academy__id=academy_id).first()
        if not organization:
            raise ValidationException("Organization not found for this academy", slug="org-not-found")

        serializer = OrganizationSerializer(organization, data=request.data)
        if serializer.is_valid():
            serializer.save()
            return Response(serializer.data, status=status.HTTP_201_CREATED)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    @capable_of("crud_organization")
    def delete(self, request, format=None, academy_id=None):

        organization = Organization.objects.filter(academy__id=academy_id).first()
        if not organization:
            raise ValidationException("Organization not found for this academy", slug="org-not-found")

        organization.delete()

        return Response(None, status=status.HTTP_204_NO_CONTENT)


# list eventbride webhook
class OrganizationWebhookView(APIView, HeaderLimitOffsetPagination):

    @capable_of("read_organization")
    def get(self, request, academy_id=None):

        org = Organization.objects.filter(academy__id=academy_id).first()
        if not org:
            raise ValidationException("Academy has no organization", code=400, slug="organization-no-found")

        webhooks = EventbriteWebhook.objects.filter(organization_id=org.id).order_by("-updated_at")
        page = self.paginate_queryset(webhooks, request)
        serializer = EventbriteWebhookSerializer(page, many=True)
        if self.is_paginate(request):
            return self.get_paginated_response(serializer.data)
        else:
            return Response(serializer.data, status=200)


# list venues
class AcademyVenueView(APIView):

    @capable_of("read_event")
    def get(self, request, format=None, academy_id=None, user_id=None):

        venues = Venue.objects.filter(academy__id=academy_id).order_by("-created_at")

        serializer = VenueSerializer(venues, many=True)
        return Response(serializer.data)

    @capable_of("crud_event")
    def post(self, request, format=None, academy_id=None):
        lang = get_user_language(request)

        academy = Academy.objects.filter(id=academy_id).first()
        if academy is None:
            raise ValidationException(
                translation(
                    lang,
                    en=f"Academy {academy_id} not found",
                    es=f"Academia {academy_id} no encontrada",
                    slug="academy-not-found",
                )
            )

        serializer = PostVenueSerializer(
            data=request.data,
            context={
                "lang": lang,
                "academy_id": academy_id,
            },
        )
        if serializer.is_valid():
            serializer.save()
            return Response(VenueSerializer(serializer.instance).data, status=status.HTTP_201_CREATED)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


def ical_academies_repr(slugs=None, ids=None):
    ret = []

    if not ids:
        ids = []

    if not slugs:
        slugs = []

    if ids:
        ret = ret + list(Academy.objects.filter(id__in=ids).values_list("id", flat=True))

    if slugs:
        ret = ret + list(Academy.objects.filter(slug__in=slugs).values_list("id", flat=True))

    ret = sorted(list(dict.fromkeys(ret)))
    ret = ",".join([str(id) for id in ret])

    if ret:
        ret = f" ({ret})"

    return ret


def _get_ical_student_response(request, user_id: int) -> HttpResponse:
    """Build iCal feed for a student's cohort schedule (CohortTimeSlots). Used by ICalStudentView and ICalStudentMeView."""
    cohort_ids = (
        CohortUser.objects.filter(user__id=user_id, cohort__ending_date__isnull=False, cohort__never_ends=False)
        .values_list("cohort_id", flat=True)
        .exclude(cohort__stage="DELETED")
    )

    items = CohortTimeSlot.objects.filter(cohort__id__in=cohort_ids).order_by("id")

    upcoming = request.GET.get("upcoming")
    if upcoming == "true":
        now = timezone.now()
        items = items.filter(cohort__kickoff_date__gte=now)

    key = server_id()

    calendar = iCalendar()
    calendar.add("prodid", f"-//4Geeks//Student Schedule ({user_id}) {key}//EN")
    calendar.add("METHOD", "PUBLISH")
    calendar.add("X-WR-CALNAME", "Academy - Schedule")
    calendar.add("X-WR-CALDESC", "")
    calendar.add("REFRESH-INTERVAL;VALUE=DURATION", "PT15M")

    url = os.getenv("API_URL")
    if url:
        url = re.sub(r"/$", "", url) + "/v1/events/ical/student/" + str(user_id)
        calendar.add("url", url)

    calendar.add("version", "2.0")

    for item in items:
        event = iEvent()

        event.add("summary", item.cohort.name)
        event.add("uid", f"breathecode_cohort_time_slot_{item.id}_{key}")

        stamp = DatetimeInteger.to_datetime(item.timezone, item.starting_at)
        starting_at = fix_datetime_weekday(item.cohort.kickoff_date, stamp, next=True)
        event.add("dtstart", starting_at)
        event.add("dtstamp", stamp)

        until_date = item.removed_at or item.cohort.ending_date

        if not until_date:
            until_date = timezone.make_aware(datetime(year=2100, month=12, day=31, hour=12, minute=00, second=00))

        ending_at = DatetimeInteger.to_datetime(item.timezone, item.ending_at)
        ending_at = fix_datetime_weekday(item.cohort.kickoff_date, ending_at, next=True)
        event.add("dtend", ending_at)

        if item.recurrent:
            utc_ending_at = ending_at.astimezone(pytz.UTC)

            # is possible hour of cohort.ending_date are wrong filled, I's assumes the max diff between
            # summer/winter timezone should have two hours
            delta = timedelta(
                hours=utc_ending_at.hour - until_date.hour + 3,
                minutes=utc_ending_at.minute - until_date.minute,
                seconds=utc_ending_at.second - until_date.second,
            )

            event.add("rrule", {"freq": item.recurrency_type, "until": until_date + delta})

        teacher = CohortUser.objects.filter(role="TEACHER", cohort__id=item.cohort.id).first()

        if teacher:
            organizer = vCalAddress(f"MAILTO:{teacher.user.email}")

            if teacher.user.first_name and teacher.user.last_name:
                organizer.params["cn"] = vText(f"{teacher.user.first_name} " f"{teacher.user.last_name}")
            elif teacher.user.first_name:
                organizer.params["cn"] = vText(teacher.user.first_name)
            elif teacher.user.last_name:
                organizer.params["cn"] = vText(teacher.user.last_name)

            organizer.params["role"] = vText("OWNER")
            event["organizer"] = organizer

        location = item.cohort.academy.name

        if item.cohort.academy.website_url:
            location = f"{location} ({item.cohort.academy.website_url})"
        event["location"] = vText(item.cohort.online_meeting_url or item.cohort.academy.name)

        calendar.add_component(event)

    calendar_text = calendar.to_ical()

    response = HttpResponse(calendar_text, content_type="text/calendar")
    response["Content-Disposition"] = 'attachment; filename="calendar.ics"'
    return response


class ICalStudentMeView(APIView):
    """iCal feed for the authenticated user's cohort schedule. Use this URL in Google Calendar etc."""

    permission_classes = [IsAuthenticated]

    def get(self, request):
        return _get_ical_student_response(request, request.user.id)


class ICalStudentView(APIView):
    permission_classes = [AllowAny]

    def get(self, request, user_id):
        if not User.objects.filter(id=user_id).count():
            raise ValidationException("Student not exist", 404, slug="student-not-exist")

        return _get_ical_student_response(request, user_id)


class ICalCohortsView(APIView):
    permission_classes = [AllowAny]

    def get(self, request):
        ids = request.GET.get("academy", "")
        slugs = request.GET.get("academy_slug", "")

        ids = ids.split(",") if ids else []
        slugs = slugs.split(",") if slugs else []

        if ids:
            items = Cohort.objects.filter(ending_date__isnull=False, never_ends=False, academy__id__in=ids).order_by(
                "id"
            )

        elif slugs:
            items = Cohort.objects.filter(
                ending_date__isnull=False, never_ends=False, academy__slug__in=slugs
            ).order_by("id")

        else:
            items = []

        if not ids and not slugs:
            raise ValidationException(
                "You need to specify at least one academy or academy_slug (comma separated) in the querystring"
            )

        if Academy.objects.filter(id__in=ids).count() != len(ids) or Academy.objects.filter(
            slug__in=slugs
        ).count() != len(slugs):
            raise ValidationException("Some academy not exist")

        items = items.exclude(stage="DELETED")

        upcoming = request.GET.get("upcoming")
        if upcoming == "true":
            now = timezone.now()
            items = items.filter(kickoff_date__gte=now)

        academies_repr = ical_academies_repr(ids=ids, slugs=slugs)
        key = server_id()

        calendar = iCalendar()
        calendar.add("prodid", f"-//4Geeks//Academy Cohorts{academies_repr} {key}//EN")
        calendar.add("METHOD", "PUBLISH")
        calendar.add("X-WR-CALNAME", "Academy - Cohorts")
        calendar.add("X-WR-CALDESC", "")
        calendar.add("REFRESH-INTERVAL;VALUE=DURATION", "PT15M")

        url = os.getenv("API_URL")
        if url:
            url = re.sub(r"/$", "", url) + "/v1/events/ical/cohorts"
            if ids or slugs:
                url = url + "?"

                if ids:
                    url = url + "academy=" + ",".join(ids)

                if ids and slugs:
                    url = url + "&"

                if slugs:
                    url = url + "academy_slug=" + ",".join(slugs)

            calendar.add("url", url)

        calendar.add("version", "2.0")

        for item in items:
            event = iEvent()
            event_first_day = iEvent()
            event_last_day = iEvent()
            has_last_day = False

            event.add("summary", item.name)
            event.add("uid", f"breathecode_cohort_{item.id}_{key}")
            event.add("dtstart", item.kickoff_date)

            timeslots = update_timeslots_out_of_range(
                item.kickoff_date, item.ending_date, CohortTimeSlot.objects.filter(cohort__id=item.id)
            )

            first_timeslot = timeslots[0] if timeslots else None
            if first_timeslot:
                recurrent = first_timeslot["recurrent"]
                starting_at = (
                    first_timeslot["starting_at"]
                    if not recurrent
                    else fix_datetime_weekday(item.kickoff_date, first_timeslot["starting_at"], next=True)
                )
                ending_at = (
                    first_timeslot["ending_at"]
                    if not recurrent
                    else fix_datetime_weekday(item.kickoff_date, first_timeslot["ending_at"], next=True)
                )

                event_first_day.add("summary", f"{item.name} - First day")
                event_first_day.add("uid", f"breathecode_cohort_{item.id}_first_{key}")
                event_first_day.add("dtstart", starting_at)
                event_first_day.add("dtend", ending_at)
                event_first_day.add("dtstamp", first_timeslot["created_at"])

            if item.ending_date:
                event.add("dtend", item.ending_date)
                timeslots_datetime = []

                # fix the datetime to be use for get the last day
                for timeslot in timeslots:
                    starting_at = timeslot["starting_at"]
                    ending_at = timeslot["ending_at"]
                    diff = ending_at - starting_at

                    if timeslot["recurrent"]:
                        ending_at = fix_datetime_weekday(item.ending_date, ending_at, prev=True)
                        starting_at = ending_at - diff

                    timeslots_datetime.append((starting_at, ending_at))

                last_timeslot = None

                if timeslots_datetime:
                    timeslots_datetime.sort(key=lambda x: x[1], reverse=True)
                    last_timeslot = timeslots_datetime[0]
                    has_last_day = True

                    event_last_day.add("summary", f"{item.name} - Last day")

                    event_last_day.add("uid", f"breathecode_cohort_{item.id}_last_{key}")
                    event_last_day.add("dtstart", last_timeslot[0])
                    event_last_day.add("dtend", last_timeslot[1])
                    event_last_day.add("dtstamp", item.created_at)

            event.add("dtstamp", item.created_at)

            teacher = CohortUser.objects.filter(role="TEACHER", cohort__id=item.id).first()

            if teacher:
                organizer = vCalAddress(f"MAILTO:{teacher.user.email}")

                if teacher.user.first_name and teacher.user.last_name:
                    organizer.params["cn"] = vText(f"{teacher.user.first_name} " f"{teacher.user.last_name}")
                elif teacher.user.first_name:
                    organizer.params["cn"] = vText(teacher.user.first_name)
                elif teacher.user.last_name:
                    organizer.params["cn"] = vText(teacher.user.last_name)

                organizer.params["role"] = vText("OWNER")
                event["organizer"] = organizer

                if first_timeslot:
                    event_first_day["organizer"] = organizer

                if has_last_day:
                    event_last_day["organizer"] = organizer

            location = item.academy.name

            if item.academy.website_url:
                location = f"{location} ({item.academy.website_url})"

            event["location"] = vText(item.online_meeting_url or item.academy.name)

            if first_timeslot:
                event_first_day["location"] = vText(item.online_meeting_url or item.academy.name)

            if has_last_day:
                event_last_day["location"] = vText(item.online_meeting_url or item.academy.name)

            if first_timeslot:
                calendar.add_component(event_first_day)
            calendar.add_component(event)

            if has_last_day:
                calendar.add_component(event_last_day)

        calendar_text = calendar.to_ical()

        response = HttpResponse(calendar_text, content_type="text/calendar")
        response["Content-Disposition"] = 'attachment; filename="calendar.ics"'
        return response


class ICalEventView(APIView):
    permission_classes = [AllowAny]

    def get(self, request):
        items = Event.objects.filter(status="ACTIVE")

        event_ids = request.GET.get("event_ids", "")
        academy_ids = request.GET.get("academy", "")
        slugs = request.GET.get("academy_slug", "")

        academy_ids = academy_ids.split(",") if academy_ids else []
        event_ids = event_ids.split(",") if event_ids else []
        slugs = slugs.split(",") if slugs else []

        if event_ids:
            items = Event.objects.filter(id__in=event_ids, status="ACTIVE").order_by("id")

        elif academy_ids:
            items = Event.objects.filter(academy__id__in=academy_ids, status="ACTIVE").order_by("id")

        elif slugs:
            items = Event.objects.filter(academy__slug__in=slugs, status="ACTIVE").order_by("id")

        else:
            items = []

        if not academy_ids and not slugs and not event_ids:
            raise ValidationException(
                "You need to specify at least one academy id, event id or academy_slug (comma separated) in the querystring"
            )

        if not event_ids and (
            Academy.objects.filter(id__in=academy_ids).count() != len(academy_ids)
            or Academy.objects.filter(slug__in=slugs).count() != len(slugs)
        ):
            raise ValidationException("Some academy not exist")

        upcoming = request.GET.get("upcoming")
        if items and upcoming == "true":
            now = timezone.now()
            items = items.filter(starting_at__gte=now)

        academies_repr = ical_academies_repr(ids=academy_ids, slugs=slugs)
        key = server_id()

        calendar = iCalendar()
        calendar.add("prodid", f"-//4Geeks//Academy Events{academies_repr} {key}//EN")
        calendar.add("METHOD", "PUBLISH")
        calendar.add("X-WR-CALNAME", "Academy - Events")
        calendar.add("X-WR-CALDESC", "")
        calendar.add("REFRESH-INTERVAL;VALUE=DURATION", "PT15M")

        url = os.getenv("API_URL")
        if url:
            url = re.sub(r"/$", "", url) + "/v1/events/ical/events"
            if academy_ids or slugs:
                url = url + "?"

                if academy_ids:
                    url = url + "academy=" + ",".join(academy_ids)

                if academy_ids and (slugs or event_ids):
                    url = url + "&"

                if slugs:
                    url = url + "academy_slug=" + ",".join(slugs)

                if event_ids:
                    url = url + "event_ids=" + ",".join(event_ids)

            calendar.add("url", url)

        calendar.add("version", "2.0")

        for item in items:
            event = iEvent()

            if item.title:
                event.add("summary", item.title)

            description = ""
            description = f"{description}Url: {item.url}\n"

            if item.academy:
                description = f"{description}Academy: {item.academy.name}\n"

            if item.venue and item.venue.title:
                description = f"{description}Venue: {item.venue.title}\n"

            if item.event_type:
                description = f"{description}Event type: {item.event_type.name}\n"

            if item.online_event:
                description = f"{description}Location: online\n"

            event.add("description", description)
            event.add("uid", f"breathecode_event_{item.id}_{key}")
            event.add("dtstart", item.starting_at)
            event.add("dtend", item.ending_at)
            event.add("dtstamp", item.created_at)

            if item.author and item.author.email:
                organizer = vCalAddress(f"MAILTO:{item.author.email}")

                if item.author.first_name and item.author.last_name:
                    organizer.params["cn"] = vText(f"{item.author.first_name} " f"{item.author.last_name}")
                elif item.author.first_name:
                    organizer.params["cn"] = vText(item.author.first_name)
                elif item.author.last_name:
                    organizer.params["cn"] = vText(item.author.last_name)

                organizer.params["role"] = vText("OWNER")
                event["organizer"] = organizer

            if item.venue and (item.venue.country or item.venue.state or item.venue.city or item.venue.street_address):
                value = ""

                if item.venue.street_address:
                    value = f"{value}{item.venue.street_address}, "

                if item.venue.city:
                    value = f"{value}{item.venue.city}, "

                if item.venue.state:
                    value = f"{value}{item.venue.state}, "

                if item.venue.country:
                    value = f"{value}{item.venue.country}"

                value = re.sub(", $", "", value)
                event["location"] = vText(value)

            calendar.add_component(event)

        calendar_text = calendar.to_ical()

        response = HttpResponse(calendar_text, content_type="text/calendar")
        response["Content-Disposition"] = 'attachment; filename="calendar.ics"'
        return response


@api_view(["GET"])
@permission_classes([AllowAny])
def live_workshop_status(request):
    """
    Public live-workshop badge payload.

    Anonymous callers share a global cache. Authenticated callers get a short
    per-user cache that excludes events blocked by denied_plans.
    """
    now_dt = timezone.now()
    user = request.user if getattr(request.user, "is_authenticated", False) else None
    cache_key = f"live_workshop_status:u:{user.id}" if user else "live_workshop_status"

    result = cache.get(cache_key)
    if result is None:
        live_qs = Event.objects.filter(
            status=ACTIVE,
            starting_at__lte=now_dt,
            ending_at__gte=now_dt,
        ).order_by("starting_at")
        live_qs = actions.exclude_events_denied_for_user(live_qs, user)
        live_event = live_qs.first()
        if live_event is not None:
            result = {
                "title": live_event.title,
                "slug": live_event.slug,
                "starting_at": live_event.starting_at,
                "ending_at": live_event.ending_at,
                "lang": live_event.lang,
            }
            # Auth cache stays short so denied_plans changes apply quickly.
            timeout = max(30, int((live_event.ending_at - now_dt).total_seconds()))
            if user:
                timeout = min(timeout, 60)
        else:
            next_event = (
                Event.objects.filter(
                    status=ACTIVE,
                    starting_at__gt=now_dt,
                )
                .order_by("starting_at")
                .first()
            )
            if next_event:
                timeout = max(30, int((next_event.starting_at - now_dt).total_seconds()))
                if user:
                    timeout = min(timeout, 60)
            else:
                timeout = 30 if user else None
            result = None
        cache.set(cache_key, result, timeout=timeout)
    return Response(result)


class LiveKitTokenView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, event_id: int):
        event = Event.objects.filter(id=event_id).first()
        if not event:
            raise ValidationException(
                translation(en=f"Event {event_id} not found", es=f"Evento {event_id} no encontrado"),
                slug="event-not-found",
            )

        now = timezone.now()
        open_from = event.starting_at - timedelta(minutes=10)
        if now < open_from:
            raise ValidationException(
                translation(en="The live room is not open yet", es="La sala en vivo aún no está abierta"),
                slug="room-closed",
            )

        room = f"event-{event.id}"
        identity = str(request.user.username)
        first = (request.user.first_name or "").strip()
        last = (request.user.last_name or "").strip()
        name = f"{first} {last}".strip() or (request.user.email or "")
        client = LiveKitAdmin(academy=event.academy)
        payload = {
            "iss": client.get_api_key(),
            "sub": identity,
            "name": name,
            "nbf": int((now - timedelta(seconds=5)).timestamp()),
            "exp": int((now + timedelta(minutes=20)).timestamp()),
            "video": {"room": room, "roomJoin": True, "canPublish": True, "canSubscribe": True},
        }
        logger.info(f"usando api url  en post token {client.get_api_key()}")

        token = jwt.encode(payload, client.get_api_secret(), algorithm="HS256")
        logger.info(f"usando api secret en token {client.get_api_secret()}")
        return Response(
            {
                "serverUrl": client.get_server_url(),
                "token": token,
                "identity": identity,
                "room": room,
                "participantName": name,
            }
        )
