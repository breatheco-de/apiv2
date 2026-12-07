import pytest

from breathecode.admissions.models import CohortUser
from breathecode.assignments.actions import restore_cohort_user_task_progress
from breathecode.assignments.models import AssignmentTelemetry, Task


def _enroll(user, cohort, *, source_macro=None, role="STUDENT"):
    cu, _ = CohortUser.objects.get_or_create(
        user=user,
        cohort=cohort,
        role=role,
        defaults={"source_macro_cohort": source_macro},
    )
    if source_macro is not None and cu.source_macro_cohort_id != source_macro.id:
        cu.source_macro_cohort = source_macro
        cu.save(update_fields=["source_macro_cohort"])
    return cu


@pytest.mark.django_db
def test_restore_creates_tasks_and_copies_done_progress(database):
    model = database.create(
        country=1,
        city=1,
        academy=1,
        user=1,
        syllabus=[{"slug": "old-course"}, {"slug": "new-course"}, {"slug": "macro-course"}],
        syllabus_version=[
            {
                "version": 1,
                "json": {
                    "days": [
                        {
                            "lessons": [],
                            "quizzes": [],
                            "replits": [],
                            "assignments": [{"slug": "shared-project", "title": "Shared"}],
                        }
                    ]
                },
            },
            {
                "version": 1,
                "json": {
                    "days": [
                        {
                            "lessons": [],
                            "quizzes": [],
                            "replits": [{"slug": "shared-ex", "title": "Ex"}],
                            "assignments": [{"slug": "shared-project", "title": "Shared"}],
                        }
                    ]
                },
            },
            {"version": 1, "json": {"days": []}},
        ],
        cohort=[
            {"slug": "old-micro", "syllabus_version": 1},
            {"slug": "new-micro", "syllabus_version": 2},
            {"slug": "macro", "syllabus_version": 3},
        ],
    )
    old_micro, new_micro, macro = model.cohort
    # Retired micro stays out of micro_cohorts; progress still restores via source_macro_cohort.
    macro.micro_cohorts.set([new_micro])

    # Enroll the micro before the macro so join_to_micro_cohorts does not stamp
    # source_macro_cohort (empty macro days would wipe syllabus assets in ensure_*).
    target_cu = _enroll(model.user, new_micro)
    _enroll(model.user, old_micro, source_macro=macro)
    _enroll(model.user, macro)

    Task.objects.create(
        user=model.user,
        cohort=old_micro,
        associated_slug="shared-project",
        title="Shared",
        task_type="PROJECT",
        task_status="DONE",
        revision_status="APPROVED",
        github_url="https://github.com/example/repo",
    )
    Task.objects.create(
        user=model.user,
        cohort=new_micro,
        associated_slug="shared-project",
        title="Shared",
        task_type="PROJECT",
        description="",
    )
    Task.objects.create(
        user=model.user,
        cohort=new_micro,
        associated_slug="shared-ex",
        title="Ex",
        task_type="EXERCISE",
        description="",
    )
    # Telemetry alone must not mark the exercise DONE during restore.
    AssignmentTelemetry.objects.create(
        user=model.user,
        asset_slug="shared-ex",
        completion_rate=100,
        telemetry={"slug": "shared-ex"},
    )

    stats = restore_cohort_user_task_progress(target_cu, macro_cohort=macro, create_missing_tasks=False)

    assert stats["copied"] >= 1
    assert "telemetry_done" not in stats

    project = Task.objects.get(user=model.user, cohort=new_micro, associated_slug="shared-project")
    exercise = Task.objects.get(user=model.user, cohort=new_micro, associated_slug="shared-ex")
    assert project.task_status == "DONE"
    assert project.github_url == "https://github.com/example/repo"
    assert exercise.task_status == "PENDING"


@pytest.mark.django_db
def test_restore_does_not_copy_done_from_macro_cohort(database):
    """DONE rows on the macro itself are not sources — only micros with source_macro set."""
    model = database.create(
        country=1,
        city=1,
        academy=1,
        user=1,
        syllabus=[{"slug": "new-course"}, {"slug": "macro-course"}],
        syllabus_version=[
            {
                "version": 1,
                "json": {
                    "days": [
                        {
                            "lessons": [],
                            "quizzes": [],
                            "replits": [],
                            "assignments": [{"slug": "shared-project", "title": "Shared"}],
                        }
                    ]
                },
            },
            {
                "version": 1,
                "json": {
                    "days": [
                        {
                            "lessons": [],
                            "quizzes": [],
                            "replits": [],
                            "assignments": [{"slug": "shared-project", "title": "Shared"}],
                        }
                    ]
                },
            },
        ],
        cohort=[
            {"slug": "new-micro", "syllabus_version": 1},
            {"slug": "macro", "syllabus_version": 2},
        ],
    )
    new_micro, macro = model.cohort
    macro.micro_cohorts.set([new_micro])

    target_cu = _enroll(model.user, new_micro, source_macro=macro)
    _enroll(model.user, macro)

    Task.objects.create(
        user=model.user,
        cohort=macro,
        associated_slug="shared-project",
        title="Shared",
        task_type="PROJECT",
        task_status="DONE",
        revision_status="APPROVED",
    )
    Task.objects.create(
        user=model.user,
        cohort=new_micro,
        associated_slug="shared-project",
        title="Shared",
        task_type="PROJECT",
        description="",
    )

    stats = restore_cohort_user_task_progress(target_cu, macro_cohort=macro, create_missing_tasks=False)

    project = Task.objects.get(user=model.user, cohort=new_micro, associated_slug="shared-project")
    assert stats["copied"] == 0
    assert project.task_status == "PENDING"


