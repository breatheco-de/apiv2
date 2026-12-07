import pytest
from django.utils import timezone

from breathecode.assignments.actions import apply_existing_task_progress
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


@pytest.mark.django_db
def test_copies_lesson_progress_from_source_cohort(database):
    model = _two_cohorts(database)
    source = Task.objects.create(
        user=model.user,
        cohort=model.cohort[0],
        associated_slug="intro-lesson",
        title="Intro",
        task_type="LESSON",
        task_status="DONE",
        revision_status="APPROVED",
        delivered_at=timezone.now(),
        description="done",
    )
    target = Task.objects.create(
        user=model.user,
        cohort=model.cohort[1],
        associated_slug="intro-lesson",
        title="Intro",
        task_type="LESSON",
        description="",
    )

    task, action = apply_existing_task_progress(target, from_cohort=model.cohort[0])
    task.refresh_from_db()

    assert action == "copied"
    assert task.task_status == Task.TaskStatus.DONE
    assert task.revision_status == Task.RevisionStatus.APPROVED
    assert task.delivered_at == source.delivered_at
    assert task.description == "done"


@pytest.mark.django_db
def test_copies_project_revision_and_urls(database):
    model = _two_cohorts(database)
    Task.objects.create(
        user=model.user,
        cohort=model.cohort[0],
        associated_slug="final-project",
        title="Final",
        task_type="PROJECT",
        task_status="DONE",
        revision_status="APPROVED",
        github_url="https://github.com/example/repo",
        live_url="https://example.com",
    )
    target = Task.objects.create(
        user=model.user,
        cohort=model.cohort[1],
        associated_slug="final-project",
        title="Final",
        task_type="PROJECT",
        description="",
    )

    task, action = apply_existing_task_progress(target, from_cohort=model.cohort[0])
    task.refresh_from_db()

    assert action == "copied"
    assert task.task_status == "DONE"
    assert task.revision_status == "APPROVED"
    assert task.github_url == "https://github.com/example/repo"
    assert task.live_url == "https://example.com"


@pytest.mark.django_db
def test_exercise_copies_from_done_task_not_telemetry(database):
    model = _two_cohorts(database)
    AssignmentTelemetry.objects.create(
        user=model.user,
        asset_slug="speaking-with-ai",
        completion_rate=100,
        telemetry={"slug": "speaking-with-ai"},
    )
    Task.objects.create(
        user=model.user,
        cohort=model.cohort[0],
        associated_slug="speaking-with-ai",
        title="Speaking",
        task_type="EXERCISE",
        task_status="DONE",
    )
    target = Task.objects.create(
        user=model.user,
        cohort=model.cohort[1],
        associated_slug="speaking-with-ai",
        title="Speaking",
        task_type="EXERCISE",
        description="",
    )

    task, action = apply_existing_task_progress(target, from_cohort=model.cohort[0])
    task.refresh_from_db()

    assert action == "copied"
    assert task.task_status == "DONE"


@pytest.mark.django_db
def test_exercise_unchanged_when_only_telemetry_exists(database):
    model = _two_cohorts(database)
    AssignmentTelemetry.objects.create(
        user=model.user,
        asset_slug="speaking-with-ai",
        completion_rate=100,
        telemetry={"slug": "speaking-with-ai"},
    )
    target = Task.objects.create(
        user=model.user,
        cohort=model.cohort[1],
        associated_slug="speaking-with-ai",
        title="Speaking",
        task_type="EXERCISE",
        description="",
    )

    task, action = apply_existing_task_progress(target, from_cohort=model.cohort[0])
    task.refresh_from_db()

    assert action == "unchanged"
    assert task.task_status == "PENDING"


@pytest.mark.django_db
def test_persist_false_does_not_write(database):
    model = _two_cohorts(database)
    Task.objects.create(
        user=model.user,
        cohort=model.cohort[0],
        associated_slug="quiz-1",
        title="Quiz",
        task_type="QUIZ",
        task_status="DONE",
        revision_status="APPROVED",
    )
    target = Task.objects.create(
        user=model.user,
        cohort=model.cohort[1],
        associated_slug="quiz-1",
        title="Quiz",
        task_type="QUIZ",
        description="",
    )

    task, action = apply_existing_task_progress(target, from_cohort=model.cohort[0], persist=False)

    assert action == "copied"
    assert task.task_status == "DONE"

    target.refresh_from_db()
    assert target.task_status == "PENDING"


@pytest.mark.django_db
def test_unchanged_when_no_source(database):
    model = database.create(
        country=1,
        city=1,
        academy=1,
        user=1,
        cohort=[{"slug": "source-empty"}, {"slug": "new-micro"}],
    )
    target = Task.objects.create(
        user=model.user,
        cohort=model.cohort[1],
        associated_slug="lonely-lesson",
        title="Lonely",
        task_type="LESSON",
        description="",
    )

    task, action = apply_existing_task_progress(target, from_cohort=model.cohort[0])

    assert action == "unchanged"
    assert task.task_status == "PENDING"
