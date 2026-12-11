import pytest
from django.core.management.base import CommandError

from breathecode.assignments.management.commands.apply_existing_task_progress_to_cohort_tasks import Command
from breathecode.assignments.models import AssignmentTelemetry, Task


def _two_cohorts(database, **extra):
    return database.create(
        country=1,
        city=1,
        academy=1,
        user=1,
        cohort=[{"slug": "old-micro"}, {"slug": "new-micro"}],
        **extra,
    )


def _handle(**kwargs):
    defaults = {"from_cohort": None, "macro": None, "user": None, "apply": False}
    defaults.update(kwargs)
    return Command().handle(**defaults)


@pytest.mark.django_db
def test_command_copies_lesson_and_leaves_exercise_pending_without_done_source(database):
    model = _two_cohorts(database)
    Task.objects.create(
        user=model.user,
        cohort=model.cohort[0],
        associated_slug="intro-lesson",
        title="Intro",
        task_type="LESSON",
        task_status="DONE",
        revision_status="APPROVED",
    )
    Task.objects.create(
        user=model.user,
        cohort=model.cohort[1],
        associated_slug="intro-lesson",
        title="Intro",
        task_type="LESSON",
        description="",
    )
    Task.objects.create(
        user=model.user,
        cohort=model.cohort[1],
        associated_slug="speaking-with-ai",
        title="Speaking",
        task_type="EXERCISE",
        description="",
    )
    AssignmentTelemetry.objects.create(
        user=model.user,
        asset_slug="speaking-with-ai",
        completion_rate=100,
        telemetry={"slug": "speaking-with-ai"},
    )

    _handle(cohort=model.cohort[1].slug, from_cohort=model.cohort[0].slug, apply=True)

    lesson = Task.objects.get(cohort=model.cohort[1], associated_slug="intro-lesson")
    exercise = Task.objects.get(cohort=model.cohort[1], associated_slug="speaking-with-ai")
    assert lesson.task_status == "DONE"
    assert lesson.revision_status == "APPROVED"
    assert exercise.task_status == "PENDING"


@pytest.mark.django_db
def test_command_default_is_dry_run(database):
    model = _two_cohorts(database)
    Task.objects.create(
        user=model.user,
        cohort=model.cohort[0],
        associated_slug="intro-lesson",
        title="Intro",
        task_type="LESSON",
        task_status="DONE",
    )
    Task.objects.create(
        user=model.user,
        cohort=model.cohort[1],
        associated_slug="intro-lesson",
        title="Intro",
        task_type="LESSON",
        description="",
    )

    _handle(cohort=str(model.cohort[1].id), from_cohort=str(model.cohort[0].id))

    target = Task.objects.get(cohort=model.cohort[1], associated_slug="intro-lesson")
    assert target.task_status == "PENDING"


@pytest.mark.django_db
def test_command_reports_missing_on_target(database, capsys):
    model = _two_cohorts(database)
    Task.objects.create(
        user=model.user,
        cohort=model.cohort[0],
        associated_slug="only-on-old",
        title="Quiz",
        task_type="QUIZ",
        task_status="DONE",
    )

    _handle(cohort=model.cohort[1].slug, from_cohort=model.cohort[0].slug)

    captured = capsys.readouterr()
    assert "MISSING on target" in captured.out
    assert "only-on-old" in captured.out
    assert "missing_on_target=1" in captured.out


@pytest.mark.django_db
def test_command_raises_when_cohorts_are_the_same(database):
    model = database.create(country=1, city=1, academy=1, cohort={"slug": "same-cohort"})
    with pytest.raises(CommandError, match="must be different"):
        _handle(cohort=model.cohort.slug, from_cohort=model.cohort.slug)


@pytest.mark.django_db
def test_command_raises_when_from_cohort_missing(database):
    model = database.create(country=1, city=1, academy=1, cohort={"slug": "new-micro"})
    with pytest.raises(CommandError, match="Cohort not found"):
        _handle(cohort=model.cohort.slug, from_cohort="does-not-exist")