@pytest.mark.django_db
def test_restore_does_not_copy_from_unrelated_macro(database):
    model = database.create(
        country=1,
        city=1,
        academy=1,
        user=1,
        syllabus=[{"slug": "a"}, {"slug": "b"}, {"slug": "macro-a"}, {"slug": "macro-b"}],
        syllabus_version=[
            {
                "version": 1,
                "json": {
                    "days": [
                        {
                            "lessons": [],
                            "quizzes": [],
                            "replits": [],
                            "assignments": [{"slug": "shared-project", "title": "Shared"}],
                        }
                    ]
                },
            },
            {
                "version": 1,
                "json": {
                    "days": [
                        {
                            "lessons": [],
                            "quizzes": [],
                            "replits": [],
                            "assignments": [{"slug": "shared-project", "title": "Shared"}],
                        }
                    ]
                },
            },
            {"version": 1, "json": {"days": []}},
            {"version": 1, "json": {"days": []}},
        ],
        cohort=[
            {"slug": "other-program-micro", "syllabus_version": 1},
            {"slug": "target-micro", "syllabus_version": 2},
            {"slug": "macro-a", "syllabus_version": 3},
            {"slug": "macro-b", "syllabus_version": 4},
        ],
    )
    other_micro, target_micro, macro_a, macro_b = model.cohort
    macro_a.micro_cohorts.set([target_micro])
    macro_b.micro_cohorts.set([other_micro])

    # Micros first so empty macro syllabus days do not wipe assets during ensure_*.
    target_cu = _enroll(model.user, target_micro)
    _enroll(model.user, other_micro, source_macro=macro_b)
    _enroll(model.user, macro_a)
    _enroll(model.user, macro_b)

    Task.objects.create(
        user=model.user,
        cohort=other_micro,
        associated_slug="shared-project",
        title="Shared",
        task_type="PROJECT",
        task_status="DONE",
        revision_status="APPROVED",
    )
    Task.objects.create(
        user=model.user,
        cohort=target_micro,
        associated_slug="shared-project",
        title="Shared",
        task_type="PROJECT",
        description="",
    )

    stats = restore_cohort_user_task_progress(target_cu, macro_cohort=macro_a, create_missing_tasks=False)

    project = Task.objects.get(user=model.user, cohort=target_micro, associated_slug="shared-project")
    assert stats["copied"] == 0
    assert project.task_status == "PENDING"


@pytest.mark.django_db
def test_restore_creates_only_source_macro_progressed_tasks(database):
    model = database.create(
        country=1,
        city=1,
        academy=1,
        user=1,
        syllabus=[{"slug": "old-course"}, {"slug": "new-course"}, {"slug": "macro-course"}],
        syllabus_version=[
            {
                "version": 1,
                "json": {
                    "days": [
                        {
                            "lessons": [],
                            "quizzes": [],
                            "replits": [],
                            "assignments": [{"slug": "shared-project", "title": "Shared"}],
                        }
                    ]
                },
            },
            {
                "version": 1,
                "json": {
                    "days": [
                        {
                            "lessons": [{"slug": "never-touched", "title": "New"}],
                            "quizzes": [],
                            "replits": [],
                            "assignments": [{"slug": "shared-project", "title": "Shared"}],
                        }
                    ]
                },
            },
            {"version": 1, "json": {"days": []}},
        ],
        cohort=[
            {"slug": "old-micro", "syllabus_version": 1},
            {"slug": "new-micro", "syllabus_version": 2},
            {"slug": "macro", "syllabus_version": 3},
        ],
    )
    old_micro, new_micro, macro = model.cohort
    macro.micro_cohorts.set([new_micro])
    target_cu = _enroll(model.user, new_micro)
    _enroll(model.user, old_micro, source_macro=macro)
    _enroll(model.user, macro)

    Task.objects.create(
        user=model.user,
        cohort=old_micro,
        associated_slug="shared-project",
        title="Shared",
        task_type="PROJECT",
        task_status="DONE",
        revision_status="APPROVED",
    )

    stats = restore_cohort_user_task_progress(target_cu, macro_cohort=macro)

    assert stats["tasks_created"] == 1
    assert stats["copied"] >= 1
    assert Task.objects.filter(user=model.user, cohort=new_micro, associated_slug="shared-project").exists()
    assert not Task.objects.filter(user=model.user, cohort=new_micro, associated_slug="never-touched").exists()
    project = Task.objects.get(user=model.user, cohort=new_micro, associated_slug="shared-project")
    assert project.task_status == "DONE"


@pytest.mark.django_db
def test_restore_is_idempotent(database):
    model = database.create(
        country=1,
        city=1,
        academy=1,
        user=1,
        syllabus={"slug": "course"},
        syllabus_version={
            "version": 1,
            "json": {
                "days": [
                    {
                        "lessons": [{"slug": "lesson-a", "title": "A"}],
                        "quizzes": [],
                        "replits": [],
                        "assignments": [],
                    }
                ]
            },
        },
        cohort={"slug": "micro"},
        cohort_user={"user": 1, "cohort": 1, "role": "STUDENT"},
        task={
            "associated_slug": "lesson-a",
            "task_type": "LESSON",
            "title": "A",
            "task_status": "DONE",
            "revision_status": "APPROVED",
        },
    )

    cu = CohortUser.objects.get(user=model.user, cohort=model.cohort)
    first = restore_cohort_user_task_progress(cu)
    second = restore_cohort_user_task_progress(cu)

    assert first["tasks_created"] == 0
    assert second["tasks_created"] == 0
    assert Task.objects.filter(user=model.user, cohort=model.cohort, associated_slug="lesson-a").count() == 1
