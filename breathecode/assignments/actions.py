import logging
import os
from datetime import timedelta
from django.utils import timezone
import requests
from capyc.rest_framework.exceptions import ValidationException
from task_manager.core.exceptions import AbortTask

from breathecode.admissions.models import CohortUser
from breathecode.admissions.utils.academy_features import has_feature_flag
from breathecode.registry.models import Asset

from .models import AssignmentTelemetry, Task
from .utils.indicators import EngagementIndicator, FrustrationIndicator, UserIndicatorCalculator

logger = logging.getLogger(__name__)

HOST = os.environ.get("OLD_BREATHECODE_API")

NOTIFICATION_STRINGS = {
    "en": {
        "teacher": {
            "subject": "{first_name} {last_name} send their task",
            "details": '{first_name} {last_name} send their task "{title}", you can review the task at {url}',
        },
        "student": {
            "subject": 'Your task "{title}" has been reviewed',
            "PENDING": "Your task has been marked as pending",
            "APPROVED": "Your task has been marked as approved",
            "REJECTED": "Your task has been marked as rejected",
            "IGNORED": "Your task has been marked as ignored",
        },
    },
    "es": {
        "teacher": {
            "subject": "{first_name} {last_name} envió su tarea",
            "details": '{first_name} {last_name} envió su tarea "{title}", puedes revisarla en {url}',
        },
        "student": {
            "subject": 'Tu tarea "{title}" ha sido revisada',
            "PENDING": "Tu tarea se ha marcado como pendiente",
            "APPROVED": "Tu tarea se ha marcado como aprobada",
            "REJECTED": "Tu tarea se ha marcado como rechazada",
            "IGNORED": "Tu tarea se ha marcado como ignorada",
        },
    },
}


def deliver_task(github_url, live_url=None, task_id=None, task=None):

    if task is None:
        task = Task.objects.filter(id=task_id).first()
        if task is None:
            raise ValidationException("Invalid or missing task id")

    task.github_url = github_url
    task.live_url = live_url
    task.task_status = "DONE"
    task.revision_status = "PENDING"
    if task.cohort and task.task_type == "PROJECT":
        if has_feature_flag(task.cohort.academy, "certificate.auto_ignore_projects_on_delivery", default=False):
            task.revision_status = "IGNORED"
            task.reviewed_at = timezone.now()
    task.save()

    return task


LEARNPACK_COMPLETION_THRESHOLD = 99.999


def _telemetry_slugs_for_associated_slug(associated_slug: str) -> set[str]:
    slugs = {associated_slug} if associated_slug else set()
    if not associated_slug:
        return slugs

    asset = Asset.objects.filter(slug=associated_slug).first()
    if asset is None:
        from breathecode.registry.models import AssetAlias

        alias = AssetAlias.objects.filter(slug=associated_slug).select_related("asset").first()
        asset = alias.asset if alias else None

    if asset is None:
        return slugs

    canonical = asset.get_canonical_translation_asset()
    slugs.add(canonical.slug)
    slugs.add(asset.slug)
    slugs.update(elem.slug for elem in canonical.all_translations.all() if elem and elem.slug)
    return slugs


def find_assignment_telemetry_for_task(task: Task) -> AssignmentTelemetry | None:
    slugs = _telemetry_slugs_for_associated_slug(task.associated_slug)
    if not slugs or task.user_id is None:
        return None

    qs = AssignmentTelemetry.objects.filter(user=task.user, asset_slug__in=slugs)
    completed = qs.filter(completion_rate__gte=LEARNPACK_COMPLETION_THRESHOLD).order_by("-id").first()
    if completed is not None:
        return completed
    return qs.order_by("-id").first()


