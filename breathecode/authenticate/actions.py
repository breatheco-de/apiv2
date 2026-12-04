import datetime
import json
import logging
import os
import random
import re
import string
import urllib.parse
from random import randint
from typing import Any, Optional

import aiohttp
from adrf.requests import AsyncRequest
from asgiref.sync import sync_to_async
from capyc.core.i18n import translation
from capyc.rest_framework.exceptions import ValidationException
from django.contrib.auth.models import User
from django.core.handlers.wsgi import WSGIRequest
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

import breathecode.notify.actions as notify_actions
from breathecode.admissions.models import Academy, Cohort, CohortUser, UP_TO_DATE
from breathecode.authenticate.models import CredentialsDiscord
from breathecode.services.github import Github
from breathecode.utils.decorators import service_deprovisioner

from .models import (
    ADD,
    PENDING,
    SYNCHED,
    AcademyAuthSettings,
    CredentialsGithub,
    DeviceId,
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


def _github_copilot_response_for_log(response: Any) -> str:
    if response is None:
        return "null"
    if isinstance(response, dict):
        try:
            s = json.dumps(response, default=str, ensure_ascii=True)
        except Exception:
            s = str(response)
    else:
        s = str(response)
    if len(s) > 2000:
        return s[:2000] + "...[truncated]"
    return s


def _get_github_academy_user_for_copilot_log(user_id: int, academy_id: int | None) -> GithubAcademyUser | None:
    qs = GithubAcademyUser.objects.filter(user_id=user_id)
    if academy_id:
        qs = qs.filter(academy_id=academy_id)
    return qs.order_by("-updated_at").first()


def _append_copilot_storage_log(
    user_id: int,
    academy_id: int | None,
    message: str,
    *,
    sibling_academy_ids: list[int] | None = None,
) -> None:
    if sibling_academy_ids:
        row = (
            GithubAcademyUser.objects.filter(user_id=user_id, academy_id__in=sibling_academy_ids)
            .order_by("-updated_at")
            .first()
        )
    else:
        row = _get_github_academy_user_for_copilot_log(user_id=user_id, academy_id=academy_id)
    if not row:
        return
    try:
        row.log(message)
        row.save(update_fields=["storage_log", "updated_at"])
    except Exception:
        logger.exception(
            "[COPILOT storage_log] failed user_id=%s academy_id=%s sibling_academy_ids=%s message=%s",
            user_id,
            academy_id,
            sibling_academy_ids,
            message[:250],
        )


def github_academy_user_allows_copilot(user: User, academy_id: int | None = None) -> bool:
    """Copilot is tied to org membership tracking: user must be SYNCHED + ADD for the academy (or any academy)."""
    if not user or not user.id:
        return False
    qs = GithubAcademyUser.objects.filter(user_id=user.id, storage_status=SYNCHED, storage_action=ADD)
    if academy_id:
        return qs.filter(academy_id=academy_id).exists()
    return qs.exists()


def github_academy_user_allows_copilot_in_sibling_academies(user: User, sibling_academy_ids: list[int]) -> bool:
    """SYNCHED+ADD in at least one academy in sibling_academy_ids (same GitHub org)."""
    if not user or not user.id or not sibling_academy_ids:
        return False
    return GithubAcademyUser.objects.filter(
        user_id=user.id,
        academy_id__in=sibling_academy_ids,
        storage_status=SYNCHED,
        storage_action=ADD,
    ).exists()


def _copilot_provisioning_academies():
    """ProvisioningAcademy rows whose vendor is GitHub Copilot."""
    # Local import: provisioning.models -> payments.models -> authenticate.actions.
    from breathecode.provisioning.models import COPILOT_VENDOR_NAME, ProvisioningAcademy

    return ProvisioningAcademy.objects.filter(vendor__name__iexact=COPILOT_VENDOR_NAME)


def get_copilot_settings(academy_id: int | None) -> tuple[int | None, str | None, str | None]:
    """
    Single place that resolves Copilot org + admin token for an academy. Returns (academy_id, org, token).

    - academy_id=None: use the academy of the first AcademyAuthSettings with an org (legacy behavior).
    - Academy with a Copilot ProvisioningAcademy: org from vendor_settings.org; token from credentials_token,
      else from CredentialsGithub of vendor_settings.github_owner_user_id. An incomplete PA never falls back
      to AcademyAuthSettings.
    - Academy without a Copilot ProvisioningAcademy: legacy AcademyAuthSettings (github_username + github_owner).

    org is returned whenever it is configured, even if the token is missing.
    """
    if academy_id is None:
        first = AcademyAuthSettings.objects.exclude(github_username="").order_by("id").first()
        if not first:
            return None, None, None
        academy_id = first.academy_id

    provisioning_academy = _copilot_provisioning_academies().filter(academy_id=academy_id).order_by("id").first()
    if provisioning_academy:
        vendor_settings = provisioning_academy.vendor_settings or {}
        org = str(vendor_settings.get("org") or "").strip() or None
        token = (provisioning_academy.credentials_token or "").strip() or None
        if not token and vendor_settings.get("github_owner_user_id"):
            owner_creds = CredentialsGithub.objects.filter(user_id=vendor_settings["github_owner_user_id"]).first()
            token = (owner_creds.token if owner_creds else None) or None
        return academy_id, org, token

    auth_settings = AcademyAuthSettings.objects.filter(academy_id=academy_id).exclude(github_username="").first()
    if not auth_settings:
        return academy_id, None, None

    org = (auth_settings.github_username or "").strip() or None
    token = None
    if auth_settings.github_owner_id:
        owner_creds = CredentialsGithub.objects.filter(user_id=auth_settings.github_owner_id).first()
        token = (owner_creds.token if owner_creds else None) or None
    return academy_id, org, token


def copilot_org_sibling_academy_ids(org: str | None) -> list[int]:
    """Academies whose resolved Copilot org is `org` (PA org when the academy has a Copilot PA, else AuthSettings)."""
    org = (org or "").strip().lower()
    if not org:
        return []

    # Reverse order so the lowest id wins, like get_copilot_settings.
    copilot_pas = _copilot_provisioning_academies().order_by("-id")
    pa_by_academy = {pa.academy_id: pa for pa in copilot_pas}
    ids: set[int] = set()

    for academy_id, pa in pa_by_academy.items():
        pa_org = str((pa.vendor_settings or {}).get("org") or "").strip().lower()
        if pa_org == org:
            ids.add(academy_id)

    # Legacy: AuthSettings only counts for academies without a Copilot PA. If a PA exists it always wins,
    # even when it points to another org or is incomplete.
    legacy_ids = (
        AcademyAuthSettings.objects.filter(github_username__iexact=org)
        .exclude(academy_id__in=list(pa_by_academy))
        .values_list("academy_id", flat=True)
    )
    ids.update(legacy_ids)

    return sorted(ids)


def _github_org_sibling_academy_ids_for_academy(academy_id: int) -> list[int]:
    """All academy ids sharing the academy's resolved Copilot org; else [academy_id]."""
    _, org, _ = get_copilot_settings(academy_id)
    ids = copilot_org_sibling_academy_ids(org)
    return ids if ids else [academy_id]


def _user_has_copilot_entitlement(user: User, academy_id: int | None = None) -> bool:
    """Active github-copilot consumable via Consumable.list; None = any subscription/plan (any academy)."""
    # Local import: payments.models imports get_user_settings from this module at load time.
    from breathecode.payments.models import Consumable, Service

    extra = {"subscription__academy_id": academy_id} if academy_id else None
    extra_financing = {"plan_financing__academy_id": academy_id} if academy_id else None
    extra_standalone = {"standalone_invoice__academy_id": academy_id} if academy_id else None

    consumer = Service.Consumer.GITHUB_COPILOT
    if academy_id:
        return (
            Consumable.list(user=user, service=consumer, extra=extra).exists()
            or Consumable.list(user=user, service=consumer, extra=extra_financing).exists()
            or Consumable.list(user=user, service=consumer, extra=extra_standalone).exists()
        )

    return Consumable.list(user=user, service=consumer).exists()


def _user_has_copilot_entitlement_in_sibling_academies(user: User, sibling_academy_ids: list[int]) -> bool:
    """github-copilot consumible for at least one academy_id in sibling_academy_ids."""
    for aid in sibling_academy_ids:
        if _user_has_copilot_entitlement(user, aid):
            return True
    return False


def is_copilot_auto_provision_enabled(
    user: User, academy_id: int | None, consumable_academy_id: int | None = None
) -> bool:
    """
    Whether a Copilot seat may be assigned automatically to this user in the academy's Copilot org.

    False when the user has a Copilot consumable in an academy of the org whose ProvisioningAcademy has
    allow_auto_provision=False (manual wins). Academies without a Copilot PA, PAs without the key and
    consumables without academy count as automatic.

    consumable_academy_id: academy of the consumable that triggered the check. The grant signal is sent before
    the consumable is saved, so it may not be in the database yet.
    """
    academy_id, org, _ = get_copilot_settings(academy_id)
    sibling_academy_ids = copilot_org_sibling_academy_ids(org) or [academy_id]

    for provisioning_academy in _copilot_provisioning_academies().filter(academy_id__in=sibling_academy_ids):
        # consumable_academy_id counts as entitled without querying: its consumable may not be saved yet.
        is_auto_provision_enabled = (provisioning_academy.vendor_settings or {}).get("allow_auto_provision", True)
        if not is_auto_provision_enabled and (
            provisioning_academy.academy_id == consumable_academy_id
            or _user_has_copilot_entitlement(user, provisioning_academy.academy_id)
        ):
            return False
    return True


def _copilot_entitlement_ok_for_provision(
    user: User, academy_id: int | None, *, sibling_academy_ids: list[int] | None
) -> bool:
    if sibling_academy_ids is not None:
        return _user_has_copilot_entitlement_in_sibling_academies(user, sibling_academy_ids)
    return _user_has_copilot_entitlement(user, academy_id)


def save_provisioning_copilot_status(
    user: User,
    academy_id: int | None,
    status: str,
    status_text: str = "",
    *,
    consumable_academy_id: int | None = None,
    provisioned_at: datetime.datetime | None = None,
) -> None:
    """
    Only place that writes ProvisioningCopilot rows. It never raises: the seat matters more than its record.

    - Creates the missing rows: one per academy of the Copilot org where the user has a Copilot consumable
      (consumable_academy_id counts without querying, its consumable may not be saved yet).
    - Applies the status to every row of the user in the org, because they share the seat.
    - PENDING and ERROR never override ACTIVE: the user still has the seat.
    """
    # Local import: provisioning.models -> payments.models -> authenticate.actions.
    from breathecode.provisioning.models import ProvisioningCopilot

    try:
        # savepoint: the grant signal runs inside the payment transaction and a database error would break it
        with transaction.atomic():
            _, org, _ = get_copilot_settings(academy_id)
            if not org:
                return

            sibling_academy_ids = copilot_org_sibling_academy_ids(org)
            seat_rows = ProvisioningCopilot.objects.filter(user=user, org__iexact=org)

            if status == ProvisioningCopilot.STATUS_DEPROVISIONED:
                now = timezone.now()
                seat_rows.exclude(status=status).update(
                    status=status, status_text="", deprovisioned_at=now, updated_at=now
                )
                return

            entitled_academy_ids = [
                sibling_id
                for sibling_id in sibling_academy_ids
                if sibling_id == consumable_academy_id or _user_has_copilot_entitlement(user, sibling_id)
            ]

            # a user without entitlement isn't waiting for a seat
            if not entitled_academy_ids and status != ProvisioningCopilot.STATUS_ACTIVE:
                return

            active_row = seat_rows.filter(status=ProvisioningCopilot.STATUS_ACTIVE).first()
            if active_row:
                # a failed attempt doesn't remove the seat, but its error is kept in status_text
                if status != ProvisioningCopilot.STATUS_ERROR:
                    status_text = ""
                status = ProvisioningCopilot.STATUS_ACTIVE
                provisioned_at = active_row.provisioned_at

            vendor_ids = dict(
                _copilot_provisioning_academies()
                .filter(academy_id__in=entitled_academy_ids)
                .order_by("-id")
                .values_list("academy_id", "vendor_id")
            )
            for entitled_academy_id in entitled_academy_ids:
                ProvisioningCopilot.objects.update_or_create(
                    user=user,
                    academy_id=entitled_academy_id,
                    defaults={"org": org, "vendor_id": vendor_ids.get(entitled_academy_id)},
                )

            values = {"status": status, "status_text": status_text, "updated_at": timezone.now()}
            credentials = CredentialsGithub.objects.filter(user_id=user.id).first()
            if credentials and credentials.username:
                values["github_username"] = credentials.username
            if status == ProvisioningCopilot.STATUS_ACTIVE:
                values["provisioned_at"] = provisioned_at
                values["deprovisioned_at"] = None
            seat_rows.update(**values)
    except Exception:
        logger.exception(
            "[COPILOT table] failed user_id=%s academy_id=%s status=%s", getattr(user, "id", None), academy_id, status
        )


def _get_copilot_client_for_user(user: User, academy_id: int | None = None) -> tuple[Github | None, str | None]:
    _, org, token = get_copilot_settings(academy_id)
    if not org or not token:
        return None, None

    user_creds = CredentialsGithub.objects.filter(user_id=user.id).first()
    if not user_creds or not user_creds.username:
        return None, None

    return Github(org=org, token=token), user_creds.username


def provision_github_copilot_for_user(
    user_id: int,
    academy_id: int | None = None,
    *,
    source: str | None = None,
    sibling_academy_ids: list[int] | None = None,
    raise_exception: bool = False,
) -> bool:
    """
    Grant Copilot seat: consumible + GithubAcademyUser SYNCHED+ADD (and GitHub creds).

    It doesn't check the manual mode: automatic callers must call is_copilot_auto_provision_enabled first.
    raise_exception: re-raise the GitHub error (after logging it) instead of returning False.
    """
    user = User.objects.filter(id=user_id).first()
    if not user:
        logger.info(
            "[COPILOT provision] user_id=%s academy_id=%s ok=False skipped reason=no_user",
            user_id,
            academy_id,
        )
        return False

    resolved_academy_id = academy_id
    if sibling_academy_ids is not None and resolved_academy_id is None and sibling_academy_ids:
        resolved_academy_id = sibling_academy_ids[0]

    _log_sibling = {"sibling_academy_ids": sibling_academy_ids} if sibling_academy_ids is not None else {}

    if not _copilot_entitlement_ok_for_provision(user, academy_id, sibling_academy_ids=sibling_academy_ids):
        _append_copilot_storage_log(
            user_id=user_id,
            academy_id=resolved_academy_id,
            message="Copilot add skipped: no github-copilot entitlement",
            **_log_sibling,
        )
        logger.info(
            "[COPILOT provision] user_id=%s academy_id=%s ok=False skipped reason=no_copilot_entitlement",
            user_id,
            academy_id,
        )
        return False

    if sibling_academy_ids is not None:
        ghou_ok = github_academy_user_allows_copilot_in_sibling_academies(user, sibling_academy_ids)
    else:
        ghou_ok = github_academy_user_allows_copilot(user, academy_id)
    if not ghou_ok:
        _append_copilot_storage_log(
            user_id=user_id,
            academy_id=resolved_academy_id,
            message="Copilot add skipped: GithubAcademyUser is not SYNCHED+ADD",
            **_log_sibling,
        )
        logger.info(
            "[COPILOT provision] user_id=%s academy_id=%s ok=False skipped reason=github_academy_not_eligible",
            user_id,
            academy_id,
        )
        save_provisioning_copilot_status(user, resolved_academy_id, "PENDING", "github-not-synched")
        return False

    gh, github_username = _get_copilot_client_for_user(user, resolved_academy_id)
    if not gh or not github_username:
        _append_copilot_storage_log(
            user_id=user_id,
            academy_id=resolved_academy_id,
            message="Copilot add skipped: missing GitHub org owner token or user github username",
            **_log_sibling,
        )
        logger.info(
            "[COPILOT provision] user_id=%s academy_id=%s ok=False skipped reason=no_github_client_or_username",
            user_id,
            academy_id,
        )
        save_provisioning_copilot_status(user, resolved_academy_id, "PENDING", "missing-github-credentials")
        return False

    org = getattr(gh, "org", None)
    source_suffix = f"; source={source}" if source else ""
    try:
        response = gh.copilot_add_selected_users([github_username])
        response_for_log = _github_copilot_response_for_log(response)
        _append_copilot_storage_log(
            user_id=user_id,
            academy_id=resolved_academy_id,
            message=(
                f"Copilot add done for @{github_username} in org {org}; github_response={response_for_log}"
                f"{source_suffix}"
            ),
            **_log_sibling,
        )
        logger.info(
            "[COPILOT provision] user_id=%s academy_id=%s org=%s github_username=%s ok=True github_response=%s source=%s",
            user_id,
            academy_id,
            org,
            github_username,
            response_for_log,
            source or "",
        )
        save_provisioning_copilot_status(user, resolved_academy_id, "ACTIVE", provisioned_at=timezone.now())
        return True
    except Exception as e:
        _append_copilot_storage_log(
            user_id=user_id,
            academy_id=resolved_academy_id,
            message=f"Copilot add failed for @{github_username} in org {org}; error={str(e)}{source_suffix}",
            **_log_sibling,
        )
        logger.exception(
            "[COPILOT provision] user_id=%s academy_id=%s org=%s github_username=%s ok=False github_api_error source=%s",
            user_id,
            academy_id,
            org,
            github_username,
            source or "",
        )
        save_provisioning_copilot_status(user, resolved_academy_id, "ERROR", str(e))
        if raise_exception:
            raise
        return False


def deprovision_github_copilot_for_user(
    user_id: int,
    academy_id: int | None = None,
    *,
    ignore_entitlement: bool = False,
) -> bool:
    """Remove Copilot seat. Unless ignore_entitlement, skip when user still has any active github-copilot consumable."""
    user = User.objects.filter(id=user_id).first()
    if not user:
        logger.info(
            "[COPILOT deprovision] user_id=%s academy_id=%s ignore_entitlement=%s ok=False skipped reason=no_user",
            user_id,
            academy_id,
            ignore_entitlement,
        )
        return False

    if not ignore_entitlement and _user_has_copilot_entitlement(user, None):
        _append_copilot_storage_log(
            user_id=user_id,
            academy_id=academy_id,
            message="Copilot remove skipped: user still has github-copilot entitlement",
        )
        logger.info(
            "[COPILOT deprovision] user_id=%s academy_id=%s ok=False skipped reason=still_has_copilot_entitlement",
            user_id,
            academy_id,
        )
        return False

    gh, github_username = _get_copilot_client_for_user(user, academy_id)
    if not gh or not github_username:
        _append_copilot_storage_log(
            user_id=user_id,
            academy_id=academy_id,
            message="Copilot remove skipped: missing GitHub org owner token or user github username",
        )
        logger.info(
            "[COPILOT deprovision] user_id=%s academy_id=%s ignore_entitlement=%s ok=False skipped reason=no_github_client_or_username",
            user_id,
            academy_id,
            ignore_entitlement,
        )
        return False

    org = getattr(gh, "org", None)
    try:
        response = gh.copilot_remove_selected_users([github_username])
        response_for_log = _github_copilot_response_for_log(response)
        _append_copilot_storage_log(
            user_id=user_id,
            academy_id=academy_id,
            message=f"Copilot remove done for @{github_username} in org {org}; github_response={response_for_log}",
        )
        logger.info(
            "[COPILOT deprovision] user_id=%s academy_id=%s org=%s github_username=%s ok=True github_response=%s",
            user_id,
            academy_id,
            org,
            github_username,
            response_for_log,
        )
        save_provisioning_copilot_status(user, academy_id, "DEPROVISIONED")
        return True
    except Exception as e:
        _append_copilot_storage_log(
            user_id=user_id,
            academy_id=academy_id,
            message=f"Copilot remove failed for @{github_username} in org {org}; error={str(e)}",
        )
        logger.exception(
            "[COPILOT deprovision] user_id=%s academy_id=%s org=%s github_username=%s ok=False github_api_error",
            user_id,
            academy_id,
            org,
            github_username,
        )
        return False


def deferred_github_copilot_remove_if_still_revoked(user_id: int, academy_id: int) -> bool:
    """After GHAU loses SYNCHED+ADD: skip remove if sibling org still has ADD or user still has copilot consumable."""
    user = User.objects.filter(id=user_id).first()
    if not user:
        logger.info(
            "[COPILOT deprovision] user_id=%s academy_id=%s ok=False skipped reason=deferred_revoke_no_user",
            user_id,
            academy_id,
        )
        return False

    sibling_ids = _github_org_sibling_academy_ids_for_academy(academy_id)
    if github_academy_user_allows_copilot_in_sibling_academies(user, sibling_ids):
        logger.info(
            "[COPILOT deprovision] user_id=%s academy_id=%s ok=False skipped reason=deferred_revoke_user_still_add_sibling_org sibling_academy_ids=%s",
            user_id,
            academy_id,
            sibling_ids,
        )
        return False

    return deprovision_github_copilot_for_user(user_id=user_id, academy_id=academy_id)


@service_deprovisioner("github-copilot")
def deprovision_github_copilot(user_id: int, context: dict | None = None, **_: Any):
    academy_id = None

    if isinstance(context, dict):
        academy_id = context.get("academy_id") or context.get("academy")
    try:
        academy_id = int(academy_id) if academy_id else None
    except Exception:
        academy_id = None

    return deprovision_github_copilot_for_user(user_id=user_id, academy_id=academy_id)


def convert_youtube_to_embed(url):
    """
    Convert video URL to embed format for iframe usage.
    Supports YouTube, Vimeo, Loom, VideoAsk, Google Drive, and direct video URLs.

    Args:
        url: Video URL (YouTube watch/embed, Vimeo, Loom, VideoAsk, Google Drive, or direct video file)

    Returns:
        str: Embed URL ready for iframe src attribute
    """
    if not url:
        return url

    # Clean URL - remove any URL encoding issues and whitespace
    url = url.strip()

    # Decode URL if needed
    try:
        url = urllib.parse.unquote(url)
    except Exception:
        pass

    # Check if already in embed format (any platform)
    if "/embed/" in url:
        # If it's YouTube embed, add autoplay parameters
        if "youtube.com/embed/" in url:
            video_id_match = re.search(r"youtube\.com\/embed\/([a-zA-Z0-9_-]{11})", url)
            if video_id_match:
                video_id = video_id_match.group(1)
                # Remove existing query params and add autoplay
                return f"https://www.youtube.com/embed/{video_id}?autoplay=1&mute=1"
        # For other platforms, clean and return
        if "?" in url:
            url = url.split("?")[0]
        return url

    # YouTube URL patterns
    # Pattern 1: youtube.com/watch?v=VIDEO_ID or youtu.be/VIDEO_ID
    match = re.search(r"(?:youtube\.com\/watch\?v=|youtu\.be\/)([a-zA-Z0-9_-]{11})", url)
    if match:
        video_id = match.group(1)
        return f"https://www.youtube.com/embed/{video_id}?autoplay=1&mute=1"

    # Pattern 2: youtube.com/watch?other_params&v=VIDEO_ID
    match = re.search(r"youtube\.com\/watch\?.*[&?]v=([a-zA-Z0-9_-]{11})", url)
    if match:
        video_id = match.group(1)
        return f"https://www.youtube.com/embed/{video_id}?autoplay=1&mute=1"

    # Pattern 3: Already YouTube embed format but with query params
    match = re.search(r"youtube\.com\/embed\/([a-zA-Z0-9_-]{11})", url)
    if match:
        video_id = match.group(1)
        return f"https://www.youtube.com/embed/{video_id}?autoplay=1&mute=1"

    # Vimeo URL patterns
    # Pattern 1: vimeo.com/VIDEO_ID or vimeo.com/VIDEO_ID?params
    match = re.search(r"vimeo\.com\/(?:video\/)?(\d+)", url)
    if match:
        video_id = match.group(1)
        return f"https://player.vimeo.com/video/{video_id}?autoplay=1"

    # Pattern 2: player.vimeo.com/video/VIDEO_ID (already embed format)
    match = re.search(r"player\.vimeo\.com\/video\/(\d+)", url)
    if match:
        video_id = match.group(1)
        # Check if it already has query params
        if "?" in url:
            return f"https://player.vimeo.com/video/{video_id}&autoplay=1"
        return f"https://player.vimeo.com/video/{video_id}?autoplay=1"

    # Loom URL patterns
    # Pattern 1: loom.com/share/VIDEO_ID - convert to embed
    match = re.search(r"loom\.com\/share\/([a-zA-Z0-9_-]+)", url)
    if match:
        video_id = match.group(1)
        return f"https://www.loom.com/embed/{video_id}"

    # Pattern 2: loom.com/embed/VIDEO_ID (already embed format)
    match = re.search(r"loom\.com\/embed\/([a-zA-Z0-9_-]+)", url)
    if match:
        video_id = match.group(1)
        return f"https://www.loom.com/embed/{video_id}"

    # VideoAsk URL patterns
    # Pattern 1: videoask.com/VIDEO_ID or videoask.com/f/VIDEO_ID - convert to embed
    match = re.search(r"videoask\.com\/(?:f\/)?([a-zA-Z0-9_-]+)", url)
    if match:
        video_id = match.group(1)
        return f"https://www.videoask.com/embed/{video_id}"

    # Pattern 2: videoask.com/embed/VIDEO_ID (already embed format)
    match = re.search(r"videoask\.com\/embed\/([a-zA-Z0-9_-]+)", url)
    if match:
        video_id = match.group(1)
        return f"https://www.videoask.com/embed/{video_id}"

    # Google Drive URL patterns
    # Pattern 1: drive.google.com/file/d/FILE_ID/view - convert to preview (embed)
    match = re.search(r"drive\.google\.com\/file\/d\/([a-zA-Z0-9_-]+)", url)
    if match:
        file_id = match.group(1)
        return f"https://drive.google.com/file/d/{file_id}/preview"

    # Pattern 2: drive.google.com/open?id=FILE_ID - convert to preview
    match = re.search(r"drive\.google\.com\/open\?id=([a-zA-Z0-9_-]+)", url)
    if match:
        file_id = match.group(1)
        return f"https://drive.google.com/file/d/{file_id}/preview"

    # Pattern 3: drive.google.com/file/d/FILE_ID/preview (already embed format)
    match = re.search(r"drive\.google\.com\/file\/d\/([a-zA-Z0-9_-]+)\/preview", url)
    if match:
        file_id = match.group(1)
        return f"https://drive.google.com/file/d/{file_id}/preview"

    # Check if it's a direct video file URL (.mp4, .webm, .ogg, etc.)
    # These should be used with <video> tag, not iframe, so return as is
    video_extensions = [".mp4", ".webm", ".ogg", ".ogv", ".mov", ".m4v", ".avi"]
    if any(url.lower().endswith(ext) for ext in video_extensions):
        return url

    # Check if it's a data URL (base64 encoded video)
    if url.startswith("data:video/"):
        return url

    # If no pattern matches, return original URL
    # This allows other video platforms or custom embed URLs to work
    return url


def get_app_url(academy=None):
    """
    Get the app URL for redirects.

    Args:
        academy: Optional Academy instance. If provided and white_labeled=True,
                 returns the academy's white_label_url instead of the default APP_URL.

    Returns:
        str: The URL to redirect to (without trailing slash)
    """
    if academy and academy.white_labeled and academy.white_label_url:
        url = academy.white_label_url
    else:
        url = os.getenv("APP_URL", "https://4geeks.com")

    if url and url[-1] == "/":
        url = url[:-1]

    return url


def get_welcome_academy_subject(academy=None):
    """
    Subject line for welcome_academy invite emails.

    Uses get_app_url (white-label URL or APP_URL) without the scheme.
    """
    name = academy.name if academy else "4Geeks"
    destination = get_app_url(academy).removeprefix("https://").removeprefix("http://").rstrip("/")

    return f"{name} is inviting you to {destination}"


def get_invite_url(invite_token, academy=None, callback_url=None):
    """
    Get the invitation URL for email links.

    If academy is white_labeled and has white_label_url, returns:
        {white_label_url}/accept-invite?inviteToken={token}
    Otherwise, returns the API URL with callback parameter.

    Args:
        invite_token: The invitation token
        academy: Optional Academy instance
        callback_url: Optional callback URL for non-white-labeled academies

    Returns:
        str: The invitation URL
    """
    if academy and academy.white_labeled and academy.white_label_url:
        white_label_url = academy.white_label_url.rstrip("/")
        return f"{white_label_url}/accept-invite?inviteToken={invite_token}"

    api_url = os.getenv("API_URL", "https://breathecode.herokuapp.com")
    if callback_url:
        params = {"callback": callback_url}
        querystr = urllib.parse.urlencode(params)
        return f"{api_url}/v1/auth/member/invite/{invite_token}?{querystr}"

    return f"{api_url}/v1/auth/member/invite/{invite_token}"


def get_api_url():
    url = os.getenv("API_URL", "https://breathecode.herokuapp.com/")
    if url and url[-1] == "/":
        url = url[:-1]

    return url


def get_github_scopes(user, default_scopes=""):
    # Start with mandatory "user" scope and add any additional default scopes
    scopes = {"user:email"}  # Always include "user"
    if default_scopes:  # If default_scopes is not empty
        scopes.update(default_scopes.split())

    # belongs_to_academy = ProfileAcademy.objects.filter(user=user).exists()
    # if belongs_to_academy:
    #     scopes.add("repo")

    owns_github_organization = AcademyAuthSettings.objects.filter(github_owner=user).exists()
    if owns_github_organization:
        scopes.update({"admin:org", "delete_repo", "repo", "user"})

    return " ".join(sorted(scopes))


@sync_to_async
def aget_github_scopes(user, default_scopes=""):
    return get_github_scopes(user, default_scopes)


def get_user(github_id=None, email=None):
    user = None
    if email is not None:
        user = User.objects.get(email=email)
    return user


def create_user(github_id=None, email=None):
    user = None
    if email is not None:
        user = User.objects.get(email=email)
    return user


def delete_tokens(users=None, status="expired"):
    now = timezone.now()

    tokens = Token.objects.all()
    if users is not None:
        tokens = tokens.filter(user__id__in=[users])
    if status == "expired":
        tokens = Token.objects.filter(expires_at__lt=now)

    count = len(tokens)
    tokens.delete()
    return count


def reset_password(users=None, extra=None, academy=None):
    from breathecode.notify.actions import send_email_message

    if extra is None:
        extra = {}

    if users is None or len(users) == 0:
        raise Exception("Missing users")

    for user in users:
        token, created = Token.get_or_create(user, token_type="short")

        # returns true or false if the email was send
        return send_email_message(
            "pick_password",
            user.email,
            {
                "SUBJECT": "You asked to reset your password at 4Geeks",
                "LINK": os.getenv("API_URL", "") + f"/v1/auth/password/{token}",
                **extra,
            },
            academy=academy,
        )

    return True


SESSION_TOKEN_TYPES = ("login", "temporal", "short")


def revoke_user_sessions(user: User, token_types: tuple[str, ...] = SESSION_TOKEN_TYPES) -> int:
    """Delete the user's session tokens, permanent and one_time tokens are kept because integrations use them."""
    count, _ = Token.objects.filter(user=user, token_type__in=token_types).delete()
    return count


def _unslugify(slug: str) -> str:
    """Turn a slug into a readable fallback title without exposing raw slug form."""
    if not slug:
        return ""
    return slug.replace("-", " ").replace("_", " ").strip().title()


def _course_display_title(course, lang: str) -> str | None:
    from breathecode.marketing.models import CourseTranslation

    if course is None:
        return None

    lang_prefix = (lang or "en").split("-")[0]
    translation_obj = (
        CourseTranslation.objects.filter(course=course, lang__iexact=lang).first()
        or CourseTranslation.objects.filter(course=course, lang__istartswith=lang_prefix).first()
        or CourseTranslation.objects.filter(course=course).first()
    )
    if translation_obj and translation_obj.title:
        return translation_obj.title
    if course.slug:
        return _unslugify(course.slug)
    return None


def get_verify_email_copy(invite: UserInvite, lang: str = "en") -> dict[str, Any]:
    """
    Build contextual verify_email defaults from UserInvite.

    Returns CONTEXT_TYPE, CONTEXT_NAME and SUBJECT_*/MESSAGE_* defaults for every
    variant so AcademyNotifySettings can override a single variant without
    flattening the others.
    """
    from breathecode.events.models import Event
    from breathecode.registry.models import Asset

    lang = lang or "en"

    context_type = "generic"
    context_name = ""

    # Priority: event → asset → course → cohort → generic
    if invite.event_slug:
        event = Event.objects.filter(slug=invite.event_slug).first()
        if event is not None:
            context_type = "event"
            context_name = (event.title or "").strip() or _unslugify(invite.event_slug)

    if context_type == "generic" and invite.asset_slug:
        asset = Asset.objects.filter(slug=invite.asset_slug).first()
        if asset is not None:
            context_type = "asset"
            context_name = (asset.title or "").strip() or _unslugify(invite.asset_slug)

    if context_type == "generic" and invite.course_id:
        title = _course_display_title(invite.course, lang)
        if title:
            context_type = "course"
            context_name = title

    if context_type == "generic" and invite.cohort_id:
        cohort_name = (invite.cohort.name or "").strip() if invite.cohort else ""
        if cohort_name:
            context_type = "cohort"
            context_name = cohort_name

    # Defaults for all variants (placeholders use {CONTEXT_NAME} for academy overrides)
    subject_event = translation(
        lang,
        en='Finish setup to join the "{CONTEXT_NAME}" event',
        es='Finaliza tu registro para asistir a "{CONTEXT_NAME}"',
    )
    message_event = translation(
        lang,
        en='To join the "{CONTEXT_NAME}" event, set a password and validate your 4Geeks account.',
        es='Para unirte al evento "{CONTEXT_NAME}", crea una contraseña y valida tu cuenta de 4Geeks.',
    )
    subject_asset = translation(
        lang,
        en='Finish setup to open "{CONTEXT_NAME}"',
        es='Finaliza tu registro para aprender "{CONTEXT_NAME}"',
    )
    message_asset = translation(
        lang,
        en='To access more content like "{CONTEXT_NAME}", set a password and validate your 4Geeks account.',
        es='Para acceder a mas contenido como "{CONTEXT_NAME}", crea una contraseña y valida tu cuenta de 4Geeks.',
    )
    subject_course = translation(
        lang,
        en='Finish setup to access "{CONTEXT_NAME}"',
        es='Finaliza tu registro para acceder a "{CONTEXT_NAME}"',
    )
    message_course = translation(
        lang,
        en='To access "{CONTEXT_NAME}", set a password and validate your 4Geeks account.',
        es='Para acceder a "{CONTEXT_NAME}", crea una contraseña y valida tu cuenta de 4Geeks.',
    )
    subject_cohort = translation(
        lang,
        en='Finish setup to access "{CONTEXT_NAME}"',
        es='Finaliza tu registro para acceder a "{CONTEXT_NAME}"',
    )
    message_cohort = translation(
        lang,
        en='To access "{CONTEXT_NAME}", set a password and validate your 4Geeks account.',
        es='Para acceder a "{CONTEXT_NAME}", crea una contraseña y valida tu cuenta de 4Geeks.',
    )
    subject_generic = translation(
        lang,
        en="4Geeks - Validate account",
        es="4Geeks - Valida tu cuenta",
    )
    message_generic = translation(
        lang,
        en="In order to validate your 4Geeks account, you have to set a password. Please click the button below to set a password and validate your account.",
        es="Para validar tu cuenta de 4Geeks debes crear una contraseña. Haz clic en el botón de abajo para crearla y validar tu cuenta.",
    )

    return {
        "CONTEXT_TYPE": context_type,
        "CONTEXT_NAME": context_name,
        "SUBJECT_EVENT": subject_event,
        "MESSAGE_EVENT": message_event,
        "SUBJECT_ASSET": subject_asset,
        "MESSAGE_ASSET": message_asset,
        "SUBJECT_COURSE": subject_course,
        "MESSAGE_COURSE": message_course,
        "SUBJECT_COHORT": subject_cohort,
        "MESSAGE_COHORT": message_cohort,
        "SUBJECT": subject_generic,
        "MESSAGE": message_generic,
        "LANG": lang,
    }


def resend_invite(token=None, email=None, first_name=None, extra=None, academy=None, invite_id=None):
    if extra is None:
        extra = {}

    callback_url = get_app_url(academy=academy)
    url = get_invite_url(token, academy=academy, callback_url=callback_url)

    data = {
        "email": email,
        "subject": get_welcome_academy_subject(academy),
        "LINK": url,
        "FIRST_NAME": first_name,
        **extra,
    }

    # Add tracking URL if invite_id is provided
    if invite_id:
        data["TRACKER_URL"] = f"{os.getenv('API_URL', '')}/v1/auth/invite/track/open/{invite_id}"

    if invite_id:
        from .models import UserInvite

        invite = UserInvite.objects.filter(id=invite_id).first()
        if invite and invite.welcome_video:
            welcome_video = (
                invite.welcome_video.copy() if isinstance(invite.welcome_video, dict) else invite.welcome_video
            )
            data["WELCOME_VIDEO"] = welcome_video

    notify_actions.send_email_message(
        "welcome_academy",
        email,
        data,
        academy=academy,
    )


def server_id():
    key = DeviceId.objects.filter(name="server").values_list("key", flat=True).first()

    if key:
        return key

    n1 = str(randint(0, 100))
    n2 = str(randint(0, 100))
    n3 = str(randint(0, 100))

    letters = string.ascii_lowercase
    s1 = "".join(random.choice(letters) for i in range(2))
    s2 = "".join(random.choice(letters) for i in range(2))
    s3 = "".join(random.choice(letters) for i in range(2))

    key = f"{n1}{s1}.{n2}{s2}.{n3}{s3}"

    device = DeviceId(name="server", key=key)
    device.save()

    return key


def generate_academy_token(academy_id, force=False):

    academy = Academy.objects.get(id=academy_id)
    academy_user = User.objects.filter(username=academy.slug).first()
    if academy_user is None:
        academy_user = User(username=academy.slug, email=f"{academy.slug}@token.com")
        academy_user.save()

        role = Role.objects.get(slug="academy_token")
        # this profile is for tokens, that is why we need no  email validation status=ACTIVE, role must be academy_token
        # and the email is empty
        profile_academy = ProfileAcademy(user=academy_user, academy=academy, role=role, status="ACTIVE")
        profile_academy.save()

    if force:
        Token.objects.filter(user=academy_user).delete()

    token = Token.objects.filter(user=academy_user).first()
    if token is None:
        token = Token.objects.create(user=academy_user, token_type="permanent")
        token.save()

    return token


def set_gitpod_user_expiration(gitpoduser_id):

    gitpod_user = GitpodUser.objects.filter(id=gitpoduser_id).first()
    if gitpod_user is None:
        raise Exception(f"Invalid gitpod user id: {gitpoduser_id}")

    # reset status, i don't want to override this value if already set in this function
    gitpod_user.delete_status = ""
    gitpod_user.target_cohort = None

    logger.debug(f"Gitpod user: {gitpod_user.id}")
    # If no user is connected, find the user on breathecode by searching the github credentials
    if gitpod_user.user is None:
        github_user = CredentialsGithub.objects.filter(username=gitpod_user.github_username).first()
        if github_user is not None:
            gitpod_user.user = github_user.user

    if gitpod_user.user is not None:
        # find last cohort
        cu = (
            gitpod_user.user.cohortuser_set.filter(
                educational_status__in=["ACTIVE"],
                cohort__never_ends=False,
                cohort__stage__in=["PREWORK", "STARTED", "FINAL_PROJECT"],
            )
            .order_by("-cohort__ending_date")
            .first()
        )
        if cu is not None:
            gitpod_user.expires_at = (
                cu.cohort.ending_date + datetime.timedelta(days=14) if cu.cohort.ending_date is not None else None
            )
            gitpod_user.academy = cu.cohort.academy
            gitpod_user.target_cohort = cu.cohort
            gitpod_user.delete_status = (
                f"User will be deleted 14 days after cohort {cu.cohort.name} finishes on {cu.cohort.ending_date}"
            )
        else:
            # if no active academy was found, at least we can retreive the latest one to asociate the user to an academy
            last_cohort = (
                gitpod_user.user.cohortuser_set.filter(cohort__never_ends=False)
                .order_by("-cohort__ending_date")
                .first()
            )
            if last_cohort is not None:
                gitpod_user.academy = last_cohort.cohort.academy
                gitpod_user.target_cohort = last_cohort.cohort
                gitpod_user.delete_status = (
                    "It will be deleted soon because no active cohort was found, the last one it had active was "
                    + last_cohort.cohort.name
                )

    if (gitpod_user.user is None or gitpod_user.expires_at is None) and gitpod_user.delete_status == "":
        gitpod_user.expires_at = timezone.now() + datetime.timedelta(days=3)
        gitpod_user.delete_status = "User will be deleted because no active cohort could be associated to it, please set a cohort if you want to avoid deletion"

    if gitpod_user.user is not None:
        conflict = GitpodUser.objects.filter(user=gitpod_user.user).first()
        if conflict is not None:
            if conflict.assignee_id != gitpod_user.assignee_id:
                return None
            else:
                if conflict.expires_at is None:
                    conflict.expires_at = gitpod_user.expires_at
                    conflict.target_cohort = gitpod_user.target_cohort
                    conflict.academy = gitpod_user.academy
                    conflict.delete_status = gitpod_user.delete_status
                    conflict.save()
    gitpod_user.save()
    return gitpod_user


def update_gitpod_users(html):
    all_active_users = []
    all_inactive_users = []
    all_usernames = []
    findings = list(re.finditer(r'<div\sclass="flex\sflex-grow\sflex-row\sspace-x-2">(.*?)<\/div>', html))

    position = 0
    while len(findings) > 0:
        position += 1
        user = {"position": position}
        match = findings.pop(0)
        input_html = html[match.start() : match.end()]

        matches = list(re.finditer(r">Reactivate<", input_html))
        if len(matches) > 0:
            all_inactive_users.append(user)
            continue

        matches = list(re.finditer(r'"assignee-([\w\-]+)"', input_html))
        if len(matches) > 0:
            match = matches.pop(0)
            user["assignee"] = match.group(1)

        matches = list(re.finditer(r'github\.com\/([\w\-]+)"', input_html))
        if len(matches) > 0:
            match = matches.pop(0)
            user["github"] = match.group(1)

            logger.debug("Found active user " + user["github"])

            if user["github"] == "username" or user["github"] == "":
                continue

            if user["github"] in all_usernames:
                raise ValidationException(
                    f"Error: user '{user['github']}' seems to be duplicated on the incoming list from Gitpod",
                    slug="duplicated-user",
                )

            all_usernames.append(user["github"])
            all_active_users.append(user)

    GitpodUser.objects.exclude(github_username__in=all_usernames).delete()
    for user in all_active_users:

        # create if not exists
        gitpod_user = GitpodUser.objects.filter(github_username=user["github"]).first()
        if gitpod_user is None:
            gitpod_user = GitpodUser(
                github_username=user["github"], position_in_gitpod_team=user["position"], assignee_id=user["assignee"]
            )
            gitpod_user.save()

        if set_gitpod_user_expiration(gitpod_user.id) is None:
            raise Exception(
                f'Gitpod user {user["github"]} could not be processed, maybe its duplicated or another user is incorrectly assigned to the Gitpod account'
            )

    return {"active": all_active_users, "inactive": all_inactive_users}


def get_user_phone(user: User, academy_id: int | None = None) -> str | None:
    """
    Resolve a phone for the user with this priority:
    1. ProfileAcademy.phone for academy_id (only when academy_id is provided)
    2. Profile.phone
    3. UserInvite.phone for this user (with academy_id: matching academy, then academy=null; else most recent)
    """
    if academy_id is not None:
        profile_academy = (
            ProfileAcademy.objects.filter(user=user, academy_id=academy_id)
            .exclude(phone="")
            .exclude(phone__isnull=True)
            .only("phone")
            .first()
        )
        if profile_academy and profile_academy.phone:
            return profile_academy.phone

    try:
        profile = user.profile
        if profile.phone:
            return profile.phone
    except Profile.DoesNotExist:
        pass

    invites = UserInvite.objects.filter(user=user).exclude(phone="")

    if academy_id is not None:
        phone = invites.filter(academy_id=academy_id).order_by("-created_at").values_list("phone", flat=True).first()
        if phone:
            return phone

        phone = invites.filter(academy__isnull=True).order_by("-created_at").values_list("phone", flat=True).first()
        if phone:
            return phone

        return None

    return invites.order_by("-created_at").values_list("phone", flat=True).first()


def get_user_settings(user_id: int) -> UserSetting | None:
    """
    Get the user settings for a given user id, if the user id is not provided or is not found, it will return None
    """

    from breathecode.admissions.models import CohortUser
    from breathecode.assessment.models import Assessment, Question, UserAssessment
    from breathecode.events.models import Event
    from breathecode.feedback.models import Answer
    from breathecode.marketing.models import FormEntry

    if not user_id:
        return None

    try:
        settings, created = UserSetting.objects.get_or_create(user_id=user_id)
    except Exception:
        # race condition
        settings, created = UserSetting.objects.get_or_create(user_id=user_id)

    if created and (cohort_user := CohortUser.objects.filter(user__id=user_id).exclude(cohort__language="").first()):
        created = False
        settings.lang = cohort_user.cohort.language
        settings.save()

    if created and (
        lead := FormEntry.objects.filter(email=user_id, browser_lang__isnull=False).exclude(browser_lang="").first()
    ):
        try:
            settings.lang = lead.browser_lang
            settings.save()
            created = False
        except Exception:
            ...

    # if created and (contact := Contact.objects.filter(author__id=user_id,
    #                                                   lang__isnull=False).exclude(lang='').first()):
    #     created = False
    #     settings.lang = contact.language
    #     settings.save()

    if created and (
        assessment := Assessment.objects.filter(author__id=user_id, lang__isnull=False).exclude(lang="").first()
    ):
        created = False
        settings.lang = assessment.lang
        settings.save()

    if created and (answer := Answer.objects.filter(user__id=user_id, lang__isnull=False).exclude(lang="").first()):
        created = False
        settings.lang = answer.lang
        settings.save()

    if created and (event := Event.objects.filter(author__id=user_id, lang__isnull=False).exclude(lang="").first()):
        created = False
        settings.lang = event.lang
        settings.save()

    if created and (
        user_assessment := UserAssessment.objects.filter(owner__id=user_id, lang__isnull=False).exclude(lang="").first()
    ):
        created = False
        settings.lang = user_assessment.lang
        settings.save()

    if created and (
        question := Question.objects.filter(author__id=user_id, lang__isnull=False).exclude(lang="").first()
    ):
        created = False
        settings.lang = question.lang
        settings.save()

    return settings


@sync_to_async
def aget_user_settings(user_id: int) -> UserSetting:
    return get_user_settings(user_id)


def get_user_language(request: WSGIRequest | AsyncRequest) -> str:
    lang = request.META.get("HTTP_ACCEPT_LANGUAGE")

    if not lang and request.user.id:
        settings = get_user_settings(request.user.id)
        lang = settings.lang

    if not lang:
        lang = "en"

    return lang


@sync_to_async
def aget_user_language(request: AsyncRequest) -> str:
    return get_user_language(request)


def add_to_organization(cohort_id, user_id):

    cohort_user = CohortUser.objects.filter(cohort__id=cohort_id, user__id=user_id).first()
    if cohort_user is None:
        raise ValidationException(
            translation(
                en=f"User {user_id} does not belong to cohort {cohort_id}",
                es=f"El usuario {user_id} no pertenece a esta cohort {cohort_id}",
            ),
            slug="invalid-cohort-user",
        )

    academy = cohort_user.cohort.academy
    user = cohort_user.user

    try:
        github_user = GithubAcademyUser.objects.filter(user=user, academy=academy).first()
        if github_user is None:
            github_user = GithubAcademyUser(
                academy=academy,
                user=user,
                storage_status="PENDING",
                storage_action="ADD",
                storage_synch_at=timezone.now(),
            )
            github_user.save()

        if github_user.storage_status == "SYNCHED" and github_user.storage_action == "ADD":
            # user already added
            github_user.log("User was already added")
            return True

        github_user.storage_status = "PENDING"
        github_user.storage_action = "ADD"
        github_user.log(f"Scheduled to add to organization because in cohort={cohort_user.cohort.slug}")
        github_user.save()
        return True
    except Exception as e:
        github_user.log(str(e))
        github_user.save()
        return False


def remove_from_organization(cohort_id, user_id, force=False):
    """
    Schedule the user for removal from the academy GitHub organization.

    ``force`` allows running after the CohortUser was deleted and skips the whitelist, but it never
    skips the "still ACTIVE in another non never-ending cohort" protection.
    """

    logger.debug(f"Removing user {user_id} from organization")
    cohort_user = CohortUser.objects.filter(cohort__id=cohort_id, user__id=user_id).first()
    cohort = cohort_user.cohort if cohort_user else Cohort.objects.filter(id=cohort_id).first()
    user = cohort_user.user if cohort_user else User.objects.filter(id=user_id).first()
    if (cohort_user is None and not force) or cohort is None or user is None:
        raise ValidationException(
            translation(
                en=f"User {user_id} does not belong to cohort {cohort_id}",
                es=f"El usuario {user_id} no pertenece a esta cohort {cohort_id}",
            ),
            slug="invalid-cohort-user",
        )
    academy = cohort.academy
    github_user = GithubAcademyUser.objects.filter(user=user, academy=academy).first()
    try:
        # Check if user is whitelisted
        settings = AcademyAuthSettings.objects.filter(academy=academy).first()
        if settings and settings.github_whitelist_exemption_users.filter(id=user.id).exists() and not force:
            raise ValidationException(
                translation(
                    en=f"Cannot remove user={user.id} from organization because they are whitelisted",
                    es=f"No se pudo remover usuario id={user.id} de la organization porque está en la lista blanca",
                ),
                slug="user-whitelisted",
            )

        active_cohorts_in_academy = CohortUser.objects.filter(
            user=user, cohort__academy=academy, cohort__never_ends=False, educational_status="ACTIVE"
        ).first()
        if active_cohorts_in_academy is not None:
            raise ValidationException(
                translation(
                    en=f"Cannot remove user={user.id} from organization because edu_status is ACTIVE in {active_cohorts_in_academy.cohort.slug}",
                    es=f"No se pudo remover usuario id={user.id} de la organization su edu_status=ACTIVE en cohort={active_cohorts_in_academy.cohort.slug}",
                ),
                slug="still-active",
            )

        if github_user is None:
            raise ValidationException(
                translation(
                    en=f"Cannot remove user id={user.id} from organization because it was not found on its list of current members",
                    es=f"No se pudo remover usuario id={user.id} de la organization porque no se encontro en su lista de miembros",
                ),
                slug="user-not-found-in-org",
            )

        github_user.storage_status = "PENDING"
        github_user.storage_action = "DELETE"
        if cohort_user is None:
            reason = f"was removed from cohort={cohort.slug}"
        else:
            reason = f"edu_status={cohort_user.educational_status} in cohort={cohort.slug}"
        github_user.log(f"Scheduled to remove from organization because {reason}")
        github_user.save()
        return True
    except Exception as e:
        if github_user is None:
            raise e

        github_user.log(str(e))
        github_user.save()
        return False


def save_discord_credentials(user_id, discord_user_id, guild_id, cohort_slug):
    try:
        user = User.objects.get(id=user_id)
        credentials, created = CredentialsDiscord.objects.get_or_create(
            user=user,
            defaults={
                "discord_id": discord_user_id,
                "joined_servers": [guild_id],
            },
        )
        if not created:

            import breathecode.authenticate.tasks as auth_tasks
            from breathecode.authenticate.models import Cohort

            cohort_academy = Cohort.objects.filter(slug=cohort_slug).prefetch_related("academy").first()
            cohorts = Cohort.objects.filter(cohortuser__user=user, academy=cohort_academy.academy.id).all()
            for cohort in cohorts:
                if cohort.shortcuts:
                    for shortcut in cohort.shortcuts:
                        if shortcut.get("label", None) == "Discord" and shortcut.get("server_id", None) is not None:
                            auth_tasks.remove_discord_role_task.delay(
                                guild_id=guild_id,
                                discord_user_id=int(credentials.discord_id),
                                role_id=shortcut.get("role_id", None),
                                academy_id=cohort_academy.academy.id,
                            )

            credentials.discord_id = discord_user_id

            server_exists = False
            for server in credentials.joined_servers:
                if server == guild_id:
                    server_exists = True
                    break

            if not server_exists:
                credentials.joined_servers.append(server_id)

            credentials.save()
            logger.info(f"Discord credentials saved for user {user_id} (Discord ID: {discord_user_id})")

        return True
    except User.DoesNotExist:
        logger.error(f"User {user_id} not found when saving Discord credentials")
        raise ValidationException(f"User {user_id} not found", slug="user-not-found")
    except Exception as e:
        logger.error(f"Error saving Discord credentials for user {user_id}: {str(e)}")
        raise ValidationException(str(e))


def delete_from_github(github_user: GithubAcademyUser):
    try:
        settings = AcademyAuthSettings.objects.filter(academy__id=github_user.academy.id).first()
        gb = Github(org=settings.github_username, token=settings.github_owner.credentialsgithub.token)

        gb.delete_org_member(github_user.username)
        github_user.log("Successfully deleted in github organization")
        return True
    except Exception as e:
        github_user.log("Error calling github API while deleting member from org: " + str(e))
        return False


def sync_organization_members(
    academy_id, only_status=None, github_academy_user_id: Optional[int] = None, force_requeue: bool = False
):
    """
    Synchronize GithubAcademyUser rows for an academy with the GitHub org.

    :param github_academy_user_id: If set, only this GithubAcademyUser is processed
        (and the "unknown org members" pass is skipped).
    :param force_requeue: If True with ``github_academy_user_id``, set storage to PENDING+ADD before syncing.

    Per-member failures inviting to or deleting from GitHub are logged on the row (``storage_status=ERROR``)
    and on ``AcademyAuthSettings``; processing continues with the remaining users.
    """
    if only_status is None:
        only_status = []

    now = timezone.now()
    single_gau = github_academy_user_id is not None

    settings = AcademyAuthSettings.objects.filter(academy__id=academy_id).first()
    if settings is None or not settings.github_is_sync:
        return False

    siblings = AcademyAuthSettings.objects.filter(github_username=settings.github_username)
    without_sync_active = list(siblings.filter(github_is_sync=False).values_list("academy__slug", flat=True))
    academy_slugs = list(siblings.values_list("academy__slug", flat=True))
    if len(without_sync_active) > 0:
        raise ValidationException(
            translation(
                en=f"All organizations with the same username '{settings.github_username}' must activate with github synch before starting to sync members: {', '.join(without_sync_active)}",
                es=f"Todas las organizaciones con el mismo username '{settings.github_username}' deben tener github_synch activo para poder empezar la sincronizacion: {','.join(without_sync_active)}",
            ),
            slug="not-everyone-in-synch",
        )

    credentials = CredentialsGithub.objects.filter(user=settings.github_owner).first()
    if settings.github_owner is None or credentials is None:
        raise ValidationException(
            translation(
                en="Organization has no owner or it has no github credentials",
                es="La organizacion no tiene dueño o no este tiene credenciales para github",
            ),
            slug="invalid-owner",
        )

    if single_gau:
        gau = GithubAcademyUser.objects.filter(id=github_academy_user_id, academy=settings.academy).first()
        if gau is None:
            raise ValidationException(
                translation(
                    en=f"GithubAcademyUser id {github_academy_user_id} not found for this academy",
                    es=f"No existe GithubAcademyUser id {github_academy_user_id} en esta academia",
                ),
                slug="gau-not-found",
            )
        if force_requeue:
            gau.storage_status = PENDING
            gau.storage_action = ADD
            gau.save()
        if gau.user is None or not CredentialsGithub.objects.filter(user=gau.user).exists():
            gau.storage_status = "ERROR"
            gau.log("This user needs connect to github", reset=True)
            gau.save()
    else:
        # retry errored users only from this academy being synched
        GithubAcademyUser.objects.filter(academy=settings.academy, storage_status="ERROR").update(
            storage_status="PENDING", storage_synch_at=None
        )
        # users without github credentials are marked as error
        no_github_credentials = GithubAcademyUser.objects.filter(
            academy=settings.academy, user__credentialsgithub__isnull=True
        )
        no_github_credentials.update(
            storage_status="ERROR", storage_log=[GithubAcademyUser.create_log("This user needs connect to github")]
        )

    gb = Github(org=settings.github_username, token=settings.github_owner.credentialsgithub.token)

    try:
        members = gb.get_org_members()
    except Exception as e:
        settings.add_error("Error fetching members from org: " + str(e))
        raise e

    remaining_usernames = set([m["login"] for m in members])

    # only from this academy because we want to duplicate the users on the other academies
    org_users = GithubAcademyUser.objects.filter(academy=settings.academy)

    # if we only want to process a particular storage_action, E.g: ADD
    if len(only_status) > 0:
        org_users = org_users.filter(storage_action__in=only_status)

    if single_gau:
        org_users = org_users.filter(id=github_academy_user_id)

    for _member in org_users:
        github = CredentialsGithub.objects.filter(user=_member.user).first()
        if github is None:
            continue
        if _member.storage_status in ["PENDING"] and _member.storage_action in ["ADD", "INVITE"]:
            if github.username in remaining_usernames:
                _member.log("User was already added to github")
                _member.storage_status = "SYNCHED"
                # change action to ADD just in case it was INVITE (its a confirmation)
                _member.storage_action = "ADD"
                _member.storage_synch_at = now
                _member.save()

            else:
                teams = []
                if settings.github_default_team_ids != "":
                    teams = [int(id) for id in settings.github_default_team_ids.split(",")]

                try:
                    gb.invite_org_member(github.email, team_ids=teams)
                except Exception as e:
                    settings.add_error("Error inviting member " + str(github.email) + " to org: " + str(e))
                    _member.log(f"Error inviting to GitHub org: {e}")
                    _member.storage_status = "ERROR"
                    _member.save()
                    continue
                _member.storage_status = "SYNCHED"
                _member.log(f"Sent invitation to {github.email}")
                _member.storage_action = "INVITE"
                _member.storage_synch_at = now
                _member.save()

        if _member.storage_status in ["PENDING"] and _member.storage_action == "DELETE":
            if github.username not in remaining_usernames:
                _member.log("User was already deleted from github")
                _member.storage_status = "SYNCHED"
                _member.storage_synch_at = now
                _member.save()
            else:
                # we should not delete if another academy from the same org wants to keep it
                added_elsewhere = (
                    GithubAcademyUser.objects.filter(Q(user=_member.user) | Q(username=github.username))
                    .filter(academy__slug__in=academy_slugs)
                    .exclude(storage_action__in=["DELETE", "IGNORE"])
                    .exclude(id=_member.id)
                    .first()
                )
                if added_elsewhere is None:
                    try:
                        logger.debug(
                            f'Deleting github member {_member.user.email} because it was not added or invited on any other of the following academies:  {",".join(academy_slugs)}'
                        )
                        gb.delete_org_member(github.username)
                    except Exception as e:
                        settings.add_error("Error deleting member from org: " + str(e))
                        _member.log(f"Error deleting from GitHub org: {e}")
                        _member.storage_status = "ERROR"
                        _member.save()
                        continue
                    _member.log("Successfully deleted in github organization")
                else:
                    _member.log(
                        f"User belongs to another academy '{added_elsewhere.academy.slug}', it will have to be marked as deleted there before it can be deleted from github organization"
                    )
                _member.storage_status = "SYNCHED"
                _member.storage_synch_at = now
                _member.save()

        github_username = github.username if github is not None else ""
        remaining_usernames = set([username for username in remaining_usernames if username != github_username])

    # there are some users from github we could not find in THIS academy cohorts
    if not single_gau:
        for u in remaining_usernames:
            _user = CredentialsGithub.objects.filter(username=u).first()
            if _user is not None:
                _user = _user.user

            # we look if the user is present in this particular academy, not from academy_slugs because we do want
            # to duplicate this users per academy, that way each academy can decide if wants to delete or not
            # you should see in the code for deletion that users will only be deleted if all the academies for
            # the same organization delete it
            _query = GithubAcademyUser.objects.filter(academy=settings.academy).filter(username=u)
            if _user is not None:
                _query = _query.filter(user=_user)
            unknown_user = _query.first()

            if unknown_user is None:
                unknown_user = GithubAcademyUser(
                    academy=settings.academy,
                    user=_user,
                    username=u,
                    storage_status="UNKNOWN",
                    storage_action="IGNORE",
                    storage_synch_at=now,
                )
                unknown_user.save()

            unknown_user.storage_status = "UNKNOWN"
            unknown_user.storage_action = "IGNORE"
            unknown_user.storage_synch_at = now
            unknown_user.log(
                "This user is coming from github, we don't know if its a student from your academy or if it should be added or deleted, keep it as IGNORED to avoid deletion",
                reset=True,
            )
            unknown_user.save()

    return True


def accept_invite(accepting_ids=None, user=None):
    if accepting_ids is not None:
        invites = UserInvite.objects.filter(id__in=accepting_ids.split(","), email=user.email, status="PENDING")
    else:
        invites = UserInvite.objects.filter(email=user.email, status="PENDING")

    for invite in invites:
        if invite.academy is not None:
            profile = ProfileAcademy.objects.filter(email=invite.email, academy=invite.academy).first()

            if profile is None:
                role = invite.role
                if not role:
                    role = Role.objects.filter(slug="student").first()

                # is better generate a role without capability that have a exception in this case
                if not role:
                    role = Role(slug="student", name="Student")
                    role.save()

                profile = ProfileAcademy(
                    email=invite.email,
                    academy=invite.academy,
                    role=role,
                    first_name=user.first_name,
                    last_name=user.last_name,
                )

            profile.user = user
            profile.status = "ACTIVE"
            profile.save()

        if invite.cohort is not None:
            role = "student"
            if invite.role is not None and invite.role.slug == "geek_creator":
                role = "teacher"
            if invite.role is not None and invite.role.slug != "student":
                role = invite.role.slug.upper()

            cu = CohortUser.objects.filter(user=user, cohort=invite.cohort).first()
            if cu is None and (role := role.upper()) in ["TEACHER", "ASSISTANT", "REVIEWER", "STUDENT"]:
                cu = CohortUser(user=user, cohort=invite.cohort, role=role, educational_status="ACTIVE")
                cu.save()
            elif cu is None:
                cu = CohortUser(user=user, cohort=invite.cohort, role="STUDENT", educational_status="ACTIVE")
                cu.save()

        if user is not None and invite.user is None:
            invite.user = user

        invite.status = "ACCEPTED"
        invite.process_status = "DONE"
        invite.save()


# def schedule_org_members_to_delete():

#     unknown_users = GithubAcademyUser.objects.filter(
#                                 deletion_scheduled_at__isnull=True,
#                                 storage_status='UNKNOWN',
#                                 storage_action='IGNORE')
#     for uknown in unknown_users:
#         added_elsewhere = GithubAcademyUser.objects.filter(storage_action='ADD', academyauthsettings__github_username=uknown.academyauthsettings.github_username).exists()
#         if not added_elsewhere:
#             uknown.deletion_scheduled_at = timezone.now() + datetime.timedelta(days=3)

# def invite_org_member(academy_id, org_member_id):

#     settings = AcademyAuthSettings.objects.filter(academy__id=academy_id).first()
#     if settings is None or not settings.github_is_sync:
#         return False

#     _member = GithubAcademyUser.objects.filter(id=org_member_id)
#     if _member is None or _member.storage_status != 'PENDING' and _member.storage_action != 'INVITE':
#         # no need to invite
#         return False

#     gb = Github(org=settings.github_username, token=settings.github_owner.credentialsgithub.token)

#     teams = []
#     if settings.github_default_team_ids != "":
#         teams = [int(id) for id in settings.github_default_team_ids.split(',')]

#     resp = gb.invite_org_member(_member.credentialsgithub.email, team_ids=teams)
#     if resp.status_code == 200:
#         _member.storage_status = 'SYNCHED'
#         _member.log('Invited to github organization')
#         _member.save()
#         return True

#     else:
#         _member.storage_status = 'ERROR'
#         _member.log('Error inviting member to organization')
#         _member.save()
#         return False

JWT_LIFETIME = 10


def accept_invite_action(data=None, token=None, lang="en"):
    from breathecode.payments import actions as payments_actions
    from breathecode.payments.models import Plan

    if data is None:
        data = {}

    password1 = data.get("password", None)
    password2 = data.get("repeat_password", None)

    invite = UserInvite.objects.filter(token=str(token), status="PENDING", email__isnull=False).first()
    if invite is None:
        raise Exception(
            translation(
                lang,
                en="Invalid or expired invitation " + str(token),
                es="Invitación inválida o expirada " + str(token),
            )
        )

    first_name = data.get("first_name", None)
    last_name = data.get("last_name", None)
    if first_name is None or first_name == "" or last_name is None or last_name == "":
        raise Exception(translation(lang, en="Invalid first or last name", es="Nombre o apellido inválido"))

    if password1 != password2:
        raise Exception(translation(lang, en="Passwords don't match", es="Las contraseñas no coinciden"))

    if not password1:
        raise Exception(translation(lang, en="Password is empty", es="La contraseña está vacía"))

    user = User.objects.filter(email=invite.email).first()
    if user is None:
        user = User(email=invite.email, first_name=first_name, last_name=last_name, username=invite.email)
        user.save()
    else:
        # If user exists but is inactive (zombie), activate them
        if not user.is_active:
            user.is_active = True
            user.first_name = first_name or user.first_name
            user.last_name = last_name or user.last_name
            user.save()

    # Only set/update the password if it's provided
    if password1:
        user.set_password(password1)
        user.save()
        revoke_user_sessions(user)

    if invite.academy is not None:
        profile = ProfileAcademy.objects.filter(email=invite.email, academy=invite.academy).first()
        if profile is None:
            role = invite.role
            if not role:
                role = Role.objects.filter(slug="student").first()

            if not role:
                raise Exception(
                    translation(
                        lang,
                        en="Unexpected error occurred with invite, please contact the " "staff of 4geeks",
                        es="Ocurrió un error inesperado con la invitación, por favor " "contacta al staff de 4geeks",
                    )
                )

            profile = ProfileAcademy(
                email=invite.email, academy=invite.academy, role=role, first_name=first_name, last_name=last_name
            )

            if invite.first_name is not None and invite.first_name != "":
                profile.first_name = invite.first_name
            if invite.last_name is not None and invite.last_name != "":
                profile.last_name = invite.last_name

        profile.user = user
        profile.status = "ACTIVE"
        profile.save()

    if invite.subscription_seat is not None:
        if invite.subscription_seat.user is None:
            invite.subscription_seat.user = user
            invite.subscription_seat.save()

        subscription = invite.subscription_seat.billing_team.subscription
        selected_cohort = invite.cohort.slug if invite.cohort_id else None
        for plan in subscription.plans.all():
            payments_actions.grant_student_capabilities(user, plan, selected_cohort=selected_cohort)

    # StudentPOSTSerializer creates one UserInvite per cohort (each with its own token). Accepting any
    # of those tokens must enroll the user in every cohort in that batch (same email + academy + role).
    pending_invite_qs = UserInvite.objects.filter(email__iexact=invite.email, status="PENDING")
    if invite.academy_id is not None:
        pending_invite_qs = pending_invite_qs.filter(academy_id=invite.academy_id)
    else:
        pending_invite_qs = pending_invite_qs.filter(pk=invite.pk)
    if invite.role_id is not None:
        pending_invite_qs = pending_invite_qs.filter(role_id=invite.role_id)

    pending_invites = list(
        pending_invite_qs.select_related(
            "cohort",
            "cohort__academy",
            "academy",
            "role",
            "payment_method",
            "author",
            "user",
        )
    )

    for user_invite in pending_invites:
        if user_invite.cohort is None:
            continue

        role = "student"
        if user_invite.role is not None and user_invite.role.slug != "student":
            role = user_invite.role.slug.upper()

        cu = CohortUser.objects.filter(user=user, cohort=user_invite.cohort).first()
        if cu is None:
            cu = CohortUser(user=user, cohort=user_invite.cohort, role=role.upper(), finantial_status=UP_TO_DATE)
            cu.save()

    # Create ONE financing per plan, even if the user was invited to multiple cohorts that belong to the same plan's
    # cohort_set. Each invite is cohort-scoped (one token per cohort), but financing is plan-scoped.
    from collections import defaultdict

    plan_to_cohorts: dict[int, list[Cohort]] = defaultdict(list)
    plan_to_seen_cohort_ids: dict[int, set[int]] = defaultdict(set)
    plan_to_invite: dict[int, UserInvite] = {}
    plan_to_plan: dict[int, Plan] = {}

    for user_invite in pending_invites:
        if user_invite.cohort is None:
            continue

        invite_user = user_invite.user or user
        academy = user_invite.cohort.academy
        if not invite_user or not academy or not academy.main_currency_id:
            continue

        if not (
            user_invite.cohort.available_as_saas is True
            or (user_invite.cohort.available_as_saas is None and academy.available_as_saas is True)
        ):
            continue

        for plan in Plan.objects.filter(invites=user_invite).distinct():
            # Only group cohorts that actually belong to the plan's cohort_set.
            if not plan.cohort_set_id or not plan.cohort_set.cohorts.filter(id=user_invite.cohort_id).exists():
                continue

            pid = plan.id
            plan_to_plan[pid] = plan
            plan_to_invite[pid] = user_invite  # keep last (same batch metadata is expected)

            if user_invite.cohort_id not in plan_to_seen_cohort_ids[pid]:
                plan_to_seen_cohort_ids[pid].add(user_invite.cohort_id)
                plan_to_cohorts[pid].append(user_invite.cohort)

    for plan_id, cohorts_list in plan_to_cohorts.items():
        if not cohorts_list:
            continue

        plan = plan_to_plan.get(plan_id)
        ui = plan_to_invite.get(plan_id)
        if plan is None or ui is None:
            continue

        invite_user = ui.user or user
        academy = ui.academy or (cohorts_list[0].academy if cohorts_list else None)
        if not invite_user or not academy:
            continue

        access = payments_actions.resolve_student_plan_access_from_invite(ui)
        primary = cohorts_list[0]
        joined = cohorts_list[1:] if len(cohorts_list) > 1 else None

        # Staff or N8N may already have created this plan before the student opens the invite.
        # Accepting must still validate the email. A second financing is rejected.
        if payments_actions.user_blocking_plan_financings(invite_user, plan).exists():
            logger.warning(
                "accept_invite_action skipped financing because one is already active "
                "user_id=%s plan_id=%s invite_id=%s",
                invite_user.id,
                plan.id,
                ui.id,
            )
            continue

        payments_actions.create_invited_plan_financing_for_user(
            user=invite_user,
            plan=plan,
            academy=academy,
            cohort=primary,
            joined_cohorts=joined,
            payment_method=ui.payment_method,
            author=ui.author,
            lang=lang,
            conversion_info=ui.conversion_info,
            how_many_installments=access["how_many_installments"],
            initial_payment_amount=access["initial_payment_amount"],
            initial_payment_notes=access["initial_payment_notes"],
            unique_payment_negotiated_amount=access.get("unique_payment_negotiated_amount"),
            grace_period_duration=access["grace_period_duration"],
            grace_period_duration_unit=access["grace_period_duration_unit"],
            financing_option_id=access.get("financing_option_id"),
            created_by_admin=ui.created_by_admin,
        )

    for user_invite in pending_invites:
        user_invite.user = user
        user_invite.status = "ACCEPTED"
        user_invite.is_email_validated = True
        user_invite.save()

    invite.refresh_from_db()
    return invite


async def sync_with_rigobot(token_key, organization="4geeks"):
    rigobot_payload = {"organization": organization, "user_token": token_key}
    rigobot_host = os.getenv("RIGOBOT_HOST", "https://rigobot.herokuapp.com")

    async with aiohttp.ClientSession() as session:
        async with session.post(
            f"{rigobot_host}/v1/auth/invite",
            headers={"Authorization": "token " + token_key},
            json=rigobot_payload,
            timeout=30,
        ) as resp:
            if resp.status == 200:
                logger.debug("User registered on rigobot")
            else:
                logger.error("Failed user registration on rigobot")


class WebhookException(Exception):
    pass


def get_academy_from_body(body: dict[str, Any], lang: str = "en", raise_exception: bool = False) -> Academy:
    """
    Retrieves an Academy instance from a request body dictionary.

    This function attempts to find an Academy using either an ID (integer) or slug (string)
    provided in the 'academy' field of the input dictionary.

    Args:
        body: Dictionary containing request data with an 'academy' key
        lang: Language code for error messages (default: 'en')
        raise_exception: If True, raises ValidationException when academy is not found or invalid
                        If False, returns None when academy is not found or invalid

    Returns:
        Academy: The found Academy instance

    Raises:
        ValidationException: If raise_exception is True and 'academy' is missing or invalid
    """
    academy_slug = body.get("academy")

    if academy_slug is None:
        if raise_exception:
            raise ValidationException(
                translation(
                    lang,
                    en="Missing academy parameter",
                    es="Falta el parámetro academy",
                    slug="missing-academy-parameter",
                ),
                code=400,
            )

        return None

    academy = None

    if isinstance(academy_slug, int):
        academy = Academy.objects.filter(id=academy_slug).first()
    elif isinstance(academy_slug, str) and academy_slug.isnumeric():
        academy = Academy.objects.filter(id=academy_slug).first()
    elif isinstance(academy_slug, str):
        academy = Academy.objects.filter(slug=academy_slug).first()

    if raise_exception and academy is None:
        raise ValidationException(
            translation(lang, en="Invalid academy", es="Academia inválida", slug="invalid-academy"),
            code=400,
        )

    return academy


def replace_user_email(requesting_user, target_user_id, new_email):
    """
    Update user email across all models in the database that store email addresses.
    Only superusers can call this action. Users cannot change their own email.
    """
    from capyc.core.i18n import translation
    from capyc.rest_framework.exceptions import ValidationException

    from breathecode.assessment.models import UserAssessment
    from breathecode.marketing.actions import validate_email_local
    from breathecode.authenticate.models import CredentialsGithub, ProfileAcademy, User, UserInvite
    from breathecode.events.models import EventCheckin
    from breathecode.marketing.models import Contact, FormEntry
    from breathecode.mentorship.models import MentorProfile, SupportAgent
    from breathecode.notify.models import SlackUser

    lang = getattr(requesting_user, "lang", "en")
    if not requesting_user.is_superuser:
        raise ValidationException(
            translation(
                lang,
                en="Only superusers can update user emails everywhere.",
                es="Solo los superusuarios pueden actualizar emails de usuarios en toda la base de datos.",
                slug="not-superuser",
            ),
            code=403,
        )

    if requesting_user.id == target_user_id:
        raise ValidationException(
            translation(
                lang,
                en="You cannot change your own email using this endpoint.",
                es="No puedes cambiar tu propio email usando este endpoint.",
                slug="cannot-change-own-email",
            ),
            code=400,
        )

    user = User.objects.filter(id=target_user_id).first()
    if not user:
        raise ValidationException(
            translation(lang, en="User not found", es="Usuario no encontrado", slug="user-not-found"), code=404
        )

    if not new_email:
        raise ValidationException(
            translation(lang, en="Email is required", es="El email es requerido", slug="email-required"), code=400
        )

    try:
        validate_email_local(new_email, lang)
    except ValidationException:
        raise ValidationException(
            translation(
                lang,
                en=f"Invalid email format {new_email}",
                es=f"Formato de email inválido {new_email}",
                slug="invalid-email-format",
            ),
            code=400,
        )

    new_email = new_email.lower().strip()
    old_email = user.email

    if old_email == new_email:
        raise ValidationException(
            translation(
                lang,
                en="The new email is the same as the current email",
                es="El nuevo email es igual al email actual",
                slug="same-email",
            ),
            code=400,
        )

    if User.objects.filter(email=new_email).exclude(id=user.id).exists():
        raise ValidationException(
            translation(
                lang,
                en="This email is already in use by another user",
                es="Este email ya está siendo utilizado por otro usuario",
                slug="email-already-exists",
            ),
            code=400,
        )

    updated_models = {}
    try:
        user.email = new_email
        user.save()
        updated_models["User"] = 1
        user_invites_updated = UserInvite.objects.filter(email=old_email).update(email=new_email)
        if user_invites_updated > 0:
            updated_models["UserInvite"] = user_invites_updated
        profile_academies_updated = ProfileAcademy.objects.filter(email=old_email).update(email=new_email)
        if profile_academies_updated > 0:
            updated_models["ProfileAcademy"] = profile_academies_updated
        github_creds_updated = CredentialsGithub.objects.filter(email=old_email).update(email=new_email)
        if github_creds_updated > 0:
            updated_models["CredentialsGithub"] = github_creds_updated
        event_checkins_updated = EventCheckin.objects.filter(email=old_email).update(email=new_email)
        if event_checkins_updated > 0:
            updated_models["EventCheckin"] = event_checkins_updated
        contacts_updated = Contact.objects.filter(email=old_email).update(email=new_email)
        if contacts_updated > 0:
            updated_models["Contact"] = contacts_updated
        form_entries_updated = FormEntry.objects.filter(email=old_email).update(email=new_email)
        if form_entries_updated > 0:
            updated_models["FormEntry"] = form_entries_updated
        assessments_updated = UserAssessment.objects.filter(owner_email=old_email).update(owner_email=new_email)
        if assessments_updated > 0:
            updated_models["UserAssessment"] = assessments_updated
        support_agents_updated = SupportAgent.objects.filter(email=old_email).update(email=new_email)
        if support_agents_updated > 0:
            updated_models["SupportAgent"] = support_agents_updated
        mentor_profiles_updated = MentorProfile.objects.filter(email=old_email).update(email=new_email)
        if mentor_profiles_updated > 0:
            updated_models["MentorProfile"] = mentor_profiles_updated
        slack_users_updated = SlackUser.objects.filter(email=old_email).update(email=new_email)
        if slack_users_updated > 0:
            updated_models["SlackUser"] = slack_users_updated
        return {
            "old_email": old_email,
            "new_email": new_email,
            "user_id": user.id,
            "updated_models": updated_models,
            "total_records_updated": sum(updated_models.values()),
        }
    except Exception as e:
        try:
            user.email = old_email
            user.save()
        except Exception:
            pass
        raise ValidationException(
            translation(
                lang,
                en=f"Error updating email: {str(e)}",
                es=f"Error actualizando el email: {str(e)}",
                slug="email-update-error",
            ),
            code=500,
        )


def revoke_user_discord_permissions(user, academy):
    import breathecode.authenticate.tasks as auth_tasks
    from breathecode.authenticate.models import Cohort, CredentialsDiscord
    from breathecode.services.discord import Discord

    cohort_academy = Cohort.objects.filter(academy=academy).prefetch_related("academy").first()
    if not cohort_academy:
        logger.debug(f"No cohorts found for academy {academy.id}, skipping Discord revoke")
        return False

    cohorts = Cohort.objects.filter(cohortuser__user=user, academy=cohort_academy.academy.id).all()

    discord_creds = CredentialsDiscord.objects.filter(user=user).first()
    if not discord_creds:
        logger.debug(f"User {user.id} has no Discord credentials, skipping revoke")
        return False

    # Collect all Discord shortcuts grouped by server_id to minimize API calls
    discord_shortcuts = {}
    for cohort in cohorts:
        if cohort.shortcuts:
            for shortcut in cohort.shortcuts:
                if (
                    shortcut.get("label") == "Discord"
                    and shortcut.get("server_id") is not None
                    and shortcut.get("role_id") is not None
                ):

                    server_id = shortcut.get("server_id")
                    role_id = shortcut.get("role_id")

                    if server_id not in discord_shortcuts:
                        discord_shortcuts[server_id] = []
                    discord_shortcuts[server_id].append(role_id)

    if not discord_shortcuts:
        logger.debug(f"User {user.id} has no valid Discord shortcuts, skipping revoke")
        return False

    discord_service = Discord(academy_id=academy.id)
    discord_user_id = int(discord_creds.discord_id)
    user_had_roles = False

    for server_id, role_ids in discord_shortcuts.items():
        try:
            response = discord_service.get_member_in_server(discord_user_id, server_id)

            if response.status_code == 200:
                user_roles = response.json().get("roles", [])
                for role_id in role_ids:
                    if role_id in user_roles:
                        user_had_roles = True
                        logger.info(
                            f"Removing role {role_id} from user {discord_user_id} in guild {server_id} for academy {cohort_academy.academy.id}"
                        )
                        auth_tasks.remove_discord_role_task.delay(
                            server_id,
                            discord_user_id,
                            role_id,
                            academy_id=cohort_academy.academy.id,
                        )
            else:
                logger.warning(
                    f"Could not get user {discord_user_id} info from server {server_id}: {response.status_code}"
                )
                # If we can't verify for the Discord user, schedule removal for all roles as safety measure
                for role_id in role_ids:
                    logger.info(
                        f"Removing role {role_id} from user {discord_user_id} in guild {server_id} for academy {cohort_academy.academy.id} (API verification failed)"
                    )
                    auth_tasks.remove_discord_role_task.delay(
                        server_id,
                        discord_user_id,
                        role_id,
                        academy_id=cohort_academy.academy.id,
                    )

        except Exception as e:
            logger.error(f"Error checking/removing Discord roles for server {server_id}: {e}")

    if user_had_roles:
        auth_tasks.send_discord_dm_task.delay(
            discord_user_id,
            "Your 4Geeks Plus subscription has ended, your roles have been removed. Renew your subscription to get them back: https://4geeks.com/checkout?plan=4geeks-plus-subscription",
            cohort_academy.academy.id,
        )

    return user_had_roles