@pytest.mark.django_db
def test_command_requires_from_cohort_or_macro(database):
    model = database.create(country=1, city=1, academy=1, cohort={"slug": "new-micro"})
    with pytest.raises(CommandError, match="exactly one of --from-cohort or --macro"):
        _handle(cohort=model.cohort.slug)


def _enroll(user, cohort, *, source_macro=None, role="STUDENT"):
    from breathecode.admissions.models import CohortUser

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
def test_command_macro_heals_all_current_micros(database):
    model = database.create(
        country=1,
        city=1,
        academy=1,
        user=1,
        cohort=[
            {"slug": "old-micro"},
            {"slug": "new-micro-a"},
            {"slug": "new-micro-b"},
            {"slug": "macro"},
        ],
    )
    old_micro, new_a, new_b, macro = model.cohort
    macro.micro_cohorts.set([new_a, new_b])

    _enroll(model.user, macro)
    _enroll(model.user, old_micro, source_macro=macro)
    _enroll(model.user, new_a, source_macro=macro)
    _enroll(model.user, new_b, source_macro=macro)

    Task.objects.create(
        user=model.user,
        cohort=old_micro,
        associated_slug="shared-project",
        title="Shared",
        task_type="PROJECT",
        task_status="DONE",
        revision_status="APPROVED",
    )
    for target in (new_a, new_b):
        Task.objects.create(
            user=model.user,
            cohort=target,
            associated_slug="shared-project",
            title="Shared",
            task_type="PROJECT",
            description="",
        )

    _handle(cohort=macro.slug, macro=macro.slug, apply=True)

    for target in (new_a, new_b):
        task = Task.objects.get(cohort=target, associated_slug="shared-project")
        assert task.task_status == "DONE"
        assert task.revision_status == "APPROVED"


@pytest.mark.django_db
def test_command_macro_single_micro_target(database):
    model = database.create(
        country=1,
        city=1,
        academy=1,
        user=1,
        cohort=[
            {"slug": "old-micro"},
            {"slug": "new-micro"},
            {"slug": "other-micro"},
            {"slug": "macro"},
        ],
    )
    old_micro, new_micro, other_micro, macro = model.cohort
    macro.micro_cohorts.set([new_micro, other_micro])

    _enroll(model.user, macro)
    _enroll(model.user, old_micro, source_macro=macro)
    _enroll(model.user, new_micro, source_macro=macro)
    _enroll(model.user, other_micro, source_macro=macro)

    Task.objects.create(
        user=model.user,
        cohort=old_micro,
        associated_slug="shared-project",
        title="Shared",
        task_type="PROJECT",
        task_status="DONE",
        revision_status="APPROVED",
    )
    for target in (new_micro, other_micro):
        Task.objects.create(
            user=model.user,
            cohort=target,
            associated_slug="shared-project",
            title="Shared",
            task_type="PROJECT",
            description="",
        )

    _handle(cohort=new_micro.slug, macro=macro.slug, apply=True)

    assert Task.objects.get(cohort=new_micro, associated_slug="shared-project").task_status == "DONE"
    assert Task.objects.get(cohort=other_micro, associated_slug="shared-project").task_status == "PENDING"


@pytest.mark.django_db
def test_command_creates_only_source_macro_progressed_tasks_then_heals(database, capsys):
    """Create only assets with DONE on source_macro micros; skip untouched syllabus rows."""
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
                            "lessons": [{"slug": "brand-new-lesson", "title": "New"}],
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

    # Enroll target before macro so empty macro days do not wipe syllabus assets.
    _enroll(model.user, new_micro)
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
    assert Task.objects.filter(user=model.user, cohort=new_micro).count() == 0

    _handle(cohort=new_micro.slug, macro=macro.slug, apply=True)

    captured = capsys.readouterr()
    assert "tasks_created=1" in captured.out
    project = Task.objects.get(user=model.user, cohort=new_micro, associated_slug="shared-project")
    assert project.task_status == "DONE"
    assert project.revision_status == "APPROVED"
    assert not Task.objects.filter(user=model.user, cohort=new_micro, associated_slug="brand-new-lesson").exists()