def apply_existing_learnpack_telemetry(task: Task, *, persist: bool = True) -> Task:
    """Link existing LearnPack telemetry to an EXERCISE task and mark it DONE when completed.

    Used by the one-shot management command apply_learnpack_telemetry_to_cohort_tasks.
    AssignmentTelemetry is per user+slug (including translations), not per cohort.
    """
    if task is None or task.task_type != Task.TaskType.EXERCISE:
        return task

    if task.task_status == Task.TaskStatus.DONE and task.telemetry_id:
        return task

    telemetry = find_assignment_telemetry_for_task(task)
    if telemetry is None:
        return task

    updated = False
    if task.telemetry_id != telemetry.id:
        task.telemetry = telemetry
        updated = True

    if (
        telemetry.completion_rate is not None
        and telemetry.completion_rate >= LEARNPACK_COMPLETION_THRESHOLD
        and task.task_status != Task.TaskStatus.DONE
    ):
        task.task_status = Task.TaskStatus.DONE
        task.revision_status = Task.RevisionStatus.APPROVED
        task.description = "You have completed all steps on this exercise"
        now = timezone.now()
        if task.delivered_at is None:
            task.delivered_at = now
        if task.reviewed_at is None:
            task.reviewed_at = now
        updated = True

    if updated and task.pk and persist:
        task.save()

    return task


def apply_existing_task_progress(
    task: Task,
    *,
    from_cohort=None,
    macro_cohort=None,
    persist: bool = True,
) -> tuple[Task, str]:
    """Restore progress on a pending target task from a DONE source task (same asset slug).

    Returns (task, action) where action is one of:
    - ``unchanged``
    - ``copied`` (status/fields copied from source cohort task)

    Scope (first match wins):
    - ``from_cohort``: only that source cohort (management command)
    - ``macro_cohort``: cohorts where this user has ``source_macro_cohort=macro``
    - otherwise: no cross-cohort copy

    Does not mark DONE from LearnPack telemetry; use ``apply_existing_learnpack_telemetry``
    or ``apply_learnpack_telemetry_to_cohort_tasks`` for that.
    """
    if task is None:
        return task, "unchanged"

    if task.task_status == Task.TaskStatus.DONE:
        return task, "unchanged"

    source = None
    if task.user_id and task.associated_slug:
        qs = Task.objects.filter(
            user_id=task.user_id,
            associated_slug=task.associated_slug,
            task_type=task.task_type,
            task_status=Task.TaskStatus.DONE,
        ).exclude(pk=task.pk)
        if from_cohort is not None:
            qs = qs.filter(cohort=from_cohort)
        elif macro_cohort is not None:
            source_ids = CohortUser.objects.filter(
                user=task.user,
                source_macro_cohort_id=macro_cohort.id,
            ).values_list("cohort_id", flat=True)
            qs = qs.filter(cohort_id__in=source_ids)
            if task.cohort_id is not None:
                qs = qs.exclude(cohort_id=task.cohort_id)
        else:
            qs = qs.none()
        source = qs.order_by("-updated_at").first()

    if source is None:
        return task, "unchanged"

    task.task_status = source.task_status
    task.revision_status = source.revision_status
    task.delivered_at = source.delivered_at
    task.reviewed_at = source.reviewed_at
    task.opened_at = source.opened_at
    task.read_at = source.read_at
    task.description = source.description
    task.github_url = source.github_url
    task.live_url = source.live_url
    task.subtasks = source.subtasks
    task.delivered_flags = source.delivered_flags
    if source.telemetry_id and task.telemetry_id != source.telemetry_id:
        task.telemetry_id = source.telemetry_id

    if persist and task.pk:
        task.save()

    return task, "copied"


def source_macro_done_task_keys(user, macro_cohort, *, exclude_cohort_id=None) -> set[tuple[str, str]]:
    """``(associated_slug, task_type)`` DONE on cohorts with ``source_macro_cohort=macro``."""
    if user is None or macro_cohort is None:
        return set()

    source_ids = CohortUser.objects.filter(
        user=user,
        source_macro_cohort_id=macro_cohort.id,
    ).values_list("cohort_id", flat=True)
    qs = Task.objects.filter(
        user=user,
        cohort_id__in=source_ids,
        task_status=Task.TaskStatus.DONE,
    )
    if exclude_cohort_id is not None:
        qs = qs.exclude(cohort_id=exclude_cohort_id)
    return set(qs.values_list("associated_slug", "task_type"))


def restore_cohort_user_task_progress(
    cohort_user,
    *,
    create_missing_tasks: bool = True,
    macro_cohort=None,
) -> dict:
    """Create only syllabus tasks that already have DONE on a source_macro micro, then copy.

    Used by ``POST /v1/admissions/me/micro-cohorts/sync/{macro}`` after enrolling into micros.
    Sources are cohorts where the user has ``source_macro_cohort`` pointing at the macro
    (not DONE on the macro itself, and not LearnPack telemetry). Untouched syllabus assets
    are left for the normal task-open flow.
    """
    from breathecode.assignments.tasks import ensure_cohort_user_tasks

    stats = {
        "tasks_created": 0,
        "copied": 0,
        "unchanged": 0,
    }

    if cohort_user is None:
        return stats

    macro = macro_cohort or getattr(cohort_user, "source_macro_cohort", None)

    if create_missing_tasks:
        only_keys = source_macro_done_task_keys(
            cohort_user.user,
            macro,
            exclude_cohort_id=cohort_user.cohort_id,
        )
        stats["tasks_created"] = ensure_cohort_user_tasks(cohort_user, only_keys=only_keys)

    pending = Task.objects.filter(
        user_id=cohort_user.user_id,
        cohort_id=cohort_user.cohort_id,
        task_status=Task.TaskStatus.PENDING,
    )

    for task in pending.iterator():
        _, action = apply_existing_task_progress(task, macro_cohort=macro, persist=True)
        if action in stats:
            stats[action] += 1
        else:
            stats["unchanged"] += 1

    return stats


# FIXME: this maybe is a deadcode
def sync_student_tasks(user, cohort=None):

    if cohort is None:
        cu = CohortUser.objects.filter(user=user).exclude(cohort__slug__contains="prework").first()
        if cu is not None:
            cohort = cu.cohort

    response = requests.get(f"{HOST}/student/{user.email}/task/", timeout=2)
    if response.status_code != 200:
        raise Exception(f"Student {user.email} not found on the old API")

    tasks = response.json()
    task_type = {
        "assignment": "PROJECT",
        "quiz": "QUIZ",
        "lesson": "LESSON",
        "replit": "EXERCISE",
    }

    revision_status = {
        "None": "PENDING",
        "pending": "PENDING",
        "approved": "APPROVED",
        "rejected": "REJECTED",
    }

    task_status = {
        "pending": "PENDING",
        "done": "DONE",
    }

    syncronized = []
    for _task in tasks["data"]:

        if _task["type"] not in task_type:
            raise Exception(f"Invalid task_type {_task['type']}")
        if _task["status"] not in task_status:
            raise Exception(f"Invalid status {_task['status']}")
        if str(_task["revision_status"]) not in revision_status:
            raise Exception(f"Invalid revision_status {_task['revision_status']}")

        task = Task.objects.filter(user_id=user.id, associated_slug=_task["associated_slug"]).first()
        if task is None:
            task = Task(
                user=user,
            )
            task.task_status = task_status[_task["status"]]
            task.live_url = _task["live_url"]
            task.github_url = _task["github_url"]
            task.associated_slug = _task["associated_slug"]
            task.title = _task["title"]
            task.task_type = task_type[_task["type"]]
            task.revision_status = revision_status[str(_task["revision_status"])]
            task.description = _task["description"]
            task.cohort = cohort
            task.save()
        syncronized.append(task)
    logger.debug(f"Added {len(syncronized)} tasks for student {user.email}")
    return syncronized


def sync_cohort_tasks(cohort):

    synchronized = []
    cohort_users = CohortUser.objects.filter(cohort__id=cohort.id, role="STUDENT", educational_status__in=["ACTIVE"])
    for cu in cohort_users:
        try:
            tasks = sync_student_tasks(cu.user, cohort=cohort)
            synchronized = synchronized + tasks
        except Exception:
            continue

    return synchronized


def validate_task_for_notifications(task: Task) -> bool:
    if not task.cohort:
        raise AbortTask("Can't determine the student cohort")

    language = task.cohort.language.lower()

    if language not in NOTIFICATION_STRINGS:
        raise AbortTask(f"The language {language} is not implemented in teacher_task_notification")


def calculate_telemetry_indicator(telemetry, asset_tasks=None):
    asset = Asset.objects.filter(slug=telemetry.asset_slug).first()

    indicators = [EngagementIndicator(), FrustrationIndicator()]
    if telemetry.telemetry:
        calculator = UserIndicatorCalculator(telemetry.telemetry, indicators)
        scores = calculator.calculate_indicators()

        telemetry.engagement_score = scores["global"]["indicators"]["EngagementIndicator"]
        telemetry.frustration_score = scores["global"]["indicators"]["FrustrationIndicator"]
        telemetry.metrics = scores
        telemetry.total_time = timedelta(seconds=scores["global"]["metrics"]["total_time_on_platform"])
        telemetry.completion_rate = scores["global"]["metrics"]["completion_rate"]
        telemetry.save()

        # graded only decides whether LearnPack completion may rewrite the task.
        # Projects and other ungraded assets still get the scores stored above.
        if not asset or not asset.graded:
            print(f"Asset {telemetry.asset_slug} is not gradable, skipping task updates")
            return

        if asset_tasks is None:
            asset_tasks = Task.objects.filter(associated_slug=telemetry.asset_slug, user=telemetry.user)

        print(f"telemetry.completion_rate: {telemetry.completion_rate}")
        if telemetry.completion_rate >= 99.999:
            for task in asset_tasks:
                task.task_status = Task.TaskStatus.DONE
                task.revision_status = Task.RevisionStatus.APPROVED
                task.description = "You have completed all steps on this exercise"
                task.delivered_at = timezone.now()
                task.reviewed_at = timezone.now()
                task.save()

            try:
                from breathecode.feedback import actions
                from breathecode.feedback.models import SurveyConfiguration

                academy = None
                if hasattr(telemetry.user, "profileacademy_set") and telemetry.user.profileacademy_set.exists():
                    academy = telemetry.user.profileacademy_set.first().academy

                if not academy or not actions.has_active_survey_studies(
                    academy, SurveyConfiguration.TriggerType.LEARNPACK_COMPLETION
                ):
                    print(
                        f"[learnpack-completion] no active studies with learnpack trigger | user_id={telemetry.user.id} academy_id={getattr(academy, 'id', None)}"
                    )
                    return

                context = {
                    "asset_slug": telemetry.asset_slug,
                    "completion_rate": telemetry.completion_rate,
                    "completed_at": timezone.now().isoformat(),
                }

                actions.trigger_survey_for_user(
                    telemetry.user, SurveyConfiguration.TriggerType.LEARNPACK_COMPLETION, context
                )

            except Exception as e:
                import logging

                logger = logging.getLogger(__name__)
                logger.error(f"Error triggering survey for learnpack completion: {str(e)}", exc_info=True)
        else:
            # Never downgrade EXERCISE tasks already DONE (incomplete LearnPack telemetry).
            for task in asset_tasks:
                if task.task_type == Task.TaskType.EXERCISE and task.task_status == Task.TaskStatus.DONE:
                    continue

                task.task_status = (
                    Task.TaskStatus.PENDING if task.task_type == Task.TaskType.EXERCISE else task.task_status
                )
                task.revision_status = (
                    Task.RevisionStatus.PENDING if task.task_type == Task.TaskType.EXERCISE else task.revision_status
                )
                task.description = ""
                task.delivered_at = None
                task.reviewed_at = timezone.now()
                task.save()


def process_asset_telemetries(telemetries):
    """Process a list of assignment telemetries and return aggregated stats."""

    if not telemetries:
        return None

    total_sessions = len(telemetries)
    frustration_sum = 0
    engagement_sum = 0
    completion_sum = 0
    valid_frustration = 0
    valid_engagement = 0
    valid_completion = 0

    for telemetry in telemetries:
        if telemetry.frustration_score is not None:
            frustration_sum += telemetry.frustration_score
            valid_frustration += 1

        if telemetry.engagement_score is not None:
            engagement_sum += telemetry.engagement_score
            valid_engagement += 1

        if telemetry.completion_rate is not None:
            completion_sum += telemetry.completion_rate
            valid_completion += 1

    # Calculate averages only if we have valid values
    frustration_avg = (frustration_sum / valid_frustration) if valid_frustration > 0 else 0
    engagement_avg = (engagement_sum / valid_engagement) if valid_engagement > 0 else 0
    completion_avg = (completion_sum / valid_completion) if valid_completion > 0 else 0

    return {
        "frustration_avg": round(frustration_avg, 2),
        "engagement_avg": round(engagement_avg, 2),
        "completion_avg": round(completion_avg, 2),
        "total_sessions": total_sessions,
    }
